"""Read SDK state using the unit/availability evidence in docs/execution-adapter.md."""
from decimal import Decimal

from t_tech.invest import GetMaxLotsRequest, OrderExecutionReportStatus, RequestError

from autorepeater.execution_data import (
    AccountReadiness, ActiveOrder, ExecutionDataError, ExecutionSnapshot, TradeRules,
)
from autorepeater.grpc_deadline import read_deadline, remaining_read_timeout
from autorepeater.logging_config import logger as LOGGER
from autorepeater.money import format_decimal, format_decimal_map
from autorepeater.strategy_data import DataAccessError, InstrumentType
from autorepeater.tinvest_diagnostics import log_get_max_lots_failure
from autorepeater.tinvest_requests import call_api
from autorepeater.tinvest_values import decimal_value
from autorepeater.tinvest_validation import (
    sdk_bool as _bool, sdk_count as _count, sdk_text as _text,
)

NANO = Decimal('0.000000001')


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


def _active_orders(orders):
    active = []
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
        if status in ('NEW', 'PARTIALLYFILL'):
            active.append(ActiveOrder(
                _text(order.order_id, 'order_id'), _text(order.instrument_uid, f'{field}.UID'),
                status, requested, executed))
    return tuple(active)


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

    def get_destination(self, account_id, *, valuation=None):
        """Keep full valuation; advertise no availability in any blocked state."""
        _text(account_id, 'account_id')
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

    def get_trade_rules(self, account_id, uids):
        """Own money and position caps only; BESTPRICE is an explicit permission."""
        _text(account_id, 'account_id')
        result = {}
        for uid in dict.fromkeys(uids):
            _text(uid, 'instrument UID')
            info = _read(self._data.get_instrument, uid=uid)
            if info.uid != uid:
                raise ValueError(f'instrument {uid}: metadata UID mismatch')
            lot = _count(info.lot, f'instrument {uid}.lot')
            if lot == 0:
                raise ValueError(f'instrument {uid}.lot must be positive')
            currency = _text(info.currency, f'instrument {uid}.currency')
            metadata_api = _bool(info.api_trade_available,
                                 f'instrument {uid}.api_trade_available')
            status = _read(self._client.market_data.get_trading_status, instrument_id=uid)
            if status.instrument_uid != uid:
                raise ValueError(f'instrument {uid}: trading status UID mismatch')
            api = _bool(status.api_trade_available_flag,
                        f'instrument {uid}.api_trade_available_flag')
            bestprice = _bool(status.bestprice_order_available_flag,
                              f'instrument {uid}.bestprice_order_available_flag')
            try:
                caps = _read(self._client.orders.get_max_lots,
                             request=GetMaxLotsRequest(account_id=account_id, instrument_id=uid))
            except ExecutionDataError as error:
                if isinstance(error.__cause__, RequestError):
                    log_get_max_lots_failure(
                        error.__cause__, instrument_uid=uid,
                        metadata_api_trade_available=metadata_api,
                        status_api_trade_available=api, bestprice_order_available=bestprice)
                raise
            caps_currency = _text(caps.currency, f'instrument {uid}.GetMaxLots.currency')
            if caps_currency.lower() != currency.lower():
                raise ValueError(f'instrument {uid}: currency mismatch: '
                                 f'GetMaxLots={caps_currency!r}, metadata={currency!r}')
            if (not hasattr(caps.buy_limits, 'buy_money_amount')
                    or not hasattr(caps.sell_limits, 'sell_max_lots')):
                raise ValueError(f'instrument {uid}: own limits are missing')
            result[uid] = TradeRules(
                lot, currency, metadata_api and api, bestprice,
                _quotation(caps.buy_limits.buy_money_amount, f'instrument {uid}.buy_money_amount'),
                _count(caps.buy_limits.buy_max_lots, f'instrument {uid}.buy_max_lots'),
                _count(caps.sell_limits.sell_max_lots, f'instrument {uid}.sell_max_lots'))
        return result
