"""A root quantity plan keeps every lot and monetary fact in its own dimension."""
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D
import logging
from test.test_order_plan import destination, leaf, rules
from test.test_strategy_build_plan import leaf as strategy_leaf
from unittest.mock import create_autospec

import pytest

from autorepeater.cash_facts import MoneyAmount, OrderAmounts
from autorepeater.execution import (
    ExecutionReceipt, ExecutionState, OrderExecutionError, OrderExecutor,
    OrderNotSubmittedError, execute_plan,
)
from autorepeater.execution_data import ExecutionData, TradeRules
from autorepeater.execution_market import ExecutionMarket
from autorepeater.fx_data import FxData
from autorepeater.order_intent import OrderIntent
from autorepeater.order_plan import build_order_plan
from autorepeater.pass_planning import (
    finalize_strategy_plan, prepare_strategy_context, signed_rub_balance,
)
from autorepeater.portfolio import TargetPortfolio
from autorepeater.strategy_data import (
    DataAccessError, InstrumentType, PortfolioEntry, PortfolioSnapshot, StrategyData,
)
from autorepeater.strategy_plan import AllocationProfile, QuantityFacts
from autorepeater.valuation import SecurityData


NOW = datetime(2026, 12, 13, 13, tzinfo=timezone.utc)


def future_rule(**changes):
    """Futures settlement needs ownership limits but no spending cap."""
    return replace(TradeRules(2, 'rub', True, True, D(0), 0, 3,
                              InstrumentType.FUTURE), **changes)


def position(uid, quantity, kind=InstrumentType.FUTURE):
    """Unvalued derivatives and cash-valued ordinary shares share one portfolio."""
    mark = D(0) if kind == InstrumentType.FUTURE else D(1)
    return PortfolioEntry(uid, kind, 'rub', mark, D(quantity), '')


def explicit_order(target, snapshot, trade_rules):
    """Use the shared root context and ownership validator before physical planning."""
    profile = AllocationProfile({}, {}, D(0), explicit_quantities=True)
    context, unassigned = prepare_strategy_context(
        profile, snapshot, quantity_facts=QuantityFacts(NOW, True))
    strategy = replace(leaf(sell=True), budget=D(0), target=TargetPortfolio(target, {}),
                       positions=context.positions)
    plan, ownership, _ = finalize_strategy_plan(
        strategy, context, unassigned, snapshot, profile=profile)
    return build_order_plan(plan, snapshot, ownership, context.marks, trade_rules)


@pytest.mark.parametrize('cash,pool', [
    ({}, D(0)), ({'rub': D(0)}, D(0)), ({'rub': D(-20)}, D(0)), ({'rub': D(15)}, D(15)),
])
def test_futures_buy_does_not_depend_on_cash(cash, pool):
    """All configured lots reach the preview without cash marks or a buy cap."""
    plan = explicit_order({'F': D(20)}, replace(destination(), available_cash=cash),
                          {'F': future_rule()})
    assert [(item.uid, item.lots, item.lot_size) for item in plan.buys] == [('F', 10, 2)]
    assert not plan.sells
    assert plan.funding is None
    assert plan.money == {(): pool}
    assert plan.strategy.explicit_quantities


@pytest.mark.parametrize('currency', ['rub', 'RUB'])
def test_explicit_sale_caps_full_owned_lots_and_leaves_other_holdings_intact(currency):
    """A zero target sells only what the snapshot and broker cap allow."""
    quantities = {'F': D(9), 'X': D(5)}
    snapshot = replace(destination(quantities), available_quantities={'F': D(5), 'X': D(5)},
                       portfolio=PortfolioSnapshot((position('F', 9),
                                                   position('X', 5, InstrumentType.SHARE))))
    trade_rules = {'F': future_rule(currency=currency), **rules('X')}
    plan = explicit_order({'F': D(0)}, snapshot, trade_rules)
    assert [(item.uid, item.lots) for item in plan.sells] == [('F', 2)]
    assert plan.ownership == {(): quantities}
    assert not plan.buys


@pytest.mark.parametrize('futures', [
    (position('F', 7),),
    (replace(position('F', 3), current_price=D(13)),
     replace(position('F', 4), currency='')),
])
def test_ordinary_profile_keeps_future_holding_without_reassigning_or_valuing_it(futures):
    """The ordinary plan may buy shares without accidentally selling a futures lot."""
    snapshot = replace(destination({'F': D(7)}),
                       portfolio=PortfolioSnapshot(futures))
    profile = AllocationProfile({'X': D(1)}, {'X': D(1)}, D(0))
    context, unassigned = prepare_strategy_context(profile, snapshot)
    assert context.marks['F'] == D(0)
    strategy = replace(leaf(target={'X': D(2)}, sell=True), positions=context.positions)
    plan, ownership, uids = finalize_strategy_plan(
        strategy, context, unassigned, snapshot, profile=profile)
    assert uids == ['X']
    assert ownership == {(): {'F': D(7)}}
    order = build_order_plan(plan, snapshot, ownership, context.marks, rules('X'))
    assert order.buys == (OrderIntent('X', 'BUY', 2, 1, {(): D(2)}),)
    assert not order.sells


def test_ordinary_target_cannot_request_a_futures_buy():
    """Even a caller supplying a purported RUB mark must use the explicit profile."""
    with pytest.raises(ValueError, match='futures'):
        build_order_plan(leaf(target={'F': D(4)}), destination(), {(): {}},
                         {'F': D(1)}, {'F': future_rule()})


def test_account_does_not_copy_long_future_and_refuses_short():
    """The source's future holding is checked before computing the ordinary target."""
    strategy, _ = strategy_leaf('ACCOUNT', reserve='0')
    data = create_autospec(StrategyData, instance=True, spec_set=True)
    share = position('X', 10, InstrumentType.SHARE)
    data.get_portfolio.return_value = PortfolioSnapshot((share, position('F', 20)))
    snapshot = strategy.load_snapshot(data)
    assert strategy.allocation_profile(snapshot).exposures == {'X': D(1)}
    assert strategy.build_target(snapshot, D(7)).quantities == {'X': D(7)}
    data.get_portfolio.return_value = PortfolioSnapshot((share, position('F', -1)))
    with pytest.raises(ValueError, match='futures source holding'):
        strategy.load_snapshot(data)


@pytest.mark.parametrize('known,uncertain,extra,cash', [
    (True, (), (), D('-10.000000001')),
    (False, (), (), None),
    (True, ('USD',), (), D('-10.000000001')),
    (True, (None,), (), None),
    (True, ('RUB',), (), None),
    (True, (), ('RUB',), None),
    (True, (), ('RUB2',), D('-8.000000001')),
    (True, (), ('other',), None),
])
def test_signed_rub_requires_independent_complete_cash_identity(known, uncertain, extra, cash):
    """Budget and displayed quote currency are irrelevant to signed cash."""
    securities = create_autospec(SecurityData, instance=True, spec_set=True)
    identities = {'RUB': 'rub', 'RUB2': 'rub', 'USD': 'usd'}

    def identify(uid):
        if uid not in identities:
            raise DataAccessError('unknown currency')
        return identities[uid]

    securities.get_cash_currency.side_effect = identify
    holdings = tuple(replace(position(uid, qty, InstrumentType.CURRENCY), currency='usd')
                     for uid, qty in [('RUB', '-10.000000001'), ('USD', 100),
                                      ('F', -50), *((uid, 2) for uid in extra)])
    snapshot = replace(destination(cash='1000'), portfolio=PortfolioSnapshot(holdings),
                       ownership_confirmed=known, unconfirmed_cash_uids=uncertain)
    assert signed_rub_balance(snapshot, securities, position_uid='F') == cash


def test_legacy_executor_rejects_explicit_plan_before_submission():
    """The cash-ledger executor cannot accidentally process a futures BUY."""
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    plan = explicit_order({'F': D(4)}, destination(), {'F': future_rule()})
    with pytest.raises(ValueError, match='explicit quantity'):
        execute_plan('dst', plan, data, executor)
    assert not executor.mock_calls


def test_explicit_execution_rejects_unguarded_submission():
    """An OrderPlan without its caller's final barrier cannot authorize an order."""
    market = ExecutionMarket(create_autospec(FxData, instance=True, spec_set=True),
                             create_autospec(SecurityData, instance=True, spec_set=True))
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    plan = explicit_order({'F': D(4)}, destination(), {'F': future_rule()})
    with pytest.raises(ValueError, match='submission guard'):
        market.execute('dst', plan, data, executor)
    executor.submit_order.assert_not_called()


@pytest.mark.parametrize('status,executed,state,reason', [
    ('NEW', 0, ExecutionState.DEFERRED, 'active_order'),
    ('PARTIALLYFILL', 1, ExecutionState.PARTIAL, 'active_order'),
    ('FILL', 2, ExecutionState.FINISHED, 'filled'),
    ('CANCELLED', 1, ExecutionState.FINISHED, 'filled'),
    ('CANCELLED', 0, ExecutionState.NOOP, 'terminal_zero'),
    ('REJECTED', 0, ExecutionState.DEFERRED, 'order_rejected'),
    ('FILL', 1, ExecutionState.DEFERRED, 'submission_uncertain'),
    ('REJECTED', 1, ExecutionState.DEFERRED, 'submission_uncertain'),
    ('unknown', 1, ExecutionState.DEFERRED, 'submission_uncertain'),
])
def test_execute_explicit_quantity_classifies_receipt_without_other_effects(
        status, executed, state, reason):
    """The executor records valid partial fills without applying cash or polling orders."""
    market = ExecutionMarket(create_autospec(FxData, instance=True, spec_set=True),
                             create_autospec(SecurityData, instance=True, spec_set=True))
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    plan = explicit_order({'F': D(4)}, destination(), {'F': future_rule()})
    result = ExecutionReceipt('F', 'BUY', '' if status == 'REJECTED' else 'order',
                              status, 2, executed, {})
    executor.submit_order.return_value = result
    outcome = market.execute('dst', plan, data, executor, before_submit=lambda: None)
    assert (outcome.state, outcome.reason) == (state, reason)
    assert outcome.receipts == ((result,) if state in (ExecutionState.PARTIAL,
                                                       ExecutionState.FINISHED) else ())
    executor.submit_order.assert_called_once_with('dst', plan.buys[0])
    executor.get_order_state.assert_not_called()
    assert not data.mock_calls
    assert not market.fx.mock_calls
    assert not market.securities.mock_calls


def ordinary_buy_lots(snapshot):
    """Read executable ordinary share lots from an independently observed snapshot."""
    plan = build_order_plan(leaf(target={'X': D(10)}), snapshot, {(): snapshot.quantities},
                            {'X': D(1)}, rules('X'))
    return [intent.lots for intent in plan.buys]


def test_future_sale_nominal_does_not_fund_share_purchase(caplog):
    """Only the posted broker balance, including the actual fee, limits later share BUYs."""
    securities = create_autospec(SecurityData, instance=True, spec_set=True)
    securities.get_cash_currency.return_value = 'rub'
    market = ExecutionMarket(create_autospec(FxData, instance=True, spec_set=True), securities)
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    start_rub, fee = D(4), D('2.50')
    before = replace(destination({'F': D(2)}, cash=start_rub), portfolio=PortfolioSnapshot((
        position('F', 2), position('RUB', start_rub, InstrumentType.CURRENCY))))
    sell = explicit_order({'F': D(0)}, before, {'F': future_rule()})
    amounts = OrderAmounts('F', 'SELL', 'sell', 1, MoneyAmount('rub', D(1000)),
                           MoneyAmount('rub', fee))
    receipt = ExecutionReceipt('F', 'SELL', 'sell', 'FILL', 1, 1, {}, amounts)
    executor.submit_order.return_value = receipt
    with caplog.at_level(logging.INFO):
        outcome = market.execute('dst', sell, data, executor, before_submit=lambda: None)
    assert outcome.state == ExecutionState.FINISHED
    assert outcome.receipts == (receipt,)
    assert 'Confirmed futures commission: uid=F currency=rub amount=2.5' in caplog.text
    executor.submit_order.assert_called_once_with('dst', sell.sells[0])
    assert not data.mock_calls
    assert not market.fx.mock_calls

    after_rub = start_rub - fee
    after = replace(destination(cash=after_rub), portfolio=PortfolioSnapshot((
        position('RUB', after_rub, InstrumentType.CURRENCY),)))
    assert signed_rub_balance(before, securities) == start_rub
    assert signed_rub_balance(after, securities) == after_rub
    assert ordinary_buy_lots(before) == [4]
    assert ordinary_buy_lots(after) == [1]


@pytest.mark.parametrize('error,reason', [
    (OrderNotSubmittedError('local failure'), 'submission_not_started'),
    (OrderExecutionError('uncertain'), 'submission_uncertain'),
    (TimeoutError(), 'submission_uncertain'),
])
def test_quantity_executor_preserves_known_boundary_between_failures(error, reason):
    """The outer pass may continue coverage only after definite local failure."""
    market = ExecutionMarket(create_autospec(FxData, instance=True, spec_set=True),
                             create_autospec(SecurityData, instance=True, spec_set=True))
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = error
    plan = explicit_order({'F': D(4)}, destination(), {'F': future_rule()})
    result = market.execute('dst', plan, create_autospec(ExecutionData, instance=True), executor,
                            before_submit=lambda: None)
    assert result.reason == reason
    executor.submit_order.assert_called_once()
