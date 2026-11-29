"""Store workflow functions extracted from the retired monolith."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from contextlib import contextmanager
from typing import Any, Dict, Iterable, Optional

from ._store_helpers import (

    BtApiMissingDependencyError,
    BtApiStoreError,

    StoreEventBatchError,
    StoreMarketDeliveryState,
    _dispatch_store_sdk_events_locked,
    _poll_store_sdk_events,
    _project_store_unverified_order_event,
    _record_store_unverified_execution_event,
    _require_store_event_dispatch_contracts,

    _contract_metadata_aliases,
    _dispatch_store_sdk_event_locked,
    _preflight_store_sdk_event_batch,
    _resolve_store_order_request_context,
)

def poll_execution_maintenance(store):
    """Drain the Store's one SDK event queue into Broker updates.

    Reconciliation uses its typed SDK facade and is not emulated by an
    optional provider method. The event queue remains available so SDK
    completions are not silently discarded while a Feed is idle.
    """
    if not store._sdk_mode or store._api is None:
        return
    store._drain_sdk_events()

def _sdk_borrowed_event_lifecycle_error(store) -> Optional[str]:
    """Return why a stopped borrowed SDK event source cannot be reused.

    The SDK owns its poll FIFO.  A successful Store generation cannot
    prove that a caller-owned facade's next batch belongs to a later Store
    generation, so stop retires that Store/facade pairing until the caller
    constructs a fresh Store around a fresh facade.  Managed-runtime
    facades already have a stronger one-session contract; surface that
    existing reason before any event poll as well.
    """
    if not store._sdk_mode or store._service_read_only or store._sdk_owned_api:
        return None
    if store._managed_runtime_borrowed_api is not None:
        if store._managed_runtime_stopped:
            return "managed_runtime_store_session_already_stopped"
        return None
    if store._sdk_borrowed_event_source_retired or (
        store._has_successful_sdk_stream_generation and not store._started
    ):
        return "store_borrowed_sdk_api_restart_requires_fresh_facade"
    return None

def _begin_sdk_api_activity(store) -> bool:
    """Admit one Store operation that may touch the SDK facade."""
    if not store._sdk_mode and not store._service_read_only:
        return True
    thread_id = threading.get_ident()
    with store._sdk_start_state_lock:
        depth = store._sdk_api_activity_threads.get(thread_id, 0)
        if depth == 0:
            if store._sdk_stop_in_progress:
                return False
            if (
                store._sdk_start_in_progress
                and store._sdk_start_owner_thread_id != thread_id
            ):
                return False
            borrowed_event_error = store._sdk_borrowed_event_lifecycle_error()
            if borrowed_event_error is not None:
                raise BtApiStoreError(borrowed_event_error)
        store._sdk_api_activity_threads[thread_id] = depth + 1
        store._sdk_api_activity_count += 1
    return True

def _finish_sdk_api_activity(store) -> None:
    """Release one SDK operation lease and wake bounded stop waiters."""
    thread_id = threading.get_ident()
    with store._sdk_start_state_lock:
        depth = store._sdk_api_activity_threads.get(thread_id, 0)
        if depth <= 0 or store._sdk_api_activity_count <= 0:
            raise BtApiStoreError("store_sdk_api_activity_lease_owner_mismatch")
        if depth == 1:
            del store._sdk_api_activity_threads[thread_id]
        else:
            store._sdk_api_activity_threads[thread_id] = depth - 1
        store._sdk_api_activity_count -= 1
        store._sdk_start_state_lock.notify_all()

@contextmanager
def _sdk_api_activity(store):
    """Coordinate one complete facade operation with Store stop."""
    admitted = store._begin_sdk_api_activity()
    if not admitted:
        yield False
        return
    try:
        yield True
    finally:
        if store._sdk_mode or store._service_read_only:
            store._finish_sdk_api_activity()

@contextmanager
def _sdk_pending_broker_update_activity(store):
    """Lease only the Store-local inbox while a managed facade is retired.

    A managed runtime may still own a late completion after Store stop has
    fenced SDK access.  Draining that already-published local item is safe,
    but it must remain coordinated with a concurrent stop and must never
    run readiness or poll the borrowed facade again.
    """
    admitted = False
    thread_id = threading.get_ident()
    with store._sdk_start_state_lock:
        depth = store._sdk_api_activity_threads.get(thread_id, 0)
        if (
            store._sdk_mode
            and store._managed_runtime_borrowed_api is not None
            and (
                store._sdk_stop_pending_broker_updates
                or store._sdk_stop_command_worker_unproven
            )
            and not store._sdk_stop_in_progress
            and not store._sdk_start_in_progress
        ):
            store._sdk_api_activity_threads[thread_id] = depth + 1
            store._sdk_api_activity_count += 1
            admitted = True
    try:
        yield admitted
    finally:
        if admitted:
            store._finish_sdk_api_activity()

def poll_broker_update(store):
    """Poll a normalized broker-side order/trade/error update from the API."""
    if (
        store._sdk_mode
        and store._managed_runtime_borrowed_api is not None
        and (
            store._sdk_stop_pending_broker_updates
            or store._sdk_stop_command_worker_unproven
        )
    ):
        # A stopped managed-runtime facade is no longer a Store API
        # resource.  Only consume updates already handed to this Store;
        # in particular do not re-enter readiness, an outbox reader, or
        # SDK poll_events while completing the retained handoff.
        with store._sdk_pending_broker_update_activity() as admitted:
            if not admitted:
                return None
            update = store._command_runtime.pop_update()
            if update is None:
                return None
            update = store.redact_runtime_value(update)
            store._emit_broker_runtime_event(update)
            return update

    if not store._connected:
        if store._sdk_mode and store._sdk_stop_pending_broker_updates:
            # A stop refused teardown because the Broker inbox was not
            # handed off.  Even when the API is disconnected, allow the
            # caller to consume that retained local update without
            # reconnecting or polling the SDK.
            with store._sdk_api_activity() as admitted:
                if not admitted:
                    return None
                update = store._command_runtime.pop_update()
                if update is None:
                    return None
                update = store.redact_runtime_value(update)
                store._emit_broker_runtime_event(update)
                return update
        return None

    replay_reader = getattr(
        store._managed_execution_adapter, "poll_managed_provider_outbox_update", None
    )
    if callable(replay_reader):
        try:
            replay_update = replay_reader()
        except Exception as exc:
            store.sanitize_exception(exc)
            return None
        if isinstance(replay_update, Mapping):
            return dict(replay_update)

    if store._sdk_mode:
        with store._sdk_api_activity() as admitted:
            if not admitted or not store._connected:
                return None
            store._ensure_api_ready()
            store._drain_sdk_events()
            update = store._command_runtime.pop_update()
            if update is None:
                return None
            update = store.redact_runtime_value(update)
            store._emit_broker_runtime_event(update)
            return update
    else:
        with store._sdk_api_activity() as admitted:
            if not admitted or not store._connected:
                return None
            api = store._ensure_api_ready()
            if hasattr(api, "poll_broker_update"):
                update = api.poll_broker_update()
            else:
                return None
    if update is None:
        return None

    update = store.redact_runtime_value(update)
    store._emit_broker_runtime_event(update)
    return update

def _append_sdk_update(store, update: Dict[str, Any]) -> None:
    """Publish a broker update through the single-owner runtime inbox."""
    store._command_runtime.publish_update(update)

def _sdk_pending_broker_update_count(store) -> int:
    """Return the exact queued Broker-update count or fail closed."""
    snapshot = store._command_runtime.snapshot()
    count = getattr(snapshot, "completion_depth", None)
    if type(count) is not int or count < 0:
        raise BtApiStoreError("store_sdk_broker_update_queue_unproven")
    return count

def _clear_sdk_updates(store, reason: str) -> int:
    """Drop queued broker updates through the runtime-owned inbox."""
    return store._command_runtime.clear_updates(reason)

def push_live_bar(store, dataname: str, bar: Any):
    """Push a live bar into the local queue, primarily for tests."""
    store._enqueue_live_bar(str(dataname), store._copy_or_normalize_bar(bar))
    store._signal_live_bar_event()

def set_history(store, dataname: str, bars: Iterable[Any]):
    """Replace the local historical bar cache, primarily for tests."""
    store._history_cache.set_history(dataname, bars)

def _sdk_order_request(store, venue, payload, *, correlation, framework_order=None):
    """Project Store config and instrument facts through the order adapter."""

    def resolve_request_context():
        return _resolve_store_order_request_context(
            store, venue, payload,
            contract_metadata_aliases=_contract_metadata_aliases,
            error_type=BtApiStoreError,
        )

    return store._sdk_correlated_order_adapter.build_order_request(
        venue,
        payload,
        correlation=correlation,
        framework_order=framework_order,
        api=store._api,
        resolve_request_context=resolve_request_context,
    )

def _sdk_broker_event(store, venue, event):
    """Project an unverified SDK execution event through the BT adapter."""
    return _project_store_unverified_order_event(store, venue, event)

def _record_unverified_sdk_execution_event(store, venue, event) -> None:
    """Record an unverified execution event through the BT adapter."""
    return _record_store_unverified_execution_event(store, venue, event)

def _sdk_cancel_request(store, reference, dataname):
    """Resolve an exact SDK correlation and delegate typed request assembly."""
    return store._sdk_correlated_order_adapter.build_cancel_request(
        reference,
        dataname,
        api=store._api,
        sdk_exchange=store._sdk_exchange,
        configured_account_id=store._configured_sdk_account_id,
    )

def get_orderbook_drop_counts(store):
    """Return per-symbol SDK-reported orderbook queue drop counts."""
    return store._market_delivery_state.book_drop_counts()

def _market_event_kind(event: Any) -> str:
    """Return the canonical market kind without interpreting venue payloads."""
    return StoreMarketDeliveryState.event_kind(event)

def _mark_feed_inflight(store, event: Any) -> None:
    store._market_delivery_state.mark_feed_inflight(event)

def _record_market_drop(
    store,
    event: Any,
    reason: str,
    *,
    safety_impact: str = "stream_marked_stale",
    mark_stale: bool = True,
    symbol: Optional[str] = None,
    kind: Optional[str] = None,
) -> None:
    """Record one canonical market event as explicitly discarded."""
    store._market_delivery_state.record_drop(
        event,
        reason,
        stream_generation=store._stream_generation,
        safety_impact=safety_impact,
        mark_stale=mark_stale,
        symbol=symbol,
        kind=kind,
    )

def _mark_live_bar_queue_stale(store, symbol: str, reason: str) -> None:
    """Latch bar-queue loss and project it into the Store health view."""
    store._live_bar_queue.mark_stale(symbol, str(reason))

def _project_live_bar_queue_stale(store, symbol: str, reason: str) -> None:
    """Mirror Backtrader queue continuity into the common health projection."""
    store._market_delivery_state.update_state(
        symbol,
        stale=True,
        stale_reason=reason,
        continuity_status="gap",
    )

def _record_live_bar_queue_eviction(store, symbol: str, bar: Any) -> None:
    store._record_market_drop(
        bar,
        "store_live_bar_queue_overflow",
        safety_impact="oldest_live_bar_evicted_newest_retained_but_stream_marked_stale",
        symbol=symbol,
        kind="bar",
    )

def _record_live_bar_enqueued(store, symbol: str, event_id: str) -> None:
    store._market_delivery_state.set_state(symbol, "last_enqueued_event_id", event_id)

def _seed_live_bar_queue(store, live_bars: Optional[Dict[str, Iterable[Any]]]) -> None:
    """Seed completed bars through the same bounded path as live delivery."""
    if not live_bars:
        return
    for dataname, bars in live_bars.items():
        for bar in bars:
            store._live_bar_queue.enqueue(
                str(dataname), store._copy_or_normalize_bar(bar)
            )

def _enqueue_live_bar(store, symbol: str, bar: Any) -> None:
    """Append one copied bar to the Backtrader-owned bounded queue."""
    accepted = store._live_bar_queue.enqueue(
        symbol, bar, generation=store._stream_generation
    )
    if not accepted:
        store._record_market_drop(
            bar,
            "store_live_bar_start_aborted",
            safety_impact="bar_rejected_from_failed_store_generation",
            symbol=symbol,
            kind="bar",
        )
        store._mark_live_bar_queue_stale(
            symbol, "store_live_bar_start_aborted"
        )

def mark_feed_dropped(store, event: Any, reason: str) -> None:
    """Close a polled event's accounting when the Feed cannot dispatch it."""
    store._market_delivery_state.mark_feed_dropped(
        event, reason, stream_generation=store._stream_generation
    )

def mark_strategy_delivered(store, event: Any) -> None:
    """Account for a standard event after its strategy callback returns."""
    store._market_delivery_state.mark_strategy_delivered(event)

def get_stream_health(store, dataname: Optional[str] = None) -> Dict[str, Any]:
    """Return causal stream counters and the current fail-closed state."""
    return store._market_delivery_state.stream_health(
        dataname,
        stream_generation=store._stream_generation,
        live_bar_queue=store._live_bar_queue,
        live_bar_queue_size=store._live_bar_queue_size,
        market_stream_adapter=store._market_stream_adapter,
    )

def is_stream_ready(store, dataname: str) -> bool:
    """Return false after an explicit gap, stale event, disconnect, or drop."""
    return store._market_delivery_state.is_stream_ready(
        dataname, live_bar_queue=store._live_bar_queue
    )

def _record_sdk_market_event(store, venue: str, raw_event: Mapping[str, Any]):
    """Attach Store-side continuity evidence without decoding venue protocols."""
    return store._market_delivery_state.record_sdk_market_event(
        venue,
        raw_event,
        stream_generation=store._stream_generation,
    )

def _accept_sdk_market_event(store, event: Mapping[str, Any], native_event: Any) -> None:
    """Commit sequence and recovery state only after native validation succeeds."""
    store._market_delivery_state.accept_sdk_market_event(event, native_event)

def _mark_stream_disconnected(store, venue: str, event: Mapping[str, Any]) -> None:
    symbol = event.get("symbol")
    symbols = (
        [str(symbol)]
        if symbol
        else [name for name, route in store._sdk_routes.items() if route == venue]
    )
    for name in symbols:
        store._market_delivery_state.mark_disconnected(name)

def _begin_sdk_event_drain(store) -> bool:
    """Reserve the Store's bounded SDK-poll lease without holding it on I/O."""
    if not store._sdk_mode:
        return False
    with store._sdk_start_state_lock:
        if (
            store._sdk_start_in_progress
            or store._sdk_stop_in_progress
            or store._sdk_event_drain_in_progress
        ):
            return False
        borrowed_event_error = store._sdk_borrowed_event_lifecycle_error()
        if borrowed_event_error is not None:
            raise BtApiStoreError(borrowed_event_error)
        store._sdk_event_batch_continuation_pending = False
        store._sdk_event_drain_in_progress = True
        store._sdk_event_drain_owner_thread_id = threading.get_ident()
    return True

def _finish_sdk_event_drain(store) -> bool:
    """Atomically take this drain's wake and release its bounded poll lease."""
    owner_thread_id = threading.get_ident()
    with store._sdk_start_state_lock:
        if (
            not store._sdk_event_drain_in_progress
            or store._sdk_event_drain_owner_thread_id != owner_thread_id
        ):
            raise BtApiStoreError("store_sdk_event_drain_lease_owner_mismatch")
        continuation_pending = store._sdk_event_batch_continuation_pending
        store._sdk_event_batch_continuation_pending = False
        store._sdk_event_drain_in_progress = False
        store._sdk_event_drain_owner_thread_id = None
        store._sdk_start_state_lock.notify_all()
        return continuation_pending

def _drain_sdk_events(store):
    if not store._sdk_mode:
        return
    if not store._begin_sdk_event_drain():
        return
    try:
        store._drain_sdk_events_locked()
    finally:
        # Detach this drain's marker under the lease lock. A following
        # drain can start as soon as _finish returns and must not clear or
        # steal the wake associated with this completed result.
        continuation_pending = store._finish_sdk_event_drain()
        if continuation_pending:
            # Wake only after releasing the drain lease.  The notifier may
            # run callbacks synchronously; signaling under the lease could
            # make an immediate bounded retry lose its only wakeup.
            try:
                store._signal_live_bar_event()
            except Exception:
                # The SDK batch has already been ACKed.  Preserve that
                # outcome and leave a finite diagnostic if an engine wake
                # callback fails; never turn it into a dispatch retry.
                store._command_health[
                    "sdk_event_batch_continuation_wake_failed"
                ] += 1

def _drain_sdk_events_locked(store):
    """Poll unlocked, then dispatch each ordered venue batch under lock."""
    # Resolve the complete event projection contract before poll_events can
    # consume a batch that this Store cannot dispatch.
    event_header = _require_store_event_dispatch_contracts(
        missing_dependency_error_type=BtApiMissingDependencyError,
    )
    if store._sdk_event_batch_handoff:
        coordinator = store._sdk_event_batch_coordinator
        if coordinator is None or coordinator.state != "claimed":
            # Never switch to destructive legacy polling after an opt-in
            # claim attempt. Registration is irreversible at Store scope.
            store._command_health["sdk_event_batch_consumer_unavailable"] += 1
            store._shutdown_state = "INCOMPLETE"
            raise BtApiStoreError("store_sdk_event_batch_consumer_unavailable")
        if len(store._sdk_exchanges) != 1:
            store._command_health["sdk_event_batch_route_configuration_changed"] += 1
            store._shutdown_state = "INCOMPLETE"
            raise BtApiStoreError("store_sdk_event_batch_route_configuration_changed")
        venue = next(iter(store._sdk_exchanges))

        def preflight(batch_venue, events):
            if batch_venue != venue:
                raise BtApiStoreError("store_sdk_event_batch_route_mismatch")
            with store._sdk_event_drain_lock:
                _preflight_store_sdk_event_batch(
                    store,
                    venue,
                    events,
                    error_type=BtApiStoreError,
                    event_header=event_header,
                )

        def dispatch(batch_venue, event):
            if batch_venue != venue:
                raise BtApiStoreError("store_sdk_event_batch_route_mismatch")
            with store._sdk_event_drain_lock:
                _dispatch_store_sdk_event_locked(
                    store,
                    venue,
                    event,
                    error_type=BtApiStoreError,
                    event_header=event_header,
                )

        try:
            result = coordinator.drain_once(
                dispatch,
                preflight_events=preflight,
            )
        except StoreEventBatchError as exc:
            store._command_health["sdk_event_batch_drain_failed"] += 1
            store._shutdown_state = "INCOMPLETE"
            raise BtApiStoreError(
                "store_sdk_event_batch_{}_{}".format(exc.phase, exc.code)
            ) from None
        except BaseException:
            # The coordinator records dispatch/ACK uncertainty before it
            # re-raises process-control exceptions. Preserve that exact
            # exception while making the Store health projection fail closed.
            if coordinator.state != "claimed":
                store._command_health["sdk_event_batch_drain_interrupted"] += 1
                store._shutdown_state = "INCOMPLETE"
            raise

        store._sdk_event_batch_continuation_pending = bool(
            result.continuation_required
        )
        if result.status == "raw_budget_blocked":
            store._command_health["sdk_event_batch_raw_budget_blocked"] += 1
        return

    for venue in store._sdk_exchanges:
        # poll_events() also advances execution-session reconciliation and
        # may perform synchronous provider I/O. The lifecycle lease keeps
        # start/stop out while this call runs; no Store lock spans it.
        events = _poll_store_sdk_events(store, venue)
        with store._sdk_event_drain_lock:
            _dispatch_store_sdk_events_locked(
                store,
                venue,
                events,
                error_type=BtApiStoreError,
                missing_dependency_error_type=BtApiMissingDependencyError,
                event_header=event_header,
            )
