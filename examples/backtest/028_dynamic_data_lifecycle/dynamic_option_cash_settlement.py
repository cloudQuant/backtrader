#!/usr/bin/env python
"""Example 3 (AC52-21): Dynamic Option Chain Selection & Long/Short Cash Settlement.

Demonstrates:
  - Active option-chain selection via ``select_active_data`` without catalog scanning
  - Strict ordering entry ``buy_instrument`` / ``sell_instrument`` (preventing ``None`` Data0 orders)
  - ``BacktestOptionCommInfo`` with explicit seller margin reservation and available-cash tracking
  - Stage-4c ``SettlementEvent`` expiry cash settlement on both long call and short put legs

Usage:
    python examples/backtest/028_dynamic_data_lifecycle/dynamic_option_cash_settlement.py
"""

from __future__ import annotations

import datetime
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pandas as pd

import backtrader as bt
from backtrader.commissions import BacktestOptionCommInfo
from backtrader.feeds import (
    AssetClass,
    InstrumentCatalog,
    InstrumentMetadata,
    OptionType,
    SettlementEvent,
)
from backtrader.history_archive import HistoryPolicy, HistoryReader


def _df_from_prices(days: List[datetime.datetime], closes: List[float]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "datetime": dt_val,
                "open": float(px),
                "high": float(px) + 0.5,
                "low": max(0.1, float(px) - 0.5),
                "close": float(px),
                "volume": 5000.0,
                "openinterest": 1000.0,
            }
            for dt_val, px in zip(days, closes, strict=True)
        ]
    ).set_index("datetime")


class OptionStrangleSettlementStrategy(bt.Strategy):
    """Buy an ITM-trending Call and short an OTM Put, holding both to cash settlement."""

    def __init__(self) -> None:
        self.entered = False
        self.mid_reserved_margin: float = 0.0
        self.settlements: Dict[str, Tuple[float, float]] = {}

    def notify_data_state(self, event: Any) -> None:
        if event.settlement is not None:
            self.settlements[event.instrument_id] = (
                float(event.settlement.net_cash_delta),
                float(event.settlement.released_margin),
            )

    def next(self) -> None:
        if not self.entered:
            calls = self.select_active_data(
                asset_class=AssetClass.OPTION,
                underlying="000300",
                expiry_ym="202601",
                option_type=OptionType.CALL,
                strike_min=4000.0,
                strike_max=4000.0,
            )
            puts = self.select_active_data(
                asset_class=AssetClass.OPTION,
                underlying="000300",
                expiry_ym="202601",
                option_type=OptionType.PUT,
                strike_min=3900.0,
                strike_max=3900.0,
            )
            if calls and puts:
                self.entered = True
                self.buy_instrument(calls[0].instrument_id, size=1, tradeid=1)
                self.sell_instrument(puts[0].instrument_id, size=1, tradeid=2)
        elif len(self) == 3:
            self.mid_reserved_margin = float(self.broker.get_reserved_margin())


def run_option_cash_settlement_example(workdir: Path) -> Dict[str, Any]:
    """Run the option long+short cash settlement example and return verified metrics."""
    workdir.mkdir(parents=True, exist_ok=True)
    days = [datetime.datetime(2026, 1, 12 + i, 15, 0) for i in range(5)]
    index_df = _df_from_prices(days, [3980.0, 4010.0, 4040.0, 4080.0, 4080.0])
    call_df = _df_from_prices(days[:4], [35.0, 42.0, 58.0, 80.0])
    put_df = _df_from_prices(days[:4], [25.0, 18.0, 10.0, 1.0])

    metas = [
        InstrumentMetadata(
            instrument_id="IO2601-C-4000",
            symbol="IO2601-C-4000",
            venue="CFFEX",
            asset_class=AssetClass.OPTION,
            underlying_id="000300",
            expiry_ym="202601",
            option_type=OptionType.CALL,
            strike=4000.0,
            multiplier=100.0,
            commission_template_key="CFFEX_IO_OPT",
            known_at=days[0],
            effective_at=days[0],
            activation_at=days[0],
            order_cutoff_at=days[3],
            last_trade_at=days[3],
            expiry_at=days[3],
        ),
        InstrumentMetadata(
            instrument_id="IO2601-P-3900",
            symbol="IO2601-P-3900",
            venue="CFFEX",
            asset_class=AssetClass.OPTION,
            underlying_id="000300",
            expiry_ym="202601",
            option_type=OptionType.PUT,
            strike=3900.0,
            multiplier=100.0,
            commission_template_key="CFFEX_IO_OPT",
            known_at=days[0],
            effective_at=days[0],
            activation_at=days[0],
            order_cutoff_at=days[3],
            last_trade_at=days[3],
            expiry_at=days[3],
        ),
    ]
    feed_dfs = {"IO2601-C-4000": call_df, "IO2601-P-3900": put_df}

    db_path = workdir / "option_settlement.sqlite"
    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.broker.setcash(200_000.0)
    cerebro.broker.addcommissioninfo(
        BacktestOptionCommInfo(
            mult=100.0,
            open_commission=15.0,
            close_commission=15.0,
            settle_commission=10.0,
            seller_margin=45_000.0,
        ),
        name="CFFEX_IO_OPT",
    )
    cerebro.configure_history_policy(HistoryPolicy(db_path=str(db_path)))
    cerebro.adddata(bt.feeds.PandasData(dataname=index_df), name="CSI300")
    cerebro.add_dynamic_universe(
        catalog=InstrumentCatalog(metas),
        feed_factory=lambda m: bt.feeds.PandasData(dataname=feed_dfs[m.instrument_id].copy()),
        settlement_events=(
            SettlementEvent(
                instrument_id="IO2601-C-4000",
                at=days[3],
                underlying_settlement_price=4080.0,
            ),
            SettlementEvent(
                instrument_id="IO2601-P-3900",
                at=days[3],
                underlying_settlement_price=4080.0,
            ),
        ),
    )
    cerebro.addstrategy(OptionStrangleSettlementStrategy)
    strat = cerebro.run()[0]

    with HistoryReader(str(db_path), run_id=cerebro.last_run_id) as reader:
        trades = reader.iter_trades(page_size=20).items

    return {
        "mid_reserved_margin": strat.mid_reserved_margin,
        "final_reserved_margin": float(cerebro.broker.get_reserved_margin()),
        "settlements": strat.settlements,
        "closed_trades": sum(1 for t in trades if t.isclosed),
        "final_cash": float(cerebro.broker.get_cash()),
        "final_value": float(cerebro.broker.getvalue()),
    }


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="bt_iter52_option_") as tmp:
        summary = run_option_cash_settlement_example(Path(tmp))
        print("Dynamic Option Cash-Settlement Summary:", summary)


if __name__ == "__main__":
    main()
