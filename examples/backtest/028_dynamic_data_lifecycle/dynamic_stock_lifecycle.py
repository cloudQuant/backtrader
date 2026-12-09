#!/usr/bin/env python
"""Example 1 (AC52-21): Dynamic Stock IPO Listing, Trading, and Delisting Lifecycle.

Demonstrates:
  - Real file-streaming CSV dynamic feeds via ``StreamingCSVFeedFactory``
  - Dual-view ``known_at`` / ``activation_at`` IPO onboarding
  - Per-instrument isolated ``DynamicIndicatorScope`` (SMA vs benchmark)
  - Strict by-ID ordering (``buy_instrument``, ``close_instrument``)
  - ``DRAINING`` reduce-only close and Tier-1/Tier-2 ``ARCHIVED`` sealing
  - SQLite WAL ``HistoryReader`` readback of orders, fills, trades, and lifecycle events

Usage:
    python examples/backtest/028_dynamic_data_lifecycle/dynamic_stock_lifecycle.py
"""

from __future__ import annotations

import datetime
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pandas as pd

import backtrader as bt
from backtrader.feeds import (
    AssetClass,
    InstrumentCatalog,
    InstrumentMetadata,
    InstrumentStatus,
    RetirementPolicy,
    SourceLayout,
    SourceLocator,
    StreamingCSVFeedFactory,
)
from backtrader.history_archive import HistoryPolicy, HistoryReader


def _write_csv(path: Path, rows: List[Tuple[datetime.datetime, float]]) -> None:
    lines = ["datetime,open,high,low,close,volume,openinterest"]
    for dt_obj, close_px in rows:
        lines.append(
            f"{dt_obj.strftime('%Y-%m-%d')},{close_px:.2f},{close_px + 0.8:.2f},"
            f"{close_px - 0.8:.2f},{close_px:.2f},50000,0"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


class StockLifecycleStrategy(bt.Strategy):
    """Trade dynamically listed stocks against a fixed index benchmark."""

    def __init__(self) -> None:
        self.bench_sma = bt.indicators.SMA(self.data0.close, period=3)
        self.transitions: List[Tuple[str, str, str]] = []
        self.completed_orders: int = 0

    def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
        return {
            "sma": bt.indicators.SMA(data.close, period=2),
            "rel_strength": data.close - self.data0.close * 0.01,
        }

    def notify_order(self, order: bt.Order) -> None:
        if order.status == bt.Order.Completed:
            self.completed_orders += 1

    def notify_data_state(self, event: Any) -> None:
        self.transitions.append((event.instrument_id, event.from_state.value, event.to_state.value))

    def next(self) -> None:
        for dyn_data in self.active_datas:
            inst_id = dyn_data.instrument_id
            inds = self.get_dynamic_indicators(inst_id)
            pos = self.getposition(dyn_data)
            if not pos.size and float(dyn_data.close[0]) > float(inds["sma"][0]):
                self.buy_instrument(inst_id, size=100)
            elif pos.size > 0 and float(dyn_data.close[0]) >= 25.0:
                self.close_instrument(inst_id)

        # In DRAINING with allow_reduce_only_in_draining=True, safely exit any remaining stock
        for candidate_id in ("SH688001", "SZ300999"):
            if self.get_dynamic_data_status(candidate_id) == InstrumentStatus.DRAINING:
                self.close_instrument(candidate_id, exectype=bt.Order.Close)


def run_stock_lifecycle_example(workdir: Path) -> Dict[str, Any]:
    """Execute the streaming stock lifecycle backtest and return verified metrics."""
    workdir.mkdir(parents=True, exist_ok=True)
    days = [datetime.datetime(2026, 1, 5 + i) for i in range(10)]
    bench_df = pd.DataFrame(
        [
            {
                "datetime": d,
                "open": 3000.0 + i * 10.0,
                "high": 3015.0 + i * 10.0,
                "low": 2990.0 + i * 10.0,
                "close": 3005.0 + i * 10.0,
                "volume": 1_000_000.0,
                "openinterest": 0.0,
            }
            for i, d in enumerate(days)
        ]
    ).set_index("datetime")

    csv_ipo = workdir / "sh688001.csv"
    csv_delist = workdir / "sz300999.csv"
    _write_csv(
        csv_ipo,
        [
            (days[2], 20.0),
            (days[3], 21.5),
            (days[4], 23.0),
            (days[5], 25.5),
            (days[6], 26.0),
            (days[7], 26.5),
        ],
    )
    _write_csv(
        csv_delist,
        [
            (days[0], 15.0),
            (days[1], 16.2),
            (days[2], 17.5),
            (days[3], 18.0),
            (days[4], 18.4),
        ],
    )

    catalog = InstrumentCatalog(
        [
            InstrumentMetadata(
                instrument_id="SH688001",
                symbol="688001",
                venue="SSE",
                asset_class=AssetClass.STOCK,
                known_at=days[1],
                effective_at=days[2],
                activation_at=days[2],
                order_cutoff_at=days[6],
                last_trade_at=days[7],
                source=SourceLocator(
                    layout=SourceLayout.SINGLE_FILE,
                    path=str(csv_ipo),
                    has_header=True,
                ),
            ),
            InstrumentMetadata(
                instrument_id="SZ300999",
                symbol="300999",
                venue="SZSE",
                asset_class=AssetClass.STOCK,
                known_at=days[0],
                effective_at=days[0],
                activation_at=days[0],
                order_cutoff_at=days[3],
                last_trade_at=days[4],
                source=SourceLocator(
                    layout=SourceLayout.SINGLE_FILE,
                    path=str(csv_delist),
                    has_header=True,
                ),
            ),
        ]
    )

    db_path = workdir / "stock_lifecycle_history.sqlite"
    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.broker.setcash(100_000.0)
    cerebro.broker.setcommission(commission=0.0005, stocklike=True)
    cerebro.configure_history_policy(HistoryPolicy(db_path=str(db_path)))
    cerebro.adddata(bt.feeds.PandasData(dataname=bench_df), name="CSI300_BENCH")
    cerebro.add_dynamic_universe(
        catalog=catalog,
        feed_factory=StreamingCSVFeedFactory(timeframe=bt.TimeFrame.Days, compression=1),
        retirement_policy=RetirementPolicy(allow_reduce_only_in_draining=True),
        fixed_window_budget=16,
    )
    cerebro.addstrategy(StockLifecycleStrategy)
    strat = cerebro.run()[0]

    with HistoryReader(str(db_path), run_id=cerebro.last_run_id) as reader:
        meta = reader.get_run_meta()
        orders = reader.iter_orders(page_size=50).items
        trades = reader.iter_trades(page_size=50).items

    return {
        "final_value": float(cerebro.broker.getvalue()),
        "completed_orders": strat.completed_orders,
        "archived_count": sum(1 for _, _, to_s in strat.transitions if to_s == "ARCHIVED"),
        "run_status": meta.status.value,
        "recorded_orders": len(orders),
        "closed_trades": sum(1 for t in trades if t.isclosed),
    }


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="bt_iter52_stock_") as tmp:
        summary = run_stock_lifecycle_example(Path(tmp))
        print("Dynamic Stock Lifecycle Summary:", summary)


if __name__ == "__main__":
    main()
