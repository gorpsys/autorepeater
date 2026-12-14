"""Yandex Cloud Functions entrypoint."""
import os

from autorepeater import reporting
from autorepeater.logging_config import configure_yc_logging, logger
from autorepeater.reporting import print_launch
from autorepeater.runner import Runner
from autorepeater.strategies import prepare_strategy

DEFAULT_DST_ACCOUNT = '2141399550'
DEFAULT_ALGORITM = 'COMPOSITE'
DEFAULT_SRC = 'BALANCED'
SCHEDULED_NEO_SRC = 'btcusdperpa'
SCHEDULED_NEO_DST = '2193248994'
TIMER_EVENT_TYPE = 'yandex.cloud.events.serverless.triggers.TimerMessage'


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


def _timer_invocation(event):
    messages = event.get('messages') if event is not None else None
    if not isinstance(messages, list):
        return False
    for message in messages:
        metadata = message.get('event_metadata') if isinstance(message, dict) else None
        if isinstance(metadata, dict) and metadata.get('event_type') == TIMER_EVENT_TYPE:
            return True
    return False


def _run_sync(prepared, dst, token, budget):
    outcome = Runner(token=token, prepared_strategy=prepared, dst=dst, **budget).run_sync()
    if outcome is None:
        raise RuntimeError('cloud sync returned no execution outcome')
    logger.info('Pass outcome: state=%s stage=%s reason=%s confirmed_orders=%d',
                outcome.state.value, outcome.stage, outcome.reason, len(outcome.receipts))
    return outcome


def handler(event, context):
    """Run the selected account sync and the additional NEO pass on the timer."""
    configure_yc_logging()

    params = get_query_params(event)
    algoritm = (
        params['algoritm'] if 'algoritm' in params
        else os.environ.get('ALGORITM', DEFAULT_ALGORITM))
    default_src = DEFAULT_SRC if algoritm == DEFAULT_ALGORITM else None
    src = params['src'] if 'src' in params else os.environ.get('SRC_ACCOUNT', default_src)
    prepared = prepare_strategy(algoritm, src, warn=reporting.print_config_warning)
    if 'dst' in params and (not isinstance(params['dst'], str) or not params['dst'].strip()):
        raise ValueError('dst must be a nonempty string')
    dst = get_param(params, 'dst', 'DST_ACCOUNT', DEFAULT_DST_ACCOUNT)
    scheduled_neo = None
    if (not params and (algoritm, src, dst) == (DEFAULT_ALGORITM, DEFAULT_SRC, DEFAULT_DST_ACCOUNT)
            and _timer_invocation(event)):
        scheduled_neo = prepare_strategy('NEO', SCHEDULED_NEO_SRC,
                                         warn=reporting.print_config_warning)
    print_launch(algoritm, src, dst)
    invest_token = get_param(params, 'token', 'INVEST_TOKEN')
    if invest_token is None:
        invest_token = os.environ['t_token']

    remaining = getattr(context, 'get_remaining_time_in_millis', None)
    budget = {'remaining_time_millis': remaining} if callable(remaining) else {}
    outcome = _run_sync(prepared, dst, invest_token, budget)
    if scheduled_neo is not None:
        print_launch('NEO', SCHEDULED_NEO_SRC, SCHEDULED_NEO_DST)
        _run_sync(scheduled_neo, SCHEDULED_NEO_DST, invest_token, budget)

    return {
        'statusCode': 200,
        'headers': {
            'Content-Type': 'text/plain',
            'X-Execution-Outcome': outcome.state.value,
        },
        'isBase64Encoded': False,
        'body': f'Success sync, {prepared.source_display} {dst}!',
    }
