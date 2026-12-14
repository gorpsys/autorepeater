"""Read SDK state using the unit/availability evidence in docs/execution-adapter.md."""
from dataclasses import replace
from decimal import Decimal
from inspect import unwrap
from itertools import repeat

from t_tech.invest import GetMaxLotsRequest, OrderExecutionReportStatus, RequestError
from t_tech.invest.services import OperationsService

from autorepeater.cash_facts import currency_code
from autorepeater.execution_data import (
    AccountReadiness, ActiveOrder, ExecutionDataError, ExecutionSnapshot, TradeRules,
)
from autorepeater.read_budget import read_deadline, remaining_read_timeout
from autorepeater.logging_config import logger as LOGGER
from autorepeater.money import format_decimal, format_decimal_map
from autorepeater.strategy_data import (
    DataAccessError, InstrumentType, PortfolioEntry, PortfolioSnapshot,
)
from autorepeater.strategy_plan import ZERO, exact_sum
from autorepeater.tinvest_diagnostics import log_get_max_lots_failure
from autorepeater.tinvest_portfolio_presence import (
    PositionFieldPresence, capture_portfolio_presence,
)
from autorepeater.tinvest_requests import call_api
from autorepeater.tinvest_values import (
    KNOWN_OTHER_INSTRUMENT_TYPES, decimal_value, exact_quantity, instrument_type,
)
from autorepeater.tinvest_validation import (
    sdk_bool as _bool, sdk_count as _count, sdk_text as _text,
)

NANO = Decimal('0.000000001')
_SDK_OPERATIONS_SERVICE = unwrap(OperationsService)


def _decimal(value, field, nonnegative=False):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f'{field} must be a finite Decimal')
    if nonnegative and value < 0:
        raise ValueError(f'{field} must be nonnegative')
    return value


def _quotation(value, field):
    return _decimal(decimal_value(value, field), field, nonnegative=True)


def _read(method, **kwargs):
    try:
        return call_api(method, **kwargs)
    except (RequestError, DataAccessError) as error:
        raise ExecutionDataError('execution data read failed') from error


def _money(values, field):
    result = {}
    for index, value in enumerate(values):
        context = f'{field}[{index}]'
        currency = _text(value.currency, f'{context}.currency')
        amount = _quotation(value, context)
        result[currency] = result.get(currency, Decimal(0)) + amount
    return result


def _portfolio_blocked(uid, flag, count):
    uid = _text(uid, 'portfolio UID')
    context = f'portfolio {uid}'
    blocked_flag = _bool(flag, f'{context}.blocked')
    blocked_count = _decimal(count, f'{context}.blocked_lots', nonnegative=True)
    blocked = blocked_flag or blocked_count != 0
    if blocked:
        LOGGER.info('Execution portfolio blocking: uid=%s blocked=%s blocked_lots=%s',
                    uid, blocked_flag, format_decimal(blocked_count))
    return blocked


def _portfolio_state(portfolio):
    budget = Decimal(0)
    quantities, marks, identities = {}, {}, {}
    blocked = False
    for position in portfolio.positions:
        uid = _text(position.uid, 'portfolio UID')
        context = f'portfolio {uid}'
        if position.instrument_type == InstrumentType.FUTURE:
            quantity = _decimal(position.quantity, f'{context}.quantity')
            blocked = _portfolio_blocked(uid, position.blocked, position.blocked_lots) or blocked
            identity = (None, None, position.instrument_type)
            if uid in identities and identities[uid] != identity:
                raise ValueError(f'portfolio {uid}: incompatible duplicate marks/currency/type')
            identities[uid] = identity
            quantities[uid] = exact_sum((quantities.get(uid, ZERO), quantity))
            continue
        _text(position.currency, f'{context}.currency')
        _decimal(position.current_price, f'{context}.current_price')
        price = _decimal(position.mark, f'{context}.mark')
        quantity = _decimal(position.quantity, f'{context}.quantity')
        position_blocked = _portfolio_blocked(uid, position.blocked, position.blocked_lots)
        blocked = blocked or position_blocked
        budget += (price * quantity).quantize(NANO)
        identity = (price, position.currency, position.instrument_type)
        if uid in identities and identities[uid] != identity:
            raise ValueError(f'portfolio {uid}: incompatible duplicate marks/currency/type')
        identities[uid] = identity
        if position.currency != 'rub' and position.rub_price is None:
            raise ValueError(f'portfolio {uid}: valuation currency must be rub without conversion')
        if position.instrument_type != InstrumentType.CURRENCY:
            quantities[uid] = quantities.get(uid, Decimal(0)) + quantity
            marks[uid] = price
    return budget, quantities, marks, blocked


def _positions_blocked(positions):
    blocked_money = _money(positions.blocked, 'blocked')
    blocked = any(amount != 0 for amount in blocked_money.values())
    for currency, amount in blocked_money.items():
        if amount != 0:
            LOGGER.info('Execution money blocking: currency=%s amount=%s',
                        currency, format_decimal(amount))
    for group in ('securities', 'futures', 'options'):
        for item in getattr(positions, group):
            field = f'{group} {item.instrument_uid}'
            count = _count(item.blocked, f'{field}.blocked')
            exchange = (_bool(item.exchange_blocked, f'{field}.exchange_blocked')
                        if group == 'securities' else False)
            blocked = blocked or count != 0 or exchange
            if count != 0 or exchange:
                LOGGER.info('Execution position blocking: group=%s uid=%s blocked=%s '
                            'exchange_blocked=%s', group, item.instrument_uid, count, exchange)
    return blocked


def _active_orders(orders, *, strict=False):
    active = []
    seen = set()
    statuses = {
        OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_NEW: 'NEW',
        OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_PARTIALLYFILL: 'PARTIALLYFILL',
        OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL: 'FILL',
        OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_REJECTED: 'REJECTED',
        OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_CANCELLED: 'CANCELLED',
    }
    for order in orders:
        field = f'order {order.order_id}'
        if (not isinstance(order.execution_report_status, OrderExecutionReportStatus)
                or order.execution_report_status not in statuses):
            raise ValueError(f'{field}.execution_report_status is invalid')
        requested = _count(order.lots_requested, f'{field}.lots_requested')
        executed = _count(order.lots_executed, f'{field}.lots_executed')
        if executed > requested:
            raise ValueError(f'{field}.lots_executed exceeds lots_requested')
        status = statuses[order.execution_report_status]
        if strict:
            _validate_listed_order(order, status, seen)
        if status in ('NEW', 'PARTIALLYFILL'):
            active.append(ActiveOrder(
                _text(order.order_id, 'order_id'), _text(order.instrument_uid, f'{field}.UID'),
                status, requested, executed))
    return tuple(active)


def _validate_listed_order(order, status, seen):
    order_id = _text(order.order_id, 'order ID')
    _text(order.instrument_uid, 'order instrument UID')
    total, filled = order.lots_requested, order.lots_executed
    status_matches = {
        'NEW': filled == 0, 'REJECTED': filled == 0, 'FILL': filled == total,
        'PARTIALLYFILL': 0 < filled < total, 'CANCELLED': filled < total,
    }
    if order_id in seen or not total or not status_matches[status]:
        raise ValueError('incomplete or incompatible broker order list')
    seen.add(order_id)


def _matches_account(response, account_id):
    returned = getattr(response, 'account_id', None)
    return not isinstance(returned, str) or not returned or returned == account_id


def _quantity_entry(raw, uid, kind, presence):
    """Ownership reads require units, including for an instrument with no price mark."""
    if not presence.quantity:
        raise ValueError('portfolio quantity was not transmitted')
    price_currency = getattr(getattr(raw, 'current_price', None), 'currency', '')
    blocked_lots = getattr(raw, 'blocked_lots', None) if presence.blocked_lots else None
    try:
        blocked_lots = exact_quantity(blocked_lots, 'portfolio blocked lots')
    except ValueError:
        blocked_lots = None
    return PortfolioEntry(
        uid, kind, price_currency if isinstance(price_currency, str) else '', ZERO,
        exact_quantity(getattr(raw, 'quantity', None), 'portfolio quantity'), '',
        getattr(raw, 'blocked', None), blocked_lots)


def _quantity_identity(raw, raw_kind, *, cash, configured):
    """Check duplicate trading marks without requiring a money valuation."""
    if configured:
        raw_kind = raw_kind if isinstance(raw_kind, str) else ''
    else:
        raw_kind = _text(raw_kind, 'portfolio instrument type')
    kind = instrument_type(raw_kind)
    if (kind == InstrumentType.OTHER and not configured
            and raw_kind not in KNOWN_OTHER_INSTRUMENT_TYPES):
        raise ValueError('portfolio instrument type is unconfirmed')
    if cash or kind == InstrumentType.FUTURE:
        return kind, None, None, None
    price = getattr(raw, 'current_price', None)
    currency = getattr(price, 'currency', '')
    try:
        mark = exact_quantity(price, 'portfolio current price')
    except ValueError:
        mark = None
    return (kind, raw_kind if kind == InstrumentType.OTHER else None,
            currency.lower() if isinstance(currency, str) else '', mark)


def _quantity_portfolio(response, account_id, position_uid, presence):
    """Validate complete broker rows before applying their wire presence facts."""
    rows = getattr(response, 'positions', None)
    if not _matches_account(response, account_id) or not isinstance(rows, (list, tuple)):
        return PortfolioSnapshot(()), {}, False, ()
    if presence is None:
        presence = repeat(PositionFieldPresence(True, True), len(rows))
    elif len(presence) != len(rows):
        return PortfolioSnapshot(()), {}, False, ()
    return _quantity_entries(zip(rows, presence, strict=True), position_uid)


def _quantity_entries(rows, position_uid):
    """Accept a signed cash error independently of consistent traded holdings."""
    complete = True
    entries, quantities, identities, cash_errors = [], {}, {}, []
    for raw, fields in rows:
        uid = getattr(raw, 'instrument_uid', None)
        raw_kind = getattr(raw, 'instrument_type', None)
        cash = raw_kind == 'currency' and (position_uid is None or uid != position_uid)
        try:
            uid = _text(uid, 'portfolio UID')
            identity = _quantity_identity(raw, raw_kind, cash=cash, configured=uid == position_uid)
            if identities.setdefault(uid, identity) != identity:
                complete = False
            entry = _quantity_entry(raw, uid, identity[0], fields)
        except ValueError:
            if cash:
                cash_errors.append(uid if isinstance(uid, str) and uid else None)
            else:
                complete = False
            continue
        entries.append(entry)
        if not cash:
            quantities[uid] = exact_sum((quantities.get(uid, ZERO), entry.quantity))
    return PortfolioSnapshot(tuple(entries)), quantities, complete, tuple(cash_errors)


def _remaining_positions(positions, account_id, portfolio, quantities, position_uid):
    """A missing or blocked row affects only its own sale availability."""
    if (not _matches_account(positions, account_id)
            or getattr(positions, 'limits_loading_in_progress', None) is not False):
        return {}, {}
    cash = _signed_available_cash(getattr(positions, 'money', None))
    blocked = {entry.uid for entry in portfolio.positions
               if entry.blocked is not False or entry.blocked_lots != ZERO}
    rows_by_uid = {}
    for group in ('securities', 'futures', 'options'):
        rows = getattr(positions, group, None)
        if isinstance(rows, (list, tuple)):
            for row in rows:
                uid = getattr(row, 'instrument_uid', None)
                if isinstance(uid, str) and uid in quantities:
                    rows_by_uid[uid] = None if uid in rows_by_uid else (group, row)
    available = {}
    for uid, quantity in quantities.items():
        if uid not in blocked and quantity > ZERO:
            amount = _free_position(rows_by_uid.get(uid), quantity, uid == position_uid)
            if amount > ZERO:
                available[uid] = amount
    return cash, available


def _signed_available_cash(rows):
    """Retain exact signed broker money, independently from security blocking."""
    if not isinstance(rows, (list, tuple)):
        return {}
    try:
        result = {}
        for row in rows:
            currency = _text(getattr(row, 'currency', None), 'available currency').lower()
            amount = exact_quantity(row, 'available cash')
            result[currency] = exact_sum((result.get(currency, ZERO), amount))
        return result
    except ValueError:
        return {}


def _free_position(record, quantity, is_configured_future):
    if record is None:
        return ZERO
    group, row = record
    count = getattr(row, 'blocked', None)
    if type(count) is not int or count != 0:  # pylint: disable=unidiomatic-typecheck
        return ZERO
    balance = getattr(row, 'balance', None)
    if type(balance) is not int or balance < 0:  # pylint: disable=unidiomatic-typecheck
        return ZERO
    if is_configured_future:
        return quantity if group == 'futures' and balance == quantity else ZERO
    if (group != 'securities' or balance == 0
            or getattr(row, 'exchange_blocked', None) is not False):
        return ZERO
    return quantity


def _trade_lot(value, uid, *, explicit):
    if explicit:
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0
    lot = _count(value, f'instrument {uid}.lot')
    if lot == 0:
        raise ValueError(f'instrument {uid}: lot must be positive')
    return lot


class TInvestExecutionData:
    """Translate fresh reads without strategy decisions or monetary settlement guesses."""

    def __init__(self, client, data):
        self._client = client
        self._data = data

    def get_readiness(self, account_id: str, *, timeout: float) -> AccountReadiness:
        """Read only blockers, sharing one deadline across all SDK calls and retries."""
        _text(account_id, 'account_id')
        try:
            with read_deadline(timeout):
                positions = _read(self._client.operations.get_positions, account_id=account_id)
                loading = _bool(positions.limits_loading_in_progress, 'limits_loading_in_progress')
                positions_blocked = _positions_blocked(positions)
                active = _active_orders(
                    _read(self._client.orders.get_orders, account_id=account_id).orders)
                portfolio = _read(self._client.operations.get_portfolio, account_id=account_id)
                blockers = [_portfolio_blocked(
                    position.instrument_uid, position.blocked,
                    _quotation(position.blocked_lots, 'portfolio blocked_lots'))
                    for position in portfolio.positions]
                remaining_read_timeout()
                return AccountReadiness(loading, any(blockers), positions_blocked, len(active))
        except TimeoutError as error:
            raise ExecutionDataError('readiness read deadline expired') from error

    def get_active_orders(self, account_id):
        """Read and validate the whole order list before any explicit submission."""
        _text(account_id, 'account_id')
        response = _read(self._client.orders.get_orders, account_id=account_id)
        orders = getattr(response, 'orders', None)
        if not isinstance(orders, (list, tuple)):
            raise ValueError('complete broker order list is missing')
        try:
            return _active_orders(orders, strict=True)
        except AttributeError as error:
            raise ValueError('incomplete broker order fields') from error

    # pylint: disable-next=too-many-arguments
    def get_destination(self, account_id, *, valuation=None, explicit_quantities=False,
                        position_uid=None, need_available=False):
        """Read cash-valued or explicit-quantity facts for one destination."""
        _text(account_id, 'account_id')
        if explicit_quantities:
            return self._quantity_destination(account_id, position_uid, need_available)
        return self._cash_destination(account_id, valuation)

    def _cash_destination(self, account_id, valuation):
        portfolio = _read(self._data.get_portfolio, account_id=account_id)
        if valuation is not None:
            portfolio = valuation.portfolio(portfolio)
        budget, quantities, marks, portfolio_blocked = _portfolio_state(portfolio)
        positions = _read(self._client.operations.get_positions, account_id=account_id)
        active = _active_orders(_read(self._client.orders.get_orders, account_id=account_id).orders)
        cash = _money(positions.money, 'money')
        loading = _bool(positions.limits_loading_in_progress, 'limits_loading_in_progress')
        positions_blocked = _positions_blocked(positions)
        ready = AccountReadiness(loading, portfolio_blocked, positions_blocked, len(active)).ready
        LOGGER.info('Execution snapshot: account=%s limits_ready=%s loading=%s '
                    'portfolio_blocked=%s positions_blocked=%s active_orders=%d cash=%s',
                    account_id, ready, loading, portfolio_blocked, positions_blocked,
                    len(active), format_decimal_map(cash))
        for order in active:
            LOGGER.info('Execution active order: order_id=%s uid=%s status=%s '
                        'requested=%d executed=%d', order.order_id, order.uid, order.status,
                        order.lots_requested, order.lots_executed)
        return ExecutionSnapshot(
            portfolio, budget, quantities, marks,
            {currency: amount if ready else Decimal(0) for currency, amount in cash.items()},
            {uid: quantity if ready else Decimal(0) for uid, quantity in quantities.items()},
            active, ready, valuation.fx if valuation is not None else None)

    def _quantity_destination(self, account_id, position_uid, need_available):
        operations = self._client.operations
        with capture_portfolio_presence() as presence:
            response = _read(operations.get_portfolio, account_id=account_id)
        if presence.positions is None and issubclass(type(operations), _SDK_OPERATIONS_SERVICE):
            raise ExecutionDataError('portfolio wire field presence is unavailable')
        portfolio, quantities, complete, cash_errors = _quantity_portfolio(
            response, account_id, position_uid, presence.positions)
        snapshot = ExecutionSnapshot(
            portfolio, ZERO, quantities, {}, {}, {}, (), complete,
            ownership_confirmed=complete, unconfirmed_cash_uids=cash_errors)
        return (self.with_availability(account_id, snapshot, position_uid=position_uid)
                if need_available else snapshot)

    def with_availability(self, account_id, snapshot, *, position_uid=None):
        """Read free lots and cash for the given complete ownership snapshot."""
        _text(account_id, 'account_id')
        if not snapshot.ownership_confirmed:
            return snapshot
        try:
            positions = _read(self._client.operations.get_positions, account_id=account_id)
            cash, available = _remaining_positions(
                positions, account_id, snapshot.portfolio, snapshot.quantities, position_uid)
        except ExecutionDataError:
            LOGGER.info('Explicit-quantity sale availability could not be confirmed')
            cash, available = {}, {}
        return replace(snapshot, available_cash=cash, available_quantities=available)

    def get_trade_rules(self, account_id, uids, *, side=None):
        """Own money and position caps only; BESTPRICE is an explicit permission."""
        _text(account_id, 'account_id')
        if side not in (None, 'BUY', 'SELL'):
            raise ValueError('trade rule side must be BUY or SELL')
        return {uid: self._trade_rule(account_id, uid, side) for uid in dict.fromkeys(uids)}

    def _trade_rule(self, account_id, uid, side):
        _text(uid, 'instrument UID')
        metadata_args = {} if side is None else {'fresh': True}
        info = _read(self._data.get_instrument, uid=uid, **metadata_args)
        if info.uid != uid:
            raise ValueError(f'instrument {uid}: metadata UID mismatch')
        lot = _trade_lot(info.lot, uid, explicit=side is not None)
        currency = _text(info.currency, f'instrument {uid}.currency')
        if side is not None:
            currency = currency_code(currency)
        metadata_api = (info.api_trade_available is True if side is not None else
                        _bool(info.api_trade_available, f'instrument {uid}.api_trade_available'))
        api, bestprice = self._trading_status(uid, allow_unavailable=side is not None)
        caps = (ZERO, 0, 0)
        if side is None:
            caps = self._trade_caps(account_id, uid, currency, side,
                                    (metadata_api, api, bestprice))
        elif lot and metadata_api and api and bestprice:
            if side == 'SELL' and info.sell_available is True:
                try:
                    caps = self._trade_caps(account_id, uid, currency, side,
                                            (metadata_api, api, bestprice))
                except (ExecutionDataError, ValueError):
                    LOGGER.info('Own sell limit not confirmed for instrument %s', uid)
            elif side == 'BUY' and info.instrument_type != InstrumentType.FUTURE:
                caps = self._trade_caps(account_id, uid, currency, side,
                                        (metadata_api, api, bestprice))
        return TradeRules(lot, currency, metadata_api and api, bestprice, *caps,
                          info.instrument_type, info.class_code,
                          side is None or info.buy_available is True,
                          side is None or info.sell_available is True)

    def _trading_status(self, uid, *, allow_unavailable):
        try:
            status = _read(self._client.market_data.get_trading_status, instrument_id=uid)
        except ExecutionDataError:
            if not allow_unavailable:
                raise
            LOGGER.info('Trading status could not be confirmed for instrument %s', uid)
            return False, False
        status_uid = getattr(status, 'instrument_uid', None)
        if allow_unavailable and status_uid in (None, ''):
            LOGGER.info('Trading status has no identity for instrument %s', uid)
            return False, False
        if status_uid != uid:
            raise ValueError(f'instrument {uid}: trading status UID mismatch')
        api = getattr(status, 'api_trade_available_flag', None)
        bestprice = getattr(status, 'bestprice_order_available_flag', None)
        if allow_unavailable:
            return api is True, bestprice is True
        return (_bool(api, f'instrument {uid}.api_trade_available_flag'),
                _bool(bestprice, f'instrument {uid}.bestprice_order_available_flag'))

    # pylint: disable-next=too-many-arguments,too-many-positional-arguments
    def _trade_caps(self, account_id, uid, currency, side, permissions):
        request = GetMaxLotsRequest(account_id=account_id, instrument_id=uid)
        try:
            caps = _read(self._client.orders.get_max_lots, request=request)
        except ExecutionDataError as error:
            metadata_api, api, bestprice = permissions
            if isinstance(error.__cause__, RequestError):
                log_get_max_lots_failure(
                    error.__cause__, instrument_uid=uid,
                    metadata_api_trade_available=metadata_api,
                    status_api_trade_available=api, bestprice_order_available=bestprice)
            raise
        caps_currency = _text(getattr(caps, 'currency', None),
                              f'instrument {uid}.GetMaxLots.currency')
        if caps_currency.lower() != currency.lower():
            raise ValueError(f'instrument {uid}: currency mismatch: '
                             f'GetMaxLots={caps_currency!r}, metadata={currency!r}')
        if side == 'SELL':
            sell = getattr(getattr(caps, 'sell_limits', None), 'sell_max_lots', None)
            return ZERO, 0, _count(sell, f'instrument {uid}.sell_max_lots')
        if (not hasattr(caps.buy_limits, 'buy_money_amount')
                or not hasattr(caps.sell_limits, 'sell_max_lots')):
            raise ValueError(f'instrument {uid}: own limits are missing')
        return (_quotation(caps.buy_limits.buy_money_amount, f'instrument {uid}.buy_money_amount'),
                _count(caps.buy_limits.buy_max_lots, f'instrument {uid}.buy_max_lots'),
                _count(caps.sell_limits.sell_max_lots, f'instrument {uid}.sell_max_lots'))
