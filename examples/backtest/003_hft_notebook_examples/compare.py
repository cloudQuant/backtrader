"""Compare migrated hftbacktest notebook strategies on prepared Binance data.

This script compares backtrader and hftbacktest results on the prepared
Binance BBO demo data for the notebook examples.
"""
from __future__ import annotations

import argparse
import json
from dataclasses import asdict

from backtrader.brokers.matching.binance_bbo_compare import compare_binance_bbo_strategy

from common import add_common_arguments, missing_data, hftbacktest_blocked, fill_counter, resolve_paths, resolve_runtime


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Compare migrated hftbacktest notebook strategies on prepared Binance data")
    return add_common_arguments(parser, include_strategy=True)


def main() -> int:
    """Run comparison of backtrader and hftbacktest on Binance data.

    Returns:
        int: Exit code (0 for success).
    """
    args = _build_parser().parse_args()
    if hftbacktest_blocked():
        return 2
    paths = resolve_paths(args)
    if missing_data(paths):
        return 2
    runtime = resolve_runtime(args)
    result = compare_binance_bbo_strategy(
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
    bt_fills = fill_counter(result.backtrader.fills)
    hft_fills = fill_counter(result.hftbacktest.fills)
    payload = {
        "canonical_matches": {
            "balance": abs(result.backtrader.balance - result.hftbacktest.balance) < 1e-5,
            "position": abs(result.backtrader.position - result.hftbacktest.position) < 1e-12,
            "num_trades": result.backtrader.num_trades == result.hftbacktest.num_trades,
            "fills_multiset": bt_fills == hft_fills,
            "fills_normalized_order": result.matches.get("fills_normalized_order", False),
        },
        "raw_comparison": asdict(result),
    }
    print(json.dumps(payload, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
