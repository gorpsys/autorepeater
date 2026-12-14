"""Shared units/nano conversion for the established SDK adapter paths."""
from decimal import Decimal, InvalidOperation

from t_tech.invest.schemas import InstrumentType as SdkInstrumentType

from autorepeater.strategy_data import InstrumentType


NANO_FACTOR = Decimal('1000000000')


# Documented SDK types outside the supported order-planning categories.
KNOWN_OTHER_INSTRUMENT_TYPES = frozenset((
    'sp', 'option', 'clearing_certificate', 'index', 'commodity', 'dfa',
))


def instrument_type(value: str) -> InstrumentType:
    """Map SDK strings to stable categories without inventing unsupported types."""
    return {
        'share': InstrumentType.SHARE,
        'etf': InstrumentType.ETF,
        'bond': InstrumentType.BOND,
        'currency': InstrumentType.CURRENCY,
        'future': InstrumentType.FUTURE,
        'futures': InstrumentType.FUTURE,
    }.get(value, InstrumentType.OTHER)


def instrument_kind_fields(value: str, sdk_kind: object
                           ) -> tuple[InstrumentType, InstrumentType | None, bool]:
    """Normalize the legacy string and the reported enum, retaining known conflicts."""
    raw = instrument_type(value)
    known_other = value in KNOWN_OTHER_INSTRUMENT_TYPES
    if (not isinstance(sdk_kind, SdkInstrumentType)
            or sdk_kind == SdkInstrumentType.INSTRUMENT_TYPE_UNSPECIFIED):
        return raw, InstrumentType.OTHER if known_other else None, False
    reported = instrument_type(sdk_kind.name.removeprefix('INSTRUMENT_TYPE_').lower())
    return raw, reported, (known_other or raw is not InstrumentType.OTHER) and reported is not raw


def exact_quantity(value: object, field: str) -> Decimal:
    """Decode signed SDK integer units/nanos independent of caller precision."""
    units = getattr(value, 'units', None)
    nano = getattr(value, 'nano', None)
    # SDK may normalize negative values to negative units with a positive nano remainder.
    if (type(units) is not int or type(nano) is not int  # pylint: disable=unidiomatic-typecheck
            or abs(nano) >= 10**9):
        raise ValueError(f'{field} has invalid quantity units/nano')
    return Decimal(f'{units * 10**9 + nano}e-9')


def decimal_value(value: object, context: str) -> Decimal:
    """Convert an SDK units/nano value and identify malformed source fields."""
    if value is None:
        raise ValueError(f'{context} is missing')

    units = getattr(value, 'units', None)
    nano = getattr(value, 'nano', None)
    converted = []
    for field_name, part in (('units', units), ('nano', nano)):
        if part is None or isinstance(part, bool):
            raise ValueError(f'{context}.{field_name} is invalid')
        try:
            decimal_part = Decimal(part)
        except (TypeError, ValueError, InvalidOperation) as error:
            raise ValueError(f'{context}.{field_name} is invalid') from error
        if not decimal_part.is_finite():
            raise ValueError(f'{context}.{field_name} is not finite')
        converted.append(decimal_part)

    result = converted[0] + converted[1] / NANO_FACTOR
    if not result.is_finite():
        raise ValueError(f'{context} is not finite')
    return result
