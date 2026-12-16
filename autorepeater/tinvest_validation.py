"""Shared strict scalar validation at the SDK read boundaries."""
from t_tech.invest.schemas import InstrumentType as SdkInstrumentType

from autorepeater.strategy_data import InstrumentType
from autorepeater.tinvest_values import KNOWN_OTHER_INSTRUMENT_TYPES, instrument_type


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


def sdk_text(value, field):
    """Identifiers/currencies cannot be blank or contain whitespace."""
    if not isinstance(value, str) or not value or any(char.isspace() for char in value):
        raise ValueError(f'{field} must be a nonempty string without whitespace')
    return value


def sdk_bool(value, field):
    """SDK permission flags are booleans, never truthy placeholders."""
    if not isinstance(value, bool):
        raise ValueError(f'{field} must be bool')
    return value


def sdk_count(value, field):
    """Own limits/blockers count integral lots, excluding bool and negatives."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f'{field} must be a nonnegative integer')
    return value
