"""Configured NEO position and cash-coverage targets without broker effects."""
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from autorepeater.neo_config import (
    BUY_LEAD_MINUTES, SELL_LEAD_MINUTES, NeoConfig, select_neo_config,
)
from autorepeater.portfolio import TargetPortfolio
from autorepeater.quantity_sales import choose_coverage
from autorepeater.strategy_contract import PreparationContext
from autorepeater.strategy_data import InstrumentInfo, InstrumentType, PositionEvent, StrategyData
from autorepeater.strategy_plan import (
    ZERO, AllocationProfile, PositionWindow, QuantityFacts, StrategyContext,
    StrategyDecision, StrategyPlan, TradeMode, difference,
)
from autorepeater.triggers import check_triggers


_NEO_CLASS = 'SPBDMFUT'


def prepare_neo_source(src: str, _context: PreparationContext) -> NeoConfig:
    """Select one exact configuration without any market access."""
    return select_neo_config(src)


def _resolve_neo(data: StrategyData, ticker: str) -> InstrumentInfo:
    uids = set()
    for match in data.find_instruments(ticker):
        if match.ticker != ticker:
            continue
        if (isinstance(match.class_code, str) and match.class_code.strip()
                and match.class_code != _NEO_CLASS):
            continue
        kind = match.reported_kind if match.reported_kind is not None else match.instrument_type
        if match.kind_conflict and InstrumentType.FUTURE in (kind, match.instrument_type):
            raise ValueError(f'NEO instrument {ticker}: conflicting search metadata')
        if ((match.reported_kind is not None and kind != InstrumentType.FUTURE)
                or kind in (InstrumentType.SHARE, InstrumentType.ETF,
                            InstrumentType.BOND, InstrumentType.CURRENCY)):
            continue
        if (kind != InstrumentType.FUTURE or match.class_code != _NEO_CLASS
                or not isinstance(match.uid, str) or not match.uid.strip()):
            raise ValueError(f'NEO instrument {ticker}: incomplete search metadata')
        uids.add(match.uid)
    if len(uids) != 1:
        raise ValueError(f'NEO instrument {ticker}: expected exactly one matching futures UID')
    uid = uids.pop()
    info = data.get_instrument(uid)
    identity = (info.uid, info.ticker, info.instrument_type, info.class_code)
    valid_lot = not isinstance(info.lot, bool) and isinstance(info.lot, int) and info.lot > 0
    rub_settlement = isinstance(info.currency, str) and info.currency.lower() == 'rub'
    if (identity != (uid, ticker, InstrumentType.FUTURE, _NEO_CLASS)
            or not valid_lot or not rub_settlement):
        raise ValueError(f'NEO instrument {ticker}: incompatible metadata')
    return info


def _fresh_window(config: NeoConfig, now: datetime, side: Literal['BUY', 'SELL']) -> PositionWindow:
    day = now.astimezone(config.market_timezone).replace(hour=0, minute=0, second=0, microsecond=0)
    close = day + timedelta(minutes=config.close_minute)
    if side == 'BUY':
        return PositionWindow('BUY', day + timedelta(minutes=config.open_minute),
                              close - timedelta(minutes=BUY_LEAD_MINUTES), True, True)
    return PositionWindow('SELL', close - timedelta(minutes=SELL_LEAD_MINUTES), close, False, False)


def _position_side(held: Decimal) -> Literal['BUY', 'SELL']:
    return 'BUY' if held == ZERO else 'SELL'


def _position_target(config: NeoConfig, info: InstrumentInfo, held: Decimal, facts: QuantityFacts
                     ) -> tuple[TargetPortfolio, PositionWindow | None]:
    side = _position_side(held)
    window = facts.position_window or _fresh_window(config, facts.now, side)
    if window.side != side or facts.position_window is None and not window.allows(facts.now):
        return TargetPortfolio({}, {}, 'not_required'), None
    if not facts.position_allowed or not window.allows(facts.now):
        return TargetPortfolio({}, {}, 'position_unavailable'), None
    target = Decimal(config.target_lots * info.lot) if side == 'BUY' else ZERO
    return TargetPortfolio({info.uid: target}, {info.uid: ZERO}), window


def _coverage_target(info: InstrumentInfo, owned: dict[str, Decimal],
                     facts: QuantityFacts) -> TargetPortfolio:
    if facts.rub is None:
        return TargetPortfolio({}, {}, 'cash_unknown')
    if facts.rub >= ZERO:
        return TargetPortfolio({}, {}, 'not_required')
    choice = choose_coverage(tuple(item for item in facts.coverage if item.uid != info.uid),
                             facts.rub.copy_negate())
    if choice is None:
        reason = 'coverage_unavailable' if facts.coverage_temporary else 'coverage_exhausted'
        return TargetPortfolio({}, {}, reason)
    item, lots = choice
    target = difference(owned.get(item.uid, ZERO), Decimal(lots * item.lot_size))
    if target < ZERO:
        raise ValueError('coverage: approved sale exceeds confirmed holdings')
    return TargetPortfolio({item.uid: target}, {item.uid: item.bids[0][0]})


class NeoStrategy:
    """Resolve a futures instrument and build explicit quantities for the shared executor."""

    def __init__(self, config: NeoConfig) -> None:
        self.config = config

    @property
    def initial_profile(self) -> AllocationProfile:
        """Expose the invariant execution profile before broker preparation."""
        return AllocationProfile({}, {}, ZERO, explicit_quantities=True)

    def load_snapshot(self, data: StrategyData) -> InstrumentInfo:
        """Resolve the configured ticker to its one supported RUB futures instrument."""
        return _resolve_neo(data, self.config.ticker)

    def allocation_profile(self, snapshot: object) -> AllocationProfile:
        """Fixed lot quantities bypass monetary allocation."""
        if not isinstance(snapshot, InstrumentInfo):
            raise ValueError('NEO snapshot: expected instrument metadata')
        return self.initial_profile

    def position_window(self, now: datetime, held: Decimal) -> PositionWindow | None:
        """Expose the needed side and its window before orchestration reads trade rules."""
        window = _fresh_window(self.config, now, _position_side(held))
        return window if window.allows(now) else None

    def build_plan(self, snapshot: object, context: StrategyContext) -> StrategyPlan:
        """Select one side or one coverage candidate using only the supplied facts."""
        if not isinstance(snapshot, InstrumentInfo):
            raise ValueError('NEO snapshot: expected instrument metadata')
        facts = context.quantity_facts
        if facts is None or facts.now.utcoffset() is None:
            raise ValueError('NEO plan: expected quantity facts and an aware calendar time')
        owned = {entry.uid: entry.quantity for entry in context.positions}
        window = None
        if facts.position:
            target, window = _position_target(
                self.config, snapshot, owned.get(snapshot.uid, ZERO), facts)
        else:
            target = _coverage_target(snapshot, owned, facts)
        buying = window is not None and window.side == 'BUY'
        decision = StrategyDecision(TradeMode.BUY_ONLY if buying else TradeMode.REBALANCE,
                                    False, target.empty_reason or 'neo_quantity', None, None)
        return StrategyPlan(
            context.path, context.budget, target, ZERO, decision, (), {}, context.positions,
            position_window=window)

    def event_accounts(self, dst_account_id: str) -> tuple[str, ...]:
        """Watch the configured destination only."""
        return (dst_account_id,)

    def should_rebalance(self, event: PositionEvent, dst_account_id: str) -> bool:
        """Apply the common destination event rule without a source account."""
        return check_triggers(event, None, dst_account_id)
