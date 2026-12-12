"""Deterministic two-leg execution & emergency leg-1 rollback coordinator (Iter 29 CR29-02 / OPT29-03).

Pure composition helper so outer-market live strategies continue to directly subclass ``bt.Strategy``.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import time
from typing import Any, Callable

from ..order import Order

_FAILED_STATUSES = frozenset({Order.Rejected, Order.Canceled, Order.Margin, Order.Expired})


def is_order_accepted_or_filled(order: Any) -> bool:
    """Return True only when ``order`` is non-None and not immediately rejected/canceled."""
    if order is None:
        return False
    st = getattr(order, "status", getattr(order, "bt_status", None))
    return st not in _FAILED_STATUSES


def extract_filled_quantity(order: Any) -> float:
    """Extract cumulative filled quantity from a LiveOrderRecord or Backtrader Order."""
    raw_fq = getattr(order, "filled_quantity", None)
    if raw_fq is not None:
        try:
            fq = abs(float(raw_fq))
            if fq > 0:
                return fq
        except (TypeError, ValueError):
            pass
    exec_obj = getattr(order, "executed", None)
    if exec_obj is not None:
        try:
            sz = abs(float(getattr(exec_obj, "size", 0.0) or 0.0))
            if sz > 0:
                return sz
        except (TypeError, ValueError):
            pass
    return 0.0


@dataclass
class PendingRollbackTask:
    order_ref: int
    leg_key: str
    fallback_qty: float
    submit_close_fn: Callable[[float], Any]
    completed: bool = False


class TwoLegRollbackCoordinator:
    """Tracks primary/secondary pending orders and executes cooldown-exempt leg-1 rollbacks."""

    def __init__(self, strategy: Any) -> None:
        self.strategy = strategy
        self.order_brokers: dict[int, Any] = {}
        self.order_keys: dict[int, str] = {}
        self.pending_rollbacks: dict[int, PendingRollbackTask] = {}

    def has_pending_rollback(self) -> bool:
        return bool(self.pending_rollbacks)

    def register_order(
        self,
        order: Any,
        *,
        key: str,
        broker: Any = None,
        submitted_at: float | None = None,
    ) -> bool:
        if not is_order_accepted_or_filled(order):
            return False
        ref = int(order.ref)
        self.order_brokers[ref] = broker if broker is not None else self.strategy.broker
        self.order_keys[ref] = key
        if order.alive():
            now_m = time.monotonic() if submitted_at is None else submitted_at
            self.strategy.pending_orders[ref] = order
            if hasattr(self.strategy, "pending_submitted_at"):
                self.strategy.pending_submitted_at[ref] = now_m
            self.strategy.pending_by_symbol.setdefault(key, set()).add(ref)
        return True

    def cancel_order(self, order: Any) -> Any:
        ref = int(getattr(order, "ref", -1))
        brk = self.order_brokers.get(ref) or self.strategy.broker
        return brk.cancel(order)

    def rollback_leg1(
        self,
        leg1_order: Any,
        *,
        leg_key: str,
        requested_qty: float,
        submit_close_fn: Callable[[float], Any],
        broker: Any = None,
    ) -> Any:
        """Cancel resting leg-1 if still alive; flatten any filled portion bypassing cooldown."""
        if not is_order_accepted_or_filled(leg1_order):
            return None
        ref = int(leg1_order.ref)
        if ref not in self.order_brokers:
            self.order_brokers[ref] = broker if broker is not None else self.strategy.broker
        self.order_keys.setdefault(ref, leg_key)

        pos_backoff = getattr(self.strategy, "_pos_backoff_until", None)
        if isinstance(pos_backoff, dict):
            pos_backoff.clear()

        if leg1_order.alive():
            with contextlib.suppress(Exception):
                self.cancel_order(leg1_order)

        if leg1_order.alive():
            self.pending_rollbacks[ref] = PendingRollbackTask(
                order_ref=ref,
                leg_key=leg_key,
                fallback_qty=float(requested_qty),
                submit_close_fn=submit_close_fn,
            )
            return None

        self._cleanup_terminal_ref(ref)
        filled = extract_filled_quantity(leg1_order)
        st = getattr(leg1_order, "status", getattr(leg1_order, "bt_status", None))
        if filled <= 0 and st == Order.Completed:
            filled = float(requested_qty)
        if filled > 0:
            return submit_close_fn(filled)
        return None

    def _cleanup_terminal_ref(self, ref: int) -> None:
        self.strategy.pending_orders.pop(ref, None)
        if hasattr(self.strategy, "pending_submitted_at"):
            self.strategy.pending_submitted_at.pop(ref, None)
        mapped_key = self.order_keys.pop(ref, None)
        if mapped_key and mapped_key in self.strategy.pending_by_symbol:
            self.strategy.pending_by_symbol[mapped_key].discard(ref)
        self.order_brokers.pop(ref, None)

    def on_notify_order(self, order: Any) -> Any:
        if order is None or order.alive():
            return None
        ref = int(order.ref)
        self._cleanup_terminal_ref(ref)
        task = self.pending_rollbacks.pop(ref, None)
        if task is None or task.completed:
            return None
        task.completed = True
        filled = extract_filled_quantity(order)
        st = getattr(order, "status", getattr(order, "bt_status", None))
        if filled <= 0 and st == Order.Completed:
            filled = task.fallback_qty
        if filled > 0:
            return task.submit_close_fn(filled)
        return None


__all__ = [
    "PendingRollbackTask",
    "TwoLegRollbackCoordinator",
    "extract_filled_quantity",
    "is_order_accepted_or_filled",
]
