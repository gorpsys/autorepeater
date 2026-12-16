"""Preserve portfolio field presence before the SDK fills absent quotations with zero."""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import grpc


@dataclass(frozen=True, slots=True)
class PositionFieldPresence:
    """The two message fields whose wire presence is significant for NEO."""

    quantity: bool
    blocked_lots: bool


@dataclass(slots=True)
class _PortfolioPresence:
    positions: tuple[PositionFieldPresence, ...] | None = None


_PORTFOLIO_PRESENCE: ContextVar[_PortfolioPresence | None] = ContextVar(
    'portfolio_presence', default=None)


@contextmanager
def capture_portfolio_presence():
    """Collect the wire facts only for an explicit-quantity portfolio read."""
    capture = _PortfolioPresence()
    token = _PORTFOLIO_PRESENCE.set(capture)
    try:
        yield capture
    finally:
        _PORTFOLIO_PRESENCE.reset(token)


def record_portfolio_presence(method, call) -> None:
    """Observe the already received protobuf without changing the SDK call result."""
    capture = _PORTFOLIO_PRESENCE.get()
    if capture is None or not method.endswith(('/GetPortfolio', '/GetSandboxPortfolio')):
        return
    try:
        response = call.result()
    except (grpc.RpcError, grpc.FutureCancelledError):
        return
    capture.positions = tuple(PositionFieldPresence(
        position.HasField('quantity'), position.HasField('blocked_lots'))
        for position in response.positions)
