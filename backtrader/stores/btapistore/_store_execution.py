"""Store workflow functions extracted from the retired monolith."""

from __future__ import annotations

import datetime as _dt
import os
import uuid
from collections.abc import Mapping
from copy import deepcopy
from typing import Any, Dict, List, Optional, Tuple

from ._store_helpers import (
    BtApiMissingDependencyError,
    BtApiProviderNotImplementedError,
    BtApiStoreError,
    LegacyGatewayMigrationRequiredError,
    LiveCompositionError,
    ManagedExecutionAdapterError,

    StoreEventBatchCoordinator,
    StoreEventBatchError,
    _WRITE_ROUTE_API_UNSET,
    _ApprovalLeaseRejected,
    _LOGGING_HEALTH,
    _PLACEHOLDER_PROVIDERS,

    _ensure_store_api_ready,
    _legacy_gateway_entrypoint,
    _prepare_store_order_correlation,
    _project_broker_runtime_event,
    _project_dataname,
    _project_order_to_payload,
    _project_order_type_to_payload,
    _require_store_event_dispatch_contracts,
    _run_in_thread,
    _safe_log,


    require_managed_cancel,

)

def _resolve_provider(store, provider: str) -> str:
    provider_label = str(provider or "btapi").strip().lower()
    return provider_label or "btapi"

def _configure_execution_routing(
    store,
    service_client_config: Any,
    gateway_client_config: Any,
    execution_parent_port: Any,
) -> None:
    store._execution_parent_port = None
    store._execution_routing_client_config = None
    store._execution_routing_public_config = None
    store._execution_routing_gateway_config = None
    store._execution_routing_selected = False
    store._execution_routing_selection = None
    store._execution_routing_connection = None
    store._execution_routing_db_path = None
    store._execution_routing_state_dir = None
    if (
        service_client_config is not None
        or gateway_client_config is not None
        or execution_parent_port is not None
    ):
        raise LiveCompositionError(
            "LEGACY_HYBRID_ROUTING_RETIRED",
            detail="direct_execution_hybrid_routing_retired",
        )

@property
def execution_routing_selection(store) -> Any:
    """Retired path 5 selection; always ``None`` on BtApiStore."""
    return None

@property
def execution_routing_db_path(store) -> Optional[str]:
    """Retired path 5 DB path; always ``None`` on BtApiStore."""
    return None

@property
def is_connected(store) -> bool:
    """Return whether the store is connected and ready."""
    if store._gateway_mode:
        if (store._gateway_pid != os.getpid() or not store._connected or store._api is None
                or store._gateway_run_lock is None
                or not store._gateway_run_lock.held):
            return False
        status = store._api.status()
        return status.state == "running" and status.healthy is True
    return store._connected

def gateway_session_state(store) -> str:
    """Gateway mode only: ``CONNECTED``, ``UNAVAILABLE`` or ``LOST``.

    ``UNAVAILABLE`` is a live SDK session that is momentarily not healthy
    (for example while the Gateway is paused or restarting); it may come
    back by itself. ``LOST`` means this SDK session cannot: the Store
    stopped or lost its run lock, or the SDK runtime failed or closed
    (I63-E112). While the Store is still running
    (:meth:`gateway_session_recoverable`), a lost session is replaced by a
    new registration with :meth:`gateway_reconnect` (D63-03).
    """
    if not store._gateway_mode:
        raise RuntimeError("GATEWAY_MODE_REQUIRED")
    if (store._gateway_pid != os.getpid() or not store._connected or store._api is None
            or store._gateway_run_lock is None
            or not store._gateway_run_lock.held):
        return "LOST"
    status = store._api.status()
    if status.state == "running" and status.healthy is True:
        return "CONNECTED"
    if status.state in ("starting", "running") and status.thread_alive is True:
        return "UNAVAILABLE"
    return "LOST"

def gateway_session_recoverable(store) -> bool:
    """Gateway mode only: the Store still runs, so a lost session may be replaced."""
    if not store._gateway_mode:
        raise RuntimeError("GATEWAY_MODE_REQUIRED")
    from ...service.gateway_config import gateway_session_recoverable

    return gateway_session_recoverable(store)

def gateway_reconnect(store, timeout: Optional[float] = None) -> bool:
    """Gateway mode only: register a new SDK session after the old one was lost.

    Returns ``True`` once a healthy session is installed, ``False`` while
    the caller has to keep waiting (D63-03). Bound objects must then adopt
    :attr:`gateway_api`; nothing is retried or re-sent by this call.
    """
    if not store._gateway_mode:
        raise RuntimeError("GATEWAY_MODE_REQUIRED")
    from ...service.gateway_config import reconnect_gateway_store

    return reconnect_gateway_store(store, timeout=timeout)

@property
def gateway_session_generation(store) -> int:
    """Number of SDK sessions this Store re-registered after the first one."""
    return store._gateway_session_generation

@property
def uses_async_commands(store) -> bool:
    """Whether this SDK facade exposes the typed asynchronous command contract.

    Restored in iteration 60: the iteration-53 split removed the property
    while ``store_lifecycle``, ``store_event_dispatch``, the reconciliation
    bridge and ``BtApiBroker`` still read it, so every SDK-mode start
    failed with ``AttributeError`` and the Broker silently treated SDK
    Stores as synchronous.
    """
    import inspect

    api = store._api
    return bool(
        store._sdk_mode
        and api is not None
        and all(
            inspect.iscoroutinefunction(getattr(api, name, None))
            for name in ("async_make_order", "async_cancel_order", "async_query_order")
        )
    )

@property
def direct_write_mode(store) -> bool:
    """True when BtApiBroker must run the SDK direct write path (iteration 62)."""
    return bool(getattr(store, "_direct_write_mode", False))

@property
def sdk_api(store) -> Any:
    """Return no raw API for retired gateway/forwarding routes.

    Store query methods continue to use the managed client internally.
    """
    if store._gateway_mode or _legacy_gateway_entrypoint(store.provider, store.backend) is not None:
        return None
    return store._api

@property
def gateway_api(store):
    """Gateway facade after explicit Store startup, or None before startup."""
    return store._api if store._gateway_mode else None

@property
def gateway_host(store):
    """Borrowed strategy-local pending host; never owned or closed by Store."""
    return store._gateway_host

@property
def gateway_strategy_config(store):
    """Detached public Gateway configuration selected for this Store."""
    return store._gateway_strategy_config

@property
def gateway_sequence(store):
    """Sequence bound to the Gateway host's strategy state."""
    return None if store._gateway_state is None else store._gateway_state.sequence

def bind_gateway_strategy(store, strategy, *, data_by_ref, sequence=None, orders_by_key=None,
                          page_limit=128, timeout_seconds=1.0):
    """Bind the existing broker after Strategy and Feed objects exist.

    Store holds the existing run lock; the sequence must name the same
    strategy state. This does not infer account readiness or create a
    second strategy lifecycle.
    """
    if not store._gateway_mode or not store._started or not store.is_connected:
        raise BtApiStoreError("GATEWAY_SESSION_UNAVAILABLE")
    broker = store._broker
    bind = getattr(broker, "bind_gateway_execution_stream", None)
    if broker is None or getattr(strategy, "broker", None) is not broker or not callable(bind):
        raise BtApiStoreError("GATEWAY_BROKER_BINDING_INVALID")
    if sequence is None:
        sequence = store.gateway_sequence
    if (sequence is not store.gateway_sequence
            and (getattr(sequence, "strategy_uuid", None) != store._gateway_state.strategy_uuid
                 or getattr(getattr(sequence, "paths", None), "sequence", None)
                 != store._gateway_state.paths.sequence)):
        raise BtApiStoreError("GATEWAY_SEQUENCE_BINDING_INVALID")
    if orders_by_key is None:
        orders_by_key = {}
    return bind(strategy, api=store._api, host=store._gateway_host,
                data_by_ref=data_by_ref, orders_by_key=orders_by_key,
                instrument_by_ref=dict(store._gateway_strategy_config.instruments_by_ref),
                time_policy=store._gateway_strategy_config.execution_time_policy,
                sequence=sequence, page_limit=page_limit, timeout_seconds=timeout_seconds)

def _bind_managed_runtime_api(store, api: Any) -> None:
    """Mark the exact injected SDK API as borrowed by a managed runtime."""
    if (
        api is None
        or not store._sdk_mode
        or store._service_read_only
        or store._sdk_owned_api
        or store.sdk_api is not api
    ):
        raise BtApiStoreError("managed_runtime_api_binding_unavailable")
    if store._started or store._connected or store._managed_runtime_stopped:
        raise BtApiStoreError("managed_runtime_api_binding_too_late")
    if store._managed_runtime_borrowed_api is not None:
        raise BtApiStoreError("managed_runtime_api_already_bound")
    if (
        store._sdk_api_close_state is not None
        or store._sdk_close_thread is not None
        or store._restart_blocked_by_close
        or store._last_successfully_closed_api is api
    ):
        raise BtApiStoreError("managed_runtime_api_close_state_unavailable")
    command_state = store._command_runtime.snapshot()
    funding_state = store._funding_refresh.get_health()
    if (
        command_state.worker_alive
        or command_state.has_active_work
        or command_state.restart_blocked_by_worker
        or funding_state.get("worker_alive")
        or funding_state.get("inflight")
        or funding_state.get("queue_depth")
        or funding_state.get("pending")
        or funding_state.get("restart_blocked_by_worker")
        or funding_state.get("restart_preparing")
        or funding_state.get("restart_api_pending")
        or store._metadata_probe_service.is_active()
        or store._market_stream_adapter.has_subscriptions
        or store._event_notifier.has_wakers
        or store._event_notifier.has_sdk_binding
    ):
        raise BtApiStoreError("managed_runtime_store_work_already_active")
    store._managed_runtime_borrowed_api = api

@property
def requires_account_risk(store) -> bool:
    """Return whether startup must establish durable account-loss evidence."""
    return bool(store._sdk_mode and store._sdk_require_account_risk)

def _require_async_sdk_commands(store, *, require_writes: bool = False) -> None:
    """Require the correlated SDK write contract when preparing writes."""
    if not store._sdk_mode:
        return
    if require_writes:
        try:
            store._sdk_correlated_order_adapter.require_facade(store._api)
        except BtApiStoreError as exc:
            raise BtApiStoreError(
                "SDK trading requires the reservation-bound correlated order contract"
            ) from exc

def __repr__(store) -> str:
    """Return a repr with credential fields masked.

    The store keeps live-trading credentials inside ``_api_kwargs``/``_config``. A naive repr would
    leak them into logs, tracebacks and debugger output, so this method
    masks any sensitive key before rendering.
    """
    return (
        f"{type(store).__name__}(provider={store.provider!r}, "
        f"backend={store.backend!r}, "
        f"connected={store._connected}, started={store._started}, "
        f"account={store._masked_account_id()!r})"
    )

def _sdk_execution_config_snapshot(store) -> Dict[str, Any]:
    """Read SDK-owned execution settings without retaining their owner map."""
    assembly = store._sdk_direct_api_assembly
    if assembly is not None:
        return assembly.execution_config_snapshot()
    pending = getattr(store, "_sdk_execution_config", None)
    return dict(pending) if isinstance(pending, Mapping) else {}

def _sdk_execution_config_value(store, name: str, default: Any = None) -> Any:
    assembly = store._sdk_direct_api_assembly
    if assembly is not None:
        return assembly.execution_config_value(name, default)
    pending = getattr(store, "_sdk_execution_config", None)
    return pending.get(name, default) if isinstance(pending, Mapping) else default

def _update_sdk_execution_config(store, updates: Mapping[str, Any]) -> None:
    assembly = store._sdk_direct_api_assembly
    if assembly is not None:
        assembly.update_execution_config(updates)
        return
    store._sdk_execution_config.update(updates)

def _prepare_sdk_execution_authorization(store, reason: str) -> Dict[str, Any]:
    """Enter a reusable read-only state without revoking the next arm.

    ``disarm_execution`` is an irreversible fence for the current SDK
    generation.  Authorization preparation therefore uses the distinct
    public SDK transition and refuses to emulate it for older clients.
    """
    store._update_sdk_execution_config({"market_data_only": True})
    store._command_runtime.set_accept_openings(False)
    api = store._ensure_api_ready()
    from bt_api_py.direct_api_assembly import (
        DirectApiAssemblyError,
        prepare_direct_execution_authorization,
    )

    try:
        return prepare_direct_execution_authorization(api, reason)
    except DirectApiAssemblyError as exc:
        if exc.code == "DIRECT_AUTH_PREPARATION_UNAVAILABLE":
            raise BtApiStoreError(
                "Public SDK reusable execution-authorization preparation is unavailable"
            ) from None
        if exc.code == "DIRECT_AUTH_PREPARATION_FAILED":
            _safe_log("error", "btapistore:3906 exception before re-raise (Exception)")
            store.sanitize_exception(exc.__cause__)
            raise BtApiStoreError("SDK execution-authorization preparation failed") from None
        raise BtApiStoreError("SDK execution-authorization preparation is not reusable") from None

def _reject_pending_openings_after_unknown(
    store, reason: str, *, reserve_publications: bool = False
) -> List[Dict[str, Any]]:
    """Freeze exposure and project queued openings as local completions."""
    store.freeze_openings(reason)
    removed = store._command_runtime.reject_matching(
        lambda command: command.get("priority") == "open",
        "openings_frozen_after_unknown",
        reserve_publications=reserve_publications,
    )
    return [
        store._unsent_command_completion(command, "openings_frozen_after_unknown")
        for command in removed
    ]

def _latch_risk_state_unknown(store, reason: str) -> int:
    """Delegate exposure fencing to the execution service owner."""
    return store._execution_coordinator.latch_unknown(reason)

def _current_risk_incident_epoch(store) -> int:
    return store._execution_coordinator.risk_incident_epoch()

def _enqueue_sdk_command(
    store,
    command: Dict[str, Any],
    *,
    priority_name: str,
    emit_event: bool = True,
) -> Dict[str, Any]:
    """Insert one command without waiting for transport or the SDK worker."""
    operation = str(command.get("operation") or "").strip().lower()
    if operation in {"submit", "cancel"}:
        store._assert_write_route_identity()

    if store._restart_blocked_by_close:
        store._command_runtime.set_accepting_commands(False)
    receipt = store._command_runtime.enqueue(command, priority_name=priority_name)

    if emit_event:
        store.emit_runtime_event(
            "sdk_command_queued" if receipt["queued"] else "sdk_command_rejected",
            level="INFO" if receipt["queued"] else "ERROR",
            status=receipt["status"],
            order_ref=command.get("bt_order_ref"),
            error_code=receipt.get("error_code", ""),
            error_msg=receipt.get("error_msg", ""),
            details={
                "command": command["operation"],
                "receipt_id": receipt.get("receipt_id"),
                "priority": priority_name,
                "queue_depth": receipt["queue_depth"],
            },
        )
    return receipt

def _is_sdk_market_data_only(store) -> bool:
    """Return whether the managed SDK session must reject every write."""
    return bool(
        store._sdk_mode
        and store._sdk_execution_config_value("market_data_only") is True
    )

def _reject_market_data_only_command(
    store,
    operation: str,
    *,
    bt_order_ref: Any = None,
    client_order_id: Any = None,
) -> Dict[str, Any]:
    """Return a local rejection without creating or dispatching a command.

    Broker-level guards are useful for strategy code, but Store is also a
    public integration boundary. A caller holding a Store reference must
    not be able to enqueue a cancel or risk-reducing close while an SDK
    session is explicitly market-data-only.
    """
    receipt_id = uuid.uuid4().hex
    store._command_runtime.increment_health("rejected")
    store._command_runtime.increment_health("rejected_market_data_only")
    depth = store._command_runtime.snapshot().queue_depth
    receipt = {
        "kind": "command_receipt",
        "command": operation,
        "receipt_id": receipt_id,
        "bt_order_ref": bt_order_ref,
        "client_order_id": client_order_id,
        "status": "rejected",
        "queued": False,
        "priority": "blocked",
        "queue_depth": depth,
        "error_code": "market_data_only",
        "error_msg": "SDK command is disabled for this market-data-only session",
    }
    store.emit_runtime_event(
        "sdk_command_rejected_local",
        level="ERROR",
        order_ref=bt_order_ref,
        error_code="market_data_only",
        error_msg="SDK command is disabled for this market-data-only session",
        status="rejected",
        details={"operation": operation},
    )
    return receipt

def record_market_data_only_broker_rejection(store, operation: str) -> None:
    """Record a Broker-local write rejection against this Store's audit.

    A single live Store can be reached through more than one
    :class:`BtApiBroker`.  In an observation-only session those Brokers
    reject writes before creating a Store command, so the Store must own
    the aggregate counter used by a preflight-to-strategy transfer.  This
    is local accounting only; it never dispatches a provider request.
    """

    if operation not in {"submit", "cancel", "batch_cancel"}:
        raise ValueError("unsupported market-data-only Broker operation")
    store._command_runtime.increment_health("rejected_market_data_only")

async def _invoke_account_risk_command(store, command: Mapping[str, Any]) -> Any:
    """Adapt the account-risk SDK getter for the execution service worker."""

    del command
    return await _run_in_thread(
        store._read_account_risk_snapshot,
        store._ensure_api_ready(),
    )

async def _execute_sdk_command(store, command: Dict[str, Any]) -> Dict[str, Any]:
    """Delegate command outcome orchestration to the execution service."""

    return await store._execution_coordinator.execute_command(command)

async def _invoke_sdk_command(store, operation: str, command: Dict[str, Any]):
    """Delegate correlated SDK writes to the existing execution adapter."""
    if operation in {"reconcile", "reconciliation"}:
        return await store._invoke_sdk_reconciliation(command)
    return await store._sdk_correlated_order_adapter.dispatch_command(
        operation,
        command,
        api=store._api,
        authorization=store._execution_authorization,
        current_authorization=lambda: store._execution_authorization,
        assert_write_route_identity=store._assert_write_route_identity,
        validate_approval_lease_command=store._validate_approval_lease_command,
        sanitize_exception=store.sanitize_exception,
        owner_fence=store._account_owner_fence,
    )

def bind_account_owner_fence(store, fence):
    """Install the Broker's account-owner fence for queued SDK writes.

    ``fence()`` is an early pre-check; the command worker's last
    pre-dispatch step takes ``fence.acquire_dispatch_lease(...)`` (an SDK
    ``DispatchLease``) and holds it for the whole provider call, so a
    handoff QUIESCE either refuses it or waits for it / records it
    UNKNOWN (iteration 60, G1). Host-local only; cross-host exclusivity
    needs provider-side session revocation. A fence cannot be replaced.
    """

    if store._account_owner_fence is not None:
        raise ValueError("this store is already bound to an account-owner fence")
    if not callable(fence) or not callable(getattr(fence, "acquire_dispatch_lease", None)):
        raise ValueError("an account-owner fence that grants dispatch leases is required")
    store._account_owner_fence = fence

def _validate_approval_lease_command(command: Mapping[str, Any]) -> None:
    """Map BT command fields to the SDK's pre-dispatch lease check."""
    try:
        from bt_api_py.approval_lease import ApprovalLeaseRejected, validate_approval_lease
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py approval lease contract is required"
        ) from exc
    try:
        validate_approval_lease(
            expires_at=command.get("approval_expires_at_utc"),
            operation_count=command.get("approval_operation_count"),
            maximum_count=command.get("approval_max_order_count"),
            risk_reducing=command.get("approval_risk_reducing"),
        )
    except ApprovalLeaseRejected as exc:
        raise _ApprovalLeaseRejected(exc.code) from None

def _public_sdk_venue(venue: Any) -> str:
    """Return the stable provider key used by strategy-facing snapshots."""
    from bt_api_py.account_risk_state import public_venue_key

    return public_venue_key(venue)

def _sdk_identity_expectations(store):
    """Delegate neutral configuration projection to SDK identity composition."""
    try:
        from bt_api_py.execution_identity_assurance_composition import (
            ExecutionIdentityExpectationError,
            build_execution_identity_expectations,
        )
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py identity expectation composition is required"
        ) from exc
    def configured_environment(route):
        assembly = store._sdk_direct_api_assembly
        return assembly.configured_environment(route) if assembly is not None else None

    try:
        return build_execution_identity_expectations(
            store._sdk_exchanges,
            strategy_id=store._sdk_execution_config_value("strategy_id"),
            account_aliases=store._sdk_execution_config_value("account_ids") or {},
            required_environments=store._sdk_execution_config_value("required_environments") or {},
            configured_environment=configured_environment,
        )
    except ExecutionIdentityExpectationError as exc:
        raise BtApiStoreError(exc.code) from None

def _capture_sdk_identity_binding(store, api, expectations, *, stream_generation):
    """Capture an SDK vector and bind it to this Store's current generation."""
    try:
        from bt_api_py.execution_identity_assurance_composition import (
            ExecutionIdentityExpectationError,
            capture_execution_identity_binding,
        )
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py identity evidence contracts are required"
        ) from exc
    if (
        api is None
        or api is not store._api
        or type(stream_generation) is not int
        or stream_generation < 0
        or store._stream_generation != stream_generation
    ):
        raise BtApiStoreError("execution_identity_evidence_route_changed")
    routes = tuple(sorted(store._sdk_exchanges))
    try:
        binding = capture_execution_identity_binding(
            api,
            expectations,
            expected_routes=routes,
            sanitize_exception=store.sanitize_exception,
            exception_code=store._safe_exception_code,
        )
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py identity evidence contracts are required"
        ) from exc
    except ExecutionIdentityExpectationError as exc:
        raise BtApiStoreError(exc.code) from None
    store._sdk_execution_identity_fence.bind_vector(
        api,
        binding,
        expected_routes=routes,
        stream_generation=stream_generation,
        is_current_api=lambda candidate: (
            store._api is candidate
            and store._stream_generation == stream_generation
        ),
    )
    if not store._validate_sdk_identity_binding(
        api,
        binding,
        expectations,
        stream_generation=stream_generation,
    ):
        raise BtApiStoreError("execution_identity_evidence_not_current")
    return binding

def _validate_sdk_identity_binding(
    store, api, binding, expectations, *, stream_generation
) -> bool:
    """Ask SDK to validate its identity vector, then enforce the BT fence."""
    try:
        from bt_api_py.execution_identity_assurance_composition import (
            validate_execution_identity_binding,
        )
    except ImportError:
        return False
    if (
        api is None
        or api is not store._api
        or type(stream_generation) is not int
        or stream_generation < 0
        or store._stream_generation != stream_generation
    ):
        return False
    routes = tuple(sorted(store._sdk_exchanges))
    try:
        valid = validate_execution_identity_binding(
            api,
            binding,
            expectations,
            expected_routes=routes,
            sanitize_exception=store.sanitize_exception,
        )
    except ImportError:
        return False
    if (
        valid is not True
        or store._api is not api
        or store._stream_generation != stream_generation
    ):
        return False
    return store._sdk_execution_identity_fence.validate_vector(
        api,
        binding,
        expected_routes=routes,
        stream_generation=stream_generation,
        is_current_api=lambda candidate: (
            store._api is candidate
            and store._stream_generation == stream_generation
        ),
    )

def prepare_order_correlation(store, order):
    """Bind a Backtrader order through the correlated-execution adapter."""
    return _prepare_store_order_correlation(store, order, error_type=BtApiStoreError)

def verify_order_response(store, correlation, response) -> bool:
    """Verify a sanitized submit completion against its SDK proof."""
    return store._verify_correlated_response(correlation, response, "submit")

def verify_cancel_response(store, correlation, response) -> bool:
    """Verify a sanitized cancellation completion against its SDK proof."""
    return store._verify_correlated_response(correlation, response, "cancel")

def _verify_correlated_response(store, correlation, response, expected_operation) -> bool:
    """Match the one-time Store receipt to an exact SDK acknowledgement."""
    try:
        command_types = store._sdk_correlated_order_adapter.warm_command_types()
        return store._sdk_execution_bindings.verify_order_response_once(
            correlation,
            response,
            expected_operation=expected_operation,
            current_api=store._api,
            correlation_type=command_types["OrderCorrelation"],
            acknowledgement_type=command_types["VerifiedOrderAcknowledgement"],
            validate_current_api=store._validate_order_response_route,
        )
    except Exception:
        return False

def _validate_order_response_route(store) -> bool:
    try:
        store._assert_write_route_identity(
            expected_api=store._api, require_live_route=True
        )
    except Exception:
        return False
    return True

def _clear_sdk_order_correlations(store) -> None:
    """Drop session-bound order correlations and preflight decisions."""
    store._sdk_execution_bindings.clear()
    store._execution_preflight.clear()

def enqueue_order(store, order) -> Dict[str, Any]:
    """Queue a typed order through the unified SDK facade."""

    if store._service_read_only:
        raise BtApiStoreError("read-only service proxy cannot enqueue orders")
    store._assert_write_route_identity()

    if store._is_sdk_market_data_only():
        return store._reject_market_data_only_command(
            "submit",
            bt_order_ref=getattr(order, "ref", None),
        )

    try:
        receipt = store._enqueue_order_command(order)
    except Exception:
        _safe_log("error", "btapistore:6641 exception before re-raise (Exception)")
        raise
    return deepcopy(receipt)

def _enqueue_order_command(store, order) -> Dict[str, Any]:
    """Build and queue one typed SDK order."""
    store._assert_write_route_identity()
    payload = store._order_to_payload(order)
    store._ensure_api_ready()
    store._require_async_sdk_commands(require_writes=True)
    api = store._api
    store._assert_write_route_identity(expected_api=api, require_live_route=True)
    venue = store._sdk_exchange(payload["symbol"])
    reference = getattr(order, "ref", None)
    if type(reference) is not int:
        raise BtApiStoreError("Backtrader order reference is unavailable")
    correlation_entry = store._sdk_execution_bindings.by_ref(reference)
    if correlation_entry is None or not store._sdk_execution_bindings.binding_matches(
        correlation_entry,
        api=api,
        exchange_name=venue,
        symbol=payload.get("symbol"),
        states={"prepared"},
        require_all_indexes=True,
    ) or correlation_entry.get("order") is not order:
        raise BtApiStoreError(
            "order requires a current SDK-issued correlation before dispatch"
        )
    correlation = correlation_entry.get("correlation")
    order_info = getattr(order, "info", {})
    # Preserve the dynamic getter probe; order.info may expose it via descriptor.
    _ = getattr(order_info, "get", lambda *_args: None)
    request = store._sdk_order_request(
        venue,
        payload,
        correlation=correlation,
        framework_order=order,
    )
    client_id = request.client_order_id
    binding = store._sdk_execution_bindings.by_client_id(venue, str(client_id)) or {}
    execution_contract = deepcopy(binding.get("execution_contract") or {})
    if hasattr(order, "addinfo"):
        order.addinfo(
            client_order_id=client_id,
            sdk_execution_contract=execution_contract,
            quantity_unit=execution_contract.get("quantity_unit"),
            position_mode=execution_contract.get("position_mode"),
        )
    elif isinstance(getattr(order, "info", None), dict):
        order.info["client_order_id"] = client_id
        order.info["sdk_execution_contract"] = execution_contract
        order.info["quantity_unit"] = execution_contract.get("quantity_unit")
        order.info["position_mode"] = execution_contract.get("position_mode")
    from bt_api_py.queued_command_runtime import submission_priority

    priority_name = submission_priority(payload)
    approval_fields = {
        key: getattr(order_info, "get", lambda *_args: None)(key)
        for key in (
            "approval_expires_at_utc",
            "approval_operation_count",
            "approval_max_order_count",
            "approval_risk_reducing",
        )
    }
    command = {
        "operation": "submit",
        "venue": venue,
        "symbol": payload["symbol"],
        "request": request,
        "correlation": correlation,
        "bt_order_ref": payload.get("bt_order_ref"),
        "client_order_id": client_id,
        **approval_fields,
    }
    if not store._sdk_execution_bindings.set_state(
        correlation_entry, "queued", expected_states={"prepared"}
    ):
        raise BtApiStoreError("SDK order correlation changed before queueing")
    try:
        receipt = store._enqueue_sdk_command(command, priority_name=priority_name)
    except Exception:
        store._sdk_execution_bindings.set_state(
            correlation_entry, "prepared", expected_states={"queued"}
        )
        raise
    if receipt.get("queued") is not True:
        store._sdk_execution_bindings.set_state(
            correlation_entry, "prepared", expected_states={"queued"}
        )
    return receipt

def enqueue_cancel(store, order_ref, dataname: Optional[str] = None) -> Dict[str, Any]:
    """Queue a typed cancellation while preserving its reserved capacity."""
    if store._service_read_only:
        raise BtApiStoreError("read-only service proxy cannot enqueue cancellations")
    store._assert_write_route_identity()
    if store._is_sdk_market_data_only():
        return store._reject_market_data_only_command(
            "cancel",
            bt_order_ref=order_ref,
        )
    store._ensure_api_ready()
    store._require_async_sdk_commands(require_writes=True)
    store._start_command_worker()
    venue, request, binding, correlation = store._sdk_cancel_request(order_ref, dataname)
    local_receipt = store._cancel_queued_opening_before_send(venue, request, binding)
    if local_receipt is not None:
        return local_receipt
    return store._enqueue_sdk_command(
        {
            "operation": "cancel",
            "venue": venue,
            "symbol": request.symbol,
            "request": request,
            "correlation": correlation,
            "bt_order_ref": binding.get("bt_order_ref", order_ref),
            "client_order_id": request.client_order_id,
        },
        priority_name="cancel",
    )

def _cancel_queued_opening_before_send(
    store,
    venue: str,
    request: Any,
    binding: Mapping[str, Any],
) -> Optional[Dict[str, Any]]:
    """Locally terminalize an exact opening still queued but not dispatched."""
    client_order_id = str(getattr(request, "client_order_id", None) or "")
    bt_order_ref = binding.get("bt_order_ref")
    if not client_order_id or bt_order_ref is None:
        return None

    from bt_api_py.queued_command_runtime import matches_unsent_opening

    def matches(command: Mapping[str, Any]) -> bool:
        return matches_unsent_opening(
            command,
            venue=venue,
            request=request,
            current_generation=lambda: store._command_runtime.generation,
            client_order_id=client_order_id,
            local_ref=bt_order_ref,
            local_ref_field="bt_order_ref",
        )

    def mark_cancelled(opening: Mapping[str, Any]) -> None:
        correlation = opening.get("correlation")
        if correlation is not None:
            store._sdk_execution_bindings.set_state_by_correlation(
                correlation, "cancelled_before_dispatch"
            )

    opening = store._command_runtime.remove_one(
        matches,
        "cancelled_before_send",
        on_remove=mark_cancelled,
    )
    if opening is None:
        return None
    completion = store._unsent_command_completion(opening, "cancelled_before_send")
    completion["status"] = "canceled"
    completion["response"] = {
        "kind": "order",
        "status": "canceled",
        "execution_unknown": False,
        "terminal_confirmed": True,
        "local_terminal": True,
        "remote_write_attempted": False,
        "error_code": "opening_cancelled_before_send",
        "error_msg": "Opening command was cancelled before remote transport",
    }

    try:
        store._append_sdk_update(completion)
    finally:
        store._command_runtime.release_publications()
    receipt = {
        "kind": "command_receipt",
        "command": "cancel",
        "receipt_id": uuid.uuid4().hex,
        "bt_order_ref": bt_order_ref,
        "client_order_id": client_order_id,
        "status": "cancelled_before_send",
        "queued": False,
        "priority": "cancel",
        "queue_depth": store._command_runtime.snapshot().queue_depth,
        "local_cancelled_before_send": True,
        "remote_write_attempted": False,
        "submit_receipt_id": opening.get("receipt_id"),
    }
    store.emit_runtime_event(
        "sdk_opening_cancelled_before_send",
        status="canceled",
        order_ref=bt_order_ref,
        details={"client_order_id": client_order_id},
    )
    return receipt

def enqueue_query(store, order_ref, dataname: Optional[str] = None) -> Dict[str, Any]:
    """Reject provider-shaped order lookup without an SDK request handle."""
    raise BtApiStoreError(
        "order reconciliation requires an SDK-issued opaque request handle"
    )

def _prepare_account_risk_refresh(store) -> Tuple[bool, Dict[str, Any], Optional[int]]:
    """Reserve one callback-safe account-risk refresh without dispatching it."""
    return store._account_risk_state.prepare_refresh(
        required=bool(store.requires_account_risk),
        store_started=store._started,
        store_connected=store._connected,
    )

def _clear_account_risk_refresh_pending(store, refresh_token: Any) -> None:
    """Clear only the matching refresh reservation from a Store worker."""

    store._account_risk_state.clear_refresh_pending(refresh_token)

def _dispatch_prepared_account_risk_refresh(store, refresh_token: int) -> Dict[str, Any]:
    """Queue an already-reserved refresh and undo only its own failed lease."""

    try:
        receipt = store._enqueue_sdk_command(
            {"operation": "account_risk", "account_risk_refresh_token": refresh_token},
            priority_name="reconcile",
        )
    except Exception:
        _safe_log("warning", "btapistore:account-risk refresh queue failed")
        store._clear_account_risk_refresh_pending(refresh_token)
        raise
    if not isinstance(receipt, Mapping) or receipt.get("queued") is not True:
        store._clear_account_risk_refresh_pending(refresh_token)
        if isinstance(receipt, Mapping):
            return dict(receipt)
        return {"queued": False, "status": "invalid_refresh_queue_receipt"}
    return dict(receipt)

def enqueue_account_risk_refresh(store) -> Dict[str, Any]:
    """Queue a non-blocking SDK account-risk refresh for strategy callbacks."""

    should_dispatch, reservation, refresh_token = store._prepare_account_risk_refresh()
    if not should_dispatch:
        return reservation
    if refresh_token is None:  # pragma: no cover - guarded by the reservation contract
        raise BtApiStoreError("account-risk refresh reservation has no token")
    return store._dispatch_prepared_account_risk_refresh(refresh_token)

def get_command_health(store) -> Dict[str, Any]:
    """Return queue and worker health without exposing command payloads."""
    read_only_metadata_probe_active = store._metadata_probe_service.is_active()
    runtime_health = store._command_runtime.health()
    execution_health = store._execution_coordinator.health()
    assembly = store._sdk_direct_api_assembly
    if store._managed_runtime_borrowed_api is not None:
        if store._api is store._managed_runtime_borrowed_api:
            api_ownership = "MANAGED_RUNTIME_BORROWED"
            api_close_state = "NOT_CLOSED_BY_STORE"
        else:
            api_ownership = "UNPROVEN"
            api_close_state = "OWNERSHIP_MISMATCH"
    elif assembly is not None:
        try:
            assembly_api = assembly.api
            assembly_owns_api = assembly.owns_api
            closed_owned_assembly = (
                store._api is None
                and store._sdk_owned_api
                and assembly_api is store._last_successfully_closed_api
                and type(assembly_owns_api) is bool
                and assembly_owns_api is store._sdk_owned_api
            )
            assembly_matches = (
                type(assembly_owns_api) is bool
                and assembly_owns_api is store._sdk_owned_api
                and (assembly_api is store._api or closed_owned_assembly)
            )
        except Exception:
            closed_owned_assembly = False
            assembly_matches = False
        if not assembly_matches:
            api_ownership = "UNPROVEN"
            api_close_state = "OWNERSHIP_MISMATCH"
        elif closed_owned_assembly:
            api_ownership = "STORE_OWNED"
            api_close_state = "CLOSED_BY_STORE"
        elif store._sdk_owned_api:
            api_ownership = "STORE_OWNED"
            if store._api is not None:
                api_close_state = (
                    "CLOSE_OUTCOME_UNCERTAIN"
                    if store._sdk_api_close_state is not None
                    else "API_BOUND"
                )
            elif store._last_successfully_closed_api is not None:
                api_close_state = "CLOSED_BY_STORE"
            else:
                api_close_state = "API_NOT_CREATED"
        else:
            api_ownership = "CALLER_BORROWED"
            api_close_state = "NOT_CLOSED_BY_STORE"
    elif not store._sdk_owned_api:
        api_ownership = "CALLER_BORROWED"
        api_close_state = "NOT_CLOSED_BY_STORE"
    elif store._api is None:
        api_ownership = "STORE_OWNED"
        api_close_state = "CLOSED_BY_STORE" if store._last_successfully_closed_api is not None else "API_NOT_CREATED"
    else:
        api_ownership = "UNPROVEN"
        api_close_state = "OWNERSHIP_UNPROVEN"
    result = {
        **runtime_health,
        **dict(store._command_health),
        **execution_health,
        # A read-only observation needs a stable zero baseline before it
        # hands a Store from preflight to a strategy graph.  ``Counter``
        # omits never-incremented keys when converted to ``dict``; expose
        # this Store-scoped audit counter explicitly.  It includes Store
        # commands and Broker-local write rejections from every Broker
        # bound to this Store, so a replacement Broker cannot evade the
        # transfer's final zero-write check.
        "rejected_market_data_only": int(
            runtime_health.get("rejected_market_data_only", 0)
        ),
        "shutdown_state": store._shutdown_state,
        "shutdown_blocked_by_broker_update_handoff": bool(
            store._sdk_stop_pending_broker_updates
        ),
        "shutdown_blocked_by_event_batch_producer_quiescence": bool(
            store._sdk_event_batch_stop_unproven()
        ),
        "shutdown_blocked_by_command_worker": bool(
            store._sdk_stop_command_worker_unproven
        ),
        "sdk_api_ownership": api_ownership,
        "sdk_api_close_state": api_close_state,
        "close_thread_alive": bool(
            store._sdk_close_thread and store._sdk_close_thread.is_alive()
        ),
        "close_generation": store._sdk_close_generation,
        "restart_blocked_by_close": store._restart_blocked_by_close,
        "logging_errors": _LOGGING_HEALTH["logging_errors"],
        "read_only_metadata_probe_active": read_only_metadata_probe_active,
    }
    funding_health = store.get_funding_refresh_health()
    result.update(
        {
            "funding_worker_alive": funding_health["worker_alive"],
            "funding_queue_depth": funding_health["queue_depth"],
            "funding_inflight": funding_health["inflight"],
            "funding_pending": funding_health["pending"],
            "funding_generation": funding_health["generation"],
            "funding_restart_blocked_by_worker": funding_health["restart_blocked_by_worker"],
            "funding_last_refresh_error": funding_health["last_refresh_error"],
        }
    )
    return result

def submit_order(store, order):
    """Submit through the sealed managed adapter or unified SDK queue.

    A managed adapter receives the private SDK dispatcher as an
    injected port.  The Store never catches an adapter failure and retries
    it directly: that would turn a missing journal, permit, or monitor
    fact into an accidental provider write.
    """

    legacy_entrypoint = _legacy_gateway_entrypoint(store.provider, store.backend)
    if legacy_entrypoint is not None:
        raise LegacyGatewayMigrationRequiredError(legacy_entrypoint)
    if store._service_read_only:
        raise BtApiStoreError("read-only service proxy cannot submit orders")
    store._assert_write_route_identity()
    adapter = store._managed_execution_adapter
    if adapter is None:
        return store._dispatch_sdk_order(order)
    order_ref = getattr(order, "ref", None)
    store.emit_runtime_event(
        "managed_execution_intent_requested",
        order_ref=order_ref,
        status="admission_pending",
    )
    try:
        response = adapter.submit_order(order, store._dispatch_sdk_order)
    except Exception as exc:
        _safe_log("error", "btapistore:managed execution adapter rejected submit")
        store.sanitize_exception(exc)
        store.emit_runtime_event(
            "managed_execution_submit_rejected",
            level="ERROR",
            order_ref=order_ref,
            status="rejected",
            error_code=store._safe_exception_code(exc, "managed_execution_submit_failed"),
            error_msg="Managed execution rejected the order before a direct fallback.",
        )
        raise
    if response is None:
        error = BtApiStoreError("managed execution adapter returned no submission projection")
        store.emit_runtime_event(
            "managed_execution_submit_rejected",
            level="ERROR",
            order_ref=order_ref,
            status="rejected",
            error_code="managed_execution_projection_missing",
            error_msg="Managed execution did not return a submission projection.",
        )
        raise error
    store.emit_runtime_event(
        "managed_execution_submit_projected",
        order_ref=order_ref,
        status="projected",
    )
    return response

def _dispatch_sdk_order(store, order):
    """Submit through the unified SDK command queue."""
    if store._service_read_only:
        raise BtApiStoreError("read-only service proxy cannot submit orders")
    store._assert_write_route_identity()
    if not store._sdk_mode:
        raise BtApiStoreError(
            "order submission requires the bt_api_py.BtApi command facade"
        )
    if store._is_sdk_market_data_only():
        return store._reject_market_data_only_command(
            "submit",
            bt_order_ref=getattr(order, "ref", None),
        )
    store._ensure_api_ready()
    store._require_async_sdk_commands(require_writes=True)
    return store.enqueue_order(order)

def refresh_managed_order_projection(store, order):
    """Return the current durable projection for one managed order.

    This is a read: it asks the attached adapter for the service journal's
    current state and never dispatches, cancels or falls back to the
    direct SDK route. A store without a managed adapter, or an adapter that
    cannot refresh, fails explicitly instead of returning a guess.
    """

    adapter = store._managed_execution_adapter
    if adapter is None:
        raise BtApiStoreError("managed execution adapter is not attached")
    refresh = getattr(adapter, "refresh_projection", None)
    if not callable(refresh):
        raise BtApiStoreError("managed execution adapter does not support refresh")
    info = getattr(order, "info", None)
    info_get = getattr(info, "get", None)
    intent_id = info_get("managed_intent_id") if callable(info_get) else None
    if not isinstance(intent_id, str) or not intent_id:
        raise BtApiStoreError("managed order has no intent identity to refresh")
    store._assert_write_route_identity()
    return refresh(intent_id)

def cancel_order(store, order):
    """Cancel only with the Store's neutral SDK order identity."""
    legacy_entrypoint = _legacy_gateway_entrypoint(store.provider, store.backend)
    if legacy_entrypoint is not None:
        raise LegacyGatewayMigrationRequiredError(legacy_entrypoint)
    if store._service_read_only:
        raise BtApiStoreError("read-only service proxy cannot cancel orders")
    info = getattr(order, "info", None)
    info_get = getattr(info, "get", None)
    external_order_id = info_get("external_order_id") if callable(info_get) else None
    order_ref = external_order_id or getattr(order, "ref", None)
    dataname = store._extract_dataname(getattr(order, "data", None))
    if store._managed_execution_adapter is None:
        return store._dispatch_sdk_cancel(order_ref, dataname=dataname)
    return store._cancel_managed(order, dataname=dataname)

def cancel_order_ref(store, order_ref, dataname: Optional[str] = None):
    """Cancel through managed execution or the unified SDK queue."""

    legacy_entrypoint = _legacy_gateway_entrypoint(store.provider, store.backend)
    if legacy_entrypoint is not None:
        raise LegacyGatewayMigrationRequiredError(legacy_entrypoint)
    if store._service_read_only:
        raise BtApiStoreError("read-only service proxy cannot cancel orders")
    adapter = store._managed_execution_adapter
    if adapter is None:
        return store._dispatch_sdk_cancel(order_ref, dataname=dataname)
    return store._cancel_managed(order_ref, dataname=dataname)

def _cancel_managed(store, order_or_ref, dataname: Optional[str] = None):
    """Delegate cancellation through the configured managed adapter only."""

    store._assert_write_route_identity()
    adapter = store._managed_execution_adapter
    if adapter is None:
        raise BtApiStoreError("managed execution adapter is not attached")
    order_ref = getattr(order_or_ref, "ref", order_or_ref)
    store.emit_runtime_event(
        "managed_execution_cancel_requested",
        order_ref=order_ref,
        status="admission_pending",
    )
    try:
        cancel = require_managed_cancel(adapter)
    except ManagedExecutionAdapterError as error:
        store.emit_runtime_event(
            "managed_execution_cancel_rejected",
            level="ERROR",
            order_ref=order_ref,
            status="rejected",
            error_code="managed_execution_cancel_not_supported",
            error_msg="Managed execution has no cancellation projection.",
        )
        raise BtApiStoreError("managed_execution_cancel_not_supported") from error
    try:
        response = cancel(order_or_ref, dataname, store._dispatch_sdk_cancel)
    except Exception as exc:
        _safe_log("error", "btapistore:managed execution adapter rejected cancel")
        store.sanitize_exception(exc)
        store.emit_runtime_event(
            "managed_execution_cancel_rejected",
            level="ERROR",
            order_ref=order_ref,
            status="rejected",
            error_code=store._safe_exception_code(exc, "managed_execution_cancel_failed"),
            error_msg="Managed execution rejected cancellation without a direct fallback.",
        )
        raise
    if response is None:
        store.emit_runtime_event(
            "managed_execution_cancel_rejected",
            level="ERROR",
            order_ref=order_ref,
            status="rejected",
            error_code="managed_execution_cancel_projection_missing",
            error_msg="Managed execution did not return a cancellation projection.",
        )
        raise BtApiStoreError("managed execution adapter returned no cancellation projection")
    store.emit_runtime_event(
        "managed_execution_cancel_projected",
        order_ref=order_ref,
        status="projected",
    )
    return response

def _dispatch_sdk_cancel(
    store,
    order_ref,
    dataname: Optional[str] = None,
):
    """Dispatch a cancellation through the unified SDK command queue."""
    if store._service_read_only:
        raise BtApiStoreError("read-only service proxy cannot cancel orders")
    if not store._sdk_mode:
        raise BtApiStoreError(
            "order cancellation requires the bt_api_py.BtApi command facade"
        )
    store._assert_write_route_identity()
    if store._is_sdk_market_data_only():
        return store._reject_market_data_only_command("cancel", bt_order_ref=order_ref)
    store._ensure_api_ready()
    store._require_async_sdk_commands(require_writes=True)
    return store.enqueue_cancel(order_ref, dataname=dataname)

def emit_runtime_event(
    store,
    event_type: str,
    *,
    level: str = "INFO",
    status: str = "",
    details: Optional[Dict[str, Any]] = None,
    order_ref: Any = None,
    error_code: str = "",
    error_msg: str = "",
    **extra: Any,
) -> Dict[str, Any]:
    """Emit a structured runtime event into the store notification queue."""
    payload = {
        "timestamp": _dt.datetime.now(_dt.timezone.utc).isoformat(timespec="milliseconds"),
        "event_type": str(event_type),
        "level": str(level).upper(),
        "status": status,
        "provider": store.provider,
        "backend": store.backend,
        "session_id": store.session_id,
        "account_id_masked": store._masked_account_id(),
        "order_ref": order_ref,
        "error_code": error_code,
        "error_msg": error_msg,
        "details": dict(details or {}),
    }
    payload.update(extra)
    safe_payload = store.redact_runtime_value(payload)
    store.put_notification("runtime_event", event=safe_payload)
    return safe_payload

def _facade_exchange_names(store, api: Any) -> List[str]:
    """Delegate the public SDK route-name projection to the BT route policy."""
    return store._sdk_route_policy.facade_exchange_names(api)

def _assert_write_route_identity(
    store,
    *,
    require_live_route: bool = False,
    expected_api: Any = _WRITE_ROUTE_API_UNSET,
) -> None:
    """Delegate Store-local route/config checks without granting authority."""
    return store._sdk_route_policy.assert_identity(
        require_live_route=require_live_route,
        expected_api=expected_api,
    )

def _assert_sdk_api_lanes_quiescent(
    store, expected_api: Any, *, allow_store_stopping: bool = False
) -> None:
    """Require every Store-owned user of a shared SDK client to be stopped."""
    if store._api is not expected_api:
        raise BtApiStoreError("The stale SDK API is no longer the active Store API")
    if not allow_store_stopping and (store._started or store._connected):
        raise BtApiStoreError("Cannot close the SDK API while the Store session is active")

    if store._metadata_probe_service.is_active() and not store._metadata_probe_service.owns_current_thread():
        raise BtApiStoreError("Cannot close the SDK API while a metadata probe is active")

    command_state = store._command_runtime.snapshot()
    if (
        command_state.worker_alive
        or command_state.queue_depth
        or command_state.inflight
        or command_state.publications_pending
    ):
        raise BtApiStoreError("Cannot close the SDK API while command work is active")

    if store._market_stream_adapter.has_subscriptions:
        raise BtApiStoreError("Cannot close the SDK API while a market-stream subscription is open")

    close_thread = store._sdk_close_thread
    if close_thread is not None and close_thread.is_alive():
        raise BtApiStoreError("Cannot close the SDK API while a previous close is still active")

def _recover_sdk_startup_journal(store) -> None:
    """Ask the SDK to recover its local journal before transport startup."""
    try:
        from bt_api_py.startup_recovery import (
            StartupRecoveryError,
            recover_local_startup_journal,
        )
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py startup journal recovery is required"
        ) from exc
    try:
        recover_local_startup_journal(store._api)
    except StartupRecoveryError:
        _safe_log("warning", "btapistore:sdk_startup_recovery_failed")
        raise BtApiStoreError("SDK local journal recovery is unproven") from None

def _ensure_sdk_direct_api_assembly(store) -> Any:
    """Transfer direct SDK construction/configuration to its single owner."""
    assembly = store._sdk_direct_api_assembly
    if assembly is not None:
        return assembly
    try:
        from bt_api_py.direct_api_assembly import (
            DIRECT_EXECUTION_CONFIG_KEYS,
            DirectApiAssembly,
        )
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py.direct_api_assembly.DirectApiAssembly is required"
        ) from exc

    options = {**store._config, **store._api_kwargs}
    execution_config = store._sdk_execution_config_snapshot()
    api_factory = store._api_cls
    assembly = DirectApiAssembly.from_options(
        options=options,
        exchange_kwargs=store._sdk_direct_exchange_kwargs,
        execution_config=execution_config,
        api_factory=api_factory,
        api=store._api,
        expected_exchange_names=tuple(store._sdk_exchanges),
        execution_option_keys=DIRECT_EXECUTION_CONFIG_KEYS,
        market_data_only=store._metadata_probe_service.requires_market_data_only,
    )
    store._sdk_direct_api_assembly = assembly

    # The assembly now owns the exact factory configuration and execution
    # mapping. Store retains only its route-name projection and the
    # execution policy reads it needs through the adapter below.
    store._api_cls = None
    store._sdk_direct_exchange_kwargs = None
    store._sdk_execution_config = {}
    for key in (
        "exchange_kwargs",
        "execution_config",
        "debug",
        "transport_mode",
        "forwarding_config",
        "event_bus",
        "event_batch_handoff",
        *DIRECT_EXECUTION_CONFIG_KEYS,
    ):
        store._config.pop(key, None)
        store._api_kwargs.pop(key, None)
    options.clear()
    execution_config.clear()
    return assembly

def _ensure_api_ready(store):
    """Ensure the Store-bound facade is ready through its lifecycle bridge."""
    # Centralize readiness so callers cannot rebind this Store's notifier
    # after a borrowed SDK generation or read-only service session stops.
    # This lease covers readiness only; direct API operations hold an outer
    # activity lease through their complete read and local projection.
    with store._sdk_api_activity() as admitted:
        if not admitted:
            raise BtApiStoreError("store_sdk_lifecycle_transition_in_progress")
        return store._ensure_api_ready_under_activity()

def _ensure_api_ready_under_activity(store):
    """Perform API readiness while the caller owns a Store activity lease."""
    if store._gateway_mode:
        if not store._started or not store.is_connected:
            raise BtApiStoreError("GATEWAY_SESSION_UNAVAILABLE")
        return store._api
    if store._sdk_event_batch_handoff:
        # Fail before facade construction/connect can start an SDK source.
        # This resolver imports and checks the public event dispatch
        # contracts only; it performs no provider or transport operation.
        _require_store_event_dispatch_contracts(
            missing_dependency_error_type=BtApiMissingDependencyError,
        )
    api = _ensure_store_api_ready(
        store, error_type=BtApiStoreError,
        gateway_entrypoint=_legacy_gateway_entrypoint,
        gateway_error_type=LegacyGatewayMigrationRequiredError,
        placeholder_providers=_PLACEHOLDER_PROVIDERS,
        provider_not_implemented_error_type=BtApiProviderNotImplementedError,
        safe_log=_safe_log,
    )
    # Iteration 67 G8: mirror the explicit calendar routes into a facade
    # this Store owns.  A borrowed/factory facade is never rewritten.
    store._configure_owned_facade_calendar(api)
    # Iteration 67 G3: once the facade is ready, attach the configured
    # route's read-only provider status port.  This is the production
    # caller of the CTP ingress -> ledger -> SDK composition chain; absent
    # calendar configuration leaves the direct-order gate unchanged.
    store._attach_configured_instrument_status_ports(api)
    store._ensure_sdk_event_batch_consumer_claimed()
    return api

def _ensure_sdk_event_batch_consumer_claimed(store) -> None:
    """Claim the sole opt-in route before any Store legacy poll can run."""
    if not store._sdk_event_batch_handoff:
        return
    with store._sdk_event_batch_claim_lock:
        store._claim_sdk_event_batch_consumer_locked()

def _claim_sdk_event_batch_consumer_locked(store) -> None:
    """Serialize Store-local claim creation and the one-way SDK call."""
    if not store._sdk_mode or store._api is None or len(store._sdk_exchanges) != 1:
        raise BtApiStoreError("store_sdk_event_batch_configuration_invalid")
    coordinator = store._sdk_event_batch_coordinator
    if coordinator is None or coordinator.state == "new":
        # Resolve every dependency needed to validate and dispatch a batch
        # before taking the SDK's irreversible single-consumer claim.
        # This resolver imports only the public event contracts; it does
        # not poll, connect, or call a provider transport.
        _require_store_event_dispatch_contracts(
            missing_dependency_error_type=BtApiMissingDependencyError,
        )
        required_methods = (
            "register_event_consumer",
            "poll_event_batch",
            "ack_event_batch",
        )
        if any(
            not callable(getattr(store._api, name, None))
            for name in required_methods
        ):
            raise BtApiMissingDependencyError(
                "bt_api_py event batch handoff contract is required"
            )
    venue = next(iter(store._sdk_exchanges))
    if coordinator is None:
        coalesce = (
            store._sdk_coalesce_market_snapshots
            if store.uses_async_commands
            else ("orderbook",)
        )
        coordinator = StoreEventBatchCoordinator(
            store._api,
            venue,
            max_raw_items=store._sdk_event_batch_event_limit,
            max_events=store._sdk_event_batch_event_limit,
            max_scan_items=store._sdk_event_batch_scan_limit,
            coalesce_market_snapshots=coalesce,
        )
        # Publish the coordinator before the irreversible SDK claim.  If
        # claim raises after taking effect, all later paths see and retain
        # its unknown state instead of falling back to poll_events.
        store._sdk_event_batch_coordinator = coordinator
    if coordinator.api is not store._api or coordinator.venue != venue:
        raise BtApiStoreError("store_sdk_event_batch_api_binding_changed")
    if coordinator.state == "new":
        try:
            coordinator.claim()
        except StoreEventBatchError as exc:
            store._command_health["sdk_event_batch_claim_failed"] += 1
            store._shutdown_state = "INCOMPLETE"
            raise BtApiStoreError(
                "store_sdk_event_batch_claim_" + exc.code
            ) from None
        except BaseException:
            # The SDK call may have claimed before control returned to the
            # Store. Keep its unknown token state and propagate unchanged.
            if coordinator.state != "new":
                store._command_health["sdk_event_batch_claim_interrupted"] += 1
                store._shutdown_state = "INCOMPLETE"
            raise
    if coordinator.state != "claimed":
        raise BtApiStoreError("store_sdk_event_batch_consumer_fail_closed")

def _sdk_event_batch_stop_unproven(store) -> bool:
    """Whether an irreversible batch claim still lacks producer-stop proof."""
    coordinator = store._sdk_event_batch_coordinator
    return bool(
        store._sdk_event_batch_handoff
        and coordinator is not None
        and coordinator.state not in {"new", "claim_blocked"}
    )

def _retain_unproven_sdk_event_batch(store) -> None:
    """Keep the route, waker, and lease intact when source stop is unknown."""
    with store._sdk_start_state_lock:
        store._sdk_event_batch_stop_requested = True
    store._shutdown_state = "INCOMPLETE"
    store._command_health["stop_event_batch_producer_quiescence_unproven"] += 1
    store.emit_runtime_event(
        "store_disconnect_incomplete",
        status="incomplete",
        details={"reason": "event_batch_producer_quiescence_unproven"},
    )

def _order_to_payload(store, order) -> Dict[str, Any]:
    """Convert a backtrader order into a generic bt_api_py payload."""
    return _project_order_to_payload(order)

def _order_type_to_payload(order) -> str:
    """Return the canonical bt_api_py order type for a backtrader order."""
    return _project_order_type_to_payload(order)

def _extract_dataname(data) -> str:
    """Extract a stable symbol name from a data feed."""
    return _project_dataname(data)

def _masked_account_id(store) -> str:
    """Return a masked explicitly configured neutral SDK account ID."""
    accounts = store._sdk_execution_config_value("account_ids")
    if not isinstance(accounts, Mapping) or not accounts:
        return ""
    values = sorted(str(value) for value in accounts.values() if value not in (None, ""))
    if len(values) != 1:
        return "<multiple>" if values else ""
    account_id = values[0]
    if len(account_id) <= 4:
        return "*" * len(account_id)
    return f"{account_id[:2]}***{account_id[-2:]}"

def _emit_broker_runtime_event(store, update: Dict[str, Any]):
    """Translate a projected Broker update into Store-owned notifications."""
    projected = _project_broker_runtime_event(update)
    if projected is None:
        return
    event_type, event_kwargs = projected
    store.emit_runtime_event(event_type, **event_kwargs)
