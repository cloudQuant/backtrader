"""Run hftbacktest on migrated notebook strategies.

This script runs the hftbacktest side of the migrated hftbacktest
notebook strategies on prepared Binance BBO data.
"""
from __future__ import annotations

import argparse

from backtrader.brokers.matching.binance_bbo_compare import engine_result_to_json, run_binance_bbo_hftbacktest_strategy

from common import add_common_arguments, missing_data, hftbacktest_blocked, resolve_paths, resolve_runtime


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the hftbacktest side of migrated hftbacktest notebook strategies")
    return add_common_arguments(parser, include_strategy=True)


def main() -> int:
    """Run hftbacktest strategy on prepared Binance BBO data.

    Returns:
        int: Exit code (0 for success).
    """
    args = _build_parser().parse_args()
    if hftbacktest_blocked():
        return 2
    paths = resolve_paths(args)
    if missing_data(paths, ("market_data",)):
        return 2
    runtime = resolve_runtime(args)
    result = run_binance_bbo_hftbacktest_strategy(
        strategy_name=args.strategy,
        orderbook_path=paths["orderbook"],
        tick_path=paths["ticks"],
        market_data_path=paths["market_data"],
        symbol=runtime["symbol"],
        tick_size=runtime["tick_size"],
        lot_size=runtime["lot_size"],
        decision_interval_ns=runtime["decision_interval_ns"],
        maker_commission=runtime["maker_commission"],
        taker_commission=runtime["taker_commission"],
        queue_model_power=runtime["queue_model_power"],
        max_decisions=args.max_decisions,
    )
    print(engine_result_to_json(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
