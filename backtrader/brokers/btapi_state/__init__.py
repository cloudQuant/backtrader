"""Durable Backtrader live strategy state backed by ``bt_api_base.persistence.strategy_state`` (I16-S01/S08).

Zero ``bt_api_runtime`` imports: uses only L0 ``bt_api_base.persistence.strategy_state``
primitives so ``backtrader -> bt_api_runtime`` static & runtime edges are strictly 0.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from bt_api_base.persistence.strategy_state._common import StatePaths
from bt_api_base.persistence.strategy_state.atomic import (
    LiveStateError,
    atomic_write_json,
    read_json,
)
from bt_api_base.persistence.strategy_state.audit import append_audit
from bt_api_base.persistence.strategy_state.companions import (
    initial_pending_state,
    initial_waiting_state,
)
from bt_api_base.persistence.strategy_state.coordination import coordinated
from bt_api_base.persistence.strategy_state.identity import load_identity


class BtApiStrategyState:
    """Single-writer durable cursor, audit, and pending-order ledger for one strategy."""

    def __init__(self, strategy_dir: str | Path, *, account_id: str, strategy_id: str) -> None:
        os.makedirs(strategy_dir, mode=0o700, exist_ok=True)
        self.paths = StatePaths(strategy_dir)
        self.account_id = account_id
        self.strategy_id = strategy_id
        os.makedirs(self.paths.state_dir, mode=0o700, exist_ok=True)
        os.makedirs(self.paths.logs_dir, mode=0o700, exist_ok=True)
        self._cursor_path = os.path.join(self.paths.state_dir, "stream_cursor.json")
        self._unknown_path = os.path.join(self.paths.state_dir, "unknown_orders.json")

    def advance_cursor(self, stream_epoch: str, sequence: int) -> int:
        with coordinated(self.paths):
            prev_local = 0
            if os.path.exists(self._cursor_path):
                doc = read_json(self._cursor_path)
                if isinstance(doc, dict):
                    prev_local = int(doc.get("local_sequence", 0))
            nxt = prev_local + 1
            atomic_write_json(
                self._cursor_path,
                {
                    "schema_version": 1,
                    "strategy_id": self.strategy_id,
                    "stream_epoch": stream_epoch,
                    "acked_sequence": int(sequence),
                    "local_sequence": nxt,
                },
            )
            append_audit(
                self.paths.strategy_dir,
                {
                    "event": "stream_cursor_committed",
                    "stream_epoch": stream_epoch,
                    "sequence": int(sequence),
                },
            )
            return nxt

    def load_cursor(self) -> tuple[str | None, int]:
        if not os.path.exists(self._cursor_path):
            return None, 0
        doc = read_json(self._cursor_path)
        if not isinstance(doc, dict):
            return None, 0
        epoch = doc.get("stream_epoch")
        return (str(epoch) if isinstance(epoch, str) else None), int(doc.get("acked_sequence", 0))

    def record_unknown_order(self, client_order_id: str, symbol: str, route: str) -> None:
        with coordinated(self.paths):
            orders = self.unknown_orders()
            orders[client_order_id] = {
                "symbol": symbol,
                "route": route,
                "status": "EXECUTION_UNKNOWN",
            }
            atomic_write_json(self._unknown_path, orders)
            append_audit(
                self.paths.strategy_dir,
                {
                    "event": "order_execution_unknown",
                    "client_order_id": client_order_id,
                    "symbol": symbol,
                    "route": route,
                },
            )

    def clear_unknown_order(self, client_order_id: str) -> None:
        with coordinated(self.paths):
            orders = self.unknown_orders()
            if client_order_id in orders:
                orders.pop(client_order_id, None)
                atomic_write_json(self._unknown_path, orders)

    def unknown_orders(self) -> dict[str, Any]:
        if not os.path.exists(self._unknown_path):
            return {}
        doc = read_json(self._unknown_path)
        return dict(doc) if isinstance(doc, dict) else {}


__all__ = [
    "BtApiStrategyState",
    "LiveStateError",
    "StatePaths",
    "initial_pending_state",
    "initial_waiting_state",
    "load_identity",
]
