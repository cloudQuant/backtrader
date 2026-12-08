"""Unit tests for TradeLogger live-mode log rotation and change-driven / interval throttling."""

from __future__ import annotations

import datetime
import json
from pathlib import Path

import backtrader as bt
import pandas as pd
import yaml


def _make_df(bars: int = 12) -> pd.DataFrame:
    base = datetime.datetime(2026, 12, 1, 9, 0, 0)
    rows = []
    for i in range(bars):
        px = 100.0 + i * 0.5
        rows.append(
            {
                "datetime": base + datetime.timedelta(minutes=i),
                "open": px,
                "high": px + 0.2,
                "low": px - 0.2,
                "close": px + 0.1,
                "volume": 100 + i,
                "openinterest": 50,
            }
        )
    df = pd.DataFrame(rows).set_index("datetime")
    return df


class _OpenHoldCloseStrategy(bt.Strategy):
    def __init__(self):
        self.sma = bt.indicators.SMA(self.data.close, period=2)

    def next(self):
        bar_idx = len(self)
        if bar_idx == 3 and not self.position:
            self.buy(size=2)
        elif bar_idx == 8 and self.position:
            self.close()


def test_default_params_preserve_backtest_behavior():
    defaults = bt.observers.TradeLogger.params
    assert defaults._get("max_file_bytes") == 0
    assert defaults._get("backup_count") == 1
    assert defaults._get("position_log_on_change_only") is False
    assert defaults._get("position_heartbeat_seconds") == 0.0
    assert defaults._get("value_log_interval_seconds") == 0.0
    assert defaults._get("bar_log_min_interval_seconds") == 0.0
    assert defaults._get("snapshot_on_change_only") is False


def test_rotating_file_handler_caps_log_size(tmp_path: Path):
    log_dir = tmp_path / "rot_logs"
    cerebro = bt.Cerebro(stdstats=False)
    data = bt.feeds.PandasData(dataname=_make_df(60))
    cerebro.adddata(data, name="TEST")
    cerebro.addstrategy(_OpenHoldCloseStrategy)
    cerebro.addobserver(
        bt.observers.TradeLogger,
        log_dir=str(log_dir),
        log_indicators=False,
        log_ticks=False,
        max_file_bytes=1200,
        backup_count=1,
    )
    cerebro.run()

    bar_log = log_dir / "bar.log"
    bar_backup = log_dir / "bar.log.1"
    assert bar_log.is_file()
    assert bar_backup.is_file()
    assert bar_log.stat().st_size <= 1500
    assert bar_backup.stat().st_size <= 1500
    assert not (log_dir / "bar.log.2").exists()
    assert not (log_dir / "indicator.log").exists()
    assert not (log_dir / "tick.log").exists()


def test_position_and_snapshot_change_only_throttling(tmp_path: Path):
    log_dir = tmp_path / "pos_logs"
    cerebro = bt.Cerebro(stdstats=False)
    data = bt.feeds.PandasData(dataname=_make_df(12))
    cerebro.adddata(data, name="SYM")
    cerebro.addstrategy(_OpenHoldCloseStrategy)
    cerebro.addobserver(
        bt.observers.TradeLogger,
        log_dir=str(log_dir),
        log_indicators=False,
        log_ticks=False,
        position_log_on_change_only=True,
        position_heartbeat_seconds=3600.0,
        snapshot_on_change_only=True,
        snapshot_interval=120,
    )
    cerebro.run()

    pos_lines = (log_dir / "position.log").read_text(encoding="utf-8").splitlines()
    parsed_sizes = [json.loads(line)["size"] for line in pos_lines]
    # Initial flat observation (0), fill open (2), fill close (0) -> 3 rows instead of 12
    assert parsed_sizes == [0, 2, 0]

    order_lines = (log_dir / "order.log").read_text(encoding="utf-8").splitlines()
    trade_lines = (log_dir / "trade.log").read_text(encoding="utf-8").splitlines()
    assert len(order_lines) >= 4
    assert len(trade_lines) == 2

    snap = yaml.safe_load((log_dir / "current_position.yaml").read_text(encoding="utf-8"))
    assert snap["positions"] == {}


def test_value_and_bar_interval_throttling_preserves_report_counts(tmp_path: Path):
    log_dir = tmp_path / "val_bar_logs"
    cerebro = bt.Cerebro(stdstats=False)
    data = bt.feeds.PandasData(dataname=_make_df(15))
    cerebro.adddata(data, name="BTC-USDT")
    cerebro.addstrategy(_OpenHoldCloseStrategy)
    cerebro.addobserver(
        bt.observers.TradeLogger,
        log_dir=str(log_dir),
        log_indicators=False,
        log_ticks=False,
        value_log_interval_seconds=3600.0,
        bar_log_min_interval_seconds=3600.0,
    )
    results = cerebro.run()
    strat = results[0]
    tlog_obs = next(
        obs for obs in strat.stats if isinstance(obs, bt.observers.TradeLogger)
    )

    bar_lines = (log_dir / "bar.log").read_text(encoding="utf-8").splitlines()
    assert len(bar_lines) == 1

    # Cash changes twice (buy fill on bar 4, sell fill on bar 9), plus initial observation -> 3 rows instead of 15
    val_lines = (log_dir / "value.log").read_text(encoding="utf-8").splitlines()
    assert len(val_lines) == 3

    # In-memory report bar counter must remain 100% exact despite file throttling
    rep = tlog_obs.report()
    assert rep["event_counts"]["bars"] == 15
    assert rep["event_counts"]["trades"] == 2
