"""Shared, effect-free preparation of a working or replay planning pass."""
from dataclasses import dataclass, replace
from decimal import Decimal

from autorepeater.cash_facts import currency_code
from autorepeater.execution_data import ExecutionSnapshot, TradeRules
from autorepeater.strategy_allocation import build_marks, recovered_capital
from autorepeater.strategy_data import DataAccessError, InstrumentType, PortfolioEntry
from autorepeater.strategy_plan import (
    ZERO, AllocationProfile, QuantityFacts, StrategyContext, StrategyPlan, exact_sum, nodes,
    validate_plan, validate_positions, validate_profile,
)
from autorepeater.valuation import SecurityData


@dataclass(frozen=True)
class QuantityPreparation:
    """Current snapshot and admissible rules for one explicit planning iteration."""

    destination: ExecutionSnapshot
    snapshot: object
    profile: AllocationProfile
    facts: QuantityFacts
    rules: dict[str, TradeRules]


def _destination_positions(destination: ExecutionSnapshot) -> tuple[PortfolioEntry, ...]:
    """Aggregate compatible duplicates without changing the adapter's nano budget."""
    positions = {}
    for entry in destination.portfolio.positions:
        if entry.instrument_type == InstrumentType.CURRENCY:
            continue
        if entry.uid in positions:
            previous = positions[entry.uid]
            if (entry.instrument_type != previous.instrument_type
                    or (entry.instrument_type != InstrumentType.FUTURE
                        and (entry.current_price, entry.currency)
                        != (previous.current_price, previous.currency))):
                raise ValueError(f'incompatible destination duplicate UID {entry.uid}')
            entry = replace(entry, quantity=exact_sum((previous.quantity, entry.quantity)))
        positions[entry.uid] = entry
    return tuple(positions.values())


def prepare_strategy_context(profile: AllocationProfile, destination: ExecutionSnapshot, *,
                             quantity_facts: QuantityFacts | None = None
                             ) -> tuple[StrategyContext, dict[str, Decimal]]:
    """Build the root context and separate holdings without a strategy exposure."""
    validate_profile(profile)
    if profile.explicit_quantities:
        if not isinstance(quantity_facts, QuantityFacts) or not destination.ownership_confirmed:
            raise ValueError('explicit quantities require confirmed ownership and quantity facts')
        entries = {entry.uid: entry for entry in destination.portfolio.positions
                   if entry.uid in destination.quantities}
        if entries.keys() != destination.quantities.keys():
            raise ValueError('explicit quantities require every owned UID in the portfolio')
        owned = tuple(replace(entry, quantity=destination.quantities[uid])
                      for uid, entry in entries.items())
        validate_positions(owned, valued=False)
        return StrategyContext((), ZERO, ZERO, False, owned, {}, quantity_facts), {}
    if quantity_facts is not None:
        raise ValueError('quantity facts require the explicit allocation profile')
    positions = _destination_positions(destination)
    marks = build_marks(positions, (profile,))
    recognized = tuple(entry for entry in positions
                       if profile.exposures.get(entry.uid, ZERO) > 0)
    unassigned = {entry.uid: entry.quantity for entry in positions
                  if profile.exposures.get(entry.uid, ZERO) == 0}
    context = StrategyContext(
        (), destination.budget, recovered_capital(recognized, profile, marks),
        False, recognized, marks)
    return context, unassigned


def signed_rub_balance(snapshot: ExecutionSnapshot, securities: SecurityData, *,
                       position_uid: str | None = None) -> Decimal | None:
    """Read RUB from independently identified portfolio rows, without using spendable cash."""
    if not snapshot.ownership_confirmed:
        return None
    rows = [(entry.uid, entry.quantity) for entry in snapshot.portfolio.positions
            if entry.instrument_type == InstrumentType.CURRENCY and entry.uid != position_uid]
    rows.extend((uid, None) for uid in snapshot.unconfirmed_cash_uids if uid != position_uid
                or uid is None)
    rub = {}
    known = {}
    for uid, quantity in rows:
        if not uid:
            return None
        if uid not in known:
            try:
                known[uid] = currency_code(securities.get_cash_currency(uid))
            except (DataAccessError, ValueError):
                return None
        if known[uid] == 'rub':
            if uid in rub or not isinstance(quantity, Decimal) or not quantity.is_finite():
                return None
            rub[uid] = quantity
    return exact_sum(rub.values()) if rub else None


def _plan_ownership(plan: StrategyPlan) -> dict[tuple[int, ...], dict[str, Decimal]]:
    """Read fixed occurrence holdings directly from the validated tree."""
    result = {}
    for node in nodes(plan):
        if not node.children:
            result[node.path] = {entry.uid: entry.quantity for entry in node.positions}
        if node.unassigned:
            area = result.setdefault(node.path, {})
            for uid, quantity in node.unassigned.items():
                if uid in area:
                    raise ValueError(f'ownership overlaps unassigned UID {uid}')
                area[uid] = quantity
    return result


def finalize_strategy_plan(plan: StrategyPlan, context: StrategyContext,
                           unassigned: dict[str, Decimal], destination: ExecutionSnapshot, *,
                           profile: AllocationProfile
                           ) -> tuple[StrategyPlan, dict[tuple[int, ...], dict[str, Decimal]],
                                      list[str]]:
    """Validate the original strategy result before preparing physical planning inputs."""
    if (profile.explicit_quantities and isinstance(plan, StrategyPlan)
            and isinstance(plan.explicit_quantities, bool)):
        plan = replace(plan, explicit_quantities=True)
    validate_plan(plan, context)
    plan = replace(plan, unassigned={**plan.unassigned, **unassigned})
    ownership = _plan_ownership(plan)
    targets = {uid for node in nodes(plan) for uid in node.target.quantities}
    if plan.explicit_quantities:
        return plan, ownership, sorted(targets)
    futures = {entry.uid for entry in destination.portfolio.positions
               if entry.instrument_type == InstrumentType.FUTURE}
    if futures & targets:
        raise ValueError('ordinary targets cannot trade futures')
    uids = sorted((set(destination.quantities) - futures) | targets)
    return plan, ownership, uids
