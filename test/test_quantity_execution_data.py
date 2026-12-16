"""Observed portfolio, limits and order-list facts for quantitative execution."""
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, call

import grpc
import pytest
from grpc import StatusCode
from t_tech.invest import RequestError, schemas as sdk
from t_tech.invest.grpc import operations_pb2
from t_tech.invest.services import OperationsService

from autorepeater.execution_data import ExecutionDataError
from autorepeater.grpc_deadline import UnaryDeadlineInterceptor
from autorepeater.strategy_data import InstrumentType, PortfolioSnapshot
from .test_tinvest_execution_data import entry, fixture_reads


__all__ = ['fixture_reads']
D = Decimal


def quantity_row(uid, kind, *, units=1, nano=0, blocked=False):
    """Construct unvalued account ownership, including a signed currency row."""
    return sdk.PortfolioPosition(
        instrument_uid=uid, instrument_type=kind, quantity=sdk.Quotation(units=units, nano=nano),
        blocked=blocked, blocked_lots=sdk.Quotation(units=0, nano=0))


@pytest.mark.parametrize('missing', ['future_quantity', 'cash_quantity', 'blocked_lots',
                                     'observer', None])
def test_quantity_portfolio_preserves_wire_presence_through_sdk(reads, missing):
    """Protobuf message omission must survive the SDK's zero-filled quotations."""
    client, _, adapter = reads
    response = operations_pb2.PortfolioResponse(account_id='account')
    future = response.positions.add(instrument_uid='future', instrument_type='futures')
    cash = response.positions.add(instrument_uid='rub', instrument_type='currency')
    if missing != 'future_quantity':
        future.quantity.SetInParent()
    if missing != 'cash_quantity':
        cash.quantity.SetInParent()
    if missing != 'blocked_lots':
        future.blocked_lots.SetInParent()
    call_details = Mock(spec=grpc.Call)
    call_details.initial_metadata.return_value = ()
    call_details.trailing_metadata.return_value = ()
    channel = Mock(spec=grpc.Channel)
    channel.unary_unary.return_value.with_call.return_value = (response, call_details)
    if missing == 'observer':
        client.operations = OperationsService(channel, ())
        with pytest.raises(ExecutionDataError, match='wire field presence'):
            adapter.get_destination('account', explicit_quantities=True, position_uid='future')
        return
    intercepted = grpc.intercept_channel(channel, UnaryDeadlineInterceptor())
    client.operations = OperationsService(intercepted, ())

    snapshot = adapter.get_destination('account', explicit_quantities=True, position_uid='future')
    assert snapshot.ownership_confirmed is (missing != 'future_quantity')
    assert snapshot.quantities == ({} if missing == 'future_quantity' else {'future': D(0)})
    assert snapshot.unconfirmed_cash_uids == (('rub',) if missing == 'cash_quantity' else ())
    if missing != 'future_quantity':
        assert snapshot.portfolio.positions[0].blocked_lots == (
            None if missing == 'blocked_lots' else D(0))
    channel.unary_unary.return_value.with_call.assert_called_once()


def test_quantity_snapshot_keeps_configured_uid_and_signed_cash_without_get_positions(reads):
    """A bad currency row is isolated and a false currency type for NEO stays visible."""
    client, _, adapter = reads
    unconfirmed = quantity_row('unknown', 'currency')
    unconfirmed.quantity = None
    client.operations.get_portfolio.return_value = sdk.PortfolioResponse(positions=[
        quantity_row('future', 'currency', units=2),
        quantity_row('rub', 'currency', units=-1, nano=-1), unconfirmed])
    snapshot = adapter.get_destination('account', explicit_quantities=True, position_uid='future')
    assert snapshot.ownership_confirmed and snapshot.limits_ready
    assert snapshot.quantities == {'future': D(2)}
    assert snapshot.portfolio.positions[0].instrument_type is InstrumentType.CURRENCY
    assert snapshot.portfolio.positions[1].quantity == D('-1.000000001')
    assert snapshot.unconfirmed_cash_uids == ('unknown',)
    assert snapshot.marks == snapshot.available_cash == snapshot.available_quantities == {}
    client.operations.get_positions.assert_not_called()
    client.orders.get_orders.assert_not_called()


@pytest.mark.parametrize('case', ['partial_list', 'wrong_account', 'bad_quantity',
                                  'incompatible_duplicate', 'compatible_duplicate'])
def test_quantity_snapshot_retains_completeness_separately_from_transport(reads, case):
    """Only the explicit completeness flag authorizes use of aggregated holdings."""
    client, _, adapter = reads
    response = sdk.PortfolioResponse(account_id='account', positions=[quantity_row('f', 'futures')])
    if case == 'partial_list':
        response.positions = None
    elif case == 'wrong_account':
        response.account_id = 'another'
    elif case == 'bad_quantity':
        response.positions[0].quantity = SimpleNamespace(units=True, nano=0)
    elif case == 'incompatible_duplicate':
        response.positions.append(quantity_row('f', 'share'))
    else:
        response.positions.append(quantity_row('f', 'futures', units=-2, nano=-1))
    client.operations.get_portfolio.return_value = response
    snapshot = adapter.get_destination('account', explicit_quantities=True, position_uid='f',
                                       need_available=False)
    assert snapshot.ownership_confirmed is (case == 'compatible_duplicate')
    if snapshot.ownership_confirmed:
        assert snapshot.quantities == {'f': D('-1.000000001')}
    client.orders.get_orders.assert_not_called()


@pytest.mark.parametrize('kind, complete', [('not-returned', False), ('option', True)])
def test_quantity_snapshot_differentiates_unknown_and_known_other_types(reads, kind, complete):
    """An unknown classification may hide cash and invalidates complete ownership."""
    client, _, adapter = reads
    client.operations.get_portfolio.return_value = sdk.PortfolioResponse(positions=[
        quantity_row('rub', 'currency', units=-5), quantity_row('unclear', kind, units=10)])
    snapshot = adapter.get_destination('account', explicit_quantities=True, position_uid='future')
    assert snapshot.ownership_confirmed is complete


@pytest.mark.parametrize('kind', ['not-returned', None])
def test_quantity_snapshot_keeps_configured_holding_without_portfolio_type(reads, kind):
    """Its independently confirmed UID provides ownership even when the row lacks a type."""
    client, _, adapter = reads
    client.operations.get_portfolio.return_value = sdk.PortfolioResponse(positions=[
        quantity_row('rub', 'currency', units=-5), quantity_row('future', kind, units=-1)])
    snapshot = adapter.get_destination('account', explicit_quantities=True, position_uid='future')
    assert snapshot.ownership_confirmed
    assert snapshot.quantities == {'future': D(-1)}
    assert snapshot.portfolio.positions[-1].instrument_type is InstrumentType.OTHER


@pytest.mark.parametrize('guard', ['none', 'future_balance', 'portfolio_blocked',
                                   'exchange_blocked', 'duplicate', 'loading', 'failed',
                                   'future_missing', 'bad_cash', 'security_balance',
                                   'security_balance_missing', 'security_balance_invalid'])
def test_quantity_sale_snapshot_checks_free_holdings_per_uid(reads, guard):
    """A future must match portfolio balance and sale blockers remain per instrument."""
    client, _, adapter = reads
    client.operations.get_portfolio.return_value = sdk.PortfolioResponse(positions=[
        quantity_row('future', 'futures', units=3, blocked=guard == 'portfolio_blocked'),
        quantity_row('share', 'share', units=19)])
    if guard == 'failed':
        client.operations.get_positions.side_effect = RequestError(StatusCode.UNAVAILABLE, '', ())
    free = client.operations.get_positions.return_value
    free.money = [sdk.MoneyValue(units=-2, nano=-1, currency='RUB')]
    balance = {'security_balance': 7, 'security_balance_invalid': -1}.get(guard, 19)
    free.securities = [sdk.PositionsSecurities(
        instrument_uid='share', balance=balance, blocked=0,
        exchange_blocked=guard == 'exchange_blocked')]
    if guard == 'security_balance_missing':
        free.securities[0].balance = None
    free.futures = [] if guard == 'future_missing' else [sdk.PositionsFutures(
        instrument_uid='future', balance=4 if guard == 'future_balance' else 3, blocked=0)]
    if guard == 'duplicate':
        free.futures.append(free.futures[0])
    if guard == 'bad_cash':
        free.money = [sdk.MoneyValue(units=1, nano=None, currency='RUB')]
    free.limits_loading_in_progress = guard == 'loading'
    snapshot = adapter.get_destination('account', explicit_quantities=True, position_uid='future',
                                       need_available=True)
    assert snapshot.ownership_confirmed
    assert snapshot.available_cash == ({} if guard in ('failed', 'loading', 'bad_cash')
                                       else {'rub': D('-2.000000001')})
    expected = {}
    if guard not in ('failed', 'loading', 'exchange_blocked', 'security_balance_missing',
                     'security_balance_invalid'):
        expected['share'] = D(19)
    if guard not in ('failed', 'loading', 'future_balance', 'portfolio_blocked', 'duplicate',
                     'future_missing'):
        expected['future'] = D(3)
    assert snapshot.available_quantities == expected


def test_money_snapshot_keeps_future_ownership_outside_money(reads):
    """An unvalued short remains visible at the common ownership boundary."""
    _, data, adapter = reads
    future = replace(entry('future', '-3', '0', ''), instrument_type=InstrumentType.FUTURE)
    data.get_portfolio.return_value = PortfolioSnapshot((entry(), future))
    snapshot = adapter.get_destination('account')
    assert snapshot.budget == D(100)
    assert snapshot.quantities == {'uid': D(20), 'future': D(-3)}
    assert snapshot.marks == {'uid': D(5)}


@pytest.mark.parametrize('kind', ['cash', 'incomplete_cash', 'different_mark', 'same_mark'])
def test_quantity_snapshot_checks_all_duplicate_trading_rows(reads, kind):
    """A currency row or a conflicting mark cannot validate matching security ownership."""
    client, _, adapter = reads
    first, second = [quantity_row('uid', 'share') for _ in range(2)]
    first.current_price = sdk.MoneyValue(currency='rub', units=5, nano=1)
    second.current_price = sdk.MoneyValue(
        currency='RUB', units=5, nano=2 if kind == 'different_mark' else 1)
    if kind in ('cash', 'incomplete_cash'):
        second.instrument_type = 'currency'
        if kind == 'incomplete_cash':
            second.quantity = None
    client.operations.get_portfolio.return_value = sdk.PortfolioResponse(positions=[second, first])
    snapshot = adapter.get_destination('account', explicit_quantities=True, position_uid='f')
    assert snapshot.ownership_confirmed is (kind == 'same_mark')
    if snapshot.ownership_confirmed:
        assert snapshot.quantities == {'uid': D(2)}


@pytest.mark.parametrize('complete', [True, False])
def test_availability_enriches_only_the_given_confirmed_snapshot(reads, complete):
    """No portfolio reread is needed, and incomplete ownership skips GetPositions."""
    client, _, adapter = reads
    client.operations.get_portfolio.return_value = sdk.PortfolioResponse(
        positions=[quantity_row('f', 'futures')] if complete else None)
    base = adapter.get_destination('account', explicit_quantities=True, position_uid='f')
    client.operations.get_positions.return_value.futures = [
        sdk.PositionsFutures(instrument_uid='f', balance=1, blocked=0)]
    enriched = adapter.with_availability('account', base, position_uid='f')
    assert enriched.portfolio is base.portfolio
    assert enriched.quantities is base.quantities
    assert enriched.available_quantities == ({'f': D(1)} if complete else {})
    assert enriched.available_cash == ({'rub': D(120)} if complete else {})
    client.operations.get_portfolio.assert_called_once_with(account_id='account')
    assert client.operations.get_positions.call_count == int(complete)


@pytest.mark.parametrize('case', ['empty', 'new', 'partial', 'incompatible',
                                  'duplicate', 'incomplete', 'missing_fields'])
def test_explicit_order_list_uses_only_the_orders_endpoint(reads, case):
    """All observed orders must be compatible before claiming account readiness."""
    client, _, adapter = reads
    new_status = sdk.OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_NEW
    partial_status = sdk.OrderExecutionReportStatus.EXECUTION_REPORT_STATUS_PARTIALLYFILL
    order = sdk.OrderState(order_id='one', instrument_uid='f', lots_requested=2,
                           lots_executed=int(case in ('partial', 'incompatible')),
                           execution_report_status=(
                               partial_status if case == 'partial' else new_status))
    rows = {'empty': [], 'duplicate': [order, order], 'incomplete': None,
            'missing_fields': [object()]}.get(case, [order])
    client.orders.get_orders.return_value = sdk.GetOrdersResponse(orders=rows)
    if case in ('empty', 'new', 'partial'):
        assert len(adapter.get_active_orders('account')) == (case != 'empty')
    else:
        with pytest.raises(ValueError):
            adapter.get_active_orders('account')
    assert client.mock_calls == [call.orders.get_orders(account_id='account')]


@pytest.mark.parametrize('side', ['BUY', 'SELL'])
def test_explicit_future_trade_rules_read_only_caps_for_required_side(reads, side):
    """BUY relies on exchange permission and SELL does not inspect buy limits."""
    client, data, adapter = reads
    data.get_instrument.return_value = replace(
        data.get_instrument.return_value, instrument_type=InstrumentType.FUTURE,
        class_code='SPBDMFUT', buy_available=True, sell_available=True)
    client.orders.get_max_lots.return_value.buy_limits = None
    rule = adapter.get_trade_rules('account', ['uid'], side=side)['uid']
    assert rule.instrument_type is InstrumentType.FUTURE and rule.class_code == 'SPBDMFUT'
    assert rule.api_trade_available and rule.bestprice_order_available
    assert rule.buy_available and rule.sell_available and rule.buy_money_amount == D(0)
    assert rule.sell_max_lots == (2 if side == 'SELL' else 0)
    assert client.orders.get_max_lots.call_count == (side == 'SELL')
    data.get_instrument.assert_called_once_with('uid', fresh=True)


def test_explicit_rules_require_a_confirmed_settlement_currency(reads):
    """An unrecognized code is incomplete, rather than a confirmed foreign currency."""
    client, data, adapter = reads
    data.get_instrument.return_value = replace(data.get_instrument.return_value, currency='???')
    with pytest.raises(ValueError, match='invalid monetary currency'):
        adapter.get_trade_rules('account', ['uid'], side='SELL')
    client.market_data.get_trading_status.assert_not_called()
    client.orders.get_max_lots.assert_not_called()


@pytest.mark.parametrize('case', ['unknown_side', 'bad_lot', 'unknown_limit', 'failed_limit'])
def test_explicit_sell_keeps_identity_when_separate_admission_is_unconfirmed(reads, case):
    """Incomplete admission does not erase a separately confirmed future identity."""
    client, data, adapter = reads
    data.get_instrument.return_value = replace(
        data.get_instrument.return_value, instrument_type=InstrumentType.FUTURE,
        class_code='SPBDMFUT', lot=0 if case == 'bad_lot' else 10,
        buy_available=True, sell_available=None if case == 'unknown_side' else True)
    if case == 'unknown_limit':
        client.orders.get_max_lots.return_value.sell_limits = None
    if case == 'failed_limit':
        client.orders.get_max_lots.side_effect = RequestError(StatusCode.UNAVAILABLE, '', ())
    rule = adapter.get_trade_rules('account', ['uid'], side='SELL')['uid']
    assert rule.sell_max_lots == 0
    assert rule.sell_available is (case != 'unknown_side')
    assert rule.lot == (0 if case == 'bad_lot' else 10)
    assert rule.instrument_type is InstrumentType.FUTURE and rule.class_code == 'SPBDMFUT'


@pytest.mark.parametrize('side', ['BUY', 'SELL'])
@pytest.mark.parametrize('missing_uid', [False, True])
def test_missing_trading_status_defers_only_explicit_trade_not_instrument_identity(
        reads, side, missing_uid):
    """An unavailable or incomplete permission lookup preserves confirmed identity."""
    client, data, adapter = reads
    data.get_instrument.return_value = replace(
        data.get_instrument.return_value, instrument_type=InstrumentType.FUTURE,
        class_code='SPBDMFUT', buy_available=True, sell_available=True)
    status = client.market_data.get_trading_status
    if missing_uid:
        status.return_value.instrument_uid = ''
    else:
        status.side_effect = RequestError(StatusCode.UNAVAILABLE, '', ())
    rule = adapter.get_trade_rules('account', ['uid'], side=side)['uid']
    assert rule.instrument_type is InstrumentType.FUTURE and rule.class_code == 'SPBDMFUT'
    assert (rule.currency, rule.lot) == ('rub', 10)
    assert not rule.api_trade_available and not rule.bestprice_order_available
    client.orders.get_max_lots.assert_not_called()
    with pytest.raises(ValueError if missing_uid else ExecutionDataError):
        adapter.get_trade_rules('account', ['uid'])


@pytest.mark.parametrize('case', ['timeout', 'incompatible_uid'])
def test_explicit_trade_status_keeps_deadline_and_identity_errors(reads, case):
    """An unavailable status is distinct from a deadline or a mismatched instrument."""
    client, _, adapter = reads
    status = client.market_data.get_trading_status
    if case == 'timeout':
        status.side_effect = TimeoutError('read expired')
    else:
        status.return_value.instrument_uid = 'another'
    with pytest.raises(TimeoutError if case == 'timeout' else ValueError):
        adapter.get_trade_rules('account', ['uid'], side='SELL')


@pytest.mark.parametrize('missing', ['metadata_api', 'status_api', 'bestprice'])
def test_unknown_permissions_keep_explicit_trade_identity(reads, missing):
    """Incomplete admission defers the NEO action while ordinary rules stay strict."""
    client, data, adapter = reads
    data.get_instrument.return_value = replace(
        data.get_instrument.return_value, instrument_type=InstrumentType.FUTURE,
        class_code='SPBDMFUT', sell_available=True,
        api_trade_available=None if missing == 'metadata_api' else True)
    status = client.market_data.get_trading_status.return_value
    if missing == 'status_api':
        status.api_trade_available_flag = None
    if missing == 'bestprice':
        status.bestprice_order_available_flag = None
    rule = adapter.get_trade_rules('account', ['uid'], side='SELL')['uid']
    assert (rule.instrument_type, rule.class_code, rule.lot, rule.currency) == (
        InstrumentType.FUTURE, 'SPBDMFUT', 10, 'rub')
    assert not (rule.api_trade_available and rule.bestprice_order_available)
    client.orders.get_max_lots.assert_not_called()
    with pytest.raises(ValueError):
        adapter.get_trade_rules('account', ['uid'])
