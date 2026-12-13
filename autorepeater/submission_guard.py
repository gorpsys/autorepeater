"""Carry the final trade check to the submission boundary in this call."""
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar


_guard: ContextVar[Callable[[], None] | None] = ContextVar('submission_guard', default=None)


class SubmissionGuardError(Exception):
    """A pass guard stopped an order before it reached the transport."""


@contextmanager
def guard_submission(before_submit: Callable[[], None] | None) -> Iterator[None]:
    """Keep a check in scope only while submitting the guarded order."""
    token = _guard.set(before_submit)
    try:
        yield
    finally:
        _guard.reset(token)


def check_submission_guard() -> None:
    """Run the caller's check after preparation and before the broker request."""
    before_submit = _guard.get()
    if before_submit is not None:
        before_submit()
