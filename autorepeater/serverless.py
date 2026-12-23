"""Yandex Cloud Functions entrypoint."""
import os
from collections.abc import Callable, Mapping
from typing import Any, TypedDict

from autorepeater import reporting
from autorepeater.execution import ExecutionOutcome
from autorepeater.logging_config import configure_yc_logging, logger
from autorepeater.reporting import print_launch
from autorepeater.runner import Runner
from autorepeater.strategies import prepare_strategy
from autorepeater.strategy_contract import PreparedStrategy

DEFAULT_DST_ACCOUNT = '2141399550'
DEFAULT_ALGORITM = 'COMPOSITE'
DEFAULT_SRC = 'BALANCED'
SCHEDULED_NEO_SRC = 'btcusdperpa'
SCHEDULED_NEO_DST = '2193248994'


def get_query_params(event):
    """Return query string params from a Yandex Cloud event."""
    if event is None:
        return {}
    if not isinstance(event, dict):
        raise ValueError('event must be an object or null')
    params = event.get('queryStringParameters')
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise ValueError('queryStringParameters must be an object or null')
    return params


def get_param(params, name, env_name, default=None):
    """Read a request parameter with environment fallback."""
    value = params.get(name)
    if value:
        return value
    value = os.environ.get(env_name)
    if value:
        return value
    return default


class _RunnerBudget(TypedDict, total=False):
    """Optional invocation clock forwarded to each Runner."""

    remaining_time_millis: Callable[[], int | float]


def _run_sync(prepared: PreparedStrategy, dst: str | None, token: Any,
              budget: _RunnerBudget) -> ExecutionOutcome:
    outcome = Runner(token=token, prepared_strategy=prepared, dst=dst, **budget).run_sync()
    if outcome is None:
        raise RuntimeError('cloud sync returned no execution outcome')
    logger.info('Pass outcome: state=%s stage=%s reason=%s confirmed_orders=%d',
                outcome.state.value, outcome.stage, outcome.reason, len(outcome.receipts))
    return outcome


def _prepare_pass(algoritm: str, src: str | None) -> PreparedStrategy | Exception:
    try:
        return prepare_strategy(algoritm, src, warn=reporting.print_config_warning)
    except Exception as error:  # pylint: disable=broad-exception-caught
        return error


def _run_primary(prepared: PreparedStrategy | Exception, dst: str, token: Any,
                 budget: _RunnerBudget) -> ExecutionOutcome | Exception:
    if isinstance(prepared, Exception):
        return prepared
    try:
        return _run_sync(prepared, dst, token, budget)
    except Exception as error:  # pylint: disable=broad-exception-caught
        return error


def _run_scheduled_neo(prepared: PreparedStrategy | Exception | None, token: Any,
                       budget: _RunnerBudget) -> Exception | None:
    if prepared is None or isinstance(prepared, Exception):
        return prepared
    try:
        print_launch('NEO', SCHEDULED_NEO_SRC, SCHEDULED_NEO_DST)
        _run_sync(prepared, SCHEDULED_NEO_DST, token, budget)
    except Exception as error:  # pylint: disable=broad-exception-caught
        return error
    return None


def _strategy_error(primary_error: Exception, neo_error: Exception | None) -> Exception:
    if neo_error is None:
        return primary_error
    return ExceptionGroup('Cloud strategy passes failed', [primary_error, neo_error])


def _get_credentials_and_budget(
        params: Mapping[str, object], context: object) -> tuple[Any, _RunnerBudget]:
    """Resolve the raw query or environment credential and the invocation clock."""
    invest_token = get_param(params, 'token', 'INVEST_TOKEN')
    if invest_token is None:
        invest_token = os.environ['t_token']
    remaining = getattr(context, 'get_remaining_time_in_millis', None)
    budget: _RunnerBudget = {'remaining_time_millis': remaining} if callable(remaining) else {}
    return invest_token, budget


def handler(event, context):
    """Run the selected account sync and the default cloud launch's NEO pass."""
    configure_yc_logging()

    params = get_query_params(event)
    algoritm = (
        params['algoritm'] if 'algoritm' in params
        else os.environ.get('ALGORITM', DEFAULT_ALGORITM))
    default_src = DEFAULT_SRC if algoritm == DEFAULT_ALGORITM else None
    src = params['src'] if 'src' in params else os.environ.get('SRC_ACCOUNT', default_src)
    primary = _prepare_pass(algoritm, src)
    scheduled_pair = not params and (algoritm, src) == (DEFAULT_ALGORITM, DEFAULT_SRC)
    if isinstance(primary, Exception) and not scheduled_pair:
        raise primary
    if 'dst' in params and (not isinstance(params['dst'], str) or not params['dst'].strip()):
        raise ValueError('dst must be a nonempty string')
    dst = get_param(params, 'dst', 'DST_ACCOUNT', DEFAULT_DST_ACCOUNT)
    scheduled_neo = None
    if scheduled_pair and dst == DEFAULT_DST_ACCOUNT:
        scheduled_neo = _prepare_pass('NEO', SCHEDULED_NEO_SRC)

    if not isinstance(primary, Exception):
        try:
            print_launch(algoritm, str(src), dst)
        except Exception as error:  # pylint: disable=broad-exception-caught
            primary = error
    if isinstance(primary, Exception) and (
            scheduled_neo is None or isinstance(scheduled_neo, Exception)):
        raise _strategy_error(primary, scheduled_neo)

    invest_token, budget = _get_credentials_and_budget(params, context)
    outcome = _run_primary(primary, dst, invest_token, budget)
    neo_error = _run_scheduled_neo(scheduled_neo, invest_token, budget)
    if isinstance(outcome, Exception):
        raise _strategy_error(outcome, neo_error)
    if neo_error is not None:
        raise neo_error

    # With no pass errors, the primary pass produced both values.
    assert not isinstance(primary, Exception)
    return {
        'statusCode': 200,
        'headers': {
            'Content-Type': 'text/plain',
            'X-Execution-Outcome': outcome.state.value,
        },
        'isBase64Encoded': False,
        'body': f'Success sync, {primary.source_display} {dst}!',
    }
