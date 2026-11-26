"""Run hftbacktest on the Binance BBO alignment demo.

This script runs only the hftbacktest side of the Binance BBO alignment demo
and outputs the results in JSON format.
"""
from __future__ import annotations

import argparse

from backtrader.brokers.matching.binance_bbo_compare import engine_result_to_json, run_binance_bbo_hftbacktest_strategy

from common import add_common_arguments, missing_data, hftbacktest_blocked, resolve_paths


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the hftbacktest side of the Binance BBO alignment demo")
    return add_common_arguments(parser, include_strategy=True)


def main() -> int:
    """Run hftbacktest strategy on Binance BBO demo data.

    Returns:
        int: Exit code (0 for success).
    """
    args = _build_parser().parse_args()
    blocked = hftbacktest_blocked()
    if blocked is not None:
        return blocked

    paths = resolve_paths(args)
    if missing_data(paths, ("market_data",)):
        return 2
    result = run_binance_bbo_hftbacktest_strategy(
        strategy_name=args.strategy,
        orderbook_path=paths["orderbook"],
        tick_path=paths["ticks"],
        market_data_path=paths["market_data"],
        symbol=args.symbol,
        tick_size=args.tick_size,
        lot_size=args.lot_size,
        decision_interval_ns=args.decision_interval_ns,
        maker_commission=args.maker_commission,
        taker_commission=args.taker_commission,
        queue_model_power=args.queue_model_power,
        max_decisions=args.max_decisions,
    )
    print(engine_result_to_json(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
