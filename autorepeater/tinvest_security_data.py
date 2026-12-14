"""Read native security quotes, currency identity, and executable sale estimates."""
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction

from t_tech.invest import GetOrderPriceRequest, InstrumentIdType, OrderDirection, Quotation
from t_tech.invest import RequestError
from t_tech.invest.services import Services

from autorepeater.cash_facts import MoneyAmount, SecurityQuote, SecurityQuoteUnit, currency_code
from autorepeater.fx_data import (
    ORDER_BOOK_FUTURE_TOLERANCE, ORDER_BOOK_MAX_AGE_SECONDS, market_timestamp,
)
from autorepeater.fx_diagnostics import sdk_metadata_facts
from autorepeater.read_budget import remaining_read_timeout
from autorepeater.market_diagnostics import (
    BookTiming, diagnostic_operation, measure_stage, warn_book_failure,
)
from autorepeater.strategy_data import DataAccessError
from autorepeater.strategy_plan import ZERO, exact_product, exact_sum
from autorepeater.tinvest_diagnostics import call_once
from autorepeater.tinvest_requests import call_api
from autorepeater.tinvest_validation import instrument_kind_fields
from autorepeater.valuation import SaleFeeEstimate, SellQuote


def _read(method, **kwargs):
    try:
        return call_api(method, **kwargs)
    except RequestError as error:
        raise DataAccessError('security data read failed') from error


def _amount(value, currency):
    if value is None:
        raise ValueError('security units/nano are missing')
    return MoneyAmount.from_units_nano(currency, getattr(value, 'units', None),
                                       getattr(value, 'nano', None))


def _money(value, currency):
    if value is None or currency_code(value.currency) != currency:
        raise ValueError('security nominal/ACI settlement currency mismatch')
    return _amount(value, currency)


def _level(levels, currency):
    if (len(levels) != 1 or not isinstance(levels[0].quantity, int)
            or isinstance(levels[0].quantity, bool) or levels[0].quantity <= 0):
        raise ValueError('security book requires a positive best level on both sides')
    return _amount(levels[0].price, currency).amount


def _book_is_fresh(uid, book, now):
    market_timestamp(now)
    as_of = getattr(book, 'orderbook_ts', None)
    market_timestamp(as_of)
    return (getattr(book, 'instrument_uid', None) == uid and -ORDER_BOOK_FUTURE_TOLERANCE
            <= now - as_of <= timedelta(seconds=ORDER_BOOK_MAX_AGE_SECONDS))


class TInvestSecurityData:
    """Uses the existing client's unary deadlines and safe neutral read errors."""

    def __init__(self, client: Services, *, clock: Callable[[], datetime] | None = None) -> None:
        self._client = client
        self._clock = clock if clock is not None else lambda: datetime.now(timezone.utc)

    @measure_stage('security.metadata')
    def _instrument(self, method, uid):
        response = _read(method, id_type=InstrumentIdType.INSTRUMENT_ID_TYPE_UID, id=uid)
        if response.instrument is None or response.instrument.uid != uid:
            raise ValueError('security metadata UID mismatch')
        return response.instrument

    def get_cash_currency(self, uid: str) -> str:
        """Portfolio quantity is native units; full ISO metadata supplies their identity."""
        item = self._instrument(self._client.instruments.currency_by, uid)
        return currency_code(item.iso_currency_name)

    def get_security_quote(self, uid: str) -> SecurityQuote:
        """Shares/ETFs quote money; bonds quote clean percent of nominal, plus native ACI."""
        item = self._instrument(self._client.instruments.get_instrument_by, uid)
        currency, nominal, interest = self._quote_units(item)
        book, now = self._book(item, depth=1)
        if not _book_is_fresh(uid, book, now):
            raise ValueError('security book UID mismatch or stale market time')
        unit = (SecurityQuoteUnit.PERCENT_NOMINAL if nominal is not None
                else SecurityQuoteUnit.MONEY_PER_PIECE)
        quote = SecurityQuote(currency, _level(book.bids, currency), _level(book.asks, currency),
                              unit, nominal, interest)
        quote.estimate_per_piece()
        return quote

    def _quote_units(self, item):
        currency = currency_code(item.currency)
        if item.instrument_type == 'bond':
            bond = self._instrument(self._client.instruments.bond_by, item.uid)
            if currency_code(bond.currency) != currency:
                raise ValueError('bond settlement currency mismatch')
            return currency, _money(bond.nominal, currency), _money(bond.aci_value, currency)
        if item.instrument_type not in ('share', 'etf'):
            raise ValueError('unsupported security quotation units')
        return currency, None, None

    def _book(self, item, *, depth):
        uid = item.uid
        timing = BookTiming('security.book', sdk_metadata_facts(item))
        with diagnostic_operation('security.book'):
            book = _read(self._client.market_data.get_order_book, instrument_id=uid, depth=depth)
        timing.received()
        now = self._clock()
        timing.checked()
        warn_book_failure(uid, getattr(book, 'instrument_uid', None),
                          getattr(book, 'orderbook_ts', None), now,
                          timing=timing)
        return book, now

    def get_sell_quote(self, uid: str) -> SellQuote:
        """Normalize a fresh bid-only book and preserve bond ACI separately."""
        item = self._instrument(self._client.instruments.get_instrument_by, uid)
        kind, _, conflict = instrument_kind_fields(
            item.instrument_type, getattr(item, 'instrument_kind', None))
        if conflict:
            raise ValueError('sell quote has conflicting instrument types')
        currency, nominal, interest = self._quote_units(item)
        if currency != 'rub' or (nominal is not None and nominal.amount <= ZERO):
            raise ValueError('sale quote lacks direct RUB settlement')
        multiplier = (Decimal(1) if nominal is None
                      else exact_product(nominal.amount, Decimal('0.01')))
        book, now = self._book(item, depth=50)
        if not _book_is_fresh(uid, book, now):
            raise ValueError('security book UID mismatch or stale market time')
        levels = getattr(book, 'bids', None)
        if not isinstance(levels, (list, tuple)):
            raise ValueError('sell book bids are missing')
        bids = tuple((exact_product(_amount(getattr(level, 'price', None), currency).amount,
                                    multiplier), getattr(level, 'quantity', None))
                     for level in levels)
        return SellQuote(bids, ZERO if interest is None else interest.amount, book.orderbook_ts,
                         instrument_type=kind)

    def estimate_sale_fee(self, account_id: str, uid: str, quote: SellQuote,
                          lot_size: int) -> SaleFeeEstimate:
        """Use one SELL API lot and the same rounded price for request and fee basis."""
        if isinstance(lot_size, bool) or not isinstance(lot_size, int) or lot_size < 1:
            raise ValueError('sale estimate requires a positive lot size')
        total_nano = int(Fraction(quote.bids[0][0]) * 10**9)
        if total_nano <= 0:
            raise ValueError('sell bid rounds below one nano')
        units, nano = divmod(total_nano, 10**9)
        request = GetOrderPriceRequest(
            account_id=account_id, instrument_id=uid, price=Quotation(units=units, nano=nano),
            direction=OrderDirection.ORDER_DIRECTION_SELL, quantity=1)
        remaining_read_timeout()
        try:
            response = call_once(self._client.orders.get_order_price, request=request)
        except RequestError as error:
            raise DataAccessError('security data read failed') from error
        lots = getattr(response, 'lots_requested', None)
        if not isinstance(lots, int) or isinstance(lots, bool) or lots != 1:
            raise ValueError('sale estimate must describe exactly one API lot')
        fee = _money(getattr(response, 'executed_commission_rub', None), 'rub')
        base = exact_product(exact_sum((Decimal(f'{total_nano}e-9'), quote.accrued)),
                             Decimal(lot_size))
        return SaleFeeEstimate(base, fee.amount, lot_size)
