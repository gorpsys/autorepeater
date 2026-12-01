"""Initial RUB and native cash allocation at the order planner boundary."""
from dataclasses import replace
from decimal import Decimal as D
from test.test_fx_funding import funding, market
from test.test_order_plan import destination, leaf, parent, rules

from autorepeater.cash_pools import CashPools, initial_rub_cash_pools
from autorepeater.fx_funding import FundingInputs
from autorepeater.order_plan import build_order_plan
from autorepeater.strategy_plan import exact_sum


def test_initial_rub_and_native_pools_allocate_the_same_exact_owner_shares():
    """Equivalent ceilings and excess policies preserve the same owner amounts and residual."""
    tree = parent(tuple(leaf((index,)) for index in range(3)))
    available = {'rub': D(1)}
    snapshot = replace(destination(), available_cash=available, fx_snapshot=market())
    ownership = {(2,): {}, (0,): {}, (1,): {}}
    own = rules('X')
    result = build_order_plan(tree, snapshot, ownership, {'X': D(1)}, own,
                              funding=FundingInputs())
    rub = initial_rub_cash_pools(snapshot, own, dict.fromkeys(ownership, D(100)))
    native = result.funding.cash

    ordinary_share = D('.3333333333333333333333333333')
    assert result.money == {(0,): D('.3333333333333333333333333334'),
                            (1,): ordinary_share, (2,): ordinary_share}
    assert all(amount == 0 for amount in native.protected.values())
    assert CashPools(native.balances) == rub
    assert native.unassigned_cash(available) == rub.unassigned_cash(available) == {'rub': D(0)}
    assert native.total('rub') == rub.total('rub') == D(1)


def test_initial_excess_is_protected_only_in_automatically_assigned_native_pools():
    """Both planners assign 100 RUB from 120 RUB and preserve the excess by their policies."""
    available = {'rub': D(120)}
    result = funding(leaf(), cash=available, own=rules('X'), prices={'X': D(10)})
    rub = initial_rub_cash_pools(result.snapshot, result.rules, result.funding.spending_limits)
    native = result.funding.cash

    assert result.money == {(): D(100)}
    assert rub.balances == native.balances == {(): {'rub': D(100)}}
    assert not rub.protected and native.protected == {'rub': D(20)}
    assert rub.unassigned_cash(available) == {'rub': D(20)}
    assert native.unassigned_cash(available) == {'rub': D(0)}


def test_initial_native_cash_uses_currency_preferences_as_weights_and_caps():
    """Equal owner headrooms give the scarce currency to the leaves in a 90:10 ratio."""
    tree = parent((leaf((0,), {'A': D(1)}, budget='1200'),
                   leaf((1,), {'B': D(1)}, budget='1200')))
    available = {'cny': D(50)}
    result = funding(tree, cash=available, own=rules('A', 'B', currency='cny'),
                     prices={'A': D(1080), 'B': D(120)}, inputs=FundingInputs()).funding

    assert result.cash == CashPools({(0,): {'cny': D(45)}, (1,): {'cny': D(5)}}, {'cny': D(0)})
    assert result.cash.unassigned_cash(available) == {'cny': D(0)}


def test_nested_composite_cash_keeps_unallocated_budgets_at_both_levels():
    """Parent floors reflect each unallocated budget without reducing leaf headroom again."""
    inner = replace(parent((leaf((0, 0), {'R': D(1)}, budget='350', floor='35'),
                            leaf((0, 1), {'R': D(1)}, budget='200', floor='20'))),
                    path=(0,), budget=D(600), cash_floor=D(105))
    tree = replace(parent((inner, leaf((1,), {'R': D(1)}, budget='300', floor='30'))),
                   budget=D(1000), cash_floor=D(235))
    available = {'rub': D(1000)}
    result = funding(tree, cash=available, own=rules('R'), prices={'R': D(100)}).funding

    assert result.spending_limits == {(0, 0): D(315), (0, 1): D(180), (1,): D(270)}
    assert result.cash.balances == {(0, 0): {'rub': D(350)}, (0, 1): {'rub': D(200)},
                                    (1,): {'rub': D(300)}}
    assert result.cash.protected == {'rub': D(150)}
    assert result.cash.unassigned_cash(available) == {'rub': D(0)}


def test_overweight_leaf_does_not_reduce_another_leaf_initial_cash_headroom():
    """An unchanged parent floor does not override the individual leaf headrooms."""
    tree = replace(parent((leaf((0,), {'A': D(1)}, budget='600'),
                           leaf((1,), {'B': D(1)}, budget='300'))),
                   budget=D(1000), cash_floor=D(100))
    snapshot = replace(destination({'A': D(1)}, cash='200'), budget=tree.budget,
                       fx_snapshot=market())
    result = build_order_plan(tree, snapshot, {(0,): {'A': D(1)}, (1,): {}},
                              {'A': D(800), 'B': D(200)}, rules('A', 'B'),
                              funding=FundingInputs()).funding

    assert result.spending_limits == {(0,): D(0), (1,): D(300)}
    assert result.cash == CashPools({(0,): {'rub': D(0)}, (1,): {'rub': D(200)}}, {'rub': D(0)})
    assert len(result.purchases) == 1
    assert result.purchases[0].intent.pieces == {(1,): D(1)}


def test_explicit_funding_cash_preserves_protection_and_unassigned_native_cash():
    """A funded order cannot spend protected or unassigned cash from the physical account."""
    cash = CashPools({(): {'rub': D(40), 'cny': D(1)}}, {'rub': D(50), 'cny': D(2)})
    available = {'rub': D(100), 'cny': D(5)}
    result = funding(cash=available, prices={'C': D(60)}, own=rules('C', currency='cny'),
                     inputs=FundingInputs(cash=cash)).funding

    assert result.cash is cash
    assert result.projected_cash == cash
    assert result.demands and not result.purchases
    unassigned = result.cash.unassigned_cash(available)
    assert unassigned == {'rub': D(10), 'cny': D(2)}
    for currency, amount in available.items():
        assert exact_sum((cash.amount((), currency), cash.protected[currency],
                          unassigned[currency])) == amount
