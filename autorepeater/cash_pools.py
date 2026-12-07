"""Pass-local spending limits and ownership of RUB and native cash."""
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal, ROUND_FLOOR, localcontext
from fractions import Fraction
from types import MappingProxyType

from autorepeater.cash_facts import currency_code
from autorepeater.execution_data import ExecutionSnapshot, TradeRules
from autorepeater.fx import FxSnapshot
from autorepeater.strategy_allocation import proportional_split
from autorepeater.strategy_plan import (
    ZERO, StrategyPlan, difference, exact_product, exact_sum, finite_decimal, leaves, nodes,
    validate_path,
)

Path = tuple[int, ...]


def cash_bound(snapshot: ExecutionSnapshot, rules: dict[str, TradeRules]) -> Decimal:
    """Intersect real RUB and own money; reserve already limits target budgets."""
    rub = snapshot.available_cash.get('rub', ZERO)
    bounds = [rule.buy_money_amount for rule in rules.values()
              if rule.currency == 'rub' and rule.api_trade_available
              and rule.bestprice_order_available and rule.buy_max_lots > 0]
    # Each candidate checks its own bound after all earlier simulated spending.
    return min(rub, max(bounds)) if bounds else ZERO


def spending_limits(strategy: StrategyPlan, ownership: Mapping[Path, Mapping[str, Decimal]],
                    marks: Mapping[str, Decimal]) -> dict[Path, Decimal]:
    """Potential monetary gaps are caps, never presumed cash or sale proceeds."""
    result = {}
    for path, node in leaves(strategy).items():
        value = _owned_rub_value(ownership[path], marks)
        result[path] = max(ZERO, difference(difference(node.budget, node.cash_floor), value))
    return result


def allocate_money(amount: Decimal, limits: Mapping[Path, Decimal]) -> dict[Path, Decimal]:
    """Bounded proportional pool with exact residual conservation."""
    paths = sorted(limits)
    total = exact_sum(limits.values())
    if not total:
        return dict.fromkeys(paths, ZERO)
    parts = proportional_split(min(amount, total), [limits[path] for path in paths],
                               ceilings=[limits[path] for path in paths])
    return dict(zip(paths, parts))


def split_cash(total: Decimal, coefficients: Sequence[Decimal]) -> tuple[Decimal, ...]:
    """Retain finite owner money exactly; repeating ratios keep the usual residual rule."""
    rounded = proportional_split(total, coefficients)
    denominator = exact_sum(coefficients)
    parts = []
    for value in coefficients:
        part = _finite_cash_share(Fraction(total) * Fraction(value) / Fraction(denominator))
        if part is None:
            return rounded
        parts.append(part)
    return tuple(parts)


def _finite_cash_share(ratio: Fraction) -> Decimal | None:
    denominator = ratio.denominator
    powers = []
    for factor in (2, 5):
        power = 0
        while denominator % factor == 0:
            denominator //= factor
            power += 1
        powers.append(power)
    if denominator != 1:
        return None
    scale = max(powers)
    units = ratio.numerator * 2 ** (scale - powers[0]) * 5 ** (scale - powers[1])
    return Decimal(f'{units}e-{scale}')


def native_allowance(amount: Decimal, currency: str, fx: FxSnapshot | None) -> Decimal:
    """Round a RUB allowance down in native units; never manufacture extra reserve."""
    if currency == 'rub':
        return amount
    with localcontext(prec=28, rounding=ROUND_FLOOR):
        return amount / _cash_rate(currency, fx)


def _cash_rate(currency: str, fx: FxSnapshot | None) -> Decimal:
    if currency == 'rub':
        return Decimal(1)
    if fx is None:
        raise ValueError('missing FX valuation rate')
    return fx.rate(currency)


def freeze_money(values: Mapping[str, Decimal]) -> Mapping[str, Decimal]:
    """Copy and validate native units without an implicit FX conversion."""
    result = {}
    for currency, amount in values.items():
        code = currency_code(currency)
        if code in result:
            raise ValueError('duplicate cash currency')
        result[code] = finite_decimal(amount, 'native cash')
    return MappingProxyType(result)


@dataclass(frozen=True, slots=True)
class CashPools:
    """Actual authorized balances only; projected FX credits use a separate instance."""
    balances: Mapping[Path, Mapping[str, Decimal]]
    protected: Mapping[str, Decimal] = field(default_factory=dict)

    def __post_init__(self) -> None:
        copied = {}
        for path, money in self.balances.items():
            validate_path(path)
            copied[path] = freeze_money(money)
        object.__setattr__(self, 'balances', MappingProxyType(copied))
        object.__setattr__(self, 'protected', freeze_money(self.protected))

    def amount(self, path: Path, currency: str) -> Decimal:
        """An account-wide balance never grants another path access."""
        return self.balances.get(path, {}).get(currency_code(currency), ZERO)

    def total(self, currency: str) -> Decimal:
        """Combined owner balances and protected cash in one currency."""
        code = currency_code(currency)
        return exact_sum((self.protected.get(code, ZERO), *(
            money.get(code, ZERO) for money in self.balances.values())))

    def unassigned_cash(self, available: Mapping[str, Decimal]) -> dict[str, Decimal]:
        """Subtract assigned and protected balances from validated physical cash by currency."""
        return {currency: difference(amount, self.total(currency))
                for currency, amount in freeze_money(available).items()}


def initial_rub_cash_pools(snapshot: ExecutionSnapshot, rules: dict[str, TradeRules],
                           limits: Mapping[Path, Decimal]) -> CashPools:
    """Assign RUB for purchase preview, leaving excess physical cash unassigned."""
    amounts = allocate_money(cash_bound(snapshot, rules), limits)
    return CashPools({path: {'rub': amount} for path, amount in amounts.items()})


def cash_headroom(strategy: StrategyPlan, ownership: Mapping[Path, Mapping[str, Decimal]],
                  marks: Mapping[str, Decimal]) -> dict[Path, Decimal]:
    """Full leaf money allowance includes its reserve, never the parent's floor."""
    return {path: max(ZERO, difference(node.budget, _owned_rub_value(ownership[path], marks)))
            for path, node in leaves(strategy).items()}


def _owned_rub_value(positions: Mapping[str, Decimal], marks: Mapping[str, Decimal]) -> Decimal:
    """Value the leaf's exact pieces at the caller's RUB marks."""
    return exact_sum(exact_product(quantity, marks[uid]) for uid, quantity in positions.items())


def initial_cash_pools(available: Mapping[str, Decimal], headroom: Mapping[Path, Decimal],
                       fx: FxSnapshot, *, preferences: CashPools | None = None) -> CashPools:
    """Assign existing money once; retain unallocated COMPOSITE capital separately."""
    limits = dict(headroom)
    by_path = {path: {} for path in limits}
    remaining = dict(freeze_money(available))
    if preferences is not None:
        _assign_cash(by_path, limits, remaining, fx, preferences)
    _assign_cash(by_path, limits, remaining, fx, None)
    return CashPools(by_path, remaining)


def _assign_cash(by_path, limits, remaining, fx, preferences):
    currencies = sorted(remaining, key=lambda currency: currency == 'rub')
    for currency in currencies:
        caps = limits if preferences is None else {
            path: min(limit, preferences.amount(path, currency)) for path, limit in limits.items()}
        parts = _allocate_share(remaining[currency], currency, limits, fx, caps)
        for path, part in parts.items():
            _add_cash(by_path[path], currency, part)
        remaining[currency] = difference(remaining[currency], exact_sum(parts.values()))


@dataclass(frozen=True, slots=True)
class CashProceeds:
    """Confirmed SELL facts in native units, with their expected settlement currency."""
    pieces: Mapping[Path, Decimal]
    cash: Mapping[str, Decimal] | None
    currency: str

    def __post_init__(self) -> None:
        for path, quantity in self.pieces.items():
            validate_path(path)
            finite_decimal(quantity, 'proceeds ownership', positive=True)
        if not self.pieces:
            raise ValueError('proceeds require ownership')
        object.__setattr__(self, 'pieces', MappingProxyType(dict(self.pieces)))
        object.__setattr__(self, 'currency', currency_code(self.currency))
        if self.cash is not None:
            object.__setattr__(self, 'cash', freeze_money(self.cash))

    def amount(self, currency: str | None = None) -> Decimal | None:
        """Read a proven amount, defaulting to the expected settlement currency."""
        code = self.currency if currency is None else currency_code(currency)
        return None if self.cash is None else self.cash.get(code)


def sale_paths(origin: Path, by_path: Mapping[Path, StrategyPlan],
               limits: Mapping[Path, Decimal]) -> set[Path]:
    """The established shared/scoped proceeds permissions, including nested barriers."""
    domain = origin
    while domain and by_path[domain[:-1]].decision.redistribution_allowed:
        domain = domain[:-1]
    result = set()
    for path in limits:
        if path[:len(domain)] != domain:
            continue
        crossing = [path[:depth] for depth in range(len(domain), len(path))]
        if path == origin or all(
                by_path[prefix].decision.redistribution_allowed
                or prefix == origin and bool(by_path[origin].unassigned)
                for prefix in crossing):
            result.add(path)
    return result


def _sale_scopes(pieces: Mapping[Path, Decimal], by_path: Mapping[Path, StrategyPlan],
                 limits: Mapping[Path, Decimal]) -> dict[Path, set[Path]]:
    if any(origin not in by_path for origin in pieces):
        raise ValueError('unknown proceeds owner')
    return {origin: sale_paths(origin, by_path, limits) for origin in pieces}


def _split_proceeds(amount: Decimal, pieces: Mapping[Path, Decimal]) -> dict[Path, Decimal]:
    """Split the full fact by sold pieces before enforcing each origin's scope."""
    origins = sorted(pieces)
    return dict(zip(origins, proportional_split(amount, [pieces[origin] for origin in origins])))


SaleShare = tuple[int, Path, str]
SaleCredit = tuple[int, Path, Path, str]
OwnerCash = tuple[Path, str]


@dataclass(frozen=True, slots=True)
class SaleCashResult:
    """Confirmed attribution and separate use of free cash after a fresh snapshot."""
    pools: CashPools
    unassigned: Mapping[str, Decimal] | None = None
    # Keys are (sale index, origin, recipient, currency) and (sale index, origin, currency).
    sale_credits: Mapping[SaleCredit, Decimal] = field(default_factory=dict)
    tails: Mapping[SaleShare, Decimal] = field(default_factory=dict)
    shared_cash: Mapping[OwnerCash, Decimal] = field(default_factory=dict)
    unknown_restricted: tuple[tuple[int, str], ...] = ()
    rub_projection: Mapping[Path, Decimal] | None = None

    @property
    def accepted(self) -> bool:
        """A protected balance must fit before any cash can be used."""
        return self.unassigned is not None

    @property
    def has_new_credit(self) -> bool:
        """Both proven credits and separately permitted shared cash fund the pass."""
        return bool(self.sale_credits or self.shared_cash)


def reconcile_sale_cash(
        strategy: StrategyPlan, initial: CashPools, available: Mapping[str, Decimal],
        limits: Mapping[Path, Decimal], fx: FxSnapshot | None, sales: Sequence[CashProceeds],
        *, rub_cap: Decimal | None = None,
) -> SaleCashResult:
    # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    """Reconcile confirmed SELLs using original RUB limits and FX.

    Native uses cash headroom and applies availability as each share is credited.
    Passing the neutral RUB cap selects security spending limits, RUB credits only
    and a final proportional cap on confirmed credits. Amounts are native units.
    """
    available = freeze_money(available)
    if any(amount > available.get(currency, ZERO)
           for currency, amount in initial.protected.items()):
        return SaleCashResult(initial)

    by_path = {node.path: node for node in nodes(strategy)}
    if limits.keys() != {path for path, node in by_path.items() if not node.children}:
        raise ValueError('cash limits must cover all leaves')
    if initial.balances.keys() - limits.keys():
        raise ValueError('initial cash owner must be a leaf')

    spendable = {currency: difference(amount, initial.protected.get(currency, ZERO))
                 for currency, amount in available.items()}
    if rub_cap is not None:
        spendable['rub'] = min(spendable.get('rub', ZERO),
                               finite_decimal(rub_cap, 'RUB cash cap'))
    balances = _reconcile_balances(initial, limits, spendable, rub_only=rub_cap is not None)
    remaining = _cash_remaining(spendable, balances)
    known, shares, restricted, shared_currencies = _sale_credits(
        sales, by_path, _cash_gaps(limits, balances, fx), fx, remaining,
        rub_only=rub_cap is not None)

    credited_by_share: dict[SaleShare, Decimal] = {}
    for (index, origin, path, currency), amount in known.items():
        _add_cash(balances[path], currency, amount)
        _add_cash(credited_by_share, (index, origin, currency), amount)
    tails = {key: difference(share, credited_by_share.get(key, ZERO))
             for key, share in shares.items() if share > credited_by_share.get(key, ZERO)}
    shared = {}
    if shared_currencies:
        shared = _assign_shared_cash(
            balances, _cash_gaps(limits, balances, fx), fx,
            _cash_remaining(spendable, balances), shared_currencies)

    pools = CashPools(balances, initial.protected)
    projection = None if rub_cap is None else {
        path: money.get('rub', ZERO) for path, money in balances.items()}
    return SaleCashResult(
        pools, pools.unassigned_cash(available), known, tails, shared, restricted, projection)


def _reconcile_balances(initial, limits, spendable, *, rub_only):
    balances = {path: dict(initial.balances.get(path, {})) for path in sorted(limits)}
    currencies = dict.fromkeys(code for money in balances.values() for code in money)
    for code in currencies:
        existing = {path: money[code] for path, money in balances.items() if code in money}
        if rub_only and code == 'rub':
            existing = {path: min(amount, limits[path]) for path, amount in existing.items()}
        for path, amount in allocate_money(spendable.get(code, ZERO), existing).items():
            balances[path][code] = amount
    return balances


def _cash_remaining(spendable, balances):
    return {code: difference(amount, exact_sum(money.get(code, ZERO)
                                               for money in balances.values()))
            for code, amount in spendable.items()}


def _cash_gaps(limits, balances, fx):
    return {path: max(ZERO, difference(limit, exact_sum(
        exact_product(amount, _cash_rate(code, fx))
        for code, amount in balances[path].items() if amount)))
            for path, limit in limits.items()}


def _allocate_share(amount, currency, gaps, fx, rub_caps):
    caps = {path: native_allowance(cap, currency, fx) if cap else ZERO
            for path, cap in rub_caps.items()}
    if not any(caps.values()):
        return {}
    parts = allocate_money(amount, caps)
    rate = _cash_rate(currency, fx)
    for path, part in parts.items():
        gaps[path] = difference(gaps[path], exact_product(part, rate))
    return parts


def _add_cash(values, key, amount):
    values[key] = exact_sum((values.get(key, ZERO), amount))


def _sale_credits(sales, by_path, gaps, fx, remaining, *, rub_only):
    # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals
    known, shares, restricted, shared_currencies = {}, {}, [], set()
    all_paths = set(gaps)
    fully_shared = True
    for index, sale in enumerate(sales):
        scopes = _sale_scopes(sale.pieces, by_path, gaps)
        shared = all(scope == all_paths for scope in scopes.values())
        fully_shared = fully_shared and shared
        if sale.amount() is None:
            if shared:
                shared_currencies.add(sale.currency)
            else:
                restricted.append((index, sale.currency))
        for currency, amount in (sale.cash or {}).items():
            if not amount or (rub_only and currency != 'rub'):
                continue
            for origin, share in _split_proceeds(amount, sale.pieces).items():
                shares[index, origin, currency] = share
                free = remaining.get(currency, ZERO)
                credit = share if rub_only else min(share, free)
                if not credit:
                    continue
                parts = _allocate_share(
                    credit, currency, gaps, fx, {path: gaps[path] for path in scopes[origin]})
                known.update({(index, origin, path, currency): part
                              for path, part in parts.items() if part})
                if not rub_only:
                    remaining[currency] = difference(free, exact_sum(parts.values()))
    if rub_only:
        known = _limit_rub_credits(known, remaining['rub'])
        shared_currencies.intersection_update({'rub'})
    return known, shares, tuple(restricted), shared_currencies if fully_shared else set()


def _limit_rub_credits(known, remaining):
    by_recipient: dict[Path, dict[SaleCredit, Decimal]] = {}
    for key, amount in known.items():
        by_recipient.setdefault(key[2], {})[key] = amount
    totals = {path: exact_sum(parts.values()) for path, parts in by_recipient.items()}
    if exact_sum(totals.values()) <= remaining:
        return known
    result = {}
    for path, amount in allocate_money(remaining, totals).items():
        shares = by_recipient[path]
        weights = tuple(shares.values())
        result.update(zip(shares, proportional_split(amount, weights, ceilings=weights)))
    return {key: result[key] for key in known if result[key]}


def _assign_shared_cash(balances, gaps, fx, remaining, currencies):
    shared = {}
    for currency, amount in remaining.items():
        if currency in currencies and amount:
            for path, part in _allocate_share(amount, currency, gaps, fx, gaps).items():
                if part:
                    _add_cash(balances[path], currency, part)
                    shared[path, currency] = part
    return shared
