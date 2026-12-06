"""Confirmed sale facts and ownership of proceeds in the native executor."""
from dataclasses import replace
from decimal import Decimal as D
from test.test_fx_execution import receipt, setup_plan
from test.test_order_plan import leaf, parent, rules
from unittest.mock import patch

import pytest

from autorepeater import execution_market as market_module
from autorepeater.cash_pools import CashPools, reconcile_sale_cash
from autorepeater.execution import _sale_currencies, _sale_proceeds
from autorepeater.execution_market import _Ledger, _credit_sales, _sale_fee
from autorepeater.order_intent import OrderIntent


def test_shared_later_sale_cannot_launder_earlier_unknown_isolated_proceeds():
    """One common seller does not establish ownership of another seller's money (#9)."""
    tree = parent((leaf((0,), {'R': D(1)}, budget='1000', sell=True),
                   leaf((1,), {'C': D(1)}, budget='1000', sell=True)))
    # The root's unassigned sale can reach every leaf; the children cannot.
    tree = replace(tree, unassigned={'B': D(1)})
    broker, value, plan, _, _, _, _ = setup_plan(
        tree, cash={}, holdings={'A': D(1), 'B': D(1)},
        owners={(0,): {'A': D(1)}, (1,): {}, (): {'B': D(1)}},
        own={**rules('A', 'B', 'R'), **rules('C', currency='cny')})
    assert [intent.uid for intent in plan.sells] == ['A', 'B']
    ledger = _Ledger(CashPools({(0,): {}, (1,): {}}),
                     {(0,): {'A': D(0)}, (1,): {}, (): {'B': D(0)}}, {})
    snapshot = replace(plan.snapshot, available_cash={'rub': D(1000)})
    sales = _sale_proceeds(plan, [receipt(intent) for intent in plan.sells], _sale_currencies(plan))
    assert _credit_sales(plan, ledger, sales, snapshot)
    assert ledger.cash.total('rub') == 0
    assert value.fx is plan.snapshot.fx_snapshot and broker is not None


@pytest.mark.parametrize('duplicate_cash', [
    {'rub': D(0), 'RUB': D(60)}, {'RUB': D(60), 'rub': D(0)},
])
def test_native_executor_passes_full_sale_facts_and_rejects_duplicates(duplicate_cash):
    """Confirmed native and RUB facts stay in receipt order and currency."""
    _, _, plan, _, _, _, _ = setup_plan(
        leaf(target={'R': D(1)}, budget='200', sell=True),
        cash={}, holdings={'B': D(1), 'C': D(1)},
        own={**rules('C', currency='cny'), **rules('B', 'R')})
    plan = replace(plan, rules={**plan.rules, **rules('C', currency='CNY')})
    rub_sale, cny_sale = plan.sells
    ledger = _Ledger(CashPools({(): {}}), {(): {'B': D(0), 'C': D(0)}}, {})
    snapshot = replace(plan.snapshot, available_cash={'rub': D(60), 'cny': D(10)})
    rub_fill = replace(receipt(rub_sale), cash={'rub': D(60)})
    cny_fill = replace(receipt(cny_sale), cash={'RUB': D(0), 'CnY': D(10)})
    with patch.object(market_module, 'reconcile_sale_cash', autospec=True, spec_set=True,
                      side_effect=reconcile_sale_cash) as credit:
        assert _credit_sales(plan, ledger, _sale_proceeds(
            plan, [rub_fill, cny_fill], _sale_currencies(plan)), snapshot)
    rub_fact, fact = credit.call_args.args[-1]
    assert rub_fact.pieces == rub_sale.pieces and rub_fact.amount() == D(60)
    assert fact.currency == 'cny' and fact.amount() == D(10)
    assert list(fact.cash.items()) == [('rub', D(0)), ('cny', D(10))]
    assert fact.pieces == cny_sale.pieces
    assert cny_fill.cash == {'RUB': D(0), 'CnY': D(10)}
    assert ledger.cash.amount((), 'cny') == D(10)
    assert ledger.cash.amount((), 'rub') == D(60)

    original = ledger.cash
    duplicate = replace(cny_fill, cash=duplicate_cash)
    with pytest.raises(ValueError, match='duplicate cash currency'):
        _sale_proceeds(plan, [rub_fill, duplicate], _sale_currencies(plan))
    assert ledger.cash is original


@pytest.mark.parametrize('mismatch', [
    {}, {'order_id': 'another-order'}, {'uid': 'another-paper'}, {'side': 'BUY'}, {'lots': 2},
])
def test_sale_fee_requires_money_fields_from_the_confirmed_order(mismatch):
    """An independently reported fee does not require a total but must identify this FILL."""
    intent = OrderIntent('S', 'SELL', 1, 1, {(): D(1)})
    fill = receipt(intent, '60', '2')
    fill = replace(fill, amounts=replace(fill.amounts, total=None, **mismatch))
    ledger = _Ledger(CashPools({(): {'rub': D(10)}}), {}, {})

    assert _sale_fee(ledger, intent, fill)

    assert ledger.cash.amount((), 'rub') == D(10 if mismatch else 8)


def test_native_sale_queue_replay_and_extension_apply_each_commission_once():
    """Each run begins with the original assignments and applies its own SELL fees once."""
    base = CashPools({(0,): {'rub': D(100)}, (1,): {}})
    tree = parent((leaf((0,), {'R': D(1)}, budget='2000', sell=True),
                   leaf((1,), {'R': D(1)}, budget='2000')))

    def run(*, extended, available):
        sold = dict.fromkeys(('A', 'B', 'S') if extended else ('A', 'B'), D(1))
        own = rules('A', 'B', 'R', 'S')
        broker, value, plan, data, executor, _, _ = setup_plan(
            tree, cash={'rub': D(100)}, holdings={**sold, 'R': D(2)},
            owners={(0,): {**sold, 'R': D(1)}, (1,): {'R': D(1)}}, own=own, pools=base)
        assert [sale.uid for sale in plan.sells] == list(sold)
        fees = {'A': '3', 'B': '1', 'S': '5'}
        fills = {sale.uid: receipt(sale, '450', fees[sale.uid]) for sale in plan.sells}
        fills['B'] = replace(fills['B'], cash={'rub': D(40)})
        executor.submit_order.side_effect = lambda _account, order: fills[order.uid]
        remaining = [{'R': D(2), **dict(list(sold.items())[i:])} for i in range(1, len(sold) + 1)]
        data.get_destination.side_effect = [
            replace(plan.snapshot, quantities=positions, available_quantities=positions,
                    available_cash={'rub': D(available)}) for positions in remaining]
        data.get_trade_rules.return_value = own
        with patch.object(market_module, 'reconcile_sale_cash', autospec=True, spec_set=True,
                          side_effect=reconcile_sale_cash) as credit:
            outcome = broker.execute('dst', plan, data, executor, value)

        credit.assert_called_once()
        assert executor.submit_order.call_count == len(sold)
        assert outcome.receipts == tuple(fills.values())
        assert credit.call_args.args[1].amount((0,), 'rub') == D(92 if extended else 97)
        result = reconcile_sale_cash(*credit.call_args.args)
        assert result.sale_credits == {(1, (0,), (0,), 'rub'): D(40)}
        assert result.pools.amount((1,), 'rub') == 0
        return result.pools.amount((0,), 'rub')

    assert run(extended=False, available=200) == run(extended=False, available=210) == D(137)
    assert run(extended=True, available=200) == run(extended=True, available=210) == D(132)
    assert base.amount((0,), 'rub') == D(100)
