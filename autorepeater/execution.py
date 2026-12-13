"""Neutral receipts and one-pass execution, without SDK dependencies."""
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from decimal import Decimal
from enum import StrEnum
import logging
from time import monotonic, sleep
from typing import Protocol

from autorepeater import reporting
from autorepeater.cash_facts import OrderAmounts, currency_code
from autorepeater.cash_pools import (
    CashPools, CashProceeds, cash_bound, freeze_money, reconcile_rub_sale_cash, spending_limits,
)
from autorepeater.diagnostic_facts import consume_steps
from autorepeater.execution_data import (
    ExecutionData, ExecutionDataError, ExecutionSnapshot, TradeRules,
)
from autorepeater.market_diagnostics import safe_symbol
from autorepeater.money import format_decimal, format_decimal_map
from autorepeater.order_intent import OrderIntent, validate_intent
from autorepeater.order_plan import (
    OrderPlan, monetary_rule_uids, snapshot_deferral, validate_monetary_order_plan, validate_rules,
)
from autorepeater.purchase_plan import has_buy_delta, purchase_intent_steps
from autorepeater.strategy_plan import (
    ZERO, difference, exact_product, exact_sum, validate_map, validate_plan,
)

LOGGER = logging.getLogger('tinkoffBot')
SETTLEMENT_TIMEOUT = 30
SETTLEMENT_RETRY_INTERVAL = 2


class OrderExecutionError(Exception):
    """Stop this pass; a submitted order may still execute later."""

    def __init__(self, message: str, *, request_id: str | None = None,
                 rejection_reason: str | None = None) -> None:
        super().__init__(message)
        self.request_id = request_id
        self.rejection_reason = rejection_reason
        self.confirmed_receipts: tuple[ExecutionReceipt, ...] | None = None


class OrderNotSubmittedError(OrderExecutionError):
    """A local failure prevented the order RPC from starting."""


@dataclass(frozen=True)
class ExecutionReceipt:  # pylint: disable=too-many-instance-attributes
    """Confirmed facts only; cash excludes undocumented SDK proceeds fields."""
    uid: str
    side: str
    order_id: str
    status: str
    lots_requested: int
    lots_executed: int
    cash: dict[str, Decimal]
    amounts: OrderAmounts | None = field(default=None, compare=False)
    rejection_reason: str | None = field(default=None, compare=False)


def confirmed_receipts_from_error(error: BaseException) -> tuple[ExecutionReceipt, ...] | None:
    """Read a typed snapshot of accepted fills from a supported pass error."""
    if not isinstance(error, (OrderExecutionError, TimeoutError)):
        return None
    receipts = error.__dict__.get('confirmed_receipts')
    if isinstance(receipts, tuple) and all(isinstance(item, ExecutionReceipt) for item in receipts):
        return receipts
    return None


@dataclass
class _PassReceipts:
    """Accepted fills and the raw timeout, if any, from this pass's submission."""

    accepted: list[ExecutionReceipt] = field(default_factory=list)
    submit_timeout: TimeoutError | None = None


@contextmanager
def _record_confirmed_receipts() -> Iterator[_PassReceipts]:
    receipts = _PassReceipts()
    try:
        yield receipts
    except OrderExecutionError as error:
        error.confirmed_receipts = tuple(receipts.accepted) or None
        raise
    except TimeoutError as error:
        if error is receipts.submit_timeout:
            error.__dict__['confirmed_receipts'] = tuple(receipts.accepted) or None
        elif 'confirmed_receipts' in error.__dict__:
            error.__dict__['confirmed_receipts'] = None
        raise


class ExecutionState(StrEnum):
    """Observable state of a completed execution call."""

    NOOP = 'NOOP'
    DEFERRED = 'DEFERRED'
    FINISHED = 'FINISHED'
    PARTIAL = 'PARTIAL'


@dataclass(frozen=True)
class ExecutionOutcome:
    """Safe terminal facts and accepted fills in execution order."""

    state: ExecutionState
    stage: str
    reason: str
    receipts: tuple[ExecutionReceipt, ...] = ()
    rejection_reason: str | None = field(default=None, compare=False)

    @classmethod
    def stopped(cls, stage: str, reason: str,
                receipts: Sequence[ExecutionReceipt] = (), *,
                rejection_reason: str | None = None) -> 'ExecutionOutcome':
        """A guard stops an empty pass or one that already had confirmed effects."""
        state = ExecutionState.PARTIAL if receipts else ExecutionState.DEFERRED
        return cls(state, stage, reason, tuple(receipts), rejection_reason)


class OrderExecutor(Protocol):  # pylint: disable=too-few-public-methods
    """Neutral submission boundary, never retried by the orchestrator."""

    def submit_order(self, account_id: str, intent: OrderIntent) -> ExecutionReceipt:
        """Submit one intent, returning documented execution facts."""

    def get_order_state(self, account_id: str, order_id: str) -> ExecutionReceipt:
        """Read an already submitted order; never submits or cancels it."""


def _receipt_matches(receipt: object, intent: OrderIntent, *, require_id: bool = True) -> bool:
    return (isinstance(receipt, ExecutionReceipt) and receipt.uid == intent.uid
            and receipt.side == intent.side and isinstance(receipt.order_id, str)
            and (not require_id or bool(receipt.order_id.strip()))
            and isinstance(receipt.lots_requested, int)
            and not isinstance(receipt.lots_requested, bool)
            and receipt.lots_requested == intent.lots
            and isinstance(receipt.lots_executed, int)
            and not isinstance(receipt.lots_executed, bool)
            and 0 <= receipt.lots_executed <= receipt.lots_requested)


def _quantity_receipt_matches(receipt: object, intent: OrderIntent) -> bool:
    if not isinstance(receipt, ExecutionReceipt) or not isinstance(receipt.status, str):
        return False
    if not _receipt_matches(receipt, intent, require_id=receipt.status != 'REJECTED'):
        return False
    executed, requested = receipt.lots_executed, receipt.lots_requested
    return {
        'NEW': executed == 0,
        'REJECTED': executed == 0,
        'PARTIALLYFILL': 0 < executed < requested,
        'CANCELLED': executed < requested,
        'FILL': executed == requested,
    }.get(receipt.status, False)


def execute_quantity_order(account_id: str, intent: OrderIntent,
                           executor: OrderExecutor) -> ExecutionOutcome:
    """Submit once and classify the confirmed quantity independently of cash fields."""
    stage = 'submission'
    try:
        receipt = executor.submit_order(account_id, intent)
    except (OrderExecutionError, TimeoutError) as error:
        reason = ('submission_not_started' if isinstance(error, OrderNotSubmittedError)
                  else 'submission_uncertain')
        broker_reason = error.rejection_reason if isinstance(error, OrderExecutionError) else None
        return ExecutionOutcome.stopped(stage, reason, rejection_reason=broker_reason)
    if not _quantity_receipt_matches(receipt, intent):
        return ExecutionOutcome.stopped(stage, 'submission_uncertain')
    executions = (receipt,) if receipt.lots_executed else ()
    if receipt.status in ('NEW', 'PARTIALLYFILL'):
        return ExecutionOutcome.stopped(stage, 'active_order', executions)
    if receipt.status == 'REJECTED':
        return ExecutionOutcome.stopped(stage, 'order_rejected',
                                        rejection_reason=receipt.rejection_reason)
    if not executions:
        return ExecutionOutcome(ExecutionState.NOOP, stage, 'terminal_zero')
    return ExecutionOutcome(ExecutionState.FINISHED, stage, 'filled', executions)


def _wait_for_order(account_id: str, intent: OrderIntent, executor: OrderExecutor,
                    receipt: ExecutionReceipt) -> ExecutionReceipt:
    deadline = monotonic() + SETTLEMENT_TIMEOUT
    order_id = receipt.order_id
    while _receipt_matches(receipt, intent) and receipt.status in ('NEW', 'PARTIALLYFILL'):
        remaining = deadline - monotonic()
        if remaining <= 0:
            LOGGER.error('Sale execution timeout: uid=%s order_id=%s status=%s '
                         'requested=%d executed=%d timeout=%s', receipt.uid, order_id,
                         receipt.status, receipt.lots_requested, receipt.lots_executed,
                         SETTLEMENT_TIMEOUT)
            break
        delay = min(SETTLEMENT_RETRY_INTERVAL, remaining)
        LOGGER.info('Waiting for sale execution: uid=%s order_id=%s status=%s '
                    'requested=%d executed=%d retry_in=%s', receipt.uid, order_id,
                    receipt.status, receipt.lots_requested, receipt.lots_executed, delay)
        sleep(delay)
        if monotonic() >= deadline:
            continue
        try:
            receipt = executor.get_order_state(account_id, order_id)
        except OrderExecutionError:
            LOGGER.error('Stopping pass: sale status read failed uid=%s order_id=%s',
                         intent.uid, order_id)
            raise
        if getattr(receipt, 'order_id', None) != order_id:
            LOGGER.error('Stopping pass: sale order ID mismatch expected=%s actual=%s',
                         order_id, getattr(receipt, 'order_id', None))
            raise OrderExecutionError('sale order ID mismatch; stopping pass')
    return receipt


def _submit(account_id: str, intent: OrderIntent, executor: OrderExecutor, *,
            wait: bool = False, pass_receipts: _PassReceipts | None = None) -> ExecutionReceipt:
    LOGGER.info('Submitting order: account=%s uid=%s side=%s lots=%d',
                account_id, intent.uid, intent.side, intent.lots)
    try:
        receipt = executor.submit_order(account_id, intent)
    except OrderExecutionError:
        LOGGER.error('Stopping pass: unknown order result UID %s side %s', intent.uid, intent.side)
        raise
    except TimeoutError as error:
        if pass_receipts is not None:
            pass_receipts.submit_timeout = error
        raise
    if (wait or intent.side == 'SELL') and _receipt_matches(receipt, intent):
        receipt = _wait_for_order(account_id, intent, executor, receipt)
    valid = (_receipt_matches(receipt, intent) and receipt.status == 'FILL'
             and receipt.lots_executed == intent.lots)
    if not valid:
        LOGGER.error('Stopping pass: UID %s side %s order_id %s status %s requested %s executed %s',
                     intent.uid, intent.side, getattr(receipt, 'order_id', None),
                     getattr(receipt, 'status', None), getattr(receipt, 'lots_requested', None),
                     getattr(receipt, 'lots_executed', None))
        raise OrderExecutionError('order not fully confirmed; stopping pass')
    try:
        validate_map(receipt.cash, 'receipt cash')
        if intent.side == 'SELL':
            cash = receipt.cash.copy()
            freeze_money(cash)
            receipt = replace(receipt, cash=cash)
    except ValueError as error:
        LOGGER.error('Stopping pass: invalid confirmed cash UID %s', intent.uid)
        raise OrderExecutionError('invalid receipt cash; stopping pass') from error
    LOGGER.info('Confirmed order: uid=%s side=%s order_id=%s status=%s requested=%d executed=%d',
                receipt.uid, receipt.side, receipt.order_id, receipt.status,
                receipt.lots_requested, receipt.lots_executed)
    reporting.print_order_money(receipt)
    return receipt


def ready_with_diagnostics(snapshot: ExecutionSnapshot, stage: str = 'planning') -> bool:
    """Emit any loaded readiness blocker and return the readiness decision."""
    deferred = snapshot_deferral(snapshot, stage)
    if deferred is None:
        return True
    reporting.emit_diagnostic(deferred)
    return False


def _fresh(account_id: str, data: ExecutionData, uids: Sequence[str], *, valuation=None
           ) -> tuple[ExecutionSnapshot, dict[str, TradeRules]]:
    try:
        snapshot = (data.get_destination(account_id) if valuation is None
                    else data.get_destination(account_id, valuation=valuation))
        LOGGER.info('Execution refresh: account=%s budget=%s available_cash=%s '
                    'limits_ready=%s active_orders=%d', account_id, format_decimal(snapshot.budget),
                    format_decimal_map(snapshot.available_cash), snapshot.limits_ready,
                    len(snapshot.active_orders))
        if not ready_with_diagnostics(snapshot, stage='refresh'):
            return snapshot, {}
        rules = data.get_trade_rules(account_id, uids)
    except ExecutionDataError as error:
        LOGGER.error('Stopping pass: fresh execution availability failed')
        raise OrderExecutionError('execution refresh failed; stopping pass') from error
    validate_rules(rules)
    validate_map(snapshot.quantities, 'fresh quantities')
    validate_map(snapshot.available_cash, 'fresh cash')
    return snapshot, rules


def _sale_currencies(plan: OrderPlan) -> tuple[str, ...]:
    """Resolve each SELL's settlement currency from the plan before submitting."""
    currencies = []
    for intent in plan.sells:
        rule = plan.rules.get(intent.uid)
        if rule is None:
            raise ValueError('missing settlement currency for planned SELL')
        currencies.append(currency_code(rule.currency))
    return tuple(currencies)


def _sale_proceeds(plan: OrderPlan, receipts: Sequence[ExecutionReceipt], currencies: Sequence[str]
                   ) -> tuple[CashProceeds, ...]:
    """Build cash facts from confirmed receipts and fixed settlement currencies."""
    return tuple(CashProceeds(intent.pieces, receipt.cash, currency)
                 for intent, receipt, currency in zip(plan.sells, receipts, currencies))


def _log_restricted_sales(plan: OrderPlan, restricted: Sequence[tuple[int, str]]) -> None:
    for index, currency in restricted:
        LOGGER.info('Defer scoped purchases: sale cash attribution unavailable UID %s '
                    'expected_currency=%s', safe_symbol(plan.sells[index].uid), currency)


def _fresh_money(plan: OrderPlan, ownership: dict[tuple[int, ...], dict[str, Decimal]],
                 snapshot: ExecutionSnapshot, rules: dict[str, TradeRules],
                 sales: Sequence[CashProceeds]) -> dict[tuple[int, ...], Decimal]:
    result = reconcile_rub_sale_cash(
        plan.strategy, CashPools({path: {'rub': amount} for path, amount in plan.money.items()}),
        snapshot.available_cash, spending_limits(plan.strategy, ownership, plan.marks),
        sales, rub_cap=cash_bound(snapshot, rules))
    _log_restricted_sales(plan, result.unknown_restricted)
    if sales and not result.has_new_credit:
        LOGGER.info('Defer scoped purchases: fresh availability has no permitted funded lot')
    assert result.accepted
    return {path: result.pools.amount(path, 'rub') for path in result.pools.balances}


def _positions_match(snapshot: ExecutionSnapshot,
                     ownership: dict[tuple[int, ...], dict[str, Decimal]]) -> bool:
    uids = set(snapshot.quantities) | {uid for values in ownership.values() for uid in values}
    mismatches = {}
    for uid in sorted(uids):
        actual = snapshot.quantities.get(uid, ZERO)
        expected = exact_sum(values.get(uid, ZERO) for values in ownership.values())
        if actual != expected:
            mismatches[uid] = {'expected': expected, 'actual': actual}
    if mismatches:
        LOGGER.info('Defer purchases: fresh positions differ from fixed pass ownership; '
                    'mismatched_instruments=%d', len(mismatches))
        for uid, values in mismatches.items():
            LOGGER.info('Execution position mismatch: uid=%s expected=%s actual=%s',
                        uid, format_decimal(values['expected']), format_decimal(values['actual']))
        return False
    return True


def _wait_for_settlement(account_id: str, data: ExecutionData, uids: Sequence[str],
                         ownership: dict[tuple[int, ...], dict[str, Decimal]], stage: str
                         ) -> tuple[ExecutionSnapshot, dict[str, TradeRules]]:
    """Poll only reads after FILL; never resubmit orders or infer settled money."""
    deadline = monotonic() + SETTLEMENT_TIMEOUT
    snapshot, rules = _fresh(account_id, data, uids)
    while not ready_with_diagnostics(snapshot, stage=stage) or not _positions_match(
            snapshot, ownership):
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        delay = min(SETTLEMENT_RETRY_INTERVAL, remaining)
        LOGGER.info('Waiting for execution settlement: account=%s stage=%s '
                    'retry_in=%s remaining=%s', account_id, stage, delay, remaining)
        sleep(delay)
        if monotonic() >= deadline:
            break
        snapshot, rules = _fresh(account_id, data, uids)
    else:
        LOGGER.info('Execution settlement confirmed: account=%s stage=%s available_cash=%s',
                    account_id, stage, format_decimal_map(snapshot.available_cash))
        return snapshot, rules
    LOGGER.warning('Execution settlement timeout: account=%s stage=%s timeout=%s; '
                   'purchases deferred', account_id, stage, SETTLEMENT_TIMEOUT)
    return snapshot, rules


def _finished_outcome(plan: OrderPlan, ownership: dict[tuple[int, ...], dict[str, Decimal]],
                      rules: dict[str, TradeRules], receipts: Sequence[ExecutionReceipt], *,
                      native: bool = False) -> ExecutionOutcome:
    # On a normal exit, accepted security sales precede all other fills.
    sold = {intent.uid: Decimal(receipt.lots_executed * intent.lot_size)
            for intent, receipt in zip(plan.sells, receipts)}
    sell_deltas = plan.initial_sell_deltas(native=native)
    if (any(delta > sold.get(uid, ZERO) for uid, delta in sell_deltas.items())
            or has_buy_delta(plan.strategy, ownership, rules, native=native)):
        return ExecutionOutcome(ExecutionState.PARTIAL, 'finished', 'remaining_trade_delta',
                                tuple(receipts))
    if receipts:
        return ExecutionOutcome(ExecutionState.FINISHED, 'finished', 'queue_completed',
                                tuple(receipts))
    return ExecutionOutcome(ExecutionState.NOOP, 'finished', 'no_execution')


def _execution_result(plan: OrderPlan, outcome: ExecutionOutcome, *,
                      log_stage: str | None = None) -> ExecutionOutcome:
    sells = sum(receipt.side == 'SELL' for receipt in outcome.receipts)
    LOGGER.info('Execution result: stage=%s confirmed_sells=%d confirmed_buys=%d '
                'planned_sells=%d planned_buys=%d', log_stage or outcome.stage, sells,
                len(outcome.receipts) - sells, len(plan.sells), len(plan.buys))
    return outcome


def execute_plan(account_id: str, plan: OrderPlan, data: ExecutionData,
                 executor: OrderExecutor) -> ExecutionOutcome:
    """Sales confirmed individually; fresh positions/caps constrain a new BUY plan."""
    with _record_confirmed_receipts() as pass_receipts:
        return _execute_plan(account_id, plan, data, executor, pass_receipts)


def _execute_plan(account_id: str, plan: OrderPlan, data: ExecutionData,
                  executor: OrderExecutor, pass_receipts: _PassReceipts) -> ExecutionOutcome:
    # pylint: disable=too-many-locals
    validate_plan(plan.strategy)
    for intent in (*plan.sells, *plan.buys):
        validate_intent(intent)
    validate_monetary_order_plan(plan)
    if not ready_with_diagnostics(plan.snapshot, stage='before_sales'):
        outcome = ExecutionOutcome.stopped('before_sales', 'snapshot_not_ready')
        return _execution_result(plan, outcome)
    currencies = _sale_currencies(plan)
    receipts = pass_receipts.accepted
    ownership = {path: dict(values) for path, values in plan.ownership.items()}
    for intent in plan.sells:
        receipts.append(_submit(account_id, intent, executor, pass_receipts=pass_receipts))
        for path, quantity in intent.pieces.items():
            ownership[path][intent.uid] = difference(ownership[path][intent.uid], quantity)
    uids = sorted(set(monetary_rule_uids(plan)) | set(plan.strategy.target.quantities))
    snapshot, rules = ((plan.snapshot, plan.rules) if not plan.sells
                       else _wait_for_settlement(account_id, data, uids, ownership, 'after_sales'))
    reason = _buy_snapshot_blocker(snapshot, ownership)
    if reason is not None:
        stage = 'after_sales' if plan.sells else 'before_buys'
        reason = 'settlement_timeout' if plan.sells else reason
        outcome = ExecutionOutcome.stopped(stage, reason, receipts)
        return _execution_result(plan, outcome, log_stage='before_buys')
    sales = _sale_proceeds(plan, receipts, currencies)
    money = _fresh_money(plan, ownership, snapshot, rules, sales)
    buys = consume_steps(
        purchase_intent_steps(plan.strategy, snapshot, ownership, plan.marks, rules, money),
        reporting.emit_diagnostic)
    submitted = set()
    while buys:
        intent = buys[0]
        receipts.append(_submit(account_id, intent, executor, pass_receipts=pass_receipts))
        submitted.add(intent.uid)
        for path, quantity in intent.pieces.items():
            ownership[path][intent.uid] = exact_sum((
                ownership[path].get(intent.uid, ZERO), quantity))
            money[path] = difference(
                money[path], exact_product(quantity, plan.marks[intent.uid]))
        if len(buys) == 1:
            break
        snapshot, rules = _wait_for_settlement(account_id, data, uids, ownership, 'after_buy')
        if not ready_with_diagnostics(snapshot, stage='between_buys') or not _positions_match(
                snapshot, ownership):
            return _execution_result(
                plan, ExecutionOutcome.stopped('after_buy', 'settlement_timeout', receipts),
                log_stage='between_buys')
        remaining_rules = {uid: rule for uid, rule in rules.items() if uid not in submitted}
        buys = consume_steps(purchase_intent_steps(
            plan.strategy, snapshot, ownership, plan.marks, remaining_rules, money),
            reporting.emit_diagnostic)
    return _execution_result(plan, _finished_outcome(plan, ownership, rules, receipts))


def _buy_snapshot_blocker(snapshot: ExecutionSnapshot,
                          ownership: dict[tuple[int, ...], dict[str, Decimal]], *,
                          log_stage: str = 'before_buys') -> str | None:
    if not ready_with_diagnostics(snapshot, stage=log_stage):
        return 'snapshot_not_ready'
    if not _positions_match(snapshot, ownership):
        return 'positions_mismatch'
    return None
