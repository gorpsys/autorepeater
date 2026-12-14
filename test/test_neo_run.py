"""Offline checks through the normal Runner and explicit order plan."""
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from functools import partial
from unittest.mock import create_autospec

import pytest

from autorepeater import execution_market, read_budget, runner
from autorepeater.cash_facts import MoneyAmount, OrderAmounts
from autorepeater.execution import (
    ExecutionReceipt, ExecutionState, OrderExecutionError, OrderExecutor, OrderNotSubmittedError,
)
from autorepeater.execution_data import (
    ActiveOrder, ExecutionData, ExecutionDataError, ExecutionSnapshot, TradeRules,
)
from autorepeater.fx_data import FxData, ORDER_BOOK_MAX_AGE_SECONDS
from autorepeater.neo_config import NeoConfig
from autorepeater.repeater import AutoRepeater
from autorepeater.strategies import prepare_strategy
from autorepeater.strategy_contract import create_strategy
from autorepeater.strategy_data import (
    InstrumentInfo, InstrumentMatch, InstrumentType, PortfolioEntry, PortfolioSnapshot,
)
from autorepeater.tinvest_strategy_data import TInvestStrategyData
from autorepeater.valuation import SaleFeeEstimate, SecurityData, SellQuote, ValuationSources


BOOK_TIME = datetime(2026, 12, 13, 5, tzinfo=UTC)


@pytest.fixture(name='ports')
def fixture_ports(monkeypatch):
    """Keep SDK construction and writes offline, with strict typed port doubles."""
    data = create_autospec(TInvestStrategyData(object()), spec_set=True)
    execution = create_autospec(ExecutionData, instance=True, spec_set=True)
    executor = create_autospec(OrderExecutor, instance=True, spec_set=True)
    securities = create_autospec(SecurityData, instance=True, spec_set=True)
    fx = create_autospec(FxData, instance=True, spec_set=True)
    data.valuation_sources = ValuationSources(fx, securities)
    data.find_instruments.return_value = [InstrumentMatch(
        'future', 'BTCUSDperpA', 'NEO', InstrumentType.FUTURE, 'SPBDMFUT')]
    data.get_instrument.return_value = InstrumentInfo(
        'future', 'BTCUSDperpA', 'NEO', InstrumentType.FUTURE, 'SPBDMFUT', 1, 'rub', True)
    execution.get_active_orders.return_value = ()
    execution.with_availability.side_effect = lambda _account, sample, **_kwargs: sample
    rules = {
        'future': TradeRules(1, 'rub', True, True, D(0), 0, 5,
                             InstrumentType.FUTURE, 'SPBDMFUT'),
        'share': TradeRules(1, 'rub', True, True, D(0), 0, 5, InstrumentType.SHARE),
    }
    execution.get_trade_rules.side_effect = lambda _id, uids, **_kw: {
        uid: rules[uid] for uid in uids}
    securities.get_cash_currency.return_value = 'rub'
    securities.get_sell_quote.return_value = SellQuote(
        ((D(10), 5),), D(0), BOOK_TIME, InstrumentType.SHARE)
    securities.estimate_sale_fee.return_value = SaleFeeEstimate(D(10), D('0.5'), 1)
    monkeypatch.setattr(runner, '_create_sdk_client',
                        lambda *_args, **_kw: nullcontext(object()))
    monkeypatch.setattr(runner, 'TInvestStrategyData', lambda _sdk: data)
    monkeypatch.setattr(runner, 'TInvestExecutionData', lambda _sdk, _data: execution)
    monkeypatch.setattr(runner, 'TInvestOrderExecutor', lambda _sdk: executor)
    monkeypatch.setattr(runner, 'ExecutionMarket',
                        partial(execution_market.ExecutionMarket, clock=lambda: BOOK_TIME))
    return data, execution, executor, securities, fx


def snapshot(future, shares, rub):
    """Report signed RUB alongside unrelated spendable availability."""
    rows = [PortfolioEntry('share', InstrumentType.SHARE, 'rub', D(0), D(shares), '')]
    holdings = {'share': D(shares)}
    if future:
        rows.append(PortfolioEntry('future', InstrumentType.FUTURE, 'rub', D(0), D(future), ''))
        holdings['future'] = D(future)
    if rub is not None:
        rows.append(PortfolioEntry('cash', InstrumentType.CURRENCY, 'rub', D(1), D(rub), ''))
    return ExecutionSnapshot(
        PortfolioSnapshot(tuple(rows)), D(0), holdings, {}, {'rub': D(0)}, holdings, (), True)


def launch(*, hour=9, debug=False, calendar=None, target_lots=1, **options):
    """Pass a fixed aware calendar time independently of the quote clock."""
    fixed = datetime(2026, 12, 13, hour, 0, tzinfo=UTC)
    params = runner.RunnerParams(debug=debug, calendar_clock=calendar or (lambda: fixed))
    prepared = prepare_strategy('NEO', 'btcusdperpa')
    if target_lots != 1:
        config = prepared.prepared_source
        assert isinstance(config, NeoConfig)
        prepared = replace(prepared, prepared_source=replace(config, target_lots=target_lots))
    return runner.Runner('synthetic', prepared, 'dst', params, **options).run_sync()


def test_runner_converges_buy_then_covers_from_signed_cash(ports):
    """The confirmed futures fill and a covering SELL complete within one call."""
    _, execution, executor, securities, fx = ports
    state = snapshot(0, 5, 0)
    deficit = D(20)

    def submit(account, intent):
        nonlocal state
        assert account == 'dst'
        if intent.side == 'BUY':
            assert (intent.uid, intent.lots) == ('future', 1)
            assert not any(call.kwargs.get('need_available')
                           for call in execution.get_destination.call_args_list)
            securities.get_sell_quote.assert_not_called()
            state = snapshot(1, 5, -deficit)
            return ExecutionReceipt('future', 'BUY', 'buy', 'FILL', 1, 1, {})
        assert (intent.uid, intent.lots) == ('share', 3)
        proceeds, fee = D(10) * intent.lots, D('0.50') * intent.lots
        state = snapshot(1, 5 - intent.lots, proceeds - fee - deficit)
        amounts = OrderAmounts('share', 'SELL', 'sell', intent.lots,
                               MoneyAmount('rub', proceeds), MoneyAmount('rub', fee))
        return ExecutionReceipt('share', 'SELL', 'sell', 'FILL', intent.lots,
                                intent.lots, {}, amounts)

    execution.get_destination.side_effect = lambda *_args, **_kw: state
    executor.submit_order.side_effect = submit
    outcome = launch()
    assert outcome.state == ExecutionState.FINISHED
    assert [receipt.side for receipt in outcome.receipts] == ['BUY', 'SELL']
    amounts = outcome.receipts[1].amounts
    assert amounts is not None and amounts.executed_commission == MoneyAmount('rub', D('1.50'))
    assert execution.get_active_orders.call_count == 3
    securities.estimate_sale_fee.assert_called_once()
    securities.get_security_quote.assert_not_called()
    assert fx.mock_calls == []


@pytest.mark.parametrize('final_orders, reason', [
    (ExecutionDataError('read failure'), 'orders_unconfirmed'),
    ((None,), 'orders_unconfirmed'),
    (TimeoutError(), 'deadline'),
])
def test_following_submission_requires_confirmed_order_list(ports, final_orders, reason):
    """A definite BUY fill survives failure of the next order-list barrier."""
    _, execution, executor, _, _ = ports
    initial, settled = snapshot(0, 5, 0), snapshot(1, 5, -17)
    execution.get_destination.side_effect = lambda *_a, **_kw: (
        settled if executor.submit_order.called else initial)
    receipt = ExecutionReceipt('future', 'BUY', 'buy', 'FILL', 1, 1, {})
    executor.submit_order.return_value = receipt
    execution.get_active_orders.side_effect = [(), (), final_orders]
    outcome = launch()
    assert (outcome.state, outcome.stage, outcome.reason) == (
        ExecutionState.PARTIAL, 'readiness', reason)
    assert outcome.receipts == (receipt,)
    executor.submit_order.assert_called_once()
    assert execution.get_active_orders.call_count == 3


def test_settled_buy_without_deficit_uses_no_further_order_list(ports):
    """Read active orders only for an actual candidate, even after a confirmed fill."""
    _, execution, executor, securities, _ = ports
    execution.get_destination.side_effect = [snapshot(0, 5, 0), snapshot(0, 5, 0),
                                             snapshot(1, 5, 0)]
    receipt = ExecutionReceipt('future', 'BUY', 'buy', 'FILL', 1, 1, {})
    executor.submit_order.return_value = receipt
    outcome = launch()
    assert outcome.state == ExecutionState.FINISHED
    assert outcome.receipts == (receipt,)
    assert execution.get_active_orders.call_count == 2
    securities.get_sell_quote.assert_not_called()


def test_preflight_active_orders_short_circuits_strategy_snapshot(ports):
    """An active account order blocks all effects before strategy broker reads."""
    data, execution, executor, _, _ = ports
    execution.get_active_orders.return_value = (ActiveOrder('id', 'share', 'NEW', 1, 0),)
    outcome = launch()
    assert outcome.state == ExecutionState.DEFERRED
    assert outcome.reason == 'active_order'
    data.find_instruments.assert_not_called()
    execution.get_destination.assert_not_called()
    executor.submit_order.assert_not_called()


def test_runner_debug_uses_same_final_barrier(ports):
    """Debug performs the fresh order guard and stops immediately before submission."""
    _, execution, executor, securities, _ = ports
    execution.get_destination.return_value = snapshot(0, 5, -17)
    outcome = launch(debug=True)
    assert (outcome.state, outcome.stage, outcome.reason) == (
        ExecutionState.NOOP, 'planning', 'no_execution')
    assert execution.get_active_orders.call_count == 2
    executor.submit_order.assert_not_called()
    securities.get_sell_quote.assert_not_called()


def test_runner_debug_rejects_an_intent_that_differs_from_final_validation(ports, monkeypatch):
    """Dry-run performs the live plan/intent comparison after the fresh barrier."""
    _, execution, executor, _, _ = ports
    execution.get_destination.return_value = snapshot(0, 5, 0)
    build = execution_market.build_order_plan

    def changed_preview(*args, **kwargs):
        return replace(build(*args, **kwargs), buys=())

    monkeypatch.setattr(execution_market, 'build_order_plan', changed_preview)
    with pytest.raises(ValueError, match='must match the validated quantity plan'):
        launch(debug=True)
    executor.submit_order.assert_not_called()


def test_direct_repeater_applies_a_scoped_budget_without_runner(ports, monkeypatch):
    """The direct entry point supplies the same shared budget to retrying SDK reads."""
    data, execution, executor, securities, fx = ports
    engine = AutoRepeater(create_strategy(prepare_strategy('NEO', 'btcusdperpa')),
                          data, execution, executor, market=execution_market.ExecutionMarket(
                              fx, securities))
    monkeypatch.setattr('autorepeater.quantity_pass.monotonic', lambda: 10)
    monkeypatch.setattr(read_budget, 'monotonic', lambda: 10)

    def check_budget(_account):
        assert read_budget.remaining_read_timeout() == 89
        return (ActiveOrder('id', 'share', 'NEW', 1, 0),)

    execution.get_active_orders.side_effect = check_budget
    assert engine.sync_accounts('dst').reason == 'active_order'
    assert read_budget.remaining_read_timeout() is None
    executor.submit_order.assert_not_called()


def test_unconfirmed_position_blocks_coverage_at_deadline(ports, monkeypatch):
    """A partial ownership snapshot cannot authorize sale, even with a known RUB deficit."""
    _, execution, executor, securities, _ = ports
    execution.get_destination.return_value = replace(
        snapshot(0, 5, -17), ownership_confirmed=False)
    time = [0]
    monkeypatch.setattr('autorepeater.quantity_pass.monotonic', lambda: time[0])
    monkeypatch.setattr('autorepeater.quantity_pass.sleep', lambda seconds: time.append(
        time.pop() + seconds))
    outcome = launch(remaining_time_millis=lambda: 11_000)
    assert outcome.state == ExecutionState.DEFERRED
    assert outcome.reason == 'deadline'
    executor.submit_order.assert_not_called()
    securities.get_sell_quote.assert_not_called()


def test_initial_instrument_deadline_is_a_preparation_failure(ports, monkeypatch):
    """The deadline during initial identification stops before reading the portfolio."""
    data, execution, executor, _, _ = ports
    now = [0]
    monkeypatch.setattr('autorepeater.quantity_pass.monotonic', lambda: now[0])
    instrument = data.get_instrument.return_value

    def load_instrument(_uid):
        now[0] = 12
        return instrument

    data.get_instrument.side_effect = load_instrument
    with pytest.raises(TimeoutError, match='instrument preparation deadline'):
        launch(remaining_time_millis=lambda: 11_000)
    execution.get_active_orders.assert_called_once()
    execution.get_destination.assert_not_called()
    executor.submit_order.assert_not_called()


@pytest.mark.parametrize('failed_read', [False, True])
def test_unconfirmed_order_list_stops_before_preparation(ports, failed_read):
    """A failed list read is never treated as an empty account order list."""
    data, execution, executor, _, _ = ports
    if failed_read:
        execution.get_active_orders.side_effect = ExecutionDataError('read failure')
    else:
        execution.get_active_orders.return_value = None
    assert launch().reason == 'orders_unconfirmed'
    data.begin_snapshot.assert_not_called()
    executor.submit_order.assert_not_called()


def test_missing_market_fails_before_broker_reads(ports):
    """The shared executor must have its normal market ports."""
    data, execution, _, _, _ = ports
    data.valuation_sources = None
    with pytest.raises(ValueError, match='execution market'):
        launch()
    execution.get_active_orders.assert_not_called()


def test_invocation_requires_reserve_for_entire_order_rpc(ports):
    """Enough time to read and plan may leave too little time to place an order."""
    _, execution, executor, _, _ = ports
    execution.get_destination.return_value = snapshot(0, 5, 0)
    outcome = launch(remaining_time_millis=lambda: 10_000)
    assert (outcome.state, outcome.stage, outcome.reason) == (
        ExecutionState.DEFERRED, 'submission', 'deadline')
    executor.submit_order.assert_not_called()


def test_position_window_rechecked_after_final_order_list(ports):
    """An order-list reply may consume the last instant of the BUY window."""
    _, execution, executor, _, _ = ports
    execution.get_destination.return_value = snapshot(0, 5, 0)
    close = datetime(2026, 12, 13, 17, 0, tzinfo=UTC)
    current = [close]

    def read_orders(_account):
        if execution.get_active_orders.call_count == 2:
            current[0] += timedelta(microseconds=1)
        return ()

    execution.get_active_orders.side_effect = read_orders
    outcome = launch(calendar=lambda: current[0])
    assert (outcome.state, outcome.reason) == (ExecutionState.DEFERRED, 'position_unavailable')
    executor.submit_order.assert_not_called()


def test_position_window_checked_again_after_market_validation(ports, monkeypatch):
    """Even post-barrier local validation cannot cross the actual order window."""
    _, execution, executor, _, _ = ports
    execution.get_destination.return_value = snapshot(0, 5, 0)
    close = datetime(2026, 12, 13, 17, 0, tzinfo=UTC)
    current = [close]
    build_plan = execution_market.build_order_plan

    def validate(*args, **kwargs):
        result = build_plan(*args, **kwargs)
        current[0] = close + timedelta(microseconds=1)
        return result

    monkeypatch.setattr(execution_market, 'build_order_plan', validate)
    outcome = launch(calendar=lambda: current[0])
    assert (outcome.state, outcome.reason) == (ExecutionState.DEFERRED, 'position_unavailable')
    assert execution.get_active_orders.call_count == 2
    executor.submit_order.assert_not_called()


def test_sell_window_expires_after_fresh_cap_changes_target_volume(ports):
    """Revalidation of a changed SELL volume preserves the original closing boundary."""
    _, execution, executor, _, _ = ports
    execution.get_destination.return_value = snapshot(2, 5, 0)
    initial = execution.get_trade_rules('dst', ['future'], side='SELL')['future']
    execution.get_trade_rules.reset_mock()
    before_close = datetime(2026, 12, 13, 20, 59, 59, tzinfo=UTC)
    final_checks = [before_close, before_close]
    samples = [initial, replace(initial, sell_max_lots=1)]

    def rule(_account, _uids, *, side):
        assert side == 'SELL'
        return {'future': samples.pop(0)}

    def calendar():
        if samples:
            return before_close
        return final_checks.pop(0) if final_checks else before_close + timedelta(seconds=1)

    execution.get_trade_rules.side_effect = rule
    outcome = launch(calendar=calendar)
    assert (outcome.state, outcome.reason) == (ExecutionState.DEFERRED, 'position_unavailable')
    assert execution.get_trade_rules.call_count == 2
    execution.get_active_orders.assert_called_once()
    executor.submit_order.assert_not_called()


def test_refreshed_long_withdraws_buy_without_another_rule_read(ports):
    """A source-independent ownership change makes the proposed BUY unnecessary."""
    _, execution, executor, _, _ = ports
    execution.get_destination.side_effect = [snapshot(0, 5, 0), snapshot(1, 5, 0)]
    outcome = launch()
    assert outcome.state == ExecutionState.NOOP
    execution.get_trade_rules.assert_called_once_with('dst', ['future'], side='BUY')
    execution.get_active_orders.assert_called_once_with('dst')
    executor.submit_order.assert_not_called()


@pytest.mark.parametrize('changed, reason', [
    ({'lot': 2}, 'position_unavailable'),
    ({'bestprice_order_available': False}, 'position_unavailable'),
    ({'buy_available': False}, 'position_unavailable'),
    ({'class_code': 'incompatible'}, 'position_identity_unconfirmed'),
    ({'instrument_type': InstrumentType.SHARE}, 'position_identity_unconfirmed'),
])
def test_changed_position_rules_block_submission(ports, changed, reason):
    """Fresh rules must still allow the original identity, lot and side."""
    _, execution, executor, _, _ = ports
    old = execution.get_trade_rules('dst', ['future'], side='BUY')['future']
    execution.get_destination.return_value = snapshot(0, 5, 0)
    execution.get_trade_rules.side_effect = [{'future': old}, {'future': replace(old, **changed)}]
    assert launch().reason == reason
    executor.submit_order.assert_not_called()


@pytest.mark.parametrize('result, expected', [
    ('REJECTED', 'order_rejected'),
    ('CANCELLED', 'position_unavailable'),
    ('local_error', 'submission_not_started'),
])
def test_definite_position_result_allows_independent_coverage(ports, result, expected):
    """A definite refusal or zero execution leaves the RUB correction available."""
    _, execution, executor, _, _ = ports
    state = [snapshot(0, 4, -17)]

    def send(_account, intent):
        if intent.side == 'BUY':
            if result == 'local_error':
                raise OrderNotSubmittedError('local')
            return ExecutionReceipt(intent.uid, intent.side, 'buy', result, intent.lots, 0, {})
        state[0] = snapshot(0, 2, 2)
        return ExecutionReceipt(intent.uid, intent.side, 'sell', 'FILL', intent.lots,
                                intent.lots, {})

    execution.get_destination.side_effect = lambda *_args, **_kw: state[0]
    executor.submit_order.side_effect = send
    outcome = launch()
    assert (outcome.state, outcome.reason) == (ExecutionState.PARTIAL, expected)
    assert [call.args[1].side for call in executor.submit_order.call_args_list] == ['BUY', 'SELL']
    assert [receipt.side for receipt in outcome.receipts] == ['SELL']


@pytest.mark.parametrize('error, reason', [
    (OrderExecutionError('uncertain'), 'submission_uncertain'), (None, 'active_order'),
])
def test_uncertain_or_active_position_never_covers(ports, error, reason):
    """Do not submit a covering order while the position result is uncertain."""
    _, execution, executor, securities, _ = ports
    execution.get_destination.return_value = snapshot(0, 4, -17)
    if error is not None:
        executor.submit_order.side_effect = error
    else:
        executor.submit_order.return_value = ExecutionReceipt(
            'future', 'BUY', 'buy', 'NEW', 1, 0, {})
    assert launch().reason == reason
    executor.submit_order.assert_called_once()
    securities.get_sell_quote.assert_not_called()


def test_short_snapshot_stops_before_any_target(ports):
    """A confirmed short in the complete destination violates ownership rules."""
    _, execution, executor, _, _ = ports
    execution.get_destination.return_value = snapshot(-1, 5, -17)
    with pytest.raises(ValueError, match='short_position'):
        launch()
    executor.submit_order.assert_not_called()


@pytest.mark.parametrize('inside_sell_window', [True, False])
def test_configured_uid_reported_as_currency(ports, inside_sell_window):
    """The conflicting row prevents a required exit but never contributes to RUB."""
    _, execution, executor, securities, _ = ports
    initial = snapshot(1, 5, -17)
    rows = tuple(replace(row, instrument_type=InstrumentType.CURRENCY)
                 if row.uid == 'future' else row for row in initial.portfolio.positions)
    conflicted = replace(initial, portfolio=PortfolioSnapshot(rows))
    execution.get_destination.side_effect = lambda *_a, **_kw: (
        snapshot(1, 3, 2) if executor.submit_order.called else conflicted)
    executor.submit_order.return_value = ExecutionReceipt(
        'share', 'SELL', 'cover', 'FILL', 2, 2, {})
    minute = 57 if inside_sell_window else 0
    outcome = launch(calendar=lambda: datetime(2026, 12, 13, 20, minute, tzinfo=UTC))
    if inside_sell_window:
        assert (outcome.state, outcome.reason) == (
            ExecutionState.DEFERRED, 'position_identity_unconfirmed')
        executor.submit_order.assert_not_called()
        return
    assert outcome.state == ExecutionState.FINISHED
    executor.submit_order.assert_called_once()
    assert executor.submit_order.call_args.args[1].uid == 'share'
    assert {call.args[0] for call in securities.get_cash_currency.call_args_list} == {'cash'}


def test_unconfirmed_cash_quantity_does_not_block_position_buy(ports):
    """The independent portfolio ownership admits BUY when signed RUB is unavailable."""
    _, execution, executor, securities, _ = ports
    initial, settled = (replace(snapshot(held, 5, 0), unconfirmed_cash_uids=('unknown-rub',))
                        for held in (0, 1))
    execution.get_destination.side_effect = [initial, initial, settled]
    receipt = ExecutionReceipt('future', 'BUY', 'buy', 'FILL', 1, 1, {})
    executor.submit_order.return_value = receipt
    outcome = launch()
    assert (outcome.state, outcome.reason, outcome.receipts) == (
        ExecutionState.PARTIAL, 'cash_unknown', (receipt,))
    executor.submit_order.assert_called_once()
    securities.get_sell_quote.assert_not_called()


def test_short_in_incomplete_snapshot_waits_for_confirmed_ownership(ports, monkeypatch):
    """A partial snapshot does not establish the short as a financial fact."""
    _, execution, executor, _, _ = ports
    incomplete = replace(snapshot(-1, 5, 0), ownership_confirmed=False)
    complete = snapshot(1, 5, 0)
    monkeypatch.setattr('autorepeater.quantity_pass.sleep', lambda _seconds: None)
    execution.get_destination.side_effect = [incomplete, complete]
    assert launch().state == ExecutionState.NOOP
    assert execution.get_destination.call_count == 2
    executor.submit_order.assert_not_called()


def test_terminal_partial_buy_completes_entry(ports):
    """The observed long completes the entry for the call after a cancelled remainder."""
    _, execution, executor, _, _ = ports
    execution.get_destination.side_effect = [snapshot(0, 5, 0), snapshot(0, 5, 0),
                                             snapshot(1, 5, 0)]
    receipt = ExecutionReceipt('future', 'BUY', 'buy', 'CANCELLED', 2, 1, {})
    executor.submit_order.return_value = receipt
    outcome = launch(target_lots=2)
    assert (outcome.state, outcome.receipts) == (ExecutionState.FINISHED, (receipt,))
    executor.submit_order.assert_called_once()
    assert executor.submit_order.call_args.args[1].lots == 2


def test_unsynchronized_buy_preserves_the_fill(ports):
    """Never send a sale when the confirmed BUY has not reached the snapshot."""
    _, execution, executor, _, _ = ports
    execution.get_destination.return_value = snapshot(0, 5, -17)
    executor.submit_order.return_value = ExecutionReceipt(
        'future', 'BUY', 'buy', 'FILL', 1, 1, {})
    result = launch()
    assert (result.state, result.reason) == (ExecutionState.PARTIAL, 'unsettled_ownership')
    assert result.receipts == (executor.submit_order.return_value,)
    executor.submit_order.assert_called_once()


@pytest.mark.parametrize('rub, expected', [
    (None, (ExecutionState.DEFERRED, 'cash_unknown')),
    (0, (ExecutionState.NOOP, 'no_execution')),
])
def test_dry_run_rechecks_signed_rub_before_get_orders(ports, rub, expected, caplog):
    """A changed signed balance can withdraw a covering preview before the final list."""
    _, execution, executor, _, _ = ports
    execution.get_destination.side_effect = [snapshot(0, 5, -17), snapshot(0, 5, rub)]
    with caplog.at_level('INFO'):
        outcome = launch(hour=5, debug=True)
    assert (outcome.state, outcome.reason) == expected
    reason = 'cash_unknown' if rub is None else 'not_required'
    assert f'Coverage preview: {reason}' in caplog.text
    execution.get_active_orders.assert_called_once()
    executor.submit_order.assert_not_called()


def test_dry_run_shows_first_covering_sale_after_position_skip(ports, caplog):
    """The covering preview reaches the final order guard and stops before submission."""
    _, execution, executor, _, _ = ports
    execution.get_destination.return_value = snapshot(0, 5, -17)
    with caplog.at_level('INFO'):
        outcome = launch(hour=5, debug=True)
    assert (outcome.state, outcome.reason) == (ExecutionState.NOOP, 'no_execution')
    assert 'Explicit position stage complete: not_required' in caplog.text
    assert 'Explicit order: uid=share side=SELL lots=2' in caplog.text
    assert execution.get_active_orders.call_count == 2
    executor.submit_order.assert_not_called()


def test_dry_run_reports_first_covering_sale_final_blocker(ports, caplog):
    """The CLI preview identifies the order-list guard that halted coverage."""
    _, execution, executor, _, _ = ports
    execution.get_destination.return_value = snapshot(0, 5, -17)
    execution.get_active_orders.side_effect = [(), (ActiveOrder('pending', 'other', 'NEW', 1, 0),)]
    with caplog.at_level('INFO'):
        outcome = launch(hour=5, debug=True)
    assert (outcome.state, outcome.reason) == (ExecutionState.DEFERRED, 'active_order')
    assert 'Explicit preview stopped: stage=readiness reason=active_order' in caplog.text
    executor.submit_order.assert_not_called()


def test_changed_cover_cap_reuses_fresh_facts_before_revalidation(ports):
    """A smaller fresh sell cap requires a new plan but preserves unchanged market facts."""
    _, execution, executor, securities, _ = ports
    execution.get_destination.return_value = snapshot(0, 5, -17)
    old = execution.get_trade_rules('dst', ['share'], side='SELL')['share']
    fresh = {'share': replace(old, sell_max_lots=1)}
    execution.get_trade_rules.reset_mock()
    execution.get_trade_rules.side_effect = [{'share': old}, fresh, fresh]
    executor.submit_order.return_value = ExecutionReceipt(
        'share', 'SELL', 'sell', 'CANCELLED', 1, 0, {})
    outcome = launch(hour=5)
    assert (outcome.state, outcome.reason) == (ExecutionState.DEFERRED, 'coverage_unavailable')
    assert execution.get_trade_rules.call_count == 3
    assert executor.submit_order.call_args.args[1].lots == 1
    securities.get_sell_quote.assert_called_once()
    securities.estimate_sale_fee.assert_called_once()


def test_cover_lot_change_invalidates_cached_fee(ports):
    """A change only to lot size requires replanning without a second fee estimate."""
    _, execution, executor, securities, _ = ports
    execution.get_destination.return_value = snapshot(0, 5, -17)
    original = execution.get_trade_rules('dst', ['share'], side='SELL')['share']
    new = replace(original, lot=2)
    execution.get_trade_rules.reset_mock()
    execution.get_trade_rules.side_effect = [{'share': original}, {'share': new}]
    outcome = launch(hour=5)
    assert (outcome.state, outcome.reason) == (ExecutionState.DEFERRED, 'coverage_unavailable')
    assert execution.get_trade_rules.call_count == 2
    securities.get_sell_quote.assert_called_once()
    securities.estimate_sale_fee.assert_called_once()
    executor.submit_order.assert_not_called()


@pytest.mark.parametrize('changed_sale', [1, 2])
def test_cover_replans_when_negative_rub_changes_at_barrier(ports, changed_sale):
    """Recompute the minimum lots even while cash stays negative before each SELL."""
    _, execution, executor, securities, _ = ports
    share = execution.get_trade_rules('dst', ['share'], side='SELL')['share']
    state = snapshot(0, 5, -17 if changed_sale == 1 else -25)
    changed = False

    def read_state(*_args, **_kwargs):
        nonlocal state, changed
        if (not changed and executor.submit_order.call_count == changed_sale - 1
                and securities.get_sell_quote.call_count == changed_sale):
            state = snapshot(0, state.quantities['share'], -21)
            changed = True
        return state

    def trade_rules(_account, _uids, **_kwargs):
        cap = 2 if changed_sale == 2 and not executor.submit_order.called else 5
        return {'share': replace(share, sell_max_lots=cap)}

    def send(_account, intent):
        nonlocal state
        lots = intent.lots
        assert lots == (2 if changed_sale == 2 and executor.submit_order.call_count == 1 else 3)
        rub = next(row.quantity for row in state.portfolio.positions if row.uid == 'cash')
        state = snapshot(0, state.quantities['share'] - lots, rub + D('9.50') * lots)
        return ExecutionReceipt('share', 'SELL', f'sell-{lots}', 'FILL', lots, lots, {})

    execution.get_destination.side_effect = read_state
    execution.get_trade_rules.side_effect = trade_rules
    executor.submit_order.side_effect = send
    outcome = launch(hour=5)
    assert changed
    assert outcome.state == ExecutionState.FINISHED
    assert [item.lots_executed for item in outcome.receipts] == (
        [3] if changed_sale == 1 else [2, 3])
    securities.estimate_sale_fee.assert_called_once()


@pytest.mark.parametrize('invalid_dimensions', [False, True])
def test_expired_cover_quote_refreshes_bid_and_accrued_together(
        ports, monkeypatch, invalid_dimensions):
    """Expiry inside final GetOrders forces repricing or rejection of changed units."""
    _, execution, executor, securities, _ = ports
    current = datetime(2026, 12, 13, 5, tzinfo=UTC)
    old = execution.get_trade_rules('dst', ['share'], side='SELL')['share']
    initial = snapshot(0, 5, -20)
    bond = replace(initial.portfolio.positions[0], instrument_type=InstrumentType.BOND)
    execution.get_destination.return_value = replace(
        initial, portfolio=PortfolioSnapshot((bond, initial.portfolio.positions[1])))
    execution.get_trade_rules.side_effect = None
    execution.get_trade_rules.return_value = {
        'share': replace(old, instrument_type=InstrumentType.BOND)}
    monkeypatch.setattr(runner, 'ExecutionMarket', lambda *args, **kwargs:
                        execution_market.ExecutionMarket(*args, clock=lambda: current, **kwargs))

    def read_orders(_account):
        nonlocal current
        if execution.get_active_orders.call_count == 2:
            current += timedelta(seconds=ORDER_BOOK_MAX_AGE_SECONDS + 1)
        return ()

    def read_quote(_uid):
        if securities.get_sell_quote.call_count == 1:
            return SellQuote(((D(10), 5),), D(0), current, InstrumentType.BOND)
        if invalid_dimensions:
            raise ExecutionDataError('incompatible quote dimension')
        return SellQuote(((D(10), 5),), D(1), current, InstrumentType.BOND)

    execution.get_active_orders.side_effect = read_orders
    securities.get_sell_quote.side_effect = read_quote
    executor.submit_order.return_value = ExecutionReceipt(
        'share', 'SELL', 'sell', 'CANCELLED', 2, 0, {})
    assert launch(hour=5).reason == 'coverage_unavailable'
    assert securities.get_sell_quote.call_count == 2
    securities.estimate_sale_fee.assert_called_once()
    if invalid_dimensions:
        assert execution.get_active_orders.call_count == 2
        executor.submit_order.assert_not_called()
    else:
        assert execution.get_active_orders.call_count == 3
        executor.submit_order.assert_called_once()
        assert executor.submit_order.call_args.args[1].lots == 2


def test_each_covering_fill_refreshes_book_but_reuses_fee(ports):
    """Continue on confirmed progress while quoting each new sale from fresh depth."""
    _, execution, executor, securities, _ = ports
    old = execution.get_trade_rules('dst', ['share'], side='SELL')['share']
    execution.get_trade_rules.side_effect = lambda *_a, **_k: {
        'share': replace(old, sell_max_lots=2)}
    state = [snapshot(0, 5, -25)]

    def send(_account, intent):
        size = intent.lots
        previous = state[0].quantities['share']
        state[0] = snapshot(0, previous - size, -6 if size == 2 else 3)
        return ExecutionReceipt(intent.uid, intent.side, f'sell-{size}', 'FILL', size, size, {})

    execution.get_destination.side_effect = lambda *_args, **_kw: state[0]
    executor.submit_order.side_effect = send
    outcome = launch(hour=5)
    assert outcome.state == ExecutionState.FINISHED
    assert [receipt.lots_executed for receipt in outcome.receipts] == [2, 1]
    assert securities.get_sell_quote.call_count == 2
    securities.estimate_sale_fee.assert_called_once()


@pytest.mark.parametrize('failure, expected', [
    ('future', 'coverage_exhausted'), ('currency', 'coverage_exhausted'),
    ('missing_rule', 'coverage_unavailable'), ('inactive', 'coverage_unavailable'),
    ('wrong_type', 'coverage_unavailable'), ('quote_type', 'coverage_unavailable'),
    ('fee_read', 'coverage_unavailable'), ('fee_lot', 'coverage_unavailable'),
])
def test_coverage_skips_ineligible_and_unconfirmed_assets(ports, failure, expected):
    """Invalid sale inputs block the candidate without a submission."""
    _, execution, executor, securities, _ = ports
    old = execution.get_trade_rules('dst', ['share'], side='SELL')['share']
    current = snapshot(0, 5, -17)
    if failure == 'future':
        rows = current.portfolio.positions
        current = replace(current, portfolio=PortfolioSnapshot((
            replace(rows[0], instrument_type=InstrumentType.FUTURE), rows[1])))
    execution.get_destination.return_value = current
    replacement = {
        'currency': replace(old, currency='usd'),
        'inactive': replace(old, sell_available=False),
        'wrong_type': replace(old, instrument_type=InstrumentType.BOND),
    }.get(failure, old)
    execution.get_trade_rules.side_effect = None
    execution.get_trade_rules.return_value = (
        {} if failure == 'missing_rule' else {'share': replacement})
    if failure == 'quote_type':
        securities.get_sell_quote.return_value = SellQuote(
            ((D(10), 5),), D(0), BOOK_TIME, InstrumentType.BOND)
    if failure == 'fee_read':
        securities.estimate_sale_fee.side_effect = ExecutionDataError('commission unavailable')
    if failure == 'fee_lot':
        securities.estimate_sale_fee.return_value = SaleFeeEstimate(D(10), D('0.5'), 2)
    assert launch(hour=5).reason == expected
    executor.submit_order.assert_not_called()


def test_exhausted_coverage_needs_no_availability_read(ports):
    """Futures without any eligible shares exhaust coverage from ownership alone."""
    _, execution, executor, _, _ = ports
    execution.get_destination.return_value = snapshot(1, 0, -17)
    execution.with_availability.side_effect = TimeoutError()
    outcome = launch(hour=5)
    assert (outcome.state, outcome.reason) == (ExecutionState.NOOP, 'coverage_exhausted')
    execution.with_availability.assert_not_called()
    executor.submit_order.assert_not_called()


@pytest.mark.parametrize('positional, changes, expected', [
    (False, {'sell_max_lots': 0}, 'coverage_unavailable'),
    (False, {'lot': 0}, 'coverage_unavailable'),
    (True, {'sell_max_lots': 0}, 'position_unavailable'),
])
def test_unavailable_sell_needs_no_availability_read(ports, positional, changes, expected):
    """A known trading-rule blocker stops a SELL before reading free inventory."""
    _, execution, executor, _, _ = ports
    uid = 'future' if positional else 'share'
    rule = execution.get_trade_rules('dst', [uid], side='SELL')[uid]
    execution.get_trade_rules.side_effect = None
    execution.get_trade_rules.return_value = {uid: replace(rule, **changes)}
    execution.get_destination.return_value = (
        snapshot(1, 0, 0) if positional else snapshot(0, 5, -17))
    execution.with_availability.side_effect = TimeoutError()
    exit_time = datetime(2026, 12, 13, 20, 55, tzinfo=UTC)
    outcome = launch(hour=5, calendar=(lambda: exit_time) if positional else None)
    assert outcome.reason == expected
    execution.with_availability.assert_not_called()
    executor.submit_order.assert_not_called()


def test_futures_sell_partial_terminal_fill_retains_position_reason(ports):
    """The exit sells available own lots, reports the fill and leaves no second SELL."""
    _, execution, executor, _, _ = ports
    state = [snapshot(3, 0, 0)]

    def send(_account, intent):
        assert (intent.uid, intent.side, intent.lots) == ('future', 'SELL', 3)
        state[0] = snapshot(2, 0, 0)
        return ExecutionReceipt(intent.uid, 'SELL', 'sell', 'CANCELLED', 3, 1, {})

    execution.get_destination.side_effect = lambda *_a, **_kw: state[0]
    executor.submit_order.side_effect = send
    result = launch(calendar=lambda: datetime(2026, 12, 13, 20, 57, tzinfo=UTC))
    assert (result.state, result.reason) == (ExecutionState.PARTIAL, 'position_unavailable')
    assert len(result.receipts) == 1
    executor.submit_order.assert_called_once()


@pytest.mark.parametrize('rub, reason', [(-17, 'coverage_unavailable'), (None, 'cash_unknown')])
def test_cover_fill_without_confirmed_cash_progress_stops(ports, rub, reason):
    """A lower quantity alone never authorizes another covering sale."""
    _, execution, executor, _, _ = ports
    state = [snapshot(0, 5, -17)]

    def send(_account, intent):
        state[0] = snapshot(0, 3, rub)
        return ExecutionReceipt(intent.uid, 'SELL', 'sell', 'FILL', 2, 2, {})

    execution.get_destination.side_effect = lambda *_a, **_kw: state[0]
    executor.submit_order.side_effect = send
    result = launch(hour=5)
    assert (result.state, result.reason) == (ExecutionState.PARTIAL, reason)
    executor.submit_order.assert_called_once()


def test_short_other_uid_stops_settlement_even_with_expected_quantity_and_rub(ports):
    """A covering fill does not hide a short in a different position."""
    _, execution, executor, _, _ = ports
    initial, settled = snapshot(0, 5, -17), snapshot(-1, 3, 2)
    execution.get_destination.side_effect = lambda *_a, **_kw: (
        settled if executor.submit_order.called else initial)
    receipt = ExecutionReceipt('share', 'SELL', 'sell', 'FILL', 2, 2, {})
    executor.submit_order.return_value = receipt
    outcome = launch(hour=5)
    assert (outcome.state, outcome.reason, outcome.receipts) == (
        ExecutionState.PARTIAL, 'short_position', (receipt,))
    executor.submit_order.assert_called_once()


@pytest.mark.parametrize('late_progress', [False, True])
def test_cover_settlement_polls_for_rub_progress_within_working_deadline(
        ports, monkeypatch, late_progress):
    """The call waits for RUB to improve, bounded by the working deadline."""
    _, execution, executor, _, _ = ports
    clock = 0
    observed = []
    continue_after_reads = 4

    def advance(seconds):
        nonlocal clock
        clock += seconds

    def read_state(*_args, **_kwargs):
        if not executor.submit_order.called:
            return snapshot(0, 5, -17)
        observed.append(clock)
        if not late_progress and len(observed) == continue_after_reads:
            return snapshot(0, 3, 2)
        return snapshot(0, 3, -17)

    monkeypatch.setattr('autorepeater.quantity_pass.monotonic', lambda: clock)
    monkeypatch.setattr('autorepeater.quantity_pass.sleep', advance)
    monkeypatch.setattr('autorepeater.execution.SETTLEMENT_TIMEOUT', 30)
    execution.get_destination.side_effect = read_state
    receipt = ExecutionReceipt('share', 'SELL', 'sell', 'FILL', 2, 2, {})
    executor.submit_order.return_value = receipt
    outcome = launch(hour=5, remaining_time_millis=lambda: 12_000)
    assert outcome.receipts == (receipt,)
    executor.submit_order.assert_called_once()
    assert observed[:continue_after_reads] == [0, 2, 4, 6]
    if late_progress:
        assert (outcome.state, outcome.reason) == (ExecutionState.PARTIAL, 'deadline')
        assert clock == 11
        assert observed[-1] < clock
    else:
        assert outcome.state == ExecutionState.FINISHED
        assert clock == 6


def test_submission_reserve_overrides_preceding_definite_rejection(ports, monkeypatch, caplog):
    """A second submission needs its entire unary reserve even after a definite refusal."""
    _, execution, executor, _, _ = ports
    execution.get_destination.return_value = snapshot(0, 5, -17)
    clock = 0

    def reject(_account, intent):
        nonlocal clock
        assert intent.uid == 'future'
        clock = 2
        return ExecutionReceipt('future', 'BUY', 'buy', 'REJECTED', 1, 0, {},
                                rejection_reason='insufficient_collateral')

    monkeypatch.setattr('autorepeater.quantity_pass.monotonic', lambda: clock)
    executor.submit_order.side_effect = reject
    outcome = launch(remaining_time_millis=lambda: 12_000)
    assert (outcome.state, outcome.stage, outcome.reason) == (
        ExecutionState.DEFERRED, 'submission', 'deadline')
    assert 'order_rejected' in caplog.text
    assert 'insufficient_collateral' in caplog.text
    executor.submit_order.assert_called_once()


def test_cover_settlement_discards_a_late_successful_read(ports, monkeypatch):
    """Confirmed ownership from a read ending beyond the local interval cannot authorize more."""
    _, execution, executor, _, _ = ports
    clock = 0

    def read_state(*_args, **_kwargs):
        nonlocal clock
        if not executor.submit_order.called:
            return snapshot(0, 5, -17)
        assert read_budget.remaining_read_timeout() == 30
        clock = 31
        return snapshot(0, 3, -5)

    monkeypatch.setattr('autorepeater.quantity_pass.monotonic', lambda: clock)
    monkeypatch.setattr(read_budget, 'monotonic', lambda: clock)
    monkeypatch.setattr('autorepeater.execution.SETTLEMENT_TIMEOUT', 30)
    execution.get_destination.side_effect = read_state
    receipt = ExecutionReceipt('share', 'SELL', 'sell', 'FILL', 2, 2, {})
    executor.submit_order.return_value = receipt
    outcome = launch(hour=5)
    assert (outcome.state, outcome.reason, outcome.receipts) == (
        ExecutionState.PARTIAL, 'unsettled_ownership', (receipt,))
    executor.submit_order.assert_called_once()


def test_cover_settlement_records_new_rub_even_when_quantity_does_not_match(ports, caplog):
    """The last confirmed RUB is visible even when the fill cannot be reconciled."""
    _, execution, executor, _, _ = ports
    execution.get_destination.side_effect = lambda *_args, **_kwargs: snapshot(
        0, 5, -3 if executor.submit_order.called else -17)
    receipt = ExecutionReceipt('share', 'SELL', 'sell', 'FILL', 2, 2, {})
    executor.submit_order.return_value = receipt

    with caplog.at_level('INFO'):
        outcome = launch(hour=5)
    assert (outcome.state, outcome.reason, outcome.receipts) == (
        ExecutionState.PARTIAL, 'unsettled_ownership', (receipt,))
    assert 'Last confirmed RUB for coverage: -3' in caplog.text
    assert execution.with_availability.call_count == 2
