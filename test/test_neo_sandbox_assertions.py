"""Offline checks for the NEO acceptance test's failure and settlement evidence."""
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from test.test_fx_runtime import money
from unittest.mock import create_autospec

import pytest
from t_tech.invest import OperationItem, OperationState, OperationType

from autorepeater.cash_facts import MoneyAmount, OrderAmounts
from autorepeater.execution import (
    ExecutionOutcome, ExecutionReceipt, ExecutionState, OrderExecutionError,
)
from autorepeater.runner import Runner
from e2e import test_sandbox_neo as neo
from scripts.sandbox_lifecycle import SandboxFailure, safe_neo_sandbox_order


D = Decimal
BUY = OperationType.OPERATION_TYPE_BUY
SELL = OperationType.OPERATION_TYPE_SELL


def operation(key, kind, payment):
    """Keep SDK items and their RUB amounts independent of the order receipt."""
    return OperationItem(
        id=key, broker_account_id='dst', type=kind,
        state=OperationState.OPERATION_STATE_EXECUTED, instrument_uid='future',
        quantity=2, quantity_rest=0,
        payment=money('rub', payment))


def filled_order(side, total):
    """Sandbox history has its own operation ID and six-decimal payment amounts."""
    amounts = OrderAmounts('future', side, 'order-' + side, 1,
                           MoneyAmount('rub', D(total)), MoneyAmount('rub', D(0)))
    return ExecutionReceipt('future', side, amounts.order_id, 'FILL', 1, 1, {}, amounts)


def posted_rub(monkeypatch, operations, fills):
    """Expose one isolated account's executed history to the actual E2E oracle."""
    now = datetime(2026, 12, 14, tzinfo=UTC)
    monkeypatch.setattr(neo, '_executed_operations', lambda *_args: iter(operations))
    # pylint: disable-next=protected-access
    return neo._posted_rub(None, 'dst', now, now, neo._futures_nominals(2, fills))


def test_rub_ledger_excludes_only_matched_futures_nominals(monkeypatch):
    """Buy and sell values stay outside the RUB sum that includes all actual postings."""
    buy = operation('trade-1', BUY, '-397.009659')
    sell = operation('trade-2', SELL, '396.834454102')
    operations = [buy, buy, sell, operation('deposit', neo.INPUT, '1000000'),
                  operation('fee', OperationType.OPERATION_TYPE_BROKER_FEE, '-0.75'),
                  operation('margin', OperationType.OPERATION_TYPE_ACCRUING_VARMARGIN, '1.25'),
                  operation('write-off', OperationType.OPERATION_TYPE_WRITING_OFF_VARMARGIN,
                            '-0.5')]
    fills = (filled_order('BUY', '397.009658700'), filled_order('SELL', '396.834454102'))
    assert posted_rub(monkeypatch, operations, fills) == (D('1000000'), D('1000000'))
    assert posted_rub(monkeypatch, operations[:-1], fills) == (D('1000000'), D('1000000.50'))


def test_rub_ledger_waits_for_the_executed_trade_history(monkeypatch):
    """Matching the old RUB deposit alone does not confirm that the history caught up."""
    operations = [operation('deposit', neo.INPUT, '1000000')]
    fills = (filled_order('BUY', '397.009658700'),)
    assert posted_rub(monkeypatch, operations, fills) is None
    operations.append(replace(operation('trade-1', BUY, '0'), payment=None))
    assert posted_rub(monkeypatch, operations, fills) == (D('1000000'), D('1000000'))


@pytest.mark.parametrize('trade', [
    replace(operation('trade-1', BUY, '-397.009659'), instrument_uid='other'),
    replace(operation('trade-1', BUY, '-397.009659'), quantity=1),
    replace(operation('trade-1', BUY, '-397.009659'), quantity_rest=1),
    operation('trade-1', BUY, '-397.009660'),
    operation('trade-1', BUY, '397.009659'),
    operation('trade-1', SELL, '397.009659'),
    operation('withdrawal', OperationType.OPERATION_TYPE_OUTPUT, '-397.009659'),
])
def test_unmatched_rub_posting_is_rejected(monkeypatch, trade):
    """Inconsistent quantity, identity, direction or amount cannot hide a debit."""
    with pytest.raises(SandboxFailure, match='nonzero RUB posting'):
        posted_rub(monkeypatch, [trade], (filled_order('BUY', '397.009658700'),))


def test_futures_nominal_cannot_be_matched_to_the_same_fill_twice(monkeypatch):
    """Separate executed history IDs cannot reuse the same confirmed order."""
    trade = operation('first', BUY, '-397.009659')
    with pytest.raises(SandboxFailure, match='ambiguous futures nominal'):
        posted_rub(monkeypatch, [trade, replace(trade, id='second')],
                   (filled_order('BUY', '397.009658700'),))


def test_repeated_operation_id_must_preserve_trade_identity(monkeypatch):
    """Repeated cursor entries must agree on the instrument and all cash facts."""
    trade = operation('first', BUY, '-397.009659')
    with pytest.raises(SandboxFailure, match='duplicate operation'):
        posted_rub(monkeypatch, [trade, replace(trade, instrument_uid='other')],
                   (filled_order('BUY', '397.009658700'),))


@pytest.mark.parametrize('side, rejection, message', [
    ('BUY', 'insufficient_collateral',
     'NEO sandbox setup: insufficient collateral after verified RUB deposit'),
    ('BUY', None, 'sandbox API failed: run_sync'),
    ('SELL', 'insufficient_collateral', 'sandbox API failed: run_sync'),
])
def test_filled_classifies_confirmed_collateral_refusal_on_buy_only(side, rejection, message):
    """Keep expected sandbox setup failures identifiable and other RPC failures safe."""
    runner = create_autospec(Runner, instance=True, spec_set=True)
    runner.run_sync.__name__ = 'run_sync'
    runner.run_sync.side_effect = OrderExecutionError(
        'raw broker details', rejection_reason=rejection)
    with pytest.raises(SandboxFailure, match=message) as caught:
        safe_neo_sandbox_order(runner.run_sync, side=side)
    assert caught.value.api_facts[0]['type'] == 'OrderExecutionError'
    assert caught.value.api_facts[0].get('rejection_reason') == rejection
    assert 'raw broker details' not in repr(caught.value.api_facts)
    runner.run_sync.assert_called_once()


def test_sandbox_order_preserves_runner_receipt():
    """The E2E evidence check receives the original confirmed receipt."""
    runner = create_autospec(Runner, instance=True, spec_set=True)
    receipt = ExecutionReceipt('future', 'BUY', 'order', 'FILL', 1, 1, {})
    runner.run_sync.return_value = ExecutionOutcome(ExecutionState.FINISHED, 'finished', 'filled',
                                                    (receipt,))
    assert safe_neo_sandbox_order(runner.run_sync, side='BUY').receipts == (receipt,)
    runner.run_sync.assert_called_once()


@pytest.mark.parametrize('reason, failure', [
    ('insufficient_collateral', 'insufficient collateral after verified RUB deposit'),
    (None, None),
])
def test_uncertain_submission_keeps_safe_collateral_diagnostic(reason, failure):
    """Known broker evidence identifies a setup problem while submission stays uncertain."""
    runner = create_autospec(Runner, instance=True, spec_set=True)
    runner.run_sync.return_value = ExecutionOutcome.stopped(
        'submission', 'submission_uncertain', rejection_reason=reason)
    if failure:
        with pytest.raises(SandboxFailure, match=failure):
            safe_neo_sandbox_order(runner.run_sync, side='BUY')
    else:
        assert safe_neo_sandbox_order(runner.run_sync, side='BUY') is runner.run_sync.return_value
    assert runner.run_sync.return_value.reason == 'submission_uncertain'
