"""Pass outcome contracts for RUB and native execution on controlled snapshots."""
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal as D
# pylint: disable-next=unused-import
from test.test_fx_execution import fixture_settlement_clock  # noqa: F401
from test.test_fx_execution import receipt as native_receipt, runtime, setup_plan
from test.test_fx_funding import NOW, market
from test.test_order_execution import receipt as rub_receipt
from test.test_order_plan import destination, leaf, opposing_virtual_changes_plan, parent, rules
from unittest.mock import call, create_autospec, patch

import pytest

from autorepeater import execution as execution_module
from autorepeater import execution_market as market_module
from autorepeater.cash_facts import MoneyAmount, SecurityQuote, SecurityQuoteUnit
from autorepeater.cash_pools import (
    CashPools, reconcile_rub_sale_cash, reconcile_sale_cash, split_cash,
)
from autorepeater.execution import (
    ExecutionReceipt, ExecutionState, OrderExecutionError, OrderExecutor, execute_plan,
    execute_quantity_order,
)
from autorepeater.execution_data import ExecutionData, ExecutionDataError
from autorepeater.execution_market import _Ledger, _exchange_cash, _sale_fee
from autorepeater.fx_data import ORDER_BOOK_MAX_AGE_SECONDS
from autorepeater.order_intent import OrderIntent
from autorepeater.order_plan import OrderPlan, build_order_plan


@pytest.mark.parametrize('uid,expected', [('A', 'insufficient_collateral'), ('other', None)])
def test_rejection_reason_requires_a_matching_receipt(uid, expected):
    """Only a compatible rejection can provide its safe broker reason."""
    intent = OrderIntent('A', 'BUY', 1, 1, {(): D(1)}, explicit_quantities=True)
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.return_value = ExecutionReceipt(
        uid, 'BUY', '', 'REJECTED', 1, 0, {}, rejection_reason='insufficient_collateral')

    outcome = execute_quantity_order('dst', intent, executor)

    assert outcome.state == ExecutionState.DEFERRED
    assert outcome.reason == ('order_rejected' if expected else 'submission_uncertain')
    assert outcome.rejection_reason == expected
    assert not outcome.receipts


def test_opposing_virtual_changes_produce_noop():
    """Per-leaf gaps net to zero without requiring any broker calls."""
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    outcome = execute_plan('dst', opposing_virtual_changes_plan(), data, executor)
    assert (outcome.state, outcome.stage, outcome.reason) == (
        ExecutionState.NOOP, 'finished', 'no_execution')
    assert not outcome.receipts
    assert not data.mock_calls and not executor.mock_calls


@pytest.mark.parametrize('quantity,cap,cash,expected', [
    (D(1), 1, '100', ('NOOP', 'no_execution')),
    (D('1.5'), 1, '100', ('PARTIAL', 'remaining_trade_delta')),
    (D(2), 0, '100', ('PARTIAL', 'remaining_trade_delta')),
    (D(2), 1, '0', ('PARTIAL', 'remaining_trade_delta')),
])
def test_rub_outcome_without_orders(quantity, cap, cash, expected, caplog):
    """Empty order queues still report an eligible unmet trading delta."""
    holdings = {} if not cap else {'A': D(1)}
    plan = build_order_plan(leaf(target={'A': quantity}), destination(holdings, cash=cash),
                            {(): holdings}, {'A': D(1)}, rules('A', buy=cap))
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    with caplog.at_level('INFO', logger='tinkoffBot'):
        result = execute_plan('dst', plan, data, executor)
    state, reason = expected
    assert result.state is ExecutionState(state)
    assert (result.stage, result.reason) == ('finished', reason)
    assert not result.receipts
    assert not plan.sells and not plan.buys
    assert not data.mock_calls and not executor.mock_calls
    assert [(record.levelname, record.message) for record in caplog.records
            if record.message.startswith('Defer purchases:')] == [
        ('INFO', 'Defer purchases: no funded executable underweight lot')]


def test_sell_delta_survives_zero_available_quantity():
    """A temporary quantity cap does not erase an eligible initial sale."""
    holdings = {'A': D(1), 'B': D(1)}
    snapshot = replace(destination(holdings), available_quantities={'A': D(0), 'B': D(1)})
    plan = build_order_plan(leaf(target={'B': D(1)}, sell=True), snapshot,
                            {(): holdings}, dict.fromkeys(holdings, D(1)), rules('A', 'B'))
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    outcome = execute_plan('dst', plan, data, executor)
    assert plan.sell_deltas == {'A': D(1)}
    assert not plan.sells
    assert (outcome.state, outcome.stage, outcome.reason) == (
        'PARTIAL', 'finished', 'remaining_trade_delta')
    assert not outcome.receipts
    assert not data.mock_calls and not executor.mock_calls


def test_direct_order_plan_keeps_remaining_sell_delta():
    """Old constructor callers still distinguish a capped sale from a completed queue."""
    holdings = {'A': D(2), 'B': D(1)}
    snapshot = destination(holdings)
    plan = build_order_plan(leaf(target={'B': D(1)}, sell=True), snapshot,
                            {(): holdings}, dict.fromkeys(holdings, D(1)),
                            rules('A', 'B', sell=1))
    legacy = OrderPlan(plan.strategy, plan.snapshot, plan.ownership, plan.marks, plan.rules,
                       plan.money, plan.sells, plan.buys)
    intent, = plan.sells
    assert intent.lots == 1
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.return_value = destination({'A': D(1), 'B': D(1)})
    data.get_trade_rules.return_value = plan.rules
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.return_value = rub_receipt(intent)

    outcome = execute_plan('dst', legacy, data, executor)

    assert (outcome.state, outcome.stage, outcome.reason) == (
        'PARTIAL', 'finished', 'remaining_trade_delta')
    assert outcome.receipts == (rub_receipt(intent),)
    assert executor.mock_calls == [call.submit_order('dst', intent)]
    assert data.mock_calls == [call.get_destination('dst'), call.get_trade_rules('dst', ['A', 'B'])]


@pytest.mark.parametrize('currency,reason', [
    (None, 'missing settlement currency for planned SELL'),
    ('invalid', 'invalid monetary currency'),
])
def test_direct_rub_plan_requires_valid_sell_currency_before_submitting(currency, reason):
    """A manually constructed plan must justify each SELL's settlement currency."""
    holdings = {'S': D(1)}
    plan = build_order_plan(
        leaf(target={'R': D(1)}, sell=True), destination(holdings, cash='0'),
        {(): holdings}, {'R': D(1), 'S': D(1)}, rules('R', 'S'))
    own = rules('R') if currency is None else {**rules('R'), **rules('S', currency=currency)}
    legacy = OrderPlan(plan.strategy, plan.snapshot, plan.ownership, plan.marks, own,
                       plan.money, plan.sells, plan.buys)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)

    with pytest.raises(ValueError, match=reason):
        execute_plan('dst', legacy, data, executor)
    assert not data.mock_calls and not executor.mock_calls


@pytest.mark.parametrize('native', [False, True])
def test_sell_cash_is_captured_before_settlement_reads(native):
    """A port may reuse its cash dictionary after returning a confirmed FILL."""
    holdings = {'S': D(1)}
    broker, value, plan, data, executor, _, _ = setup_plan(
        leaf(target={'R': D(1)}, budget='1000', sell=True),
        cash={}, holdings=holdings, own=rules('R', 'S'))
    sale, = plan.sells
    cash = {'RUB': D(0)}
    fill = replace(rub_receipt(sale), cash=cash)
    executor.submit_order.side_effect = lambda _account, order: (
        fill if order.side == 'SELL' else native_receipt(order, '450'))
    data.get_trade_rules.return_value = plan.rules

    def read_settled(_account, *, valuation=None):
        assert valuation is (value if native else None)
        cash['RUB'] = D(450)
        return replace(plan.snapshot, quantities={}, available_quantities={},
                       available_cash={'rub': D(450)})

    data.get_destination.side_effect = read_settled
    outcome = (broker.execute('dst', plan, data, executor, value) if native
               else execute_plan('dst', plan, data, executor))
    assert (outcome.state, outcome.reason) == ('PARTIAL', 'remaining_trade_delta')
    assert outcome.receipts == (replace(fill, cash={'RUB': D(0)}),)
    executor.submit_order.assert_called_once_with('dst', sale)


@pytest.mark.parametrize('native', [False, True], ids=['neutral', 'native'])
@pytest.mark.parametrize('invalid_at', [0, 1])
@pytest.mark.parametrize('bad_cash,message', [
    ({'rub': D(0), 'RUB': D(6)}, 'duplicate cash currency'),
    ({'RUB': D(6), 'rub': D(0)}, 'duplicate cash currency'),
    ({'ruble': D(6)}, 'invalid monetary currency'),
])
def test_invalid_sell_cash_stops_public_pass_and_keeps_previous_fills(
        native, invalid_at, bad_cash, message):
    # pylint: disable=too-many-locals
    """Only fills before the malformed full receipt survive the typed execution error."""
    holdings = dict.fromkeys(('A', 'B', 'S'), D(1))
    broker, value, plan, data, executor, _, _ = setup_plan(
        leaf(target={'R': D(1)}, budget='2000', sell=True), cash={}, holdings=holdings,
        own=rules('A', 'B', 'R', 'S'))
    assert [sale.uid for sale in plan.sells] == ['A', 'B', 'S']
    fills = tuple(rub_receipt(sale, cash=bad_cash if index == invalid_at else {'RUB': D(6)})
                  for index, sale in enumerate(plan.sells))
    executor.submit_order.side_effect = fills
    data.get_trade_rules.return_value = plan.rules
    if native:
        data.get_destination.side_effect = [
            replace(plan.snapshot, quantities=quantities, available_quantities=quantities,
                    available_cash={'rub': D(6)})
            for quantities in ({'B': D(1), 'S': D(1)}, {'S': D(1)}, {})]
    else:
        data.get_destination.return_value = destination(cash='18')

    with pytest.raises(OrderExecutionError, match='invalid receipt cash') as raised:
        if native:
            broker.execute('dst', plan, data, executor, value)
        else:
            execute_plan('dst', plan, data, executor)

    assert str(raised.value.__cause__) == message
    assert execution_module.confirmed_receipts_from_error(raised.value) == (
        fills[:invalid_at] or None)
    assert executor.mock_calls == [call.submit_order('dst', sale)
                                   for sale in plan.sells[:invalid_at + 1]]
    assert data.mock_calls == [
        call.get_destination('dst', valuation=value),
        call.get_trade_rules('dst', ['A', 'B', 'R', 'S']),
    ] * (invalid_at if native else 0)
    assert fills[invalid_at].cash == bad_cash


def test_rub_position_mismatch_stops_before_buys():
    """A supplied snapshot that disagrees with fixed ownership is not exhausted."""
    plan = build_order_plan(leaf(), destination(), {(): {}}, {'X': D(1)}, rules('X'))
    plan = replace(plan, snapshot=destination({'X': D(1)}))
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    outcome = execute_plan('dst', plan, data, executor)
    assert (outcome.state, outcome.stage, outcome.reason) == (
        'DEFERRED', 'before_buys', 'positions_mismatch')
    assert not outcome.receipts
    assert not data.mock_calls and not executor.mock_calls


@pytest.mark.parametrize('a_rule,b_target,state', [
    (True, 1, 'PARTIAL'), (False, 1, 'FINISHED'), (False, 2, 'PARTIAL'),
])
def test_rub_outcome_uses_refreshed_rules_and_each_fill_once(a_rule, b_target, state):
    """Keep unmasked observed rules, replacing the whole map at each refresh."""
    target = {'A': D('.5'), 'B': D(b_target), 'C': D(1)}
    plan = build_order_plan(leaf(target=target), destination(), {(): {}},
                            dict.fromkeys(target, D(1)), rules(*target, buy=1))
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.return_value = destination({'B': D(1)})
    data.get_trade_rules.return_value = rules(*('A', 'B', 'C') if a_rule else ('B', 'C'))
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: rub_receipt(intent)
    outcome = execute_plan('dst', plan, data, executor)
    assert (outcome.state, outcome.stage, outcome.reason) == (
        state, 'finished', 'remaining_trade_delta' if state == 'PARTIAL' else 'queue_completed')
    assert [(item.uid, item.lots_executed) for item in outcome.receipts] == [('B', 1), ('C', 1)]
    assert data.mock_calls == [call.get_destination('dst'),
                               call.get_trade_rules('dst', ['A', 'B', 'C'])]
    assert [item[0] for item in executor.mock_calls] == ['submit_order', 'submit_order']


def test_empty_buy_queue_is_reported_after_one_confirmed_fill(caplog):
    """Fresh rules remove C and the already bought B cannot be queued again."""
    target = {'A': D('.5'), 'B': D(1), 'C': D(1)}
    own = rules(*target, buy=1)
    plan = build_order_plan(leaf(target=target), destination(), {(): {}},
                            dict.fromkeys(target, D(1)), own)
    assert [intent.uid for intent in plan.buys] == ['B', 'C']
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.return_value = destination({'B': D(1)})
    data.get_trade_rules.return_value = {'B': own['B']}
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    filled = rub_receipt(plan.buys[0])
    executor.submit_order.return_value = filled

    with caplog.at_level('INFO', logger='tinkoffBot'):
        outcome = execute_plan('dst', plan, data, executor)

    assert (outcome.state, outcome.stage, outcome.reason) == (
        'FINISHED', 'finished', 'queue_completed')
    assert outcome.receipts == (filled,)
    deferred = 'Defer purchases: no funded executable underweight lot'
    confirmed = next(message for message in caplog.messages
                     if message.startswith('Confirmed order: uid=B side=BUY'))
    assert [record.levelname for record in caplog.records if record.message == deferred] == ['INFO']
    assert caplog.messages.index(confirmed) < caplog.messages.index(deferred)
    assert data.mock_calls == [
        call.get_destination('dst'), call.get_trade_rules('dst', ['A', 'B', 'C'])]
    assert executor.mock_calls == [call.submit_order('dst', plan.buys[0])]


@pytest.mark.parametrize('retain_rules', [False, True])
def test_rub_sell_uses_accepted_lot_and_replaces_rules_even_when_empty(retain_rules):
    """The final sale delta uses the submitted lot, independent of a later lot change."""
    holdings = {'X': D(10)}
    plan = build_order_plan(leaf(target={'A': D('.5')}, sell=True), destination(holdings),
                            {(): holdings}, {'X': D(1), 'A': D(1)},
                            {**rules('A'), **rules('X', lot=10)})
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.return_value = destination()
    data.get_trade_rules.return_value = rules('X') if retain_rules else {}
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    intent, = plan.sells
    executor.submit_order.return_value = rub_receipt(intent)
    result = execute_plan('dst', plan, data, executor)
    assert (result.state, result.stage, result.reason) == (
        'FINISHED', 'finished', 'queue_completed')
    assert result.receipts == (rub_receipt(intent),)
    assert data.mock_calls == [call.get_destination('dst'), call.get_trade_rules('dst', ['A', 'X'])]
    assert executor.mock_calls == [call.submit_order('dst', intent)]


@pytest.mark.parametrize('blocker,stage,reason', [
    ('missing_amount', 'after_exchange', 'cash_attribution_unavailable'),
    ('market_closed', 'before_buys', 'fx_trading_unavailable'),
    ('cash_unavailable', 'before_buys', 'cash_unavailable'),
])
def test_native_outcome_preserves_first_fx_stop(blocker, stage, reason):
    """The first guard after an accepted FX fill controls the result."""
    broker, value, plan, data, executor, fx, _ = setup_plan()
    data.get_destination.return_value = replace(
        plan.snapshot, available_cash={'rub': D(0 if blocker == 'cash_unavailable' else 172),
                                       'cny': D(69)})
    data.get_trade_rules.return_value = rules('C', currency='cny', buy=1)
    executor.submit_order.side_effect = lambda _account, order: native_receipt(
        order, None if blocker == 'missing_amount' else '828')
    if blocker == 'market_closed':
        fx.get_trade_rules.side_effect = lambda _account, pair: replace(
            rules(pair.uid)[pair.uid], bestprice_order_available=not executor.submit_order.called)
    outcome = broker.execute('dst', plan, data, executor, value)
    assert (outcome.state, outcome.stage, outcome.reason) == ('PARTIAL', stage, reason)
    assert [item.uid for item in outcome.receipts] == ['cny-rub']
    executor.submit_order.assert_called_once()


def test_rejected_fx_attribution_is_terminal_without_an_availability_read():
    """A read failure cannot replace the outcome after rejecting the FX debit."""
    broker, value, plan, data, executor, _, _ = setup_plan()
    data.get_destination.side_effect = ExecutionDataError('test availability failure')
    executor.submit_order.side_effect = lambda _account, order: native_receipt(order)

    outcome = broker.execute('dst', plan, data, executor, value)

    intent = executor.submit_order.call_args.args[1]
    assert (outcome.state, outcome.stage, outcome.reason, outcome.receipts) == (
        'PARTIAL', 'after_exchange', 'cash_attribution_unavailable', (native_receipt(intent),))
    executor.submit_order.assert_called_once_with('dst', intent)
    assert not data.mock_calls


@pytest.mark.parametrize('side', ['BUY', 'SELL'])
def test_settled_fx_moves_base_units_for_two_five_unit_lots(side):
    """Check both cash balances at the following BUY after a full two-lot FX FILL."""
    # pylint: disable=too-many-locals
    broker, fx, books = runtime()
    quote = market(lot=5, cny_rate='10').quotes['cny']
    fx.list_pairs.return_value = [quote.pair]
    fx.get_quote.side_effect = None
    fx.get_quote.return_value = quote
    books.get_security_quote.side_effect = None
    uid, currency, native, mark = ('C', 'cny', D(10), D(100)) if side == 'BUY' else (
        'R', 'rub', D(95), D(95))
    books.get_security_quote.return_value = SecurityQuote(
        currency, native, native, SecurityQuoteUnit.MONEY_PER_PIECE)
    value = broker.valuation()
    value.to_rub(MoneyAmount('cny', D(1)))
    own = rules(uid, currency=currency, buy=0)
    inputs = broker.funding_inputs('dst', value, own)
    initial, settled, budget = (
        ({'rub': D(120)}, {'rub': D(15), 'cny': D(10)}, '120') if side == 'BUY'
        else ({'cny': D(20)}, {'rub': D(95), 'cny': D(10)}, '200'))
    snapshot = replace(destination(), available_cash=initial, fx_snapshot=value.fx)
    plan = build_order_plan(leaf(target={uid: D(1)}, budget=budget), snapshot,
                            {(): {}}, {uid: mark}, own, funding=inputs)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.return_value = replace(snapshot, available_cash=settled)
    data.get_trade_rules.return_value = rules(uid, currency=currency, buy=1)
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    exchange = OrderIntent('cny-rub', side, 2, 5, {(): D(10)})
    purchase = OrderIntent(uid, 'BUY', 1, 1, {(): D(1)})
    fills = (native_receipt(exchange, '100', '5'),
             native_receipt(purchase, str(native), currency=currency))

    def submit(_account, intent):
        if intent == exchange:
            return fills[0]
        assert intent == purchase
        assert credit.call_args.args[0].cash.balances == {(): settled}
        return fills[1]

    executor.submit_order.side_effect = submit
    with patch.object(market_module, '_exchange_cash', autospec=True, spec_set=True,
                      side_effect=_exchange_cash) as credit:
        outcome = broker.execute('dst', plan, data, executor, value)

    assert outcome.state is ExecutionState.FINISHED
    assert outcome.receipts == fills and not fills[0].cash
    assert executor.mock_calls == [call.submit_order('dst', exchange),
                                   call.submit_order('dst', purchase)]


def test_native_missing_positive_target_rule_remains_a_fatal_validation_error():
    """A rule missing on refresh must not make an invalid FX plan look complete."""
    broker, value, plan, data, executor, _, _ = setup_plan()
    data.get_destination.return_value = replace(
        plan.snapshot, available_cash={'rub': D(172), 'cny': D(69)})
    data.get_trade_rules.return_value = {}
    executor.submit_order.side_effect = lambda _account, order: native_receipt(order, '828')
    with pytest.raises(ValueError, match='missing settlement currency'):
        broker.execute('dst', plan, data, executor, value)
    executor.submit_order.assert_called_once()


def test_native_cash_mismatch_stops_before_first_buy():
    """The same cash ownership guard can stop a pass that has yet to submit."""
    broker, value, plan, data, executor, _, _ = setup_plan()
    plan = replace(plan, snapshot=replace(plan.snapshot, available_cash={}))
    outcome = broker.execute('dst', plan, data, executor, value)
    assert (outcome.state, outcome.stage, outcome.reason) == (
        'DEFERRED', 'before_buys', 'cash_unavailable')
    assert not outcome.receipts
    assert not data.mock_calls and not executor.mock_calls


def test_native_position_mismatch_stops_before_first_buy():
    """A ready native snapshot must agree with the fixed ownership map."""
    broker, value, plan, data, executor, _, _ = setup_plan()
    assert plan.funding.demands and not plan.sells
    positions = {'C': D(1)}
    plan = replace(plan, snapshot=replace(
        plan.snapshot, quantities=positions, available_quantities=positions))

    outcome = broker.execute('dst', plan, data, executor, value)

    assert (outcome.state, outcome.stage, outcome.reason) == (
        'DEFERRED', 'before_buys', 'positions_mismatch')
    assert outcome.receipts == ()
    assert not data.mock_calls and not executor.mock_calls


def test_native_fx_fill_and_buy_leave_an_independent_fractional_sell_delta():
    """Funding the dependent BUY completely cannot erase an unrelated SELL remainder."""
    broker, value, plan, data, executor, _, _ = setup_plan(
        leaf(target={'C': D(1)}, budget='1300', floor='100', sell=True),
        own={**rules('R'), **rules('C', currency='cny', buy=0)}, holdings={'R': D('.5')})
    assert not plan.sells and plan.sell_deltas == {'R': D('.5')}
    data.get_destination.return_value = replace(
        plan.snapshot, available_cash={'rub': D(219), 'cny': D(65)})
    data.get_trade_rules.return_value = {**rules('R'), **rules('C', currency='cny', buy=1)}
    executor.submit_order.side_effect = lambda _account, order: native_receipt(
        order, '780' if order.uid == 'cny-rub' else '60', '1',
        'rub' if order.uid == 'cny-rub' else 'cny')
    outcome = broker.execute('dst', plan, data, executor, value)
    assert (outcome.state, outcome.stage, outcome.reason) == (
        'PARTIAL', 'finished', 'remaining_trade_delta')
    assert [item.uid for item in outcome.receipts] == ['cny-rub', 'C']
    executor.get_order_state.assert_not_called()


def test_native_half_lot_reports_remaining_delta_without_trade_reads():
    """A fractional gap is visible even when neither planner can produce an intent."""
    broker, value, plan, data, executor, fx, books = setup_plan(
        leaf(target={'C': D('.5')}, budget='1000', floor='100'),
        own=rules('C', currency='cny'))
    assert not plan.sells and not plan.funding.demands
    fx.reset_mock()
    books.reset_mock()
    outcome = broker.execute('dst', plan, data, executor, value)
    assert (outcome.state, outcome.stage, outcome.reason) == (
        'PARTIAL', 'finished', 'remaining_trade_delta')
    assert not outcome.receipts and not data.mock_calls and not executor.mock_calls
    assert fx.mock_calls == [call.get_quote(value.fx.quotes['cny'].pair)]
    assert books.mock_calls == [call.get_security_quote('C')]


@pytest.mark.parametrize('stage', ['sales', 'before_buys'])
def test_currency_closes_at_repeated_preflight_before_first_fill(stage):
    """A refreshed quote and caps can stop the pass after initial preflight."""
    selling = stage == 'sales'
    broker, value, plan, data, executor, fx, _ = setup_plan(
        leaf(target={'C': D(1)}, budget='2400', floor='100', sell=selling),
        own={**rules('R'), **rules('C', currency='cny', buy=0)},
        holdings={'R': D(1)} if selling else {})
    assert plan.funding.demands
    assert [intent.uid for intent in plan.sells] == (['R'] if selling else [])
    quote = value.fx.quotes['cny']
    expired = quote.market_time + timedelta(seconds=ORDER_BOOK_MAX_AGE_SECONDS + 1)
    # Initial snapshot timestamp, quote age check and freshness validation.
    initial_times = iter((NOW, NOW, NOW))
    broker.clock = lambda: next(initial_times, expired)
    fx.reset_mock()
    fx.get_quote.side_effect = [quote, replace(quote, market_time=expired, received_time=expired)]
    open_rule = rules(quote.pair.uid, lot=quote.pair.lot_size)[quote.pair.uid]
    fx.get_trade_rules.side_effect = [open_rule, replace(open_rule, api_trade_available=False)]

    outcome = broker.execute('dst', plan, data, executor, value)

    assert (outcome.state, outcome.stage, outcome.reason) == (
        'DEFERRED', stage, 'fx_trading_unavailable')
    assert outcome.receipts == ()
    assert not data.mock_calls and not executor.mock_calls
    assert fx.mock_calls == [
        call.get_quote(quote.pair), call.get_trade_rules('dst', quote.pair),
    ] * 2


def test_currency_closes_before_second_sale_and_reports_sales_stage():
    """A required FX preflight may stop the sales queue after a filled RUB sale."""
    broker, value, plan, data, executor, fx, _ = setup_plan(
        leaf(target={'C': D(1)}, budget='2400', floor='100', sell=True),
        own={**rules('R', 'S'), **rules('C', currency='cny', buy=0)},
        holdings={'R': D(1), 'S': D(1)})
    assert plan.funding.demands and len(plan.sells) == 2
    data.get_destination.return_value = replace(
        plan.snapshot, quantities={'S': D(1)}, available_quantities={'S': D(1)})
    data.get_trade_rules.return_value = plan.rules
    executor.submit_order.side_effect = lambda _account, order: native_receipt(order)
    fx.get_trade_rules.side_effect = lambda _account, pair: replace(
        rules(pair.uid)[pair.uid], api_trade_available=not executor.submit_order.called)
    result = broker.execute('dst', plan, data, executor, value)
    assert (result.state, result.stage, result.reason) == (
        'PARTIAL', 'sales', 'fx_trading_unavailable')
    assert [item.uid for item in result.receipts] == ['R']
    executor.submit_order.assert_called_once_with('dst', plan.sells[0])


@pytest.mark.parametrize('filled_sale', [False, True])
def test_native_sale_unavailable_outcome_retains_confirmed_fills(filled_sale):
    """The same sale guard reports DEFERRED or PARTIAL at different points."""
    broker, value, plan, data, executor, _, _ = setup_plan(
        leaf(target={'Y': D(1)}, budget='2000', sell=True), own=rules('R', 'S', 'Y'),
        holdings={'R': D(1), 'S': D(1), 'Y': D(1)})
    assert [intent.uid for intent in plan.sells] == ['R', 'S']
    if not filled_sale:
        plan = replace(plan, rules={**plan.rules, **rules('R', sell=0)})
    data.get_destination.return_value = replace(
        plan.snapshot, quantities={'S': D(1), 'Y': D(1)},
        available_quantities={'S': D(1), 'Y': D(1)})
    data.get_trade_rules.return_value = {**plan.rules, **rules('S', sell=0)}
    executor.submit_order.side_effect = lambda _account, order: native_receipt(order)
    result = broker.execute('dst', plan, data, executor, value)
    assert (result.state, result.stage, result.reason) == (
        'PARTIAL' if filled_sale else 'DEFERRED', 'sales', 'sale_unavailable')
    assert [item.uid for item in result.receipts] == (['R'] if filled_sale else [])
    assert executor.submit_order.call_count == int(filled_sale)


@pytest.mark.parametrize('blocker,reason', [
    ('settlement', 'settlement_timeout'), ('fee', 'cash_attribution_unavailable'),
    ('protected_cash', 'cash_unavailable'),
])
def test_native_sale_stops_keep_filled_receipt(blocker, reason, monkeypatch):
    """Settlement and proceeds guards do not invalidate the confirmed sale."""
    broker, value, plan, data, executor, _, _ = setup_plan(
        leaf(target={'Y': D(1)}, budget='2000', sell=True), own=rules('R', 'Y'),
        holdings={'R': D(1), 'Y': D(1)}, pools=CashPools({(): {'rub': D(999)}}, {'rub': D(1)}))
    snapshot = plan.snapshot
    if blocker == 'fee':
        monkeypatch.setattr(market_module, '_sale_fee', create_autospec(
            _sale_fee, spec_set=True, return_value=False))
    if blocker != 'settlement':
        snapshot = replace(snapshot, quantities={'Y': D(1)}, available_quantities={'Y': D(1)})
    if blocker == 'protected_cash':
        snapshot = replace(snapshot, available_cash={})
    data.get_destination.return_value = snapshot
    data.get_trade_rules.return_value = plan.rules
    executor.submit_order.side_effect = lambda _account, order: native_receipt(order)
    monkeypatch.setattr(market_module, 'SETTLEMENT_TIMEOUT', 0)
    result = broker.execute('dst', plan, data, executor, value)
    assert (result.state, result.stage, result.reason) == ('PARTIAL', 'after_sales', reason)
    assert result.receipts == (native_receipt(plan.sells[0]),)
    executor.submit_order.assert_called_once_with('dst', plan.sells[0])


def test_native_buy_settlement_timeout_keeps_buy_receipt(monkeypatch):
    """Settlement before the next purchase stops with the first complete fill."""
    broker, value, plan, data, executor, _, _ = setup_plan(
        leaf(target={'A': D(1), 'B': D(1)}, budget='1000', floor='100'), own=rules('A', 'B'))
    data.get_destination.return_value = plan.snapshot
    data.get_trade_rules.return_value = plan.rules
    executor.submit_order.side_effect = lambda _account, order: native_receipt(order, '450')
    monkeypatch.setattr(market_module, 'SETTLEMENT_TIMEOUT', 0)
    result = broker.execute('dst', plan, data, executor, value)
    assert (result.state, result.stage, result.reason) == (
        'PARTIAL', 'after_buy', 'settlement_timeout')
    assert [item.uid for item in result.receipts] == ['A']
    executor.submit_order.assert_called_once()


def test_neutral_sale_reduces_old_assignments_and_does_not_restore_them_after_buy():
    """The 30/10 projection stays reduced when subsequent fresh money is higher."""
    tree = parent((leaf((0,), {'A': D(1), 'C': D(1)}, sell=True),
                   leaf((1,), {'B': D(1)})))
    marks = {'A': D(30), 'B': D(10), 'C': D(20), 'S': D(1)}
    limits = {uid: replace(rule, buy_money_amount=D(100))
              for uid, rule in rules(*marks).items()}
    plan = replace(build_order_plan(
        tree, destination({'S': D(1)}, cash='80'),
        {(0,): {'S': D(1)}, (1,): {}}, marks, limits), money={(0,): D(60), (1,): D(20)})
    sale, = plan.sells
    sold, bought = destination(cash='40'), destination({'A': D(1)}, cash='50')
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.side_effect = [sold, bought]
    data.get_trade_rules.return_value = limits
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    fill = rub_receipt(sale, cash={'rub': D(0)})
    executor.submit_order.side_effect = lambda _account, intent: (
        fill if intent.side == 'SELL' else rub_receipt(intent))

    with patch.object(execution_module, 'reconcile_rub_sale_cash', autospec=True, spec_set=True,
                      side_effect=reconcile_rub_sale_cash) as allocate:
        outcome = execute_plan('offline', plan, data, executor)

    allocate.assert_called_once()
    assert allocate.call_args.args[2] == sold.available_cash
    result = reconcile_rub_sale_cash(*allocate.call_args.args, **allocate.call_args.kwargs)
    assert result.pools == CashPools({(0,): {'rub': D(30)}, (1,): {'rub': D(10)}})
    assert not result.has_new_credit
    first = OrderIntent('A', 'BUY', 1, 1, {(0,): D(1)})
    second = OrderIntent('B', 'BUY', 1, 1, {(1,): D(1)})
    assert (outcome.state, outcome.stage, outcome.reason, outcome.receipts) == (
        'PARTIAL', 'finished', 'remaining_trade_delta',
        (fill, rub_receipt(first), rub_receipt(second)))
    assert executor.mock_calls == [
        call.submit_order('offline', intent) for intent in (sale, first, second)]
    assert data.mock_calls == [
        call.get_destination('offline'), call.get_trade_rules('offline', sorted(marks)),
    ] * 2


@pytest.mark.parametrize('cash_after_first,first_paid,buys', [
    ('0', {}, ['A']), ('55', {}, ['A']),
    ('58', {}, ['A', 'B']), ('58', {'rub': D(65)}, ['A', 'B']),
])
def test_neutral_post_sale_buy_checks_fixed_marks_against_fresh_money(
        cash_after_first, first_paid, buys):
    """Fresh aggregate money and own cap must cover the next lot at its original mark."""
    marks = {'A': D(50), 'B': D(58), 'C': D(40), 'S': D(1)}
    own = rules(*marks)
    first_rules = {**own, 'B': replace(own['B'], buy_max_lots=0)}
    next_rules = {**own, 'B': replace(own['B'], buy_max_lots=1, buy_money_amount=D(58)),
                  'C': replace(own['C'], buy_max_lots=0)}
    plan = build_order_plan(
        leaf(target=dict.fromkeys(('A', 'B', 'C'), D(1)), budget='250', sell=True),
        destination({'S': D(1)}, cash='120'), {(): {'S': D(1)}}, marks, first_rules)
    sale, = plan.sells
    first = OrderIntent('A', 'BUY', 1, 1, {(): D(1)})
    second = OrderIntent('B', 'BUY', 1, 1, {(): D(1)})
    fills = {'S': rub_receipt(sale, cash={'rub': D(0)}), 'A': rub_receipt(first, cash=first_paid),
             'B': rub_receipt(second)}
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.side_effect = [destination(cash='120'),
                                        destination({'A': D(1)}, cash=cash_after_first)]
    data.get_trade_rules.side_effect = [first_rules, next_rules]
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: fills[intent.uid]

    outcome = execute_plan('offline', plan, data, executor)

    assert (outcome.state, outcome.stage, outcome.reason, outcome.receipts) == (
        'PARTIAL', 'finished', 'remaining_trade_delta', tuple(fills[uid] for uid in ['S', *buys]))
    assert executor.mock_calls == [
        call.submit_order('offline', intent) for intent in (sale, first, second)[:1 + len(buys)]]
    assert data.mock_calls == [
        call.get_destination('offline'), call.get_trade_rules('offline', sorted(marks)),
    ] * 2


@pytest.mark.parametrize('fresh_rub,stage,reason', [
    ('60', 'finished', 'remaining_trade_delta'),
    ('19', 'after_sales', 'cash_unavailable'),
])
def test_native_sale_settlement_reconciles_old_assignments(fresh_rub, stage, reason):
    """Proportionally reconcile owned cash after SELL, provided protected cash still fits."""
    tree = parent((leaf((0,), {'R': D(1)}, budget='1000', sell=True),
                   leaf((1,), {'R': D(1)}, budget='1000', sell=True)))
    starting = CashPools({(0,): {'rub': D(60)}, (1,): {'rub': D(20)}}, {'rub': D(20)})
    broker, value, plan, data, executor, _, _ = setup_plan(
        tree, cash={'rub': D(100)}, holdings={'S': D(1)},
        owners={(0,): {'S': D(1)}, (1,): {}}, own=rules('S', 'R'), pools=starting)
    data.get_destination.return_value = replace(
        plan.snapshot, quantities={}, available_quantities={}, available_cash={'rub': D(fresh_rub)})
    data.get_trade_rules.return_value = plan.rules
    sale = replace(native_receipt(plan.sells[0]), cash={'rub': D(0)})
    executor.submit_order.return_value = sale

    with patch.object(market_module, 'reconcile_sale_cash', autospec=True, spec_set=True,
                      side_effect=reconcile_sale_cash) as credit:
        outcome = broker.execute('dst', plan, data, executor, value)

    credit.assert_called_once()
    assert credit.call_args.args[1] == starting
    assert credit.call_args.args[4] is plan.snapshot.fx_snapshot
    resolved = reconcile_sale_cash(*credit.call_args.args)
    if fresh_rub == '60':
        assert resolved.accepted
        assert resolved.pools == CashPools(
            {(0,): {'rub': D(30)}, (1,): {'rub': D(10)}}, {'rub': D(20)})
        assert resolved.unassigned == {'rub': D(0)}
        assert not resolved.has_new_credit
    else:
        assert not resolved.accepted
        assert resolved.pools == starting
        assert resolved.unassigned is None
    assert (outcome.state, outcome.stage, outcome.reason, outcome.receipts) == (
        'PARTIAL', stage, reason, (sale,))
    executor.submit_order.assert_called_once_with('dst', plan.sells[0])
    assert data.mock_calls == [
        call.get_destination('dst', valuation=value), call.get_trade_rules('dst', ['R', 'S']),
    ]


def test_native_unknown_cny_sale_does_not_fund_rub_purchase_from_other_cash():
    """An unknown shared sale may grant access only in its settlement currency."""
    broker, value, plan, data, executor, _, _ = setup_plan(
        leaf(target={'R': D(1)}, budget='1500', sell=True), cash={}, holdings={'C': D(1)},
        own={**rules('R'), **rules('C', currency='cny')})
    data.get_destination.return_value = replace(
        plan.snapshot, quantities={}, available_quantities={}, available_cash={'rub': D(900)})
    data.get_trade_rules.return_value = plan.rules
    sale = native_receipt(plan.sells[0])
    executor.submit_order.side_effect = lambda _account, intent: (
        sale if intent.side == 'SELL' else native_receipt(intent, '450'))

    outcome = broker.execute('dst', plan, data, executor, value)

    assert (outcome.state, outcome.stage, outcome.reason, outcome.receipts) == (
        'PARTIAL', 'finished', 'remaining_trade_delta', (sale,))
    executor.submit_order.assert_called_once_with('dst', plan.sells[0])


@pytest.mark.parametrize('mixed', [False, True], ids=['unassigned', 'mixed'])
def test_native_sale_fee_does_not_create_unassigned_cash_owner(mixed, caplog):
    # pylint: disable=too-many-locals
    """A full SELL from unassigned holdings keeps fees on cash-owning leaves."""
    tree = parent((leaf((0,), {'R': D(1)}, budget='1500', sell=True),
                   leaf((1,), {'R': D(1)}, budget='1500')), unassigned={'C': D(1)})
    starting = CashPools({(0,): {'rub': D(450), 'cny': D(2)}, (1,): {}})
    owners = {(): {'C': D(1)}, (0,): {'C': D(1)} if mixed else {}, (1,): {}}
    broker, value, plan, data, executor, _, _ = setup_plan(
        tree, cash={'rub': D(450), 'cny': D(2)}, holdings={'C': D(2 if mixed else 1)},
        own={**rules('C', currency='cny'), **rules('R')}, owners=owners, pools=starting)
    sale, = plan.sells
    assert sale.pieces == ({(): D(1), (0,): D(1)} if mixed else {(): D(1)})
    buy = OrderIntent('R', 'BUY', 1, 1, {(0,): D(1)})
    fills = (native_receipt(sale, '120' if mixed else '60', '2', 'cny'),
             native_receipt(buy, '450'))
    executor.submit_order.side_effect = fills
    settled = replace(plan.snapshot, quantities={}, available_quantities={},
                      available_cash={'rub': D(450), 'cny': D(1 if mixed else 2)})
    data.get_destination.side_effect = [settled, replace(
        settled, quantities={'R': D(1)}, available_quantities={'R': D(1)},
        available_cash={'cny': D(1 if mixed else 2)})]
    data.get_trade_rules.return_value = plan.rules

    with (caplog.at_level('INFO', logger='tinkoffBot'),
          patch.object(market_module, 'reconcile_sale_cash', autospec=True, spec_set=True,
                       side_effect=reconcile_sale_cash) as credit):
        outcome = broker.execute('dst', plan, data, executor, value)

    assert (outcome.state, outcome.stage, outcome.reason, outcome.receipts) == (
        'PARTIAL', 'finished', 'remaining_trade_delta', fills)
    assert executor.mock_calls == [call.submit_order('dst', item) for item in (sale, buy)]
    credit.assert_called_once()
    assert credit.call_args.args[1] == CashPools({
        (0,): {'rub': D(450), 'cny': D(1 if mixed else 2)}, (1,): {}})
    assert [message for message in caplog.messages if 'sale cash attribution' in message] == (
        ['Defer scoped purchases: sale cash attribution unavailable UID C expected_currency=cny']
        if mixed else [])


@pytest.mark.parametrize('shared', [False, True])
def test_cny_sale_funds_buy_only_after_settlement_in_authorized_scopes(shared, settlement_clock):
    # pylint: disable=too-many-locals
    """The known scoped amount and unknown shared amount have separate sources of funding."""
    tree = parent((leaf((0,), {'C2': D(1)}, budget='2040', sell=True),
                   leaf((1,), {'C2': D(1)}, budget='2040')), redistribute=shared)
    starting = CashPools({(0,): {'cny': D(1)}, (1,): {}}, {'cny': D(20)})
    broker, value, plan, data, executor, _, _ = setup_plan(
        tree, cash={'cny': D(21)}, holdings={'C': D(2)},
        owners={(0,): {'C': D(2)}, (1,): {}}, own=rules('C', 'C2', currency='cny'),
        pools=starting)
    sale, = plan.sells
    fill = replace(native_receipt(sale, '120', '1', 'cny'), cash={} if shared else {'cny': D(60)})
    settled = replace(plan.snapshot, quantities={}, available_quantities={},
                      available_cash={'cny': D(140), 'rub': D(900)})
    data.get_trade_rules.return_value = plan.rules
    executor.submit_order.side_effect = lambda _account, intent: (
        fill if intent.side == 'SELL'
        else native_receipt(intent, str(60 * intent.lots), currency='cny'))

    with patch.object(market_module, 'reconcile_sale_cash', autospec=True, spec_set=True,
                      side_effect=reconcile_sale_cash) as credit:
        def fresh(_account, *, valuation):
            assert valuation is value
            credit.assert_not_called()
            executor.submit_order.assert_called_once_with('dst', sale)
            return plan.snapshot if data.get_destination.call_count == 1 else settled

        data.get_destination.side_effect = fresh
        outcome = broker.execute('dst', plan, data, executor, value)

    credit.assert_called_once()
    _, initial, availability, limits, fx, facts = credit.call_args.args
    assert initial == (
        CashPools({(0,): {'cny': D(0)}, (1,): {}}, {'cny': D(20)}) if shared else starting)
    assert availability == settled.available_cash
    assert limits == {(0,): D(2040), (1,): D(2040)}
    assert fx is plan.snapshot.fx_snapshot and not credit.call_args.kwargs
    fact, = facts
    assert (fact.pieces, fact.currency, fact.cash) == (sale.pieces, 'cny', fill.cash)
    settled_cash = reconcile_sale_cash(*credit.call_args.args)
    assert settled_cash.pools == CashPools(
        {(0,): {'cny': D(60 if shared else 61)}, (1,): {'cny': D(60)} if shared else {}},
        {'cny': D(20)})
    assert settled_cash.unassigned == {'cny': D(0 if shared else 59), 'rub': D(900)}
    assert bool(settled_cash.shared_cash) is shared
    assert bool(settled_cash.sale_credits) is (not shared)
    pieces = {(0,): D(1), (1,): D(1)} if shared else {(0,): D(1)}
    purchase = OrderIntent('C2', 'BUY', len(pieces), 1, pieces)
    assert executor.mock_calls == [
        call.submit_order('dst', sale), call.submit_order('dst', purchase),
    ]
    assert outcome.receipts == (
        fill, native_receipt(purchase, str(60 * len(pieces)), currency='cny'))
    assert (outcome.state, outcome.stage, outcome.reason) == (
        'FINISHED' if shared else 'PARTIAL', 'finished',
        'queue_completed' if shared else 'remaining_trade_delta')
    assert data.mock_calls == [
        call.get_destination('dst', valuation=value), call.get_trade_rules('dst', ['C', 'C2']),
    ] * 2
    settlement_clock.sleep.assert_called_once_with(2)


def test_native_partial_sale_never_reaches_settlement_or_buy(settlement_clock, monkeypatch):
    """A partial sale remains an execution error and supplies no cash facts."""
    broker, value, plan, data, executor, _, _ = setup_plan(
        leaf(target={'R': D(1)}, budget='2000', sell=True), cash={}, holdings={'C': D(2)},
        own={**rules('R'), **rules('C', currency='cny')})
    sale, = plan.sells
    pending = replace(native_receipt(sale, status='PARTIALLYFILL'), lots_executed=1)
    executor.submit_order.return_value = pending
    executor.get_order_state.return_value = pending
    monkeypatch.setattr(execution_module, 'SETTLEMENT_TIMEOUT', 3)

    with (patch.object(market_module, 'reconcile_sale_cash', autospec=True,
                       spec_set=True) as credit,
          pytest.raises(OrderExecutionError, match='not fully confirmed') as caught):
        broker.execute('dst', plan, data, executor, value)

    assert execution_module.confirmed_receipts_from_error(caught.value) is None
    credit.assert_not_called()
    assert not data.mock_calls
    assert executor.mock_calls == [
        call.submit_order('dst', sale), call.get_order_state('dst', pending.order_id),
    ]
    assert settlement_clock.sleep.call_args_list == [call(2), call(1)]


def test_native_buy_without_sales_rejects_unavailable_initial_cash():
    """Positive demand alone leaves the existing no-SELL cash guard in force."""
    broker, value, plan, data, executor, _, _ = setup_plan()
    assert plan.funding.demands and not plan.sells
    plan = replace(plan, snapshot=replace(plan.snapshot, available_cash={}))

    with patch.object(market_module, 'reconcile_sale_cash', autospec=True, spec_set=True) as credit:
        outcome = broker.execute('dst', plan, data, executor, value)

    assert (outcome.state, outcome.stage, outcome.reason, outcome.receipts) == (
        'DEFERRED', 'before_buys', 'cash_unavailable', ())
    credit.assert_not_called()
    assert not executor.mock_calls
    assert not data.mock_calls


def test_shared_fx_fill_cannot_debit_one_owner_using_another_owners_cash():
    """The FX amount fits combined cash but exceeds the first owner's RUB limit."""
    tree = parent((leaf((0,), {'C': D('.5')}, budget='500', floor='50'),
                   leaf((1,), {'C': D('.5')}, budget='500', floor='50')))
    starting = CashPools({(0,): {'rub': D(420)}, (1,): {'rub': D(500)}})
    broker, value, plan, data, executor, _, _ = setup_plan(
        tree, cash={'rub': D(920)}, pools=starting, owners={(0,): {}, (1,): {}},
        own=rules('C', currency='cny', buy=0))
    exchange, = plan.funding.exchanges
    assert exchange.base_contributions == {(0,): D('32.5'), (1,): D('32.5')}
    intent = OrderIntent(exchange.uid, exchange.side, exchange.lots, exchange.lot_size,
                         dict(exchange.base_contributions))
    fill = native_receipt(intent, '840', '10')
    data.get_destination.return_value = replace(
        plan.snapshot, available_cash={'rub': D(70), 'cny': D(65)})
    data.get_trade_rules.return_value = rules('C', currency='cny', buy=1)
    executor.submit_order.return_value = fill

    with patch.object(market_module, '_exchange_cash', autospec=True, spec_set=True,
                      side_effect=_exchange_cash) as cash:
        result = broker.execute('dst', plan, data, executor, value)

    assert (result.state, result.stage, result.reason, result.receipts) == (
        'PARTIAL', 'after_exchange', 'cash_attribution_unavailable', (fill,))
    executor.submit_order.assert_called_once_with('dst', intent)
    assert not data.mock_calls
    cash.assert_called_once()
    assert cash.call_args.args[0].cash is plan.funding.cash
    assert plan.funding.cash == starting


@pytest.mark.parametrize('reverse', [False, True])
def test_shared_fx_debit_limit_rejects_rounding_residual_atomically(reverse):
    """The planned limit can bind even when all three owners have sufficient cash."""
    paths = ((0,), (1,), (2,))
    tree = parent(tuple(leaf(path, {'C': D(1)}, budget='1000', floor='120') for path in paths))
    starting = CashPools({path: {'rub': D(1000)} for path in paths})
    _, value, plan, _, _, _, _ = setup_plan(
        tree, cash={'rub': D(3000)}, pools=starting, owners={path: {} for path in paths},
        own=rules('C', currency='cny', buy=0))
    exchange, = plan.funding.exchanges
    assert exchange.base_contributions == dict.fromkeys(paths, D(65))
    actual = split_cash(D(2350), (D(65), D(65), D(65)))
    assert actual == (D('783.3333333333333333333333334'),
                      D('783.3333333333333333333333333'),
                      D('783.3333333333333333333333333'))
    debit_limits = {paths[0]: {'rub': actual[1]}, paths[1]: {'rub': actual[1]},
                    paths[2]: {'rub': actual[2]}}
    order = paths[::-1] if reverse else paths
    exchange = replace(exchange, base_contributions={path: D(65) for path in order},
                       debit_limits={path: debit_limits[path] for path in order})
    intent = OrderIntent(exchange.uid, exchange.side, exchange.lots, exchange.lot_size,
                         dict(exchange.base_contributions))
    fill = native_receipt(intent, '2340', '10')
    ledger = _Ledger(starting, plan.ownership, {})

    assert not _exchange_cash(ledger, exchange, fill, value.fx)
    assert ledger.cash is starting
