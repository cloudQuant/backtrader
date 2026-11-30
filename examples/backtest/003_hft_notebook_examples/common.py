"""Common utilities for hft notebook examples.

Provides shared configuration, argument parsing, and path resolution
for Binance BBO comparison strategies.
"""

from __future__ import annotations

import argparse
import importlib
from collections import Counter
from pathlib import Path

STRATEGY_CONFIG = {
    "basis_alpha_market_making": {
        "data_subdir": "btcusdt_20240102",
        "symbol": "BTC/USDT",
        "tick_size": 0.1,
        "lot_size": 0.001,
        "decision_interval_ns": 100_000_000,
        "maker_commission": -0.00005,
        "taker_commission": 0.0007,
        "queue_model_power": 3.0,
        "market_data_name": "BTCUSDT_20240102.npz",
        "orderbook_name": "orderbook_BTCUSDT_20240102.jsonl",
        "ticks_name": "tick_BTCUSDT_20240102.csv",
        "latency_name": "latency_20240102.npz",
    },
    "apt_alpha_market_making": {
        "data_subdir": "btcusdt_20240102",
        "symbol": "BTC/USDT",
        "tick_size": 0.1,
        "lot_size": 0.001,
        "decision_interval_ns": 100_000_000,
        "maker_commission": -0.00005,
        "taker_commission": 0.0007,
        "queue_model_power": 3.0,
        "market_data_name": "BTCUSDT_20240102.npz",
        "orderbook_name": "orderbook_BTCUSDT_20240102.jsonl",
        "ticks_name": "tick_BTCUSDT_20240102.csv",
        "latency_name": "latency_20240102.npz",
    },
    "glft_market_making": {
        "data_subdir": "ethusdt_20240101",
        "symbol": "ETH/USDT",
        "tick_size": 0.01,
        "lot_size": 0.001,
        "decision_interval_ns": 100_000_000,
        "maker_commission": -0.00005,
        "taker_commission": 0.0007,
        "queue_model_power": 2.0,
        "market_data_name": "ETHUSDT_20240101.npz",
        "orderbook_name": "orderbook_ETHUSDT_20240101.jsonl",
        "ticks_name": "tick_ETHUSDT_20240101.csv",
        "latency_name": "latency_20240101.npz",
    },
}

EXAMPLE_ROOT = Path(__file__).resolve().parent
DEFAULT_DATA_ROOT = EXAMPLE_ROOT / "data"
STRATEGY_NAMES = tuple(STRATEGY_CONFIG)
DEFAULT_STRATEGY = STRATEGY_NAMES[0]
DEFAULT_MAX_DECISIONS = 200
DEFAULT_BTC_DATE = "2024-01-02"


def default_paths(
    strategy: str, data_root: Path, btc_date: str = DEFAULT_BTC_DATE
) -> dict[str, Path]:
    """Build paths to data files for a given strategy.

    Args:
        strategy: Strategy name key from STRATEGY_CONFIG.
        data_root: Root directory containing strategy data subdirectories.

    Returns:
        Dict with paths to root, orderbook, ticks, market_data, and latency files.
    """
    config = STRATEGY_CONFIG[strategy]
    from datetime import date

    date_token = date.fromisoformat(btc_date).strftime("%Y%m%d")
    btc_strategy = strategy in ("basis_alpha_market_making", "apt_alpha_market_making")

    def resolved(value):
        return value.replace("20240102", date_token) if btc_strategy else value

    root = Path(data_root) / resolved(config["data_subdir"])
    return {
        "root": root,
        "orderbook": root / resolved(config["orderbook_name"]),
        "ticks": root / resolved(config["ticks_name"]),
        "market_data": root / resolved(config["market_data_name"]),
        "latency": root / resolved(config["latency_name"]),
    }


def resolve_runtime(args) -> dict[str, float | int | str]:
    """Extract runtime parameters from parsed args, falling back to strategy defaults.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Dict of runtime parameters (symbol, tick_size, lot_size, etc.).
    """
    config = STRATEGY_CONFIG[args.strategy]
    return {
        "symbol": args.symbol or config["symbol"],
        "tick_size": float(args.tick_size if args.tick_size is not None else config["tick_size"]),
        "lot_size": float(args.lot_size if args.lot_size is not None else config["lot_size"]),
        "decision_interval_ns": int(
            args.decision_interval_ns
            if args.decision_interval_ns is not None
            else config["decision_interval_ns"]
        ),
        "maker_commission": float(
            args.maker_commission
            if args.maker_commission is not None
            else config["maker_commission"]
        ),
        "taker_commission": float(
            args.taker_commission
            if args.taker_commission is not None
            else config["taker_commission"]
        ),
        "queue_model_power": float(
            args.queue_model_power
            if args.queue_model_power is not None
            else config["queue_model_power"]
        ),
    }


def add_common_arguments(
    parser: argparse.ArgumentParser, include_strategy: bool = True
) -> argparse.ArgumentParser:
    """Add common command-line arguments for notebook example scripts.

    Args:
        parser: ArgumentParser instance to add arguments to.
        include_strategy: Whether to include --strategy argument.

    Returns:
        The same parser instance for chaining.
    """
    if include_strategy:
        parser.add_argument("--strategy", default=DEFAULT_STRATEGY, choices=STRATEGY_NAMES)
    parser.add_argument("--data-root", default=str(DEFAULT_DATA_ROOT))
    parser.add_argument("--btc-date", default=DEFAULT_BTC_DATE, help="BTC data date, YYYY-MM-DD")
    parser.add_argument("--symbol", default=None)
    parser.add_argument("--tick-size", type=float, default=None)
    parser.add_argument("--lot-size", type=float, default=None)
    parser.add_argument("--decision-interval-ns", type=int, default=None)
    parser.add_argument("--max-decisions", type=int, default=DEFAULT_MAX_DECISIONS)
    parser.add_argument("--maker-commission", type=float, default=None)
    parser.add_argument("--taker-commission", type=float, default=None)
    parser.add_argument("--queue-model-power", type=float, default=None)
    return parser


def resolve_paths(args) -> dict[str, Path]:
    """Resolve data file paths from command-line arguments.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Dict of paths to data files.
    """
    return default_paths(
        args.strategy, Path(args.data_root), getattr(args, "btc_date", DEFAULT_BTC_DATE)
    )


def fill_counter(fills) -> Counter:
    """Build a Counter of (side, price, size) tuples from fill events.

    Args:
        fills: Iterable of fill event objects with side, price, and size attributes.

    Returns:
        Counter mapping (side, price, size) to occurrence count.
    """
    return Counter(
        (item.side, round(float(item.price), 8), round(float(item.size), 8)) for item in fills
    )


def missing_data(paths, required=("orderbook", "ticks", "market_data")):
    missing = [paths[name] for name in required if not paths[name].is_file()]
    if missing:
        print(
            "BLOCKED: missing data: "
            + ", ".join(map(str, missing))
            + "; prepare local data or select --data-root"
        )
        return True
    return False


def hftbacktest_blocked():
    try:
        engine = importlib.import_module("hftbacktest")
        orders = importlib.import_module("hftbacktest.order")
        for name in ("BacktestAsset", "HashMapMarketDepthBacktest"):
            getattr(engine, name)
        for name in ("BUY", "GTX", "LIMIT", "PARTIALLY_FILLED", "SELL"):
            getattr(orders, name)
    except (ImportError, AttributeError) as exc:
        print(
            f"BLOCKED: optional engine 'hftbacktest' unavailable ({exc}); install a compatible hftbacktest and its dependencies"
        )
        return True
    return False
