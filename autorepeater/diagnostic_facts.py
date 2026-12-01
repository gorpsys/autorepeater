"""Immutable diagnostic facts and synchronous calculation steps."""
from collections.abc import Callable, Generator
from dataclasses import dataclass
from decimal import Decimal
from types import TracebackType
from typing import Literal, NoReturn, TypeVar, cast

from autorepeater.strategy_data import PortfolioEntry


@dataclass(frozen=True)
class AccountSourceHeader:
    """The source portfolio is about to be read."""


@dataclass(frozen=True)
class AccountSourcePosition:
    """One loaded source position, before valuation."""
    position: PortfolioEntry


@dataclass(frozen=True)
class AccountSourceTotal:
    """The sum of the source's security positions."""
    total: Decimal


@dataclass(frozen=True)
class IndexCandidate:
    """A candidate was excluded by availability or chosen for the index."""
    ticker: str
    uid: str
    class_code: str
    selected: bool


@dataclass(frozen=True)
class IndexAmbiguity:
    """The selected UID and board, plus its eligible group in search order."""
    ticker: str
    chosen: tuple[str, str]
    candidates: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class AmbiguousOwnership:
    """Ownership allocated across component paths for one UID."""
    uid: str
    shares: tuple[tuple[tuple[int, ...], Decimal, Decimal], ...]


@dataclass(frozen=True)
class SnapshotDeferred:
    """Snapshot readiness and available cash when execution is deferred."""
    stage: str
    limits_ready: bool
    active_orders: int
    available_cash: tuple[tuple[str, Decimal], ...]


@dataclass(frozen=True)
class SaleDeferred:
    """A sale or its residual quantity cannot proceed."""
    uid: str
    reason: Literal['unavailable', 'residual']


@dataclass(frozen=True)
class PurchaseDeferred:
    """The scoped purchase queue is empty."""


Fact = (AccountSourceHeader | AccountSourcePosition | AccountSourceTotal | IndexCandidate
        | IndexAmbiguity | AmbiguousOwnership | SnapshotDeferred | SaleDeferred | PurchaseDeferred)
Result = TypeVar('Result')


class _StepStop(Exception):
    """Carry an exceptional StopIteration across a generator boundary."""

    def __init__(self, error: StopIteration) -> None:
        super().__init__()
        self.error = error
        self.original_context = BaseException.__context__.__get__(error)


class _PreserveStepStop:
    """Transport StopIteration without modifying other exceptions."""

    def __enter__(self) -> None:
        """Enter without acquiring resources."""

    def __exit__(self, error_type: type[BaseException] | None, error: BaseException | None,
                 _traceback: TracebackType | None) -> None:
        if error_type is not None and issubclass(error_type, StopIteration):
            raise _StepStop(cast(StopIteration, error)) from error


def preserve_step_stop() -> _PreserveStepStop:
    """Keep explicit failures distinct from successful generator completion."""
    return _PreserveStepStop()


def _raise_step_stop(stopped: _StepStop) -> NoReturn:
    try:
        raise stopped.error
    finally:
        # Bypass any subclass property when restoring Python's actual exception context.
        # pylint: disable-next=unnecessary-dunder-call
        BaseException.__context__.__set__(stopped.error, stopped.original_context)


def native_generator_steps(steps: Generator[Fact, None, Result]
                           ) -> Generator[Fact, None, Result]:
    """Apply Python's native StopIteration conversion at a pre-existing generator boundary."""
    try:
        return (yield from steps)
    except _StepStop as wrapped:
        stopped = wrapped
    _raise_step_stop(stopped)


def consume_steps(steps: Generator[Fact, None, Result],
                  emit: Callable[[Fact], None] | None = None) -> Result:
    """Emit each fact before advancing and return the completed calculation."""
    stopped = None
    while stopped is None:
        try:
            fact = next(steps)
        except StopIteration as done:
            return cast(Result, done.value)
        except _StepStop as wrapped:
            stopped = wrapped
            continue
        if emit is not None:
            emit(fact)
    _raise_step_stop(stopped)
