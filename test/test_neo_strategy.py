"""NEO configuration, instrument identity and pure decisions."""
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D
import json
from pathlib import Path
from unittest.mock import create_autospec
from zoneinfo import ZoneInfo

import pytest

from autorepeater.neo_config import select_neo_config, validate_neo_config
from autorepeater.neo_strategy import NeoStrategy
from autorepeater.quantity_sales import choose_coverage, gross_proceeds
from autorepeater.strategies import create_strategy, prepare_strategy
from autorepeater.strategy_contract import UnsupportedSourceError
from autorepeater.strategy_data import (
    InstrumentInfo, InstrumentMatch, InstrumentType, MoneyBlocking, PortfolioEntry,
    PositionEvent, SecurityBlocking, StrategyData,
)
from autorepeater.strategy_plan import CoverageCandidate, QuantityFacts, StrategyContext
from scripts.cloud_archive_inputs import archive_files


CONFIG = {'ticker': 'BTCUSDperpA', 'target_lots': 2, 'open': '10:00', 'close': '00:00'}
MOSCOW = ZoneInfo('Europe/Moscow')


def instant(hour, minute=0, second=0):
    """Use one Moscow trading day in policy tests."""
    return datetime(2026, 12, 13, hour, minute, second, tzinfo=MOSCOW)


def instrument():
    """Full metadata independent of tradability and broker credentials."""
    return InstrumentInfo('neo', CONFIG['ticker'], 'Name', InstrumentType.FUTURE,
                          'SPBDMFUT', 3, 'rub', True)


def match(info=None):
    """Short form of a broker search match."""
    info = info or instrument()
    return InstrumentMatch(info.uid, info.ticker, info.name, info.instrument_type,
                           info.class_code)


def position(uid, units):
    """Trading position retained verbatim in the explicit context."""
    kind = InstrumentType.FUTURE if uid == 'neo' else InstrumentType.SHARE
    return PortfolioEntry(uid, kind, 'rub', D(0), D(units), '')


def context(facts, *positions):
    """The executor passes a root without a monetary budget."""
    return StrategyContext((), D(0), D(0), False, positions, {}, quantity_facts=facts)


def candidate(uid, bids, *, accrued=D(0), lot=1, fee=D(0)):
    """Prepare validated facts in unit RUB and API lots."""
    if isinstance(bids, str):
        bids = ((D(bids), 5),)
    q_max = sum(depth for _, depth in bids)
    return CoverageCandidate(uid, lot, bids, accrued, q_max,
                             gross_proceeds(bids, accrued, lot, q_max),
                             (bids[0][0] + accrued) * lot, fee)


def test_prepare_load_and_events(monkeypatch):
    """The default config is selected by its exact filename stem."""
    monkeypatch.delenv('NEO_CONFIG_DIR', raising=False)
    strategy = create_strategy(prepare_strategy('NEO', 'btcusdperpa'))
    assert strategy.config.target_lots == 20
    data = create_autospec(StrategyData, instance=True, spec_set=True)
    expected = instrument()
    data.find_instruments.return_value = [
        match(replace(expected, uid='foreign', ticker='unrelated')),
        match(replace(expected, uid='share', instrument_type=InstrumentType.SHARE)),
        match(replace(expected, uid='foreign-class', class_code='other')),
        match(expected), match(expected),
    ]
    data.get_instrument.return_value = expected
    assert strategy.load_snapshot(data) == expected
    data.find_instruments.assert_called_once_with(CONFIG['ticker'])
    data.get_instrument.assert_called_once_with('neo')
    assert strategy.event_accounts('dst') == ('dst',)
    assert strategy.allocation_profile(expected).explicit_quantities
    assert not strategy.initial_profile.exposures
    event = PositionEvent(True, 'dst', (SecurityBlocking(0),), (MoneyBlocking(D(0)),), '')
    assert strategy.should_rebalance(event, 'dst')
    assert not strategy.should_rebalance(event, 'src')
    assert not strategy.should_rebalance(replace(event, securities=(SecurityBlocking(1),)), 'dst')


def test_neo_strategy_and_default_config_are_archive_inputs():
    """The cloud allowlist selects the registered strategy and its bundled settings."""
    root = Path(__file__).resolve().parents[1]
    inputs = {path.relative_to(root).as_posix() for path in archive_files(root)}
    assert {
        'autorepeater/neo_config.py', 'autorepeater/neo_strategy.py',
        'autorepeater/configs/neo/btcusdperpa.json',
    } <= inputs


def test_select_external_config(tmp_path, monkeypatch):
    """An explicit source selects only its own config file."""
    monkeypatch.setenv('NEO_CONFIG_DIR', str(tmp_path))
    (tmp_path / 'custom.json').write_text(json.dumps(CONFIG), encoding='utf-8')
    assert select_neo_config('custom') == validate_neo_config(CONFIG)
    for source in ('missing', '../custom', 'CUSTOM'):
        with pytest.raises(UnsupportedSourceError, match='NEO'):
            select_neo_config(source)
    (tmp_path / 'bad.json').write_text('{"close":"00:00","close":"00:00"}', encoding='utf-8')
    with pytest.raises(ValueError, match='duplicate JSON key'):
        select_neo_config('bad')
    monkeypatch.setenv('NEO_CONFIG_DIR', ' ')
    with pytest.raises(ValueError, match='NEO_CONFIG_DIR'):
        select_neo_config('custom')


@pytest.mark.parametrize('raw', [None, {**CONFIG, 'closee': '00:00'},
                                 {**CONFIG, 'ticker': ' '}, {**CONFIG, 'target_lots': True},
                                 {**CONFIG, 'target_lots': 2**63},
                                 {**CONFIG, 'open': '10:0'}, {**CONFIG, 'close': '24:00'},
                                 {**CONFIG, 'open': '20:01'}])
def test_reject_invalid_configs(raw):
    """Malformed configuration fails before a data port is used."""
    with pytest.raises(ValueError, match='neo config'):
        validate_neo_config(raw)


@pytest.mark.parametrize('extra', [replace(match(), uid='second'),
                                   replace(match(), class_code=''),
                                   replace(match(), class_code=' '),
                                   replace(match(), uid='second', kind_conflict=True,
                                           reported_kind=InstrumentType.OTHER),
                                   replace(match(), instrument_type=InstrumentType.OTHER),
                                   replace(match(), uid='')])
def test_incomplete_or_ambiguous_match(extra):
    """A required search field may not be skipped for a competing exact match."""
    strategy = NeoStrategy(validate_neo_config(CONFIG))
    data = create_autospec(StrategyData, instance=True, spec_set=True)
    data.find_instruments.return_value = [match(), extra]
    with pytest.raises(ValueError, match='NEO instrument'):
        strategy.load_snapshot(data)
    data.get_instrument.assert_not_called()


@pytest.mark.parametrize('changes', [
    {'lot': True}, {'lot': 0}, {'currency': 'USD'}, {'uid': 'other'},
    {'class_code': 'other'}, {'ticker': 'other'},
])
def test_recheck_instrument_metadata(changes):
    """Full instrument facts have to agree with the only eligible match."""
    strategy = NeoStrategy(validate_neo_config(CONFIG))
    data = create_autospec(StrategyData, instance=True, spec_set=True)
    data.find_instruments.return_value = [match()]
    data.get_instrument.return_value = replace(instrument(), **changes)
    with pytest.raises(ValueError, match='NEO instrument'):
        strategy.load_snapshot(data)


def test_identity_does_not_depend_on_trade_permission_or_other_reported_kind():
    """A known option is excluded even if its class is missing, and API permission can wait."""
    strategy = NeoStrategy(validate_neo_config(CONFIG))
    data = create_autospec(StrategyData, instance=True, spec_set=True)
    option = replace(match(), uid='option', class_code='', instrument_type=InstrumentType.OTHER,
                     reported_kind=InstrumentType.OTHER)
    data.find_instruments.return_value = [option, match()]
    expected = replace(instrument(), api_trade_available=None)
    data.get_instrument.return_value = expected

    assert strategy.load_snapshot(data) == expected


@pytest.mark.parametrize('now, held, expected, side', [
    (instant(9, 59, 59), 0, {}, None),
    (instant(10), 0, {'neo': D(6)}, 'BUY'),
    (instant(20), 0, {'neo': D(6)}, 'BUY'),
    (instant(20, 0, 1), 0, {}, None),
    (instant(23, 50), 6, {}, None),
    (instant(23, 50, 1), 6, {'neo': D(0)}, 'SELL'),
    (instant(0), 6, {}, None),
    (instant(10), 3, {}, None),
])
def test_position_window_boundaries(now, held, expected, side):
    """Only a needed position enters or exits within its calendar window."""
    strategy = NeoStrategy(validate_neo_config(CONFIG))
    inputs = context(QuantityFacts(now, position=True), position('neo', held))
    plan = strategy.build_plan(instrument(), inputs)
    assert plan.target.quantities == expected
    assert not plan.explicit_quantities  # Pass planning binds the allocation profile.
    assert plan.target.empty_reason == (None if side else 'not_required')
    if side:
        assert plan.position_window.side == side
        assert plan.position_window.allows(now)
    else:
        assert plan.position_window is None


def test_position_target_is_deferred_on_expiry_or_missing_trade_facts():
    """The prepared window survives refresh and distinguishes expiry from no need."""
    strategy = NeoStrategy(validate_neo_config(CONFIG))
    proposed = strategy.build_plan(instrument(), context(QuantityFacts(instant(20), True)))
    expired = QuantityFacts(instant(20, 0, 1), True, position_window=proposed.position_window)
    assert strategy.build_plan(instrument(), context(expired)).target.empty_reason == (
        'position_unavailable')
    held = strategy.build_plan(instrument(), context(expired, position('neo', 3)))
    assert held.target.empty_reason == 'not_required'
    denied = QuantityFacts(instant(10), True, position_allowed=False)
    assert strategy.build_plan(instrument(), context(denied)).target.empty_reason == (
        'position_unavailable')


def test_position_window_uses_moscow_time_with_custom_close():
    """UTC reads share the same configured calendar time used for submission."""
    strategy = NeoStrategy(validate_neo_config({**CONFIG, 'close': '23:00'}))
    now = datetime(2026, 12, 13, 16, 0, tzinfo=UTC)
    buy = strategy.build_plan(instrument(), context(QuantityFacts(now, True)))
    assert buy.target.quantities == {'neo': D(6)}
    assert buy.position_window.closes == instant(19)
    assert buy.position_window.allows(now)


def test_build_plan_requires_aware_facts_and_correct_snapshot():
    """Missing data never creates an explicit target."""
    strategy = NeoStrategy(validate_neo_config(CONFIG))
    facts = QuantityFacts(instant(10).replace(tzinfo=None), True)
    with pytest.raises(ValueError, match='aware calendar'):
        strategy.build_plan(instrument(), context(facts))
    with pytest.raises(ValueError, match='instrument metadata'):
        strategy.build_plan({}, context(facts))
    with pytest.raises(ValueError, match='instrument metadata'):
        strategy.allocation_profile({})


def test_coverage_prices_depth_commission_and_lots():
    """Rank by implementable bid, then sell the smallest full coverage volume."""
    cheap = candidate('cheap', ((D('5'), 1), (D('2'), 3)), accrued=D(1), lot=2, fee=D(1))
    costly = candidate('costly', '10')
    assert gross_proceeds(cheap.bids, cheap.accrued, 2, 2) == D(18)
    assert choose_coverage((costly, cheap), D(17)) == (cheap, 3)
    assert choose_coverage((cheap, costly), D(60)) == (costly, 5)
    assert choose_coverage((costly,), D(0)) is None
    assert choose_coverage((), D(50)) is None
    assert choose_coverage((replace(cheap, uid='aaa'), cheap), D(17))[0].uid == 'aaa'
    assert choose_coverage((costly, replace(costly, uid='aaa')), D(60))[0].uid == 'aaa'
    with pytest.raises(ValueError, match='confirmed bid depth'):
        gross_proceeds(costly.bids, D(0), 1, 6)


@pytest.mark.parametrize('rub, temporary, expected', [
    (None, False, 'cash_unknown'), (D(0), False, 'not_required'),
    (D(-17), True, 'coverage_unavailable'), (D(-17), False, 'coverage_exhausted'),
])
def test_coverage_empty_reasons(rub, temporary, expected):
    """Unknown or temporarily incomplete facts differ from exhausted assets."""
    strategy = NeoStrategy(validate_neo_config(CONFIG))
    facts = QuantityFacts(instant(8), False, rub=rub, coverage_temporary=temporary)
    assert strategy.build_plan(instrument(), context(facts)).target.empty_reason == expected


def test_coverage_sets_a_single_residual_target():
    """Cover independently of the NEO window without selecting the configured UID."""
    strategy = NeoStrategy(validate_neo_config(CONFIG))
    facts = QuantityFacts(instant(8), False, rub=D(-17), coverage=(
        candidate('neo', '4'), candidate('owned', '5'), candidate('other', '10')))
    plan = strategy.build_plan(instrument(), context(
        facts, position('neo', 3), position('owned', 5), position('other', 5)))
    assert plan.target.quantities == {'owned': D(1)}
    assert plan.target.prices == {'owned': D(5)}
    assert plan.position_window is None
    with pytest.raises(ValueError, match='exceeds confirmed holdings'):
        strategy.build_plan(instrument(), context(facts, position('owned', 2)))
