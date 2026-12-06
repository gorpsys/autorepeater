"""Physical lot bounds preserve fractional owners and isolated money."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from autorepeater import execution, order_plan, purchase_plan, reporting
from autorepeater.cash_pools import initial_rub_cash_pools
from autorepeater.diagnostic_facts import (
    PurchaseDeferred, SaleDeferred, SnapshotDeferred, consume_steps,
)
from autorepeater.execution_data import ActiveOrder, ExecutionSnapshot, TradeRules
from autorepeater.fx import FxSnapshot
from autorepeater.fx_funding import FundingInputs
from autorepeater.order_intent import OrderIntent, take_pieces, validate_intent
from autorepeater.order_plan import build_order_plan
from autorepeater.portfolio import TargetPortfolio
from autorepeater.strategy_data import PortfolioSnapshot
from autorepeater.strategy_plan import StrategyDecision, StrategyPlan, TradeMode, exact_sum


def leaf(path=(), target=None, budget='100', floor='0', sell=False):
    """A neutral financial plan; target quantities are pieces."""
    target = target or {'X': D(10)}
    return StrategyPlan(path, D(budget),
                        TargetPortfolio(target, dict.fromkeys(target, D(1))),
                        D(floor), StrategyDecision(
                            TradeMode.REBALANCE if sell else TradeMode.BUY_ONLY,
                            False, 'test', None, None), (), {})


def parent(children, redistribute=False, unassigned=None):
    """Combine main targets without changing child permissions."""
    quantities = {}
    for child in children:
        for uid, quantity in child.target.quantities.items():
            quantities[uid] = exact_sum((quantities.get(uid, D(0)), quantity))
    return StrategyPlan((), exact_sum(child.budget for child in children),
                        TargetPortfolio(quantities, dict.fromkeys(quantities, D(1))),
                        exact_sum(child.cash_floor for child in children),
                        StrategyDecision(
                            TradeMode.REBALANCE if redistribute else TradeMode.BUY_ONLY,
                            redistribute, 'test', None, None), children, unassigned or {})


def destination(quantities=None, cash='100'):
    """No live data or SDK involved."""
    quantities = quantities or {}
    return ExecutionSnapshot(PortfolioSnapshot(()), D(100), quantities,
                             dict.fromkeys(quantities, D(1)), {'rub': D(cash)},
                             dict(quantities), (), True)


def rules(*uids, lot=1, currency='rub', buy=100000000, sell=100000000):
    """Documented own limits, expressed in native currency and lots."""
    return dict.fromkeys(uids, TradeRules(lot, currency, True, True, D('1e20'), buy, sell))


def test_protected_fraction_cannot_finance_rounded_sale():
    """protected fraction cannot finance rounded sale."""
    tree = parent((leaf((0,), {'X': D(0), 'Y': D(1)}, sell=True),
                   leaf((1,), {'X': D('2.5')})))
    plan = build_order_plan(tree, destination({'X': D(10)}),
                            {(0,): {'X': D('7.5')}, (1,): {'X': D('2.5')}},
                            {'X': D(1), 'Y': D(1)}, rules('X', 'Y', lot=10))
    assert not plan.sells


def test_fractional_sellers_form_one_physical_lot():
    """fractional sellers form one physical lot."""
    tree = parent((leaf((0,), {'X': D(0), 'Y': D(1)}, sell=True),
                   leaf((1,), {'X': D(0), 'Y': D(1)}, sell=True)))
    plan = build_order_plan(tree, destination({'X': D(10)}),
                            {(0,): {'X': D('7.5')}, (1,): {'X': D('2.5')}},
                            {'X': D(1), 'Y': D(1)}, rules('X', 'Y', lot=10))
    assert len(plan.sells) == 1
    intent = plan.sells[0]
    assert isinstance(intent, OrderIntent)
    assert intent == OrderIntent('X', 'SELL', 1, 10, {(0,): D('7.5'), (1,): D('2.5')})
    assert exact_sum(intent.pieces.values()) == D(intent.lots * intent.lot_size)


def test_nested_leaf_values_exact_fractional_holdings_before_allocating_cash():
    """Only the leaf reserve affects spending, and even subprecision pieces cost money."""
    path = (0, 0)
    child = leaf(path, {'X': D('1.25'), 'Y': D(100)}, budget='1000', floor='100')
    inner = replace(parent((child,)), path=(0,), budget=D(1500), cash_floor=D(600))
    tree = replace(parent((inner,)), budget=D(2000), cash_floor=D(1100))
    holdings = {'X': D('1.25'), 'Y': D('1e-30')}
    snapshot = replace(destination(holdings, cash='1000'), budget=tree.budget,
                       fx_snapshot=FxSnapshot({}, datetime(2026, 10, 15, tzinfo=timezone.utc)))
    plan = build_order_plan(tree, snapshot, {path: holdings}, {'X': D(576), 'Y': D(2)},
                            rules('X', 'Y'), funding=FundingInputs())

    expected_limit = D('179.999999999999999999999999999998')
    assert plan.money == plan.funding.spending_limits == {path: expected_limit}
    assert plan.funding.cash.balances == {path: {'rub': D('279.999999999999999999999999999998')}}
    assert plan.buys == (OrderIntent('Y', 'BUY', 89, 1, {path: D(89)}),)


def opposing_virtual_changes_plan():
    """A composite with opposing leaf changes and an unchanged total position."""
    tree = parent((leaf((0,), {'X': D(5)}, sell=True), leaf((1,), {'X': D(5)})))
    return build_order_plan(tree, destination({'X': D(10)}),
                            {(0,): {'X': D(10)}, (1,): {}}, {'X': D(1)}, rules('X'))


def test_opposing_virtual_changes_do_not_trade():
    """Equal account totals leave no trade delta despite opposite leaf changes."""
    plan = opposing_virtual_changes_plan()
    assert not plan.sells
    assert not plan.buys


def test_unassigned_sale_and_dust_are_separate_from_buy_only():
    """unassigned sale and dust are separate from buy only."""
    tree = parent((leaf((0,), {'Y': D(1)}),), unassigned={'X': D('23.5')})
    result = build_order_plan(tree, destination({'X': D('23.5')}), {(0,): {}},
                              {'X': D(1), 'Y': D(1)}, rules('X', 'Y', lot=10))
    assert result.sells[0].lots == 2
    assert result.sells[0].pieces == {(): D(20)}


@pytest.mark.parametrize('change', [{'limits_ready': False}, {'active_orders': ('active',)}])
def test_unready_defers_everything(change, caplog):
    """A blocked snapshot yields one readiness fact and no physical intentions."""
    caplog.set_level('INFO', logger='tinkoffBot')
    snapshot = replace(destination({'X': D(20)}), **change)
    args = (leaf(sell=True), snapshot, {(): {'X': D(20)}}, {'X': D(1)}, rules('X'))
    pure = build_order_plan(*args)
    assert not caplog.records
    facts = []
    result = consume_steps(order_plan.build_order_plan_steps(*args), facts.append)
    assert result == pure
    assert not result.sells and not result.buys
    assert facts == [SnapshotDeferred(
        'planning', snapshot.limits_ready, len(snapshot.active_orders), (('rub', D(100)),))]
    reporting.emit_diagnostic(facts[0])
    assert caplog.messages == [
        'Defer execution: active orders or unavailable/blocked limits; stage=planning '
        f'limits_ready={snapshot.limits_ready} active_orders={len(snapshot.active_orders)} '
        'available_cash={rub: 100.0}']
    assert caplog.records[0].levelname == 'INFO'


@pytest.mark.parametrize('snapshot, expected', [
    (destination(), True),
    (replace(destination(), limits_ready=False), False),
    (replace(destination(), active_orders=(ActiveOrder('id', 'X', 'NEW', 1, 0),)), False),
])
def test_ready_uses_shared_predicate_once(snapshot, expected, caplog, monkeypatch):
    """The facade reports and returns the single evaluation of the common predicate."""
    caplog.set_level('INFO', logger='tinkoffBot')
    assert order_plan.order_snapshot_ready(snapshot) is expected
    calls = []

    def predicate(value):
        calls.append(value)
        return not expected

    monkeypatch.setattr(order_plan, 'order_snapshot_ready', predicate)
    assert execution.ready_with_diagnostics(snapshot, stage='refresh') is not expected
    assert calls == [snapshot]
    if expected:
        assert caplog.messages == [
            'Defer execution: active orders or unavailable/blocked limits; '
            'stage=refresh limits_ready=True active_orders=0 available_cash={rub: 100.0}']
    else:
        assert not caplog.records


def test_readiness_formatting_does_not_rehash_currency_keys(caplog):
    """Defer with the original pair order even when a loaded key cannot be hashed again."""

    class Currency(str):
        """A currency with a hash initially usable for the loaded snapshot."""

        hashable = True

        def __hash__(self):
            assert self.hashable
            return super().__hash__()

    currency = Currency('rub')
    cash = {'cny': D(12), currency: D(100)}
    currency.hashable = False
    snapshot = replace(destination(), limits_ready=False, available_cash=cash)

    with caplog.at_level('INFO', logger='tinkoffBot'):
        assert not execution.ready_with_diagnostics(snapshot, stage='refresh')
    assert caplog.messages == [
        'Defer execution: active orders or unavailable/blocked limits; '
        'stage=refresh limits_ready=False active_orders=0 available_cash={cny: 12.0, rub: 100.0}']


@pytest.mark.parametrize('module, function, error_type', [
    (order_plan, '_sale_capacities', ValueError),
    (order_plan, '_sale_capacities', StopIteration),
    (purchase_plan, '_candidate', ValueError),
    (purchase_plan, '_candidate', StopIteration),
])
def test_sell_deferral_is_logged_before_later_calculation_fails(
        module, function, error_type, caplog, monkeypatch):
    """A failure in another UID or BUY cannot discard the earlier SELL diagnosis."""
    caplog.set_level('INFO', logger='tinkoffBot')
    diagnosis = 'Defer SELL UID A: currency or API/BESTPRICE unavailable'
    expected = error_type('later calculation failure')

    def fail(*args):
        if function == '_sale_capacities':
            assert args[2] == 'B'
        assert caplog.messages == [diagnosis]
        raise expected

    # A is unavailable and must be handled before B despite the input order.
    quantities = {'B': D(2), 'A': D(1)}
    monkeypatch.setattr(module, function, fail)
    native_generator_stop = error_type is StopIteration and module is order_plan
    raised_type = RuntimeError if native_generator_stop else error_type
    message = ('generator raised StopIteration' if native_generator_stop
               else 'later calculation failure')
    with pytest.raises(raised_type, match=message) as error:
        consume_steps(order_plan.build_order_plan_steps(
            leaf(target={'B': D(1)}, sell=True), destination(quantities),
            {(): quantities}, {'A': D(1), 'B': D(1)}, rules('B')),
            reporting.emit_diagnostic)
    if native_generator_stop:
        assert error.value.__cause__ is expected
        assert error.value.__context__ is expected
    else:
        assert error.value is expected
    assert caplog.messages == [diagnosis]


def test_funding_validation_follows_sell_and_empty_buy_deferrals(caplog, monkeypatch):
    """Invalid FX rules are rejected after the domestic preview reports its results."""
    caplog.set_level('INFO', logger='tinkoffBot')
    funding = FundingInputs(fx_rules={'cny-rub': replace(rules('cny-rub')['cny-rub'], lot=True)})
    expected = [
        'Defer SELL UID X: currency or API/BESTPRICE unavailable',
        'Defer purchases: no funded executable underweight lot',
    ]
    validate_rules = order_plan.validate_rules
    fx_checks = []

    def check_and_validate(observed):
        if observed == funding.fx_rules:
            fx_checks.append(observed)
            assert caplog.messages == expected
        return validate_rules(observed)

    monkeypatch.setattr(order_plan, 'validate_rules', check_and_validate)
    with pytest.raises(ValueError, match=r'trade rules\[cny-rub\]: invalid lot'):
        consume_steps(order_plan.build_order_plan_steps(
            leaf(sell=True), destination({'X': D(20)}), {(): {'X': D(20)}},
            {'X': D(1)}, {}, funding=funding), reporting.emit_diagnostic)
    assert fx_checks == [funding.fx_rules]
    assert caplog.messages == expected


def test_physical_calculations_use_only_loaded_inputs(monkeypatch):
    """Pure steps preserve ownership and defer reporting to the caller."""
    tree = parent((leaf((0,), {'Y': D(2)}),), unassigned={'X': D('3.5')})
    snapshot = replace(destination({'X': D('3.5')}),
                       fx_snapshot=FxSnapshot({}, datetime(2026, 10, 15, tzinfo=timezone.utc)))
    initial = {(0,): {}}
    marks = {'X': D(1), 'Y': D(1)}
    own = {**rules('X', lot=2), **rules('Y')}
    sell = OrderIntent('X', 'SELL', 1, 2, {(): D(2)})
    buy = OrderIntent('Y', 'BUY', 2, 1, {(0,): D(2)})

    def fail(*_args, **_kwargs):
        raise AssertionError('unexpected effect in physical calculation')

    with monkeypatch.context() as guard:
        guard.setattr('builtins.open', fail)
        guard.setattr('io.open', fail)
        guard.setattr('socket.socket.connect', fail)
        guard.setattr('logging.Logger._log', fail)
        ownership, money = order_plan.prepare_order_preview(tree, snapshot, initial, marks, own)
        steps = list(order_plan.iter_sale_steps(tree, snapshot, ownership, own))
        assert steps == [('X', sell, 'residual')]
        assert purchase_plan.calculate_purchase_intents(
            tree, snapshot, ownership, marks, own, money) == (buy,)
        assert not purchase_plan.calculate_purchase_intents(
            tree, snapshot, ownership, marks, own, {(0,): D(0)})
        assert order_plan.sale_intents(tree, snapshot, ownership, own) == (sell,)
        plan = build_order_plan(tree, snapshot, initial, marks, own, funding=FundingInputs())
        assert plan == order_plan.build_prepared_order_plan(
            tree, snapshot, marks, own, (ownership, money), funding=FundingInputs())
        assert plan.initial_sell_deltas(native=True) == {'X': D('3.5')}
    assert initial == {(0,): {}}
    assert ownership == {(0,): {}, (): {'X': D('3.5')}} and money == {(0,): D(100)}
    assert plan.sells == (sell,) and plan.buys == (buy,)
    assert plan.marks == marks and plan.marks is not marks
    assert plan.rules == own and plan.rules is not own
    assert plan.funding is not None and not plan.funding.exchanges


def test_all_targets_validated_before_unassigned_sale():
    """all targets validated before unassigned sale."""
    tree = parent((leaf((0,)), leaf((1,), {'X': D(0)})), unassigned={'Z': D(10)})
    with pytest.raises(ValueError, match='positive quantity'):
        build_order_plan(tree, destination({'Z': D(10)}), {(0,): {}, (1,): {}},
                         {'Z': D(1), 'X': D(1)}, rules('Z', 'X'))


def test_ownership_must_exactly_conserve_snapshot():
    """ownership must exactly conserve snapshot."""
    with pytest.raises(ValueError, match='ownership'):
        build_order_plan(leaf(), destination({'X': D(10)}), {(): {'X': D(9)}},
                         {'X': D(1)}, rules('X'))


@pytest.mark.parametrize('intent', [None, OrderIntent('', 'BUY', 1, 1, {(): D(1)}),
                                    OrderIntent('X', 'OTHER', 1, 1, {(): D(1)}),
                                    OrderIntent('X', 'BUY', True, 1, {(): D(1)}),
                                    OrderIntent('X', 'SELL', 1, 0, {(): D(1)}),
                                    OrderIntent('X', 'BUY', 1, 1, {}),
                                    OrderIntent('X', 'BUY', 1, 1, {(): D('.9')})])
def test_invalid_intent_rejected_before_boundary(intent):
    """invalid intent rejected before boundary."""
    with pytest.raises(ValueError):
        validate_intent(intent)


@pytest.mark.parametrize('change', [{'lot': 0}, {'lot': True}, {'currency': ''},
                                    {'api_trade_available': 1}, {'bestprice_order_available': None},
                                    {'buy_max_lots': True}, {'sell_max_lots': -1}])
def test_invalid_own_rules_rejected(change):
    """invalid own rules rejected."""
    with pytest.raises(ValueError, match='trade rules'):
        build_order_plan(leaf(), destination(), {(): {}}, {'X': D(1)},
                         {'X': replace(rules('X')['X'], **change)})


def test_missing_or_malformed_metadata_never_guessed():
    """missing or malformed metadata never guessed."""
    with pytest.raises(ValueError, match='TradeRules'):
        build_order_plan(leaf(), destination(), {(): {}}, {'X': D(1)}, {'X': None})
    with pytest.raises(ValueError, match='paths'):
        build_order_plan(leaf(), destination(), {(1,): {}}, {'X': D(1)}, rules('X'))
    with pytest.raises(ValueError, match='missing target'):
        build_order_plan(leaf(), destination(), {(): {}}, {}, rules('X'))
    with pytest.raises(ValueError, match='missing destination'):
        build_order_plan(leaf(), destination({'Z': D(1)}), {(): {'Z': D(1)}},
                         {'X': D(1)}, rules('X', 'Z'))
    with pytest.raises(ValueError, match='missing unassigned'):
        build_order_plan(parent((leaf((0,)),), unassigned={'Z': D(2)}),
                         destination({'Z': D(1)}), {(0,): {}, (): {'Z': D(1)}},
                         {'X': D(1), 'Z': D(1)}, rules('X', 'Z'))


def test_insufficient_owner_capacity_is_error():
    """insufficient owner capacity is error."""
    with pytest.raises(ValueError, match='ownership'):
        take_pieces(D(10), {(0,): D('7.5')})


@pytest.mark.parametrize('cap,free,expected', [(10, '9.9', 0), (0, '10', 0), (1, '20', 1)])
def test_sale_intersects_own_cap_and_free_physical_quantity(cap, free, expected, caplog):
    """A constrained sale reports one residual whether zero or some lots fit."""
    caplog.set_level('INFO', logger='tinkoffBot')
    snapshot = replace(destination({'X': D(20)}), available_quantities={'X': D(free)})
    facts = []
    result = consume_steps(order_plan.build_order_plan_steps(
        leaf(target={'Y': D(1)}, sell=True), snapshot,
        {(): {'X': D(20)}}, {'X': D(1), 'Y': D(1)},
        rules('X', 'Y', lot=10, sell=cap)), facts.append)
    assert sum(item.lots for item in result.sells) == expected
    assert result.sell_deltas == {'X': D(20)}
    assert not caplog.records
    assert facts == [SaleDeferred('X', 'residual'), PurchaseDeferred()]
    for fact in facts:
        reporting.emit_diagnostic(fact)
    assert caplog.messages == [
        'Defer SELL residual UID X: physical lot/ownership/own cap',
        'Defer purchases: no funded executable underweight lot']
    assert all(record.levelname == 'INFO' for record in caplog.records)


@pytest.mark.parametrize('rule', [None, replace(rules('X')['X'], bestprice_order_available=False)])
def test_unavailable_sale_metadata_defers(rule, caplog):
    """An unavailable sale logs once before the empty purchase queue."""
    caplog.set_level('INFO', logger='tinkoffBot')
    result = consume_steps(order_plan.build_order_plan_steps(
        leaf(sell=True), destination({'X': D(20)}),
        {(): {'X': D(20)}}, {'X': D(1)}, {'X': rule} if rule else {}),
        reporting.emit_diagnostic)
    assert not result.sells
    assert caplog.messages == [
        'Defer SELL UID X: currency or API/BESTPRICE unavailable',
        'Defer purchases: no funded executable underweight lot']
    assert all(record.levelname == 'INFO' for record in caplog.records)


def test_zero_position_mark_is_allowed_but_nonzero_requires_positive_mark():
    """zero position mark is allowed but nonzero requires positive mark."""
    result = build_order_plan(leaf(target={'X': D(0), 'Y': D(1)}), destination({'X': D(0)}),
                              {(): {'X': D(0)}}, {'X': D(0), 'Y': D(1)}, rules('X', 'Y'))
    assert [intent.uid for intent in result.buys] == ['Y']
    with pytest.raises(ValueError, match='positive mark'):
        build_order_plan(leaf(), destination(), {(): {}}, {'X': D(0)}, rules('X'))


def test_unconverted_native_currency_sale_defers():
    """unconverted native currency sale defers."""
    result = build_order_plan(leaf(target={'Y': D(1)}, sell=True),
                              destination({'X': D(10)}), {(): {'X': D(10)}},
                              {'X': D(1), 'Y': D(1)}, rules('X', 'Y', currency='usd'))
    assert not result.sells and not result.buys


def test_seller_contribution_uses_its_delta_before_other_holdings():
    """seller contribution uses its delta before other holdings."""
    tree = parent((leaf((0,), {'X': D(99)}, sell=True),
                   leaf((1,), {'X': D(0), 'Y': D(1)}, sell=True)))
    result = build_order_plan(tree, destination({'X': D(109)}),
                              {(0,): {'X': D(100)}, (1,): {'X': D(9)}},
                              {'X': D(1), 'Y': D(1)}, rules('X', 'Y', lot=10))
    assert result.sells[0].pieces == {(0,): D(1), (1,): D(9)}


def test_nearest_sale_rounding_uses_only_permitted_owner_residual():
    """A fractional target may round SELL up within the selling owner's holdings."""
    result = build_order_plan(leaf(target={'X': D('.4'), 'Y': D(1)}, sell=True),
                              destination({'X': D(10)}), {(): {'X': D(10)}},
                              {'X': D(1), 'Y': D(1)}, rules('X', 'Y', lot=10))
    assert result.sells[0].lots == 1
    assert result.sells[0].pieces == {(): D(10)}


def test_nonzero_current_position_requires_positive_mark():
    """A removed position still needs a usable valuation before any sale."""
    with pytest.raises(ValueError, match='positive mark required for destination'):
        build_order_plan(leaf(), destination({'Z': D(1)}), {(): {'Z': D(1)}},
                         {'X': D(1), 'Z': D(0)}, rules('X', 'Z'))


def test_fee_paid_from_reserve_does_not_hold_floor_again():
    """A pure second calculation admits 450 after a 450+5 debit from 1000."""
    tree = leaf(target={'A': D(1), 'B': D(1)}, budget='1000', floor='100')
    own = {uid: replace(rule, buy_money_amount=D(545))
           for uid, rule in rules('A', 'B').items()}
    result = build_order_plan(tree, destination({'A': D(1)}, cash='545'),
                              {(): {'A': D(1)}}, {'A': D(450), 'B': D(450)}, own)
    assert [(item.uid, item.lots) for item in result.buys] == [('B', 1)]
    assert result.money == {(): D(450)}


@pytest.mark.parametrize('cash,cap,expected', [
    ('449', '545', 0), ('545', '449', 0), ('455', '455', 1)])
def test_floor_fix_keeps_real_cash_and_own_money_caps(cash, cap, expected):
    """Removing the repeated floor cannot manufacture available money."""
    tree = leaf(target={'X': D(1)}, budget='500', floor='50')
    result = build_order_plan(tree, destination(cash=cash), {(): {}}, {'X': D(450)},
                              {'X': replace(rules('X')['X'], buy_money_amount=D(cap))})
    assert sum(item.lots for item in result.buys) == expected


@pytest.mark.parametrize('rub_buy_lots,rub_buy_money,assigned,unassigned', [
    (1, (70, 90), 45, 50), (0, (70, 90), 0, 140), (1, (0, 0), 0, 140),
])
def test_initial_rub_pools_use_maximum_applicable_cap(
        rub_buy_lots, rub_buy_money, assigned, unassigned):
    """Only executable RUB rules cap the preview, leaving the rest unassigned."""
    tree = parent((leaf((0,), {'A': D(1)}), leaf((1,), {'B': D(1)})))
    snapshot = destination(cash='140')
    own = {
        'A': replace(rules('A', buy=rub_buy_lots)['A'], buy_money_amount=D(rub_buy_money[0])),
        'B': replace(rules('B', buy=rub_buy_lots)['B'], buy_money_amount=D(rub_buy_money[1])),
        'C': rules('C', currency='cny')['C'],
        'D': replace(rules('D')['D'], api_trade_available=False),
        'E': replace(rules('E')['E'], bestprice_order_available=False),
    }
    limits = {(0,): D(100), (1,): D(100)}
    pools = initial_rub_cash_pools(snapshot, own, limits)
    result = build_order_plan(tree, snapshot, {(0,): {}, (1,): {}},
                              {'A': D(40), 'B': D(40)}, own)

    assert result.money == dict.fromkeys(limits, D(assigned))
    assert pools.balances == {path: {'rub': value} for path, value in result.money.items()}
    assert not pools.protected
    assert pools.unassigned_cash(snapshot.available_cash) == {'rub': D(unassigned)}
    assert pools.total('rub') + D(unassigned) == snapshot.available_cash['rub']
    assert [order.uid for order in result.buys] == (['A', 'B'] if assigned else [])
