"""Pass-local monotonic deadline shared by synchronous reads and retries."""
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from math import isfinite
from time import monotonic


_READ_DEADLINE: ContextVar[float | None] = ContextVar('read_deadline', default=None)


@contextmanager
def read_deadline(timeout: float) -> Iterator[None]:
    """Bound the whole read sequence by the earlier of this deadline and its parent's."""
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not isfinite(timeout) or timeout <= 0):
        raise ValueError('read timeout must be positive and finite')
    deadline = monotonic() + timeout
    parent = _READ_DEADLINE.get()
    token = _READ_DEADLINE.set(deadline if parent is None else min(deadline, parent))
    try:
        yield
    finally:
        _READ_DEADLINE.reset(token)


def remaining_read_timeout() -> float | None:
    """Return the scoped remainder, or None outside a scope; reject exhausted reads."""
    deadline = _READ_DEADLINE.get()
    if deadline is None:
        return None
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError('SDK read deadline expired')
    return remaining
