"""Frozen policies and immutable record dataclasses for SQLite history archive (Iteration 52)."""

from __future__ import annotations

import enum
from dataclasses import dataclass
from typing import Generic, Optional, Tuple, TypeVar

T = TypeVar("T")

SCHEMA_VERSION: int = 1


class RunArchiveStatus(str, enum.Enum):
    """Durable run_meta status values under the 3-stage transaction protocol."""

    INCOMPLETE = "INCOMPLETE"
    COMPLETED = "COMPLETED"
    STOPPED = "STOPPED"
    UNVERIFIABLE_DB = "UNVERIFIABLE_DB"


@dataclass(frozen=True, slots=True)
class HistoryPolicy:
    """Bounded memory quotas and SQLite WAL parameters for order/trade history archiving."""

    db_path: str
    batch_max_rows: int = 1024
    batch_max_bytes: int = 4 * 1024 * 1024
    pending_flush_max_rows: int = 8192
    pending_flush_max_bytes: int = 32 * 1024 * 1024
    max_live_notif_clones: int = 4096
    spill_replay_microbatch: int = 512
    max_active_orders: int = 32768
    active_detail_max_items: int = 8192
    active_detail_max_bytes: int = 32 * 1024 * 1024
    sqlite_total_cache_kib: int = 65536
    sqlite_writer_cache_kib: int = 49152
    sqlite_reader_cache_kib: int = 16384
    sqlite_synchronous: str = "NORMAL"
    sqlite_journal_size_limit_bytes: int = 64 * 1024 * 1024
    sqlite_wal_autocheckpoint_pages: int = 1000
    sqlite_busy_timeout_ms: int = 5000
    query_page_max_rows: int = 1000
    query_cache_max_bytes: int = 32 * 1024 * 1024
    order_info_max_bytes: int = 4096

    def __post_init__(self) -> None:  # pylint: disable=too-many-branches
        if not isinstance(self.db_path, str) or not self.db_path.strip():
            raise ValueError("HistoryPolicy.db_path must be a non-empty file path")
        if self.db_path.strip() == ":memory:":
            raise ValueError(
                "HistoryPolicy.db_path must be a durable filesystem path, not :memory:"
            )
        if self.batch_max_rows < 1 or self.batch_max_rows > 1024:
            raise ValueError("batch_max_rows must be in [1, 1024]")
        if self.batch_max_bytes < 4096 or self.batch_max_bytes > 4 * 1024 * 1024:
            raise ValueError("batch_max_bytes must be in [4096, 4 MiB]")
        if self.pending_flush_max_rows < self.batch_max_rows or self.pending_flush_max_rows > 8192:
            raise ValueError("pending_flush_max_rows must be in [batch_max_rows, 8192]")
        if (
            self.pending_flush_max_bytes < self.batch_max_bytes
            or self.pending_flush_max_bytes > 32 * 1024 * 1024
        ):
            raise ValueError("pending_flush_max_bytes must be in [batch_max_bytes, 32 MiB]")
        if self.max_live_notif_clones < 1 or self.max_live_notif_clones > 4096:
            raise ValueError("max_live_notif_clones must be in [1, 4096]")
        if self.spill_replay_microbatch < 1 or self.spill_replay_microbatch > 512:
            raise ValueError("spill_replay_microbatch must be in [1, 512]")
        if self.max_active_orders < 1:
            raise ValueError("max_active_orders must be >= 1")
        if self.active_detail_max_items < 1 or self.active_detail_max_items > 8192:
            raise ValueError("active_detail_max_items must be in [1, 8192]")
        if self.active_detail_max_bytes < 4096 or self.active_detail_max_bytes > 32 * 1024 * 1024:
            raise ValueError("active_detail_max_bytes must be in [4096, 32 MiB]")
        if self.sqlite_writer_cache_kib < 1 or self.sqlite_reader_cache_kib < 1:
            raise ValueError("SQLite writer/reader cache KiB values must be >= 1")
        if (
            self.sqlite_writer_cache_kib + self.sqlite_reader_cache_kib > 65536
            or self.sqlite_total_cache_kib > 65536
        ):
            raise ValueError("Concurrent SQLite page caches cannot exceed 64 MiB (65536 KiB)")
        if self.sqlite_synchronous not in ("NORMAL", "FULL"):
            raise ValueError("sqlite_synchronous must be 'NORMAL' or 'FULL'")
        if self.query_page_max_rows < 1 or self.query_page_max_rows > 1000:
            raise ValueError("query_page_max_rows must be in [1, 1000]")
        if self.query_cache_max_bytes < 4096 or self.query_cache_max_bytes > 32 * 1024 * 1024:
            raise ValueError("query_cache_max_bytes must be in [4096, 32 MiB]")
        if self.order_info_max_bytes < 64 or self.order_info_max_bytes > 4096:
            raise ValueError("order_info_max_bytes must be in [64, 4096]")


@dataclass(frozen=True, slots=True)
class RunMetaRecord:
    """Durable metadata row from run_meta."""

    schema_version: int
    run_id: str
    status: RunArchiveStatus
    last_committed_seq: int
    started_at: str
    updated_at: str
    error_summary: str = ""


@dataclass(frozen=True, slots=True)
class OrderEventRecord:
    """Immutable snapshot of a single Order status transition (emitted + delivered deltas)."""

    schema_version: int
    run_id: str
    event_seq: int
    strategy_id: int
    instrument_id: str
    order_ref: int
    ordtype: int
    ordtype_name: str
    exectype: int
    exectype_name: str
    status: int
    status_name: str
    is_terminal: bool
    tradeid: int
    position_side: str
    offset: str
    valid: Optional[float]
    parent_ref: Optional[int]
    oco_leader_ref: Optional[int]
    transmit: bool
    simulated: bool
    histnotify: bool
    created_dt: float
    created_size: float
    emitted_created_price: Optional[float]
    emitted_pricelimit: Optional[float]
    emitted_trailamount: Optional[float]
    emitted_trailpercent: Optional[float]
    emitted_info_json: str
    delivered_created_price: Optional[float]
    delivered_pricelimit: Optional[float]
    delivered_info_json: Optional[str]
    executed_dt: float
    executed_size: float
    executed_remsize: float
    executed_price: float
    executed_value: float
    executed_comm: float
    executed_pnl: float
    executed_margin: Optional[float]
    executed_psize: float
    executed_pprice: float
    event_dt: float
    trading_day: str
    reason: str = ""


@dataclass(frozen=True, slots=True)
class OrderSnapshotRecord:
    """Authoritative latest order state at a given durable snapshot_seq."""

    run_id: str
    snapshot_seq: int
    last_event_seq: int
    strategy_id: int
    instrument_id: str
    order_ref: int
    ordtype: int
    ordtype_name: str
    exectype: int
    exectype_name: str
    status: int
    status_name: str
    is_terminal: bool
    tradeid: int
    position_side: str
    offset: str
    valid: Optional[float]
    parent_ref: Optional[int]
    oco_leader_ref: Optional[int]
    created_dt: float
    created_size: float
    emitted_created_price: Optional[float]
    emitted_pricelimit: Optional[float]
    emitted_info_json: str
    delivered_created_price: Optional[float]
    delivered_pricelimit: Optional[float]
    delivered_info_json: Optional[str]
    executed_dt: float
    executed_size: float
    executed_remsize: float
    executed_price: float
    executed_value: float
    executed_comm: float
    executed_pnl: float
    executed_psize: float
    executed_pprice: float
    event_dt: float
    trading_day: str
    reason: str = ""


@dataclass(frozen=True, slots=True)
class FillRecord:
    """Immutable snapshot of a single OrderExecutionBit extracted at notify() time."""

    schema_version: int
    run_id: str
    event_seq: int
    order_ref: int
    bit_seq: int
    strategy_id: int
    instrument_id: str
    tradeid: int
    position_side: str
    offset: str
    dt: float
    trading_day: str
    size: float
    price: float
    closed: float
    closedvalue: float
    closedcomm: float
    opened: float
    openedvalue: float
    openedcomm: float
    value: float
    comm: float
    pnl: float
    psize: float
    pprice: float


@dataclass(frozen=True, slots=True)
class TradeRecord:
    """Immutable snapshot of a Trade open/update/close transition."""

    schema_version: int
    run_id: str
    event_seq: int
    trade_instance_id: str
    trade_ref: int
    strategy_id: int
    instrument_id: str
    tradeid: str
    position_side: str
    status: int
    status_name: str
    is_long: bool
    justopened: bool
    isopen: bool
    isclosed: bool
    size: float
    price: float
    value: float
    commission: float
    pnl: float
    pnlcomm: float
    baropen: int
    dtopen: float
    barclose: int
    dtclose: float
    barlen: int
    historyon: bool
    last_order_ref: Optional[int]
    last_bit_seq: Optional[int]
    last_fill_event_seq: Optional[int]
    closed_via_settlement: bool = False


@dataclass(frozen=True, slots=True)
class TradeHistoryRecord:
    """Immutable snapshot of a TradeHistory step when tradehistory=True."""

    schema_version: int
    run_id: str
    event_seq: int
    trade_instance_id: str
    trade_ref: int
    step_seq: int
    instrument_id: str
    status: int
    dt: float
    barlen: int
    size: float
    price: float
    value: float
    pnl: float
    pnlcomm: float
    tz: str
    order_ref: Optional[int]
    event_size: float
    event_price: float
    event_commission: float
    fill_event_seq: Optional[int]


@dataclass(frozen=True, slots=True)
class DataEventRecord:
    """Immutable persisted row for DataLifecycleEvent."""

    schema_version: int
    run_id: str
    event_seq: int
    instrument_id: str
    from_state: str
    to_state: str
    at: float
    reason: str
    never_activated: bool
    settlement_id: str = ""


@dataclass(frozen=True, slots=True)
class SettlementRecord:
    """Immutable persisted row for Stage 4c cash settlement."""

    schema_version: int
    run_id: str
    event_seq: int
    settlement_id: str
    instrument_id: str
    at: float
    trading_day: str
    underlying_price: float
    strike: float
    option_type: str
    multiplier: float
    settled_long_size: float
    settled_short_size: float
    payoff_per_unit: float
    gross_cash_delta: float
    settle_commission: float
    net_cash_delta: float
    released_margin: float
    closed_trade_refs_json: str


@dataclass(frozen=True, slots=True)
class CursorPage(Generic[T]):
    """Typed page returned by HistoryReader cursor pagination methods."""

    items: Tuple[T, ...]
    next_cursor: Optional[str]
    snapshot_seq: int
    run_status: RunArchiveStatus
