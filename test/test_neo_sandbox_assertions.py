"""Offline checks for the NEO acceptance test's safe failure classification."""
from unittest.mock import create_autospec

import pytest

from autorepeater.execution import (
    ExecutionOutcome, ExecutionReceipt, ExecutionState, OrderExecutionError,
)
from autorepeater.runner import Runner
from scripts.sandbox_lifecycle import SandboxFailure, safe_neo_sandbox_order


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
