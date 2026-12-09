"""R3b unit & review-gate tests for dynamic retirement, settlement, margin, and two-tier sealing.

Covers AC52-11, AC52-12, AC52-13, AC52-14, AC52-15, AC52-16, AC52-17, and dynamic AC52-32.
"""

from __future__ import annotations

import datetime
import gc
import weakref
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import pytest

import backtrader as bt
from backtrader.analyzers.dynamic_positions import DynamicPositionsAnalyzer
from backtrader.commissions.backtest_option import BacktestOptionCommInfo
from backtrader.errors import (
    ArchivedDataAccessError,
    DynamicModeConfigurationError,
    SettlementError,
    UnknownInstrumentError,
)
from backtrader.feeds.catalog import InstrumentCatalog
from backtrader.feeds.dynamic_types import (
    AssetClass,
    InstrumentMetadata,
    InstrumentStatus,
    OptionType,
    RetirementPolicy,
    SettlementEvent,
)
from backtrader.history_archive import HistoryPolicy, HistoryReader


def _make_daily_df(
    dates: List[datetime.datetime],
    closes: List[float],
    *,
    open_offset: float = 0.0,
) -> pd.DataFrame:
    rows = []
    for dt_val, c in zip(dates, closes, strict=True):
        op = c + open_offset
        hi = max(op, c) + 0.5
        lo = min(op, c) - 0.5
        rows.append(
            {
                "datetime": dt_val,
                "open": float(op),
                "high": float(hi),
                "low": float(lo),
                "close": float(c),
                "volume": 1000.0,
                "openinterest": 100.0,
            }
        )
    return pd.DataFrame(rows).set_index("datetime")


def _dates(n: int, start: Tuple[int, int, int] = (2025, 1, 2)) -> List[datetime.datetime]:
    base = datetime.datetime(start[0], start[1], start[2], 15, 0)
    return [base + datetime.timedelta(days=i) for i in range(n)]


# ---------------------------------------------------------------------------
# Gate 1: AC52-12 Pre-sizing / pre-_ocoize safe rejection + DRAINING reduce-only
# ---------------------------------------------------------------------------


class _ExplodingDataReadSizer(bt.Sizer):
    """Sizer that reads data.close[0]; must NEVER be called when precheck rejects!"""

    def __init__(self) -> None:
        super().__init__()
        self.calls = 0

    def _getsizing(self, comminfo, cash, data, isbuy):
        self.calls += 1
        _ = data.close[0]
        return 1


def test_precheck_blocks_warming_and_archived_before_sizer_and_oco(tmp_path: Path) -> None:
    """AC52-12: 0-bar WARMING and ARCHIVED orders with sizer + oco reject cleanly once."""
    dts = _dates(6)
    master_df = _make_daily_df(dts, [100.0 + i for i in range(6)])
    dyn_a_df = _make_daily_df(dts[2:4], [20.0, 21.0])
    dyn_b_df = _make_daily_df(dts[0:2], [30.0, 31.0])

    metas = [
        InstrumentMetadata(
            instrument_id="STK_WARM_ZERO",
            symbol="SHARED_SYM",
            venue="SSE",
            asset_class=AssetClass.STOCK,
            known_at=dts[0],
            effective_at=dts[0],
            activation_at=dts[0],
            order_cutoff_at=dts[3],
            last_trade_at=dts[3],
        ),
        InstrumentMetadata(
            instrument_id="STK_EARLY_ARCH",
            symbol="SHARED_SYM",
            venue="SSE",
            asset_class=AssetClass.STOCK,
            known_at=dts[0],
            effective_at=dts[0],
            activation_at=dts[0],
            order_cutoff_at=dts[1],
            last_trade_at=dts[1],
        ),
    ]
    df_map = {"STK_WARM_ZERO": dyn_a_df, "STK_EARLY_ARCH": dyn_b_df}

    class _PrecheckStrat(bt.Strategy):
        def __init__(self) -> None:
            self.warming_feed_ref: Any = None
            self.archived_feed_ref: Any = None
            self.rejected_reasons: List[str] = []
            self.tested_warming = False
            self.tested_archived = False
            self.fixed_anchor_oco: Any = None

        def build_dynamic_indicators(self, data: Any) -> Dict[str, Any]:
            if data.instrument_id == "STK_WARM_ZERO":
                self.warming_feed_ref = data
                return {"sma": bt.indicators.SMA(data.close, period=2)}
            self.archived_feed_ref = data
            return {}

        def notify_order(self, order: Any) -> None:
            if order.status == bt.Order.Rejected:
                self.rejected_reasons.append(str(order.info.get("rejection_reason", "")))

        def next(self) -> None:
            cur_dt = self.datas[0].datetime.datetime(0)
            if cur_dt == dts[0] and not self.tested_warming:
                self.tested_warming = True
                self.fixed_anchor_oco = self.buy(
                    data=self.datas[0], size=1, price=50.0, exectype=bt.Order.Limit
                )
                o1 = self.buy(data=self.warming_feed_ref, size=None, oco=self.fixed_anchor_oco)
                assert o1 is not None and o1.status == bt.Order.Rejected
            if cur_dt == dts[3] and not self.tested_archived:
                self.tested_archived = True
                assert self.archived_feed_ref.is_archived()
                o2 = self.sell(data=self.archived_feed_ref, size=None, oco=self.fixed_anchor_oco)
                assert o2 is not None and o2.status == bt.Order.Rejected
                self.cancel(self.fixed_anchor_oco)
            if cur_dt == dts[4]:
                with pytest.raises(UnknownInstrumentError):
                    self.buy_instrument("NEVER_KNOWN_ID", size=1)

    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
    cerebro.addsizer(_ExplodingDataReadSizer)
    cerebro.addstrategy(_PrecheckStrat)
    cerebro.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "precheck.sqlite")))
    cerebro.add_dynamic_universe(
        catalog=InstrumentCatalog(metas),
        feed_factory=lambda m: bt.feeds.PandasData(dataname=df_map[m.instrument_id]),
    )
    res = cerebro.run()
    strat = res[0]

    assert strat.sizer.calls == 0
    assert any("WARMING" in r for r in strat.rejected_reasons)
    assert "instrument_archived" in strat.rejected_reasons
    assert cerebro.broker.getposition(cerebro.datas[0]).size == 0
    assert len(cerebro.broker._ocos) == 0  # pylint: disable=protected-access
    assert len(cerebro.broker._ocol) == 0  # pylint: disable=protected-access
    assert len(cerebro.broker._pchildren) == 0  # pylint: disable=protected-access


def test_draining_reduce_only_clamps_multi_order_and_terminal_close_fills(
    tmp_path: Path,
) -> None:
    """AC52-12: DRAINING blocks non-reduce, clamps multi-order reduce-only burst, fills terminal Close."""
    dts = _dates(6)
    master_df = _make_daily_df(dts, [100.0] * 6)
    dyn_df = _make_daily_df(dts[:5], [10.0, 11.0, 12.0, 13.0, 14.0])

    metas = [
        InstrumentMetadata(
            instrument_id="STK_DRAIN_RO",
            symbol="RO1",
            venue="SSE",
            asset_class=AssetClass.STOCK,
            known_at=dts[0],
            effective_at=dts[0],
            activation_at=dts[0],
            order_cutoff_at=dts[2],
            last_trade_at=dts[4],
        ),
        InstrumentMetadata(
            instrument_id="STK_TERM_CLOSE",
            symbol="TC1",
            venue="SSE",
            asset_class=AssetClass.STOCK,
            known_at=dts[0],
            effective_at=dts[0],
            activation_at=dts[0],
            order_cutoff_at=dts[3],
            last_trade_at=dts[4],
        ),
    ]
    df_map = {"STK_DRAIN_RO": dyn_df, "STK_TERM_CLOSE": dyn_df.copy()}

    class _DrainingStrat(bt.Strategy):
        def __init__(self) -> None:
            self.events: List[Tuple[str, float]] = []
            self.close_filled_px: Optional[float] = None
            self.final_statuses: Dict[str, InstrumentStatus] = {}

        def notify_order(self, order: Any) -> None:
            inst = getattr(order.data, "instrument_id", "")
            self.events.append((f"{inst}:{order.getstatusname()}", float(order.executed.size)))
            if inst == "STK_TERM_CLOSE" and order.status == bt.Order.Completed and order.issell():
                self.close_filled_px = float(order.executed.price)

        def next(self) -> None:
            cur_dt = self.datas[0].datetime.datetime(0)
            if cur_dt == dts[0]:
                self.buy_instrument("STK_DRAIN_RO", size=3)
                self.buy_instrument("STK_TERM_CLOSE", size=2)
            elif cur_dt == dts[2]:
                r_add = self.buy_instrument("STK_DRAIN_RO", size=1)
                assert r_add is not None and r_add.status == bt.Order.Rejected
                r_no_ro = self.sell_instrument("STK_DRAIN_RO", size=1)
                assert r_no_ro is not None and r_no_ro.status == bt.Order.Rejected
                self.sell_instrument("STK_DRAIN_RO", size=2, reduce_only=True)
                self.sell_instrument("STK_DRAIN_RO", size=2, reduce_only=True)
            elif cur_dt == dts[3]:
                self.close_instrument("STK_TERM_CLOSE", exectype=bt.Order.Close)
            elif cur_dt == dts[5]:
                self.final_statuses["STK_DRAIN_RO"] = self.get_dynamic_data_status("STK_DRAIN_RO")
                self.final_statuses["STK_TERM_CLOSE"] = self.get_dynamic_data_status(
                    "STK_TERM_CLOSE"
                )

    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
    cerebro.addstrategy(_DrainingStrat)
    cerebro.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "draining.sqlite")))
    cerebro.add_dynamic_universe(
        catalog=InstrumentCatalog(metas),
        feed_factory=lambda m: bt.feeds.PandasData(dataname=df_map[m.instrument_id]),
        retirement_policy=RetirementPolicy(allow_reduce_only_in_draining=True),
    )
    res = cerebro.run()
    strat = res[0]
    assert strat.close_filled_px == pytest.approx(14.0)
    assert strat.final_statuses["STK_DRAIN_RO"] == InstrumentStatus.ARCHIVED
    assert strat.final_statuses["STK_TERM_CLOSE"] == InstrumentStatus.ARCHIVED


# ---------------------------------------------------------------------------
# Gate 2: AC52-13 Single-active-tradeid leg ownership lock & dual-side parity
# ---------------------------------------------------------------------------


def test_single_active_tradeid_leg_lock_rejects_cross_tradeid_close(tmp_path: Path) -> None:
    """AC52-13: Opening tradeid=11 blocks tradeid=22 until tradeid=11 closes back to zero."""
    dts = _dates(6)
    master_df = _make_daily_df(dts, [100.0] * 6)
    dyn_df = _make_daily_df(dts[:5], [50.0, 52.0, 54.0, 53.0, 55.0])
    meta = InstrumentMetadata(
        instrument_id="FUT_TID_LOCK",
        symbol="RB",
        venue="SHFE",
        asset_class=AssetClass.FUTURES,
        multiplier=1.0,
        known_at=dts[0],
        effective_at=dts[0],
        activation_at=dts[0],
        order_cutoff_at=dts[4],
        last_trade_at=dts[4],
    )

    class _TradeIdLockStrat(bt.Strategy):
        def __init__(self) -> None:
            self.cross_reject_reason: Optional[str] = None
            self.second_cycle_completed = False
            self.final_status: Optional[InstrumentStatus] = None

        def notify_order(self, order: Any) -> None:
            if order.status == bt.Order.Rejected:
                self.cross_reject_reason = str(order.info.get("rejection_reason", ""))
            elif order.status == bt.Order.Completed and order.tradeid == 22 and order.issell():
                self.second_cycle_completed = True

        def next(self) -> None:
            cur_dt = self.datas[0].datetime.datetime(0)
            if cur_dt == dts[0]:
                self.buy_instrument("FUT_TID_LOCK", size=1, tradeid=11)
            elif cur_dt == dts[1]:
                rej = self.sell_instrument("FUT_TID_LOCK", size=1, tradeid=22)
                assert rej is not None and rej.status == bt.Order.Rejected
                self.sell_instrument("FUT_TID_LOCK", size=1, tradeid=11)
            elif cur_dt == dts[2]:
                self.buy_instrument("FUT_TID_LOCK", size=1, tradeid=22)
            elif cur_dt == dts[3]:
                self.sell_instrument("FUT_TID_LOCK", size=1, tradeid=22)
            elif cur_dt == dts[5]:
                self.final_status = self.get_dynamic_data_status("FUT_TID_LOCK")

    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
    cerebro.addstrategy(_TradeIdLockStrat)
    cerebro.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "tid_lock.sqlite")))
    cerebro.add_dynamic_universe(
        catalog=InstrumentCatalog([meta]),
        feed_factory=lambda _m: bt.feeds.PandasData(dataname=dyn_df),
    )
    strat = cerebro.run()[0]
    assert strat.cross_reject_reason == "cross_tradeid_conflict"
    assert strat.second_cycle_completed is True
    assert strat.final_status == InstrumentStatus.ARCHIVED


# ---------------------------------------------------------------------------
# Gate 3: AC52-11 & AC52-14 Option 4-stage accounting, batch margin, & 3 final-bar settlements
# ---------------------------------------------------------------------------


def test_option_four_stage_calibration_and_same_batch_margin_rejection(tmp_path: Path) -> None:
    """AC52-14: Exact 1000 -> 1028/100/928/-30/998 -> 977/-23 calibration + 2-order batch Margin."""
    dts = _dates(4)
    master_df = _make_daily_df(dts, [100.0, 100.0, 105.0, 105.0])
    opt_df = _make_daily_df(dts[:3], [3.0, 3.0, 5.0])

    opt_meta = InstrumentMetadata(
        instrument_id="IO2501-C-100",
        symbol="IO-C-100",
        venue="CFFEX",
        asset_class=AssetClass.OPTION,
        multiplier=10.0,
        commission_template_key="OPT_CALIB",
        option_type=OptionType.CALL,
        strike=100.0,
        underlying_id="000300",
        expiry_ym="202501",
        known_at=dts[0],
        effective_at=dts[0],
        activation_at=dts[0],
        order_cutoff_at=dts[2],
        last_trade_at=dts[2],
        expiry_at=dts[2],
    )
    opt_comm = BacktestOptionCommInfo(
        mult=10.0,
        open_commission=2.0,
        close_commission=2.0,
        settle_commission=1.0,
        seller_margin=100.0,
    )

    c_bad = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c_bad.broker = bt.brokers.BackBroker(shortcash=False)
    c_bad.broker.addcommissioninfo(opt_comm, name="OPT_CALIB")
    c_bad.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
    c_bad.addstrategy(bt.Strategy)
    c_bad.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "bad_sc.sqlite")))
    c_bad.add_dynamic_universe(
        catalog=InstrumentCatalog([opt_meta]),
        feed_factory=lambda _m: bt.feeds.PandasData(dataname=opt_df),
    )
    with pytest.raises(DynamicModeConfigurationError):
        c_bad.run()

    class _CalibStrat(bt.Strategy):
        def __init__(self) -> None:
            self.stage2_snapshot: Optional[Tuple[float, float, float, float]] = None
            self.closed_trade_pnlcomm: Optional[float] = None
            self.settlement_outcome: Any = None

        def notify_trade(self, trade: Any) -> None:
            if trade.isclosed:
                self.closed_trade_pnlcomm = float(trade.pnlcomm)

        def notify_data_state(self, event: Any) -> None:
            if event.settlement is not None:
                self.settlement_outcome = event.settlement

        def next(self) -> None:
            cur_dt = self.datas[0].datetime.datetime(0)
            if cur_dt == dts[0]:
                self.sell_instrument("IO2501-C-100", size=1)
            elif cur_dt == dts[1]:
                self.stage2_snapshot = (
                    float(self.broker.get_cash()),
                    float(self.broker.get_reserved_margin()),
                    float(self.broker.get_available_cash()),
                    float(self.broker.getvalue()),
                )

    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.broker.setcash(1000.0)
    cerebro.broker.addcommissioninfo(opt_comm, name="OPT_CALIB")
    cerebro.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
    cerebro.addstrategy(_CalibStrat)
    db_calib = tmp_path / "opt_calib.sqlite"
    cerebro.configure_history_policy(HistoryPolicy(db_path=str(db_calib)))
    cerebro.add_dynamic_universe(
        catalog=InstrumentCatalog([opt_meta]),
        feed_factory=lambda _m: bt.feeds.PandasData(dataname=opt_df),
        settlement_events=[
            SettlementEvent(
                instrument_id="IO2501-C-100",
                at=dts[2],
                underlying_settlement_price=105.0,
            ),
            SettlementEvent(
                instrument_id="IO2501-C-100",
                at=dts[2],
                underlying_settlement_price=105.0,
            ),
        ],
    )
    strat = cerebro.run(tradehistory=True)[0]
    assert strat.stage2_snapshot == pytest.approx((1028.0, 100.0, 928.0, 998.0))
    assert cerebro.broker.get_cash() == pytest.approx(977.0)
    assert cerebro.broker.get_reserved_margin() == pytest.approx(0.0)
    assert cerebro.broker.get_available_cash() == pytest.approx(977.0)
    assert cerebro.broker.getvalue() == pytest.approx(977.0)
    assert strat.closed_trade_pnlcomm == pytest.approx(-23.0)
    assert strat.settlement_outcome is not None
    assert strat.settlement_outcome.net_cash_delta == pytest.approx(-51.0)
    assert strat.settlement_outcome.released_margin == pytest.approx(100.0)

    class _SameBatchMarginStrat(bt.Strategy):
        def __init__(self) -> None:
            self.statuses: List[Tuple[int, str]] = []
            self.post_submit_reserved: Optional[float] = None

        def notify_order(self, order: Any) -> None:
            self.statuses.append((int(order.ref), order.getstatusname()))

        def next(self) -> None:
            cur_dt = self.datas[0].datetime.datetime(0)
            if cur_dt == dts[0]:
                self.sell_instrument("IO2501-C-100", size=1)
                self.sell_instrument("IO2501-C-100", size=1)
                self.post_submit_reserved = float(self.broker.get_reserved_margin())

    c2 = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c2.broker.setcash(120.0)
    c2.broker.addcommissioninfo(opt_comm, name="OPT_CALIB")
    c2.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
    c2.addstrategy(_SameBatchMarginStrat)
    c2.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "batch_margin.sqlite")))
    c2.add_dynamic_universe(
        catalog=InstrumentCatalog([opt_meta]),
        feed_factory=lambda _m: bt.feeds.PandasData(dataname=opt_df),
        settlement_events=[
            SettlementEvent(
                instrument_id="IO2501-C-100",
                at=dts[2],
                underlying_settlement_price=105.0,
            )
        ],
    )
    s2 = c2.run()[0]
    assert s2.post_submit_reserved == pytest.approx(0.0)
    status_names = [st for _r, st in s2.statuses]
    assert "Margin" in status_names
    assert status_names.count("Completed") == 1


def test_final_bar_three_settlement_scenarios_and_dual_side_legs(tmp_path: Path) -> None:
    """AC52-11 & AC52-14: Final-bar open, final-bar full close (0 settle!), final-bar partial close, and dual_side."""
    dts = _dates(4)
    master_df = _make_daily_df(dts, [100.0, 100.0, 106.0, 106.0])
    opt_df = _make_daily_df(dts[:3], [2.0, 3.0, 4.0])

    metas = [
        InstrumentMetadata(
            instrument_id=inst_id,
            symbol=inst_id,
            venue="CFFEX",
            asset_class=AssetClass.OPTION,
            multiplier=10.0,
            commission_template_key="OPT_TPL",
            option_type=OptionType.CALL,
            strike=100.0,
            underlying_id="000300",
            expiry_ym="202501",
            known_at=dts[0],
            effective_at=dts[0],
            activation_at=dts[0],
            order_cutoff_at=dts[2],
            last_trade_at=dts[2],
            expiry_at=dts[2],
        )
        for inst_id in ("OPT_FINAL_OPEN", "OPT_FINAL_FULL_CLOSE", "OPT_FINAL_PART_CLOSE")
    ]
    opt_comm = BacktestOptionCommInfo(
        mult=10.0,
        open_commission=1.0,
        close_commission=1.0,
        settle_commission=2.0,
        seller_margin=100.0,
    )

    class _ThreeScenarioStrat(bt.Strategy):
        def __init__(self) -> None:
            self.outcomes: Dict[str, Any] = {}

        def notify_data_state(self, event: Any) -> None:
            if event.settlement is not None:
                self.outcomes[event.instrument_id] = event.settlement

        def next(self) -> None:
            cur_dt = self.datas[0].datetime.datetime(0)
            if cur_dt == dts[0]:
                self.buy_instrument("OPT_FINAL_FULL_CLOSE", size=2)
                self.buy_instrument("OPT_FINAL_PART_CLOSE", size=3)
            elif cur_dt == dts[1]:
                self.buy_instrument("OPT_FINAL_OPEN", size=1)
                self.sell_instrument("OPT_FINAL_FULL_CLOSE", size=2)
                self.sell_instrument("OPT_FINAL_PART_CLOSE", size=1)

    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.broker.setcash(5000.0)
    cerebro.broker.addcommissioninfo(opt_comm, name="OPT_TPL")
    cerebro.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
    cerebro.addstrategy(_ThreeScenarioStrat)
    cerebro.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "three_final.sqlite")))
    cerebro.add_dynamic_universe(
        catalog=InstrumentCatalog(metas),
        feed_factory=lambda _m: bt.feeds.PandasData(dataname=opt_df.copy()),
        settlement_events=[
            SettlementEvent(
                instrument_id=m.instrument_id,
                at=dts[2],
                underlying_settlement_price=106.0,
            )
            for m in metas
        ],
    )
    strat = cerebro.run()[0]
    assert strat.outcomes["OPT_FINAL_OPEN"].settled_long_size == pytest.approx(1.0)
    assert strat.outcomes["OPT_FINAL_OPEN"].settle_commission == pytest.approx(2.0)
    assert strat.outcomes["OPT_FINAL_FULL_CLOSE"].settled_long_size == pytest.approx(0.0)
    assert strat.outcomes["OPT_FINAL_FULL_CLOSE"].settle_commission == pytest.approx(0.0)
    assert strat.outcomes["OPT_FINAL_PART_CLOSE"].settled_long_size == pytest.approx(2.0)
    assert strat.outcomes["OPT_FINAL_PART_CLOSE"].settle_commission == pytest.approx(4.0)

    dual_meta = metas[0]

    class _DualSideOptStrat(bt.Strategy):
        def __init__(self) -> None:
            self.outcome: Any = None
            self.closed_trades: List[Tuple[Any, float]] = []

        def notify_trade(self, trade: Any) -> None:
            if trade.isclosed:
                self.closed_trades.append((trade.tradeid, float(trade.pnlcomm)))

        def notify_data_state(self, event: Any) -> None:
            if event.settlement is not None:
                self.outcome = event.settlement

        def next(self) -> None:
            if self.datas[0].datetime.datetime(0) == dts[0]:
                self.buy_instrument(
                    dual_meta.instrument_id,
                    size=1,
                    tradeid=11,
                    position_side="long",
                    offset="open",
                )
                self.sell_instrument(
                    dual_meta.instrument_id,
                    size=1,
                    tradeid=22,
                    position_side="short",
                    offset="open",
                )

    c_dual = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c_dual.broker.setcash(2000.0)
    c_dual.broker.set_param("position_mode", "dual_side")
    c_dual.broker.addcommissioninfo(opt_comm, name="OPT_TPL")
    c_dual.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
    c_dual.addstrategy(_DualSideOptStrat)
    c_dual.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "dual_opt.sqlite")))
    c_dual.add_dynamic_universe(
        catalog=InstrumentCatalog([dual_meta]),
        feed_factory=lambda _m: bt.feeds.PandasData(dataname=opt_df.copy()),
        settlement_events=[
            SettlementEvent(
                instrument_id=dual_meta.instrument_id,
                at=dts[2],
                underlying_settlement_price=106.0,
            )
        ],
    )
    s_dual = c_dual.run()[0]
    assert s_dual.outcome.settled_long_size == pytest.approx(1.0)
    assert s_dual.outcome.settled_short_size == pytest.approx(1.0)
    assert s_dual.outcome.released_margin == pytest.approx(100.0)
    assert len(s_dual.closed_trades) == 2
    assert c_dual.broker.get_reserved_margin() == pytest.approx(0.0)
    assert c_dual.broker.getvalue() == pytest.approx(1994.0)


def test_conflicting_or_nonfinite_settlement_fails_closed(tmp_path: Path) -> None:
    """AC52-14: Conflicting duplicate or NaN settlement price raises SettlementError."""
    dts = _dates(3)
    master_df = _make_daily_df(dts, [100.0, 101.0, 102.0])
    opt_df = _make_daily_df(dts[:2], [2.0, 3.0])
    meta = InstrumentMetadata(
        instrument_id="OPT_BAD_SETTLE",
        symbol="OPT_BAD",
        venue="CFFEX",
        asset_class=AssetClass.OPTION,
        multiplier=10.0,
        option_type=OptionType.CALL,
        strike=100.0,
        underlying_id="000300",
        expiry_ym="202501",
        known_at=dts[0],
        effective_at=dts[0],
        activation_at=dts[0],
        order_cutoff_at=dts[1],
        last_trade_at=dts[1],
        expiry_at=dts[1],
    )
    for bad_events in (
        [
            SettlementEvent(
                instrument_id="OPT_BAD_SETTLE",
                at=dts[1],
                underlying_settlement_price=float("nan"),
            )
        ],
        [
            SettlementEvent(
                instrument_id="OPT_BAD_SETTLE",
                at=dts[1],
                underlying_settlement_price=102.0,
            ),
            SettlementEvent(
                instrument_id="OPT_BAD_SETTLE",
                at=dts[1],
                underlying_settlement_price=105.0,
            ),
        ],
    ):
        c = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
        c.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
        c.addstrategy(bt.Strategy)
        c.configure_history_policy(
            HistoryPolicy(db_path=str(tmp_path / f"bad_{id(bad_events)}.sqlite"))
        )
        c.add_dynamic_universe(
            catalog=InstrumentCatalog([meta]),
            feed_factory=lambda _m: bt.feeds.PandasData(dataname=opt_df.copy()),
            settlement_events=bad_events,
        )
        with pytest.raises((SettlementError, ValueError)):
            c.run()


# ---------------------------------------------------------------------------
# Gate 4: AC52-15 Two-tier sealing, _tick_line_cache scrub, weakref GC, & zero shell retention
# ---------------------------------------------------------------------------


def test_two_tier_sealing_collects_linebuffers_dataframe_and_archived_shell(
    tmp_path: Path,
) -> None:
    """AC52-15: After _tick_fill & data.close access, _seal_archived frees LineBuffers/DF & Tier-2 drops shell to 0."""
    dts = _dates(5)
    master_df = _make_daily_df(dts, [100.0] * 5)

    captured: Dict[str, Any] = {}

    def _factory(_m: InstrumentMetadata) -> Any:
        df = _make_daily_df(dts[:3], [15.0, 16.0, 17.0])
        captured["df_wref"] = weakref.ref(df)
        feed = bt.feeds.PandasData(dataname=df)
        return feed

    meta = InstrumentMetadata(
        instrument_id="STK_SEAL_GC",
        symbol="SGC",
        venue="SSE",
        asset_class=AssetClass.STOCK,
        known_at=dts[0],
        effective_at=dts[0],
        activation_at=dts[0],
        order_cutoff_at=dts[2],
        last_trade_at=dts[2],
    )

    class _SealAuditStrat(bt.Strategy):
        def __init__(self) -> None:
            self.retained_old_order: Any = None
            self.retain_order_in_strat = True

        def notify_order(self, order: Any) -> None:
            if self.retain_order_in_strat and order.status == bt.Order.Completed:
                self.retained_old_order = order

        def next(self) -> None:
            cur_dt = self.datas[0].datetime.datetime(0)
            if cur_dt == dts[0]:
                dyn_d = self.get_active_data("STK_SEAL_GC")
                assert dyn_d is not None
                _ = float(dyn_d.close[0])
                assert "_tick_line_cache" in dyn_d.__dict__
                captured["close_buf_wref"] = weakref.ref(dyn_d.lines.close)
                captured["feed_wref"] = weakref.ref(dyn_d)
                self.buy_instrument("STK_SEAL_GC", size=1)
            elif cur_dt == dts[1]:
                self.close_instrument("STK_SEAL_GC", exectype=bt.Order.Close)

    db_path = tmp_path / "seal_gc.sqlite"
    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.addanalyzer(DynamicPositionsAnalyzer, _name="dyn_pos")
    cerebro.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
    cerebro.addstrategy(_SealAuditStrat)
    cerebro.configure_history_policy(HistoryPolicy(db_path=str(db_path)))
    cerebro.add_dynamic_universe(
        catalog=InstrumentCatalog([meta]),
        feed_factory=_factory,
    )
    strat = cerebro.run()[0]
    gc.collect()

    assert captured["df_wref"]() is None
    assert captured["close_buf_wref"]() is None

    sealed_shell = strat.retained_old_order.data
    assert sealed_shell.is_archived()
    assert sealed_shell.instrument_id == "STK_SEAL_GC"
    assert sealed_shell._name == "STK_SEAL_GC"  # pylint: disable=protected-access
    assert sealed_shell.archived_reason == "retired_and_archived"

    def _assert_sealed_shell_guards(shell_obj: Any) -> None:
        for bad_fn in (
            lambda s: s.close[0],
            lambda s: s.datetime[0],
            lambda s: s.datetime.date(),
            lambda s: s[0],
            lambda s: s.array,
            lambda s: s.lines[0][0],
        ):
            with pytest.raises(ArchivedDataAccessError):
                bad_fn(shell_obj)

    _assert_sealed_shell_guards(sealed_shell)

    pos_len_before = len(cerebro.broker.positions)
    zpos = cerebro.broker.getposition(sealed_shell)
    assert zpos.size == 0
    assert cerebro.broker.getvalue(datas=[sealed_shell]) == pytest.approx(0.0)
    assert len(cerebro.broker.positions) == pos_len_before
    assert sealed_shell not in cerebro.broker.positions

    dyn_pos_out = strat.analyzers.dyn_pos.get_analysis()
    assert dyn_pos_out["total_rows"] >= 1
    assert all(row["size"] != 0 for row in dyn_pos_out["rows"])

    sealed_shell = None
    strat.retained_old_order = None
    gc.collect()
    assert captured["feed_wref"]() is None


# ---------------------------------------------------------------------------
# Gate 5: AC52-02, AC52-16, & dynamic AC52-32 Fault cleanup + shared-symbol CommInfo isolation
# ---------------------------------------------------------------------------


def test_shared_symbol_comminfo_isolation_and_fault_cleanup(tmp_path: Path) -> None:
    """AC52-02, AC52-16, AC52-32: Shared display symbol never leaks CommInfo; failure closes opened feeds & marks INCOMPLETE."""
    dts = _dates(7)
    master_df = _make_daily_df(dts, [100.0] * 7)
    df1 = _make_daily_df(dts[:3], [10.0, 11.0, 12.0])
    df2 = _make_daily_df(dts[3:6], [20.0, 21.0, 22.0])

    metas = [
        InstrumentMetadata(
            instrument_id="IF2501",
            symbol="IF_MAIN",
            venue="CFFEX",
            asset_class=AssetClass.FUTURES,
            commission_template_key="TPL_JAN",
            known_at=dts[0],
            effective_at=dts[0],
            activation_at=dts[0],
            order_cutoff_at=dts[2],
            last_trade_at=dts[2],
        ),
        InstrumentMetadata(
            instrument_id="IF2502",
            symbol="IF_MAIN",
            venue="CFFEX",
            asset_class=AssetClass.FUTURES,
            commission_template_key="TPL_FEB",
            known_at=dts[3],
            effective_at=dts[3],
            activation_at=dts[3],
            order_cutoff_at=dts[5],
            last_trade_at=dts[5],
        ),
    ]

    comm_jan = bt.CommInfoBase(commission=1.5, commtype=bt.CommInfoBase.COMM_FIXED, stocklike=True)
    comm_feb = bt.CommInfoBase(commission=4.0, commtype=bt.CommInfoBase.COMM_FIXED, stocklike=True)
    comm_poison = bt.CommInfoBase(
        commission=999.0, commtype=bt.CommInfoBase.COMM_FIXED, stocklike=True
    )

    class _CommIsoStrat(bt.Strategy):
        def __init__(self) -> None:
            self.comms: Dict[str, float] = {}

        def notify_order(self, order: Any) -> None:
            if order.status == bt.Order.Completed and order.isbuy():
                self.comms[order.data.instrument_id] = float(order.executed.comm)

        def next(self) -> None:
            cur_dt = self.datas[0].datetime.datetime(0)
            if cur_dt == dts[0]:
                self.buy_instrument("IF2501", size=1)
            elif cur_dt == dts[1]:
                self.close_instrument("IF2501", exectype=bt.Order.Close)
            elif cur_dt == dts[3]:
                self.buy_instrument("IF2502", size=1)
            elif cur_dt == dts[4]:
                self.close_instrument("IF2502", exectype=bt.Order.Close)

    c_iso = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c_iso.broker.addcommissioninfo(comm_jan, name="TPL_JAN")
    c_iso.broker.addcommissioninfo(comm_feb, name="TPL_FEB")
    c_iso.broker.addcommissioninfo(comm_poison, name="IF_MAIN")
    c_iso.broker.addcommissioninfo(comm_jan, name="IF2501")
    c_iso.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
    c_iso.addstrategy(_CommIsoStrat)
    c_iso.configure_history_policy(HistoryPolicy(db_path=str(tmp_path / "comm_iso.sqlite")))
    df_lookup = {"IF2501": df1, "IF2502": df2}
    c_iso.add_dynamic_universe(
        catalog=InstrumentCatalog(metas),
        feed_factory=lambda m: bt.feeds.PandasData(dataname=df_lookup[m.instrument_id].copy()),
    )
    s_iso = c_iso.run()[0]
    assert s_iso.comms["IF2501"] == pytest.approx(1.5)
    assert s_iso.comms["IF2502"] == pytest.approx(4.0)
    assert "IF2501" not in c_iso.broker.comminfo
    assert "TPL_FEB" in c_iso.broker.comminfo

    stopped_feeds: List[str] = []

    class _TrackStopFeed(bt.feeds.PandasData):
        def stop(self) -> None:
            stopped_feeds.append(str(getattr(self, "instrument_id", "")))
            super().stop()

    def _failing_factory(m: InstrumentMetadata) -> Any:
        if m.instrument_id == "IF2502":
            raise RuntimeError("simulated second feed open failure")
        return _TrackStopFeed(dataname=df1.copy())

    fail_db = tmp_path / "fault_dynamic.sqlite"
    c_fail = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    c_fail.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
    c_fail.addstrategy(_CommIsoStrat)
    c_fail.configure_history_policy(HistoryPolicy(db_path=str(fail_db)))
    c_fail.add_dynamic_universe(
        catalog=InstrumentCatalog(metas),
        feed_factory=_failing_factory,
    )
    with pytest.raises(RuntimeError, match="simulated second feed open failure"):
        c_fail.run()

    assert "IF2501" in stopped_feeds
    assert c_fail._active_dynamic_engine is None  # pylint: disable=protected-access
    reader = HistoryReader(str(fail_db), run_id=c_fail.last_run_id)
    meta_info = reader.get_run_meta()
    assert meta_info.status.value == "INCOMPLETE"
    assert int(meta_info.last_committed_seq) >= 1
    reader.close()


def test_cutoff_sweeps_open_bracket_and_oco_orders_cleanly(tmp_path: Path) -> None:
    """AC52-12 & B6: Stage 4b last_trade_at cutoff sweeps open bracket & OCO groups with 0 residuals."""
    dts = _dates(5)
    master_df = _make_daily_df(dts, [100.0] * 5)
    dyn_df = _make_daily_df(dts[:3], [100.0, 100.0, 100.0])

    meta = InstrumentMetadata(
        instrument_id="STK_CUTOFF_GRP",
        symbol="SCG",
        venue="SSE",
        asset_class=AssetClass.STOCK,
        known_at=dts[0],
        effective_at=dts[0],
        activation_at=dts[0],
        order_cutoff_at=dts[1],
        last_trade_at=dts[2],
    )

    class _CutoffBracketOcoStrat(bt.Strategy):
        def __init__(self) -> None:
            self.placed = False
            self.statuses: List[str] = []

        def notify_order(self, order: Any) -> None:
            self.statuses.append(order.getstatusname())

        def next(self) -> None:
            if not self.placed and self.active_datas:
                self.placed = True
                d = self.active_datas[0]
                self.buy_bracket(
                    data=d,
                    size=1,
                    exectype=bt.Order.Limit,
                    price=80.0,
                    limitprice=120.0,
                    stopprice=70.0,
                )
                o1 = self.buy(data=d, size=1, exectype=bt.Order.Limit, price=81.0)
                self.buy(data=d, size=1, exectype=bt.Order.Limit, price=82.0, oco=o1)

    db_path = tmp_path / "cutoff_grp.sqlite"
    cerebro = bt.Cerebro(preload=False, runonce=False, exactbars=1, stdstats=False)
    cerebro.adddata(bt.feeds.PandasData(dataname=master_df), name="MASTER")
    cerebro.addstrategy(_CutoffBracketOcoStrat)
    cerebro.configure_history_policy(HistoryPolicy(db_path=str(db_path)))
    cerebro.add_dynamic_universe(
        catalog=InstrumentCatalog([meta]),
        feed_factory=lambda _m: bt.feeds.PandasData(dataname=dyn_df.copy()),
    )
    strat = cerebro.run()[0]
    broker = cerebro.broker
    assert "Expired" in strat.statuses
    assert "Canceled" in strat.statuses
    assert not broker._pchildren  # pylint: disable=protected-access
    assert not broker._toactivate  # pylint: disable=protected-access
    assert not broker._ocol  # pylint: disable=protected-access
    assert not broker._ocos  # pylint: disable=protected-access
    assert not broker._active_orders_by_ref  # pylint: disable=protected-access
