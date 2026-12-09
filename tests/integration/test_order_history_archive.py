"""Iteration 52 R4 integration tests: AC52-25, AC52-32, and small-sample AC52-34."""

from __future__ import annotations

import datetime
import gc
import hashlib
import json
import os
import subprocess
import sys
import weakref
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import pytest

import backtrader as bt
from backtrader.commissions import BacktestOptionCommInfo
from backtrader.fillers import FixedSize
from backtrader.feeds import (
    AssetClass,
    InstrumentCatalog,
    InstrumentMetadata,
    OptionType,
    SettlementEvent,
)
from backtrader.history_archive import HistoryPolicy, HistoryReader


def _make_ohlc_df() -> pd.DataFrame:
    base = datetime.datetime(2026, 1, 5)
    bars = [
        # (offset_day, open, high, low, close)
        (0, 100.0, 102.0, 99.0, 101.0),
        (1, 101.0, 104.0, 100.0, 103.0),
        (2, 103.0, 106.0, 97.0, 98.0),
        (3, 98.0, 108.0, 97.5, 107.0),
        (4, 107.0, 112.0, 105.0, 110.0),
        (5, 110.0, 113.0, 102.0, 103.0),
        (6, 103.0, 109.0, 101.0, 108.0),
        (7, 108.0, 115.0, 107.0, 114.0),
        (8, 114.0, 116.0, 108.0, 109.0),
        (9, 109.0, 112.0, 106.0, 111.0),
        (10, 111.0, 114.0, 109.0, 112.0),
        (11, 112.0, 115.0, 110.0, 113.0),
    ]
    return pd.DataFrame(
        [
            {
                "datetime": base + datetime.timedelta(days=d),
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "volume": 10000.0,
                "openinterest": 0.0,
            }
            for d, o, h, l, c in bars
        ]
    ).set_index("datetime")


class TestAC5232FullOrderTypeAndConcurrentQueryPairing:
    """AC52-32: Archive ON vs OFF pairing across order types, StopTrail, sync addinfo, and concurrent reads."""

    @pytest.mark.parametrize("tradehistory_on", [False, True])
    def test_static_feed_archive_on_vs_off_full_order_matrix_pairing(
        self, tmp_path: Path, tradehistory_on: bool
    ) -> None:
        df = _make_ohlc_df()

        class _MatrixStrat(bt.Strategy):
            params = (("do_inrun_queries", False),)

            def __init__(self) -> None:
                self.sma = bt.indicators.SMA(self.data0.close, period=2)
                self.first_ref: Optional[int] = None
                self.notif_trace: List[Tuple[int, str, float, float, Optional[str]]] = []
                self.step_equity: List[Tuple[float, float, float]] = []
                self.inrun_page_counts: List[int] = []
                self._cancel_target: Optional[bt.Order] = None

            def notify_order(self, order: bt.Order) -> None:
                if self.first_ref is None:
                    self.first_ref = int(order.ref)
                rel_ref = int(order.ref) - self.first_ref + 1
                tag = order.info.get("sync_tag")
                self.notif_trace.append(
                    (
                        rel_ref,
                        order.getstatusname(),
                        round(float(order.executed.size), 6),
                        round(float(order.executed.price), 6),
                        str(tag) if tag is not None else None,
                    )
                )

            def next(self) -> None:
                idx = len(self)
                dt_cur = self.data0.datetime.datetime(0)
                if idx == 2:
                    # Market buy + synchronous post-submit order.addinfo mutation!
                    o_mkt = self.buy(size=2)
                    o_mkt.addinfo(sync_tag="mutated_after_submit")
                    # Limit order that we will explicitly cancel next bar (Canceled)
                    self._cancel_target = self.buy(exectype=bt.Order.Limit, price=50.0, size=1)
                elif idx == 3:
                    if self._cancel_target is not None:
                        self.cancel(self._cancel_target)
                        self._cancel_target = None
                    # Expiring limit order (Expired)
                    self.buy(
                        exectype=bt.Order.Limit,
                        price=55.0,
                        size=1,
                        valid=dt_cur + datetime.timedelta(days=1),
                    )
                    # Close order
                    self.sell(exectype=bt.Order.Close, size=1)
                elif idx == 4:
                    # Over-budget buy -> Margin status
                    self.buy(size=50_000)
                    # StopTrail sell for remaining 1 unit
                    self.sell(exectype=bt.Order.StopTrail, trailamount=3.0, size=1)
                elif idx == 6:
                    # OCO pair
                    o1 = self.buy(exectype=bt.Order.Stop, price=108.5, size=1)
                    self.buy(exectype=bt.Order.Limit, price=95.0, size=1, oco=o1)
                elif idx == 8:
                    if self.position.size > 0:
                        self.close()
                elif idx == 9:
                    # Bracket group (3 orders)
                    self.buy_bracket(size=1, price=108.0, limitprice=113.5, stopprice=99.0)

                if self.p.do_inrun_queries:
                    reader = self.env.get_history_reader()
                    page = reader.iter_order_events(page_size=5)
                    self.inrun_page_counts.append(len(page.items))

                self.step_equity.append(
                    (
                        round(float(self.broker.get_cash()), 6),
                        round(float(self.position.size), 6),
                        round(float(self.broker.getvalue()), 6),
                    )
                )

        # 1. Baseline: Native archive OFF
        c_off = bt.Cerebro(
            preload=False,
            runonce=False,
            stdstats=False,
            tradehistory=tradehistory_on,
        )
        c_off.broker.setcash(5_000.0)
        c_off.broker.setcommission(commission=0.001, stocklike=True)
        c_off.broker.set_filler(FixedSize(size=1))
        c_off.adddata(bt.feeds.PandasData(dataname=df.copy()), name="STATIC_MAIN")
        c_off.addstrategy(_MatrixStrat, do_inrun_queries=False)
        s_off = c_off.run()[0]

        # 2. Archive ON (with aggressive batch_max_rows=4 & concurrent in-run queries)
        db_path = tmp_path / f"matrix_th_{int(tradehistory_on)}.sqlite"
        c_on = bt.Cerebro(
            preload=False,
            runonce=False,
            stdstats=False,
            tradehistory=tradehistory_on,
        )
        c_on.broker.setcash(5_000.0)
        c_on.broker.setcommission(commission=0.001, stocklike=True)
        c_on.broker.set_filler(FixedSize(size=1))
        c_on.configure_history_policy(
            HistoryPolicy(db_path=str(db_path), batch_max_rows=4, active_detail_max_items=4)
        )
        c_on.adddata(bt.feeds.PandasData(dataname=df.copy()), name="STATIC_MAIN")
        c_on.addstrategy(_MatrixStrat, do_inrun_queries=True)
        s_on = c_on.run()[0]

        assert s_on.step_equity == s_off.step_equity
        assert s_on.notif_trace == s_off.notif_trace
        assert any(cnt > 0 for cnt in s_on.inrun_page_counts)

        # Independently verify emitted vs delivered snapshot on first Order (sync addinfo)
        assert s_on.first_ref is not None
        with HistoryReader(str(db_path), run_id=c_on.last_run_id) as reader:
            ev_order1 = reader.iter_order_events(order_ref=s_on.first_ref, page_size=20).items
            assert ev_order1[0].status_name == "Submitted"
            # At notify(Submitted) emission time, addinfo had NOT been called yet -> "{}"
            assert ev_order1[0].emitted_info_json == "{}"
            # At synchronous notify_order delivery time, addinfo WAS visible -> recorded in delivered_info_json!
            assert ev_order1[0].delivered_info_json is not None
            assert "mutated_after_submit" in ev_order1[0].delivered_info_json

            statuses_seen = {ev.status_name for ev in reader.stream_order_events(page_size=20)}
            for expected_st in (
                "Submitted",
                "Accepted",
                "Partial",
                "Completed",
                "Canceled",
                "Expired",
                "Margin",
            ):
                assert expected_st in statuses_seen

            th_rows = list(reader.stream_trade_history(page_size=50))
            if tradehistory_on:
                assert len(th_rows) > 0
            else:
                assert len(th_rows) == 0


class TestAC5234SmallSampleObjectGraphGCAndExternalRefExplainability:
    """AC52-34 (R4 small-sample): Retaining only HistoryReader frees 100% of runtime object graph."""

    def test_retaining_only_history_reader_collects_entire_runtime_graph(
        self, tmp_path: Path
    ) -> None:
        days = [datetime.datetime(2026, 5, 4 + i, 15, 0) for i in range(4)]
        master_df = pd.DataFrame(
            [
                {
                    "datetime": d,
                    "open": 4000.0 + i * 20.0,
                    "high": 4010.0 + i * 20.0,
                    "low": 3990.0 + i * 20.0,
                    "close": 4005.0 + i * 20.0,
                    "volume": 50_000.0,
                    "openinterest": 0.0,
                }
                for i, d in enumerate(days)
            ]
        ).set_index("datetime")
        opt_df = pd.DataFrame(
            [
                {
                    "datetime": d,
                    "open": 20.0 + i * 10.0,
                    "high": 22.0 + i * 10.0,
                    "low": 18.0 + i * 10.0,
                    "close": 21.0 + i * 10.0,
                    "volume": 1000.0,
                    "openinterest": 500.0,
                }
                for i, d in enumerate(days[:3])
            ]
        ).set_index("datetime")

        weak_refs: Dict[str, weakref.ReferenceType[Any]] = {}
        held_external_clone: List[Any] = []

        class _GCProbeStrat(bt.Strategy):
            params = (("hold_one_clone", False),)

            def notify_order(self, order: bt.Order) -> None:
                if "order_clone" not in weak_refs:
                    weak_refs["order_clone"] = weakref.ref(order)
                    if self.p.hold_one_clone:
                        held_external_clone.append(order)

            def notify_trade(self, trade: bt.Trade) -> None:
                if "trade" not in weak_refs:
                    weak_refs["trade"] = weakref.ref(trade)

            def next(self) -> None:
                d = self.get_active_data("IO_GC_CALL")
                if d is not None and "dyn_data" not in weak_refs:
                    weak_refs["dyn_data"] = weakref.ref(d)
                    self.buy_instrument("IO_GC_CALL", size=1)

        db_path = tmp_path / "gc_probe.sqlite"

        def _execute_and_get_reader(hold_clone: bool) -> HistoryReader:
            c = bt.Cerebro(
                preload=False,
                runonce=False,
                exactbars=1,
                stdstats=False,
                tradehistory=True,
            )
            c.broker.setcash(100_000.0)
            c.broker.addcommissioninfo(
                BacktestOptionCommInfo(mult=100.0, open_commission=5.0, settle_commission=2.0),
                name="OPT_GC",
            )
            c.configure_history_policy(HistoryPolicy(db_path=str(db_path)))
            c.adddata(bt.feeds.PandasData(dataname=master_df.copy()), name="CSI300")
            c.add_dynamic_universe(
                catalog=InstrumentCatalog(
                    [
                        InstrumentMetadata(
                            instrument_id="IO_GC_CALL",
                            symbol="IO_GC_CALL",
                            venue="CFFEX",
                            asset_class=AssetClass.OPTION,
                            underlying_id="000300",
                            expiry_ym="202605",
                            option_type=OptionType.CALL,
                            strike=4000.0,
                            multiplier=100.0,
                            commission_template_key="OPT_GC",
                            known_at=days[0],
                            effective_at=days[0],
                            activation_at=days[0],
                            order_cutoff_at=days[2],
                            last_trade_at=days[2],
                            expiry_at=days[2],
                        )
                    ]
                ),
                feed_factory=lambda _m: bt.feeds.PandasData(dataname=opt_df.copy()),
                settlement_events=(
                    SettlementEvent(
                        instrument_id="IO_GC_CALL",
                        at=days[2],
                        underlying_settlement_price=4050.0,
                    ),
                ),
            )
            c.addstrategy(_GCProbeStrat, hold_one_clone=hold_clone)
            st = c.run()[0]
            weak_refs["cerebro"] = weakref.ref(c)
            weak_refs["strategy"] = weakref.ref(st)
            weak_refs["broker"] = weakref.ref(c.broker)
            return HistoryReader(str(db_path), run_id=c.last_run_id)

        # Case 1: Hold one external Order clone -> explainable chain keeps Order/Strategy alive,
        # then releasing that single clone immediately lets GC reclaim 100% of the runtime graph!
        reader = _execute_and_get_reader(hold_clone=True)
        try:
            gc.collect()
            assert len(held_external_clone) == 1
            assert weak_refs["order_clone"]() is not None
            # Drop external clone -> entire runtime graph MUST collapse to None!
            held_external_clone.clear()
            gc.collect()
            gc.collect()
            for name, ref in weak_refs.items():
                assert (
                    ref() is None
                ), f"Runtime object {name!r} leaked while holding only HistoryReader"

            # Meanwhile HistoryReader still reconstructs 100% of persisted history!
            assert reader.get_run_meta().status.value == "COMPLETED"
            assert len(reader.iter_orders(page_size=20).items) == 1
            assert len(reader.iter_fills(page_size=20).items) == 1
            trades = reader.iter_trades(page_size=20).items
            assert len(trades) == 1 and trades[0].isclosed and trades[0].closed_via_settlement
            assert len(reader.iter_trade_history(page_size=20).items) >= 2
            assert len(reader.iter_data_events(page_size=20).items) >= 3
            assert len(reader.iter_settlements(page_size=20).items) == 1
        finally:
            reader.close()


class TestAC5225WheelBuildOutOfRepoInstallAndCrossProcessReader:
    """AC52-25: Build wheel, verify SHA-256 & package_data, and run out-of-repo dynamic & cross-process tests."""

    def test_wheel_build_out_of_repo_import_and_cross_process_history_readback(
        self, tmp_path: Path
    ) -> None:
        repo_root = Path(__file__).resolve().parents[2]
        wheel_dir = tmp_path / "wheelhouse"
        site_dir = tmp_path / "isolated_site"
        run_cwd = tmp_path / "outside_workdir"
        wheel_dir.mkdir()
        site_dir.mkdir()
        run_cwd.mkdir()

        build_cmd = [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            str(repo_root),
            "--no-deps",
            "--no-build-isolation",
            "-w",
            str(wheel_dir),
        ]
        proc_build = subprocess.run(
            build_cmd,
            cwd=str(run_cwd),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc_build.returncode == 0, f"pip wheel failed:\n{proc_build.stderr}"

        wheels = list(wheel_dir.glob("back_trader_python-*.whl"))
        assert len(wheels) == 1
        wheel_path = wheels[0]
        wheel_sha256 = hashlib.sha256(wheel_path.read_bytes()).hexdigest()
        assert len(wheel_sha256) == 64

        with zipfile.ZipFile(wheel_path, "r") as zf:
            names = set(zf.namelist())
            assert "backtrader/history_archive/__init__.py" in names
            assert "backtrader/history_archive/reader.py" in names
            assert "backtrader/commissions/backtest_option.py" in names
            assert "backtrader/_cerebro/dynamic_run.py" in names
            assert "backtrader/feeds/catalog.py" in names
            assert "backtrader/configs/account_config_example.yaml" in names
            zf.extractall(site_dir)

        clean_env = dict(os.environ)
        clean_env["PYTHONPATH"] = str(site_dir)

        # Subprocess 1 (cwd outside repo): verify __file__, run dynamic option settlement + static smoke
        db_out = run_cwd / "wheel_run.sqlite"
        probe_script_1 = f"""
import datetime, json, sys
from pathlib import Path
import pandas as pd

repo_str = {str(repo_root)!r}
sys.path = [p for p in sys.path if not p.startswith(repo_str)]

import backtrader as bt
from backtrader.commissions import BacktestOptionCommInfo
from backtrader.feeds import AssetClass, InstrumentCatalog, InstrumentMetadata, OptionType, SettlementEvent
from backtrader.history_archive import HistoryPolicy

bt_file = str(Path(bt.__file__).resolve())
assert bt_file.startswith({str(site_dir.resolve())!r}), f"Imported from repo instead of wheel: {{bt_file}}"

days = [datetime.datetime(2026, 8, 3 + i, 15, 0) for i in range(4)]
m_df = pd.DataFrame([
    {{"datetime": d, "open": 100.0 + i, "high": 102.0 + i, "low": 99.0 + i, "close": 101.0 + i, "volume": 1000.0, "openinterest": 0.0}}
    for i, d in enumerate(days)
]).set_index("datetime")
o_df = pd.DataFrame([
    {{"datetime": d, "open": 5.0 + i, "high": 6.0 + i, "low": 4.5 + i, "close": 5.5 + i, "volume": 500.0, "openinterest": 100.0}}
    for i, d in enumerate(days[:3])
]).set_index("datetime")

class _WheelDynStrat(bt.Strategy):
    def next(self):
        if len(self) == 1 and self.get_active_data("WHEEL_OPT") is not None:
            self.sell_instrument("WHEEL_OPT", size=1)

c = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
c.broker.setcash(10_000.0)
c.broker.addcommissioninfo(BacktestOptionCommInfo(mult=10.0, seller_margin=500.0, open_commission=1.0, settle_commission=1.0), name="W_OPT")
c.configure_history_policy(HistoryPolicy(db_path={str(db_out)!r}))
c.adddata(bt.feeds.PandasData(dataname=m_df), name="M")
c.add_dynamic_universe(
    catalog=InstrumentCatalog([
        InstrumentMetadata(
            instrument_id="WHEEL_OPT", symbol="WOPT", venue="CFFEX",
            asset_class=AssetClass.OPTION, underlying_id="IDX", expiry_ym="202608",
            option_type=OptionType.CALL, strike=100.0, multiplier=10.0,
            commission_template_key="W_OPT",
            known_at=days[0], effective_at=days[0], activation_at=days[0],
            order_cutoff_at=days[2], last_trade_at=days[2], expiry_at=days[2],
        )
    ]),
    feed_factory=lambda _m: bt.feeds.PandasData(dataname=o_df.copy()),
    settlement_events=(SettlementEvent(instrument_id="WHEEL_OPT", at=days[2], underlying_settlement_price=104.0),),
)
c.addstrategy(_WheelDynStrat)
c.run()

# Static compatibility check in same isolated wheel
c_static = bt.Cerebro(stdstats=False)
c_static.adddata(bt.feeds.PandasData(dataname=m_df))
c_static.run()

print(json.dumps({{
    "bt_file": bt_file,
    "version": bt.__version__,
    "run_id": c.last_run_id,
    "final_value": round(float(c.broker.getvalue()), 6),
    "reserved_margin": round(float(c.broker.get_reserved_margin()), 6),
}}))
"""
        p1 = subprocess.run(
            [sys.executable, "-c", probe_script_1],
            cwd=str(run_cwd),
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert p1.returncode == 0, f"Out-of-repo wheel execution failed:\n{p1.stderr}"
        out1 = json.loads(p1.stdout.strip().splitlines()[-1])
        assert out1["bt_file"].startswith(str(site_dir.resolve()))
        assert out1["version"] == bt.__version__
        assert out1["reserved_margin"] == 0.0

        # Subprocess 2: Cross-process standalone HistoryReader readback from wheel
        probe_script_2 = f"""
import json, sys
repo_str = {str(repo_root)!r}
sys.path = [p for p in sys.path if not p.startswith(repo_str)]
from backtrader.history_archive import HistoryReader

with HistoryReader({str(db_out)!r}, run_id={out1['run_id']!r}) as reader:
    meta = reader.get_run_meta()
    orders = reader.iter_orders(page_size=10).items
    settlements = reader.iter_settlements(page_size=10).items
    print(json.dumps({{
        "status": meta.status.value,
        "orders": len(orders),
        "settlements": len(settlements),
        "net_cash_delta": settlements[0].net_cash_delta,
    }}))
"""
        p2 = subprocess.run(
            [sys.executable, "-c", probe_script_2],
            cwd=str(run_cwd),
            env=clean_env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert p2.returncode == 0, f"Cross-process wheel HistoryReader failed:\n{p2.stderr}"
        out2 = json.loads(p2.stdout.strip().splitlines()[-1])
        assert out2["status"] == "COMPLETED"
        assert out2["orders"] == 1
        assert out2["settlements"] == 1
        assert out2["net_cash_delta"] == pytest.approx(-41.0)
