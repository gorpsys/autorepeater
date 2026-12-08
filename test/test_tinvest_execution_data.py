"""Execution reads use documented own limits, never estimated sale proceeds."""
import inspect
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from decimal import Decimal
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, call, create_autospec, patch

import pytest
from grpc import StatusCode
from t_tech.invest import schemas as sdk
from t_tech.invest import RequestError
from t_tech.invest.logging import Metadata
from t_tech.invest.services import MarketDataService, OperationsService, OrdersService

from autorepeater import grpc_deadline, tinvest_execution_data, tinvest_fx_data, tinvest_requests
from autorepeater.execution_data import AccountReadiness, ExecutionDataError, TradeRules
from autorepeater.strategy_data import (
    DataAccessError, InstrumentInfo, InstrumentType, PortfolioEntry,
    PortfolioSnapshot, StrategyData,
)
from autorepeater.tinvest_execution_data import TInvestExecutionData
from autorepeater.tinvest_strategy_data import TInvestStrategyData
from .test_tinvest_fx_data import caps_failures, fx_sdk_reads

D = Decimal


def money(value=0, currency='rub'):
    """Construct explicit native currency values."""
    return sdk.MoneyValue(currency=currency, units=value, nano=0)


def entry(uid='uid', quantity='20', price='5', currency='rub'):
    """Neutral portfolio uses pieces and per-piece prices."""
    return PortfolioEntry(uid, InstrumentType.SHARE, currency, D(price), D(quantity),
                          '', False, D(0))


@pytest.fixture(name='reads')
def fixture_reads():
    """Use unwrapped SDK service specs without a Client or network."""
    client = Mock(spec_set=['operations', 'orders', 'market_data'])
    for name, service in [('operations', OperationsService), ('orders', OrdersService),
                          ('market_data', MarketDataService)]:
        setattr(client, name, create_autospec(inspect.unwrap(service), instance=True,
                                              spec_set=True))
    data = create_autospec(StrategyData, instance=True, spec_set=True)
    data.get_portfolio.return_value = PortfolioSnapshot((entry(),))
    data.get_instrument.return_value = InstrumentInfo(
        'uid', 'T', 'Name', InstrumentType.SHARE, 'ANY', 10, 'rub', True)
    client.operations.get_positions.return_value = sdk.PositionsResponse(
        money=[money(120)], blocked=[money(0)], securities=[], futures=[], options=[],
        limits_loading_in_progress=False)
    client.orders.get_orders.return_value = sdk.GetOrdersResponse(orders=[])
    client.orders.get_max_lots.__name__ = 'get_max_lots'
    client.orders.get_max_lots.return_value = sdk.GetMaxLotsResponse(
        currency='rub', buy_limits=sdk.BuyLimitsView(
            buy_money_amount=sdk.Quotation(units=75, nano=500000000),
            buy_max_lots=1, buy_max_market_lots=1000),
        sell_limits=sdk.SellLimitsView(sell_max_lots=2),
        buy_margin_limits=sdk.BuyLimitsView(buy_max_lots=9000),
        sell_margin_limits=sdk.SellLimitsView(sell_max_lots=9000))
    client.market_data.get_trading_status.return_value = sdk.GetTradingStatusResponse(
        instrument_uid='uid', api_trade_available_flag=True,
        bestprice_order_available_flag=True,
        trading_status=sdk.SecurityTradingStatus.SECURITY_TRADING_STATUS_UNSPECIFIED,
        market_order_available_flag=False, limit_order_available_flag=False)
    return client, data, TInvestExecutionData(client, data)


@pytest.fixture(name='readiness_reads')
def fixture_readiness_reads(reads):
    """Raw blocking facts match the neutral portfolio used for full reads."""
    client, _, _ = reads
    client.operations.get_portfolio.return_value = sdk.PortfolioResponse(positions=[
        sdk.PortfolioPosition(instrument_uid='uid', blocked=False,
                              blocked_lots=sdk.Quotation(units=0, nano=0))])
    return reads


@pytest.mark.parametrize('guard', [
    'none', 'loading', 'money', 'security', 'exchange', 'future', 'option',
    'portfolio_flag', 'portfolio_number', 'new', 'partial', 'fill', 'rejected', 'cancelled'])
def test_readiness_matches_full_snapshot_blockers(readiness_reads, guard):
    """Both paths share blocker and active-order semantics, with exactly three reads."""
    client, data, adapter = readiness_reads
    positions = client.operations.get_positions.return_value
    if guard == 'loading':
        positions.limits_loading_in_progress = True
    elif guard == 'money':
        positions.blocked = [money(1, 'usd')]
    elif guard in ('security', 'exchange'):
        positions.securities = [sdk.PositionsSecurities(
            instrument_uid='uid', blocked=int(guard == 'security'),
            exchange_blocked=guard == 'exchange')]
    elif guard in ('future', 'option'):
        group, constructor = (('futures', sdk.PositionsFutures) if guard == 'future'
                              else ('options', sdk.PositionsOptions))
        setattr(positions, group, [constructor(instrument_uid='uid', blocked=1)])
    elif guard.startswith('portfolio'):
        raw = client.operations.get_portfolio.return_value.positions[0]
        raw.blocked = guard == 'portfolio_flag'
        raw.blocked_lots.nano = int(guard == 'portfolio_number')
        data.get_portfolio.return_value = PortfolioSnapshot((replace(
            entry(), blocked=raw.blocked, blocked_lots=D(raw.blocked_lots.nano) / 10**9),))
    elif guard != 'none':
        status = {'new': 'NEW', 'partial': 'PARTIALLYFILL', 'fill': 'FILL',
                  'rejected': 'REJECTED', 'cancelled': 'CANCELLED'}[guard]
        client.orders.get_orders.return_value.orders = [sdk.OrderState(
            order_id='order', instrument_uid='uid', execution_report_status=getattr(
                sdk.OrderExecutionReportStatus, 'EXECUTION_REPORT_STATUS_' + status),
            lots_requested=2, lots_executed=1)]
    result = adapter.get_readiness('account', timeout=1)
    assert result == AccountReadiness(
        guard == 'loading', guard.startswith('portfolio'),
        guard in ('money', 'security', 'exchange', 'future', 'option'),
        int(guard in ('new', 'partial')))
    assert client.mock_calls == [
        call.operations.get_positions(account_id='account'),
        call.orders.get_orders(account_id='account'),
        call.operations.get_portfolio(account_id='account')]
    assert data.mock_calls == []
    assert result.ready is adapter.get_destination('account').limits_ready


def test_readiness_ignores_valuation_cash_and_strategy_sources(readiness_reads):
    """Foreign and unpriced holdings require only explicit blocking evidence."""
    client, data, adapter = readiness_reads
    client.operations.get_positions.return_value.money = [money(-5, 'usd')]
    client.operations.get_portfolio.return_value.positions = [SimpleNamespace(
        instrument_uid='foreign', blocked=False, blocked_lots=sdk.Quotation(units=0, nano=0),
        current_price=None, quantity=None, currency='usd')]
    data.get_portfolio.side_effect = AssertionError('no valuation or source reads')
    assert adapter.get_readiness('account', timeout=1).ready
    assert data.mock_calls == []
    client.market_data.get_last_prices.assert_not_called()
    client.market_data.get_trading_status.assert_not_called()
    client.orders.get_max_lots.assert_not_called()
    client.orders.post_order.assert_not_called()
    client.orders.cancel_order.assert_not_called()


@pytest.mark.parametrize('field,value', [
    ('blocked', None), ('blocked', 0), ('blocked_lots', None),
    ('blocked_lots', sdk.Quotation(units=-1, nano=0)),
    ('blocked_lots', SimpleNamespace(units=True, nano=0)),
    ('blocked_lots', SimpleNamespace(units=0, nano='NaN')),
    ('instrument_uid', ''),
])
def test_readiness_rejects_invalid_portfolio_blockers(readiness_reads, field, value):
    """Malformed blocker evidence remains an error even when loading is true."""
    client, _, adapter = readiness_reads
    client.operations.get_positions.return_value.limits_loading_in_progress = True
    setattr(client.operations.get_portfolio.return_value.positions[0], field, value)
    with pytest.raises(ValueError):
        adapter.get_readiness('account', timeout=1)


@pytest.mark.parametrize('state', ['loading', 'money', 'currency', 'security', 'exchange',
                                   'future', 'option'])
def test_readiness_rejects_invalid_positions_blockers(readiness_reads, state):
    """No malformed flag or numeric blocker can be interpreted as clear."""
    client, _, adapter = readiness_reads
    positions = client.operations.get_positions.return_value
    if state == 'loading':
        positions.limits_loading_in_progress = 0
    elif state == 'money':
        positions.blocked[0].units = True
    elif state == 'currency':
        positions.blocked[0].currency = ''
    elif state in ('security', 'exchange'):
        positions.securities = [sdk.PositionsSecurities(
            instrument_uid='uid', blocked=True if state == 'security' else 0,
            exchange_blocked=0 if state == 'exchange' else False)]
    else:
        group, constructor = (('futures', sdk.PositionsFutures) if state == 'future'
                              else ('options', sdk.PositionsOptions))
        setattr(positions, group, [constructor(instrument_uid='uid', blocked=-1)])
    with pytest.raises(ValueError):
        adapter.get_readiness('account', timeout=1)


@pytest.mark.parametrize('operation', ['positions', 'orders', 'portfolio'])
def test_readiness_transport_cause_and_scope_cleanup(readiness_reads, operation):
    """A transport error keeps its actual cause and cannot leak the read budget."""
    client, _, adapter = readiness_reads
    method = {'positions': client.operations.get_positions, 'orders': client.orders.get_orders,
              'portfolio': client.operations.get_portfolio}[operation]
    error = RequestError(StatusCode.UNAVAILABLE, 'synthetic failure', ())
    method.side_effect = error
    with pytest.raises(ExecutionDataError) as raised:
        adapter.get_readiness('account', timeout=1)
    assert raised.value.__cause__ is error
    assert grpc_deadline.remaining_read_timeout() is None
    method.assert_called_once_with(account_id='account')


@pytest.mark.parametrize('timeout', [None, True, 0, -1, float('nan'), float('inf'), '1'])
def test_readiness_invalid_timeout_makes_no_reads(readiness_reads, timeout):
    """A probe requires a positive finite shared budget before any SDK access."""
    client, data, adapter = readiness_reads
    with pytest.raises(ValueError, match='timeout'):
        adapter.get_readiness('account', timeout=timeout)
    assert client.mock_calls == data.mock_calls == []


@pytest.mark.parametrize('completed', [0, 1, 2, 3])
def test_readiness_deadline_between_reads(readiness_reads, monkeypatch, completed):
    """Exhaustion before, between or after reads yields a local timeout cause."""
    client, _, adapter = readiness_reads
    now = [0.0]
    methods = [client.operations.get_positions, client.orders.get_orders,
               client.operations.get_portfolio]
    monkeypatch.setattr(grpc_deadline, 'monotonic', lambda: now[0])
    if completed:
        method = methods[completed - 1]
        response = method.return_value

        def finish(**_kwargs):
            now[0] = 1.0
            return response

        method.side_effect = finish
    else:
        ticks = iter((0.0, 1.0))
        monkeypatch.setattr(grpc_deadline, 'monotonic', lambda: next(ticks))
    with pytest.raises(ExecutionDataError, match='^readiness read deadline expired$') as raised:
        adapter.get_readiness('account', timeout=1)
    assert isinstance(raised.value.__cause__, TimeoutError)
    assert str(raised.value.__cause__) == 'SDK read deadline expired'
    assert raised.value.__cause__.__cause__ is None
    assert [method.call_count for method in methods] == [int(i < completed) for i in range(3)]
    assert grpc_deadline.remaining_read_timeout() is None


def test_readiness_quota_uses_one_budget_and_preserves_last_cause(readiness_reads, monkeypatch):
    """Quota waits consume the probe budget and never start an expired retry."""
    client, _, adapter = readiness_reads
    now, waits = [0.0], []

    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(grpc_deadline, 'monotonic', lambda: now[0])
    monkeypatch.setattr(tinvest_requests.time, 'sleep', sleep)
    first = RequestError(StatusCode.RESOURCE_EXHAUSTED, 'first', ())
    last = RequestError(StatusCode.RESOURCE_EXHAUSTED, 'last', ())
    client.operations.get_positions.side_effect = [
        first, client.operations.get_positions.return_value]
    client.orders.get_orders.side_effect = last
    with pytest.raises(ExecutionDataError, match='^readiness read deadline expired$') as raised:
        adapter.get_readiness('account', timeout=12)
    assert isinstance(raised.value.__cause__, TimeoutError)
    assert raised.value.__cause__.__cause__ is last
    assert waits == [10, 2]
    assert client.operations.get_positions.call_count == 2
    client.orders.get_orders.assert_called_once_with(account_id='account')
    client.operations.get_portfolio.assert_not_called()
    assert grpc_deadline.remaining_read_timeout() is None


def test_readiness_success_keeps_one_budget_for_all_reads(readiness_reads, monkeypatch):
    """Successful RPCs consume the same scope and every probe starts fresh."""
    client, _, adapter = readiness_reads
    now, remaining = [0.0], []
    monkeypatch.setattr(grpc_deadline, 'monotonic', lambda: now[0])

    def timed(response, **_kwargs):
        remaining.append(grpc_deadline.remaining_read_timeout())
        now[0] += 1
        return response

    for method in (client.operations.get_positions, client.orders.get_orders,
                   client.operations.get_portfolio):
        method.side_effect = (
            lambda response=method.return_value, **kwargs: timed(response, **kwargs))
    assert adapter.get_readiness('account', timeout=4).ready
    assert adapter.get_readiness('account', timeout=4).ready
    assert remaining == [4, 3, 2, 4, 3, 2]
    assert grpc_deadline.remaining_read_timeout() is None


def test_budget_keeps_nano_per_position_and_duplicate_pieces(reads):
    """Cash availability does not inflate B or change per-position rounding."""
    client, data, adapter = reads
    data.get_portfolio.return_value = PortfolioSnapshot((
        entry(quantity='0.5', price='0.000000001'),
        entry(quantity='0.5', price='0.000000001'),
        PortfolioEntry('cash', InstrumentType.CURRENCY, 'rub', D(1), D(120), '', False, D(0)),
    ))
    result = adapter.get_destination('account')
    assert result.budget == D(120)
    assert result.quantities == {'uid': D(1)}
    assert result.marks == {'uid': D('0.000000001')}
    assert result.available_quantities == result.quantities
    assert result.available_cash == {'rub': D(120)}
    assert result.limits_ready
    data.get_portfolio.assert_called_once_with('account')
    client.operations.get_positions.assert_called_once_with(account_id='account')
    client.orders.get_orders.assert_called_once_with(account_id='account')
    client.orders.get_max_lots.assert_not_called()


@pytest.mark.parametrize('kind', [InstrumentType.SHARE, InstrumentType.CURRENCY])
def test_nonrub_valuation_rejected_before_availability_reads(reads, kind):
    """The valuation currency must match B; unsupported holdings cannot disappear."""
    client, data, adapter = reads
    data.get_portfolio.return_value = PortfolioSnapshot((
        entry('rub-stock', quantity='1000', price='1'),
        replace(entry('foreign', quantity='1', price='100', currency='usd'),
                instrument_type=kind)))
    with pytest.raises(ValueError, match='foreign.*valuation.*rub'):
        adapter.get_destination('account')
    assert client.mock_calls == []


def test_usd_instrument_with_rub_valuation_keeps_full_budget(reads):
    """Portfolio current_price.currency is independent of native trading currency."""
    _, data, adapter = reads
    data.get_instrument.return_value = replace(data.get_instrument.return_value, currency='usd')
    result = adapter.get_destination('account')
    assert result.budget == D(100)
    assert result.quantities == {'uid': D(20)}
    data.get_instrument.assert_not_called()


@pytest.mark.parametrize('change', [{'current_price': D(6)}, {'currency': 'usd'},
                                    {'instrument_type': InstrumentType.ETF}])
def test_incompatible_duplicate_is_rejected(reads, change):
    """Duplicate aggregation cannot silently choose a mark or currency."""
    _, data, adapter = reads
    data.get_portfolio.return_value = PortfolioSnapshot((entry(), replace(entry(), **change)))
    with pytest.raises(ValueError, match='uid.*incompatible'):
        adapter.get_destination('account')


@pytest.mark.parametrize('guard', [
    'loading', 'money', 'security', 'exchange', 'future', 'option',
    'portfolio_flag', 'portfolio_number', 'new', 'partial'])
def test_any_blocking_disables_availability(reads, guard, caplog):
    """No balance units or money-minus-blocked arithmetic is needed."""
    client, data, adapter = reads
    caplog.set_level('INFO', logger='tinkoffBot')
    positions = client.operations.get_positions.return_value
    if guard == 'loading':
        positions.limits_loading_in_progress = True
    elif guard == 'money':
        positions.blocked = [money(25)]
    elif guard in ('security', 'exchange'):
        positions.securities = [sdk.PositionsSecurities(
            instrument_uid='uid', blocked=3 if guard == 'security' else 0,
            balance=999999, exchange_blocked=guard == 'exchange')]
    elif guard == 'future':
        positions.futures = [sdk.PositionsFutures(instrument_uid='future', blocked=1)]
    elif guard == 'option':
        positions.options = [sdk.PositionsOptions(instrument_uid='option', blocked=1)]
    elif guard.startswith('portfolio'):
        data.get_portfolio.return_value = PortfolioSnapshot((replace(
            entry(), blocked=guard == 'portfolio_flag',
            blocked_lots=D(1) if guard == 'portfolio_number' else D(0)),))
    else:
        status = (sdk.OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_NEW if guard == 'new'
                  else sdk.OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_PARTIALLYFILL)
        client.orders.get_orders.return_value.orders = [sdk.OrderState(
            order_id='order', instrument_uid='uid', execution_report_status=status,
            lots_requested=2, lots_executed=0 if guard == 'new' else 1)]
    result = adapter.get_destination('account')
    assert not result.limits_ready
    assert result.available_cash == {'rub': D(0)}
    assert result.available_quantities == {'uid': D(0)}
    assert result.budget == D(100)
    assert 'limits_ready=False' in caplog.text
    explanations = {
        'loading': 'loading=True',
        'money': 'currency=rub amount=25',
        'security': 'group=securities uid=uid blocked=3 exchange_blocked=False',
        'exchange': 'group=securities uid=uid blocked=0 exchange_blocked=True',
        'future': 'group=futures uid=future blocked=1',
        'option': 'group=options uid=option blocked=1',
        'portfolio_flag': 'uid=uid blocked=True blocked_lots=0',
        'portfolio_number': 'uid=uid blocked=False blocked_lots=1',
        'new': 'order_id=order uid=uid status=NEW requested=2 executed=0',
        'partial': 'order_id=order uid=uid status=PARTIALLYFILL requested=2 executed=1',
    }
    assert explanations[guard] in caplog.text
    assert all(record.levelname == 'INFO' for record in caplog.records)


def test_native_own_caps_not_market_or_margin_and_no_lot_multiplication(reads, caplog):
    """BESTPRICE permission and own caps are separate from market flags."""
    client, data, adapter = reads
    rules = adapter.get_trade_rules('account', ['uid', 'uid'])['uid']
    assert (rules.lot, rules.currency) == (10, 'rub')
    assert (rules.buy_money_amount, rules.buy_max_lots, rules.sell_max_lots) == (D('75.5'), 1, 2)
    assert rules.api_trade_available and rules.bestprice_order_available
    request = client.orders.get_max_lots.call_args.kwargs['request']
    assert isinstance(request, sdk.GetMaxLotsRequest)
    assert (request.account_id, request.instrument_id) == ('account', 'uid')
    client.orders.get_max_lots.assert_called_once()
    data.get_instrument.assert_called_once_with('uid')
    client.market_data.get_trading_status.assert_called_once_with(instrument_id='uid')
    assert adapter.get_trade_rules('other', []) == {}
    assert caps_failures(caplog) == []


@dataclass(frozen=True)
class CapsRead:
    """Bind each SDK fixture to its ordinary adapter entry point."""

    client: Mock
    module: ModuleType
    metadata_rpc: Mock
    get_rules: Callable[[str], TradeRules]
    buy_money_amount: Decimal


@pytest.fixture(name='caps_read', params=['security', 'fx'])
def fixture_caps_read(request, reads):
    """Use the real SDK request types and both adapters' existing service specs."""

    def prepare(*, uid='uid', metadata_api=True):
        if request.param == 'security':
            client, data, adapter = reads
            data.get_instrument.return_value = replace(
                data.get_instrument.return_value, uid=uid, api_trade_available=metadata_api)
            case = CapsRead(client, tinvest_execution_data, data.get_instrument,
                            lambda account: adapter.get_trade_rules(account, [uid])[uid], D('75.5'))
        else:
            client, adapter = fx_sdk_reads()
            metadata_rpc = client.instruments.currencies
            instruments = metadata_rpc.return_value.instruments
            instruments[0] = replace(instruments[0], uid=uid, api_trade_available_flag=metadata_api)
            pair = adapter.list_pairs()[0]
            case = CapsRead(client, tinvest_fx_data, metadata_rpc,
                            lambda account: adapter.get_trade_rules(account, pair),
                            D('24200.000000001'))
        client.market_data.get_trading_status.return_value.instrument_uid = uid
        return case

    return prepare


def _assert_sdk_attempt(record, error):
    assert (record.api_method, record.grpc_status, record.sdk_details, record.sdk_metadata) == (
        'get_max_lots', error.code.name, error.details, str(error.metadata))
    assert record.tracking_id == error.metadata.tracking_id
    assert record.exc_info[1] is error
    assert record.exc_info[2] is not None
    assert 'Traceback (most recent call last)' in logging.Formatter().format(record)


@pytest.mark.parametrize('disabled', [
    'metadata_api_trade_available', 'status_api_trade_available', 'bestprice_order_available',
])
def test_caps_failure_records_independent_permissions(caps_read, caplog, disabled):
    """Broker limits are requested even with an individual permission disabled."""
    permissions = dict.fromkeys(
        ('metadata_api_trade_available', 'status_api_trade_available', 'bestprice_order_available'),
        True)
    permissions[disabled] = False
    case = caps_read(metadata_api=permissions['metadata_api_trade_available'])
    status = case.client.market_data.get_trading_status.return_value
    status.api_trade_available_flag = permissions['status_api_trade_available']
    status.bestprice_order_available_flag = permissions['bestprice_order_available']
    metadata = Metadata('server-tracking', '300', 7, 123456, 'server metadata')
    error = RequestError(StatusCode.INTERNAL, '70001', metadata)
    account = 'account-private-limits-marker'
    rpc = case.client.orders.get_max_lots
    rpc.side_effect = error
    reason = ('FX data read failed' if case.module is tinvest_fx_data
              else 'execution data read failed')

    with pytest.raises(ExecutionDataError, match=f'^{reason}$') as caught:
        case.get_rules(account)

    assert caught.value.__cause__ is error
    rpc.assert_called_once()
    request = rpc.call_args.kwargs['request']
    assert isinstance(request, sdk.GetMaxLotsRequest)
    assert (request.account_id, request.instrument_id) == (account, 'uid')
    record, = caps_failures(caplog)
    assert record.levelno == logging.ERROR
    assert {key: value for key, value in vars(record).items()
            if key not in vars(logging.makeLogRecord({})) and key != 'message'} == {
        'event': 'get_max_lots_failed', 'api_method': 'get_max_lots', 'instrument_uid': 'uid',
        'grpc_status': 'INTERNAL', 'tracking_id': 'server-tracking', **permissions,
    }
    assert record.metadata_api_trade_available is permissions['metadata_api_trade_available']
    assert record.status_api_trade_available is permissions['status_api_trade_available']
    assert record.bestprice_order_available is permissions['bestprice_order_available']
    assert 'method=get_max_lots instrument_uid=uid' in record.getMessage()
    assert 'grpc_status=INTERNAL' in record.getMessage()
    assert all(f'{key}={value}' in record.getMessage() for key, value in permissions.items())
    assert account not in caplog.text
    assert 'GetMaxLotsRequest' not in record.getMessage()
    detail, = [event for event in caplog.records if hasattr(event, 'sdk_details')]
    _assert_sdk_attempt(detail, error)
    assert detail.tracking_id == record.tracking_id


@pytest.mark.parametrize('metadata', [
    None, *[Metadata(value, None, None, None, None) for value in (None, '', 'tracking\nline', 42)],
])
def test_caps_failure_omits_unsafe_tracking(caps_read, caplog, metadata):
    """An INTERNAL rejection includes only a usable tracking ID in its context."""
    case = caps_read()
    error = RequestError(StatusCode.INTERNAL, '70001', metadata)
    case.client.orders.get_max_lots.side_effect = error

    with pytest.raises(ExecutionDataError) as caught:
        case.get_rules('account')

    assert caught.value.__cause__ is error
    record, = caps_failures(caplog)
    assert record.grpc_status == 'INTERNAL'
    assert not hasattr(record, 'tracking_id')
    detail, = [event for event in caplog.records if hasattr(event, 'sdk_details')]
    assert detail.sdk_metadata == str(metadata)
    if metadata is None or metadata.tracking_id is None:
        assert not hasattr(detail, 'tracking_id')
    else:
        assert detail.tracking_id == metadata.tracking_id


@pytest.mark.parametrize(('uid', 'status', 'expected'), [
    ('uid!', StatusCode.INTERNAL, ('invalid', 'INTERNAL', 'INTERNAL')),
    ('uid', 'non-enum-status', ('uid', 'UNKNOWN', 'non-enum-status')),
])
def test_caps_failure_normalizes_context(caps_read, caplog, uid, status, expected):
    """A malformed UID or non-enum status is normalized independently of tracking."""
    case = caps_read(uid=uid)
    metadata = Metadata('server-tracking', None, None, None, None)
    error = RequestError(status, '70001', metadata)
    case.client.orders.get_max_lots.side_effect = error

    with pytest.raises(ExecutionDataError) as caught:
        case.get_rules('account')

    assert caught.value.__cause__ is error
    record, = caps_failures(caplog)
    detail, = [event for event in caplog.records if hasattr(event, 'sdk_details')]
    assert (record.instrument_uid, record.grpc_status, detail.grpc_status) == expected
    assert f'instrument_uid={record.instrument_uid} ' in record.getMessage()
    assert 'uid!' not in record.getMessage()
    assert detail.tracking_id == record.tracking_id == metadata.tracking_id


@pytest.mark.parametrize('fails', [False, True])
def test_caps_quota_retry_uses_terminal_context(caps_read, caplog, monkeypatch, fails):
    """Only a final rejection supplies context after the quota wait."""
    case = caps_read()
    waits = []
    monkeypatch.setattr(tinvest_requests.time, 'sleep', waits.append)
    quota = RequestError(StatusCode.RESOURCE_EXHAUSTED, 'quota',
                         Metadata('quota-tracking', None, None, None, None))
    terminal = RequestError(StatusCode.INTERNAL, '70001',
                            Metadata('terminal-tracking', None, None, None, None))
    rpc = case.client.orders.get_max_lots
    rpc.side_effect = [quota, terminal if fails else rpc.return_value]

    if fails:
        with pytest.raises(ExecutionDataError) as caught:
            case.get_rules('account')
        assert caught.value.__cause__ is terminal
        record, = caps_failures(caplog)
        assert (record.grpc_status, record.tracking_id) == ('INTERNAL', 'terminal-tracking')
    else:
        assert case.get_rules('account').buy_money_amount == case.buy_money_amount
        assert caps_failures(caplog) == []

    assert waits == [10]
    request = rpc.call_args_list[0].kwargs['request']
    assert rpc.call_args_list == [call(request=request)] * 2
    assert rpc.call_args_list[1].kwargs['request'] is request
    case.metadata_rpc.assert_called_once()
    case.client.market_data.get_trading_status.assert_called_once_with(instrument_id='uid')
    assert len(case.client.mock_calls) == (4 if case.module is tinvest_fx_data else 3)
    details = [event for event in caplog.records if hasattr(event, 'sdk_details')]
    for detail, error in zip(details, [quota, terminal] if fails else [quota], strict=True):
        _assert_sdk_attempt(detail, error)


@pytest.mark.parametrize('error_type,cause_type,status', [
    (ExecutionDataError, RequestError, StatusCode.INTERNAL),
    (ExecutionDataError, DataAccessError, None),
    (TimeoutError, RequestError, StatusCode.RESOURCE_EXHAUSTED),
    (RuntimeError, None, None),
])
def test_caps_read_boundary_preserves_error_identity(
        caps_read, caplog, error_type, cause_type, status):
    """Both adapters preserve the existing error and its cause."""
    case = caps_read()
    module_read = case.module._read  # pylint: disable=protected-access
    if cause_type is RequestError:
        cause = cause_type(status, '70001', None)
    else:
        cause = cause_type('other failure') if cause_type is not None else None
    error = error_type('read failed')
    error.__cause__ = cause

    def read(method, **kwargs):
        if method is case.client.orders.get_max_lots:
            raise error
        return module_read(method, **kwargs)

    with patch.object(case.module, '_read', autospec=True, side_effect=read):
        with pytest.raises(error_type) as caught:
            case.get_rules('account')

    assert caught.value is error
    assert caught.value.__cause__ is cause
    expected = int(error_type is ExecutionDataError and cause_type is RequestError)
    assert len(caps_failures(caplog)) == expected


@pytest.mark.parametrize('currency', ['RUB', 'Rub', 'rUb'])
def test_cap_currency_case_does_not_change_native_own_limits(reads, currency):
    """Equivalent currency codes must not block trading or change monetary units."""
    client, _, adapter = reads
    client.orders.get_max_lots.return_value.currency = currency
    rules = adapter.get_trade_rules('account', ['uid'])['uid']
    assert rules.currency == 'rub'
    assert (rules.buy_money_amount, rules.buy_max_lots, rules.sell_max_lots) == (D('75.5'), 1, 2)


def test_cap_currency_mismatch_reports_both_native_codes(reads):
    """Different currencies remain an error with evidence for cloud diagnostics."""
    client, _, adapter = reads
    client.orders.get_max_lots.return_value.currency = 'USD'
    mismatch = "uid: currency mismatch.*GetMaxLots='USD'.*metadata='rub'"
    with pytest.raises(ValueError, match=mismatch):
        adapter.get_trade_rules('account', ['uid'])
    client.orders.post_order.assert_not_called()


@pytest.mark.parametrize('field', ['api_trade_available_flag', 'bestprice_order_available_flag'])
def test_false_permission_is_preserved(reads, field):
    """Current API and BESTPRICE flags gate independently of board enums."""
    client, _, adapter = reads
    setattr(client.market_data.get_trading_status.return_value, field, False)
    rules = adapter.get_trade_rules('account', ['uid'])['uid']
    assert not (rules.api_trade_available and rules.bestprice_order_available)


@pytest.mark.parametrize('value', [None, True, -1, D('NaN'), D('Infinity'), 'broken'])
@pytest.mark.parametrize('field', ['buy_max_lots', 'sell_max_lots'])
def test_invalid_caps(reads, field, value):
    """Missing or noninteger lot caps cannot be treated as unlimited."""
    client, _, adapter = reads
    response = client.orders.get_max_lots.return_value
    setattr(response.buy_limits if field.startswith('buy') else response.sell_limits,
            field, value)
    with pytest.raises(ValueError, match=field):
        adapter.get_trade_rules('account', ['uid'])


@pytest.mark.parametrize('value', [None, True, 'NaN', 'Infinity', 'broken'])
def test_invalid_native_money(reads, value):
    """The explicit availability quotation is validated before use."""
    client, _, adapter = reads
    client.orders.get_max_lots.return_value.buy_limits.buy_money_amount.units = value
    with pytest.raises(ValueError, match='buy_money_amount'):
        adapter.get_trade_rules('account', ['uid'])


@pytest.mark.parametrize('operation', [
    'positions', 'orders', 'status', 'caps', 'portfolio', 'metadata',
])
def test_transport_errors_preserve_cause_without_retry(reads, operation, caplog):
    """A neutral error does not conceal transport failure or resend anything."""
    client, data, adapter = reads
    error = RequestError(StatusCode.UNAVAILABLE, 'synthetic failure', ())
    targets = {'positions': client.operations.get_positions, 'orders': client.orders.get_orders,
               'status': client.market_data.get_trading_status, 'caps': client.orders.get_max_lots,
               'portfolio': data.get_portfolio, 'metadata': data.get_instrument}
    if operation in ('portfolio', 'metadata'):
        error = DataAccessError('translated failure')
    targets[operation].side_effect = error
    with pytest.raises(ExecutionDataError) as raised:
        if operation in ('positions', 'orders', 'portfolio'):
            adapter.get_destination('account')
        else:
            adapter.get_trade_rules('account', ['uid'])
    assert raised.value.__cause__ is error
    assert targets[operation].call_count == 1
    if operation != 'caps':
        assert caps_failures(caplog) == []
    client.orders.post_order.assert_not_called()
    full = [record for record in caplog.records if hasattr(record, 'sdk_details')]
    if isinstance(error, RequestError):
        assert len(full) == 1
        assert full[0].sdk_details == error.details
        assert full[0].exc_info[1] is error
    else:
        assert full == []


def test_debug_response_precedes_execution_conversion_failure(reads, caplog):
    """Malformed real broker data is logged before the original conversion error."""
    client, _, adapter = reads
    response = client.operations.get_positions.return_value
    response.money = None
    with caplog.at_level(logging.DEBUG, logger='tinkoffBot'):
        with pytest.raises(TypeError):
            adapter.get_destination('account')
    assert any(record.msg == 'SDK response: method=%s response=%s'
               and record.args[1] == repr(response) for record in caplog.records)
    client.orders.post_order.assert_not_called()


def test_sdk_portfolio_translation_retains_blocking_and_pieces(reads):
    """Destination uses the existing translator; blocked balance is not a quantity."""
    client, _, _ = reads
    client.operations.get_portfolio.return_value = sdk.PortfolioResponse(positions=[
        sdk.PortfolioPosition(instrument_uid='uid', instrument_type='share',
                              quantity=sdk.Quotation(units=23, nano=500000000),
                              current_price=money(5), blocked=True,
                              blocked_lots=sdk.Quotation(units=1, nano=0))])
    result = TInvestExecutionData(client, TInvestStrategyData(client)).get_destination('account')
    assert result.quantities == {'uid': D('23.5')}
    assert result.budget == D('117.5')
    assert not result.limits_ready


def test_blocking_boolean_is_not_numeric(reads):
    """A bool masquerading as an integer blocked count is malformed data."""
    client, _, adapter = reads
    client.operations.get_positions.return_value.securities = [
        SimpleNamespace(instrument_uid='uid', blocked=True, exchange_blocked=False)]
    with pytest.raises(ValueError, match='blocked'):
        adapter.get_destination('account')


@pytest.mark.parametrize('field, value', [
    ('uid', ''), ('currency', ' '), ('quantity', D('NaN')), ('quantity', True),
    ('current_price', D('Infinity')), ('blocked', None), ('blocked', 1),
    ('blocked_lots', None), ('blocked_lots', D(-1)),
])
def test_invalid_neutral_portfolio_fields(reads, field, value):
    """Malformed destination data is rejected before any trading path."""
    _, data, adapter = reads
    data.get_portfolio.return_value = PortfolioSnapshot((replace(entry(), **{field: value}),))
    with pytest.raises(ValueError, match=field if field != 'uid' else 'UID'):
        adapter.get_destination('account')


@pytest.mark.parametrize('field, value', [
    ('uid', 'wrong'), ('lot', 0), ('lot', True), ('lot', -1), ('currency', None),
    ('api_trade_available', None), ('api_trade_available', 1),
])
def test_invalid_metadata(reads, field, value):
    """Metadata must match the requested UID and have a usable lot/currency."""
    _, data, adapter = reads
    data.get_instrument.return_value = replace(data.get_instrument.return_value, **{field: value})
    with pytest.raises(ValueError, match='UID' if field == 'uid' else field):
        adapter.get_trade_rules('account', ['uid'])


@pytest.mark.parametrize('field, value', [
    ('instrument_uid', 'wrong'), ('api_trade_available_flag', None),
    ('api_trade_available_flag', 1), ('bestprice_order_available_flag', None),
    ('bestprice_order_available_flag', 'yes'),
])
def test_invalid_status_fields(reads, field, value):
    """Fresh permission fields cannot be inferred from another order type."""
    client, _, adapter = reads
    setattr(client.market_data.get_trading_status.return_value, field, value)
    with pytest.raises(ValueError, match='UID' if field == 'instrument_uid' else field):
        adapter.get_trade_rules('account', ['uid'])


@pytest.mark.parametrize('field, value', [
    ('currency', 'usd'), ('currency', ''), ('currency', None),
    ('buy_limits', None), ('sell_limits', None),
])
def test_invalid_cap_currency_or_missing_own_limits(reads, caplog, field, value):
    """A currency mismatch or absent own limits cannot fall back to margin limits."""
    client, _, adapter = reads
    setattr(client.orders.get_max_lots.return_value, field, value)
    with pytest.raises(ValueError, match='currency' if field == 'currency' else 'own limits'):
        adapter.get_trade_rules('account', ['uid'])
    assert caps_failures(caplog) == []


@pytest.mark.parametrize('value', [None, sdk.Quotation(units=-1, nano=0),
                                   SimpleNamespace(units=0, nano=True),
                                   SimpleNamespace(nano=0), True])
def test_missing_negative_or_bool_availability(reads, value):
    """Available cash is nonnegative and all quotation components are numeric."""
    client, _, adapter = reads
    client.orders.get_max_lots.return_value.buy_limits.buy_money_amount = value
    with pytest.raises(ValueError, match='buy_money_amount'):
        adapter.get_trade_rules('account', ['uid'])


@pytest.mark.parametrize('units,nano,expected', [
    (1, -1, D('0.999999999')), (0, 1000000000, D(1)),
    (0, 1, D('0.000000001')), (0, 999999999, D('0.999999999')),
])
def test_availability_keeps_legacy_nonnegative_conversion(reads, units, nano, expected):
    """Moving the converter does not impose MoneyAmount's sign/range restrictions."""
    client, _, adapter = reads
    client.orders.get_max_lots.return_value.buy_limits.buy_money_amount = sdk.Quotation(
        units=units, nano=nano)
    rules = adapter.get_trade_rules('account', ['uid'])
    assert rules['uid'].buy_money_amount == expected


def test_negative_availability_keeps_exact_error_without_cause(reads):
    """Execution still rejects negative totals after the shared signed conversion."""
    client, _, adapter = reads
    client.orders.get_max_lots.return_value.buy_limits.buy_money_amount = sdk.Quotation(
        units=0, nano=-1)
    with pytest.raises(ValueError) as caught:
        adapter.get_trade_rules('account', ['uid'])
    assert str(caught.value) == 'instrument uid.buy_money_amount must be nonnegative'
    assert caught.value.__cause__ is None


@pytest.mark.parametrize('state', ['money_currency', 'money_missing', 'money_nan', 'blocked_bool',
                                   'loading_bool', 'exchange_bool'])
def test_invalid_positions_fields(reads, state):
    """Even when loading, malformed numeric and flag values remain errors."""
    client, _, adapter = reads
    positions = client.operations.get_positions.return_value
    if state == 'money_currency':
        positions.money[0].currency = ''
    elif state == 'money_missing':
        positions.money[0].units = None
    elif state == 'money_nan':
        positions.money[0].nano = 'NaN'
    elif state == 'blocked_bool':
        positions.blocked[0].units = True
    elif state == 'loading_bool':
        positions.limits_loading_in_progress = 0
    else:
        positions.securities = [sdk.PositionsSecurities(
            instrument_uid='uid', blocked=0, exchange_blocked=1)]
    with pytest.raises(ValueError):
        adapter.get_destination('account')


@pytest.mark.parametrize('field, value', [
    ('execution_report_status', sdk.OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_UNSPECIFIED),
    ('execution_report_status', True), ('lots_requested', None), ('lots_executed', 3),
    ('order_id', ''), ('instrument_uid', ''),
])
@pytest.mark.parametrize('method', ['get_destination', 'get_readiness'])
def test_invalid_active_orders(readiness_reads, field, value, method):
    """An unknown status or impossible fill count cannot permit trading."""
    client, _, adapter = readiness_reads
    order = sdk.OrderState(order_id='order', instrument_uid='uid',
                           execution_report_status=(
                              sdk.OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_NEW),
                           lots_requested=2, lots_executed=0)
    setattr(order, field, value)
    client.orders.get_orders.return_value.orders = [order]
    with pytest.raises(ValueError):
        getattr(adapter, method)('account', **({'timeout': 1} if method == 'get_readiness' else {}))


def test_multicurrency_fresh_cash_zero_caps_and_terminal_orders(reads):
    """Fresh observations, not cached or estimated proceeds, determine availability."""
    client, data, adapter = reads
    positions = client.operations.get_positions.return_value
    positions.money = [money(120), money(2, 'usd'), money(1, 'usd')]
    positions.blocked = [money(0, 'usd')]
    positions.securities = [sdk.PositionsSecurities(
        instrument_uid='uid', blocked=0, balance=999999, exchange_blocked=False)]
    positions.futures = [sdk.PositionsFutures(instrument_uid='future', blocked=0)]
    positions.options = [sdk.PositionsOptions(instrument_uid='option', blocked=0)]
    client.orders.get_orders.return_value.orders = [
        sdk.OrderState(order_id='closed', execution_report_status=status,
                       lots_requested=2, lots_executed=2)
        for status in (sdk.OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL,
                       sdk.OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_REJECTED,
                       sdk.OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_CANCELLED)]
    first = adapter.get_destination('account')
    assert first.available_cash == {'rub': D(120), 'usd': D(3)}
    assert first.available_quantities == {'uid': D(20)}
    assert first.active_orders == () and first.limits_ready
    positions.money = [money(7)]
    second = adapter.get_destination('account')
    assert second.available_cash == {'rub': D(7)}
    assert second.budget == first.budget == D(100)
    assert data.get_portfolio.call_count == 2
    assert client.operations.get_positions.call_count == 2
    assert client.orders.get_orders.call_count == 2
    caps = client.orders.get_max_lots.return_value
    caps.buy_limits.buy_money_amount = sdk.Quotation(units=0, nano=0)
    caps.buy_limits.buy_max_lots = caps.sell_limits.sell_max_lots = 0
    data.get_instrument.return_value = replace(data.get_instrument.return_value,
                                               api_trade_available=False)
    rules = adapter.get_trade_rules('account', ['uid'])['uid']
    assert (rules.buy_money_amount, rules.buy_max_lots, rules.sell_max_lots) == (D(0), 0, 0)
    assert not rules.api_trade_available


@pytest.mark.parametrize('account', [None, '', 'a b', True])
@pytest.mark.parametrize('method', ['get_destination', 'get_trade_rules', 'get_readiness'])
def test_account_is_required(reads, account, method):
    """Account-dependent caps cannot be loaded without a valid account."""
    client, data, adapter = reads
    with pytest.raises(ValueError, match='account_id'):
        if method == 'get_trade_rules':
            adapter.get_trade_rules(account, [])
        elif method == 'get_readiness':
            adapter.get_readiness(account, timeout=1)
        else:
            adapter.get_destination(account)
    assert client.mock_calls == []
    assert data.mock_calls == []


def test_invalid_uid_and_programming_error_are_not_masked(reads):
    """Only recognized transport failures are translated."""
    _, data, adapter = reads
    with pytest.raises(ValueError, match='UID'):
        adapter.get_trade_rules('account', [''])
    data.get_portfolio.side_effect = RuntimeError('bug')
    with pytest.raises(RuntimeError, match='bug'):
        adapter.get_destination('account')


def test_sdk_missing_blocking_is_neutral_but_not_trade_ready(reads):
    """An unset SDK sentinel cannot escape as a neutral field or authorize a trade."""
    client, _, _ = reads
    client.operations.get_portfolio.return_value = sdk.PortfolioResponse(positions=[
        sdk.PortfolioPosition(instrument_uid='uid', instrument_type='share',
                              quantity=sdk.Quotation(units=1, nano=0), current_price=money(5))])
    data = TInvestStrategyData(client)
    snapshot = data.get_portfolio('account')
    assert snapshot.positions[0].blocked is None
    assert snapshot.positions[0].blocked_lots is None
    with pytest.raises(ValueError, match='blocked'):
        TInvestExecutionData(client, data).get_destination('account')
