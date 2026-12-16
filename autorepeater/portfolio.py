"""Pure strategy target contract and validation."""
from dataclasses import dataclass
from decimal import Decimal


@dataclass
class TargetPortfolio:
    """Full target in units, with per-unit estimates used for the threshold."""
    quantities: dict[str, Decimal]
    prices: dict[str, Decimal]
    empty_reason: str | None = None


def validate_target(target: TargetPortfolio, *, require_prices: bool = True) -> None:
    """Validate target maps, quantities, and per-unit estimates without coercion."""
    if not isinstance(target.quantities, dict):
        raise ValueError('target quantities must be a dict')
    if not isinstance(target.prices, dict):
        raise ValueError('target prices must be a dict')
    if target.empty_reason is not None:
        if not isinstance(target.empty_reason, str):
            raise ValueError('target empty_reason must be str or None')
        if target.quantities:
            raise ValueError('target empty_reason must be absent for nonempty quantities')
    for uid, quantity in target.quantities.items():
        if not isinstance(uid, str) or not uid:
            raise ValueError(f'invalid target quantity UID: {uid}')
        if not isinstance(quantity, Decimal) or not quantity.is_finite():
            raise ValueError(f'invalid target quantity for UID: {uid}')
        _validate_price(target.prices, uid, require_prices)


def _validate_price(prices, uid, required):
    if required or uid in prices:
        price = prices.get(uid)
        if not isinstance(price, Decimal) or not price.is_finite():
            raise ValueError(f'invalid target price for UID: {uid}')
