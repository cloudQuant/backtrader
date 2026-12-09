"""Standalone & cross-process read-only HistoryReader with snapshot_seq cursors (Iteration 52)."""

from __future__ import annotations

import collections
import os
import sqlite3
import sys
from typing import Any, Callable, Dict, Iterator, List, Optional, Sequence, Tuple, Union

from .errors import (
    HistoryArchiveError,
    HistoryCursorError,
    UnverifiableHistoryDatabaseError,
)
from .schema import (
    ConnectionRole,
    compute_filter_sha256,
    configure_sqlite_connection,
    decode_cursor_token,
    encode_cursor_token,
)
from .types import (
    CursorPage,
    DataEventRecord,
    FillRecord,
    HistoryPolicy,
    OrderEventRecord,
    OrderSnapshotRecord,
    RunArchiveStatus,
    RunMetaRecord,
    SettlementRecord,
    TradeHistoryRecord,
    TradeRecord,
)

_ORDER_STATUS_MAP: Dict[str, int] = {
    "CREATED": 0,
    "SUBMITTED": 1,
    "ACCEPTED": 2,
    "PARTIAL": 3,
    "COMPLETED": 4,
    "CANCELED": 5,
    "CANCELLED": 5,
    "EXPIRED": 6,
    "MARGIN": 7,
    "REJECTED": 8,
}

_TRADE_STATUS_MAP: Dict[str, int] = {
    "CREATED": 0,
    "OPEN": 1,
    "CLOSED": 2,
}


def _normalize_status_codes(
    raw: Optional[Union[int, str, Sequence[Union[int, str]]]],
    mapping: Dict[str, int],
) -> Optional[Tuple[int, ...]]:
    if raw is None:
        return None
    items: Sequence[Union[int, str]]
    if isinstance(raw, (int, str)):
        items = (raw,)
    else:
        items = tuple(raw)
    codes: List[int] = []
    for item in items:
        if isinstance(item, bool):
            raise ValueError("Status code cannot be bool")
        if isinstance(item, int):
            codes.append(int(item))
        elif isinstance(item, str):
            key = item.strip().upper()
            if key not in mapping:
                raise ValueError(f"Unknown status filter name: {item!r}")
            codes.append(mapping[key])
        else:
            raise TypeError(f"Unsupported status filter type: {type(item).__name__}")
    return tuple(sorted(set(codes)))


def _estimate_page_bytes(page: CursorPage[Any]) -> int:
    total = sys.getsizeof(page) + sys.getsizeof(page.items) + 128
    for item in page.items:
        total += sys.getsizeof(item) + 256
    return total


class _BoundedPageLRUCache:
    """LRU cache strictly bounded by byte budget (default <= 32 MiB)."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes = max(4096, int(max_bytes))
        self.current_bytes: int = 0
        self._store: "collections.OrderedDict[Tuple[Any, ...], Tuple[CursorPage[Any], int]]" = (
            collections.OrderedDict()
        )

    def get(self, key: Tuple[Any, ...]) -> Optional[CursorPage[Any]]:
        """Fetch cached CursorPage and refresh LRU order."""
        found = self._store.get(key)
        if found is None:
            return None
        self._store.move_to_end(key)
        return found[0]

    def put(self, key: Tuple[Any, ...], page: CursorPage[Any]) -> None:
        """Insert CursorPage while evicting oldest entries above max_bytes."""
        size_b = _estimate_page_bytes(page)
        if size_b > self.max_bytes:
            return
        old = self._store.pop(key, None)
        if old is not None:
            self.current_bytes -= old[1]
        while self._store and (self.current_bytes + size_b) > self.max_bytes:
            _ev_k, (_ev_p, ev_sz) = self._store.popitem(last=False)
            self.current_bytes -= ev_sz
        self._store[key] = (page, size_b)
        self.current_bytes += size_b

    def clear(self) -> None:
        """Drop all cached pages."""
        self._store.clear()
        self.current_bytes = 0


class HistoryReader:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """Cross-process read-only SQLite WAL archive reader with durable snapshot_seq cursors."""

    def __init__(
        self,
        db_path: str,
        *,
        run_id: Optional[str] = None,
        policy: Optional[HistoryPolicy] = None,
        role: ConnectionRole = "standalone_reader",
        inproc_flush_callback: Optional[Callable[[], None]] = None,
    ) -> None:
        if not isinstance(db_path, str) or not db_path.strip():
            raise UnverifiableHistoryDatabaseError("db_path must be a non-empty string")
        if not os.path.isfile(db_path):
            raise UnverifiableHistoryDatabaseError(
                f"History archive SQLite file does not exist: {db_path!r}"
            )
        self.db_path = db_path
        self.default_run_id = run_id
        self.policy = policy
        self.role: ConnectionRole = role
        self._inproc_flush_callback = inproc_flush_callback
        self.max_page_rows = policy.query_page_max_rows if policy is not None else 1000
        cache_budget = policy.query_cache_max_bytes if policy is not None else 32 * 1024 * 1024
        self._page_cache = _BoundedPageLRUCache(cache_budget)
        self.closed: bool = False

        conn: Optional[sqlite3.Connection] = None
        try:
            busy_s = max(0.05, (policy.sqlite_busy_timeout_ms / 1000.0) if policy else 5.0)
            conn = sqlite3.connect(db_path, timeout=busy_s)
            conn.row_factory = sqlite3.Row
            self.pragma_snapshot = configure_sqlite_connection(conn, role=role, policy=policy)
            tbl = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='run_meta'"
            ).fetchone()
            if tbl is None:
                raise UnverifiableHistoryDatabaseError(
                    f"Database {db_path!r} is missing mandatory run_meta table"
                )
            self.conn: sqlite3.Connection = conn
        except UnverifiableHistoryDatabaseError:
            if conn is not None:
                conn.close()
            raise
        except BaseException as exc:
            if conn is not None:
                try:
                    conn.close()
                except BaseException:  # pylint: disable=broad-exception-caught
                    pass
            raise UnverifiableHistoryDatabaseError(
                f"Unable to verify SQLite history database {db_path!r}: {exc}"
            ) from exc

    @property
    def cache_bytes_used(self) -> int:
        """Current Python-side LRU query cache memory footprint in bytes."""
        return self._page_cache.current_bytes

    def close(self) -> None:
        """Release read-only SQLite connection and clear Python page cache."""
        if self.closed:
            return
        self.closed = True
        self._page_cache.clear()
        self.conn.close()

    def __enter__(self) -> "HistoryReader":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _ensure_open(self) -> None:
        if self.closed:
            raise HistoryArchiveError("HistoryReader is closed")

    def _resolve_run_id(self, run_id: Optional[str]) -> str:
        eff = run_id if run_id is not None else self.default_run_id
        if eff:
            return str(eff)
        row = self.conn.execute(
            "SELECT run_id FROM run_meta ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        if row is None:
            raise HistoryArchiveError("No runs exist in run_meta")
        return str(row["run_id"])

    def _validate_page_size(self, page_size: int) -> int:
        size = int(page_size)
        if size < 1 or size > self.max_page_rows:
            raise ValueError(f"page_size ({size}) must be in [1, {self.max_page_rows}]")
        return size

    def get_run_meta(self, run_id: Optional[str] = None) -> RunMetaRecord:
        """Read durable run_meta row (non-blocking under WAL even during active write locks)."""
        self._ensure_open()
        eff_run_id = self._resolve_run_id(run_id)
        try:
            row = self.conn.execute(
                """
                SELECT schema_version, run_id, status, last_committed_seq,
                       started_at, updated_at, error_summary
                FROM run_meta
                WHERE run_id = ?
                """,
                (eff_run_id,),
            ).fetchone()
        except sqlite3.DatabaseError as exc:
            raise UnverifiableHistoryDatabaseError(
                f"Corrupted or unreadable run_meta in {self.db_path!r}: {exc}"
            ) from exc
        if row is None:
            raise HistoryArchiveError(f"run_id {eff_run_id!r} not found in run_meta")
        return RunMetaRecord(
            schema_version=int(row["schema_version"]),
            run_id=str(row["run_id"]),
            status=RunArchiveStatus(str(row["status"])),
            last_committed_seq=int(row["last_committed_seq"]),
            started_at=str(row["started_at"]),
            updated_at=str(row["updated_at"]),
            error_summary=str(row["error_summary"] or ""),
        )

    def _prepare_cursor_context(
        self,
        *,
        run_id: Optional[str],
        snapshot_seq: Optional[int],
        cursor: Optional[str],
        filter_payload: Dict[str, Any],
        default_sort_key: Tuple[Any, ...],
    ) -> Tuple[str, int, RunArchiveStatus, Tuple[Any, ...], str]:
        self._ensure_open()
        eff_run_id = self._resolve_run_id(run_id)
        filter_sha = compute_filter_sha256(filter_payload)

        if cursor is not None:
            cur_snap, last_key = decode_cursor_token(
                cursor,
                expected_run_id=eff_run_id,
                expected_filter_sha256=filter_sha,
            )
            if snapshot_seq is not None and int(snapshot_seq) != cur_snap:
                raise HistoryCursorError(
                    f"Explicit snapshot_seq={snapshot_seq} conflicts with cursor "
                    f"snapshot_seq={cur_snap}"
                )
            meta = self.get_run_meta(eff_run_id)
            if cur_snap > meta.last_committed_seq:
                raise HistoryCursorError(
                    f"Cursor snapshot_seq={cur_snap} exceeds durable "
                    f"last_committed_seq={meta.last_committed_seq}"
                )
            return eff_run_id, cur_snap, meta.status, last_key, filter_sha

        if snapshot_seq is None and self._inproc_flush_callback is not None:
            self._inproc_flush_callback()

        meta = self.get_run_meta(eff_run_id)
        if snapshot_seq is None:
            eff_snap = meta.last_committed_seq
        else:
            eff_snap = int(snapshot_seq)
            if eff_snap < 0 or eff_snap > meta.last_committed_seq:
                raise HistoryCursorError(
                    f"Requested snapshot_seq={eff_snap} is outside durable [0, "
                    f"{meta.last_committed_seq}]"
                )
        return eff_run_id, eff_snap, meta.status, default_sort_key, filter_sha

    def explain_query_plan(self, sql: str, params: Sequence[Any] = ()) -> Tuple[str, ...]:
        """Return SQLite EXPLAIN QUERY PLAN detail lines for index/sort verification."""
        self._ensure_open()
        rows = self.conn.execute(f"EXPLAIN QUERY PLAN {sql}", tuple(params)).fetchall()
        return tuple(str(r["detail"]) for r in rows)

    def get_order(
        self,
        run_id_or_ref: Union[str, int],
        order_ref: Optional[int] = None,
        *,
        snapshot_seq: Optional[int] = None,
    ) -> Optional[OrderSnapshotRecord]:
        """Return authoritative OrderSnapshotRecord at snapshot_seq."""
        self._ensure_open()
        if order_ref is None:
            if not isinstance(run_id_or_ref, int) or isinstance(run_id_or_ref, bool):
                raise TypeError("order_ref must be an integer when called with 1 positional arg")
            eff_run_id = self._resolve_run_id(None)
            eff_ref = int(run_id_or_ref)
        else:
            eff_run_id = self._resolve_run_id(str(run_id_or_ref))
            eff_ref = int(order_ref)

        if snapshot_seq is None and self._inproc_flush_callback is not None:
            self._inproc_flush_callback()
        meta = self.get_run_meta(eff_run_id)
        eff_snap = meta.last_committed_seq if snapshot_seq is None else int(snapshot_seq)
        if eff_snap < 0 or eff_snap > meta.last_committed_seq:
            raise HistoryCursorError(
                f"snapshot_seq={eff_snap} outside durable [0, {meta.last_committed_seq}]"
            )

        row = self.conn.execute(
            """
            SELECT *
            FROM order_events
            WHERE run_id = ? AND order_ref = ? AND event_seq <= ?
            ORDER BY event_seq DESC
            LIMIT 1
            """,
            (eff_run_id, eff_ref, eff_snap),
        ).fetchone()
        if row is None:
            return None
        return self._row_to_order_snapshot(row, snapshot_seq=eff_snap)

    def build_iter_orders_sql(
        self,
        *,
        eff_run_id: str,
        eff_snap: int,
        last_order_ref: int,
        instrument_id: Optional[str],
        status_codes: Optional[Tuple[int, ...]],
        dt_from: Optional[float],
        dt_to: Optional[float],
        limit_plus_one: int,
    ) -> Tuple[str, List[Any]]:
        """Construct zero-temp-sort indexed SQL for iter_orders (exposed for EXPLAIN QUERY PLAN)."""
        params: List[Any] = []
        if instrument_id is not None:
            cte_sql = """
                WITH latest_per_order AS (
                    SELECT order_ref, MAX(event_seq) AS max_seq
                    FROM order_events INDEXED BY idx_order_events_inst_ref_seq
                    WHERE run_id = ? AND instrument_id = ? AND order_ref > ? AND event_seq <= ?
                    GROUP BY order_ref
                    ORDER BY order_ref ASC
                )
            """
            params.extend([eff_run_id, str(instrument_id), int(last_order_ref), int(eff_snap)])
        else:
            cte_sql = """
                WITH latest_per_order AS (
                    SELECT order_ref, MAX(event_seq) AS max_seq
                    FROM order_events INDEXED BY idx_order_events_ref_seq
                    WHERE run_id = ? AND order_ref > ? AND event_seq <= ?
                    GROUP BY order_ref
                    ORDER BY order_ref ASC
                )
            """
            params.extend([eff_run_id, int(last_order_ref), int(eff_snap)])

        where_clauses = ["1=1"]
        params.append(eff_run_id)
        if status_codes is not None:
            placeholders = ",".join("?" for _ in status_codes)
            where_clauses.append(f"oe.status IN ({placeholders})")
            params.extend(status_codes)
        if dt_from is not None:
            where_clauses.append("oe.event_dt >= ?")
            params.append(float(dt_from))
        if dt_to is not None:
            where_clauses.append("oe.event_dt <= ?")
            params.append(float(dt_to))
        params.append(int(limit_plus_one))

        sql = cte_sql + f"""
            SELECT oe.*
            FROM latest_per_order lpo
            CROSS JOIN order_events oe
              ON oe.run_id = ? AND oe.event_seq = lpo.max_seq
            WHERE {" AND ".join(where_clauses)}
            LIMIT ?
            """  # nosec B608
        return sql, params

    def iter_orders(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        *,
        run_id: Optional[str] = None,
        instrument_id: Optional[str] = None,
        status: Optional[Union[int, str, Sequence[Union[int, str]]]] = None,
        dt_from: Optional[float] = None,
        dt_to: Optional[float] = None,
        snapshot_seq: Optional[int] = None,
        cursor: Optional[str] = None,
        page_size: int = 200,
    ) -> CursorPage[OrderSnapshotRecord]:
        """Paginate latest order snapshots within event_seq <= snapshot_seq before status filter."""
        eff_size = self._validate_page_size(page_size)
        status_codes = _normalize_status_codes(status, _ORDER_STATUS_MAP)
        filter_payload = {
            "q": "iter_orders",
            "instrument_id": instrument_id,
            "status": list(status_codes) if status_codes is not None else None,
            "dt_from": float(dt_from) if dt_from is not None else None,
            "dt_to": float(dt_to) if dt_to is not None else None,
        }
        eff_run_id, eff_snap, run_status, last_key, filter_sha = self._prepare_cursor_context(
            run_id=run_id,
            snapshot_seq=snapshot_seq,
            cursor=cursor,
            filter_payload=filter_payload,
            default_sort_key=(0,),
        )
        last_ref = int(last_key[0])
        cache_key = ("iter_orders", eff_run_id, eff_snap, last_ref, eff_size, filter_sha)
        cached = self._page_cache.get(cache_key)
        if cached is not None:
            return cached

        sql, params = self.build_iter_orders_sql(
            eff_run_id=eff_run_id,
            eff_snap=eff_snap,
            last_order_ref=last_ref,
            instrument_id=instrument_id,
            status_codes=status_codes,
            dt_from=dt_from,
            dt_to=dt_to,
            limit_plus_one=eff_size + 1,
        )
        rows = self.conn.execute(sql, params).fetchall()
        has_more = len(rows) > eff_size
        page_rows = rows[:eff_size]
        items = tuple(self._row_to_order_snapshot(r, snapshot_seq=eff_snap) for r in page_rows)
        next_cur = (
            encode_cursor_token(
                run_id=eff_run_id,
                snapshot_seq=eff_snap,
                last_sort_key=(items[-1].order_ref,),
                filter_sha256=filter_sha,
            )
            if has_more and items
            else None
        )
        page = CursorPage(
            items=items,
            next_cursor=next_cur,
            snapshot_seq=eff_snap,
            run_status=run_status,
        )
        self._page_cache.put(cache_key, page)
        return page

    def iter_order_events(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        *,
        run_id: Optional[str] = None,
        order_ref: Optional[int] = None,
        instrument_id: Optional[str] = None,
        status: Optional[Union[int, str, Sequence[Union[int, str]]]] = None,
        dt_from: Optional[float] = None,
        dt_to: Optional[float] = None,
        snapshot_seq: Optional[int] = None,
        cursor: Optional[str] = None,
        page_size: int = 200,
    ) -> CursorPage[OrderEventRecord]:
        """Paginate immutable order status transition events in causal event_seq order."""
        eff_size = self._validate_page_size(page_size)
        status_codes = _normalize_status_codes(status, _ORDER_STATUS_MAP)
        filter_payload = {
            "q": "iter_order_events",
            "order_ref": int(order_ref) if order_ref is not None else None,
            "instrument_id": instrument_id,
            "status": list(status_codes) if status_codes is not None else None,
            "dt_from": float(dt_from) if dt_from is not None else None,
            "dt_to": float(dt_to) if dt_to is not None else None,
        }
        eff_run_id, eff_snap, run_status, last_key, filter_sha = self._prepare_cursor_context(
            run_id=run_id,
            snapshot_seq=snapshot_seq,
            cursor=cursor,
            filter_payload=filter_payload,
            default_sort_key=(0,),
        )
        last_seq = int(last_key[0])
        cache_key = ("iter_order_events", eff_run_id, eff_snap, last_seq, eff_size, filter_sha)
        cached = self._page_cache.get(cache_key)
        if cached is not None:
            return cached

        where = ["run_id = ?", "event_seq > ?", "event_seq <= ?"]
        params: List[Any] = [eff_run_id, last_seq, eff_snap]
        if order_ref is not None:
            where.append("order_ref = ?")
            params.append(int(order_ref))
        if instrument_id is not None:
            where.append("instrument_id = ?")
            params.append(str(instrument_id))
        if status_codes is not None:
            placeholders = ",".join("?" for _ in status_codes)
            where.append(f"status IN ({placeholders})")
            params.extend(status_codes)
        if dt_from is not None:
            where.append("event_dt >= ?")
            params.append(float(dt_from))
        if dt_to is not None:
            where.append("event_dt <= ?")
            params.append(float(dt_to))
        params.append(eff_size + 1)

        sql = f"""
            SELECT *
            FROM order_events
            WHERE {" AND ".join(where)}
            ORDER BY event_seq ASC
            LIMIT ?
        """  # nosec B608
        rows = self.conn.execute(sql, params).fetchall()
        has_more = len(rows) > eff_size
        items = tuple(self._row_to_order_event(r) for r in rows[:eff_size])
        next_cur = (
            encode_cursor_token(
                run_id=eff_run_id,
                snapshot_seq=eff_snap,
                last_sort_key=(items[-1].event_seq,),
                filter_sha256=filter_sha,
            )
            if has_more and items
            else None
        )
        page = CursorPage(
            items=items,
            next_cursor=next_cur,
            snapshot_seq=eff_snap,
            run_status=run_status,
        )
        self._page_cache.put(cache_key, page)
        return page

    def iter_fills(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        *,
        run_id: Optional[str] = None,
        order_ref: Optional[int] = None,
        instrument_id: Optional[str] = None,
        dt_from: Optional[float] = None,
        dt_to: Optional[float] = None,
        snapshot_seq: Optional[int] = None,
        cursor: Optional[str] = None,
        page_size: int = 200,
    ) -> CursorPage[FillRecord]:
        """Paginate immutable execution bit fills in (event_seq, bit_seq) order."""
        eff_size = self._validate_page_size(page_size)
        filter_payload = {
            "q": "iter_fills",
            "order_ref": int(order_ref) if order_ref is not None else None,
            "instrument_id": instrument_id,
            "dt_from": float(dt_from) if dt_from is not None else None,
            "dt_to": float(dt_to) if dt_to is not None else None,
        }
        eff_run_id, eff_snap, run_status, last_key, filter_sha = self._prepare_cursor_context(
            run_id=run_id,
            snapshot_seq=snapshot_seq,
            cursor=cursor,
            filter_payload=filter_payload,
            default_sort_key=(0, -1),
        )
        last_ev_seq, last_bit_seq = int(last_key[0]), int(last_key[1])
        cache_key = (
            "iter_fills",
            eff_run_id,
            eff_snap,
            last_ev_seq,
            last_bit_seq,
            eff_size,
            filter_sha,
        )
        cached = self._page_cache.get(cache_key)
        if cached is not None:
            return cached

        where = [
            "run_id = ?",
            "(event_seq > ? OR (event_seq = ? AND bit_seq > ?))",
            "event_seq <= ?",
        ]
        params: List[Any] = [eff_run_id, last_ev_seq, last_ev_seq, last_bit_seq, eff_snap]
        if order_ref is not None:
            where.append("order_ref = ?")
            params.append(int(order_ref))
        if instrument_id is not None:
            where.append("instrument_id = ?")
            params.append(str(instrument_id))
        if dt_from is not None:
            where.append("dt >= ?")
            params.append(float(dt_from))
        if dt_to is not None:
            where.append("dt <= ?")
            params.append(float(dt_to))
        params.append(eff_size + 1)

        sql = f"""
            SELECT *
            FROM fills
            WHERE {" AND ".join(where)}
            ORDER BY event_seq ASC, bit_seq ASC
            LIMIT ?
        """  # nosec B608
        rows = self.conn.execute(sql, params).fetchall()
        has_more = len(rows) > eff_size
        items = tuple(self._row_to_fill(r) for r in rows[:eff_size])
        next_cur = (
            encode_cursor_token(
                run_id=eff_run_id,
                snapshot_seq=eff_snap,
                last_sort_key=(items[-1].event_seq, items[-1].bit_seq),
                filter_sha256=filter_sha,
            )
            if has_more and items
            else None
        )
        page = CursorPage(
            items=items,
            next_cursor=next_cur,
            snapshot_seq=eff_snap,
            run_status=run_status,
        )
        self._page_cache.put(cache_key, page)
        return page

    def iter_trades(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        *,
        run_id: Optional[str] = None,
        instrument_id: Optional[str] = None,
        status: Optional[Union[int, str, Sequence[Union[int, str]]]] = None,
        include_transitions: bool = False,
        snapshot_seq: Optional[int] = None,
        cursor: Optional[str] = None,
        page_size: int = 200,
    ) -> CursorPage[TradeRecord]:
        """Paginate Trade snapshots (latest per trade_instance_id or all transitions)."""
        eff_size = self._validate_page_size(page_size)
        status_codes = _normalize_status_codes(status, _TRADE_STATUS_MAP)
        filter_payload = {
            "q": "iter_trades",
            "instrument_id": instrument_id,
            "status": list(status_codes) if status_codes is not None else None,
            "include_transitions": bool(include_transitions),
        }
        default_key: Tuple[Any, ...] = (0,) if include_transitions else ("",)
        eff_run_id, eff_snap, run_status, last_key, filter_sha = self._prepare_cursor_context(
            run_id=run_id,
            snapshot_seq=snapshot_seq,
            cursor=cursor,
            filter_payload=filter_payload,
            default_sort_key=default_key,
        )
        cache_key = ("iter_trades", eff_run_id, eff_snap, last_key, eff_size, filter_sha)
        cached = self._page_cache.get(cache_key)
        if cached is not None:
            return cached

        if include_transitions:
            last_seq = int(last_key[0])
            where = ["run_id = ?", "event_seq > ?", "event_seq <= ?"]
            params: List[Any] = [eff_run_id, last_seq, eff_snap]
            if instrument_id is not None:
                where.append("instrument_id = ?")
                params.append(str(instrument_id))
            if status_codes is not None:
                placeholders = ",".join("?" for _ in status_codes)
                where.append(f"status IN ({placeholders})")
                params.extend(status_codes)
            params.append(eff_size + 1)
            sql = f"""
                SELECT *
                FROM trades
                WHERE {" AND ".join(where)}
                ORDER BY event_seq ASC
                LIMIT ?
            """  # nosec B608
            rows = self.conn.execute(sql, params).fetchall()
            has_more = len(rows) > eff_size
            items = tuple(self._row_to_trade(r) for r in rows[:eff_size])
            next_cur = (
                encode_cursor_token(
                    run_id=eff_run_id,
                    snapshot_seq=eff_snap,
                    last_sort_key=(items[-1].event_seq,),
                    filter_sha256=filter_sha,
                )
                if has_more and items
                else None
            )
        else:
            last_inst_id = str(last_key[0])
            params = [eff_run_id, last_inst_id, eff_snap, eff_run_id]
            where_outer = ["1=1"]
            if instrument_id is not None:
                where_outer.append("tr.instrument_id = ?")
                params.append(str(instrument_id))
            if status_codes is not None:
                placeholders = ",".join("?" for _ in status_codes)
                where_outer.append(f"tr.status IN ({placeholders})")
                params.extend(status_codes)
            params.append(eff_size + 1)
            sql = f"""
                WITH latest_per_trade AS (
                    SELECT trade_instance_id, MAX(event_seq) AS max_seq
                    FROM trades INDEXED BY idx_trades_instance_seq
                    WHERE run_id = ? AND trade_instance_id > ? AND event_seq <= ?
                    GROUP BY trade_instance_id
                    ORDER BY trade_instance_id ASC
                )
                SELECT tr.*
                FROM latest_per_trade lpt
                CROSS JOIN trades tr
                  ON tr.run_id = ? AND tr.event_seq = lpt.max_seq
                WHERE {" AND ".join(where_outer)}
                LIMIT ?
            """  # nosec B608
            rows = self.conn.execute(sql, params).fetchall()
            has_more = len(rows) > eff_size
            items = tuple(self._row_to_trade(r) for r in rows[:eff_size])
            next_cur = (
                encode_cursor_token(
                    run_id=eff_run_id,
                    snapshot_seq=eff_snap,
                    last_sort_key=(items[-1].trade_instance_id,),
                    filter_sha256=filter_sha,
                )
                if has_more and items
                else None
            )

        page = CursorPage(
            items=items,
            next_cursor=next_cur,
            snapshot_seq=eff_snap,
            run_status=run_status,
        )
        self._page_cache.put(cache_key, page)
        return page

    def iter_trade_history(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        *,
        run_id: Optional[str] = None,
        trade_ref: Optional[int] = None,
        trade_instance_id: Optional[str] = None,
        instrument_id: Optional[str] = None,
        snapshot_seq: Optional[int] = None,
        cursor: Optional[str] = None,
        page_size: int = 200,
    ) -> CursorPage[TradeHistoryRecord]:
        """Paginate TradeHistory step records in causal event_seq order."""
        eff_size = self._validate_page_size(page_size)
        filter_payload = {
            "q": "iter_trade_history",
            "trade_ref": int(trade_ref) if trade_ref is not None else None,
            "trade_instance_id": trade_instance_id,
            "instrument_id": instrument_id,
        }
        eff_run_id, eff_snap, run_status, last_key, filter_sha = self._prepare_cursor_context(
            run_id=run_id,
            snapshot_seq=snapshot_seq,
            cursor=cursor,
            filter_payload=filter_payload,
            default_sort_key=(0,),
        )
        last_seq = int(last_key[0])
        cache_key = ("iter_trade_history", eff_run_id, eff_snap, last_seq, eff_size, filter_sha)
        cached = self._page_cache.get(cache_key)
        if cached is not None:
            return cached

        where = ["run_id = ?", "event_seq > ?", "event_seq <= ?"]
        params: List[Any] = [eff_run_id, last_seq, eff_snap]
        if trade_ref is not None:
            where.append("trade_ref = ?")
            params.append(int(trade_ref))
        if trade_instance_id is not None:
            where.append("trade_instance_id = ?")
            params.append(str(trade_instance_id))
        if instrument_id is not None:
            where.append("instrument_id = ?")
            params.append(str(instrument_id))
        params.append(eff_size + 1)

        sql = f"""
            SELECT *
            FROM trade_history
            WHERE {" AND ".join(where)}
            ORDER BY event_seq ASC
            LIMIT ?
        """  # nosec B608
        rows = self.conn.execute(sql, params).fetchall()
        has_more = len(rows) > eff_size
        items = tuple(self._row_to_trade_history(r) for r in rows[:eff_size])
        next_cur = (
            encode_cursor_token(
                run_id=eff_run_id,
                snapshot_seq=eff_snap,
                last_sort_key=(items[-1].event_seq,),
                filter_sha256=filter_sha,
            )
            if has_more and items
            else None
        )
        page = CursorPage(
            items=items,
            next_cursor=next_cur,
            snapshot_seq=eff_snap,
            run_status=run_status,
        )
        self._page_cache.put(cache_key, page)
        return page

    def iter_data_events(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        *,
        run_id: Optional[str] = None,
        instrument_id: Optional[str] = None,
        to_state: Optional[str] = None,
        snapshot_seq: Optional[int] = None,
        cursor: Optional[str] = None,
        page_size: int = 200,
    ) -> CursorPage[DataEventRecord]:
        """Paginate dynamic DataLifecycleEvent transitions."""
        eff_size = self._validate_page_size(page_size)
        filter_payload = {
            "q": "iter_data_events",
            "instrument_id": instrument_id,
            "to_state": to_state,
        }
        eff_run_id, eff_snap, run_status, last_key, filter_sha = self._prepare_cursor_context(
            run_id=run_id,
            snapshot_seq=snapshot_seq,
            cursor=cursor,
            filter_payload=filter_payload,
            default_sort_key=(0,),
        )
        last_seq = int(last_key[0])
        where = ["run_id = ?", "event_seq > ?", "event_seq <= ?"]
        params: List[Any] = [eff_run_id, last_seq, eff_snap]
        if instrument_id is not None:
            where.append("instrument_id = ?")
            params.append(str(instrument_id))
        if to_state is not None:
            where.append("to_state = ?")
            params.append(str(to_state))
        params.append(eff_size + 1)

        rows = self.conn.execute(
            f"""
            SELECT *
            FROM data_events
            WHERE {" AND ".join(where)}
            ORDER BY event_seq ASC
            LIMIT ?
            """,  # nosec B608
            params,
        ).fetchall()
        has_more = len(rows) > eff_size
        items = tuple(
            DataEventRecord(
                schema_version=int(r["schema_version"]),
                run_id=str(r["run_id"]),
                event_seq=int(r["event_seq"]),
                instrument_id=str(r["instrument_id"]),
                from_state=str(r["from_state"]),
                to_state=str(r["to_state"]),
                at=float(r["at_dt"]),
                reason=str(r["reason"]),
                never_activated=bool(r["never_activated"]),
                settlement_id=str(r["settlement_id"] or ""),
            )
            for r in rows[:eff_size]
        )
        next_cur = (
            encode_cursor_token(
                run_id=eff_run_id,
                snapshot_seq=eff_snap,
                last_sort_key=(items[-1].event_seq,),
                filter_sha256=filter_sha,
            )
            if has_more and items
            else None
        )
        return CursorPage(
            items=items,
            next_cursor=next_cur,
            snapshot_seq=eff_snap,
            run_status=run_status,
        )

    def iter_settlements(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        *,
        run_id: Optional[str] = None,
        instrument_id: Optional[str] = None,
        snapshot_seq: Optional[int] = None,
        cursor: Optional[str] = None,
        page_size: int = 200,
    ) -> CursorPage[SettlementRecord]:
        """Paginate cash settlement ledger rows."""
        eff_size = self._validate_page_size(page_size)
        filter_payload = {"q": "iter_settlements", "instrument_id": instrument_id}
        eff_run_id, eff_snap, run_status, last_key, filter_sha = self._prepare_cursor_context(
            run_id=run_id,
            snapshot_seq=snapshot_seq,
            cursor=cursor,
            filter_payload=filter_payload,
            default_sort_key=(0,),
        )
        last_seq = int(last_key[0])
        where = ["run_id = ?", "event_seq > ?", "event_seq <= ?"]
        params: List[Any] = [eff_run_id, last_seq, eff_snap]
        if instrument_id is not None:
            where.append("instrument_id = ?")
            params.append(str(instrument_id))
        params.append(eff_size + 1)

        rows = self.conn.execute(
            f"""
            SELECT *
            FROM settlements
            WHERE {" AND ".join(where)}
            ORDER BY event_seq ASC
            LIMIT ?
            """,  # nosec B608
            params,
        ).fetchall()
        has_more = len(rows) > eff_size
        items = tuple(
            SettlementRecord(
                schema_version=int(r["schema_version"]),
                run_id=str(r["run_id"]),
                event_seq=int(r["event_seq"]),
                settlement_id=str(r["settlement_id"]),
                instrument_id=str(r["instrument_id"]),
                at=float(r["at_dt"]),
                trading_day=str(r["trading_day"]),
                underlying_price=float(r["underlying_price"]),
                strike=float(r["strike"]),
                option_type=str(r["option_type"]),
                multiplier=float(r["multiplier"]),
                settled_long_size=float(r["settled_long_size"]),
                settled_short_size=float(r["settled_short_size"]),
                payoff_per_unit=float(r["payoff_per_unit"]),
                gross_cash_delta=float(r["gross_cash_delta"]),
                settle_commission=float(r["settle_commission"]),
                net_cash_delta=float(r["net_cash_delta"]),
                released_margin=float(r["released_margin"]),
                closed_trade_refs_json=str(r["closed_trade_refs_json"]),
            )
            for r in rows[:eff_size]
        )
        next_cur = (
            encode_cursor_token(
                run_id=eff_run_id,
                snapshot_seq=eff_snap,
                last_sort_key=(items[-1].event_seq,),
                filter_sha256=filter_sha,
            )
            if has_more and items
            else None
        )
        return CursorPage(
            items=items,
            next_cursor=next_cur,
            snapshot_seq=eff_snap,
            run_status=run_status,
        )

    def stream_orders(
        self, *, page_size: int = 1000, **kwargs: Any
    ) -> Iterator[OrderSnapshotRecord]:
        """Bounded-memory streaming iterator over all matching OrderSnapshotRecords."""
        cur: Optional[str] = None
        while True:
            page = self.iter_orders(cursor=cur, page_size=page_size, **kwargs)
            yield from page.items
            if page.next_cursor is None:
                break
            cur = page.next_cursor

    def stream_order_events(
        self, *, page_size: int = 1000, **kwargs: Any
    ) -> Iterator[OrderEventRecord]:
        """Bounded-memory streaming iterator over all matching OrderEventRecords."""
        cur: Optional[str] = None
        while True:
            page = self.iter_order_events(cursor=cur, page_size=page_size, **kwargs)
            yield from page.items
            if page.next_cursor is None:
                break
            cur = page.next_cursor

    def stream_fills(self, *, page_size: int = 1000, **kwargs: Any) -> Iterator[FillRecord]:
        """Bounded-memory streaming iterator over all matching FillRecords."""
        cur: Optional[str] = None
        while True:
            page = self.iter_fills(cursor=cur, page_size=page_size, **kwargs)
            yield from page.items
            if page.next_cursor is None:
                break
            cur = page.next_cursor

    def stream_trades(self, *, page_size: int = 1000, **kwargs: Any) -> Iterator[TradeRecord]:
        """Bounded-memory streaming iterator over all matching TradeRecords."""
        cur: Optional[str] = None
        while True:
            page = self.iter_trades(cursor=cur, page_size=page_size, **kwargs)
            yield from page.items
            if page.next_cursor is None:
                break
            cur = page.next_cursor

    def stream_trade_history(
        self, *, page_size: int = 1000, **kwargs: Any
    ) -> Iterator[TradeHistoryRecord]:
        """Bounded-memory streaming iterator over all matching TradeHistoryRecords."""
        cur: Optional[str] = None
        while True:
            page = self.iter_trade_history(cursor=cur, page_size=page_size, **kwargs)
            yield from page.items
            if page.next_cursor is None:
                break
            cur = page.next_cursor

    @staticmethod
    def _row_to_order_snapshot(row: sqlite3.Row, *, snapshot_seq: int) -> OrderSnapshotRecord:
        return OrderSnapshotRecord(
            run_id=str(row["run_id"]),
            snapshot_seq=int(snapshot_seq),
            last_event_seq=int(row["event_seq"]),
            strategy_id=int(row["strategy_id"]),
            instrument_id=str(row["instrument_id"]),
            order_ref=int(row["order_ref"]),
            ordtype=int(row["ordtype"]),
            ordtype_name=str(row["ordtype_name"]),
            exectype=int(row["exectype"]),
            exectype_name=str(row["exectype_name"]),
            status=int(row["status"]),
            status_name=str(row["status_name"]),
            is_terminal=bool(row["is_terminal"]),
            tradeid=int(row["tradeid"]),
            position_side=str(row["position_side"]),
            offset=str(row["offset_role"]),
            valid=float(row["valid_dt"]) if row["valid_dt"] is not None else None,
            parent_ref=int(row["parent_ref"]) if row["parent_ref"] is not None else None,
            oco_leader_ref=(
                int(row["oco_leader_ref"]) if row["oco_leader_ref"] is not None else None
            ),
            created_dt=float(row["created_dt"]),
            created_size=float(row["created_size"]),
            emitted_created_price=(
                float(row["emitted_created_price"])
                if row["emitted_created_price"] is not None
                else None
            ),
            emitted_pricelimit=(
                float(row["emitted_pricelimit"]) if row["emitted_pricelimit"] is not None else None
            ),
            emitted_info_json=str(row["emitted_info_json"]),
            delivered_created_price=(
                float(row["delivered_created_price"])
                if row["delivered_created_price"] is not None
                else None
            ),
            delivered_pricelimit=(
                float(row["delivered_pricelimit"])
                if row["delivered_pricelimit"] is not None
                else None
            ),
            delivered_info_json=(
                str(row["delivered_info_json"]) if row["delivered_info_json"] is not None else None
            ),
            executed_dt=float(row["executed_dt"]),
            executed_size=float(row["executed_size"]),
            executed_remsize=float(row["executed_remsize"]),
            executed_price=float(row["executed_price"]),
            executed_value=float(row["executed_value"]),
            executed_comm=float(row["executed_comm"]),
            executed_pnl=float(row["executed_pnl"]),
            executed_psize=float(row["executed_psize"]),
            executed_pprice=float(row["executed_pprice"]),
            event_dt=float(row["event_dt"]),
            trading_day=str(row["trading_day"]),
            reason=str(row["reason"] or ""),
        )

    @staticmethod
    def _row_to_order_event(row: sqlite3.Row) -> OrderEventRecord:
        return OrderEventRecord(
            schema_version=int(row["schema_version"]),
            run_id=str(row["run_id"]),
            event_seq=int(row["event_seq"]),
            strategy_id=int(row["strategy_id"]),
            instrument_id=str(row["instrument_id"]),
            order_ref=int(row["order_ref"]),
            ordtype=int(row["ordtype"]),
            ordtype_name=str(row["ordtype_name"]),
            exectype=int(row["exectype"]),
            exectype_name=str(row["exectype_name"]),
            status=int(row["status"]),
            status_name=str(row["status_name"]),
            is_terminal=bool(row["is_terminal"]),
            tradeid=int(row["tradeid"]),
            position_side=str(row["position_side"]),
            offset=str(row["offset_role"]),
            valid=float(row["valid_dt"]) if row["valid_dt"] is not None else None,
            parent_ref=int(row["parent_ref"]) if row["parent_ref"] is not None else None,
            oco_leader_ref=(
                int(row["oco_leader_ref"]) if row["oco_leader_ref"] is not None else None
            ),
            transmit=bool(row["transmit_flag"]),
            simulated=bool(row["simulated_flag"]),
            histnotify=bool(row["histnotify_flag"]),
            created_dt=float(row["created_dt"]),
            created_size=float(row["created_size"]),
            emitted_created_price=(
                float(row["emitted_created_price"])
                if row["emitted_created_price"] is not None
                else None
            ),
            emitted_pricelimit=(
                float(row["emitted_pricelimit"]) if row["emitted_pricelimit"] is not None else None
            ),
            emitted_trailamount=(
                float(row["emitted_trailamount"])
                if row["emitted_trailamount"] is not None
                else None
            ),
            emitted_trailpercent=(
                float(row["emitted_trailpercent"])
                if row["emitted_trailpercent"] is not None
                else None
            ),
            emitted_info_json=str(row["emitted_info_json"]),
            delivered_created_price=(
                float(row["delivered_created_price"])
                if row["delivered_created_price"] is not None
                else None
            ),
            delivered_pricelimit=(
                float(row["delivered_pricelimit"])
                if row["delivered_pricelimit"] is not None
                else None
            ),
            delivered_info_json=(
                str(row["delivered_info_json"]) if row["delivered_info_json"] is not None else None
            ),
            executed_dt=float(row["executed_dt"]),
            executed_size=float(row["executed_size"]),
            executed_remsize=float(row["executed_remsize"]),
            executed_price=float(row["executed_price"]),
            executed_value=float(row["executed_value"]),
            executed_comm=float(row["executed_comm"]),
            executed_pnl=float(row["executed_pnl"]),
            executed_margin=(
                float(row["executed_margin"]) if row["executed_margin"] is not None else None
            ),
            executed_psize=float(row["executed_psize"]),
            executed_pprice=float(row["executed_pprice"]),
            event_dt=float(row["event_dt"]),
            trading_day=str(row["trading_day"]),
            reason=str(row["reason"] or ""),
        )

    @staticmethod
    def _row_to_fill(row: sqlite3.Row) -> FillRecord:
        return FillRecord(
            schema_version=int(row["schema_version"]),
            run_id=str(row["run_id"]),
            event_seq=int(row["event_seq"]),
            order_ref=int(row["order_ref"]),
            bit_seq=int(row["bit_seq"]),
            strategy_id=int(row["strategy_id"]),
            instrument_id=str(row["instrument_id"]),
            tradeid=int(row["tradeid"]),
            position_side=str(row["position_side"]),
            offset=str(row["offset_role"]),
            dt=float(row["dt"]),
            trading_day=str(row["trading_day"]),
            size=float(row["size"]),
            price=float(row["price"]),
            closed=float(row["closed"]),
            closedvalue=float(row["closedvalue"]),
            closedcomm=float(row["closedcomm"]),
            opened=float(row["opened"]),
            openedvalue=float(row["openedvalue"]),
            openedcomm=float(row["openedcomm"]),
            value=float(row["value"]),
            comm=float(row["comm"]),
            pnl=float(row["pnl"]),
            psize=float(row["psize"]),
            pprice=float(row["pprice"]),
        )

    @staticmethod
    def _row_to_trade(row: sqlite3.Row) -> TradeRecord:
        return TradeRecord(
            schema_version=int(row["schema_version"]),
            run_id=str(row["run_id"]),
            event_seq=int(row["event_seq"]),
            trade_instance_id=str(row["trade_instance_id"]),
            trade_ref=int(row["trade_ref"]),
            strategy_id=int(row["strategy_id"]),
            instrument_id=str(row["instrument_id"]),
            tradeid=str(row["tradeid"]),
            position_side=str(row["position_side"]),
            status=int(row["status"]),
            status_name=str(row["status_name"]),
            is_long=bool(row["is_long"]),
            justopened=bool(row["justopened"]),
            isopen=bool(row["isopen"]),
            isclosed=bool(row["isclosed"]),
            size=float(row["size"]),
            price=float(row["price"]),
            value=float(row["value"]),
            commission=float(row["commission"]),
            pnl=float(row["pnl"]),
            pnlcomm=float(row["pnlcomm"]),
            baropen=int(row["baropen"]),
            dtopen=float(row["dtopen"]),
            barclose=int(row["barclose"]),
            dtclose=float(row["dtclose"]),
            barlen=int(row["barlen"]),
            historyon=bool(row["historyon"]),
            last_order_ref=(
                int(row["last_order_ref"]) if row["last_order_ref"] is not None else None
            ),
            last_bit_seq=int(row["last_bit_seq"]) if row["last_bit_seq"] is not None else None,
            last_fill_event_seq=(
                int(row["last_fill_event_seq"]) if row["last_fill_event_seq"] is not None else None
            ),
            closed_via_settlement=bool(row["closed_via_settlement"]),
        )

    @staticmethod
    def _row_to_trade_history(row: sqlite3.Row) -> TradeHistoryRecord:
        return TradeHistoryRecord(
            schema_version=int(row["schema_version"]),
            run_id=str(row["run_id"]),
            event_seq=int(row["event_seq"]),
            trade_instance_id=str(row["trade_instance_id"]),
            trade_ref=int(row["trade_ref"]),
            step_seq=int(row["step_seq"]),
            instrument_id=str(row["instrument_id"]),
            status=int(row["status"]),
            dt=float(row["dt"]),
            barlen=int(row["barlen"]),
            size=float(row["size"]),
            price=float(row["price"]),
            value=float(row["value"]),
            pnl=float(row["pnl"]),
            pnlcomm=float(row["pnlcomm"]),
            tz=str(row["tz"]),
            order_ref=int(row["order_ref"]) if row["order_ref"] is not None else None,
            event_size=float(row["event_size"]),
            event_price=float(row["event_price"]),
            event_commission=float(row["event_commission"]),
            fill_event_seq=(
                int(row["fill_event_seq"]) if row["fill_event_seq"] is not None else None
            ),
        )
