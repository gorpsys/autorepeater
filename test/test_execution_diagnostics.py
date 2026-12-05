# pylint: disable=too-many-arguments,too-many-positional-arguments
"""Execution diagnostics distinguish incomplete selection from skipped trading."""
from decimal import Decimal
from dataclasses import replace
import json
import logging
import subprocess
import sys
from test.test_autorepeater import client_tinvest
from test.test_account_currency import position as portfolio_position
from test.test_index_instrument_selection import instrument, selection_case
from test.test_order_execution import receipt
from test.test_repeater_lifecycle import fixture_case, fixture_clock
from test.test_runtime_policy import fixture_runtime
from test.test_strategy_contract import EndOfTestStream, fixture_launch
from test.test_order_plan import destination, leaf, rules
from textwrap import indent
from unittest.mock import call, create_autospec, patch

import pytest
from grpc import StatusCode
from t_tech.invest import RequestError
from t_tech.invest.logging import Metadata

from autorepeater import (
    logging_config, order_plan, purchase_plan, reporting, runner as runner_module,
    serverless, strategies,
)
from autorepeater.logging_config import LOGGER_NAME
from autorepeater.portfolio import TargetPortfolio
from autorepeater.index_strategy import INDEX_DIAGNOSTICS, IndexStrategy
from autorepeater.strategy_data import (
    DataAccessError, InstrumentType, PortfolioEntry, PortfolioSnapshot, PositionEvent,
)
from autorepeater.strategy_plan import AllocationProfile
from autorepeater.execution import (
    ExecutionOutcome, ExecutionReceipt, ExecutionState, OrderExecutionError, OrderExecutor,
    execute_plan,
)
from autorepeater.execution_data import ActiveOrder, ExecutionData, ExecutionDataError
from autorepeater.repeater import AccountNotReadyError, AutoRepeater
from autorepeater.order_plan import _sale_inputs, build_order_plan

__all__ = ['client_tinvest', 'fixture_case', 'fixture_clock', 'fixture_runtime', 'fixture_launch']


@pytest.fixture(name='execution')
def fixture_execution(client):
    """SDK client is used only by the explicit browse lifecycle test."""
    return None, client, None


def test_policy_money_rules_and_debug_are_info(runtime, caplog):
    """Debug retains every validated financial and physical explanation without I/O for labels."""
    strategy, data, execution, executor = runtime
    engine = AutoRepeater(strategy, data, execution, executor)
    engine.set_debug(True)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        engine.sync_accounts('dst')
    for fragment in ('Target position', 'mode=BUY_ONLY', 'metric=None', 'cash_floor=0',
                     'scoped_money', 'Rules UID stock', 'Preview BUY uid=stock', 'debug=True'):
        assert any(fragment in message for message in caplog.messages)
    assert all(record.levelno == logging.INFO for record in caplog.records)
    executor.submit_order.assert_not_called()
    data.find_instruments.assert_not_called()


def test_partial_result_is_error_and_stops(runtime, caplog):
    """An order identifier with NEW or a partial fill cannot yield a successful pass."""
    strategy, data, execution, executor = runtime
    executor.submit_order.return_value = ExecutionReceipt(
        'stock', 'BUY', 'pending', 'NEW', 10, 0, {})
    executor.submit_order.side_effect = None
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME), pytest.raises(OrderExecutionError):
        AutoRepeater(strategy, data, execution, executor).sync_accounts('dst')
    assert any(record.levelno == logging.ERROR and 'status NEW' in record.message
               for record in caplog.records)
    assert 'Preview BUY uid=stock' in caplog.text
    assert 'Confirmed order:' not in caplog.text


def test_unavailable_bestprice_is_info_skip(runtime, caplog):
    """Closed instruments remain in main; current permissions defer physical orders."""
    strategy, data, execution, executor = runtime
    execution.get_trade_rules.return_value['stock'] = replace(
        execution.get_trade_rules.return_value['stock'], bestprice_order_available=False)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        AutoRepeater(strategy, data, execution, executor).sync_accounts('dst')
    assert any('SKIP' in message for message in caplog.messages)
    assert any('BESTPRICE=False' in message for message in caplog.messages)
    executor.submit_order.assert_not_called()


def test_executable_preview_calculates_each_order_queue_once():
    """Logging facades consume both executable calculations without repeating them."""
    with (patch.object(order_plan, '_sale_inputs', wraps=_sale_inputs) as sells,
          patch.object(purchase_plan, 'calculate_purchase_intents',
                       wraps=purchase_plan.calculate_purchase_intents) as buys):
        plan = build_order_plan(leaf(), destination(), {(): {}},
                                {'X': Decimal(1)}, rules('X'))
    sells.assert_called_once()
    buys.assert_called_once()
    assert not plan.sells and len(plan.buys) == 1


@pytest.mark.parametrize('algoritm, src', [('COMPOSITE', 'BALANCED'), ('INDEX', 'IMOEX')])
def test_cloud_logs_resolved_selection_without_credentials(algoritm, src, caplog, monkeypatch):
    """Overrides must be visible; the token must never appear in diagnostic output."""
    monkeypatch.setenv('INVEST_TOKEN', 'secret-test-token')
    with patch.object(serverless, 'Runner', autospec=True) as runner, \
            patch.object(serverless, 'configure_yc_logging'), \
            caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        runner.return_value.run_sync.return_value = ExecutionOutcome(
            ExecutionState.NOOP, 'finished', 'no_execution')
        serverless.handler(
            {'queryStringParameters': {'algoritm': algoritm, 'src': src, 'dst': 'dst'}}, None)
    assert f'Launch: algoritm={algoritm} src={src} dst=dst' in caplog.messages
    assert not any('secret-test-token' in message for message in caplog.messages)
    runner.return_value.run_sync.assert_called_once_with()


def test_target_diagnostics_handle_zero_signed_and_extra_prices(caplog):
    """Report the target contract without inspecting strategy internals or spare prices."""
    target = TargetPortfolio({'zero': Decimal('0'), 'short': Decimal('-0.5')},
                             {'zero': Decimal('1'), 'short': Decimal('2'), 'unused': None})
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        reporting.print_target(target, Decimal('100'))
    assert caplog.messages == [
        'Target position: uid=zero quantity=0.0 price=1.0 estimated_value=0.0',
        'Target position: uid=short quantity=-0.5 price=2.0 estimated_value=-1.0',
        'Target: instruments=2 estimated_value=-1.0 budget=100.0 estimated_cash=101.0',
    ]


def test_rebalance_diagnostics_format_all_decimal_values(caplog):
    """Money and ownership maps use ordinary decimal text, including nano and integers."""
    node = leaf(target={'X': Decimal(1)}, budget='1', floor='0.000000001')
    node = replace(node, decision=replace(node.decision, metric=Decimal('1E-9'),
                                          limit=Decimal(0)))
    plan = build_order_plan(node, destination(cash='1'), {(): {}},
                            {'X': Decimal('1E-9')}, rules('X'))
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        reporting.print_rebalance_plan(plan, True)
    messages = '\n'.join(caplog.messages)
    assert 'metric=0.000000001 limit=0.0' in messages
    assert 'budget=1.0 cash_floor=0.000000001' in messages
    assert 'money={rub: 1.0} scoped_money={(): 0.999999999}' in messages
    assert 'buy_money=100000000000000000000.0' in messages
    assert 'pieces={(): 1.0}' in messages
    assert 'Decimal(' not in messages and 'E-' not in messages and 'E+' not in messages


def test_untriggered_event_reports_info(caplog):
    """Pure event predicates remain silent; reporting explains the engine's decision."""
    event = PositionEvent(False, '', (), (), 'ping')
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        reporting.print_skipped_strategy_event(event)
    assert caplog.records[-1].levelno == logging.INFO
    assert caplog.messages[-1] == (
        'Skipping synchronization: event did not trigger rebalance; '
        'account= has_position=False securities=0 money=0')
    assert event.diagnostic_text not in caplog.messages


@pytest.mark.parametrize('level', [logging.INFO, logging.DEBUG])
@pytest.mark.parametrize('kind', [InstrumentType.BOND, InstrumentType.OTHER])
def test_fallback_position_raw_text_only_at_debug(caplog, level, kind):
    """Fallback display retains exact SDK diagnostics without filling default output."""
    position = PortfolioEntry('uid', kind, 'RUB', Decimal('1E-9'), Decimal('-2'),
                              'full sdk position marker')
    assert reporting.strategy_position_to_string(position) == position.diagnostic_text
    with caplog.at_level(level, logger=LOGGER_NAME):
        reporting.print_strategy_position(position)
    assert caplog.messages[-1] == (
        f'Position: uid=uid type={kind.value} quantity=-2.0 currency=RUB price=0.000000001')
    assert (position.diagnostic_text in caplog.messages) == (level == logging.DEBUG)
    assert caplog.records[-1].levelno == logging.INFO


@pytest.mark.parametrize('kind', [
    InstrumentType.CURRENCY, InstrumentType.SHARE, InstrumentType.ETF, InstrumentType.BOND])
def test_known_and_valued_positions_keep_existing_financial_display(caplog, kind):
    """Calculated display branches preserve their output, including valued bonds."""
    position = PortfolioEntry('uid', kind, 'RUB', Decimal('2'), Decimal('3'), 'raw marker')
    if kind == InstrumentType.BOND:
        position = replace(position, native_price=Decimal('4'), rub_price=Decimal('5'),
                           settlement_currency='USD')
    expected = reporting.strategy_position_to_string(position)
    with caplog.at_level(logging.DEBUG, logger=LOGGER_NAME):
        reporting.print_strategy_position(position)
    assert caplog.messages == [expected]


@pytest.mark.parametrize('mode', ['run', 'run_sync'])
def test_missing_destination_reports_info(execution, mode, caplog):
    """A direct Runner invocation without a destination never trades."""
    _, client, _ = execution
    with patch.object(runner_module, 'Client', autospec=True, spec_set=True) as sdk, \
            patch.object(runner_module.Runner, '_create_repeater',
                         autospec=True, spec_set=True) as engine, \
            caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        sdk.return_value.__enter__.return_value = client
        runner = runner_module.Runner(
            'test-token', strategies.prepare_strategy('INDEX', 'IMOEX'), None)
        assert getattr(runner, mode)() is None
        if mode == 'run':
            sdk.assert_not_called()
            engine.assert_not_called()
    assert caplog.messages == [f'Skipping trading: destination account is not set; mode={mode}']
    assert caplog.records[0].levelno == logging.INFO
    client.operations.get_portfolio.assert_not_called()
    client.orders.post_order.assert_not_called()


@pytest.mark.parametrize('mode', ['run', 'run_sync'])
@pytest.mark.parametrize('level', [logging.INFO, logging.DEBUG])
def test_runner_boundary_failure_retains_diagnostics_cause_and_stops(mode, level, launch, caplog):
    """A trading read failure retains diagnostics without fetching an account overview."""
    client = launch[0]
    error = RequestError(StatusCode.INTERNAL, 'server error: полная причина\nnext line',
                         Metadata('tracking-runner', '100', 9, 7, 'server metadata'))
    error.__cause__ = RuntimeError('original transport failure')
    client.operations.get_portfolio.side_effect = error
    if mode == 'run':
        launch[1].position_events.side_effect = EndOfTestStream
    client.users.get_accounts.side_effect = AssertionError('overview must not open')
    runner = runner_module.Runner(
        'outgoing-credential-only', strategies.prepare_strategy('INDEPENDENT', 'quote:uid'), 'dst')
    with caplog.at_level(level, logger=LOGGER_NAME), pytest.raises(
            EndOfTestStream if mode == 'run' else ExecutionDataError) as caught:
        getattr(runner, mode)()
    if mode == 'run':
        assert any('Current pass stopped for destination dst' in message
                   for message in caplog.messages)
    else:
        assert caught.value.__cause__ is error
    client.users.get_accounts.assert_not_called()
    assert client.operations.method_calls == [
        call.get_positions(account_id='dst'), call.get_portfolio(account_id='dst')]
    client.orders.get_orders.assert_called_once_with(account_id='dst')
    details = [record for record in caplog.records
               if record.message.startswith('SDK request failed:')]
    record, = details
    assert record.levelno == logging.ERROR
    assert str(error) in record.message
    assert record.sdk_details == error.details
    assert record.sdk_metadata == str(error.metadata)
    assert record.tracking_id == 'tracking-runner'
    assert record.exc_info[1] is error
    assert record.exc_info[1].__cause__ is error.__cause__
    assert 'outgoing-credential-only' not in caplog.text
    assert 'Intent UID' not in caplog.text
    assert 'Preview BUY' not in caplog.text
    client.orders.post_order.assert_not_called()
    client.orders.cancel_order.assert_not_called()
    client.instruments.find_instrument.assert_not_called()
    launch[1].get_last_prices.assert_not_called()


@pytest.mark.parametrize('configure', ['configure_local_logging', 'configure_yc_logging'])
def test_info_diagnostics_enabled_by_real_logging_configuration(configure, monkeypatch):
    """Production log levels must not silently filter out the new skip diagnostics."""
    logger = logging_config.logger
    monkeypatch.setattr(logger, 'level', logging.WARNING)
    monkeypatch.setattr(logger, 'handlers', [])
    monkeypatch.setattr(logger, 'propagate', True)
    root = logging.getLogger()
    monkeypatch.setattr(root, 'handlers', [])
    monkeypatch.setattr(root, 'level', logging.WARNING)
    monkeypatch.setattr(root.manager, 'loggerDict', {logger.name: logger})
    getattr(logging_config, configure)()
    assert logger.isEnabledFor(logging.INFO)


@pytest.mark.parametrize('configure', ['configure_local_logging', 'configure_yc_logging'])
def test_info_diagnostics_reach_stderr_in_fresh_process(configure):
    """A clean CLI process needs an output handler, not only an enabled log level."""
    script = f'''
from autorepeater import logging_config, reporting
logging_config.{configure}()
logging_config.{configure}()
reporting.print_missing_destination('probe')
'''
    result = subprocess.run([sys.executable, '-c', script], check=False,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    lines = result.stderr.splitlines()
    assert len(lines) == 1
    message = 'Skipping trading: destination account is not set; mode=probe'
    if configure == 'configure_yc_logging':
        record = json.loads(lines[0])
        assert record['level'] == 'INFO'
        assert record['message'] == message
    else:
        assert lines[0] == 'INFO:tinkoffBot:' + message


@pytest.mark.parametrize('configure', ['configure_local_logging', 'configure_yc_logging'])
@pytest.mark.parametrize('value, expected', [
    (None, logging.INFO), (' info ', logging.INFO), (' DeBuG ', logging.DEBUG)])
def test_log_level_configures_only_application_logger(configure, value, expected, monkeypatch):
    """CLI and cloud accept the same explicit levels without enabling library DEBUG."""
    if value is None:
        monkeypatch.delenv('LOG_LEVEL', raising=False)
    else:
        monkeypatch.setenv('LOG_LEVEL', value)
    monkeypatch.setattr(logging_config.logger, 'level', logging.WARNING)
    monkeypatch.setattr(logging_config.logger, 'handlers', [])
    monkeypatch.setattr(logging_config.logger, 'propagate', True)
    root = logging.getLogger()
    monkeypatch.setattr(root, 'handlers', [])
    monkeypatch.setattr(root, 'level', logging.WARNING)
    monkeypatch.setattr(root.manager, 'loggerDict', {LOGGER_NAME: logging_config.logger})
    getattr(logging_config, configure)()
    assert logging_config.logger.level == expected
    assert not logging.getLogger('third-party-probe').isEnabledFor(logging.DEBUG)


@pytest.mark.parametrize('configure', ['configure_local_logging', 'configure_yc_logging'])
@pytest.mark.parametrize('value', ['', ' ', 'WARNING', 'TRACE', '20'])
def test_invalid_log_level_fails_clearly_before_logging_changes(configure, value, monkeypatch):
    """Invalid configuration never silently defaults or modifies logger settings."""
    monkeypatch.setenv('LOG_LEVEL', value)
    monkeypatch.setattr(logging_config.logger, 'level', logging.WARNING)
    monkeypatch.setattr(logging_config.logger, 'handlers', [])
    with pytest.raises(ValueError, match='LOG_LEVEL.*INFO.*DEBUG'):
        getattr(logging_config, configure)()
    assert logging_config.logger.level == logging.WARNING
    assert logging_config.logger.handlers == []


def _reject_json_constant(value):
    raise ValueError(f'non-standard JSON constant: {value}')


@pytest.fixture(name='cloud_records')
def fixture_cloud_records(capsys, monkeypatch):
    """Read cumulative stderr from the real cloud handler, even inside a port call."""
    root = logging.getLogger()
    app = logging_config.logger
    root_level, app_level = root.level, app.level
    monkeypatch.setattr(root, 'handlers', list(root.handlers))
    for candidate in root.manager.loggerDict.values():
        if isinstance(candidate, logging.Logger):
            monkeypatch.setattr(candidate, 'handlers', list(candidate.handlers))
    monkeypatch.setattr(app, 'propagate', app.propagate)
    monkeypatch.setattr(app, 'disabled', app.disabled)
    monkeypatch.setenv('LOG_LEVEL', 'INFO')
    records = []

    def read():
        for line in capsys.readouterr().err.splitlines():
            records.append(json.loads(line, parse_constant=_reject_json_constant))
        return list(records)

    try:
        yield read
    finally:
        root.setLevel(root_level)
        app.setLevel(app_level)


BUY_DEFERRAL = 'Defer purchases: no funded executable underweight lot'
INDEX_CHOICE_PREFIXES = ('Skipping index', 'Multiple API-tradable index', 'Selected index')


def assert_cloud_reasons(read, path, prefixes, expected):
    """Check message, level and order, and save the entire selected JSON records."""
    records = [row for row in read() if row['message'].startswith(prefixes)]
    assert [(row['message'], row['level']) for row in records] == expected
    assert all(row['logger'] == LOGGER_NAME for row in records)
    (path / 'c12-parity.json').write_text(
        json.dumps(records, indent=2, sort_keys=True) + '\n', encoding='utf-8')


@pytest.mark.parametrize('limits_ready', [False, True], ids=['limits', 'active-order'])
@pytest.mark.usefixtures('clock')
def test_cloud_conditional_planning_readiness(case, cloud_records, limits_ready, tmp_path):
    """The full destination can lose readiness after the preliminary probe passed."""
    active = (ActiveOrder('old', 'X', 'NEW', 1, 0),) if limits_ready else ()
    case.execution.get_destination.return_value = replace(
        destination(), limits_ready=limits_ready, active_orders=active)
    logging_config.configure_yc_logging()
    with pytest.raises(AccountNotReadyError, match='account became not ready after preflight'):
        case.engine.sync_accounts('dst')
    prefix = 'Defer execution: active orders or unavailable/blocked limits; '
    expected = (f'{prefix}stage=planning limits_ready={limits_ready} active_orders={len(active)} '
                'available_cash={rub: 100.0}')
    assert_cloud_reasons(cloud_records, tmp_path, prefix, [(expected, 'INFO')])
    assert case.execution.mock_calls == [
        call.get_readiness('dst', timeout=30), call.get_destination('dst')]
    assert case.data.mock_calls == [call.begin_snapshot()]
    assert not case.strategy.mock_calls and not case.executor.mock_calls


def cloud_sell_case(case, holdings, target, trade_rules):
    """Use the real pass with a complete destination and the specified own SELL limits."""
    positions = tuple(portfolio_position(uid, quantity=str(quantity), price='1')
                      for uid, quantity in holdings.items())
    uids = sorted(holdings.keys() | target.keys())
    case.execution.get_destination.return_value = replace(
        destination(holdings), portfolio=PortfolioSnapshot(positions))
    case.execution.get_trade_rules.return_value = trade_rules
    case.strategy.allocation_profile.return_value = AllocationProfile(
        dict.fromkeys(uids, Decimal(1) / len(uids)), dict.fromkeys(uids, Decimal(1)), Decimal(0))
    case.strategy.build_plan.side_effect = lambda _, context: replace(
        leaf(target=target, sell=True), positions=context.positions)


@pytest.mark.usefixtures('clock')
def test_cloud_conditional_sale_before_failure(case, cloud_records, monkeypatch, tmp_path):
    """Unavailable A is reported before the only fault injected into permitted B."""
    holdings = {'B': Decimal(2), 'A': Decimal(1)}
    cloud_sell_case(case, holdings, {'B': Decimal(1)}, rules('B'))
    case.engine.set_debug(False)
    message = 'Defer SELL UID A: currency or API/BESTPRICE unavailable'
    failure = ValueError('B sale calculation failed')

    def fail(_strategy, ownership, uid):
        assert uid == 'B' and ownership == {(): holdings}
        assert [row['message'] for row in cloud_records()].count(message) == 1
        raise failure

    monkeypatch.setattr(order_plan, '_sale_capacities', fail)
    logging_config.configure_yc_logging()
    with pytest.raises(ValueError) as caught:
        case.engine.sync_accounts('dst')
    assert caught.value is failure
    assert_cloud_reasons(cloud_records, tmp_path, 'Defer SELL', [(message, 'INFO')])
    assert case.execution.mock_calls == [
        call.get_readiness('dst', timeout=30.0), call.get_destination('dst'),
        call.get_trade_rules('dst', ['A', 'B']),
    ]
    assert not case.executor.mock_calls


def test_cloud_conditional_residual_sale(case, cloud_records, tmp_path):
    """A one-lot preview keeps the residual, followed by the empty BUY reason."""
    cloud_sell_case(case, {'X': Decimal(20)}, {'Y': Decimal(1)},
                    rules('X', 'Y', lot=10, sell=1))
    logging_config.configure_yc_logging()
    assert not case.engine.sync_accounts('dst').receipts
    assert_cloud_reasons(cloud_records, tmp_path, ('Defer SELL', 'Defer purchases:'), [
        ('Defer SELL residual UID X: physical lot/ownership/own cap', 'INFO'),
        (BUY_DEFERRAL, 'INFO'),
    ])
    messages = [row['message'] for row in cloud_records()]
    assert [item for item in messages if item.startswith(('Intent UID', 'Preview BUY'))] == [
        'Intent UID X side=SELL lots=1 pieces={(): 10.0}']
    assert not case.executor.mock_calls


@pytest.mark.parametrize('after_fill', [False, True], ids=['initial', 'after-fill'])
def test_cloud_conditional_empty_buy(cloud_records, after_fill, tmp_path):
    """A fresh empty queue has one reason, even after a confirmed BUY and refresh."""
    target = ({'A': Decimal('.5'), 'B': Decimal(1), 'C': Decimal(1)} if after_fill
              else {'A': Decimal(2)})
    own = rules(*target, buy=1 if after_fill else 0)
    plan = build_order_plan(leaf(target=target), destination(), {(): {}},
                            dict.fromkeys(target, Decimal(1)), own)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    assert [intent.uid for intent in plan.buys] == (['B', 'C'] if after_fill else [])
    if after_fill:
        data.get_destination.return_value = destination({'B': Decimal(1)})
        data.get_trade_rules.return_value = {'B': own['B']}
        executor.submit_order.return_value = receipt(plan.buys[0])
    logging_config.configure_yc_logging()
    before_execution = cloud_records()
    outcome = execute_plan('dst', plan, data, executor)
    messages = [row['message'] for row in cloud_records()]
    assert BUY_DEFERRAL not in [row['message'] for row in before_execution]
    assert_cloud_reasons(cloud_records, tmp_path, 'Defer purchases:', [(BUY_DEFERRAL, 'INFO')])
    if after_fill:
        assert (outcome.state, outcome.stage, outcome.reason) == (
            'FINISHED', 'finished', 'queue_completed')
        assert outcome.receipts == (executor.submit_order.return_value,)
        confirmed = next(item for item in messages if item.startswith(
            'Confirmed order: uid=B side=BUY'))
        assert messages.index(confirmed) < messages.index(BUY_DEFERRAL)
        assert data.mock_calls == [
            call.get_destination('dst'), call.get_trade_rules('dst', ['A', 'B', 'C'])]
        assert executor.mock_calls == [call.submit_order('dst', plan.buys[0])]
    else:
        assert (outcome.state, outcome.stage, outcome.reason) == (
            'PARTIAL', 'finished', 'remaining_trade_delta')
        assert not outcome.receipts and not data.mock_calls and not executor.mock_calls


@pytest.mark.parametrize('preferred,rows,chosen,group', [
    ('rub', ('retired', 'foreign', 'first', 'second'), 'first', ('first', 'second')),
    ('rub', ('retired', 'foreign', 'first'), 'first', ()),
    ('usd', ('retired', 'foreign', 'first', 'second'), 'foreign', ('foreign', 'first', 'second')),
    ('rub', ('retired', 'second'), None, ()),
], ids=['preferred-group', 'single-preferred', 'fallback-group', 'unavailable'])
def test_cloud_conditional_index_choice(
        case, cloud_records, tmp_path, preferred, rows, chosen, group):
    """Choice records stay ordered and complete when the next price read fails."""
    candidates = [
        replace(instrument(uid, uid.upper(), uid != 'retired' and
                           (uid != 'second' or chosen is not None)),
                currency='CNY' if uid == 'foreign' else 'RUB')
        for uid in rows]
    strategy, data = selection_case(candidates)
    strategy = IndexStrategy(replace(strategy.config, preferred_currency=preferred))
    expected = [
        (f'Skipping index candidate: GOLD uid={item.uid} class_code={item.class_code} '
         'api_trade_available=False', 'INFO')
        for item in candidates if not item.api_trade_available]
    if group:
        choices = ', '.join(f'{uid}/{uid.upper()}' for uid in group)
        expected.append(('Multiple API-tradable index instruments: GOLD; '
                         f'selected first uid={chosen} class_code={chosen.upper()}; '
                         f'candidates: {choices}', 'WARN'))
    if chosen:
        expected.append((f'Selected index instrument: GOLD uid={chosen} '
                         f'class_code={chosen.upper()} api_trade_available=True', 'INFO'))
    failure = DataAccessError('prices unavailable')

    def prices(uids):
        assert uids == [chosen]
        assert_cloud_reasons(cloud_records, tmp_path, INDEX_CHOICE_PREFIXES, expected)
        raise failure

    data.get_last_prices.side_effect = prices
    logging_config.configure_yc_logging()
    with pytest.raises(DataAccessError if chosen else ValueError) as caught:
        AutoRepeater(strategy, data, case.execution, case.executor,
                     diagnostics=INDEX_DIAGNOSTICS).sync_accounts('dst')
    if chosen:
        assert caught.value is failure
    else:
        assert str(caught.value).startswith('no index instrument: GOLD')
        data.get_last_prices.assert_not_called()
    assert_cloud_reasons(cloud_records, tmp_path, INDEX_CHOICE_PREFIXES, expected)
    assert not case.executor.mock_calls


def _cloud_records(script):
    result = subprocess.run([sys.executable, '-c', script], check=False,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return [json.loads(line, parse_constant=_reject_json_constant)
            for line in result.stderr.splitlines()]


def _limits_failure_script(uid, entrypoint):
    return f'''
import os
from contextlib import nullcontext
from unittest.mock import patch

from autorepeater.runner import Runner
from test.test_fx_runtime import make_sdk_runtime, prepared_sdk_strategy, reject_sdk_limits

os.environ.update(LOG_LEVEL='INFO', FX_PAIR_UIDS='{{}}', INVEST_TOKEN='offline-synthetic')
client, state = make_sdk_runtime()
prepared = prepared_sdk_strategy()
failure = reject_sdk_limits(client, state, {uid!r})
with patch.object(Runner, '_create_client', autospec=True, spec_set=True,
                  return_value=nullcontext(client)):
{indent(entrypoint.strip(), '    ')}
client.orders.post_order.assert_not_called()
assert state.events.count(('caps', {uid!r})) == 1
'''


def test_cloud_get_max_lots_failure_stderr():
    """The real handler propagates initial FX failure and emits correlatable JSON."""
    records = _cloud_records(_limits_failure_script('cny-rub', '''
from autorepeater import serverless
from autorepeater.execution_data import ExecutionDataError

with patch.object(serverless, 'prepare_strategy', autospec=True, spec_set=True,
                  return_value=prepared):
    try:
        serverless.handler({'queryStringParameters': {
            'algoritm': 'ACCOUNT', 'src': 'synthetic', 'dst': 'dst'}}, None)
    except ExecutionDataError as stopped:
        assert str(stopped) == 'FX data read failed'
        assert stopped.__cause__ is failure
    else:
        raise AssertionError('expected FX GetMaxLots failure')
'''))
    context, = [record for record in records if record.get('event') == 'get_max_lots_failed']
    detailed, = [record for record in records
                 if record['message'].startswith('SDK request failed:')]
    assert (context['level'], context['api_method'], context['instrument_uid'],
            context['grpc_status']) == ('ERROR', 'get_max_lots', 'cny-rub', 'INTERNAL')
    assert context['metadata_api_trade_available'] is True
    assert context['status_api_trade_available'] is True
    assert context['bestprice_order_available'] is True
    assert context['tracking_id'] == detailed['tracking_id'] == 'synthetic-limits-tracking'
    assert (detailed['api_method'], detailed['grpc_status'], detailed['sdk_details']) == (
        'get_max_lots', 'INTERNAL', '70001')
    assert 'dst' not in json.dumps(context)
    assert not any(record['message'].startswith('Pass outcome:') for record in records)


def test_cli_get_max_lots_failure_stderr():
    """The CLI reports the security limits context and continues to its stream."""
    script = _limits_failure_script('C', '''
import sys
import main
from autorepeater.tinvest_strategy_data import TInvestStrategyData

sys.argv = ['main.py', '--algoritm', 'ACCOUNT', '-s', 'synthetic', '-d', 'dst']
end_of_stream = RuntimeError('controlled end of CLI stream')
with (
    patch.object(main, 'prepare_strategy', autospec=True, spec_set=True, return_value=prepared),
    patch.object(TInvestStrategyData, 'position_events', autospec=True, spec_set=True,
                 side_effect=end_of_stream) as events,
):
    try:
        main.main()
    except RuntimeError as stopped:
        assert stopped is end_of_stream
    else:
        raise AssertionError('expected the CLI to subscribe after the first pass')
    events.assert_called_once()
''')
    result = subprocess.run([sys.executable, '-c', script], check=False,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    context, = [line for line in result.stderr.splitlines() if 'Own limits request failed:' in line]
    assert context.startswith('ERROR:tinkoffBot:')
    assert 'method=get_max_lots instrument_uid=C ' in context
    assert 'metadata_api_trade_available=True' in context
    assert 'status_api_trade_available=True' in context
    assert 'bestprice_order_available=True' in context
    assert 'grpc_status=INTERNAL' in context
    assert 'dst' not in context
    assert 'Current pass stopped for destination dst: execution data read failed' in result.stderr


@pytest.mark.parametrize('level', ['INFO', 'DEBUG'])
def test_cloud_routes_existing_and_new_propagating_loggers_to_root(level):
    """Resolve real parent links and preserve handlers still used by an isolated route."""
    records = _cloud_records(fr'''
import io
import logging
import os
import sys
from unittest.mock import patch

from autorepeater import logging_config

os.environ['LOG_LEVEL'] = {level!r}
root = logging.getLogger()
app = logging_config.logger
vendor = logging.getLogger('vendor.transport')
assert vendor.parent is root and not isinstance(root.manager.loggerDict['vendor'], logging.Logger)
isolated = logging.getLogger('isolated')
isolated.propagate = False
child = logging.getLogger('isolated.child')
isolated_stream = io.StringIO()
shared = logging.StreamHandler(isolated_stream)
child.addHandler(shared)
vendor.addHandler(shared)
vendor.setLevel(logging.DEBUG)
root.addHandler(logging.StreamHandler(sys.stderr))
app.addHandler(logging.StreamHandler(sys.stderr))
app.propagate = False

with patch.object(shared, 'close', wraps=shared.close) as close:
    logging_config.configure_yc_logging()
    owned, = root.handlers
    formatter = owned.formatter
    logging_config.configure_yc_logging()
    assert root.handlers == [owned] and owned.formatter is formatter
    assert app.propagate and not app.handlers and not vendor.handlers
    assert child.propagate and child.handlers == [shared]
    assert vendor.level == logging.DEBUG
    close.assert_not_called()
    child.info('independent info')

assert isolated_stream.getvalue() == 'independent info\n'
root.debug('root debug')
root.info('root info')
app.debug('app debug')
app.info('app info')
vendor.debug('explicit debug')
vendor.info('explicit info')
fresh = logging.getLogger('new.sdk')
fresh.debug('inherited debug')
fresh.info('inherited info')
''')
    expected = [('root', 'INFO', 'root info')]
    if level == 'DEBUG':
        expected.append((LOGGER_NAME, 'DEBUG', 'app debug'))
    expected.extend([
        (LOGGER_NAME, 'INFO', 'app info'),
        ('vendor.transport', 'DEBUG', 'explicit debug'),
        ('vendor.transport', 'INFO', 'explicit info'),
        ('new.sdk', 'INFO', 'inherited info'),
    ])
    assert [(record['logger'], record['level'], record['message'])
            for record in records] == expected


def test_cloud_route_keeps_root_configured_while_replacing_handlers():
    """Replacing an existing route never exposes an empty or doubled root."""
    records = _cloud_records('''
import logging
import sys
from unittest.mock import patch

from autorepeater import logging_config

root = logging.getLogger()
root.addHandler(logging.StreamHandler(sys.stderr))
add_handler = root.addHandler
remove_handler = root.removeHandler

def add_then_log(handler):
    add_handler(handler)
    logging.warning('during installation')

def remove_then_log(handler):
    remove_handler(handler)
    logging.warning('during removal')

with (
    patch.object(root, 'addHandler', side_effect=add_then_log),
    patch.object(root, 'removeHandler', side_effect=remove_then_log),
):
    logging_config.configure_yc_logging()

assert len(root.handlers) == 1
logging.warning('after normalization')
''')
    assert [record['message'] for record in records] == ['after normalization']


def test_cloud_log_serializes_non_finite_extra_as_strings():
    """Nested standard logging extras remain valid JSON for a strict reader."""
    logger = logging.getLogger('vendor.metrics')
    extra = {
        'duration_ms': float('nan'),
        'samples': [1.5, {'upper': float('inf'), 'lower': float('-inf')}],
    }
    log_record = logger.makeRecord(logger.name, logging.INFO, __file__, 0, 'literal Infinity',
                                   (), None, extra=extra)
    formatter = logging_config.YcLoggingFormatter('%(message)s %(level)s %(logger)s')
    record = json.loads(formatter.format(log_record), parse_constant=_reject_json_constant)
    assert record['message'] == 'literal Infinity'
    assert record['duration_ms'] == 'NaN'
    assert record['samples'] == [1.5, {'upper': 'Infinity', 'lower': '-Infinity'}]


def test_cloud_log_retains_the_record_when_an_extra_cannot_be_encoded():
    """Malformed structured extras must not turn a diagnostic into a text traceback."""
    logger = logging.getLogger('vendor.metrics')
    cycle = []
    cycle.append(cycle)
    extra = {'metrics': {('GET', '/health'): 1}, 'cycle': cycle, 'request': {'attempt': 1}}
    with pytest.raises(RuntimeError) as raised:
        raise RuntimeError('original cause')
    exc_info = (raised.type, raised.value, raised.tb)
    log_record = logger.makeRecord(logger.name, logging.ERROR, __file__, 0, 'snapshot',
                                   (), exc_info, extra=extra)
    formatter = logging_config.YcLoggingFormatter('%(message)s %(level)s %(logger)s')
    record = json.loads(formatter.format(log_record), parse_constant=_reject_json_constant)
    assert (record['logger'], record['level'], record['message']) == (
        'vendor.metrics', 'ERROR', 'snapshot',
    )
    assert record['metrics'] == record['cycle'] == '<unserializable>'
    assert record['request'] == {'attempt': 1}
    assert 'RuntimeError: original cause' in record['exc_info']


def test_cloud_restores_application_logger_after_external_dict_config():
    """Restore application output while preserving third-party logger filtering."""
    records = _cloud_records('''
import logging
import logging.config

from autorepeater import logging_config

logging_config.configure_yc_logging()
app = logging_config.logger
vendor = logging.getLogger('vendor.transport')
logging.config.dictConfig({'version': 1, 'root': {'level': 'WARNING', 'handlers': []}})
assert app.disabled and vendor.disabled

logging_config.configure_yc_logging()
app.info('application resumed')
vendor.warning('vendor remains disabled')
''')
    assert [(record['logger'], record['message']) for record in records] == [
        (LOGGER_NAME, 'application resumed'),
    ]


def test_warm_cloud_entry_restores_the_owned_handler_and_formatter():
    """Both invocations configure the route before making the finite offline pass."""
    records = _cloud_records('''
import io
import logging
import os
import sys
from contextlib import nullcontext
from unittest.mock import create_autospec, patch, sentinel

from autorepeater import logging_config, runner, serverless
from autorepeater.execution import ExecutionOutcome, ExecutionState
from autorepeater.repeater import AutoRepeater
from autorepeater.strategy_contract import PreparedStrategy, Strategy

root = logging.getLogger()
app = logging_config.logger
app.propagate = False
vendor = logging.getLogger('late.vendor')
wrong_stream = io.StringIO()
foreign = logging.StreamHandler(wrong_stream)
strategy = create_autospec(Strategy, instance=True, spec_set=True)
prepared = PreparedStrategy(lambda source: strategy, sentinel.source, 'offline')
engine = create_autospec(AutoRepeater, instance=True, spec_set=True)
event = {'queryStringParameters': {
    'algoritm': 'INDEX', 'src': 'offline', 'dst': 'dst', 'token': 'offline',
}}

def sync(destination):
    assert destination == 'dst'
    app.info('app info')
    app.debug('app debug')
    vendor.info('vendor info')
    return ExecutionOutcome(ExecutionState.NOOP, 'finished', 'no_execution')

engine.sync_accounts.side_effect = sync
os.environ['LOG_LEVEL'] = 'INFO'
with (
    patch.object(serverless, 'prepare_strategy', autospec=True, spec_set=True, return_value=prepared),
    patch.object(runner.Runner, '_create_client', autospec=True, spec_set=True,
                 return_value=nullcontext(sentinel.client)) as client,
    patch.object(runner.Runner, '_create_repeater', autospec=True, spec_set=True, return_value=engine),
):
    first = serverless.handler(event, None)
    owned, = root.handlers
    formatter = owned.formatter
    owned.set_name('cloud-output')
    foreign.set_name(owned.name)
    root.removeHandler(owned)
    root.addHandler(foreign)
    assert root.handlers == [foreign]
    vendor.addHandler(foreign)
    owned.setStream(wrong_stream)
    owned.setFormatter(logging.Formatter('%(message)s'))
    owned.setLevel(logging.WARNING)
    owned.addFilter(lambda record: False)
    app.propagate = False

    os.environ['LOG_LEVEL'] = 'DEBUG'
    assert serverless.handler(event, None) == first
    assert first['headers']['X-Execution-Outcome'] == 'NOOP'
    assert client.call_count == 2
    assert client.call_args_list[0].args[0] is not client.call_args_list[1].args[0]

assert root.handlers == [owned]
assert owned.formatter is formatter and owned.stream is sys.stderr
assert owned.level == logging.NOTSET and not owned.filters
assert app.propagate and not app.handlers and not vendor.handlers
assert wrong_stream.getvalue() == ''
''')
    launch = 'Launch: algoritm=INDEX src=offline dst=dst'
    outcome = 'Pass outcome: state=NOOP stage=finished reason=no_execution confirmed_orders=0'
    assert [(record['level'], record['message']) for record in records] == [
        ('INFO', launch), ('INFO', 'app info'), ('INFO', 'vendor info'), ('INFO', outcome),
        ('INFO', launch), ('INFO', 'app info'), ('DEBUG', 'app debug'),
        ('INFO', 'vendor info'), ('INFO', outcome),
    ]


def test_concurrent_cloud_configuration_installs_exactly_one_handler():
    """A second call enters the lock while the first is constructing its handler."""
    records = _cloud_records('''
from concurrent.futures import ThreadPoolExecutor
import logging
import os
from threading import Event, current_thread
from unittest.mock import patch

from autorepeater import logging_config

os.environ['LOG_LEVEL'] = 'INFO'
lock = logging_config._yc_logging_lock
constructing = Event()
second_attempted = Event()
allow_construction = Event()
root = logging.getLogger()
stream_handler = logging.StreamHandler

class ObservedLock:
    def __enter__(self):
        if visit_first[0] is not current_thread():
            second_attempted.set()
        return lock.__enter__()

    def __exit__(self, *exc_info):
        return lock.__exit__(*exc_info)

def build_handler(*args, **kwargs):
    constructing.set()
    assert allow_construction.wait(4)
    return stream_handler(*args, **kwargs)

def configure_first():
    visit_first.append(current_thread())
    logging_config.configure_yc_logging()

visit_first = []
with (
    patch.object(logging_config, '_yc_logging_lock', ObservedLock()),
    patch.object(logging, 'StreamHandler', side_effect=build_handler) as create,
    patch.object(root, 'addHandler', wraps=root.addHandler) as install,
    ThreadPoolExecutor(max_workers=2) as executor,
):
    first = executor.submit(configure_first)
    try:
        assert constructing.wait(4)
        second = executor.submit(logging_config.configure_yc_logging)
        assert second_attempted.wait(4)
    finally:
        allow_construction.set()
    first.result(timeout=4)
    second.result(timeout=4)

create.assert_called_once()
install.assert_called_once()
assert root.handlers == [install.call_args.args[0]]
root.info('one record')
''')
    assert [record['message'] for record in records] == ['one record']


@pytest.mark.parametrize('configure', ['configure_local_logging', 'configure_yc_logging'])
@pytest.mark.parametrize('level', ['INFO', 'DEBUG'])
def test_sdk_diagnostics_fresh_process_output(configure, level):
    """Full SDK failures remain valid local/JSON output and success is opt-in DEBUG."""
    script = f'''
import logging
import os
from grpc import StatusCode
from t_tech.invest import PortfolioResponse, RequestError
from t_tech.invest.logging import Metadata
from autorepeater import logging_config, tinvest_diagnostics
os.environ['LOG_LEVEL'] = {level!r}
logging_config.{configure}()
logging_config.{configure}()
logging.getLogger('third-party-probe').debug('library debug must stay silent')
def response():
    return PortfolioResponse()
tinvest_diagnostics.call_once(response)
metadata = Metadata('tracking-юникод', '300', 7, 99, 'server metadata message')
def failure():
    try:
        raise RuntimeError('original cause')
    except RuntimeError as cause:
        raise RequestError(StatusCode.UNAVAILABLE, 'server diagnostic\\n末尾', metadata) from cause
try:
    tinvest_diagnostics.call_once(failure)
except RequestError:
    pass
'''
    result = subprocess.run([sys.executable, '-c', script], check=False,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert 'library debug must stay silent' not in result.stderr
    assert ('SDK response:' in result.stderr) == (level == 'DEBUG')
    assert result.stderr.count('SDK request failed:') == 1
    if configure == 'configure_yc_logging':
        records = [json.loads(line) for line in result.stderr.splitlines()]
        assert len(records) == (2 if level == 'DEBUG' else 1)
        record = records[-1]
        assert record['level'] == 'ERROR'
        assert record['api_method'] == 'failure'
        assert record['grpc_status'] == 'UNAVAILABLE'
        assert record['sdk_details'] == 'server diagnostic\n末尾'
        assert record['tracking_id'] == 'tracking-юникод'
        assert 'ratelimit_remaining=7' in record['sdk_metadata']
        assert 'server metadata message' in record['sdk_metadata']
        assert 'original cause' in record['exc_info']
        assert 'Traceback (most recent call last)' in record['exc_info']
    else:
        assert 'ERROR:tinkoffBot:SDK request failed:' in result.stderr
        assert 'server diagnostic' in result.stderr
        assert 'server metadata message' in result.stderr
        assert 'original cause' in result.stderr
