"""Offline tests of the one-shot execution result and its cloud projection."""
import logging
from contextlib import nullcontext
from traceback import extract_tb
from types import SimpleNamespace
from unittest.mock import Mock, call, create_autospec, patch, sentinel

import pytest

from autorepeater import runner as runner_module, serverless
from autorepeater.execution import (
    ExecutionOutcome, ExecutionReceipt, ExecutionState, OrderExecutionError,
    confirmed_receipts_from_error,
)
from autorepeater.logging_config import LOGGER_NAME
from autorepeater.repeater import AutoRepeater
from autorepeater.strategy_contract import PreparedStrategy

FILL_RECEIPT = ExecutionReceipt('private-uid', 'SELL', 'private-order', 'FILL', 1, 1, {})
PRIMARY_DST = '2141399550'
NEO_DST = '2193248994'
TOKEN = 'credential-marker'
NOOP = ExecutionOutcome(ExecutionState.NOOP, 'finished', 'no_execution')
PREPARATIONS = [
    call('COMPOSITE', 'BALANCED', warn=serverless.reporting.print_config_warning),
    call('NEO', 'btcusdperpa', warn=serverless.reporting.print_config_warning),
]


class CloudContext:  # pylint: disable=too-few-public-methods
    """Observe lookup of the callback separately from calls to the callback."""

    def __init__(self, time_lookup):
        self.time_lookup = time_lookup

    @property
    def get_remaining_time_in_millis(self):
        """Resolve the current invocation's shared callback."""
        return self.time_lookup()


@pytest.fixture(name='scheduled_pair')
def fixture_scheduled_pair(monkeypatch):
    """Run the real scheduler with independent, strict offline Runner mocks."""
    for name in ('ALGORITM', 'SRC_ACCOUNT', 'DST_ACCOUNT', 't_token'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('INVEST_TOKEN', TOKEN)
    prepared = {
        'primary': PreparedStrategy(
            lambda _source: sentinel.strategy, sentinel.primary, 'BALANCED'),
        'scheduled_neo': PreparedStrategy(
            lambda _source: sentinel.strategy, sentinel.neo, 'btcusdperpa'),
    }
    runners = {role: create_autospec(runner_module.Runner, instance=True, spec_set=True)
               for role in prepared}
    for runner in runners.values():
        runner.run_sync.return_value = NOOP

    def create_runner(*, token, prepared_strategy, dst, **budget):
        assert token == TOKEN
        assert prepared_strategy is prepared['primary' if dst == PRIMARY_DST else 'scheduled_neo']
        assert set(budget) <= {'remaining_time_millis'}
        return runners['primary' if dst == PRIMARY_DST else 'scheduled_neo']

    clock = create_autospec(lambda: None, spec_set=True, return_value=90_000)
    time_lookup = create_autospec(lambda: None, spec_set=True, return_value=clock)
    with (
        patch.object(serverless, 'configure_yc_logging', autospec=True, spec_set=True),
        patch.object(serverless, 'prepare_strategy', autospec=True, spec_set=True,
                     side_effect=list(prepared.values())) as prepare,
        patch.object(serverless, 'Runner', autospec=True, spec_set=True,
                     side_effect=create_runner) as runner,
        patch.object(serverless, 'get_param', autospec=True, spec_set=True,
                     side_effect=serverless.get_param) as parameter,
        patch.object(runner_module, 'Client', autospec=True, spec_set=True) as client,
    ):
        timeline = Mock(spec_set=[
            'prepare', 'parameter', 'time_lookup', 'runner', 'primary_sync', 'neo_sync'])
        for name, mock in (
            ('prepare', prepare), ('parameter', parameter), ('time_lookup', time_lookup),
            ('runner', runner), ('primary_sync', runners['primary'].run_sync),
            ('neo_sync', runners['scheduled_neo'].run_sync),
        ):
            timeline.attach_mock(mock, name)
        yield SimpleNamespace(prepared=prepared, runners=runners, prepare=prepare, runner=runner,
                              parameter=parameter, time_lookup=time_lookup, clock=clock,
                              context=CloudContext(time_lookup), timeline=timeline)
        client.assert_not_called()


def _runner_calls(pair, **budget):
    return [
        call(token=TOKEN, prepared_strategy=pair.prepared['primary'], dst=PRIMARY_DST, **budget),
        call(token=TOKEN, prepared_strategy=pair.prepared['scheduled_neo'], dst=NEO_DST, **budget),
    ]


def _pass_error(role, stage, error):
    return f'Pass failed: role={role} stage={stage} error_type={type(error).__name__}'


def _error_messages(caplog):
    return [record.message for record in caplog.records if record.levelno == logging.ERROR]


@pytest.mark.parametrize('role', ['primary', 'scheduled_neo'])
def test_scheduled_pair_continues_after_execution_error(scheduled_pair, role, caplog):
    """A stale book in either pass leaves the other pass its own attempt."""
    error = ValueError('security book UID mismatch or stale market time')
    scheduled_pair.runners[role].run_sync.side_effect = error

    with pytest.raises(ValueError) as caught:
        serverless.handler(None, None)

    assert caught.value is error
    assert scheduled_pair.runner.call_args_list == _runner_calls(scheduled_pair)
    assert _error_messages(caplog) == [_pass_error(role, 'execution', error)]
    for runner in scheduled_pair.runners.values():
        runner.run_sync.assert_called_once_with()


@pytest.mark.parametrize('role, successful', [
    ('primary', 'scheduled_neo'), ('scheduled_neo', 'primary')])
@pytest.mark.parametrize('stage', ['preparation', 'construction'])
def test_scheduled_pair_continues_after_pass_setup_error(scheduled_pair, role, successful, stage):
    """An invalid config or failed Runner factory blocks only its own pass."""
    error = ValueError('pass setup failed')
    if stage == 'preparation':
        scheduled_pair.prepare.side_effect = [
            error if name == role else prepared
            for name, prepared in scheduled_pair.prepared.items()]
    else:
        scheduled_pair.runner.side_effect = [
            error if name == role else runner for name, runner in scheduled_pair.runners.items()]

    with pytest.raises(ValueError) as caught:
        serverless.handler(None, None)

    assert caught.value is error
    assert scheduled_pair.prepare.call_args_list == PREPARATIONS
    expected = _runner_calls(scheduled_pair)
    if stage == 'preparation':
        expected = [expected[1 if role == 'primary' else 0]]
    assert scheduled_pair.runner.call_args_list == expected
    scheduled_pair.runners[role].run_sync.assert_not_called()
    scheduled_pair.runners[successful].run_sync.assert_called_once_with()


def test_scheduled_pair_continues_when_primary_returns_none(scheduled_pair):
    """A missing primary result remains fatal after the NEO attempt."""
    scheduled_pair.runners['primary'].run_sync.return_value = None

    with pytest.raises(RuntimeError, match='cloud sync returned no execution outcome'):
        serverless.handler(None, None)

    assert scheduled_pair.runner.call_args_list == _runner_calls(scheduled_pair)
    for runner in scheduled_pair.runners.values():
        runner.run_sync.assert_called_once_with()


def _inject_pass_failures(pair, failures):
    def prepare(algoritm, _src, *, warn):
        assert warn is serverless.reporting.print_config_warning
        role, stage, fail = failures[algoritm]
        if stage == 'preparation':
            fail()
        return pair.prepared[role]

    pair.prepare.side_effect = prepare
    for role, stage, fail in failures.values():
        if stage == 'execution':
            pair.runners[role].run_sync.side_effect = fail


@pytest.mark.parametrize('primary_stage, neo_stage', [
    ('execution', 'execution'), ('preparation', 'preparation'),
    ('execution', 'preparation'), ('preparation', 'execution'),
])
def test_cloud_groups_errors_in_pass_order(scheduled_pair, primary_stage, neo_stage, caplog):
    """Grouping preserves original traceback frames, causes, and accepted fills."""
    pair = scheduled_pair
    primary_error = OrderExecutionError(TOKEN, request_id='private-request')
    neo_error = TimeoutError('private-query')
    primary_cause = ValueError('private-sdk-field')
    neo_cause = OSError('private-sdk-response')
    receipts = (FILL_RECEIPT,)
    primary_error.confirmed_receipts = receipts
    neo_error.confirmed_receipts = receipts

    def fail_primary():
        raise primary_error from primary_cause

    def fail_neo():
        raise neo_error from neo_cause

    _inject_pass_failures(pair, {
        'COMPOSITE': ('primary', primary_stage, fail_primary),
        'NEO': ('scheduled_neo', neo_stage, fail_neo),
    })

    with pytest.raises(ExceptionGroup) as caught:
        serverless.handler(None, pair.context)

    assert caught.value.message == 'Cloud strategy passes failed'
    assert caught.value.exceptions == (primary_error, neo_error)
    assert primary_error.__cause__ is primary_cause
    assert neo_error.__cause__ is neo_cause
    assert extract_tb(primary_error.__traceback__)[-1].name == 'fail_primary'
    assert extract_tb(neo_error.__traceback__)[-1].name == 'fail_neo'
    assert confirmed_receipts_from_error(primary_error) is receipts
    assert confirmed_receipts_from_error(neo_error) is receipts
    assert confirmed_receipts_from_error(caught.value) is None
    assert sorted(_error_messages(caplog)) == sorted([
        _pass_error('primary', primary_stage, primary_error),
        _pass_error('scheduled_neo', neo_stage, neo_error),
    ])
    assert TOKEN not in caplog.text
    assert 'private-' not in caplog.text
    assert all(record.exc_info is None for record in caplog.records
               if record.levelno == logging.ERROR)
    assert pair.prepare.call_args_list == PREPARATIONS
    expected = [runner_call for stage, runner_call in zip(
        (primary_stage, neo_stage), _runner_calls(pair, remaining_time_millis=pair.clock))
        if stage == 'execution']
    assert pair.runner.call_args_list == expected
    if not expected:
        assert pair.parameter.call_args_list == [call({}, 'dst', 'DST_ACCOUNT', PRIMARY_DST)]
        pair.time_lookup.assert_not_called()


def test_cloud_keeps_both_occurrences_of_the_same_error(scheduled_pair):
    """Each failed pass contributes its own position even with a shared exception."""
    error = ValueError('same object')
    for runner in scheduled_pair.runners.values():
        runner.run_sync.side_effect = error

    with pytest.raises(ExceptionGroup) as caught:
        serverless.handler(None, None)

    assert caught.value.exceptions == (error, error)


@pytest.mark.parametrize('fail_on', ['Launch:', 'Pass outcome:'])
def test_cloud_contains_primary_info_logging_error(scheduled_pair, fail_on):
    """Launch and outcome logging are both within the pass execution boundary."""
    error = OSError('info logging failed')

    with (
        patch.object(serverless.logger, 'info', autospec=True, spec_set=True,
                     side_effect=[error, None, None] if fail_on == 'Launch:' else
                     [None, error, None, None]) as info,
        pytest.raises(OSError) as caught,
    ):
        serverless.handler(None, None)

    assert caught.value is error
    assert info.call_args_list[0 if fail_on == 'Launch:' else 1].args[0].startswith(fail_on)
    expected = _runner_calls(scheduled_pair)
    if fail_on == 'Launch:':
        expected = expected[1:]
        scheduled_pair.runners['primary'].run_sync.assert_not_called()
    else:
        scheduled_pair.runners['primary'].run_sync.assert_called_once_with()
    assert scheduled_pair.runner.call_args_list == expected
    scheduled_pair.runners['scheduled_neo'].run_sync.assert_called_once_with()


@pytest.mark.parametrize('stage', ['preparation', 'execution'])
def test_cloud_keeps_original_error_when_error_summary_fails(scheduled_pair, stage):
    """A failed ERROR write still leaves the other pass its attempt."""
    error = ValueError('primary failed')
    if stage == 'preparation':
        scheduled_pair.prepare.side_effect = [error, scheduled_pair.prepared['scheduled_neo']]
    else:
        scheduled_pair.runners['primary'].run_sync.side_effect = error
    with (
        patch.object(serverless.logger, 'error', autospec=True, spec_set=True,
                     side_effect=OSError('error logging failed')) as log,
        pytest.raises(ValueError) as caught,
    ):
        serverless.handler(None, None)

    assert caught.value is error
    log.assert_called_once_with('Pass failed: role=%s stage=%s error_type=%s',
                                'primary', stage, 'ValueError')
    scheduled_pair.runners['scheduled_neo'].run_sync.assert_called_once_with()


def test_cloud_propagates_interrupt_from_error_summary(scheduled_pair):
    """A stop signal from logging interrupts the invocation before NEO preparation."""
    signal = KeyboardInterrupt()
    scheduled_pair.prepare.side_effect = ValueError('primary failed')
    with (
        patch.object(serverless.logger, 'error', autospec=True, spec_set=True,
                     side_effect=signal) as log,
        pytest.raises(KeyboardInterrupt) as caught,
    ):
        serverless.handler(None, None)

    assert caught.value is signal
    assert scheduled_pair.prepare.call_args_list == PREPARATIONS[:1]
    scheduled_pair.parameter.assert_not_called()
    scheduled_pair.runner.assert_not_called()
    log.assert_called_once()


@pytest.mark.parametrize('role', ['primary', 'scheduled_neo'])
@pytest.mark.parametrize('stage', ['preparation', 'execution'])
def test_cloud_propagates_interrupt_from_pass(scheduled_pair, role, stage, caplog):
    """An interruption escapes the current phase without further attempts or ERROR logs."""
    pair = scheduled_pair
    signal = KeyboardInterrupt()
    if stage == 'preparation':
        pair.prepare.side_effect = [signal if name == role else prepared
                                    for name, prepared in pair.prepared.items()]
    else:
        pair.runners[role].run_sync.side_effect = signal

    with pytest.raises(KeyboardInterrupt) as caught:
        serverless.handler(None, pair.context)

    assert caught.value is signal
    assert _error_messages(caplog) == []
    if stage == 'preparation':
        assert pair.prepare.call_args_list == PREPARATIONS[:1 if role == 'primary' else 2]
        pair.runner.assert_not_called()
        pair.time_lookup.assert_not_called()
        for runner in pair.runners.values():
            runner.run_sync.assert_not_called()
    else:
        assert pair.prepare.call_args_list == PREPARATIONS
        calls = _runner_calls(pair, remaining_time_millis=pair.clock)
        run_count = 1 if role == 'primary' else 2
        assert pair.runner.call_args_list == calls[:run_count]
        sync_calls = [entry for entry in pair.timeline.mock_calls
                      if entry[0] in ('primary_sync', 'neo_sync')]
        assert sync_calls == [call.primary_sync(), call.neo_sync()][:run_count]


@pytest.mark.parametrize('previous_error', [False, True], ids=['alone', 'after-preparation'])
@pytest.mark.parametrize('prerequisite', ['dst', 'token', 'callback'])
def test_cloud_stops_when_common_prerequisite_fails(scheduled_pair, prerequisite, previous_error):
    """One shared failure ends the invocation before either Runner is created."""
    pair = scheduled_pair
    prep_error = ValueError('primary preparation failed')
    shared_error = OSError('shared setup failed')
    if previous_error:
        pair.prepare.side_effect = [prep_error, pair.prepared['scheduled_neo']]
    if prerequisite == 'callback':
        pair.time_lookup.side_effect = shared_error
    else:
        get_param = pair.parameter.side_effect

        def resolve(params, name, env_name, default=None):
            if name == prerequisite:
                raise shared_error
            return get_param(params, name, env_name, default)

        pair.parameter.side_effect = resolve

    with pytest.raises(ExceptionGroup if previous_error else OSError) as caught:
        serverless.handler(None, pair.context)

    if previous_error:
        assert caught.value.exceptions == (prep_error, shared_error)
    else:
        assert caught.value is shared_error
    pair.runner.assert_not_called()
    expected_params = [call({}, 'dst', 'DST_ACCOUNT', PRIMARY_DST)]
    if prerequisite == 'dst':
        assert pair.prepare.call_args_list == PREPARATIONS[:1]
    else:
        assert pair.prepare.call_args_list == PREPARATIONS
        expected_params.append(call({}, 'token', 'INVEST_TOKEN'))
    assert pair.parameter.call_args_list == expected_params
    if prerequisite == 'callback':
        pair.time_lookup.assert_called_once_with()
    else:
        pair.time_lookup.assert_not_called()


def test_cloud_shares_the_remaining_time_after_primary_fails(scheduled_pair):
    """NEO observes time consumed by COMPOSITE through the same callback."""
    pair = scheduled_pair
    error = ValueError('security book UID mismatch or stale market time')

    def fail_primary():
        assert pair.runner.call_args.kwargs['remaining_time_millis']() == 90_000
        pair.clock.return_value = 35_000
        raise error

    def finish_neo():
        assert pair.runner.call_args.kwargs['remaining_time_millis']() == 35_000
        return NOOP

    pair.runners['primary'].run_sync.side_effect = fail_primary
    pair.runners['scheduled_neo'].run_sync.side_effect = finish_neo
    with pytest.raises(ValueError) as caught:
        serverless.handler(None, pair.context)

    assert caught.value is error
    primary, neo = _runner_calls(pair, remaining_time_millis=pair.clock)
    assert pair.timeline.mock_calls == [
        call.prepare('COMPOSITE', 'BALANCED', warn=serverless.reporting.print_config_warning),
        call.parameter({}, 'dst', 'DST_ACCOUNT', PRIMARY_DST),
        call.prepare('NEO', 'btcusdperpa', warn=serverless.reporting.print_config_warning),
        call.parameter({}, 'token', 'INVEST_TOKEN'),
        call.time_lookup(),
        call.runner(**primary.kwargs),
        call.primary_sync(),
        call.runner(**neo.kwargs),
        call.neo_sync(),
    ]
    assert pair.clock.call_args_list == [call(), call()]
    pair.time_lookup.assert_called_once_with()


@pytest.fixture(name='real_pair')
def fixture_real_pair(scheduled_pair, monkeypatch):
    """Keep Runner's actual client lifecycle and replace its SDK and engine ports."""
    monkeypatch.delenv('FX_PAIR_UIDS', raising=False)
    contexts = [create_autospec(nullcontext, instance=True, spec_set=True) for _ in range(2)]
    clients = [sentinel.primary_client, sentinel.neo_client]
    engines = [create_autospec(AutoRepeater, instance=True, spec_set=True) for _ in range(2)]
    for context, client, engine in zip(contexts, clients, engines):
        context.__enter__.return_value = client
        engine.sync_accounts.return_value = NOOP

    with (
        patch.object(serverless, 'Runner', runner_module.Runner),
        patch.object(runner_module, 'create_strategy', autospec=True, spec_set=True),
        patch.object(runner_module, '_create_sdk_client', autospec=True, spec_set=True,
                     side_effect=contexts) as client_factory,
        patch.object(runner_module.Runner, '_create_repeater', autospec=True, spec_set=True,
                     side_effect=engines) as create_repeater,
    ):
        timeline = Mock(spec_set=['prepare', 'parameter', 'time_lookup', 'client_factory'])
        for name, mock in (
            ('prepare', scheduled_pair.prepare), ('parameter', scheduled_pair.parameter),
            ('time_lookup', scheduled_pair.time_lookup), ('client_factory', client_factory),
        ):
            timeline.attach_mock(mock, name)
        yield SimpleNamespace(pair=scheduled_pair, engines=engines, contexts=contexts,
                              clients=clients, client_factory=client_factory,
                              create_repeater=create_repeater, timeline=timeline)


@pytest.mark.parametrize('primary_state, neo_state', [
    (ExecutionState.NOOP, ExecutionState.DEFERRED),
    (ExecutionState.DEFERRED, ExecutionState.PARTIAL),
    (ExecutionState.PARTIAL, ExecutionState.FINISHED),
    (ExecutionState.FINISHED, ExecutionState.NOOP),
])
def test_cloud_success_projects_primary_outcome_and_uses_separate_clients(
        real_pair, primary_state, neo_state, caplog):
    """Two ordinary outcomes preserve the response and complete distinct account lifecycles."""
    real_pair.engines[0].sync_accounts.return_value = ExecutionOutcome(
        primary_state, 'finished', 'primary_result')
    real_pair.engines[1].sync_accounts.return_value = ExecutionOutcome(
        neo_state, 'finished', 'neo_result', (FILL_RECEIPT,))
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        response = serverless.handler(None, real_pair.pair.context)

    assert response == {
        'statusCode': 200,
        'headers': {'Content-Type': 'text/plain', 'X-Execution-Outcome': primary_state.value},
        'isBase64Encoded': False,
        'body': f'Success sync, BALANCED {PRIMARY_DST}!',
    }
    assert real_pair.timeline.mock_calls == [
        call.prepare('COMPOSITE', 'BALANCED', warn=serverless.reporting.print_config_warning),
        call.parameter({}, 'dst', 'DST_ACCOUNT', PRIMARY_DST),
        call.prepare('NEO', 'btcusdperpa', warn=serverless.reporting.print_config_warning),
        call.parameter({}, 'token', 'INVEST_TOKEN'),
        call.time_lookup(),
        call.client_factory(TOKEN, sandbox=False),
        call.client_factory(TOKEN, sandbox=False),
    ]
    assert caplog.messages == [
        f'Launch: algoritm=COMPOSITE src=BALANCED dst={PRIMARY_DST}',
        f'Pass outcome: state={primary_state.value} stage=finished reason=primary_result '
        'confirmed_orders=0',
        f'Launch: algoritm=NEO src=btcusdperpa dst={NEO_DST}',
        f'Pass outcome: state={neo_state.value} stage=finished reason=neo_result '
        'confirmed_orders=1',
    ]
    primary_client, neo_client = real_pair.client_factory.call_args_list
    assert primary_client.args[0] is neo_client.args[0]
    runner_calls = real_pair.create_repeater.call_args_list
    assert [runner_call.args[1] for runner_call in runner_calls] == real_pair.clients
    assert runner_calls[0].args[0] is not runner_calls[1].args[0]
    for runner_call, engine, context, dst in zip(
            runner_calls, real_pair.engines, real_pair.contexts, (PRIMARY_DST, NEO_DST)):
        assert runner_call.args[0].remaining_time_millis is real_pair.pair.clock
        engine.sync_accounts.assert_called_once_with(dst)
        context.__enter__.assert_called_once_with()
        context.__exit__.assert_called_once_with(None, None, None)


def test_cloud_continues_after_primary_client_close_fails(real_pair, caplog):
    """A completed sync has no success log until its Client exits cleanly."""
    error = OSError('offline client close failed')
    real_pair.contexts[0].__exit__.side_effect = error
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME), pytest.raises(OSError) as caught:
        serverless.handler(None, None)

    assert caught.value is error
    real_pair.contexts[0].__exit__.assert_called_once_with(None, None, None)
    real_pair.contexts[1].__exit__.assert_called_once_with(None, None, None)
    real_pair.engines[0].sync_accounts.assert_called_once_with(PRIMARY_DST)
    real_pair.engines[1].sync_accounts.assert_called_once_with(NEO_DST)
    assert caplog.messages == [
        f'Launch: algoritm=COMPOSITE src=BALANCED dst={PRIMARY_DST}',
        _pass_error('primary', 'execution', error),
        f'Launch: algoritm=NEO src=btcusdperpa dst={NEO_DST}',
        'Pass outcome: state=NOOP stage=finished reason=no_execution confirmed_orders=0',
    ]


@pytest.fixture(name='one_shot')
def fixture_one_shot(monkeypatch):
    """Keep the real Runner and handler on a strict offline sync mock."""
    prepared = PreparedStrategy(lambda _source: sentinel.strategy, sentinel.source, 'offline')
    engine = create_autospec(AutoRepeater, instance=True, spec_set=True)
    monkeypatch.setenv('INVEST_TOKEN', 'credential-marker')
    monkeypatch.setattr(serverless, 'configure_yc_logging', lambda: None)
    prepare = create_autospec(serverless.prepare_strategy, spec_set=True, return_value=prepared)
    monkeypatch.setattr(serverless, 'prepare_strategy', prepare)
    with (
        patch.object(runner_module, 'create_strategy', autospec=True),
        patch.object(runner_module.Runner, '_create_client', autospec=True,
                     return_value=nullcontext(sentinel.client)),
        patch.object(runner_module.Runner, '_create_repeater', autospec=True,
                     return_value=engine),
    ):
        yield prepared, engine, prepare


@pytest.mark.parametrize('outcome', [
    ExecutionOutcome(ExecutionState.NOOP, 'finished', 'no_execution'),
    ExecutionOutcome(ExecutionState.DEFERRED, 'before_sales', 'snapshot_not_ready'),
    ExecutionOutcome(ExecutionState.PARTIAL, 'after_sales', 'settlement_timeout', (FILL_RECEIPT,)),
    ExecutionOutcome(ExecutionState.FINISHED, 'finished', 'queue_completed', (FILL_RECEIPT,)),
], ids=['noop', 'deferred', 'partial', 'finished'])
def test_cloud_projects_result_to_one_header_and_one_safe_log(one_shot, caplog, outcome):
    """The HTTP body stays compatible and fill identifiers stay out of the summary."""
    _, engine, prepare = one_shot
    engine.sync_accounts.return_value = outcome
    event = {'queryStringParameters': {'algoritm': 'INDEX', 'src': 'offline', 'dst': 'dst'}}
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        response = serverless.handler(event, None)

    assert response == {
        'statusCode': 200,
        'headers': {'Content-Type': 'text/plain', 'X-Execution-Outcome': outcome.state.value},
        'isBase64Encoded': False,
        'body': 'Success sync, offline dst!',
    }
    assert caplog.messages == [
        'Launch: algoritm=INDEX src=offline dst=dst',
        f'Pass outcome: state={outcome.state.value} stage={outcome.stage} reason={outcome.reason} '
        f'confirmed_orders={len(outcome.receipts)}',
    ]
    assert [record.levelno for record in caplog.records] == [logging.INFO, logging.INFO]
    prepare.assert_called_once_with(
        'INDEX', 'offline', warn=serverless.reporting.print_config_warning)
    engine.sync_accounts.assert_called_once_with('dst')


def test_cloud_rejects_missing_result_without_success_log(one_shot, caplog):
    """An invalid finite-sync result cannot become a success response."""
    _, engine, _ = one_shot
    engine.sync_accounts.return_value = None
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME), pytest.raises(
            RuntimeError, match='cloud sync returned no execution outcome'):
        serverless.handler({'queryStringParameters': {'dst': 'dst'}}, None)
    assert all(not message.startswith('Pass outcome:') for message in caplog.messages)
    engine.sync_accounts.assert_called_once_with('dst')


def test_cloud_propagates_stopped_pass_after_fill(one_shot, caplog):
    """The original exception and accepted FILL survive both entrypoints."""
    _, engine, _ = one_shot
    stopped = OrderExecutionError('offline stop', request_id='request-id')
    cause = TimeoutError('offline timeout')
    stopped.__cause__ = cause
    receipts = (FILL_RECEIPT,)
    stopped.confirmed_receipts = receipts
    engine.sync_accounts.side_effect = stopped
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME), pytest.raises(
            OrderExecutionError) as caught:
        serverless.handler({'queryStringParameters': {'dst': 'dst'}}, None)
    assert caught.value is stopped
    assert caught.value.__cause__ is cause
    assert caught.value.request_id == 'request-id'
    assert confirmed_receipts_from_error(caught.value) is receipts
    assert all(not message.startswith('Pass outcome:') for message in caplog.messages)
    engine.sync_accounts.assert_called_once_with('dst')


@pytest.mark.parametrize('dst', ['dst', None])
def test_runner_returns_pass_outcome_or_reports_missing_destination(one_shot, caplog, dst):
    """Direct callers get the result unchanged, or a diagnostic when skipping sync."""
    prepared, engine, _ = one_shot
    outcome = ExecutionOutcome(ExecutionState.NOOP, 'finished', 'no_execution')
    engine.sync_accounts.return_value = outcome
    runner = runner_module.Runner('credential-marker', prepared, dst)
    with caplog.at_level(logging.INFO, logger=LOGGER_NAME):
        result = runner.run_sync()
    if dst is None:
        assert result is None
        engine.sync_accounts.assert_not_called()
        assert caplog.messages == [
            'Skipping trading: destination account is not set; mode=run_sync']
    else:
        assert result is outcome
        engine.sync_accounts.assert_called_once_with(dst)
        assert caplog.messages == []
