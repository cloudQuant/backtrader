"""Iteration 52 R4 integration tests: AC52-18..21 dynamic vs static pairing, counterfactuals, and examples."""

from __future__ import annotations

import datetime
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pandas as pd
import pytest

import backtrader as bt
from backtrader.feeds import (
    AssetClass,
    InstrumentCatalog,
    InstrumentMetadata,
    RetirementPolicy,
    SourceLayout,
    SourceLocator,
    StreamingCSVFeedFactory,
    TermsAmendment,
)
import importlib.util
import sys

from backtrader.history_archive import HistoryPolicy, HistoryReader


def _load_example_fn(module_filename: str, fn_name: str):
    ex_dir = (
        Path(__file__).resolve().parents[2] / "examples" / "backtest" / "028_dynamic_data_lifecycle"
    )
    mod_path = ex_dir / module_filename
    mod_name = f"_iter52_ex_{mod_path.stem}"
    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return getattr(mod, fn_name)


run_futures_night_session_example = _load_example_fn(
    "dynamic_futures_night_session.py", "run_futures_night_session_example"
)
run_option_cash_settlement_example = _load_example_fn(
    "dynamic_option_cash_settlement.py", "run_option_cash_settlement_example"
)
run_stock_lifecycle_example = _load_example_fn(
    "dynamic_stock_lifecycle.py", "run_stock_lifecycle_example"
)


def _df_from_bars(rows: List[Tuple[datetime.datetime, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "datetime": dt_val,
                "open": float(px),
                "high": float(px) + 1.0,
                "low": max(0.5, float(px) - 1.0),
                "close": float(px),
                "volume": 10_000.0,
                "openinterest": 0.0,
            }
            for dt_val, px in rows
        ]
    ).set_index("datetime")


class TestAC5218FullNumericAndFillerPairing:
    """AC52-18: Event-by-event pairing between dynamic and static benchmark runs."""

    def test_indicator_dependent_custom_filler_exact_pairing(self, tmp_path: Path) -> None:
        """Verify [100, 100, 120, 130, 140] SMA2>105 custom filler matches static 1-to-1."""
        days = [datetime.datetime(2026, 2, 2 + i) for i in range(5)]
        prices = [100.0, 100.0, 120.0, 130.0, 140.0]
        master_df = _df_from_bars(list(zip(days, prices, strict=True)))
        dyn_df = _df_from_bars(list(zip(days, prices, strict=True)))

        def _make_sma_gated_filler(holder: Dict[str, Any]):
            def _filler(order: bt.Order, price: float, ago: int) -> float:
                sma_ind = holder.get("sma")
                # Stage 3 runs BEFORE Stage 5a indicator advance, so SMA still reflects t-1!
                if sma_ind is None or len(sma_ind) < 2:
                    return 0.0
                if float(sma_ind[0]) > 105.0:
                    return abs(float(order.executed.remsize))
                return 0.0

            return _filler

        # 1. Native Static Benchmark (data0 = master, data1 = target stock)
        static_holder: Dict[str, Any] = {}

        class _StaticStrat(bt.Strategy):
            def __init__(self) -> None:
                self.sma = bt.indicators.SMA(self.datas[0].close, period=2)
                static_holder["sma"] = self.sma
                self.target_sma = bt.indicators.SMA(self.datas[1].close, period=2)
                self.submitted = False
                self.order_events: List[Tuple[str, float, float, float]] = []
                self.step_snapshots: List[Tuple[str, float, float, float, float]] = []

            def notify_order(self, order: bt.Order) -> None:
                if order.status in (
                    bt.Order.Submitted,
                    bt.Order.Accepted,
                    bt.Order.Completed,
                ):
                    self.order_events.append(
                        (
                            order.getstatusname(),
                            float(order.executed.dt or 0.0),
                            float(order.executed.price or 0.0),
                            float(order.executed.comm or 0.0),
                        )
                    )

            def next(self) -> None:
                if len(self) == 2 and not self.submitted:
                    self.submitted = True
                    self.buy(data=self.datas[1], size=3)
                self.step_snapshots.append(
                    (
                        self.datas[0].datetime.date(0).isoformat(),
                        float(self.target_sma[0]),
                        float(self.broker.get_cash()),
                        float(self.getposition(self.datas[1]).size),
                        float(self.broker.getvalue()),
                    )
                )

        c_static = bt.Cerebro(preload=False, runonce=False, stdstats=False)
        c_static.broker.setcash(10_000.0)
        c_static.broker.setcommission(commission=0.001, stocklike=True)
        c_static.broker.set_filler(_make_sma_gated_filler(static_holder))
        c_static.adddata(bt.feeds.PandasData(dataname=master_df.copy()), name="MASTER")
        c_static.adddata(bt.feeds.PandasData(dataname=dyn_df.copy()), name="STK_A")
        c_static.addstrategy(_StaticStrat)
        s_static = c_static.run()[0]

        # 2. Dynamic Lifecycle Mode
        dyn_holder: Dict[str, Any] = {}

        class _DynStrat(bt.Strategy):
            def __init__(self) -> None:
                self.sma = bt.indicators.SMA(self.datas[0].close, period=2)
                dyn_holder["sma"] = self.sma
                self.submitted = False
                self.order_events: List[Tuple[str, float, float, float]] = []
                self.step_snapshots: List[Tuple[str, float, float, float, float]] = []

            def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
                return {"sma": bt.indicators.SMA(data.close, period=2)}

            def notify_order(self, order: bt.Order) -> None:
                if order.status in (
                    bt.Order.Submitted,
                    bt.Order.Accepted,
                    bt.Order.Completed,
                ):
                    self.order_events.append(
                        (
                            order.getstatusname(),
                            float(order.executed.dt or 0.0),
                            float(order.executed.price or 0.0),
                            float(order.executed.comm or 0.0),
                        )
                    )

            def next(self) -> None:
                dyn_d = self.get_active_data("STK_A")
                assert dyn_d is not None
                if len(self) == 2 and not self.submitted:
                    self.submitted = True
                    self.buy_instrument("STK_A", size=3)
                t_sma = self.get_dynamic_indicators("STK_A")["sma"]
                self.step_snapshots.append(
                    (
                        self.datas[0].datetime.date(0).isoformat(),
                        float(t_sma[0]),
                        float(self.broker.get_cash()),
                        float(self.getposition(dyn_d).size),
                        float(self.broker.getvalue()),
                    )
                )

        cat = InstrumentCatalog(
            [
                InstrumentMetadata(
                    instrument_id="STK_A",
                    symbol="STK_A",
                    venue="SSE",
                    asset_class=AssetClass.STOCK,
                    known_at=days[0],
                    effective_at=days[0],
                    activation_at=days[0],
                )
            ]
        )
        c_dyn = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
        c_dyn.broker.setcash(10_000.0)
        c_dyn.broker.setcommission(commission=0.001, stocklike=True)
        c_dyn.broker.set_filler(_make_sma_gated_filler(dyn_holder))
        c_dyn.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "filler.sqlite")))
        c_dyn.adddata(bt.feeds.PandasData(dataname=master_df.copy()), name="MASTER")
        c_dyn.add_dynamic_universe(
            catalog=cat,
            feed_factory=lambda _m: bt.feeds.PandasData(dataname=dyn_df.copy()),
        )
        c_dyn.addstrategy(_DynStrat)
        s_dyn = c_dyn.run()[0]

        # On bar index 2 (day 3, price=120): before Stage 5a, SMA is still avg(100,100)=100 <= 105!
        # So the order MUST NOT fill on day 3 (price=120); it MUST fill on day 4 (price=130)!
        completed_static = [e for e in s_static.order_events if e[0] == "Completed"]
        completed_dyn = [e for e in s_dyn.order_events if e[0] == "Completed"]
        assert len(completed_static) == 1 and len(completed_dyn) == 1
        assert completed_static[0][2] == pytest.approx(130.0)
        assert s_dyn.order_events == s_static.order_events
        assert s_dyn.step_snapshots == pytest.approx(s_static.step_snapshots)

    def test_intraday_1500_dynamic_only_bar_aligns_with_static_oldsync_false(
        self, tmp_path: Path
    ) -> None:
        """Fixed master jumps 14:59 -> 15:02 while dynamic has 15:00 signal & 15:01 fill."""
        t1458 = datetime.datetime(2026, 3, 2, 14, 58)
        t1459 = datetime.datetime(2026, 3, 2, 14, 59)
        t1500 = datetime.datetime(2026, 3, 2, 15, 0)
        t1501 = datetime.datetime(2026, 3, 2, 15, 1)
        t1502 = datetime.datetime(2026, 3, 2, 15, 2)

        master_df = _df_from_bars([(t1458, 100.0), (t1459, 101.0), (t1502, 104.0)])
        dyn_df = _df_from_bars(
            [
                (t1458, 50.0),
                (t1459, 51.0),
                (t1500, 60.0),  # Unique breakout signal > 58 only at 15:00!
                (t1501, 62.0),  # Earliest execution bar = 15:01!
                (t1502, 65.0),
            ]
        )

        class _StaticIntraday(bt.Strategy):
            def __init__(self) -> None:
                self.m_sma = bt.indicators.SMA(self.datas[0].close, period=2)
                self.nextstart_calls = 0
                self.fills: List[Tuple[datetime.datetime, float]] = []

            def nextstart(self) -> None:
                self.nextstart_calls += 1
                self.next()

            def notify_order(self, order: bt.Order) -> None:
                if order.status == bt.Order.Completed:
                    self.fills.append((bt.num2date(order.executed.dt), float(order.executed.price)))

            def next(self) -> None:
                if (
                    float(self.datas[1].close[0]) >= 60.0
                    and self.getposition(self.datas[1]).size == 0
                    and not self.fills
                ):
                    self.buy(data=self.datas[1], size=2)

        c_st = bt.Cerebro(preload=False, runonce=False, oldsync=False, stdstats=False)
        c_st.broker.setcash(50_000.0)
        c_st.adddata(
            bt.feeds.PandasData(
                dataname=master_df.copy(), timeframe=bt.TimeFrame.Minutes, compression=1
            )
        )
        c_st.adddata(
            bt.feeds.PandasData(
                dataname=dyn_df.copy(), timeframe=bt.TimeFrame.Minutes, compression=1
            )
        )
        c_st.addstrategy(_StaticIntraday)
        s_st = c_st.run()[0]

        class _DynIntraday(bt.Strategy):
            def __init__(self) -> None:
                self.m_sma = bt.indicators.SMA(self.datas[0].close, period=2)
                self.nextstart_calls = 0
                self.fills: List[Tuple[datetime.datetime, float]] = []

            def nextstart(self) -> None:
                self.nextstart_calls += 1
                self.next()

            def notify_order(self, order: bt.Order) -> None:
                if order.status == bt.Order.Completed:
                    self.fills.append((bt.num2date(order.executed.dt), float(order.executed.price)))

            def next(self) -> None:
                d = self.get_active_data("FUT_INTRA")
                if (
                    d is not None
                    and float(d.close[0]) >= 60.0
                    and self.getposition(d).size == 0
                    and not self.fills
                ):
                    self.buy_instrument("FUT_INTRA", size=2)

        cat = InstrumentCatalog(
            [
                InstrumentMetadata(
                    instrument_id="FUT_INTRA",
                    symbol="FUT_INTRA",
                    venue="SHFE",
                    asset_class=AssetClass.FUTURES,
                    known_at=t1458,
                    effective_at=t1458,
                    activation_at=t1458,
                )
            ]
        )
        c_dy = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
        c_dy.broker.setcash(50_000.0)
        c_dy.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "intra.sqlite")))
        c_dy.adddata(
            bt.feeds.PandasData(
                dataname=master_df.copy(), timeframe=bt.TimeFrame.Minutes, compression=1
            )
        )
        c_dy.add_dynamic_universe(
            catalog=cat,
            feed_factory=lambda _m: bt.feeds.PandasData(
                dataname=dyn_df.copy(), timeframe=bt.TimeFrame.Minutes, compression=1
            ),
        )
        c_dy.addstrategy(_DynIntraday)
        s_dy = c_dy.run()[0]

        # Dynamic _nextstart_delivered latch guarantees nextstart fires at most once (AC52-08)!
        assert s_dy.nextstart_calls == 1
        assert s_dy.fills == [(t1501, 62.0)]
        assert s_dy.fills == s_st.fills
        assert float(c_dy.broker.getvalue()) == pytest.approx(float(c_st.broker.getvalue()))

    def test_multi_scenario_independent_economic_ledger_reconciliation(
        self, tmp_path: Path
    ) -> None:
        """Verify COMM_FIXED vs COMM_PERC at px=200, reverse-lex FIFO cash competition, and tradeid reopen."""
        days = [datetime.datetime(2026, 4, 1 + i) for i in range(6)]
        master_df = _df_from_bars([(d, 200.0 + i * 5.0) for i, d in enumerate(days)])
        z_df = _df_from_bars(
            [
                (days[0], 200.0),
                (days[1], 200.0),
                (days[2], 220.0),
                (days[3], 210.0),
                (days[4], 230.0),
            ]
        )
        a_df = _df_from_bars(
            [
                (days[0], 200.0),
                (days[1], 200.0),
                (days[2], 210.0),
                (days[3], 215.0),
                (days[4], 220.0),
            ]
        )

        class _EcoStrat(bt.Strategy):
            def __init__(self) -> None:
                self.rejections: List[Tuple[str, str]] = []
                self.completed: List[Tuple[str, int, float, float]] = []

            def notify_order(self, order: bt.Order) -> None:
                inst = getattr(order.data, "instrument_id", "")
                if order.status in (bt.Order.Rejected, bt.Order.Margin):
                    self.rejections.append((inst, order.getstatusname()))
                elif order.status == bt.Order.Completed:
                    self.completed.append(
                        (
                            inst,
                            int(order.p.tradeid),
                            float(order.executed.price),
                            float(order.executed.comm),
                        )
                    )

            def next(self) -> None:
                idx = len(self)
                if idx == 1:
                    # Submit Z_FIXED BEFORE A_PERC with cash=500 -> Z_FIXED (cost 400 + 1.50) wins FIFO!
                    # A_PERC (cost 400 + 4.0) must get Margin-rejected!
                    self.buy_instrument("Z_FIXED", size=2, tradeid=10)
                    self.buy_instrument("A_PERC", size=2, tradeid=20)
                elif idx == 2:
                    # Close Z_FIXED flat under tradeid=10 at next bar (px=220)
                    self.sell_instrument("Z_FIXED", size=2, tradeid=10)
                elif idx == 3:
                    # Now Z_FIXED is flat -> reopen with NEW tradeid=99!
                    self.buy_instrument("Z_FIXED", size=1, tradeid=99)
                elif idx == 4:
                    self.close_instrument("Z_FIXED", tradeid=99)

        cat = InstrumentCatalog(
            [
                InstrumentMetadata(
                    instrument_id="A_PERC",
                    symbol="A_PERC",
                    venue="SSE",
                    asset_class=AssetClass.STOCK,
                    commission_template_key="PERC_1PCT",
                    known_at=days[0],
                    effective_at=days[0],
                    activation_at=days[0],
                ),
                InstrumentMetadata(
                    instrument_id="Z_FIXED",
                    symbol="Z_FIXED",
                    venue="SSE",
                    asset_class=AssetClass.STOCK,
                    commission_template_key="FIXED_075",
                    known_at=days[0],
                    effective_at=days[0],
                    activation_at=days[0],
                ),
            ]
        )
        feeds = {"Z_FIXED": z_df, "A_PERC": a_df}
        c = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
        c.broker.setcash(500.0)
        c.broker.addcommissioninfo(
            bt.CommInfoBase(commission=0.75, commtype=bt.CommInfoBase.COMM_FIXED, stocklike=True),
            name="FIXED_075",
        )
        c.broker.addcommissioninfo(
            bt.CommInfoBase(commission=0.01, commtype=bt.CommInfoBase.COMM_PERC, stocklike=True),
            name="PERC_1PCT",
        )
        c.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "eco.sqlite")))
        c.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
        c.add_dynamic_universe(
            catalog=cat,
            feed_factory=lambda m: bt.feeds.PandasData(dataname=feeds[m.instrument_id].copy()),
        )
        c.addstrategy(_EcoStrat)
        strat = c.run()[0]

        # Independent hand-calculated ledger:
        # 1. Z_FIXED buy 2 @ 200, comm = 2 * 0.75 = 1.50 -> cash = 500 - 400 - 1.50 = 98.50
        # 2. A_PERC buy 2 @ 200 (needs 400 + 4.00 = 404 > 98.50) -> Margin rejected!
        # 3. Z_FIXED sell 2 @ 220 (tradeid=10), comm = 1.50 -> cash = 98.50 + 440 - 1.50 = 537.00
        # 4. Z_FIXED buy 1 @ 210 (tradeid=99), comm = 0.75 -> cash = 537.00 - 210 - 0.75 = 326.25
        # 5. Z_FIXED sell 1 @ 230 (tradeid=99), comm = 0.75 -> cash = 326.25 + 230 - 0.75 = 555.50
        assert strat.rejections == [("A_PERC", "Margin")]
        assert strat.completed == [
            ("Z_FIXED", 10, 200.0, 1.5),
            ("Z_FIXED", 10, 220.0, 1.5),
            ("Z_FIXED", 99, 210.0, 0.75),
            ("Z_FIXED", 99, 230.0, 0.75),
        ]
        assert float(c.broker.get_cash()) == pytest.approx(555.50)
        assert float(c.broker.getvalue()) == pytest.approx(555.50)


class TestAC5219CounterfactualPermutationAndMultiRunIsolation:
    """AC52-19: Counterfactual future perturbation invariance, layout parity, and multi-run isolation."""

    def test_counterfactual_future_announcements_and_prices_do_not_alter_past(
        self, tmp_path: Path
    ) -> None:
        days = [datetime.datetime(2026, 6, 1 + i) for i in range(8)]
        t_cut = days[4]

        def _run_world(world_tag: str, perturb_future: bool) -> List[Tuple[Any, ...]]:
            m_prices = [100.0, 102.0, 101.0, 104.0, 106.0] + (
                [500.0, 600.0, 700.0] if perturb_future else [107.0, 108.0, 109.0]
            )
            s_prices = [20.0, 21.0, 22.5, 21.5, 24.0] + (
                [99.0, 1.0, 88.0] if perturb_future else [24.5, 25.0, 25.5]
            )
            master_df = _df_from_bars(list(zip(days, m_prices, strict=True)))
            stk1_df = _df_from_bars(list(zip(days, s_prices, strict=True)))
            stk_future_df = _df_from_bars([(days[6], 50.0), (days[7], 55.0)])

            metas = [
                InstrumentMetadata(
                    instrument_id="STK_CORE",
                    symbol="CORE",
                    venue="SSE",
                    asset_class=AssetClass.STOCK,
                    known_at=days[0],
                    effective_at=days[0],
                    activation_at=days[0],
                )
            ]
            amendments = []
            feeds = {"STK_CORE": stk1_df}
            if perturb_future:
                metas.append(
                    InstrumentMetadata(
                        instrument_id="STK_FUTURE_IPO",
                        symbol="FUTIPO",
                        venue="SSE",
                        asset_class=AssetClass.STOCK,
                        known_at=days[5],
                        effective_at=days[6],
                        activation_at=days[6],
                    )
                )
                amendments.append(
                    TermsAmendment(
                        instrument_id="STK_CORE",
                        known_at=days[5],
                        effective_at=days[6],
                        multiplier=10.0,
                    )
                )
                feeds["STK_FUTURE_IPO"] = stk_future_df

            class _ProbeStrat(bt.Strategy):
                def __init__(self) -> None:
                    self.pre_cut_trace: List[Tuple[Any, ...]] = []

                def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
                    return {"sma": bt.indicators.SMA(data.close, period=2)}

                def next(self) -> None:
                    cur_dt = self.datas[0].datetime.datetime(0)
                    d = self.get_active_data("STK_CORE")
                    if d is not None and len(self) == 2:
                        self.buy_instrument("STK_CORE", size=10)
                    elif d is not None and len(self) == 4:
                        self.sell_instrument("STK_CORE", size=5)
                    if cur_dt <= t_cut:
                        fut_status = self.get_dynamic_data_status("STK_FUTURE_IPO").value
                        sma_val = (
                            float(self.get_dynamic_indicators("STK_CORE")["sma"][0])
                            if d is not None
                            else -1.0
                        )
                        self.pre_cut_trace.append(
                            (
                                cur_dt.isoformat(),
                                fut_status,
                                [x.instrument_id for x in self.active_datas],
                                round(sma_val, 8),
                                round(float(self.broker.get_cash()), 8),
                                round(float(self.broker.getvalue()), 8),
                            )
                        )

            c = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
            c.broker.setcash(50_000.0)
            c.configure_history_policy(
                HistoryPolicy(db_path=str(tmp_path / f"cf_{world_tag}.sqlite"))
            )
            c.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
            c.add_dynamic_universe(
                catalog=InstrumentCatalog(metas, amendments=amendments),
                feed_factory=lambda m: bt.feeds.PandasData(dataname=feeds[m.instrument_id].copy()),
            )
            c.addstrategy(_ProbeStrat)
            st = c.run()[0]
            return st.pre_cut_trace

        trace_base = _run_world("base", perturb_future=False)
        trace_perturbed = _run_world("perturbed", perturb_future=True)
        assert len(trace_base) == 5
        assert trace_base == trace_perturbed

    def test_catalog_shuffle_single_vs_shard_layout_and_repeated_cerebro_run_isolation(
        self, tmp_path: Path
    ) -> None:
        days = [datetime.datetime(2026, 7, 1 + i) for i in range(6)]
        master_df = _df_from_bars([(d, 100.0 + i) for i, d in enumerate(days)])

        contracts = {
            f"INST_{k:02d}": [(d, 30.0 + k * 2.0 + i * 0.75) for i, d in enumerate(days[1:5])]
            for k in range(5)
        }

        # Write single-file CSVs and one combined shard CSV
        single_metas: List[InstrumentMetadata] = []
        shard_metas: List[InstrumentMetadata] = []
        shard_chunks: List[bytes] = []
        offset = 0
        for inst_id, rows in contracts.items():
            sf = tmp_path / f"{inst_id}.csv"
            sf.write_text(
                "datetime,open,high,low,close,volume,openinterest\n"
                + "".join(
                    f"{dt_v.strftime('%Y-%m-%d')},{px:.2f},{px+1:.2f},{px-1:.2f},{px:.2f},1000,0\n"
                    for dt_v, px in rows
                ),
                encoding="utf-8",
            )
            raw_bytes = "".join(
                f"{dt_v.strftime('%Y-%m-%d')},{px:.2f},{px+1:.2f},{px-1:.2f},{px:.2f},1000,0\n"
                for dt_v, px in rows
            ).encode("ascii")
            start_b = offset
            offset += len(raw_bytes)
            shard_chunks.append(raw_bytes)

            common_kw = {
                "instrument_id": inst_id,
                "symbol": inst_id,
                "venue": "SYNTH",
                "asset_class": AssetClass.FUTURES,
                "known_at": days[1],
                "effective_at": days[1],
                "activation_at": days[1],
                "order_cutoff_at": days[4],
                "last_trade_at": days[4],
            }
            single_metas.append(
                InstrumentMetadata(
                    **common_kw,
                    source=SourceLocator(SourceLayout.SINGLE_FILE, str(sf), has_header=True),
                )
            )
            shard_metas.append(
                InstrumentMetadata(
                    **common_kw,
                    source=SourceLocator(
                        SourceLayout.SHARD_BYTE_RANGE,
                        str(tmp_path / "all_shard.csv"),
                        byte_start=start_b,
                        byte_end=offset,
                        has_header=False,
                    ),
                )
            )
        (tmp_path / "all_shard.csv").write_bytes(b"".join(shard_chunks))

        shuffled_shard_metas = list(shard_metas)
        random.Random(12345).shuffle(shuffled_shard_metas)

        class _DeterminismStrat(bt.Strategy):
            def next(self) -> None:
                for d in self.active_datas:
                    pos = self.getposition(d)
                    if len(self) == 2 and pos.size == 0:
                        self.buy_instrument(d.instrument_id, size=1)
                    elif len(self) == 4 and pos.size > 0:
                        self.sell_instrument(d.instrument_id, size=1)

        # Single-file run
        db_sf = tmp_path / "sf.sqlite"
        c_sf = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
        c_sf.broker.setcash(100_000.0)
        c_sf.configure_history_policy(HistoryPolicy(db_path=str(db_sf)))
        c_sf.adddata(bt.feeds.PandasData(dataname=master_df.copy()), name="MASTER")
        c_sf.add_dynamic_universe(
            catalog=InstrumentCatalog(single_metas),
            feed_factory=StreamingCSVFeedFactory(shard_block_bytes=1024),
            retirement_policy=RetirementPolicy(allow_reduce_only_in_draining=True),
        )
        c_sf.addstrategy(_DeterminismStrat)
        c_sf.run()
        val_sf = float(c_sf.broker.getvalue())

        # Shuffled shard run + repeated run() with kwargs override on the SAME Cerebro instance!
        db_sh = tmp_path / "sh.sqlite"
        shared_catalog = InstrumentCatalog(shuffled_shard_metas)
        c_sh = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
        c_sh.configure_history_policy(HistoryPolicy(db_path=str(db_sh)))
        c_sh.adddata(bt.feeds.PandasData(dataname=master_df.copy()), name="MASTER")
        c_sh.add_dynamic_universe(
            catalog=shared_catalog,
            feed_factory=StreamingCSVFeedFactory(shard_block_bytes=512),
            retirement_policy=RetirementPolicy(allow_reduce_only_in_draining=True),
        )
        c_sh.addstrategy(_DeterminismStrat)

        assert c_sh.p.tradehistory is False
        c_sh.broker.setcash(100_000.0)
        c_sh.run(tradehistory=True)
        run_id_1 = c_sh.last_run_id
        val_sh_1 = float(c_sh.broker.getvalue())
        # Verify kwargs override was cleanly restored after run()!
        assert c_sh.p.tradehistory is False

        # Second run on the SAME Cerebro instance (with default tradehistory=False)
        c_sh.broker.setcash(100_000.0)
        c_sh.run()
        run_id_2 = c_sh.last_run_id
        val_sh_2 = float(c_sh.broker.getvalue())

        assert run_id_1 is not None and run_id_2 is not None and run_id_1 != run_id_2
        assert val_sf == pytest.approx(val_sh_1)
        assert val_sf == pytest.approx(val_sh_2)

        with HistoryReader(str(db_sh)) as reader:
            th_run1 = reader.iter_trade_history(run_id=run_id_1, page_size=100).items
            th_run2 = reader.iter_trade_history(run_id=run_id_2, page_size=100).items
            orders_1 = reader.iter_orders(run_id=run_id_1, page_size=100).items
            orders_2 = reader.iter_orders(run_id=run_id_2, page_size=100).items

        assert len(th_run1) > 0
        assert len(th_run2) == 0
        assert len(orders_1) == 10 and len(orders_2) == 10


class TestAC5220AndAC5221StaticOverheadAndLifecycleExamples:
    """AC52-20 static hot-path guard and AC52-21 3 runnable lifecycle examples."""

    def test_static_runnext_hot_path_zero_dynamic_overhead(self) -> None:
        """Verify _DYNAMIC_BUILD_ACTIVE stays False and static Cerebro incurs zero dynamic controller setup."""
        import backtrader.lineroot as lineroot_mod

        assert lineroot_mod._DYNAMIC_BUILD_ACTIVE is False

        days = [datetime.datetime(2020, 1, 1) + datetime.timedelta(days=i) for i in range(600)]
        df = _df_from_bars([(d, 100.0 + (i % 17) * 0.5) for i, d in enumerate(days)])

        class _PlainStaticStrat(bt.Strategy):
            def __init__(self) -> None:
                self.sma = bt.indicators.SMA(self.data0.close, period=10)
                self.diff = self.data0.close - self.sma

            def next(self) -> None:
                if float(self.diff[0]) > 1.5 and not self.position:
                    self.buy(size=1)
                elif float(self.diff[0]) < -1.0 and self.position:
                    self.close()

        # Warmup JIT/imports
        for _ in range(2):
            c = bt.Cerebro(preload=False, runonce=False, stdstats=False)
            c.adddata(bt.feeds.PandasData(dataname=df))
            c.addstrategy(_PlainStaticStrat)
            c.run()
            assert getattr(c, "_dynamic_controller", None) is None

        t0 = time.perf_counter()
        for _ in range(5):
            c = bt.Cerebro(preload=False, runonce=False, stdstats=False)
            c.adddata(bt.feeds.PandasData(dataname=df))
            c.addstrategy(_PlainStaticStrat)
            c.run()
        elapsed = time.perf_counter() - t0
        assert elapsed < 5.0
        assert lineroot_mod._DYNAMIC_BUILD_ACTIVE is False

    def test_all_three_lifecycle_examples_execute_end_to_end(self, tmp_path: Path) -> None:
        """Execute stock, futures (night session), and option (cash settlement) examples."""
        stock_res = run_stock_lifecycle_example(tmp_path / "ex_stock")
        assert stock_res["run_status"] == "COMPLETED"
        assert stock_res["archived_count"] == 2
        assert stock_res["completed_orders"] >= 2
        assert stock_res["closed_trades"] >= 1

        fut_res = run_futures_night_session_example(tmp_path / "ex_futures")
        assert fut_res["evidence_mode"] == "expected_rule_derived"
        assert fut_res["fri_night_trading_day"] == datetime.date(2026, 5, 11)
        assert fut_res["sat_early_trading_day"] == datetime.date(2026, 5, 11)
        assert fut_res["rolled"] is True
        assert fut_res["archived_events"] == 2

        opt_res = run_option_cash_settlement_example(tmp_path / "ex_options")
        assert opt_res["mid_reserved_margin"] == pytest.approx(45_000.0)
        assert opt_res["final_reserved_margin"] == pytest.approx(0.0)
        assert opt_res["closed_trades"] == 2
        # Call strike 4000 settled at 4080 (mult 100, fee 10) -> +7,990 net cash delta
        call_net, call_rel = opt_res["settlements"]["IO2601-C-4000"]
        # Put strike 3900 settled OTM at 4080 (fee 10) -> -10 net cash delta, 45,000 margin released
        put_net, put_rel = opt_res["settlements"]["IO2601-P-3900"]
        assert call_net == pytest.approx(7_990.0)
        assert call_rel == pytest.approx(0.0)
        assert put_net == pytest.approx(-10.0)
        assert put_rel == pytest.approx(45_000.0)
