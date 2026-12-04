"""main for start server variant"""

import os
import argparse

from autorepeater import __version__, reporting
from autorepeater.logging_config import configure_local_logging
from autorepeater.reporting import print_missing_destination
from autorepeater.runner import Runner, RunnerParams, run_account_overview
from autorepeater.strategies import prepare_strategy


def main() -> None:
    """main function"""
    parser = argparse.ArgumentParser(description="autorepeater")

    parser.add_argument('--version', '-v', action='version', version=f'autorepeater {__version__}')
    parser.add_argument('--overview', action='store_true', help='обзор портфелей без торговли')
    parser.add_argument("--debug", action='store_true', help="режим отладки")
    parser.add_argument("--algoritm", help="имя алгоритма")
    parser.add_argument("-s", "--src", type=str, help="источник выбранного алгоритма")
    parser.add_argument("-d", "--dst", type=str, help="id счёта назначения")
    args = parser.parse_args()

    if args.overview:
        if args.debug or any(value is not None for value in (args.algoritm, args.src, args.dst)):
            parser.error('--overview используется без --algoritm, --src, --dst и --debug')
    elif args.algoritm is None or args.src is None:
        parser.error('укажите --algoritm и --src или используйте --overview')

    configure_local_logging()
    if args.overview:
        run_account_overview(os.environ["INVEST_TOKEN"])
        return

    prepared = prepare_strategy(args.algoritm, args.src, warn=reporting.print_config_warning)
    invest_token = os.environ["INVEST_TOKEN"]
    if not args.dst:
        run_account_overview(invest_token)
        print_missing_destination('run')
        return

    runner = Runner(
        token=invest_token,
        prepared_strategy=prepared,
        dst=args.dst,
        params=RunnerParams.from_environment(
            debug=args.debug))
    runner.run()


if __name__ == "__main__":
    main()
