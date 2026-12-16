"""Physical intents and diagnostics for an already loaded execution snapshot."""
from collections.abc import Generator, Iterator
from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_EVEN, localcontext
from typing import Literal

from autorepeater.cash_pools import initial_rub_cash_pools, spending_limits
from autorepeater.diagnostic_facts import (
    Fact, SaleDeferred, SnapshotDeferred, consume_steps, preserve_step_stop,
)
from autorepeater.execution_data import ExecutionSnapshot, TradeRules
from autorepeater.fx_funding import FundingInputs, FundingPlan, build_funding_plan
from autorepeater.order_intent import OrderIntent, take_pieces, validate_intent
from autorepeater.purchase_plan import purchase_intent_steps
from autorepeater.strategy_data import InstrumentType
from autorepeater.strategy_plan import (
    ZERO, StrategyPlan, TradeMode, allocate_floor, difference,
    exact_sum, finite_decimal, nodes, validate_map, validate_plan,
)

PreparedOrderPreview = tuple[
    dict[tuple[int, ...], dict[str, Decimal]], dict[tuple[int, ...], Decimal]]


@dataclass(frozen=True)
class OrderPlan:  # pylint: disable=too-many-instance-attributes
    """One pass, including fixed ownership and initial spending permissions.

    ``buys`` previews purchases on the initial snapshot. Execution recalculates
    purchases from refreshed positions, cash and limits.
    """
    strategy: StrategyPlan
    snapshot: ExecutionSnapshot
    ownership: dict[tuple[int, ...], dict[str, Decimal]]
    marks: dict[str, Decimal]
    rules: dict[str, TradeRules]
    money: dict[tuple[int, ...], Decimal]
    sells: tuple[OrderIntent, ...]
    buys: tuple[OrderIntent, ...]
    funding: FundingPlan | None = None
    sell_deltas: dict[str, Decimal] | None = None

    def initial_sell_deltas(self, *, native: bool) -> dict[str, Decimal]:
        """Recover pre-limit deltas when a caller constructs the plan directly."""
        if self.sell_deltas is not None:
            return self.sell_deltas
        inputs = _sale_inputs(
            self.strategy, self.snapshot, self.ownership, self.rules, native=native)
        return {uid: delta for uid, _, delta, _, _ in inputs if delta > ZERO}


def order_snapshot_ready(snapshot: ExecutionSnapshot) -> bool:
    """Decide readiness from the loaded limits and outstanding orders."""
    return bool(snapshot.limits_ready) and not snapshot.active_orders


def snapshot_deferral(snapshot: ExecutionSnapshot, stage: str) -> SnapshotDeferred | None:
    """Capture loaded readiness blockers for this trading phase."""
    if order_snapshot_ready(snapshot):
        return None
    return SnapshotDeferred(stage, snapshot.limits_ready, len(snapshot.active_orders),
                            tuple(snapshot.available_cash.items()))


def validate_rules(rules: dict[str, TradeRules]) -> None:
    """Own limits are native currency amounts and integral nonmargin lot caps."""
    for uid, rule in rules.items():
        if not isinstance(rule, TradeRules):
            raise ValueError(f'trade rules[{uid}]: expected TradeRules')
        if isinstance(rule.lot, bool) or not isinstance(rule.lot, int) or rule.lot <= 0:
            raise ValueError(f'trade rules[{uid}]: invalid lot')
        if not isinstance(rule.currency, str) or not rule.currency:
            raise ValueError(f'trade rules[{uid}]: invalid currency')
        if (not isinstance(rule.api_trade_available, bool)
                or not isinstance(rule.bestprice_order_available, bool)
                or not isinstance(rule.buy_available, bool)
                or not isinstance(rule.sell_available, bool)):
            raise ValueError(f'trade rules[{uid}]: invalid permission')
        finite_decimal(rule.buy_money_amount, f'trade rules[{uid}].buy_money_amount')
        for cap in (rule.buy_max_lots, rule.sell_max_lots):
            if isinstance(cap, bool) or not isinstance(cap, int) or cap < 0:
                raise ValueError(f'trade rules[{uid}]: invalid own cap')


def _validate_ownership(strategy: StrategyPlan, snapshot: ExecutionSnapshot,
                        ownership: dict[tuple[int, ...], dict[str, Decimal]]) -> set[str]:
    """Every physical quantity must belong to exactly the declared occurrence pool."""
    paths = {node.path for node in nodes(strategy) if node.unassigned or not node.children}
    if set(ownership) != paths:
        raise ValueError('ownership paths must match leaves/unassigned occurrences')
    for path, quantities in ownership.items():
        validate_map(quantities, f'ownership {path}')
    uids = set(snapshot.quantities) | {
        uid for quantities in ownership.values() for uid in quantities}
    for uid in uids:
        owned = exact_sum(quantities.get(uid, ZERO) for quantities in ownership.values())
        if owned != snapshot.quantities.get(uid, ZERO):
            raise ValueError(f'ownership does not conserve destination UID {uid}')
    return uids


def _validate_target_marks(strategy: StrategyPlan,
                           ownership: dict[tuple[int, ...], dict[str, Decimal]],
                           marks: dict[str, Decimal], futures: set[str]) -> None:
    """Check unassigned ownership and valuation for every node before any intent."""
    for node in nodes(strategy):
        for uid, quantity in node.unassigned.items():
            if ownership[node.path].get(uid, ZERO) < quantity:
                raise ValueError(f'ownership missing unassigned UID {uid}')
        for uid in node.target.quantities:
            if uid in futures:
                if not strategy.explicit_quantities:
                    raise ValueError('ordinary targets cannot trade futures')
                continue
            _validate_monetary_mark(node.target, uid, marks, strategy.explicit_quantities)


def _validate_monetary_mark(target, uid, marks, explicit):
    if explicit:
        if target.quantities[uid] > 0:
            finite_decimal(target.prices.get(uid), 'sale target mark', positive=True)
        return
    if uid not in marks:
        raise ValueError(f'marks missing target UID {uid}')
    if marks[uid] <= 0 < target.quantities[uid]:
        raise ValueError(f'positive mark required for target UID {uid}')


def _validate_inputs(strategy: StrategyPlan, snapshot: ExecutionSnapshot,
                     ownership: dict[tuple[int, ...], dict[str, Decimal]],
                     marks: dict[str, Decimal], rules: dict[str, TradeRules]) -> None:
    validate_plan(strategy)
    validate_map(snapshot.quantities, 'destination quantities')
    validate_map(snapshot.available_quantities, 'free quantities')
    if not strategy.explicit_quantities:
        validate_map(snapshot.available_cash, 'available cash')
    validate_map(marks, 'marks')
    validate_rules(rules)
    uids = _validate_ownership(strategy, snapshot, ownership)
    futures = _future_uids(snapshot, rules)
    _validate_target_marks(strategy, ownership, marks, futures)
    if strategy.explicit_quantities:
        if not snapshot.ownership_confirmed:
            raise ValueError('explicit quantities require confirmed ownership')
        return
    for uid in uids:
        if uid in futures:
            continue
        if uid not in marks:
            raise ValueError(f'marks missing destination UID {uid}')
        if marks[uid] <= 0 < snapshot.quantities.get(uid, ZERO):
            raise ValueError(f'positive mark required for destination UID {uid}')


def _future_uids(snapshot: ExecutionSnapshot, rules: dict[str, TradeRules]) -> set[str]:
    return ({entry.uid for entry in snapshot.portfolio.positions
             if entry.instrument_type == InstrumentType.FUTURE} |
            {uid for uid, rule in rules.items() if rule.instrument_type == InstrumentType.FUTURE})


def monetary_rule_uids(plan: OrderPlan) -> list[str]:
    """Limit money and midpoint refreshes to the settled-money instruments."""
    return sorted(set(plan.rules) - _future_uids(plan.snapshot, plan.rules))


def validate_monetary_order_plan(plan: OrderPlan) -> None:
    """Prevent a physical futures intent from reaching a cash-ledger executor."""
    targets = {uid for node in nodes(plan.strategy) for uid in node.target.quantities}
    intents = (*plan.buys, *plan.sells)
    if plan.funding is not None:
        intents += plan.funding.demands + tuple(item.intent for item in plan.funding.purchases)
    if plan.strategy.explicit_quantities or any(intent.explicit_quantities for intent in intents):
        raise ValueError('monetary execution does not accept explicit quantity orders')
    if (targets | {intent.uid for intent in intents}) & _future_uids(plan.snapshot, plan.rules):
        raise ValueError('monetary execution does not accept futures orders')


def _sale_capacities(strategy: StrategyPlan,
                     ownership: dict[tuple[int, ...], dict[str, Decimal]], uid: str
                     ) -> tuple[dict[tuple[int, ...], Decimal], dict[tuple[int, ...], Decimal]]:
    """Only unassigned holdings and rebalance-authorized leaf excess may be sold."""
    capacities = {}
    deltas = {}
    if strategy.explicit_quantities:
        if uid in strategy.target.quantities and strategy.decision.mode == TradeMode.REBALANCE:
            delta = difference(ownership[strategy.path].get(uid, ZERO),
                               strategy.target.quantities[uid])
            if delta > ZERO:
                return {strategy.path: delta}, {strategy.path: delta}
        return capacities, deltas
    for node in nodes(strategy):
        held = ownership.get(node.path, {}).get(uid, ZERO)
        unassigned = node.unassigned.get(uid, ZERO)
        if unassigned:
            capacities[node.path] = unassigned
            deltas[node.path] = unassigned
        if not node.children and node.decision.mode == TradeMode.REBALANCE:
            delta = max(ZERO, difference(held, node.target.quantities.get(uid, ZERO)))
            if delta:
                capacities[node.path] = held
                deltas[node.path] = delta
    return capacities, deltas


def _sale_inputs(strategy: StrategyPlan, snapshot: ExecutionSnapshot,
                 ownership: dict[tuple[int, ...], dict[str, Decimal]],
                 rules: dict[str, TradeRules], *, native: bool
                 ) -> Iterator[tuple[str, TradeRules | None, Decimal,
                                     dict[tuple[int, ...], Decimal],
                                     dict[tuple[int, ...], Decimal]]]:
    """Find eligible excess and owner bounds before lot and broker limits."""
    futures = _future_uids(snapshot, rules)
    for uid, current in sorted(snapshot.quantities.items()):
        if (strategy.explicit_quantities and uid not in strategy.target.quantities
                or not strategy.explicit_quantities and uid in futures):
            continue
        rule = rules.get(uid)
        if not _sale_permitted(rule, native=native, explicit=strategy.explicit_quantities):
            yield uid, None, ZERO, {}, {}
            continue
        excess = max(ZERO, difference(current, strategy.target.quantities.get(uid, ZERO)))
        capacities, deltas = _sale_capacities(strategy, ownership, uid)
        yield uid, rule, min(excess, exact_sum(deltas.values())), capacities, deltas


def _sale_permitted(rule, *, native, explicit):
    if rule is None:
        return False
    currency = rule.currency.lower() if explicit else rule.currency
    if currency != 'rub' and not native:
        return False
    return (rule.api_trade_available and rule.bestprice_order_available
            and (not explicit or rule.sell_available))


def available_sell_lots(snapshot: ExecutionSnapshot, uid: str, rule: TradeRules) -> int:
    """Count only complete, free and broker-permitted own lots for an explicit sale."""
    if (rule.lot <= 0 or not rule.api_trade_available or not rule.bestprice_order_available
            or not rule.sell_available):
        return 0
    pieces = min(snapshot.available_quantities.get(uid, ZERO), snapshot.quantities.get(uid, ZERO))
    return max(0, min(allocate_floor(pieces, Decimal(rule.lot)), rule.sell_max_lots))


def iter_sale_steps(strategy: StrategyPlan, snapshot: ExecutionSnapshot,
                    ownership: dict[tuple[int, ...], dict[str, Decimal]],
                    rules: dict[str, TradeRules], *, native: bool = False
                    ) -> Iterator[tuple[str, OrderIntent | None,
                                        Literal['unavailable', 'residual'] | None]]:
    """Yield each sale intent and its deferral in UID order."""
    for uid, intent, reason, _ in _iter_sale_steps(
            strategy, snapshot, ownership, rules, native=native):
        yield uid, intent, reason


def _iter_sale_steps(strategy: StrategyPlan, snapshot: ExecutionSnapshot,
                     ownership: dict[tuple[int, ...], dict[str, Decimal]],
                     rules: dict[str, TradeRules], *, native: bool
                     ) -> Iterator[tuple[str, OrderIntent | None,
                                         Literal['unavailable', 'residual'] | None, Decimal]]:
    # pylint: disable=too-many-locals
    """Retain the pre-limit delta with each executable step for the full plan."""
    for uid, rule, delta, capacities, deltas in _sale_inputs(
            strategy, snapshot, ownership, rules, native=native):
        if rule is None:
            yield uid, None, 'unavailable', ZERO
            continue
        lots = _physical_sale_lots(strategy, snapshot, uid, rule, delta, capacities)
        intent = None
        if lots:
            amount = Decimal(lots * rule.lot)
            pieces = take_pieces(min(amount, exact_sum(deltas.values())), deltas)
            remainder = difference(amount, exact_sum(pieces.values()))
            if remainder:
                extra = take_pieces(remainder, {
                    path: difference(held, pieces.get(path, ZERO))
                    for path, held in capacities.items()})
                for path, quantity in extra.items():
                    pieces[path] = exact_sum((pieces.get(path, ZERO), quantity))
            intent = OrderIntent(uid, 'SELL', lots, rule.lot, pieces, strategy.explicit_quantities)
            validate_intent(intent)
        yield uid, intent, 'residual' if delta != Decimal(lots * rule.lot) else None, delta


def _physical_sale_lots(strategy, snapshot, uid, rule, delta, capacities):
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    size = Decimal(rule.lot)
    if strategy.explicit_quantities:
        return min(allocate_floor(delta, size), available_sell_lots(snapshot, uid, rule))
    with localcontext() as context:
        context.prec = max(28, len(delta.as_tuple().digits) + 4)
        rounded = int((delta / size).to_integral_value(rounding=ROUND_HALF_EVEN))
    return min(rounded, allocate_floor(snapshot.available_quantities.get(uid, ZERO), size),
               allocate_floor(exact_sum(capacities.values()), size), rule.sell_max_lots)


def sale_intents(strategy: StrategyPlan, snapshot: ExecutionSnapshot,
                 ownership: dict[tuple[int, ...], dict[str, Decimal]],
                 rules: dict[str, TradeRules], *, native: bool = False) -> tuple[OrderIntent, ...]:
    """Calculate executable sales from loaded inputs."""
    sales, _ = consume_steps(sale_preview_steps(
        strategy, snapshot, ownership, rules, native=native))
    return sales


def sale_preview_steps(
        strategy: StrategyPlan, snapshot: ExecutionSnapshot,
        ownership: dict[tuple[int, ...], dict[str, Decimal]], rules: dict[str, TradeRules], *,
        native: bool,
) -> Generator[SaleDeferred, None, tuple[tuple[OrderIntent, ...], dict[str, Decimal]]]:
    """Yield each deferral before calculating the next UID and return the preview."""
    with preserve_step_stop():
        result = []
        deltas = {}
        for uid, intent, reason, delta in _iter_sale_steps(
                strategy, snapshot, ownership, rules, native=native):
            if reason is not None:
                yield SaleDeferred(uid, reason)
            if intent is not None:
                result.append(intent)
            if delta > ZERO:
                deltas[uid] = delta
        return tuple(result), deltas


def prepare_order_preview(strategy: StrategyPlan, snapshot: ExecutionSnapshot,
                          ownership: dict[tuple[int, ...], dict[str, Decimal]],
                          marks: dict[str, Decimal],
                          rules: dict[str, TradeRules]) -> PreparedOrderPreview:
    """Normalize ownership and validate every target before calculating any intent."""
    ownership = {path: dict(quantities) for path, quantities in ownership.items()}
    for node in nodes(strategy):
        if node.unassigned:
            area = ownership.setdefault(node.path, {})
            for uid, quantity in node.unassigned.items():
                area.setdefault(uid, quantity)
    _validate_inputs(strategy, snapshot, ownership, marks, rules)
    if strategy.explicit_quantities:
        return ownership, {strategy.path: max(ZERO, snapshot.available_cash.get('rub', ZERO))}
    monetary_marks = _monetary_marks(snapshot, marks, rules)
    cash = initial_rub_cash_pools(
        snapshot, rules, spending_limits(strategy, ownership, monetary_marks))
    money = {path: amounts['rub'] for path, amounts in cash.balances.items()}
    return ownership, money


def finish_order_plan(strategy: StrategyPlan, snapshot: ExecutionSnapshot,
                      marks: dict[str, Decimal], rules: dict[str, TradeRules],
                      preview: tuple[dict[tuple[int, ...], dict[str, Decimal]],
                                     dict[tuple[int, ...], Decimal],
                                     tuple[OrderIntent, ...], tuple[OrderIntent, ...]], *,
                      funding: FundingInputs | None = None,
                      sell_deltas: dict[str, Decimal] | None = None) -> OrderPlan:
    # pylint: disable=too-many-arguments
    """Attach optional conditional funding after the executable preview."""
    ownership, money, sells, buys = preview
    marks = dict(marks) if strategy.explicit_quantities else _monetary_marks(snapshot, marks, rules)
    funding_plan = None
    if funding is not None:
        if strategy.explicit_quantities:
            raise ValueError('explicit quantity plans do not use monetary funding')
        validate_rules(dict(funding.fx_rules))
        funding_plan = build_funding_plan(strategy, snapshot, ownership, marks, rules,
                                          spending_limits(strategy, ownership, marks), funding)
    return OrderPlan(strategy, snapshot, ownership, marks, dict(rules), money,
                     sells, buys, funding_plan, sell_deltas)


def _monetary_marks(snapshot, marks, rules):
    futures = _future_uids(snapshot, rules)
    return {uid: value for uid, value in marks.items() if uid not in futures}


def build_order_plan(strategy: StrategyPlan, snapshot: ExecutionSnapshot,
                     ownership: dict[tuple[int, ...], dict[str, Decimal]],
                     marks: dict[str, Decimal], rules: dict[str, TradeRules], *,
                     funding: FundingInputs | None = None) -> OrderPlan:
    # pylint: disable=too-many-arguments
    """Calculate the physical plan and optional conditional funding."""
    return consume_steps(build_order_plan_steps(
        strategy, snapshot, ownership, marks, rules, funding=funding))


def build_order_plan_steps(
        strategy: StrategyPlan, snapshot: ExecutionSnapshot,
        ownership: dict[tuple[int, ...], dict[str, Decimal]],
        marks: dict[str, Decimal], rules: dict[str, TradeRules], *,
        funding: FundingInputs | None = None) -> Generator[Fact, None, OrderPlan]:
    # pylint: disable=too-many-arguments
    """Validate and prepare the inputs before calculating the physical preview."""
    with preserve_step_stop():
        prepared = prepare_order_preview(strategy, snapshot, ownership, marks, rules)
        return (yield from build_prepared_order_plan_steps(
            strategy, snapshot, marks, rules, prepared, funding=funding))


def build_prepared_order_plan(strategy: StrategyPlan, snapshot: ExecutionSnapshot,
                              marks: dict[str, Decimal], rules: dict[str, TradeRules],
                              prepared: PreparedOrderPreview, *,
                              funding: FundingInputs | None = None) -> OrderPlan:
    # pylint: disable=too-many-arguments
    """Calculate intents from the result of prepare_order_preview."""
    return consume_steps(build_prepared_order_plan_steps(
        strategy, snapshot, marks, rules, prepared, funding=funding))


def build_prepared_order_plan_steps(
        strategy: StrategyPlan, snapshot: ExecutionSnapshot, marks: dict[str, Decimal],
        rules: dict[str, TradeRules], prepared: PreparedOrderPreview, *,
        funding: FundingInputs | None = None) -> Generator[Fact, None, OrderPlan]:
    # pylint: disable=too-many-arguments
    """Yield physical deferrals in order before validating optional funding."""
    with preserve_step_stop():
        ownership, money = prepared
        sells, buys, sell_deltas = (), (), {}
        deferred = snapshot_deferral(snapshot, 'planning')
        if deferred is not None:
            yield deferred
        else:
            sells, sell_deltas = yield from sale_preview_steps(
                strategy, snapshot, ownership, rules, native=funding is not None)
            buys = yield from purchase_intent_steps(
                strategy, snapshot, ownership, marks, rules, money)
        return finish_order_plan(strategy, snapshot, marks, rules,
                                 (ownership, money, sells, buys), funding=funding,
                                 sell_deltas=sell_deltas)
