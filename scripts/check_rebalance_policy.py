"""Reproducible offline policy acceptance; public quotes and synthetic accounts only.

Run from the repository with python -m scripts.check_rebalance_policy.
No SDK, environment credentials, network, or real order submission is used.
"""
import argparse
from collections.abc import Iterator, Sequence
from dataclasses import replace
from decimal import Decimal
import hashlib
import json
from math import isfinite
from pathlib import Path
import random
from typing import Any

from autorepeater import reporting
from autorepeater.account_config import AccountConfig
from autorepeater.account_strategy import AccountStrategy, PreparedAccountSource
from autorepeater.cash_facts import FeeInclusion, MoneyAmount, OrderAmounts
from autorepeater.composite_strategy import (
    COMPOSITE_DIAGNOSTICS, CompositeSnapshot, CompositeStrategy,
    PreparedCompositeComponent, PreparedCompositeSource,
)
from autorepeater.diagnostic_facts import consume_steps
from autorepeater.execution import ExecutionReceipt, OrderExecutionError, execute_plan
from autorepeater.execution_data import (
    AccountReadiness, ExecutionData, ExecutionSnapshot, TradeRules,
)
from autorepeater.fx_funding import FundingInputs
from autorepeater.index_config import (
    AllocationDriftRange, IndexConfig, IndexInstrument, load_index_config,
)
from autorepeater.index_strategy import IndexQuote, IndexStrategy
from autorepeater.order_plan import OrderPlan, build_order_plan_steps
from autorepeater.pass_planning import finalize_strategy_plan, prepare_strategy_context
from autorepeater.portfolio import TargetPortfolio
from autorepeater.rebalance_policy import allocation_drift
from autorepeater.strategy_allocation import build_marks, recovered_capital
from autorepeater.strategy_contract import (
    PreparedStrategy, Strategy, StrategyDiagnostics, iter_strategy_plan,
)
from autorepeater.strategy_data import InstrumentType, PortfolioEntry, PortfolioSnapshot
from autorepeater.strategy_plan import StrategyContext, StrategyPlan, TradeMode, exact_sum


ROOT = Path(__file__).resolve().parents[1]
D = Decimal
ZERO = D(0)


def load_inputs(capture_path: Path | None = None) -> tuple[dict[str, Any], dict[str, Any]]:
    """Verify frozen capture bytes before decoding its public market data."""
    manifest = json.loads((ROOT / 'test/data/rebalance_scenarios.json').read_text(encoding='utf-8'))
    path = capture_path or ROOT / 'test/data' / manifest['capture']
    payload = path.read_bytes()
    if hashlib.sha256(payload).hexdigest() != manifest['capture_sha256']:
        raise ValueError('capture SHA-256 differs from the frozen scenario manifest')
    return manifest, json.loads(payload)


def entry(uid: str, quantity: Decimal, price: Decimal) -> PortfolioEntry:
    """Anonymous security, valued in RUB per piece."""
    return PortfolioEntry(uid, InstrumentType.SHARE, 'rub', price, quantity, '')


def account_strategy(reserve: Decimal, limit: Decimal) -> AccountStrategy:
    """A model config has a dummy source ID and is never used for data access."""
    config = AccountConfig('MODEL', '00000', reserve, limit)
    return AccountStrategy(PreparedAccountSource('00000', config))


def account_snapshot(quantities: dict[str, Decimal], prices: dict[str, Decimal]
                     ) -> tuple[dict[str, PortfolioEntry], Decimal]:
    """Use the source's established per-position nano arithmetic."""
    positions = {uid: entry(uid, quantity, prices[uid]) for uid, quantity in quantities.items()}
    total = sum((item.quantity * item.current_price).quantize(D('1e-9'))
                for item in positions.values())
    return positions, total


def legacy_orders(current: dict[str, Decimal], target: dict[str, Decimal],
                  prices: dict[str, Decimal], lots: dict[str, int], budget: Decimal
                  ) -> tuple[list[tuple[str, str, int, int]], bool]:
    """Frozen offline oracle: nearest lot; price * lots; strict old volume gate."""
    orders = []
    volumes = {'SELL': ZERO, 'BUY': ZERO}
    for uid in sorted(current.keys() | target.keys()):
        delta = target.get(uid, ZERO) - current.get(uid, ZERO)
        count = round(abs(delta) / lots[uid])
        if count:
            side = 'BUY' if delta > 0 else 'SELL'
            orders.append((uid, side, count, lots[uid]))
            volumes[side] += prices[uid] * count
    return orders, max(volumes.values()) > budget * D('0.004')


def metrics(orders: Sequence[tuple[str, str, int, int]], prices: dict[str, Decimal],
            rate: Decimal) -> dict[str, Decimal | int]:
    """Actual piece turnover at fixed marks; commission is an explicit estimate."""
    turnover = sum((prices[uid] * count * lot for uid, _, count, lot in orders), ZERO)
    return {'turnover': turnover, 'order_count': len(orders),
            'estimated_commission': turnover * rate}


def _account_cases(manifest: dict[str, Any], capture: dict[str, Any], repetitions: int
                   ) -> Iterator[tuple[
                       dict[str, Decimal], dict[str, Decimal], dict[str, Decimal],
                       dict[str, int], Decimal, Decimal | None,
                   ]]:
    # pylint: disable=too-many-locals
    """Independent seed reproduces historical holdout, using captured base weights."""
    rng = random.Random(manifest['validation_seed'])
    ranked = sorted(capture['config']['instruments'],
                    key=lambda item: -D(item['reference_index_capitalization']))
    baskets = [ranked[:12], ranked, ranked]
    strategy = account_strategy(D(manifest['reserve']), D(manifest['account_limit']))
    for basket_index, basket in enumerate(baskets):
        weights = {item['ticker']: D(1) if basket_index == 2
                   else D(item['reference_index_capitalization']) for item in basket}
        weight_sum = sum(weights.values())
        for nominal in manifest['budgets']:
            for amplitude in manifest['amplitudes_per_mille']:
                for _ in range(repetitions):
                    prices = {uid: D(capture['snapshot'][uid]['price'])
                              * (1 + D(rng.randint(*manifest['price_change_per_mille'])) / 1000)
                              for uid in weights}
                    lots = {uid: capture['snapshot'][uid]['lot'] for uid in weights}
                    source = {uid: D(max(1, round(D(10000000) * weight / weight_sum
                                                  / prices[uid] / lots[uid]))) * lots[uid]
                              for uid, weight in weights.items()}
                    initial = strategy.build_target(account_snapshot(source, prices), D(nominal))
                    current = {uid: D(round(initial.quantities[uid] / lots[uid])) * lots[uid]
                               for uid in weights}
                    source = {uid: D(max(1, round(
                        quantity / lots[uid]
                        * (1 + D(rng.randint(-amplitude, amplitude)) / 1000))))
                              * lots[uid] for uid, quantity in source.items()}
                    snapshot = account_snapshot(source, prices)
                    invested = sum((quantity * prices[uid]
                                    for uid, quantity in current.items()), ZERO)
                    budget = invested / (1 - strategy.config.reserve)
                    target = strategy.build_target(snapshot, budget)
                    control = strategy.build_target(snapshot, invested)
                    positions = tuple(entry(uid, quantity, prices[uid])
                                      for uid, quantity in current.items())
                    drift = allocation_drift(positions, control, prices)
                    yield current, target.quantities, prices, lots, budget, drift


def account_validation(manifest, capture, repetitions=None):  # pylint: disable=too-many-locals
    """Assess the accepted limit without training or selecting another threshold.

    Turnover here compares conditional lot intentions, not funded real fills.
    The separate sequential index replay uses the actual bounded executor.
    """
    counts = dict.fromkeys(('tp', 'tn', 'fp', 'fn'), 0)
    totals = {name: metrics([], {}, ZERO) for name in ('old', 'new')}
    tracking = {'old': ZERO, 'new': ZERO}
    count = 0
    limit, rate = D(manifest['account_limit']), D(manifest['commission_rate'])
    for current, target, prices, lots, budget, drift in _account_cases(
            manifest, capture, repetitions or manifest['repetitions']):
        orders, gate = legacy_orders(current, target, prices, lots, budget)
        sellable = any(side == 'SELL' for _, side, _, _ in orders)
        old, new = sellable and gate, sellable and drift > limit
        counts['tp' if old and new else 'fn' if old else 'fp' if new else 'tn'] += 1
        for name, permitted in (('old', gate), ('new', new)):
            selected = [order for order in orders
                        if permitted or name == 'new' and order[1] == 'BUY']
            result = metrics(selected, prices, rate)
            for key, value in result.items():
                totals[name][key] += value
            # Half-L1 against the main goal after conditional marked lot changes.
            held = dict(current)
            for uid, side, number, lot in selected:
                held[uid] += D(number * lot) * (1 if side == 'BUY' else -1)
            target_value = sum((quantity * prices[uid] for uid, quantity in target.items()), ZERO)
            held_value = sum((quantity * prices[uid] for uid, quantity in held.items()), ZERO)
            tracking[name] += sum((abs(held[uid] * prices[uid] / held_value
                                       - target[uid] * prices[uid] / target_value)
                                   for uid in target), ZERO) / 2
        count += 1
    for name in totals:
        totals[name]['mean_tracking_error'] = tracking[name] / count
    return {'count': count, 'counts': counts, 'limit': str(limit),
            'agreement': str(D(counts['tp'] + counts['tn']) / count),
            'model_accounts': True, 'real_account_snapshot_available': False,
            'public_quote_count': len(capture['snapshot']),
            'metrics_basis': 'conditional nearest-lot intentions; not funded executions',
            **totals}


def context(strategy, snapshot, budget, positions=()):
    """Neutral API input; one mark per UID, no inferred parent force at root."""
    profile = strategy.allocation_profile(snapshot)
    marks = build_marks(positions, (profile,))
    return StrategyContext((), budget, recovered_capital(positions, profile, marks),
                           False, positions, marks)


class ModelExecution:
    """Offline marked fills for sequential acceptance; never models real settlement."""

    def __init__(self, quantities, prices, lots, cash, rate=ZERO):
        self.quantities = dict(quantities)
        self.prices, self.lots, self.cash, self.rate = prices, lots, cash, rate
        self.orders = []
        self.receipts = {}

    def get_readiness(self, _account_id: str, *, timeout: float) -> AccountReadiness:
        """Model fills settle immediately and have no outstanding blocking state."""
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not isfinite(timeout) or timeout <= 0):
            raise ValueError('read timeout must be positive and finite')
        return AccountReadiness(False, False, False, 0)

    def get_destination(self, _account_id, *, valuation=None):
        """Ready model state; money and quotes are deterministic and unblocked."""
        positions = tuple(entry(uid, quantity, self.prices[uid])
                          for uid, quantity in self.quantities.items() if quantity)
        portfolio = PortfolioSnapshot(positions)
        if valuation is not None:
            portfolio = valuation.portfolio(portfolio)
        value = exact_sum(item.quantity * item.mark for item in portfolio.positions)
        marks = {**self.prices, **{item.uid: item.mark for item in portfolio.positions}}
        return ExecutionSnapshot(portfolio, exact_sum((value, self.cash)),
                                 dict(self.quantities), marks, {'rub': self.cash},
                                 dict(self.quantities), (), True,
                                 None if valuation is None else valuation.fx)

    def get_trade_rules(self, _account_id, uids):
        """Own money caps bound every purchase; the model is explicitly RUB-only."""
        return {uid: TradeRules(self.lots[uid], 'rub', True, True, self.cash,
                                10**9, 10**9) for uid in uids}

    def submit_order(self, _account_id, intent):
        """Apply a fully filled mark-price model order and its estimated commission."""
        quantity = D(intent.lots * intent.lot_size)
        value = quantity * self.prices[intent.uid]
        sign = 1 if intent.side == 'BUY' else -1
        self.quantities[intent.uid] = self.quantities.get(intent.uid, ZERO) + sign * quantity
        self.cash -= sign * value + value * self.rate
        self.orders.append((intent.uid, intent.side, intent.lots, intent.lot_size))
        order_id = str(len(self.orders))
        amounts = OrderAmounts(intent.uid, intent.side, order_id, intent.lots,
                               MoneyAmount('rub', value), MoneyAmount('rub', value * self.rate),
                               FeeInclusion.SEPARATE)
        receipt = ExecutionReceipt(
            intent.uid, intent.side, order_id, 'FILL', intent.lots, intent.lots,
            {'rub': value * (1 - self.rate)} if intent.side == 'SELL' else {}, amounts)
        self.receipts[order_id] = receipt
        return receipt

    def get_order_state(self, _account_id, order_id):
        """Read a prior model fill by its ID without repeating its cash effects."""
        if order_id not in self.receipts:
            raise OrderExecutionError('unknown model order')
        return self.receipts[order_id]


def _plan_with_diagnostics(strategy: Strategy, snapshot: object,
                           inputs: StrategyContext,
                           diagnostics: StrategyDiagnostics | None) -> StrategyPlan:
    return consume_steps(iter_strategy_plan(
        strategy, snapshot, inputs, diagnostics=diagnostics), reporting.emit_diagnostic)


def model_plan(strategy: Strategy, snapshot: object, model: ExecutionData, *,
               funding: FundingInputs | None = None,
               diagnostics: StrategyDiagnostics | None = None) -> OrderPlan:
    """Build a real policy and bounded lot plan on an offline model state."""
    state = model.get_destination('MODEL')
    profile = strategy.allocation_profile(snapshot)
    inputs, unassigned = prepare_strategy_context(profile, state)
    plan = _plan_with_diagnostics(strategy, snapshot, inputs, diagnostics)
    plan, ownership, uids = finalize_strategy_plan(plan, inputs, unassigned, state, profile=profile)
    rules = model.get_trade_rules('MODEL', uids)
    return consume_steps(build_order_plan_steps(
        plan, state, ownership, inputs.marks, rules, funding=funding), reporting.emit_diagnostic)


def _index_replay(strategy, snapshot, budget, manifest, rng):  # pylint: disable=too-many-locals
    """Monthly deposits and random price changes use actual bounded plan execution."""
    prices = {quote.uid: quote.price for quote in snapshot.values()}
    lots = {quote.uid: quote.lot for quote in snapshot.values()}
    target = strategy.build_target(snapshot, budget)
    cost = sum((quantity * prices[uid] for uid, quantity in target.quantities.items()), ZERO)
    model = ModelExecution(target.quantities, prices, lots, budget - cost,
                           D(manifest['commission_rate']))
    if not target.quantities:
        try:
            model_plan(strategy, snapshot, model)
        except ValueError as error:
            return {'budget': budget, 'main_error': str(error), 'months': 0,
                    'extrapolated': True, 'off_grid': budget % 1000 != 0}
    first = model_plan(strategy, snapshot, model)
    repeated = model_plan(strategy, snapshot, model)
    for _ in range(manifest['months']):
        model.cash += D(manifest['monthly_deposit'])
        execute_plan('MODEL', model_plan(strategy, snapshot, model), model, model)
    tail_added = bool(set(model.quantities) - set(target.quantities))
    after_trade = model_plan(strategy, snapshot, model)
    monthly_metrics = metrics(model.orders, prices, model.rate)
    monthly_metrics['tracking_error'] = allocation_drift(
        model.get_destination('MODEL').portfolio.positions,
        after_trade.strategy.target, prices)  # pylint: disable=no-member
    repeat_orders = len(after_trade.sells) + len(after_trade.buys)
    changed = {ticker: replace(quote, price=quote.price * (1 + D(rng.randint(-100, 100)) / 1000))
               for ticker, quote in snapshot.items()}
    model.prices = {quote.uid: quote.price for quote in changed.values()}
    price_plan = model_plan(strategy, changed, model)
    return {'budget': budget, 'repeat_equal': first == repeated,
            'post_trade_repeat_orders': repeat_orders,
            'monthly_deposit': D(manifest['monthly_deposit']), 'months': manifest['months'],
            'cash_nonnegative': model.cash >= 0, 'tail_added': tail_added,
            'price_sales': len(price_plan.sells),
            'price_metric': price_plan.strategy.decision.metric,  # pylint: disable=no-member
            'extrapolated': budget < 50000 or budget >= 1000000,
            'off_grid': budget % 1000 != 0, 'monthly_metrics': monthly_metrics}


def index_acceptance(manifest, capture):
    """Saved public quotes exercise real IMOEX plans at frozen/off-grid budgets."""
    strategy = IndexStrategy(load_index_config(ROOT / 'autorepeater/configs/imoex.json'))
    snapshot = {ticker: IndexQuote(ticker, D(raw['price']), raw['lot'], 'rub')
                for ticker, raw in capture['snapshot'].items()}
    rng = random.Random(manifest['price_seed'])
    return [_index_replay(strategy, snapshot, D(budget), manifest, rng)
            for budget in manifest['index_budgets']]


def table_acceptance(_capture):
    """Every builtin covers zero/null; IMOEX preserves original limits times 1.1."""
    history = json.loads((ROOT / 'docs/plans/20261002-imoex-drift-envelopes-table.json')
                         .read_text(encoding='utf-8'))
    result = {}
    for path in sorted((ROOT / 'autorepeater/configs').glob('*.json')):
        config = load_index_config(path)
        ranges = config.allocation_drift_limits
        boundaries = all(left.budget_to == right.budget_from and not left.upper_inclusive
                         for left, right in zip(ranges, ranges[1:]))
        # Exercise the actual strategy interval selector at every exact boundary.
        snapshot = {item.ticker: IndexQuote(item.ticker, item.reference_price, 1, 'rub')
                    for item in config.instruments}
        strategy = IndexStrategy(config)
        for row in ranges:
            budget = max(D(50000), row.budget_from)
            plan = strategy.build_plan(snapshot, context(strategy, snapshot, budget))
            assert plan.decision.limit == row.limit
        result[config.name] = {'ranges': len(ranges), 'starts_at_zero': ranges[0].budget_from == 0,
                               'ends_at_null': ranges[-1].budget_to is None,
                               'boundaries_checked': boundaries}
        if config.name == 'IMOEX':
            result[config.name]['historical_limits_equal'] = [row.limit for row in ranges] == [
                D(row['max_deviation']) * D('1.1') for row in history['ranges']]
    return result


def model_leaf(uids=('a',), reserve='0', limit='0'):
    """Small explicit models isolate reserve, drift and attribution semantics."""
    config = IndexConfig('MODEL', D('.05'), [
        IndexInstrument(uid, D(1), D(1), D(1), D(10), D(100) / len(uids), D(100))
        for uid in uids], D(reserve), (AllocationDriftRange(ZERO, None, False, D(limit)),))
    return IndexStrategy(config), {uid: IndexQuote(uid, D(10), 1, 'rub') for uid in uids}


def compose(children, weights, *, child_diagnostics=None):
    """Prepared opaque children follow production factories, without a registry mutation."""
    if child_diagnostics is None:
        child_diagnostics = (None,) * len(children)
    components = tuple(PreparedCompositeComponent(
        'MODEL', str(index), D(weight),
        PreparedStrategy(lambda value: value, child, 'MODEL', diagnostics=diagnostics))
        for index, (child, weight, diagnostics) in enumerate(
            zip(children, weights, child_diagnostics, strict=True)))
    return CompositeStrategy(PreparedCompositeSource('MODEL', components, D('.2')))


def protected_shared_sales(plan):
    """Seven and a half permitted pieces cannot sell a protected owner's lot."""
    children = tuple(replace(child,
                             target=TargetPortfolio({uid: D(1)}, {uid: D(10)}),
                             decision=replace(child.decision,
                                              mode=mode, redistribution_allowed=False))
                     for child, uid, mode in zip(plan.children, ('a', 'b'),
                                                 (TradeMode.REBALANCE, TradeMode.BUY_ONLY)))
    plan = replace(plan, children=children,
                   target=TargetPortfolio({'a': D(1), 'b': D(1)}, {'a': D(10), 'b': D(10)}))
    model = ModelExecution({'x': D(10)}, {'x': D(10), 'a': D(10), 'b': D(10)},
                           {'x': 10, 'a': 1, 'b': 1}, ZERO)
    ownership = {child.path: {item.uid: item.quantity for item in child.positions}
                 for child in children}
    result = consume_steps(build_order_plan_steps(
        plan, model.get_destination('MODEL'), ownership, model.prices,
        model.get_trade_rules('MODEL', model.prices)), reporting.emit_diagnostic)
    return len(result.sells)


def composite_acceptance():  # pylint: disable=too-many-locals
    """Explicit model scenarios; attribution is an estimate, not historical ownership."""
    first, snap_a = model_leaf(('a',))
    second, snap_b = model_leaf(('b',))
    root, snapshot = compose((first, second), ('.6', '.3')), CompositeSnapshot((snap_a, snap_b))
    plans = []
    for left, right in ((8000, 2000), (6700, 3300)):
        inputs = context(root, snapshot, D(100000), (
            entry('a', D(left), D(10)), entry('b', D(right), D(10))))
        plans.append(_plan_with_diagnostics(root, snapshot, inputs, COMPOSITE_DIAGNOSTICS))
    reserve_leaf, reserve_snapshot = model_leaf(reserve='.006')
    reserve_snapshot['a'].price = D('10.5')
    model = ModelExecution({'a': D(9940)}, {'a': D('10.5')}, {'a': 1}, D(600))
    reserve_sales = 0
    for _ in range(3):
        plan = model_plan(reserve_leaf, reserve_snapshot, model)
        reserve_sales += len(plan.sells)
        execute_plan('MODEL', plan, model, model)
    model.cash += D(2000)
    execute_plan('MODEL', model_plan(reserve_leaf, reserve_snapshot, model), model, model)
    funded_plan = model_plan(reserve_leaf, reserve_snapshot, model)
    floor = funded_plan.strategy.cash_floor  # pylint: disable=no-member
    child, child_snapshot = model_leaf(reserve='.1')
    inner = compose((child, child), ('.6', '.3'))
    nested = compose((inner, child), ('.8', '.1'),
                     child_diagnostics=(COMPOSITE_DIAGNOSTICS, None))
    nested_snapshot = CompositeSnapshot((CompositeSnapshot((child_snapshot, child_snapshot)),
                                         child_snapshot))
    nested_plan = _plan_with_diagnostics(
        nested, nested_snapshot, context(nested, nested_snapshot, D(1000)), COMPOSITE_DIAGNOSTICS)
    unassigned_model = ModelExecution({'unknown': D(100)},
                                      {'a': D(10), 'unknown': D(10)}, {'a': 1, 'unknown': 1}, ZERO)
    unfunded = model_plan(first, snap_a, unassigned_model)
    owner_a, owner_snapshot_a = model_leaf(('x', 'a'), limit='.99')
    owner_b, owner_snapshot_b = model_leaf(('x', 'b'), limit='.99')
    # X exposures 1/2 and 1/4 give claims .30/.10 at parent weights .6/.4.
    owner_b.config.instruments[1] = replace(owner_b.config.instruments[1],
                                            reference_index_capitalization=D(300))
    shared = compose((owner_a, owner_b), ('.6', '.4'))
    shared_snapshot = CompositeSnapshot((owner_snapshot_a, owner_snapshot_b))
    positions = (entry('x', D(10), D(10)),)
    shared_plan = _plan_with_diagnostics(
        shared, shared_snapshot, context(shared, shared_snapshot, D(1000), positions),
        COMPOSITE_DIAGNOSTICS)
    pieces = [next(item.quantity for item in child_plan.positions if item.uid == 'x')
              for child_plan in shared_plan.children]
    owner_snapshot_b['b'].price = D(20)
    changed = _plan_with_diagnostics(
        shared, shared_snapshot, context(shared, shared_snapshot, D(1000), positions),
        COMPOSITE_DIAGNOSTICS)
    return {'drift_budgets': [str(child.budget.quantize(D(1))) for child in plans[0].children],
            'capital_shortage_budgets': [str(child.budget.quantize(D(1)))
                                         for child in plans[1].children],
            'reserve_only_repeated_sales': reserve_sales,
            'reserve_restored_with_deposit': model.cash >= floor,
            'reserve_after_deposit_cash': model.cash,
            'reserve_after_deposit_floor': floor,
            'unassigned_unfunded_buys': len(unfunded.buys),
            'nested_cash_floor': nested_plan.cash_floor, 'shared_pieces': pieces,
            'protected_owner_sales': protected_shared_sales(shared_plan),
            'shared_component_metric': shared_plan.decision.metric,
            'shared_child_metrics': [child.decision.metric for child in shared_plan.children],
            'shared_price_reattribution_changes': (
                shared_plan.children[0].positions != changed.children[0].positions),
            'ownership_history_unknown': True}


def make_report(repetitions=None):
    """Deterministic report with hashes of inputs and current calculation modules."""
    manifest, capture = load_inputs()
    paths = [ROOT / 'test/data/rebalance_scenarios.json', ROOT / 'test/data/imoex_snapshot.json',
             ROOT / 'docs/plans/20261002-imoex-drift-envelopes-table.json',
             ROOT / 'scripts/check_rebalance_policy.py']
    paths.extend(sorted((ROOT / 'autorepeater').glob('*.py')))
    paths.extend(sorted((ROOT / 'autorepeater/configs').rglob('*.json')))
    return {'scope': 'offline local acceptance; synthetic accounts; no live sandbox or GitHub CI',
            'assumptions': 'fixed mark fills, RUB, estimated commission; no annual saving forecast',
            'seeds': {'account': manifest['validation_seed'], 'prices': manifest['price_seed']},
            'hashes': {str(path.relative_to(ROOT)): hashlib.sha256(path.read_bytes()).hexdigest()
                       for path in paths},
            'account': account_validation(manifest, capture, repetitions),
            'index': index_acceptance(manifest, capture), 'tables': table_acceptance(capture),
            'composite': composite_acceptance()}


def main(argv=None):
    """Print JSON; an explicit output path writes a new report, never historical evidence."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repetitions', type=int)
    parser.add_argument('--output', type=Path)
    args = parser.parse_args(argv)
    if args.repetitions is not None and args.repetitions <= 0:
        parser.error('repetitions must be positive')
    payload = json.dumps(make_report(args.repetitions), default=str,
                         indent=2, sort_keys=True) + '\n'
    if args.output is not None:
        args.output.write_text(payload, encoding='utf-8')
    print(payload, end='')


if __name__ == '__main__':
    main()
