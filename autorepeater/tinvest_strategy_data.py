"""T-Invest read-side adapter for strategy data."""
from collections.abc import Iterable, Iterator, Sequence
from decimal import Decimal

from t_tech.invest import (
    Etf, Instrument, InstrumentIdType, InstrumentStatus, PortfolioPosition,
    PositionsStreamResponse, RequestError, Share,
)
from t_tech.invest.schemas import InstrumentType as SdkInstrumentType
from t_tech.invest.services import Services

from autorepeater.logging_config import logger
from autorepeater.market_diagnostics import measure_stage, warn_metadata_failure
from autorepeater.strategy_data import DataAccessError
from autorepeater.strategy_data import InstrumentInfo
from autorepeater.strategy_data import InstrumentMatch
from autorepeater.strategy_data import InstrumentType
from autorepeater.strategy_data import MoneyBlocking
from autorepeater.strategy_data import PortfolioEntry
from autorepeater.strategy_data import PortfolioSnapshot
from autorepeater.strategy_data import PositionEvent
from autorepeater.strategy_data import PriceQuote
from autorepeater.strategy_data import SecurityBlocking
from autorepeater.tinvest_requests import call_api
from autorepeater.tinvest_diagnostics import log_request_error, log_response
from autorepeater.tinvest_fx_data import TInvestFxData
from autorepeater.tinvest_security_data import TInvestSecurityData
from autorepeater.tinvest_values import (
    KNOWN_OTHER_INSTRUMENT_TYPES, decimal_value, instrument_type as _instrument_type,
)
from autorepeater.valuation import ValuationSources


def _transport_error(error: RequestError) -> DataAccessError:
    """Create the SDK-independent transport error while retaining its cause."""
    return DataAccessError(str(error))


def _instrument_info(instrument: Share | Etf | Instrument,
                     kind: InstrumentType) -> InstrumentInfo:
    """Share/ETF catalogs and GetInstrumentBy expose the same full metadata fields."""
    buy = getattr(instrument, 'buy_available_flag', None)
    sell = getattr(instrument, 'sell_available_flag', None)
    api = getattr(instrument, 'api_trade_available_flag', None)
    if kind == InstrumentType.FUTURE and not isinstance(api, bool):
        api = None
    return InstrumentInfo(
        uid=instrument.uid, ticker=instrument.ticker, name=instrument.name,
        instrument_type=kind, class_code=instrument.class_code,
        lot=instrument.lot, currency=instrument.currency,
        api_trade_available=api,
        buy_available=buy if isinstance(buy, bool) else None,
        sell_available=sell if isinstance(sell, bool) else None)


def portfolio_entry(position: PortfolioPosition) -> PortfolioEntry:
    """Detach one broker position using the established strategy conversion."""
    uid = position.instrument_uid
    kind = _instrument_type(position.instrument_type)
    price = position.current_price
    if kind == InstrumentType.FUTURE and getattr(price, 'units', None) is None:
        price = None
    blocked = getattr(position, 'blocked', None)
    blocked_lots = getattr(position, 'blocked_lots', None)
    # SDK dataclass defaults can be unset sentinels in offline/source fixtures.
    if type(blocked) is object:  # pylint: disable=unidiomatic-typecheck
        blocked = None
    if type(blocked_lots) is object:  # pylint: disable=unidiomatic-typecheck
        blocked_lots = None
    return PortfolioEntry(
        uid=uid,
        instrument_type=kind,
        current_price=(decimal_value(price, f'portfolio position {uid} current_price')
                       if price is not None or kind != InstrumentType.FUTURE else Decimal(0)),
        currency=getattr(price, 'currency', ''),
        quantity=decimal_value(position.quantity, f'portfolio position {uid} quantity'),
        diagnostic_text=str(position),
        blocked=blocked,
        blocked_lots=decimal_value(blocked_lots, f'portfolio position {uid} blocked_lots')
        if blocked_lots is not None else None,
    )


def _reported_kind(instrument, raw_kind: InstrumentType) -> tuple[InstrumentType | None, bool]:
    sdk_kind = getattr(instrument, 'instrument_kind', None)
    known_other = (isinstance(instrument.instrument_type, str)
                   and instrument.instrument_type in KNOWN_OTHER_INSTRUMENT_TYPES)
    if (not isinstance(sdk_kind, SdkInstrumentType)
            or sdk_kind == SdkInstrumentType.INSTRUMENT_TYPE_UNSPECIFIED):
        return (InstrumentType.OTHER if known_other else None), False
    reported = _instrument_type(sdk_kind.name.removeprefix('INSTRUMENT_TYPE_').lower())
    raw_known = known_other or raw_kind is not InstrumentType.OTHER
    return reported, raw_known and reported is not raw_kind


def instrument_matches(instruments) -> list[InstrumentMatch]:
    """Detach ordered search results without changing trading acceptance."""
    matches = []
    for instrument in instruments:
        raw_kind = _instrument_type(instrument.instrument_type)
        reported, conflict = _reported_kind(instrument, raw_kind)
        matches.append(InstrumentMatch(
            uid=instrument.uid, ticker=instrument.ticker, name=instrument.name,
            instrument_type=raw_kind, class_code=instrument.class_code,
            reported_kind=reported, kind_conflict=conflict))
    return matches


class TInvestStrategyData:
    """Translate T-Invest read services into the strategy data contract."""

    def __init__(self, client: Services) -> None:
        self._client = client
        self.valuation_sources = ValuationSources(
            TInvestFxData(client), TInvestSecurityData(client))
        self._instrument_cache = None
        self._find_cache = None
        self._catalogs = {}
        self._match_types = {}

    def begin_snapshot(self) -> None:
        """Share full metadata within one pass, never across independent calculations."""
        self._instrument_cache = {}
        self._find_cache = {}
        self._catalogs = {}
        self._match_types = {}

    def get_portfolio(self, account_id: str) -> PortfolioSnapshot:
        """Return an ordered portfolio snapshot for one account."""
        try:
            response = call_api(self._client.operations.get_portfolio,
                                account_id=account_id)
        except RequestError as error:
            raise _transport_error(error) from error

        return PortfolioSnapshot(positions=tuple(
            portfolio_entry(position) for position in response.positions))

    @measure_stage('metadata.find')
    def find_instruments(self, query: str) -> list[InstrumentMatch]:
        """Return ordered short metadata without loading full instruments."""
        if self._find_cache is not None and query in self._find_cache:
            matches = list(self._find_cache[query])
            self._match_types.update((item.uid, item.instrument_type) for item in matches)
            return matches
        try:
            with measure_stage('metadata.find.request'):
                response = call_api(self._client.instruments.find_instrument, query=query)
        except RequestError as error:
            raise _transport_error(error) from error

        matches = instrument_matches(response.instruments)
        self._match_types.update((item.uid, item.instrument_type) for item in matches)
        if self._find_cache is not None and matches:
            self._find_cache[query] = tuple(matches)
        return matches

    @measure_stage('metadata.catalog_lookup')
    def _catalog_instrument(self, uid: str) -> InstrumentInfo | None:
        kind = self._match_types.get(uid)
        methods = {InstrumentType.SHARE: self._client.instruments.shares,
                   InstrumentType.ETF: self._client.instruments.etfs}
        if kind not in methods:
            return None
        if kind not in self._catalogs:
            try:
                with measure_stage('metadata.catalog.request'):
                    response = call_api(methods[kind],
                                        instrument_status=InstrumentStatus.INSTRUMENT_STATUS_ALL)
            except RequestError as error:
                raise _transport_error(error) from error
            catalog = {}
            for item in response.instruments:
                if item.uid in catalog:
                    raise ValueError(f'duplicate instrument catalog UID: {item.uid}')
                catalog[item.uid] = _instrument_info(item, kind)
            self._catalogs[kind] = catalog
            logger.info('Loaded full instrument catalog: type=%s count=%d',
                        kind, len(catalog))
        return self._catalogs[kind].get(uid)

    @measure_stage('metadata.instrument')
    def get_instrument(self, uid: str, *, fresh: bool = False) -> InstrumentInfo:
        """Use the pass catalog unless execution needs fresh per-UID metadata."""
        if not fresh and self._instrument_cache is not None and uid in self._instrument_cache:
            return self._instrument_cache[uid]
        info = (self._catalog_instrument(uid)
                if not fresh and self._instrument_cache is not None else None)
        if info is None:
            try:
                with measure_stage('metadata.instrument.request'):
                    response = call_api(self._client.instruments.get_instrument_by,
                                        id_type=InstrumentIdType.INSTRUMENT_ID_TYPE_UID, id=uid)
            except RequestError as error:
                raise _transport_error(error) from error
            instrument = response.instrument
            if instrument is None:
                warn_metadata_failure(uid, None, 'metadata_missing')
                raise ValueError(f'instrument {uid}: instrument is missing')
            raw_kind = _instrument_type(instrument.instrument_type)
            reported, conflict = _reported_kind(instrument, raw_kind)
            if conflict and InstrumentType.FUTURE in (raw_kind, reported):
                raise ValueError(f'instrument {uid}: conflicting instrument types')
            info = _instrument_info(instrument, raw_kind)
            if self._instrument_cache is not None:
                logger.info('Loaded instrument metadata by UID: %s (not in current catalogs)', uid)
        if (not isinstance(info.api_trade_available, bool)
                and info.instrument_type != InstrumentType.FUTURE):
            warn_metadata_failure(uid, info, 'api_availability_invalid')
            raise ValueError(f'instrument {uid}: api_trade_available_flag must be bool')
        if self._instrument_cache is not None:
            self._instrument_cache[uid] = info
        return info

    def get_last_prices(self, uids: Sequence[str]) -> list[PriceQuote]:
        """Return SDK quote records in their original order."""
        try:
            response = call_api(self._client.market_data.get_last_prices,
                                instrument_id=list(uids))
        except RequestError as error:
            raise _transport_error(error) from error

        result = []
        for quotation in response.last_prices:
            uid = quotation.instrument_uid
            if quotation.price is None:
                raise ValueError(f'instrument {uid}: price is missing')
            result.append(PriceQuote(
                uid=uid,
                price=decimal_value(
                    quotation.price, f'instrument {uid} price'),
                time=quotation.time,
            ))
        return result

    def position_events(
            self, account_ids: Sequence[str]) -> Iterable[PositionEvent]:
        """Open a lazy stream and translate transport failures at either stage."""
        try:
            responses = self._client.operations_stream.positions_stream(
                accounts=list(account_ids))
            iterator = iter(responses)
        except RequestError as error:
            log_request_error('positions_stream', error)
            raise _transport_error(error) from error
        return self._position_events(iterator)

    @classmethod
    def _position_event(cls, response: PositionsStreamResponse) -> PositionEvent:
        position = response.position
        if position is None:
            return PositionEvent(
                has_position=False,
                account_id='',
                securities=(),
                money=(),
                diagnostic_text=str(response),
            )

        account_id = position.account_id
        return PositionEvent(
            has_position=True,
            account_id=account_id,
            securities=tuple(
                SecurityBlocking(blocked=item.blocked)
                for item in position.securities),
            money=tuple(
                MoneyBlocking(blocked_value=decimal_value(
                    item.blocked_value,
                    f'position event {account_id} money[{index}].blocked_value'))
                for index, item in enumerate(position.money)),
            diagnostic_text=str(response),
        )

    @classmethod
    def _position_events(cls, iterator: Iterator[PositionsStreamResponse]
                         ) -> Iterator[PositionEvent]:
        while True:
            try:
                response = next(iterator)
            except StopIteration:
                return
            except RequestError as error:
                log_request_error('positions_stream', error)
                raise _transport_error(error) from error
            log_response('positions_stream', response)
            yield cls._position_event(response)
