"""Direct Broker return-gap, buffered-trade and day-scoped fill projections.

The existing pending state, Broker identity maps and SDK evidence remain the
authority. These helpers preserve finite rejection/UNKNOWN reasons and never
turn missing returns into proof of a remote outcome.
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace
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
_TRADE_OFFSETS = _CLOSE_OFFSETS | {"open"}
_SPLIT_VENUES = frozenset(("SHFE", "INE"))


def _direct_trade_contract(event, expected_side, bound_offset, *, require_bound):
    """Validate a fill against its local order and retain its original values."""
    if (
        not isinstance(expected_side, str)
        or expected_side not in ("buy", "sell")
        or not isinstance(event.side, str)
        or event.side not in ("buy", "sell")
    ):
        raise ValueError("direct_trade_side_unverified")
    if event.side != expected_side:
        raise ValueError("direct_trade_side_mismatch")
    offset = event.offset if event.offset is not None else bound_offset
    if not isinstance(offset, str) or offset not in _TRADE_OFFSETS:
        raise ValueError("direct_trade_offset_unverified")
    if bound_offset is None:
        if require_bound:
            raise ValueError("direct_trade_offset_mismatch")
    elif (
        not isinstance(bound_offset, str)
        or bound_offset not in _TRADE_OFFSETS
        or offset != bound_offset
    ):
        raise ValueError("direct_trade_offset_mismatch")
    return event if event.offset is not None else replace(event, offset=offset)


def _direct_invalid_trade_fence(broker, event, key, marker_id, reason, **binding):
    """Keep the actual return available even when its semantics are invalid."""
    identity = event.identity
    return _projection_begin(
        broker,
        "direct_trade",
        str(event.symbol),
        {
            "stage": "INVALID_EVENT",
            "reason": str(reason),
            "trade_key": key,
            "marker_id": str(marker_id or ""),
            "native_identity": identity.to_dict() if identity else None,
            "event": {
                "kind": event.kind.value,
                "exchange_name": event.exchange_name,
                "symbol": event.symbol,
                "side": event.side,
                "offset": event.offset,
                "trade_id": event.trade_id,
                "exchange_order_id": event.exchange_order_id,
                "trade_price": event.trade_price,
                "trade_qty": event.trade_qty,
                "trade_time": event.trade_time,
                "trading_day": event.trading_day,
                "session_generation": event.session_generation,
                "sequence": event.sequence,
            },
            **binding,
        },
    )


def _monotonic():
    from . import _btapi_direct_mode as mode

    return mode._monotonic()


def _max_buffered_trades():
    from . import _btapi_direct_mode as mode

    return mode._MAX_BUFFERED_TRADES


_DIRECT_APPLIED_TRADES_CAP = 5000
_DIRECT_APPLIED_TRADES_TRUNCATED_SENTINEL = "__APPLIED_TRADES_TRUNCATED__"
_DAY_SWITCH_TERMINAL_BLOCKS = frozenset(("trading_day_regressed", "account_binding_mismatch"))


def _projection_begin(broker, kind: str, symbol: str, identity: dict) -> str:
    """Persist the incomplete local projection before its first mutation."""
    fences = getattr(broker, "_direct_projection_fences", None)
    if fences is None:
        fences = broker._direct_projection_fences = {}
    if any(
        entry["symbol"] == symbol and _projection_fence_blocks(broker, key, entry)
        for key, entry in fences.items()
    ):
        raise RuntimeError("projection requires reconciliation")
    digest = hashlib.sha256(repr((kind, symbol, identity)).encode("utf-8")).hexdigest()
    key = kind + ":" + digest
    fences[key] = {"kind": kind, "symbol": symbol, "identity": identity, "phase": "IN_PROGRESS"}
    try:
        broker._direct_write_snapshot()
    except BaseException:
        fences.pop(key, None)
        raise
    return key


def _projection_end(broker, key: str) -> None:
    fences = broker._direct_projection_fences
    fence = fences.pop(key)
    try:
        broker._direct_write_snapshot()
    except BaseException:
        fences[key] = fence
        raise


def _projection_update(broker, key: str, **values: Any) -> None:
    """Durably advance the intent before a mutation; revert on write error."""
    fence = broker._direct_projection_fences[key]
    previous = copy.deepcopy(fence["identity"])
    fence["identity"].update(values)
    try:
        broker._direct_write_snapshot()
    except BaseException:
        fence["identity"] = previous
        raise


def _position_view(position: Any) -> dict:
    result = {}
    for name in (
        "size",
        "price",
        "price_orig",
        "adjbase",
        "upopened",
        "upclosed",
        "datetime",
        "updt",
    ):
        value = getattr(position, name, None)
        if value is not None and hasattr(value, "isoformat"):
            value = value.isoformat()
        result[name] = value
    return result


def _symbol_view(broker, symbol: str) -> dict:
    """The complete local legs, split, net and venue used by fill projection."""
    return {
        "long": _position_view(broker.long_positions[symbol]),
        "short": _position_view(broker.short_positions[symbol]),
        "net": _position_view(broker.positions[symbol]),
        "split": copy.deepcopy(broker._direct_split_of(symbol)),
        "venue": broker._direct_symbol_venue.get(symbol),
    }


def _target_symbol_view(broker, symbol, before, side, signed_position, offset, size, venue):
    """Compute the built-in BT projection on detached objects only."""
    from ._broker_account_positions import _apply_signed_position

    result = copy.deepcopy(before)
    leg = (
        broker.long_positions[symbol] if side == "long" else broker.short_positions[symbol]
    ).clone()
    _apply_signed_position(broker, side, leg, signed_position)
    result[side] = _position_view(leg)
    split = result["split"]
    qty = abs(size)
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
        split["today"][side] = split["yesterday"][side] = None
    if venue and result["venue"] is None:
        result["venue"] = str(venue)
    long_size, short_size = abs(result["long"]["size"]), abs(result["short"]["size"])
    net = _qty_sum(long_size, -short_size) if long_size and short_size else long_size - short_size
    result["net"]["size"] = net
    result["net"]["price"] = (
        result["long"]["price"] if net > 0 else (result["short"]["price"] if net < 0 else 0.0)
    )
    return result


def _order_execution_view(executed: Any) -> dict:
    names = (
        "dt",
        "size",
        "remsize",
        "price",
        "value",
        "comm",
        "pnl",
        "margin",
        "psize",
        "pprice",
        "p1",
        "p2",
    )
    bit_names = (
        "dt",
        "size",
        "price",
        "closed",
        "closedvalue",
        "closedcomm",
        "opened",
        "openedvalue",
        "openedcomm",
        "pnl",
        "psize",
        "pprice",
    )
    bits = [
        {
            name: None if getattr(bit, name) is None else float(getattr(bit, name))
            for name in bit_names
        }
        for bit in executed.exbits
    ]
    encoded = json.dumps(bits, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    return {
        "values": {name: getattr(executed, name, None) for name in names},
        "bits_count": len(bits),
        "bits_sha256": hashlib.sha256(encoded).hexdigest(),
    }


def _order_binding_view(order: Order) -> dict:
    def value(item):
        if item is None or type(item) in (str, bool, int, float):
            return item
        if type(item) in (tuple, list):
            return [value(part) for part in item]
        raise ValueError("unsupported order binding")

    return {
        "ref": int(order.ref),
        "size": value(order.size),
        "side": "buy" if order.isbuy() else "sell",
        "price": value(order.price),
        "pricelimit": value(order.pricelimit),
        "exectype": value(order.exectype),
        "tradeid": value(order.tradeid),
    }


def _target_order_view(order: Order, execution: dict) -> dict:
    """Compute standard OrderData execution without changing the live order."""
    target = copy.deepcopy(order.executed)
    target.add(
        *(
            execution[name]
            for name in (
                "dt",
                "size",
                "price",
                "closed",
                "closedvalue",
                "closedcomm",
                "opened",
                "openedvalue",
                "openedcomm",
                "pnl",
                "psize",
                "pprice",
            )
        )
    )
    target.margin = execution["margin"]
    _exact_execution(
        SimpleNamespace(executed=target, size=order.size), order.executed.size, execution["size"]
    )
    return _order_execution_view(target)


def _queued_projection_notice(broker, order, fence_id, recovery, expected_after) -> bool:
    """Prove a single clone is already queued and journaled; never clone again."""
    expected_clone = copy.deepcopy(expected_after)
    expected_clone["values"]["p1"] = expected_after["values"]["p2"]
    expected_clone["values"]["p2"] = expected_after["bits_count"]
    if _order_execution_view(order.executed) != expected_clone:
        return False
    matches = [
        item
        for item in broker.notifs
        if getattr(getattr(item, "info", None), "get", lambda *_: None)("direct_projection_fence")
        == fence_id
    ]
    if len(matches) != 1:
        return False
    notice = matches[0]
    if (
        getattr(notice, "owner", None) is not order.owner
        or getattr(notice, "data", None) is not order.data
        or getattr(notice, "ref", None) != order.ref
        or _order_execution_view(notice.executed) != expected_clone
    ):
        return False
    event_id = getattr(notice, "notification_id", None)
    if not isinstance(event_id, str) or not event_id:
        return False
    from ._btapi_strategy_events import _order_identity, _order_record

    identity = _order_identity(notice, recovery.nonce)
    expected_record = _order_record(notice, identity)
    if recovery.order_event_id(recovery.generation, identity, expected_record) != event_id:
        return False
    entries = [
        entry for entry in recovery.journal.pending(limit=4096) if entry.event_id == event_id
    ]
    return (
        len(entries) == 1
        and entries[0].kind == "order"
        and json.loads(entries[0].payload) == expected_record
    )


def _routed_delta_key(delta: Any) -> str:
    return "routed:" + hashlib.sha256(str(delta.delta_key).encode("utf-8")).hexdigest()


def _projection_fence_blocks(broker, key: str, fence: dict) -> bool:
    return not (
        fence["kind"] == "strategy_graph_guard"
        and key in getattr(broker, "_direct_active_graph_guards", ())
    )


def _projection_binding(broker, order, meta) -> dict:
    recovery = (getattr(broker, "_strategy_notification_recovery", None) or {}).get(
        id(getattr(order, "owner", None))
    )
    feed_name = getattr(order.data, "_name", None)
    return {
        "strategy_uuid": broker._direct_uuid,
        "exchange_name": broker._direct_exchange,
        "journal_generation": getattr(recovery, "generation", None),
        "feed_name": feed_name if type(feed_name) is str else None,
        "local_seq": meta.get("local_seq"),
    }


def _direct_runtime_binding(broker, order, meta):
    recovery = (getattr(broker, "_strategy_notification_recovery", None) or {}).get(
        id(getattr(order, "owner", None))
    )
    return (
        order,
        order.data,
        order.owner,
        recovery,
        getattr(recovery, "generation", None),
        meta.get("marker_id"),
        meta.get("identity"),
        broker._direct_state,
    )


def _same_direct_runtime_binding(left, right):
    return (
        len(left) == len(right) == 8
        and all(left[i] is right[i] for i in (0, 1, 2, 3, 6, 7))
        and left[4] == right[4]
        and left[5] == right[5]
    )


def _projection_prepare_notification(broker, order: Order, key: str, stable_id: str) -> bool:
    """Bind an explicitly configured durable strategy journal to the fence."""
    recoveries = getattr(broker, "_strategy_notification_recovery", None) or {}
    owner = getattr(order, "owner", None)
    recovery = recoveries.get(id(owner)) if owner is not None else None
    if recovery is None:
        return False
    if recovery.state != "ACTIVE":
        raise RuntimeError("strategy notification recovery is unavailable")
    # A notification journal recovers callbacks, not the running Strategy's
    # Trade graph. Keep a durable per-symbol restart guard until a separate
    # graph restoration contract can prove the graph was rebuilt.
    symbol = broker._direct_projection_fences[key]["symbol"]
    identity = {"strategy_uuid": broker._direct_uuid, "generation": recovery.generation}
    guard_key = (
        "strategy_graph:" + hashlib.sha256(repr((symbol, identity)).encode("utf-8")).hexdigest()
    )
    fences = broker._direct_projection_fences
    existing = fences.get(guard_key)
    guard = {
        "kind": "strategy_graph_guard",
        "symbol": symbol,
        "identity": identity,
        "phase": "IN_PROGRESS",
    }
    if existing is not None and existing != guard:
        raise RuntimeError("strategy_graph_guard_conflict")
    fences[guard_key] = guard
    try:
        broker._direct_write_snapshot()
    except BaseException:
        if existing is None:
            fences.pop(guard_key, None)
        raise
    active = getattr(broker, "_direct_active_graph_guards", None)
    if active is None:
        active = broker._direct_active_graph_guards = set()
    active.add(guard_key)
    order.addinfo(
        direct_projection_fence=key,
        direct_projection_identity=stable_id,
    )
    broker._direct_blocked[broker._direct_projection_fences[key]["symbol"]] = (
        "projection_notification_pending"
    )
    return True


def _remember_applied_key(broker, key: str) -> None:
    day = broker._direct_trading_day or ""
    keys = broker._direct_applied.setdefault(day, [])
    if key not in keys:
        keys.append(key)
    cap = max(int(getattr(broker, "_direct_applied_trades_cap", _DIRECT_APPLIED_TRADES_CAP)), 1)
    if len(keys) > cap:
        del keys[: len(keys) - cap]
        broker._direct_applied_truncated.add(day)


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
    if (
        event.side not in ("buy", "sell")
        or not isinstance(event.offset, str)
        or event.offset not in _TRADE_OFFSETS
    ):
        raise ValueError("direct_trade_contract_unverified")
    symbol = event.symbol
    qty = abs(_num(event.trade_qty))
    price = _num(event.trade_price)
    buy = event.side == "buy"
    offset = event.offset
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
    """Freeze a failed projection and retain its event; do not blind-replay it."""
    key = broker._direct_trade_key(event)
    failed = meta.setdefault("projection_failures", {})
    if key in failed:
        return
    start = meta.setdefault("projection_start_bindings", {})
    start.setdefault(key, _direct_runtime_binding(broker, order, meta))
    try:
        _direct_apply_trade_once(broker, order, meta, event)
    except Exception:
        failed[key] = event
        meta.setdefault("projection_failure_bindings", {})[key] = start[key]
        broker._direct_blocked[meta["symbol"]] = "trade_projection_unknown"
        order.addinfo(outcome_unknown=True, trade_projection_error=True)
        marker_id = meta.get("marker_id")
        if marker_id:
            broker._direct_state.pending.mark(
                marker_id, "UNKNOWN", reason="trade_projection_unknown", trade_key=key
            )
        raise
    else:
        start.pop(key, None)


def recover_direct_trade_projection(broker, order: Order) -> str:
    """Recover a verifiable failed fill under its original bound journal.

    A pre-mutation failure can be retried. An already-projected order can
    have its durable notification retried only when the saved economics,
    execution bit and current position all agree. Ambiguous phases are refused.
    No SDK write is issued and no UNKNOWN marker is resolved here.
    """
    with broker._direct_lock:
        if not broker._direct_on or broker.orders.get(order.ref) is not order:
            raise RuntimeError("direct_projection_order_binding_changed")
        meta = broker._direct_meta.get(order.ref)
        failures = {} if meta is None else meta.get("projection_failures", {})
        if len(failures) != 1:
            raise RuntimeError("direct_projection_failure_not_unique")
        key, event = next(iter(failures.items()))
        binding = meta.get("projection_failure_bindings", {}).get(key)
        recovery = (getattr(broker, "_strategy_notification_recovery", None) or {}).get(
            id(order.owner)
        )
        if not binding:
            raise RuntimeError("direct_projection_binding_unverified")
        saved_order, data, owner, saved_recovery, generation, marker_id, identity, saved_state = (
            binding
        )
        if (
            saved_order is not order
            or data is not order.data
            or owner is not order.owner
            or recovery is None
            or recovery is not saved_recovery
            or recovery.state != "ACTIVE"
            or recovery.generation != generation
            or meta.get("marker_id") != marker_id
            or meta.get("identity") is not identity
            or broker._direct_state is not saved_state
            or broker._direct_data_for_symbol(meta["symbol"]) is not order.data
            or broker._direct_symbol(order.data) != event.symbol
            or broker._direct_order_for_event(event) is not order
            or (broker._direct_strategy is not None and broker._direct_strategy is not order.owner)
        ):
            raise RuntimeError("direct_projection_binding_unverified")
        marker = broker._direct_state.pending.get(marker_id) if marker_id else None
        if (
            not marker
            or marker.get("status") != "UNKNOWN"
            or (marker.get("facts") or {}).get("reason") != "trade_projection_unknown"
        ):
            raise RuntimeError("direct_projection_marker_unverified")
        fences = {
            fence_id: fence
            for fence_id, fence in getattr(broker, "_direct_projection_fences", {}).items()
            if fence["kind"] == "direct_trade"
            and fence["symbol"] == meta["symbol"]
            and fence["identity"].get("trade_key") == key
        }
        if len(fences) != 1:
            raise RuntimeError("direct_projection_phase_unverified")
        fence_id, fence = next(iter(fences.items()))
        intent = fence["identity"]
        if intent.get("binding") != _projection_binding(broker, order, meta) or intent.get(
            "order_contract"
        ) != _order_binding_view(order):
            raise RuntimeError("direct_projection_binding_unverified")
        if intent.get("stage") not in ("PREPARED", "READY"):
            raise RuntimeError("direct_projection_phase_unverified")
        effective_event = _direct_trade_contract(
            event,
            "buy" if order.isbuy() else "sell",
            meta.get("offset"),
            require_bound=broker._direct_require_offset,
        )
        symbol_before = intent.get("symbol_before")
        order_before = intent.get("order_before")
        symbol_now = _symbol_view(broker, event.symbol)
        order_now = _order_execution_view(order.executed)
        applied = key in broker._direct_applied_set()
        in_order = key in meta.get("trade_keys", ())
        if intent.get("stage") == "PREPARED":
            if (
                symbol_now != symbol_before
                or order_now != order_before
                or order.status != intent["order"]["status"]
                or applied
                or in_order
            ):
                raise RuntimeError("direct_projection_phase_unverified")
            _direct_apply_trade_once(broker, order, meta, event, resume_fence=fence_id)
            failures.pop(key)
            meta["projection_failure_bindings"].pop(key, None)
            meta.get("projection_start_bindings", {}).pop(key, None)
            return "NOTIFICATION_PENDING"
        if intent.get("stage") != "READY":
            raise RuntimeError("direct_projection_phase_unverified")
        commission_binding = meta.get("direct_projection_commission_binding")
        if not commission_binding:
            raise RuntimeError("direct_projection_commission_unverified")
        original_commission, prepared_commission = commission_binding
        if order.comminfo is not original_commission and order.comminfo is not prepared_commission:
            raise RuntimeError("direct_projection_commission_unverified")
        if broker.getcommissioninfo(order.data) is not prepared_commission:
            raise RuntimeError("direct_projection_commission_unverified")
        if (
            _symbol_view(broker, event.symbol) != symbol_now
            or _order_execution_view(order.executed) != order_now
            or _order_binding_view(order) != intent["order_contract"]
        ):
            raise RuntimeError("direct_projection_phase_unverified")
        symbol_after, order_after = intent["symbol_after"], intent["order_after"]
        if symbol_before == symbol_after or order_before == order_after:
            raise RuntimeError("direct_projection_phase_unverified")
        if (
            symbol_now == symbol_after
            and applied
            and in_order
            and order_now != order_after
            and _queued_projection_notice(broker, order, fence_id, recovery, order_after)
        ):
            failures.pop(key)
            meta["projection_failure_bindings"].pop(key, None)
            meta.get("projection_start_bindings", {}).pop(key, None)
            return "NOTIFICATION_PENDING"
        if order_now == order_before and order.status != intent["order"]["status"]:
            raise RuntimeError("direct_projection_phase_unverified")
        if symbol_now == symbol_before and order_now == order_before and not applied:
            meta["trade_keys"].add(key)
            in_order = True
            broker._direct_apply_trade_to_legs(effective_event)
            symbol_now = _symbol_view(broker, event.symbol)
        if symbol_now != symbol_after:
            raise RuntimeError("direct_projection_phase_unverified")
        if order.comminfo is None:
            order.addcomminfo(prepared_commission)
        if order.comminfo is not prepared_commission:
            raise RuntimeError("direct_projection_commission_unverified")
        if order_now == order_before:
            if not in_order:
                raise RuntimeError("direct_projection_phase_unverified")
            if not applied:
                broker._direct_remember_trade(event)
            execution = intent["execution"]
            before = order.executed.size
            order.execute(
                *(
                    execution[name]
                    for name in (
                        "dt",
                        "size",
                        "price",
                        "closed",
                        "closedvalue",
                        "closedcomm",
                        "opened",
                        "openedvalue",
                        "openedcomm",
                        "margin",
                        "pnl",
                        "psize",
                        "pprice",
                    )
                )
            )
            _exact_execution(order, before, execution["size"])
            order_now = _order_execution_view(order.executed)
        elif not applied or not in_order:
            raise RuntimeError("direct_projection_phase_unverified")
        if order_now != order_after:
            raise RuntimeError("direct_projection_phase_unverified")
        expected_status = Order.Partial if order.executed.remsize else Order.Completed
        if order.status not in (intent["order"]["status"], expected_status):
            raise RuntimeError("direct_projection_phase_unverified")
        if order.executed.remsize:
            order.partial()
        else:
            order.completed()
        broker._direct_write_snapshot()
        _projection_prepare_notification(
            broker, order, fence_id, "direct:" + str(meta.get("marker_id") or key)
        )
        broker.notify(order)
        if recovery.state != "ACTIVE":
            raise RuntimeError("strategy notification journal failed")
        if not order.executed.remsize:
            broker._direct_mark(meta, "TERMINAL", final_status="filled")
        if "venue_filled" in meta:
            broker._direct_fill_progress(order, meta)
        if meta.get("pending_terminal") == "cancelled" and order.alive():
            filled = abs(order.executed.size)
            if filled + 1e-9 >= _num(meta.get("pending_filled", filled)):
                broker._direct_finish(order, meta, "cancelled")
        failures.pop(key)
        meta["projection_failure_bindings"].pop(key, None)
        meta.get("projection_start_bindings", {}).pop(key, None)
        return "NOTIFICATION_PENDING"


def _direct_apply_trade_once(
    broker, order: Order, meta: Dict[str, Any], event: Any, *, resume_fence=None
) -> None:
    key = broker._direct_trade_key(event)
    try:
        effective_event = _direct_trade_contract(
            event,
            "buy" if order.isbuy() else "sell",
            meta.get("offset"),
            require_bound=broker._direct_require_offset,
        )
    except ValueError as exc:
        if resume_fence is None:
            _direct_invalid_trade_fence(
                broker,
                event,
                key,
                meta.get("marker_id"),
                exc,
                binding=_projection_binding(broker, order, meta),
                order_contract=_order_binding_view(order),
            )
        raise
    if key in meta["trade_keys"] or key in broker._direct_applied_set():
        return  # duplicate return
    # Compute all user-provided commission methods against a cloned position
    # before changing either the position or its durable de-duplication key.
    buy = event.side == "buy"
    offset = effective_event.offset
    side = ("long" if buy else "short") if offset == "open" else ("short" if buy else "long")
    leg = (
        broker.long_positions[event.symbol]
        if side == "long"
        else broker.short_positions[event.symbol]
    )
    data = order.data
    initial_comminfo = order.comminfo
    symbol_before = _symbol_view(broker, event.symbol)
    order_before = _order_execution_view(order.executed)
    identity = event.identity
    fence_key = resume_fence or _projection_begin(
        broker,
        "direct_trade",
        str(event.symbol),
        {
            "stage": "PREPARED",
            "trade_key": key,
            "trade_id": str(event.trade_id or ""),
            "trading_day": str(getattr(event, "trading_day", None) or ""),
            "exchange_order_id": str(event.exchange_order_id or ""),
            "client_order_id": str(identity.client_order_id or "") if identity else "",
            "native_identity": identity.to_dict() if identity else None,
            "event": {
                "kind": event.kind.value,
                "exchange_name": event.exchange_name,
                "symbol": event.symbol,
                "side": event.side,
                "offset": event.offset,
                "trade_id": event.trade_id,
                "exchange_order_id": event.exchange_order_id,
                "trade_price": event.trade_price,
                "trade_qty": event.trade_qty,
                "trade_time": event.trade_time,
                "trading_day": event.trading_day,
                "session_generation": event.session_generation,
                "sequence": event.sequence,
            },
            "side": str(event.side),
            "offset": offset,
            "quantity": str(event.trade_qty),
            "price": str(event.trade_price),
            "marker_id": str(meta.get("marker_id") or ""),
            "binding": _projection_binding(broker, order, meta),
            "order_contract": _order_binding_view(order),
            "order": {
                "ref": int(order.ref),
                "original_ref": int(order.info.get("original_ref") or order.ref),
                "size": float(order.size),
                "executed_before": float(order.executed.size),
                "remaining_before": float(order.executed.remsize),
                "status": int(order.status),
            },
            "symbol_before": symbol_before,
            "order_before": order_before,
        },
    )
    before_price = leg.price
    signed = broker._make_signed_position(side, leg)
    size = abs(_num(event.trade_qty)) * (1 if buy else -1)
    price = _num(event.trade_price)
    before = signed.size
    psize, pprice, opened, closed = _exact_leg_update(
        signed, before, size, signed.update(size, price)
    )
    comminfo = broker.getcommissioninfo(data)
    closedvalue = comminfo.getoperationcost(closed, before_price) if closed else 0.0
    closedcomm = comminfo.getcommission(closed, price) if closed else 0.0
    openedvalue = comminfo.getoperationcost(opened, price) if opened else 0.0
    openedcomm = comminfo.getcommission(opened, price) if opened else 0.0
    pnl = comminfo.profitandloss(-closed, before_price, price) if closed else 0.0
    margin = comminfo.getvaluesize(size, price)
    dt = data.datetime[0] if len(data) else 0.0
    if order.comminfo is not initial_comminfo or (
        initial_comminfo is not None and initial_comminfo is not comminfo
    ):
        raise RuntimeError("direct_projection_commission_unverified")
    meta["direct_projection_commission_binding"] = (initial_comminfo, comminfo)
    execution = {
        "dt": float(dt),
        "size": float(size),
        "price": float(price),
        "closed": float(closed),
        "closedvalue": float(closedvalue),
        "closedcomm": float(closedcomm),
        "opened": float(opened),
        "openedvalue": float(openedvalue),
        "openedcomm": float(openedcomm),
        "margin": float(margin),
        "pnl": float(pnl),
        "psize": float(psize),
        "pprice": float(pprice),
    }
    venue = dict(identity.fields).get("exchange_id") if identity else None
    if (
        not _same_direct_runtime_binding(
            meta["projection_start_bindings"][key], _direct_runtime_binding(broker, order, meta)
        )
        or _symbol_view(broker, event.symbol) != symbol_before
        or _order_execution_view(order.executed) != order_before
        or order.status
        != broker._direct_projection_fences[fence_key]["identity"]["order"]["status"]
        or _order_binding_view(order)
        != broker._direct_projection_fences[fence_key]["identity"]["order_contract"]
        or key in meta["trade_keys"]
        or key in broker._direct_applied_set()
    ):
        raise RuntimeError("direct_projection_prestate_changed")
    _projection_update(
        broker,
        fence_key,
        stage="READY",
        execution=execution,
        symbol_after=_target_symbol_view(
            broker, event.symbol, symbol_before, side, signed, offset, size, venue
        ),
        order_after=_target_order_view(order, execution),
    )
    # From here any exception is treated as an unknown partial projection;
    # the wrapper freezes the symbol and retains the event for reconciliation.
    meta["trade_keys"].add(key)
    broker._direct_apply_trade_to_legs(effective_event)
    if (
        _symbol_view(broker, event.symbol)
        != broker._direct_projection_fences[fence_key]["identity"]["symbol_after"]
    ):
        raise RuntimeError("direct_projection_position_changed")
    broker._direct_remember_trade(event)
    if order.comminfo is None:
        order.addcomminfo(comminfo)
    if order.comminfo is not comminfo:
        raise RuntimeError("direct_projection_commission_unverified")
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
    if (
        _order_execution_view(order.executed)
        != broker._direct_projection_fences[fence_key]["identity"]["order_after"]
    ):
        raise RuntimeError("direct_projection_order_changed")
    if order.executed.remsize:
        order.partial()
    else:
        order.completed()
    broker._direct_write_snapshot()
    held = _projection_prepare_notification(
        broker, order, fence_key, "direct:" + str(meta.get("marker_id") or key)
    )
    broker.notify(order)
    if held:
        recovery = broker._strategy_notification_recovery[id(order.owner)]
        if recovery.state != "ACTIVE":
            raise RuntimeError("strategy notification journal failed")
    if not order.executed.remsize:
        broker._direct_mark(meta, "TERMINAL", final_status="filled")
    if "venue_filled" in meta:
        broker._direct_fill_progress(order, meta)
    if meta.get("pending_terminal") == "cancelled" and order.alive():
        filled = abs(order.executed.size)
        if filled + 1e-9 >= _num(meta.get("pending_filled", filled)):
            broker._direct_finish(order, meta, "cancelled")
    if not held:
        _projection_end(broker, fence_key)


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
    payload = {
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
    fences = getattr(broker, "_direct_projection_fences", None)
    if fences:
        payload["projection_fences"] = dict(fences)
    state.snapshot.write(payload)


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
