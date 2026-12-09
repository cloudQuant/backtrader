"""SQLite WAL durable batch writer and 3-stage run_meta protocol (Iteration 52)."""

from __future__ import annotations

import collections
import datetime
import os
import sqlite3
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .errors import HistoryArchiveError, UnverifiableHistoryDatabaseError
from .schema import configure_sqlite_connection, initialize_archive_schema
from .types import (
    SCHEMA_VERSION,
    DataEventRecord,
    FillRecord,
    HistoryPolicy,
    OrderEventRecord,
    RunArchiveStatus,
    SettlementRecord,
    TradeHistoryRecord,
    TradeRecord,
)


def _utc_iso_now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


DeliveryDeltaTuple = Tuple[
    int,  # event_seq
    Optional[float],  # delivered_created_price
    Optional[float],  # delivered_pricelimit
    Optional[str],  # delivered_info_json
]


class HistoryArchiveWriter:  # pylint: disable=too-many-instance-attributes
    """Single-writer SQLite WAL persistence engine enforcing Transaction-0 INCOMPLETE."""

    _INSERT_ORDER_EVENT_SQL = """
        INSERT INTO order_events (
            run_id, event_seq, schema_version, strategy_id, instrument_id,
            order_ref, ordtype, ordtype_name, exectype, exectype_name,
            status, status_name, is_terminal, tradeid, position_side,
            offset_role, valid_dt, parent_ref, oco_leader_ref,
            transmit_flag, simulated_flag, histnotify_flag,
            created_dt, created_size, emitted_created_price, emitted_pricelimit,
            emitted_trailamount, emitted_trailpercent, emitted_info_json,
            delivered_created_price, delivered_pricelimit, delivered_info_json,
            executed_dt, executed_size, executed_remsize, executed_price,
            executed_value, executed_comm, executed_pnl, executed_margin,
            executed_psize, executed_pprice, event_dt, trading_day, reason
        ) VALUES (
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?,
            ?, ?, ?,
            ?, ?, ?, ?,
            ?, ?, ?,
            ?, ?, ?,
            ?, ?, ?, ?,
            ?, ?, ?, ?,
            ?, ?, ?, ?, ?
        )
    """

    _UPDATE_DELIVERED_SQL = """
        UPDATE order_events
        SET delivered_created_price = ?,
            delivered_pricelimit = ?,
            delivered_info_json = ?
        WHERE run_id = ? AND event_seq = ?
    """

    _INSERT_FILL_SQL = """
        INSERT INTO fills (
            run_id, event_seq, schema_version, order_ref, bit_seq,
            strategy_id, instrument_id, tradeid, position_side, offset_role,
            dt, trading_day, size, price,
            closed, closedvalue, closedcomm,
            opened, openedvalue, openedcomm,
            value, comm, pnl, psize, pprice
        ) VALUES (
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?,
            ?, ?, ?,
            ?, ?, ?,
            ?, ?, ?, ?, ?
        )
    """

    _INSERT_TRADE_SQL = """
        INSERT INTO trades (
            run_id, event_seq, schema_version, trade_instance_id, trade_ref,
            strategy_id, instrument_id, tradeid, position_side,
            status, status_name, is_long, justopened, isopen, isclosed,
            size, price, value, commission, pnl, pnlcomm,
            baropen, dtopen, barclose, dtclose, barlen, historyon,
            last_order_ref, last_bit_seq, last_fill_event_seq, closed_via_settlement
        ) VALUES (
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?
        )
    """

    _INSERT_TRADE_HISTORY_SQL = """
        INSERT INTO trade_history (
            run_id, event_seq, schema_version, trade_instance_id, trade_ref,
            step_seq, instrument_id, status, dt, barlen,
            size, price, value, pnl, pnlcomm, tz,
            order_ref, event_size, event_price, event_commission, fill_event_seq
        ) VALUES (
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?
        )
    """

    _INSERT_DATA_EVENT_SQL = """
        INSERT INTO data_events (
            run_id, event_seq, schema_version, instrument_id,
            from_state, to_state, at_dt, reason, never_activated, settlement_id
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """

    _INSERT_SETTLEMENT_SQL = """
        INSERT INTO settlements (
            run_id, event_seq, schema_version, settlement_id, instrument_id,
            at_dt, trading_day, underlying_price, strike, option_type, multiplier,
            settled_long_size, settled_short_size, payoff_per_unit,
            gross_cash_delta, settle_commission, net_cash_delta,
            released_margin, closed_trade_refs_json
        ) VALUES (
            ?, ?, ?, ?, ?,
            ?, ?, ?, ?, ?, ?,
            ?, ?, ?,
            ?, ?, ?,
            ?, ?
        )
    """

    def __init__(self, *, policy: HistoryPolicy, run_id: str) -> None:
        self.policy = policy
        self.run_id = run_id
        self.conn: Optional[sqlite3.Connection] = None
        self.status: RunArchiveStatus = RunArchiveStatus.INCOMPLETE
        self.last_committed_seq: int = 0
        self.pragma_snapshot: Dict[str, Any] = {}
        self.closed: bool = False
        self._status_cache: "collections.OrderedDict[int, int]" = collections.OrderedDict()
        self._status_cache_limit: int = 2048
        self.commit_count: int = 0

    def begin_transaction_zero(self) -> None:
        """Open WAL connection, initialize DDL, and atomically write Transaction-0 INCOMPLETE."""
        db_path = self.policy.db_path
        parent_dir = os.path.dirname(os.path.abspath(db_path))
        conn: Optional[sqlite3.Connection] = None
        try:
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            conn = sqlite3.connect(
                db_path,
                timeout=max(0.05, self.policy.sqlite_busy_timeout_ms / 1000.0),
                isolation_level=None,
            )
            conn.row_factory = sqlite3.Row
            self.pragma_snapshot = configure_sqlite_connection(
                conn, role="writer", policy=self.policy
            )
            initialize_archive_schema(conn)
            now_iso = _utc_iso_now()
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                INSERT INTO run_meta (
                    run_id, schema_version, status, last_committed_seq,
                    started_at, updated_at, error_summary
                ) VALUES (?, ?, 'INCOMPLETE', 0, ?, ?, '')
                """,
                (self.run_id, SCHEMA_VERSION, now_iso, now_iso),
            )
            conn.execute("COMMIT")
            self.conn = conn
            self.status = RunArchiveStatus.INCOMPLETE
            self.last_committed_seq = 0
        except BaseException as exc:
            self.status = RunArchiveStatus.UNVERIFIABLE_DB
            if conn is not None:
                try:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                except BaseException:  # pylint: disable=broad-exception-caught
                    pass
                try:
                    conn.close()
                except BaseException:  # pylint: disable=broad-exception-caught
                    pass
            self.conn = None
            self.closed = True
            raise UnverifiableHistoryDatabaseError(
                f"Failed Transaction-0 history archive initialization at {db_path!r}: {exc}"
            ) from exc

    def commit_batch(  # pylint: disable=too-many-arguments,too-many-locals,too-many-branches
        self,
        *,
        order_events: Sequence[OrderEventRecord],
        delivery_deltas: Sequence[DeliveryDeltaTuple],
        fills: Sequence[FillRecord],
        trades: Sequence[TradeRecord],
        trade_history: Sequence[TradeHistoryRecord],
        data_events: Sequence[DataEventRecord],
        settlements: Sequence[SettlementRecord],
        batch_max_seq: int,
        final_status: Optional[RunArchiveStatus] = None,
    ) -> int:
        """Atomically persist all buffered records and advance run_meta.last_committed_seq."""
        if self.conn is None or self.closed:
            raise HistoryArchiveError("HistoryArchiveWriter is closed")
        target_seq = max(self.last_committed_seq, int(batch_max_seq))
        has_work = bool(
            order_events
            or delivery_deltas
            or fills
            or trades
            or trade_history
            or data_events
            or settlements
            or final_status is not None
            or target_seq > self.last_committed_seq
        )
        if not has_work:
            return self.last_committed_seq

        conn = self.conn
        now_iso = _utc_iso_now()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if order_events:
                conn.executemany(
                    self._INSERT_ORDER_EVENT_SQL,
                    [self._order_event_to_row(ev) for ev in order_events],
                )
            if delivery_deltas:
                conn.executemany(
                    self._UPDATE_DELIVERED_SQL,
                    [
                        (d_px, d_plim, d_info, self.run_id, seq)
                        for seq, d_px, d_plim, d_info in delivery_deltas
                    ],
                )
            if fills:
                conn.executemany(
                    self._INSERT_FILL_SQL,
                    [self._fill_to_row(fl) for fl in fills],
                )
            if trades:
                conn.executemany(
                    self._INSERT_TRADE_SQL,
                    [self._trade_to_row(tr) for tr in trades],
                )
            if trade_history:
                conn.executemany(
                    self._INSERT_TRADE_HISTORY_SQL,
                    [self._trade_history_to_row(th) for th in trade_history],
                )
            if data_events:
                conn.executemany(
                    self._INSERT_DATA_EVENT_SQL,
                    [
                        (
                            de.run_id,
                            de.event_seq,
                            de.schema_version,
                            de.instrument_id,
                            de.from_state,
                            de.to_state,
                            de.at,
                            de.reason,
                            int(de.never_activated),
                            de.settlement_id,
                        )
                        for de in data_events
                    ],
                )
            if settlements:
                conn.executemany(
                    self._INSERT_SETTLEMENT_SQL,
                    [
                        (
                            st.run_id,
                            st.event_seq,
                            st.schema_version,
                            st.settlement_id,
                            st.instrument_id,
                            st.at,
                            st.trading_day,
                            st.underlying_price,
                            st.strike,
                            st.option_type,
                            st.multiplier,
                            st.settled_long_size,
                            st.settled_short_size,
                            st.payoff_per_unit,
                            st.gross_cash_delta,
                            st.settle_commission,
                            st.net_cash_delta,
                            st.released_margin,
                            st.closed_trade_refs_json,
                        )
                        for st in settlements
                    ],
                )
            if final_status is not None:
                conn.execute(
                    """
                    UPDATE run_meta
                    SET status = ?, last_committed_seq = ?, updated_at = ?
                    WHERE run_id = ?
                    """,
                    (final_status.value, target_seq, now_iso, self.run_id),
                )
            else:
                conn.execute(
                    """
                    UPDATE run_meta
                    SET last_committed_seq = ?, updated_at = ?
                    WHERE run_id = ?
                    """,
                    (target_seq, now_iso, self.run_id),
                )
            conn.execute("COMMIT")
        except sqlite3.Error as exc:
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise HistoryArchiveError(
                f"SQLite atomic batch commit failed at seq={target_seq}: {exc}"
            ) from exc

        self.last_committed_seq = target_seq
        self.commit_count += 1
        if final_status is not None:
            self.status = final_status
        for ev in order_events:
            self._cache_order_status(ev.order_ref, ev.status)
        return self.last_committed_seq

    def _cache_order_status(self, order_ref: int, status: int) -> None:
        ref = int(order_ref)
        self._status_cache[ref] = int(status)
        self._status_cache.move_to_end(ref)
        while len(self._status_cache) > self._status_cache_limit:
            self._status_cache.popitem(last=False)

    def query_latest_order_status(self, order_ref: int) -> Optional[int]:
        """O(1) LRU + O(log N) indexed SQLite lookup for archived order.status."""
        ref = int(order_ref)
        cached = self._status_cache.get(ref)
        if cached is not None:
            self._status_cache.move_to_end(ref)
            return cached
        if self.conn is None or self.closed:
            return None
        row = self.conn.execute(
            """
            SELECT status
            FROM order_events
            WHERE run_id = ? AND order_ref = ?
            ORDER BY event_seq DESC
            LIMIT 1
            """,
            (self.run_id, ref),
        ).fetchone()
        if row is None:
            return None
        st = int(row["status"])
        self._cache_order_status(ref, st)
        return st

    def fetch_spilled_events_microbatch(
        self, event_seqs: Sequence[int]
    ) -> List[Tuple[sqlite3.Row, List[sqlite3.Row]]]:
        """Fetch persisted order_events + fills for a <=512 micro-batch of spilled event_seqs."""
        if not event_seqs:
            return []
        if self.conn is None or self.closed:
            raise HistoryArchiveError("Cannot replay spilled notifications from closed writer")
        placeholders = ",".join("?" for _ in event_seqs)
        params: List[Any] = [self.run_id, *[int(s) for s in event_seqs]]
        ev_rows = self.conn.execute(
            f"""
            SELECT *
            FROM order_events
            WHERE run_id = ? AND event_seq IN ({placeholders})
            ORDER BY event_seq ASC
            """,  # nosec B608
            params,
        ).fetchall()
        fill_rows = self.conn.execute(
            f"""
            SELECT *
            FROM fills
            WHERE run_id = ? AND event_seq IN ({placeholders})
            ORDER BY event_seq ASC, bit_seq ASC
            """,  # nosec B608
            params,
        ).fetchall()
        fills_by_seq: Dict[int, List[sqlite3.Row]] = collections.defaultdict(list)
        for frow in fill_rows:
            fills_by_seq[int(frow["event_seq"])].append(frow)
        return [(erow, fills_by_seq.get(int(erow["event_seq"]), [])) for erow in ev_rows]

    def checkpoint_and_close(self) -> None:
        """Run TRUNCATE WAL checkpoint best-effort and deterministically close writer."""
        if self.closed:
            return
        self.closed = True
        conn = self.conn
        self.conn = None
        if conn is not None:
            try:
                conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            conn.close()

    def abort_and_close(self, exc: BaseException) -> None:
        """Close writer on failure without committing unverified batch or masking primary error."""
        if self.closed:
            return
        self.closed = True
        conn = self.conn
        self.conn = None
        if conn is None:
            return
        try:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
        except BaseException:  # pylint: disable=broad-exception-caught
            pass
        summary = f"{type(exc).__name__}: {str(exc)[:220]}"
        try:
            conn.execute("PRAGMA busy_timeout=25")
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                UPDATE run_meta
                SET error_summary = ?, updated_at = ?
                WHERE run_id = ? AND status = 'INCOMPLETE'
                """,
                (summary, _utc_iso_now(), self.run_id),
            )
            conn.execute("COMMIT")
        except BaseException:  # pylint: disable=broad-exception-caught
            try:
                if conn.in_transaction:
                    conn.execute("ROLLBACK")
            except BaseException:  # pylint: disable=broad-exception-caught
                pass
        finally:
            try:
                conn.close()
            except BaseException:  # pylint: disable=broad-exception-caught
                pass

    @staticmethod
    def _order_event_to_row(ev: OrderEventRecord) -> Tuple[Any, ...]:
        return (
            ev.run_id,
            ev.event_seq,
            ev.schema_version,
            ev.strategy_id,
            ev.instrument_id,
            ev.order_ref,
            ev.ordtype,
            ev.ordtype_name,
            ev.exectype,
            ev.exectype_name,
            ev.status,
            ev.status_name,
            int(ev.is_terminal),
            ev.tradeid,
            ev.position_side,
            ev.offset,
            ev.valid,
            ev.parent_ref,
            ev.oco_leader_ref,
            int(ev.transmit),
            int(ev.simulated),
            int(ev.histnotify),
            ev.created_dt,
            ev.created_size,
            ev.emitted_created_price,
            ev.emitted_pricelimit,
            ev.emitted_trailamount,
            ev.emitted_trailpercent,
            ev.emitted_info_json,
            ev.delivered_created_price,
            ev.delivered_pricelimit,
            ev.delivered_info_json,
            ev.executed_dt,
            ev.executed_size,
            ev.executed_remsize,
            ev.executed_price,
            ev.executed_value,
            ev.executed_comm,
            ev.executed_pnl,
            ev.executed_margin,
            ev.executed_psize,
            ev.executed_pprice,
            ev.event_dt,
            ev.trading_day,
            ev.reason,
        )

    @staticmethod
    def _fill_to_row(fl: FillRecord) -> Tuple[Any, ...]:
        return (
            fl.run_id,
            fl.event_seq,
            fl.schema_version,
            fl.order_ref,
            fl.bit_seq,
            fl.strategy_id,
            fl.instrument_id,
            fl.tradeid,
            fl.position_side,
            fl.offset,
            fl.dt,
            fl.trading_day,
            fl.size,
            fl.price,
            fl.closed,
            fl.closedvalue,
            fl.closedcomm,
            fl.opened,
            fl.openedvalue,
            fl.openedcomm,
            fl.value,
            fl.comm,
            fl.pnl,
            fl.psize,
            fl.pprice,
        )

    @staticmethod
    def _trade_to_row(tr: TradeRecord) -> Tuple[Any, ...]:
        return (
            tr.run_id,
            tr.event_seq,
            tr.schema_version,
            tr.trade_instance_id,
            tr.trade_ref,
            tr.strategy_id,
            tr.instrument_id,
            tr.tradeid,
            tr.position_side,
            tr.status,
            tr.status_name,
            int(tr.is_long),
            int(tr.justopened),
            int(tr.isopen),
            int(tr.isclosed),
            tr.size,
            tr.price,
            tr.value,
            tr.commission,
            tr.pnl,
            tr.pnlcomm,
            tr.baropen,
            tr.dtopen,
            tr.barclose,
            tr.dtclose,
            tr.barlen,
            int(tr.historyon),
            tr.last_order_ref,
            tr.last_bit_seq,
            tr.last_fill_event_seq,
            int(tr.closed_via_settlement),
        )

    @staticmethod
    def _trade_history_to_row(th: TradeHistoryRecord) -> Tuple[Any, ...]:
        return (
            th.run_id,
            th.event_seq,
            th.schema_version,
            th.trade_instance_id,
            th.trade_ref,
            th.step_seq,
            th.instrument_id,
            th.status,
            th.dt,
            th.barlen,
            th.size,
            th.price,
            th.value,
            th.pnl,
            th.pnlcomm,
            th.tz,
            th.order_ref,
            th.event_size,
            th.event_price,
            th.event_commission,
            th.fill_event_seq,
        )
