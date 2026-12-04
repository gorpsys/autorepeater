# pylint: disable=redefined-outer-name,too-many-arguments,too-many-positional-arguments
# pylint: disable=too-many-locals
"""Real entrypoints and engine with saved composite trees and mocked execution."""
import json
import logging
import sys
from contextlib import nullcontext
from dataclasses import fields, is_dataclass
from decimal import Decimal
from enum import Enum
from test.test_execution_diagnostics import fixture_cloud_records
from test.test_repeater_lifecycle import fixture_clock
from test.test_strategy_contract import EndOfTestStream, pure_plan_target
from test.test_strategy_contract import fixture_launch
from types import TracebackType
from unittest.mock import ANY, Mock, call, patch

import pytest
from t_tech import invest

import handler as cloud
import main as cli
from autorepeater import account_config, composite_config, index_config, strategies
from autorepeater import runner as runner_module
from autorepeater import serverless
from autorepeater.grpc_deadline import UnaryDeadlineInterceptor
from autorepeater.logging_config import LOGGER_NAME, configure_yc_logging
from autorepeater.portfolio import TargetPortfolio
from autorepeater.strategy_contract import AlgorithmDefinition
from autorepeater.strategy_data import (
    DataAccessError, InstrumentInfo, InstrumentMatch, InstrumentType, MoneyBlocking,
    PositionEvent, PriceQuote,
)
from autorepeater.strategy_plan import StrategyContext

__all__ = ['fixture_clock', 'fixture_cloud_records', 'fixture_launch']


@pytest.fixture(name='catalog')
def fixture_catalog(tmp_path, monkeypatch):
    """Actual JSON selectors prepare a tree with repeated and nested algorithms."""
    composites = tmp_path / 'composite'
    indexes = tmp_path / 'index'
    composites.mkdir()
    indexes.mkdir()
    monkeypatch.setenv('COMPOSITE_CONFIG_DIR', str(composites))
    monkeypatch.setenv('INDEX_CONFIG_DIR', str(indexes))
    monkeypatch.setenv('ACCOUNT_CONFIG_PATH', str(tmp_path / 'account.json'))
    (tmp_path / 'account.json').write_text(json.dumps({
        'name': '00123', 'source_account_id': '00123', 'reserve': '0.01',
        'allocation_drift_limit': '0.0092'}), encoding='utf-8')
    (indexes / 'one.json').write_text(json.dumps({
        'allocation_drift_limits': [
            {'budget_from': '0', 'budget_to': None,
             'upper_inclusive': False, 'limit': '0'}],
        'name': 'ONE', 'reserve': '0.03', 'max_lot_weight_error': '0.05',
        'instruments': [{
            'ticker': 'ONE', 'effective_quantity': '1', 'free_float': '1',
            'weight_limit': '1', 'reference_price': '2', 'reference_weight': '100',
            'reference_index_capitalization': '12'}]}), encoding='utf-8')

    def write(name, components):
        path = composites / (name.lower() + '.json')
        path.write_text(json.dumps({'component_drift_limit': '0.20', 'name': name, 'components': [
            {'algoritm': algorithm, 'src': src, 'weight': weight}
            for algorithm, src, weight in components]}), encoding='utf-8')
        return path

    write('BRANCH', [('ACCOUNT', '00123', '0.4'), ('INDEX', 'ONE', '0.2')])
    write('ROOT', [('COMPOSITE', 'BRANCH', '0.5'), ('INDEX', 'ONE', '0.25'),
                   ('INDEPENDENT', 'quote:other', '0.25')])
    return write


@pytest.fixture(name='execution')
def fixture_execution(launch, monkeypatch):
    """Gross destination 100, shared UID held above the combined target."""
    client, data, prepare, create, sdk, adapter = launch
    client.operations.get_portfolio.return_value = invest.PortfolioResponse(positions=[
        invest.PortfolioPosition(instrument_uid=uid, instrument_type=kind,
                                 current_price=invest.MoneyValue(
                                     currency='rub', units=price, nano=0),
                                 quantity=invest.Quotation(units=quantity, nano=0),
                                 blocked=False, blocked_lots=invest.Quotation(0, 0))
        for uid, kind, price, quantity in [('uid', 'share', 2, 40), ('old', 'share', 2, 5),
                                           ('cash', 'currency', 1, 10)]])
    client.instruments.get_instrument_by.side_effect = lambda **params: invest.InstrumentResponse(
        instrument=invest.Instrument(
            uid=params['id'], ticker='ONE', name='One', lot=1,
            trading_status=invest.SecurityTradingStatus.SECURITY_TRADING_STATUS_NORMAL_TRADING))
    client.instruments.find_instrument.side_effect = lambda query: invest.FindInstrumentResponse(
        instruments=[invest.InstrumentShort(uid=query, ticker='ONE', name='One')])
    data.get_last_prices.side_effect = lambda uids: [PriceQuote(uid, Decimal('2'), None)
                                                     for uid in uids]
    for name in ('ALGORITM', 'SRC_ACCOUNT', 'DST_ACCOUNT', 'INVEST_TOKEN', 't_token'):
        monkeypatch.delenv(name, raising=False)
    return client, data, prepare, create, sdk, adapter


def expected_orders(include_buys=True, shared_sale=True):
    """Initial10 RUB fund5 pieces; unknown scoped proceeds cannot fund extra BUY."""
    return [call(instrument_id=uid, quantity=quantity, direction=direction,
                 account_id='dst', order_type=invest.OrderType.ORDER_TYPE_BESTPRICE, order_id=ANY)
            for uid, quantity, direction in [
                ('old', 5, invest.OrderDirection.ORDER_DIRECTION_SELL),
                *([('uid', 5, invest.OrderDirection.ORDER_DIRECTION_SELL)] if shared_sale else []),
                ('other', 5, invest.OrderDirection.ORDER_DIRECTION_BUY),
                *([('other', 7, invest.OrderDirection.ORDER_DIRECTION_BUY)]
                  if include_buys else [])]]


@pytest.mark.parametrize('entrypoint', ['run_sync', 'run', 'cli', 'query', 'environment'])
@pytest.mark.usefixtures('catalog')
def test_nested_tree_launches_through_actual_engine(execution, monkeypatch, entrypoint, caplog):
    """Entry paths share arithmetic and subscribe only in local mode."""
    client, data, prepare, create, sdk, adapter = execution
    monkeypatch.setenv('INVEST_TOKEN', 'test-token')
    monkeypatch.setenv('DST_ACCOUNT', 'dst')
    monkeypatch.setenv('ALGORITM', 'COMPOSITE')
    monkeypatch.setenv('SRC_ACCOUNT', 'ROOT')
    monkeypatch.setattr(sys, 'argv', [
        'main.py', '--algoritm', 'COMPOSITE', '-s', 'ROOT', '-d', 'dst'])
    streaming = entrypoint in ('cli', 'run')
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)

    def invoke():
        if entrypoint == 'cli':
            return cli.main()
        if entrypoint in ('run', 'run_sync'):
            runner = runner_module.Runner(
                'test-token', strategies.prepare_strategy('COMPOSITE', 'ROOT'), 'dst')
            return getattr(runner, entrypoint)()
        query = {'algoritm': 'COMPOSITE', 'src': 'ROOT'} if entrypoint == 'query' else {}
        if entrypoint == 'query':
            monkeypatch.setenv('ALGORITM', 'UNKNOWN')
            monkeypatch.setenv('SRC_ACCOUNT', 'MISSING')
        return cloud.handler({'queryStringParameters': query}, None)

    with pytest.raises(EndOfTestStream) if streaming else nullcontext():
        result = invoke()
    if entrypoint in ('query', 'environment'):
        assert result['body'] == 'Success sync, ROOT dst!'
    # Initial pass, position event, then fresh reconciliation after EOF.
    count = 3 if streaming else 1
    assert client.orders.post_order.call_args_list == expected_orders(include_buys=streaming)
    assert any('Defer scoped purchases' in message for message in caplog.messages)
    assert client.operations.get_positions.call_count >= count
    assert [item for item in data.get_portfolio.call_args_list
            if item.args == ('00123',)] == [call('00123')] * count
    assert data.get_last_prices.call_args_list == [
        call(['uid']), call(['uid']), call(['other'])] * count
    assert data.position_events.call_args_list == (
        [call(('00123', 'dst'))] * 2 if streaming else [])
    prepare.assert_called_once_with('quote:other', ANY)
    create.assert_called_once()
    sdk.assert_called_once_with(token='test-token', target=runner_module.INVEST_GRPC_API,
                                interceptors=[ANY])
    sdk.return_value.__exit__.assert_called_once()
    adapter.assert_called_once_with(client)


@pytest.mark.parametrize('debug', [False, True])
@pytest.mark.usefixtures('catalog')
def test_unified_target_and_debug(execution, debug):
    """Debug computes the same bounded physical intents without any submission."""
    client, data, *_ = execution
    runner = runner_module.Runner('test-token', strategies.prepare_strategy('COMPOSITE', 'ROOT'),
                                  'dst', runner_module.RunnerParams(debug))
    snapshot = runner.strategy.load_snapshot(data)
    assert pure_plan_target(runner.strategy, snapshot, Decimal('100')) == TargetPortfolio(
        {'uid': Decimal('24.90'), 'other': Decimal('12.25')},
        {'uid': Decimal('2'), 'other': Decimal('2')})
    runner.run_sync()
    assert client.orders.post_order.call_args_list == (
        [] if debug else expected_orders(include_buys=False))
    data.position_events.assert_not_called()


@pytest.mark.parametrize('custom_child', [False, True])
def test_loaded_nested_plan_has_no_logging_or_port_effects(catalog, execution, custom_child):
    """A real loaded tree calculates shared ownership without logging or reading again."""
    if not custom_child:
        catalog('ROOT', [('COMPOSITE', 'BRANCH', '0.5'), ('INDEX', 'ONE', '0.25')])
    _, data, *_ = execution
    strategy = strategies.create_strategy(strategies.prepare_strategy('COMPOSITE', 'ROOT'))
    snapshot = strategy.load_snapshot(data)
    position = data.get_portfolio.return_value.positions[0]
    data.reset_mock()
    forbidden_port = AssertionError('a loaded calculation cannot read ports')
    for mocked in ('get_portfolio', 'find_instruments', 'get_instrument',
                   'get_last_prices', 'begin_snapshot', 'position_events'):
        getattr(data, mocked).side_effect = forbidden_port
    forbidden_log = Mock(side_effect=AssertionError('a loaded calculation cannot log'))
    with patch.multiple(logging.Logger, log=forbidden_log, debug=forbidden_log,
                        info=forbidden_log, warning=forbidden_log, error=forbidden_log,
                        exception=forbidden_log, critical=forbidden_log):
        profile = strategy.allocation_profile(snapshot)
        plan = strategy.build_plan(snapshot, StrategyContext(
            (), Decimal('100'), Decimal('12'), False, (position,), profile.prices))
    assert plan.positions == (position,)
    assert sum(child.positions[0].quantity for child in plan.children if child.positions) == (
        position.quantity)
    assert set(plan.target.quantities) == ({'uid', 'other'} if custom_child else {'uid'})
    assert not data.mock_calls
    forbidden_log.assert_not_called()


SOURCE_RECORDS = ('src account', 'uid - 6.0 - RUB - 12.0', 'RUB - 100.0',
                  'total: 12.000000000')
INDEX_SELECTED = 'Selected index instrument: ONE uid=uid class_code=TQBR api_trade_available=True'
SDK_OMITTED_PRICE = invest.GetMaxLotsRequest().price


def entrypoint_records(entrypoint, caplog, cloud_records):
    """Supply the already emitted records while read mocks are still running."""
    if entrypoint == 'query':
        return cloud_records
    return lambda: [{'logger': record.name, 'level': record.levelname,
                     'message': record.getMessage()}
                    for record in caplog.records]


def trace_launch_reads(data, read_records):
    """Verify the ACCOUNT output before each next read in the first INDEX child."""
    original_portfolio = data.get_portfolio.side_effect
    original_search = data.find_instruments.return_value
    boundaries = []

    def portfolio(account_id):
        if account_id == '00123':
            assert read_records()[-1]['message'] == SOURCE_RECORDS[0]
            boundaries.append('source')
        return original_portfolio(account_id)

    def search(ticker):
        assert ticker == 'ONE'
        if boundaries[-1:] == ['source']:
            assert tuple(row['message'] for row in read_records()[-4:]) == SOURCE_RECORDS
            boundaries.append('index')
        return original_search

    data.get_portfolio.side_effect = portfolio
    data.find_instruments.side_effect = search
    return boundaries


def encode_launch_argument(value, sdk_services):
    """Serialize SDK request values by fields so argument changes remain visible."""
    if value is sdk_services:
        encoded = {'fixture': 'sdk_services'}
    elif isinstance(value, UnaryDeadlineInterceptor):
        encoded = {'interceptor': type(value).__name__, 'timeout': value.timeout}
    elif isinstance(value, type) and issubclass(value, BaseException):
        encoded = {'exception_type': value.__qualname__}
    elif isinstance(value, BaseException):
        encoded = {'exception': type(value).__qualname__, 'args': value.args}
    elif isinstance(value, TracebackType):
        encoded = {'traceback': True}
    elif value is SDK_OMITTED_PRICE:
        encoded = {'sdk_field': 'omitted'}
    elif is_dataclass(value):
        encoded = {field.name: getattr(value, field.name) for field in fields(value)}
    elif isinstance(value, Enum):
        encoded = value.name
    else:
        raise TypeError(f'unexpected launch argument type: {type(value).__name__}')
    return encoded


def write_launch_measurement(path, records, journal, orders, result, error, sdk_services):
    """Record the complete stream and calls with each request ID mapped to its order."""
    payload = {
        'records': records, 'result': result, 'error': error,
        'calls': [(item[0], item.args, item.kwargs) for item in journal.mock_calls],
    }
    encoded = json.dumps(payload, default=lambda value: encode_launch_argument(value, sdk_services),
                         indent=2, sort_keys=True)
    ids = [item.kwargs['order_id'] for item in orders]
    assert len(ids) == len(set(ids))
    for index, order_id in enumerate(ids, start=1):
        encoded = encoded.replace(order_id, f'request-{index}')
    path.write_text(encoded + '\n', encoding='utf-8')


def assert_launch_diagnostics(records, entrypoint, passes, fatal):
    """Pin the sequence and levels reused by cloud and CLI for the actual nested tree."""
    cloud_levels = entrypoint == 'query'
    important = 'INFO' if cloud_levels else 'IMPORTANT'
    warning = 'WARN' if cloud_levels else 'WARNING'
    expected = list(zip(SOURCE_RECORDS, (important, 'INFO', 'INFO', important)))
    expected.append((INDEX_SELECTED, 'INFO'))
    ambiguous = 'Ambiguous ownership UID uid:'
    if not fatal:
        expected.extend([(INDEX_SELECTED, 'INFO'), (ambiguous, warning), (ambiguous, warning)])
    selected = []
    for row in records:
        message = row['message']
        if message.startswith(ambiguous):
            message = ambiguous
        if message in (*SOURCE_RECORDS, INDEX_SELECTED, ambiguous):
            selected.append((message, row['level']))
            assert row['logger'] == LOGGER_NAME
    assert selected == expected * passes


def assert_cloud_launch_result(records, result, fatal):
    """Pin the exact machine records and response payload of a single cloud pass."""
    launch = [row['message'] for row in records if row['message'].startswith('Launch:')]
    assert launch == ['Launch: algoritm=COMPOSITE src=ROOT dst=dst']
    outcomes = [row['message'] for row in records if row['message'].startswith('Pass outcome:')]
    if fatal:
        assert not outcomes and result is None
    else:
        assert result == {
            'statusCode': 200,
            'headers': {'Content-Type': 'text/plain', 'X-Execution-Outcome': 'PARTIAL'},
            'isBase64Encoded': False,
            'body': 'Success sync, ROOT dst!',
        }
        assert outcomes == [
            'Pass outcome: state=PARTIAL stage=finished reason=remaining_trade_delta '
            'confirmed_orders=3']


def assert_sdk_lifecycle(journal, sdk, adapter, client, expected_error):
    """Pin client initialization, adaptation and shutdown around the pass calls."""
    sdk.assert_called_once_with(token='test-token', target=runner_module.INVEST_GRPC_API,
                                interceptors=[ANY])
    sdk.return_value.__enter__.assert_called_once_with()
    adapter.assert_called_once_with(client)
    assert [item[0] for item in journal.mock_calls[:3]] == ['sdk', 'sdk().__enter__', 'adapter']
    assert journal.mock_calls[-1][0] == 'sdk().__exit__'
    exit_client = sdk.return_value.__exit__
    if expected_error is None:
        exit_client.assert_called_once_with(None, None, None)
    else:
        exit_client.assert_called_once()
        exc_type, exc, traceback = exit_client.call_args.args
        assert exc_type is expected_error and isinstance(exc, expected_error)
        assert isinstance(traceback, TracebackType)


@pytest.mark.parametrize('entrypoint', ['cli', 'query'])
@pytest.mark.parametrize('fatal', [False, True], ids=['success', 'fatal'])
@pytest.mark.usefixtures('catalog', 'clock')
def test_nested_launch_diagnostic_parity(
        entrypoint, fatal, execution, monkeypatch, caplog, cloud_records, tmp_path):
    """Capture ordered SDK reads, submissions and complete diagnostic records per entry."""
    client, data, _, _, sdk, adapter = execution
    journal = Mock()
    journal.attach_mock(sdk, 'sdk')
    journal.attach_mock(adapter, 'adapter')
    journal.attach_mock(data, 'strategy')
    for name in ('instruments', 'operations', 'orders', 'users', 'market_data'):
        journal.attach_mock(getattr(client, name), name)
    monkeypatch.setenv('INVEST_TOKEN', 'test-token')
    monkeypatch.setenv('DST_ACCOUNT', 'dst')
    monkeypatch.setenv('ALGORITM', 'UNKNOWN')
    monkeypatch.setenv('SRC_ACCOUNT', 'MISSING')
    monkeypatch.setattr(sys, 'argv', [
        'main.py', '--algoritm', 'COMPOSITE', '-s', 'ROOT', '-d', 'dst'])
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    read_records = entrypoint_records(entrypoint, caplog, cloud_records)
    boundaries = trace_launch_reads(data, read_records)
    if fatal:
        data.get_last_prices.return_value = [PriceQuote('unexpected', Decimal('2'), None)]
        data.get_last_prices.side_effect = None

    def invoke():
        if entrypoint == 'cli':
            return cli.main()
        with patch.object(serverless, 'configure_yc_logging', configure_yc_logging):
            return cloud.handler(
                {'queryStringParameters': {'algoritm': 'COMPOSITE', 'src': 'ROOT'}}, None)

    streaming = entrypoint == 'cli'
    result = error = None
    if fatal:
        with pytest.raises(ValueError, match=(
                'unexpected or duplicate index quote UID: unexpected')) as caught:
            invoke()
        error = [type(caught.value).__name__, str(caught.value)]
        data.get_last_prices.assert_called_once_with(['uid'])
        data.position_events.assert_not_called()
    elif streaming:
        with pytest.raises(EndOfTestStream):
            invoke()
    else:
        result = invoke()

    records = read_records()
    passes = 3 if streaming and not fatal else 1
    assert boundaries == ['source', 'index'] * passes
    assert_launch_diagnostics(records, entrypoint, passes, fatal)
    if not fatal:
        assert data.get_last_prices.call_args_list == [
            call(['uid']), call(['uid']), call(['other'])] * passes
    orders = client.orders.post_order.call_args_list
    assert orders == ([] if fatal else expected_orders(include_buys=streaming))
    assert data.position_events.call_args_list == (
        [call(('00123', 'dst'))] * 2 if streaming and not fatal else [])
    expected_error = ValueError if fatal else (EndOfTestStream if streaming else None)
    assert_sdk_lifecycle(journal, sdk, adapter, client, expected_error)
    if not streaming:
        assert_cloud_launch_result(records, result, fatal)
    write_launch_measurement(
        tmp_path / 'c12-parity.json', records, journal, orders, result, error, client)


@pytest.mark.usefixtures('catalog')
def test_nontrading_shared_uid_keeps_goal_but_has_no_order(execution):
    """Trading status is enforced after composition by the existing executor."""
    client, *_ = execution
    status = client.market_data.get_trading_status.side_effect

    def unavailable(instrument_id):
        response = status(instrument_id)
        if instrument_id == 'uid':
            response.bestprice_order_available_flag = False
        return response
    client.market_data.get_trading_status.side_effect = unavailable
    runner_module.Runner('test-token', strategies.prepare_strategy('COMPOSITE', 'ROOT'),
                         'dst').run_sync()
    assert client.orders.post_order.call_args_list == expected_orders(
        include_buys=False, shared_sale=False)


@pytest.mark.parametrize('bad', ['source', 'algorithm', 'config', 'direct', 'indirect'])
@pytest.mark.parametrize('entrypoint', ['cli', 'cloud'])
def test_preparation_failure_precedes_credentials_and_factories(
        catalog, execution, monkeypatch, bad, entrypoint, caplog):  # pylint: disable=too-many-locals
    """A later selected BAD config remains fatal after GOOD issued a foreign warning."""
    client, _, _, _, sdk, _ = execution
    if bad == 'config':
        index_root = index_config._index_paths()[0].parent  # pylint: disable=protected-access
        document = json.loads((index_root / 'one.json').read_text(encoding='utf-8'))
        document.update(name='BAD', reserve='NaN')
        (index_root / 'bad.json').write_text(json.dumps(document), encoding='utf-8')
        refs = [('INDEX', 'ONE', '0.5'), ('INDEX', 'BAD', '0.5')]
        message = 'BAD.*reserve'
    elif bad == 'direct':
        refs, message = [('COMPOSITE', 'ROOT', '1')], 'COMPOSITE/ROOT -> COMPOSITE/ROOT'
    elif bad == 'indirect':
        catalog('BRANCH', [('COMPOSITE', 'ROOT', '1')])
        refs = [('COMPOSITE', 'BRANCH', '1')]
        message = 'COMPOSITE/ROOT -> COMPOSITE/BRANCH -> COMPOSITE/ROOT'
    else:
        refs = [('ACCOUNT', '00123', '0.5'),
                ('ACCOUNT' if bad == 'source' else 'MISSING', 'bad', '0.5')]
        message = 'unsupported src' if bad == 'source' else 'unsupported algoritm'
    catalog('ROOT', refs)
    factories = []
    for name, definition in list(strategies.ALGORITHMS.items()):
        factory = Mock(wraps=definition.create)
        factories.append(factory)
        monkeypatch.setitem(strategies.ALGORITHMS, name,
                            AlgorithmDefinition(definition.prepare_source, factory))
    monkeypatch.setattr(sys, 'argv', ['main.py', '--algoritm', 'COMPOSITE', '-s', 'ROOT'])
    with patch('autorepeater.serverless.get_param',
               side_effect=AssertionError('credentials read')), \
            patch.object(cli, 'os') as environment:
        with pytest.raises(ValueError, match=message):
            if entrypoint == 'cli':
                cli.main()
            else:
                cloud.handler({'queryStringParameters': {
                    'algoritm': 'COMPOSITE', 'src': 'ROOT'}}, None)
        assert environment.mock_calls == []
    if bad == 'config':
        assert any('bad.json' in message and 'reserve' in message for message in caplog.messages)
    for factory in factories:
        factory.assert_not_called()
    sdk.assert_not_called()
    assert client.mock_calls == []


def test_invalid_child_contract_before_client(catalog, execution):
    """A saved child factory returning a damaged contract cannot enter the SDK."""
    client, _, _, _, sdk, _ = execution
    catalog('ROOT', [('ACCOUNT', '00123', '0.5'), ('BROKEN', 'opaque', '0.5')])
    strategies.register_algorithm('BROKEN', AlgorithmDefinition(lambda src, context: src,
                                                                lambda prepared: object()))
    prepared = strategies.prepare_strategy('COMPOSITE', 'ROOT')
    with pytest.raises(TypeError, match='load_snapshot'):
        runner_module.Runner('test-token', prepared, 'dst').run_sync()
    sdk.assert_not_called()
    assert client.mock_calls == []


@pytest.mark.parametrize('failure', ['empty', 'index_empty', 'data', 'transport', 'target'])
@pytest.mark.usefixtures('catalog')
def test_partial_failure_never_submits_and_next_sync_succeeds(execution, failure, caplog):
    """Successful prior children do not expose a partial portfolio to execution."""
    caplog.set_level(logging.INFO, logger=LOGGER_NAME)
    client, data, *_ = execution
    runner = runner_module.Runner(
        'test-token', strategies.prepare_strategy('COMPOSITE', 'ROOT'), 'dst')
    child = runner.strategy.children[-1]
    if failure == 'empty':
        override = patch.object(child, 'build_target',
                                return_value=TargetPortfolio({}, {}, 'no holdings'))
    elif failure == 'index_empty':
        override = patch.object(data, 'get_last_prices', side_effect=lambda uids: [
            PriceQuote(uid, Decimal('1000'), None) for uid in uids])
    elif failure == 'target':
        override = patch.object(child, 'build_target',
                                return_value=TargetPortfolio({'bad': Decimal('1')}, {}))
    else:
        error = ValueError('bad quote') if failure == 'data' else DataAccessError('unavailable')
        override = patch.object(child, 'load_snapshot', side_effect=error)
    with override:
        with pytest.raises(DataAccessError if failure == 'transport' else ValueError):
            runner.run_sync()
        if failure in ('empty', 'index_empty'):
            assert any(record.levelno == logging.ERROR for record in caplog.records)
        client.orders.post_order.assert_not_called()
        client.instruments.get_instrument_by.assert_not_called()
    runner.run_sync()
    assert client.orders.post_order.call_args_list == expected_orders(include_buys=False)
    assert any('Defer scoped purchases' in message for message in caplog.messages)
    data.position_events.assert_not_called()


@pytest.mark.parametrize('failure', ['end', 'open', 'read', 'recalc', 'execution'])
@pytest.mark.usefixtures('catalog')
def test_single_stream_recovery_uses_same_tree(execution, failure):
    """All children consume one stream; transport recovery performs a fresh whole sync."""
    client, data, prepare, create, *_ = execution
    ready = PositionEvent(True, 'dst', (), (MoneyBlocking(Decimal('0')),), 'ready')

    def failed_read():
        yield PositionEvent(False, '', (), (), 'ping')
        raise DataAccessError('read failed')

    first = {'end': iter(()), 'open': DataAccessError('open failed'), 'read': failed_read(),
             'recalc': iter((ready,)), 'execution': iter((ready,))}[failure]
    data.position_events.side_effect = [first, iter((ready,)), EndOfTestStream()]
    if failure == 'recalc':
        read = data.get_last_prices.side_effect
        count = 0

        def prices(uids):
            nonlocal count
            count += 1
            if count == 4:
                raise DataAccessError('recalculation failed')
            return read(uids)

        data.get_last_prices.side_effect = prices
    elif failure == 'execution':
        from grpc import StatusCode  # pylint: disable=import-outside-toplevel
        fill = client.orders.post_order.side_effect
        attempts = 0

        def fail_once(**params):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise invest.RequestError(StatusCode.UNAVAILABLE, 'post failed', ())
            return fill(**params)
        client.orders.post_order.side_effect = fail_once
    runner = runner_module.Runner(
        'test-token', strategies.prepare_strategy('COMPOSITE', 'ROOT'), 'dst')
    with pytest.raises(EndOfTestStream):
        runner.run()
    assert data.position_events.call_args_list == [call(('00123', 'dst'))] * 3
    assert client.orders.post_order.call_args_list == (
        expected_orders()[:1] + expected_orders()
        if failure == 'execution' else expected_orders())
    assert [item for item in data.get_portfolio.call_args_list
            if item.args == ('00123',)] == [call('00123')] * (
        5 if failure in ('recalc', 'execution') else 4)
    prepare.assert_called_once()
    create.assert_called_once()


def test_prepared_tree_is_fixed_with_one_prepare_and_factory_per_occurrence(
        catalog, execution, monkeypatch):
    """Changing every selected document and registry cannot affect a saved launch."""
    _, data, *_ = execution
    catalog('ROOT', [('COMPOSITE', 'BRANCH', '0.5'), ('COMPOSITE', 'BRANCH', '0.5')])
    calls = {}
    for name in ('COMPOSITE', 'ACCOUNT', 'INDEX'):
        definition = strategies.ALGORITHMS[name]
        prepare, factory = Mock(wraps=definition.prepare_source), Mock(wraps=definition.create)
        calls[name] = prepare, factory
        monkeypatch.setitem(strategies.ALGORITHMS, name, AlgorithmDefinition(prepare, factory))
    with patch.object(composite_config, 'read_composite_document',
                      wraps=composite_config.read_composite_document) as composites, \
            patch.object(index_config, 'read_index_document',
                         wraps=index_config.read_index_document) as indexes, \
            patch('autorepeater.account_strategy.select_account_config',
                  wraps=account_config.select_account_config) as accounts:
        prepared = strategies.prepare_strategy('COMPOSITE', 'ROOT')
    assert composites.call_count == 6  # Two catalog files for each of three occurrences.
    assert indexes.call_count == 2
    assert accounts.call_count == 2
    for name, expected in [('COMPOSITE', ['ROOT', 'BRANCH', 'BRANCH']),
                           ('ACCOUNT', ['00123', '00123']), ('INDEX', ['ONE', 'ONE'])]:
        prepare, factory = calls[name]
        assert prepare.call_args_list == [call(src, ANY) for src in expected]
        factory.assert_not_called()
    catalog('ROOT', [('COMPOSITE', 'ROOT', '1')])
    catalog('BRANCH', [('MISSING', 'bad', '1')])
    index_path = index_config._index_paths()[0]  # pylint: disable=protected-access
    document = json.loads(index_path.read_text(encoding='utf-8'))
    document['reserve'] = '0.8'
    index_path.write_text(json.dumps(document), encoding='utf-8')
    account_path = index_path.parent.parent / 'account.json'
    account_path.write_text('{"reserve":"0.9"}', encoding='utf-8')
    monkeypatch.setattr(strategies, 'ALGORITHMS', {})
    with patch('builtins.open', side_effect=AssertionError('config reread')), \
            patch('pathlib.Path.open', side_effect=AssertionError('config reread')):
        runner = runner_module.Runner('test-token', prepared, 'dst')
        target = pure_plan_target(
            runner.strategy, runner.strategy.load_snapshot(data), Decimal('100'))
        assert target == (
            TargetPortfolio({'uid': Decimal('25.80')}, {'uid': Decimal('2')}))
        for _ in range(2):
            runner.run_sync()
        assert runner.strategy.event_accounts('dst') == ('00123', 'dst')
        assert runner.strategy.should_rebalance(
            PositionEvent(False, '', (), (), 'ping'), 'dst') is False
    for name, count in [('COMPOSITE', 3), ('ACCOUNT', 2), ('INDEX', 2)]:
        assert calls[name][0].call_count == calls[name][1].call_count == count
    assert runner.strategy.children[0] is not runner.strategy.children[1]
    assert runner.strategy.children[0].children[0] is not runner.strategy.children[1].children[0]
    data.position_events.assert_not_called()


@pytest.mark.parametrize('event', [None, {'queryStringParameters': {}},
                                   {'queryStringParameters': {'algoritm': 'COMPOSITE'}}])
def test_builtin_balanced_default_runs_actual_engine(execution, monkeypatch, event):
    """The root deployed handler uses built-in JSON and real target/order calculations."""
    client, data, _, _, sdk, _ = execution
    monkeypatch.setenv('INVEST_TOKEN', 'test-token')
    monkeypatch.setenv('DST_ACCOUNT', 'dst')
    client.operations.get_portfolio.return_value = invest.PortfolioResponse(positions=[
        invest.PortfolioPosition(
            instrument_uid='cash', instrument_type='currency',
            current_price=invest.MoneyValue(currency='rub', units=1, nano=0),
            quantity=invest.Quotation(units=100000, nano=0),
            blocked=False, blocked_lots=invest.Quotation(0, 0))])

    def info(ticker):
        kind = InstrumentType.ETF if ticker in ('OBLG', 'GOLD') else InstrumentType.SHARE
        return InstrumentInfo('uid-' + ticker, ticker, ticker, kind,
                              'TQTF' if kind == InstrumentType.ETF else 'TQBR', 1, 'rub', True)

    def find(query):
        instrument = info(query)
        return [InstrumentMatch(instrument.uid, query, query, instrument.instrument_type,
                                instrument.class_code)]

    data.find_instruments.side_effect = find
    data.get_instrument.side_effect = lambda uid: info(uid.removeprefix('uid-'))
    data.get_last_prices.side_effect = lambda uids: [PriceQuote(uid, Decimal('10'), None)
                                                     for uid in uids]
    result = cloud.handler(event, None)
    assert result['body'] == 'Success sync, BALANCED dst!'
    orders_sent = client.orders.post_order.call_args_list
    sent = {item.kwargs['instrument_id']: item.kwargs['quantity'] for item in orders_sent}
    assert sent['uid-OBLG'] == 2092
    assert sent['uid-GOLD'] == 1046
    assert len(sent) == len(orders_sent) and len(sent) > 2
    assert sum(sent.values()) * 10 <= Decimal('100000')
    assert all(item.kwargs['account_id'] == 'dst' and item.kwargs['direction'] == (
        invest.OrderDirection.ORDER_DIRECTION_BUY) for item in orders_sent)
    assert data.get_instrument.call_count >= 46
    assert data.get_last_prices.call_count == 3
    assert all(item.kwargs.get('account_id') == 'dst' for item in data.get_portfolio.call_args_list)
    data.position_events.assert_not_called()
    assert client.operations.get_portfolio.call_count >= 1
    sdk.assert_called_once_with(token='test-token', target=runner_module.INVEST_GRPC_API,
                                interceptors=[ANY])
