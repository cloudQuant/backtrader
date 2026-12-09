"""R2 unit tests for multi-source event loop & DynamicIndicatorScope (AC52-07..11)."""

from __future__ import annotations

import datetime
from pathlib import Path
from typing import Any, Dict, List, Tuple

import pandas as pd
import pytest

import backtrader as bt
from backtrader._cerebro.dynamic_scope import DynamicIndicatorScope, _ScopedFixedLineView
from backtrader.errors import (
    ArchivedDataAccessError,
    CrossDynamicDependencyError,
    FixedWindowBudgetExceededError,
    MasterClockCoverageError,
)
from backtrader.feeds import (
    AssetClass,
    InstrumentCatalog,
    InstrumentMetadata,
    InstrumentStatus,
    OptionType,
    RetirementPolicy,
    SettlementEvent,
    SourceLayout,
    SourceLocator,
    StreamingCSVFeedFactory,
)
from backtrader.history_archive import HistoryPolicy
from backtrader.linebuffer import LineBuffer, LinesOperation
from backtrader.lineiterator import _MULTICOUPLER_CLASS_CACHE, LineIterator, LinesCoupler
from backtrader.metabase import OwnerContext


def _write_csv_bars(path: Path, rows: List[Tuple[datetime.datetime, float]], *, fmt: str) -> None:
    lines = ["datetime,open,high,low,close,volume,openinterest"]
    for dt_obj, px in rows:
        lines.append(
            f"{dt_obj.strftime(fmt)},{px:.4f},{px + 1.0:.4f},{px - 1.0:.4f},{px:.4f},1000,0"
        )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _single_source(path: Path) -> SourceLocator:
    return SourceLocator(layout=SourceLayout.SINGLE_FILE, path=str(path), has_header=True)


def _make_pandas_feed(
    rows: List[Tuple[datetime.datetime, float]],
    *,
    timeframe: int = bt.TimeFrame.Days,
    compression: int = 1,
) -> bt.feeds.PandasData:
    df = pd.DataFrame(
        [
            {
                "datetime": dt_obj,
                "open": px,
                "high": px + 1.0,
                "low": px - 1.0,
                "close": px,
                "volume": 1000.0,
                "openinterest": 0.0,
            }
            for dt_obj, px in rows
        ]
    ).set_index("datetime")
    return bt.feeds.PandasData(dataname=df, timeframe=timeframe, compression=compression)


def test_r2_fixed_clock_jump_with_dynamic_signal_matches_static_benchmark(
    tmp_path: Path,
) -> None:
    """AC52-08 & R2 Gate 1: Fixed clock jumps 14:59->15:02 while dynamic bar at 15:00 signals."""
    t_1458 = datetime.datetime(2026, 3, 2, 14, 58)
    t_1459 = datetime.datetime(2026, 3, 2, 14, 59)
    t_1500 = datetime.datetime(2026, 3, 2, 15, 0)
    t_1501 = datetime.datetime(2026, 3, 2, 15, 1)
    t_1502 = datetime.datetime(2026, 3, 2, 15, 2)

    fixed_rows = [(t_1458, 100.0), (t_1459, 102.0), (t_1502, 105.0)]
    dyn_rows = [
        (t_1458, 50.0),
        (t_1459, 51.0),
        (t_1500, 99.0),  # Unique breakout signal > 80 only at 15:00!
        (t_1501, 60.0),
        (t_1502, 62.0),
    ]

    class StaticBenchStrategy(bt.Strategy):
        def __init__(self) -> None:
            self.fixed_sma = bt.ind.SMA(self.data0.close, period=2)
            self.dyn_sma = bt.ind.SMA(self.data1.close, period=2)
            self.nextstart_calls = 0
            self.step_log: List[Tuple[datetime.datetime, float, float]] = []
            self.fills: List[Tuple[datetime.datetime, float]] = []

        def nextstart(self) -> None:
            self.nextstart_calls += 1
            super().nextstart()

        def next(self) -> None:
            dt_now = self.datetime.datetime(0)
            self.step_log.append((dt_now, float(self.fixed_sma[0]), float(self.dyn_sma[0])))
            if float(self.data1.close[0]) > 80.0 and not self.getposition(self.data1).size:
                self.buy(data=self.data1, size=1)

        def notify_order(self, order: bt.Order) -> None:
            if order.status == order.Completed:
                self.fills.append((bt.num2date(order.executed.dt), float(order.executed.price)))

    c_static = bt.Cerebro(preload=False, runonce=False, oldsync=False, stdstats=False)
    c_static.adddata(_make_pandas_feed(fixed_rows, timeframe=bt.TimeFrame.Minutes), name="fixed")
    c_static.adddata(_make_pandas_feed(dyn_rows, timeframe=bt.TimeFrame.Minutes), name="dyn")
    c_static.addstrategy(StaticBenchStrategy)
    static_strat = c_static.run()[0]

    assert static_strat.nextstart_calls >= 1
    assert len(static_strat.fills) == 1
    assert static_strat.fills[0] == (t_1501, 60.0)

    dyn_csv = tmp_path / "dyn_intraday.csv"
    _write_csv_bars(dyn_csv, dyn_rows, fmt="%Y-%m-%d %H:%M:%S")
    catalog = InstrumentCatalog(
        [
            InstrumentMetadata(
                instrument_id="OPT_1500",
                symbol="OPT_1500",
                venue="CFFEX",
                asset_class=AssetClass.STOCK,
                known_at=t_1458,
                effective_at=t_1458,
                activation_at=t_1458,
                source=_single_source(dyn_csv),
            )
        ]
    )
    factory = StreamingCSVFeedFactory(timeframe=bt.TimeFrame.Minutes, compression=1)

    class DynamicBenchStrategy(bt.Strategy):
        def __init__(self) -> None:
            self.fixed_sma = bt.ind.SMA(self.data0.close, period=2)
            self.nextstart_calls = 0
            self.step_log: List[Tuple[datetime.datetime, float, float, bool, bool]] = []
            self.fills: List[Tuple[datetime.datetime, float]] = []

        def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
            return {"sma": bt.ind.SMA(data.close, period=2)}

        def nextstart(self) -> None:
            self.nextstart_calls += 1
            super().nextstart()

        def next(self) -> None:
            dt_now = self.datetime.datetime(0)
            dyn_d = self.get_active_data("OPT_1500")
            assert dyn_d is not None
            dyn_sma = self.get_dynamic_indicators("OPT_1500")["sma"]
            self.step_log.append(
                (
                    dt_now,
                    float(self.fixed_sma[0]),
                    float(dyn_sma[0]),
                    bool(self.data0.has_fresh_bar_at_step),
                    bool(dyn_d.has_fresh_bar_at_step),
                )
            )
            if float(dyn_d.close[0]) > 80.0 and not self.getposition(dyn_d).size:
                self.buy_instrument("OPT_1500", size=1)

        def notify_order(self, order: bt.Order) -> None:
            if order.status == order.Completed:
                self.fills.append((bt.num2date(order.executed.dt), float(order.executed.price)))

    c_dyn = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c_dyn.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "hist.sqlite")))
    c_dyn.adddata(_make_pandas_feed(fixed_rows, timeframe=bt.TimeFrame.Minutes), name="fixed")
    c_dyn.add_dynamic_universe(
        catalog=catalog,
        feed_factory=factory,
        retirement_policy=RetirementPolicy(),
        fixed_window_budget=16,
    )
    c_dyn.addstrategy(DynamicBenchStrategy)
    dyn_strat = c_dyn.run()[0]

    assert dyn_strat.nextstart_calls == 1
    assert dyn_strat.fills == static_strat.fills == [(t_1501, 60.0)]
    assert [(dt_v, f_sma, d_sma) for dt_v, f_sma, d_sma, _, _ in dyn_strat.step_log] == (
        static_strat.step_log
    )
    by_dt = {row[0]: row for row in dyn_strat.step_log}
    assert by_dt[t_1500][3:] == (False, True)
    assert by_dt[t_1501][3:] == (False, True)
    assert by_dt[t_1502][3:] == (True, True)


def test_r2_pure_event_step_tail_idle_and_master_clock_coverage(tmp_path: Path) -> None:
    """AC52-07 & AC52-08: Pure event step (no bars), tail idle sessions, and coverage error."""
    t_0959 = datetime.datetime(2026, 3, 2, 9, 59)
    t_1000 = datetime.datetime(2026, 3, 2, 10, 0)  # Pure event step: cutoff + settlement
    t_1001 = datetime.datetime(2026, 3, 2, 10, 1)
    t_1002 = datetime.datetime(2026, 3, 2, 10, 2)  # Tail idle session after ARCHIVED

    fixed_rows = [(t_0959, 100.0), (t_1001, 101.0), (t_1002, 102.0)]
    dyn_rows = [(t_0959, 5.0)]
    dyn_csv = tmp_path / "opt_pure_event.csv"
    _write_csv_bars(dyn_csv, dyn_rows, fmt="%Y-%m-%d %H:%M:%S")

    catalog = InstrumentCatalog(
        [
            InstrumentMetadata(
                instrument_id="OPT_EVENT",
                symbol="OPT_EVENT",
                venue="SSE",
                asset_class=AssetClass.OPTION,
                underlying_id="ETF50",
                option_type=OptionType.CALL,
                strike=95.0,
                multiplier=10.0,
                expiry_ym="202603",
                known_at=t_0959,
                effective_at=t_0959,
                activation_at=t_0959,
                order_cutoff_at=t_1000,
                last_trade_at=t_1000,
                expiry_at=t_1000,
                source=_single_source(dyn_csv),
            )
        ]
    )
    factory = StreamingCSVFeedFactory(timeframe=bt.TimeFrame.Minutes, compression=1)

    class PureEventStrategy(bt.Strategy):
        def __init__(self) -> None:
            self.next_dts: List[datetime.datetime] = []
            self.lifecycle_events: List[Tuple[str, str, datetime.datetime]] = []
            self.expired_order_dts: List[datetime.datetime] = []
            self.archived_feed_ref: Any = None

        def next(self) -> None:
            dt_now = self.datetime.datetime(0)
            self.next_dts.append(dt_now)
            if dt_now == t_0959:
                dyn_d = self.require_active_data("OPT_EVENT")
                self.archived_feed_ref = dyn_d
                self.buy_instrument("OPT_EVENT", size=1, price=1.0, exectype=bt.Order.Limit)

        def notify_order(self, order: bt.Order) -> None:
            if order.status == order.Expired:
                self.expired_order_dts.append(bt.num2date(order.executed.dt))

        def notify_data_state(self, event: Any) -> None:
            self.lifecycle_events.append(
                (event.from_state.value, event.to_state.value, bt.num2date(event.at))
            )

    c = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "pure_event.sqlite")))
    c.adddata(_make_pandas_feed(fixed_rows, timeframe=bt.TimeFrame.Minutes), name="fixed")
    c.addanalyzer(bt.analyzers.TimeReturn, _name="tret", timeframe=bt.TimeFrame.Minutes)
    c.add_dynamic_universe(
        catalog=catalog,
        feed_factory=factory,
        retirement_policy=RetirementPolicy(cutoff_open_order_terminal_status="Expired"),
        settlement_events=(
            SettlementEvent(
                instrument_id="OPT_EVENT",
                at=t_1000,
                underlying_settlement_price=100.0,
            ),
        ),
    )
    c.addstrategy(PureEventStrategy)
    strat = c.run()[0]

    assert strat.next_dts == [t_0959, t_1001, t_1002]
    assert len(strat.analyzers.tret.get_analysis()) == 3
    assert strat.expired_order_dts == [t_1000]
    assert ("ACTIVE", "DRAINING", t_1000) in strat.lifecycle_events
    assert ("DRAINING", "ARCHIVED", t_1000) in strat.lifecycle_events
    assert strat.archived_feed_ref.is_archived()
    with pytest.raises(ArchivedDataAccessError):
        _ = strat.archived_feed_ref.close[0]
    assert c.broker.last_step_valuation_items == 0

    late_csv = tmp_path / "late_dyn.csv"
    _write_csv_bars(
        late_csv,
        [(t_0959, 10.0), (datetime.datetime(2026, 3, 2, 10, 5), 11.0)],
        fmt="%Y-%m-%d %H:%M:%S",
    )
    late_cat = InstrumentCatalog(
        [
            InstrumentMetadata(
                instrument_id="LATE_STK",
                symbol="LATE_STK",
                venue="SSE",
                asset_class=AssetClass.STOCK,
                known_at=t_0959,
                effective_at=t_0959,
                activation_at=t_0959,
                source=_single_source(late_csv),
            )
        ]
    )
    c_fail = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c_fail.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "fail.sqlite")))
    c_fail.adddata(_make_pandas_feed(fixed_rows, timeframe=bt.TimeFrame.Minutes), name="fixed")
    c_fail.add_dynamic_universe(
        catalog=late_cat,
        feed_factory=StreamingCSVFeedFactory(timeframe=bt.TimeFrame.Minutes, compression=1),
    )
    with pytest.raises(MasterClockCoverageError):
        c_fail.run()


class _WarmupWindowProbeIndicator(bt.Indicator):
    """Custom indicator probing [ago], get(size=2), and prenext/nextstart/next phases."""

    _mindatas = 2
    lines = ("probe",)
    params = (("period", 3),)

    def __init__(self) -> None:
        super().__init__()
        self.addminperiod(self.p.period)
        self.phases: List[Tuple[str, float, Tuple[float, ...], float]] = []

    def _record(self, phase: str) -> None:
        fixed_view = self.datas[1].lines[0]
        assert isinstance(fixed_view, _ScopedFixedLineView)
        win = tuple(float(x) for x in fixed_view.get(ago=0, size=min(2, len(fixed_view))))
        prev_val = float(fixed_view[-1]) if len(fixed_view) >= 2 else float("nan")
        cur_val = float(fixed_view[0])
        self.phases.append((phase, cur_val, win, prev_val))
        self.lines.probe[0] = float(self.datas[0].close[0]) + cur_val

    def prenext(self) -> None:
        self._record("prenext")

    def nextstart(self) -> None:
        self._record("nextstart")

    def next(self) -> None:
        self._record("next")


def test_r2_cross_source_lhs_rhs_path_a_warmup_and_scope_isolation(tmp_path: Path) -> None:
    """AC52-09 & AC52-10 & R2 Gate 2: LHS/RHS cross-source ops, Path-A historical window, isolation."""
    days = [datetime.datetime(2026, 4, d) for d in range(1, 8)]
    fixed_prices = [100.0, 110.0, 125.0, 145.0, 170.0, 200.0, 235.0]
    fixed_rows = list(zip(days, fixed_prices, strict=True))

    csv_a = tmp_path / "inst_a.csv"
    csv_b = tmp_path / "inst_b.csv"
    csv_short = tmp_path / "inst_short.csv"
    _write_csv_bars(
        csv_a,
        [(d, 10.0 + idx * 2.0) for idx, d in enumerate(days)],
        fmt="%Y-%m-%d",
    )
    _write_csv_bars(
        csv_b,
        [
            (days[1], 20.0),  # Warmup bar 1 at day 2 (fixed=110.0)
            (days[2], 25.0),  # Warmup bar 2 at day 3 (fixed=125.0)
            (days[3], 30.0),  # Live activation bar at day 4 (fixed=145.0)
            (days[4], 35.0),  # Day 5 (fixed=170.0)
        ],
        fmt="%Y-%m-%d",
    )
    _write_csv_bars(csv_short, [(days[1], 5.0)], fmt="%Y-%m-%d")

    catalog = InstrumentCatalog(
        [
            InstrumentMetadata(
                instrument_id="INST_A",
                symbol="INST_A",
                venue="SSE",
                asset_class=AssetClass.STOCK,
                known_at=days[0],
                effective_at=days[0],
                activation_at=days[0],
                source=_single_source(csv_a),
            ),
            InstrumentMetadata(
                instrument_id="INST_B",
                symbol="INST_B",
                venue="SSE",
                asset_class=AssetClass.STOCK,
                known_at=days[3],
                effective_at=days[3],
                activation_at=days[3],
                warmup_start_at=days[1],
                order_cutoff_at=days[5],
                last_trade_at=days[5],
                source=_single_source(csv_b),
            ),
            InstrumentMetadata(
                instrument_id="INST_SHORT",
                symbol="INST_SHORT",
                venue="SSE",
                asset_class=AssetClass.STOCK,
                known_at=days[1],
                effective_at=days[1],
                activation_at=days[1],
                order_cutoff_at=days[2],
                last_trade_at=days[2],
                source=_single_source(csv_short),
            ),
        ]
    )

    class CrossSourceStrategy(bt.Strategy):
        def __init__(self) -> None:
            self.fixed_ema = bt.ind.EMA(self.data0.close, period=2)
            self.scope_checks: Dict[str, Any] = {}
            self.a_series: List[Tuple[datetime.datetime, float, float, float]] = []
            self.b_series: List[Tuple[datetime.datetime, float, float, float]] = []
            self.short_ever_active = False
            self.events: List[Any] = []
            self.dummy_binding_targets: List[LineBuffer] = []

        def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
            owner = OwnerContext.get_current_owner(LineIterator)
            assert isinstance(owner, DynamicIndicatorScope)
            lhs_op = self.data0.close - data.close
            rhs_op = data.close - self.data0.close
            assert isinstance(lhs_op, LinesOperation)
            assert isinstance(rhs_op, LinesOperation)
            spread_sma = bt.ind.SMA(lhs_op, period=3)
            dyn_ema = bt.ind.EMA(data.close, period=3)
            probe = _WarmupWindowProbeIndicator(data, self.data0.close, period=3)
            coupler = LinesCoupler(self.data0, clock=data)

            view = owner.wrap_operand(self.data0.close)
            assert isinstance(view, _ScopedFixedLineView)
            sink = LineBuffer()
            view.addbinding(sink)
            self.dummy_binding_targets.append(sink)

            self.scope_checks[data.instrument_id] = {
                "is_lineiterator": isinstance(owner, LineIterator),
                "lhs_is_op": isinstance(lhs_op, LinesOperation),
                "rhs_is_op": isinstance(rhs_op, LinesOperation),
            }
            return {
                "lhs": lhs_op,
                "rhs": rhs_op,
                "spread_sma": spread_sma,
                "ema": dyn_ema,
                "probe": probe,
                "coupler": coupler,
            }

        def next(self) -> None:
            dt_now = self.datetime.datetime(0)
            active_ids = [d.instrument_id for d in self.active_datas]
            assert active_ids == sorted(active_ids)
            if "INST_SHORT" in active_ids:
                self.short_ever_active = True

            if "INST_A" in active_ids:
                inds_a = self.get_dynamic_indicators("INST_A")
                d_a = self.require_active_data("INST_A")
                for ln in d_a.lines:
                    assert ln.mode == LineBuffer.QBuffer
                    assert ln.extrasize == 0
                self.a_series.append(
                    (
                        dt_now,
                        float(inds_a["lhs"][0]),
                        float(inds_a["rhs"][0]),
                        float(inds_a["spread_sma"][0]),
                    )
                )

            if "INST_B" in active_ids:
                inds_b = self.get_dynamic_indicators("INST_B")
                self.b_series.append(
                    (
                        dt_now,
                        float(inds_b["lhs"][0]),
                        float(inds_b["rhs"][0]),
                        float(inds_b["spread_sma"][0]),
                    )
                )
                self.scope_checks["INST_B_phases"] = list(inds_b["probe"].phases)

        def notify_data_state(self, event: Any) -> None:
            self.events.append(event)

    c = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "cross.sqlite")))
    c.adddata(_make_pandas_feed(fixed_rows), name="fixed0")
    c.adddata(_make_pandas_feed(fixed_rows), name="fixed1")
    coupler_classes_before = len(_MULTICOUPLER_CLASS_CACHE)
    c.add_dynamic_universe(
        catalog=catalog,
        feed_factory=StreamingCSVFeedFactory(timeframe=bt.TimeFrame.Days, compression=1),
        fixed_window_budget=16,
    )
    c.addstrategy(CrossSourceStrategy)
    strat = c.run()[0]

    assert len(_MULTICOUPLER_CLASS_CACHE) - coupler_classes_before <= 1
    assert not strat.short_ever_active
    short_drain_evs = [
        ev
        for ev in strat.events
        if ev.instrument_id == "INST_SHORT" and ev.to_state == InstrumentStatus.DRAINING
    ]
    assert len(short_drain_evs) == 1 and short_drain_evs[0].never_activated is True

    b_phases = strat.scope_checks["INST_B_phases"]
    assert b_phases[0] == ("prenext", 110.0, (100.0, 110.0), 100.0)
    assert b_phases[1] == ("prenext", 125.0, (110.0, 125.0), 110.0)
    assert b_phases[2] == ("nextstart", 145.0, (125.0, 145.0), 125.0)
    assert b_phases[3] == ("next", 170.0, (145.0, 170.0), 145.0)

    assert len(strat.b_series) == 2
    assert strat.b_series[0][0] == days[3]
    assert strat.b_series[0][1] == pytest.approx(115.0)
    assert strat.b_series[0][2] == pytest.approx(-115.0)
    assert strat.b_series[0][3] == pytest.approx((90.0 + 100.0 + 115.0) / 3.0)
    assert strat.b_series[1][0] == days[4]
    assert strat.b_series[1][1] == pytest.approx(135.0)
    assert strat.b_series[1][2] == pytest.approx(-135.0)
    assert strat.b_series[1][3] == pytest.approx((100.0 + 115.0 + 135.0) / 3.0)

    expected_a_spreads = [fp - (10.0 + i * 2.0) for i, fp in enumerate(fixed_prices)]
    assert len(strat.a_series) == 5
    for idx_out, (dt_val, lhs_v, rhs_v, sma_v) in enumerate(strat.a_series):
        bar_i = idx_out + 2
        assert dt_val == days[bar_i]
        assert lhs_v == pytest.approx(expected_a_spreads[bar_i])
        assert rhs_v == pytest.approx(-expected_a_spreads[bar_i])
        exp_sma = sum(expected_a_spreads[bar_i - 2 : bar_i + 1]) / 3.0
        assert sma_v == pytest.approx(exp_sma)

    assert len(c.datas[0].lines.close.bindings) == 0


def test_r2_fixed_window_budget_guard_and_cross_dynamic_rejection(tmp_path: Path) -> None:
    """AC52-02 & AC52-10: Exceeding fixed_window_budget fails pre-run without resetting fixed line."""
    days = [datetime.datetime(2026, 5, d) for d in range(1, 7)]
    fixed_rows = [(d, 100.0 + i) for i, d in enumerate(days)]
    csv_x = tmp_path / "x.csv"
    csv_y = tmp_path / "y.csv"
    _write_csv_bars(csv_x, fixed_rows, fmt="%Y-%m-%d")
    _write_csv_bars(csv_y, fixed_rows, fmt="%Y-%m-%d")

    cat_budget = InstrumentCatalog(
        [
            InstrumentMetadata(
                instrument_id="OVER_BUDGET",
                symbol="OVER_BUDGET",
                venue="SSE",
                asset_class=AssetClass.STOCK,
                known_at=days[2],
                effective_at=days[2],
                activation_at=days[2],
                source=_single_source(csv_x),
            )
        ]
    )

    fixed_snapshot_before_err: List[float] = []

    class BudgetExceedStrategy(bt.Strategy):
        def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
            fixed_snapshot_before_err.extend(
                float(x) for x in self.data0.close.get(ago=0, size=len(self.data0))
            )
            return {"big_sma": bt.ind.SMA(self.data0.close - data.close, period=6)}

    c_b = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c_b.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "budget.sqlite")))
    fixed_feed = _make_pandas_feed(fixed_rows)
    c_b.adddata(fixed_feed, name="fixed")
    c_b.add_dynamic_universe(
        catalog=cat_budget,
        feed_factory=StreamingCSVFeedFactory(timeframe=bt.TimeFrame.Days, compression=1),
        fixed_window_budget=4,
    )
    c_b.addstrategy(BudgetExceedStrategy)
    with pytest.raises(FixedWindowBudgetExceededError):
        c_b.run()
    assert fixed_snapshot_before_err == [100.0, 101.0]
    assert len(fixed_feed.lines.close.array) == 2

    cat_cross = InstrumentCatalog(
        [
            InstrumentMetadata(
                instrument_id="DYN_1",
                symbol="DYN_1",
                venue="SSE",
                asset_class=AssetClass.STOCK,
                known_at=days[0],
                effective_at=days[0],
                activation_at=days[0],
                source=_single_source(csv_x),
            ),
            InstrumentMetadata(
                instrument_id="DYN_2",
                symbol="DYN_2",
                venue="SSE",
                asset_class=AssetClass.STOCK,
                known_at=days[1],
                effective_at=days[1],
                activation_at=days[1],
                source=_single_source(csv_y),
            ),
        ]
    )

    class CrossDynamicStrategy(bt.Strategy):
        def __init__(self) -> None:
            self.first_dyn: Any = None

        def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
            if self.first_dyn is None:
                self.first_dyn = data
                return {"sma": bt.ind.SMA(data.close, period=2)}
            return {"illegal": data.close - self.first_dyn.close}

    c_cd = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c_cd.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "cd.sqlite")))
    c_cd.adddata(_make_pandas_feed(fixed_rows), name="fixed")
    c_cd.add_dynamic_universe(
        catalog=cat_cross,
        feed_factory=StreamingCSVFeedFactory(timeframe=bt.TimeFrame.Days, compression=1),
        fixed_window_budget=8,
    )
    c_cd.addstrategy(CrossDynamicStrategy)
    with pytest.raises(CrossDynamicDependencyError):
        c_cd.run()


def test_r2_indicator_dependent_filler_and_reverse_lexicographical_fifo(
    tmp_path: Path,
) -> None:
    """AC52-11 & R2 Gate 3: Custom filler reading SMA(2)>105 on [100,100,120,130,140] + cash FIFO."""
    days = [datetime.datetime(2026, 6, d) for d in range(1, 6)]
    prices = [100.0, 100.0, 120.0, 130.0, 140.0]
    rows = list(zip(days, prices, strict=True))

    static_holder: Dict[str, Any] = {}

    def _make_sma_gated_filler(holder: Dict[str, Any]):
        def _filler(order: Any, price: float, ago: int) -> float:
            _ = (price, ago)
            sma_ind = holder["sma"]
            if len(sma_ind) < 2 or float(sma_ind[0]) <= 105.0:
                return 0.0
            return abs(float(order.executed.remsize))

        return _filler

    class StaticFillerStrategy(bt.Strategy):
        def __init__(self) -> None:
            self.sma = bt.ind.SMA(self.data0.close, period=2)
            static_holder["sma"] = self.sma
            self.submitted = False
            self.fills: List[Tuple[datetime.datetime, float]] = []

        def next(self) -> None:
            if not self.submitted and len(self) == 2:
                self.submitted = True
                self.buy(data=self.data0, size=1)

        def notify_order(self, order: bt.Order) -> None:
            if order.status == order.Completed:
                self.fills.append((bt.num2date(order.executed.dt), float(order.executed.price)))

    c_st = bt.Cerebro(preload=False, runonce=False, stdstats=False)
    c_st.broker.set_filler(_make_sma_gated_filler(static_holder))
    c_st.adddata(_make_pandas_feed(rows), name="bench")
    c_st.addstrategy(StaticFillerStrategy)
    st_strat = c_st.run()[0]
    assert st_strat.fills == [(days[3], 130.0)]

    dyn_csv = tmp_path / "filler_dyn.csv"
    _write_csv_bars(dyn_csv, rows, fmt="%Y-%m-%d")
    dyn_holder: Dict[str, Any] = {}

    class DynamicFillerStrategy(bt.Strategy):
        def __init__(self) -> None:
            self.sma = bt.ind.SMA(self.data0.close, period=2)
            dyn_holder["sma"] = self.sma
            self.submitted = False
            self.fills: List[Tuple[datetime.datetime, float]] = []

        def next(self) -> None:
            if not self.submitted and len(self) == 2:
                self.submitted = True
                self.buy_instrument("DYN_FILL", size=1)

        def notify_order(self, order: bt.Order) -> None:
            if order.status == order.Completed:
                self.fills.append((bt.num2date(order.executed.dt), float(order.executed.price)))

    c_dy = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c_dy.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "filler.sqlite")))
    c_dy.broker.set_filler(_make_sma_gated_filler(dyn_holder))
    c_dy.adddata(_make_pandas_feed(rows), name="fixed")
    c_dy.add_dynamic_universe(
        catalog=InstrumentCatalog(
            [
                InstrumentMetadata(
                    instrument_id="DYN_FILL",
                    symbol="DYN_FILL",
                    venue="SSE",
                    asset_class=AssetClass.STOCK,
                    known_at=days[0],
                    effective_at=days[0],
                    activation_at=days[0],
                    source=_single_source(dyn_csv),
                )
            ]
        ),
        feed_factory=StreamingCSVFeedFactory(timeframe=bt.TimeFrame.Days, compression=1),
        fixed_window_budget=8,
    )
    c_dy.addstrategy(DynamicFillerStrategy)
    dy_strat = c_dy.run()[0]
    assert dy_strat.fills == st_strat.fills == [(days[3], 130.0)]

    csv_a = tmp_path / "a_fifo.csv"
    csv_z = tmp_path / "z_fifo.csv"
    _write_csv_bars(csv_a, [(days[0], 100.0), (days[1], 100.0)], fmt="%Y-%m-%d")
    _write_csv_bars(csv_z, [(days[0], 100.0), (days[1], 100.0)], fmt="%Y-%m-%d")

    class FifoCashStrategy(bt.Strategy):
        def __init__(self) -> None:
            self.outcomes: List[Tuple[str, str]] = []

        def next(self) -> None:
            if len(self) == 1:
                self.buy_instrument("Z_INST", size=1)
                self.buy_instrument("A_INST", size=1)

        def notify_order(self, order: bt.Order) -> None:
            if order.status in (order.Completed, order.Margin):
                self.outcomes.append((order.data.instrument_id, order.getstatusname()))

    c_fifo = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c_fifo.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "fifo.sqlite")))
    c_fifo.broker.setcash(150.0)
    c_fifo.adddata(_make_pandas_feed([(days[0], 100.0), (days[1], 100.0)]), name="fixed")
    c_fifo.add_dynamic_universe(
        catalog=InstrumentCatalog(
            [
                InstrumentMetadata(
                    instrument_id="A_INST",
                    symbol="A_INST",
                    venue="SSE",
                    asset_class=AssetClass.STOCK,
                    known_at=days[0],
                    effective_at=days[0],
                    activation_at=days[0],
                    source=_single_source(csv_a),
                ),
                InstrumentMetadata(
                    instrument_id="Z_INST",
                    symbol="Z_INST",
                    venue="SSE",
                    asset_class=AssetClass.STOCK,
                    known_at=days[0],
                    effective_at=days[0],
                    activation_at=days[0],
                    source=_single_source(csv_z),
                ),
            ]
        ),
        feed_factory=StreamingCSVFeedFactory(timeframe=bt.TimeFrame.Days, compression=1),
        fixed_window_budget=8,
    )
    c_fifo.addstrategy(FifoCashStrategy)
    fifo_strat = c_fifo.run()[0]
    # Z_INST (submitted 1st) wins scarce cash and fills; A_INST is rejected in check_submitted first
    assert fifo_strat.outcomes == [("A_INST", "Margin"), ("Z_INST", "Completed")]
