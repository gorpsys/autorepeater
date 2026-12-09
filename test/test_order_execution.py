"""SDK boundary and one-pass stopping rules, using offline fakes only."""
from dataclasses import replace
from decimal import Decimal as D
import inspect
import logging
from types import SimpleNamespace
from unittest.mock import Mock, call, create_autospec, patch

from test.test_order_plan import destination, leaf, parent, rules

import pytest
from grpc import StatusCode
from t_tech.invest import OrderDirection, OrderType, OrderExecutionReportStatus
from t_tech.invest.exceptions import RequestError
from t_tech.invest import MoneyValue, OrderState, PostOrderResponse
from t_tech.invest.services import OrdersService

from autorepeater import cash_pools, reporting
from autorepeater.execution_data import ExecutionData, ExecutionDataError
from autorepeater.execution import (
    ExecutionReceipt, OrderExecutionError, OrderExecutor, execute_plan,
)
from autorepeater.order_execution import TInvestOrderExecutor
from autorepeater.order_intent import OrderIntent
from autorepeater.order_plan import OrderPlan, build_order_plan
from autorepeater import execution as execution_module


@pytest.fixture(name='clock')
def fixture_clock(monkeypatch):
    """Deterministic polling without real sleeps or network requests."""
    state = SimpleNamespace(now=0)

    def advance(seconds):
        state.now += seconds
    sleeper = Mock(side_effect=advance)
    monkeypatch.setattr(execution_module, 'SETTLEMENT_TIMEOUT', 5)
    monkeypatch.setattr(execution_module, 'monotonic', lambda: state.now)
    monkeypatch.setattr(execution_module, 'sleep', sleeper)
    return sleeper


def sale_plan():
    """Two independent sale UIDs and a purchase, no presumed sale proceeds."""
    return build_order_plan(leaf(target={'Y': D(10)}, budget='100', sell=True),
                            destination({'X': D(10), 'Z': D(10)}, cash='10'),
                            {(): {'X': D(10), 'Z': D(10)}},
                            {'X': D(1), 'Y': D(1), 'Z': D(1)}, rules('X', 'Y', 'Z'))


def test_injected_order_ids_are_generated_once_per_submission() -> None:
    """Explicit IDs remain deterministic without patching UUID internals."""
    orders = create_autospec(inspect.unwrap(OrdersService), instance=True, spec_set=True)
    orders.post_order.side_effect = [PostOrderResponse(
        instrument_uid=uid, direction=OrderDirection.ORDER_DIRECTION_SELL,
        order_id='broker-id', lots_requested=10, lots_executed=10,
        execution_report_status=OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL)
        for uid in ('X', 'Z')]
    factory = Mock(side_effect=['first-id', 'second-id'])
    executor = TInvestOrderExecutor(SimpleNamespace(orders=orders), order_id_factory=factory)
    intents = sale_plan().sells
    for intent in intents:
        executor.submit_order('dst', intent)
    assert factory.mock_calls == [call(), call()]
    assert orders.mock_calls == [call.post_order(
        account_id='dst', instrument_id=intent.uid, quantity=intent.lots,
        direction=OrderDirection.ORDER_DIRECTION_SELL,
        order_type=OrderType.ORDER_TYPE_BESTPRICE, order_id=order_id)
        for intent, order_id in zip(intents, ['first-id', 'second-id'])]


def test_invalid_intent_does_not_consume_order_id() -> None:
    """Reject invalid intent before generating or submitting an ID."""
    factory = Mock(return_value='unused')
    orders = create_autospec(inspect.unwrap(OrdersService), instance=True, spec_set=True)
    executor = TInvestOrderExecutor(SimpleNamespace(orders=orders), order_id_factory=factory)
    with pytest.raises(ValueError):
        executor.submit_order('dst', replace(sale_plan().sells[0], lots=0))
    factory.assert_not_called()
    assert orders.mock_calls == []


def test_injected_order_id_is_reused_when_api_quota_is_exhausted() -> None:
    """Quota retries keep the factory's single ID for the same submission."""
    orders = create_autospec(inspect.unwrap(OrdersService), instance=True, spec_set=True)
    orders.post_order.side_effect = [
        RequestError(StatusCode.RESOURCE_EXHAUSTED, 'quota', None),
        PostOrderResponse(instrument_uid='X', direction=OrderDirection.ORDER_DIRECTION_SELL,
                          order_id='broker-id', lots_requested=10, lots_executed=10,
                          execution_report_status=OrderExecutionReportStatus.
                          EXECUTION_REPORT_STATUS_FILL),
    ]
    factory = Mock(return_value='request-id')
    executor = TInvestOrderExecutor(SimpleNamespace(orders=orders), order_id_factory=factory)
    intent = sale_plan().sells[0]
    with patch('autorepeater.tinvest_requests.time.sleep') as sleeper:
        result = executor.submit_order('dst', intent)
    factory.assert_called_once_with()
    sleeper.assert_called_once_with(10)
    assert result.order_id == 'broker-id'
    assert orders.mock_calls == [call.post_order(
        account_id='dst', instrument_id=intent.uid, quantity=intent.lots,
        direction=OrderDirection.ORDER_DIRECTION_SELL,
        order_type=OrderType.ORDER_TYPE_BESTPRICE, order_id='request-id')] * 2


def receipt(intent, status='FILL', requested=None, executed=None, cash=None):
    """Receipt never declares guessed net proceeds."""
    return ExecutionReceipt(intent.uid, intent.side, 'id', status,
                            intent.lots if requested is None else requested,
                            intent.lots if executed is None else executed, cash or {})


@pytest.mark.parametrize('status', ['NEW', 'PARTIALLYFILL', 'REJECTED', 'CANCELLED',
                                    'UNSPECIFIED', 'unknown'])
def test_nonfill_sale_stops_remaining_sells_and_all_buys(status):
    """nonfill sale stops remaining sells and all buys."""
    executor = Mock()
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent, status)
    data = Mock()
    with pytest.raises(OrderExecutionError):
        execute_plan('offline', sale_plan(), data, executor)
    assert executor.submit_order.call_count == 1
    data.get_destination.assert_not_called()


@pytest.mark.parametrize('requested,executed', [(9, 10), (10, 9), (11, 11), (True, 10)])
def test_both_counts_must_match_submitted(requested, executed):
    """both counts must match submitted."""
    executor = Mock()
    executor.submit_order.side_effect = lambda _account, intent: receipt(
        intent, requested=requested, executed=executed)
    with pytest.raises(OrderExecutionError):
        execute_plan('offline', sale_plan(), Mock(), executor)
    assert executor.submit_order.call_count == 1


def test_fresh_money_and_caps_replan_no_fake_proceeds(caplog):
    """fresh money and caps replan no fake proceeds."""
    executor = Mock()
    caplog.set_level('INFO', logger='tinkoffBot')
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent)
    data = Mock()
    data.get_destination.return_value = destination(cash='3')
    data.get_trade_rules.return_value = rules('X', 'Y', 'Z', buy=2)
    plan = sale_plan()
    reporting.print_rebalance_plan(plan, debug=False)
    assert any(message.startswith('Intent UID X side=SELL lots=10 ')
               for message in caplog.messages)
    result = execute_plan('offline', plan, data, executor).receipts
    assert [(item.uid, item.side, item.lots_requested) for item in result] == [
        ('X', 'SELL', 10), ('Z', 'SELL', 10), ('Y', 'BUY', 2)]
    data.get_destination.assert_called_once_with('offline')
    assert 'Submitting order: account=offline uid=X side=SELL lots=10' in caplog.text
    assert 'Confirmed order: uid=X side=SELL order_id=id status=FILL requested=10 executed=10' \
        in caplog.text
    assert 'Confirmed order: uid=Y side=BUY order_id=id status=FILL requested=2 executed=2' \
        in caplog.text
    assert 'stage=finished confirmed_sells=2 confirmed_buys=1' in caplog.text


def test_fresh_active_order_defers_buys(caplog):
    """Each executed readiness check reports its own stage after confirmed sales."""
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.return_value = replace(destination(), active_orders=('old',))
    with caplog.at_level('INFO', logger='tinkoffBot'):
        assert len(execute_plan('offline', sale_plan(), data, executor).receipts) == 2
    assert [message for message in caplog.messages if message.startswith('Defer execution:')] == [
        'Defer execution: active orders or unavailable/blocked limits; '
        f'stage={stage} limits_ready=True active_orders=1 available_cash={{rub: 100.0}}'
        for stage in ('refresh', 'after_sales', 'before_buys')]
    assert 'stage=before_buys confirmed_sells=2 confirmed_buys=0' in caplog.text
    assert 'side=BUY' not in caplog.text
    data.get_destination.assert_called_once_with('offline')
    data.get_trade_rules.assert_not_called()


@pytest.mark.parametrize('guard', ['blocked', 'active', 'stale_positions'])
def test_sale_settlement_waits_for_readiness_and_matching_positions(clock, guard, caplog):
    """A transient post-sale snapshot cannot cause duplicate sales or early buys."""
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent)
    stale = destination({'X': D(10), 'Z': D(10)}, cash='30')
    transient = {
        'blocked': replace(destination(cash='30'), limits_ready=False),
        'active': replace(destination(cash='30'), active_orders=('pending',)),
        'stale_positions': stale,
    }[guard]
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.side_effect = [transient, destination(cash='30')]
    data.get_trade_rules.return_value = rules('X', 'Y', 'Z')
    with caplog.at_level('INFO', logger='tinkoffBot'):
        result = execute_plan('offline', sale_plan(), data, executor).receipts
    assert [item.side for item in result] == ['SELL', 'SELL', 'BUY']
    assert executor.submit_order.call_count == 3
    executor.get_order_state.assert_not_called()
    assert data.get_destination.call_count == 2
    clock.assert_called_once_with(2)
    assert 'Waiting for execution settlement' in caplog.text
    assert 'Execution settlement confirmed' in caplog.text
    if guard == 'stale_positions':
        assert 'uid=X expected=0.0 actual=10.0' in caplog.text


@pytest.mark.parametrize('blocked', [True, False])
def test_sale_settlement_timeout_never_funds_buys(clock, caplog, blocked):
    """Polling ends at the deadline with confirmed sales only, not guessed availability."""
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.return_value = (replace(destination(), limits_ready=False) if blocked
                                         else destination({'X': D(10)}))
    data.get_trade_rules.return_value = rules('X', 'Y', 'Z')
    with (caplog.at_level('INFO', logger='tinkoffBot'),
          patch.object(execution_module, 'reconcile_rub_sale_cash', autospec=True) as allocate):
        result = execute_plan('offline', sale_plan(), data, executor)
    allocate.assert_not_called()
    assert (result.state, result.stage, result.reason) == (
        'PARTIAL', 'after_sales', 'settlement_timeout')
    assert [item.side for item in result.receipts] == ['SELL', 'SELL']
    assert data.get_destination.call_count == 3
    assert clock.call_args_list == [call(2), call(2), call(1)]
    assert 'Execution settlement timeout' in caplog.text
    assert 'stage=before_buys confirmed_sells=2 confirmed_buys=0' in caplog.text


@pytest.mark.parametrize('guard', ['blocked', 'active', 'stale_positions'])
def test_first_filled_buy_waits_before_next_purchase(clock, guard, caplog):
    """Reproduce the cloud BUY-first stall, then finish both remaining fund purchases."""
    plan = build_order_plan(leaf(target={'A': D(2), 'B': D(2), 'C': D(2)}), destination(),
                            {(): {}}, dict.fromkeys(('A', 'B', 'C'), D(1)), rules('A', 'B', 'C'))
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent)
    first = destination({'A': D(2)}, cash='8')
    transient = {
        'blocked': replace(first, limits_ready=False),
        'active': replace(first, active_orders=('pending',)),
        'stale_positions': destination(cash='8'),
    }[guard]
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.side_effect = [
        transient, first, destination({'A': D(2), 'B': D(2)}, cash='6')]
    data.get_trade_rules.return_value = rules('A', 'B', 'C')
    with caplog.at_level('INFO', logger='tinkoffBot'):
        result = execute_plan('offline', plan, data, executor).receipts
    assert [(item.uid, item.side) for item in result] == [
        ('A', 'BUY'), ('B', 'BUY'), ('C', 'BUY')]
    assert executor.submit_order.call_count == 3
    executor.get_order_state.assert_not_called()
    assert data.get_destination.call_count == 3
    clock.assert_called_once_with(2)
    assert 'stage=after_buy' in caplog.text
    assert 'stage=finished confirmed_sells=0 confirmed_buys=3' in caplog.text


def test_buy_settlement_timeout_preserves_one_confirmed_buy(clock, caplog):
    """A permanently blocked post-BUY state cannot cause a duplicate or a second purchase."""
    plan = build_order_plan(leaf(target={'A': D(2), 'B': D(2)}), destination(),
                            {(): {}}, {'A': D(1), 'B': D(1)}, rules('A', 'B'))
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.return_value = replace(destination({'A': D(2)}), limits_ready=False)
    with caplog.at_level('INFO', logger='tinkoffBot'):
        result = execute_plan('offline', plan, data, executor)
    assert (result.state, result.stage, result.reason) == (
        'PARTIAL', 'after_buy', 'settlement_timeout')
    assert [(item.uid, item.side) for item in result.receipts] == [('A', 'BUY')]
    executor.submit_order.assert_called_once()
    assert data.get_destination.call_count == 3
    assert clock.call_args_list == [call(2), call(2), call(1)]
    assert 'stage=after_buy timeout=5' in caplog.text
    assert 'stage=between_buys confirmed_sells=0 confirmed_buys=1' in caplog.text
    assert [(record.levelno, record.message) for record in caplog.records
            if record.message.startswith('Defer execution:')] == [
        (logging.INFO,
         'Defer execution: active orders or unavailable/blocked limits; '
         f'stage={stage} limits_ready=False active_orders=0 available_cash={{rub: 100.0}}')
        for stage in ['refresh', 'after_buy'] * 3 + ['between_buys']
    ]


@pytest.mark.parametrize('initial_status', ['NEW', 'PARTIALLYFILL'])
def test_pending_sale_polls_same_order_until_fill(clock, initial_status, caplog):
    """Two pending sells become FILL without ever repeating their submissions."""
    plan = sale_plan()
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: replace(
        receipt(intent, initial_status if intent.side == 'SELL' else 'FILL',
                executed=0 if intent.side == 'SELL' else intent.lots), order_id=intent.uid)
    executor.get_order_state.side_effect = [
        replace(receipt(plan.sells[0], 'PARTIALLYFILL', executed=5), order_id='X'),
        replace(receipt(plan.sells[0]), order_id='X'),
        replace(receipt(plan.sells[1]), order_id='Z'),
    ]
    data = Mock()
    data.get_destination.return_value = destination(cash='30')
    data.get_trade_rules.return_value = rules('X', 'Y', 'Z')
    with caplog.at_level('INFO', logger='tinkoffBot'):
        result = execute_plan('offline', plan, data, executor).receipts
    assert [item.side for item in result] == ['SELL', 'SELL', 'BUY']
    assert executor.submit_order.call_count == 3
    assert executor.get_order_state.call_args_list == [
        call('offline', 'X'), call('offline', 'X'), call('offline', 'Z')]
    assert clock.call_args_list == [call(2), call(2), call(2)]
    assert 'Waiting for sale execution' in caplog.text


def test_pending_sale_timeout_stops_remaining_orders(clock, caplog):
    """A partial fill at timeout cannot authorize further sales or any purchases."""
    plan = sale_plan()
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    pending = receipt(plan.sells[0], 'PARTIALLYFILL', executed=5)
    executor.submit_order.return_value = pending
    executor.get_order_state.return_value = pending
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    with (caplog.at_level('INFO', logger='tinkoffBot'), pytest.raises(OrderExecutionError),
          patch.object(execution_module, 'reconcile_rub_sale_cash', autospec=True) as allocate):
        execute_plan('offline', plan, data, executor)
    allocate.assert_not_called()
    assert not data.mock_calls
    executor.submit_order.assert_called_once()
    assert executor.get_order_state.call_count == 2
    assert clock.call_args_list == [call(2), call(2), call(1)]
    assert 'Sale execution timeout' in caplog.text
    assert 'status=PARTIALLYFILL requested=10 executed=5' in caplog.text


@pytest.mark.parametrize('failure', ['transport', 'wrong_id', 'rejected', 'wrong_uid'])
def test_sale_poll_errors_stop_without_resubmission(clock, failure):
    """Only pending matching orders are polled; a different error fails immediately."""
    plan = sale_plan()
    executor = Mock()
    executor.submit_order.return_value = receipt(plan.sells[0], 'NEW', executed=0)
    confirmed = receipt(plan.sells[0])
    if failure == 'transport':
        executor.get_order_state.side_effect = OrderExecutionError('status transport failed')
    else:
        changes = {'wrong_id': {'order_id': 'other'}, 'rejected': {'status': 'REJECTED'},
                   'wrong_uid': {'uid': 'other'}}[failure]
        executor.get_order_state.return_value = replace(confirmed, **changes)
    data = Mock()
    with pytest.raises(OrderExecutionError):
        execute_plan('offline', plan, data, executor)
    executor.submit_order.assert_called_once()
    executor.get_order_state.assert_called_once_with('offline', 'id')
    data.get_destination.assert_not_called()
    clock.assert_called_once_with(2)


def test_sdk_order_status_read_preserves_identity_and_counts():
    """Status checks use the broker's ID and do not submit orders or guess proceeds."""
    client = Mock(spec_set=['orders'])
    client.orders = create_autospec(inspect.unwrap(OrdersService), instance=True, spec_set=True)
    client.orders.get_order_state.return_value = OrderState(
        instrument_uid='uid', direction=OrderDirection.ORDER_DIRECTION_SELL, order_id='order',
        execution_report_status=OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_PARTIALLYFILL,
        lots_requested=10, lots_executed=3)
    result = TInvestOrderExecutor(client).get_order_state('offline', 'order')
    assert result == ExecutionReceipt('uid', 'SELL', 'order', 'PARTIALLYFILL', 10, 3, {})
    client.orders.get_order_state.assert_called_once_with(account_id='offline', order_id='order')
    client.orders.post_order.assert_not_called()


@pytest.mark.parametrize('direction', [None, 'SELL', OrderDirection.ORDER_DIRECTION_UNSPECIFIED])
def test_sdk_order_status_invalid_direction_fails(direction):
    """Malformed status direction cannot be silently interpreted as a sale."""
    client = Mock()
    client.orders.get_order_state.return_value = SimpleNamespace(direction=direction)
    with pytest.raises(OrderExecutionError, match='invalid order direction'):
        TInvestOrderExecutor(client).get_order_state('offline', 'order')


def test_sdk_order_status_transport_preserves_cause():
    """Nonquota status read errors do not create an alternative sale."""
    client = Mock()
    error = RequestError(StatusCode.UNAVAILABLE, 'offline', None)
    client.orders.get_order_state.side_effect = error
    with pytest.raises(OrderExecutionError) as raised:
        TInvestOrderExecutor(client).get_order_state('offline', 'order')
    assert raised.value.__cause__ is error
    client.orders.get_order_state.assert_called_once()
    client.orders.post_order.assert_not_called()


def test_sdk_enum_conversion_at_boundary():
    """sdk enum conversion at boundary."""
    client = Mock(spec_set=['orders'])
    client.orders = create_autospec(inspect.unwrap(OrdersService), instance=True, spec_set=True)
    client.orders.post_order.return_value = PostOrderResponse(
        instrument_uid='X', direction=OrderDirection.ORDER_DIRECTION_SELL,
        order_id='id', execution_report_status=(
            OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL),
        lots_requested=10, lots_executed=10)
    intent = sale_plan().sells[0]
    with patch('autorepeater.order_execution.uuid4', return_value='request-id'):
        result = TInvestOrderExecutor(client).submit_order('offline', intent)
    assert client.orders.mock_calls == [call.post_order(
        account_id='offline', instrument_id='X', quantity=10,
        direction=OrderDirection.ORDER_DIRECTION_SELL,
        order_type=OrderType.ORDER_TYPE_BESTPRICE, order_id='request-id')]
    assert result.status == 'FILL' and not result.cash


def test_programming_error_is_not_masked():
    """programming error is not masked."""
    client = Mock()
    client.orders.post_order.side_effect = TypeError('bug')
    with pytest.raises(TypeError, match='bug'):
        TInvestOrderExecutor(client).submit_order('offline', sale_plan().sells[0])


def test_no_fake_receipt_proceeds_or_commission_price_credit():
    """no fake receipt proceeds or commission price credit."""
    client = SimpleNamespace(orders=create_autospec(
        inspect.unwrap(OrdersService), instance=True, spec_set=True))
    client.orders.post_order.return_value = PostOrderResponse(
        instrument_uid='X', direction=OrderDirection.ORDER_DIRECTION_SELL,
        order_id='id', execution_report_status=(
            OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_FILL),
        lots_requested=10, lots_executed=10, executed_order_price=MoneyValue('rub', 500, 0),
        total_order_amount=MoneyValue('rub', 4990, 0), executed_commission=MoneyValue('rub', 10, 0))
    assert not TInvestOrderExecutor(client).submit_order('offline', sale_plan().sells[0]).cash


def test_unknown_purchase_result_stops_next_purchase():
    """unknown purchase result stops next purchase."""
    plan = build_order_plan(leaf(target={'A': D(2), 'B': D(2)}), destination(),
                            {(): {}}, {'A': D(1), 'B': D(1)}, rules('A', 'B'))
    executor = Mock()
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent, 'NEW')
    with pytest.raises(OrderExecutionError):
        execute_plan('offline', plan, Mock(), executor)
    assert executor.submit_order.call_count == 1


def test_next_purchase_uses_fresh_reduced_cash_and_caps():
    """next purchase uses fresh reduced cash and caps."""
    plan = build_order_plan(leaf(target={'A': D(2), 'B': D(2)}), destination(),
                            {(): {}}, {'A': D(1), 'B': D(1)}, rules('A', 'B'))
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.return_value = destination({'A': D(2)}, cash='1')
    data.get_trade_rules.return_value = rules('A', 'B', buy=1)
    result = execute_plan('offline', plan, data, executor)
    assert (result.state, result.stage, result.reason) == (
        'PARTIAL', 'finished', 'remaining_trade_delta')
    assert [(item.uid, item.lots_requested) for item in result.receipts] == [('A', 2), ('B', 1)]


def test_scoped_sale_cannot_unlock_neighbor_money_without_permission():
    """scoped sale cannot unlock neighbor money without permission."""
    tree = parent((leaf((0,), {'A': D(10)}, budget='10', sell=True),
                   leaf((1,), {'B': D(10)}, budget='10')))
    plan = build_order_plan(tree, destination({'X': D(10)}, cash='0'),
                            {(0,): {'X': D(10)}, (1,): {}},
                            {'X': D(1), 'A': D(1), 'B': D(1)}, rules('X', 'A', 'B'))
    executor = Mock()
    executor.submit_order.side_effect = lambda _account, intent: receipt(
        intent, cash={'rub': D(10)} if intent.side == 'SELL' else {})
    data = Mock()
    data.get_destination.return_value = destination(cash='20')
    data.get_trade_rules.return_value = rules('X', 'A', 'B')
    result = execute_plan('offline', plan, data, executor).receipts
    assert [(item.uid, item.side) for item in result] == [('X', 'SELL'), ('A', 'BUY')]


@pytest.mark.parametrize('exception', [OrderExecutionError('unknown')])
def test_neutral_transport_stops_with_original_cause(exception):
    """neutral transport stops with original cause."""
    executor = Mock()
    executor.submit_order.side_effect = exception
    with pytest.raises(OrderExecutionError) as raised:
        execute_plan('offline', sale_plan(), Mock(), executor)
    assert raised.value is exception
    assert executor.submit_order.call_count == 1


def test_sdk_transport_preserves_cause_without_retry():
    """sdk transport preserves cause without retry."""
    error = RequestError(StatusCode.UNAVAILABLE, 'offline', None)
    client = Mock()
    client.orders.post_order.side_effect = error
    with pytest.raises(OrderExecutionError) as raised:
        TInvestOrderExecutor(client).submit_order('offline', sale_plan().sells[0])
    assert raised.value.__cause__ is error
    assert client.orders.post_order.call_count == 1


@pytest.mark.parametrize('response', [None, SimpleNamespace(order_id='id')])
def test_malformed_sdk_response_cannot_confirm_sale(response):
    """malformed sdk response cannot confirm sale."""
    client = Mock()
    client.orders.post_order.return_value = response
    with pytest.raises(OrderExecutionError):
        execute_plan('offline', sale_plan(), Mock(), TInvestOrderExecutor(client))
    assert client.orders.post_order.call_count == 1


def test_fresh_read_transport_stops_after_already_filled_sales():
    """A failed refresh preserves its cause and preceding accepted sales in order."""
    plan = sale_plan()
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    error = ExecutionDataError('offline refresh')
    data.get_destination.side_effect = error
    with pytest.raises(OrderExecutionError) as raised:
        execute_plan('offline', plan, data, executor)
    assert raised.value.__cause__ is error
    assert execution_module.confirmed_receipts_from_error(raised.value) == tuple(
        receipt(intent) for intent in plan.sells)
    assert executor.mock_calls == [call.submit_order('offline', order) for order in plan.sells]
    assert data.mock_calls == [call.get_destination('offline')]


@pytest.mark.parametrize('fresh', [destination({'A': D(2)}, cash='0'),
                                   replace(destination(), limits_ready=False),
                                   replace(destination(), active_orders=('pending',))])
def test_next_buy_defers_if_money_or_readiness_changes(fresh):
    """next buy defers if money or readiness changes."""
    plan = build_order_plan(leaf(target={'A': D(2), 'B': D(2)}), destination(),
                            {(): {}}, {'A': D(1), 'B': D(1)}, rules('A', 'B'))
    executor = Mock()
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent)
    data = Mock()
    data.get_destination.return_value = fresh
    data.get_trade_rules.return_value = rules('A', 'B')
    assert len(execute_plan('offline', plan, data, executor).receipts) == 1


def test_initial_active_old_order_stops_next_independent_pass(caplog):
    """initial active old order stops next independent pass."""
    plan = replace(sale_plan(), snapshot=replace(destination(), active_orders=('old',)))
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    with caplog.at_level('INFO', logger='tinkoffBot'):
        result = execute_plan('offline', plan, data, executor)
    assert (result.state, result.stage, result.reason) == (
        'DEFERRED', 'before_sales', 'snapshot_not_ready')
    assert not result.receipts
    assert not data.mock_calls and not executor.mock_calls
    assert [(record.levelno, record.message) for record in caplog.records
            if record.message.startswith('Defer execution:')] == [
        (logging.INFO, 'Defer execution: active orders or unavailable/blocked limits; '
         'stage=before_sales limits_ready=True active_orders=1 available_cash={rub: 100.0}')]


def test_sale_position_attribution_remains_fixed_after_refresh():
    """sale position attribution remains fixed after refresh."""
    tree = parent((leaf((0,), {'X': D(0), 'Y': D(20)}, budget='20', sell=True),
                   leaf((1,), {'X': D(10)}, budget='10')))
    plan = build_order_plan(tree, destination({'X': D(20)}, cash='0'),
                            {(0,): {'X': D('17.5')}, (1,): {'X': D('2.5')}},
                            {'X': D(1), 'Y': D(1)}, rules('X', 'Y', lot=10))
    assert plan.sells[0].pieces == {(0,): D(10)}
    executor = Mock()
    executor.submit_order.side_effect = lambda _account, intent: receipt(
        intent, cash={'rub': D(20)} if intent.side == 'SELL' else {})
    data = Mock()
    data.get_destination.return_value = destination({'X': D(10)}, cash='100')
    data.get_trade_rules.return_value = rules('X', 'Y', lot=10)
    receipts = execute_plan('offline', plan, data, executor).receipts
    assert [(item.uid, item.side) for item in receipts] == [
        ('X', 'SELL'), ('Y', 'BUY')]
    assert executor.submit_order.call_args.args[1].pieces == {(0,): D(10)}
    assert executor.submit_order.call_args.args[1].lots == 1


def test_nested_redistribution_permission_not_erased_by_parent():
    """nested redistribution permission not erased by parent."""
    inner = replace(parent((leaf((0, 0), {'A': D(10)}, budget='10', sell=True),
                            leaf((0, 1), {'B': D(10)}, budget='10'))), path=(0,))
    tree = parent((inner, leaf((1,), {'C': D(10)}, budget='10')), redistribute=True)
    plan = build_order_plan(tree, destination({'X': D(10)}, cash='0'),
                            {(0, 0): {'X': D(10)}, (0, 1): {}, (1,): {}},
                            dict.fromkeys(('X', 'A', 'B', 'C'), D(1)), rules('X', 'A', 'B', 'C'))
    executor = Mock()
    executor.submit_order.side_effect = lambda _account, intent: receipt(
        intent, cash={'rub': D(10)} if intent.side == 'SELL' else {})
    data = Mock()
    data.get_destination.return_value = destination(cash='30')
    data.get_trade_rules.return_value = rules('X', 'A', 'B', 'C')
    receipts = execute_plan('offline', plan, data, executor).receipts
    assert [(item.uid, item.side) for item in receipts] == [
        ('X', 'SELL'), ('A', 'BUY')]


def test_unsettled_positions_defer_and_do_not_reattribute_protected_owner():
    """unsettled positions defer and do not reattribute protected owner."""
    executor = Mock()
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent)
    data = Mock()
    data.get_destination.return_value = destination({'X': D(10)}, cash='100')
    data.get_trade_rules.return_value = rules('X', 'Y', 'Z')
    result = execute_plan('offline', sale_plan(), data, executor).receipts
    assert [item.side for item in result] == ['SELL', 'SELL']


def test_root_transfer_permission_allows_fresh_actual_money_to_sibling():
    """root transfer permission allows fresh actual money to sibling."""
    tree = parent((leaf((0,), {'A': D(10)}, budget='10', sell=True),
                   leaf((1,), {'B': D(10)}, budget='10')), redistribute=True)
    plan = build_order_plan(tree, destination({'X': D(10)}, cash='0'),
                            {(0,): {'X': D(10)}, (1,): {}},
                            {'X': D(1), 'A': D(1), 'B': D(1)}, rules('X', 'A', 'B'))
    executor = Mock()
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent)
    data = Mock()
    data.get_destination.side_effect = [destination(cash='20'),
                                        destination({'A': D(10)}, cash='10')]
    data.get_trade_rules.return_value = rules('X', 'A', 'B')
    receipts = execute_plan('offline', plan, data, executor).receipts
    assert [item.uid for item in receipts] == ['X', 'A', 'B']


def test_unassigned_fresh_money_uses_own_node_without_global_transfer_permission():
    """unassigned fresh money uses own node without global transfer permission."""
    tree = parent((leaf((0,), {'Y': D(10)}, budget='10'),), unassigned={'X': D(10)})
    plan = build_order_plan(tree, destination({'X': D(10)}, cash='0'), {(0,): {}},
                            {'X': D(1), 'Y': D(1)}, rules('X', 'Y'))
    executor = Mock()
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent)
    data = Mock()
    data.get_destination.return_value = destination(cash='10')
    data.get_trade_rules.return_value = rules('X', 'Y')
    receipts = execute_plan('offline', plan, data, executor).receipts
    assert [item.uid for item in receipts] == ['X', 'Y']


@pytest.mark.parametrize('documented', [True, False])
def test_unequal_isolated_sales_preserve_cash_origins(documented, caplog):
    """Fresh account money cannot assign one seller's proceeds to another seller."""
    tree = parent((leaf((0,), {'A': D(100)}, budget='100', sell=True),
                   leaf((1,), {'B': D(100)}, budget='100', sell=True)))
    plan = build_order_plan(tree, destination({'X': D(150), 'Y': D(50)}, cash='0'),
                            {(0,): {'X': D(150)}, (1,): {'Y': D(50)}},
                            dict.fromkeys(('A', 'B', 'X', 'Y'), D(1)), rules('A', 'B', 'X', 'Y'))
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: receipt(
        intent, cash={'rub': D(intent.lots)} if documented and intent.side == 'SELL' else {})
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.side_effect = [destination(cash='200'),
                                        destination({'A': D(100)}, cash='100'),
                                        destination({'A': D(100), 'B': D(50)}, cash='50')]
    data.get_trade_rules.return_value = rules('A', 'B', 'X', 'Y')
    with caplog.at_level('INFO', logger='tinkoffBot'):
        result = execute_plan('offline', plan, data, executor).receipts
    expected = [('X', 'SELL', 150), ('Y', 'SELL', 50)]
    if documented:
        expected += [('A', 'BUY', 100), ('B', 'BUY', 50)]
    else:
        assert any('Defer scoped purchases' in line for line in caplog.messages)
    assert [(item.uid, item.side, item.lots_requested) for item in result] == expected


def test_refresh_replaces_entire_buy_queue_with_new_candidates(caplog):
    """Show the preview before submission and confirmed amounts after replanning."""
    limits = {uid: replace(rule, buy_money_amount=D(20))
              for uid, rule in rules('A', 'B', 'C').items()}
    plan = build_order_plan(leaf(target={'A': D(1), 'B': D(2), 'C': D(1)}),
                            destination(cash='20'), {(): {}},
                            {'A': D(10), 'B': D(5), 'C': D(1)}, limits)
    assert [(item.uid, item.lots) for item in plan.buys] == [('A', 1), ('B', 2)]
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.side_effect = [destination({'A': D(1)}, cash='10'),
                                        destination({'A': D(1), 'B': D(1)}, cash='5'),
                                        destination({'A': D(1), 'B': D(1), 'C': D(1)}, cash='4')]
    data.get_trade_rules.return_value = {**limits, 'B': replace(limits['B'], buy_max_lots=1)}
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent)
    with caplog.at_level('INFO', logger='tinkoffBot'):
        reporting.print_rebalance_plan(plan, debug=False)
        executor.submit_order.assert_not_called()
        result = execute_plan('offline', plan, data, executor).receipts
    assert [(item.uid, item.lots_requested) for item in result] == [('A', 1), ('B', 1), ('C', 1)]
    assert [message for message in caplog.messages if message.startswith(
        ('Preview BUY ', 'Submitting order:', 'Confirmed order:'))] == [
            'Preview BUY uid=A lots=1 pieces={(): 1.0}',
            'Preview BUY uid=B lots=2 pieces={(): 2.0}',
            'Submitting order: account=offline uid=A side=BUY lots=1',
            'Confirmed order: uid=A side=BUY order_id=id status=FILL requested=1 executed=1',
            'Submitting order: account=offline uid=B side=BUY lots=1',
            'Confirmed order: uid=B side=BUY order_id=id status=FILL requested=1 executed=1',
            'Submitting order: account=offline uid=C side=BUY lots=1',
            'Confirmed order: uid=C side=BUY order_id=id status=FILL requested=1 executed=1',
        ]


def test_unknown_common_sale_cannot_launder_isolated_sale_cash(caplog):
    """One common seller cannot identify account money from a protected subtree."""
    inner = replace(parent((leaf((0, 0), {'A': D(100)}, budget='100', sell=True),
                            leaf((0, 1), {'B': D(100)}, budget='100'))), path=(0,))
    tree = parent((inner, leaf((1,), {'C': D(100)}, budget='100')),
                  redistribute=True, unassigned={'Z': D(50)})
    plan = build_order_plan(tree, destination({'X': D(150), 'Z': D(50)}, cash='0'),
                            {(0, 0): {'X': D(150)}, (0, 1): {}, (1,): {}},
                            dict.fromkeys(('A', 'B', 'C', 'X', 'Z'), D(1)),
                            rules('A', 'B', 'C', 'X', 'Z'))
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: receipt(intent)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.side_effect = [destination(cash='200'),
                                        destination({'A': D(100)}, cash='100')]
    data.get_trade_rules.return_value = rules('A', 'B', 'C', 'X', 'Z')
    with caplog.at_level('INFO', logger='tinkoffBot'):
        result = execute_plan('offline', plan, data, executor).receipts
    assert [(item.uid, item.side) for item in result] == [('X', 'SELL'), ('Z', 'SELL')]
    assert any('Defer scoped purchases' in line for line in caplog.messages)


@pytest.mark.parametrize('budget,held_a,held_b,price_b,cash', [
    ('125', '62', '100', '10', '38'),
    ('100', '1', '99', '0.1', '99.1'),
])
@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('credit', ['unknown', 'isolated', 'common_zero'])
def test_flat_mixed_sale_scopes_require_proven_credits(
        budget: str, held_a: str, held_b: str, price_b: str, cash: str,
        reverse: bool, credit: str, caplog: pytest.LogCaptureFixture) -> None:
    """Unassigned root proceeds cannot unlock an isolated child's unknown cash."""
    # pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
    marks = {'A': D(1), 'B': D(price_b), 'H': D(1), 'X': D(1),
             'Z': D('0.1') if price_b == '0.1' else D(1)}
    tree = parent((
        leaf((0,), {'H': D(held_a), 'A': D(budget) - D(held_a)},
             budget=budget, sell=True),
        leaf((1,), {'H': D(held_b), 'B': (D(budget) - D(held_b)) / D(price_b)},
             budget=budget),
    ), unassigned={'Z': D(1) if price_b == '0.1' else D(50)})
    tree = replace(tree, target=replace(tree.target, prices={
        uid: marks[uid] for uid in tree.target.quantities}))
    owned = {(0,): {'H': D(held_a), 'X': D(99) if price_b == '0.1' else D(38)},
             (1,): {'H': D(held_b)}}
    quantities = {'H': D(held_a) + D(held_b), 'X': owned[(0,)]['X'],
                  'Z': tree.unassigned['Z']}
    limits = rules(*marks)
    plan = build_order_plan(tree, destination(quantities, cash='0'), owned, marks, limits)
    if reverse:
        plan = replace(plan, sells=tuple(reversed(plan.sells)))
    assert [(intent.uid, intent.pieces) for intent in plan.sells] == (
        [('Z', {(): quantities['Z']}), ('X', {(0,): quantities['X']})] if reverse else
        [('X', {(0,): quantities['X']}), ('Z', {(): quantities['Z']})])
    assert plan.money == {(0,): D(0), (1,): D(0)}
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: receipt(
        intent, cash=({'rub': quantities['X']} if credit == 'isolated' and intent.uid == 'X'
                      else {'rub': D(0)} if credit == 'common_zero' and intent.uid == 'Z'
                      else {}))
    data = create_autospec(ExecutionData, instance=True, spec_set=True)

    def fresh_destination(_account):
        bought = {item.args[1].uid: D(item.args[1].lots) for item in executor.mock_calls
                  if item.args[1].side == 'BUY'}
        spent = sum((amount * marks[uid] for uid, amount in bought.items()), D(0))
        return destination({'H': quantities['H'], **bought}, cash=str(D(cash) - spent))

    data.get_destination.side_effect = fresh_destination
    data.get_trade_rules.return_value = limits
    with caplog.at_level('INFO', logger='tinkoffBot'):
        result = execute_plan('offline', plan, data, executor).receipts
    expected = [(intent.uid, 'SELL', intent.lots) for intent in plan.sells]
    if credit == 'isolated':
        expected.append(('A', 'BUY', int(quantities['X'])))
    assert [(item.uid, item.side, item.lots_requested) for item in result] == expected
    assert executor.mock_calls == [
        call.submit_order('offline', intent) for intent in plan.sells] + (
        [call.submit_order('offline', OrderIntent(
            'A', 'BUY', int(quantities['X']), 1, {(0,): quantities['X']}))]
        if credit == 'isolated' else [])
    assert data.mock_calls == [call.get_destination('offline'),
                               call.get_trade_rules('offline', sorted(marks))]
    if credit == 'unknown':
        assert any('Defer scoped purchases' in line for line in caplog.messages)


@pytest.mark.parametrize('documented', [False, True])
def test_all_common_sale_scopes_preserve_unknown_fallback_and_proven_credits(
        documented: bool) -> None:
    """Common unknown receipts allow fallback; fully proven receipts retain their caps."""
    tree = parent((leaf((0,), {'A': D(100)}, sell=True),
                   leaf((1,), {'B': D(100)})), redistribute=True, unassigned={'Z': D(50)})
    limits = rules('A', 'B', 'X', 'Z')
    plan = build_order_plan(tree, destination({'X': D(150), 'Z': D(50)}, cash='0'),
                            {(0,): {'X': D(150)}, (1,): {}},
                            dict.fromkeys(limits, D(1)), limits)
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: receipt(
        intent, cash={'rub': D(10)} if documented and intent.side == 'SELL' else {})
    amount = D(10) if documented else D(100)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    data.get_destination.side_effect = [destination(cash='200'),
                                        destination({'A': amount}, cash=str(D(200) - amount))]
    data.get_trade_rules.return_value = limits
    assert [(item.uid, item.side, item.lots_requested) for item in execute_plan(
        'offline', plan, data, executor).receipts] == [
            ('X', 'SELL', 150), ('Z', 'SELL', 50),
            ('A', 'BUY', int(amount)), ('B', 'BUY', int(amount))]
    assert executor.mock_calls == [
        *(call.submit_order('offline', intent) for intent in plan.sells),
        call.submit_order('offline', OrderIntent('A', 'BUY', int(amount), 1, {(0,): amount})),
        call.submit_order('offline', OrderIntent('B', 'BUY', int(amount), 1, {(1,): amount})),
    ]
    assert data.mock_calls == [
        call.get_destination('offline'), call.get_trade_rules('offline', sorted(limits)),
        call.get_destination('offline'), call.get_trade_rules('offline', sorted(limits)),
    ]


@pytest.mark.parametrize('cash', [{'rub': D(-1)}, {'rub': D('NaN')}, {'rub': 1}, []])
def test_invalid_confirmed_cash_stops_before_refresh(cash, caplog):
    """Malformed monetary facts cannot grant funding or permit another sale."""
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    executor.submit_order.side_effect = lambda _account, intent: replace(receipt(intent), cash=cash)
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    with caplog.at_level('ERROR', logger='tinkoffBot'), pytest.raises(
            OrderExecutionError, match='invalid receipt cash') as raised:
        execute_plan('offline', sale_plan(), data, executor)
    assert isinstance(raised.value.__cause__, ValueError)
    assert executor.submit_order.call_count == 1
    assert not data.mock_calls
    assert any('invalid confirmed cash' in line for line in caplog.messages)


def _rub_cash_plan():
    tree = parent((leaf((0,), {'A': D(100)}), leaf((1,), {'B': D(100)})),
                  unassigned={'common': D(1)})
    ownership = {(0,): {}, (1,): {}}
    common = OrderIntent('common', 'SELL', 1, 1, {(): D(1)})
    local = OrderIntent('local', 'SELL', 1, 1, {(0,): D(1)})
    return OrderPlan(tree, destination(), ownership, {}, rules('common', 'local'),
                     dict.fromkeys(ownership, D(0)), (common, local), ())


def _confirmed_rub_money(plan, snapshot, rules_after_sales, receipts):
    # pylint: disable=protected-access
    sales = execution_module._sale_proceeds(
        plan, receipts, execution_module._sale_currencies(plan))
    return execution_module._fresh_money(
        plan, plan.ownership, snapshot, rules_after_sales, sales)


def test_rub_executor_passes_ordered_sale_facts_with_planned_currency(caplog):
    """The full cash map enters allocation, with currencies fixed before settlement."""
    plan = _rub_cash_plan()
    plan = replace(plan, rules={**rules('common'), **rules('local', currency='CNY')})
    receipts = (receipt(plan.sells[0], cash={'RUB': D(60)}),
                receipt(plan.sells[1], cash={'RUB': D(0), 'cNy': D(6)}))
    limits = rules('A', 'B', 'common', 'local')
    snapshot = replace(destination(cash='80'), available_cash={'rub': D(80), 'cny': D(6)})
    with (caplog.at_level('INFO', logger='tinkoffBot'),
          patch.object(execution_module, 'reconcile_rub_sale_cash', autospec=True, spec_set=True,
                       side_effect=cash_pools.reconcile_rub_sale_cash) as allocate):
        assert _confirmed_rub_money(plan, snapshot, limits, receipts) == {
            (0,): D(30), (1,): D(30)}

    allocate.assert_called_once()
    assert allocate.call_args.args[2] == {'rub': D(80), 'cny': D(6)}
    assert allocate.call_args.kwargs == {'rub_cap': D(80)}
    common, local = allocate.call_args.args[-1]
    assert common.pieces == plan.sells[0].pieces and common.amount() == D(60)
    assert local.pieces == plan.sells[1].pieces and local.currency == 'cny'
    assert local.amount() == D(6)
    assert list(local.cash.items()) == [('rub', D(0)), ('cny', D(6))]
    assert receipts[1].cash == {'RUB': D(0), 'cNy': D(6)}
    result = cash_pools.reconcile_rub_sale_cash(
        *allocate.call_args.args, **allocate.call_args.kwargs)
    assert result.pools.total('cny') == 0
    assert result.unassigned == {'rub': D(20), 'cny': D(6)}
    assert not result.unknown_restricted
    assert not caplog.messages


@pytest.mark.parametrize('cash', [
    {'rub': D(0), 'RUB': D(60)}, {'RUB': D(60), 'rub': D(0)},
])
def test_rub_executor_rejects_duplicate_normalized_proceeds(cash):
    """An explicit zero cannot hide a second fact in the same currency."""
    plan = _rub_cash_plan()
    plan = replace(plan, sells=plan.sells[:1])
    receipts = (receipt(plan.sells[0], cash=cash),)
    with pytest.raises(ValueError, match='duplicate cash currency'):
        _confirmed_rub_money(plan, destination(cash='60'), rules('A'), receipts)


@pytest.mark.parametrize('cap,reverse,expected', [
    (90, False, (60, 30)), (90, True, (45, 45)),
    (200, False, (100, 50)), (200, True, (100, 100)),
])
def test_rub_cash_uses_own_cap_and_preserves_sale_credit_order(cap, reverse, expected):
    """The highest enabled own RUB cap bounds broker cash, and #9 preserves order."""
    plan = _rub_cash_plan()
    if reverse:
        plan = replace(plan, sells=tuple(reversed(plan.sells)))
    limits = rules('A', 'B', 'disabled', 'no-bestprice', 'zero-lots', 'foreign')
    limits['A'] = replace(limits['A'], buy_money_amount=D(70))
    limits['B'] = replace(limits['B'], buy_money_amount=D(cap))
    limits['disabled'] = replace(limits['disabled'], buy_money_amount=D(500),
                                 api_trade_available=False)
    limits['no-bestprice'] = replace(limits['no-bestprice'], bestprice_order_available=False)
    limits['zero-lots'] = replace(limits['zero-lots'], buy_max_lots=0)
    limits['foreign'] = replace(limits['foreign'], currency='cny')
    cash = destination(cash='140' if cap == 90 else '200')
    receipts = tuple(receipt(intent, cash={'rub': D(100)}) for intent in plan.sells)
    assert _confirmed_rub_money(plan, cash, limits, receipts) == {
        (0,): D(expected[0]), (1,): D(expected[1]),
    }


def test_rub_cash_shrinks_previous_assignments_when_snapshot_is_short():
    """A fresh RUB cap reduces earlier assignments proportionally without a sale."""
    plan = replace(_rub_cash_plan(), money={(0,): D(60), (1,): D(20)}, sells=())
    limits = {uid: replace(rule, buy_money_amount=D(100)) for uid, rule in rules('A', 'B').items()}

    balances = _confirmed_rub_money(plan, destination(cash='40'), limits, ())
    assert balances == {(0,): D(30), (1,): D(10)}


@pytest.mark.parametrize('common,local,expected,scoped,zero', [
    (D(0), None, 0, True, True), (D(0), D(0), 0, False, True),
    (None, None, 45, False, False),
])
def test_rub_cash_distinguishes_unknown_proceeds_and_confirmed_zero(
        common, local, expected, scoped, zero, caplog):
    # pylint: disable=too-many-arguments,too-many-positional-arguments
    """Only unknown isolated sale proceeds produce the UID-specific diagnostic."""
    plan = _rub_cash_plan()
    if common is None:
        plan = replace(plan, sells=plan.sells[:1])
    limits = {uid: replace(rule, buy_money_amount=D(90))
              for uid, rule in rules('A', 'B').items()}
    receipts = tuple(receipt(intent, cash={'rub': amount} if amount is not None else {})
                     for intent, amount in zip(plan.sells, (common, local)))
    with caplog.at_level('INFO', logger='tinkoffBot'):
        assert _confirmed_rub_money(
            plan, destination(cash='140'), limits, receipts
        ) == {(0,): D(expected), (1,): D(expected)}
    assert caplog.messages == (
        (['Defer scoped purchases: sale cash attribution unavailable UID local '
          'expected_currency=rub'] if scoped else [])
        + (['Defer scoped purchases: fresh availability has no permitted funded lot']
           if zero else [])
    )


@pytest.mark.parametrize('extra_isolated', [False, True])
def test_rub_cash_mixed_credit_uses_each_origins_scope(extra_isolated, caplog):
    """A common unknown receipt cannot use the leftover cash of a mixed known sale."""
    inner = replace(parent((leaf((0, 0), {'A': D(100)}, budget='100'),
                            leaf((0, 1), {'B': D(50)}, budget='50')), redistribute=True),
                    path=(0,))
    tree = parent((inner, leaf((1,), {'C': D(30)}, budget='30')),
                  unassigned={'common': D(1)})
    ownership = {(0, 0): {}, (0, 1): {}, (1,): {}}
    money = {(0, 0): D(20), (0, 1): D(10), (1,): D(10)}
    known = OrderIntent('known', 'SELL', 3, 1, {(0, 0): D(2), (1,): D(1)})
    common = OrderIntent('common', 'SELL', 1, 1, {(): D(1)})
    local = OrderIntent('local', 'SELL', 1, 1, {(0, 0): D(1)})
    plan = OrderPlan(tree, destination(), ownership, {},
                     rules('A', 'B', 'C', 'known', 'common', 'local'), money,
                     (known, common, local) if extra_isolated else (known, common), ())
    receipts = (receipt(known, cash={'rub': D(90)}), receipt(common))
    if extra_isolated:
        receipts += (receipt(local),)
    with caplog.at_level('INFO', logger='tinkoffBot'):
        assert _confirmed_rub_money(
            plan, destination(cash='130'), plan.rules, receipts
        ) == {(0, 0): D(60), (0, 1): D(30), (1,): D(30)}
    assert caplog.messages == (
        ['Defer scoped purchases: sale cash attribution unavailable UID local '
         'expected_currency=rub'] if extra_isolated else [])


def test_rub_buy_without_sales_uses_the_initial_snapshot(clock):
    """The first BUY uses the initial plan data without intervening reads or waits."""
    plan = build_order_plan(leaf(target={'A': D(2)}), destination(cash='2'),
                            {(): {}}, {'A': D(1)}, rules('A'))
    data = create_autospec(ExecutionData, instance=True, spec_set=True)
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    intent, = plan.buys
    executor.submit_order.return_value = receipt(intent)
    assert execute_plan('offline', plan, data, executor).receipts == (receipt(intent),)
    assert executor.mock_calls == [call.submit_order('offline', intent)]
    assert not data.mock_calls
    clock.assert_not_called()
