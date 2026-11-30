"""Direct Broker stop and restored-order takeover workflows.

Stopping never flattens positions and never proves an unresolved remote write.
The existing live_state run lock, pending markers and Broker state stay the
source of truth; this module only preserves their established stop ordering.
"""

from __future__ import annotations

import collections
import time
from typing import Any, Dict, List, Optional

from ...order import BuyOrder, Order, SellOrder
from ...utils.log_message import get_logger
from ._direct_helpers import _num, _qty_sum, identity_keys
from ._direct_fills_gaps import _projection_fence_blocks

_log = get_logger("backtrader.brokers.btapibroker._btapi_direct_mode")
_CLOSE_OFFSETS = frozenset(("close", "close_today", "close_yesterday"))


def _note_store_stop(broker, summary: Dict[str, Any]) -> None:
    stop_store = getattr(broker.store, "stop", None)
    try:
        if not callable(stop_store):
            state = None
        else:
            result = stop_store()
            state = (
                result.get("shutdown_state")
                if isinstance(result, dict)
                else getattr(result, "shutdown_state", None)
            )
            if state is None:
                state = getattr(broker.store, "_shutdown_state", None)
        if state != "PASS":
            summary["store_shutdown_state"] = state or "UNPROVEN"
            if summary["status"] in ("STOPPED", "NOT_STARTED"):
                summary["status"] = "UNKNOWN"
    except Exception as exc:
        _log.warning("direct store stop failed: %s", type(exc).__name__)
        summary["store_shutdown_state"] = "FAIL"
        if summary["status"] in ("STOPPED", "NOT_STARTED"):
            summary["status"] = "UNKNOWN"


def _direct_stop(broker) -> Dict[str, Any]:
    if broker._direct_stopping:
        return dict(broker._shutdown_summary)  # already stopped: idempotent
    with broker._direct_write_gate:
        # No facts-poller venue write starts from here (checked under this gate).
        broker._direct_stopping = True
    broker._direct_facts_stop.set()
    if not broker._direct_on:
        return broker._direct_stop_after_failed_start()
    started = time.monotonic()
    timeout = max(float(broker.p.stop_cancel_timeout or 0.0), 0.0)
    with broker._direct_lock:
        working: List[Order] = []
        # R-3: an order of another trading day than the provider's (unresolved
        # after a switch, or while one is pending) is never cancelled
        # automatically; it stays with its original identity (D62-19).
        refused: Dict[int, str] = {}
        # Iteration 65 (65.07): routed Execution parents have no venue
        # identity and are never cancelled or terminalized by the process
        # stop; they stay with the parent and are reported as unresolved.
        routed_unresolved: List[Order] = []
        for ref, meta in broker._direct_meta.items():
            order = broker.orders.get(ref)
            if order is None or not order.alive():
                continue
            if meta.get("execution_routed"):
                routed_unresolved.append(order)
                order.addinfo(stop_unresolved="execution_routed_parent")
                continue
            if any(
                fence["symbol"] == meta.get("symbol")
                and _projection_fence_blocks(broker, key, fence)
                for key, fence in getattr(broker, "_direct_projection_fences", {}).items()
            ):
                refused[ref] = "projection_reconciliation_required"
                order.addinfo(cancel_error=refused[ref])
                continue
            if meta.get("identity") is None and not meta.get("day_unknown"):
                continue  # local waiting orders are kept
            refusal = broker._direct_cancel_refusal(meta)
            if refusal is None:
                working.append(order)
            else:
                refused[ref] = refusal
                order.addinfo(cancel_error=refusal)
        for order in working:
            broker._direct_cancel(order)
    deadline = started + timeout
    while time.monotonic() < deadline and any(order.alive() for order in working):
        with broker._direct_lock:
            broker._direct_drain_events()
        time.sleep(0.05)
    unresolved = [order.ref for order in working if order.alive()] + list(refused)
    for order in routed_unresolved:
        if order.ref not in unresolved:
            unresolved.append(order.ref)
    with broker._direct_lock:
        # Nothing held is applied after stop: still unmatched fills are
        # reported (a restart books ours from the day's trade query).
        broker._direct_expire_buffered_trades(reason="stopped")
        # Startup may have been unable to reconstruct an order at all.  The
        # recovery report is historical, so only count markers still active
        # in the durable store at stop time.
        recovery_unknown = set((broker._direct_report or {}).get("unknown_markers", ()))
        active_markers = broker._direct_state.pending.active()
        unresolved_recovery = sum(
            marker["marker_id"] in recovery_unknown for marker in active_markers
        )
        # Recovery can leave a venue-working order without a BT Order while
        # its Feed has no bar (or is absent altogether).  Only a terminal
        # marker removes it from this durable active set.
        represented = {
            broker._direct_meta[ref].get("marker_id")
            for ref in unresolved
            if ref in broker._direct_meta
        }
        unrepresented = {
            marker["marker_id"]
            for marker in active_markers
            if marker.get("operation") == "place"
            and marker["marker_id"] not in represented
            and marker["marker_id"] not in recovery_unknown
        }
    in_flight = broker._direct_stop_poller_write(started)
    broker._direct_on = False
    broker._startup_ready = False
    broker._live_started = False
    summary = {
        "status": (
            "STOPPED" if not unresolved and not unrepresented else "STOPPED_WITH_WORKING_ORDERS"
        ),
        "cancelled_requested": len(working),
        "unresolved_working_orders": len(unresolved) + len(unrepresented),
        "waiting_orders_kept": len(broker._direct_state.waiting.waiting()),
    }
    if unresolved_recovery:
        summary["status"] = "UNKNOWN"
        summary["unresolved_recovery_markers"] = unresolved_recovery
    projection_fences = getattr(broker, "_direct_projection_fences", {})
    unresolved_fences = sum(
        _projection_fence_blocks(broker, key, fence) for key, fence in projection_fences.items()
    )
    if unresolved_fences:
        summary["status"] = "UNKNOWN"
        summary["unresolved_projection_fences"] = unresolved_fences
    graph_guards = len(projection_fences) - unresolved_fences
    if graph_guards:
        summary["restart_graph_guards"] = graph_guards
    if refused:
        summary["cancel_refused"] = dict(collections.Counter(refused.values()))
    if routed_unresolved:
        # Exact stop behaviour for routed parents: not cancelled, not
        # terminalized, kept Submitted for the Execution parent to settle.
        summary["routed_parents_unresolved"] = len(routed_unresolved)
        summary["routed_parent_refs"] = [order.ref for order in routed_unresolved]
    if in_flight is not None:
        # Not completed: the write's outcome is unknown yet and the run lock
        # stays held until it ends (then the poller records it, F3).
        summary["status"] = "STOPPED_WITH_WRITE_IN_FLIGHT"
        summary["write_in_flight"] = in_flight
    if unresolved:
        _log.warning(
            "direct stop left %d working orders unresolved (routed parents: %d)",
            len(unresolved),
            len(routed_unresolved),
        )
    _note_store_stop(broker, summary)
    broker._shutdown_summary = summary
    return summary


def _direct_stop_after_failed_start(broker) -> Dict[str, Any]:
    """``stop()`` after ``_direct_start`` raised: local cleanup only.

    Before the settlement step writes were never enabled, so nothing was
    cancelled or written to the account; the run lock (if taken) is
    released and a Store the attempt started is stopped.

    A start aborted by a latched stop request *after* a settlement
    confirmation was committed (or with an unclear result) is different
    (iteration 66, B4): the durable marker and the run lock stay so the next
    start reconciles them, and the summary is ``UNKNOWN`` — never a clean
    ``NOT_STARTED``.  The process exit releases the lock; the marker remains
    the evidence of a write that may have reached the venue.
    """
    start_stop = getattr(broker, "_direct_start_stop", None) or {}
    write = start_stop.get("write")
    if write in ("committed", "unknown"):
        summary = {
            "status": "UNKNOWN",
            "reason": "stop_requested_during_start",
            "startup_write": write,
            "startup_boundary": start_stop.get("boundary"),
            "startup_marker": start_stop.get("marker_id"),
            "run_lock_held": True,
            "cancelled_requested": 0,
            "unresolved_working_orders": 0,
        }
        broker._shutdown_summary = summary
        broker._startup_ready = False
        if broker._live_started:
            broker._live_started = False
            _note_store_stop(broker, summary)
        _log.warning(
            "direct start aborted by a stop request after a settlement write "
            "(%s, boundary=%s): marker and run lock kept, writes stay unresolved",
            write,
            start_stop.get("boundary"),
        )
        return dict(summary)
    broker._direct_release_lock()
    summary = {
        "status": "NOT_STARTED",
        "reason": "direct_start_failed",
        "cancelled_requested": 0,
        "unresolved_working_orders": 0,
    }
    if start_stop.get("boundary"):
        summary["reason"] = "stop_requested_during_start"
        summary["startup_boundary"] = start_stop.get("boundary")
    broker._shutdown_summary = summary
    broker._startup_ready = False
    if broker._live_started:
        broker._live_started = False
        _note_store_stop(broker, summary)
    return dict(summary)


def _direct_release_lock(broker) -> None:
    lock, broker._direct_run_lock = broker._direct_run_lock, None
    if lock is not None:
        try:
            lock.release()
        except Exception:
            _log.warning("direct run lock release failed")


def _direct_poller_settle(broker) -> Optional[Dict[str, Any]]:
    """The facts poller's only venue write (a switch settlement step), fenced by stop().

    ``None`` when ``stop()`` began before the step (nothing committed or
    sent) or while it ran: then ``_direct_stop``, or this thread once the
    stop bound passed, records a committed outcome, not the strategy thread.
    """
    gate = broker._direct_write_gate
    with gate:
        if broker._direct_stopping:
            return None
        broker._direct_poller_write = {"operation": "settlement_confirm", "marker_id": None}
    outcome: Optional[Dict[str, Any]] = None
    stopping = True
    try:
        outcome = broker._direct_settle_call()
    finally:
        with gate:
            broker._direct_poller_write = None
            broker._direct_poller_outcome = outcome
            stopping = broker._direct_stopping
            handoff, broker._direct_poller_handoff = broker._direct_poller_handoff, False
            gate.notify_all()
        if handoff:
            broker._direct_finish_handoff()
    return None if stopping else outcome


def _direct_stop_poller_write(broker, started: float) -> Optional[Dict[str, Any]]:
    """stop(): bounded wait for a poller write in flight; final snapshot; run lock.

    Only a committed write is waited for: an uncommitted step can no
    longer commit (``_StopFencedPort``), so it can send nothing.  A
    committed write still in flight after ``direct_stop_write_timeout``
    keeps its marker as committed (non-terminal) and the run lock: no other
    owner may start while it may still reach the venue.  The poller then
    records the outcome and releases the lock when the write ends; a
    process exit before that leaves the marker to the next start's
    reconciliation.  Returns that write (operation, marker id) or ``None``.
    """
    bound = max(float(broker.p.direct_stop_write_timeout or 0.0), 0.0)
    gate = broker._direct_write_gate

    def committed() -> Optional[Dict[str, Any]]:
        write = broker._direct_poller_write
        return write if write is not None and write.get("marker_id") else None

    with gate:
        gate.wait_for(
            lambda: committed() is None,
            timeout=max(started + bound - time.monotonic(), 0.0),
        )
    with broker._direct_lock:
        broker._direct_write_snapshot()
    with gate:
        write = committed()
        in_flight = None if write is None else dict(write)
        broker._direct_poller_handoff = in_flight is not None
    if in_flight is not None:
        in_flight["run_lock_held"] = True
        _log.warning(
            "direct stop: %s still in flight after %.1f s; the run lock stays held "
            "until it ends",
            in_flight["operation"],
            bound,
        )
        return in_flight
    with broker._direct_lock:
        broker._direct_record_poller_outcome()
    broker._direct_release_lock()
    return None


def _direct_record_poller_outcome(broker) -> Optional[str]:
    """Record a poller settlement outcome the strategy thread never applied.

    Only a committed marker still undecided is recorded, by the rule of a
    switch attempt (confirmed: TERMINAL; unclear: UNKNOWN, writes blocked).
    """
    with broker._direct_write_gate:
        outcome, broker._direct_poller_outcome = broker._direct_poller_outcome, None
    marker_id = (outcome or {}).get("marker_id")
    if not marker_id:
        return None  # nothing was committed, hence nothing was sent
    marker = broker._direct_state.pending.get(marker_id)
    if marker is None or marker.get("status") in ("TERMINAL", "UNKNOWN"):
        return None  # already recorded
    return broker._direct_day_switch_settlement(outcome)


def _direct_finish_handoff(broker) -> None:
    """Poller thread: the write stop() left in flight ended; record it, release the lock.

    The shutdown summary stays the report of the moment ``stop()`` returned.
    """
    kind: Optional[str] = None
    try:
        with broker._direct_lock:
            kind = broker._direct_record_poller_outcome()
    finally:
        broker._direct_release_lock()
        _log.warning("direct stop: the in-flight write ended (%s); run lock released", kind)


def _direct_data_for_symbol(broker, symbol: str):
    for data in list(getattr(broker.store, "_data_feeds", []) or []):
        if broker._direct_symbol(data) == symbol:
            return data
    return None


def _direct_restore_order(broker, marker: Dict[str, Any], event: Any) -> bool:
    data = broker._direct_data_for_symbol(event.symbol)
    if data is None:
        # Feeds attach after the broker starts: restore when the feed of
        # this symbol starts (``data_started``); a symbol without a feed
        # in this run is blocked at the first ``next``.
        broker._direct_deferred_restore.append((marker, event))
        return True
    if not len(data):
        broker._direct_awaiting_bar.append(("restore", marker, event, data))
        return True
    from bt_api_base.direct_write_protocol import NativeOrderIdentity

    cls = BuyOrder if event.side == "buy" else SellOrder
    # Restore the still-working part: fills before the restart are already
    # in the position legs (applied above or in the snapshot).
    remaining = _num(event.remaining_qty)
    order_qty = _num(event.order_qty)
    base = broker._direct_restore_base.pop(marker["marker_id"], None)
    if base is not None and order_qty > base + 1e-9:
        # CTP-style: the base is what the startup trade list proved applied;
        # a later fill of the cumulative's rest executes on this order.
        size, filled_before = _qty_sum(order_qty, -base), base
    else:
        size = remaining or order_qty
        filled_before = _num(event.filled_qty) if remaining else 0.0
    order = cls(
        owner=None,
        data=data,
        size=size,
        price=event.limit_price,
        exectype=Order.Limit,
        valid=None,
    )
    identity = NativeOrderIdentity(  # live_state marker: flat native identity
        exchange_name=marker.get("exchange_name") or broker._direct_exchange,
        client_order_id=marker.get("client_order_id") or None,
        fields=dict(marker.get("native_identity") or {}),
        session_generation=marker.get("session_generation"),
    )
    order.addinfo(
        offset=event.offset,
        restored=True,
        local_seq=marker.get("local_seq"),
        original_ref=marker.get("bt_ref"),
        venue_order_qty=_num(event.order_qty),
        venue_filled_before=filled_before,
    )
    position_side = None
    if broker._is_dual_side_mode():
        # The leg follows from side + offset, as in the trade projection.
        buy = event.side == "buy"
        opening = (event.offset or "open") == "open"
        position_side = ("long" if buy else "short") if opening else ("short" if buy else "long")
        order.addinfo(position_side=position_side)
    order.addcomminfo(broker.getcommissioninfo(data))
    order.submit(broker)
    order.accept(broker)
    broker.orders[order.ref] = order
    meta = {
        "symbol": event.symbol,
        "local_seq": marker.get("local_seq"),
        "offset": event.offset,
        "position_side": position_side,
        "valid_intent": {"kind": "day", "value": None},
        "identity": identity,
        "marker_id": marker["marker_id"],
        "waiting_id": None,
        "trade_keys": set(),
        "learned_fields": (
            {"order_sys_id": event.exchange_order_id} if event.exchange_order_id else {}
        ),
        "venue_filled_before": filled_before,
    }
    if event.offset in _CLOSE_OFFSETS:
        meta["close_side"] = "long" if event.side == "sell" else "short"
    if base is not None:
        meta["venue_filled"] = _num(event.filled_qty)
    entry = broker._direct_fill_gaps.get(marker["marker_id"])
    if entry is not None:
        entry["ref"] = order.ref  # its read can be evaluated (and retried) now
        if entry["state"] == "unresolved":
            entry["state"] = "reconcile"
            broker._direct_publish_fill_gap(marker["marker_id"], entry)
    broker._direct_meta[order.ref] = meta
    day = broker._direct_order_day(order.ref)
    keys = identity_keys(dict(identity.fields), identity.client_order_id)
    broker._direct_index_order(keys, order.ref, day)
    if event.exchange_order_id and identity.fields.get("exchange_id"):
        # Trade returns carry only ExchangeID + OrderSysID (as learned in
        # ``_direct_process_event`` for live orders).
        venue_key = ("x", str(identity.fields["exchange_id"]), str(event.exchange_order_id))
        broker._direct_index_order([venue_key], order.ref, day, replace=False)
    broker._direct_hand_over(order)
    return True
