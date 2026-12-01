"""Fresh data-port snapshots and pure index target calculation."""
from collections.abc import Generator
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, ROUND_FLOOR
from typing import cast

from autorepeater.diagnostic_facts import (
    Fact, IndexAmbiguity, IndexCandidate, consume_steps, preserve_step_stop,
)
from autorepeater.index_config import (
    IndexConfig, IndexReferenceUnits, reference_price_in_capitalization_currency,
    select_index_config,
)
from autorepeater.portfolio import TargetPortfolio
from autorepeater.instrument_selection import prefer_instrument_currency
from autorepeater.rebalance_policy import leaf_decision
from autorepeater.strategy_budget import available_budget
from autorepeater.strategy_contract import PreparationContext, _StrategyStepPair
from autorepeater.strategy_data import (
    InstrumentInfo, InstrumentMatch, InstrumentType, PositionEvent, StrategyData,
)
from autorepeater.strategy_allocation import normalize_profile, position_value
from autorepeater.strategy_plan import (
    AllocationProfile, StrategyContext, StrategyPlan, validate_context, validate_plan,
)


INDEX_TYPES = (InstrumentType.SHARE, InstrumentType.ETF)


def prepare_index_source(src: str, context: PreparationContext) -> IndexConfig:
    """Prepare the exact JSON name using an isolated, one-pass selection."""
    return select_index_config(src, warn=getattr(context, 'warn', None))


@dataclass
class IndexQuote:
    """Per-unit price and lot size for a resolved index constituent."""
    uid: str
    price: Decimal
    lot: int
    currency: str = ''
    time: datetime | None = None
    native_price: Decimal | None = None


def _load_index_candidate(data: StrategyData, match: InstrumentMatch,
                          resolved: dict[str, InstrumentInfo]) -> InstrumentInfo:
    ticker, uid, class_code = match.ticker, match.uid, match.class_code
    if not isinstance(uid, str) or not uid or uid in resolved:
        raise ValueError(f'invalid or duplicate index UID: {ticker} ({class_code})')
    instrument = data.get_instrument(uid)
    if (instrument.uid != uid or instrument.ticker != ticker
            or instrument.instrument_type != match.instrument_type
            or instrument.class_code != class_code):
        raise ValueError(f'invalid index instrument metadata: {ticker} ({uid}, {class_code})')
    if not isinstance(instrument.api_trade_available, bool):
        raise ValueError(f'invalid index api_trade_available: {ticker} ({uid}, {class_code})')
    if instrument.api_trade_available and (
            isinstance(instrument.lot, bool) or not isinstance(instrument.lot, int)
            or instrument.lot <= 0):
        raise ValueError(f'invalid index lot: {ticker} ({class_code})')
    return instrument


def _resolve_index_instrument(data: StrategyData, ticker: str,
                              resolved: dict[str, InstrumentInfo],
                              preferred_currency: str = 'rub'
                              ) -> Generator[Fact, None, InstrumentInfo]:
    with preserve_step_stop():
        exact = [item for item in data.find_instruments(ticker) if item.ticker == ticker]
        matches = [item for item in exact if item.instrument_type in INDEX_TYPES]
        if not matches:
            matches = [item for item in exact if item.instrument_type == InstrumentType.BOND]
        candidates = [_load_index_candidate(data, match, resolved) for match in matches]
        available = []
        for instrument in candidates:
            if instrument.api_trade_available:
                available.append(instrument)
            else:
                yield IndexCandidate(instrument.ticker, instrument.uid, instrument.class_code,
                                     selected=False)
        if not available:
            details = ', '.join(f'{item.uid}/{item.class_code}' for item in candidates) or 'none'
            raise ValueError(f'no index instrument: {ticker} available via API; '
                             f'candidates: {details}')
        available = prefer_instrument_currency(available, preferred_currency)
        chosen = available[0]
        if len(available) > 1:
            yield IndexAmbiguity(ticker, (chosen.uid, chosen.class_code),
                                 tuple((item.uid, item.class_code) for item in available))
        yield IndexCandidate(chosen.ticker, chosen.uid, chosen.class_code, selected=True)
        return chosen


def _index_price(price: object, ticker: str) -> Decimal:
    if not isinstance(price, Decimal):
        raise ValueError(f'invalid index price: {ticker}')
    if not price.is_finite() or price <= 0:
        raise ValueError(f'invalid index price: {ticker}')
    return price


class IndexStrategy:
    """Index data and targets with config fixed at construction, without SDK access."""

    def __init__(self, config: IndexConfig) -> None:
        self.config = config

    def load_snapshot(self, data: StrategyData) -> dict[str, IndexQuote]:
        """Resolve the entire base anew; unavailable data aborts the calculation."""
        return consume_steps(_load_snapshot_steps(self, data))

    def build_target(self, snapshot: dict[str, IndexQuote], budget: Decimal) -> TargetPortfolio:
        """Reserve the configured fraction of gross value before the pure calculation."""
        if not isinstance(budget, Decimal) or not budget.is_finite():
            raise ValueError('index budget must be a positive finite Decimal')
        return build_index_target(
            self.config, snapshot, available_budget(budget, self.config.reserve))

    def event_accounts(self, dst_account_id: str) -> tuple[str, ...]:
        """Watch only destination positions; prices do not trigger synchronization."""
        return (dst_account_id,)

    def build_plan(self, snapshot: object, context: StrategyContext) -> StrategyPlan:
        """Choose the main-budget interval independently of invested-value control."""
        validate_context(context)
        self.allocation_profile(snapshot)
        snapshot = cast(dict[str, IndexQuote], snapshot)
        target = self.build_target(snapshot, context.budget)
        invested = position_value(context.positions, context.marks)
        control = self.build_target(snapshot, invested) if invested > 0 else TargetPortfolio({}, {})
        limit = next(row.limit for row in self.config.allocation_drift_limits
                     if row.budget_from <= context.budget
                     and (row.budget_to is None or context.budget < row.budget_to))
        plan = StrategyPlan(
            context.path, context.budget, target, context.budget * self.config.reserve,
            leaf_decision(context, control, limit), (), {}, context.positions)
        validate_plan(plan, context)
        return plan

    def allocation_profile(self, snapshot: object) -> AllocationProfile:
        """Reuse current capitalizations before all minimum-position and lot cuts."""
        if not isinstance(snapshot, dict):
            raise ValueError('index profile snapshot: expected a dict')
        for ticker, quote in snapshot.items():
            if not isinstance(quote, IndexQuote):
                raise ValueError(f'index profile snapshot: invalid quote for {ticker}')
        capitalizations = _capitalizations(self.config, snapshot)
        return normalize_profile(
            {snapshot[ticker].uid: value for ticker, value in capitalizations.items()},
            {snapshot[ticker].uid: snapshot[ticker].price for ticker in capitalizations},
            self.config.reserve)

    def should_rebalance(self, event: PositionEvent, dst_account_id: str) -> bool:
        """Recalculate populated destinations only when every blocking is zero."""
        return (
            event.has_position and event.account_id == dst_account_id
            and bool(event.securities or event.money)
            and all(item.blocked == 0 for item in event.securities)
            and all(item.blocked_value == 0 for item in event.money))


def _load_snapshot_steps(strategy: IndexStrategy, data: StrategyData
                         ) -> Generator[Fact, None, dict[str, IndexQuote]]:
    with preserve_step_stop():
        instruments = {}
        for item in strategy.config.instruments:
            instrument = yield from _resolve_index_instrument(
                data, item.ticker, instruments, strategy.config.preferred_currency)
            instruments[instrument.uid] = instrument
        response = data.get_last_prices(list(instruments))
        prices = {}
        for quote in response:
            uid = quote.uid
            if uid not in instruments or uid in prices:
                raise ValueError(f'unexpected or duplicate index quote UID: {uid}')
            prices[uid] = quote
        snapshot = {}
        for uid, instrument in instruments.items():
            ticker = instrument.ticker
            if uid not in prices:
                raise ValueError(f'missing index price: {ticker} ({uid})')
            quote = prices[uid]
            snapshot[ticker] = IndexQuote(
                uid, _index_price(quote.price, ticker), instrument.lot,
                currency=instrument.currency, time=quote.time, native_price=quote.native_price)
        return snapshot


IndexStrategy._snapshot_step_pair = _StrategyStepPair(  # pylint: disable=protected-access
    IndexStrategy, IndexStrategy.load_snapshot, _load_snapshot_steps)


@dataclass
class IndexAllocation:
    """One pass of allocation, retained for calibration including exclusions."""
    weight: Decimal
    ideal_lots: Decimal
    lots: int
    actual_weight: Decimal
    error: Decimal
    exclusion_reason: str


@dataclass
class IndexCalculation:
    """Target plus current capitalizations and chronological per-ticker passes."""
    target: TargetPortfolio
    capitalizations: dict[str, Decimal]
    passes: list[dict[str, IndexAllocation]]
    min_exclusions: list[str]


def _capitalizations(config: IndexConfig, snapshot: dict[str, IndexQuote]) -> dict[str, Decimal]:
    result = {}
    uids = set()
    units = getattr(config, 'reference_units', IndexReferenceUnits())
    for instrument in sorted(config.instruments, key=lambda item: item.ticker):
        ticker = instrument.ticker
        quote = snapshot.get(ticker)
        if quote is None:
            raise ValueError(f'missing index snapshot: {ticker}')
        if not isinstance(quote.price, Decimal) or not quote.price.is_finite() or quote.price <= 0:
            raise ValueError(f'invalid index price: {ticker}')
        if isinstance(quote.lot, bool) or not isinstance(quote.lot, int) or quote.lot <= 0:
            raise ValueError(f'invalid index lot: {ticker}')
        if not isinstance(quote.uid, str) or not quote.uid or quote.uid in uids:
            raise ValueError(f'invalid or duplicate index UID: {ticker}')
        uids.add(quote.uid)
        denominator = reference_price_in_capitalization_currency(
            instrument, units.capitalization_currency,
            units.price_currencies.get(ticker, 'rub'), units.fx_rates.get(ticker))
        result[ticker] = instrument.reference_index_capitalization * quote.price / denominator
    return result


def _relative_error(lots: int, lot_cost: Decimal, budget: Decimal, weight: Decimal) -> Decimal:
    return abs(lots * lot_cost / budget - weight) / weight


def _allocate_lots(capitalizations: dict[str, Decimal], snapshot: dict[str, IndexQuote],
                   budget: Decimal) -> dict[str, IndexAllocation]:
    total = sum((capitalizations[ticker] for ticker in sorted(capitalizations)), Decimal(0))
    weights = {ticker: value / total for ticker, value in capitalizations.items()}
    lot_costs = {ticker: snapshot[ticker].price * snapshot[ticker].lot for ticker in weights}
    ideal = {ticker: budget * weight / lot_costs[ticker] for ticker, weight in weights.items()}
    lots = {ticker: round(value) for ticker, value in ideal.items()}
    remaining = budget - sum((lots[ticker] * lot_costs[ticker] for ticker in weights), Decimal(0))
    penalties = {}
    for ticker, value in ideal.items():
        if lots[ticker] > value.to_integral_value(rounding=ROUND_FLOOR):
            penalties[ticker] = (
                _relative_error(lots[ticker] - 1, lot_costs[ticker], budget, weights[ticker])
                - _relative_error(lots[ticker], lot_costs[ticker], budget, weights[ticker]))
    # Cancel the least damaging upward roundings until the target fits the budget.
    for ticker in sorted(penalties, key=lambda item: (penalties[item], item)):
        if remaining >= 0:
            break
        lots[ticker] -= 1
        remaining += lot_costs[ticker]
    return {
        ticker: IndexAllocation(
            weight=weight, ideal_lots=ideal[ticker], lots=lots[ticker],
            actual_weight=lots[ticker] * lot_costs[ticker] / budget,
            error=_relative_error(lots[ticker], lot_costs[ticker], budget, weight),
            exclusion_reason='')
        for ticker, weight in weights.items()
    }


def _exclude_allocation_tail(allocations: dict[str, IndexAllocation],
                             candidates: dict[str, Decimal], max_error: Decimal) -> None:
    """Record the first failed allocation and permanently remove its entire suffix."""
    cut = False
    for ticker, allocation in allocations.items():
        if cut:
            allocation.exclusion_reason = 'prefix_tail'
        elif allocation.lots == 0:
            allocation.exclusion_reason = 'zero_lots'
        elif allocation.ideal_lots < 1 and allocation.error > max_error:
            allocation.exclusion_reason = 'weight_error'
        if allocation.exclusion_reason:
            cut = True
            del candidates[ticker]


def calculate_index_target(config: IndexConfig, snapshot: dict[str, IndexQuote],
                           budget: Decimal) -> IndexCalculation:
    """Allocate an affordable capitalization prefix and renormalize after suffix cuts.

    Config is validated by load_index_config; snapshot maps every ticker to an
    IndexQuote. Budget already includes the engine's reserve. Decimal errors
    are compared directly with the configured threshold without corrections.
    """
    if not isinstance(budget, Decimal) or not budget.is_finite() or budget <= 0:
        raise ValueError('index budget must be a positive finite Decimal')
    capitalizations = _capitalizations(config, snapshot)
    candidates = dict(sorted(capitalizations.items(), key=lambda item: (-item[1], item[0])))
    total = sum(capitalizations.values(), Decimal(0))
    min_exclusions = []
    # Apply the minimum once against the full index, before any renormalization.
    for position, ticker in enumerate(list(candidates)):
        if (len(config.instruments) > 1
                and budget * (capitalizations[ticker] / total) < config.min_position_value):
            min_exclusions = list(candidates)[position:]
            for excluded in min_exclusions:
                del candidates[excluded]
            break
    passes = []
    target = TargetPortfolio({}, {})
    while candidates:
        allocations = _allocate_lots(candidates, snapshot, budget)
        passes.append(allocations)
        _exclude_allocation_tail(allocations, candidates, config.max_lot_weight_error)
        # Each unsuccessful pass shortens the prefix; excluded rows never return.
        if len(candidates) == len(allocations):
            target = TargetPortfolio(
                {snapshot[ticker].uid: Decimal(allocation.lots) * snapshot[ticker].lot
                 for ticker, allocation in allocations.items()},
                {snapshot[ticker].uid: snapshot[ticker].price for ticker in allocations})
            break
    return IndexCalculation(target, capitalizations, passes, min_exclusions)


def build_index_target(config: IndexConfig, snapshot: dict[str, IndexQuote],
                       budget: Decimal) -> TargetPortfolio:
    """Return the engine's target using the same calculation as calibration."""
    return calculate_index_target(config, snapshot, budget).target
