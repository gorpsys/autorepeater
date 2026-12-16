"""SDK submission boundary; BESTPRICE enums are converted only here."""
from collections.abc import Callable
from uuid import UUID, uuid4

from grpc import StatusCode
from t_tech.invest import (
    OrderDirection, OrderExecutionReportStatus, OrderState, OrderType, PostOrderResponse,
)
from t_tech.invest.exceptions import RequestError
from t_tech.invest.services import Services

from autorepeater.execution import ExecutionReceipt, OrderExecutionError, OrderNotSubmittedError
from autorepeater.cash_facts import MoneyAmount, OrderAmounts
from autorepeater.logging_config import logger as LOGGER
from autorepeater.order_intent import OrderIntent, validate_intent
from autorepeater.read_budget import remaining_read_timeout
from autorepeater.submission_guard import SubmissionGuardError, check_submission_guard
from autorepeater.tinvest_diagnostics import call_once
from autorepeater.tinvest_requests import call_api


def _receipt(response: PostOrderResponse | OrderState, *,
             request_id: str | None = None, explicit: bool = False) -> ExecutionReceipt:
    direction = getattr(response, 'direction', None)
    sides = {OrderDirection.ORDER_DIRECTION_BUY: 'BUY',
             OrderDirection.ORDER_DIRECTION_SELL: 'SELL'}
    if not isinstance(direction, OrderDirection) or direction not in sides:
        raise OrderExecutionError('invalid order direction; stopping pass', request_id=request_id)
    status = getattr(response, 'execution_report_status', None)
    statuses = {
        OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL: 'FILL',
        OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_REJECTED: 'REJECTED',
        OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_CANCELLED: 'CANCELLED',
        OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_NEW: 'NEW',
        OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_PARTIALLYFILL: 'PARTIALLYFILL',
    }
    if not isinstance(status, OrderExecutionReportStatus) or status not in statuses:
        raise OrderExecutionError('invalid order status; stopping pass', request_id=request_id)
    uid = getattr(response, 'instrument_uid', None)
    order_id = getattr(response, 'order_id', None)
    if explicit and statuses[status] == 'REJECTED' and order_id is None:
        order_id = ''
    rejected_without_id = explicit and statuses[status] == 'REJECTED' and order_id == ''
    if (not isinstance(uid, str) or not uid
            or not (rejected_without_id or isinstance(order_id, str) and order_id)):
        raise OrderExecutionError('invalid order identity; stopping pass', request_id=request_id)
    if explicit and getattr(response, 'order_request_id', None) not in (None, '', request_id):
        raise OrderExecutionError('invalid client order ID; stopping pass', request_id=request_id)
    requested = getattr(response, 'lots_requested', None)
    executed = getattr(response, 'lots_executed', None)
    if (any(isinstance(value, bool) or not isinstance(value, int)
            for value in (requested, executed))
            or not 0 <= executed <= requested):
        raise OrderExecutionError('invalid order lot counts; stopping pass', request_id=request_id)
    amounts = _amounts(response, (uid, sides[direction], order_id),
                       executed if explicit else requested, explicit=explicit)
    rejection = (_rejection_reason(getattr(response, 'message', None))
                 if explicit and statuses[status] == 'REJECTED' and executed == 0 else None)
    return ExecutionReceipt(uid, sides[direction], order_id, statuses[status],
                            requested, executed, {}, amounts, rejection_reason=rejection)


def _rejection_reason(message):
    """Recognize documented collateral reasons without exposing broker text."""
    if not isinstance(message, str):
        return None
    if message.strip().lower() in {
        '30034', 'not enough balance', '30034: not enough balance',
        '30042', 'not enough assets for a margin trade',
        '30042: not enough assets for a margin trade',
    }:
        return 'insufficient_collateral'
    return None


def _nonnegative_amount(value):
    try:
        amount = MoneyAmount.from_units_nano(value.currency, value.units, value.nano)
    except (AttributeError, ValueError):
        return None
    return amount if amount.amount >= 0 else None


def _amounts(response, identity, lots, *, explicit):
    """Optional monetary facts cannot repair identity or fabricate exact cash."""
    total = _nonnegative_amount(getattr(response, 'total_order_amount', None))
    fee = _nonnegative_amount(getattr(response, 'executed_commission', None))
    if (total is None and fee is None) or (not explicit and (total is None or fee is None)):
        return None
    return OrderAmounts(*identity, lots, total, fee)


def _send_bestprice(post_order, account_id, intent, request_id):
    submit = call_once if intent.explicit_quantities else call_api
    try:
        return submit(
            post_order,
            account_id=account_id, instrument_id=intent.uid, quantity=intent.lots,
            direction=(OrderDirection.ORDER_DIRECTION_BUY if intent.side == 'BUY'
                       else OrderDirection.ORDER_DIRECTION_SELL),
            order_type=OrderType.ORDER_TYPE_BESTPRICE, order_id=request_id)
    except RequestError as error:
        LOGGER.error('Order result unknown: request_id=%s uid=%s side=%s lots=%d '
                     'reason=transport failure', request_id, intent.uid, intent.side, intent.lots)
        reason = (_rejection_reason(error.details) if intent.explicit_quantities
                  and error.code is StatusCode.INVALID_ARGUMENT else None)
        raise OrderExecutionError('order submission failed; stopping pass',
                                  request_id=request_id, rejection_reason=reason) from error
    except SubmissionGuardError:
        raise
    except Exception as error:  # pylint: disable=broad-exception-caught
        if intent.explicit_quantities:
            raise OrderExecutionError('order submission outcome unknown',
                                      request_id=request_id) from error
        raise


class TInvestOrderExecutor:  # pylint: disable=too-few-public-methods
    """Uses the Runner's Client with its installed finite unary interceptor."""

    def __init__(self, client: Services, *,
                 order_id_factory: Callable[[], UUID | str] | None = None) -> None:
        self.client = client
        self.order_id_factory = uuid4 if order_id_factory is None else order_id_factory

    def submit_order(self, account_id: str, intent: OrderIntent) -> ExecutionReceipt:
        """Convert enums here; BESTPRICE never supplies an execution price."""
        explicit = isinstance(intent, OrderIntent) and intent.explicit_quantities
        try:
            validate_intent(intent)
            request_id = str(self.order_id_factory())
            post_order = self.client.orders.post_order
            if explicit:
                if str(UUID(request_id)) != request_id:
                    raise ValueError('explicit order request ID is not a canonical UUID')
                remaining_read_timeout()
        # No network method is invoked in this block, so all local failures are definite.
        except Exception as error:  # pylint: disable=broad-exception-caught
            if explicit:
                raise OrderNotSubmittedError('local submission preparation failed') from error
            raise
        if explicit:
            check_submission_guard()
        response = _send_bestprice(post_order, account_id, intent, request_id)
        try:
            receipt = _receipt(response, request_id=request_id, explicit=explicit)
        except OrderExecutionError:
            LOGGER.error('Order result unknown: request_id=%s uid=%s side=%s lots=%d '
                         'reason=malformed response',
                         request_id, intent.uid, intent.side, intent.lots)
            raise
        LOGGER.info('Order response: request_id=%s broker_order_id=%s uid=%s side=%s '
                    'status=%s requested=%d executed=%d', request_id, receipt.order_id,
                    receipt.uid, receipt.side, receipt.status,
                    receipt.lots_requested, receipt.lots_executed)
        return receipt

    def get_order_state(self, account_id: str, order_id: str) -> ExecutionReceipt:
        """Poll the broker's order identifier without creating another order."""
        try:
            response = call_api(self.client.orders.get_order_state,
                                account_id=account_id, order_id=order_id)
        except RequestError as error:
            LOGGER.error('Sale status read failed: order_id=%s', order_id)
            raise OrderExecutionError('order status read failed; stopping pass') from error
        try:
            return _receipt(response)
        except OrderExecutionError:
            LOGGER.error('Sale status read failed: order_id=%s reason=malformed response', order_id)
            raise
