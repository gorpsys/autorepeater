"""Observe a real intraday NEO position and reconcile its posted RUB ledger."""
import os
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

import pytest
from t_tech.invest import GetOperationsByCursorRequest, OperationState, OperationType

from autorepeater.cash_facts import currency_code
from autorepeater.execution import (
    ExecutionOutcome, ExecutionReceipt, ExecutionState, SETTLEMENT_TIMEOUT,
)
from autorepeater.neo_config import NeoConfig
from autorepeater.read_budget import read_deadline
from autorepeater.runner import Runner, RunnerParams
from autorepeater.strategies import prepare_strategy
from autorepeater.strategy_contract import create_strategy
from autorepeater.strategy_data import InstrumentInfo, InstrumentType
from autorepeater.strategy_plan import ZERO, exact_sum
from autorepeater.tinvest_values import exact_quantity
from e2e.test_sandbox import LiveCase, check, create_account
from scripts.sandbox_lifecycle import SandboxFailure, safe_call, safe_neo_sandbox_order
from scripts.sandbox_support import SandboxSession


PAY_IN = Decimal('1000000')
EXECUTED = OperationState.OPERATION_STATE_EXECUTED
INPUT = OperationType.OPERATION_TYPE_INPUT
RUB_CASH_OPERATIONS = frozenset((
    INPUT,
    OperationType.OPERATION_TYPE_BROKER_FEE,
    OperationType.OPERATION_TYPE_ACCRUING_VARMARGIN,
    OperationType.OPERATION_TYPE_WRITING_OFF_VARMARGIN,
))
TRADE_OPERATIONS = {'BUY': OperationType.OPERATION_TYPE_BUY,
                    'SELL': OperationType.OPERATION_TYPE_SELL}
HISTORY_RUB_PRECISION = Decimal('0.000001')


def _rub_snapshot(session: SandboxSession, account_id: str, uid: str,
                  expected: Decimal) -> Decimal | None:
    """Read one complete observed position and identify each cash row independently."""
    snapshot = safe_call(session.execution.get_destination, account_id=account_id,
                         explicit_quantities=True, position_uid=uid)
    if (not snapshot.ownership_confirmed or snapshot.quantities.get(uid, ZERO) != expected
            or snapshot.unconfirmed_cash_uids):
        return None
    check(not any(amount for key, amount in snapshot.quantities.items() if key != uid),
          'NEO isolated account has an unexpected security holding')
    amounts = {}
    for entry in snapshot.portfolio.positions:
        if entry.uid == uid or entry.instrument_type != InstrumentType.CURRENCY:
            continue
        currency = safe_call(session.data.valuation_sources.securities.get_cash_currency,
                             uid=entry.uid)
        if currency == 'rub':
            check(entry.uid not in amounts, 'NEO portfolio has a duplicate RUB currency row')
            amounts[entry.uid] = entry.quantity
    return exact_sum(amounts.values()) if amounts else None


def _executed_operations(session, account_id, opened, through):
    """Use a fixed UTC interval per observation and read every distinct cursor."""
    request = GetOperationsByCursorRequest(
        account_id=account_id, from_=opened, to=through, state=EXECUTED, limit=100,
        without_commissions=False)
    cursors = set()
    while True:
        page = safe_call(session.client.operations.get_operations_by_cursor, request=request)
        check(isinstance(page.has_next, bool) and isinstance(page.items, (list, tuple)),
              'NEO operations cursor response is incomplete')
        for operation in page.items:
            check(isinstance(operation.state, OperationState),
                  'NEO operation has an unknown execution state')
            if operation.state == EXECUTED:
                yield operation
        if not page.has_next:
            return
        cursor = page.next_cursor
        check(isinstance(cursor, str) and bool(cursor) and cursor not in cursors,
              'NEO operations history has no advancing cursor')
        cursors.add(cursor)
        request.cursor = cursor


def _operation_payment(operation):
    """A trade without a posted payment is informational, not a new cash entry."""
    payment = operation.payment
    if payment is None and operation.type in TRADE_OPERATIONS.values():
        return '', ZERO
    try:
        amount = exact_quantity(payment, 'operation payment')
        currency = currency_code(payment.currency) if amount else ''
    except (AttributeError, ValueError) as error:
        raise SandboxFailure('NEO executed operation has incomplete payment facts') from error
    return currency, amount


def _futures_nominals(lot: int, fills: tuple[ExecutionReceipt, ...]):
    """Allow one history nominal per side in the isolated one-entry, one-exit account."""
    nominals = {}
    for fill in fills:
        total = fill.amounts.total if fill.amounts is not None else None
        amounts = (ZERO,)
        if total is not None and total.currency == 'rub' and total.amount > ZERO:
            amount = total.amount.copy_negate() if fill.side == 'BUY' else total.amount
            amounts += (amount, amount.quantize(HISTORY_RUB_PRECISION, rounding=ROUND_HALF_UP))
        nominals[(TRADE_OPERATIONS[fill.side], fill.uid)] = (lot * fill.lots_executed, amounts)
    return nominals


def _operation_payments(operations, account_id):
    """Deduplicate executed history while preserving the facts used to match a fill."""
    by_id = {}
    for operation in operations:
        op_account = operation.broker_account_id
        check(not isinstance(op_account, str) or op_account in ('', account_id),
              'NEO operations include a different account')
        op_id = operation.id
        check(isinstance(op_id, str) and bool(op_id), 'NEO operation ID is missing')
        currency, payment = _operation_payment(operation)
        observed = (operation.type, operation.instrument_uid, operation.quantity,
                    operation.quantity_rest, currency, payment)
        check(op_id not in by_id or by_id[op_id] == observed,
              'NEO duplicate operation has conflicting cash facts')
        by_id[op_id] = observed
    return by_id.values()


def _matches_trade(quantity, remaining, currency, amount, expected):
    counts_valid = all(isinstance(value, int) and not isinstance(value, bool)
                       for value in (quantity, remaining))
    return (expected is not None and counts_valid and currency in ('', 'rub')
            and quantity == expected[0] and remaining == 0 and amount in expected[1])


def _rub_postings(payments, nominals):
    """Recognize trade records from confirmed futures fills and keep cash postings."""
    rub = []
    matched = set()
    for kind, uid, quantity, remaining, currency, amount in payments:
        key = kind, uid
        if _matches_trade(quantity, remaining, currency, amount, nominals.get(key)):
            check(key not in matched, 'NEO has ambiguous futures nominal for a confirmed fill')
            matched.add(key)
            continue
        if currency == 'rub':
            check(kind in RUB_CASH_OPERATIONS,
                  'NEO has a nonzero RUB posting other than deposit, '
                  'broker fee, or variation margin')
            rub.append((kind, amount))
    return rub if matched == nominals.keys() else None


def _posted_rub(session, account_id, opened, through, nominals) -> tuple[Decimal, Decimal] | None:
    """Count each confirmed RUB posting once within the fixed run window."""
    operations = _executed_operations(session, account_id, opened, through)
    rub = _rub_postings(_operation_payments(operations, account_id), nominals)
    if rub is None:
        return None
    return (exact_sum(amount for kind, amount in rub if kind == INPUT),
            exact_sum(amount for _, amount in rub))


def _wait_rub(session, account_id, uid, expected, *, history=None):
    """Retry matching position and money observations within the existing settlement budget."""
    deadline = session.monotonic() + SETTLEMENT_TIMEOUT
    last_rub = None
    while (remaining := deadline - session.monotonic()) > 0:
        with read_deadline(remaining):
            last_rub = _rub_snapshot(session, account_id, uid, expected)
            if last_rub is not None:
                if history is None:
                    ledger = PAY_IN, PAY_IN
                else:
                    opened, nominals = history
                    ledger = _posted_rub(
                        session, account_id, opened, datetime.now(timezone.utc), nominals)
                deposits, posted = ledger if ledger is not None else (None, None)
                session.records.append({'event': 'neo_sandbox_rub', 'portfolio': str(last_rub),
                                        'posted': str(posted), 'deposits': str(deposits),
                                        'quantity': str(expected)})
                if deposits == PAY_IN and posted == last_rub and session.monotonic() <= deadline:
                    return
        remaining = deadline - session.monotonic()
        if remaining > 0:
            session.sleep(min(2, remaining))
    if last_rub is None:
        raise SandboxFailure('NEO portfolio did not confirm the expected position and RUB row')
    failure = ('NEO sandbox setup did not confirm the expected RUB deposit' if history is None
               else 'NEO RUB balance did not reconcile to executed postings')
    raise SandboxFailure(failure)


def _filled(runner, uid, side):
    """Keep the account disposable on a rejected, uncertain, or incomplete real order."""
    outcome = safe_neo_sandbox_order(runner.run_sync, side=side)
    failure = f'NEO sandbox did not fill a one-lot {side}'
    check(isinstance(outcome, ExecutionOutcome) and outcome.state == ExecutionState.FINISHED
          and len(outcome.receipts) == 1, failure)
    receipt = outcome.receipts[0]
    check(receipt.uid == uid and receipt.side == side and receipt.status == 'FILL'
          and bool(receipt.order_id) and receipt.lots_requested == receipt.lots_executed == 1,
          'NEO terminal order receipt has incompatible UID, side, status, or lots')
    return receipt


def test_neo_intraday_buy_sell_and_rub_postings(
        live: LiveCase, monkeypatch: pytest.MonkeyPatch) -> None:
    """Trade one lot through Runner, then check RUB without adding futures nominal."""
    session, _ = live
    monkeypatch.delenv('NEO_CONFIG_DIR', raising=False)
    prepared = prepare_strategy('NEO', 'btcusdperpa')
    config = prepared.prepared_source
    assert isinstance(config, NeoConfig)
    prepared = replace(prepared, prepared_source=replace(config, target_lots=1))
    instrument = safe_call(create_strategy(prepared).load_snapshot, data=session.data)
    check(isinstance(instrument, InstrumentInfo) and instrument.ticker == 'BTCUSDperpA'
          and instrument.instrument_type is InstrumentType.FUTURE,
          'NEO sandbox resolved an incompatible setup instrument')
    opened = datetime.now(timezone.utc).replace(microsecond=0)
    account_id = create_account(session, 'neointraday', 'dst')
    session.pay_in(account_id, PAY_IN)
    _wait_rub(session, account_id, instrument.uid, ZERO)

    now = opened.astimezone(ZoneInfo('Europe/Moscow')).replace(
        hour=10, minute=1, second=0, microsecond=0)
    runner = Runner(token=os.environ['SANDBOX_TOKEN'], prepared_strategy=prepared, dst=account_id,
                    params=RunnerParams(debug=False, calendar_clock=lambda: now), sandbox=True)
    buy = _filled(runner, instrument.uid, 'BUY')
    _wait_rub(session, account_id, instrument.uid, Decimal(instrument.lot),
              history=(opened, _futures_nominals(instrument.lot, (buy,))))
    check(not safe_call(session.execution.get_active_orders, account_id=account_id),
          'NEO sandbox BUY left an active order')

    now = now.replace(hour=23, minute=55)
    sell = _filled(runner, instrument.uid, 'SELL')
    _wait_rub(session, account_id, instrument.uid, ZERO,
              history=(opened, _futures_nominals(instrument.lot, (buy, sell))))
    check(not safe_call(session.execution.get_active_orders, account_id=account_id),
          'NEO sandbox SELL left an active order')
