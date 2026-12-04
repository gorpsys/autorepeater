"""Shared structural contract and runtime validation for strategies."""
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from typing import Any, Protocol, cast

from autorepeater.diagnostic_facts import Fact, preserve_step_stop
from autorepeater.strategy_plan import AllocationProfile, StrategyContext, StrategyPlan
from autorepeater.strategy_data import PositionEvent, StrategyData


class UnsupportedSourceError(ValueError):
    """The selected algorithm cannot prepare this source."""


# Each callback uses the strategy and snapshot types of the paired factory.
SnapshotSteps = Callable[[Any, StrategyData], Generator[Fact, None, object]]
PlanSteps = Callable[[Any, Any, StrategyContext], Generator[Fact, None, StrategyPlan]]


@dataclass(frozen=True)
class StrategyDiagnostics:
    """Optional fact-producing operations paired with a strategy factory."""

    snapshot_steps: SnapshotSteps | None = None
    plan_steps: PlanSteps | None = None


@dataclass(frozen=True)
class PreparedStrategy:
    """One launch's factory and opaque prepared source, with a display label."""
    create: Callable[[object], 'Strategy']
    prepared_source: object
    source_display: str
    diagnostics: StrategyDiagnostics | None = field(default=None, kw_only=True)


class PreparationContext(Protocol):  # pylint: disable=too-few-public-methods
    """Prepare nested sources without depending on a registry or concrete strategies."""

    def prepare(self, algoritm: str, src: str) -> PreparedStrategy:
        """Prepare one child in the current launch's active path."""


@dataclass(frozen=True)
class AlgorithmDefinition:
    """Separate source preparation from strategy construction."""
    prepare_source: Callable[[str, PreparationContext], object]
    create: Callable[[object], 'Strategy']
    diagnostics: StrategyDiagnostics | None = field(default=None, kw_only=True)


class Strategy(Protocol):
    """Behavior required by the rebalancing engine."""

    def load_snapshot(self, data: StrategyData) -> object:
        """Load one source snapshot."""

    def allocation_profile(self, snapshot: object) -> AllocationProfile:
        """Expose ideal composition and prices from the already loaded snapshot."""

    def build_plan(self, snapshot: object, context: StrategyContext) -> StrategyPlan:
        """Build all targets and explicit financial permissions without I/O."""

    def event_accounts(self, dst_account_id: str) -> tuple[str, ...]:
        """Declare nonempty, ordered, unique account IDs without reading data."""

    def should_rebalance(self, event: PositionEvent, dst_account_id: str) -> bool:
        """Decide strictly bool from one event without data reads or logging."""


def iter_strategy_snapshot(strategy: Strategy, data: StrategyData, *,
                           diagnostics: StrategyDiagnostics | None = None
                           ) -> Generator[Fact, None, object]:
    """Use the configured steps or call the public snapshot method once."""
    with preserve_step_stop():
        if diagnostics is not None and diagnostics.snapshot_steps is not None:
            return (yield from diagnostics.snapshot_steps(strategy, data))
        return strategy.load_snapshot(data)


def iter_strategy_plan(strategy: Strategy, snapshot: object, context: StrategyContext, *,
                       diagnostics: StrategyDiagnostics | None = None
                       ) -> Generator[Fact, None, StrategyPlan]:
    """Use the configured steps or call the public planning method once."""
    with preserve_step_stop():
        if diagnostics is not None and diagnostics.plan_steps is not None:
            return (yield from diagnostics.plan_steps(strategy, snapshot, context))
        return strategy.build_plan(snapshot, context)


def validate_strategy(strategy: object) -> Strategy:
    """Validate the runtime surface without invoking methods or reading settings."""
    for method_name in ('load_snapshot', 'allocation_profile', 'build_plan',
                        'event_accounts', 'should_rebalance'):
        if not callable(getattr(strategy, method_name, None)):
            raise TypeError(f'strategy {method_name} must be callable')

    return cast(Strategy, strategy)


def validate_event_accounts(accounts: object) -> tuple[str, ...]:
    """Validate one declaration before opening a stream or merging child accounts."""
    if not isinstance(accounts, tuple) or not accounts:
        raise ValueError('strategy event_accounts must return a nonempty tuple')
    for account in accounts:
        if (not isinstance(account, str) or not account
                or any(char.isspace() for char in account)):
            raise ValueError('strategy event_accounts must contain account strings')
    if len(set(accounts)) != len(accounts):
        raise ValueError('strategy event_accounts must not contain duplicates')
    return accounts


def create_strategy(prepared: PreparedStrategy) -> Strategy:
    """Use the saved factory and data, then validate without registry or file access."""
    if not isinstance(prepared, PreparedStrategy):
        raise TypeError('create_strategy requires PreparedStrategy')
    return validate_strategy(prepared.create(prepared.prepared_source))
