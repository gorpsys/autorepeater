"""Logging and route selection at the CLI and cloud boundaries."""
import json
import logging
import sys
from types import SimpleNamespace
from unittest.mock import ANY, Mock, call, create_autospec, patch

import pytest

import main as cli
from autorepeater import logging_config, serverless
from autorepeater import runner as runner_module
from autorepeater.runner import Runner, RunnerParams
from autorepeater.strategies import prepare_strategy


def _logging_state():
    record = logging.LogRecord('probe', logging.INFO, __file__, 0, 'probe message', (), None)
    return tuple(
        (logger.level, logger.propagate,
         tuple((handler, handler.formatter, handler.format(record), handler.level,
                tuple(handler.filters)) for handler in logger.handlers))
        for logger in (logging.getLogger(), logging_config.logger)
    )


@pytest.fixture
def preinstalled_logging(monkeypatch):
    """Isolate the root and application routes with preinstalled text handlers."""
    for logger in (logging.getLogger(), logging_config.logger):
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter('%(message)s'))
        handler.setLevel(logging.INFO)
        handler.addFilter(logging.Filter(logger.name))
        monkeypatch.setattr(logger, 'handlers', [handler])
        monkeypatch.setattr(logger, 'level', logging.WARNING)
        monkeypatch.setattr(logger, 'propagate', False)


@pytest.mark.usefixtures('preinstalled_logging')
def test_runner_construction_does_not_change_logging():
    """Two runners leave the entry point's root and application routes intact."""
    prepared = prepare_strategy('INDEX', 'IMOEX')
    before = _logging_state()
    for destination in ('first', 'second'):
        Runner('test-token', prepared, destination, RunnerParams(debug=False))
    assert _logging_state() == before


@pytest.mark.usefixtures('preinstalled_logging')
@pytest.mark.parametrize('value, debug, level', [
    (None, True, logging.INFO), (' iNfO ', True, logging.INFO), (' dEbUg ', False, logging.DEBUG),
])
def test_trading_cli_configures_and_prepares_before_reading_token_and_opening_sdk(
        monkeypatch, value, debug, level):
    """Use real configuration, strategy preparation and Runner up to the SDK boundary."""
    args = ['main.py', '--algoritm', 'INDEX', '-s', 'IMOEX', '-d', 'destination']
    if debug:
        args.append('--debug')
    monkeypatch.setattr(sys, 'argv', args)
    monkeypatch.delenv('FX_PAIR_UIDS', raising=False)
    if value is None:
        monkeypatch.delenv('LOG_LEVEL', raising=False)
    else:
        monkeypatch.setenv('LOG_LEVEL', value)
    configure = create_autospec(
        logging_config.configure_local_logging, spec_set=True,
        side_effect=logging_config.configure_local_logging)
    prepare = create_autospec(prepare_strategy, spec_set=True, side_effect=prepare_strategy)
    environment = create_autospec(dict, instance=True, spec_set=True)
    environment.__getitem__.side_effect = {'INVEST_TOKEN': 'test-token'}.__getitem__
    sdk = create_autospec(runner_module.Client, spec_set=True)
    engine = create_autospec(runner_module.AutoRepeater, instance=True, spec_set=True)
    calls = Mock()
    calls.attach_mock(configure, 'configure')
    calls.attach_mock(prepare, 'prepare')
    calls.attach_mock(environment, 'environment')
    calls.attach_mock(sdk, 'sdk')
    calls.attach_mock(engine.mainflow, 'mainflow')
    monkeypatch.setattr(cli, 'configure_local_logging', configure)
    monkeypatch.setattr(cli, 'prepare_strategy', prepare)
    monkeypatch.setattr(cli, 'os', SimpleNamespace(environ=environment))
    monkeypatch.setattr(runner_module, 'Client', sdk)
    with patch.object(Runner, '_create_repeater', autospec=True, spec_set=True,
                      return_value=engine) as create_engine:
        calls.attach_mock(create_engine, 'create_engine')
        cli.main()

    assert calls.mock_calls == [
        call.configure(), call.prepare('INDEX', 'IMOEX', warn=cli.reporting.print_config_warning),
        ('environment.__getitem__', ('INVEST_TOKEN',), {}),
        call.sdk(token='test-token', target=runner_module.INVEST_GRPC_API, interceptors=[ANY]),
        ('sdk().__enter__', (), {}),
        call.create_engine(ANY, sdk.return_value.__enter__.return_value),
        call.mainflow('destination'), ('sdk().__exit__', (None, None, None), {}),
    ]
    assert create_engine.call_args.args[0].params == RunnerParams(debug=debug)
    assert logging_config.logger.level == level


@pytest.mark.parametrize('option, status', [
    ('--help', 0), ('--version', 0), ('-v', 0), ('--unknown-option', 2),
])
def test_cli_parser_exits_before_log_configuration(monkeypatch, option, status):
    """Informational actions and parser failures need no logging setup."""
    monkeypatch.setattr(sys, 'argv', ['main.py', option])
    configure = create_autospec(logging_config.configure_local_logging, spec_set=True)
    monkeypatch.setattr(cli, 'configure_local_logging', configure)
    with pytest.raises(SystemExit) as exit_info:
        cli.main()
    assert exit_info.value.code == status
    configure.assert_not_called()


@pytest.mark.usefixtures('preinstalled_logging')
@pytest.mark.parametrize('entry_point, options', [
    (cli, ['--algoritm', 'INDEX', '-s', 'IMOEX', '--dst', 'destination']),
    (cli, ['--algoritm', 'INDEX', '-s', 'IMOEX']),
    (cli, ['--overview']),
    (serverless, []),
], ids=['trading-cli', 'compatible-overview', 'explicit-overview', 'cloud'])
@pytest.mark.parametrize('value', ['', '  ', 'WARNING'])
def test_invalid_log_level_stops_entrypoint_before_strategy_or_logging_changes(
        monkeypatch, entry_point, options, value):
    """Invalid configuration leaves the preinstalled logging routes and SDK untouched."""
    monkeypatch.setattr(sys, 'argv', ['main.py', *options])
    monkeypatch.setenv('INVEST_TOKEN', 'test-token')
    monkeypatch.delenv('FX_PAIR_UIDS', raising=False)
    monkeypatch.setenv('LOG_LEVEL', value)
    prepare = create_autospec(entry_point.prepare_strategy, spec_set=True)
    runner = create_autospec(entry_point.Runner, spec_set=True)
    sdk = create_autospec(runner_module.Client, spec_set=True)
    configure_name = 'configure_local_logging' if entry_point is cli else 'configure_yc_logging'
    configure_logging = getattr(entry_point, configure_name)
    configure = create_autospec(configure_logging, spec_set=True, side_effect=configure_logging)
    monkeypatch.setattr(entry_point, 'prepare_strategy', prepare)
    monkeypatch.setattr(entry_point, 'Runner', runner)
    monkeypatch.setattr(entry_point, configure_name, configure)
    monkeypatch.setattr(runner_module, 'Client', sdk)
    before = _logging_state()

    with pytest.raises(ValueError, match='LOG_LEVEL must be INFO or DEBUG'):
        if entry_point is cli:
            cli.main()
        else:
            serverless.handler({}, None)

    configure.assert_called_once_with()
    prepare.assert_not_called()
    runner.assert_not_called()
    sdk.assert_not_called()
    assert _logging_state() == before


@pytest.mark.parametrize('options', [
    ['--overview', '--algoritm', 'INDEX'], ['--overview', '--src', 'IMOEX'],
    ['--overview', '--dst', ''], ['--overview', '--debug'],
    [], ['--algoritm', 'INDEX'], ['--src', 'IMOEX'],
])
def test_cli_invalid_modes_stop_before_logging(monkeypatch, capsys, options):
    """Only complete strategy launches or the standalone overview are accepted."""
    monkeypatch.setattr(sys, 'argv', ['main.py', *options])
    monkeypatch.delenv('INVEST_TOKEN', raising=False)
    configure = create_autospec(cli.configure_local_logging, spec_set=True)
    monkeypatch.setattr(cli, 'configure_local_logging', configure)

    with pytest.raises(SystemExit) as raised:
        cli.main()

    assert raised.value.code == 2
    assert '--overview' in capsys.readouterr().err
    configure.assert_not_called()


def test_compatible_overview_validates_strategy_before_reading_token(monkeypatch):
    """The legacy overview prepares its strategy before reading the token."""
    monkeypatch.setattr(sys, 'argv', ['main.py', '--algoritm', 'INDEX', '--src', 'IMOEX'])
    monkeypatch.delenv('INVEST_TOKEN', raising=False)
    order = Mock()

    def prepare(algoritm, src, *, warn=None):
        monkeypatch.setenv('INVEST_TOKEN', 'test-token')
        return prepare_strategy(algoritm, src, warn=warn)

    order.attach_mock(create_autospec(cli.configure_local_logging, spec_set=True), 'configure')
    order.attach_mock(create_autospec(cli.prepare_strategy, spec_set=True, side_effect=prepare),
                      'prepare')
    order.attach_mock(create_autospec(runner_module.print_all_portfolio, spec_set=True), 'browse')
    monkeypatch.setattr(cli, 'configure_local_logging', order.configure)
    monkeypatch.setattr(cli, 'prepare_strategy', order.prepare)
    sdk = create_autospec(runner_module.Client, spec_set=True)
    monkeypatch.setattr(runner_module, 'Client', sdk)
    monkeypatch.setattr(runner_module, 'print_all_portfolio', order.browse)

    cli.main()

    assert order.mock_calls == [
        call.configure(), call.prepare('INDEX', 'IMOEX', warn=cli.reporting.print_config_warning),
        call.browse(sdk.return_value.__enter__.return_value),
    ]
    assert sdk.call_args.kwargs['token'] == 'test-token'


def test_trading_cli_validates_fx_before_client(monkeypatch):
    """An invalid FX selection still fails before the trading client is opened."""
    monkeypatch.setattr(sys, 'argv', [
        'main.py', '--algoritm', 'INDEX', '--src', 'IMOEX', '--dst', 'destination',
    ])
    monkeypatch.setenv('INVEST_TOKEN', 'test-token')
    monkeypatch.setenv('FX_PAIR_UIDS', 'invalid-json')
    monkeypatch.setattr(cli, 'configure_local_logging',
                        create_autospec(cli.configure_local_logging, spec_set=True))
    sdk = create_autospec(runner_module.Client, spec_set=True)
    monkeypatch.setattr(runner_module, 'Client', sdk)

    with pytest.raises(json.JSONDecodeError):
        cli.main()

    sdk.assert_not_called()
