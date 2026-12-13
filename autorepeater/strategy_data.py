"""SDK-independent models and read-side contract used by strategies."""
from __future__ import annotations
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from autorepeater.cash_facts import MoneyAmount


class InstrumentType(StrEnum):
    """Stable instrument categories understood by strategy code."""

    SHARE = 'share'
    ETF = 'etf'
    BOND = 'bond'
    CURRENCY = 'currency'
    FUTURE = 'future'
    OTHER = 'other'


@dataclass(frozen=True, slots=True)
class PortfolioEntry:  # pylint: disable=too-many-instance-attributes
    """One portfolio position represented without an SDK object."""

    uid: str
    instrument_type: InstrumentType
    currency: str
    current_price: Decimal
    quantity: Decimal
    diagnostic_text: str
    blocked: bool | None = None
    blocked_lots: Decimal | None = None
    rub_price: Decimal | None = None
    native_price: Decimal | None = None
    settlement_currency: str | None = None
    native_cash: MoneyAmount | None = None

    @property
    def mark(self) -> Decimal:
        """An explicit RUB valuation takes precedence over the original broker price."""
        return self.current_price if self.rub_price is None else self.rub_price


@dataclass(frozen=True, slots=True)
class PortfolioSnapshot:
    """One ordered portfolio snapshot."""

    positions: tuple[PortfolioEntry, ...]


@dataclass(frozen=True, slots=True)
class InstrumentMatch:
    """Short instrument metadata returned by a search operation."""

    uid: str
    ticker: str
    name: str
    instrument_type: InstrumentType
    class_code: str
    reported_kind: InstrumentType | None = None
    kind_conflict: bool = False


@dataclass(frozen=True, slots=True)
class InstrumentInfo:  # pylint: disable=too-many-instance-attributes
    """Full instrument metadata, including API permission, loaded for one UID."""

    uid: str
    ticker: str
    name: str
    instrument_type: InstrumentType
    class_code: str
    lot: int
    currency: str
    api_trade_available: bool | None
    buy_available: bool | None = None
    sell_available: bool | None = None


@dataclass(frozen=True, slots=True)
class PriceQuote:
    """Per-unit price and its original quotation time."""

    uid: str
    price: Decimal
    time: datetime | None
    native_price: Decimal | None = None
    currency: str | None = None


@dataclass(frozen=True, slots=True)
class SecurityBlocking:
    """Blocking data needed from one security position event item."""

    blocked: int


@dataclass(frozen=True, slots=True)
class MoneyBlocking:
    """Blocking data needed from one money position event item."""

    blocked_value: Decimal


@dataclass(frozen=True, slots=True)
class PositionEvent:
    """One position or service event with ordered blocking details."""

    has_position: bool
    account_id: str
    securities: tuple[SecurityBlocking, ...]
    money: tuple[MoneyBlocking, ...]
    diagnostic_text: str


class DataAccessError(Exception):
    """Transport-level failure while reading strategy data."""


class StrategyData(Protocol):
    """Minimal read-only data port available to every strategy."""

    def begin_snapshot(self) -> None:
        """Discard metadata caches before a new calculation; no market I/O required."""

    def get_portfolio(self, account_id: str) -> PortfolioSnapshot:
        """Return an ordered snapshot for one account."""

    def find_instruments(self, query: str) -> list[InstrumentMatch]:
        """Return ordered short metadata matching a query."""

    def get_instrument(self, uid: str, *, fresh: bool = False) -> InstrumentInfo:
        """Return full metadata for one instrument UID."""

    def get_last_prices(self, uids: Sequence[str]) -> list[PriceQuote]:
        """Return ordered last-price records for requested UIDs."""

    def position_events(self, account_ids: Sequence[str]) -> Iterable[PositionEvent]:
        """Return a lazy stream of position and service events."""
