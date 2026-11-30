"""Broker projections for Store/SDK command, reconciliation and fill updates.

The Store/SDK retains provider evidence and command authority. These functions
only mutate the selected Broker's existing orders, positions and notification
queues, preserving UNKNOWN, deduplication and fail-closed identity checks.
"""

from __future__ import annotations

import collections
import datetime as _dt
import math
import time
from collections.abc import Mapping
from copy import deepcopy
from decimal import Decimal
from typing import Any, DefaultDict

from ...position import (
    Position,
    normalize_position_mode,
    normalize_position_offset,
    normalize_position_side,
)
from ._broker_logging import _safe_log

_CONFIRMED_TERMINAL_STATUSES = frozenset({"completed", "canceled", "rejected", "expired"})


class _OrderCorrelationUnavailableError(RuntimeError):
    code = "order_correlation_unsupported"
    definite_reject = True


def _extract_update_value(update, *keys):
    from . import _broker_projection as projection

    return projection._extract_update_value(update, *keys)


def _order_info_get(order, key, default=None):
    from . import _broker_projection as projection

    return projection._order_info_get(order, key, default)


def _normalize_remote_order_status(status):
    from . import _broker_projection as projection

    return projection._normalize_remote_order_status(status)


def _drain_store_updates(broker):
    """Apply provider-neutral Store projections on the Cerebro thread."""
    if broker.store is None or not hasattr(broker.store, "poll_broker_update"):
        return

    while True:
        raw_update = broker.store.poll_broker_update()
        if raw_update is None:
            return
        for update in broker._iter_broker_update_rows(raw_update):
            broker._apply_broker_update_row(update)


def _apply_broker_update_row(broker, update):
    """Apply one neutral update row (Store drain and Gateway execution events)."""
    kind = str(update.get("kind") or "").lower()
    command = str(update.get("command") or "")
    reconciliation_completion = kind == "command_completion" and command == "reconciliation"
    execution_evidence_update = bool(
        kind in {"order", "trade", "error"}
        or (
            kind == "command_completion"
            and command
            in {
                "submit",
                "cancel",
                "query",
                "reconcile",
                "order_reconciliation",
            }
        )
    )
    if not reconciliation_completion:
        broker._execution_reconciliation_event_epoch += 1
        if broker._execution_reconciliation_required:
            broker._reset_execution_reconciliation_rounds("broker_update_between_snapshots")
        elif broker._execution_reconciliation_rounds >= 2 and execution_evidence_update:
            broker._begin_execution_reconciliation("broker_update_after_reconciliation")
    if kind == "order":
        broker._apply_order_update(update, from_store_callback=True)
    elif kind == "trade":
        broker._apply_trade_update(update)
    elif kind == "error":
        broker._apply_error_update(update)
    elif kind == "command_completion":
        broker._apply_command_completion(update)


def _apply_command_completion(broker, update):
    """Apply worker results on the Cerebro thread without treating REST ACKs as fills."""
    command = str(update.get("command") or "")
    if command == "execution_recovery_complete":
        response = update.get("response")
        completed = bool(
            update.get("success") is True
            and isinstance(response, dict)
            and response.get("completed") is True
            and response.get("armed") is False
            and response.get("market_data_only") is True
            and response.get("recovery_only") is False
            and response.get("requires_new_preflight") is True
        )
        notification = {
            "completed": completed,
            "status": "completed" if completed else "failed",
            "error_code": (
                None if completed else (update.get("error_code") or "recovery_completion_unproven")
            ),
        }
        with broker._execution_recovery_completion_lock:
            broker._execution_recovery_completion_pending = False
            broker._execution_recovery_completion_receipt = None
            callbacks = tuple(broker._execution_recovery_completion_callbacks)
            broker._execution_recovery_completion_callbacks.clear()
            prior = broker._last_execution_recovery_completion
            if not (
                isinstance(prior, dict)
                and prior.get("completed") is True
                and notification["completed"] is False
            ):
                broker._last_execution_recovery_completion = deepcopy(notification)
        for callback in callbacks:
            try:
                callback(deepcopy(notification))
            except Exception as exc:
                _safe_log("warning", "btapibroker:6143 fallback on Exception")
                broker._sanitize_exception(exc)
                broker._emit_runtime_event(
                    "execution_recovery_completion_callback_failed",
                    level="ERROR",
                    error_code=type(exc).__name__,
                )
        return
    if command == "reconciliation":
        broker._execution_reconciliation_pending = False
        callbacks = tuple(broker._execution_reconciliation_callbacks)
        broker._execution_reconciliation_callbacks.clear()
        response = update.get("response")
        verified_snapshot = bool(
            update.get("success") is True
            and isinstance(response, dict)
            and broker._verify_reconciliation_snapshot(response)
        )
        if verified_snapshot:
            # Build the callback view first: it reflects the already-applied
            # main-thread trade ledger.  The gate must consume that view,
            # rather than advancing before local evidence is attached.
            callback_snapshot = broker._reconciliation_callback_snapshot(response, None)
            state = broker.record_reconciliation(callback_snapshot)
            notification = broker._reconciliation_callback_snapshot(callback_snapshot, state)
        else:
            error_code = (
                "reconciliation_snapshot_unverified"
                if update.get("success") is True and isinstance(response, dict)
                else (update.get("error_code") or "execution_reconciliation_failed")
            )
            broker._reset_execution_reconciliation_rounds(error_code)
            state = broker.get_execution_reconciliation_state()
            notification = {
                "schema_version": "backtrader.execution.reconciliation.v1",
                "complete": False,
                "is_last_seen": False,
                "timed_out": False,
                "error_code": error_code,
                "evidence_complete": False,
                "broker_reconciliation_state": state,
            }
        broker._last_execution_reconciliation_result = deepcopy(notification)
        for callback in callbacks:
            try:
                callback(deepcopy(notification))
            except Exception as exc:
                _safe_log("warning", "btapibroker:6179 fallback on Exception")
                broker._sanitize_exception(exc)
                broker._emit_runtime_event(
                    "execution_reconciliation_callback_failed",
                    level="ERROR",
                    error_code=type(exc).__name__,
                )
        return
    if command == "order_reconciliation":
        broker._apply_order_reconciliation_completion(update)
        return
    if command == "reconcile":
        broker._periodic_reconcile_pending = False
        if update.get("success") is True and isinstance(update.get("response"), dict):
            broker._last_reconcile_result = deepcopy(update["response"])
            broker._apply_reconcile_read_model(update["response"])
        else:
            broker._last_reconcile_result = {
                "error_code": update.get("error_code"),
                "execution_unknown": bool(update.get("execution_unknown")),
            }
        return

    order = broker.orders.get(update.get("bt_order_ref"))
    if order is None and update.get("client_order_id") not in (None, ""):
        order = broker._lookup_order(update)
    if order is None:
        return
    response = update.get("response")

    if command == "query":
        # The legacy query worker returns an untyped mapping.  It is not
        # evidence that can safely transition an Order in this facade.
        order.addinfo(
            execution_unknown=True,
            execution_unknown_from_cancel_only=False,
            reconcile_requested=False,
            error_code="typed_order_observation_unavailable",
        )
        broker._begin_execution_reconciliation("typed_order_observation_unavailable")
        broker.notify(order)
        broker._schedule_order_reconcile_retry(order, "typed_order_observation_unavailable")
        return

    if command not in {"submit", "cancel"}:
        return

    if (
        command == "submit"
        and isinstance(response, Mapping)
        and response.get("local_terminal") is True
        and response.get("remote_write_attempted") is False
        and response.get("terminal_confirmed") is True
    ):
        local_update = dict(response)
        for key in ("bt_order_ref", "client_order_id", "data_name", "exchange_name"):
            if update.get(key) not in (None, ""):
                local_update.setdefault(key, update[key])
        broker._apply_order_update(local_update)
        return

    local_rejection = bool(
        isinstance(response, Mapping)
        and response.get("remote_write_attempted") is False
        and response.get("definite_reject") is True
        and response.get("terminal_confirmed") is True
    )
    if local_rejection:
        error_code = str(response.get("error_code") or "local_execution_rejected")
        if command == "submit":
            order.addinfo(error_code=error_code, error_msg=response.get("error_msg"))
            order.reject(broker)
            broker._clear_order_mappings(order)
        else:
            order.addinfo(
                cancel_requested_remote=False,
                cancel_execution_unknown=False,
                cancel_intent_active=False,
                cancel_deadline_monotonic_ns=None,
                cancel_deadline_unknown_marked=False,
                cancel_error_code=error_code,
                cancel_error_msg=response.get("error_msg"),
            )
        broker.notify(order)
        return

    correlation = broker._order_correlations.get(order.ref)
    verified = (
        broker._verify_order_response(correlation, response)
        if command == "submit"
        else broker._verify_cancel_response(correlation, response)
    )
    ack_status = (
        response.get("status")
        if isinstance(response, Mapping)
        and response.get("kind") == "verified_order_ack"
        and response.get("verified_order_ack") is True
        and response.get("operation") == command
        else None
    )
    if not verified or ack_status not in {"accepted", "rejected"}:
        broker._abort_recovery_dispatch(order, "execution_dispatch_outcome_unverified")
        if command == "submit":
            order.addinfo(
                execution_unknown=True,
                execution_unknown_from_cancel_only=False,
                error_code="sdk_order_ack_unverified",
                error_msg="SDK acknowledgement is unverified; reconcile the original order",
            )
        else:
            broker._mark_cancel_execution_unknown(
                order,
                cancel_requested_remote=True,
                cancel_intent_active=True,
                cancel_error_code="sdk_cancel_ack_unverified",
            )
        broker._begin_execution_reconciliation("sdk_ack_unverified")
        broker.notify(order)
        broker._request_order_reconcile(order)
        return

    if ack_status == "rejected":
        error_code = str(response.get("error_code") or f"remote_{command}_rejected")
        error_msg = response.get("error_msg")
        if command == "submit":
            order.addinfo(error_code=error_code, error_msg=error_msg)
            order.reject(broker)
            broker._clear_order_mappings(order)
        else:
            order.addinfo(
                cancel_requested_remote=False,
                cancel_execution_unknown=False,
                cancel_intent_active=False,
                cancel_deadline_monotonic_ns=None,
                cancel_deadline_unknown_marked=False,
                cancel_error_code=error_code,
                cancel_error_msg=error_msg,
                **broker._cancel_rejection_unknown_clear_fields(order),
            )
        broker.notify(order)
        return

    if command == "submit":
        if order.status < order.Accepted:
            order.accept(broker)
        order.addinfo(
            execution_unknown=False,
            execution_unknown_from_cancel_only=False,
            submit_command_completed=True,
            submit_receipt_id=update.get("receipt_id"),
        )
        broker._cache_order_identifiers(order, response)
    else:
        order.addinfo(
            cancel_requested_remote=True,
            cancel_execution_unknown=False,
            cancel_intent_active=True,
            cancel_command_completed=True,
            cancel_receipt_id=update.get("receipt_id"),
        )
        broker._cache_order_identifiers(order, response)
        broker._request_order_reconcile(order)
    broker.notify(order)


def _apply_order_reconciliation_completion(broker, update):
    """Apply one verified order snapshot without advancing the account barrier."""
    local_ref = update.get("bt_order_ref")
    if type(local_ref) is not int or local_ref <= 0:
        local_ref = update.get("local_ref")
    order = broker.orders.get(local_ref) if type(local_ref) is int else None
    if order is None:
        return

    expected_receipt = broker._order_info_get(order, "reconcile_receipt_id")
    completion_receipt = update.get("receipt_id")
    if (
        type(expected_receipt) is not str
        or not expected_receipt
        or type(completion_receipt) is not str
        or completion_receipt != expected_receipt
    ):
        return
    order.addinfo(reconcile_requested=False, reconcile_receipt_id=None)

    # An order-scoped snapshot can resolve this local Order, but it cannot
    # establish account-wide position equality or clear the recovery gate.
    broker._begin_execution_reconciliation("order_reconciliation_not_account_wide")

    def fail(reason):
        order.addinfo(
            execution_unknown=True,
            execution_unknown_from_cancel_only=False,
            reconcile_requested=False,
            reconcile_receipt_id=None,
            reconcile_last_reason=reason,
        )
        broker.notify(order)
        broker._schedule_order_reconcile_retry(order, reason)

    response = update.get("response")
    correlation = broker._order_correlations.get(order.ref)
    outer_refs = (update.get("local_ref"), update.get("bt_order_ref"))
    if (
        update.get("success") is not True
        or type(response) is not dict
        or correlation is None
        or type(response.get("schema_version")) is not str
        or response.get("schema_version") != "backtrader.execution.order_reconciliation.v1"
        or response.get("kind") != "order_reconciliation"
        or response.get("complete") is not True
        or response.get("evidence_complete") is not True
        or response.get("safe_to_resume") is not False
        or response.get("reason") != "reconciliation_order_verified"
        or type(response.get("local_ref")) is not int
        or response.get("local_ref") != order.ref
        or type(response.get("bt_order_ref")) is not int
        or response.get("bt_order_ref") != order.ref
        or (local_ref != order.ref)
        or any(
            value is not None and (type(value) is not int or value != order.ref)
            for value in outer_refs
        )
        or update.get("data_name") not in (None, response.get("data_name"))
    ):
        fail("order_reconciliation_incomplete")
        return

    if not broker._verify_order_reconciliation(correlation, response):
        fail("order_reconciliation_unverified")
        return

    client_order_id = response.get("client_order_id")
    intent_ref = response.get("intent_ref")
    data_name = response.get("data_name")
    snapshot_id = response.get("snapshot_id")
    consistency_digest = response.get("consistency_digest")
    if any(
        type(value) is not str or not value or value != value.strip()
        for value in (
            client_order_id,
            intent_ref,
            data_name,
            snapshot_id,
            consistency_digest,
        )
    ):
        fail("order_reconciliation_identity_invalid")
        return
    known_client_order_id = broker._order_info_get(order, "client_order_id")
    if (
        known_client_order_id not in (None, client_order_id)
        or update.get("client_order_id") not in (None, client_order_id)
        or data_name != broker._position_key(order.data)
    ):
        fail("order_reconciliation_local_binding_mismatch")
        return

    order_record = response.get("order")
    observation = {
        "local_ref": local_ref,
        "bt_order_ref": order.ref,
        "client_order_id": client_order_id,
        "intent_ref": intent_ref,
        "data_name": data_name,
        "order": order_record,
    }
    order_update = broker._neutral_order_update(observation)
    fills = response.get("fills")
    if order_update is None or type(fills) is not list:
        fail("order_reconciliation_records_invalid")
        return

    order_instrument_ref = broker._neutral_record_value(order_record, "instrument_ref")
    order_id = broker._neutral_record_value(order_record, "order_id")
    order_symbol = broker._neutral_record_value(order_record, "symbol")
    order_quantity_unit = broker._neutral_record_value(order_record, "quantity_unit")
    quantity = broker._neutral_decimal(order_update.get("quantity"), positive=True)
    expected_filled = broker._neutral_decimal(order_update.get("filled_quantity"))
    if (
        type(order_instrument_ref) is not str
        or not order_instrument_ref
        or type(order_id) is not str
        or not order_id
        or type(order_symbol) is not str
        or not order_symbol
        or quantity is None
        or expected_filled is None
        or expected_filled < 0
        or expected_filled > quantity
        or quantity != broker._neutral_decimal(abs(order.size), positive=True)
        or order_update.get("side") != ("buy" if order.isbuy() else "sell")
    ):
        fail("order_reconciliation_order_mismatch")
        return
    known_quantity_unit = broker._order_info_get(order, "quantity_unit")
    if known_quantity_unit not in (None, order_quantity_unit):
        fail("order_reconciliation_quantity_unit_mismatch")
        return

    fill_updates = []
    filled_total = Decimal("0")
    seen_fill_ids = set()
    for fill in fills:
        fill_id = broker._neutral_record_value(fill, "fill_id")
        fill_quantity = broker._neutral_decimal(
            broker._neutral_record_value(fill, "quantity"), positive=True
        )
        if (
            type(fill_id) is not str
            or not fill_id
            or fill_id in seen_fill_ids
            or broker._neutral_record_value(fill, "order_id") != order_id
            or broker._neutral_record_value(fill, "instrument_ref") != order_instrument_ref
            or broker._neutral_record_value(fill, "symbol") != order_symbol
            or broker._neutral_side_value(fill) != order_update.get("side")
            or broker._neutral_record_value(fill, "quantity_unit") != order_quantity_unit
            or fill_quantity is None
        ):
            fail("order_reconciliation_fill_binding_mismatch")
            return
        seen_fill_ids.add(fill_id)
        filled_total += fill_quantity
        fill_update = broker._neutral_fill_update(
            fill,
            local_ref,
            client_order_id,
            intent_ref,
            data_name,
        )
        if fill_update is None:
            fail("order_reconciliation_fill_invalid")
            return
        fill_updates.append(fill_update)

    status = order_update.get("status")
    if (
        filled_total != expected_filled
        or (status == "accepted" and expected_filled != 0)
        or (status == "partial" and not (0 < expected_filled < quantity))
        or (status == "completed" and expected_filled != quantity)
        or (status == "rejected" and expected_filled != 0)
    ):
        fail("order_reconciliation_fill_coverage_mismatch")
        return

    for fill_update in fill_updates:
        outcome = broker._apply_trade_update(fill_update, defer_unmatched=False)
        if outcome not in {"applied", "ignored"}:
            fail("order_reconciliation_fill_projection_failed")
            return
    if broker._pending_trade_updates:
        fail("order_reconciliation_pending_trade_updates")
        return

    order_update["remote_order_id"] = order_id
    broker._apply_order_update(order_update, from_query=True)


def _apply_reconcile_read_model(broker, snapshot):
    """Apply worker query results while keeping startup fills authoritative."""
    cache_updater = getattr(broker.store, "apply_reconcile_snapshot", None)
    if callable(cache_updater):
        cache_updater(snapshot)
    balance = snapshot.get("balance")
    if isinstance(balance, dict):
        broker._cash = float(balance.get("cash", broker._cash))
        broker._value = float(balance.get("value", broker._value))
    broker._remote_open_orders_snapshot = list(snapshot.get("open_orders") or [])
    now = time.monotonic()
    broker._last_account_refresh = now
    broker._last_open_orders_refresh = now
    rows = list(snapshot.get("positions") or [])
    if broker.p.position_sync_policy == "startup":
        if not broker.get_orders_open() and not broker._pending_trade_updates:
            try:
                mismatches = broker._position_audit_diff(rows)
            except Exception as exc:
                _safe_log("warning", "btapibroker:6341 fallback on Exception")
                broker._position_audit_error = type(exc).__name__
                broker._position_audit_blocked = True
            else:
                broker._position_audit_error = None
                broker._position_audit_mismatch = mismatches or None
                broker._position_audit_blocked = bool(mismatches)
        return

    synced: "DefaultDict[Any, Position]" = collections.defaultdict(Position)
    long_synced: "DefaultDict[Any, Position]" = collections.defaultdict(Position)
    short_synced: "DefaultDict[Any, Position]" = collections.defaultdict(Position)
    tracked = broker._tracked_position_alias_map()
    for row in rows:
        key = broker._position_row_canonical_key(row, tracked)
        if tracked and key is None:
            continue
        broker._sync_one_position(row, synced, long_synced, short_synced, key=key)
    if broker._is_dual_side_mode():
        broker.long_positions = long_synced
        broker.short_positions = short_synced
        broker.positions = collections.defaultdict(Position)
        for key in set(long_synced) | set(short_synced):
            broker._sync_net_position(key)
    else:
        broker.positions = synced
    broker._last_positions_refresh = now


def _retry_delay_ns(broker, attempts):
    base = max(float(broker.p.reconcile_retry_backoff or 0.0), 0.0)
    return int(base * (2 ** max(int(attempts) - 1, 0)) * 1_000_000_000)


def _schedule_order_reconcile_retry(broker, order, reason):
    """Schedule a bounded read retry while preserving the original order identity."""
    attempts = int(broker._order_info_get(order, "reconcile_attempts", 0) or 0)
    maximum = max(int(broker.p.reconcile_retry_max_attempts or 0), 1)
    if attempts >= maximum:
        order.addinfo(
            reconcile_requested=False,
            reconcile_exhausted=True,
            reconcile_last_reason=str(reason),
            reconcile_next_monotonic_ns=None,
            execution_unknown=True,
            execution_unknown_from_cancel_only=False,
        )
        return
    order.addinfo(
        reconcile_requested=False,
        reconcile_exhausted=False,
        reconcile_last_reason=str(reason),
        reconcile_next_monotonic_ns=time.monotonic_ns() + broker._retry_delay_ns(attempts),
    )


def _schedule_cancel_retry(broker, order, reason, *, immediate=False):
    """Retry cancel only after a query proved that the same order remains live."""
    attempts = int(broker._order_info_get(order, "cancel_retry_attempts", 0) or 0)
    maximum = max(int(broker.p.cancel_retry_max_attempts or 0), 1)
    if attempts >= maximum:
        order.addinfo(
            cancel_retry_exhausted=True,
            cancel_retry_due_monotonic_ns=None,
            cancel_intent_active=True,
            execution_unknown=True,
            execution_unknown_from_cancel_only=False,
        )
        return
    delay_ns = 0 if immediate else broker._retry_delay_ns(attempts)
    order.addinfo(
        cancel_retry_exhausted=False,
        cancel_retry_last_reason=str(reason),
        cancel_retry_due_monotonic_ns=time.monotonic_ns() + delay_ns,
        cancel_intent_active=True,
    )


def _request_order_reconcile(broker, order):
    """Queue a bounded identity-preserving query for an unknown SDK order."""
    if broker.__dict__.get("_gateway_stream_binding") is not None:
        return
    if bool(broker._order_info_get(order, "reconcile_requested", False)):
        return
    due = broker._order_info_get(order, "reconcile_next_monotonic_ns")
    if due not in (None, ""):
        try:
            if time.monotonic_ns() < int(due):
                return
        except (TypeError, ValueError):
            _safe_log("debug", "btapibroker:6411 ignored TypeError,ValueError")
    attempts = int(broker._order_info_get(order, "reconcile_attempts", 0) or 0)
    maximum = max(int(broker.p.reconcile_retry_max_attempts or 0), 1)
    if attempts >= maximum:
        order.addinfo(
            reconcile_requested=False,
            reconcile_exhausted=True,
            reconcile_next_monotonic_ns=None,
            execution_unknown=True,
            execution_unknown_from_cancel_only=False,
        )
        return
    method = getattr(broker.store, "enqueue_order_reconciliation", None)
    if not callable(method):
        broker._schedule_order_reconcile_retry(order, "order_reconciliation_unavailable")
        return
    order.addinfo(
        reconcile_attempts=attempts + 1,
        reconcile_max_attempts=maximum,
        reconcile_next_monotonic_ns=None,
    )
    try:
        receipt = method(order.ref)
    except Exception:
        _safe_log("warning", "btapibroker:6445 fallback on Exception")
        broker._schedule_order_reconcile_retry(order, "order_reconciliation_enqueue_failed")
        return
    if isinstance(receipt, dict) and receipt.get("queued") is True:
        order.addinfo(
            reconcile_requested=True,
            reconcile_receipt_id=receipt.get("receipt_id"),
        )
        return
    broker._schedule_order_reconcile_retry(order, "order_reconciliation_enqueue_rejected")


def _iter_broker_update_rows(broker, update):
    """Delegate legacy event-envelope projection to the SDK."""
    from bt_api_py.broker_event_envelope import iter_broker_event_rows

    yield from iter_broker_event_rows(update)


def _trade_dedupe_key(broker, update, order=None):
    """Build a stable dedupe key from a normalized SDK fill id."""
    trade_id = broker._extract_update_value(update, "trade_id", "fill_id")
    if trade_id in (None, "") or isinstance(trade_id, bool):
        return None
    trade_id_text = str(trade_id).strip()
    if not trade_id_text:
        return None

    order_key = (
        broker._remote_external_order_id(update)
        or broker._remote_client_order_id(update)
        or broker._extract_update_value(update, "local_ref", "bt_order_ref")
    )
    if order_key in (None, "") and order is not None:
        order_key = getattr(order, "ref", None)
    if order_key in (None, "") and order is None:
        return None

    data_name = broker._extract_update_value(update, "data_name")
    if data_name in (None, "") and order is not None:
        data_name = broker._position_key(order.data)

    return (str(order_key), str(data_name or ""), trade_id_text)


def _trade_update_details(broker, update, order=None, **extra):
    """Return a compact runtime-event payload from normalized SDK fields."""
    detail_keys = (
        "kind",
        "trade_id",
        "fill_id",
        "external_order_id",
        "order_id",
        "client_order_id",
        "local_ref",
        "bt_order_ref",
        "data_name",
        "symbol",
        "side",
        "position_side",
        "offset",
        "position_mode",
        "quantity_unit",
        "quantity",
        "filled_quantity",
        "price",
        "average_price",
        "fee",
        "fee_currency",
        "fee_unit",
        "timestamp",
    )
    details = {
        key: value
        for key in detail_keys
        if (value := broker._extract_update_value(update, key)) not in (None, "")
    }
    if order is not None:
        details["local_order"] = broker._order_runtime_details(order)
        contract = broker._order_execution_contracts.get(order.ref)
        if contract is None:
            contract = broker._freeze_order_execution_contract(order)
        details["expected_execution_contract"] = dict(contract)
    actual_remote_identity = {}
    for canonical in ("side", "position_side", "offset", "position_mode", "quantity_unit"):
        value = broker._extract_update_value(update, canonical)
        if value not in (None, ""):
            actual_remote_identity[canonical] = value
    if actual_remote_identity:
        details["actual_remote_identity"] = actual_remote_identity
    details.update(extra)
    return details


def _order_remaining_qty(order):
    """Return absolute local remaining quantity for a live order."""
    try:
        return abs(float(order.executed.remsize or 0.0))
    except (TypeError, ValueError):
        return 0.0


def _is_confirmed_terminal_order_response(broker, response):
    """Return whether a normalized cancel response confirms an order terminal state."""
    if (
        not isinstance(response, dict)
        or response.get("terminal_confirmed") is not True
        or response.get("execution_unknown") is True
    ):
        return False
    return _normalize_remote_order_status(response.get("status")) in _CONFIRMED_TERMINAL_STATUSES


def _order_is_uncertain(broker, order):
    """Return whether a local order still carries an unresolved execution fate."""
    return bool(
        broker._order_info_get(order, "execution_unknown", False)
        or broker._order_info_get(order, "cancel_execution_unknown", False)
    )


def _has_non_cancel_uncertainty_flag(broker, order):
    """Return whether ``order`` carries any order-level uncertainty independent of cancel."""
    return any(
        bool(broker._order_info_get(order, flag, False))
        for flag in (
            "ledger_mismatch",
            "recovery_refresh_required",
            "service_read_unavailable",
            "reconcile_exhausted",
            "cancel_retry_exhausted",
        )
    )


def _mark_cancel_execution_unknown(broker, order, **extra_info):
    """Mark cancel uncertainty while recording whether order-level unknown is cancel-only."""
    was_unknown = bool(broker._order_info_get(order, "execution_unknown", False))
    was_cancel_only = bool(
        broker._order_info_get(order, "execution_unknown_from_cancel_only", False)
    )
    cancel_only = (
        (not was_unknown) or was_cancel_only
    ) and not broker._has_non_cancel_uncertainty_flag(order)
    order.addinfo(
        cancel_execution_unknown=True,
        execution_unknown=True,
        execution_unknown_from_cancel_only=cancel_only,
        **extra_info,
    )


def _cancel_rejection_unknown_clear_fields(broker, order):
    """Return fields clearing order-level ``execution_unknown`` only when cancel-only."""
    if (
        bool(broker._order_info_get(order, "execution_unknown", False))
        and bool(broker._order_info_get(order, "cancel_execution_unknown", False))
        and bool(broker._order_info_get(order, "execution_unknown_from_cancel_only", False))
        and not broker._has_non_cancel_uncertainty_flag(order)
    ):
        return {
            "execution_unknown": False,
            "execution_unknown_from_cancel_only": False,
        }
    return {}


def _pending_trade_update_limit(broker):
    try:
        return max(int(broker.p.pending_trade_update_limit or 0), 0)
    except (TypeError, ValueError):
        return 0


def _defer_trade_update(broker, update):
    """Temporarily hold a trade update until a later order update maps it."""
    limit = broker._pending_trade_update_limit()
    if limit <= 0:
        broker._emit_runtime_event(
            "trade_update_dropped",
            level="ERROR",
            error_code="unmatched_trade_update",
            error_msg=(
                "Remote trade update could not be matched to a local order and "
                "pending trade caching is disabled"
            ),
            status="dropped",
            details=broker._trade_update_details(update),
        )
        return

    while len(broker._pending_trade_updates) >= limit:
        dropped = broker._pending_trade_updates.popleft()
        broker._emit_runtime_event(
            "trade_update_dropped",
            level="ERROR",
            error_code="pending_trade_update_limit_exceeded",
            error_msg="Dropped the oldest unmatched remote trade update",
            status="dropped",
            details=broker._trade_update_details(dropped),
        )

    broker._pending_trade_updates.append(deepcopy(update))
    broker._emit_runtime_event(
        "trade_update_deferred",
        level="WARNING",
        error_code="unmatched_trade_update",
        error_msg=("Remote trade update was deferred until a matching order identifier arrives"),
        status="deferred",
        details=broker._trade_update_details(update),
    )


def _retry_pending_trade_updates(broker):
    """Retry deferred trade updates after order identifiers are refreshed."""
    if not broker._pending_trade_updates:
        return

    pending = broker._pending_trade_updates
    broker._pending_trade_updates = collections.deque()
    while pending:
        update = pending.popleft()
        status = broker._apply_trade_update(update, defer_unmatched=False)
        if status == "unmatched":
            broker._pending_trade_updates.append(update)


def _apply_order_update(broker, update, *, from_query=False, from_store_callback=False):
    """Project a normalized SDK order observation into a Backtrader Order."""
    order = broker._lookup_order(update)
    if order is None:
        return None

    broker._cache_order_identifiers(
        order, update, from_store_callback=from_store_callback and not from_query
    )
    broker._retry_pending_trade_updates()

    status = broker._normalize_remote_order_status(update.get("status"))
    was_unknown = bool(broker._order_info_get(order, "execution_unknown", False))
    if update.get("execution_unknown") is True or status == "unknown":
        if order.alive():
            order.addinfo(execution_unknown_from_cancel_only=False)
            if not was_unknown:
                order.addinfo(execution_unknown=True)
                broker.notify(order)
                broker._request_order_reconcile(order)
        return None

    status_msg = str(broker._redact_runtime_value(update.get("status_msg") or ""))
    if status_msg:
        order.addinfo(error_msg=status_msg)

    if (
        broker._uses_service_execution_recovery()
        and bool(broker._order_info_get(order, "service_execution_recovery_managed", False))
        and update.get("execution_source") == "cumulative"
        and status in {"partial", "completed", "canceled"}
    ):
        if status in {"completed", "canceled"}:
            order.addinfo(
                remote_terminal_status=status,
                remote_terminal_filled=update.get("filled_quantity"),
            )
        return broker._apply_trade_from_order_update(order, update)

    if status in {"accepted", "partial", "completed", "canceled", "rejected", "expired"}:
        order.addinfo(
            execution_unknown=False,
            execution_unknown_from_cancel_only=False,
            reconcile_requested=False,
            reconcile_exhausted=False,
            reconcile_next_monotonic_ns=None,
        )
        if status in {"completed", "canceled", "rejected", "expired"}:
            order.addinfo(
                cancel_requested_remote=False,
                cancel_execution_unknown=False,
                cancel_intent_active=False,
                cancel_deadline_monotonic_ns=None,
                cancel_deadline_unknown_marked=False,
                cancel_retry_due_monotonic_ns=None,
                cancel_retry_exhausted=False,
            )
        elif from_query and bool(broker._order_info_get(order, "cancel_execution_unknown", False)):
            order.addinfo(
                cancel_requested_remote=False,
                cancel_execution_unknown=False,
                cancel_intent_active=True,
                cancel_reconcile_confirmed_live=True,
                cancel_deadline_monotonic_ns=None,
                cancel_deadline_unknown_marked=False,
            )

    if status == "accepted":
        if order.status < order.Accepted or was_unknown:
            order.accept(broker)
            broker.notify(order)
        return None

    if status == "partial":
        order.addinfo(execution_pending_trades=True)
        if order.status < order.Accepted:
            order.accept(broker)
        if order.executed.size:
            order.partial()
        broker.notify(order)
        return "pending_fills"

    if status in {"completed", "canceled", "rejected", "expired"}:
        # Only the SDK's canonical terminal observation and its cumulative
        # filled quantity can close a local order. Order snapshots never
        # create execution bits; those come from separately correlated fills.
        return broker._apply_trade_terminal_status(order, update, status)

    if status == "cancel_rejected":
        if bool(broker._order_info_get(order, "cancel_requested_remote", False)):
            order.addinfo(
                cancel_requested_remote=False,
                cancel_execution_unknown=False,
                cancel_intent_active=False,
                cancel_deadline_monotonic_ns=None,
                cancel_deadline_unknown_marked=False,
                reconcile_requested=False,
                cancel_reject_msg=status_msg,
                cancel_reject_code=str(
                    broker._redact_runtime_value(update.get("error_code") or "")
                ),
                **broker._cancel_rejection_unknown_clear_fields(order),
            )
            broker.notify(order)
    return None


def _apply_trade_update_impl(
    broker,
    update,
    *,
    defer_unmatched=True,
    from_cumulative_status=False,
    position_override=None,
):
    """Project one Store-correlated fill into Backtrader order and position state."""
    trade_key = None if from_cumulative_status else broker._trade_dedupe_key(update)
    if trade_key and trade_key in broker._seen_trade_ids:
        return broker._apply_repeated_fill_fee(trade_key, update)

    order = broker._lookup_order(update)
    if order is None:
        # A fill an earlier process applied (restart): at most a late fee.
        durable = broker._apply_durable_fill_fee(trade_key, update)
        if durable is not None:
            return durable
        if defer_unmatched:
            broker._defer_trade_update(update)
        return "unmatched"

    if bool(broker._order_info_get(order, "ledger_mismatch", False)):
        if trade_key:
            broker._quarantined_trade_ids.add(trade_key)
            broker._seen_trade_ids.add(trade_key)
        return "quarantined"

    if trade_key is None and not from_cumulative_status:
        trade_key = broker._trade_dedupe_key(update, order=order)
    if not from_cumulative_status and trade_key is None:
        return broker._block_trade_identity_mismatch(
            order,
            update,
            "trade_id_unavailable",
            "SDK fill omitted its unique trade_id/fill_id; refusing un-deduplicable fill",
        )
    if trade_key and trade_key in broker._seen_trade_ids:
        return broker._apply_repeated_fill_fee(trade_key, update)

    side_present, remote_is_buy = broker._explicit_trade_side(update)
    if not side_present or remote_is_buy is None or remote_is_buy != bool(order.isbuy()):
        error_code = "trade_side_unrecognized" if remote_is_buy is None else "trade_side_mismatch"
        return broker._block_trade_identity_mismatch(
            order,
            update,
            error_code,
            "SDK fill side is missing, unrecognized, or conflicts with the local order",
        )

    identity_error = broker._trade_position_identity_error(order, update)
    if identity_error is not None:
        return broker._block_trade_identity_mismatch(order, update, *identity_error)

    fill_qty = broker._neutral_decimal(
        broker._extract_update_value(update, "quantity"), positive=True
    )
    fill_price = broker._neutral_decimal(
        broker._extract_update_value(update, "price"), positive=True
    )
    if fill_qty is None or fill_price is None:
        return broker._block_trade_identity_mismatch(
            order,
            update,
            "fill_quantity_or_price_invalid",
            "SDK fill quantity and price must be finite positive neutral values",
        )

    remaining_qty = broker._neutral_decimal(broker._order_remaining_qty(order))
    if remaining_qty is None or fill_qty > remaining_qty + Decimal("0.000000000001"):
        return broker._block_trade_identity_mismatch(
            order,
            update,
            "trade_size_exceeds_remaining",
            "SDK fill quantity exceeds the locally remaining order quantity",
        )

    fill_quantity = float(fill_qty)
    price = float(fill_price)
    if broker._is_dual_side_mode():
        result = broker._apply_dual_side_trade_update(order, update, fill_quantity, price)
        if result != "applied":
            return result
        if trade_key:
            broker._seen_trade_ids.add(trade_key)
            broker._remember_applied_fill(trade_key, order, fill_qty, fill_price, update)
            broker._flush_durable_fills(order)  # its notification was journaled already
        if broker._order_info_get(order, "managed_terminal_target") is not None:
            previous_status = order.status
            broker._set_status_after_fill(order)
            if order.status != previous_status:
                broker.notify(order)
        return result

    signed_fill = fill_quantity if remote_is_buy else -fill_quantity
    position = (
        position_override
        if position_override is not None
        else broker.positions[broker._position_key(order.data)]
    )
    preview = position.clone()
    old_size = preview.size
    old_price = preview.price
    comminfo = order.comminfo or broker.getcommissioninfo(order.data)
    psize, pprice, opened, closed = preview.update(
        signed_fill,
        price,
        dt=broker._execution_datetime(update),
    )

    actual_commission, commission_error = broker._normalized_commission(update)
    allow_local_estimate = not (
        bool(getattr(broker.store, "_sdk_mode", False))
        or broker._uses_async_commands()
        or broker.__dict__.get("_gateway_stream_binding") is not None
    )
    # Keywords: the helper takes (opened_qty, closed_qty); a positional
    # (closed, opened) call booked an opening fill's fee as closed (F5).
    closed_commission, opened_commission = broker._execution_commissions(
        comminfo,
        price,
        opened_qty=abs(opened),
        closed_qty=abs(closed),
        # A provider-native amount has no proved account-currency conversion
        # on SDK/async/Gateway routes. Keep it in the per-currency ledger,
        # not in the framework's account-denominated scalar commission.
        actual_commission=actual_commission if allow_local_estimate else None,
        allow_local_estimate=allow_local_estimate,
    )
    closed_value = broker._execution_value(comminfo, closed, old_price or price)
    opened_value = broker._execution_value(comminfo, opened, price)
    pnl = 0.0
    if closed:
        pnl = (
            comminfo.profitandloss(-closed, old_price, price)
            if comminfo is not None
            else abs(closed) * (price - old_price if old_size > 0 else old_price - price)
        )

    position.__dict__.update(preview.__dict__)
    if not allow_local_estimate:
        order.addinfo(
            commission_source="sdk" if actual_commission is not None else "unavailable",
            actual_commission_known=actual_commission is not None,
            commission_error=(
                "fee_currency_not_account_bound"
                if actual_commission is not None
                else commission_error or "sdk_fee_unavailable"
            ),
            pnl_status="PNL_INCOMPLETE",
            execution_commission_unavailable=True,
            execution_pnl_unavailable=True,
            observed_fee_amount=broker._extract_update_value(update, "fee"),
            observed_fee_currency=broker._extract_update_value(update, "fee_currency"),
            observed_fee_unit=broker._extract_update_value(update, "fee_unit"),
        )
    elif actual_commission is not None:
        order.addinfo(
            commission_source="sdk",
            actual_commission_known=True,
            pnl_status="COMPLETE",
        )
    else:
        order.addinfo(
            commission_source="backtrader_comminfo",
            actual_commission_known=False,
        )

    order.execute(
        dt=broker._order_execution_dt(order),
        size=signed_fill,
        price=price,
        closed=closed,
        closedvalue=closed_value,
        closedcomm=closed_commission,
        opened=opened,
        openedvalue=opened_value,
        openedcomm=opened_commission,
        margin=0.0,
        pnl=pnl,
        psize=psize,
        pprice=pprice,
    )
    if actual_commission is not None:
        broker._record_provider_fee(order, update, actual_commission)
    broker._cache_order_identifiers(order, update)
    if trade_key:
        broker._remember_applied_fill(trade_key, order, fill_qty, fill_price, update)
    broker._set_status_after_fill(order)
    broker.notify(order)
    if trade_key:
        broker._seen_trade_ids.add(trade_key)
    return "applied"


def _freeze_order_execution_contract(broker, order, *, replace=False):
    """Capture the neutral order identity used to correlate later SDK fills."""
    existing = broker._order_execution_contracts.get(order.ref)
    if existing is not None and not replace:
        return existing
    from bt_api_py.broker_event_envelope import (
        normalize_neutral_code_text,
        normalize_neutral_quantity_unit,
    )

    sdk_contract = broker._order_info_get(order, "sdk_execution_contract")
    if isinstance(sdk_contract, dict) and sdk_contract:
        raw = dict(sdk_contract)
        source = "sdk_request"
    else:
        raw = {
            "side": "buy" if order.isbuy() else "sell",
            "position_side": broker._order_info_get(order, "position_side"),
            "offset": broker._order_info_get(order, "offset"),
            "position_mode": broker._order_info_get(
                order, "position_mode", broker.get_param("position_mode")
            ),
            "quantity_unit": broker._order_info_get(order, "quantity_unit"),
            "requested_quantity": str(abs(float(order.size or 0.0))),
        }
        source = "broker_intent"
    contract = {
        "side": normalize_neutral_code_text(raw.get("side")),
        "position_side": normalize_position_side(raw.get("position_side")),
        "offset": normalize_position_offset(raw.get("offset")),
        "position_mode": normalize_position_mode(raw.get("position_mode")),
        "quantity_unit": normalize_neutral_quantity_unit(raw.get("quantity_unit")),
        "requested_quantity": str(raw.get("requested_quantity") or ""),
        "source": source,
    }
    broker._order_execution_contracts[order.ref] = contract
    return contract


def _trade_position_identity_error(broker, order, update):
    """Check only neutral fill fields against the frozen local order identity."""
    contract = broker._order_execution_contracts.get(order.ref)
    if contract is None:
        contract = broker._freeze_order_execution_contract(order)
    expected_unit = contract.get("quantity_unit")
    remote_unit = broker._extract_update_value(update, "quantity_unit")
    if expected_unit is None:
        if bool(getattr(broker.store, "_sdk_mode", False)):
            return (
                "fill_quantity_unit_unavailable",
                "The SDK order request has no bound neutral quantity unit",
            )
        return None
    if remote_unit in (None, ""):
        return (
            "fill_quantity_unit_unavailable",
            "The SDK fill omitted its neutral quantity unit",
        )
    from bt_api_py.broker_event_envelope import normalize_neutral_quantity_unit

    normalized = normalize_neutral_quantity_unit(remote_unit)
    if normalized is None:
        return (
            "fill_quantity_unit_unrecognized",
            "The SDK fill quantity unit is not a neutral string",
        )
    if normalized != expected_unit:
        return (
            "fill_quantity_unit_mismatch",
            "The SDK fill quantity unit conflicts with the local order",
        )
    return None


def _managed_terminal_evidence_complete(broker, order, target):
    """Compare a managed terminal target with already-correlated fill facts."""
    expected = broker._neutral_decimal(target.get("filled"))
    if expected is None or expected < 0:
        return False
    if expected == 0:
        return abs(float(order.executed.size or 0.0)) <= 1e-12
    average = broker._neutral_decimal(target.get("average_price"), positive=True)
    expected_fee = broker._neutral_decimal(target.get("cumulative_commission"))
    currency = target.get("fee_currency")
    # Ordinary OrderRecordView has no cumulative commission currency. Its
    # bare amount cannot be compared to a denominated fee or used to invent
    # one; each already-correlated fill must have its own validated fee.
    if average is None or (
        currency is not None and (type(currency) is not str or not currency or expected_fee is None)
    ):
        return False
    quantity = notional = commission = Decimal("0")
    currencies = set()
    for _key, entry in list((broker.__dict__.get("_applied_fill_fees") or {}).items()):
        recorded_order, fill_qty, fill_price, fill_fee, fill_currency = entry
        if recorded_order is not order:
            continue
        if fill_fee is None or type(fill_currency) is not str or not fill_currency:
            return False
        currencies.add(fill_currency)
        if len(currencies) > 1:
            order.addinfo(pnl_status="PNL_INCOMPLETE", execution_pnl_unavailable=True)
            return False
        if currency is not None and fill_currency != currency:
            return False
        quantity += fill_qty
        notional += fill_qty * fill_price
        if currency is not None:
            commission += fill_fee
    tolerance = Decimal("0.000000000001")
    return (
        abs(quantity - expected) <= tolerance
        and abs(Decimal(str(abs(float(order.executed.size or 0)))) - expected) <= tolerance
        and abs(notional - expected * average) <= tolerance * max(Decimal("1"), abs(notional))
        and (
            currency is None
            or (abs(commission - expected_fee) <= tolerance * max(Decimal("1"), abs(expected_fee)))
        )
    )


def _set_status_after_fill(broker, order):
    """Account for late fills without reviving a remotely canceled remainder."""
    expected = float(broker._order_info_get(order, "remote_terminal_filled", 0))
    executed = abs(float(order.executed.size or 0))
    if executed < expected - 1e-12:
        order.addinfo(execution_pending_trades=True)
        if executed > 0:
            order.partial()
        else:
            order.accept(broker)
        return
    target = broker._order_info_get(order, "managed_terminal_target")
    if isinstance(target, Mapping) and not _managed_terminal_evidence_complete(
        broker, order, target
    ):
        order.addinfo(
            execution_pending_trades=True,
            execution_unknown=True,
            execution_unknown_from_cancel_only=False,
            error_code="managed_terminal_fill_evidence_incomplete",
        )
        if executed > 0:
            order.partial()
        else:
            order.accept(broker)
        return
    order.addinfo(execution_pending_trades=False)
    if isinstance(target, Mapping):
        order.addinfo(
            execution_unknown=False, execution_unknown_from_cancel_only=False, error_code=None
        )
    if broker._order_remaining_qty(order) <= 1e-12:
        order.completed()
    else:
        terminal = broker._order_info_get(order, "remote_terminal_status")
        if terminal == "canceled":
            order.cancel()
        elif terminal == "expired":
            order.status = order.Expired
            order.executed.dt = broker._order_execution_dt(order)
        else:
            order.partial()
    if not order.alive():
        broker._clear_order_mappings(order)


def _prepare_order_correlation(broker, order):
    """Bind a provider-neutral write identity through the SDK-backed Store."""
    method = getattr(broker.store, "prepare_order_correlation", None)
    if not callable(method):
        raise _OrderCorrelationUnavailableError(
            "The unified SDK facade does not support order-correlation preparation"
        )
    correlation = method(order)
    if correlation is None:
        raise _OrderCorrelationUnavailableError(
            "The unified SDK facade did not return a bound order correlation"
        )
    return correlation


def _verify_order_response(broker, correlation, response):
    """Accept only an SDK-verified response for the prepared correlation."""
    method = getattr(broker.store, "verify_order_response", None)
    if not callable(method):
        return False
    try:
        return method(correlation, response) is True
    except Exception as exc:
        _safe_log("warning", "btapibroker: order response verification failed")
        broker._sanitize_exception(exc)
        return False


def _verify_order_reconciliation(broker, correlation, response):
    """Accept one Store projection only after its SDK snapshot is revalidated."""
    method = getattr(broker.store, "verify_order_reconciliation", None)
    if not callable(method):
        return False
    try:
        result = method(correlation, response)
    except Exception as exc:
        _safe_log("warning", "btapibroker: order reconciliation verification failed")
        broker._sanitize_exception(exc)
        return False
    return type(result) is bool and result is True


def _verify_reconciliation_snapshot(broker, response):
    """Revalidate an account snapshot's SDK lease before advancing the barrier."""
    method = getattr(broker.store, "verify_reconciliation_snapshot", None)
    if not callable(method):
        return False
    try:
        result = method(response)
    except Exception as exc:
        _safe_log("warning", "btapibroker: reconciliation snapshot verification failed")
        broker._sanitize_exception(exc)
        return False
    return type(result) is bool and result is True


def _verify_cancel_response(broker, correlation, response):
    """Accept only an SDK-verified cancellation result for a known order."""
    method = getattr(broker.store, "verify_cancel_response", None)
    if not callable(method):
        return False
    try:
        return method(correlation, response) is True
    except Exception as exc:
        _safe_log("warning", "btapibroker: cancel response verification failed")
        broker._sanitize_exception(exc)
        return False


def _normalized_commission(broker, update):
    """Return an SDK-projected fee only when its denomination is explicit."""
    amount = _extract_update_value(update, "fee")
    currency = _extract_update_value(update, "fee_currency")
    unit = _extract_update_value(update, "fee_unit")
    try:
        from bt_api_py.reconciliation import parse_reported_commission
    except ImportError:
        return None, "fee_contract_unavailable"
    commission, error = parse_reported_commission(amount, currency, unit)
    if error is not None:
        return None, error
    return float(commission.amount), None


def _execution_commissions(
    cls,
    comminfo,
    price,
    opened_qty,
    closed_qty,
    offset=None,
    actual_commission=None,
    allow_local_estimate=True,
):
    """Project an SDK fee or an explicitly configured Backtrader comminfo."""
    opened_qty = abs(float(opened_qty or 0.0))
    closed_qty = abs(float(closed_qty or 0.0))
    if actual_commission is not None:
        total_commission = float(actual_commission)
        total_qty = opened_qty + closed_qty
        if total_qty <= 0.0:
            return 0.0, 0.0
        if closed_qty <= 0.0:
            return 0.0, total_commission
        if opened_qty <= 0.0:
            return total_commission, 0.0
        closed_commission = total_commission * (closed_qty / total_qty)
        return closed_commission, total_commission - closed_commission
    if not allow_local_estimate or comminfo is None:
        return 0.0, 0.0
    closed_commission = (
        float(comminfo.getcommission(closed_qty, price) or 0.0) if closed_qty > 0.0 else 0.0
    )
    opened_commission = (
        float(comminfo.getcommission(opened_qty, price) or 0.0) if opened_qty > 0.0 else 0.0
    )
    return closed_commission, opened_commission


def _execution_value(comminfo, size, price):
    """Project value through an explicitly configured Backtrader comminfo."""
    size = float(size or 0.0)
    price = float(price or 0.0)
    if not math.isfinite(size) or not math.isfinite(price):
        raise ValueError("execution value requires finite size and price")
    if not size:
        return 0.0
    if comminfo is None:
        return abs(size) * abs(price)
    return abs(float(comminfo.getoperationcost(size, price) or 0.0))


def _execution_datetime(update):
    """Convert a remote broker update timestamp into a best-effort datetime."""
    stamp = update.get("timestamp")
    if isinstance(stamp, _dt.datetime):
        return stamp
    if isinstance(stamp, str) and stamp:
        today = _dt.date.today()
        for fmt in ("%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y%m%d %H:%M:%S"):
            try:
                parsed = _dt.datetime.strptime(stamp, fmt)
            except ValueError:
                _safe_log("debug", "btapibroker:8151 ignored ValueError")
                continue
            if fmt == "%H:%M:%S":
                return _dt.datetime.combine(today, parsed.time())
            return parsed
    # Naive UTC fallback (consistent with the naive datetimes returned above,
    # used for backtrader order bookkeeping). utcnow() is deprecated in 3.12+.
    return _dt.datetime.now(_dt.timezone.utc).replace(tzinfo=None)


def _order_execution_dt(broker, order):
    """Pick a stable execution dt compatible with backtrader order bookkeeping."""
    context = broker.__dict__.get("_gateway_stream_execution_time")
    if context is not None:
        if context[0] is not order:
            raise ValueError("GATEWAY_EXECUTION_TIME_SCOPE")
        return context[1]
    if _order_info_get(order, "service_execution_recovery_v2_trade_time_verified", False) is True:
        match_datenum = _order_info_get(order, "service_execution_recovery_v2_match_datenum")
        if (
            type(match_datenum) is not float
            or not math.isfinite(match_datenum)
            or match_datenum <= 0.0
        ):
            raise ValueError("managed paper execution time projection is invalid")
        return match_datenum
    try:
        if len(order.data):
            return order.data.datetime[0]
    except Exception as e:
        _safe_log("warning", "btapibroker:8182 fallback on Exception")
        _safe_log("debug", "Failed to get order execution datetime: %s", e)
    return 0.0
