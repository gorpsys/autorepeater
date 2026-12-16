"""Neutral orchestration of fresh strategy checks and finite execution passes."""
from dataclasses import replace
from time import monotonic, sleep

from autorepeater.diagnostic_facts import consume_steps
from autorepeater.execution import (
    ExecutionOutcome, ExecutionState, OrderExecutionError, OrderExecutor,
    _record_confirmed_receipts, execute_plan, ready_with_diagnostics,
)
from autorepeater.execution_data import (
    AccountReadiness, ExecutionData, ExecutionDataError, ExecutionSnapshot,
)
from autorepeater.execution_market import ExecutionMarket
from autorepeater.logging_config import logger
from autorepeater.order_plan import (
    OrderPlan, build_prepared_order_plan_steps, prepare_order_preview,
)
from autorepeater.pass_planning import (
    QuantityPreparation, finalize_strategy_plan, prepare_strategy_context,
)
from autorepeater.quantity_pass import QuantityPass, QuantityTiming
from autorepeater.strategy_contract import (
    Strategy, StrategyDiagnostics, iter_strategy_plan, iter_strategy_snapshot,
    validate_event_accounts, validate_strategy,
)
from autorepeater.strategy_data import DataAccessError, StrategyData
from autorepeater.strategy_plan import AllocationProfile
from autorepeater.valuation import Valuation
from autorepeater import reporting

READINESS_TIMEOUT = 30
READINESS_RETRY_INTERVAL = 5


class AccountNotReadyError(Exception):
    """Confirmed account blockers stopped this pass, independently of transport errors."""


class AutoRepeater:  # pylint: disable=too-many-instance-attributes
    """Check strategy policy from neutral reads, then execute its bounded plan."""

    # pylint: disable-next=too-many-arguments
    def __init__(self, strategy: Strategy, data: StrategyData, execution_data: ExecutionData,
                 executor: OrderExecutor, *, market: ExecutionMarket | None = None,
                 diagnostics: StrategyDiagnostics | None = None,
                 quantity_timing: QuantityTiming | None = None) -> None:
        self.strategy = validate_strategy(strategy)
        self.data = data
        self.execution_data = execution_data
        self.executor = executor
        self.market = market
        self.diagnostics = diagnostics
        self.quantity_timing = quantity_timing if quantity_timing is not None else QuantityTiming()
        self.debug = False

    def set_debug(self, debug: bool) -> None:
        """Debug still validates the whole financial and physical plan."""
        if not isinstance(debug, bool):
            raise TypeError("Debug flag must be boolean")
        self.debug = debug

    def _wait_for_readiness(self, dst_account_id: str) -> None:
        started = monotonic()
        deadline = started + READINESS_TIMEOUT
        next_check = started
        last = None
        while (now := monotonic()) < deadline:
            if now < next_check:
                sleep(min(next_check, deadline) - now)
                continue
            last = self.execution_data.get_readiness(dst_account_id, timeout=deadline - now)
            if not isinstance(last, AccountReadiness):
                raise ValueError('readiness must be AccountReadiness')
            now = monotonic()
            if last.ready and now <= deadline:
                return
            # Skip elapsed slots, including one occupied by a slow read.
            next_check = started + ((now - started) // READINESS_RETRY_INTERVAL + 1) * (
                READINESS_RETRY_INTERVAL)
        if last is None:
            raise ExecutionDataError('readiness read deadline expired') from TimeoutError(
                'readiness read deadline expired')
        raise AccountNotReadyError(
            f'account not ready within {READINESS_TIMEOUT} seconds: '
            f'loading={last.loading} portfolio_blocked={last.portfolio_blocked} '
            f'positions_blocked={last.positions_blocked} '
            f'active_order_count={last.active_order_count}')

    def _load_destination(self, dst_account_id: str,
                          valuation: Valuation | None) -> ExecutionSnapshot:
        destination = (self.execution_data.get_destination(dst_account_id)
                       if valuation is None else self.execution_data.get_destination(
                           dst_account_id, valuation=valuation))
        if valuation is not None and destination.fx_snapshot is not valuation.fx:
            raise ValueError('destination must share the pass FX snapshot')
        if not ready_with_diagnostics(destination):
            raise AccountNotReadyError('account became not ready after preflight')
        return destination

    def sync_accounts(self, dst_account_id: str, *,
                      valuation: Valuation | None = None) -> ExecutionOutcome:
        """Validate every main target before reading rules or sending any order."""
        initial = getattr(self.strategy, 'initial_profile', None)
        if isinstance(initial, AllocationProfile) and initial.explicit_quantities:
            return QuantityPass(self, dst_account_id).run(initial)
        with _record_confirmed_receipts():
            orders, valuation = self._prepare_orders(dst_account_id, valuation)
            reporting.print_rebalance_plan(orders, self.debug)
            if self.debug:
                return ExecutionOutcome(ExecutionState.NOOP, 'planning', 'no_execution')
            if self.market is None and valuation is not None:
                valuation.validate_fresh()
                if any(rule.currency.lower() != 'rub' for rule in orders.rules.values()):
                    raise ValueError(
                        'FX financing is not supported until FX execution is integrated')
        if self.market is not None and valuation is not None:
            return self.market.execute(dst_account_id, orders, self.execution_data,
                                       self.executor, valuation)
        return execute_plan(dst_account_id, orders, self.execution_data, self.executor)

    def _planning_snapshots(self, dst_account_id: str, valuation: Valuation | None):
        """Load the monetary inputs with the shared FX snapshot and readiness checks."""
        self._wait_for_readiness(dst_account_id)
        self.data.begin_snapshot()
        if valuation is None and self.market is not None:
            valuation = self.market.valuation()
        if valuation is not None:
            valuation.begin_pass()
        destination = self._load_destination(dst_account_id, valuation)
        snapshot = consume_steps(
            iter_strategy_snapshot(
                self.strategy,
                self.data if valuation is None else valuation.strategy_data(self.data),
                diagnostics=self.diagnostics),
            reporting.emit_diagnostic)
        if valuation is not None:
            # Source discovery extends the same rates without revaluing the destination.
            destination = replace(destination, fx_snapshot=valuation.fx)
        return destination, snapshot, valuation

    # Keep strategy validation and the physical preview together for both profiles.
    # pylint: disable-next=too-many-locals
    def _prepare_orders(self, dst_account_id: str, valuation: Valuation | None, *,
                        quantity: QuantityPreparation | None = None
                        ) -> tuple[OrderPlan, Valuation | None]:
        try:
            if quantity is None:
                destination, snapshot, valuation = self._planning_snapshots(
                    dst_account_id, valuation)
                profile = self.strategy.allocation_profile(snapshot)
                context, unassigned = prepare_strategy_context(profile, destination)
            else:
                destination, snapshot = quantity.destination, quantity.snapshot
                profile = quantity.profile
                context, unassigned = prepare_strategy_context(
                    profile, destination, quantity_facts=quantity.facts)
            plan = consume_steps(iter_strategy_plan(
                self.strategy, snapshot, context, diagnostics=self.diagnostics),
                reporting.emit_diagnostic)
            plan, ownership, uids = finalize_strategy_plan(
                plan, context, unassigned, destination, profile=profile)
            rules = (self.execution_data.get_trade_rules(dst_account_id, uids) if quantity is None
                     else {uid: quantity.rules[uid] for uid in uids})
            preview = prepare_order_preview(plan, destination, ownership, context.marks, rules)
            funding = (self.market.funding_inputs(
                dst_account_id, valuation, uids, trading=self.market.needs_trading(
                    plan, destination, preview[0], context.marks, rules))
                       if self.market is not None and valuation is not None else None)
            return consume_steps(build_prepared_order_plan_steps(
                plan, destination, context.marks, rules, preview, funding=funding),
                reporting.emit_diagnostic), valuation
        except ValueError as error:
            logger.error('Rebalance rejected for destination %s: %s', dst_account_id, error)
            raise

    def _local_pass(self, dst: str) -> None:
        try:
            self.sync_accounts(dst)
        except (AccountNotReadyError, DataAccessError, ExecutionDataError,
                OrderExecutionError) as error:
            logger.error('Current pass stopped for destination %s: %s', dst, error)

    def _handle_position_event(self, event, dst: str) -> None:
        triggered = self.strategy.should_rebalance(event, dst)
        if not isinstance(triggered, bool):
            raise ValueError('strategy should_rebalance must return bool')
        if triggered:
            self._local_pass(dst)
        else:
            reporting.print_skipped_strategy_event(event)

    def mainflow(self, dst: str) -> None:
        """Reconcile after stream loss; healthy subscriptions remain event-driven."""
        self._local_pass(dst)
        delay = 1
        while True:
            accounts = validate_event_accounts(self.strategy.event_accounts(dst))
            try:
                events = iter(self.data.position_events(accounts))
            except DataAccessError:
                logger.error('Position stream stopped for destination %s', dst)
            else:
                subscribed = monotonic()
                while True:
                    try:
                        event = next(events)
                    except StopIteration:
                        logger.warning('Position stream ended for destination %s', dst)
                        break
                    except DataAccessError:
                        logger.error('Position stream stopped for destination %s', dst)
                        break
                    if event.has_position and monotonic() - subscribed >= 60:
                        delay = 1
                    self._handle_position_event(event, dst)
            logger.warning('Position stream reconnect for destination %s in %s seconds', dst, delay)
            sleep(delay)
            self._local_pass(dst)
            delay = min(delay * 2, 30)
