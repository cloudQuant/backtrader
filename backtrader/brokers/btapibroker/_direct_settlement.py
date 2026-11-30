"""Direct Broker settlement readback and unresolved-marker notifications.

No unresolved write is repeated or terminalized by assumption. Existing
pending markers, host locks and SDK settlement ports remain authoritative;
this module preserves their finite UNKNOWN and fail-closed projections.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from ...order import BuyOrder, Order, SellOrder
from ...utils.log_message import get_logger
from ._direct_helpers import (
    _positive_finite,
    _settlement_class,
    _strong_identity,
    _utc_text,
    _valid_trading_day,
    identity_keys,
)

_log = get_logger("backtrader.brokers.btapibroker._btapi_direct_mode")
_MAX_NOT_FOUND_REPORT = 200
_MAX_SETTLEMENT_READBACK_ENTRIES = 20
_SETTLEMENT_MANUAL_RESULTS = frozenset(
    ("account_unverified", "readback_unavailable", "write_admission_disabled")
)
_SETTLEMENT_BACKOFF_FACTOR_MAX = 8
_DAY_SWITCH_TERMINAL_BLOCKS = frozenset(("trading_day_regressed", "account_binding_mismatch"))


def _direct_settle_marker_without_order(
    broker, marker: Dict[str, Any], facts: Any, report: Optional[Dict[str, Any]] = None
) -> None:
    """Cancel / settlement markers: the order state is the evidence."""
    if marker.get("status") == "UNKNOWN":
        if not broker._direct_settlement_resolvable(marker, facts.trading_day):
            broker._direct_blocked["*"] = "pending_unknown"
        # else: resolved by the startup settlement step (_direct_settle).
        return
    final = "superseded_trading_day"
    if marker.get("trading_day") == facts.trading_day:
        final = "startup_rechecked"
    broker._direct_state.pending.mark(
        marker["marker_id"],
        "TERMINAL",
        final_status=final,
        resolution_evidence="startup_complete_order_query",
    )


def _direct_note_not_found(report: Dict[str, Any], marker: Dict[str, Any], evidence: str) -> None:
    """Report and log one place marker resolved ``not_found_at_venue`` (D63-38 a).

    Only the marker id, symbol and local sequence are logged (no account
    or credential fields); the report keeps the latest marker ids.
    """
    entries = report.setdefault("not_found_at_venue", [])
    entries.append(marker.get("marker_id"))
    del entries[:-_MAX_NOT_FOUND_REPORT]
    _log.warning(
        "direct place marker %s (%s, local_seq %s) not found at the venue (%s): "
        "resolved not_found_at_venue, never re-sent automatically",
        marker.get("marker_id"),
        marker.get("symbol"),
        marker.get("local_seq"),
        evidence,
    )


def _direct_resolve_unknown_marker(
    broker, marker: Dict[str, Any], order_event: Any, live_event: Any, day: str
) -> bool:
    """D63-38 c: resolve a same-day UNKNOWN place marker by the complete order query.

    The caller checked a strong identity, the marker's day and a complete
    order list.  Working -> ``ACCEPTED``, ended -> ``TERMINAL`` with its
    status, absent -> ``TERMINAL`` ``not_found_at_venue``; audited by
    live_state.  ``False`` keeps the marker UNKNOWN (the caller blocks).
    """
    if order_event is None:
        status, facts = "TERMINAL", {"final_status": "not_found_at_venue"}
        evidence = "startup_complete_order_query"
    elif live_event is not None:
        status, facts = "ACCEPTED", {"order_sys_id": live_event.exchange_order_id}
        evidence = "startup_working_order"
    else:
        final = order_event.status.value if order_event.status is not None else "terminal"
        status, facts = "TERMINAL", {"final_status": str(final)}
        evidence = "startup_complete_order_query"
    return broker._direct_state.pending.resolve_order_query(
        marker["marker_id"],
        exchange_name=broker._direct_exchange,
        trading_day=day,
        status=status,
        evidence=evidence,
        **facts,
    )


def _direct_notice_summary(marker: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """The marker's request summary when it can rebuild the order, else ``None``."""
    summary = marker.get("request_summary") or {}
    price = summary.get("price")
    if summary.get("side") not in ("buy", "sell") or not _positive_finite(summary.get("size")):
        return None
    if price is not None and not _positive_finite(price):
        return None
    return summary


def _direct_queue_not_found_notices(broker, day: Any, report: Dict[str, Any]) -> None:
    state = broker._direct_state
    waiting_seqs = {
        record["local_seq"]
        for record in state.waiting.active()
        if record["status"] == "DISPATCHING"
    }
    waiting_seqs.update(
        record["local_seq"]
        for record in state.waiting.history()
        if record["status"] == "REJECTED"
        and (record.get("facts") or {}).get("reason") == "restart_not_found_at_venue"
    )
    for marker in state.pending.history():
        facts = marker.get("facts") or {}
        if (
            marker.get("operation") != "place"
            or facts.get("final_status") != "not_found_at_venue"
            or facts.get("taken_over_at_utc")
        ):
            continue
        fields = dict(marker.get("native_identity") or {})
        if (fields.get("trading_day") or marker.get("trading_day")) != day:
            continue
        if not _strong_identity(identity_keys(fields, marker.get("client_order_id"))):
            continue  # client-order-id routes keep today's recovery (D63-38 d)
        if marker.get("local_seq") is not None and marker["local_seq"] in waiting_seqs:
            continue  # its waiting order is told by the waiting path
        if broker._direct_notice_summary(marker) is None:
            entries = report.setdefault("not_found_without_notice", [])
            entries.append(marker["marker_id"])
            del entries[:-_MAX_NOT_FOUND_REPORT]
            _log.warning(
                "direct place marker %s (%s, local_seq %s): no request summary to rebuild "
                "its not_found_at_venue Rejected notice; reported only",
                marker["marker_id"],
                marker.get("symbol"),
                marker.get("local_seq"),
            )
            continue
        broker._direct_queue_notice(marker)


def _direct_queue_notice(broker, marker: Dict[str, Any]) -> None:
    if marker["marker_id"] in broker._direct_notice_ids:
        return
    broker._direct_notice_ids.add(marker["marker_id"])
    data = broker._direct_data_for_symbol(str(marker.get("symbol")))
    if data is None:
        broker._direct_deferred_notices.append(marker)  # built when its feed starts
        return
    broker._direct_build_notice(marker, data)


def _direct_build_notice(broker, marker: Dict[str, Any], data) -> None:
    if not len(data):
        broker._direct_awaiting_bar.append(("notice", marker, data))
        return
    summary = broker._direct_notice_summary(marker) or {}
    price = summary.get("price")
    buy = summary["side"] == "buy"
    offset = summary.get("offset")
    order = (BuyOrder if buy else SellOrder)(
        owner=None,
        data=data,
        size=abs(float(summary["size"])),
        price=price,
        exectype=Order.Limit if price is not None else Order.Market,
        valid=None,
    )
    order.addinfo(
        offset=offset,
        restored=True,
        local_seq=marker.get("local_seq"),
        original_ref=marker.get("bt_ref") or summary.get("bt_ref"),
        marker_id=marker["marker_id"],
        not_found_at_venue=True,
        error_code="not_found_at_venue",
        error_msg="order not found at the venue (complete same-day query); not re-sent",
        restart_notice=("marker", marker["marker_id"]),
    )
    if broker._is_dual_side_mode():
        opening = (offset or "open") == "open"
        side = ("long" if buy else "short") if opening else ("short" if buy else "long")
        order.addinfo(position_side=side)
    order.addcomminfo(broker.getcommissioninfo(data))
    order.submit(broker)
    broker.orders[order.ref] = order  # never in ``_direct_meta``: never dispatched
    order.reject(broker)
    broker._direct_hand_over(order)


def _direct_record_takeover(broker, order: Order) -> None:
    """Durably note that a restart notice reached its strategy (D63-38 a)."""
    notice = order.info.get("restart_notice")
    if not notice:
        return
    kind, ident = notice
    state = broker._direct_state
    store = state.waiting if kind == "waiting" else state.pending
    try:
        recorded = store.record_takeover(ident)
    except Exception:
        recorded = False
    if not recorded:
        _log.warning(
            "direct %s notice %s: takeover not recorded, delivered again after a restart",
            kind,
            ident,
        )


def _direct_settlement_resolvable(broker, marker: Dict[str, Any], day: Any) -> bool:
    """An UNKNOWN settlement confirmation of this route and of trading day ``day``.

    The strategy directory is bound to this account (a rebind needs an
    empty pending set), so the route and day identify the account's
    settlement the marker stands for.
    """
    return (
        marker.get("operation") == "settlement_confirm"
        and marker.get("status") == "UNKNOWN"
        and _valid_trading_day(day)
        and marker.get("trading_day") == day
        and marker.get("exchange_name") == broker._direct_exchange
    )


def _direct_resolvable_settlement_markers(broker, day: Any) -> List[Dict[str, Any]]:
    return [
        marker
        for marker in broker._direct_state.pending.active()
        if broker._direct_settlement_resolvable(marker, day)
    ]


def _direct_begin_settlement_resolution(
    broker, day: Any, source: str, *, schedule: bool = True
) -> Optional[Dict[str, Any]]:
    """Block writes and start (or keep) the resolution loop of ``day``."""
    if broker._direct_global_block not in _DAY_SWITCH_TERMINAL_BLOCKS:
        broker._direct_global_block = "settlement_unconfirmed"
    if not _valid_trading_day(day):
        return None  # no verifiable day: the block stays for manual resolution
    current = broker._direct_settlement
    if current is not None and current["status"] == "pending":
        if current["trading_day"] == day:
            return current
        broker._direct_end_settlement_resolution(current, "superseded", "trading_day_changed")
    resolution: Dict[str, Any] = {
        "status": "pending",
        "trading_day": day,
        "source": source,
        "attempts": 0,
        "max_attempts": max(int(broker.p.direct_settlement_resolution_attempts or 0), 0),
        "last_result": None,
        "last_settlement": None,
        "reconfirmations": 0,
        "started_at_utc": _utc_text(),
        "updated_at_utc": None,
    }
    broker._direct_settlement = resolution
    broker._direct_report["settlement_resolution"] = resolution
    if not resolution["max_attempts"]:
        broker._direct_end_settlement_resolution(resolution, "manual_required", "disabled")
    elif schedule:
        broker._direct_schedule_settlement_attempt(resolution)
    return resolution


def _direct_schedule_settlement_attempt(broker, resolution: Dict[str, Any]) -> None:
    base = max(float(broker.p.direct_day_switch_retry_interval or 0.0), 0.0)
    delay = base * min(2 ** resolution["attempts"], _SETTLEMENT_BACKOFF_FACTOR_MAX)
    with broker._direct_day_switch_lock:
        broker._direct_settlement_request = resolution["trading_day"]
        broker._direct_settlement_due = time.monotonic() + delay


def _direct_end_settlement_resolution(
    broker, resolution: Dict[str, Any], status: str, reason: Optional[str] = None
) -> None:
    resolution["status"] = status
    if reason is not None:
        resolution["last_result"] = reason
    resolution["updated_at_utc"] = _utc_text()
    if broker._direct_settlement is resolution:
        with broker._direct_day_switch_lock:
            broker._direct_settlement_request = None
    if status == "resolved":
        if broker._direct_global_block == "settlement_unconfirmed":
            broker._direct_global_block = None
        _log.info(
            "direct settlement of %s verified after %d attempt(s): %s",
            resolution["trading_day"],
            resolution["attempts"],
            resolution["last_result"],
        )
    elif status == "manual_required":
        _log.warning(
            "direct settlement of %s still unverified after %d attempt(s) (%s): writes "
            "stay blocked, manual resolution required",
            resolution["trading_day"],
            resolution["attempts"],
            resolution["last_result"],
        )


def _direct_close_settlement_marker(
    broker, marker_id: str, day: str, generation: int, outcome: str
) -> bool:
    """Audited live_state close of one marker by a readback; never after ``stop()`` began.

    Checked under the F3 write gate, so no marker changes once ``stop()``
    set ``_direct_stopping`` (it writes the final snapshot and releases
    the run lock afterwards).
    """
    with broker._direct_write_gate:
        if broker._direct_stopping:
            return False
        return broker._direct_state.pending.resolve_settlement_readback(
            marker_id,
            exchange_name=broker._direct_exchange,
            trading_day=day,
            session_generation=generation,
            outcome=outcome,
        )


def _direct_settlement_attempt(
    broker, day: str, settle, *, generation: Optional[int] = None
) -> Dict[str, Any]:
    """One resolution attempt (facts poller, or startup); no Broker state changes.

    ``settle`` runs the SDK settlement step (``_direct_settle_call`` at
    startup, the stop-fenced ``_direct_poller_settle`` on the poller);
    ``generation`` additionally pins the session generation (startup:
    the reconciled one).  Marker transitions are audited live_state
    operations and never run once ``stop()`` began.
    """
    payload: Dict[str, Any] = {
        "day": day,
        "result": None,
        "markers": [],
        "resolved": [],
        "closed": [],
        "settlement": None,
    }
    if broker._direct_stopping:
        payload["result"] = "broker_stopping"
        return payload
    try:
        markers = broker._direct_resolvable_settlement_markers(day)
        payload["markers"] = [marker["marker_id"] for marker in markers]
        session = broker._direct_session_probe()
        if (
            type(session[0]) is not int
            or session[1] != day
            or day != broker._direct_trading_day
            or (generation is not None and session[0] != generation)
        ):
            payload["result"] = "session_unverified"
            return payload
        if broker._direct_account_reference() != broker._direct_account_hash:
            payload["result"] = "account_unverified"
            return payload
        if not markers:
            # Proven unconfirmed earlier and no confirmation outstanding (the
            # last one committed nothing): the SDK step reads first again.
            payload["result"] = "confirm"
        else:
            provider = broker._direct_api.direct_writes().provider(broker._direct_exchange)
            reader = getattr(provider, "settlement_status", None)
            if not callable(reader):
                payload["result"] = "readback_unavailable"
                return payload
            status = reader()
            payload["result"] = str(getattr(status, "value", status))
            if broker._direct_session_probe() != session:
                payload["result"] = "session_changed"
                return payload
        if broker._direct_stopping:
            # stop() began during the read: nothing changes (the marker
            # transitions are also fenced); the next start reads again.
            payload["result"] = "broker_stopping"
            return payload
        if payload["result"] == "confirmed":
            for marker_id in payload["markers"]:
                if broker._direct_close_settlement_marker(marker_id, day, session[0], "confirmed"):
                    payload["resolved"].append(marker_id)
            return payload
        if payload["result"] not in ("unconfirmed", "confirm"):
            return payload
        if not broker._direct_writes_enabled:
            payload["result"] = "write_admission_disabled"
            return payload
        for marker_id in payload["markers"]:
            if broker._direct_close_settlement_marker(marker_id, day, session[0], "unconfirmed"):
                payload["closed"].append(marker_id)
        if len(payload["closed"]) != len(payload["markers"]):
            payload["result"] = "close_failed"
            return payload
        # D62-29: not a blind retry, the readback proved the earlier
        # confirmation absent (CTP's confirmation is idempotent per day).
        outcome = settle()
        if outcome is None:
            payload["result"] = "broker_stopping"
        payload["settlement"] = outcome
    except Exception as exc:
        payload["result"] = f"readback_failed:{type(exc).__name__}"
    return payload


def _direct_apply_settlement_attempt(broker, payload: Dict[str, Any]) -> None:
    """Strategy thread (or startup): record one resolution attempt and decide."""
    with broker._direct_day_switch_lock:
        broker._direct_settlement_inflight = False
    outcome = payload.get("settlement")
    resolution = broker._direct_settlement
    if (
        resolution is None
        or resolution["status"] != "pending"
        or resolution["trading_day"] != payload.get("day")
    ):
        if outcome:  # stale attempt: a confirmation it committed is still recorded
            broker._direct_day_switch_settlement(outcome)
        return
    resolution["attempts"] += 1
    resolution["last_result"] = payload["result"]
    resolution["updated_at_utc"] = _utc_text()
    entries = broker._direct_report.setdefault("settlement_readbacks", [])
    for marker_id in payload["markers"]:
        entries.append(
            {
                "marker_id": marker_id,
                "trading_day": payload["day"],
                "status": payload["result"],
                "resolved": marker_id in payload["resolved"],
            }
        )
    del entries[:-_MAX_SETTLEMENT_READBACK_ENTRIES]
    kind = None
    if outcome:
        resolution["reconfirmations"] += 1
        kind = broker._direct_day_switch_settlement(outcome)
        resolution["last_settlement"] = kind
    day = resolution["trading_day"]
    if (payload["result"] == "confirmed" or kind == "confirmed") and not (
        broker._direct_resolvable_settlement_markers(day)
    ):
        broker._direct_end_settlement_resolution(resolution, "resolved")
        return
    if payload["result"] in _SETTLEMENT_MANUAL_RESULTS:
        broker._direct_end_settlement_resolution(resolution, "manual_required")
        return
    if resolution["attempts"] >= resolution["max_attempts"]:
        broker._direct_end_settlement_resolution(resolution, "manual_required")
        return
    if payload["result"] != "broker_stopping":
        _log.warning(
            "direct settlement of %s not verified yet (attempt %d/%d: %s%s); writes "
            "blocked, retrying",
            day,
            resolution["attempts"],
            resolution["max_attempts"],
            payload["result"],
            f", confirmation {kind}" if kind else "",
        )
    broker._direct_schedule_settlement_attempt(resolution)


def _direct_settlement_poll(broker) -> bool:
    """Facts poller: run one due resolution attempt (not re-entrant); True if it ran."""
    with broker._direct_day_switch_lock:
        day = broker._direct_settlement_request
        if (
            day is None
            or broker._direct_settlement_inflight
            or time.monotonic() < broker._direct_settlement_due
        ):
            return False
        broker._direct_settlement_inflight = True
    payload = broker._direct_settlement_attempt(day, broker._direct_poller_settle)
    # Publish before counting: whoever sees the count finds the payload.
    broker._direct_facts_results.append(("settlement_resolution", payload))
    broker._direct_refresh_counts["settlement_resolution"] += 1
    return True


def _direct_settle_call(broker) -> Optional[Dict[str, Any]]:
    """One SDK settlement step (read first, confirm under admission); no Broker state.

    ``None`` when writes are disabled (nothing to confirm).  Otherwise the
    status ``value``, the exception type as ``error`` and the marker id of
    a confirmation the SDK committed through the host port.
    """
    if not broker._direct_writes_enabled:
        return None
    from . import _btapi_direct_mode as mode

    port = mode._StopFencedPort(broker._direct_state.pending.bind(), broker)
    try:
        status = broker._direct_api.ensure_settlement_confirmed(
            broker._direct_exchange, pre_dispatch_commit=port, host_scope=broker._direct_uuid
        )
    except Exception as exc:
        outcome = {
            "value": None,
            "error": type(exc).__name__,
            "marker_id": getattr(port, "last_marker_id", None),
        }
    else:
        outcome = {
            "value": getattr(status, "value", status),
            "error": None,
            "marker_id": getattr(port, "last_marker_id", None),
        }
    broker._direct_note_settlement_write(outcome)
    return outcome


def _direct_note_settlement_write(broker, outcome: Optional[Dict[str, Any]]) -> None:
    """Remember what the startup settlement step wrote (iteration 66, B4).

    ``_direct_start_write`` is ``None`` when nothing was committed (so
    nothing could be sent), ``"committed"`` when the step returned a
    confirmed result for a committed marker, and ``"unknown"`` when a marker
    was committed without a confirmed result (raised, unclear or not yet
    verified).  Only a start in progress records it: the facts poller's
    settlement steps happen while ``_direct_on`` is true.
    """
    marker_id = (outcome or {}).get("marker_id")
    if not marker_id or broker._direct_on:
        return
    broker._direct_settle_marker_id = marker_id
    broker._direct_start_write = (
        "committed" if _settlement_class(outcome) == "confirmed" else "unknown"
    )
