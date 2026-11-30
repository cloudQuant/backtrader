"""Store workflow functions extracted from the retired monolith."""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Mapping
from typing import Any, Dict, Optional, Tuple

from ._store_helpers import (
    BtApiMissingDependencyError,
    BtApiStoreError,
    LegacyGatewayMigrationRequiredError,
    LiveCompositionError,
    LiveRunBinding,

    _legacy_gateway_entrypoint,
    _prepare_store_sdk_start,
    _project_unsent_completion,
    _safe_log,
    _start_store,
    _stop_store,
    _stop_synchronous_store_sdk,



    verify_run_binding,
)

def _live_bar_event_snapshot(store):
    """Return the current generation for the opt-in live-cohort waiter."""
    return store._event_notifier.snapshot()

def _wait_live_bar_event(store, generation, timeout):
    """Wait only when no real Store event has arrived since the snapshot."""
    return store._event_notifier.wait(generation, timeout)

def _register_live_bar_event_waker(store, callback):
    """Register an engine-owned shared condition notifier for one run."""
    return store._event_notifier.register(
        callback,
        api=store._api,
        signal_callback=store._signal_live_bar_event,
    )

def _unregister_live_bar_event_waker(store, token):
    """Remove one engine notifier without changing queued Store events."""
    store._event_notifier.unregister(token)

def _signal_live_bar_event(store):
    """Publish a market, broker-update, or Store-stop transition."""
    store._event_notifier.signal()

def _bind_live_bar_event_notifier(store, api, callback):
    """Bind the engine wake callback to the active public SDK event source."""
    store._event_notifier.bind_api_notifier(api, callback)

def _unbind_live_bar_event_notifier(store):
    """Unbind SDK callbacks after the final engine waiter leaves."""
    store._event_notifier.unbind_api_notifier()

def start(store, data=None, broker=None):
    """Start the Store and attach framework objects through its lifecycle bridge."""
    if getattr(store, "direct_write_mode", False):
        from backtrader.brokers.btapi_state import _require_runtime_state

        _require_runtime_state()
    owns_start_slot = False
    if store._sdk_mode or store._service_read_only:
        with store._sdk_start_state_lock:
            if store._service_read_only_stopped:
                raise BtApiStoreError(
                    "a stopped read-only service Store requires fresh client facades"
                )
            if store._sdk_mode and store._sdk_partial_start_failed_generation is not None:
                raise BtApiStoreError(
                    "store_partial_sdk_start_requires_verified_stop"
                )
            if store._sdk_stop_in_progress:
                raise BtApiStoreError(
                    "store_sdk_stop_already_in_progress"
                    if store._sdk_mode
                    else "store_service_stop_already_in_progress"
                )
            if store._sdk_mode and store._sdk_stop_command_worker_unproven:
                raise BtApiStoreError(
                    "store_sdk_command_worker_shutdown_unproven"
                )
            if store._sdk_mode and store._sdk_event_batch_stop_requested:
                raise BtApiStoreError(
                    "store_sdk_event_batch_producer_quiescence_unproven"
                )
            if store._sdk_mode:
                coordinator = store._sdk_event_batch_coordinator
                if coordinator is not None and coordinator.state not in {
                    "new",
                    "claimed",
                    "claim_blocked",
                }:
                    raise BtApiStoreError(
                        "store_sdk_event_batch_consumer_unavailable"
                    )
            if store._sdk_mode and store._sdk_stop_pending_broker_updates:
                raise BtApiStoreError(
                    "store_sdk_broker_update_handoff_blocked"
                )
            if store._sdk_start_in_progress:
                raise BtApiStoreError(
                    "store_sdk_start_already_in_progress"
                    if store._sdk_mode
                    else "store_service_start_already_in_progress"
                )
            if store._sdk_mode and store._sdk_event_drain_in_progress:
                raise BtApiStoreError("store_sdk_event_drain_in_progress")
            if store._sdk_api_activity_count:
                raise BtApiStoreError(
                    "store_sdk_api_activity_in_progress"
                    if store._sdk_mode
                    else "store_service_api_activity_in_progress"
                )
            if store._sdk_mode:
                borrowed_event_error = store._sdk_borrowed_event_lifecycle_error()
                if borrowed_event_error is not None:
                    raise BtApiStoreError(borrowed_event_error)
            store._sdk_start_in_progress = True
            store._sdk_start_owner_thread_id = threading.get_ident()
            store._sdk_start_state_lock.notify_all()
            owns_start_slot = True
    previous_stream_generation = store._stream_generation
    started = False
    transition_generation = None
    try:
        with store._calendar_status_lock:
            store._calendar_status_generation += 1
            transition_generation = store._calendar_status_generation
            store._calendar_status_transitions += 1
            store._calendar_status_stopping = True
        result = _start_store(
            store, data, broker, error_type=BtApiStoreError,
            gateway_entrypoint=_legacy_gateway_entrypoint,
            gateway_error_type=LegacyGatewayMigrationRequiredError,
        )
        if store._sdk_mode:
            # Commit the successful-start boundary only after API setup,
            # worker setup, and the Store lifecycle bridge all return.
            with store._sdk_event_drain_lock:
                store._live_bar_queue.commit_generation(store._stream_generation)
                store._has_successful_sdk_stream_generation = True
        started = True
        return result
    except BaseException:
        if (
            store._sdk_mode
            and store._stream_generation != previous_stream_generation
        ):
            failed_generation = store._stream_generation
            with store._sdk_event_drain_lock:
                symbols, removed = store._live_bar_queue.discard_generation(
                    failed_generation
                )
            if store._sdk_partial_start_requires_verified_stop():
                with store._sdk_start_state_lock:
                    store._sdk_partial_start_failed_generation = failed_generation
                    if (
                        not store._sdk_owned_api
                        and store._managed_runtime_borrowed_api is None
                        and not store._service_read_only
                    ):
                        # A partial attempt that reached Store-owned
                        # resources may have crossed an SDK source boundary.
                        # A verified Store stop cannot prove or clear the
                        # caller-owned facade's queued event generation.
                        store._sdk_borrowed_event_source_retired = True
            for symbol, bar in removed:
                store._record_market_drop(
                    bar,
                    "store_live_bar_start_aborted",
                    safety_impact="bar_discarded_after_partial_store_start",
                    symbol=symbol,
                    kind="bar",
                )
            for symbol in symbols:
                store._mark_live_bar_queue_stale(
                    symbol, "store_live_bar_start_aborted"
                )
        raise
    finally:
        if owns_start_slot:
            with store._sdk_start_state_lock:
                store._sdk_start_in_progress = False
                store._sdk_start_owner_thread_id = None
        if transition_generation is not None:
            with store._calendar_status_lock:
                store._calendar_status_transitions -= 1
                if (
                    started
                    and store._calendar_status_generation == transition_generation
                ):
                    store._calendar_status_stopping = False

def _sdk_partial_start_requires_verified_stop(store) -> bool:
    """Return whether an aborted SDK start still owns running resources."""
    if (
        store._started
        or store._connected
        or store._market_stream_adapter.has_subscriptions
        or store._restart_blocked_by_close
        or store._sdk_close_thread is not None
        or store._sdk_api_close_state is not None
        or (store._sdk_owned_api and store._api is not None)
        or store._managed_runtime_borrowed_api is not None
    ):
        return True
    try:
        command_state = store._command_runtime.snapshot()
        if command_state.worker_alive or command_state.has_active_work:
            return True
        funding_health = store.get_funding_refresh_health()
    except Exception:
        # A failed health read cannot prove that a partially initialized
        # Store is safe to start again.
        return True
    return bool(funding_health.get("worker_alive") or funding_health.get("inflight"))

def _reset_sdk_stream_generation(store) -> None:
    """Reset Store-owned event projections before starting an SDK generation."""
    reset_thread_id = threading.get_ident()
    owns_start_slot = False
    with store._sdk_start_state_lock:
        if store._sdk_event_drain_in_progress:
            raise BtApiStoreError("store_sdk_event_drain_in_progress")
        if store._sdk_api_activity_count:
            raise BtApiStoreError("store_sdk_api_activity_in_progress")
        if store._sdk_stop_in_progress:
            raise BtApiStoreError("store_sdk_stop_already_in_progress")
        if store._sdk_start_in_progress:
            if store._sdk_start_owner_thread_id != reset_thread_id:
                raise BtApiStoreError("store_sdk_start_already_in_progress")
        else:
            # Private callers still use the same short transition slot so
            # a new Store poll cannot begin between the check and reset.
            store._sdk_start_in_progress = True
            store._sdk_start_owner_thread_id = reset_thread_id
            owns_start_slot = True
    try:
        with store._sdk_event_drain_lock:
            has_prior_generation = store._has_successful_sdk_stream_generation
            store._stream_generation += 1
            store._account_risk_state.reset_generation()
            store._sdk_execution_identity_fence.clear_session()
            store._market_delivery_state.reset_generation()
            # Constructor-supplied live_bars belong to the first generation.
            # Only a restart has a prior Store generation whose queued bars
            # and sticky loss state must be discarded.
            if has_prior_generation:
                store._live_bar_queue.reset()
            store._tick_stream_resync.reset()
            store._tick_stream_recovery.clear()
    finally:
        if owns_start_slot:
            with store._sdk_start_state_lock:
                store._sdk_start_in_progress = False
                store._sdk_start_owner_thread_id = None

def _prepare_sdk_start(store) -> None:
    """Check Store-local restart fences through its lifecycle bridge."""
    return _prepare_store_sdk_start(store, error_type=BtApiStoreError)

def _prepare_funding_refresh_start(store) -> None:
    """Delegate stale-reader restart fencing to the funding controller."""
    store._funding_refresh.prepare_start()

def _begin_funding_refresh_generation(store) -> None:
    """Start a cache generation owned by the funding controller."""
    store._funding_refresh.begin_generation()

def freeze_openings(store, reason: str = "shutdown") -> None:
    """Reject future opening placements while preserving risk-reducing capacity."""
    store._command_runtime.set_accept_openings(False)
    store.emit_runtime_event(
        "order_openings_frozen",
        status="frozen",
        details={"reason": str(reason)},
    )

def latch_execution_evidence_loss(store, reason: str) -> Dict[str, Any]:
    """Freeze exposure after Broker detects a ledger-identity contradiction."""
    epoch = store._latch_risk_state_unknown(reason)
    rejected = store._reject_pending_openings_after_unknown(reason, reserve_publications=True)
    try:
        for completion in rejected:
            store._append_sdk_update(completion)
    finally:
        if rejected:
            store._command_runtime.release_publications(len(rejected))
    store.emit_runtime_event(
        "execution_evidence_lost",
        level="ERROR",
        status="frozen",
        error_code=str(reason),
        details={
            "risk_incident_epoch": epoch,
            "rejected_pending_openings": len(rejected),
        },
    )
    return {
        "risk_incident_epoch": epoch,
        "rejected_pending_openings": len(rejected),
        "accepting_openings": False,
    }

def enable_openings_after_account_risk(store) -> Dict[str, Any]:
    """Unlock SDK openings only after a fresh identity-bound durable baseline."""
    if not store.requires_account_risk:
        store._enable_openings_after_safety_gate()
        return {"enabled": True, "account_risk_required": False}
    snapshot = store._read_account_risk_snapshot(store._ensure_api_ready())
    if (
        snapshot.get("evidence_complete") is not True
        or snapshot.get("durable") is not True
        or snapshot.get("trading_blocked") is not False
        or not snapshot.get("identity_binding_sha256")
    ):
        store._command_runtime.set_accept_openings(False)
        raise BtApiStoreError("account_risk_baseline_not_proven")
    store._enable_openings_after_safety_gate()
    store.emit_runtime_event(
        "order_openings_enabled",
        status="enabled",
        details={"reason": "account_risk_baseline_proven"},
    )
    return {"enabled": True, "account_risk_required": True}

def _enable_openings_after_safety_gate(store) -> None:
    """Enable openings only from one idle, conserved and reconciled state."""
    def safety_check() -> bool:
        return bool(
            not store._execution_coordinator.risk_state_unknown
            and not store._sdk_execution_arming
        )

    if not store._command_runtime.enable_openings_if(safety_check):
        raise BtApiStoreError("risk_state_reconcile_required")

def _signal_funding_refresh_stop(store) -> None:
    """Fence funding publications and discard queued reads."""
    store._funding_refresh.signal_stop()

def _stop_funding_refresh_worker(store, timeout: float) -> bool:
    """Wait boundedly for the controller's direct and queued reads."""
    return store._funding_refresh.stop_worker(timeout)

def _start_command_worker(store) -> None:
    """Start the one SDK command runtime worker generation."""
    try:
        store._command_runtime.start(store._execute_sdk_command)
    except Exception as exc:
        store.sanitize_exception(exc)
        raise BtApiStoreError("SDK command runtime could not start") from None

def _update_sdk_correlation_state(
    store, command: Mapping[str, Any], state: str
) -> None:
    """Update only the exact Store binding for a command correlation."""
    correlation = command.get("correlation")
    if correlation is None:
        return
    store._sdk_execution_bindings.set_state_by_correlation(correlation, state)

def _observe_sdk_execution_error(store, exc: BaseException) -> None:
    _safe_log("warning", "btapistore:6063 fallback on Exception")
    store.sanitize_exception(exc)

def _on_sdk_command_worker_failure(store, exc: BaseException, code: str) -> None:
    _safe_log("warning", "btapistore:sdk_command_worker_failed")
    store.sanitize_exception(exc)

def _unsent_command_completion(command: Mapping[str, Any], reason: str) -> Dict[str, Any]:
    """Project a local no-send completion using the Store-owned clock."""
    return _project_unsent_completion(
        command,
        reason,
        completed_monotonic_ns=time.monotonic_ns(),
    )

def wait_for_commands(
    store, timeout: Optional[float] = None, *, stop_on_timeout: bool = False
) -> bool:
    """Wait for the single-owner runtime's queue and publication drain."""
    return store._command_runtime.wait_for_commands(
        timeout, stop_on_timeout=stop_on_timeout
    )

def _stop_command_worker(store, timeout: float, *, discard_pending: bool = False) -> bool:
    return store._command_runtime.stop(timeout, discard_pending=discard_pending)

@property
def _sdk_close_thread(store):
    closer = store._sdk_close_controller
    return None if closer is None else closer.thread

@property
def _sdk_close_generation(store):
    closer = store._sdk_close_controller
    return 0 if closer is None else closer.generation

@property
def _sdk_api_close_state(store):
    closer = store._sdk_close_controller
    return None if closer is None else closer.state

@property
def _last_successfully_closed_api(store):
    closer = store._sdk_close_controller
    return None if closer is None else closer.last_successful_api

def _get_sdk_close_controller(store):
    """Construct the SDK-owned closer once without importing it for other Store paths."""
    with store._sdk_close_lock:
        closer = store._sdk_close_controller
        if closer is not None:
            return closer
        try:
            from bt_api_py.bounded_api_close import BoundedApiCloser
        except ImportError as exc:
            raise BtApiMissingDependencyError(
                "bt_api_py bounded API close lifecycle is required"
            ) from exc
        closer = BoundedApiCloser(
            error_type=BtApiStoreError,
            on_pending=store._mark_sdk_close_pending,
            on_failure=store._record_sdk_close_failure,
            on_timeout=store._record_sdk_close_timeout,
            on_success=store._record_sdk_close_success,
            on_worker_error=store._log_sdk_close_worker_error,
            thread_name="BtApiStoreClose",
        )
        store._sdk_close_controller = closer
        return closer

def _mark_sdk_close_pending(store):
    store._restart_blocked_by_close = True

def _record_sdk_close_failure(store, error, sanitize, type_only):
    if sanitize:
        store.sanitize_exception(error)
    store._command_health["close_failures"] += 1
    code = type(error).__name__ if type_only else store._safe_exception_code(
        error, type(error).__name__
    )
    store._command_runtime.set_last_error(code)
    store._shutdown_state = "FAIL"
    store._restart_blocked_by_close = True

def _record_sdk_close_timeout(store):
    store._command_health["close_timeouts"] += 1
    store._shutdown_state = "INCOMPLETE"
    store._restart_blocked_by_close = True

def _record_sdk_close_success(store):
    store._restart_blocked_by_close = False

def _log_sdk_close_worker_error():
    _safe_log("warning", "btapistore:bounded_sdk_close_failed")

def _bounded_sdk_close(store, api: Any, timeout: float) -> Tuple[bool, Optional[BaseException]]:
    """Finish only a Store-owned API close; a borrowed facade stays caller-owned."""
    if store._managed_runtime_borrowed_api is not None:
        store._shutdown_state = "INCOMPLETE"
        return False, BtApiStoreError("managed runtime owns SDK API close")

    assembly = store._sdk_direct_api_assembly
    if assembly is None:
        if not store._sdk_owned_api:
            # No assembly is needed to prove that an API passed through
            # ``api=`` is borrowed.  The local Store shutdown is complete;
            # the caller remains responsible for this facade's lifetime.
            return True, None
        store._shutdown_state = "INCOMPLETE"
        return False, BtApiStoreError("store_sdk_api_ownership_unproven")
    try:
        assembly_api = assembly.api
        assembly_owns_api = assembly.owns_api
        assembly_close_api = assembly.close_api
    except Exception:
        store._shutdown_state = "INCOMPLETE"
        return False, BtApiStoreError("store_sdk_api_ownership_unproven")
    if (
        assembly_api is not api
        or type(assembly_owns_api) is not bool
        or assembly_owns_api is not store._sdk_owned_api
        or not callable(assembly_close_api)
    ):
        store._shutdown_state = "INCOMPLETE"
        return False, BtApiStoreError("store_sdk_api_ownership_mismatch")
    if not assembly_owns_api:
        # DirectApiAssembly.close_api() explicitly no-ops for borrowed
        # facades.  Keep the public Store health projection explicit that
        # PASS covers this Store's resources, not the caller's API close.
        return True, None

    def select_close():
        return assembly_close_api

    return store._get_sdk_close_controller().close(
        api,
        timeout,
        select_close=select_close,
        generation=lambda: store._command_runtime.generation,
    )

def stop(store, timeout: Optional[float] = None):
    """Coordinate shutdown through the Backtrader lifecycle bridge."""
    owns_stop_slot = False
    transition_generation = None
    stop_deadline = None
    try:
        if store._sdk_mode or store._service_read_only:
            try:
                stop_timeout = (
                    store._command_shutdown_timeout
                    if timeout is None
                    else max(float(timeout), 0.0)
                )
            except (TypeError, ValueError, OverflowError):
                raise BtApiStoreError("store_shutdown_timeout_invalid") from None
            if not math.isfinite(stop_timeout):
                raise BtApiStoreError("store_shutdown_timeout_must_be_finite")
            stop_deadline = time.monotonic() + stop_timeout
            with store._sdk_start_state_lock:
                if store._sdk_start_in_progress:
                    raise BtApiStoreError(
                        "store_sdk_start_already_in_progress"
                        if store._sdk_mode
                        else "store_service_start_already_in_progress"
                    )
                if store._sdk_stop_in_progress:
                    raise BtApiStoreError(
                        "store_sdk_stop_already_in_progress"
                        if store._sdk_mode
                        else "store_service_stop_already_in_progress"
                    )
                current_thread_id = threading.get_ident()
                if store._sdk_api_activity_threads.get(current_thread_id, 0):
                    raise BtApiStoreError(
                        "store_sdk_stop_from_active_api_activity"
                        if store._sdk_mode
                        else "store_service_stop_from_active_api_activity"
                    )
                if (
                    store._sdk_mode
                    and store._sdk_event_drain_owner_thread_id == current_thread_id
                ):
                    raise BtApiStoreError("store_sdk_stop_from_event_drain")
                # Take the stop slot before waiting so no new API activity
                # or start can enter while the in-flight operation finishes.
                if store._sdk_mode and store._sdk_event_batch_handoff and (
                    store._sdk_event_batch_stop_unproven()
                    or store._sdk_api_activity_count
                ):
                    # Once stop races a claimed or in-flight claim, a later
                    # start cannot prove that the old producer is quiescent.
                    # Keep this fence sticky even if the bounded wait below
                    # times out or the claim completes while it is waiting.
                    store._sdk_event_batch_stop_requested = True
                store._sdk_stop_in_progress = True
                store._sdk_start_state_lock.notify_all()
                owns_stop_slot = True
                while (
                    (store._sdk_mode and store._sdk_event_drain_in_progress)
                    or store._sdk_api_activity_count
                ):
                    remaining = stop_deadline - time.monotonic()
                    if remaining <= 0:
                        raise BtApiStoreError(
                            "store_sdk_event_drain_wait_timeout"
                            if store._sdk_mode
                            else "store_service_api_activity_wait_timeout"
                        )
                    # Condition.wait releases the shared state lock. API
                    # calls and provider I/O never run under this lock.
                    store._sdk_start_state_lock.wait(remaining)
                if store._sdk_mode and store._sdk_event_batch_stop_unproven():
                    store._sdk_event_batch_stop_requested = True
            if store._sdk_mode:
                # Refuse before lifecycle teardown if updates already
                # handed to the Store have not reached the Broker.  The
                # worker-stop barrier below repeats this check to cover
                # completions published while the command worker drains.
                try:
                    pending_updates = store._sdk_pending_broker_update_count()
                except Exception:
                    store._sdk_stop_pending_broker_updates = True
                    store._shutdown_state = "INCOMPLETE"
                    store._command_health["stop_update_queue_unavailable"] += 1
                    raise BtApiStoreError(
                        "store_sdk_broker_update_queue_unavailable"
                    ) from None
                if pending_updates:
                    store._sdk_stop_pending_broker_updates = True
                    store._shutdown_state = "INCOMPLETE"
                    store._command_health[
                        "stop_blocked_by_pending_broker_updates"
                    ] += 1
                    return store.get_command_health()
                if store._sdk_event_batch_stop_unproven():
                    # A successful SDK close or an empty queue snapshot is
                    # not proof that deferred provider callbacks have
                    # stopped. Keep the route lease, API and notifier intact.
                    store._retain_unproven_sdk_event_batch()
                    return store.get_command_health()
        lifecycle_timeout = timeout
        if stop_deadline is not None:
            lifecycle_timeout = max(stop_deadline - time.monotonic(), 0.0)
        with store._calendar_status_lock:
            store._calendar_status_generation += 1
            transition_generation = store._calendar_status_generation
            store._calendar_status_transitions += 1
            store._calendar_status_stopping = True
        resync = getattr(store, "_tick_stream_resync", None)
        if resync is not None:
            resync.fence()  # no automatic tick-stream resync once stop began
        result = _stop_store(store, lifecycle_timeout, safe_log=_safe_log)
        shutdown_state = (
            result.get("shutdown_state")
            if isinstance(result, Mapping)
            else getattr(store, "_shutdown_state", None)
        )
        if shutdown_state == "PASS":
            store._sdk_stop_pending_broker_updates = False
            store._sdk_stop_command_worker_unproven = False
        with store._sdk_start_state_lock:
            failed_generation = store._sdk_partial_start_failed_generation
        if (
            failed_generation is not None
            and store._sdk_partial_start_stop_proven(result)
        ):
            with store._sdk_start_state_lock:
                if store._sdk_partial_start_failed_generation == failed_generation:
                    store._sdk_partial_start_failed_generation = None
        return result
    finally:
        if owns_stop_slot:
            with store._sdk_start_state_lock:
                store._sdk_stop_in_progress = False
                store._sdk_start_state_lock.notify_all()
        if transition_generation is not None:
            with store._calendar_status_lock:
                store._calendar_status_transitions -= 1

def _sdk_partial_start_stop_proven(store, result: Any) -> bool:
    """Require concrete shutdown facts before clearing a partial-start fence."""
    shutdown_state = (
        result.get("shutdown_state")
        if isinstance(result, Mapping)
        else getattr(result, "shutdown_state", None)
    )
    if (
        shutdown_state != "PASS"
        or store._shutdown_state != "PASS"
        or store._started
        or store._connected
        or store._sdk_configured
        or store._market_stream_adapter.has_subscriptions
        or store._restart_blocked_by_close
        or store._sdk_close_thread is not None
        or store._sdk_api_close_state is not None
    ):
        return False
    if store._api is not None and not (
        store._managed_runtime_borrowed_api is store._api
        or store._last_successfully_closed_api is store._api
    ):
        return False
    try:
        command_state = store._command_runtime.snapshot()
        funding_health = store.get_funding_refresh_health()
    except Exception:
        return False
    return not (
        command_state.worker_alive
        or command_state.has_active_work
        or funding_health.get("worker_alive")
        or funding_health.get("inflight")
    )

def _stop_synchronous_sdk(store, timeout: Optional[float] = None):
    """Coordinate synchronous SDK shutdown through the lifecycle bridge."""
    return _stop_synchronous_store_sdk(store, timeout)

def getbroker(store, *args, **kwargs):
    """Return a BtApiBroker bound to this store."""
    explicit_binding = kwargs.pop("run_binding", None)
    if explicit_binding is not None:
        if store._run_binding is not None:
            verify_run_binding(store._run_binding, explicit_binding)
        elif not isinstance(explicit_binding, LiveRunBinding) or (
            store.live_mode is not None and explicit_binding.mode != store.live_mode
        ):
            raise LiveCompositionError("RUN_BINDING_MISMATCH")
    broker_cls = kwargs.pop("broker_cls", store.BrokerCls)
    if broker_cls is None:
        from ...brokers.btapibroker import BtApiBroker

        broker_cls = BtApiBroker

    broker = broker_cls(store=store, provider=store.provider, *args, **kwargs)
    if store._run_binding is not None:
        broker._run_binding = store._run_binding
    elif explicit_binding is not None:
        broker._run_binding = explicit_binding
    store._broker = broker
    return broker

def getdata(store, *args, **kwargs):
    """Return a BtApiFeed bound to this store."""
    explicit_binding = kwargs.pop("run_binding", None)
    if explicit_binding is not None:
        if store._run_binding is not None:
            verify_run_binding(store._run_binding, explicit_binding)
        elif not isinstance(explicit_binding, LiveRunBinding) or (
            store.live_mode is not None and explicit_binding.mode != store.live_mode
        ):
            raise LiveCompositionError("RUN_BINDING_MISMATCH")
    data_cls = kwargs.pop("data_cls", store.DataCls)
    if data_cls is None:
        from ...feeds.btapifeed.base_btapi_feed import BtApiFeed

        data_cls = BtApiFeed

    kwargs.setdefault("store", store)
    kwargs.setdefault("provider", store.provider)
    data = data_cls(*args, **kwargs)
    data._store = store
    if store._run_binding is not None:
        data._run_binding = store._run_binding
    elif explicit_binding is not None:
        data._run_binding = explicit_binding
    return data

def set_source_stop_callback(store, callback) -> bool:
    """Register an optional fixture/source exhaustion callback.

    Live ``BtApi`` transports normally stop through broker/store lifecycle
    events. Deterministic replay clients may expose this small hook so a
    runner never reaches through the Store's private client attribute.
    """
    setter = getattr(store._api, "set_stop_callback", None)
    if not callable(setter):
        return False
    setter(callback)
    return True
