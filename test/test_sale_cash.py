"""Pure cash reconciliation after confirmed sales."""
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from test.test_fx_funding import NOW, funding, market
from test.test_order_plan import destination, leaf, parent, rules
from unittest.mock import patch

import pytest

from autorepeater import cash_pools
from autorepeater import execution_market as market_module
from autorepeater.cash_pools import CashPools, CashProceeds
from autorepeater.fx import FxSnapshot
from autorepeater.fx_data import FxPair, FxQuote
from autorepeater.purchase_plan import calculate_purchase_intents
from autorepeater.strategy_plan import difference, exact_sum


def _sale_credit_tree():
    return parent((leaf((0,)), leaf((1,))), unassigned={'common': D(1)})


def _reconcile_rub_or_native(tree, initial, available, limits, sales, rub_cap):
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    if rub_cap is None:
        return cash_pools.reconcile_sale_cash(tree, initial, available, limits, None, sales)
    return cash_pools.reconcile_rub_sale_cash(
        tree, initial, available, limits, sales, rub_cap=rub_cap)


def _assert_sale_credit_amounts(result, origins):
    for index, pieces in enumerate(origins):
        (origin,) = pieces
        credited = exact_sum(value for (sale, source, _, _), value in result.sale_credits.items()
                             if (sale, source) == (index, origin))
        assert exact_sum((credited, result.tails.get((index, origin, 'rub'), D(0)))) == D(100)


def test_rub_buy_preview_consumes_only_cash_available_after_protection():
    """The caller provides spendable RUB to the lot planner when a pool has protected cash."""
    money = {(): D(70)}
    pools = CashPools({(): {'rub': money[()]}}, {'rub': D(20)})
    spendable = difference(D(65), pools.protected['rub'])
    snapshot = destination(cash=str(spendable))

    assert not calculate_purchase_intents(
        leaf(target={'R': D(1)}), snapshot, {(): {}}, {'R': D(60)}, rules('R'), money)


@pytest.mark.parametrize('cash_limit,reverse,rub_expected,native_expected', [
    (90, False, (60, 30), (45, 45)),
    (90, True, (45, 45), (90, 0)),
    (200, False, (100, 50), (100, 50)),
    (200, True, (100, 100), (100, 100)),
])
def test_rub_and_native_sale_credits_apply_the_same_cash_limit_at_different_times(
        cash_limit, reverse, rub_expected, native_expected):
    """Compare the sequential credit policies at equal availability and zero reserve."""
    tree = _sale_credit_tree()
    starting = CashPools({(0,): {}, (1,): {}})
    limits = {(0,): D(100), (1,): D(100)}
    origins = ({(): D(1)}, {(0,): D(1)})
    if reverse:
        origins = tuple(reversed(origins))
    proceeds = [CashProceeds(pieces, {'rub': D(100)}, 'rub') for pieces in origins]
    available = {'rub': D(cash_limit)}
    rub = cash_pools.reconcile_rub_sale_cash(
        tree, starting, available, limits, proceeds, rub_cap=D(cash_limit))
    native = cash_pools.reconcile_sale_cash(tree, starting, available, limits, None, proceeds)

    for result, expected in [(rub, rub_expected), (native, native_expected)]:
        assert tuple(result.pools.amount(path, 'rub') for path in limits) == tuple(map(D, expected))
        assert not result.unknown_restricted and not result.shared_cash and result.has_new_credit
        assert result.unassigned == {'rub': D(cash_limit - sum(expected))}
        for path in limits:
            assert result.pools.amount(path, 'rub') == exact_sum(
                value for (_, _, recipient, _), value in result.sale_credits.items()
                if recipient == path)
        _assert_sale_credit_amounts(result, origins)
    if cash_limit == 200:
        assert rub == native


@pytest.mark.parametrize('cash,native_cny', [
    ({}, 5), ({'cny': D(0)}, 0), ({'rub': D(0)}, 5), ({'cny': D(6)}, 3),
])
def test_shared_sale_cash_depends_on_the_expected_currency(cash, native_cny):
    """Only an unknown expected amount permits use of that currency's free cash."""
    tree = _sale_credit_tree()
    starting = {(0,): {}, (1,): {}}
    proceeds = [CashProceeds({(): D(1)}, cash, 'cny')]
    available = {'rub': D(20), 'cny': D(10)}
    limits = dict.fromkeys(starting, D(100))
    rub = cash_pools.reconcile_rub_sale_cash(
        tree, CashPools(starting), available, limits, proceeds, rub_cap=D(20))
    native = cash_pools.reconcile_sale_cash(
        tree, CashPools(starting), available, limits, market(cny_rate='10'), proceeds)

    assert rub.pools == CashPools(starting)
    assert not rub.sale_credits and not rub.tails and not rub.shared_cash
    assert rub.unassigned == available
    assert not rub.unknown_restricted and not native.unknown_restricted
    for path in starting:
        assert native.pools.amount(path, 'rub') == 0
        assert native.pools.amount(path, 'cny') == D(native_cny)


def test_native_reconciles_a_smaller_snapshot_above_protected():
    """Preserve protected and proportionally reduce only the affected currency."""
    initial = CashPools({(0,): {'rub': D(60)}, (1,): {'rub': D(20)}}, {'rub': D(20)})
    sales = [CashProceeds({(): D(1)}, {'rub': D(0)}, 'rub')]
    result = cash_pools.reconcile_sale_cash(
        _sale_credit_tree(), initial, {'rub': D(60)}, {(0,): D(100), (1,): D(100)}, market(), sales)
    assert result.pools == CashPools(
        {(0,): {'rub': D(30)}, (1,): {'rub': D(10)}}, {'rub': D(20)})
    assert result.accepted and result.unassigned == {'rub': D(0)}
    assert not result.sale_credits and not result.tails and not result.shared_cash


def test_zero_rub_cap_keeps_rub_proof_as_a_tail_without_crediting_foreign_cash():
    """The RUB entry point still applies its policy when the cap is zero."""
    available = {'rub': D(40), 'cny': D(6)}
    sale = CashProceeds({(): D(1)}, available, 'cny')

    result = cash_pools.reconcile_rub_sale_cash(
        leaf(), CashPools({(): {}}), available, {(): D(100)}, [sale], rub_cap=D(0))

    assert result.pools == CashPools({(): {}})
    assert result.unassigned == available
    assert result.tails == {(0, (), 'rub'): D(40)}
    assert not result.has_new_credit


@pytest.mark.parametrize('available,cap,initial_a,limit_a,expected', [
    (40, 100, 60, 100, (15, 5)),
    (60, 100, 60, 100, (30, 10)),
    (100, 40, 60, 100, (30, 10)),
    (100, 70, 80, 10, (10, 20)),
    (60, 30, 80, 10, (10, 20)),
])
def test_rub_reconciles_once_with_leaf_caps_and_cash_after_protected(
        available, cap, initial_a, limit_a, expected):
    """A leaf cap and the physical/cap intersection limit the old assignments together."""
    initial = CashPools({(0,): {'rub': D(initial_a)}, (1,): {'rub': D(20)}}, {'rub': D(20)})
    limits = {(0,): D(limit_a), (1,): D(100)}
    sales = [CashProceeds({(): D(1)}, {'rub': D(0)}, 'rub')]
    result = cash_pools.reconcile_rub_sale_cash(
        _sale_credit_tree(), initial, {'rub': D(available)}, limits, sales, rub_cap=D(cap))
    assert result.pools == CashPools(
        {path: {'rub': D(value)} for path, value in zip(limits, expected)}, initial.protected)
    assert result.unassigned == {'rub': D(available - 20 - sum(expected))}
    assert not result.has_new_credit


def test_native_reconciles_each_currency_independently():
    """A CNY shortage preserves all assigned RUB and the CNY reserve."""
    initial = CashPools({(1,): {'cny': D(2), 'rub': D(20)}, (0,): {'rub': D(60), 'cny': D(6)}},
                        {'cny': D(2)})
    result = cash_pools.reconcile_sale_cash(
        _sale_credit_tree(), initial, {'rub': D(80), 'cny': D(6)},
        {(0,): D(200), (1,): D(100)}, market(cny_rate='10'),
        [CashProceeds({(): D(1)}, {'rub': D(0)}, 'rub')])
    assert result.pools == CashPools(
        {(0,): {'rub': D(60), 'cny': D(3)}, (1,): {'rub': D(20), 'cny': D(1)}}, initial.protected)
    assert result.unassigned == {'rub': D(0), 'cny': D(0)}


@pytest.mark.parametrize('rub_cap,foreign', [(D(100), {}), (None, {'cny': D(1)})])
def test_missing_physical_protected_cash_defers_reconciliation(rub_cap, foreign):
    """A missing protected currency prevents any credit and preserves the original balances."""
    initial = CashPools({(0,): {'rub': D(5)}, (1,): {}}, {'cny': D(2)})
    limits = {(0,): D(100), (1,): D(100)}
    result = _reconcile_rub_or_native(
        _sale_credit_tree(), initial, {'rub': D(200), **foreign}, limits,
        [CashProceeds({(): D(1)}, {'rub': D(100)}, 'rub')], rub_cap)
    assert not result.accepted and not result.has_new_credit
    assert result.pools == initial
    assert result.unassigned is None
    assert not result.tails and not result.unknown_restricted


def test_equivalent_sale_credits_keep_source_tails_and_unknown_currency():
    """Compare all common fields for a shared sub-tree and an isolated owner."""
    first, second, isolated = (0, 0), (0, 1), (1,)
    nested = replace(parent((leaf(first), leaf(second)), redistribute=True), path=(0,))
    tree = parent((nested, leaf(isolated)), unassigned={'common': D(1)})
    limits = {first: D(100), second: D(50), isolated: D(30)}
    initial = CashPools(
        {first: {'rub': D(20)}, second: {'rub': D(10)}, isolated: {'rub': D(10)}}, {'rub': D(5)})
    available = {'rub': D(135)}
    sales = [
        CashProceeds({isolated: D(1), first: D(2)}, {'rub': D(90)}, 'rub'),
        CashProceeds({(): D(1)}, None, 'rub'),
        CashProceeds({isolated: D(1)}, {'rub': D(0)}, 'cny'),
    ]
    rub = cash_pools.reconcile_rub_sale_cash(
        tree, initial, available, limits, sales, rub_cap=D(130))
    native = cash_pools.reconcile_sale_cash(tree, initial, available, limits, None, sales)
    assert rub == native
    assert native.accepted and native.unassigned == {'rub': D(10)}
    assert native.sale_credits == {(0, first, first, 'rub'): D(40),
                                   (0, first, second, 'rub'): D(20),
                                   (0, isolated, isolated, 'rub'): D(20)}
    assert native.tails == {(0, isolated, 'rub'): D(10)}
    assert not native.shared_cash and native.unknown_restricted == ((2, 'cny'),)
    assert native.pools.protected == initial.protected
    assert rub.pools == CashPools(
        {first: {'rub': D(60)}, second: {'rub': D(30)}, isolated: {'rub': D(30)}},
        initial.protected)


@pytest.mark.parametrize('rub_cap,expected,tails', [
    (None, (30, 0), {(0, (1,), 'rub'): D(30)}),
    (D(30), (15, 15), {(0, (0,), 'rub'): D(15), (0, (1,), 'rub'): D(15)}),
])
def test_one_sale_with_two_restricted_shares_keeps_distinct_tails(rub_cap, expected, tails):
    """Original paths, rather than the sale as a whole, determine the distribution."""
    starting = CashPools({(0,): {}, (1,): {}})
    limits = {(0,): D(60), (1,): D(60)}
    sales = [CashProceeds({(1,): D(1), (0,): D(1)}, {'rub': D(60)}, 'rub')]
    result = _reconcile_rub_or_native(
        _sale_credit_tree(), starting, {'rub': D(30)}, limits, sales, rub_cap)
    assert tuple(result.pools.amount(path, 'rub') for path in limits) == tuple(map(D, expected))
    assert result.tails == tails
    assert result.sale_credits == {(0, path, path, 'rub'): D(amount)
                                   for path, amount in zip(limits, expected) if amount}


@pytest.mark.parametrize('sale_count,recipient_count', [(1, 5), (5, 1)])
def test_final_rub_credit_split_preserves_original_caps_near_rounding(sale_count, recipient_count):
    """Both recipient and origin adjustments are bounded by their preliminary credits."""
    total = D('7.499999999999999999999999997')
    tree = parent(tuple(leaf((index,)) for index in range(recipient_count)),
                  unassigned={'common': D(1)})
    limits = {(index,): D('7.5') / recipient_count for index in range(recipient_count)}
    initial = CashPools({path: {} for path in limits})
    sales = [CashProceeds({(): D(1)}, {'rub': D('7.5') / sale_count}, 'rub')] * sale_count
    result = cash_pools.reconcile_rub_sale_cash(
        tree, initial, {'rub': D('7.5')}, limits, sales, rub_cap=total)
    assert len(result.sale_credits) == 5
    assert all(D(0) <= part <= D('1.5') for part in result.sale_credits.values())
    assert exact_sum(result.sale_credits.values()) == result.pools.total('rub') == total
    assert all(part > 0 for part in result.tails.values())
    assert exact_sum(result.tails.values()) == result.unassigned['rub'] == D('3e-27')


@pytest.mark.parametrize('known,rub_cap', [(D(0), None), (D(15), None), (D(15), D(100))])
def test_common_rub_residual_is_separate_from_confirmed_credit(known, rub_cap):
    """An explicit zero adds no credit, while a separate unknown sale permits residual use."""
    limits = {(0,): D(100), (1,): D(50)}
    initial = CashPools({path: {'rub': value} for path, value in [((0,), D(20)), ((1,), D(10))]},
                        {'rub': D(10)})
    sales = [CashProceeds({(): D(1)}, {}, 'rub'),
             CashProceeds({(): D(1)}, {'rub': known}, 'rub')]
    result = _reconcile_rub_or_native(
        _sale_credit_tree(), initial, {'rub': D(100)}, limits, sales, rub_cap)
    assert result.pools == CashPools(
        {(0,): {'rub': D(60)}, (1,): {'rub': D(30)}}, initial.protected)
    assert result.unassigned == {'rub': D(0)}
    assert result.has_new_credit and not result.tails and not result.unknown_restricted
    expected_credit = {(1, (), (0,), 'rub'): D(10), (1, (), (1,), 'rub'): D(5)} if known else {}
    assert result.sale_credits == expected_credit
    for path, increase in [((0,), D(40)), ((1,), D(20))]:
        granted = result.shared_cash[path, 'rub']
        credited = expected_credit.get((1, (), path, 'rub'), D(0))
        assert exact_sum((credited, granted)) == increase
        assert exact_sum((initial.amount(path, 'rub'), credited, granted)) == (
            result.pools.amount(path, 'rub'))


@pytest.mark.parametrize('scoped', [None, {}, {'rub': D(0)}, {'cny': D(1)}])
def test_residual_currency_order_and_full_pass_permissions(scoped):
    """Any local sale blocks the residual in every currency, regardless of its facts."""
    tree = _sale_credit_tree()
    limits = {(0,): D(60), (1,): D(30)}
    initial = CashPools({path: {} for path in limits})
    sales = [CashProceeds({(): D(1)}, None, 'cny'), CashProceeds({(): D(1)}, None, 'rub')]
    available = {'rub': D(30), 'cny': D(8)}
    if scoped is not None:
        sales.append(CashProceeds({(0,): D(1)}, scoped, 'cny'))
    result = cash_pools.reconcile_sale_cash(
        tree, initial, available, limits, market(cny_rate='10'), sales)
    if scoped is None:
        assert result.shared_cash == {
            ((0,), 'rub'): D(20), ((1,), 'rub'): D(10), ((0,), 'cny'): D(4), ((1,), 'cny'): D(2)}
        assert result.unassigned == {'rub': D(0), 'cny': D(2)}
        assert not result.unknown_restricted and not result.sale_credits
    else:
        assert not result.shared_cash
        if 'cny' in scoped:
            assert not result.unknown_restricted
            assert result.sale_credits == {(2, (0,), (0,), 'cny'): D(1)}
        else:
            assert result.unknown_restricted == ((2, 'cny'),)
            assert result.unassigned == available


def test_separate_local_origins_are_not_a_shared_sale_when_one_has_no_headroom():
    """Permission to grant a residual still requires each origin to authorize every leaf."""
    limits = {(0,): D(100), (1,): D(0)}
    initial = CashPools({path: {} for path in limits})
    sales = [CashProceeds({(0,): D(1), (1,): D(1)}, {}, 'rub')]
    result = cash_pools.reconcile_sale_cash(
        _sale_credit_tree(), initial, {'rub': D(90)}, limits, None, sales)
    assert not result.has_new_credit
    assert result.unknown_restricted == ((0, 'rub'),)


def test_known_cash_credits_respect_fact_currency_order_and_recompute_residual_capacity():
    """Only actual credits consume the capacity offered to an unknown subsequent currency."""
    initial = CashPools({(): {}})
    available = {'rub': D(40), 'cny': D(10)}
    limits = {(): D(100)}
    fx = market(cny_rate='10')
    sales = [CashProceeds({(): D(1)}, {'rub': D(100)}, 'rub'),
             CashProceeds({(): D(1)}, {}, 'cny')]
    result = cash_pools.reconcile_sale_cash(leaf(), initial, available, limits, fx, sales)
    assert result.pools == CashPools({(): {'rub': D(40), 'cny': D(6)}})
    assert result.sale_credits == {(0, (), (), 'rub'): D(40)}
    assert result.tails == {(0, (), 'rub'): D(60)}
    assert result.shared_cash == {((), 'cny'): D(6)}

    proven = [CashProceeds({(): D(1)}, {'cny': D(10), 'rub': D(40)}, 'cny')]
    native = cash_pools.reconcile_sale_cash(leaf(), initial, available, limits, fx, proven)
    rub = cash_pools.reconcile_rub_sale_cash(
        leaf(), initial, available, limits, proven, rub_cap=D(40))
    assert native.pools == CashPools({(): {'cny': D(10)}})
    assert native.sale_credits == {(0, (), (), 'cny'): D(10)}
    assert native.tails == {(0, (), 'rub'): D(40)}
    assert rub.pools == CashPools({(): {'rub': D(40)}})
    assert rub.sale_credits == {(0, (), (), 'rub'): D(40)}
    assert not rub.tails


def test_reconciliation_uses_original_fx_and_requires_rates_for_allocated_currencies():
    """Existing foreign money consumes headroom at the pass's original quote."""
    initial = CashPools({(): {'cny': D(4)}})
    available = {'rub': D(100), 'cny': D(4)}
    sales = [CashProceeds({(): D(1)}, {'rub': D(100)}, 'rub')]
    limits = {(): D(100)}
    with pytest.raises(ValueError, match='missing FX valuation rate'):
        cash_pools.reconcile_sale_cash(
            leaf(), initial, available, limits, FxSnapshot({}, NOW), sales)
    result = cash_pools.reconcile_sale_cash(
        leaf(), initial, available, limits, market(cny_rate='10'), sales)
    assert result.pools == CashPools({(): {'cny': D(4), 'rub': D(60)}})
    assert result.sale_credits == {(0, (), (), 'rub'): D(60)}
    assert result.unassigned == {'rub': D(40), 'cny': D(0)}


@pytest.mark.parametrize('available', [{'rub': D(30)}, {'rub': D(30), 'cny': D(0)}])
def test_unavailable_proof_currency_becomes_a_tail_without_needing_its_rate(available):
    """A currency with zero spendable units cannot consume any RUB headroom."""
    sale = CashProceeds({(): D(1)}, {'cny': D(6), 'rub': D(30)}, 'rub')

    result = cash_pools.reconcile_sale_cash(
        leaf(), CashPools({(): {}}), available, {(): D(100)}, FxSnapshot({}, NOW), [sale])

    assert result.pools == CashPools({(): {'rub': D(30)}})
    assert result.sale_credits == {(0, (), (), 'rub'): D(30)}
    assert result.tails == {(0, (), 'cny'): D(6)}


@pytest.mark.parametrize('cash', [{'cny': D(6)}, {}])
def test_sale_cash_needs_no_rate_when_no_owner_has_headroom(cash):
    """Available CNY stays unassigned when no owner can take a credit."""
    sale = CashProceeds({(): D(1)}, cash, 'cny')

    result = cash_pools.reconcile_sale_cash(
        leaf(), CashPools({(): {}}), {'cny': D(6)}, {(): D(0)}, FxSnapshot({}, NOW), [sale])

    assert result.pools == CashPools({(): {}})
    assert result.unassigned == {'cny': D(6)}
    assert not result.sale_credits
    assert not result.shared_cash
    assert result.tails == ({(0, (), 'cny'): D(6)} if cash else {})


@pytest.mark.parametrize('rub_cap', [None, D(100)])
def test_retry_recomputes_the_exact_sale_queue_from_unchanged_pools(rub_cap):
    """Replaying or extending the input queue preserves each sale's identity."""
    limits = {(0,): D(100), (1,): D(100)}
    initial = CashPools({path: {} for path in limits})
    earlier = CashProceeds({(0,): D(1)}, {'rub': D(40)}, 'rub')
    later = CashProceeds({(0,): D(1)}, {'rub': D(20)}, 'rub')

    def run(amount, queue):
        return _reconcile_rub_or_native(
            _sale_credit_tree(), initial, {'rub': D(amount)}, limits, queue, rub_cap)

    first = run(40, [earlier])
    retry = run(80, [earlier])
    extended = run(80, [earlier, later])
    assert first.pools == retry.pools == CashPools({(0,): {'rub': D(40)}, (1,): {}})
    assert first.sale_credits == retry.sale_credits == {(0, (0,), (0,), 'rub'): D(40)}
    assert extended.sale_credits == {**retry.sale_credits, (1, (0,), (0,), 'rub'): D(20)}
    assert extended.pools.amount((0,), 'rub') == D(60)
    assert initial.balances == {(0,): {}, (1,): {}}


@pytest.mark.parametrize('rub_cap', [None, D(1)])
def test_equal_credit_weights_keep_the_residual_on_the_first_occurrence(rub_cap):
    """Changing insertion order neither redirects a proven share nor changes its remainder."""
    paths = ((0,), (1,), (2,))
    tree = parent(tuple(leaf(path) for path in paths))
    limits = dict.fromkeys(paths, D(100))
    initial = CashPools({path: {} for path in paths})

    def run(origins):
        return _reconcile_rub_or_native(
            tree, initial, {'rub': D(1)}, limits,
            [CashProceeds(dict.fromkeys(origins, D(1)), {'rub': D(1)}, 'rub')], rub_cap)

    result = run(paths)
    assert result == run(reversed(paths))
    thirds = (D('0.3333333333333333333333333334'), D('0.3333333333333333333333333333'))
    assert result.sale_credits == {(0, path, path, 'rub'): thirds[int(path != (0,))]
                                   for path in paths}


def test_native_planning_copy_preserves_exact_currency_caps_after_reordering():
    """A fresh conversion only protects the excess in the copy used for purchases."""
    total = D('7.499999999999999999999999997')
    codes = ('cny', 'eur', 'jpy', 'rub', 'usd')
    fx = FxSnapshot({
        code: FxQuote(FxPair(code + '-rub', code, 'rub', D(1), 1, True, True, True),
                      D(1), D(1), NOW, NOW) for code in codes if code != 'rub'
    }, NOW)
    plan = replace(funding(), strategy=leaf(budget=str(total)))

    def run(currencies):
        cash = CashPools({(): dict.fromkeys(currencies, D('1.5'))})
        ledger = market_module._Ledger(cash, {(): {}}, {(): total})  # pylint: disable=protected-access
        copied = market_module._planning_cash(plan, ledger, {}, fx)  # pylint: disable=protected-access
        assert ledger.cash == cash
        return copied

    copy = run(codes)
    assert copy == run(reversed(codes))
    for currency in codes:
        assert D(0) <= copy.amount((), currency) <= D('1.5')
        assert copy.total(currency) == D('1.5')
    assert exact_sum(copy.balances[()].values()) <= total


def test_native_planning_copy_rounds_repeating_allowance_down():
    """A two-RUB allowance at three RUB per CNY retains the residual as protected cash."""
    plan = replace(funding(), strategy=leaf(budget='2'))
    cash = CashPools({(): {'cny': D(1)}})
    ledger = market_module._Ledger(cash, {(): {}}, {(): D(2)})  # pylint: disable=protected-access
    copy = market_module._planning_cash(  # pylint: disable=protected-access
        plan, ledger, {}, market(cny_rate='3'))

    assert copy.amount((), 'cny') == D('0.6666666666666666666666666666')
    assert copy.protected == {'cny': D('0.3333333333333333333333333334')}
    assert copy.total('cny') == D(1)
    assert ledger.cash is cash


def test_rub_spending_limit_and_native_headroom_bound_the_same_proof_differently():
    """The neutral cap applies to securities and native includes the owner's reserve."""
    tree = leaf(budget='1000', floor='100')
    initial = CashPools({(): {}})
    owned = {(): {'X': D(1)}}
    marks = {'X': D(720)}
    available = {'rub': D(280)}
    sales = [CashProceeds({(): D(1)}, {'rub': D(280)}, 'rub')]
    rub = cash_pools.reconcile_rub_sale_cash(
        tree, initial, available, cash_pools.spending_limits(tree, owned, marks),
        sales, rub_cap=D(280))
    native = cash_pools.reconcile_sale_cash(
        tree, initial, available, cash_pools.cash_headroom(tree, owned, marks), None, sales)
    assert rub.pools == CashPools({(): {'rub': D(180)}})
    assert rub.unassigned == {'rub': D(100)} and rub.tails == {(0, (), 'rub'): D(100)}
    assert native.pools == CashPools({(): {'rub': D(280)}})
    assert native.unassigned == {'rub': D(0)} and not native.tails


@pytest.mark.parametrize('budget_b,initial,available,sales,expected', [
    (100, (30, 10), 20, (), ((15, 5), (), False)),
    (50, (0, 0), 60, (({(): D(1)}, None),), ((40, 20), (), True)),
    (100, (0, 0), 90, (({(): D(1)}, D(0)), ({(0,): D(1)}, None)),
     ((0, 0), ((1, 'rub'),), False)),
])
def test_rub_allocation_is_pure_and_reports_facts(
        budget_b, initial, available, sales, expected, caplog):
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    """Neutral facts suffice for allocation, without mutating inputs or reporting."""
    tree = parent((leaf((0,), {'A': D(100)}),
                   leaf((1,), {'B': D(budget_b)}, budget=str(budget_b))),
                  unassigned={'common': D(1)})
    balances = {(0,): {'rub': D(initial[0])}, (1,): {'rub': D(initial[1])}}
    fresh = {'rub': D(available)}
    limits = {(0,): D(100), (1,): D(budget_b)}
    original = deepcopy((tree, balances, fresh, limits, sales))
    error = AssertionError('cash allocation performed I/O')
    with (caplog.at_level('DEBUG'), patch('builtins.open', side_effect=error),
          patch('socket.socket', side_effect=error), patch('time.sleep', side_effect=error)):
        proceeds = tuple(cash_pools.CashProceeds(
            pieces, None if amount is None else {'rub': amount}, 'rub')
                         for pieces, amount in sales)
        result = cash_pools.reconcile_rub_sale_cash(
            tree, cash_pools.CashPools(balances), fresh, limits, proceeds,
            rub_cap=D(available))
    assert (tuple(result.pools.amount(path, 'rub') for path in sorted(limits)),
            result.unknown_restricted, result.has_new_credit) == expected
    assert (tree, balances, fresh, limits, sales) == original
    assert not caplog.messages
