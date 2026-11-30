"""Store workflow functions extracted from the retired monolith."""

from __future__ import annotations

from ..livestore import LiveStoreBase

import collections
import datetime as _dt
import os
import threading
import time
import uuid
from collections.abc import Mapping
from typing import Any, Dict, Iterable, Optional

from .managed_execution import ManagedExecutionAdapter
from ._store_helpers import (
    _coerce_float,
    _contract_metadata_aliases,

    _is_supported_api_facade,
    _normalize_bar,
    _resolve_backend,
    _snapshot_tick,
    _WRITE_ROUTE_API_UNSET,
    _COMMAND_PRIORITY,
    _StoreOrderPreflightContext,
    BtApiMissingDependencyError,
    BtApiStoreError,
    GatewayReadinessProof,
    LiveCompositionError,
    LiveRunBinding,

    SdkCommandRuntime,
    SdkCorrelatedOrderAdapter,
    SdkExecutionCoordinator,
    SdkReconciliationAdapter,
    StoreBarHistoryCache,
    StoreContractMetadataCache,
    StoreEventNotifier,
    StoreExecutionBindingRegistry,
    StoreLatestTickCache,
    StoreLiveBarQueue,
    StoreMarketDeliveryState,
    StoreRouteIdentityPolicy,
    TickStreamResyncPolicy,


    require_managed_execution_adapter,



)

def __init__(
    store,
    provider: str = "btapi",
    api: Any = None,
    api_cls: Any = None,
    config: Optional[Dict[str, Any]] = None,
    api_kwargs: Optional[Dict[str, Any]] = None,
    cash: float = 0.0,
    value: Optional[float] = None,
    account_cache_ttl: float = 0.0,
    positions_cache_ttl: float = 0.0,
    open_orders_cache_ttl: float = 0.0,
    positions: Optional[Iterable[Dict[str, Any]]] = None,
    historical_bars: Optional[Dict[str, Iterable[Any]]] = None,
    live_bars: Optional[Dict[str, Iterable[Any]]] = None,
    preserve_raw_bars: bool = False,
    contract_metadata: Optional[Dict[str, Dict[str, Any]]] = None,
    backend: Optional[str] = None,
    managed_execution_adapter: Optional[ManagedExecutionAdapter] = None,
    execution_authorization: Any = None,
    settlement_authorization: Any = None,
    autostart: bool = False,
    gateway_host: Any = None,
    gateway_security_profiles: Any = None,
    gateway_run_lock: Any = None,
    calendar_config_file: Any = None,
    calendar_config: Any = None,
    calendar_ctp_routes: Any = None,
    service_client_config: Any = None,
    gateway_client_config: Any = None,
    execution_parent_port: Any = None,
    run_binding: Optional[LiveRunBinding] = None,
    gateway_readiness_proof: Optional[GatewayReadinessProof] = None,
    **kwargs: Any,
):
    """Initialize the BtApiStore.

    Args:
        provider: Optional route label. Non-``btapi`` labels must match
            an explicitly configured facade exchange-name root.
        api: Optional object implementing the public provider-neutral
            ``UnifiedBtApiFacade`` shape, or a read-only ``ServiceReadProxy``.
            The facade shape does not itself grant route or write authority.
        api_cls: Optional callable which constructs a facade implementing
            ``UnifiedBtApiFacade``. The constructed object is validated
            against that public shape before use.
        config: Optional configuration dictionary. ``live_bar_queue_size``
            sets the bounded completed-bar queue capacity per symbol. It
            defaults to ``book_queue_size`` (256); overflow is sticky for
            this Store lifetime and requires a new Store before a cohort
            can start.
        api_kwargs: Optional API keyword arguments.
        cash: Initial cash amount (default: 0.0).
        value: Initial portfolio value (default: same as cash).
        account_cache_ttl: Time-to-live for account cache in seconds.
        positions_cache_ttl: Retired legacy setting; typed position reads are fresh.
        open_orders_cache_ttl: Retired legacy setting; open orders use reconciliation.
        positions: Initial positions list.
        historical_bars: Pre-seeded historical bars by symbol.
        live_bars: Pre-seeded live bars by symbol. The completed-bar queue
            is bounded by ``config['live_bar_queue_size']`` (defaulting to
            ``book_queue_size``, or 256). Every eviction is counted and
            marks this Store's stream stale; create a new Store to begin a
            clean source epoch after any bar loss. A ``gateway_strategy``
            mapping explicitly selects the independent Gateway client;
            its public fields follow SDK ``GatewayStrategyConfig``.
        preserve_raw_bars: Preserve raw bar fields for strict opt-in consumers.
        contract_metadata: Contract metadata by symbol.
        backend: Legacy runtime backend selector. Only ``direct`` is
            supported; the independent Gateway uses ``gateway_strategy``
            in config, not a retired backend alias.
        managed_execution_adapter: A trusted Iteration 41 adapter attached
            only after configuration-first capability resolution.  The
            Store never discovers or constructs this from user config.
        execution_authorization: Optional opaque SDK-issued authorization
            supplied by the managed execution composition. It is passed
            unchanged to the SDK correlated claim and dispatch methods;
            the Store does not construct, inspect, serialize, or log it.
        settlement_authorization: Optional opaque SDK-issued one-shot
            settlement authorization supplied by the managed composition.
            It remains separate from order authorization and is passed
            unchanged to the SDK settlement claim and confirmation methods.
        autostart: Whether to start the store on initialization.
        gateway_host: Explicit strategy-local Gateway pending host. Its
            durable identity must match the Gateway configuration.
        gateway_security_profiles: Separately resolved SDK CURVE keys, not
            embedded in the public configuration mapping.
        gateway_run_lock: Reserved; externally held locks are rejected
            because their process ownership cannot currently be verified.
        calendar_config_file: Absolute path of the parsed configuration file.
        calendar_config: Parsed mapping containing the explicit calendars section.
        calendar_ctp_routes: Caller-declared exact CTP routes for status only.
            These configure a Store-local reader, not the SDK facade or trading.
        service_client_config: Optional already-parsed SDK strategy-client
            ``ClientConfig`` (``parse_client_config``). Only a configuration
            whose Execution block carries ``execution_routing`` selects the
            Iteration 65 composition; anything else, and every partial input
            set, is refused with a finite code.
        gateway_client_config: Optional already-parsed SDK
            ``GatewayStrategyConfig`` naming this strategy's exact Gateway
            binding and route. Supplying it together with
            ``service_client_config`` and ``execution_parent_port`` selects
            the Execution routing composition; the three must agree on the
            account, strategy and direct-write route. The object grants no
            authority by itself and starts no Execution service.
        execution_parent_port: Optional injected Execution
            ``service.execution_parent`` port of the trusted service runtime
            (an object with callable ``submit`` and, optionally, ``cancel``).
            It is passed unchanged to the SDK router and is never built,
            discovered or faked by the Store. Without it a routing selection
            is refused rather than replaced by an in-process service.
        **kwargs: Additional SDK configuration values.
            ``event_batch_handoff=True`` is an explicit, irreversible
            single-route opt-in. It uses the SDK's process-local
            poll/dispatch/ACK lease and never falls back to legacy polling;
            because this SDK exposes no producer-quiescence receipt,
            ``stop()`` remains INCOMPLETE and retains the API/waker after
            the claim.
    """
    LiveStoreBase.__init__(store)
    if type(preserve_raw_bars) is not bool:
        raise TypeError("preserve_raw_bars must be bool")
    store._history_cache = StoreBarHistoryCache(
        preserve_raw_bars=preserve_raw_bars,
        normalize_bar=_normalize_bar,
    )
    store.provider = store._resolve_provider(provider)
    store.backend = _resolve_backend(store.provider, backend)
    # D64-01/U64-5: Risk exists only with the Gateway and is selected only
    # inside gateway_strategy (parsed by the SDK). Any other risk key is
    # refused before merging sources, where one section could hide another.
    try:
        # Inspect and later consume the same snapshots. A lazy Mapping may
        # otherwise change between membership checks and dict conversion.
        snapshots = []
        for source in (config, api_kwargs, kwargs):
            snapshot = dict(source) if source is not None else {}
            for section_name in ("gateway", "gateway_strategy"):
                section = snapshot.get(section_name)
                if isinstance(section, Mapping):
                    snapshot[section_name] = dict(section)
            snapshots.append(snapshot)
        config, api_kwargs, kwargs = snapshots
        store._gateway_mode = "gateway_strategy" in config
        gateway_tree = config.get("gateway_strategy") if store._gateway_mode else None
        misplaced_risk = False
        for index, source in enumerate((config, api_kwargs, kwargs)):
            if "risk" in source:
                misplaced_risk = True
                break
            for section_name in ("gateway", "gateway_strategy"):
                # Only config.gateway_strategy is the selected Gateway
                # configuration; its risk selection belongs to the SDK.
                if index == 0 and store._gateway_mode and section_name == "gateway_strategy":
                    continue
                if section_name in source:
                    section = source[section_name]
                    if isinstance(section, Mapping) and "risk" in section:
                        misplaced_risk = True
                        break
            if misplaced_risk:
                break
    except Exception:
        error = BtApiStoreError("risk_selection_invalid")
        error.code = "risk_selection_invalid"
        raise error from None
    if misplaced_risk:
        code = "risk_selection_invalid" if store._gateway_mode else "risk_requires_gateway"
        error = BtApiStoreError(code)
        error.code = code
        raise error
    store._gateway_pid = os.getpid() if store._gateway_mode else None
    store._gateway_strategy_config = None
    store._gateway_host = None
    store._gateway_security_profiles = None
    store._gateway_run_lock = None
    store._gateway_owns_run_lock = False
    store._gateway_execution_db = None
    store._gateway_composition_uncertain = False
    store._gateway_composition_cleanup_owner = None
    store._gateway_composition_binding = None
    store._gateway_state = None
    store._gateway_closed = False
    store._gateway_start_attempted = False
    store._gateway_reconnect_next = 0.0
    store._gateway_reconnect_attempt = 0
    store._gateway_reconnect_reason = None
    store._gateway_session_generation = 0
    store._gateway_readiness_proof: Optional[GatewayReadinessProof] = None
    if run_binding is not None:
        if not isinstance(run_binding, LiveRunBinding):
            raise LiveCompositionError("RUN_BINDING_MISMATCH", detail="invalid_run_binding")
        expected_mode = "gateway" if store._gateway_mode else "direct"
        if run_binding.mode != expected_mode:
            raise LiveCompositionError("RUN_BINDING_MISMATCH", detail="store_mode_mismatch")
        store._run_binding = run_binding
    if gateway_readiness_proof is not None:
        if not store._gateway_mode:
            raise LiveCompositionError("MODE_CONFLICT", detail="gateway_readiness_proof")
        if not isinstance(gateway_readiness_proof, GatewayReadinessProof):
            raise LiveCompositionError(
                "GATEWAY_READINESS_COMPONENT_NOT_READY", detail="invalid_proof_type"
            )
        store._gateway_readiness_proof = gateway_readiness_proof
    if store._gateway_mode:
        from bt_api_py.gateway_strategy_config import parse_gateway_strategy_config
        from backtrader.brokers.btapi_state.gateway_pending import GatewayPendingHost
        from backtrader.brokers.btapi_state.state_dir import StrategyStateDir

        if (store.provider != "btapi" or backend not in (None, "") or api is not None
                or api_cls is not None or managed_execution_adapter is not None
                or execution_authorization is not None or settlement_authorization is not None
                or api_kwargs or kwargs or type(gateway_host) is not GatewayPendingHost
                or not isinstance(gateway_security_profiles, Mapping)
                or not gateway_security_profiles):
            raise BtApiStoreError("GATEWAY_CONFIGURATION_CONFLICT")
        store._gateway_strategy_config = parse_gateway_strategy_config(gateway_tree)
        if gateway_host._binding != store._gateway_strategy_config.binding:
            raise BtApiStoreError("GATEWAY_HOST_BINDING_MISMATCH")
        store._gateway_host = gateway_host
        store._gateway_security_profiles = dict(gateway_security_profiles)
        state = StrategyStateDir(gateway_host._store.paths.strategy_dir)
        if state.strategy_uuid != gateway_host._store.strategy_uuid:
            raise BtApiStoreError("GATEWAY_HOST_IDENTITY_MISMATCH")
        if gateway_run_lock is not None:
            raise BtApiStoreError("GATEWAY_BORROWED_LOCK_UNSUPPORTED")
        store._gateway_state = state
        store.backend = "gateway_strategy"
    elif gateway_host is not None or gateway_security_profiles is not None or gateway_run_lock is not None:
        raise BtApiStoreError("GATEWAY_CONFIGURATION_REQUIRED")
    store._sdk_route_policy = StoreRouteIdentityPolicy(
        store,
        error_type=BtApiStoreError,
        is_supported_api_facade=_is_supported_api_facade,
        api_unset=_WRITE_ROUTE_API_UNSET,
    )
    store._managed_execution_adapter = require_managed_execution_adapter(
        managed_execution_adapter
    )
    store._execution_authorization = execution_authorization
    store._settlement_authorization = settlement_authorization
    store._service_execution_group_adapter = None
    if api_cls is not None:
        if not callable(api_cls):
            raise BtApiStoreError(
                "api_cls must be a callable that constructs the public "
                "bt_api_py unified facade"
            )
    api_is_bt_api = False
    api_is_read_proxy = False
    if api is not None:
        api_is_bt_api, api_is_read_proxy = _is_supported_api_facade(api)
        if not (api_is_bt_api or api_is_read_proxy):
            raise BtApiStoreError(
                "api must implement the public bt_api_py unified facade shape "
                "or be a read-only ServiceReadProxy"
            )
    store._api = api
    store._api_cls = api_cls
    store._sdk_custom_api_factory = api_cls is not None
    store._config = config
    store._api_kwargs = api_kwargs
    # Merge extra SDK settings into _api_kwargs.
    if kwargs:
        store._api_kwargs.update(kwargs)
    sdk_options = {**store._config, **store._api_kwargs}
    store._service_read_only = api_is_read_proxy
    store._sdk_mode = bool(
        not store._service_read_only
        and store.backend == "direct"
        and (
            isinstance(sdk_options.get("exchange_kwargs"), Mapping)
            or api_is_bt_api
            or api_cls is not None
        )
    )
    event_batch_handoff = sdk_options.get("event_batch_handoff", False)
    if type(event_batch_handoff) is not bool:
        raise BtApiStoreError("event_batch_handoff must be a boolean")
    store._sdk_event_batch_handoff = event_batch_handoff
    if store._sdk_event_batch_handoff and not store._sdk_mode:
        raise BtApiStoreError("event_batch_handoff requires direct SDK mode")
    store._service_read_only_stopped = False
    # Iteration 62 (D62-01/I62-08): the SDK direct write path is selected
    # when write admission is enabled for a route and no optional execution
    # component is configured.  Admission stays the SDK's decision; this
    # flag only tells BtApiBroker which framework path to run.
    from bt_api_py.direct_api_assembly import DIRECT_EXECUTION_CONFIG_KEYS as _exec_keys

    admission_config = sdk_options.get("write_admission")
    store._direct_write_routes = (
        frozenset(str(name) for name, enabled in admission_config.items() if enabled is True)
        if isinstance(admission_config, Mapping)
        else frozenset()
    )
    has_execution = "execution_config" in sdk_options or any(
        key in sdk_options for key in _exec_keys
    )
    if store._sdk_event_batch_handoff and has_execution:
        # The SDK refuses the irreversible queue claim while an execution
        # session owns event reconciliation. Reject this configuration
        # before a Store factory or any consumer registration attempt.
        raise BtApiStoreError(
            "event_batch_handoff is unavailable with execution configuration"
        )
    store._direct_write_mode = bool(
        store._sdk_mode
        and not store._service_read_only
        and store._direct_write_routes
        and not has_execution
    )
    configured_exchanges = sdk_options.get("exchange_kwargs")
    if store._gateway_mode:
        if (configured_exchanges is not None or "write_admission" in sdk_options
                or has_execution):
            raise BtApiStoreError("GATEWAY_CONFIGURATION_CONFLICT")
        store._sdk_direct_exchange_kwargs = None
        store._sdk_exchanges = {store._gateway_strategy_config.exchange_name: {}}
    elif isinstance(configured_exchanges, Mapping):
        store._sdk_direct_exchange_kwargs = dict(configured_exchanges)
        store._sdk_exchanges = {name: {} for name in configured_exchanges}
    elif api_is_bt_api:
        # The facade exposes route names only; Store never reads credentials
        # or endpoint values back out of the API object.
        store._sdk_direct_exchange_kwargs = None
        store._sdk_exchanges = {name: {} for name in store._facade_exchange_names(api)}
    else:
        store._sdk_direct_exchange_kwargs = None
        store._sdk_exchanges = {}
    if store._sdk_event_batch_handoff and len(store._sdk_exchanges) != 1:
        # Consumer registration cannot be rolled back per route. Restrict
        # this opt-in to one route so registration is atomic at Store scope.
        raise BtApiStoreError("event_batch_handoff requires exactly one route")
    store._sdk_direct_api_assembly = None
    store._sdk_routes = dict(sdk_options.get("symbol_routes") or {})
    configured_route_names = store._sdk_route_policy.write_route_names(
        store._sdk_exchanges, error_type=BtApiStoreError
    )
    symbol_route_names = store._sdk_route_policy.write_route_names(
        store._sdk_routes.values(), error_type=BtApiStoreError
    )
    if not store._service_read_only and not store._sdk_exchanges:
        raise BtApiStoreError(
            "BtApiStore requires explicit routes through the bt_api_py unified facade"
        )
    if symbol_route_names - configured_route_names:
        raise BtApiStoreError(
            "symbol_routes must refer only to exchanges explicitly present in exchange_kwargs"
        )
    store._calendar_local_reader = None
    store._calendar_local_routes = frozenset()
    # D67-01: routes whose local reader was installed from the in-package
    # seed.  Status reports label them so they are never mistaken for a
    # daily-updated external directory.
    store._calendar_package_seed_routes = frozenset()
    # Route roots to mirror into a Store-owned facade (G8).  A borrowed or
    # caller-constructed facade is never rewritten.
    store._calendar_facade_route_roots = None
    store._calendar_facade_configuration = "PENDING"
    store._calendar_facade_attempted_api = None
    # Explicit read-only instrument-status source (iteration 67.06).  It is
    # never discovered or constructed here and performs no I/O by itself.
    store._instrument_status_port = None
    # Route-scoped ports attached by the Store itself from the configured
    # direct provider (G3).  A route without a port keeps its gate inert.
    store._instrument_status_ports: Dict[str, Any] = {}
    store._instrument_status_ports_bound_for = None
    if any(value is not None for value in (
        calendar_config_file, calendar_config, calendar_ctp_routes
    )):
        if store._gateway_mode or store._service_read_only or not store._sdk_mode:
            raise BtApiStoreError("calendar_configuration_requires_direct_sdk")
        from .trading_calendar_config import parse_direct_calendar_status
        try:
            candidate, route_roots = parse_direct_calendar_status(
                calendar_config, config_file=calendar_config_file,
                ctp_routes=calendar_ctp_routes, configured_routes=set(store._sdk_exchanges),
                package_seed_binding=True,
            )
        except Exception:
            raise BtApiStoreError("calendar_configuration_invalid") from None
        if candidate.root_kind == "package_seed":
            from backtrader.brokers.btapi_state import _require_runtime_state

            _require_runtime_state()
            seed_root = store._install_package_calendar_seed(calendar_config_file)
            route_roots = {route: str(seed_root) for route in calendar_ctp_routes}
        if candidate.root_kind in ("directory", "package_seed"):
            try:
                from bt_api_py.trading_calendar_runtime_status import TradingCalendarStatusReader
                reader = TradingCalendarStatusReader()
                reader.configure(route_roots)
            except Exception:
                raise BtApiStoreError("calendar_status_configuration_failed") from None
            store._calendar_local_reader = reader
            store._calendar_local_routes = frozenset(route_roots)
            store._calendar_facade_route_roots = dict(route_roots)
            if candidate.root_kind == "package_seed":
                store._calendar_package_seed_routes = frozenset(route_roots)
    if store.provider != "btapi" and not store._service_read_only:
        if configured_route_names != {store.provider.upper()}:
            raise BtApiStoreError(
                "provider label must exactly match the root of explicit exchange_kwargs routes"
            )

    from bt_api_py.direct_api_assembly import direct_execution_config_snapshot

    store._sdk_execution_config = direct_execution_config_snapshot(sdk_options)
    store._sdk_require_account_risk = bool(sdk_options.get("require_account_risk", False))
    from bt_api_py.execution_identity_fence import ExecutionIdentityFence

    store._sdk_execution_identity_fence = ExecutionIdentityFence(
        error_type=BtApiStoreError,
    )
    store._sdk_owned_api = api is None
    store._managed_runtime_borrowed_api = None
    store._managed_runtime_stopped = False
    store._sdk_configured = False
    store._last_execution_summary = None
    # Iteration 65: validate (but do not compose) the optional Execution
    # routing selection. Composition needs the strategy directory, which
    # only the Broker knows, so it happens in ``start``.
    store._configure_execution_routing(
        service_client_config, gateway_client_config, execution_parent_port
    )
    try:
        from bt_api_py.account_risk_state import AccountRiskState
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py account-risk state is required"
        ) from exc
    store._account_risk_state = AccountRiskState(
        float(sdk_options.get("account_risk_refresh_interval", 0.5)),
        redact_snapshot=store.redact_runtime_value,
    )
    from bt_api_py.funding_refresh import normalize_funding_refresh_options

    funding_max_age, funding_refresh_interval = normalize_funding_refresh_options(sdk_options)
    # The execution owner atomically binds exact API/facade identity,
    # SDK-issued neutral correlations, BT references and one-shot proofs.
    # It owns its indexes; Store never mirrors a second mutable copy.
    store._sdk_execution_bindings = StoreExecutionBindingRegistry()
    store._sdk_correlated_order_adapter = SdkCorrelatedOrderAdapter(
        error_type=BtApiStoreError,
        bindings=store._sdk_execution_bindings,
    )
    from bt_api_py.order_preflight import OrderPreflightCoordinator

    store._execution_preflight = OrderPreflightCoordinator(
        _StoreOrderPreflightContext(store),
        store_error_type=BtApiStoreError,
        missing_dependency_error_type=BtApiMissingDependencyError,
    )
    queue_size = max(int(sdk_options.get("book_queue_size", 256)), 1)
    store._market_channels = store._normalize_market_channels(
        sdk_options.get("market_channels", ("tick",))
    )
    store._configured_orderbook_depth = store._normalize_orderbook_depth(
        sdk_options.get("orderbook_depth")
    )
    # Completed bars are consumed by one Feed per symbol. Keep this queue
    # finite even for legacy seed/push callers; using the existing book
    # capacity by default keeps the new bound explicit and predictable.
    store._live_bar_queue_size = max(int(sdk_options.get("live_bar_queue_size", queue_size)), 1)
    store._market_stream_queue_size = min(queue_size, 65536)
    # The SDK session owns this Store's exact subscription handles; the
    # callbacks retain Store route, lifecycle and Feed delivery projection.
    try:
        from bt_api_py.market_stream_session import MarketStreamSession
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py market-stream session is required"
        ) from exc
    store._market_stream_adapter = MarketStreamSession(
        store._market_stream_queue_size,
        configured_orderbook_depth=store._configured_orderbook_depth,
        error_type=BtApiStoreError,
        missing_dependency_error_type=BtApiMissingDependencyError,
        resolve_route_context=store._resolve_market_stream_route_context,
        assert_route_current=store._assert_market_stream_route_current,
        mark_unavailable=store._mark_market_stream_unavailable,
        observe_queue_depth=store._observe_market_stream_queue_depth,
        on_binding_closed=store._project_market_stream_binding_closed,
        on_close_failure=store._project_market_stream_close_failure,
        sanitize_exception=store.sanitize_exception,
        safe_exception_code=store._safe_exception_code,
    )
    update_queue_size = max(int(sdk_options.get("broker_update_queue_size", 2048)), 1)
    store._sdk_event_drain_lock = threading.Lock()
    store._event_notifier = StoreEventNotifier()
    store._market_delivery_state = StoreMarketDeliveryState(
        delivery_id_limit=max(int(sdk_options.get("strategy_delivery_id_limit", 8192)), 1),
        drop_record_limit=max(int(sdk_options.get("market_drop_record_limit", 256)), 1),
    )
    # Iteration 62 continuity-7: when the Store acknowledges a provider-
    # declared tick-stream restart by itself (PROVIDER_RESYNC_REQUIRED);
    # direct provider streams only, never Gateway market runtime ticks.
    store._tick_stream_resync = TickStreamResyncPolicy(
        enabled=sdk_options.get("market_runtime_factory") is None
    )
    # D62-38 point 7: why an SDK tick channel delivers nothing (its last
    # polled result was not ACTIVE), so a Feed can leave LIVE meanwhile.
    store._tick_stream_recovery: Dict[str, str] = {}
    store._stream_generation = 0
    store._has_successful_sdk_stream_generation = False
    store._sdk_borrowed_event_source_retired = False
    store._sdk_start_state_lock = threading.Condition(threading.Lock())
    store._sdk_start_in_progress = False
    store._sdk_start_owner_thread_id = None
    store._sdk_stop_in_progress = False
    store._sdk_stop_pending_broker_updates = False
    store._sdk_stop_command_worker_unproven = False
    store._sdk_event_drain_in_progress = False
    store._sdk_event_drain_owner_thread_id = None
    store._sdk_api_activity_count = 0
    store._sdk_api_activity_threads: Dict[int, int] = {}
    store._sdk_partial_start_failed_generation = None
    store._sdk_event_batch_size = max(int(sdk_options.get("event_batch_size", 1024)), 1)
    store._sdk_event_batch_event_limit = min(store._sdk_event_batch_size, 1024)
    store._sdk_event_batch_scan_limit = 256
    store._sdk_event_batch_coordinator = None
    store._sdk_event_batch_claim_lock = threading.Lock()
    store._sdk_event_batch_continuation_pending = False
    store._sdk_event_batch_stop_requested = False
    configured_coalescing = sdk_options.get("coalesce_market_snapshots", ())
    if isinstance(configured_coalescing, str):
        configured_coalescing = (configured_coalescing,)
    store._sdk_coalesce_market_snapshots = tuple(configured_coalescing or ())

    from bt_api_py.queued_command_runtime import normalize_command_queue_options

    (
        store._command_queue_size,
        store._command_reserved_capacity,
        store._command_shutdown_timeout,
    ) = normalize_command_queue_options(sdk_options)
    store._sdk_execution_arming = False
    store._restart_blocked_by_close = False
    store._sdk_close_lock = threading.RLock()
    store._sdk_close_controller = None
    store._command_health: "collections.Counter[str]" = collections.Counter()
    store._shutdown_state = "NOT_STARTED"
    store._cash = _coerce_float(cash)
    store._value = _coerce_float(value, store._cash)
    store._account_cache_ttl = max(_coerce_float(account_cache_ttl), 0.0)
    store._venue_balance_cache: Dict[str, Any] = {}
    from bt_api_py.account_balance_read import SdkAccountReadAdapter

    store._sdk_account_read_adapter = SdkAccountReadAdapter(
        error_type=BtApiStoreError,
        missing_dependency_error_type=BtApiMissingDependencyError,
        sanitize_exception=store.sanitize_exception,
    )
    from bt_api_py.account_position_read import SdkPositionReadAdapter

    store._sdk_position_read_adapter = SdkPositionReadAdapter(
        error_type=BtApiStoreError,
        missing_dependency_error_type=BtApiMissingDependencyError,
    )
    store._sdk_reconciliation_adapter = SdkReconciliationAdapter(
        error_type=BtApiStoreError,
        missing_dependency_error_type=BtApiMissingDependencyError,
    )
    store._positions_cache = list(positions or [])
    store._open_orders_cache: list = []
    seeded_at = time.monotonic() if positions or value is not None or cash else 0.0
    store._last_balance_refresh = seeded_at
    store._last_positions_refresh = seeded_at if positions else 0.0
    store._last_open_orders_refresh = 0.0
    store._connected = False
    store._started = False
    store._calendar_status_lock = threading.Lock()
    store._calendar_status_generation = 0
    store._calendar_status_transitions = 0
    store._calendar_status_stopping = False
    from bt_api_py.bounded_metadata_probe import BoundedMetadataProbeService

    store._metadata_probe_service = BoundedMetadataProbeService(
        worker_name="BtApiStoreReadOnlyMetadataProbe"
    )
    store._data_feeds: list = []
    store._tick_consumers: Dict[str, Any] = {}
    store._latest_tick_cache = StoreLatestTickCache(
        snapshot_tick=_snapshot_tick,
        aliases_for=_contract_metadata_aliases,
    )
    store._broker = None
    # The Store owns Backtrader's bounded completed-bar handoff. SDK
    # subscriptions and their tick/orderbook queues remain SDK-owned.
    store._live_bar_queue = StoreLiveBarQueue(
        store._live_bar_queue_size,
        on_evicted=store._record_live_bar_queue_eviction,
        on_stale=store._project_live_bar_queue_stale,
        on_enqueued=store._record_live_bar_enqueued,
    )
    store._subscribed_datanames: set = set()
    store._successful_connect_count = 0
    if store._gateway_mode:
        from .gateway_config import compose_gateway_contract_metadata

        store.contract_metadata = compose_gateway_contract_metadata(
            store._gateway_strategy_config, store._config.get("contracts"),
            contract_metadata, BtApiStoreError,
        )
    else:
        store.contract_metadata = {
            str(key): dict(value or {}) for key, value in (contract_metadata or {}).items()
        }
    store._contract_metadata_cache = StoreContractMetadataCache(
        mapping_getter=lambda: store.contract_metadata,
    )
    store.session_id = (
        f"{store.provider}-"
        f"{_dt.datetime.now(_dt.timezone.utc).strftime('%Y%m%d%H%M%S')}-"
        f"{uuid.uuid4().hex[:8]}"
    )

    store._execution_coordinator = SdkExecutionCoordinator(
        invoke_command=store._invoke_sdk_command,
        invoke_account_risk=store._invoke_account_risk_command,
        set_accept_openings=lambda enabled: store._command_runtime.set_accept_openings(
            enabled
        ),
        set_last_error=lambda code: store._command_runtime.set_last_error(code),
        clear_account_risk_refresh=store._clear_account_risk_refresh_pending,
        update_correlation_state=store._update_sdk_correlation_state,
        force_market_data_only=lambda reason: store._force_sdk_market_data_only(
            reason, clear_authorization=False
        ),
        exception_code=store._safe_exception_code,
        redact_runtime_value=store.redact_runtime_value,
        observe_execution_error=store._observe_sdk_execution_error,
    )

    store._command_runtime = SdkCommandRuntime(
        queue_capacity=store._command_queue_size,
        reserved_capacity=store._command_reserved_capacity,
        completion_capacity=update_queue_size,
        drop_record_limit=max(int(sdk_options.get("command_drop_record_limit", 256)), 1),
        shutdown_timeout=store._command_shutdown_timeout,
        worker_name=f"BtApiStoreCommand-{store.session_id}",
        priorities=_COMMAND_PRIORITY,
        make_unsent_completion=store._unsent_command_completion,
        on_command_drop=store._execution_coordinator.on_command_drop,
        on_admission_rejected=store._execution_coordinator.on_admission_rejected,
        prepare_update=store.redact_runtime_value,
        on_completion_drop=store._execution_coordinator.on_completion_drop,
        signal_update=store._signal_live_bar_event,
        worker_error=lambda exc: store._safe_exception_code(
            exc, type(exc).__name__
        ),
        on_worker_failure=store._on_sdk_command_worker_failure,
        is_execution_unknown=lambda update: update.get("execution_unknown") is True,
        on_execution_unknown=store._execution_coordinator.on_execution_unknown,
    )

    from bt_api_py.funding_refresh import FundingRefreshController

    store._funding_refresh = FundingRefreshController(
        read_snapshot=store._read_funding_snapshot_from_api,
        cache_key=store._funding_cache_key,
        api_getter=lambda: store._api,
        ensure_api_ready=store._ensure_api_ready,
        can_queue_refresh=lambda: store._started and store._connected,
        session_active=lambda: store._started or store._connected,
        typed_snapshot_required=lambda: store._sdk_mode,
        max_age_seconds=funding_max_age,
        refresh_interval_seconds=funding_refresh_interval,
        shutdown_timeout=store._command_shutdown_timeout,
        error_code=store._safe_exception_code,
        observe_error=store._observe_funding_refresh_error,
        validate_snapshot=store._validate_funding_snapshot_contract,
        on_stale_worker_restart=store._close_stale_api_after_funding_timeout,
        worker_name=f"BtApiStoreFunding-{store.session_id}",
        error_factory=BtApiStoreError,
        cache_source="btapistore_cache",
        inactive_status="store_not_running",
    )
    store._history_cache.seed(historical_bars)
    store._seed_live_bar_queue(live_bars)

    if autostart:
        store.start()
