"""Local index composition and validation, without SDK access."""
from collections.abc import Callable
import os
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

from autorepeater.config_catalog import (
    Candidate, discover_candidates, ignore_config_warning, select_candidate,
)
from autorepeater.config_json import read_config_document
from autorepeater.strategy_contract import UnsupportedSourceError
from autorepeater.cash_facts import currency_code
from autorepeater.strategy_plan import exact_product


@dataclass
class IndexInstrument:
    """Reference data; weights are percentages, coefficients are fractions."""
    ticker: str
    effective_quantity: Decimal
    free_float: Decimal
    weight_limit: Decimal
    reference_price: Decimal
    reference_weight: Decimal
    reference_index_capitalization: Decimal


@dataclass
class AllocationDriftRange:
    """One half-open full-budget interval, including an unbounded final endpoint."""
    budget_from: Decimal
    budget_to: Decimal | None
    upper_inclusive: bool
    limit: Decimal


@dataclass
class IndexReferenceUnits:
    """Historical reference units are independent of live instrument settlement units."""
    capitalization_currency: str = 'rub'
    price_currencies: dict[str, str] = field(default_factory=dict)
    fx_rates: dict[str, Decimal] = field(default_factory=dict)


@dataclass
class IndexConfig:  # pylint: disable=too-many-instance-attributes
    """Composition, error limit for ideal lots < 1, and minimum target value."""
    name: str
    max_lot_weight_error: Decimal
    instruments: list[IndexInstrument]
    reserve: Decimal
    allocation_drift_limits: tuple[AllocationDriftRange, ...]
    min_position_value: Decimal = Decimal(0)
    reference_units: IndexReferenceUnits = field(default_factory=IndexReferenceUnits)
    preferred_currency: str = 'rub'


_INSTRUMENT_RANGES = {
    'effective_quantity': lambda value: value >= 0,
    'free_float': lambda value: 0 < value <= 1,
    'weight_limit': lambda value: 0 < value <= 1,
    'reference_price': lambda value: value > 0,
    'reference_weight': lambda value: 0 <= value <= 100,
    'reference_index_capitalization': lambda value: value > 0,
}

_INDEX_FIELDS = frozenset({
    'name', 'reserve', 'max_lot_weight_error', 'instruments', 'allocation_drift_limits',
    'min_position_value', 'reference_capitalization_currency', 'preferred_currency',
})
_INSTRUMENT_FIELDS = frozenset({
    'ticker', 'effective_quantity', 'free_float', 'weight_limit', 'reference_price',
    'reference_weight', 'reference_index_capitalization',
    'reference_price_currency', 'reference_fx_rate',
})


def _check_keys(data: dict[str, object], allowed: frozenset[str], context: str) -> None:
    unknown = data.keys() - allowed
    if unknown:
        raise ValueError(f'{context}: unknown fields: {", ".join(sorted(unknown))}')


def _decimal_field(data: dict[str, object], field_name: str, context: str,
                   valid_range: Callable[[Decimal], bool]) -> Decimal:
    raw = data.get(field_name)
    label = f'{context}.{field_name}'
    if not isinstance(raw, str):
        raise ValueError(f'{label}: expected a decimal string')
    try:
        value = Decimal(raw)
    except InvalidOperation as error:
        raise ValueError(f'{label}: invalid decimal string') from error
    if not value.is_finite() or not valid_range(value):
        raise ValueError(f'{label}: non-finite or out-of-range value')
    return value


def _reference_currency(value: object) -> str:
    code = currency_code(value)
    if code not in {'rub', 'cny', 'usd', 'eur', 'hkd', 'gbp', 'chf', 'jpy', 'try',
                    'byn', 'kzt', 'amd', 'aed', 'inr', 'zar', 'uzs', 'kgs', 'tjs'}:
        raise ValueError('unknown reference currency')
    return code


def reference_price_in_capitalization_currency(instrument, capitalization_currency='rub',
                                               price_currency='rub', rate=None):
    """Accept the original reference contract: omitted currency/rate means RUB/RUB and 1."""
    currency = _reference_currency(price_currency)
    capitalization_currency = _reference_currency(capitalization_currency)
    default = Decimal(1) if currency == capitalization_currency == 'rub' else None
    if rate is None:
        rate = getattr(instrument, 'reference_fx_rate', default)
    if (not isinstance(rate, Decimal) or not rate.is_finite() or rate <= 0
            or currency == capitalization_currency and rate != 1):
        raise ValueError('invalid historical reference_fx_rate')
    return (instrument.reference_price if rate == 1
            else exact_product(instrument.reference_price, rate))


def _load_instrument(data: object, position: int,
                     units: IndexReferenceUnits) -> IndexInstrument:
    context = f'instruments[{position}]'
    if not isinstance(data, dict):
        raise ValueError(f'{context}: expected an object')
    _check_keys(data, _INSTRUMENT_FIELDS, context)
    ticker = data.get('ticker')
    if not isinstance(ticker, str) or not ticker.strip():
        raise ValueError(f'{context}.ticker: expected a nonempty string')
    values = {
        field: _decimal_field(data, field, f'{context} ({ticker})', valid_range)
        for field, valid_range in _INSTRUMENT_RANGES.items()
    }
    currency = _reference_currency(data.get('reference_price_currency', 'rub'))
    default = ({'reference_fx_rate': '1'}
               if currency == units.capitalization_currency == 'rub' else {})
    rate = _decimal_field({**default, **data}, 'reference_fx_rate', context,
                          lambda value: value > 0)
    if currency == units.capitalization_currency and rate != 1:
        raise ValueError(f'{context}.reference_fx_rate: same currencies require 1')
    if currency != 'rub':
        units.price_currencies[ticker] = currency
    if currency != 'rub' or units.capitalization_currency != 'rub':
        units.fx_rates[ticker] = rate
    return IndexInstrument(ticker=ticker, **values)


def _load_drift_ranges(data: dict[str, object]) -> tuple[AllocationDriftRange, ...]:
    records = data.get('allocation_drift_limits')
    if not isinstance(records, list) or not records:
        raise ValueError('allocation_drift_limits: expected a nonempty array')
    ranges = []
    previous_to = Decimal(0)
    for position, record in enumerate(records):
        context = f'allocation_drift_limits[{position}]'
        if not isinstance(record, dict):
            raise ValueError(f'{context}: expected an object')
        fields = {'budget_from', 'budget_to', 'upper_inclusive', 'limit'}
        if record.keys() != fields:
            changed = ', '.join(sorted(record.keys() ^ fields))
            raise ValueError(f'{context}: missing or unknown fields: {changed}')
        lower = _decimal_field(record, 'budget_from', context, lambda value: value >= 0)
        if lower != previous_to:
            raise ValueError(
                f'{context}.budget_from: intervals must start at zero and meet exactly')
        if position == len(records) - 1:
            if record['budget_to'] is not None:
                raise ValueError(f'{context}.budget_to: final endpoint must be null')
            upper = None
        else:
            upper = _decimal_field(record, 'budget_to', context, lambda value: value >= 0)
            if upper <= lower:
                raise ValueError(f'{context}.budget_to: endpoint must exceed budget_from')
        if record['upper_inclusive'] is not False:
            raise ValueError(f'{context}.upper_inclusive: expected false')
        limit = _decimal_field(record, 'limit', context, lambda value: 0 <= value < 1)
        ranges.append(AllocationDriftRange(lower, upper, False, limit))
        previous_to = upper
    return tuple(ranges)


def validate_index_config(data: object) -> IndexConfig:
    """Validate an already parsed document without filesystem access."""
    if not isinstance(data, dict):
        raise ValueError('index config: expected an object')
    _check_keys(data, _INDEX_FIELDS, 'index config')
    try:
        preferred_currency = _reference_currency(data.get('preferred_currency', 'rub'))
    except ValueError as error:
        raise ValueError('index config.preferred_currency: invalid or unknown currency') from error
    name = data.get('name')
    if not isinstance(name, str) or not name or any(char.isspace() for char in name):
        raise ValueError('name: expected a nonempty name without whitespace')
    max_error = _decimal_field(
        data, 'max_lot_weight_error', 'index config', lambda value: 0 <= value < 1)
    minimum = _decimal_field(
        {'min_position_value': data.get('min_position_value', '0')},
        'min_position_value', 'index config', lambda value: value >= 0)
    reserve = _decimal_field(
        data, 'reserve', 'index config', lambda value: 0 <= value < 1)
    records = data.get('instruments')
    if not isinstance(records, list) or not records:
        raise ValueError('instruments: expected a nonempty array')
    instruments = []
    tickers = set()
    units = IndexReferenceUnits(
        _reference_currency(data.get('reference_capitalization_currency', 'rub')))
    for position, record in enumerate(records):
        instrument = _load_instrument(record, position, units)
        if instrument.ticker in tickers:
            raise ValueError(f'duplicate ticker: {instrument.ticker}')
        tickers.add(instrument.ticker)
        instruments.append(instrument)
    return IndexConfig(
        data['name'], max_error, instruments, reserve, _load_drift_ranges(data), minimum,
        units, preferred_currency)


def read_index_document(path: str | Path) -> object:
    """Parse one JSON document without applying schema validation."""
    return read_config_document(path)


def load_index_config(path: str | Path) -> IndexConfig:
    """Read and strictly validate one named index document."""
    return validate_index_config(read_index_document(path))


def _index_paths() -> list[Path]:
    single_path = os.environ.get('IMOEX_CONFIG_PATH')
    directory = os.environ.get('INDEX_CONFIG_DIR')
    if single_path is not None and directory is not None:
        raise ValueError('use either INDEX_CONFIG_DIR or IMOEX_CONFIG_PATH, not both')
    if any(value is not None and not value.strip() for value in (single_path, directory)):
        raise ValueError('index config path must not be empty')
    if single_path is not None:
        paths = [Path(single_path)]
    else:
        root = Path(directory) if directory is not None else Path(__file__).parent / 'configs'
        if not root.is_dir():
            raise ValueError(f'index config directory does not exist: {root}')
        paths = sorted(path for path in root.glob('*.json') if not path.name.startswith('.'))
        if not paths:
            raise ValueError(f'no index configs found: {root}')
    return paths


def _discover_candidates() -> list[Candidate[IndexConfig]]:
    return discover_candidates(_index_paths(), read_index_document, validate_index_config)


def select_index_config(name: str | None = None, *,
                        warn: Callable[[str], None] | None = None) -> IndexConfig:
    """Select one exact JSON name; isolate foreign errors and read each file once."""
    candidates = _discover_candidates()
    if name is None:
        if len(candidates) != 1:
            raise UnsupportedSourceError('--src must name a configured index strategy')
        if candidates[0].error is not None:
            raise UnsupportedSourceError(
                '--src must name a configured index strategy') from candidates[0].cause
        return candidates[0].config
    return select_candidate(candidates, name, warn if warn is not None else ignore_config_warning)


def load_index_configs() -> dict[str, IndexConfig]:
    """Strictly validate the complete set, reusing the parser and pure validator."""
    configs = {}
    paths = _index_paths()
    for path in paths:
        config = load_index_config(path)
        if config.name in configs:
            raise ValueError(f'duplicate strategy name: {config.name}')
        configs[config.name] = config
    return configs
