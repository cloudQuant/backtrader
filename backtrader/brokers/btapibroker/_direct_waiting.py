"""Direct Broker waiting-order workflows over the existing live_state stores.

The local strategy directory remains the independent persistence owner. This
module preserves the Broker's gating, ordering and callback behavior; it does
not create a provider client or bypass write admission.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ...order import BuyOrder, Order, SellOrder
from ...utils.log_message import get_logger, throttled_warning
from . import _direct_helpers

_log = get_logger("backtrader.brokers.btapibroker._btapi_direct_mode")


_parse_utc = _direct_helpers._parse_utc
_target_calendar_ref = _direct_helpers._target_calendar_ref


def _trade_qualification_reader(data):
    from . import _btapi_direct_mode as mode

    return mode._trade_qualification_reader(data)


def _utc_now():
    from . import _btapi_direct_mode as mode

    return mode._utc_now()


def _utc_text(value=None):
    from . import _btapi_direct_mode as mode

    return mode._utc_text(value)


_STICKY_CALENDAR_DISPOSITIONS = frozenset(
    ("legacy_unbound", "calendar_ref_missing", "calendar_ref_changed")
)


def _direct_enqueue_waiting(broker, order: Order, meta: Dict[str, Any]) -> Order:
    state = broker._direct_phase(meta["symbol"])
    window = getattr(state, "next_continuous", None)
    if window is None:
        return broker._direct_reject(order, "target_session_unknown")
    # D67-15/17 (G4): the identity is the published file calendar binding
    # this Feed/Store resolved, never the plan module's own reference.
    calendar_ref = broker._direct_feed_calendar_ref(order.data)
    if calendar_ref is None:
        # D67-15/17: a target session is never bound to a local-date guess.
        return broker._direct_reject(order, "target_calendar_unknown")
    target = {
        "trading_day": str(window.trading_day).replace("-", ""),
        "continuous_start_utc": _utc_text(window.start_utc),
        "session_end_utc": _utc_text(window.end_utc),
        "calendar_ref": calendar_ref,
    }
    record = {
        "local_seq": meta["local_seq"],
        "bt_ref": order.ref,
        "symbol": meta["symbol"],
        "exchange_name": broker._direct_exchange,
        "side": "buy" if order.isbuy() else "sell",
        "size": abs(float(order.size)),
        "exectype": Order.ExecTypes[order.exectype],
        "price": order.price,
        "pricelimit": order.pricelimit,
        "offset": meta["offset"],
        "position_side": meta["position_side"],
        "valid_intent": meta["valid_intent"],
        "target_session": target,
        "created_at_utc": _utc_text(),
    }
    try:
        waiting_id = broker._direct_state.waiting.add(record)
    except Exception as exc:
        code = getattr(exc, "code", None) or type(exc).__name__
        return broker._direct_reject(order, f"waiting_persist_failed:{code}")
    meta["waiting_id"] = waiting_id
    meta["target_session"] = target
    order.addinfo(
        waiting_session=True,
        waiting_id=waiting_id,
        target_session=target,
        calendar_ref=calendar_ref,
        calendar_block=None,
    )
    order.submit(broker)
    broker.notify(order)
    return order


def _direct_restore_waiting(broker) -> None:
    # Earlier restarts' rejected waiting orders not taken over yet first
    # (D63-38 a); the active ones below may add this start's.
    notices = broker._direct_waiting_notices()
    for record in notices + sorted(
        broker._direct_state.waiting.active(), key=lambda r: r["local_seq"]
    ):
        data = broker._direct_data_for_symbol(record["symbol"])
        if data is None:
            broker._direct_deferred_waiting.append(record)
        else:
            broker._direct_adopt_waiting(record, data)


def _direct_waiting_notices(broker) -> List[Dict[str, Any]]:
    """Restart-rejected waiting orders of this trading day not taken over yet."""
    state = broker._direct_state
    day = broker._direct_trading_day
    reason = "restart_not_found_at_venue"
    notices = []
    for record in state.waiting.history():
        facts = record.get("facts") or {}
        if (
            record["status"] != "REJECTED"
            or facts.get("reason") != reason
            or facts.get("taken_over_at_utc")
        ):
            continue
        marker_id = facts.get("marker_id")
        marker = state.pending.get(marker_id) if isinstance(marker_id, str) else None
        marker_day = None
        if marker is not None:
            fields = marker.get("native_identity") or {}
            marker_day = fields.get("trading_day") or marker.get("trading_day")
        if (marker_day or record["target_session"]["trading_day"]) != day:
            continue  # another day's order ended with its day
        notices.append(dict(record, restart_rejected=reason))
    return notices


def _direct_data_started(broker, data) -> None:
    symbol = broker._direct_symbol(data)
    for item in [item for item in broker._direct_deferred_restore if item[1].symbol == symbol]:
        broker._direct_deferred_restore.remove(item)
        broker._direct_restore_order(*item)
    for record in [r for r in broker._direct_deferred_waiting if r["symbol"] == symbol]:
        broker._direct_deferred_waiting.remove(record)
        broker._direct_adopt_waiting(record, data)
    for marker in [m for m in broker._direct_deferred_notices if str(m.get("symbol")) == symbol]:
        broker._direct_deferred_notices.remove(marker)
        broker._direct_build_notice(marker, data)


def _direct_waiting_calendar_disposition(broker, record: Dict[str, Any]) -> Optional[str]:
    """Why this order cannot be scheduled/resumed, or ``None``.

    ``legacy_unbound`` covers a version-1 record (no calendar reference was
    ever stored): it is explicitly unknown and never guessed.  The current
    identity is the published file binding this Feed/Store resolved (G4),
    not the plan module's reference.  A changed or unavailable reference
    fails closed; the original target is untouched.
    """
    target = record.get("target_session")
    if type(target) is not dict or "calendar_ref" not in target:
        return "legacy_unbound"
    recorded = _target_calendar_ref(target)
    if recorded is None:
        return "calendar_ref_missing"
    current = broker._direct_symbol_calendar_ref(record["symbol"])
    if current is None:
        return "calendar_unavailable"
    if current != recorded:
        return "calendar_ref_changed"
    return None


def _direct_waiting_calendar_block(broker, record: Dict[str, Any]) -> Optional[str]:
    """The sticky pause a record already carries, else the current verdict."""
    prior = (record.get("facts") or {}).get("calendar_disposition")
    if prior in _STICKY_CALENDAR_DISPOSITIONS:
        return prior
    return broker._direct_waiting_calendar_disposition(record)


def _direct_pause_waiting(
    broker, record: Dict[str, Any], disposition: str, *, order: Optional[Order] = None
) -> None:
    """Fail closed without changing the order's status, target or identity."""
    if record.get("calendar_block") == disposition:
        return
    record["calendar_block"] = disposition
    if order is not None:
        order.addinfo(calendar_block=disposition)
    waiting_id = record.get("waiting_id")
    if waiting_id:
        broker._direct_state.waiting.record_calendar_disposition(waiting_id, disposition)
    throttled_warning(
        _log,
        "direct_waiting_calendar:" + str(waiting_id),
        "waiting order %s paused (%s): original target kept, not re-sent",
        waiting_id,
        disposition,
        exc_info=False,
    )


def _direct_adopt_waiting(broker, record: Dict[str, Any], data) -> None:
    waiting_store = broker._direct_state.waiting
    block = broker._direct_waiting_calendar_block(record)
    if block is not None:
        broker._direct_pause_waiting(record, block)
    if record.get("status") == "DISPATCHING":
        markers = [
            marker
            for marker in broker._direct_state.pending.active()
            + broker._direct_state.pending.history()
            if marker.get("local_seq") == record["local_seq"] and marker.get("operation") == "place"
        ]
        not_found = [
            marker
            for marker in markers
            if marker.get("status") == "TERMINAL"
            and (marker.get("facts") or {}).get("final_status") == "not_found_at_venue"
        ]
        if markers and len(not_found) == len(markers):
            # Committed, then absent from a complete same-day order list:
            # not at the venue, but never re-sent automatically (D63-38 a).
            # The waiting order ends REJECTED (durable first) and its
            # strategy is told like any restored order; it may re-place.
            reason = "restart_not_found_at_venue"
            if waiting_store.transition(
                record["waiting_id"],
                "DISPATCHING",
                "REJECTED",
                reason=reason,
                marker_id=markers[-1]["marker_id"],
            ):
                broker._direct_build_waiting_order(
                    dict(
                        record,
                        status="REJECTED",
                        restart_rejected=reason,
                        calendar_block=block,
                    ),
                    data,
                )
            return
        if markers:
            # A marker was committed: the pending path owns the outcome.
            waiting_store.transition(
                record["waiting_id"],
                "DISPATCHING",
                "DISPATCHED",
                marker_id=markers[-1]["marker_id"],
                reason="restart_marker_found",
            )
            return
        # An absent marker is not proof of non-dispatch: terminal history may
        # have been truncated.  Keep the durable state and never resend.
        broker._direct_blocked[record["symbol"]] = "waiting_dispatch_unverified"
        _log.warning("waiting order %s has no retained dispatch marker", record["waiting_id"])
        return
    record = dict(record, calendar_block=block)
    broker._direct_build_waiting_order(record, data)


def _direct_build_waiting_order(broker, record: Dict[str, Any], data) -> None:
    if record.get("side") not in ("buy", "sell"):
        from bt_api_runtime.strategy_state.atomic import LiveStateError

        raise LiveStateError("waiting_order_invalid", "side")
    if not len(data):
        # A BT Order needs the feed's current bar; build it on the first
        # broker ``next`` after the feed delivered one.
        broker._direct_awaiting_bar.append(("waiting", record, data))
        return
    cls = BuyOrder if record["side"] == "buy" else SellOrder
    order = cls(
        owner=None,
        data=data,
        size=record["size"],
        price=record.get("price"),
        pricelimit=record.get("pricelimit"),
        exectype=Order.ExecTypes.index(record["exectype"]),
        valid=None,
    )
    order.addinfo(
        offset=record.get("offset"),
        position_side=record.get("position_side"),
        local_seq=record["local_seq"],
        restored=True,
        waiting_session=True,
        waiting_id=record["waiting_id"],
        original_ref=record.get("bt_ref"),
        target_session=record["target_session"],
        calendar_ref=_target_calendar_ref(record["target_session"]),
        calendar_block=record.get("calendar_block"),
        valid_intent=record["valid_intent"],
    )
    order.addcomminfo(broker.getcommissioninfo(data))
    order.submit(broker)
    broker.orders[order.ref] = order
    rejected = record.get("restart_rejected")
    if rejected:
        # Already terminal in the waiting store: never queued for dispatch;
        # handed over (restored, Rejected) so the strategy decides.
        order.addinfo(
            error_code=rejected,
            error_msg="waiting order not found at the venue after restart; not re-sent",
            restart_notice=("waiting", record["waiting_id"]),
        )
        order.reject(broker)
        broker._direct_hand_over(order)
        return
    broker._direct_meta[order.ref] = {
        "symbol": record["symbol"],
        "local_seq": record["local_seq"],
        "offset": record.get("offset"),
        "position_side": record.get("position_side"),
        "valid_intent": record["valid_intent"],
        "identity": None,
        "marker_id": None,
        "waiting_id": record["waiting_id"],
        "target_session": record["target_session"],
        "calendar_block": record.get("calendar_block"),
        "trade_keys": set(),
    }
    broker._direct_hand_over(order)


def _direct_hand_over(broker, order: Order) -> None:
    """Give a restored order to the bound strategy, or keep it for takeover."""
    strategy = broker._direct_strategy
    if strategy is None:
        broker._direct_restored.append(order)
        return
    order.owner = strategy
    broker.notify(order)
    broker._direct_record_takeover(order)


def _direct_build_awaiting(broker) -> None:
    pending, broker._direct_awaiting_bar = broker._direct_awaiting_bar, []
    for item in pending:
        data = item[-1]
        if not len(data):
            broker._direct_awaiting_bar.append(item)
        elif item[0] == "waiting":
            broker._direct_build_waiting_order(item[1], data)
        elif item[0] == "notice":
            broker._direct_build_notice(item[1], data)
        else:
            broker._direct_restore_order(item[1], item[2])


def _direct_dispatch_waiting(broker) -> None:
    if broker._direct_stopping:
        return
    queue = sorted(
        (meta["local_seq"], ref)
        for ref, meta in broker._direct_meta.items()
        if meta.get("waiting_id")
        and ref in broker.orders
        and broker.orders[ref].status == Order.Submitted
        and meta.get("identity") is None
    )
    now = _utc_now()
    for _seq, ref in queue:
        order = broker.orders[ref]
        meta = broker._direct_meta[ref]
        target = meta["target_session"]
        target_snapshot = dict(target)
        waiting_id = meta["waiting_id"]
        symbol = meta["symbol"]
        sequence = meta["local_seq"]
        feed = order.data
        trading_day = broker._direct_trading_day
        session_generation = broker._direct_session_generation
        phase = broker._direct_phase(meta["symbol"], now)
        block = meta.get("calendar_block")
        if block in _STICKY_CALENDAR_DISPOSITIONS:
            # D67-15: the creation calendar is unknown or no longer the
            # configured one; the original target is kept and never
            # retargeted, expired by the old deadline or re-sent.
            broker._direct_pause_waiting(meta, block, order=order)
            return
        block = broker._direct_waiting_calendar_disposition(meta)
        if block is not None:
            broker._direct_pause_waiting(meta, block, order=order)
            return
        if meta.get("calendar_block") is not None:
            meta["calendar_block"] = None  # a transient pause recovered
            order.addinfo(calendar_block=None)
        start = _parse_utc(target.get("continuous_start_utc"))
        end = _parse_utc(target.get("session_end_utc"))
        if end is not None and now >= end:
            if broker._direct_state.waiting.transition(
                meta["waiting_id"], "WAITING", "EXPIRED", reason="target_session_ended"
            ):
                # ``Order.expire()`` only expires a passed ``valid``; a
                # waiting order has none, so set the terminal status.
                order.status = Order.Expired
                broker.notify(order)
            continue
        if start is None or now < start:
            return  # FIFO per strategy: later orders may not overtake (D62-35)
        if broker._direct_restored and broker._direct_strategy is None:
            return
        if broker._direct_day_switch_active():
            return  # R-3: hold the FIFO queue (not rejected) until the new day is verified
        if broker._direct_account_gap_pending():
            return  # hold the FIFO queue (not rejected) until the gap is reconciled
        if (
            phase is None
            or phase.reason
            or phase.phase.value not in ("continuous", "closed", "auction")
        ):
            return  # unknown phase cannot be overridden
        status_reason, realtime_continuous = broker._direct_waiting_instrument_status(
            order, meta, now
        )
        if status_reason is not None:
            return  # preserve FIFO, identity and original target
        if phase.phase.value != "continuous" and not realtime_continuous:
            return
        block = broker._direct_waiting_calendar_disposition(meta)
        if block is not None:
            broker._direct_pause_waiting(meta, block, order=order)
            return
        qualify = _trade_qualification_reader(order.data)
        qualification = qualify() if qualify is not None else None
        if qualification is None or not getattr(qualification, "ok", False):
            # Wait for qualified real-time data in the target session; a
            # missing qualification is never treated as qualified.
            return
        reason = broker._direct_precheck(order, meta)
        if reason in (
            "trading_day_switch_pending",
            "return_gap_reconcile",
            "fill_gap_reconcile",
        ):
            # R-3 / return gap / a fill gap under reconcile (transient): one
            # detected just now holds the FIFO queue too.
            return
        if reason is not None:
            if broker._direct_state.waiting.transition(
                meta["waiting_id"], "WAITING", "REJECTED", reason=reason
            ):
                broker._direct_reject(order, reason)
            continue
        # Run every qualification, precheck and calendar/phase reader
        # before the final status read. They can call external code that
        # publishes a newer status.
        final_now = _utc_now()
        if final_now < start or (end is not None and final_now >= end):
            return
        final_phase = broker._direct_phase(symbol, final_now)
        if (
            final_phase is None
            or final_phase.reason
            or final_phase.phase.value not in ("continuous", "closed", "auction")
        ):
            return
        block = broker._direct_waiting_calendar_disposition(meta)
        if block is not None:
            broker._direct_pause_waiting(meta, block, order=order)
            return
        qualify = _trade_qualification_reader(feed)
        qualification = qualify() if qualify is not None else None
        if qualification is None or not getattr(qualification, "ok", False):
            return
        if broker._direct_precheck(order, meta) is not None:
            return
        if broker._direct_day_switch_active() or broker._direct_account_gap_pending():
            return
        # The Feed's published binding is local state. Capture the version
        # before the reader; BtApiFeed replaces its frozen binding object
        # on updates. A generic Feed may not expose that local marker.
        calendar_binding = broker._direct_feed_binding(feed)
        calendar_version = getattr(calendar_binding, "calendar_ref", None)
        local_feed = vars(feed)
        missing = object()
        binding_marker = local_feed.get("_calendar_binding", missing)
        calendar_state = local_feed.get("calendar_state", missing)
        calendar_fields = ("calendar_ref", "publication_id", "status", "stale")
        calendar_state_values = (
            tuple(vars(calendar_state).get(name, missing) for name in calendar_fields)
            if calendar_state is not missing and hasattr(calendar_state, "__dict__")
            else None
        )
        qualification_fields = ("ok", "live", "reasons", "expires_monotonic_ns")
        qualification_values = (
            tuple(vars(qualification).get(name, missing) for name in qualification_fields)
            if hasattr(qualification, "__dict__")
            else None
        )
        params = getattr(feed, "p", None)
        manager = vars(params).get("_param_manager") if hasattr(params, "__dict__") else None
        parameter_values = vars(manager).get("_values") if hasattr(manager, "__dict__") else None
        scope_fields = (
            "calendar_route",
            "calendar_venue",
            "calendar_kind",
            "calendar_product",
            "calendar_contract",
        )
        parameter_scope = (
            tuple(parameter_values.get(name, missing) for name in scope_fields)
            if type(parameter_values) is dict
            else None
        )
        store_fields = (
            "_calendar_status_generation",
            "_stream_generation",
            "_started",
            "_connected",
            "_calendar_status_stopping",
            "_calendar_status_transitions",
        )
        store_objects = ("_api", "_instrument_status_port", "_instrument_status_ports_bound_for")
        local_store = vars(broker.store)
        store_snapshot = tuple(local_store.get(name, missing) for name in store_fields)
        store_object_snapshot = tuple(local_store.get(name, missing) for name in store_objects)
        status_ports = local_store.get("_instrument_status_ports", missing)
        status_ports_snapshot = dict(status_ports) if type(status_ports) is dict else None
        calendar_block = meta.get("calendar_block")
        status_reason, realtime_continuous = broker._direct_waiting_instrument_status(
            order, meta, final_now, calendar_version=calendar_version
        )
        if status_reason is not None or (
            final_phase.phase.value != "continuous" and not realtime_continuous
        ):
            return
        # From the final status read to DISPATCHING, compare only local
        # fields and time. This is not an atomic fence against future
        # status changes or a provider/venue authorization.
        boundary_now = _utc_now()
        gap = broker._direct_return_gap
        if (
            broker._direct_trading_day != trading_day
            or broker._direct_session_generation != session_generation
            or broker._direct_day_switch is not None
            or (gap is not None and gap.get("scope") != "fill")
            or broker._direct_stopping
            or not broker._direct_writes_enabled
            or broker._direct_global_block
            or broker._direct_blocked.get("*")
            or broker._direct_blocked.get(symbol)
            or any(
                entry.get("symbol") == symbol and entry.get("state") != "watch"
                for entry in broker._direct_fill_gaps.values()
            )
            or broker.orders.get(ref) is not order
            or broker._direct_meta.get(ref) is not meta
            or order.data is not feed
            or order.status != Order.Submitted
            or meta.get("waiting_id") != waiting_id
            or meta.get("identity") is not None
            or meta.get("local_seq") != sequence
            or meta.get("symbol") != symbol
            or meta.get("target_session") is not target
            or target != target_snapshot
            or meta.get("calendar_block") != calendar_block
            or vars(feed).get("_calendar_binding", missing) is not binding_marker
            or vars(feed).get("calendar_state", missing) is not calendar_state
            or (
                calendar_state_values is not None
                and tuple(vars(calendar_state).get(name, missing) for name in calendar_fields)
                != calendar_state_values
            )
            or (
                qualification_values is not None
                and tuple(vars(qualification).get(name, missing) for name in qualification_fields)
                != qualification_values
            )
            or (
                parameter_scope is not None
                and (
                    vars(params).get("_param_manager") is not manager
                    or vars(manager).get("_values") is not parameter_values
                    or tuple(parameter_values.get(name, missing) for name in scope_fields)
                    != parameter_scope
                )
            )
            or tuple(vars(broker.store).get(name, missing) for name in store_fields)
            != store_snapshot
            or any(
                vars(broker.store).get(name, missing) is not previous
                for name, previous in zip(store_objects, store_object_snapshot, strict=True)
            )
            or vars(broker.store).get("_instrument_status_ports", missing) is not status_ports
            or (
                status_ports_snapshot is not None
                and (
                    status_ports.keys() != status_ports_snapshot.keys()
                    or any(
                        status_ports.get(name, missing) is not value
                        for name, value in status_ports_snapshot.items()
                    )
                )
            )
            or boundary_now < start
            or (end is not None and boundary_now >= end)
        ):
            return
        if not broker._direct_state.waiting.transition(waiting_id, "WAITING", "DISPATCHING"):
            continue
        broker._direct_dispatch_waiting_order(order, meta)


def _direct_dispatch_waiting_order(broker, order: Order, meta: Dict[str, Any]) -> None:
    waiting_id = meta["waiting_id"]
    order.status = Order.Created  # dispatch submits it to the venue now
    broker._direct_dispatch(order, meta)
    if order.status == Order.Rejected:
        broker._direct_state.waiting.transition(
            waiting_id, "DISPATCHING", "REJECTED", reason=order.info.get("error_code")
        )
    else:
        broker._direct_state.waiting.transition(
            waiting_id, "DISPATCHING", "DISPATCHED", marker_id=meta.get("marker_id")
        )
        meta["waiting_id"] = None
