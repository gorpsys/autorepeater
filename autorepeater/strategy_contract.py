"""Shared structural contract and runtime validation for strategies."""
from collections.abc import Callable, Generator
from dataclasses import dataclass
from types import MethodType
from typing import Protocol, cast

from autorepeater.diagnostic_facts import Fact, preserve_step_stop
from autorepeater.strategy_plan import AllocationProfile, StrategyContext, StrategyPlan
from autorepeater.strategy_data import PositionEvent, StrategyData


class UnsupportedSourceError(ValueError):
    """The selected algorithm cannot prepare this source."""


@dataclass(frozen=True)
class PreparedStrategy:
    """One launch's factory and opaque prepared source, with a display label."""
    create: Callable[[object], 'Strategy']
    prepared_source: object
    source_display: str


class PreparationContext(Protocol):  # pylint: disable=too-few-public-methods
    """Prepare nested sources without depending on a registry or concrete strategies."""

    def prepare(self, algoritm: str, src: str) -> PreparedStrategy:
        """Prepare one child in the current launch's active path."""


@dataclass(frozen=True)
class AlgorithmDefinition:
    """Separate source preparation from strategy construction."""
    prepare_source: Callable[[str, PreparationContext], object]
    create: Callable[[object], 'Strategy']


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


@dataclass(frozen=True, slots=True)
class _StrategyStepPair:
    """Bind an original method to the companion steps owned by its class."""
    owner: type
    plain: Callable[..., object]
    steps: Callable[..., Generator[Fact, None, object]]


def _strategy_step_pair(strategy: Strategy, method_name: str,
                        pair_name: str) -> _StrategyStepPair | None:
    # Exact types keep custom metaclasses, string keys and markers on the public route.
    # pylint: disable=unidiomatic-typecheck
    cls = type(strategy)
    if type(cls) is not type:
        return None
    bases = cls.__mro__
    try:
        entries = tuple(tuple(vars(base).items()) for base in bases)
    except RuntimeError:
        return None
    if any(type(key) is not str for namespace in entries for key, _ in namespace):
        return None
    namespaces = tuple(dict(namespace) for namespace in entries)
    access = next((ns['__getattribute__'] for ns in namespaces if '__getattribute__' in ns), None)
    if access is not object.__getattribute__:
        return None
    plain = next((ns[method_name] for ns in namespaces if method_name in ns), None)
    for base, namespace in zip(bases, namespaces):
        if pair_name in namespace:
            pair = namespace[pair_name]
            if type(pair) is _StrategyStepPair and pair.owner is base and pair.plain is plain:
                return pair
            break
    return None


def iter_strategy_snapshot(strategy: Strategy, data: StrategyData) -> Generator[Fact, None, object]:
    """Collect built-in facts while honoring the public method of any custom strategy."""
    with preserve_step_stop():
        pair = _strategy_step_pair(strategy, 'load_snapshot', '_snapshot_step_pair')
        method = strategy.load_snapshot
        # pylint: disable-next=unidiomatic-typecheck
        if (pair is not None and type(method) is MethodType
                and method.__self__ is strategy and method.__func__ is pair.plain):
            return (yield from pair.steps(strategy, data))
        return method(data)


def iter_strategy_plan(strategy: Strategy, snapshot: object, context: StrategyContext
                       ) -> Generator[Fact, None, StrategyPlan]:
    """Collect built-in planning facts while honoring custom public methods."""
    with preserve_step_stop():
        pair = _strategy_step_pair(strategy, 'build_plan', '_plan_step_pair')
        method = strategy.build_plan
        # pylint: disable-next=unidiomatic-typecheck
        if (pair is not None and type(method) is MethodType
                and method.__self__ is strategy and method.__func__ is pair.plain):
            return cast(StrategyPlan, (yield from pair.steps(strategy, snapshot, context)))
        return method(snapshot, context)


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
