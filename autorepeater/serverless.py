"""Yandex Cloud Functions entrypoint."""
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Never, TypedDict, cast, overload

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


@dataclass
class _CloudPass:
    """Preparation and execution state for one selected cloud strategy."""

    role: str
    algoritm: str
    src: str | None
    dst: str | None = None
    prepared: PreparedStrategy | None = field(init=False, default=None)
    outcome: ExecutionOutcome | None = field(init=False, default=None)
    error: Exception | None = field(init=False, default=None)

    def prepare(self) -> None:
        """Validate the selected config before any Runner is created."""
        try:
            self.prepared = prepare_strategy(
                self.algoritm, self.src, warn=reporting.print_config_warning)
        except Exception as error:  # pylint: disable=broad-exception-caught
            self._fail('preparation', error)

    def execute(self, token: Any, budget: _RunnerBudget) -> None:
        """Run the prepared strategy on its destination account."""
        try:
            # The handler runs only passes that have prepared a valid source.
            prepared = cast(PreparedStrategy, self.prepared)
            print_launch(self.algoritm, cast(str, self.src), self.dst)
            self.outcome = _run_sync(prepared, self.dst, token, budget)
        except Exception as error:  # pylint: disable=broad-exception-caught
            self._fail('execution', error)

    def _fail(self, stage: str, error: Exception) -> None:
        self.error = error
        try:
            logger.error('Pass failed: role=%s stage=%s error_type=%s',
                         self.role, stage, type(error).__name__)
        except Exception:  # pylint: disable=broad-exception-caught
            # A logging failure must leave the original pass error in place.
            pass


@overload
def _raise_pass_errors(passes: list[_CloudPass], common_error: Exception) -> Never:
    ...


@overload
def _raise_pass_errors(passes: list[_CloudPass]) -> None:
    ...


def _raise_pass_errors(passes: list[_CloudPass], common_error: Exception | None = None) -> None:
    errors = [strategy_pass.error for strategy_pass in passes if strategy_pass.error is not None]
    if common_error is not None:
        errors.append(common_error)
    if len(errors) == 1:
        raise errors[0]
    if errors:
        raise ExceptionGroup('Cloud strategy passes failed', errors) from None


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
    primary = _CloudPass('primary', algoritm, src)
    primary.prepare()
    scheduled_pair = not params and (algoritm, src) == (DEFAULT_ALGORITM, DEFAULT_SRC)
    if primary.error is not None and not scheduled_pair:
        raise primary.error
    if 'dst' in params and (not isinstance(params['dst'], str) or not params['dst'].strip()):
        raise ValueError('dst must be a nonempty string')
    try:
        primary.dst = get_param(params, 'dst', 'DST_ACCOUNT', DEFAULT_DST_ACCOUNT)
    except Exception as error:  # pylint: disable=broad-exception-caught
        _raise_pass_errors([primary], error)

    passes = [primary]
    if scheduled_pair and primary.dst == DEFAULT_DST_ACCOUNT:
        scheduled_neo = _CloudPass('scheduled_neo', 'NEO', SCHEDULED_NEO_SRC, SCHEDULED_NEO_DST)
        scheduled_neo.prepare()
        passes.append(scheduled_neo)
    ready = [strategy_pass for strategy_pass in passes if strategy_pass.prepared is not None]
    if not ready:
        _raise_pass_errors(passes)
    try:
        invest_token, budget = _get_credentials_and_budget(params, context)
    except Exception as error:  # pylint: disable=broad-exception-caught
        _raise_pass_errors(passes, error)

    for strategy_pass in ready:
        strategy_pass.execute(invest_token, budget)
    _raise_pass_errors(passes)

    # With no pass errors, the primary pass produced both values.
    return {
        'statusCode': 200,
        'headers': {
            'Content-Type': 'text/plain',
            'X-Execution-Outcome': cast(ExecutionOutcome, primary.outcome).state.value,
        },
        'isBase64Encoded': False,
        'body': (f'Success sync, {cast(PreparedStrategy, primary.prepared).source_display}'
                 f' {primary.dst}!'),
    }
