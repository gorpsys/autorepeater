# pylint: disable=too-many-arguments, too-many-positional-arguments
"""Explicit algorithm selection and isolated, one-pass index preparation."""
import json
import logging
import subprocess
import sys
from decimal import Decimal
from pathlib import Path
from test.test_strategy_contract import contract_case
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, create_autospec, patch

import pytest

from autorepeater import account_config, strategies
from autorepeater import index_config
from autorepeater import composite_config
from autorepeater import reporting
from autorepeater import runner as runner_module
from autorepeater import serverless
from autorepeater.index_config import load_index_configs, select_index_config
from autorepeater.account_strategy import PreparedAccountSource
from autorepeater.account_config import AccountConfig
from autorepeater.execution import ExecutionOutcome, ExecutionState
from autorepeater.strategy_contract import AlgorithmDefinition, UnsupportedSourceError
from scripts import check_imoex_strategy as calibration
import main as cli

pytestmark = pytest.mark.usefixtures('named_accounts')
NOOP = ExecutionOutcome(ExecutionState.NOOP, 'finished', 'no_execution')


@pytest.fixture(autouse=True)
def selection_environment(monkeypatch):
    """Every selection has controlled paths and a private registry."""
    monkeypatch.delenv('INDEX_CONFIG_DIR', raising=False)
    monkeypatch.delenv('IMOEX_CONFIG_PATH', raising=False)
    monkeypatch.delenv('ACCOUNT_CONFIG_PATH', raising=False)
    monkeypatch.delenv('COMPOSITE_CONFIG_DIR', raising=False)
    for name in ('ALGORITM', 'SRC_ACCOUNT', 'DST_ACCOUNT', 'INVEST_TOKEN', 't_token',
                 'NEO_CONFIG_DIR'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(strategies, 'ALGORITHMS', dict(strategies.ALGORITHMS))


@pytest.fixture(name='documents')
def fixture_documents(tmp_path, monkeypatch):
    """Return a writer for small, independently valid index documents."""
    monkeypatch.setenv('INDEX_CONFIG_DIR', str(tmp_path))

    def write(filename, name='GOOD', **changes):
        payload = {
            'allocation_drift_limits': [
                {'budget_from': '0', 'budget_to': None,
                 'upper_inclusive': False, 'limit': '0'}],
            'name': name, 'max_lot_weight_error': '0.05', 'reserve': '0.01',
            'instruments': [{
                'ticker': 'ONE', 'effective_quantity': '1', 'free_float': '1',
                'weight_limit': '1', 'reference_price': '10',
                'reference_weight': '100', 'reference_index_capitalization': '10',
            }],
            **changes,
        }
        path = tmp_path / filename
        path.write_text(json.dumps(payload), encoding='utf-8')
        return path

    return write


@pytest.mark.parametrize('algoritm', [None, '', ' ', 'account', ' ACCOUNT', 'INDEX ', 1, []])
def test_algorithm_required_and_exact(algoritm):
    """No source spelling implicitly selects a registered algorithm."""
    with pytest.raises(ValueError, match='algoritm'):
        strategies.prepare_strategy(algoritm, '123')


def test_registration_prepares_once_without_creating(monkeypatch):
    """The saved factory and opaque input survive later registry changes."""
    opaque = object()
    strategy = Mock(spec_set=[
        'load_snapshot', 'allocation_profile', 'build_plan', 'event_accounts', 'should_rebalance'])
    prepare = Mock(side_effect=lambda src, context: opaque)
    create = Mock(return_value=strategy)
    strategies.register_algorithm('CUSTOM', AlgorithmDefinition(prepare, create))
    monkeypatch.setenv('INDEX_CONFIG_DIR', '/missing-index')
    monkeypatch.setenv('IMOEX_CONFIG_PATH', '/also-missing')
    prepared = strategies.prepare_strategy('CUSTOM', 'own-source')
    create.assert_not_called()
    prepare.assert_called_once_with('own-source', ANY)
    monkeypatch.delitem(strategies.ALGORITHMS, 'CUSTOM')
    assert strategies.create_strategy(prepared) is strategy
    create.assert_called_once_with(opaque)
    prepare.assert_called_once_with('own-source', ANY)


def test_selected_valid_config_survives_foreign_errors(documents, tmp_path, caplog):
    """Foreign schema errors and unreadable JSON warn once and do not block GOOD."""
    good = documents('renamed.json')
    bad = documents('bad.json', 'BAD', reserve='NaN')
    broken = tmp_path / 'broken.json'
    broken.write_text('{"name": "GOOD",', encoding='utf-8')
    with patch('builtins.open', wraps=open) as reads:
        prepared = strategies.prepare_strategy('INDEX', 'GOOD', warn=reporting.print_config_warning)
        assert len(caplog.records) == 2
        strategy = strategies.create_strategy(prepared)
        assert len(caplog.records) == 2
    assert strategy.config.name == 'GOOD'
    assert sorted(str(item.args[0]) for item in reads.call_args_list) == sorted(
        map(str, [good, bad, broken]))
    assert any(str(bad) in record.message and 'reserve' in record.message
               and 'BAD' in record.message
               for record in caplog.records)
    assert any(str(broken) in record.message for record in caplog.records)
    with pytest.raises(ValueError):
        load_index_configs()


@pytest.mark.parametrize('consumer', ['create', 'runner'])
def test_prepared_config_does_not_reload_after_file_mutation(documents, consumer):
    """Creation uses the prepared document; only a new launch sees a changed file."""
    documents('one.json')
    prepared = strategies.prepare_strategy('INDEX', 'GOOD')
    documents('one.json', reserve='0.02')
    with patch.object(index_config, 'read_index_document',
                      side_effect=AssertionError('creation must not read files')):
        strategy = (strategies.create_strategy(prepared) if consumer == 'create'
                    else runner_module.Runner('token', prepared, 'dst').strategy)
    assert strategy.config.reserve == Decimal('0.01')
    next_prepared = strategies.prepare_strategy('INDEX', 'GOOD')
    assert strategies.create_strategy(next_prepared).config.reserve == Decimal('0.02')


@pytest.mark.parametrize('name', ['123456', 'ACCOUNT', 'INDEX'])
def test_config_namespace_independent_of_algorithms(documents, name):
    """Numeric names and algorithm names are valid INDEX sources."""
    documents('unrelated.json', name)
    assert strategies.create_strategy(
        strategies.prepare_strategy('INDEX', name)).config.name == name
    with pytest.raises(ValueError):
        strategies.prepare_strategy('ACCOUNT', 'IMOEX')


def test_duplicate_selected_name_counts_invalid_body(documents):
    """A readable duplicate cannot disappear because its body is invalid."""
    documents('one.json')
    documents('two.json', reserve='NaN')
    with pytest.raises(ValueError, match='duplicate.*GOOD'):
        strategies.prepare_strategy('INDEX', 'GOOD')


def test_foreign_duplicate_warns_once(documents, caplog):
    """Duplicate foreign names do not stop a unique selected index."""
    documents('one.json')
    documents('two.json', 'OTHER')
    documents('three.json', 'OTHER')
    strategies.prepare_strategy('INDEX', 'GOOD', warn=reporting.print_config_warning)
    assert len(caplog.records) == 1
    assert 'duplicate' in caplog.messages[0] and 'OTHER' in caplog.messages[0]


def test_foreign_invalid_duplicate_warns_once_per_problem(documents, caplog):
    """A foreign invalid body and readable duplicate each produce one diagnostic."""
    documents('good.json')
    documents('one.json', 'OTHER')
    documents('two.json', 'OTHER', reserve='NaN')
    prepared = strategies.prepare_strategy('INDEX', 'GOOD', warn=reporting.print_config_warning)
    strategies.create_strategy(prepared)
    assert len(caplog.records) == 2
    assert sum('reserve' in message for message in caplog.messages) == 1
    assert sum(message.startswith('duplicate strategy name:')
               for message in caplog.messages) == 1


def test_missing_name_with_unreadable_files_lists_paths(documents, tmp_path):
    """Malformed JSON is never guessed from its filename or apparent name text."""
    documents('one.json')
    broken = tmp_path / 'MISSING.json'
    broken.write_text('{"name":"MISSING",', encoding='utf-8')
    with pytest.raises(ValueError) as error:
        strategies.prepare_strategy('INDEX', 'MISSING')
    assert 'MISSING' in str(error.value) and str(broken) in str(error.value)


def test_selected_schema_error_stops_before_factory_and_client(documents, monkeypatch):
    """The selected candidate's saved error is raised before construction."""
    path = documents('bad.json', reserve='NaN')
    definition = strategies.ALGORITHMS['INDEX']
    factory = Mock(wraps=definition.create)
    monkeypatch.setitem(strategies.ALGORITHMS, 'INDEX',
                        AlgorithmDefinition(definition.prepare_source, factory))
    with patch.object(runner_module, 'Client') as client:
        with pytest.raises(ValueError) as error:
            strategies.prepare_strategy('INDEX', 'GOOD')
        assert str(path) in str(error.value)
        assert 'GOOD' in str(error.value) and 'reserve' in str(error.value)
        factory.assert_not_called()
        client.assert_not_called()


@pytest.mark.parametrize('algoritm, src', [('ACCOUNT', '00123'), ('CUSTOM', 'own-format')])
def test_independent_algorithm_never_reads_index_settings(algoritm, src):
    """The meaning of src belongs to its registration, with no index environment access."""
    if algoritm == 'CUSTOM':
        strategies.register_algorithm('CUSTOM', AlgorithmDefinition(
            lambda value, context: value, Mock()))
    with patch.object(index_config, '_index_paths',
                      side_effect=AssertionError('index settings read')) as paths:
        prepared = strategies.prepare_strategy(algoritm, src)
    if algoritm == 'ACCOUNT':
        assert prepared.prepared_source == PreparedAccountSource(
            src, AccountConfig(src, src, Decimal('0.01'), Decimal('0.0092')))
    else:
        assert prepared.prepared_source == src
    paths.assert_not_called()


@pytest.mark.parametrize('chosen', ['GOOD', 'BAD'])
def test_unreadable_foreign_file_is_independently_diagnosed(documents, chosen, caplog):
    """One file's read failure preserves the usable file and the problematic path."""
    good = documents('good.json')
    bad = documents('bad.json', 'BAD')
    with patch.object(index_config, 'read_index_document',
                      side_effect=[PermissionError('cannot read'),
                                   json.loads(good.read_text(encoding='utf-8'))]) as read:
        if chosen == 'GOOD':
            assert select_index_config(chosen, warn=reporting.print_config_warning).name == 'GOOD'
        else:
            with pytest.raises(ValueError) as error:
                select_index_config(chosen, warn=reporting.print_config_warning)
            assert str(bad) in str(error.value)
        assert read.call_count == 2
    assert len(caplog.records) == 1
    assert str(bad) in caplog.messages[0] and 'cannot read' in caplog.messages[0]


@pytest.mark.parametrize('name', [None, '', ' ', 'BAD NAME', 1])
def test_invalid_registration_name(name):
    """Registration cannot normalize invalid names into valid ones."""
    with pytest.raises(ValueError):
        strategies.register_algorithm(name, AlgorithmDefinition(Mock(), Mock()))


def test_duplicate_registration_rejected():
    """Even the same definition cannot silently replace an existing registration."""
    with pytest.raises(ValueError, match='duplicate'):
        strategies.register_algorithm('ACCOUNT', strategies.ALGORITHMS['ACCOUNT'])


@pytest.mark.parametrize('definition', [
    None, Mock(), AlgorithmDefinition(None, Mock()), AlgorithmDefinition(Mock(), None),
])
def test_invalid_registration_definition(definition):
    """Both registration operations must be callable."""
    with pytest.raises(TypeError, match='callable'):
        strategies.register_algorithm('CUSTOM', definition)


def test_old_creation_interface_is_removed():
    """Callers must prepare a source explicitly before creating or running it."""
    assert not hasattr(strategies, 'validate_src')
    assert not hasattr(strategies, 'NAMED_STRATEGIES')
    assert not hasattr(serverless, 'DEFAULT_SRC_ACCOUNT')
    with pytest.raises(TypeError, match='PreparedStrategy'):
        runner_module.Runner('token', '123', 'dst')


def write_foreign_selection_documents(documents, tmp_path, foreign):
    """Put one foreign catalog problem next to the valid selected document."""
    if foreign == 'schema':
        documents('bad.json', 'BAD', reserve='NaN')
    elif foreign == 'syntax':
        (tmp_path / 'bad.json').write_text('{', encoding='utf-8')
    elif foreign == 'missing_name':
        (tmp_path / 'bad.json').write_text('{}', encoding='utf-8')
    elif foreign == 'duplicate_key':
        path = documents('bad.json', 'GOOD')
        path.write_text(path.read_text(encoding='utf-8')[:-1] + ', "reserve": "0.01"}',
                        encoding='utf-8')
    elif foreign == 'unknown_root':
        documents('bad.json', 'BAD', min_position_vaule='30')
    elif foreign == 'unknown_instrument':
        path = documents('bad.json', 'BAD')
        path.write_text(path.read_text(encoding='utf-8').replace(
            '"ticker": "ONE"', '"ticker": "ONE", "reference_price_curreny": "RUB"'),
            encoding='utf-8')
    else:
        documents('bad.json', 'BAD')
        documents('duplicate.json', 'BAD')


def check_warning_before_parameter_read(caplog):
    """Keep the real parameter read and assert the catalog warning precedes it."""
    get_param = serverless.get_param

    def read_parameter(params, name, env_name, default=None):
        assert len(caplog.records) == 1
        assert 'bad.json' in caplog.messages[0]
        return get_param(params, name, env_name, default)

    return read_parameter


@pytest.mark.parametrize('entrypoint', ['cli', 'cloud', 'runner'])
@pytest.mark.parametrize('foreign', [
    'schema', 'syntax', 'missing_name', 'duplicate',
    'duplicate_key', 'unknown_root', 'unknown_instrument'])
def test_launch_prepares_and_warns_once(documents, tmp_path, monkeypatch, caplog,
                                        entrypoint, foreign):
    """All application launches use one preparation, read pass, and warning pass."""
    caplog.set_level(logging.WARNING, logger='tinkoffBot')
    documents('good.json')
    write_foreign_selection_documents(documents, tmp_path, foreign)
    monkeypatch.setenv('INVEST_TOKEN', 'synthetic-token')
    monkeypatch.setenv('SRC_ACCOUNT', 'GOOD')
    monkeypatch.setenv('ALGORITM', 'INDEX')
    monkeypatch.setenv('DST_ACCOUNT', 'dst')
    monkeypatch.setattr(sys, 'argv', ['main.py', '--algoritm', 'INDEX', '-s', 'GOOD', '-d', 'dst'])
    selected_definition = strategies.ALGORITHMS['INDEX']
    prepare = Mock(wraps=selected_definition.prepare_source)
    create = Mock(wraps=selected_definition.create)
    monkeypatch.setitem(strategies.ALGORITHMS, 'INDEX', AlgorithmDefinition(prepare, create))
    engine = create_autospec(runner_module.AutoRepeater, instance=True, spec_set=True)
    engine.sync_accounts.return_value = NOOP
    with patch.object(index_config, 'read_index_document',
                      wraps=index_config.read_index_document) as read, \
            patch.object(runner_module, 'Client', autospec=True, spec_set=True) as client, \
            patch.object(cli, 'configure_local_logging', autospec=True), \
            patch.object(serverless, 'configure_yc_logging'), \
            patch.object(serverless, 'get_param', autospec=True, spec_set=True,
                         side_effect=check_warning_before_parameter_read(caplog)), \
            patch.object(runner_module, 'print_all_portfolio'), \
            patch.object(runner_module.Runner, '_create_repeater', autospec=True, spec_set=True,
                         return_value=engine):
        if entrypoint == 'cli':
            cli.main()
        elif entrypoint == 'cloud':
            result = serverless.handler({'queryStringParameters': {}}, None)
            assert result['body'] == 'Success sync, GOOD dst!'
        else:
            prepared = strategies.prepare_strategy('INDEX', 'GOOD',
                                                   warn=reporting.print_config_warning)
            client.assert_not_called()
            runner_module.Runner('synthetic-token', prepared, 'dst').run_sync()
        prepare.assert_called_once_with('GOOD', ANY)
        create.assert_called_once()
        assert sorted(str(item.args[0]) for item in read.call_args_list) == sorted(
            str(path) for path in tmp_path.glob('*.json'))
        assert len(caplog.records) == 1
        assert 'bad.json' in caplog.messages[0]
        client.assert_called_once()
        if entrypoint == 'cli':
            engine.mainflow.assert_called_once_with('dst')
        else:
            engine.sync_accounts.assert_called_once_with('dst')


def write_strict_selection_document(tmp_path, monkeypatch, algoritm, problem, diagnostic):
    """Keep valid fields intact while damaging one selected file before preparation."""
    module = Path(index_config.__file__).parent
    relative, variable = {
        'ACCOUNT': ('configs/account/account.json', 'ACCOUNT_CONFIG_PATH'),
        'COMPOSITE': ('configs/composite/balanced.json', 'COMPOSITE_CONFIG_DIR'),
        'INDEX': ('configs/gold.json', 'INDEX_CONFIG_DIR'),
    }[algoritm]
    if algoritm == 'ACCOUNT':
        monkeypatch.delenv('ACCOUNT_CONFIG_DIR', raising=False)
        payload = {'name': 'GOOD', 'source_account_id': '00123', 'reserve': '0.01',
                   'allocation_drift_limit': '0.0092'}
    else:
        payload = json.loads((module / relative).read_text(encoding='utf-8'))
        payload['name'] = 'GOOD'
    encoded = json.dumps(payload)
    if problem == 'duplicate':
        encoded = encoded[:-1] + f', "{diagnostic}": "{payload[diagnostic]}"}}'
    elif problem == 'unknown_root':
        encoded = encoded[:-1] + f', "{diagnostic}": "30"}}'
    elif problem == 'decimal':
        payload[diagnostic] = 'bad'
        encoded = json.dumps(payload)
    else:
        payload['instruments'][0][diagnostic] = 'RUB'
        encoded = json.dumps(payload)
    path = tmp_path / 'different-filename.json'
    path.write_text(encoded, encoding='utf-8')
    monkeypatch.setenv(variable, str(path if algoritm == 'ACCOUNT' else tmp_path))
    return path


@pytest.mark.parametrize('entrypoint', ['cli', 'cloud'])
@pytest.mark.parametrize('algoritm, module, field', [
    ('ACCOUNT', account_config, 'reserve'),
    ('INDEX', index_config, 'reserve'),
    ('COMPOSITE', composite_config, 'component_drift_limit'),
])
def test_selected_decimal_chain_precedes_credentials_runner_and_client(
        tmp_path, monkeypatch, caplog, entrypoint, algoritm, module, field, config_error_capture):
    """Every launch preserves real nested causes and stops before effect boundaries."""
    path = write_strict_selection_document(tmp_path, monkeypatch, algoritm, 'decimal', field)
    monkeypatch.setattr(sys, 'argv', ['main.py', '--algoritm', algoritm, '-s', 'GOOD'])
    capture = config_error_capture(getattr(module, f'validate_{algoritm.lower()}_config'))
    reader = getattr(module, f'read_{algoritm.lower()}_document')
    effects = {}
    with patch.object(module, reader.__name__, autospec=True, spec_set=True,
                      side_effect=reader) as read, \
            patch.object(module, capture.validate.__name__, autospec=True, spec_set=True,
                         side_effect=capture.side_effect) as validator, \
            patch.object(cli if entrypoint == 'cli' else serverless, 'Runner',
                         autospec=True, spec_set=True) as effects['launch'], \
            patch.object(runner_module, 'Client', autospec=True,
                         spec_set=True) as effects['client'], \
            patch.object(cli, 'os', autospec=True, spec_set=True) as effects['credentials'], \
            patch.object(serverless, 'get_param', autospec=True, spec_set=True,
                         side_effect=AssertionError('credentials read')) as effects['parameters'], \
            patch.object(serverless, 'configure_yc_logging', autospec=True, spec_set=True):
        with pytest.raises(ValueError) as caught:
            if entrypoint == 'cli':
                cli.main()
            else:
                serverless.handler({'queryStringParameters': {
                    'algoritm': algoritm, 'src': 'GOOD'}}, None)
    assert field in str(capture.assert_chain(caught, path))
    read.assert_called_once_with(path)
    validator.assert_called_once()
    assert effects['credentials'].mock_calls == []
    effects['launch'].assert_not_called()
    effects['client'].assert_not_called()
    effects['parameters'].assert_not_called()
    if entrypoint == 'cloud':
        assert caplog.messages == [
            'Pass failed: role=primary stage=preparation error_type=ValueError']
        assert caplog.records[0].levelno == logging.ERROR
    else:
        assert not caplog.records


@pytest.mark.parametrize('entrypoint', ['cli', 'cloud'])
@pytest.mark.parametrize('algoritm, problem, diagnostic', [
    ('ACCOUNT', 'duplicate', 'reserve'),
    ('ACCOUNT', 'unknown_root', 'allocation_drift_limt'),
    ('COMPOSITE', 'duplicate', 'component_drift_limit'),
    ('INDEX', 'duplicate', 'reserve'),
    ('INDEX', 'unknown_root', 'min_position_vaule'),
    ('INDEX', 'unknown_instrument', 'reference_price_curreny'),
])
def test_strict_config_failure_precedes_credentials_and_construction(
        tmp_path, monkeypatch, caplog, entrypoint, algoritm, problem, diagnostic):
    """Both entrypoints reject ambiguity before credentials, Runner, or SDK effects."""
    path = write_strict_selection_document(tmp_path, monkeypatch, algoritm, problem, diagnostic)
    monkeypatch.setattr(sys, 'argv', ['main.py', '--algoritm', algoritm, '-s', 'GOOD'])
    with patch.object(cli if entrypoint == 'cli' else serverless, 'Runner',
                      autospec=True, spec_set=True) as launch, \
            patch.object(runner_module, 'Client', autospec=True, spec_set=True) as client, \
            patch.object(cli, 'os', autospec=True, spec_set=True) as credentials, \
            patch.object(serverless, 'get_param', autospec=True, spec_set=True,
                         side_effect=AssertionError('credentials read')) as parameters, \
            patch.object(serverless, 'configure_yc_logging', autospec=True, spec_set=True), \
            patch('builtins.open', wraps=open) as read:
        with pytest.raises(ValueError) as error:
            if entrypoint == 'cli':
                cli.main()
            else:
                serverless.handler({'queryStringParameters': {
                    'algoritm': algoritm, 'src': 'GOOD'}}, None)
        assert str(path) in str(error.value)
        if problem == 'duplicate':
            assert 'unsupported src: GOOD' in str(error.value)
            assert any('duplicate' in message and diagnostic in message
                       and str(path) in message for message in caplog.messages)
        else:
            assert diagnostic in str(error.value)
        assert [item.args[0] for item in read.call_args_list] == [path]
        launch.assert_not_called()
        client.assert_not_called()
        assert credentials.mock_calls == []
        parameters.assert_not_called()


@pytest.mark.parametrize('arguments', [[], ['-s', '123'], ['--algoritm', 'ACCOUNT']])
def test_cli_missing_required_arguments_before_credentials(monkeypatch, arguments):
    """Argparse requires both fields without consulting credentials or Runner."""
    monkeypatch.setattr(sys, 'argv', ['main.py', *arguments])
    with patch.object(cli, 'Runner') as runner, patch.object(cli, 'os') as environment:
        with pytest.raises(SystemExit) as error:
            cli.main()
        assert error.value.code == 2
        runner.assert_not_called()
        assert environment.mock_calls == []


@pytest.mark.parametrize('algoritm', ['', ' ', 'account', 'UNKNOWN'])
def test_cli_invalid_algorithm_before_credentials(monkeypatch, algoritm):
    """Registry validation, rather than argparse choices, rejects algorithm names."""
    monkeypatch.setattr(sys, 'argv', ['main.py', '--algoritm', algoritm, '-s', '123'])
    with patch.object(cli, 'Runner') as runner, patch.object(cli, 'os') as environment:
        with pytest.raises(ValueError, match='algoritm'):
            cli.main()
        runner.assert_not_called()
        assert environment.mock_calls == []


@pytest.mark.parametrize('location, algoritm', [
    *[('query', value) for value in [None, '', ' ', 'account', 'UNKNOWN']],
    *[('environment', value) for value in ['', ' ', 'account', 'UNKNOWN']],
])
def test_cloud_invalid_algorithm_before_credentials(monkeypatch, location, algoritm):
    """A present invalid query never falls back to a valid environment algorithm."""
    query = {'src': '123'}
    if location == 'query':
        query['algoritm'] = algoritm
        monkeypatch.setenv('ALGORITM', 'ACCOUNT')
    elif location == 'environment' and algoritm is not None:
        monkeypatch.setenv('ALGORITM', algoritm)
    with patch.object(serverless, 'Runner') as runner, \
            patch.object(serverless, 'configure_yc_logging'), \
            patch.object(serverless, 'get_param', side_effect=AssertionError('credentials read')):
        with pytest.raises(ValueError, match='algoritm'):
            serverless.handler({'queryStringParameters': query}, None)
        runner.assert_not_called()


def test_cloud_query_algorithm_priority(monkeypatch):
    """Query ACCOUNT overrides invalid ALGORITM and leaves token/dst fallbacks intact."""
    monkeypatch.setenv('ALGORITM', 'UNKNOWN')
    monkeypatch.setenv('SRC_ACCOUNT', 'INVALID')
    monkeypatch.setenv('t_token', 'legacy-token')
    with patch.object(serverless, 'Runner') as runner, \
            patch.object(serverless, 'configure_yc_logging'):
        runner.return_value.run_sync.return_value = NOOP
        result = serverless.handler({'queryStringParameters': {
            'algoritm': 'ACCOUNT', 'src': '00123'}}, None)
    prepared = runner.call_args.kwargs['prepared_strategy']
    assert prepared.prepared_source.src == '00123'
    assert runner.call_args.kwargs['token'] == 'legacy-token'
    assert result['body'] == f'Success sync, 00123 {serverless.DEFAULT_DST_ACCOUNT}!'


@pytest.mark.parametrize('algoritm', ['ACCOUNT', 'INDEX'])
@pytest.mark.parametrize('query', [{}, {'src': None}, {'src': ''}, {'src': ' '}])
def test_cloud_requires_explicit_source(monkeypatch, query, algoritm):
    """Nondefault algorithms require a source; empty values never fall back."""
    monkeypatch.setenv('ALGORITM', algoritm)
    if query:
        monkeypatch.setenv('SRC_ACCOUNT', '123')
    with patch.object(serverless, 'Runner') as runner, \
            patch.object(serverless, 'configure_yc_logging'), \
            patch.object(serverless, 'get_param', side_effect=AssertionError('credentials read')):
        with pytest.raises(ValueError, match='src is required'):
            serverless.handler({'queryStringParameters': query}, None)
        runner.assert_not_called()


@pytest.mark.parametrize('event', [
    None, {}, {'queryStringParameters': None}, {'queryStringParameters': {}},
    pytest.param({
        'messages': [{
            'event_metadata': {
                'event_type': 'yandex.cloud.events.serverless.triggers.TimerMessage',
            },
            'details': {'payload': json.dumps({'algoritm': 'ACCOUNT', 'src': '00123'})},
        }],
    }, id='timer-with-selector-payload'),
])
def test_cloud_defaults_to_balanced_then_neo(monkeypatch, event):
    """The default cloud passes are independent of the invocation envelope."""
    monkeypatch.setenv('INVEST_TOKEN', 'synthetic-token')
    with patch.object(serverless, 'Runner', autospec=True) as runner, \
            patch.object(serverless, 'configure_yc_logging'), \
            patch.object(index_config, 'read_index_document',
                         wraps=index_config.read_index_document) as read, \
            patch.object(composite_config, 'read_composite_document',
                         wraps=composite_config.read_composite_document) as composite_read:
        runner.return_value.run_sync.return_value = NOOP
        result = serverless.handler(event, None)
    first, second = runner.call_args_list
    prepared = first.kwargs['prepared_strategy']
    strategy = strategies.create_strategy(prepared)
    assert strategy.source.name == 'BALANCED'
    assert [(item.algoritm, item.src, str(item.weight)) for item in strategy.source.components] == [
        ('INDEX', 'IMOEX', '0.684210526'),
        ('INDEX', 'OBLG', '0.210526316'),
        ('INDEX', 'GOLD', '0.105263158')]
    assert sum(item.weight for item in strategy.source.components) == Decimal('1')
    assert [child.config.name for child in strategy.children] == ['IMOEX', 'OBLG', 'GOLD']
    assert [child.config.reserve for child in strategy.children] == [
        Decimal('0.01'), Decimal('0.006'), Decimal('0.006')]
    paths = list(Path(index_config.__file__).with_name('configs').glob('*.json'))
    assert sorted(str(item.args[0]) for item in read.call_args_list) == sorted(map(str, paths * 3))
    composite_read.assert_called_once_with(
        Path(composite_config.__file__).parent / 'configs/composite/balanced.json')
    assert first == call(token='synthetic-token', prepared_strategy=prepared,
                         dst=serverless.DEFAULT_DST_ACCOUNT)
    assert second.kwargs['dst'] == '2193248994'
    assert second.kwargs['prepared_strategy'].source_display == 'btcusdperpa'
    assert runner.return_value.method_calls == [call.run_sync(), call.run_sync()]
    assert result['body'] == f'Success sync, BALANCED {serverless.DEFAULT_DST_ACCOUNT}!'


def test_cloud_nonempty_query_keeps_default_primary_without_neo(monkeypatch):
    """Specifying the default destination still suppresses the scheduled NEO pass."""
    monkeypatch.setenv('INVEST_TOKEN', 'synthetic-token')
    event = {'queryStringParameters': {'dst': serverless.DEFAULT_DST_ACCOUNT}}
    with patch.object(serverless, 'Runner', autospec=True, spec_set=True) as runner, \
            patch.object(serverless, 'configure_yc_logging'):
        runner.return_value.run_sync.return_value = NOOP
        result = serverless.handler(event, None)
    runner.assert_called_once_with(token='synthetic-token', prepared_strategy=ANY,
                                   dst=serverless.DEFAULT_DST_ACCOUNT)
    runner.return_value.run_sync.assert_called_once_with()
    assert result['body'] == f'Success sync, BALANCED {serverless.DEFAULT_DST_ACCOUNT}!'


@pytest.mark.parametrize('event', [False, True, 0, 1, '', 'event', [], ['event']])
def test_cloud_rejects_invalid_event_before_credentials(event):
    """Malformed envelopes fail at the transport boundary, not in SDK code."""
    with patch.object(serverless, 'Runner', autospec=True, spec_set=True) as runner, \
            patch.object(serverless, 'configure_yc_logging'), \
            patch.object(serverless, 'get_param', side_effect=AssertionError('credentials read')):
        with pytest.raises(ValueError, match='event must be an object or null'):
            serverless.handler(event, None)
        runner.assert_not_called()


@pytest.mark.parametrize('query', [False, True, 0, 1, '', 'query', [], ['dst']])
def test_cloud_rejects_invalid_query_before_credentials(query):
    """Even falsey non-object query values are invalid, rather than missing."""
    with patch.object(serverless, 'Runner', autospec=True, spec_set=True) as runner, \
            patch.object(serverless, 'configure_yc_logging'), \
            patch.object(serverless, 'get_param', side_effect=AssertionError('credentials read')):
        with pytest.raises(ValueError, match='queryStringParameters must be an object or null'):
            serverless.handler({'queryStringParameters': query}, None)
        runner.assert_not_called()


@pytest.mark.parametrize('dst', ['', ' ', '\t\n', None, False, True, 0, 1, [], {}, ['dst']])
def test_cloud_rejects_explicit_invalid_destination(monkeypatch, dst):
    """An explicit invalid destination cannot silently choose another account."""
    monkeypatch.setenv('DST_ACCOUNT', 'another-owned-account')
    with patch.object(serverless, 'Runner', autospec=True, spec_set=True) as runner, \
            patch.object(serverless, 'configure_yc_logging'), \
            patch.object(serverless, 'get_param', side_effect=AssertionError('credentials read')):
        with pytest.raises(ValueError, match='dst must be a nonempty string'):
            serverless.handler({'queryStringParameters': {'dst': dst}}, None)
        runner.assert_not_called()


def test_cloud_preparation_error_precedes_explicit_invalid_destination(caplog):
    """Explicit requests report preparation first without resolving dst or credentials."""
    error = ValueError('private exception details')
    request = {'queryStringParameters': {'dst': '', 'token': 'private-token'}}
    with (
        patch.object(serverless, 'configure_yc_logging', autospec=True, spec_set=True),
        patch.object(serverless, 'prepare_strategy', autospec=True, spec_set=True,
                     side_effect=error) as prepare,
        patch.object(serverless, 'get_param', autospec=True, spec_set=True) as parameter,
        patch.object(serverless, 'Runner', autospec=True, spec_set=True) as runner,
        patch.object(runner_module, 'Client', autospec=True, spec_set=True) as client,
        pytest.raises(ValueError) as caught,
    ):
        serverless.handler(request, None)

    assert caught.value is error
    assert caplog.messages == ['Pass failed: role=primary stage=preparation error_type=ValueError']
    prepare.assert_called_once_with('COMPOSITE', 'BALANCED', warn=reporting.print_config_warning)
    parameter.assert_not_called()
    runner.assert_not_called()
    client.assert_not_called()


@pytest.mark.parametrize('destination', ['2141399550', 'configured-account'])
def test_cloud_failed_default_preparation_still_resolves_effective_destination(
        monkeypatch, destination):
    """The effective primary account decides whether NEO still has a pass."""
    monkeypatch.setenv('DST_ACCOUNT', destination)
    monkeypatch.setenv('INVEST_TOKEN', 'synthetic-token')
    error = ValueError('primary config error')
    scheduled = strategies.prepare_strategy('NEO', 'btcusdperpa')
    with (
        patch.object(serverless, 'configure_yc_logging', autospec=True, spec_set=True),
        patch.object(serverless, 'prepare_strategy', autospec=True, spec_set=True,
                     side_effect=[error, scheduled]) as prepare,
        patch.object(serverless, 'get_param', autospec=True, spec_set=True,
                     side_effect=serverless.get_param) as parameter,
        patch.object(serverless, 'Runner', autospec=True, spec_set=True) as runner,
        patch.object(runner_module, 'Client', autospec=True, spec_set=True) as client,
        pytest.raises(ValueError) as caught,
    ):
        runner.return_value.run_sync.return_value = NOOP
        serverless.handler(None, None)

    assert caught.value is error
    expected_prepare = [call('COMPOSITE', 'BALANCED', warn=reporting.print_config_warning)]
    expected_params = [call({}, 'dst', 'DST_ACCOUNT', '2141399550')]
    if destination == '2141399550':
        expected_prepare.append(call('NEO', 'btcusdperpa', warn=reporting.print_config_warning))
        expected_params.append(call({}, 'token', 'INVEST_TOKEN'))
        runner.assert_called_once_with(token='synthetic-token', prepared_strategy=scheduled,
                                       dst='2193248994')
        runner.return_value.run_sync.assert_called_once_with()
    else:
        runner.assert_not_called()
    assert prepare.call_args_list == expected_prepare
    assert parameter.call_args_list == expected_params
    client.assert_not_called()


@pytest.mark.parametrize('dst', ['0', '00123', 'sandbox-account-uid', ' 00123 '])
def test_cloud_destination_is_an_opaque_string(monkeypatch, dst):
    """Valid account identifiers are neither parsed nor stripped."""
    monkeypatch.setenv('DST_ACCOUNT', 'another-owned-account')
    monkeypatch.setenv('INVEST_TOKEN', 'synthetic-token')
    with patch.object(serverless, 'Runner', autospec=True, spec_set=True) as runner, \
            patch.object(serverless, 'configure_yc_logging'):
        runner.return_value.run_sync.return_value = NOOP
        serverless.handler({'queryStringParameters': {'dst': dst}}, None)
    assert runner.call_args.kwargs['dst'] == dst
    runner.return_value.run_sync.assert_called_once_with()


@pytest.mark.parametrize('destination', [None, '', '2141399550', 'configured-account'])
@pytest.mark.parametrize('primary', ['COMPOSITE', 'NEO'])
def test_cloud_default_neo_pass_respects_primary_selection(monkeypatch, destination, primary):
    """Only the default primary selection adds the second account."""
    monkeypatch.setenv('INVEST_TOKEN', 'synthetic-token')
    if destination is not None:
        monkeypatch.setenv('DST_ACCOUNT', destination)
    if primary == 'NEO':
        monkeypatch.setenv('ALGORITM', 'NEO')
        monkeypatch.setenv('SRC_ACCOUNT', 'btcusdperpa')

    def remaining_time():
        return 90_000

    with patch.object(serverless, 'Runner', autospec=True, spec_set=True) as runner, \
            patch.object(serverless, 'configure_yc_logging'):
        runner.return_value.run_sync.return_value = NOOP
        result = serverless.handler(None, SimpleNamespace(
            get_remaining_time_in_millis=remaining_time))
    assert result['headers']['X-Execution-Outcome'] == 'NOOP'
    primary_call = runner.call_args_list[0].kwargs
    assert primary_call['dst'] == (destination or serverless.DEFAULT_DST_ACCOUNT)
    prepared = primary_call['prepared_strategy']
    if primary == 'COMPOSITE':
        assert prepared.prepared_source.name == 'BALANCED'
    else:
        assert prepared.prepared_source.target_lots == 20
    if primary == 'COMPOSITE' and primary_call['dst'] == '2141399550':
        scheduled = runner.call_args_list[1].kwargs
        assert scheduled['dst'] == '2193248994'
        assert scheduled['token'] == primary_call['token'] == 'synthetic-token'
        assert scheduled['remaining_time_millis'] is remaining_time
        neo = strategies.create_strategy(scheduled['prepared_strategy'])
        assert neo.config.ticker == 'BTCUSDperpA'
        assert neo.config.target_lots == 20
        assert runner.return_value.method_calls == [call.run_sync(), call.run_sync()]
    else:
        runner.return_value.run_sync.assert_called_once_with()


@pytest.mark.parametrize('query', [None, {}, {'dst': '00123'}])
def test_cloud_http_event_keeps_destination_selection(monkeypatch, query):
    """An HTTP envelope uses only its top-level queryStringParameters."""
    # https://yandex.cloud/ru/docs/functions/concepts/function-invoke#request
    event = {
        'httpMethod': 'GET',
        'headers': {'Accept': '*/*'},
        'multiValueHeaders': {'Accept': ['*/*']},
        'queryStringParameters': query,
        'multiValueQueryStringParameters': {'dst': ['00123']} if query else {},
        'requestContext': {'httpMethod': 'GET', 'requestId': 'synthetic-request'},
        'body': '',
        'isBase64Encoded': False,
    }
    monkeypatch.setenv('DST_ACCOUNT', 'configured-account')
    monkeypatch.setenv('INVEST_TOKEN', 'synthetic-token')
    with patch.object(serverless, 'Runner', autospec=True, spec_set=True) as runner, \
            patch.object(serverless, 'configure_yc_logging'):
        runner.return_value.run_sync.return_value = NOOP
        serverless.handler(event, None)
    assert runner.call_args.kwargs['dst'] == ('00123' if query else 'configured-account')
    runner.return_value.run_sync.assert_called_once_with()


@pytest.mark.parametrize('location', ['query', 'environment'])
@pytest.mark.parametrize('source', [None, 'GOLD', 'BALANCED'])
def test_cloud_partial_index_selection(monkeypatch, location, source):
    """Explicit INDEX needs src; src alone names a COMPOSITE config."""
    monkeypatch.setenv('INVEST_TOKEN', 'synthetic-token')
    monkeypatch.setenv('DST_ACCOUNT', 'configured-account')
    query = {}
    name, value = ('algoritm', 'INDEX') if source is None else ('src', source)
    if location == 'query':
        query[name] = value
    else:
        monkeypatch.setenv('ALGORITM' if name == 'algoritm' else 'SRC_ACCOUNT', value)
    with patch.object(serverless, 'Runner', autospec=True) as runner, \
            patch.object(serverless, 'configure_yc_logging'):
        if source != 'BALANCED':
            with pytest.raises(ValueError, match=(
                    'src is required' if source is None else 'unsupported src: GOLD')):
                serverless.handler({'queryStringParameters': query}, None)
            runner.assert_not_called()
            return
        runner.return_value.run_sync.return_value = NOOP
        serverless.handler({'queryStringParameters': query}, None)
    assert runner.call_args.kwargs['prepared_strategy'].prepared_source.name == 'BALANCED'
    runner.return_value.run_sync.assert_called_once_with()


@pytest.mark.parametrize('location', ['query', 'environment'])
def test_cloud_explicit_previous_default(monkeypatch, location):
    """INDEX/TMON remains selectable explicitly with the same reserve."""
    monkeypatch.setenv('INVEST_TOKEN', 'synthetic-token')
    query = {'algoritm': 'INDEX', 'src': 'TMON'} if location == 'query' else {}
    if location == 'environment':
        monkeypatch.setenv('ALGORITM', 'INDEX')
        monkeypatch.setenv('SRC_ACCOUNT', 'TMON')
    with patch.object(serverless, 'Runner') as runner, \
            patch.object(serverless, 'configure_yc_logging'):
        runner.return_value.run_sync.return_value = NOOP
        serverless.handler({'queryStringParameters': query}, None)
    strategy = strategies.create_strategy(runner.call_args.kwargs['prepared_strategy'])
    assert strategy.config.name == 'TMON'
    assert strategy.config.reserve == Decimal('0.0005')


@pytest.mark.parametrize('payload', ['{}', '[]', '{"name":"BAD","reserve":"NaN"}'])
def test_foreign_validation_errors_include_path(documents, tmp_path, caplog, payload):
    """Missing names, invalid roots and invalid bodies remain independently diagnosed."""
    documents('good.json')
    path = tmp_path / 'bad.json'
    path.write_text(payload, encoding='utf-8')
    assert select_index_config('GOOD', warn=reporting.print_config_warning).name == 'GOOD'
    assert len(caplog.records) == 1 and str(path) in caplog.messages[0]
    with pytest.raises(ValueError):
        load_index_configs()


@pytest.mark.parametrize('mode', ['single', 'several', 'syntax', 'schema', 'duplicate'])
def test_calibration_auto_selection_requires_clean_single_candidate(
        documents, tmp_path, mode, caplog):
    """Automatic selection never guesses a unique good candidate among errors."""
    good = documents('renamed.json')
    if mode == 'syntax':
        (tmp_path / 'bad.json').write_text('{', encoding='utf-8')
    elif mode != 'single':
        documents('other.json', 'GOOD' if mode == 'duplicate' else 'OTHER',
                  reserve='NaN' if mode == 'schema' else '0.01')
    paths = sorted(tmp_path.glob('*.json'))
    with patch.object(index_config, 'read_index_document', autospec=True, spec_set=True,
                      side_effect=index_config.read_index_document) as read, \
            patch.object(index_config, 'validate_index_config', autospec=True, spec_set=True,
                         side_effect=index_config.validate_index_config) as validate:
        if mode == 'single':
            selected = select_index_config()
            assert selected.name == 'GOOD'
            validate.assert_called_once_with(json.loads(good.read_text(encoding='utf-8')))
        else:
            with pytest.raises(UnsupportedSourceError) as caught:
                select_index_config()
            assert caught.type is UnsupportedSourceError
            assert str(caught.value) == '--src must name a configured index strategy'
            assert caught.value.__cause__ is None
            assert caught.value.__context__ is None
        assert read.call_args_list == [call(path) for path in paths]
        assert validate.call_count == len(paths) - (mode == 'syntax')
    assert not caplog.records


@pytest.mark.parametrize('explicit', [True, False])
def test_calibrator_uses_same_single_pass_selection(documents, monkeypatch, caplog, explicit):
    """The INDEX calibrator reuses prepared data and warns only during selection."""
    documents('renamed.json')
    if explicit:
        documents('bad.json', 'BAD', reserve='NaN')
    monkeypatch.setenv('READ_ONLY_INVEST_TOKEN', 'synthetic-read-only')
    caplog.set_level(logging.INFO, logger=reporting.logger.name)
    _, data = contract_case('INDEX')
    with patch.object(index_config, 'read_index_document',
                      wraps=index_config.read_index_document) as read, \
            patch.object(calibration, 'Client', autospec=True, spec_set=True) as client, \
            patch.object(calibration, 'TInvestStrategyData',
                         autospec=True, spec_set=True, return_value=data), \
            patch.object(calibration.reporting, 'print_index_calibration'):
        calibration.main(['--src', 'GOOD'] if explicit else [])
        assert read.call_count == (2 if explicit else 1)
        warnings = [logging.WARNING] if explicit else []
        assert [record.levelno for record in caplog.records] == [*warnings, logging.INFO]
        assert caplog.messages[-1] == (
            'Selected index instrument: ONE uid=uid class_code=TQBR api_trade_available=True')
        client.assert_called_once()
        data.get_last_prices.assert_called_once_with(['uid'])


def test_registry_import_does_not_read_files_or_sdk(guarded_import_script):
    """A fresh process imports built-in registrations without filesystem or network I/O."""
    script = guarded_import_script(('t_tech', 'grpc'), '''
from autorepeater.strategies import ALGORITHMS, prepare_strategy
assert set(ALGORITHMS) == {'ACCOUNT', 'INDEX', 'COMPOSITE', 'NEO'}
for algorithm, source in [('ACCOUNT', '00123'), ('NEO', 'btcusdperpa')]:
    try:
        prepare_strategy(algorithm, source)
    except AssertionError as error:
        assert str(error) == 'I/O forbidden'
    else:
        raise AssertionError(algorithm + ' preparation must read its own settings')
''')
    result = subprocess.run([sys.executable, '-c', script],
                            cwd=Path(__file__).resolve().parents[1],
                            capture_output=True, text=True, check=False, timeout=30)
    assert result.returncode == 0, result.stderr
