"""Call-local preparation, fresh checks, execution and settlement of explicit quantities."""
from collections.abc import Callable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import Decimal
from math import isfinite
from time import monotonic, sleep
from typing import TYPE_CHECKING

from autorepeater import execution, reporting
from autorepeater.diagnostic_facts import consume_steps
from autorepeater.execution import ExecutionOutcome, ExecutionState, OrderExecutionError
from autorepeater.execution_data import (
    ActiveOrder, ExecutionDataError, ExecutionSnapshot, TradeRules,
)
from autorepeater.logging_config import logger
from autorepeater.order_plan import available_sell_lots, build_order_plan
from autorepeater.pass_planning import (
    finalize_strategy_plan, prepare_strategy_context, signed_rub_balance,
)
from autorepeater.quantity_sales import choose_coverage, gross_proceeds
from autorepeater.strategy_contract import iter_strategy_plan, iter_strategy_snapshot
from autorepeater.strategy_data import DataAccessError, InstrumentInfo, InstrumentType
from autorepeater.strategy_plan import ZERO, CoverageCandidate, QuantityFacts, exact_sum
from autorepeater.valuation import SaleFeeEstimate, SellQuote

if TYPE_CHECKING:
    from autorepeater.repeater import AutoRepeater
    from autorepeater.strategy_plan import AllocationProfile


_READ_ERRORS = (DataAccessError, ExecutionDataError, ValueError)
_REPORT_SECONDS = 1
_DEFAULT_SECONDS = 90
_UNARY_SECONDS = 10


@dataclass(frozen=True)
class QuantityTiming:
    """Calendar readings and the available SDK budget come from the launch boundary."""

    clock: Callable[[], datetime] | None = None
    remaining_time_millis: Callable[[], int | float] | None = None
    read_scope: Callable[[float], AbstractContextManager] = nullcontext

    def calendar(self) -> datetime:
        """Use one calendar source for both planning and final admission."""
        return self.clock() if self.clock is not None else datetime.now(UTC)

    def timeout(self) -> float:
        """Reserve the final second for the caller's response."""
        if self.remaining_time_millis is None:
            return _DEFAULT_SECONDS - _REPORT_SECONDS
        milliseconds = self.remaining_time_millis()
        if (isinstance(milliseconds, bool) or not isinstance(milliseconds, (int, float))
                or not isfinite(milliseconds)):
            raise ValueError('invalid invocation budget')
        return milliseconds / 1000 - _REPORT_SECONDS


class _StopPass(Exception):
    """An explicit guard has prohibited any further orders in this invocation."""


class _Reprepare(Exception):
    """A pure final check expired before an order RPC began."""


class _OwnershipError(ValueError):
    """A complete snapshot confirmed an unsupported short."""


def _held_types(snapshot: ExecutionSnapshot) -> dict[str, InstrumentType]:
    return {entry.uid: entry.instrument_type for entry in snapshot.portfolio.positions
            if entry.uid in snapshot.quantities}


def _rule_identity(rule: TradeRules) -> tuple:
    return rule.instrument_type, rule.currency.lower(), rule.lot


def _sell_capacity(snapshot: ExecutionSnapshot, uid: str, rule: TradeRules | None) -> int | None:
    """Positive lots are eligible, zero is finally excluded, None may become available."""
    kind = _held_types(snapshot).get(uid)
    if kind in (InstrumentType.CURRENCY, InstrumentType.FUTURE) and (
            rule is None or rule.instrument_type == kind):
        return 0
    if rule is None:
        return None
    held = snapshot.quantities[uid]
    if rule.currency.lower() != 'rub' or rule.lot > 0 and held < rule.lot:
        return 0
    if kind in (None, InstrumentType.OTHER) or rule.instrument_type != kind:
        return None
    if not (rule.api_trade_available and rule.bestprice_order_available and rule.sell_available):
        return None
    return available_sell_lots(snapshot, uid, rule) or None


def _candidate(uid: str, quote: SellQuote, fee: SaleFeeEstimate,
               capacity: int) -> CoverageCandidate:
    lots = min(capacity, sum(depth for _, depth in quote.bids))
    gross = gross_proceeds(quote.bids, quote.accrued, fee.lot_size, lots)
    return CoverageCandidate(uid, fee.lot_size, quote.bids, quote.accrued,
                             lots, gross, fee.fee_base, fee.fee)


class QuantityPass:  # pylint: disable=too-many-instance-attributes,too-few-public-methods
    """Reuse a single OrderPlan path for the positional stage and each covering sale."""

    def __init__(self, engine: 'AutoRepeater', account_id: str) -> None:
        self.engine = engine
        self.account_id = account_id
        self.timing = engine.quantity_timing
        self.market = engine.market
        self.data = engine.execution_data
        self.deadline = monotonic() + self.timing.timeout()
        self.stage = 'readiness'
        self.instrument = None
        self.profile = None
        self.destination = None
        self.available = False
        self.position = True
        self.window = None
        self.position_reason = 'not_required'
        self.coverage_reason = 'not_required'
        self.last_error = None
        self.receipts = []
        self.last_rub = None
        self.rub = None
        self.rules = {}
        self.quotes = {}
        self.fees = {}

    def run(self, initial_profile: 'AllocationProfile') -> ExecutionOutcome:
        """Perform the early account guard before any strategy broker preparation."""
        if self.market is None or self.market.securities is None:
            raise ValueError('explicit quantities require an execution market')
        try:
            with self.timing.read_scope(self._check_time()):
                self._orders()
                self.stage = 'preparation'
                self.engine.data.begin_snapshot()
                self.instrument = consume_steps(iter_strategy_snapshot(
                    self.engine.strategy, self.engine.data, diagnostics=self.engine.diagnostics),
                    reporting.emit_diagnostic)
                if monotonic() >= self.deadline:
                    raise TimeoutError('instrument preparation deadline expired')
                self.profile = self.engine.strategy.allocation_profile(self.instrument)
                if (not isinstance(self.instrument, InstrumentInfo)
                        or self.profile != initial_profile):
                    raise ValueError('explicit quantity instrument or allocation profile changed')
                return self._run_orders()
        except _StopPass as error:
            return ExecutionOutcome.stopped(self.stage, str(error), self.receipts)
        except _OwnershipError as error:
            if not self.receipts:
                raise
            return ExecutionOutcome.stopped(self.stage, str(error), self.receipts)
        finally:
            if self.last_rub is not None:
                logger.info('Last confirmed RUB for coverage: %s', self.last_rub)

    def _check_time(self, reserve=0) -> float:
        remaining = self.deadline - monotonic()
        if remaining <= 0 or remaining < reserve:
            raise _StopPass('deadline')
        return remaining

    def _read(self, stage, reader, *args, **kwargs):
        self.stage = stage
        self._check_time()
        try:
            result = reader(*args, **kwargs)
        except TimeoutError as error:
            raise _StopPass('deadline') from error
        except _READ_ERRORS:
            self._check_time()
            raise
        self._check_time()
        return result

    def _orders(self) -> None:
        try:
            orders = self._read('readiness', self.data.get_active_orders, self.account_id)
        except _READ_ERRORS as error:
            raise _StopPass('orders_unconfirmed') from error
        if (not isinstance(orders, tuple)
                or any(not isinstance(item, ActiveOrder) for item in orders)):
            raise _StopPass('orders_unconfirmed')
        if orders:
            raise _StopPass('active_order')

    def _read_destination(self, *, need_available: bool) -> ExecutionSnapshot:
        sample = self._read(
            'ownership', self.data.get_destination, self.account_id, explicit_quantities=True,
            position_uid=self.instrument.uid, need_available=need_available)
        if not isinstance(sample, ExecutionSnapshot):
            raise ValueError('explicit quantity ownership snapshot required')
        if sample.ownership_confirmed and any(value < ZERO for value in sample.quantities.values()):
            raise _OwnershipError('short_position')
        return sample

    def _refresh(self, *, need_available: bool) -> ExecutionSnapshot:
        self.destination = None
        while True:
            try:
                sample = self._read_destination(need_available=need_available)
            except _OwnershipError:
                raise
            except _READ_ERRORS as error:
                raise _StopPass('ownership_unconfirmed') from error
            if sample.ownership_confirmed:
                self.destination, self.available = sample, need_available
                return sample
            self._pause(self.deadline)

    def _pause(self, deadline):
        sleep(max(0, min(execution.SETTLEMENT_RETRY_INTERVAL, deadline - monotonic())))

    def _confirmed_rub(self):
        self.rub = self._read(
            'coverage', signed_rub_balance, self.destination, self.market.securities,
            position_uid=self.instrument.uid)
        if self.rub is not None and (self.rub < ZERO or self.last_rub is not None):
            self.last_rub = self.rub
        return self.rub

    def _rule(self, uid, side, *, cached):
        if cached and uid in self.rules:
            return self.rules[uid]
        try:
            rules = self._read('trading_rules', self.data.get_trade_rules, self.account_id,
                               [uid], side=side)
        except _READ_ERRORS:
            return None
        rule = rules.get(uid) if isinstance(rules, dict) else None
        return rule if isinstance(rule, TradeRules) else None

    def _make_plan(self, facts):
        context, unassigned = prepare_strategy_context(
            self.profile, self.destination, quantity_facts=facts)
        plan = consume_steps(iter_strategy_plan(
            self.engine.strategy, self.instrument, context, diagnostics=self.engine.diagnostics),
            reporting.emit_diagnostic)
        plan, ownership, _ = finalize_strategy_plan(plan, context, unassigned, self.destination)
        return plan, ownership, context.marks

    def _position_rule(self, *, cached):
        uid, side = self.instrument.uid, self.window.side
        held_type = _held_types(self.destination).get(uid, InstrumentType.FUTURE)
        if held_type != InstrumentType.FUTURE:
            raise _StopPass('position_identity_unconfirmed')
        held = self.destination.quantities.get(uid, ZERO)
        if (side == 'BUY') != (held == ZERO):
            return None, 'not_required'
        rule = self._rule(uid, side, cached=cached)
        if (rule is None or rule.instrument_type != InstrumentType.FUTURE
                or rule.class_code != self.instrument.class_code or rule.currency.lower() != 'rub'):
            raise _StopPass('position_identity_unconfirmed')
        if not (self.window.allows(self.timing.calendar()) and rule.lot == self.instrument.lot
                and rule.api_trade_available and rule.bestprice_order_available):
            return rule, 'position_unavailable'
        allowed = rule.buy_available if side == 'BUY' else (
            rule.sell_available and available_sell_lots(self.destination, uid, rule) > 0)
        return rule, None if allowed else 'position_unavailable'

    def _prepare_position(self):
        facts = QuantityFacts(self.timing.calendar(), True, position_window=self.window)
        proposed, _, _ = self._make_plan(facts)
        self.window = self.window or proposed.position_window
        if self.window is None:
            return None, proposed.target.empty_reason
        if self.window.side == 'SELL' and not self.available and proposed.target.quantities:
            self._refresh(need_available=True)
        rule, reason = self._position_rule(cached=True)
        if reason is not None:
            return None, reason
        rules = {self.instrument.uid: rule}
        plan, ownership, marks = self._make_plan(replace(
            facts, now=self.timing.calendar(), position_window=self.window))
        if not plan.target.quantities:
            return None, plan.target.empty_reason
        return build_order_plan(plan, self.destination, ownership, marks, rules), None

    def _quote(self, uid, rule):
        saved = self.quotes.get(uid)
        signature = _rule_identity(rule)
        if saved is not None and saved[0] == signature and saved[1].is_fresh(self.market.clock()):
            return saved[1]
        self.quotes.pop(uid, None)
        quote = self._read('coverage_quote', self.market.securities.get_sell_quote, uid)
        if (not isinstance(quote, SellQuote)
                or quote.instrument_type not in (None, rule.instrument_type)):
            raise ValueError('sell quote type is missing or changed')
        self.quotes[uid] = signature, quote
        return quote

    def _cover_quote(self, uid, rule, capacity):
        try:
            quote = self._quote(uid, rule)
            if uid not in self.fees:
                self.fees[uid] = None
                fee = self._read('coverage_fee', self.market.securities.estimate_sale_fee,
                                 self.account_id, uid, quote, rule.lot)
                if isinstance(fee, SaleFeeEstimate):
                    self.fees[uid] = fee
        except _READ_ERRORS:
            return None
        fee = self.fees[uid]
        if fee is None or fee.lot_size != rule.lot:
            return None
        return _candidate(uid, quote, fee, capacity)

    def _coverage_facts(self):
        candidates, selected_rules = [], {}
        temporary = False
        for uid, kind in sorted(_held_types(self.destination).items()):
            if uid == self.instrument.uid or self.destination.quantities[uid] == ZERO:
                continue
            if kind in (InstrumentType.FUTURE, InstrumentType.CURRENCY):
                rule = self.rules.get(uid)
            else:
                rule = self._rule(uid, 'SELL', cached=True)
            capacity = _sell_capacity(self.destination, uid, rule)
            if capacity == 0:
                continue
            fee = self.fees.get(uid)
            if capacity is None or uid in self.fees and (fee is None or fee.lot_size != rule.lot):
                temporary = True
                continue
            candidate = self._cover_quote(uid, rule, capacity)
            if candidate is None:
                temporary = True
                continue
            candidates.append(candidate)
            selected_rules[uid] = rule
        now = self.market.clock()
        fresh = tuple(item for item in candidates if self.quotes[item.uid][1].is_fresh(now))
        return fresh, selected_rules, temporary or len(fresh) != len(candidates)

    def _prepare_coverage(self):
        rub = self._confirmed_rub()
        if rub is None or rub >= ZERO:
            return None, 'cash_unknown' if rub is None else 'not_required'
        if not self.available:
            self._refresh(need_available=True)
            rub = self._confirmed_rub()
            if rub is None or rub >= ZERO:
                return None, 'cash_unknown' if rub is None else 'not_required'
        candidates, rules, temporary = self._coverage_facts()
        plan, ownership, marks = self._make_plan(QuantityFacts(
            self.timing.calendar(), False, rub=rub, coverage=candidates,
            coverage_temporary=temporary))
        if not plan.target.quantities:
            return None, plan.target.empty_reason
        rules = {uid: rules[uid] for uid in plan.target.quantities}
        return build_order_plan(plan, self.destination, ownership, marks, rules), None

    def _advance_position(self, reason):
        logger.info('Explicit position stage complete: %s', reason)
        self.position = False
        self.position_reason = reason
        self.rules.clear()

    def _fresh_position(self, intent):
        rule, reason = self._position_rule(cached=False)
        if reason is not None:
            self._advance_position(reason)
            return None
        self.rules[intent.uid] = rule
        if intent.side == 'SELL' and available_sell_lots(
                self.destination, intent.uid, rule) != intent.lots:
            return None
        return rule

    def _fresh_coverage(self, intent, old_rub):
        rub = self._confirmed_rub()
        if rub is None or rub >= ZERO or rub != old_rub:
            return None
        uid = intent.uid
        rule = self._rule(uid, 'SELL', cached=False)
        if rule is None:
            return None
        self.rules[uid] = rule
        capacity = _sell_capacity(self.destination, uid, rule)
        signature, quote = self.quotes[uid]
        if not capacity or signature != _rule_identity(rule):
            return None
        candidate = _candidate(uid, quote, self.fees[uid], capacity)
        _, lots = choose_coverage((candidate,), rub.copy_negate())
        return rule if lots == intent.lots else None

    def _barrier(self, plan, intent):
        old_rub = self.rub
        self.rules.clear()
        fresh = self._refresh(need_available=intent.side == 'SELL')
        if self.position:
            rule = self._fresh_position(intent)
        else:
            rule = self._fresh_coverage(intent, old_rub)
        if (rule is None or fresh.quantities != plan.snapshot.quantities
                or _held_types(fresh) != _held_types(plan.snapshot)):
            return None
        self._orders()
        return replace(plan, snapshot=fresh, rules={intent.uid: rule})

    def _before_submit(self, intent):
        self.stage = 'submission'
        if self.position and not self.window.allows(self.timing.calendar()):
            self._advance_position('position_unavailable')
            raise _Reprepare
        if not self.position and not self.quotes[intent.uid][1].is_fresh(self.market.clock()):
            self.quotes.pop(intent.uid)
            raise _Reprepare
        self._check_time(reserve=_UNARY_SECONDS)

    def _finish(self):
        if self.last_error is not None:
            if not self.receipts:
                raise OrderExecutionError(self.last_error)
            return ExecutionOutcome.stopped('submission', self.last_error, self.receipts)
        if self.position_reason != 'not_required':
            return ExecutionOutcome.stopped('position', self.position_reason, self.receipts)
        if self.coverage_reason not in ('not_required', 'coverage_exhausted'):
            return ExecutionOutcome.stopped('coverage', self.coverage_reason, self.receipts)
        if self.coverage_reason == 'coverage_exhausted':
            state = ExecutionState.PARTIAL if self.receipts else ExecutionState.NOOP
            return ExecutionOutcome(state, 'coverage', self.coverage_reason, tuple(self.receipts))
        state = ExecutionState.FINISHED if self.receipts else ExecutionState.NOOP
        return ExecutionOutcome(state, 'finished', 'filled' if self.receipts else 'no_orders',
                                tuple(self.receipts))

    def _terminal_fill(self, intent, receipt, before, rub):
        pieces = Decimal(receipt.lots_executed * intent.lot_size)
        expected = exact_sum((before, pieces if intent.side == 'BUY' else pieces.copy_negate()))
        self.destination = None
        interval = monotonic() + execution.SETTLEMENT_TIMEOUT
        reason = 'unsettled_ownership'
        while True:
            sample = self._settlement_snapshot()
            if sample is not None and sample.quantities.get(intent.uid, ZERO) == expected:
                self.destination, self.available = sample, not self.position
                if self.position:
                    return ('not_required' if intent.side == 'BUY' or expected == ZERO
                            else 'position_unavailable')
                balance = self._confirmed_rub()
                if balance is not None and balance > rub:
                    return 'not_required'
                reason = 'coverage_unavailable' if balance is not None else 'cash_unknown'
            else:
                reason = 'unsettled_ownership'
            self._check_time()
            remaining = interval - monotonic()
            if remaining <= 0:
                if reason == 'unsettled_ownership':
                    raise _StopPass(reason)
                return reason
            self._pause(min(interval, self.deadline))

    def _settlement_snapshot(self):
        try:
            sample = self._read_destination(need_available=not self.position)
        except _OwnershipError:
            raise
        except _READ_ERRORS:
            return None
        return sample if sample.ownership_confirmed else None

    def _send(self, plan, intent):
        before = self.destination.quantities.get(intent.uid, ZERO)
        rub = self.rub
        result = self.market.execute(
            self.account_id, plan, self.data, self.engine.executor,
            before_submit=lambda: self._before_submit(intent))
        self.receipts.extend(result.receipts)
        if result.reason in ('active_order', 'submission_uncertain', 'snapshot_not_ready'):
            raise _StopPass(result.reason)
        if result.reason != 'submission_not_started':
            self.destination = None
        if result.reason in ('order_rejected', 'submission_not_started'):
            logger.error('Definite order rejection: %s', result.reason)
            self.last_error = result.reason
            reason = 'not_required'
        elif result.reason == 'filled':
            reason = self._terminal_fill(intent, result.receipts[0], before, rub)
        elif result.reason == 'terminal_zero':
            reason = 'position_unavailable' if self.position else 'coverage_unavailable'
        else:
            raise _StopPass(result.reason)
        if self.position:
            self._advance_position(reason)
            return True
        self.coverage_reason = reason
        self.rules.clear()
        self.quotes.clear()
        return result.reason == 'filled' and reason == 'not_required'

    def _next_order(self):
        while True:
            if self.destination is None:
                self._refresh(need_available=False)
            self.stage = 'planning'
            plan, reason = self._prepare_position() if self.position else self._prepare_coverage()
            intents = () if plan is None else (*plan.sells, *plan.buys)
            if not intents:
                if self.position:
                    self._advance_position(reason or 'position_unavailable')
                    continue
                self.coverage_reason = reason or 'coverage_unavailable'
                return None
            intent, = intents
            was_position = self.position
            checked = self._barrier(plan, intent)
            if checked is not None:
                return checked, intent
            if not was_position and (self.rub is None or self.rub >= ZERO):
                self.coverage_reason = 'cash_unknown' if self.rub is None else 'not_required'
                return None

    def _run_orders(self):
        while (next_order := self._next_order()) is not None:
            checked, intent = next_order
            try:
                self._before_submit(intent)
                logger.info('Explicit order: uid=%s side=%s lots=%s reason=%s debug=%s',
                            intent.uid, intent.side, intent.lots, checked.strategy.decision.reason,
                            self.engine.debug)
                if self.engine.debug:
                    self._before_submit(intent)
                    if self.position:
                        logger.info(
                            'Coverage depends on portfolio after the proposed position order')
                    return ExecutionOutcome(ExecutionState.NOOP, 'planning', 'no_execution')
                if not self._send(checked, intent):
                    break
            except _Reprepare:
                continue
        result = self._finish()
        if self.engine.debug and result.state == ExecutionState.NOOP:
            return ExecutionOutcome(ExecutionState.NOOP, 'planning', 'no_execution')
        return result
