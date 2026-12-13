"""Application runner and SDK client wiring."""
import dataclasses
import json
import os
from collections.abc import Callable, Mapping
from datetime import datetime

from t_tech.invest import Client
from t_tech.invest.constants import INVEST_GRPC_API, INVEST_GRPC_API_SANDBOX
from t_tech.invest.sandbox.client import SandboxClient
from t_tech.invest.services import Services

from autorepeater.execution import ExecutionOutcome
from autorepeater.grpc_deadline import UnaryDeadlineInterceptor, read_deadline
from autorepeater.quantity_pass import QuantityTiming
from autorepeater.repeater import AutoRepeater
from autorepeater.tinvest_account_overview import print_all_portfolio
from autorepeater.reporting import print_missing_destination
from autorepeater.strategies import create_strategy
from autorepeater.strategy_contract import PreparedStrategy
from autorepeater.tinvest_strategy_data import TInvestStrategyData
from autorepeater.tinvest_execution_data import TInvestExecutionData
from autorepeater.order_execution import TInvestOrderExecutor
from autorepeater.execution_market import ExecutionMarket
from autorepeater.fx import validate_pair_uids


def _create_sdk_client(token: str, *, sandbox: bool) -> Client:
    """Select the SDK endpoint and apply the shared unary deadline."""
    client_class = SandboxClient if sandbox else Client
    target = INVEST_GRPC_API_SANDBOX if sandbox else INVEST_GRPC_API
    return client_class(token=token, target=target, interceptors=[UnaryDeadlineInterceptor()])


def run_account_overview(token: str) -> None:
    """Open a read-only overview on the production endpoint used by the CLI."""
    with _create_sdk_client(token, sandbox=False) as client:
        print_all_portfolio(client)


def _unique_pair_uids(pairs: list[tuple[str, object]]) -> dict[str, object]:
    """Reject repeated JSON keys before decoding can discard a conflicting route."""
    selected = {}
    for currency, uid in pairs:
        if currency in selected:
            raise ValueError('duplicate FX pair selection currency')
        selected[currency] = uid
    return selected


@dataclasses.dataclass
class RunnerParams:
    """params for init Runner class"""
    debug: bool
    fx_pair_uids: Mapping[str, str] = dataclasses.field(default_factory=dict)
    calendar_clock: Callable[[], datetime] | None = None

    def __post_init__(self) -> None:
        self.fx_pair_uids = validate_pair_uids(self.fx_pair_uids)

    @classmethod
    def from_environment(cls, *, debug: bool = False) -> 'RunnerParams':
        """Load launch-wide routes once, before creating any SDK client."""
        selected = json.loads(os.environ.get('FX_PAIR_UIDS', '{}'),
                              object_pairs_hook=_unique_pair_uids)
        return cls(debug=debug, fx_pair_uids=selected)


class Runner:
    """wrapper for launch autorwpeater"""

    # pylint: disable-next=too-many-arguments
    def __init__(self,
                 token: str,
                 prepared_strategy: PreparedStrategy,
                 dst: str | None,
                 params: RunnerParams | None = None,
                 *, sandbox: bool = False,
                 remaining_time_millis: Callable[[], int | float] | None = None) -> None:
        if not isinstance(sandbox, bool):
            raise TypeError('sandbox must be bool')
        self.token = token
        self.sandbox = sandbox
        self.params = params if params is not None else RunnerParams.from_environment()
        self.strategy = create_strategy(prepared_strategy)
        self.diagnostics = prepared_strategy.diagnostics
        self.dst = dst
        self.remaining_time_millis = remaining_time_millis

    def run(self) -> None:
        """Run the local trading flow when a destination is configured."""
        if not self.dst:
            print_missing_destination('run')
            return
        with self._create_client() as client:
            autorepeater = self._create_repeater(client)
            autorepeater.mainflow(self.dst)

    def run_sync(self) -> ExecutionOutcome | None:
        """Run one finite sync with the explicitly selected SDK endpoint."""
        with self._create_client() as client:
            autorepeater = self._create_repeater(client)
            if self.dst:
                return autorepeater.sync_accounts(self.dst)
            print_missing_destination('run_sync')
        return None

    def _create_client(self) -> Client:
        """Keep every service on one endpoint with finite unary deadlines."""
        return _create_sdk_client(self.token, sandbox=self.sandbox)

    def _create_repeater(self, client: Services) -> AutoRepeater:
        """Apply the same risk parameters in both launch modes."""
        data = TInvestStrategyData(client)
        sources = getattr(data, 'valuation_sources', None)
        market = (ExecutionMarket(sources.fx, sources.securities,
                                  fx_pair_uids=self.params.fx_pair_uids)
                  if sources is not None else None)
        autorepeater = AutoRepeater(self.strategy, data, TInvestExecutionData(client, data),
                                    TInvestOrderExecutor(client), market=market,
                                    diagnostics=self.diagnostics, quantity_timing=QuantityTiming(
                                        self.params.calendar_clock, self.remaining_time_millis,
                                        read_deadline))
        autorepeater.set_debug(self.params.debug)
        return autorepeater
