"""Store workflow functions extracted from the retired monolith."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from copy import deepcopy
from decimal import Decimal, InvalidOperation
from typing import Any, Dict, Optional, Tuple

from ._contract_metadata import bounded_metadata_probe_shutdown_proven
from ._store_helpers import (
    BtApiMissingDependencyError,
    BtApiStoreError,
    _contract_mapping,
    _contract_metadata_aliases,
    _run_store_metadata_probe,
    _safe_log,
    _sdk_cross_venue_contracts,
    configure_bounded_metadata_probe_sdk_market_data_only,
    verify_bounded_metadata_probe_sdk_market_data_only,
)


def _bounded_metadata_probe_shutdown_proven(health: Any) -> bool:
    """Return whether a one-shot probe has no live Store work left behind."""
    return bounded_metadata_probe_shutdown_proven(health)


def _configure_bounded_metadata_probe_sdk_market_data_only(store) -> None:
    """Require the SDK assembly to apply the probe's zero-write settings."""
    return configure_bounded_metadata_probe_sdk_market_data_only(
        store,
        error_type=BtApiStoreError,
        safe_log=_safe_log,
    )


def _verify_bounded_metadata_probe_sdk_market_data_only(store) -> None:
    """Require public SDK state after every probe lifecycle transition."""
    return verify_bounded_metadata_probe_sdk_market_data_only(
        store,
        error_type=BtApiStoreError,
        missing_dependency_error_type=BtApiMissingDependencyError,
        safe_log=_safe_log,
    )


def run_bounded_read_only_metadata_probe(
    store,
    *,
    datanames: Sequence[str],
    timeout_seconds: float,
) -> Dict[str, Any]:
    """Delegate Store-bound metadata probing to the lifecycle bridge."""
    return _run_store_metadata_probe(
        store,
        datanames=datanames,
        timeout_seconds=timeout_seconds,
        error_type=BtApiStoreError,
        safe_log=_safe_log,
    )


def get_contract_metadata(store, dataname: Optional[str] = None):
    """Return configured or SDK-normalized metadata; missing SDK contracts fail closed."""
    if dataname is None:
        return store._contract_metadata_cache.snapshot_all()

    from bt_api_py.instrument_metadata_aliases import find_alias_match

    aliases = _contract_metadata_aliases(dataname)
    metadata = store.contract_metadata
    alias_fn = _contract_metadata_aliases
    found, value = store._contract_metadata_cache.lookup(
        dataname,
        metadata=metadata,
        aliases=aliases,
        alias_fn=alias_fn,
        find_alias_match=find_alias_match,
    )
    if found:
        return value

    if not store._sdk_mode:
        raise BtApiStoreError("provider-neutral InstrumentSpec contract unavailable")
    return store.get_symbol_info(str(dataname))


def get_instrument_spec(store, dataname: str):
    """Return typed SDK instrument rules as a Backtrader-compatible mapping."""
    api = store._ensure_api_ready()
    if store._service_read_only:
        return store.get_contract_metadata(dataname)
    if not store._sdk_mode or not callable(getattr(api, "get_instrument_spec", None)):
        raise BtApiStoreError("The configured SDK facade has no typed InstrumentSpec contract")
    metadata = _contract_mapping(
        api.get_instrument_spec(store._sdk_exchange(dataname), dataname),
        "InstrumentSpec",
    )
    from bt_api_py.instrument_metadata_aliases import legacy_instrument_spec_fields

    legacy_instrument_spec_fields(metadata)
    store._contract_metadata_cache.store_normalized(dataname, metadata)
    return deepcopy(metadata)


def get_typed_instrument_spec(store, dataname: str):
    """Return the public SDK ``InstrumentSpec`` without compatibility aliases.

    Strategy runners that need cross-venue sizing use this method so they
    do not rebuild contract semantics from Backtrader's legacy mapping.
    """

    api = store._ensure_api_ready()
    if not store._sdk_mode or not callable(getattr(api, "get_instrument_spec", None)):
        raise BtApiStoreError("The configured provider has no typed InstrumentSpec contract")
    return api.get_instrument_spec(store._sdk_exchange(dataname), dataname)


def get_symbol_info(store, dataname: str):
    """Compatibility alias for :meth:`get_instrument_spec`."""
    return store.get_instrument_spec(dataname)


def _funding_cache_key(store, dataname: str) -> Tuple[str, str]:
    """Return the route-qualified identity used by the funding cache."""
    symbol = str(dataname)
    if store._sdk_mode:
        route = store._sdk_exchange(symbol)
    else:
        route = store._sdk_routes.get(symbol, store.provider)
    return str(route), symbol


def _read_funding_snapshot_from_api(store, api: Any, dataname: str) -> Dict[str, Any]:
    """Perform exactly one typed SDK funding read without cache policy."""
    if not store._sdk_mode or not callable(getattr(api, "get_funding_snapshot", None)):
        raise BtApiStoreError("The SDK does not expose typed funding snapshots")
    return _contract_mapping(
        api.get_funding_snapshot(store._sdk_exchange(dataname), dataname),
        "FundingSnapshot",
    )


def _observe_funding_refresh_error(store, exc: BaseException) -> None:
    """Redact a funding read failure before emitting a finite diagnostic."""
    store.sanitize_exception(exc)
    _safe_log("warning", "btapistore: funding refresh failed")


def _validate_funding_snapshot_contract(
    store, snapshot: Mapping[str, Any], now_epoch: float, key: Tuple[str, str]
) -> str:
    """Apply the SDK's typed cross-venue funding contract validation."""
    if not store._sdk_mode:
        return ""
    try:
        _, coerce_funding_snapshot, _ = _sdk_cross_venue_contracts()
        coerce_funding_snapshot(
            snapshot,
            now_epoch=Decimal(str(now_epoch)),
            expected_exchange_name=key[0],
            expected_symbol=key[1],
        )
    except (BtApiStoreError, TypeError, ValueError, InvalidOperation) as exc:
        return store._safe_exception_code(exc, "funding_snapshot_invalid")
    return ""


def _close_stale_api_after_funding_timeout(
    store,
    stale_api: Any,
    *,
    allow_store_stopping: bool = False,
    timeout: Optional[float] = None,
) -> None:
    """Close the exact owned API through the shared retained close state."""
    if not store._sdk_owned_api:
        return
    if store._last_successfully_closed_api is stale_api:
        if store._api is stale_api:
            store._api = None
            store._sdk_configured = False
        elif store._api is not None:
            raise BtApiStoreError("A different SDK API replaced the closed client")
        return
    if stale_api is not store._api:
        raise BtApiStoreError("The stale funding API is no longer the active Store API")
    store._assert_sdk_api_lanes_quiescent(stale_api, allow_store_stopping=allow_store_stopping)
    closed, close_error = store._bounded_sdk_close(
        stale_api,
        store._command_shutdown_timeout if timeout is None else timeout,
    )
    if not closed or close_error is not None:
        raise BtApiStoreError("The stale SDK client close is not verified") from None
    if store._api is not None and store._api is not stale_api:
        raise BtApiStoreError("A different SDK API replaced the stale client during close")
    store._api = None
    store._sdk_configured = False


def _read_funding_snapshot(store, dataname: str) -> Dict[str, Any]:
    """Read one mapping through the controller's serialized transport lane."""
    return store._funding_refresh.read_direct(dataname)


def request_funding_refresh(store, dataname: str, *, force: bool = False) -> Dict[str, Any]:
    """Request a coalesced asynchronous funding refresh."""
    return store._funding_refresh.request(dataname, force=force)


def enqueue_funding_refresh(store, dataname: str, *, force: bool = False) -> Dict[str, Any]:
    """Compatibility spelling for :meth:`request_funding_refresh`."""
    return store.request_funding_refresh(dataname, force=force)


def wait_for_funding_refreshes(store, timeout: Optional[float] = None) -> bool:
    """Wait boundedly for controller-owned funding reads."""
    return store._funding_refresh.wait(timeout)


def get_cached_funding_snapshot(
    store,
    dataname: str,
    *,
    max_age_seconds: Optional[float] = None,
    request_refresh: bool = True,
) -> Dict[str, Any]:
    """Return a pure-local funding cache view and optionally enqueue a read."""
    return store._funding_refresh.get_cached(
        dataname,
        max_age_seconds=max_age_seconds,
        request_refresh=request_refresh,
    )


def get_funding_refresh_health(store, dataname: Optional[str] = None) -> Dict[str, Any]:
    """Return the controller's consistent worker, cache, and health view."""
    return store._funding_refresh.get_health(dataname)


def get_funding_snapshot(store, dataname: str):
    """Synchronously read funding and preserve the historical Unix-time API."""
    return store._funding_refresh.get_snapshot(dataname)


def get_funding_rate(store, dataname: str):
    """Compatibility alias returning the normalized funding snapshot mapping."""
    return store.get_funding_snapshot(dataname)


def get_typed_funding_snapshot(store, dataname: str):
    """Read the exact SDK FundingSnapshot through the serialized lane."""
    if not store._sdk_mode:
        raise BtApiStoreError("The configured provider has no typed FundingSnapshot contract")

    def read_typed_snapshot(api, symbol):
        if not callable(getattr(api, "get_funding_snapshot", None)):
            raise BtApiStoreError("The configured provider has no typed FundingSnapshot contract")
        return api.get_funding_snapshot(store._sdk_exchange(symbol), symbol)

    return store._funding_refresh.read_direct_value(dataname, read_typed_snapshot)


def get_fee_schedule(store, dataname: str, account_id: Optional[str] = None):
    """Return account fee rates with explicit availability and freshness."""
    api = store._ensure_api_ready()
    if not store._sdk_mode or not callable(getattr(api, "get_fee_schedule", None)):
        raise BtApiStoreError("The SDK does not expose a fee schedule")
    venue = store._sdk_exchange(dataname)
    resolved_account_id = store._sdk_account_id(venue, account_id)
    return _contract_mapping(
        api.get_fee_schedule(venue, dataname, resolved_account_id),
        "FeeSchedule",
    )


def get_typed_fee_schedule(store, dataname: str, account_id: Optional[str] = None):
    """Return the public SDK account ``FeeSchedule`` without remapping it."""

    api = store._ensure_api_ready()
    venue = store._sdk_exchange(dataname) if store._sdk_mode else None
    if not store._sdk_mode or not callable(getattr(api, "get_fee_schedule", None)):
        raise BtApiStoreError("The configured provider has no typed FeeSchedule contract")
    return api.get_fee_schedule(venue, dataname, store._sdk_account_id(venue, account_id))


def get_account_config(store, dataname: str):
    """Return routed account mode and explicit trading permission."""
    api = store._ensure_api_ready()
    if not store._sdk_mode or not callable(getattr(api, "get_account_config", None)):
        raise BtApiStoreError("The SDK does not expose account configuration")
    return _contract_mapping(
        api.get_account_config(store._sdk_exchange(dataname), normalized=True),
        "account configuration",
    )


def get_environment_info(store, dataname: str):
    """Return the public SDK's credential-free routed environment proof."""
    api = store._ensure_api_ready()
    if not store._sdk_mode or not hasattr(api, "get_environment_info"):
        raise BtApiStoreError("The provider does not expose environment information")
    return dict(api.get_environment_info(store._sdk_exchange(dataname)))


def get_trading_readiness(
    store,
    dataname: str,
    quantity_native,
    *,
    margin_mode: str = "cross",
    expected_position_mode: Optional[str] = None,
    account_id: Optional[str] = None,
):
    """Return the unified typed readiness contract as a compatibility mapping."""
    api = store._ensure_api_ready()
    if not store._sdk_mode:
        raise BtApiStoreError("The SDK does not expose order readiness")
    from bt_api_py.order_readiness_composition import read_sdk_trading_readiness

    venue = store._sdk_exchange(dataname)
    return read_sdk_trading_readiness(
        api,
        venue,
        dataname,
        quantity_native,
        margin_mode=margin_mode,
        position_mode=expected_position_mode,
        resolve_account_id=lambda: store._sdk_account_id(venue, account_id),
        contract_mapping=_contract_mapping,
        error_type=BtApiStoreError,
    )


def get_order_readiness(
    store,
    dataname: str,
    quantity_native,
    *,
    margin_mode: str = "cross",
    position_mode: Optional[str] = None,
):
    """Compatibility alias for :meth:`get_trading_readiness`."""
    return store.get_trading_readiness(
        dataname,
        quantity_native,
        margin_mode=margin_mode,
        expected_position_mode=position_mode,
    )


def _resolve_sdk_route_name(store, api: Any, exchange_name: str) -> str:
    """Resolve one explicit request to the exact configured live route key."""
    if (
        type(exchange_name) is not str
        or not exchange_name
        or exchange_name != exchange_name.strip()
    ):
        raise ValueError("exchange_name must be non-empty trimmed text")
    if not store._sdk_mode or store._service_read_only:
        raise BtApiStoreError("route selection requires the unified SDK facade")
    store._assert_write_route_identity(require_live_route=True, expected_api=api)
    live_names = store._facade_exchange_names(api)
    from bt_api_py.route_identity_projection import select_exact_live_route

    return select_exact_live_route(live_names, exchange_name, error_type=BtApiStoreError)


def query_facade(store, exchange_name: str):
    """Return the SDK's neutral query facade for one exact configured route.

    The returned object implements bounded typed query/receipt/lease
    operations. Store never returns or unwraps the selected provider client.
    """
    api = store._ensure_api_ready()
    selected = store._resolve_sdk_route_name(api, exchange_name)
    try:
        from bt_api_py.query_composition import select_query_facade
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py.query_composition.select_query_facade is required"
        ) from exc
    return select_query_facade(
        api,
        selected,
        error_type=BtApiStoreError,
        missing_dependency_error_type=BtApiMissingDependencyError,
        safe_exception_code=store._safe_exception_code,
    )


def get_futures_contracts(
    store, route, exchange_id, product_id, *, environment, allow_reference=False, **limits
):
    """Delegate a bounded reference lookup to the configured SDK route.

    Each call refreshes; use the combined result for both ranks. The
    Store's existing SDK is reused without creating an account connection.
    """
    try:
        from bt_api_py.futures_contract_lookup import (
            FuturesContractLookupUnavailable,
            lookup_futures_contracts,
        )
    except ImportError as exc:
        raise BtApiMissingDependencyError("bt_api_py futures contract lookup is required") from exc
    if type(allow_reference) is not bool:
        raise TypeError("allow_reference must be bool")
    if not allow_reference:
        raise FuturesContractLookupUnavailable("FUTURES_MARKET_FRESHNESS_UNAVAILABLE")
    api = store._ensure_api_ready()
    selected = store._resolve_sdk_route_name(api, route)
    query = store.query_facade(selected)
    store._assert_write_route_identity(require_live_route=True, expected_api=api)
    calendar_port = api.futures_expected_calendar(selected)
    result = lookup_futures_contracts(
        query,
        calendar_port,
        route=selected,
        exchange_id=exchange_id,
        product_id=product_id,
        environment=environment,
        allow_reference=allow_reference,
        **limits,
    )
    store._assert_write_route_identity(require_live_route=True, expected_api=api)
    return result
