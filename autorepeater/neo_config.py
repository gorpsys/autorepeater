"""Strict local configuration for the NEO strategy."""
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from zoneinfo import ZoneInfo

from autorepeater.config_json import read_config_document
from autorepeater.strategy_contract import UnsupportedSourceError


_FIELDS = frozenset(('ticker', 'target_lots', 'open', 'close'))
_TIME = re.compile(r'([01][0-9]|2[0-3]):([0-5][0-9])')
_SRC = re.compile(r'[A-Za-z0-9][A-Za-z0-9_-]*')
MINUTES_PER_DAY = 24 * 60
BUY_LEAD_MINUTES = 4 * 60
SELL_LEAD_MINUTES = 10


@dataclass(frozen=True)
class NeoConfig:
    """An exact ticker, quantity in API lots, and minute offsets in Moscow."""

    ticker: str
    target_lots: int
    open_minute: int
    close_minute: int
    market_timezone: ZoneInfo = field(default_factory=lambda: ZoneInfo('Europe/Moscow'),
                                      init=False, repr=False, compare=False)


def _minutes(data: dict[str, object], key: str) -> int:
    value = data.get(key)
    match = _TIME.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError(f'neo config.{key}: expected HH:MM')
    return int(match[1]) * 60 + int(match[2])


def validate_neo_config(data: object) -> NeoConfig:
    """Validate the complete set of fields before contacting the broker."""
    if not isinstance(data, dict):
        raise ValueError('neo config: expected an object')
    unknown = data.keys() - _FIELDS
    if unknown:
        raise ValueError(f'neo config: unknown fields {", ".join(sorted(map(repr, unknown)))}')
    ticker = data.get('ticker')
    if not isinstance(ticker, str) or not ticker.strip():
        raise ValueError('neo config.ticker: expected a nonempty string')
    lots = data.get('target_lots')
    if isinstance(lots, bool) or not isinstance(lots, int) or not 1 <= lots <= 2**63 - 1:
        raise ValueError('neo config.target_lots: expected an integer from 1 to 2^63−1')
    opens = _minutes(data, 'open')
    closes = _minutes(data, 'close') or MINUTES_PER_DAY
    if opens > closes - BUY_LEAD_MINUTES:
        raise ValueError('neo config: open must be at least four hours before close')
    return NeoConfig(ticker, lots, opens, closes)


def load_neo_config(path: str | Path) -> NeoConfig:
    """Read one exact document through the shared strict JSON reader."""
    return validate_neo_config(read_config_document(path))


def select_neo_config(src: str) -> NeoConfig:
    """Select the exact filename stem in the bundled or configured directory."""
    if not isinstance(src, str) or not _SRC.fullmatch(src):
        raise UnsupportedSourceError('NEO src must name a configured strategy')
    directory = os.environ.get('NEO_CONFIG_DIR')
    if directory is not None and not directory.strip():
        raise ValueError('NEO_CONFIG_DIR must not be empty')
    root = Path(directory) if directory is not None else Path(__file__).parent / 'configs/neo'
    try:
        return load_neo_config(root / f'{src}.json')
    except OSError as error:
        raise UnsupportedSourceError(f'cannot read NEO config {src!r}') from error
