"""Common utilities for hft alignment demo.

Provides shared configuration, argument parsing, and path resolution
for Binance BBO alignment comparison strategies.
"""
from __future__ import annotations

import argparse
import importlib
from collections import Counter
from pathlib import Path

from backtrader.brokers.matching.examples import get_hftbacktest_demo_example_specs
from backtrader.utils.paths import find_project_root

DEFAULT_DATA_DIR = find_project_root(__file__) / "tests/datas/binance_bbo_demo"
DEFAULT_SYMBOL = "ETH/USDT"
STRATEGY_NAMES = tuple(spec.name for spec in get_hftbacktest_demo_example_specs())
DEFAULT_STRATEGY = STRATEGY_NAMES[0]
DEFAULT_TICK_SIZE = 0.01
DEFAULT_LOT_SIZE = 0.001
DEFAULT_DECISION_INTERVAL_NS = 100_000_000
DEFAULT_MAX_DECISIONS = 500
DEFAULT_MAKER_COMMISSION = -0.00005
DEFAULT_TAKER_COMMISSION = 0.0007
DEFAULT_QUEUE_MODEL_POWER = 3.0


def default_paths(data_dir: Path) -> dict[str, Path]:
    """Build paths to data files for the alignment demo.

    Args:
        data_dir: Root directory containing demo data files.

    Returns:
        Dict with paths to orderbook, ticks, market_data, and latency files.
    """
    return {
        "orderbook": data_dir / "orderbook_ETHUSDT_20240101.jsonl",
        "ticks": data_dir / "tick_ETHUSDT_20240101.csv",
        "market_data": data_dir / "ETHUSDT_20240101.npz",
        "latency": data_dir / "latency_20240101.npz",
    }


def add_common_arguments(parser: argparse.ArgumentParser, include_strategy: bool = True) -> argparse.ArgumentParser:
    """Add common command-line arguments for alignment demo scripts.

    Args:
        parser: ArgumentParser instance to add arguments to.
        include_strategy: Whether to include --strategy argument.

    Returns:
        The same parser instance for chaining.
    """
    if include_strategy:
        parser.add_argument("--strategy", default=DEFAULT_STRATEGY, choices=STRATEGY_NAMES)
    parser.add_argument("--data-dir", default=str(DEFAULT_DATA_DIR))
    parser.add_argument("--symbol", default=DEFAULT_SYMBOL)
    parser.add_argument("--tick-size", type=float, default=DEFAULT_TICK_SIZE)
    parser.add_argument("--lot-size", type=float, default=DEFAULT_LOT_SIZE)
    parser.add_argument("--decision-interval-ns", type=int, default=DEFAULT_DECISION_INTERVAL_NS)
    parser.add_argument("--max-decisions", type=int, default=DEFAULT_MAX_DECISIONS)
    parser.add_argument("--maker-commission", type=float, default=DEFAULT_MAKER_COMMISSION)
    parser.add_argument("--taker-commission", type=float, default=DEFAULT_TAKER_COMMISSION)
    parser.add_argument("--queue-model-power", type=float, default=DEFAULT_QUEUE_MODEL_POWER)
    return parser


def resolve_paths(args) -> dict[str, Path]:
    """Resolve data file paths from command-line arguments.

    Args:
        args: Parsed command-line arguments.

    Returns:
        Dict of paths to data files.
    """
    return default_paths(Path(args.data_dir))


def fill_counter(fills) -> Counter:
    """Build a Counter of (side, price, size) tuples from fill events.

    Args:
        fills: Iterable of fill event objects with side, price, and size attributes.

    Returns:
        Counter mapping (side, price, size) to occurrence count.
    """
    return Counter((item.side, round(float(item.price), 8), round(float(item.size), 8)) for item in fills)


def hftbacktest_blocked() -> int | None:
    """Return the BLOCKED exit code when the optional hftbacktest engine is absent.

    The alignment demo needs a second engine to be meaningful; without the optional
    package the entrypoints report a blocked result instead of failing on an import.
    """
    try:
        engine = importlib.import_module("hftbacktest")
        orders = importlib.import_module("hftbacktest.order")
        for name in ("BacktestAsset", "HashMapMarketDepthBacktest"):
            getattr(engine, name)
        for name in ("BUY", "GTX", "LIMIT", "PARTIALLY_FILLED", "SELL"):
            getattr(orders, name)
    except (ImportError, AttributeError) as exc:
        print(f"BLOCKED: optional engine 'hftbacktest' unavailable ({exc}); install a compatible hftbacktest and its dependencies")
        return 2
    return None


def missing_data(paths, required):
    """Report missing input files before running either engine."""
    missing = [paths[name] for name in required if not paths[name].is_file()]
    if missing:
        print("BLOCKED: missing data: " + ", ".join(map(str, missing)) + "; supply --data-dir with the required files")
        return True
    return False
