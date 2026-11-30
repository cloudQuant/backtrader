"""Direct Broker adapters for explicitly injected Execution parent facts.

The Execution owner retains routing, durable claims and provider authority.
These functions only project validated read-model facts through the existing
Broker ports; an absent port keeps the pre-existing Direct behavior.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple

from ...order import Order
from ...utils.log_message import get_logger, throttled_warning
from ._direct_helpers import _exact_execution, _exact_leg_update, _qty_sum
from ._direct_fills_gaps import (
    _projection_begin,
    _projection_binding,
    _projection_end,
    _projection_fence_blocks,
    _projection_prepare_notification,
    _projection_update,
    _queued_projection_notice,
    _remember_applied_key,
    _routed_delta_key,
    _order_execution_view,
    _order_binding_view,
    _symbol_view,
    _target_order_view,
    _target_symbol_view,
)

_log = get_logger("backtrader.brokers.btapibroker._btapi_direct_mode")
_SPLIT_VENUES = frozenset(("SHFE", "INE"))


def _direct_execution_routing(broker) -> Any:
    """The Store's composed SDK routing selection, or ``None``.

    ``None`` keeps every existing behaviour: no routing module is imported
    and no request field changes. A selection exists only when the Store
    proved a parsed configuration, an injected Execution parent port and
    its own strategy directory.
    """
    return getattr(broker.store, "execution_routing_selection", None)


def _direct_execution_intent_identity(broker, meta: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """The stable Execution request key and account scope of one place.

    The key is a pure function of the durable strategy UUID, the configured
    Gateway run id and the durable strategy-local sequence number: a restart
    of the same intent (a restored or replayed order) reproduces it exactly,
    and a new intent always takes a new sequence number. It contains no
    process-local value and no clock. The run id contributes through a
    digest prefix so the key stays inside the neutral request-ref grammar.
    """
    selection = broker._direct_execution_routing()
    if selection is None:
        return None
    uuid_text = (broker._direct_uuid or "").replace("-", "")
    sequence = meta.get("local_seq")
    route_scope = getattr(getattr(selection, "route", None), "scope", None)
    run_id = getattr(route_scope, "run_id", None)
    account_scope = getattr(getattr(selection, "binding", None), "account_scope", None)
    if (
        not uuid_text
        or type(sequence) is not int
        or sequence <= 0
        or type(run_id) is not str
        or not run_id
        or type(account_scope) is not str
        or not account_scope
    ):
        return None
    digest = hashlib.sha256(run_id.encode("utf-8")).hexdigest()[:16]
    return f"bt-{uuid_text}-{digest}-{sequence}", account_scope


def _direct_routed_place_outcome(
    broker, order: Order, meta: Dict[str, Any], outcome: Any
) -> Optional[Order]:
    """Classify one SDK place reply for a routing-selected order.

    ``None`` means the SDK ran the existing direct implementation
    (``DIRECT_PATH``) and the caller continues with its own
    ``DirectWriteOutcome`` handling. A reply that is neither shape is a
    local refusal: nothing is assumed and nothing is resent.
    """
    from bt_api_py.direct_write import DirectWriteOutcome
    from bt_api_py.execution_routing import ExecutionRoutingResult

    if type(outcome) is DirectWriteOutcome:
        return None
    if type(outcome) is not ExecutionRoutingResult:
        return broker._direct_reject(order, "execution_reply_invalid")
    return broker._direct_apply_routed_place(order, meta, outcome)


def _direct_apply_routed_place(broker, order: Order, meta: Dict[str, Any], result: Any) -> Order:
    """Project one routed parent result onto this order without inventing facts.

    An accepted or locally prepared parent has no venue order, native
    identity, marker or fill, so the order stays Submitted until an
    authoritative parent projection exists. ``EXECUTION_UNKNOWN`` also
    keeps it Submitted with a finite reason; the SDK router replays that
    outcome for the same key and never resends. Rejected and unavailable
    results are local rejections. No outcome falls back to a direct send.
    """
    from bt_api_py.execution_routing import ExecutionRoutingOutcome

    key = meta.get("execution_request_key")
    meta["execution_routed"] = True
    meta["execution_routing"] = {
        "outcome": result.outcome.value,
        "code": result.code,
        "request_id": result.request_id,
        "request_sha256": result.request_sha256,
        "parent_ref": result.parent_ref,
        "execution_state": result.execution_state,
        "request_key": key,
    }
    order.addinfo(
        execution_routing_outcome=result.outcome.value,
        execution_routing_code=result.code,
        execution_parent_ref=result.parent_ref,
        execution_request_id=result.request_id,
        execution_request_sha256=result.request_sha256,
        execution_request_key=key,
    )
    outcome = result.outcome
    if outcome in (
        ExecutionRoutingOutcome.EXECUTION_ACCEPTED,
        ExecutionRoutingOutcome.EXECUTION_LOCAL_RECEIPT,
    ):
        if outcome is ExecutionRoutingOutcome.EXECUTION_LOCAL_RECEIPT:
            # A durable local receipt is not a Gateway or venue acceptance.
            meta["execution_prepared"] = True
            order.addinfo(execution_prepared=True)
        order.submit(broker)
        broker.notify(order)
        return order
    if outcome is ExecutionRoutingOutcome.EXECUTION_UNKNOWN:
        meta["unknown"] = True
        order.addinfo(
            outcome_unknown=True,
            execution_routing_code=result.code or "EXECUTION_UNKNOWN",
        )
        order.submit(broker)
        broker.notify(order)
        return order
    if outcome is ExecutionRoutingOutcome.EXECUTION_UNAVAILABLE:
        return broker._direct_reject(
            order, "execution_unavailable:" + str(result.code or "EXECUTION_UNAVAILABLE")
        )
    if outcome is ExecutionRoutingOutcome.EXECUTION_REJECTED:
        return broker._direct_reject(
            order, "execution_rejected:" + str(result.code or "EXECUTION_REJECTED")
        )
    # DIRECT_PATH (never returned by a routed place) and cancel-only
    # outcomes cannot describe this place: a finite local refusal.
    return broker._direct_reject(order, "execution_outcome_unsupported:" + result.outcome.value)


def _direct_execution_facts_port(broker) -> Any:
    """The explicitly injected read-only parent facts port, or ``None``.

    ``None`` keeps every existing behaviour: no projection is constructed,
    no fact is read and no order state changes.  The port is not inferred
    from the Store or the SDK; it must be configured explicitly.
    """
    if broker._direct_execution_facts_overridden:
        return broker._direct_execution_facts_override
    return getattr(broker.p, "direct_execution_facts", None)


def set_direct_execution_facts_port(broker, port: Any) -> None:
    """Inject/replace the read-only facts port explicitly (``None`` disables).

    Disabling drops the projection instance (a later re-enable rebuilds it
    from the injected facts); it never sends, cancels or terminalizes
    anything.
    """
    with broker._direct_lock:
        broker._direct_execution_facts_overridden = True
        broker._direct_execution_facts_override = port
        broker._direct_execution_app = None
        broker._direct_execution_app_port = None


def _direct_execution_application(broker) -> Any:
    """The projection application for the configured port, or ``None``."""
    port = broker._direct_execution_facts_port()
    if port is None:
        broker._direct_execution_app = None
        broker._direct_execution_app_port = None
        return None
    if broker._direct_execution_app is not None and broker._direct_execution_app_port is port:
        return broker._direct_execution_app
    from ._execution_routing_apply import ExecutionRoutingApplication

    restore = broker._direct_execution_projection_restore
    application = ExecutionRoutingApplication(
        facts=port,
        on_fact=broker._direct_projected_fact,
        on_notification=broker._direct_projected_notification,
        on_delta=broker._direct_projected_delta,
        interval=broker.p.direct_execution_projection_interval,
        max_orders=broker.p.direct_execution_projection_max_orders,
        restore=restore,
    )
    broker._direct_execution_projection_restore = None
    broker._direct_execution_app = application
    broker._direct_execution_app_port = port
    return broker._direct_execution_app


def _direct_execution_registry(broker, app: Any) -> None:
    """Register every live routed parent this Broker still holds.

    The binding is the declared BT intent of the real order; the persisted
    Execution metadata (request id, parent ref, request key) comes from the
    routing result recorded when the parent was placed.  A parent without a
    provable request id is left unregistered with a finite code.
    """
    for ref, meta in broker._direct_meta.items():
        if not meta.get("execution_routed"):
            continue
        order = broker.orders.get(ref)
        if order is None or not order.alive():
            continue
        routing = meta.get("execution_routing") or {}
        request_id = routing.get("request_id")
        if type(request_id) is not str or not request_id:
            order.addinfo(execution_projection_code="EXECUTION_REQUEST_ID_ABSENT")
            continue
        existing = app.record(request_id)
        if existing is not None and existing["has_order"]:
            continue  # already registered with this order
        code = app.register(
            request_id=request_id,
            order=order,
            parent_ref=routing.get("parent_ref"),
            request_key=routing.get("request_key") or meta.get("execution_request_key"),
            run_id=broker._direct_execution_run_id(),
            offset=meta.get("offset"),
        )
        if code is not None:
            order.addinfo(execution_projection_code=code)
            meta["execution_projection_code"] = code


def _direct_execution_run_id(broker) -> Optional[str]:
    selection = broker._direct_execution_routing()
    run_id = getattr(getattr(selection, "route", None), "scope", None)
    run_id = getattr(run_id, "run_id", None)
    return run_id if type(run_id) is str and run_id else None


def _direct_execution_projection_poll(broker) -> None:
    """One bounded owner-thread projection round for routed parents.

    Called from the broker lifecycle hook (``_direct_next``), never from a
    per-bar calculation, and rate-limited by
    ``direct_execution_projection_interval``.  No facts port and no
    registered parent means no read; a round that is not due does no work
    beyond two attribute reads.
    """
    if broker._direct_execution_app is None:
        if broker._direct_execution_facts_port() is None and not broker._direct_meta:
            return
    try:
        app = broker._direct_execution_application()
        if app is None or not app.due():
            return
        broker._direct_execution_registry(app)
        if app.status().records == 0:
            return
        result = app.poll()
    except Exception:
        # A malformed port, read or application callback must never raise
        # into the strategy loop or resend anything: the record keeps its
        # pending facts and the next round retries.
        throttled_warning(
            _log,
            "direct_execution_projection_failed",
            "direct execution projection round failed; facts stay pending",
            exc_info=True,
        )
        broker._direct_execution_projection_last = {"error_code": "EXECUTION_APPLY_INVALID"}
        return
    broker._direct_execution_projection_last = result.payload()


def _direct_projected_fact(broker, record: Any, fact: Any, code: Any) -> bool:
    """Reconcile one real order with the authoritative parent fact.

    Returns ``True`` only when this call delivered a status notification
    (so an ``unknown`` fact in the same round does not duplicate it).
    """
    order = record.order
    if order is None:
        return False
    if fact is not None and not fact.unknown and not fact.frozen:
        _resolve_dispatch_fence(broker, record)
    details = {
        "request_id": record.request_id,
        "parent_ref": record.parent_ref,
        "request_key": record.request_key,
        "run_id": record.run_id,
        "code": None if fact is None else fact.reason_code,
        "state": None if fact is None else fact.state,
        "status": None if fact is None else fact.bt_status_name,
        "filled": None if fact is None else fact.filled,
        "remaining": None if fact is None else fact.remaining,
        "unknown": None if fact is None else fact.unknown,
        "frozen": None if fact is None else fact.frozen,
        "terminal": None if fact is None else fact.terminal,
        "fills_known": None if fact is None else fact.fills_known,
        "children": None if fact is None else len(fact.children),
    }
    order.addinfo(
        execution_projection=details,
        execution_projection_code=code,
        execution_parent_state=None if fact is None else fact.state,
        execution_parent_reason=None if fact is None else fact.reason_code,
        execution_parent_unknown=None if fact is None else fact.unknown,
        execution_parent_frozen=None if fact is None else fact.frozen,
        execution_parent_filled=None if fact is None else fact.filled,
        execution_parent_remaining=None if fact is None else fact.remaining,
    )
    meta = broker._direct_meta.get(order.ref)
    if meta is not None:
        meta["execution_projection"] = details
    if fact is None:
        return False
    status = fact.bt_status
    if order.status == status:
        return False
    if status == Order.Submitted and order.status == Order.Created:
        order.submit(broker)
        broker.notify(order)
        return True
    if status == Order.Accepted and order.status in (Order.Created, Order.Submitted):
        order.accept(broker)
        broker.notify(order)
        return True
    if status == Order.Rejected and order.alive():
        order.addinfo(
            error_code="execution_rejected:" + str(fact.reason_code or "EXECUTION_REMOTE_REJECTED")
        )
        order.reject(broker)
        broker.notify(order)
        return True
    if status == Order.Canceled and order.alive():
        order.cancel()
        broker.notify(order)
        return True
    if status == Order.Completed and order.alive():
        order.completed()
        broker.notify(order)
        return True
    return False


def _direct_projected_notification(
    broker, record: Any, notification: Any, *, status_changed: bool = False
) -> None:
    """Deliver one deterministic parent notification through the existing path.

    A notification never fabricates a status: the authoritative ``fact``
    reconciliation already advanced the order (and, when it did in this
    round, carries the finite reason on the same notification).  Only an
    ``unknown`` fact without a status change tells the strategy separately.
    """
    order = record.order
    if order is None:
        return
    order.addinfo(
        execution_projection_notification=notification.kind,
        execution_projection_notification_key=notification.dedupe_key,
    )
    if notification.kind == "unknown" and not status_changed:
        broker.notify(order)


def _resolve_dispatch_fence(broker, record: Any) -> None:
    """A validated parent fact or fill can resolve the matching SDK intent."""
    request_key = record.request_key
    if not request_key:
        return
    fences = getattr(broker, "_direct_projection_fences", {})
    matches = [
        (key, value)
        for key, value in fences.items()
        if value["kind"] == "dispatch_unknown"
        and value["identity"].get("request_key") == request_key
    ]
    for key, entry in matches:
        _projection_end(broker, key)
        symbol = entry["symbol"]
        other_fences = any(
            item["symbol"] == symbol and _projection_fence_blocks(broker, name, item)
            for name, item in fences.items()
        )
        other_unknown = any(
            meta.get("unknown") and meta.get("symbol") == symbol and ref != record.order.ref
            for ref, meta in broker._direct_meta.items()
        )
        mismatched = any(
            item.get("symbol") == symbol
            for item in (broker._direct_report or {}).get("mismatches", ())
        )
        if (
            not other_fences
            and not other_unknown
            and not mismatched
            and broker._direct_blocked.get(symbol)
            in ("pending_unknown", "projection_reconciliation_required")
        ):
            broker._direct_blocked.pop(symbol, None)
        elif mismatched:
            broker._direct_blocked[symbol] = "startup_position_mismatch"
    if matches and record.order is not None:
        meta = broker._direct_meta.get(record.order.ref)
        if meta is not None:
            meta["unknown"] = False


def _direct_projected_delta(broker, record: Any, delta: Any) -> None:
    order = record.order
    if order is None:
        return
    # A restored Execution application may attach an order reconstructed by
    # its caller before it has a Direct metadata entry.
    meta = broker._direct_meta.setdefault(order.ref, {})
    if meta.get("execution_projection_failed"):
        raise RuntimeError("projected fill requires reconciliation")
    _resolve_dispatch_fence(broker, record)
    symbol = meta.get("symbol") or broker._direct_symbol(order.data)
    if any(
        fence["symbol"] == symbol and _projection_fence_blocks(broker, name, fence)
        for name, fence in getattr(broker, "_direct_projection_fences", {}).items()
    ):
        raise RuntimeError("projected fill requires reconciliation")
    applied_key = _routed_delta_key(delta)
    if applied_key in broker._direct_applied_set():
        if applied_key in meta.get("execution_projection_applied", ()):
            return
        # The position snapshot proves the delta was booked, but a newly
        # attached BT Order may not contain its corresponding execution or
        # notification.  Do not silently consume it on that weaker evidence.
        broker._direct_blocked[symbol] = "execution_projection_reconciliation_required"
        raise RuntimeError("applied position requires order reconciliation")
    if broker._direct_is_applied_truncated():
        broker._direct_blocked[symbol] = "applied_trades_truncated"
        raise RuntimeError("applied fill history truncated")
    meta.setdefault(
        "execution_projection_start_binding", _routed_runtime_binding(broker, order, meta, record)
    )
    try:
        _direct_projected_delta_once(broker, record, delta)
    except Exception:
        # The callback may have failed after partially projecting the fill.
        # Keep the original delta attached and prevent a repeated application.
        meta["execution_projection_failed"] = delta
        meta["execution_projection_failure_binding"] = meta["execution_projection_start_binding"]
        symbol = meta.get("symbol") or broker._direct_symbol(order.data)
        broker._direct_blocked[symbol] = "execution_projection_unknown"
        order.addinfo(outcome_unknown=True, execution_projection_error=True)
        raise
    else:
        meta.pop("execution_projection_start_binding", None)


def _routed_runtime_binding(broker, order, meta, record):
    recovery = (getattr(broker, "_strategy_notification_recovery", None) or {}).get(
        id(getattr(order, "owner", None))
    )
    return (
        order,
        order.data,
        order.owner,
        recovery,
        getattr(recovery, "generation", None),
        record,
        broker._direct_state,
        meta.get("execution_request_key"),
        record.request_id,
    )


def _same_routed_runtime_binding(left, right):
    return (
        len(left) == len(right) == 9
        and all(left[i] is right[i] for i in (0, 1, 2, 3, 5, 6))
        and all(left[i] == right[i] for i in (4, 7, 8))
    )


def recover_direct_routed_projection(broker, order: Order) -> str:
    """Recover one provable routed fill without issuing a routed request."""
    with broker._direct_lock:
        if not broker._direct_on or broker.orders.get(order.ref) is not order:
            raise RuntimeError("execution_projection_order_binding_changed")
        meta = broker._direct_meta.get(order.ref)
        delta = None if meta is None else meta.get("execution_projection_failed")
        binding = None if meta is None else meta.get("execution_projection_failure_binding")
        recovery = (getattr(broker, "_strategy_notification_recovery", None) or {}).get(
            id(getattr(order, "owner", None))
        )
        if not binding or delta is None:
            raise RuntimeError("execution_projection_failure_missing")
        (
            saved_order,
            data,
            owner,
            saved_recovery,
            generation,
            record,
            saved_state,
            request_key,
            request_id,
        ) = binding
        symbol = meta.get("symbol") or broker._direct_symbol(order.data)
        if (
            saved_order is not order
            or data is not order.data
            or owner is not order.owner
            or recovery is None
            or recovery is not saved_recovery
            or recovery.state != "ACTIVE"
            or recovery.generation != generation
            or record.order is not order
            or broker._direct_state is not saved_state
            or record.request_id != delta.request_id
            or record.request_id != request_id
            or record.request_key != meta.get("execution_request_key")
            or record.request_key != request_key
            or broker._direct_data_for_symbol(symbol) is not order.data
            or (broker._direct_strategy is not None and broker._direct_strategy is not owner)
        ):
            raise RuntimeError("execution_projection_binding_unverified")
        key = _routed_delta_key(delta)
        fences = {
            fence_id: fence
            for fence_id, fence in getattr(broker, "_direct_projection_fences", {}).items()
            if fence["kind"] == "routed_delta"
            and fence["symbol"] == symbol
            and fence["identity"].get("delta", {}).get("delta_key") == delta.delta_key
        }
        if len(fences) != 1:
            raise RuntimeError("execution_projection_phase_unverified")
        fence_id, fence = next(iter(fences.items()))
        intent = fence["identity"]
        if intent.get("binding") != _projection_binding(broker, order, meta) or intent.get(
            "order_contract"
        ) != _order_binding_view(order):
            raise RuntimeError("execution_projection_binding_unverified")
        symbol_before, order_before = intent.get("symbol_before"), intent.get("order_before")
        symbol_now, order_now = _symbol_view(broker, symbol), _order_execution_view(order.executed)
        applied = key in broker._direct_applied_set()
        if intent.get("stage") == "PREPARED":
            if (
                symbol_now != symbol_before
                or order_now != order_before
                or order.status != intent["order"]["status"]
                or applied
            ):
                raise RuntimeError("execution_projection_phase_unverified")
            _direct_projected_delta_once(broker, record, delta, resume_fence=fence_id)
            meta.pop("execution_projection_failed")
            meta.pop("execution_projection_failure_binding")
            meta.pop("execution_projection_start_binding", None)
            return "NOTIFICATION_PENDING"
        if intent.get("stage") != "READY":
            raise RuntimeError("execution_projection_phase_unverified")
        commission_binding = meta.get("execution_projection_commission_binding")
        if not commission_binding:
            raise RuntimeError("execution_projection_commission_unverified")
        original_commission, prepared_commission = commission_binding
        if order.comminfo is not original_commission and order.comminfo is not prepared_commission:
            raise RuntimeError("execution_projection_commission_unverified")
        if broker.getcommissioninfo(order.data) is not prepared_commission:
            raise RuntimeError("execution_projection_commission_unverified")
        if (
            _symbol_view(broker, symbol) != symbol_now
            or _order_execution_view(order.executed) != order_now
            or _order_binding_view(order) != intent["order_contract"]
        ):
            raise RuntimeError("execution_projection_phase_unverified")
        symbol_after, order_after = intent["symbol_after"], intent["order_after"]
        if symbol_before == symbol_after or order_before == order_after:
            raise RuntimeError("execution_projection_phase_unverified")
        if (
            symbol_now == symbol_after
            and applied
            and order_now != order_after
            and _queued_projection_notice(broker, order, fence_id, recovery, order_after)
        ):
            meta.setdefault("execution_projection_applied", set()).add(key)
            meta.pop("execution_projection_failed")
            meta.pop("execution_projection_failure_binding")
            meta.pop("execution_projection_start_binding", None)
            return "NOTIFICATION_PENDING"
        if order_now == order_before and order.status != intent["order"]["status"]:
            raise RuntimeError("execution_projection_phase_unverified")
        if symbol_now == symbol_before and order_now == order_before and not applied:
            from ._execution_parent_projection import apply_position_delta

            offset = delta.offset if delta.offset is not None else meta.get("offset")
            side = (
                ("long" if delta.side == "buy" else "short")
                if offset == "open"
                else ("short" if delta.side == "buy" else "long")
            )
            leg = (
                broker.long_positions[symbol] if side == "long" else broker.short_positions[symbol]
            )
            signed_position = broker._make_signed_position(side, leg)
            before = signed_position.size
            size = float(Decimal(delta.quantity))
            _exact_leg_update(
                signed_position, before, size, apply_position_delta(signed_position, delta)
            )
            _apply_routed_position(broker, symbol, side, signed_position, offset, size)
            symbol_now = _symbol_view(broker, symbol)
        if symbol_now != symbol_after:
            raise RuntimeError("execution_projection_phase_unverified")
        if order.comminfo is None:
            order.addcomminfo(prepared_commission)
        if order.comminfo is not prepared_commission:
            raise RuntimeError("execution_projection_commission_unverified")
        if order_now == order_before:
            if applied:
                raise RuntimeError("execution_projection_phase_unverified")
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
        if order_now != order_after:
            raise RuntimeError("execution_projection_phase_unverified")
        if not applied:
            _remember_applied_key(broker, key)
        expected_status = Order.Partial if order.executed.remsize else Order.Completed
        if order.status not in (intent["order"]["status"], expected_status):
            raise RuntimeError("execution_projection_phase_unverified")
        if order.executed.remsize:
            order.partial()
        else:
            order.completed()
        broker._direct_write_snapshot()
        _projection_prepare_notification(broker, order, fence_id, "routed:" + str(delta.request_id))
        broker.notify(order)
        if recovery.state != "ACTIVE":
            raise RuntimeError("strategy notification journal failed")
        if not order.executed.remsize:
            broker._direct_mark(meta, "TERMINAL", final_status="filled")
        meta.setdefault("execution_projection_applied", set()).add(key)
        meta.pop("execution_projection_failed")
        meta.pop("execution_projection_failure_binding")
        meta.pop("execution_projection_start_binding", None)
        return "NOTIFICATION_PENDING"


def _apply_routed_position(broker, symbol, side, signed_position, offset, signed):
    leg = broker.long_positions[symbol] if side == "long" else broker.short_positions[symbol]
    broker._apply_signed_position(side, leg, signed_position)
    split = broker._direct_split_of(symbol)
    if offset == "open":
        if split["today"][side] is not None:
            split["today"][side] = _qty_sum(split["today"][side], abs(signed))
    elif offset == "close_today":
        if split["today"][side] is not None:
            split["today"][side] = max(_qty_sum(split["today"][side], -abs(signed)), 0.0)
    elif offset == "close_yesterday" or broker._direct_symbol_venue.get(symbol) in _SPLIT_VENUES:
        if split["yesterday"][side] is not None:
            split["yesterday"][side] = max(_qty_sum(split["yesterday"][side], -abs(signed)), 0.0)
    else:
        # Which part a plain close consumes is venue specific: unknown
        # until the next venue observation (never assumed).
        split["today"][side] = None
        split["yesterday"][side] = None
    broker._direct_sync_net(symbol)


def _direct_projected_delta_once(broker, record: Any, delta: Any, *, resume_fence=None) -> None:
    """Apply one authoritative fill to the legs, the order and the ledger."""
    order = record.order
    if order is None:
        return
    from ._execution_parent_projection import apply_position_delta

    meta = broker._direct_meta.get(order.ref) or {}
    data = getattr(order, "data", None)
    if data is None:
        raise RuntimeError("projected fill without data")
    symbol = meta.get("symbol") or broker._direct_symbol(data)
    signed = float(Decimal(delta.quantity))
    if not signed:
        return
    price = float(Decimal(delta.price))
    offset = delta.offset if delta.offset is not None else meta.get("offset")
    buy = delta.side == "buy"
    side = ("long" if buy else "short") if offset == "open" else ("short" if buy else "long")
    leg = broker.long_positions[symbol] if side == "long" else broker.short_positions[symbol]
    symbol_before = _symbol_view(broker, symbol)
    order_before = _order_execution_view(order.executed)
    initial_comminfo = order.comminfo
    fence_key = resume_fence or _projection_begin(
        broker,
        "routed_delta",
        str(symbol),
        {
            "stage": "PREPARED",
            "delta": delta.payload(),
            "request_key": record.request_key,
            "binding": _projection_binding(broker, order, meta),
            "order_contract": _order_binding_view(order),
            "order": {
                "ref": int(order.ref),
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
    signed_position = broker._make_signed_position(side, leg)
    before = signed_position.size
    psize, pprice, opened, closed = _exact_leg_update(
        signed_position, before, signed, apply_position_delta(signed_position, delta)
    )
    # User-defined commission methods may fail.  Evaluate them before any
    # real position or order mutation so retry cannot double the position.
    comminfo = broker.getcommissioninfo(data)
    closedvalue = comminfo.getoperationcost(closed, before_price) if closed else 0.0
    closedcomm = comminfo.getcommission(closed, price) if closed else 0.0
    openedvalue = comminfo.getoperationcost(opened, price) if opened else 0.0
    openedcomm = comminfo.getcommission(opened, price) if opened else 0.0
    pnl = comminfo.profitandloss(-closed, before_price, price) if closed else 0.0
    margin = comminfo.getvaluesize(signed, price)
    dt = data.datetime[0] if len(data) else 0.0
    if order.comminfo is not initial_comminfo or (
        initial_comminfo is not None and initial_comminfo is not comminfo
    ):
        raise RuntimeError("execution_projection_commission_unverified")
    meta["execution_projection_commission_binding"] = (initial_comminfo, comminfo)
    execution = {
        "dt": float(dt),
        "size": float(signed),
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
    if (
        not _same_routed_runtime_binding(
            meta["execution_projection_start_binding"],
            _routed_runtime_binding(broker, order, meta, record),
        )
        or _symbol_view(broker, symbol) != symbol_before
        or _order_execution_view(order.executed) != order_before
        or order.status
        != broker._direct_projection_fences[fence_key]["identity"]["order"]["status"]
        or _order_binding_view(order)
        != broker._direct_projection_fences[fence_key]["identity"]["order_contract"]
        or _routed_delta_key(delta) in broker._direct_applied_set()
    ):
        raise RuntimeError("execution_projection_prestate_changed")
    _projection_update(
        broker,
        fence_key,
        stage="READY",
        execution=execution,
        symbol_after=_target_symbol_view(
            broker,
            symbol,
            symbol_before,
            side,
            signed_position,
            offset,
            signed,
            broker._direct_symbol_venue.get(symbol),
        ),
        order_after=_target_order_view(order, execution),
    )
    _apply_routed_position(broker, symbol, side, signed_position, offset, signed)
    if (
        _symbol_view(broker, symbol)
        != broker._direct_projection_fences[fence_key]["identity"]["symbol_after"]
    ):
        raise RuntimeError("execution_projection_position_changed")
    if getattr(order, "comminfo", None) is None:
        order.addcomminfo(comminfo)
    if order.comminfo is not comminfo:
        raise RuntimeError("execution_projection_commission_unverified")
    executed_before = order.executed.size
    order.execute(
        dt,
        signed,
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
    _exact_execution(order, executed_before, signed)
    if (
        _order_execution_view(order.executed)
        != broker._direct_projection_fences[fence_key]["identity"]["order_after"]
    ):
        raise RuntimeError("execution_projection_order_changed")
    _remember_applied_key(broker, _routed_delta_key(delta))
    if order.executed.remsize:
        order.partial()
    else:
        order.completed()
    broker._direct_write_snapshot()
    held = _projection_prepare_notification(
        broker, order, fence_key, "routed:" + str(delta.request_id)
    )
    broker.notify(order)
    if held:
        recovery = broker._strategy_notification_recovery[id(order.owner)]
        if recovery.state != "ACTIVE":
            raise RuntimeError("strategy notification journal failed")
    if not order.executed.remsize:
        broker._direct_mark(meta, "TERMINAL", final_status="filled")
    if not held:
        _projection_end(broker, fence_key)
    meta.setdefault("execution_projection_applied", set()).add(_routed_delta_key(delta))


def execution_projection_snapshot(broker) -> Optional[Dict[str, Any]]:
    """The application's restart state, or ``None`` without a configured port.

    The caller persists it with the order's Execution metadata; passing it
    to :meth:`restore_execution_projection` keeps the same facts from
    delivering a second notification or position delta.
    """
    if broker._direct_execution_app is None:
        return None
    return broker._direct_execution_app.snapshot()


def execution_projection_metadata(broker) -> List[Dict[str, Any]]:
    """Persistable metadata of every live routed parent (no fact is read).

    The entries are exactly what :meth:`restore_execution_projection`
    consumes after a restart: the stable request id, the parent ref, the
    durable request key, the Gateway run id and the declared canonical
    binding derived from the real order.
    """
    from ._execution_parent_projection import (
        ExecutionParentProjectionError,
        order_binding,
    )

    run_id = broker._direct_execution_run_id()
    entries = []
    for ref, meta in broker._direct_meta.items():
        if not meta.get("execution_routed"):
            continue
        order = broker.orders.get(ref)
        if order is None or not order.alive():
            continue
        routing = meta.get("execution_routing") or {}
        request_id = routing.get("request_id")
        if type(request_id) is not str or not request_id:
            continue
        try:
            binding = order_binding(order, request_id, offset=meta.get("offset"))
        except ExecutionParentProjectionError:
            continue
        entries.append(
            {
                "request_id": request_id,
                "parent_ref": routing.get("parent_ref"),
                "request_key": routing.get("request_key") or meta.get("execution_request_key"),
                "run_id": run_id,
                "binding": binding,
            }
        )
    return entries


def restore_execution_projection(
    broker,
    entries: Any,
    *,
    state: Optional[Dict[str, Any]] = None,
    orders: Any = None,
) -> Dict[str, Any]:
    """Reconstruct routed-parent projections from persisted execution metadata.

    Each entry carries ``request_id``, ``parent_ref``, ``run_id``,
    ``request_key`` and the canonical binding (``bt_ref``, ``side``,
    ``offset``, ``quantity``, ``price`` and optional ``strategy_ref`` /
    ``trading_day``).  ``orders`` optionally maps a request id to a real BT
    order; a parent without one is still projected but its facts stay
    pending until an order is attached.  A missing facts port registers
    nothing and returns a finite ``EXECUTION_FACTS_PORT_UNAVAILABLE`` for
    every entry: the orders stay Submitted and nothing is resent.
    """
    result: Dict[str, Any] = {}
    if isinstance(entries, Mapping):
        entries = [entries]
    try:
        entries = list(entries or ())
    except TypeError:
        return {"*": "EXECUTION_RECORD_INVALID"}
    with broker._direct_lock:
        if state is not None:
            broker._direct_execution_projection_restore = state
            broker._direct_execution_app = None
            broker._direct_execution_app_port = None
        try:
            app = broker._direct_execution_application()
        except Exception as error:
            # A malformed persisted state is a finite refusal, never a
            # half-built application and never a resend.
            from ._execution_routing_apply import APPLY_CODES

            code = getattr(error, "code", None)
            broker._direct_execution_projection_restore = None
            return {
                "*": (
                    code if type(code) is str and code in APPLY_CODES else "EXECUTION_APPLY_INVALID"
                )
            }
        if app is None:
            codes = {}
            for entry in entries:
                key = "*"
                if isinstance(entry, Mapping) and entry.get("request_id") is not None:
                    key = str(entry.get("request_id"))
                codes[key] = "EXECUTION_FACTS_PORT_UNAVAILABLE"
            return codes or {"*": "EXECUTION_FACTS_PORT_UNAVAILABLE"}
        for entry in entries:
            if not isinstance(entry, Mapping):
                result["*"] = "EXECUTION_RECORD_INVALID"
                continue
            request_id = entry.get("request_id")
            order = None
            if isinstance(orders, Mapping):
                order = orders.get(request_id)
            code = app.register(
                request_id=request_id,
                order=order,
                binding=entry.get("binding"),
                parent_ref=entry.get("parent_ref"),
                request_key=entry.get("request_key"),
                run_id=entry.get("run_id"),
            )
            result[str(request_id)] = code
    return result


def get_execution_projection_status(broker) -> Optional[Dict[str, Any]]:
    """Read-only application status/last round, or ``None`` without a port."""
    app = broker._direct_execution_app
    if app is None:
        return None
    status = app.status().payload()
    status["last_round"] = broker._direct_execution_projection_last
    return status
