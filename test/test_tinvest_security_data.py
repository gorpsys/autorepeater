"""Native security books have explicit units, market times and safe read errors."""
import inspect
import logging
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from unittest.mock import Mock, call, create_autospec

import pytest
from grpc import StatusCode
from t_tech.invest import RequestError, schemas as sdk
from t_tech.invest.services import InstrumentsService, MarketDataService, OrdersService

from autorepeater.strategy_data import DataAccessError
from autorepeater.fx import build_fx_snapshot
from autorepeater.strategy_data import InstrumentType, PortfolioEntry, PortfolioSnapshot
from autorepeater.tinvest_fx_data import TInvestFxData
from autorepeater.tinvest_security_data import TInvestSecurityData
from autorepeater.valuation import SaleFeeEstimate, SellQuote, Valuation
from scripts.sandbox_lifecycle import SandboxFailure, safe_call
from e2e.retry_policy import may_retry

D = Decimal
NOW = datetime(2026, 10, 15, tzinfo=timezone.utc)


def quotation(value):
    """Exact SDK quotation without float conversion."""
    return sdk.Quotation(units=value, nano=0)


@pytest.fixture(name='reads')
def fixture_reads():
    """All SDK calls are checked against the unwrapped real services."""
    client = Mock(spec_set=['instruments', 'market_data', 'orders'])
    for name, service in [('instruments', InstrumentsService), ('market_data', MarketDataService),
                          ('orders', OrdersService)]:
        setattr(client, name, create_autospec(
            inspect.unwrap(service), instance=True, spec_set=True))
    client.instruments.get_instrument_by.return_value = sdk.InstrumentResponse(
        instrument=sdk.Instrument(uid='uid', currency='cny', instrument_type='share'))
    client.market_data.get_order_book.return_value = sdk.GetOrderBookResponse(
        instrument_uid='uid', bids=[sdk.Order(price=quotation(89), quantity=2)],
        asks=[sdk.Order(price=quotation(91), quantity=3)], orderbook_ts=NOW,
        last_price=quotation(999))
    return client, TInvestSecurityData(client, clock=lambda: NOW)


@pytest.mark.parametrize('kind', ['share', 'etf', 'bond'])
def test_sell_quote_uses_bid_depth_and_matching_rub_accrual(reads, kind):
    """Read all bid lots, deriving bond clean RUB without pricing an ask side."""
    client, data = reads
    source = client.instruments.get_instrument_by.return_value.instrument
    source.currency, source.instrument_type = 'RUB', kind
    client.instruments.bond_by.return_value = sdk.BondResponse(instrument=sdk.Bond(
        uid='uid', currency='rub', nominal=sdk.MoneyValue(currency='rub', units=1000, nano=0),
        aci_value=sdk.MoneyValue(currency='rub', units=5, nano=1)))
    book = client.market_data.get_order_book.return_value
    book.asks = []
    book.bids += [sdk.Order(price=quotation(87), quantity=3)]
    multiple = 10 if kind == 'bond' else 1
    accrued = D('5.000000001') if kind == 'bond' else D(0)
    quote = data.get_sell_quote('uid')
    assert quote == SellQuote(((D(89 * multiple), 2), (D(87 * multiple), 3)), accrued, NOW,
                              instrument_type=InstrumentType(kind))
    assert quote.is_fresh(NOW - timedelta(seconds=1))
    assert quote.is_fresh(NOW + timedelta(seconds=180))
    assert not quote.is_fresh(NOW + timedelta(seconds=181))
    client.market_data.get_order_book.assert_called_once_with(instrument_id='uid', depth=50)


def test_sell_quote_rejects_conflicting_instrument_types(reads):
    """A bond cannot use its raw share label to pass RUB-per-piece validation."""
    client, data = reads
    source = client.instruments.get_instrument_by.return_value.instrument
    source.currency = 'rub'
    source.instrument_kind = sdk.InstrumentType.INSTRUMENT_TYPE_BOND
    with pytest.raises(ValueError, match='conflicting instrument types'):
        data.get_sell_quote('uid')
    client.market_data.get_order_book.assert_not_called()


def test_sell_quote_preserves_only_normalized_instrument_types():
    """The optional dimensional evidence uses the same enum as trade rules."""
    with pytest.raises(ValueError, match='instrument type'):
        SellQuote(((D(89), 2),), D(0), NOW, instrument_type='share')


def test_sale_fee_quota_rejection_does_not_retry(reads):
    """A quota error makes one estimate unavailable without holding up other candidates."""
    client, data = reads
    quote = SellQuote(((D(10), 1),), D(0), NOW)
    fee = client.orders.get_order_price
    error = RequestError(StatusCode.RESOURCE_EXHAUSTED, '', ())
    fee.side_effect = [error, sdk.GetOrderPriceResponse()]
    with pytest.raises(DataAccessError) as raised:
        data.estimate_sale_fee('account', 'uid', quote, 1)
    assert raised.value.__cause__ is error
    assert fee.call_count == 1


@pytest.mark.parametrize('case', ['nonrub', 'stale', 'empty', 'bad_size', 'out_of_order'])
def test_sell_quote_rejects_unconfirmed_depth(reads, case):
    """A missing RUB valuation or unusable book can defer just this security."""
    client, data = reads
    source = client.instruments.get_instrument_by.return_value.instrument
    source.currency = 'CNY' if case == 'nonrub' else 'RUB'
    book = client.market_data.get_order_book.return_value
    if case == 'stale':
        book.orderbook_ts = NOW - timedelta(seconds=181)
    if case == 'empty':
        book.bids = []
    if case == 'bad_size':
        book.bids[0].quantity = True
    if case == 'out_of_order':
        book.bids.append(sdk.Order(price=quotation(100), quantity=1))
    with pytest.raises(ValueError):
        data.get_sell_quote('uid')


@pytest.mark.parametrize('case', ['fee', 'zero_fee', 'wrong_lots', 'currency', 'negative',
                                  'exceeds_basis'])
def test_sale_estimate_uses_rub_fee_with_rounded_clean_price(reads, case):
    """The one-lot SDK estimate uses a clean bid floored to nine decimal places."""
    client, data = reads
    quote = SellQuote(((D('4.1234567899'), 1),), D('1.01'), NOW)
    fee_units = {'fee': 1, 'negative': -1, 'exceeds_basis': 16}.get(case, 0)
    client.orders.get_order_price.return_value = sdk.GetOrderPriceResponse(
        lots_requested=2 if case == 'wrong_lots' else 1,
        executed_commission_rub=sdk.MoneyValue(
            units=fee_units, nano=0, currency='usd' if case == 'currency' else 'rub'))
    if case in ('fee', 'zero_fee'):
        assert data.estimate_sale_fee('account', 'uid', quote, 3) == SaleFeeEstimate(
            D('15.400370367'), D(fee_units), 3)
    else:
        with pytest.raises(ValueError):
            data.estimate_sale_fee('account', 'uid', quote, 3)
    request = client.orders.get_order_price.call_args.kwargs['request']
    assert request.price == sdk.Quotation(units=4, nano=123456789)
    assert request.account_id == 'account' and request.instrument_id == 'uid'
    assert request.quantity == 1 and request.direction == sdk.OrderDirection.ORDER_DIRECTION_SELL


@pytest.mark.parametrize('age', [0, 60, 60.164933, 90, 90.000001, 120, 128.014157, 160, 180])
def test_security_midpoint_ignores_last_trade_and_execution_price(reads, age):
    """Depth-one book of the security is distinct from the FX book."""
    client, data = reads
    client.market_data.get_order_book.return_value.orderbook_ts = NOW - timedelta(seconds=age)
    assert data.get_security_quote('uid').estimate_per_piece().amount == D(90)
    client.market_data.get_order_book.assert_called_once_with(instrument_id='uid', depth=1)
    client.market_data.get_last_prices.assert_not_called()


def test_bond_quote_converts_nominal_percent_and_explicit_aci_once(reads):
    """CNY settlement, nominal and ACI are checked independently."""
    client, data = reads
    client.instruments.get_instrument_by.return_value.instrument.instrument_type = 'bond'
    client.instruments.bond_by.return_value = sdk.BondResponse(instrument=sdk.Bond(
        uid='uid', currency='cny', nominal=sdk.MoneyValue(currency='cny', units=1000, nano=0),
        aci_value=sdk.MoneyValue(currency='cny', units=5, nano=1)))
    quote = data.get_security_quote('uid')
    assert quote.estimate_per_piece().amount == D('905.000000001')
    assert quote.currency == 'cny'


def test_cash_iso_identity_does_not_use_pair_quote_currency(reads):
    """CNY/RUB has RUB quote currency but represents CNY cash units."""
    client, data = reads
    client.instruments.currency_by.return_value = sdk.CurrencyResponse(instrument=sdk.Currency(
        uid='uid', iso_currency_name='CNY', currency='rub'))
    assert data.get_cash_currency('uid') == 'cny'
    client.market_data.get_order_book.assert_not_called()


@pytest.mark.parametrize('timestamp', [None, NOW - timedelta(seconds=180, microseconds=1),
                                       NOW - timedelta(seconds=240),
                                       NOW + timedelta(seconds=1, microseconds=1),
                                       NOW + timedelta(seconds=2), NOW.replace(tzinfo=None)])
def test_stale_or_unknown_security_book_rejected(reads, timestamp):
    """Receipt time and last trade time cannot substitute for orderbook_ts."""
    client, data = reads
    client.market_data.get_order_book.return_value.orderbook_ts = timestamp
    with pytest.raises(ValueError):
        data.get_security_quote('uid')


def test_safe_call_preserves_real_security_stale_guard_facts(reads):
    """The live failure's actual adapter traceback survives the neutral setup wrapper."""
    client, data = reads
    stamp = NOW - timedelta(seconds=181, microseconds=602310)
    client.market_data.get_order_book.return_value.orderbook_ts = stamp
    with pytest.raises(SandboxFailure) as caught:
        safe_call(data.get_security_quote, uid='uid')
    assert may_retry(caught.value, 'setup', 'failed')
    client.market_data.get_order_book.assert_called_once_with(instrument_id='uid', depth=1)


@pytest.mark.parametrize('ahead', [timedelta(microseconds=1), timedelta(milliseconds=50),
                                   timedelta(milliseconds=65), timedelta(microseconds=65426),
                                   timedelta(milliseconds=100), timedelta(microseconds=578215),
                                   timedelta(seconds=1)])
def test_security_accepts_bounded_market_clock_skew(reads, ahead):
    """One second inclusive is a market-clock allowance, not a new mark."""
    client, data = reads
    client.market_data.get_order_book.return_value.orderbook_ts = NOW + ahead
    assert data.get_security_quote('uid').estimate_per_piece().amount == D(90)
    assert client.market_data.get_order_book.return_value.orderbook_ts == NOW + ahead
    client.market_data.get_order_book.assert_called_once_with(instrument_id='uid', depth=1)
    client.market_data.get_last_prices.assert_not_called()


def test_security_samples_validation_clock_after_book_response(reads):
    """RPC time cannot consume the permitted clock skew before receipt."""
    client, _ = reads

    def clock():
        client.market_data.get_order_book.assert_called_once_with(instrument_id='uid', depth=1)
        return NOW

    client.market_data.get_order_book.return_value.orderbook_ts = NOW
    assert TInvestSecurityData(client, clock=clock).get_security_quote(
        'uid').estimate_per_piece().amount == D(90)


@pytest.mark.parametrize('field, value', [('bids', []), ('asks', []), ('instrument_uid', 'other')])
def test_bad_book_rejected(reads, field, value):
    """A complete matching two-sided book is required."""
    client, data = reads
    setattr(client.market_data.get_order_book.return_value, field, value)
    with pytest.raises(ValueError):
        data.get_security_quote('uid')


def test_transport_failure_is_safe_and_preserves_cause(reads, caplog):
    """No raw broker message is exposed as the neutral error text."""
    client, data = reads
    error = RequestError(StatusCode.DEADLINE_EXCEEDED, 'private broker details', None)
    client.market_data.get_order_book.side_effect = error
    with pytest.raises(DataAccessError, match='security data read failed') as caught:
        data.get_security_quote('uid')
    assert caught.value.__cause__ is error
    assert 'private' not in str(caught.value)
    full, = [record for record in caplog.records if hasattr(record, 'sdk_details')]
    assert (full.sdk_details, full.exc_info[1]) == (error.details, error)


def test_debug_response_precedes_security_conversion_failure(reads, caplog):
    """Invalid settlement metadata is logged before its validation rejects it."""
    client, data = reads
    response = client.instruments.get_instrument_by.return_value
    response.instrument.currency = None
    with caplog.at_level(logging.DEBUG, logger='tinkoffBot'):
        with pytest.raises(ValueError):
            data.get_security_quote('uid')
    assert any(record.msg == 'SDK response: method=%s response=%s'
               and record.args[1] == repr(response) for record in caplog.records)
    client.market_data.get_order_book.assert_not_called()


@pytest.mark.parametrize('instrument', [None, sdk.Instrument(uid='other')])
def test_missing_or_mismatched_metadata_rejected(reads, instrument):
    """The book cannot repair an unrelated or absent security identity."""
    client, data = reads
    client.instruments.get_instrument_by.return_value.instrument = instrument
    with pytest.raises(ValueError, match='metadata UID'):
        data.get_security_quote('uid')
    client.market_data.get_order_book.assert_not_called()


@pytest.mark.parametrize('field, value', [
    ('currency', 'usd'), ('nominal', None),
    ('nominal', sdk.MoneyValue(currency='usd', units=1000, nano=0)),
    ('aci_value', None), ('aci_value', sdk.MoneyValue(currency='rub', units=5, nano=0)),
])
def test_bond_missing_or_mismatched_native_units_rejected(reads, field, value):
    """Settlement, nominal and ACI never inherit one another's currency or zero."""
    client, data = reads
    client.instruments.get_instrument_by.return_value.instrument.instrument_type = 'bond'
    bond = sdk.Bond(uid='uid', currency='cny',
                    nominal=sdk.MoneyValue(currency='cny', units=1000, nano=0),
                    aci_value=sdk.MoneyValue(currency='cny', units=5, nano=0))
    setattr(bond, field, value)
    client.instruments.bond_by.return_value = sdk.BondResponse(instrument=bond)
    with pytest.raises(ValueError, match='currency mismatch'):
        data.get_security_quote('uid')
    client.market_data.get_order_book.assert_not_called()


def test_unsupported_security_units_rejected(reads):
    """Futures units cannot be treated as money per share."""
    client, data = reads
    client.instruments.get_instrument_by.return_value.instrument.instrument_type = 'futures'
    with pytest.raises(ValueError, match='unsupported security quotation units'):
        data.get_security_quote('uid')
    client.market_data.get_order_book.assert_not_called()


@pytest.mark.parametrize('price', [None, sdk.Quotation(units=-1, nano=0)])
def test_missing_or_negative_book_money_rejected(reads, price):
    """A missing price cannot be replaced by the last trade."""
    client, data = reads
    client.market_data.get_order_book.return_value.bids[0].price = price
    with pytest.raises(ValueError):
        data.get_security_quote('uid')


@pytest.mark.parametrize('quantity', [0, -1, True, '1'])
def test_best_level_quantity_is_a_positive_integer(reads, quantity):
    """Malformed response quantities stay observable after SDK construction."""
    client, data = reads
    client.market_data.get_order_book.return_value.bids[0].quantity = quantity
    with pytest.raises(ValueError, match='positive best level'):
        data.get_security_quote('uid')


def test_separate_security_and_fx_sdk_books_reach_rub_valuation(reads):
    """90 CNY per security times 12 RUB per CNY, independently of broker's 500 RUB."""
    client, security = reads
    client.instruments.currencies.return_value = sdk.CurrenciesResponse(instruments=[
        sdk.Currency(uid='cny-fx', iso_currency_name='CNY', currency='rub', lot=1000,
                     nominal=sdk.MoneyValue(currency='cny', units=10, nano=0),
                     api_trade_available_flag=True, buy_available_flag=True,
                     sell_available_flag=True)])
    security_book = client.market_data.get_order_book.return_value
    fx_book = sdk.GetOrderBookResponse(
        instrument_uid='cny-fx', orderbook_ts=NOW,
        bids=[sdk.Order(price=quotation(110), quantity=1)],
        asks=[sdk.Order(price=quotation(130), quantity=1)])
    client.market_data.get_order_book.side_effect = (
        lambda *, instrument_id, depth: fx_book if instrument_id == 'cny-fx' else security_book)
    fx = build_fx_snapshot(TInvestFxData(client, clock=lambda: NOW), ['cny'], now=NOW)
    value = Valuation(fx, security, clock=lambda: NOW)
    value.begin_pass()
    original = PortfolioEntry('uid', InstrumentType.SHARE, 'rub', D(500), D(2), '')
    entry = value.portfolio(PortfolioSnapshot((original,))).positions[0]
    assert entry.current_price == D(500)
    assert entry.native_price == D(90)
    assert entry.settlement_currency == 'cny'
    assert entry.mark == D(1080)
    assert fx.rate('cny') == D(12)
    assert client.market_data.get_order_book.call_args_list == [
        call(instrument_id='cny-fx', depth=1), call(instrument_id='uid', depth=1)]
    client.market_data.get_last_prices.assert_not_called()
