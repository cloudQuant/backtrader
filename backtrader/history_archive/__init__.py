"""Bounded order, execution-bit, and trade history archive package (Iteration 52)."""

from __future__ import annotations

from .errors import (
    ArchivedHistoryAccessError,
    HistoryArchiveError,
    HistoryCursorError,
    UnverifiableHistoryDatabaseError,
)
from .manager import HistoryArchiveManager, _ReplayedOrderView, _SpilledNotifRef
from .reader import HistoryReader
from .schema import (
    INIT_DDL_STATEMENTS,
    compute_filter_sha256,
    configure_sqlite_connection,
    decode_cursor_token,
    decode_order_info_json,
    encode_cursor_token,
    encode_order_info_json,
    initialize_archive_schema,
)
from .types import (
    SCHEMA_VERSION,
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
from .writer import HistoryArchiveWriter

__all__ = [
    "ArchivedHistoryAccessError",
    "CursorPage",
    "DataEventRecord",
    "FillRecord",
    "HistoryArchiveError",
    "HistoryArchiveManager",
    "HistoryArchiveWriter",
    "HistoryCursorError",
    "HistoryPolicy",
    "HistoryReader",
    "INIT_DDL_STATEMENTS",
    "OrderEventRecord",
    "OrderSnapshotRecord",
    "RunArchiveStatus",
    "RunMetaRecord",
    "SCHEMA_VERSION",
    "SettlementRecord",
    "TradeHistoryRecord",
    "TradeRecord",
    "UnverifiableHistoryDatabaseError",
    "_ReplayedOrderView",
    "_SpilledNotifRef",
    "compute_filter_sha256",
    "configure_sqlite_connection",
    "decode_cursor_token",
    "decode_order_info_json",
    "encode_cursor_token",
    "encode_order_info_json",
    "initialize_archive_schema",
]
