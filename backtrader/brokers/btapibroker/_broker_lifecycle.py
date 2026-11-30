"""Broker attachment and bounded-stop workflows for the existing SDK sessions.

The Store and the explicitly supplied service sessions keep ownership of their
resources. These functions preserve the Broker's stop ordering and fail-closed
outcome vocabulary; they do not open providers or introduce another lifecycle.
"""

from __future__ import annotations

import math
import time
from collections.abc import Mapping
from copy import deepcopy

from ._broker_logging import _safe_log


def attach_service_execution_session(broker, session):
    """Attach one explicit managed-execution owner before startup."""
    if broker.__dict__.get("_gateway_notification_bindings"):
        raise ValueError("GATEWAY_NOTIFICATION_MODE_CONFLICT")
    from ..btapi_sessions import ServiceExecutionSessionPort

    if not isinstance(session, ServiceExecutionSessionPort):
        raise TypeError("session must be a ServiceExecutionSession")
    if broker._managed_runtime_session is not None:
        raise RuntimeError("managed runtime session is already attached")
    if broker._service_execution_session is not None:
        raise RuntimeError("service execution session is already attached")
    if (
        broker.store is None
        or broker._live_started
        or broker._startup_ready
        or bool(getattr(broker.store, "_started", False))
        or bool(broker.store.is_connected)
        or bool(broker.store.managed_execution_active)
    ):
        raise RuntimeError("service execution session must attach before startup")
    session._bind_broker(broker)
    broker._service_execution_session = session
    return


def attach_managed_runtime_session(broker, session):
    """Attach the generic SDK host before Store/Broker startup."""
    if broker.__dict__.get("_gateway_notification_bindings"):
        raise ValueError("GATEWAY_NOTIFICATION_MODE_CONFLICT")
    from ..btapi_sessions import ManagedRuntimeSessionPort

    if not isinstance(session, ManagedRuntimeSessionPort):
        raise TypeError("session must be a ManagedRuntimeCerebroSession")
    if broker._service_execution_session is not None:
        raise RuntimeError("managed runtime and service execution sessions are exclusive")
    if broker._managed_runtime_session is not None:
        raise RuntimeError("managed runtime session is already attached")
    store = broker.store
    composition = getattr(session, "composition", None)
    composition_api = getattr(composition, "api", None)
    store_api = getattr(store, "sdk_api", None)
    if (
        store is None
        or store_api is None
        or composition_api is None
        or store_api is not composition_api
    ):
        raise RuntimeError("managed runtime API must be the exact BtApiStore sdk_api")
    if (
        broker._live_started
        or broker._startup_ready
        or bool(getattr(store, "_started", False))
        or bool(store.is_connected)
        or bool(getattr(store, "managed_execution_active", False))
    ):
        raise RuntimeError("managed runtime session must attach before startup")
    session.bind_broker(broker)
    bind_store_api = getattr(store, "_bind_managed_runtime_api", None)
    if not callable(bind_store_api):
        error = RuntimeError("managed runtime Store ownership hook unavailable")
        session.broker_binding_failed(broker, error)
        raise error
    try:
        bind_store_api(composition_api)
    except BaseException as error:
        session.broker_binding_failed(broker, error)
        raise
    broker._managed_runtime_session = session
    return


def _store_shutdown_reserve(store, shutdown_timeout):
    """Return a bounded Store shutdown reserve when its bound is verifiable."""
    configured_timeout = getattr(store, "_command_shutdown_timeout", None)
    if isinstance(configured_timeout, bool) or not isinstance(configured_timeout, (int, float)):
        return None
    try:
        configured_timeout = float(configured_timeout)
    except (OverflowError, ValueError):
        return None
    if (
        not math.isfinite(configured_timeout)
        or configured_timeout <= 0
        or not math.isfinite(shutdown_timeout)
        or shutdown_timeout <= 0
    ):
        return None
    return min(configured_timeout, shutdown_timeout / 2.0)


def stop(broker):
    """Run the existing shutdown path and report its result to an owner."""
    from ._broker_account_reads import (
        capture_direct_strategy_book_claims,
        release_direct_strategy_book_claims,
    )

    claims = capture_direct_strategy_book_claims(broker)
    try:
        result = _stop_with_account_books(broker)
    except BaseException:
        try:
            release_direct_strategy_book_claims(broker, claims)
        except BaseException:
            try:
                _safe_log("warning", "strategy account-book cleanup failed during Broker stop")
            except BaseException:
                pass
        raise
    else:
        release_direct_strategy_book_claims(broker, claims)
        return result


def _stop_with_account_books(broker):
    if broker._is_market_data_only():
        return broker._stop_registered_session()
    if broker._direct_owns_stop():
        return broker._direct_stop()
    if getattr(broker.store, "_gateway_mode", False):
        # Only a Gateway Store can own this strategy's Gateway working orders.
        working_orders = broker._gateway_stop_working_orders()
        if working_orders is not None:
            try:
                return broker._stop_registered_session()
            finally:
                broker._shutdown_summary = dict(
                    broker._shutdown_summary, gateway_working_orders=working_orders
                )
    return broker._stop_registered_session()


def _stop_registered_session(broker):
    session = broker._managed_runtime_session
    if session is None:
        session = broker._service_execution_session
    if session is None:
        return broker._stop_live_resources()

    try:
        session.broker_stopping(broker)
        result = broker._stop_live_resources()
    except BaseException as error:
        session.broker_stop_failed(broker, error)
        raise
    session.broker_stopped(broker, result)
    return result


def _stop_live_resources(broker):
    """Freeze exposure, reduce known risk, reconcile, and stop as before."""
    broker._startup_ready = False
    if broker.store is None:
        broker._live_started = False
        return None
    if broker._is_market_data_only():
        if (
            not broker._live_started
            and not broker._market_gateway_cleanup_pending
            and not broker.store.is_connected
        ):
            return dict(broker._shutdown_summary)
        return broker._stop_market_data_only()
    if broker._uses_service_execution_recovery():
        return broker._stop_service_execution_recovery()
    is_sdk = broker._uses_async_commands()
    if not is_sdk or not broker._live_started:
        broker._live_started = False
        if (
            broker.store.is_connected
            and getattr(broker.store, "_cerebro_managed_lifecycle", True) is not False
        ):
            try:
                store_result = broker.store.stop()
            except Exception:
                broker._shutdown_summary = {
                    "status": "FAIL",
                    "store_shutdown_state": "UNPROVEN",
                    "flat_proven": False,
                    "live_winddown_started": False,
                    "reason": "store_shutdown_failed",
                }
                raise
            store_state = (
                store_result.get("shutdown_state") if isinstance(store_result, Mapping) else None
            )
            if store_state == "PASS":
                status = "PASS"
                reason = "store_shutdown_complete"
            elif store_state == "FAIL":
                status = "FAIL"
                reason = "store_shutdown_failed"
            else:
                status = "INCOMPLETE"
                reason = "store_shutdown_incomplete"
            broker._shutdown_summary = {
                "status": status,
                "store_shutdown_state": store_state or "UNPROVEN",
                "flat_proven": False,
                "live_winddown_started": False,
                "reason": reason,
            }
            # Preserve the historical stop() return value; the Broker's
            # public summary separately records what the Store proved.
            return store_result
        return None

    timeout = max(float(broker.p.shutdown_timeout or 0.0), 0.0)
    if not math.isfinite(timeout):
        timeout = 0.0
    shutdown_deadline = time.monotonic() + timeout
    store_reserve = broker._store_shutdown_reserve(broker.store, timeout)
    # The Broker and Store share one total deadline. Reserve at most half
    # of it (and never more than the Store's configured shutdown bound) so
    # both shutdown phases retain time without extending the caller budget.
    deadline = shutdown_deadline - store_reserve if store_reserve is not None else shutdown_deadline
    broker._trading_enabled = False
    freeze = getattr(broker.store, "freeze_openings", None)
    if callable(freeze):
        freeze("broker_stop")
    summary = {
        "status": "INCOMPLETE",
        "cancel_requested": 0,
        "close_requested": 0,
        "unknown_orders": 0,
        "reason": "shutdown_not_converged",
    }
    broker._emit_runtime_event("broker_winddown_started", status="running")

    recovery_session = broker._execution_recovery is not None
    with broker._execution_recovery_completion_lock:
        recovery_completion_proven = bool(
            isinstance(broker._last_execution_recovery_completion, dict)
            and broker._last_execution_recovery_completion.get("completed") is True
        )
    if recovery_session:
        summary["recovery_completion_proven"] = recovery_completion_proven
    if recovery_session and not recovery_completion_proven:
        try:
            broker.abort_execution_recovery("execution_recovery_broker_stop")
        except Exception:
            _safe_log("warning", "btapibroker:1105 fallback on Exception")
            summary.update(status="FAIL", reason="execution_recovery_abort_failed")
    active = list(broker.get_orders_open())
    if not recovery_session:
        for order in active:
            try:
                broker.cancel(order)
                summary["cancel_requested"] += 1
            except Exception:
                _safe_log("warning", "btapibroker:1113 fallback on Exception")
                summary["reason"] = "cancel_request_failed"

    if broker._wait_and_drain(deadline):
        # Cancel completions queue identity-preserving order queries. Drain
        # those before deciding whether a locally known leg is safe to close.
        broker._wait_and_drain(deadline)

    uncertain = [
        order
        for order in broker.get_orders_open()
        if bool(broker._order_info_get(order, "execution_unknown", False))
        or bool(broker._order_info_get(order, "cancel_execution_unknown", False))
    ]
    summary["unknown_orders"] = len(uncertain)
    if (
        not recovery_session
        and bool(broker.p.flatten_on_stop)
        and not uncertain
        and not broker.get_orders_open()
        and not broker._position_audit_blocked
    ):
        close_orders, missing_data = broker._submit_known_position_closes()
        summary["close_requested"] = len(close_orders)
        if missing_data:
            summary["reason"] = "known_position_has_no_feed_binding"
        broker._wait_and_drain(deadline)

    reconcile = getattr(broker.store, "enqueue_reconcile", None)
    broker._last_reconcile_result = None
    result = None
    if callable(reconcile):
        attempts = 3
        while attempts and time.monotonic() < deadline:
            attempts -= 1
            receipt = reconcile()
            if isinstance(receipt, dict) and receipt.get("queued") is True:
                broker._wait_and_drain(deadline)
            candidate = broker._last_reconcile_result
            if candidate is not None:
                result = candidate
                if broker._reconcile_proves_flat(result):
                    break
            if not uncertain and time.monotonic() < deadline:
                # A final snapshot can race the terminal confirmation of
                # an order that closed during this shutdown (its next
                # reconciliation poll has not ticked yet).  Re-enqueue a
                # bounded retry within the remaining budget instead of
                # failing the flat proof on the first snapshot.
                time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))

    flat_proven = result is not None and broker._reconcile_proves_flat(result)
    remote_open_orders = result.get("open_orders") if isinstance(result, dict) else None
    remote_positions = result.get("positions") if isinstance(result, dict) else None
    execution_summary = result.get("execution_summary") if isinstance(result, dict) else None
    local_active_order_count = sum(1 for order in broker.orders.values() if order.alive())
    local_position_count = sum(
        1
        for position_store in (
            (broker.long_positions, broker.short_positions)
            if broker._is_dual_side_mode()
            else (broker.positions,)
        )
        for position in position_store.values()
        if abs(float(position.size or 0.0)) > 1e-12
    )
    summary.update(
        remote_flat_proven=bool(flat_proven),
        active_order_count=(
            max(local_active_order_count, len(remote_open_orders))
            if isinstance(remote_open_orders, list)
            else None
        ),
        local_position_count=local_position_count,
        remote_position_count=(
            len(remote_positions) if isinstance(remote_positions, list) else None
        ),
        unknown_intent_count=(
            len(execution_summary.get("unknown_ids"))
            if isinstance(execution_summary, dict)
            and type(execution_summary.get("unknown_ids")) is list
            else None
        ),
        unmatched_trade_count=(
            execution_summary.get("unmatched_trade_count")
            if isinstance(execution_summary, dict)
            and type(execution_summary.get("unmatched_trade_count")) is int
            else None
        ),
    )
    if isinstance(result, dict) and result.get("error_code"):
        summary.update(status="BLOCKED", reason="final_reconcile_unavailable")
    elif time.monotonic() >= deadline:
        summary.update(status="INCOMPLETE", reason="shutdown_timeout")
    elif uncertain:
        summary.update(status="INCOMPLETE", reason="unknown_execution_exposure")

    broker._live_started = False
    store_health = None
    if (
        broker.store.is_connected
        and getattr(broker.store, "_cerebro_managed_lifecycle", True) is not False
    ):
        try:
            store_health = broker.store.stop(timeout=max(shutdown_deadline - time.monotonic(), 0.0))
        except Exception as exc:
            _safe_log("warning", "btapibroker:1203 fallback on Exception")
            broker._sanitize_exception(exc)
            summary.update(status="FAIL", reason="store_shutdown_failed")
    store_state = store_health.get("shutdown_state") if isinstance(store_health, dict) else None
    summary["store_shutdown_state"] = store_state or "UNPROVEN"
    if summary["status"] != "FAIL":
        strict_shutdown_evidence = True
        shutdown_counts_clear = True
        if strict_shutdown_evidence:
            exact_zero_fields = (
                "active_order_count",
                "local_position_count",
                "remote_position_count",
                "unknown_intent_count",
                "unmatched_trade_count",
            )
            shutdown_counts_clear = all(
                type(summary.get(field)) is int and summary[field] == 0
                for field in exact_zero_fields
            )
        if store_state == "FAIL":
            summary.update(status="FAIL", reason="store_shutdown_failed")
        elif recovery_session and not recovery_completion_proven:
            summary.update(status="INCOMPLETE", reason="execution_recovery_completion_unproven")
        elif flat_proven and shutdown_counts_clear and store_state == "PASS":
            summary.update(status="PASS", reason="remote_flat_proven")
        elif not shutdown_counts_clear:
            summary.update(status="INCOMPLETE", reason="shutdown_state_not_flat")
        elif store_state != "PASS":
            summary.update(status="INCOMPLETE", reason="store_shutdown_incomplete")

    broker._shutdown_summary = summary
    broker._emit_runtime_event(
        "broker_winddown_finished",
        level="INFO" if summary["status"] == "PASS" else "ERROR",
        status=summary["status"],
        details=dict(summary),
    )
    return dict(summary)


def _stop_service_execution_recovery(broker):
    """Close the Store without canceling or flattening recovered orders."""

    broker._startup_ready = False
    broker._trading_enabled = False
    broker._live_started = False
    freeze = getattr(broker.store, "freeze_openings", None)
    if callable(freeze):
        freeze("service_execution_recovery_broker_stop")
    store_result = None
    if (
        broker.store.is_connected
        and getattr(broker.store, "_cerebro_managed_lifecycle", True) is not False
    ):
        store_result = broker.store.stop(timeout=max(float(broker.p.shutdown_timeout or 0.0), 0.0))
    shutdown_state = (
        store_result.get("shutdown_state")
        if isinstance(store_result, dict)
        else ("PASS" if not broker.store.is_connected else "UNPROVEN")
    )
    summary = {
        "status": "PASS" if shutdown_state == "PASS" else "FAIL",
        "shutdown_state": shutdown_state,
        "recovery_orders_retained": True,
        "flat_proven": False,
        "reason": "service_execution_recovery_orders_are_not_cancelled_on_shutdown",
    }
    broker._shutdown_summary = dict(summary)
    return summary


def _stop_market_data_only(broker):
    """Disconnect an observation-only broker without mutating account state.

    The cached account, order and position snapshots are deliberately kept
    for callers such as status observers.  They cannot prove a final flat
    account because this path neither cancels nor closes external state.
    """
    timeout = max(float(broker.p.shutdown_timeout or 0.0), 0.0)
    broker._trading_enabled = False
    freeze = getattr(broker.store, "freeze_openings", None)
    if callable(freeze):
        freeze("market_data_only_stop")

    local_active_order_count = sum(1 for order in broker.orders.values() if order.alive())
    local_position_count = sum(
        1
        for position_store in (
            (broker.long_positions, broker.short_positions)
            if broker._is_dual_side_mode()
            else (broker.positions,)
        )
        for position in position_store.values()
        if abs(float(position.size or 0.0)) > 1e-12
    )
    observed_remote_open_order_count = len(broker._remote_open_orders_snapshot)
    startup_account_state = deepcopy(broker._startup_account_state_evidence)
    startup_state_requires_nonflat = bool(startup_account_state.get("requires_nonflat"))
    external_state_observed = bool(
        local_active_order_count
        or local_position_count
        or observed_remote_open_order_count
        or startup_state_requires_nonflat
    )
    startup_validation_status = startup_account_state["validation_status"]
    if startup_validation_status in {"unknown", "malformed"}:
        observation_reason = "market_data_only_startup_account_state_unproven"
    elif startup_account_state["proves_nonflat"]:
        observation_reason = "market_data_only_startup_account_state_nonflat"
    elif external_state_observed:
        observation_reason = "market_data_only_external_state_observed"
    else:
        observation_reason = "market_data_only_no_order_mutation"
    summary = {
        "status": "OBSERVATION_ONLY_NONFLAT" if external_state_observed else "OBSERVATION_ONLY",
        "market_data_only": True,
        "cancel_requested": 0,
        "close_requested": 0,
        "unknown_orders": (
            None
            if local_active_order_count and getattr(broker.store, "_gateway_mode", False)
            else 0
        ),
        # Do not turn a startup/periodic cache into a claim that the
        # account was flat at shutdown.  A regular execution session owns
        # the stricter reconciliation proof.
        "remote_flat_proven": False,
        "active_order_count": local_active_order_count,
        "local_position_count": local_position_count,
        "remote_position_count": None,
        "unknown_intent_count": None,
        "unmatched_trade_count": None,
        "observed_remote_open_order_count": observed_remote_open_order_count,
        # This is the normalized, startup-only caller evidence.  It must
        # never be interpreted as a final remote reconciliation result.
        "startup_account_state": startup_account_state,
        "startup_account_state_requires_nonflat": startup_state_requires_nonflat,
        "reason": observation_reason,
    }
    broker._emit_runtime_event("broker_observation_shutdown_started", status="running")

    broker._live_started = False
    store_health = None
    if (broker._market_gateway_cleanup_pending or broker.store.is_connected) and getattr(
        broker.store, "_cerebro_managed_lifecycle", True
    ) is not False:
        try:
            store_health = broker.store.stop(timeout=timeout)
        except Exception as exc:
            _safe_log("warning", "btapibroker:1342 fallback on Exception")
            broker._sanitize_exception(exc)
            summary.update(status="FAIL", reason="store_shutdown_failed")

    store_state = store_health.get("shutdown_state") if isinstance(store_health, dict) else None
    summary["store_shutdown_state"] = store_state or "UNPROVEN"
    if store_state == "PASS":
        broker._market_gateway_cleanup_pending = False
    if summary["status"] != "FAIL" and store_state == "FAIL":
        summary.update(status="FAIL", reason="store_shutdown_failed")
    elif summary["status"] != "FAIL" and store_state != "PASS":
        summary.update(status="INCOMPLETE", reason="store_shutdown_incomplete")

    broker._shutdown_summary = summary
    broker._emit_runtime_event(
        "broker_observation_shutdown_finished",
        level="INFO" if summary["status"].startswith("OBSERVATION_ONLY") else "ERROR",
        status=summary["status"],
        details=dict(summary),
    )
    return dict(summary)
