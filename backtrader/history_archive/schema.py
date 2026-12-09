"""SQLite WAL connection PRAGMAs, DDL schema, and canonical typed JSON codec (Iteration 52)."""

from __future__ import annotations

import datetime
import decimal
import hashlib
import json
import math
import sqlite3
from collections.abc import Mapping
from typing import Any, Dict, Literal, Optional, Tuple

from .errors import HistoryCursorError
from .types import SCHEMA_VERSION, HistoryPolicy

ConnectionRole = Literal["writer", "inproc_reader", "standalone_reader"]

INIT_DDL_STATEMENTS: Tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS run_meta (
        run_id TEXT PRIMARY KEY,
        schema_version INTEGER NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('INCOMPLETE', 'COMPLETED', 'STOPPED')),
        last_committed_seq INTEGER NOT NULL DEFAULT 0,
        started_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        error_summary TEXT NOT NULL DEFAULT ''
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS order_events (
        run_id TEXT NOT NULL,
        event_seq INTEGER NOT NULL,
        schema_version INTEGER NOT NULL,
        strategy_id INTEGER NOT NULL,
        instrument_id TEXT NOT NULL,
        order_ref INTEGER NOT NULL,
        ordtype INTEGER NOT NULL,
        ordtype_name TEXT NOT NULL,
        exectype INTEGER NOT NULL,
        exectype_name TEXT NOT NULL,
        status INTEGER NOT NULL,
        status_name TEXT NOT NULL,
        is_terminal INTEGER NOT NULL,
        tradeid INTEGER NOT NULL,
        position_side TEXT NOT NULL,
        offset_role TEXT NOT NULL,
        valid_dt REAL,
        parent_ref INTEGER,
        oco_leader_ref INTEGER,
        transmit_flag INTEGER NOT NULL,
        simulated_flag INTEGER NOT NULL,
        histnotify_flag INTEGER NOT NULL,
        created_dt REAL NOT NULL,
        created_size REAL NOT NULL,
        emitted_created_price REAL,
        emitted_pricelimit REAL,
        emitted_trailamount REAL,
        emitted_trailpercent REAL,
        emitted_info_json TEXT NOT NULL,
        delivered_created_price REAL,
        delivered_pricelimit REAL,
        delivered_info_json TEXT,
        executed_dt REAL NOT NULL,
        executed_size REAL NOT NULL,
        executed_remsize REAL NOT NULL,
        executed_price REAL NOT NULL,
        executed_value REAL NOT NULL,
        executed_comm REAL NOT NULL,
        executed_pnl REAL NOT NULL,
        executed_margin REAL,
        executed_psize REAL NOT NULL,
        executed_pprice REAL NOT NULL,
        event_dt REAL NOT NULL,
        trading_day TEXT NOT NULL,
        reason TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (run_id, event_seq)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_order_events_ref_seq
    ON order_events (run_id, order_ref, event_seq)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_order_events_inst_seq
    ON order_events (run_id, instrument_id, event_seq)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_order_events_inst_ref_seq
    ON order_events (run_id, instrument_id, order_ref, event_seq)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_order_events_status_dt_seq
    ON order_events (run_id, status, event_dt, event_seq)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_order_events_dt_seq
    ON order_events (run_id, event_dt, event_seq)
    """,
    """
    CREATE TABLE IF NOT EXISTS fills (
        run_id TEXT NOT NULL,
        event_seq INTEGER NOT NULL,
        schema_version INTEGER NOT NULL,
        order_ref INTEGER NOT NULL,
        bit_seq INTEGER NOT NULL,
        strategy_id INTEGER NOT NULL,
        instrument_id TEXT NOT NULL,
        tradeid INTEGER NOT NULL,
        position_side TEXT NOT NULL,
        offset_role TEXT NOT NULL,
        dt REAL NOT NULL,
        trading_day TEXT NOT NULL,
        size REAL NOT NULL,
        price REAL NOT NULL,
        closed REAL NOT NULL,
        closedvalue REAL NOT NULL,
        closedcomm REAL NOT NULL,
        opened REAL NOT NULL,
        openedvalue REAL NOT NULL,
        openedcomm REAL NOT NULL,
        value REAL NOT NULL,
        comm REAL NOT NULL,
        pnl REAL NOT NULL,
        psize REAL NOT NULL,
        pprice REAL NOT NULL,
        PRIMARY KEY (run_id, event_seq, bit_seq),
        UNIQUE (run_id, order_ref, bit_seq)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fills_order_bit
    ON fills (run_id, order_ref, bit_seq)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fills_inst_dt_seq
    ON fills (run_id, instrument_id, dt, event_seq, bit_seq)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_fills_dt_seq
    ON fills (run_id, dt, event_seq, bit_seq)
    """,
    """
    CREATE TABLE IF NOT EXISTS trades (
        run_id TEXT NOT NULL,
        event_seq INTEGER NOT NULL,
        schema_version INTEGER NOT NULL,
        trade_instance_id TEXT NOT NULL,
        trade_ref INTEGER NOT NULL,
        strategy_id INTEGER NOT NULL,
        instrument_id TEXT NOT NULL,
        tradeid TEXT NOT NULL,
        position_side TEXT NOT NULL,
        status INTEGER NOT NULL,
        status_name TEXT NOT NULL,
        is_long INTEGER NOT NULL,
        justopened INTEGER NOT NULL,
        isopen INTEGER NOT NULL,
        isclosed INTEGER NOT NULL,
        size REAL NOT NULL,
        price REAL NOT NULL,
        value REAL NOT NULL,
        commission REAL NOT NULL,
        pnl REAL NOT NULL,
        pnlcomm REAL NOT NULL,
        baropen INTEGER NOT NULL,
        dtopen REAL NOT NULL,
        barclose INTEGER NOT NULL,
        dtclose REAL NOT NULL,
        barlen INTEGER NOT NULL,
        historyon INTEGER NOT NULL,
        last_order_ref INTEGER,
        last_bit_seq INTEGER,
        last_fill_event_seq INTEGER,
        closed_via_settlement INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (run_id, event_seq)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_trades_instance_seq
    ON trades (run_id, trade_instance_id, event_seq)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_trades_inst_seq
    ON trades (run_id, instrument_id, event_seq)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_trades_status_seq
    ON trades (run_id, status, event_seq)
    """,
    """
    CREATE TABLE IF NOT EXISTS trade_history (
        run_id TEXT NOT NULL,
        event_seq INTEGER NOT NULL,
        schema_version INTEGER NOT NULL,
        trade_instance_id TEXT NOT NULL,
        trade_ref INTEGER NOT NULL,
        step_seq INTEGER NOT NULL,
        instrument_id TEXT NOT NULL,
        status INTEGER NOT NULL,
        dt REAL NOT NULL,
        barlen INTEGER NOT NULL,
        size REAL NOT NULL,
        price REAL NOT NULL,
        value REAL NOT NULL,
        pnl REAL NOT NULL,
        pnlcomm REAL NOT NULL,
        tz TEXT NOT NULL,
        order_ref INTEGER,
        event_size REAL NOT NULL,
        event_price REAL NOT NULL,
        event_commission REAL NOT NULL,
        fill_event_seq INTEGER,
        PRIMARY KEY (run_id, trade_instance_id, step_seq)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_trade_history_seq
    ON trade_history (run_id, event_seq)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_trade_history_ref_step
    ON trade_history (run_id, trade_ref, step_seq)
    """,
    """
    CREATE TABLE IF NOT EXISTS data_events (
        run_id TEXT NOT NULL,
        event_seq INTEGER NOT NULL,
        schema_version INTEGER NOT NULL,
        instrument_id TEXT NOT NULL,
        from_state TEXT NOT NULL,
        to_state TEXT NOT NULL,
        at_dt REAL NOT NULL,
        reason TEXT NOT NULL,
        never_activated INTEGER NOT NULL DEFAULT 0,
        settlement_id TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (run_id, event_seq)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_data_events_inst_seq
    ON data_events (run_id, instrument_id, event_seq)
    """,
    """
    CREATE TABLE IF NOT EXISTS settlements (
        run_id TEXT NOT NULL,
        event_seq INTEGER NOT NULL,
        schema_version INTEGER NOT NULL,
        settlement_id TEXT NOT NULL,
        instrument_id TEXT NOT NULL,
        at_dt REAL NOT NULL,
        trading_day TEXT NOT NULL,
        underlying_price REAL NOT NULL,
        strike REAL NOT NULL,
        option_type TEXT NOT NULL,
        multiplier REAL NOT NULL,
        settled_long_size REAL NOT NULL,
        settled_short_size REAL NOT NULL,
        payoff_per_unit REAL NOT NULL,
        gross_cash_delta REAL NOT NULL,
        settle_commission REAL NOT NULL,
        net_cash_delta REAL NOT NULL,
        released_margin REAL NOT NULL,
        closed_trade_refs_json TEXT NOT NULL,
        PRIMARY KEY (run_id, event_seq),
        UNIQUE (run_id, settlement_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_settlements_inst_seq
    ON settlements (run_id, instrument_id, event_seq)
    """,
)


def configure_sqlite_connection(
    conn: sqlite3.Connection,
    *,
    role: ConnectionRole,
    policy: Optional[HistoryPolicy] = None,
) -> Dict[str, Any]:
    """Apply mandatory Iteration 52 SQLite WAL, temp_store=FILE, and <=64 MiB page cache PRAGMAs."""
    busy_ms = policy.sqlite_busy_timeout_ms if policy is not None else 5000
    sync_mode = policy.sqlite_synchronous if policy is not None else "NORMAL"
    journal_limit = (
        policy.sqlite_journal_size_limit_bytes if policy is not None else 64 * 1024 * 1024
    )
    wal_ckpt = policy.sqlite_wal_autocheckpoint_pages if policy is not None else 1000
    if role == "writer":
        cache_kib = policy.sqlite_writer_cache_kib if policy is not None else 49152
    elif role == "inproc_reader":
        cache_kib = policy.sqlite_reader_cache_kib if policy is not None else 16384
    else:
        cache_kib = policy.sqlite_total_cache_kib if policy is not None else 65536

    conn.execute(f"PRAGMA busy_timeout={int(busy_ms)}")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA temp_store=FILE")
    conn.execute(f"PRAGMA cache_size=-{int(cache_kib)}")
    if role == "writer":
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA synchronous={sync_mode}")
        conn.execute(f"PRAGMA wal_autocheckpoint={int(wal_ckpt)}")
        conn.execute(f"PRAGMA journal_size_limit={int(journal_limit)}")
    else:
        conn.execute("PRAGMA query_only=ON")

    temp_store = conn.execute("PRAGMA temp_store").fetchone()[0]
    cache_size = conn.execute("PRAGMA cache_size").fetchone()[0]
    journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    return {
        "role": role,
        "temp_store": temp_store,
        "cache_size": cache_size,
        "journal_mode": journal_mode,
    }


def initialize_archive_schema(conn: sqlite3.Connection) -> None:
    """Create all versioned history archive tables and composite indexes."""
    with conn:
        for ddl in INIT_DDL_STATEMENTS:
            conn.execute(ddl)


def _encode_typed_value(  # pylint: disable=too-many-return-statements,too-many-branches
    value: Any,
) -> Any:
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"order.info does not allow non-finite float: {value!r}")
        return value
    if isinstance(value, decimal.Decimal):
        if not value.is_finite():
            raise ValueError(f"order.info does not allow non-finite Decimal: {value!r}")
        return {"$type": "decimal", "v": str(value)}
    if isinstance(value, datetime.datetime):
        return {"$type": "datetime", "v": value.isoformat()}
    if isinstance(value, datetime.date):
        return {"$type": "date", "v": value.isoformat()}
    if isinstance(value, tuple):
        return {"$type": "tuple", "v": [_encode_typed_value(item) for item in value]}
    if isinstance(value, list):
        return [_encode_typed_value(item) for item in value]
    if isinstance(value, Mapping):
        encoded_map: Dict[str, Any] = {}
        for k, v in value.items():
            if not isinstance(k, str):
                raise TypeError(f"order.info keys must be strings, got {type(k).__name__}")
            if k == "$type":
                raise ValueError("order.info keys cannot use reserved '$type' tag")
            encoded_map[k] = _encode_typed_value(v)
        return encoded_map
    raise TypeError(
        f"order.info contains non-serializable runtime object of type {type(value).__name__}"
    )


def _decode_typed_value(value: Any) -> Any:  # pylint: disable=too-many-return-statements
    if isinstance(value, list):
        return [_decode_typed_value(item) for item in value]
    if isinstance(value, dict):
        tag = value.get("$type")
        if tag == "decimal":
            return decimal.Decimal(value["v"])
        if tag == "datetime":
            return datetime.datetime.fromisoformat(value["v"])
        if tag == "date":
            return datetime.date.fromisoformat(value["v"])
        if tag == "tuple":
            return tuple(_decode_typed_value(item) for item in value["v"])
        return {k: _decode_typed_value(v) for k, v in value.items()}
    return value


def encode_order_info_json(info: Any, *, max_bytes: int = 4096) -> str:
    """Encode order.info as canonical typed JSON bounded to <= max_bytes (default 4 KiB)."""
    if info is None:
        return "{}"
    if not isinstance(info, Mapping):
        raise TypeError(f"order.info must be a Mapping, got {type(info).__name__}")
    payload = _encode_typed_value(info)
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    encoded_len = len(canonical.encode("utf-8"))
    if encoded_len > max_bytes:
        raise ValueError(
            f"Encoded order.info size ({encoded_len} bytes) exceeds limit ({max_bytes} bytes)"
        )
    return canonical


def decode_order_info_json(raw_json: str) -> Dict[str, Any]:
    """Decode canonical typed JSON back into a Python dictionary."""
    if not raw_json:
        return {}
    parsed = json.loads(raw_json)
    decoded = _decode_typed_value(parsed)
    if not isinstance(decoded, dict):
        raise ValueError("Decoded order.info payload must be a JSON object")
    return decoded


def compute_filter_sha256(filters: Mapping[str, Any]) -> str:
    """Return lowercase SHA-256 hex of canonical filter JSON for cursor binding."""
    canonical = json.dumps(
        filters,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def encode_cursor_token(
    *,
    run_id: str,
    snapshot_seq: int,
    last_sort_key: Tuple[Any, ...],
    filter_sha256: str,
) -> str:
    """Encode a cross-process pagination cursor token."""
    payload = {
        "v": SCHEMA_VERSION,
        "run_id": run_id,
        "snapshot_seq": int(snapshot_seq),
        "last_sort_key": list(last_sort_key),
        "filter_sha256": filter_sha256,
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def decode_cursor_token(
    token: str,
    *,
    expected_run_id: str,
    expected_filter_sha256: str,
) -> Tuple[int, Tuple[Any, ...]]:
    """Validate and decode a pagination cursor token into (snapshot_seq, last_sort_key)."""
    try:
        payload = json.loads(token)
    except Exception as exc:
        raise HistoryCursorError("Cursor token is not valid JSON") from exc
    if not isinstance(payload, dict) or payload.get("v") != SCHEMA_VERSION:
        raise HistoryCursorError("Unsupported cursor token version")
    if payload.get("run_id") != expected_run_id:
        raise HistoryCursorError("Cursor token run_id mismatch")
    if payload.get("filter_sha256") != expected_filter_sha256:
        raise HistoryCursorError("Cursor token filter_sha256 mismatch")
    snapshot_seq = payload.get("snapshot_seq")
    last_sort_key = payload.get("last_sort_key")
    if (
        isinstance(snapshot_seq, bool)
        or not isinstance(snapshot_seq, int)
        or snapshot_seq < 0
        or not isinstance(last_sort_key, list)
    ):
        raise HistoryCursorError("Cursor token fields are malformed")
    return snapshot_seq, tuple(last_sort_key)
