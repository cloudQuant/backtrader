"""Direct Broker return-gap, buffered-trade and day-scoped fill projections.

The existing pending state, Broker identity maps and SDK evidence remain the
authority. These helpers preserve finite rejection/UNKNOWN reasons and never
turn missing returns into proof of a remote outcome.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional

from ...order import Order
from ...utils.log_message import get_logger
from ._direct_helpers import (
    _exact_execution,
    _exact_leg_update,
    _leg_fact,
    _num,
    _qty_sum,
    _snapshot_position_side,
    _snapshot_qty,
    _utc_text,
    _valid_trading_day,
    identity_keys,
)

_log = get_logger("backtrader.brokers.btapibroker._btapi_direct_mode")
_CLOSE_OFFSETS = frozenset(("close", "close_today", "close_yesterday"))
_SPLIT_VENUES = frozenset(("SHFE", "INE"))


def _monotonic():
    from . import _btapi_direct_mode as mode

    return mode._monotonic()


def _max_buffered_trades():
    from . import _btapi_direct_mode as mode

    return mode._MAX_BUFFERED_TRADES


_DIRECT_APPLIED_TRADES_CAP = 5000
_DIRECT_APPLIED_TRADES_TRUNCATED_SENTINEL = "__APPLIED_TRADES_TRUNCATED__"
_DAY_SWITCH_TERMINAL_BLOCKS = frozenset(("trading_day_regressed", "account_binding_mismatch"))


def _direct_trade_buffer_stats(broker) -> Dict[str, Any]:
    return broker._direct_report.setdefault(
        "trade_match_buffer", {"buffered": 0, "matched_late": 0, "expired": 0, "pending": 0}
    )


def _direct_buffer_trade(broker, event: Any) -> None:
    """Hold one unmatched trade return; bounded, de-duplicated by trade key."""
    if event.identity is None:
        broker._direct_unmatched_trade(event, "no_identity")
        return
    day = getattr(event, "trading_day", None) or dict(event.identity.fields).get("trading_day")
    trade_key = broker._direct_trade_key(event)
    key = (str(day or ""), trade_key)
    if key in broker._direct_trade_buffer or trade_key in broker._direct_applied_set():
        return  # a repeated return of a held or already applied fill
    while len(broker._direct_trade_buffer) >= _max_buffered_trades():
        _old_key, entry = broker._direct_trade_buffer.popitem(last=False)
        broker._direct_unmatched_trade(entry["event"], "buffer_full")
    window = float(broker.p.direct_trade_match_window)
    broker._direct_trade_buffer[key] = {"event": event, "deadline": _monotonic() + window}
    stats = broker._direct_trade_buffer_stats()
    stats["buffered"] += 1
    stats["pending"] = len(broker._direct_trade_buffer)


def _direct_retry_buffered_trades(broker) -> None:
    """Apply every held trade that now matches an own order (exactly once)."""
    for key in list(broker._direct_trade_buffer):
        entry = broker._direct_trade_buffer.get(key)
        if entry is None:
            continue
        order = broker._direct_order_for_event(entry["event"])
        if order is None:
            continue
        del broker._direct_trade_buffer[key]
        stats = broker._direct_trade_buffer_stats()
        stats["matched_late"] += 1
        stats["pending"] = len(broker._direct_trade_buffer)
        broker._direct_process_matched(order, entry["event"])


def _direct_expire_buffered_trades(broker, *, reason: Optional[str] = None) -> None:
    """Retry, then release held trades past their window (all, with ``reason``)."""
    if reason is None:
        broker._direct_retry_buffered_trades()
    now = _monotonic()
    for key in list(broker._direct_trade_buffer):
        entry = broker._direct_trade_buffer[key]
        if reason is not None or entry["deadline"] <= now:
            del broker._direct_trade_buffer[key]
            broker._direct_unmatched_trade(entry["event"], reason or "window_expired")


def _direct_unmatched_trade(broker, event: Any, reason: str) -> None:
    """Today's handling of a fill that is not ours, now counted and logged."""
    broker._direct_note_other_day_return(event)
    stats = broker._direct_trade_buffer_stats()
    if reason != "no_identity":
        stats["expired"] += 1
    stats["pending"] = len(broker._direct_trade_buffer)
    entry = broker._direct_report.setdefault(
        "unmatched_trade_returns", {"count": 0, "reasons": {}, "last": None}
    )
    entry["count"] += 1
    entry["reasons"][reason] = entry["reasons"].get(reason, 0) + 1
    entry["last"] = {
        "symbol": event.symbol,
        "trade_id": getattr(event, "trade_id", None),
        "exchange_order_id": event.exchange_order_id,
        "trading_day": getattr(event, "trading_day", None),
        "reason": reason,
    }
    from . import _btapi_direct_mode as mode

    mode.throttled_warning(
        _log,
        "direct_unmatched_trade_return",
        "direct trade return on %s matched no own order (%s): not booked",
        event.symbol,
        reason,
        exc_info=False,
    )


def _direct_process_matched(broker, order: Order, event: Any) -> None:
    """Project one return identity-matched to an own order."""
    meta = broker._direct_meta[order.ref]
    fields = dict(event.identity.fields) if event.identity is not None else {}
    if event.exchange_order_id and fields.get("exchange_id"):
        key = ("x", str(fields["exchange_id"]), str(event.exchange_order_id))
        day = broker._direct_order_day(order.ref)
        broker._direct_index_order([key], order.ref, day, replace=False)
        learned = meta.setdefault("learned_fields", {})
        learned["order_sys_id"] = str(event.exchange_order_id)
        if fields.get("order_sys_id_raw"):
            learned["order_sys_id_raw"] = fields["order_sys_id_raw"]
    kind = event.kind.value
    if kind == "trade":
        broker._direct_apply_trade(order, meta, event)
        return
    if kind == "cancel_error":
        meta["cancel_requested"] = False
        order.addinfo(cancel_error=event.error_code, cancel_error_msg=event.error_message)
        for marker in meta.pop("cancel_markers", []):
            broker._direct_state.pending.mark(marker, "TERMINAL", final_status="cancel_rejected")
        broker.notify(order)
        return
    if event.filled_qty is not None:
        # The venue cumulative of this own order (strong identity): a fill
        # it counts that never reached the legs is a fill gap (T1).
        meta["venue_filled"] = max(_num(event.filled_qty), meta.get("venue_filled", 0.0))
        broker._direct_fill_progress(order, meta)
    status = event.status.value if event.status is not None else None
    if kind == "order_error":
        status = "rejected"
    broker._direct_resolve_unknown(meta, status)
    if status in ("accepted", "partially_filled", "filled") and order.status == Order.Submitted:
        order.accept(broker)
        broker.notify(order)
        broker._direct_mark(meta, "ACCEPTED", order_sys_id=event.exchange_order_id)
    if status == "cancelled" and order.alive():
        # ``filled_qty`` is the venue's cumulative fill; a restored order
        # only executes fills after the restart.
        venue_filled = _num(event.filled_qty) - meta.get("venue_filled_before", 0.0)
        if venue_filled > abs(order.executed.size) + 1e-9:
            meta["pending_terminal"] = "cancelled"  # its trades are still to come
            meta["pending_filled"] = venue_filled
            return
        broker._direct_finish(order, meta, "cancelled")
    elif status == "rejected" and order.alive():
        order.addinfo(
            error_code=str(event.error_code or "venue_rejected"),
            error_msg=str(event.error_message or ""),
        )
        if order.status == Order.Submitted or order.status == Order.Accepted:
            order.reject(broker)
            broker.notify(order)
        broker._direct_mark(meta, "TERMINAL", final_status="rejected")


def _direct_trade_key(event: Any) -> str:
    fields = dict(event.identity.fields) if event.identity is not None else {}
    parts = (
        fields.get("exchange_id") or "",
        event.trade_id or "",
        event.side or "",
        str(fields.get("order_sys_id") or event.exchange_order_id or "").strip(),
    )
    return "|".join(str(part) for part in parts)


def _direct_applied_set(broker) -> set:
    return set(broker._direct_applied.get(broker._direct_trading_day or "", ()))


def _direct_is_applied_truncated(broker, day: Optional[str] = None) -> bool:
    target = broker._direct_trading_day if day is None else day
    return bool(target) and target in getattr(broker, "_direct_applied_truncated", ())


def _direct_remember_trade(broker, event: Any) -> None:
    day = broker._direct_trading_day or ""
    for other in [key for key in broker._direct_applied if key != day]:
        broker._direct_applied.pop(other, None)
    truncated = getattr(broker, "_direct_applied_truncated", None)
    if truncated is None:
        truncated = set()
        broker._direct_applied_truncated = truncated
    truncated.intersection_update({day} if day else set())
    keys = broker._direct_applied.setdefault(day, [])
    trade_key = broker._direct_trade_key(event)
    if trade_key not in keys:
        keys.append(trade_key)
    cap = max(int(getattr(broker, "_direct_applied_trades_cap", _DIRECT_APPLIED_TRADES_CAP)), 1)
    if len(keys) > cap:
        del keys[: len(keys) - cap]
        if day:
            truncated.add(day)


def _direct_apply_trade_to_legs(broker, event: Any):
    """Apply one venue trade to the long/short legs; return BT execution facts."""
    symbol = event.symbol
    qty = abs(_num(event.trade_qty))
    price = _num(event.trade_price)
    buy = event.side == "buy"
    offset = event.offset or "open"
    side = ("long" if buy else "short") if offset == "open" else ("short" if buy else "long")
    leg = broker.long_positions[symbol] if side == "long" else broker.short_positions[symbol]
    before_price = leg.price
    signed = broker._make_signed_position(side, leg)
    size = qty if buy else -qty
    before = signed.size
    psize, pprice, opened, closed = _exact_leg_update(
        signed, before, size, signed.update(size, price)
    )
    broker._apply_signed_position(side, leg, signed)
    split = broker._direct_split_of(symbol)
    venue = dict(event.identity.fields).get("exchange_id") if event.identity else None
    if venue:
        broker._direct_symbol_venue.setdefault(symbol, str(venue))
    if offset == "open":
        if split["today"][side] is not None:
            split["today"][side] = _qty_sum(split["today"][side], qty)
    elif offset == "close_today":
        if split["today"][side] is not None:
            split["today"][side] = max(_qty_sum(split["today"][side], -qty), 0.0)
    elif offset == "close_yesterday" or venue in _SPLIT_VENUES:
        if split["yesterday"][side] is not None:
            split["yesterday"][side] = max(_qty_sum(split["yesterday"][side], -qty), 0.0)
    else:
        # Which part a plain close consumes is venue specific: unknown
        # until the next venue observation (never assumed).
        split["today"][side] = None
        split["yesterday"][side] = None
    broker._direct_sync_net(symbol)
    return size, price, psize, pprice, opened, closed, before_price


def _direct_apply_trade(broker, order: Order, meta: Dict[str, Any], event: Any) -> None:
    key = broker._direct_trade_key(event)
    if key in meta["trade_keys"] or key in broker._direct_applied_set():
        return  # duplicate return
    meta["trade_keys"].add(key)
    size, price, psize, pprice, opened, closed, before_price = broker._direct_apply_trade_to_legs(
        event
    )
    broker._direct_remember_trade(event)
    data = order.data
    comminfo = broker.getcommissioninfo(data)
    closedvalue = comminfo.getoperationcost(closed, before_price) if closed else 0.0
    closedcomm = comminfo.getcommission(closed, price) if closed else 0.0
    openedvalue = comminfo.getoperationcost(opened, price) if opened else 0.0
    openedcomm = comminfo.getcommission(opened, price) if opened else 0.0
    pnl = comminfo.profitandloss(-closed, before_price, price) if closed else 0.0
    margin = comminfo.getvaluesize(size, price)
    dt = data.datetime[0] if len(data) else 0.0
    executed_before = order.executed.size
    order.execute(
        dt,
        size,
        price,
        closed,
        closedvalue,
        closedcomm,
        opened,
        openedvalue,
        openedcomm,
        margin,
        pnl,
        psize,
        pprice,
    )
    _exact_execution(order, executed_before, size)
    if order.executed.remsize:
        order.partial()
        broker.notify(order)
    else:
        order.completed()
        broker.notify(order)
        broker._direct_mark(meta, "TERMINAL", final_status="filled")
    if "venue_filled" in meta:
        broker._direct_fill_progress(order, meta)
    if meta.get("pending_terminal") == "cancelled" and order.alive():
        filled = abs(order.executed.size)
        if filled + 1e-9 >= _num(meta.get("pending_filled", filled)):
            broker._direct_finish(order, meta, "cancelled")
    broker._direct_write_snapshot()


def _direct_write_snapshot(broker) -> None:
    state = broker._direct_state
    if state is None:
        return
    positions: Dict[str, Any] = {}
    prices: Dict[str, Any] = {}
    for symbol in sorted(set(broker.long_positions) | set(broker.short_positions)):
        long_total = _snapshot_qty(abs(broker.long_positions[symbol].size))
        short_total = _snapshot_qty(abs(broker.short_positions[symbol].size))
        if not long_total and not short_total:
            continue
        split = broker._direct_split_of(symbol)
        positions[symbol] = {
            "long": _snapshot_position_side(split, "long", long_total),
            "short": _snapshot_position_side(split, "short", short_total),
            "net": (
                _snapshot_qty(_qty_sum(long_total, -short_total))
                if long_total and short_total
                else long_total - short_total
            ),
        }
        prices[symbol] = {
            "long": float(broker.long_positions[symbol].price or 0.0),
            "short": float(broker.short_positions[symbol].price or 0.0),
        }
    applied_trades_payload: Dict[str, List[str]] = {}
    truncated = getattr(broker, "_direct_applied_truncated", ())
    for day, keys in broker._direct_applied.items():
        entries = [key for key in keys if key != _DIRECT_APPLIED_TRADES_TRUNCATED_SENTINEL]
        if day in truncated:
            entries = [_DIRECT_APPLIED_TRADES_TRUNCATED_SENTINEL, *entries]
        applied_trades_payload[day] = entries
    state.snapshot.write(
        {
            "version": 2,
            "mode": "live",
            "strategy_uuid": broker._direct_uuid,
            "account_hash": broker._direct_account_hash,
            "exchange_name": broker._direct_exchange,
            "trading_day": broker._direct_trading_day,
            "positions": positions,
            "local_seq_high": int(state.sequence.local_seq),
            "applied_trades": applied_trades_payload,
            "position_prices": prices,
        }
    )


def _direct_fill_gap_stats(broker) -> Dict[str, Any]:
    return broker._direct_report.setdefault(
        "fill_gaps", {"detected": 0, "resolved": 0, "unresolved": 0, "open": {}}
    )


def _direct_fill_gap_block(broker, symbol: str) -> Optional[str]:
    """Block reason of ``symbol`` from its fill gaps, else ``None``."""
    reason = None
    for entry in broker._direct_fill_gaps.values():
        if entry["symbol"] != symbol or entry["state"] == "watch":
            continue
        if entry["state"] == "unresolved":
            return "fill_gap_unresolved"
        reason = "fill_gap_reconcile"
    return reason


def _direct_fill_progress(broker, order: Order, meta: Dict[str, Any]) -> None:
    """Compare an own order's venue cumulative with its applied fills (cheap)."""
    venue = meta.get("venue_filled")
    key = meta.get("marker_id")
    if venue is None or not key:
        return
    applied = _qty_sum(_num(meta.get("venue_filled_before")), abs(order.executed.size))
    entry = broker._direct_fill_gaps.get(key)
    if venue > applied + 1e-9:
        if entry is None:
            broker._direct_fill_gaps[key] = {
                "symbol": meta["symbol"],
                "ref": order.ref,
                "marker_id": key,
                "local_seq": meta.get("local_seq"),
                "venue_filled": venue,
                "applied": applied,
                "state": "watch",
                "deadline": _monotonic() + float(broker.p.direct_trade_match_window),
                "detected_at_utc": None,
            }
        else:
            entry.update(venue_filled=venue, applied=applied, ref=order.ref)
            broker._direct_publish_fill_gap(key, entry)
        return
    if entry is not None:
        del broker._direct_fill_gaps[key]
        if entry["state"] == "watch":
            return  # the fill followed within the window: never a gap
        stats = broker._direct_fill_gap_stats()
        stats["resolved"] += 1
        stats["open"].pop(key, None)
        _log.info(
            "direct fill gap on %s (local_seq %s) resolved: %s applied of venue cumulative %s",
            entry["symbol"],
            entry["local_seq"],
            applied,
            venue,
        )


def _direct_publish_fill_gap(broker, key: str, entry: Dict[str, Any]) -> None:
    if entry["state"] == "watch":
        return
    broker._direct_fill_gap_stats()["open"][key] = {
        name: entry[name] for name in ("symbol", "local_seq", "venue_filled", "applied", "state")
    }
    broker._direct_fill_gap_stats()["open"][key]["detected_at_utc"] = entry["detected_at_utc"]


def _direct_mark_fill_gap(broker, key: str, entry: Dict[str, Any], state: str) -> None:
    """Move one fill gap to ``reconcile`` or ``unresolved`` (blocks its symbol)."""
    previous, entry["state"] = entry["state"], state
    stats = broker._direct_fill_gap_stats()
    if previous == "watch":
        stats["detected"] += 1
        entry["detected_at_utc"] = _utc_text()
    if state == "unresolved" and previous != "unresolved":
        stats["unresolved"] += 1
    broker._direct_publish_fill_gap(key, entry)
    if previous != state:
        _log.warning(
            "direct fill gap on %s (local_seq %s): venue cumulative %s, applied %s; %s",
            entry["symbol"],
            entry["local_seq"],
            entry["venue_filled"],
            entry["applied"],
            (
                "symbol blocked, reconciling"
                if state == "reconcile"
                else "missing from the complete trade list, symbol stays blocked"
            ),
        )


def _direct_check_fill_gaps(broker) -> None:
    """After each event drain: open due fill gaps and ask for their read."""
    now = _monotonic()
    opened = False
    for key, entry in broker._direct_fill_gaps.items():
        if entry["state"] == "watch" and entry["deadline"] <= now:
            broker._direct_mark_fill_gap(key, entry, "reconcile")
            opened = True
    gap = broker._direct_return_gap
    if gap is not None:
        if gap.get("scope") == "fill" and not any(
            entry["state"] != "watch" for entry in broker._direct_fill_gaps.values()
        ):
            broker._direct_end_return_gap("completed", None)  # resolved by live returns
        elif opened:
            with broker._direct_day_switch_lock:
                broker._direct_gap_due = 0.0  # the pending gap's next read is due now
        return
    if (
        not broker._direct_on
        or broker._direct_day_switch is not None
        or broker._direct_global_block in _DAY_SWITCH_TERMINAL_BLOCKS
    ):
        return  # a pending switch reads first; its entries are asked for after it
    symbols = sorted(
        {e["symbol"] for e in broker._direct_fill_gaps.values() if e["state"] == "reconcile"}
    )
    if symbols:
        broker._direct_signal_return_gap("fill_gap", fill_gap_symbols=symbols)


def _direct_fill_gaps_after_read(broker, facts: Any, gap: Dict[str, Any]) -> bool:
    """After one applied reconcile read: still short -> unresolved; True retries."""
    retry = False
    for key, entry in list(broker._direct_fill_gaps.items()):
        if entry["state"] == "watch":
            continue  # its window has not passed: the late fill may still come
        ref = entry.get("ref")
        order = broker.orders.get(ref) if ref is not None else None
        meta = broker._direct_meta.get(ref) if ref is not None else None
        if order is not None and meta is not None:
            broker._direct_fill_progress(order, meta)
            if key not in broker._direct_fill_gaps:
                continue  # applied from the read
        broker._direct_mark_fill_gap(key, entry, "unresolved")
        if (
            order is not None
            and meta is not None
            and not meta.get("day_unknown")
            and (
                not broker._direct_require_offset
                or broker._direct_order_day(ref) == facts.trading_day
            )
        ):
            retry = True
    gap["fill_gaps_open"] = sorted(
        entry["symbol"] for entry in broker._direct_fill_gaps.values() if entry["state"] != "watch"
    )
    return retry


def _direct_open_restart_fill_gap(
    broker, marker: Dict[str, Any], event: Any, applied: float
) -> None:
    """Startup: a working own order whose cumulative exceeds the listed fills (blocked)."""
    key = marker["marker_id"]
    entry = {
        "symbol": str(event.symbol),
        "ref": None,  # set when the restored order is built
        "marker_id": key,
        "local_seq": marker.get("local_seq"),
        "venue_filled": _num(event.filled_qty),
        "applied": applied,
        "state": "watch",
        "deadline": 0.0,
        "detected_at_utc": None,
    }
    broker._direct_fill_gaps[key] = entry
    broker._direct_mark_fill_gap(key, entry, "reconcile")


def _direct_session_probe(broker) -> tuple:
    """``(session generation, trading day)`` of the provider session (local reads)."""
    provider = broker._direct_api.direct_writes().provider(broker._direct_exchange)
    read_generation = getattr(provider, "session_generation", None)
    read_day = getattr(provider, "trading_day", None)
    generation = read_generation() if callable(read_generation) else None
    day = read_day() if callable(read_day) else None
    return (
        generation if type(generation) is int else None,
        day if _valid_trading_day(day) else None,
    )


def _direct_day_switch_active(broker) -> bool:
    """A switch is pending; a provider session day other than ours starts one.

    Only routes that send an explicit offset (CTP) probe the provider day.
    """
    if broker._direct_day_switch is None and broker._direct_on and broker._direct_require_offset:
        try:
            _generation, day = broker._direct_session_probe()
        except Exception:
            day = None  # an unreadable session proves no change
        if day is not None:
            broker._direct_note_trading_day(day, "provider_session")
    return broker._direct_day_switch is not None


def _direct_day_bound_event(events: Any, keys: List[tuple], day: Any) -> Any:
    """The event with one of ``keys`` that belongs to trading day ``day``.

    Day-scoped keys (session triple, venue order id) need the event's own
    trading day to equal ``day``; client order ids only must not conflict.
    """
    if not day or not keys:
        return None
    wanted = set(keys)
    for event in events:
        if event.identity is None:
            continue
        fields = dict(event.identity.fields)
        matched = set(identity_keys(fields, event.identity.client_order_id)) & wanted
        if not matched:
            continue
        event_day = fields.get("trading_day") or event.trading_day
        if event_day is not None and str(event_day) != str(day):
            continue
        if event_day is None and any(key[0] != "c" for key in matched):
            continue
        return event
    return None


def _direct_day_switch_markers(broker, facts: Any, to_day: str, switch: Dict[str, Any]) -> None:
    """Old-day pending markers: verified by original identity and day, else UNKNOWN.

    A complete order list of the new day does not cover an older day:
    absence (or a GFD expiry) proves neither an end nor a non-send.
    """
    state = broker._direct_state
    working = tuple(facts.active_orders or ())
    every = tuple(getattr(facts, "orders", None) or ()) + working
    by_marker = {
        meta.get("marker_id"): ref
        for ref, meta in broker._direct_meta.items()
        if meta.get("marker_id")
    }
    for marker in state.pending.active():
        marker_id = marker["marker_id"]
        fields = dict(marker.get("native_identity") or {})
        day = fields.get("trading_day") or marker.get("trading_day")
        operation = marker.get("operation")
        if operation == "settlement_confirm":
            if day == to_day:
                continue  # this switch's own settlement step
            if marker.get("status") == "UNKNOWN":
                broker._direct_blocked["*"] = "pending_unknown"
                switch["unknown_markers"].append(marker_id)
            elif state.pending.mark(
                marker_id,
                "TERMINAL",
                final_status="superseded_trading_day",
                resolution_evidence="trading_day_switch",
            ):
                switch["superseded_markers"].append(marker_id)
            continue
        if operation != "place" or day == to_day:
            continue  # cancels follow their order; same-day orders their returns
        symbol = str(marker.get("symbol"))
        ref = by_marker.get(marker_id)
        order = broker.orders.get(ref) if ref is not None else None
        meta = broker._direct_meta.get(ref) if ref is not None else None
        if marker.get("status") == "UNKNOWN":
            broker._direct_blocked.setdefault(symbol, "pending_unknown")
            switch["unknown_markers"].append(marker_id)
            continue
        keys = identity_keys(fields, marker.get("client_order_id"))
        live = broker._direct_day_bound_event(working, keys, day)
        if live is not None and state.pending.mark(
            marker_id,
            "ACCEPTED",
            resolution_evidence="trading_day_switch_working_order",
            **({"order_sys_id": live.exchange_order_id} if live.exchange_order_id else {}),
        ):
            switch["verified_markers"].append(marker_id)
            continue
        ended = broker._direct_day_bound_event(every, keys, day)
        if (
            ended is not None
            and live is None
            and order is not None
            and meta is not None
            and order.alive()
            and broker._direct_switch_terminal(order, meta, ended)
        ):
            switch["resolved_markers"].append(marker_id)
            continue
        state.pending.mark(marker_id, "UNKNOWN", reason="previous_trading_day_unresolved")
        broker._direct_blocked[symbol] = "previous_day_pending_unknown"
        switch["unknown_markers"].append(marker_id)
        if meta is not None:
            meta["day_unknown"] = True
        if order is not None:
            order.addinfo(outcome_unknown=True, unresolved_trading_day=day)
        # A restore still waiting for its feed must not become a live order.
        broker._direct_deferred_restore = [
            item for item in broker._direct_deferred_restore if item[0]["marker_id"] != marker_id
        ]
        broker._direct_awaiting_bar = [
            item
            for item in broker._direct_awaiting_bar
            if not (item[0] == "restore" and item[1]["marker_id"] == marker_id)
        ]


def _direct_switch_terminal(broker, order: Order, meta: Dict[str, Any], event: Any) -> bool:
    """Project a verified terminal old-day order whose fills are all applied."""
    status = event.status.value if event.status is not None else None
    if status not in ("cancelled", "rejected"):
        return False
    if status == "rejected" and order.status not in (Order.Submitted, Order.Accepted):
        return False
    known = abs(order.executed.size) + _num(meta.get("venue_filled_before"))
    if abs(_num(event.filled_qty) - known) > 1e-9:
        return False  # fills still missing: only a trade record could prove them
    if status == "cancelled":
        order.cancel()
    else:
        order.addinfo(error_code=str(event.error_code or "venue_rejected"))
        order.reject(broker)
    broker.notify(order)
    broker._direct_mark(
        meta,
        "TERMINAL",
        final_status=status,
        resolution_evidence="trading_day_switch_order_query",
    )
    for marker in meta.pop("cancel_markers", []):
        broker._direct_state.pending.mark(marker, "TERMINAL", final_status="order_" + status)
    return True


def _direct_day_switch_positions(broker, facts: Any, to_day: str, switch: Dict[str, Any]) -> None:
    """New-day positions: totals per side, then the venue's today/yesterday split (D62-22).

    The venue split is authoritative when reported.  Without it the local
    conversion (everything becomes yesterday's) is used unless the venue
    calendar contradicts the new day; otherwise the split stays unknown.
    """
    venue: Dict[str, Dict[str, Any]] = {}
    for fact in facts.positions or ():
        fact = _leg_fact(fact)
        if fact is None:
            continue
        venue.setdefault(fact.symbol, {})[fact.side] = fact
        if fact.venue:
            broker._direct_symbol_venue[fact.symbol] = fact.venue
    busy = {
        meta["symbol"]
        for ref, meta in broker._direct_meta.items()
        if ref in broker.orders and broker.orders[ref].alive() and meta.get("identity") is not None
    }
    configured = {str(name) for name in (getattr(broker.store, "_sdk_routes", None) or {})}
    symbols = set(broker.long_positions) | set(broker.short_positions) | (configured & set(venue))
    for symbol in sorted(symbols):
        split = broker._direct_split_of(symbol)
        calendar = broker._direct_calendar_check(symbol, to_day)
        sources: Dict[str, str] = {}
        for side in ("long", "short"):
            leg = (
                broker.long_positions[symbol] if side == "long" else broker.short_positions[symbol]
            )
            local_total = abs(leg.size)
            fact = venue.get(symbol, {}).get(side)
            venue_total = fact.total if fact is not None else 0.0
            if abs(venue_total - local_total) > 1e-9:
                split["today"][side] = None
                split["yesterday"][side] = None
                entry = {"symbol": symbol, "side": side, "local": local_total}
                entry["venue"] = venue_total
                if symbol in busy:
                    # An in-flight fill may race the read: unknown until
                    # the next audit, never adopted nor blocked here.
                    switch["unverified_positions"].append(entry)
                    sources[side] = "unknown_in_flight"
                else:
                    switch["mismatches"].append(entry)
                    broker._direct_blocked[symbol] = "trading_day_switch_position_mismatch"
                    sources[side] = "mismatch"
                continue
            if fact is not None and (fact.today is not None or fact.yesterday is not None):
                split["today"][side] = fact.today
                split["yesterday"][side] = fact.yesterday
                sources[side] = "venue"
            elif not local_total:
                split["today"][side] = 0.0
                split["yesterday"][side] = 0.0
                sources[side] = "flat"
            elif calendar != "mismatch":
                split["today"][side] = 0.0
                split["yesterday"][side] = local_total
                sources[side] = "local_conversion"
            else:
                split["today"][side] = None
                split["yesterday"][side] = None
                sources[side] = "unknown"
        switch["split_sources"][symbol] = sources
        switch["calendar"][symbol] = calendar
        broker._direct_sync_net(symbol)


def _direct_day_switch_trades(broker, facts: Any, to_day: str) -> None:
    """Keep the applied-trade keys of the new day's confirmed trades.

    Trades applied before the switch was verified were keyed under the old
    day; those the venue lists for the new day stay de-duplicated.
    """
    applied: set = set()
    for keys in broker._direct_applied.values():
        applied.update(keys)
    for meta in broker._direct_meta.values():
        applied.update(meta.get("trade_keys") or ())
    carried: List[str] = []
    for trade in facts.trades or ():
        key = broker._direct_trade_key(trade)
        if key in applied and key not in carried:
            carried.append(key)
    cap = max(int(getattr(broker, "_direct_applied_trades_cap", _DIRECT_APPLIED_TRADES_CAP)), 1)
    broker._direct_applied_truncated = set()
    if len(carried) > cap:
        del carried[: len(carried) - cap]
        if to_day:
            broker._direct_applied_truncated.add(to_day)
    broker._direct_applied = {to_day: carried}
