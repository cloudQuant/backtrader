"""Broker order commands, local deadlines and notification/control workflows.

The Store/SDK owns provider writes. These functions preserve the existing
Backtrader order lifecycle, approval and fail-closed checks; no new direct
fallback or account authority is introduced.
"""

from __future__ import annotations

import collections
import datetime as _dt
import time
from collections.abc import Mapping
from copy import copy, deepcopy

from ...order import BuyOrder, SellOrder
from ...position import Position, normalize_position_side
from ._broker_logging import _safe_log
from ._btapi_owner_fence import finish_dispatch_lease as _finish_owner_lease
from ._btapi_owner_fence import lease_outcome_for_error as _owner_lease_error_outcome
from ._btapi_owner_fence import lease_outcome_for_response as _owner_lease_response_outcome

_DATA_NAME_KEYS = ("data_name",)


def _extract_update_value(update, *keys):
    from . import _broker_projection as projection

    return projection._extract_update_value(update, *keys)


def submit(broker, order):
    """Submit an order through the store."""
    if broker._is_market_data_only():
        return broker._market_data_only_submit(order)
    if (
        getattr(broker.store, "_gateway_mode", False)
        and broker.__dict__.get("_gateway_stream_binding") is None
    ):
        broker._gateway_auto_bind(order.owner)
        if broker.__dict__.get("_gateway_stream_binding") is None:
            raise RuntimeError("GATEWAY_STREAM_FEED_NOT_READY")
    if broker.__dict__.get("_gateway_stream_binding") is not None:
        return broker._gateway_submit_order(order)
    if broker._direct_active():
        return broker._direct_submit(order)
    if getattr(broker, "factor_execution_coordinator", None) is not None:
        return broker._reject_order(
            order,
            "managed_execution_authorization_unavailable",
            "Managed execution requires the SDK authorization and completion contract.",
        )
    session = broker._service_execution_session
    route_error = session.strategy_order_route_error(order) if session is not None else None
    if route_error is not None:
        return broker._reject_order(
            order,
            route_error,
            "This Strategy does not match the active execution writer scope.",
        )
    if (
        bool(getattr(broker.store, "_sdk_mode", False))
        and not broker._startup_ready
        and not broker._is_risk_reducing_order(order)
    ):
        return broker._reject_order(
            order,
            "startup_preflight_incomplete",
            "SDK opening orders remain locked until startup evidence is complete",
        )
    try:
        broker._freeze_position_mode("first order submission")
        safety_error = broker._placement_safety_error(order)
        if safety_error is not None:
            code, message = safety_error
            return broker._reject_order(order, code, message)
        audit_error = broker._position_audit_order_error(order)
        if audit_error is not None:
            code, message = audit_error
            return broker._reject_order(order, code, message)
        rules_error = broker._execution_rules_error(order)
        if rules_error is not None:
            code, message = rules_error
            return broker._reject_order(order, code, message)
        validation_error = broker._validate_order(order)
        if validation_error is not None:
            code, message = validation_error
            return broker._reject_order(order, code, message)
    except Exception as exc:
        _safe_log("warning", "btapibroker:2614 fallback on Exception")
        return broker._reject_order(
            order,
            "pre_trade_state_refresh_failed",
            f"Pre-trade account/position refresh failed: {exc}",
        )

    risk_reducing = broker._is_risk_reducing_order(order)
    if not broker._trading_enabled and not risk_reducing:
        return broker._reject_order(
            order,
            "trading_disabled",
            "Trading is currently disabled for this broker session",
        )

    if broker._strategy_paused and not risk_reducing:
        return broker._reject_order(
            order,
            "strategy_paused",
            "Strategy order routing is currently paused",
        )

    # Iteration 60 (P0-3): a ledger-gated account admits each order
    # against the strategy's own book before anything is dispatched.
    ledger_error = broker._direct_ledger_admission_error(order)
    if ledger_error is not None:
        code, message = ledger_error
        return broker._reject_order(order, code, message)

    approval_error = broker._consume_approval_operation(
        order,
        risk_reducing=risk_reducing,
        operation="submit",
    )
    if approval_error is not None:
        code, message = approval_error
        return broker._reject_order(order, code, message)

    if (
        broker._execution_recovery is not None
        and broker._order_info_get(order, "execution_role") == "recovery_exit"
    ):
        # The recovery token authorizes one exact action.  Any rejected,
        # timed-out, or ambiguous remote attempt requires a fresh SDK plan.
        broker._execution_recovery_close_attempted = True

    correlation = None
    try:
        order.submit(broker)
        order.addcomminfo(broker.getcommissioninfo(order.data))
        broker._freeze_order_execution_contract(order, replace=True)
        if broker.store is None:
            raise ValueError("BtApiBroker requires a BtApiStore instance")
        # A managed route (ServiceExecutionSession, managed runtime) owns
        # the write identity and verifies its typed result itself; the
        # direct SDK correlation applies only to Store-dispatched writes.
        # (Iteration 60: the iteration-53 split required it for every
        # SDK-mode write, so every managed order became UNKNOWN.)
        managed_route = bool(getattr(broker.store, "managed_execution_active", False))
        if not managed_route:
            correlation = broker._prepare_order_correlation(order)
            broker._order_correlations[order.ref] = correlation
        # Iteration 60 (G1): early owner pre-check, then a synchronous
        # Store write runs under an SDK dispatch lease (queued Stores
        # take the lease in their command worker).
        fence_error = broker._account_owner_fence_error()
        owner_lease = None
        if fence_error is None:
            owner_lease, fence_error = broker._acquire_account_owner_lease("submit", order)
        if fence_error is not None:
            broker._order_correlations.pop(order.ref, None)
            code, message = fence_error
            return broker._reject_order(order, code, message)
        try:
            response = broker.store.submit_order(order)
        except BaseException as exc:
            _finish_owner_lease(owner_lease, _owner_lease_error_outcome(exc))
            raise
        _finish_owner_lease(owner_lease, _owner_lease_response_outcome(response))
        queued_receipt = bool(
            isinstance(response, Mapping)
            and response.get("kind") == "command_receipt"
            and response.get("queued") is True
        )
        if queued_receipt:
            # Store queue admission is only a handoff receipt.  The order
            # remains Submitted until the worker posts an SDK-verified
            # acknowledgement through command_completion.
            broker.orders[order.ref] = order
            order.addinfo(submit_command_queued=True)
            broker.notify(order)
            return order
        if not managed_route and not broker._verify_order_response(correlation, response):
            return broker._accept_unknown_submission(
                order,
                RuntimeError("sdk_order_response_unverified"),
                "sdk_order_response_unverified",
            )
        broker._freeze_order_execution_contract(order, replace=True)
        if (
            isinstance(response, dict)
            and response.get("kind") == "service_execution_recovery_restore"
        ):
            broker.orders[order.ref] = order
            broker._restore_service_execution_order(order, response)
            intent_id = broker._order_info_get(order, "managed_intent_id")
            if isinstance(intent_id, str):
                broker._recovery_orders_by_intent[intent_id] = order
            broker._defer_service_execution_recovery_snapshot_notification(order)
            return order
        if managed_route:
            return broker._apply_managed_submit_projection(order, response)
        if (
            isinstance(response, Mapping)
            and response.get("kind") == "command_receipt"
            and response.get("queued") is not True
        ):
            return broker._reject_order(
                order,
                str(response.get("error_code") or "command_queue_rejected"),
                str(response.get("error_msg") or "SDK command queue rejected the order"),
            )
        submit_error = broker._submit_response_error(response)
        if submit_error is not None:
            error_code, error_msg = submit_error
            broker._attach_remote_error_code(order, response)
            return broker._reject_order(order, error_code, error_msg)
        order.accept(broker)

        if isinstance(response, Mapping):
            broker._cache_order_identifiers(order, response)

        broker.orders[order.ref] = order
        if (
            isinstance(response, dict)
            and response.get("service_execution_recovery_required") is True
        ):
            broker._bind_live_recovery_order(order)
            # The submit reply is acceptance-only. A later durable
            # event-page receipt is the only authority for a fill.
            broker.notify(order, recovery_restore_only=True)
            return order
        broker.notify(order)
        return order
    except TimeoutError as exc:
        broker._sanitize_exception(exc)
        # Once a write call may have reached the SDK, a timeout is UNKNOWN.
        return broker._accept_unknown_submission(order, exc, "submit_timeout")
    except Exception as exc:
        _safe_log("error", "btapibroker: submit failed")
        broker._sanitize_exception(exc)
        if bool(getattr(exc, "execution_unknown", False)) or (
            bool(getattr(broker.store, "_sdk_mode", False))
            and not bool(getattr(exc, "definite_reject", False))
        ):
            return broker._accept_unknown_submission(
                order,
                exc,
                broker._safe_exception_code(exc, "remote_execution_unknown"),
            )
        if bool(getattr(exc, "definite_reject", False)):
            code = broker._safe_exception_code(exc, "remote_submit_rejected")
            order.addinfo(remote_error_code=code)
            return broker._reject_order(
                order,
                code,
                "The unified SDK facade rejected the order before dispatch.",
            )
        order.addinfo(
            error_code="remote_submit_failed",
            error_msg="Remote submission failed before its outcome could be classified",
        )
        order.reject(broker)
        broker.orders[order.ref] = order
        broker.notify(order)
        raise


def cancel(broker, order):
    """Cancel an existing order through the store."""
    if broker._is_market_data_only():
        return broker._market_data_only_cancel(order)
    if (
        getattr(broker.store, "_gateway_mode", False)
        and broker.__dict__.get("_gateway_stream_binding") is None
    ):
        if order is None:
            return None
        broker._gateway_auto_bind(order.owner)
        if broker.__dict__.get("_gateway_stream_binding") is None:
            raise RuntimeError("GATEWAY_STREAM_FEED_NOT_READY")
    if broker.__dict__.get("_gateway_stream_binding") is not None:
        return broker._gateway_cancel_order(order)
    if order is None:
        return None
    if broker._direct_active():
        return broker._direct_cancel(order)

    if getattr(broker, "factor_execution_coordinator", None) is not None:
        order.addinfo(
            cancel_requested_remote=False,
            cancel_rejected_local=True,
            error_code="managed_execution_authorization_unavailable",
            error_msg="Managed cancellation requires the SDK authorization and completion contract.",
        )
        broker.notify(order)
        return order

    session = broker._service_execution_session
    route_error = session.strategy_order_route_error(order) if session is not None else None
    if route_error is not None:
        order.addinfo(
            cancel_requested_remote=False,
            cancel_rejected_local=True,
            error_code=route_error,
            error_msg="This Strategy does not match the active execution writer scope.",
        )
        broker.notify(order)
        broker._emit_runtime_event(
            "order_cancel_rejected_local",
            level="ERROR",
            order_ref=getattr(order, "ref", None),
            error_code=route_error,
            error_msg="This Strategy does not match the active execution writer scope.",
            status="rejected",
            details={"data_name": broker._position_key(order.data)},
        )
        return order

    if not order.alive():
        return order

    if (
        broker._execution_recovery is not None
        and broker._order_info_get(order, "execution_role") == "recovery_exit"
    ):
        broker._abort_recovery_dispatch(order, "execution_recovery_cancel_requires_refresh")
        order.addinfo(
            execution_unknown=True,
            execution_unknown_from_cancel_only=False,
            recovery_refresh_required=True,
            cancel_requested_remote=False,
        )
        broker.notify(order)
        return order

    if bool(broker._order_info_get(order, "cancel_requested_remote", False)):
        return order

    if broker.store is None:
        raise ValueError("BtApiBroker requires a BtApiStore instance")

    broker._ensure_cancel_deadline(order)
    if broker._uses_async_commands():
        attempts = int(broker._order_info_get(order, "cancel_retry_attempts", 0) or 0)
        maximum = max(int(broker.p.cancel_retry_max_attempts or 0), 1)
        if attempts >= maximum:
            order.addinfo(
                cancel_retry_exhausted=True,
                cancel_intent_active=True,
                execution_unknown=True,
                execution_unknown_from_cancel_only=False,
            )
            broker.notify(order)
            return order
        order.addinfo(
            cancel_retry_attempts=attempts + 1,
            cancel_retry_max_attempts=maximum,
            cancel_retry_exhausted=False,
            cancel_reconcile_confirmed_live=False,
            cancel_retry_due_monotonic_ns=None,
        )
    fence_error = broker._account_owner_fence_error()
    owner_lease = None
    if fence_error is None:
        owner_lease, fence_error = broker._acquire_account_owner_lease("cancel", order)
    if fence_error is not None:
        code, _message = fence_error
        order.addinfo(cancel_error_code=code, cancel_requested_remote=False)
        broker.notify(order)
        return order
    try:
        broker._consume_approval_operation(
            order,
            risk_reducing=True,
            operation="cancel",
        )
    except BaseException:
        _finish_owner_lease(owner_lease, "NOT_SENT")
        raise
    try:
        try:
            response = broker.store.cancel_order(order)
        except BaseException as exc:
            _finish_owner_lease(owner_lease, _owner_lease_error_outcome(exc))
            raise
        _finish_owner_lease(owner_lease, _owner_lease_response_outcome(response))
    except Exception as exc:
        _safe_log("warning", "btapibroker:2813 fallback on Exception")
        broker._sanitize_exception(exc)
        if not bool(getattr(exc, "execution_unknown", False)) and not isinstance(exc, TimeoutError):
            if bool(getattr(exc, "definite_reject", False)):
                order.addinfo(
                    cancel_requested_remote=False,
                    cancel_execution_unknown=False,
                    cancel_intent_active=False,
                    cancel_error_code=broker._safe_exception_code(exc, "remote_cancel_rejected"),
                    cancel_error_msg="The SDK rejected cancellation before dispatch.",
                    **broker._cancel_rejection_unknown_clear_fields(order),
                )
                broker.notify(order)
                return order
            raise
        broker._mark_cancel_execution_unknown(
            order,
            cancel_requested_remote=True,
            cancel_intent_active=True,
            cancel_error_code=broker._safe_exception_code(exc, "cancel_execution_unknown"),
            cancel_error_msg="Remote cancellation outcome is unknown",
        )
        broker.orders[order.ref] = order
        broker.notify(order)
        if broker._uses_async_commands():
            broker._request_order_reconcile(order)
        return order

    local_cancelled_before_send = bool(
        isinstance(response, Mapping)
        and response.get("local_cancelled_before_send") is True
        and response.get("remote_write_attempted") is False
    )
    queued_receipt = bool(
        isinstance(response, Mapping)
        and response.get("kind") == "command_receipt"
        and response.get("queued") is True
    )
    # Iteration 62 (62.08): like submit (iteration 60), a managed route
    # (ServiceExecutionSession, managed runtime) verifies its own typed
    # cancel result; the direct SDK correlation never exists for it, so
    # re-checking made every managed cancel UNKNOWN.
    if (
        not local_cancelled_before_send
        and not queued_receipt
        and bool(getattr(broker.store, "managed_execution_active", False))
    ):
        return broker._apply_managed_cancel_projection(order, response)
    if not local_cancelled_before_send and not queued_receipt:
        correlation = broker._order_correlations.get(order.ref)
        if not broker._verify_cancel_response(correlation, response):
            broker._mark_cancel_execution_unknown(
                order,
                cancel_requested_remote=True,
                cancel_intent_active=True,
                cancel_error_code="sdk_cancel_response_unverified",
            )
            broker.orders[order.ref] = order
            broker.notify(order)
            return order

    if local_cancelled_before_send:
        # The Store atomically removed this exact opening from its unsent
        # queue and publishes the original submit's local terminal update.
        # Do not enqueue a remote cancel or reconcile a nonexistent order.
        order.addinfo(
            cancel_requested_remote=False,
            cancel_intent_active=False,
            cancel_deadline_monotonic_ns=None,
            cancel_deadline_unknown_marked=False,
            cancel_retry_due_monotonic_ns=None,
            cancel_retry_exhausted=False,
            local_cancelled_before_send=True,
        )
        broker.notify(order)
        return order

    if (
        isinstance(response, Mapping)
        and response.get("kind") == "command_receipt"
        and response.get("queued") is not True
    ):
        order.addinfo(
            cancel_requested_remote=False,
            cancel_intent_active=True,
            cancel_deadline_monotonic_ns=None,
            cancel_deadline_unknown_marked=False,
            cancel_error_code=str(
                broker._redact_runtime_value(response.get("error_code") or "command_queue_rejected")
            ),
            cancel_error_msg=str(
                broker._redact_runtime_value(
                    response.get("error_msg") or "SDK command queue rejected cancellation"
                )
            ),
        )
        broker._schedule_cancel_retry(order, "cancel_enqueue_rejected")
        broker._request_order_reconcile(order)
        broker.notify(order)
        return order

    if bool(broker.p.cancel_wait_remote) or bool(getattr(broker.store, "_sdk_mode", False)):
        order.addinfo(
            cancel_requested_remote=True,
            cancel_execution_unknown=False,
            cancel_intent_active=True,
        )
        if broker._is_confirmed_terminal_order_response(response):
            update = dict(response)
            update.setdefault("kind", "order")
            update.setdefault("bt_order_ref", getattr(order, "ref", None))
            update.setdefault("data_name", broker._position_key(order.data))
            update.setdefault("side", "buy" if order.isbuy() else "sell")
            broker._apply_order_update(update)
        return order

    order.cancel()
    broker._clear_order_mappings(order)
    broker.notify(order)
    return order


def _safe_exception_code(exc, default):
    """Return a bounded identifier without copying a vendor message or URL."""
    value = getattr(exc, "code", None)
    if value in (None, ""):
        return default
    text = str(value).strip()
    if not text or len(text) > 128:
        return default
    if not all(character.isalnum() or character in "._:-" for character in text):
        return default
    return text


def _parse_approval_expiry(value):
    """Parse the signed UTC approval expiry without local-time ambiguity."""
    if value is None:
        return None
    if not isinstance(value, str) or not value.endswith("Z"):
        raise ValueError("approval_expires_at_utc must be an RFC3339 UTC timestamp")
    try:
        parsed = _dt.datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        _safe_log("error", "btapibroker:3019 re-raising ValueError")
        raise ValueError("approval_expires_at_utc must be an RFC3339 UTC timestamp") from exc
    if parsed.utcoffset() != _dt.timedelta(0):
        raise ValueError("approval_expires_at_utc must be an RFC3339 UTC timestamp")
    return parsed


def _consume_approval_operation(broker, order, *, risk_reducing, operation):
    """Atomically enforce the opening lease and audit each remote operation."""
    if broker._approval_expires_at_utc is None:
        return None
    with broker._approval_lock:
        next_count = broker._approval_operation_count + 1
        if not risk_reducing:
            if _dt.datetime.now(_dt.timezone.utc) >= broker._approval_expires_at_utc:
                return (
                    "demo_approval_expired",
                    "Demo approval expired before the opening order could be submitted",
                )
            if next_count > broker._approval_max_order_count:
                return (
                    "demo_approval_order_limit",
                    "Demo approval order-operation limit is exhausted",
                )
        broker._approval_operation_count = next_count
        if hasattr(order, "addinfo"):
            order.addinfo(
                approval_expires_at_utc=broker.p.approval_expires_at_utc,
                approval_operation_count=next_count,
                approval_max_order_count=broker._approval_max_order_count,
                approval_risk_reducing=bool(risk_reducing),
                approval_operation=str(operation),
            )
    return None


def _placement_safety_error(broker, order):
    """Block exposure while execution state or account evidence is uncertain."""
    if broker._execution_recovery is not None:
        return (
            "execution_recovery_contract_unavailable",
            "Legacy recovery dispatch lacks the unified SDK authorization contract",
        )
    if broker._is_risk_reducing_order(order):
        return None
    if broker._execution_reconciliation_required:
        return (
            "execution_reconciliation_required",
            "New exposure is blocked until SDK reconciliation proves the execution state",
        )
    if not broker._uses_async_commands():
        return None
    unknown_orders = [
        candidate
        for candidate in broker.orders.values()
        if candidate.alive()
        and (
            bool(broker._order_info_get(candidate, "execution_unknown", False))
            or bool(broker._order_info_get(candidate, "cancel_execution_unknown", False))
        )
    ]
    if unknown_orders:
        return (
            "unknown_execution_exposure",
            "New exposure is blocked until unknown orders reconcile",
        )
    pending_cancels = [
        candidate
        for candidate in broker.orders.values()
        if candidate.alive()
        and bool(broker._order_info_get(candidate, "cancel_intent_active", False))
    ]
    if pending_cancels:
        return (
            "pending_cancel_exposure",
            "New exposure is blocked while a cancellation intent is unresolved",
        )
    return None


def next(broker):
    """Refresh cached balances and positions."""
    if (
        getattr(broker.store, "_gateway_mode", False)
        and broker.__dict__.get("_gateway_stream_binding") is None
    ):
        broker._gateway_auto_bind()
        if broker.__dict__.get("_gateway_stream_binding") is None:
            return None
    if broker.__dict__.get("_gateway_stream_binding") is not None:
        return broker._gateway_stream_next()
    if broker._direct_active():
        return broker._direct_next()
    session = broker._managed_runtime_session
    if session is None:
        session = broker._service_execution_session
    if session is not None:
        session.poll(broker)
    broker._drain_store_updates()
    broker._poll_gateway_execution_events()  # R2-C, no-op unless bound
    service_recovery = broker._uses_service_execution_recovery()
    if service_recovery:
        broker._process_service_execution_recovery()
    broker._process_order_deadlines()
    if broker._uses_async_commands():
        if not service_recovery:
            broker._schedule_sdk_reconcile()
        return None
    broker._refresh_account()
    broker._sync_positions()
    broker._sync_remote_open_orders()
    broker._maybe_audit_positions()


def _ensure_cancel_deadline(broker, order):
    """Attach an independent local deadline for remote cancel confirmation."""
    existing = broker._order_info_get(order, "cancel_deadline_monotonic_ns")
    if existing not in (None, ""):
        try:
            if int(existing) > 0:
                return int(existing)
        except (TypeError, ValueError):
            _safe_log("debug", "btapibroker:3182 ignored TypeError,ValueError")

    timeout_ns = broker._order_info_get(order, "cancel_confirmation_timeout_ns")
    if timeout_ns in (None, ""):
        timeout_ns = broker._order_info_get(order, "cancel_timeout_ns")
    if timeout_ns in (None, ""):
        timeout_seconds = broker._order_info_get(order, "cancel_timeout_seconds")
        if timeout_seconds in (None, ""):
            timeout_seconds = broker.p.cancel_confirmation_timeout
        try:
            timeout_ns = int(max(float(timeout_seconds), 0.0) * 1_000_000_000)
        except (TypeError, ValueError):
            timeout_ns = 0
    try:
        timeout_ns = max(int(timeout_ns), 0)
    except (TypeError, ValueError):
        timeout_ns = 0
    deadline = time.monotonic_ns() + timeout_ns
    order.addinfo(
        cancel_deadline_monotonic_ns=deadline,
        cancel_confirmation_timeout_ns=timeout_ns,
        cancel_deadline_unknown_marked=False,
    )
    return deadline


def _execution_deadline(broker, order):
    """Read a supported explicit local execution deadline from order info."""
    for key in (
        "execution_deadline_monotonic_ns",
        "order_deadline_monotonic_ns",
        "deadline_monotonic_ns",
    ):
        value = broker._order_info_get(order, key)
        if value in (None, ""):
            continue
        try:
            return int(value)
        except (TypeError, ValueError):
            return None
    return None


def _process_order_deadlines(broker):
    """Advance execution and cancel timeouts independently of market-data bars."""
    now_ns = time.monotonic_ns()
    for order in list(broker.orders.values()):
        if not order.alive():
            continue
        if bool(broker._order_info_get(order, "service_execution_recovery_managed", False)):
            # Recovery v1 does not authorize local deadline-driven retry
            # or cancel of durable remote intent state.
            continue
        broker._retry_due_order_actions(order, now_ns)
        execution_deadline = broker._execution_deadline(order)
        cancel_triggered = bool(
            broker._order_info_get(order, "execution_deadline_cancel_requested", False)
        )
        if (
            execution_deadline is not None
            and execution_deadline > 0
            and now_ns >= execution_deadline
            and not cancel_triggered
        ):
            order.addinfo(
                execution_deadline_cancel_requested=True,
                execution_deadline_triggered_monotonic_ns=now_ns,
            )
            broker.cancel(order)

        if not order.alive():
            continue
        cancel_deadline = broker._order_info_get(order, "cancel_deadline_monotonic_ns")
        if cancel_deadline in (None, ""):
            continue
        try:
            cancel_deadline = int(cancel_deadline)
        except (TypeError, ValueError):
            _safe_log("debug", "btapibroker:3254 ignored TypeError,ValueError")
            continue
        if now_ns < cancel_deadline:
            continue
        if not bool(broker._order_info_get(order, "cancel_requested_remote", False)):
            continue
        if bool(broker._order_info_get(order, "cancel_deadline_unknown_marked", False)):
            continue
        broker._mark_cancel_execution_unknown(
            order,
            cancel_intent_active=True,
            cancel_deadline_unknown_marked=True,
            cancel_error_code="cancel_confirmation_timeout",
            cancel_error_msg="Remote cancellation was not confirmed before its deadline",
        )
        broker.notify(order)
        broker._request_order_reconcile(order)


def _retry_due_order_actions(broker, order, now_ns):
    """Retry only identity-preserving reads and confirmed-live cancellations."""
    reconcile_due = broker._order_info_get(order, "reconcile_next_monotonic_ns")
    if reconcile_due not in (None, ""):
        try:
            if now_ns >= int(reconcile_due):
                broker._request_order_reconcile(order)
        except (TypeError, ValueError):
            order.addinfo(reconcile_next_monotonic_ns=None)

    cancel_due = broker._order_info_get(order, "cancel_retry_due_monotonic_ns")
    if cancel_due in (None, ""):
        return
    try:
        due = int(cancel_due)
    except (TypeError, ValueError):
        order.addinfo(cancel_retry_due_monotonic_ns=None)
        return
    if now_ns < due or bool(broker._order_info_get(order, "cancel_requested_remote", False)):
        return
    if not bool(broker._order_info_get(order, "cancel_reconcile_confirmed_live", False)):
        return
    order.addinfo(cancel_retry_due_monotonic_ns=None)
    broker.cancel(order)


def _schedule_sdk_reconcile(broker):
    """Schedule throttled SDK reads without network I/O on this thread."""
    if broker._periodic_reconcile_pending or not broker._live_started:
        return
    startup_policy = broker.p.position_sync_policy == "startup"
    if startup_policy:
        if broker.get_orders_open() or broker._pending_trade_updates:
            return
        interval = float(broker.p.position_audit_interval or 0.0)
        if interval <= 0 or not broker._should_refresh(broker._last_position_audit, interval):
            return
    else:
        intervals = (
            (broker._last_account_refresh, float(broker.p.account_refresh_interval or 0.0)),
            (broker._last_positions_refresh, float(broker.p.positions_refresh_interval or 0.0)),
            (
                broker._last_open_orders_refresh,
                float(broker.p.open_orders_refresh_interval or 0.0),
            ),
        )
        if not any(broker._should_refresh(last, interval) for last, interval in intervals):
            return
    method = getattr(broker.store, "enqueue_reconcile", None)
    if not callable(method):
        return
    receipt = method()
    broker._periodic_reconcile_pending = bool(
        isinstance(receipt, dict) and receipt.get("queued") is True
    )
    if startup_policy and broker._periodic_reconcile_pending:
        broker._last_position_audit = time.monotonic()


def _maybe_audit_positions(broker):
    """Compare remote positions with the local ledger without importing.

    ``startup`` sessions keep confirmed fills as the accounting authority
    and never re-import snapshots. A low-frequency audit compares both
    views while nothing is in flight. Drift or an inconclusive query blocks
    new exposure until a later audit fully matches the local ledger.
    """
    interval = float(broker.p.position_audit_interval or 0.0)
    if interval <= 0:
        return
    if broker.store is None or not broker._live_started or not broker.store.is_connected:
        return
    if broker.p.position_sync_policy != "startup" or not broker._positions_snapshot_loaded:
        return
    if broker.get_orders_open() or broker._pending_trade_updates:
        return
    if not broker._should_refresh(broker._last_position_audit, interval):
        return
    broker._last_position_audit = time.monotonic()
    try:
        try:
            rows = broker.store.get_positions(force=True, raise_errors=True)
        except TypeError:
            rows = broker.store.get_positions()
        mismatches = broker._position_audit_diff(rows)
    except Exception as exc:
        _safe_log("warning", "btapibroker:3347 fallback on Exception")
        broker._position_audit_error = str(broker._redact_runtime_value(exc))
        broker._position_audit_blocked = True
        broker._emit_runtime_event(
            "position_audit_failed",
            level="ERROR",
            error_code=type(exc).__name__,
            error_msg=broker._position_audit_error,
        )
        _safe_log("warning", "position_audit_failed: %s", exc)
        return

    was_blocked = broker._position_audit_blocked
    broker._position_audit_mismatch = mismatches or None
    broker._position_audit_error = None
    broker._position_audit_blocked = bool(mismatches)
    if mismatches:
        broker._emit_runtime_event("position_audit_mismatch", level="ERROR", mismatches=mismatches)
        _safe_log("warning", "position_audit_mismatch: %s", mismatches)
    elif was_blocked:
        broker._emit_runtime_event("position_audit_recovered", status="recovered")


def _position_audit_diff(broker, rows):
    """Return ledger-vs-remote differences for tracked symbols, or None."""
    synced: "collections.defaultdict[str, Position]" = collections.defaultdict(Position)
    long_synced: "collections.defaultdict[str, Position]" = collections.defaultdict(Position)
    short_synced: "collections.defaultdict[str, Position]" = collections.defaultdict(Position)
    tracked = broker._tracked_position_alias_map()
    for item in rows or []:
        key = broker._position_row_canonical_key(item, tracked)
        if tracked and key is None:
            continue
        try:
            broker._sync_one_position(item, synced, long_synced, short_synced, key=key)
        except ValueError as exc:
            _safe_log("error", "btapibroker:3379 re-raising ValueError")
            raise ValueError("Remote position audit returned an unusable row") from exc
    local_maps = (
        [
            ("long", long_synced, broker.long_positions),
            ("short", short_synced, broker.short_positions),
        ]
        if broker._is_dual_side_mode()
        else [("net", synced, broker.positions)]
    )
    mismatches = []
    for label, remote_map, local_map in local_maps:
        for key in set(remote_map) | set(local_map):
            remote_size = float(remote_map.get(key, Position()).size or 0.0)
            local_size = float(local_map.get(key, Position()).size or 0.0)
            if label != "net":
                remote_size = abs(remote_size)
                local_size = abs(local_size)
            if abs(remote_size - local_size) <= 1e-9:
                continue
            mismatches.append(
                {
                    "symbol": key,
                    "leg": label,
                    "local_size": local_size,
                    "remote_size": remote_size,
                }
            )
    return mismatches or None


def _position_audit_order_error(broker, order):
    """Block exposure increases after an inconclusive or mismatched audit."""
    if not broker._position_audit_blocked:
        return None
    from bt_api_py.account_risk_projection import position_audit_close_error

    return position_audit_close_error(
        offset=lambda: broker._order_info_get(order, "offset"),
        order_size=lambda: order.size,
        position_key=lambda: broker._position_key(order.data),
        dual_side=lambda: broker._is_dual_side_mode(),
        position_side=lambda: normalize_position_side(
            broker._order_info_get(order, "position_side")
        ),
        is_buy=lambda: order.isbuy(),
        leg_size=lambda side, key: broker._get_leg_store(side)[key].size,
        net_size=lambda key: broker.positions[key].size,
    )


def get_notification(broker):
    """Return the next pending order notification."""
    if broker.notifs:
        return broker.notifs.popleft()
    return None


def orderstatus(broker, order):
    """Return the status for an order or order reference."""
    if hasattr(order, "status"):
        return order.status

    if order in broker.orders:
        return broker.orders[order].status

    return None


def get_orders_open(broker, safe=False):
    """Return still-open orders."""
    orders = [order for order in broker.orders.values() if order.alive()]
    if safe:
        return [order.clone() for order in orders]
    return orders


def fetch_open_orders(broker):
    """Fetch provider-side open orders through the bound store."""
    return broker._sync_remote_open_orders(force=True, raise_errors=False)


def get_open_orders(broker):
    """Alias for fetch_open_orders()."""
    return broker.fetch_open_orders()


def getopenorders(broker):
    """Compatibility alias for fetch_open_orders()."""
    return broker.fetch_open_orders()


def buy(
    broker,
    owner,
    data,
    size,
    price=None,
    plimit=None,
    exectype=None,
    valid=None,
    tradeid=0,
    oco=None,
    trailamount=None,
    trailpercent=None,
    parent=None,
    transmit=True,
    histnotify=False,
    _checksubmit=True,
    **kwargs,
):
    """Create and submit a buy order."""
    position_side, offset, order_kwargs = broker._normalize_order_meta(True, kwargs)
    order = BuyOrder(
        owner=owner,
        data=data,
        size=size,
        price=price,
        pricelimit=plimit,
        exectype=exectype,
        valid=valid,
        tradeid=tradeid,
        trailamount=trailamount,
        trailpercent=trailpercent,
        parent=parent,
        transmit=transmit,
        histnotify=histnotify,
    )
    broker._attach_position_meta(order, position_side=position_side, offset=offset, **order_kwargs)
    if oco is not None:
        order.addinfo(oco=oco)
    if broker._direct_selected():
        broker._direct_tag_order(order, valid, offset)
    return broker.submit(order)


def sell(
    broker,
    owner,
    data,
    size,
    price=None,
    plimit=None,
    exectype=None,
    valid=None,
    tradeid=0,
    oco=None,
    trailamount=None,
    trailpercent=None,
    parent=None,
    transmit=True,
    histnotify=False,
    _checksubmit=True,
    **kwargs,
):
    """Create and submit a sell order."""
    position_side, offset, order_kwargs = broker._normalize_order_meta(False, kwargs)
    order = SellOrder(
        owner=owner,
        data=data,
        size=size,
        price=price,
        pricelimit=plimit,
        exectype=exectype,
        valid=valid,
        tradeid=tradeid,
        trailamount=trailamount,
        trailpercent=trailpercent,
        parent=parent,
        transmit=transmit,
        histnotify=histnotify,
    )
    broker._attach_position_meta(order, position_side=position_side, offset=offset, **order_kwargs)
    if oco is not None:
        order.addinfo(oco=oco)
    if broker._direct_selected():
        broker._direct_tag_order(order, valid, offset)
    return broker.submit(order)


def notify(
    broker,
    order,
    *,
    recovery_receipt_id=None,
    recovery_restore_only=False,
    recovery_fill_projection=None,
):
    """Queue an order notification, optionally bound to one recovery receipt."""
    # Write-ahead of a fee correction's ledger update (closed at restart by
    # reconcile_ledger_fees if the process dies before it is journaled).
    broker._journal_ledger_fee_intent(order)
    broker._sync_direct_ledger(order)
    if broker._service_execution_recovery_suppress_notifications:
        return
    # Re-verification G3: a recovery-bound Strategy's notification is
    # journaled durably before it can be delivered (ACK after its callback).
    journaled = broker._journal_strategy_notification(order)
    if (
        journaled is not None
        and journaled.replayed
        and not journaled.fee_created
        and broker._gateway_previous_process_duplicate(order, journaled.event_id)
    ):
        # R2-C: a re-applied Gateway event a previous process journaled;
        # its fee corrections were delivered (or replayed) there too.
        broker._mark_fee_corrections_delivered(order)
        return
    # ``Order.clone`` deliberately clones execution state but retains the
    # original ``info`` mapping.  A later broker update can otherwise
    # rewrite a queued Accepted/UNKNOWN notification before Cerebro
    # dispatches it (for example UNKNOWN -> Completed in one drain pass).
    # Keep the top-level metadata snapshot independent while preserving
    # user-provided object identities stored as values such as OCO links.
    snapshot = order.clone()
    snapshot.info = copy(order.info)
    if journaled is not None:
        snapshot.notification_id = journaled.event_id
        snapshot.replayed = journaled.replayed
        snapshot.fee_correction_ids = journaled.fee_ids  # ACKed after the dispatch
        snapshot.addinfo(notification_id=journaled.event_id)
    if recovery_receipt_id is not None:
        snapshot.addinfo(service_execution_recovery_receipt_id=recovery_receipt_id)
    if recovery_restore_only:
        snapshot.addinfo(service_execution_recovery_restore_only=True)
    if recovery_fill_projection is not None:
        snapshot.addinfo(
            service_execution_recovery_fill_projection=deepcopy(recovery_fill_projection)
        )
    broker.notifs.append(snapshot)


def data_started(broker, data):
    """Hook called when a feed starts."""
    if broker._direct_active():
        broker._direct_data_started(data)


def disable_trading(broker, reason="manual"):
    """Disable new order submissions while keeping cancel support available."""
    broker._trading_enabled = False
    broker._emit_runtime_event(
        "trading_disabled",
        details={"reason": reason},
        status="disabled",
    )
    broker._emit_runtime_event(
        "account_trading_disabled",
        details={"reason": reason},
        status="disabled",
    )


def enable_trading(broker, reason="manual"):
    """Re-enable order submissions."""
    if broker._is_market_data_only():
        broker._trading_enabled = False
        broker._emit_runtime_event(
            "trading_enable_blocked",
            details={"reason": reason, "market_data_only": True},
            status="disabled",
        )
        return
    broker._trading_enabled = True
    broker._emit_runtime_event(
        "trading_enabled",
        details={"reason": reason},
        status="enabled",
    )


def pause_strategy(broker, reason="manual"):
    """Pause strategy-driven order routing without disconnecting the store."""
    broker._strategy_paused = True
    broker._emit_runtime_event(
        "strategy_paused",
        details={"reason": reason},
        status="paused",
    )
    broker._emit_runtime_event(
        "strategy_trading_paused",
        details={"reason": reason},
        status="paused",
    )


def resume_strategy(broker, reason="manual"):
    """Resume strategy-driven order routing."""
    broker._strategy_paused = False
    broker._emit_runtime_event(
        "strategy_resumed",
        details={"reason": reason},
        status="running",
    )


def force_logout(broker, reason="manual"):
    """Force the underlying store session to disconnect."""
    broker._emit_runtime_event(
        "gateway_force_logout_requested",
        details={"reason": reason},
        status="disconnecting",
    )
    broker._emit_runtime_event(
        "force_logout_requested",
        details={"reason": reason},
        status="disconnecting",
    )
    broker._live_started = False
    broker._startup_ready = False
    if broker.store is not None and broker.store.is_connected:
        broker.store.stop()


def batch_cancel(broker, orders=None):
    """Cancel a batch of live orders and return the canceled order objects."""
    if broker._is_market_data_only():
        broker._record_market_data_only_rejection("batch_cancel")
        # Do not even refresh remote orders here.  Observation sessions
        # may see account-owned orders, but cannot establish authority to
        # mutate them through this convenience path.
        broker._trading_enabled = False
        broker._emit_runtime_event(
            "batch_cancel_rejected_local",
            level="ERROR",
            status="rejected",
            error_code="market_data_only",
            error_msg="Batch cancellation is disabled for this observation-only broker session",
            details={"orders_supplied": orders is not None},
        )
        return []
    candidates = broker._batch_cancel_candidates(orders)
    requested = [
        (
            broker._order_runtime_details(item)
            if kind == "local"
            else broker._remote_order_details(item)
        )
        for kind, item in candidates
    ]
    broker._emit_runtime_event(
        "batch_cancel_requested",
        status="submitted",
        details={
            "requested_count": len(candidates),
            "orders": requested,
        },
    )

    cancelled = []
    failures = []
    for kind, item in candidates:
        if kind == "local":
            order = item
            if not order.alive():
                continue

            try:
                broker.cancel(order)
            except Exception as exc:
                _safe_log("warning", "btapibroker:3724 fallback on Exception")
                details = broker._order_runtime_details(order)
                details.update(
                    error_code=type(exc).__name__,
                    error_msg=str(broker._redact_runtime_value(exc)),
                )
                failures.append(details)
                continue

            cancelled.append(order)
            continue

        try:
            broker._cancel_remote_open_order(item)
        except Exception as exc:
            _safe_log("warning", "btapibroker:3738 fallback on Exception")
            details = broker._remote_order_details(item)
            details.update(
                error_code=type(exc).__name__,
                error_msg=str(broker._redact_runtime_value(exc)),
            )
            failures.append(details)
            continue

        cancelled.append(item)

    summary = {
        "requested_count": len(candidates),
        "cancelled_count": len(cancelled),
        "failure_count": len(failures),
        "cancelled_orders": [
            (
                broker._order_runtime_details(item)
                if hasattr(item, "alive")
                else broker._remote_order_details(item)
            )
            for item in cancelled
        ],
        "failed_orders": failures,
    }
    if failures:
        broker._emit_runtime_event(
            "batch_cancel_failed",
            level="ERROR",
            status="partial" if cancelled else "failed",
            details=summary,
        )
    else:
        broker._emit_runtime_event(
            "batch_cancel_completed",
            status="completed",
            details=summary,
        )

    return cancelled


def _batch_cancel_candidates(broker, orders=None):
    """Return local and remote-open orders that should be cancelled."""
    if orders is not None:
        return [("local", order) for order in orders]

    local_orders = broker.get_orders_open()
    candidates = [("local", order) for order in local_orders]

    def text(value):
        return value if type(value) is str and value and value == value.strip() else None

    # A reference alone is not a venue identity. Local deduplication needs
    # the SDK's explicit local-ref/data-name binding and a consistent ID.
    local_bindings = {}
    for order in local_orders:
        ref = getattr(order, "ref", None)
        data = getattr(order, "data", None)
        name = text(broker._position_key(data)) if data is not None else None
        if type(ref) is int and ref > 0 and name is not None:
            local_bindings[(ref, name)] = (
                text(broker._order_info_get(order, "external_order_id")),
                text(broker._order_info_get(order, "client_order_id")),
            )

    # Reconciliation identifies an order by instrument_ref and order_id;
    # data_name binds the Feed to a single Store route. Do not collapse IDs
    # from other instruments or from rows whose scope is incomplete.
    seen_external = {}
    seen_client = {}

    remote_orders = broker._sync_remote_open_orders(force=True, raise_errors=False)
    for item in remote_orders:
        if not isinstance(item, dict):
            continue
        raw_external = broker._remote_external_order_id(item)
        raw_client = broker._remote_client_order_id(item)
        if raw_external in (None, "") and raw_client in (None, ""):
            continue
        external_id, client_id = text(raw_external), text(raw_client)
        name = text(item.get("data_name"))
        refs = [item.get("local_ref"), item.get("bt_order_ref")]
        refs = [ref for ref in refs if ref is not None]
        local = None
        if refs and all(type(ref) is int and ref > 0 and ref == refs[0] for ref in refs):
            local = local_bindings.get((refs[0], name))
        if local is not None:
            pairs = ((local[0], external_id), (local[1], client_id))
            conflict = any(
                left is not None and right is not None and left != right for left, right in pairs
            )
            matches = any(left is not None and left == right for left, right in pairs)
            if matches and not conflict:
                continue

        instrument_ref, symbol = text(item.get("instrument_ref")), text(item.get("symbol"))
        scope = (name, instrument_ref, symbol) if name and instrument_ref and symbol else None
        if scope is None or (external_id is None and client_id is None):
            candidates.append(("remote", item))
            continue
        ext_key = (scope, external_id) if external_id else None
        client_key = (scope, client_id) if client_id else None
        ext_seen = ext_key is not None and ext_key in seen_external
        client_seen = client_key is not None and client_key in seen_client
        conflict = (
            ext_seen and client_id is not None and seen_external[ext_key] not in (None, client_id)
        ) or (
            client_seen
            and external_id is not None
            and seen_client[client_key] not in (None, external_id)
        )
        if (ext_seen or client_seen) and not conflict:
            # A duplicate may supply the other half of the identity. Keep
            # the completed binding in both indexes so a later conflicting
            # row cannot be silently collapsed against the earlier partial.
            if ext_key is not None and client_id is not None:
                seen_external[ext_key] = client_id
            if client_key is not None and external_id is not None:
                seen_client[client_key] = external_id
            continue
        if ext_key is not None:
            seen_external.setdefault(ext_key, client_id)
        if client_key is not None:
            seen_client.setdefault(client_key, external_id)
        candidates.append(("remote", item))
    return candidates


def _remote_order_id(broker, item):
    if not isinstance(item, dict):
        return None
    return _remote_external_order_id(broker, item) or _remote_client_order_id(broker, item)


def _remote_external_order_id(broker, update):
    from bt_api_py.broker_event_envelope import broker_event_external_order_id

    return broker_event_external_order_id(update, extract_value=_extract_update_value)


def _remote_client_order_id(broker, update):
    from bt_api_py.broker_event_envelope import broker_event_client_order_id

    return broker_event_client_order_id(update, extract_value=_extract_update_value)


def _remote_order_data_name(item):
    if not isinstance(item, dict):
        return None
    return _extract_update_value(item, *_DATA_NAME_KEYS)


def _remote_order_details(broker, item):
    order_id = None
    client_order_id = None
    side = None
    quantity = None
    price = None
    status = None
    if isinstance(item, dict):
        order_id = item.get("order_id")
        client_order_id = broker._remote_client_order_id(item)
        side = broker._extract_update_value(item, "side")
        quantity = broker._extract_update_value(item, "quantity")
        price = broker._extract_update_value(item, "limit_price")
        status = broker._extract_update_value(item, "status")

    details = {
        "order_id": order_id,
        "client_order_id": client_order_id,
        "data_name": broker._remote_order_data_name(item),
        "side": side,
        "quantity": quantity,
        "price": price,
        "status": status,
        "source": "remote_open_orders",
    }
    return {key: value for key, value in details.items() if value not in (None, "")}


def _cancel_remote_open_order(broker, item):
    """Cancel only a neutral order observation accepted by the SDK facade."""
    if broker._is_market_data_only():
        broker._record_market_data_only_rejection("cancel")
        raise ValueError("market_data_only")
    if broker.store is None:
        raise ValueError("BtApiBroker requires a BtApiStore instance")
    if not isinstance(item, Mapping):
        raise ValueError("Remote order observation is not neutral")
    method = getattr(broker.store, "cancel_order_id", None)
    if not callable(method):
        raise NotImplementedError(
            "Remote order cancellation requires an SDK-verified neutral target"
        )
    order_id = item.get("order_id")
    client_order_id = item.get("client_order_id")
    symbol = item.get("symbol")
    if (
        type(order_id) is not str
        or not order_id
        or order_id != order_id.strip()
        or type(symbol) is not str
        or not symbol
        or symbol != symbol.strip()
    ):
        raise ValueError("Remote order observation lacks neutral cancellation identity")
    return method(
        order_id=order_id,
        symbol=str(symbol),
        client_order_id=client_order_id,
    )
