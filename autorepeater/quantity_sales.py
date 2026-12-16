"""Pure bid-depth and commission arithmetic for quantitative coverage."""
from decimal import Decimal

from autorepeater.strategy_plan import (
    ZERO, CoverageCandidate, difference, exact_product, exact_sum,
)


def gross_proceeds(bids: tuple[tuple[Decimal, int], ...], accrued: Decimal, lot_size: int,
                   lots: int) -> Decimal:
    """Price the requested API lots on the same RUB book, including accrued interest."""
    remaining = lots
    proceeds = []
    for bid, depth in bids:
        taken = min(depth, remaining)
        proceeds.append(exact_product(exact_sum((bid, accrued)), Decimal(taken * lot_size)))
        remaining -= taken
        if remaining == 0:
            break
    if remaining:
        raise ValueError('coverage: requested lots exceed confirmed bid depth')
    return exact_sum(proceeds)


def _covers(candidate: CoverageCandidate, gross: Decimal, deficit: Decimal) -> bool:
    return exact_product(gross, difference(candidate.fee_base, candidate.fee)) >= exact_product(
        deficit, candidate.fee_base)


def choose_coverage(candidates: tuple[CoverageCandidate, ...], deficit: Decimal
                    ) -> tuple[CoverageCandidate, int] | None:
    """Choose cheapest full coverage or sell all allowed lots of the priciest paper."""
    if not candidates or deficit <= ZERO:
        return None
    full = [item for item in candidates if _covers(item, item.gross_max, deficit)]
    if not full:
        best = min(candidates, key=lambda item: (item.bids[0][0].copy_negate(), item.uid))
        return best, best.q_max
    best = min(full, key=lambda item: (item.bids[0][0], item.uid))
    low, high = 1, best.q_max
    while low < high:
        mid = (low + high) // 2
        if _covers(best, gross_proceeds(best.bids, best.accrued, best.lot_size, mid), deficit):
            high = mid
        else:
            low = mid + 1
    return best, low
