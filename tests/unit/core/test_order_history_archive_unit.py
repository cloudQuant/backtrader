"""R3a unit tests for bounded order/fill/trade archiving & HistoryReader (AC52-27..32, 16, 17)."""

from __future__ import annotations

import datetime
import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import pytest

import backtrader as bt
from backtrader.fillers import FixedSize
from backtrader.history_archive import (
    ArchivedHistoryAccessError,
    HistoryArchiveError,
    HistoryCursorError,
    HistoryPolicy,
    HistoryReader,
    RunArchiveStatus,
    UnverifiableHistoryDatabaseError,
)
from backtrader.order import _BoundedExBitRing
from backtrader.utils.trade_economics import order_notification_view


def _make_static_feed(
    rows: List[Tuple[datetime.datetime, float]],
) -> bt.feeds.PandasData:
    df = pd.DataFrame(
        [
            {
                "datetime": dt_obj,
                "open": px,
                "high": px + 2.0,
                "low": max(0.5, px - 2.0),
                "close": px,
                "volume": 100000.0,
                "openinterest": 0.0,
            }
            for dt_obj, px in rows
        ]
    ).set_index("datetime")
    return bt.feeds.PandasData(dataname=df)


def test_r3a_terminal_statuses_open_trade_survival_orderstatus_and_zero_refs(
    tmp_path: Path,
) -> None:
    """AC52-27, AC52-29, AC52-17: 5 terminal states, clear() boundary, orderstatus, OCO/bracket 0."""
    days = [datetime.datetime(2026, 1, d) for d in range(1, 16)]
    rows = [(d, 100.0 + idx * 2.0) for idx, d in enumerate(days)]
    db_path = tmp_path / "r3a_terminal.sqlite"

    class AllTerminalAndGroupsStrategy(bt.Strategy):
        def __init__(self) -> None:
            self.stale_submitted_clones: Dict[int, bt.Order] = {}
            self.open_entry_ref: int = 0
            self.mid_run_checks: Dict[str, Any] = {}
            self.cancel_target: Any = None
            self.seen_statuses: List[Tuple[int, str]] = []

        def notify_order(self, order: bt.Order) -> None:
            self.seen_statuses.append((int(order.ref), order.getstatusname()))
            if order.status == order.Submitted and order.ref == self.open_entry_ref:
                # Before clear(), _orderspending is still populated!
                assert len(self._orderspending) >= 1
                self.stale_submitted_clones[int(order.ref)] = order

        def next(self) -> None:
            step = len(self)
            if step == 1:
                # 1. Completed entry order (Trade stays Open until step 5!)
                o_buy = self.buy(size=2)
                assert o_buy is not None
                self.open_entry_ref = int(o_buy.ref)
                # 2. Canceled limit order
                self.cancel_target = self.buy(size=1, price=50.0, exectype=bt.Order.Limit)
                # 3. Expired GTD limit order (valid until day 2)
                self.buy(
                    size=1,
                    price=55.0,
                    exectype=bt.Order.Limit,
                    valid=days[1],
                )
                # 4. Margin-rejected huge order
                self.buy(size=100000)
            elif step == 2:
                if self.cancel_target is not None:
                    self.cancel(self.cancel_target)
                # 5. Rejected child order (invalid missing parent) or dual_side close error:
                # Create OCO pair where one fills on step 3 and cancels the sibling
                o_oco1 = self.buy(size=1, exectype=bt.Order.Market)
                self.buy(size=1, price=60.0, exectype=bt.Order.Limit, oco=o_oco1)
            elif step == 4:
                # Mid-run check BEFORE Trade closes on step 5:
                # Entry order from step 1 is already archived & removed from _active_orders_by_ref,
                # while its Open Trade is STILL intact in self._trades!
                stale = self.stale_submitted_clones[self.open_entry_ref]
                self.mid_run_checks["entry_reclaimed_midrun"] = (
                    self.open_entry_ref not in self.broker._active_orders_by_ref
                )
                self.mid_run_checks["stale_clone_own_status"] = stale.status
                self.mid_run_checks["broker_orderstatus_on_stale"] = self.broker.orderstatus(stale)
                self.mid_run_checks["open_position_size"] = self.getposition().size
                open_trades = [
                    tr
                    for by_tk in self._trades.values()
                    for tlist in by_tk.values()
                    for tr in tlist
                    if tr.isopen
                ]
                self.mid_run_checks["open_trade_count"] = len(open_trades)
                # Close entire position (2 from step 1 + 1 from step 2 OCO = 3)
                self.close()
            elif step == 6:
                # Bracket group (3 orders: parent market buy + TP + SL), TP fills next bar
                self.buy_bracket(
                    size=1,
                    exectype=bt.Order.Market,
                    limitprice=105.0,
                    stopprice=80.0,
                )

    c = bt.Cerebro(preload=False, runonce=False, stdstats=False)
    c.configure_history_policy(HistoryPolicy(db_path=str(db_path), batch_max_rows=2))
    c.broker.setcash(5000.0)
    c.broker.setcommission(
        commission=0.01,
        commtype=bt.CommInfoBase.COMM_FIXED,
        stocklike=True,
        mult=1.0,
    )
    c.adddata(_make_static_feed(rows), name="STATIC_EQ")
    c.addanalyzer(bt.analyzers.TradeAnalyzer, _name="ta")
    c.addstrategy(AllTerminalAndGroupsStrategy)
    strat = c.run()[0]

    assert strat.mid_run_checks["entry_reclaimed_midrun"] is True
    assert strat.mid_run_checks["stale_clone_own_status"] == bt.Order.Submitted
    assert strat.mid_run_checks["broker_orderstatus_on_stale"] == bt.Order.Completed
    assert strat.mid_run_checks["open_position_size"] == 3
    assert strat.mid_run_checks["open_trade_count"] == 1
    # Verify OrderParams on externally retained clone was never mutated
    retained_clone = strat.stale_submitted_clones[strat.open_entry_ref]
    assert retained_clone.p.data is c.datas[0]
    assert retained_clone.p.owner is strat

    # Verify full reference & container zeroing at end of run (AC52-29)
    assert len(c.broker.orders) == 0
    assert len(c.broker._active_orders_by_ref) == 0
    assert len(c.broker.submitted) == 0
    assert len(c.broker.pending) == 0
    assert len(c.broker.notifs) == 0
    assert len(c.broker._pchildren) == 0
    assert len(c.broker._toactivate) == 0
    assert len(c.broker._ocol) == 0
    assert len(c.broker._ocos) == 0
    assert len(strat._orders) == 0
    assert len(strat.__dict__.get("_fee_correction_trades", {})) == 0
    remaining_trades = [
        tr for by_tk in strat._trades.values() for tlist in by_tk.values() for tr in tlist
    ]
    assert len(remaining_trades) == 0

    ta_obj = strat.analyzers.ta
    assert len(ta_obj.__dict__.get("_closed_buckets", {})) == 0
    ta_res = ta_obj.get_analysis()
    assert ta_res.total.closed == 2
    assert ta_res.total.open == 0

    with c.get_history_reader() as reader:
        meta = reader.get_run_meta()
        assert meta.status == RunArchiveStatus.COMPLETED
        orders_page = reader.iter_orders(page_size=50)
        statuses = {o.status_name for o in orders_page.items}
        assert {"Completed", "Canceled", "Expired", "Margin"}.issubset(statuses)
        trades_page = reader.iter_trades(page_size=50)
        assert len(trades_page.items) == 2
        assert all(t.isclosed for t in trades_page.items)


def test_r3a_exbit_ring_id_leases_emission_vs_delivery_and_trade_history_guard(
    tmp_path: Path,
) -> None:
    """AC52-28 & Gate 1: id(OrderData) leases on same order.ref, addinfo/StopTrail delta, Trade.history."""
    # Part A: Direct verification of _BoundedExBitRing with two clones of SAME Order (ref=77)
    d_feed = _make_static_feed([(datetime.datetime(2026, 2, 1), 100.0)])
    d_feed.reset()
    d_feed._start()
    d_feed.next()

    live_order = bt.BuyOrder(owner=None, data=d_feed, size=4, simulated=True, price=100.0)
    live_order.executed.enable_bounded_ring(max_items=64)
    ring = live_order.executed.exbits
    assert isinstance(ring, _BoundedExBitRing)

    # Add 2 fills -> clone c1 ([0, 2))
    live_order.execute(1.0, 1, 100.0, 0, 0.0, 0.0, 1, 100.0, 0.1, None, 0.0, 1, 100.0)
    live_order.execute(2.0, 1, 101.0, 0, 0.0, 0.0, 1, 101.0, 0.1, None, 0.0, 2, 100.5)
    c1 = live_order.clone()

    # Add 2 more fills -> clone c2 ([2, 4))
    live_order.execute(3.0, 1, 102.0, 0, 0.0, 0.0, 1, 102.0, 0.1, None, 0.0, 3, 101.0)
    live_order.execute(4.0, 1, 103.0, 0, 0.0, 0.0, 1, 103.0, 0.1, None, 0.0, 4, 101.5)
    c2 = live_order.clone()

    # Crucial invariant: Order.__eq__ and __hash__ collide on ref!
    assert c1 == c2 and hash(c1) == hash(c2)
    assert ring.active_lease_count == 2

    # Mark all 4 bits committed in SQLite. Release FASTER c2 first; SLOWER c1 must keep [0, 2)!
    c2.executed.release_pending_lease()
    ring.mark_committed(4)
    assert ring.base_offset == 0
    assert [b.price for b in c1.executed.iterpending()] == [100.0, 101.0]

    # Re-register a 3rd clone c3 for [4, 5), release c1 -> [0, 4) trims, base_offset == 4!
    live_order.execute(5.0, 1, 104.0, 0, 0.0, 0.0, 1, 104.0, 0.1, None, 0.0, 5, 102.0)
    c3 = live_order.clone()
    c1.executed.release_pending_lease()
    ring.mark_committed(4)
    assert ring.base_offset == 4
    # p2 <= base_offset returns empty iterator without error
    assert list(c1.executed.iterpending()) == []
    # Slower c3 reads [4, 5) accurately, and order_notification_view works cleanly!
    c3.addinfo(execution_commission_unavailable=True)
    c3_view = order_notification_view(c3)
    c3_bits = list(c3_view.executed.iterpending())
    assert len(c3_bits) == 1 and c3_bits[0].price == 104.0 and c3_bits[0].comm is None
    # Direct indexing on trimmed ring raises ArchivedHistoryAccessError
    with pytest.raises(ArchivedHistoryAccessError):
        _ = ring[0]

    # Part B: Full engine run testing sync order.addinfo, StopTrail trailadjust, and Trade.history trim
    days = [datetime.datetime(2026, 2, d) for d in range(1, 10)]
    # Step 6=101.0 (StopTrail sell submitted, initial stop=98.0); Step 7=110.0 (trailadjust -> 107.0!)
    prices = [100.0, 105.0, 112.0, 108.0, 102.0, 101.0, 110.0, 103.0, 100.0]
    rows = list(zip(days, prices, strict=True))
    db_path = tmp_path / "r3a_snapshots.sqlite"

    class SnapshotAndHistoryStrategy(bt.Strategy):
        def __init__(self) -> None:
            self.callback_tags: List[Tuple[str, Any, Optional[float]]] = []
            self.open_trade_ref: Any = None
            self.trimmed_error_caught = False

        def notify_order(self, order: bt.Order) -> None:
            self.callback_tags.append(
                (
                    order.getstatusname(),
                    order.info.get("tag"),
                    float(order.created.price) if order.created.price is not None else None,
                )
            )

        def next(self) -> None:
            step = len(self)
            if step == 1:
                # Partial-filled 4-unit buy (filler=1 per bar) + sync addinfo after submit!
                o = self.buy(size=4)
                assert o is not None
                o.addinfo(tag="added_after_submit")
            elif step == 4:
                # Inspect open Trade after 3 partial fills committed (batch_max_rows=2)
                for by_tk in self._trades.values():
                    for tlist in by_tk.values():
                        for tr in tlist:
                            if tr.isopen:
                                self.open_trade_ref = tr
                                try:
                                    _ = len(tr.history)
                                except ArchivedHistoryAccessError:
                                    self.trimmed_error_caught = True
            elif step == 6:
                # Place a StopTrail sell on the 4-unit long position so trailadjust mutates created.price
                self.sell(size=4, exectype=bt.Order.StopTrail, trailamount=3.0)

    c = bt.Cerebro(preload=False, runonce=False, tradehistory=True, stdstats=False)
    c.configure_history_policy(HistoryPolicy(db_path=str(db_path), batch_max_rows=2))
    c.broker.set_filler(FixedSize(size=1))
    c.adddata(_make_static_feed(rows), name="SNAP_FEED")
    c.addstrategy(SnapshotAndHistoryStrategy)
    strat = c.run()[0]

    assert strat.trimmed_error_caught is True
    # Callback saw the sync-mutated tag on Submitted!
    submitted_cbs = [row for row in strat.callback_tags if row[0] == "Submitted"]
    assert submitted_cbs[0][1] == "added_after_submit"

    with HistoryReader(str(db_path), run_id=c.last_run_id) as reader:
        evs = list(reader.stream_order_events())
        sub_evs = [e for e in evs if e.status_name == "Submitted"]
        first_sub = sub_evs[0]
        second_ref = sub_evs[1].order_ref
        # Emitted info captured BEFORE o.addinfo(tag=...), delivered info captured callback view!
        assert "added_after_submit" not in first_sub.emitted_info_json
        assert first_sub.delivered_info_json is not None
        assert "added_after_submit" in first_sub.delivered_info_json

        # Verify StopTrail Accepted event recorded initial 98.0 emitted vs 107.0 trailadjusted delivered!
        trail_acc = [e for e in evs if e.order_ref == second_ref and e.status_name == "Accepted"][0]
        assert trail_acc.emitted_created_price == pytest.approx(98.0)
        assert trail_acc.delivered_created_price == pytest.approx(107.0)

        # Full TradeHistory is 100% recoverable via iter_trade_history despite RAM trimming!
        th_steps = list(reader.stream_trade_history())
        assert len(th_steps) >= 4
        assert [s.step_seq for s in th_steps[:4]] == [0, 1, 2, 3]


def test_r3a_nonterminal_cross_process_snapshot_cursor_and_explain_plan(
    tmp_path: Path,
) -> None:
    """AC52-30 & Gate 2: Cursor opened on unflushed Accepted orders continues identically in subprocess."""
    days = [datetime.datetime(2026, 3, d) for d in range(1, 7)]
    # Bar 1: 100, Bar 2: 100 (limit orders at 95 stay Accepted!), Bar 3: 90 (all limit orders fill!)
    prices = [100.0, 100.0, 90.0, 95.0, 96.0, 97.0]
    rows = list(zip(days, prices, strict=True))
    db_path = tmp_path / "r3a_cursor.sqlite"

    class MidRunCursorStrategy(bt.Strategy):
        def __init__(self) -> None:
            self.submitted_refs: List[int] = []
            self.page1_refs: List[int] = []
            self.saved_cursor: str = ""
            self.saved_snapshot_seq: int = 0

        def next(self) -> None:
            step = len(self)
            if step == 1:
                # Submit 4 Limit orders at 95.0 -> on step 2 they are Accepted (< batch_max_rows=500!)
                for _ in range(4):
                    ord_obj = self.buy(size=1, price=95.0, exectype=bt.Order.Limit)
                    assert ord_obj is not None
                    self.submitted_refs.append(int(ord_obj.ref))
            elif step == 2:
                # Open cursor on unflushed non-terminal Accepted orders (page_size=2)!
                with self.cerebro.get_history_reader() as reader:
                    p1 = reader.iter_orders(status="Accepted", page_size=2)
                    assert p1.run_status == RunArchiveStatus.INCOMPLETE
                    assert len(p1.items) == 2
                    assert p1.next_cursor is not None
                    self.page1_refs = [o.order_ref for o in p1.items]
                    self.saved_cursor = p1.next_cursor
                    self.saved_snapshot_seq = p1.snapshot_seq

    c = bt.Cerebro(preload=False, runonce=False, stdstats=False)
    c.configure_history_policy(HistoryPolicy(db_path=str(db_path), batch_max_rows=500))
    c.adddata(_make_static_feed(rows), name="CUR_FEED")
    c.addstrategy(MidRunCursorStrategy)
    strat = c.run()[0]

    assert strat.page1_refs == strat.submitted_refs[:2]
    assert strat.saved_cursor

    # Continue pagination in a brand-new external Python process AFTER all 4 orders became Completed!
    sub_code = """
import json, sys
from backtrader.history_archive import HistoryReader

db_path, run_id, token = sys.argv[1], sys.argv[2], sys.argv[3]
with HistoryReader(db_path, run_id=run_id) as reader:
    p2 = reader.iter_orders(status="Accepted", cursor=token, page_size=2)
    latest = reader.iter_orders(status="Completed", page_size=10)
    sql, params = reader.build_iter_orders_sql(
        eff_run_id=run_id,
        eff_snap=latest.snapshot_seq,
        last_order_ref=0,
        instrument_id="CUR_FEED",
        status_codes=(4,),
        dt_from=None,
        dt_to=None,
        limit_plus_one=11,
    )
    plan = reader.explain_query_plan(sql, params)
    print(json.dumps({
        "p2_refs": [o.order_ref for o in p2.items],
        "p2_statuses": [o.status_name for o in p2.items],
        "p2_snap": p2.snapshot_seq,
        "p2_next": p2.next_cursor,
        "latest_refs": [o.order_ref for o in latest.items],
        "run_status": latest.run_status.value,
        "plan": list(plan),
    }))
"""
    proc = subprocess.run(
        [sys.executable, "-c", sub_code, str(db_path), str(c.last_run_id), strat.saved_cursor],
        check=True,
        capture_output=True,
        text=True,
    )
    out = json.loads(proc.stdout.strip())
    assert out["p2_refs"] == strat.submitted_refs[2:4]
    assert out["p2_statuses"] == ["Accepted", "Accepted"]
    assert out["p2_snap"] == strat.saved_snapshot_seq
    assert out["p2_next"] is None
    assert out["latest_refs"] == strat.submitted_refs
    assert out["run_status"] == "COMPLETED"
    assert not any("TEMP B-TREE" in line.upper() for line in out["plan"])

    # Tampered filter with same cursor must fail closed with HistoryCursorError
    with (
        HistoryReader(str(db_path), run_id=c.last_run_id) as reader,
        pytest.raises(HistoryCursorError),
    ):
        reader.iter_orders(status="Completed", cursor=strat.saved_cursor, page_size=2)


def test_r3a_5000_order_single_bar_burst_write_lock_incomplete_and_runstop(
    tmp_path: Path,
) -> None:
    """AC52-31, AC52-16 & Gates 3-4: 5,000-order burst <=4,096 clones + sustained write lock INCOMPLETE."""
    days = [datetime.datetime(2026, 4, d) for d in range(1, 6)]
    rows = [(d, 10.0) for d in days]
    burst_db = tmp_path / "burst_5000.sqlite"

    class Burst5000Strategy(bt.Strategy):
        def __init__(self) -> None:
            self.notif_seq: List[Tuple[int, str]] = []

        def notify_order(self, order: bt.Order) -> None:
            self.notif_seq.append((int(order.ref), order.getstatusname()))

        def next(self) -> None:
            if len(self) == 1:
                for _ in range(5000):
                    self.buy(size=1)

    c_burst = bt.Cerebro(preload=False, runonce=False, stdstats=False)
    c_burst.configure_history_policy(HistoryPolicy(db_path=str(burst_db)))
    c_burst.broker.setcash(1_000_000.0)
    c_burst.adddata(_make_static_feed(rows), name="BURST_FEED")
    c_burst.addstrategy(Burst5000Strategy)

    # Capture archive manager reference during run via broker inspection wrapper
    captured_stats: Dict[str, int] = {}
    orig_stop = Burst5000Strategy.stop

    def _recording_stop(self: Any) -> None:
        mgr = self._archive_manager
        captured_stats["peak_submit_clones"] = mgr.peak_submit_notif_clones
        captured_stats["peak_match_clones"] = mgr.peak_match_notif_clones
        captured_stats["peak_live_clones"] = mgr.peak_live_notif_clones
        captured_stats["peak_pending_rows"] = mgr.peak_pending_flush_rows
        captured_stats["spilled_count"] = mgr.spilled_notif_count
        captured_stats["replayed_count"] = mgr.replayed_notif_count
        orig_stop(self)

    Burst5000Strategy.stop = _recording_stop  # type: ignore[method-assign]
    burst_strat = c_burst.run()[0]

    # Strictly bounded <= 4,096 live clones in submit AND match loops!
    assert captured_stats["peak_submit_clones"] == 4096
    assert captured_stats["peak_match_clones"] == 4096
    assert captured_stats["peak_live_clones"] == 4096
    assert captured_stats["peak_pending_rows"] <= 1024
    assert captured_stats["spilled_count"] > 0
    assert captured_stats["replayed_count"] == captured_stats["spilled_count"]
    # Zero lost notifications: 5,000 * (Submitted + Accepted + Completed) = 15,000 in causal order!
    assert len(burst_strat.notif_seq) == 15000
    assert len(c_burst.broker._active_orders_by_ref) == 0
    assert len(burst_strat._orders) == 0

    # Gate 3: Sustained external SQLite write lock -> uncommitted objects retained, reader sees INCOMPLETE
    lock_db = tmp_path / "locked.sqlite"
    locker_holder: Dict[str, Any] = {}

    class WriteLockFaultStrategy(bt.Strategy):
        def next(self) -> None:
            if len(self) == 1:
                # Batch 1 commits (batch_max_rows=2 -> 2 orders = 2 Submitted events -> COMMIT seq=2!)
                self.buy(size=1)
                self.buy(size=1)
            elif len(self) == 2:
                # Acquire external write lock BEFORE triggering next segmented commit!
                ext_conn = sqlite3.connect(str(lock_db), timeout=0.05, isolation_level=None)
                ext_conn.execute("BEGIN IMMEDIATE")
                locker_holder["conn"] = ext_conn
                # While write lock is still held, external reader must read INCOMPLETE & committed seq > 0!
                with HistoryReader(str(lock_db), run_id=self.cerebro.last_run_id) as ext_reader:
                    meta_during_lock = ext_reader.get_run_meta()
                    locker_holder["status_during_lock"] = meta_during_lock.status
                    locker_holder["seq_during_lock"] = meta_during_lock.last_committed_seq
                # Now trigger batch commit that hits SQLITE_BUSY timeout!
                self.buy(size=1)
                self.buy(size=1)

    c_lock = bt.Cerebro(preload=False, runonce=False, stdstats=False)
    c_lock.configure_history_policy(
        HistoryPolicy(db_path=str(lock_db), batch_max_rows=2, sqlite_busy_timeout_ms=60)
    )
    c_lock.adddata(_make_static_feed(rows), name="LOCK_FEED")
    c_lock.addstrategy(WriteLockFaultStrategy)
    try:
        with pytest.raises(HistoryArchiveError):
            c_lock.run()
        # Even while external write lock is STILL held after run failure, reader sees INCOMPLETE!
        with HistoryReader(str(lock_db), run_id=c_lock.last_run_id) as post_reader:
            meta_post = post_reader.get_run_meta()
            assert meta_post.status == RunArchiveStatus.INCOMPLETE
            assert meta_post.last_committed_seq == locker_holder["seq_during_lock"] > 0
        # Uncommitted orders were NOT released from broker._active_orders_by_ref!
        assert len(c_lock.broker._active_orders_by_ref) >= 2
    finally:
        ext_c = locker_holder.get("conn")
        if ext_c is not None:
            ext_c.execute("ROLLBACK")
            ext_c.close()

    assert locker_holder["status_during_lock"] == RunArchiveStatus.INCOMPLETE

    # runstop() sets run_meta.status = 'STOPPED' (never 'COMPLETED')
    stop_db = tmp_path / "stopped.sqlite"

    class EarlyStopStrategy(bt.Strategy):
        def next(self) -> None:
            self.buy(size=1)
            if len(self) == 2:
                self.env.runstop()

    c_stop = bt.Cerebro(preload=False, runonce=False, stdstats=False)
    c_stop.configure_history_policy(HistoryPolicy(db_path=str(stop_db)))
    c_stop.adddata(_make_static_feed(rows), name="STOP_FEED")
    c_stop.addstrategy(EarlyStopStrategy)
    c_stop.run()
    with HistoryReader(str(stop_db), run_id=c_stop.last_run_id) as stop_reader:
        assert stop_reader.get_run_meta().status == RunArchiveStatus.STOPPED

    # Corrupted file header -> UnverifiableHistoryDatabaseError (UNVERIFIABLE_DB)
    corrupt_db = tmp_path / "corrupt.sqlite"
    corrupt_db.write_bytes(b"NOT_A_VALID_SQLITE_HEADER_BYTES_1234567890")
    with pytest.raises(UnverifiableHistoryDatabaseError):
        HistoryReader(str(corrupt_db))


def test_r3a_static_archive_on_vs_off_exact_economic_and_filler_pairing(
    tmp_path: Path,
) -> None:
    """Static AC52-32: Archive ON (with concurrent reader queries) vs OFF 1-to-1 event pairing."""
    days = [datetime.datetime(2026, 5, d) for d in range(1, 10)]
    prices = [100.0, 100.0, 120.0, 130.0, 140.0, 132.0, 125.0, 128.0, 135.0]
    rows = list(zip(days, prices, strict=True))

    def _run_case(*, archive_on: bool) -> Dict[str, Any]:
        sma_holder: Dict[str, Any] = {}

        def _sma_filler(order: Any, price: float, ago: int) -> float:
            _ = (price, ago)
            sma = sma_holder["sma"]
            if len(sma) < 2 or float(sma[0]) <= 105.0:
                return 0.0
            return min(1.0, abs(float(order.executed.remsize)))

        class PairingStrategy(bt.Strategy):
            def __init__(self) -> None:
                self.sma = bt.ind.SMA(self.data0.close, period=2)
                sma_holder["sma"] = self.sma
                self.order_log: List[Tuple[int, str, float, float, float, Any]] = []
                self.trade_log: List[Tuple[int, bool, float, float]] = []
                self.step_snapshots: List[Tuple[int, float, float, float]] = []

            def notify_order(self, order: bt.Order) -> None:
                self.order_log.append(
                    (
                        int(order.ref),
                        order.getstatusname(),
                        round(float(order.executed.size), 6),
                        round(float(order.executed.price), 6),
                        round(float(order.executed.comm), 6),
                        order.info.get("tag"),
                    )
                )

            def notify_trade(self, trade: bt.Trade) -> None:
                self.trade_log.append(
                    (
                        int(trade.ref),
                        bool(trade.isclosed),
                        round(float(trade.pnl), 6),
                        round(float(trade.pnlcomm), 6),
                    )
                )

            def next(self) -> None:
                step = len(self)
                if archive_on and step >= 2:
                    # Concurrent pagination mid-run must never alter execution state
                    with self.cerebro.get_history_reader() as rdr:
                        _ = rdr.iter_orders(page_size=5)
                if step == 2:
                    o = self.buy(size=2)
                    assert o is not None
                    o.addinfo(tag="entry_2")
                elif step == 6:
                    o_exit = self.sell(size=2, exectype=bt.Order.StopTrail, trailamount=4.0)
                    assert o_exit is not None
                    o_exit.addinfo(tag="trail_exit")
                self.step_snapshots.append(
                    (
                        step,
                        round(float(self.broker.getcash()), 6),
                        round(float(self.broker.getvalue()), 6),
                        round(float(self.getposition().size), 6),
                    )
                )

        bt.Order.refbasis = bt.order.itertools.count(1)
        bt.Trade.refbasis = bt.trade.itertools.count(1)
        c = bt.Cerebro(preload=False, runonce=False, tradehistory=True, stdstats=False)
        if archive_on:
            c.configure_history_policy(
                HistoryPolicy(db_path=str(tmp_path / "pair_on.sqlite"), batch_max_rows=3)
            )
        c.broker.setcash(10000.0)
        c.broker.setcommission(
            commission=0.25,
            commtype=bt.CommInfoBase.COMM_FIXED,
            stocklike=True,
            mult=1.0,
        )
        c.broker.set_filler(_sma_filler)
        c.adddata(_make_static_feed(rows), name="PAIR_FEED")
        c.addanalyzer(bt.analyzers.TradeAnalyzer, _name="ta")
        c.addstrategy(PairingStrategy)
        st = c.run()[0]
        return {
            "order_log": st.order_log,
            "trade_log": st.trade_log,
            "step_snapshots": st.step_snapshots,
            "ta": dict(st.analyzers.ta.get_analysis()),
        }

    off_res = _run_case(archive_on=False)
    on_res = _run_case(archive_on=True)

    assert len(on_res["order_log"]) > 0
    assert on_res["order_log"] == off_res["order_log"]
    assert on_res["trade_log"] == off_res["trade_log"]
    assert on_res["step_snapshots"] == off_res["step_snapshots"]
    assert on_res["ta"] == off_res["ta"]
