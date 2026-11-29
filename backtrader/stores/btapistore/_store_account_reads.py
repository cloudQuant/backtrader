"""Store workflow functions extracted from the retired monolith."""

from __future__ import annotations

import datetime as _dt
import math
import time
from collections.abc import Mapping
from copy import deepcopy
from typing import Any, Dict, List

from ._store_helpers import (
    BtApiMissingDependencyError,
    BtApiStoreError,
    _UTC,
    _contract_metadata_aliases,

    _project_account_balance_snapshot,
    _project_sdk_account_push_values,
    _project_store_account_positions,
    _project_venue_balance_snapshot,
    _require_single_balance_currency,




)

def get_cash(store) -> float:
    """Return cached available cash."""
    store.get_balance()
    return store._cash

def get_value(store) -> float:
    """Return cached account value."""
    store.get_balance()
    return store._value

def supports_position_mode(store, mode: str) -> bool:
    """Return whether this Store can represent the requested local position mode.

    This is a Backtrader ledger capability check.  The remote account's
    actual mode is queried separately through :meth:`get_account_config`;
    callers must validate that result before submitting live or demo orders.
    """
    mode = str(mode or "net").strip().lower()
    if store._service_read_only:
        supports = getattr(store._api, "supports_position_mode", None)
        return bool(callable(supports) and supports(mode))
    if mode != "dual_side":
        return True

    # Local SDK-backed projection can represent explicit long/short legs.
    # The routed account's configured mode remains a separate SDK fact.
    return store._sdk_mode

def _clear_sdk_balance_snapshot(store) -> None:
    """Revoke query-port and snapshot identities for the old SDK session."""
    store._sdk_account_read_adapter.clear()

def _sdk_balance_snapshot_for_route(store, api, route, *, force):
    """Read one full-scope balance snapshot from one exact retained port."""
    return store._sdk_account_read_adapter.snapshot_for_route(
        api,
        route,
        force=force,
        cache_ttl=store._account_cache_ttl,
    )

def _project_sdk_venue_balance_snapshot(store, route, snapshot):
    """Project one verified neutral snapshot without combining accounts."""
    return _project_venue_balance_snapshot(
        route,
        snapshot,
        error_type=BtApiStoreError,
        missing_dependency_error_type=BtApiMissingDependencyError,
    )

def get_balance(store, force: bool = False, raise_errors: bool = False):
    """Refresh cached provider-available cash and reported account equity.

    The unified SDK path uses ``AccountValuation.available_cash`` for the
    Backtrader cash value and ``AccountValuation.equity`` for value. The
    cash amount does not imply settlement, transferability, or withdrawal
    availability.
    """
    if store._gateway_mode:
        raise BtApiStoreError("GATEWAY_STRATEGY_BALANCE_UNAVAILABLE")
    if store._service_read_only:
        with store._sdk_api_activity() as admitted:
            if not admitted:
                raise BtApiStoreError(
                    "store_sdk_lifecycle_transition_in_progress"
                )
            api = store._ensure_api_ready()
            balance = api.get_balance()
            if type(balance) is not dict or set(balance) != {"cash", "value"}:
                raise BtApiStoreError("read-only service valuation contract is invalid")
            cash = balance["cash"]
            value = balance["value"]
            if (
                type(cash) is not float
                or type(value) is not float
                or not math.isfinite(cash)
                or not math.isfinite(value)
            ):
                raise BtApiStoreError("read-only service valuation is incomplete")
            store._cash = cash
            store._value = value
            store._last_balance_refresh = time.monotonic()
            return {"cash": store._cash, "value": store._value}
    if store._sdk_mode:
        with store._sdk_api_activity() as admitted:
            if not admitted:
                raise BtApiStoreError(
                    "store_sdk_lifecycle_transition_in_progress"
                )
            api = store._ensure_api_ready()
            try:
                live_names = store._facade_exchange_names(api)
                configured_names = list(store._sdk_exchanges)
                route = store._sdk_account_read_adapter.single_configured_route(
                    live_names, configured_names
                )
                snapshot = store._sdk_balance_snapshot_for_route(
                    api, route, force=force
                )
            except BtApiStoreError:
                raise
            except Exception as exc:
                store.sanitize_exception(exc)
                error = BtApiStoreError("SDK account balance snapshot is unavailable")
                error.code = "account_balance_snapshot_unavailable"
                raise error from None

            # Keep this guard before the lazy SDK type import to preserve the
            # established failure order for ambiguous account snapshots. The
            # standalone projector repeats the same checks defensively.
            _require_single_balance_currency(snapshot, error_type=BtApiStoreError)
            try:
                from bt_api_py.account_balance_contracts import AccountValuation
            except ImportError as exc:
                raise BtApiMissingDependencyError(
                    "bt_api_py.account_balance_contracts.AccountValuation is required"
                ) from exc
            projected = _project_account_balance_snapshot(
                snapshot,
                account_valuation_type=AccountValuation,
                error_type=BtApiStoreError,
            )
            store._cash = projected["cash"]
            store._value = projected["value"]
            store._last_balance_refresh = time.monotonic()
            return {"cash": store._cash, "value": store._value}
    error = BtApiStoreError(
        "cash and value require the unified typed account valuation facade"
    )
    error.code = "legacy_account_valuation_unavailable"
    raise error

def getcash(store) -> float:
    """Get current cash balance."""
    store.get_balance()
    return store._cash

def getvalue(store, datas=None) -> float:
    """Get total portfolio value."""
    store.get_balance()
    return store._value

def _sdk_position_query_timeout(store) -> float:
    """Per-route bound for one SDK position read (``account_position_query_timeout``).

    Defaults to 5 seconds. CTP's position query depends on the throttled
    instrument catalog (about one request per second) and needs longer.
    """
    value = {**store._config, **store._api_kwargs}.get("account_position_query_timeout", 5.0)
    if type(value) not in (int, float) or not 0 < value <= 120:
        raise BtApiStoreError("account_position_query_timeout must be in (0, 120] seconds")
    return float(value)

def get_positions(
    store,
    force: bool = False,
    raise_errors: bool = False,
) -> List[Dict[str, Any]]:
    """Return positions from the selected read path without fabricating freshness."""
    if store._gateway_mode:
        raise BtApiStoreError("GATEWAY_STRATEGY_POSITIONS_UNAVAILABLE")
    if store._service_read_only:
        with store._sdk_api_activity() as admitted:
            if not admitted:
                raise BtApiStoreError(
                    "store_sdk_lifecycle_transition_in_progress"
                )
            api = store._ensure_api_ready()
            positions = api.get_positions()
            if type(positions) is not list or any(
                not isinstance(row, Mapping) for row in positions
            ):
                raise BtApiStoreError("read-only service positions are incomplete")
            store._positions_cache = [dict(row) for row in positions]
            store._last_positions_refresh = time.monotonic()
            return deepcopy(store._positions_cache)
    if store._sdk_mode:
        # SDK position reads are always obtained from and revalidated
        # against a fresh, complete account snapshot. The legacy Store
        # cache is not evidence that a new account snapshot was read.
        with store._sdk_api_activity() as admitted:
            if not admitted:
                raise BtApiStoreError(
                    "store_sdk_lifecycle_transition_in_progress"
                )
            return store._get_sdk_account_positions()
    raise BtApiStoreError("position reads require the unified SDK or read-only service facade")

def _get_sdk_account_positions(store) -> List[Dict[str, Any]]:
    """Read and project independent current snapshots for configured routes."""
    return _project_store_account_positions(
        store,
        error_type=BtApiStoreError,
        missing_dependency_error_type=BtApiMissingDependencyError,
        contract_metadata_aliases=_contract_metadata_aliases,
    )

def getpositions(store) -> List[Dict[str, Any]]:
    """Alias for get_positions()."""
    return store.get_positions()

def subscribe_account_positions(store, account_ref, *, baseline_interval_seconds=10.0):
    """Observe ``account_ref``'s position snapshots and subsequent pushes.

    A baseline is attempted at subscription and later refreshed according
    to ``baseline_interval_seconds`` and interruption state. Without a
    provider-verified snapshot/stream watermark, a report cannot prove an
    atomic cut or authorize reconciliation solely from its completeness
    flag. The returned subscription exposes an ``AccountPositionReport``.
    """

    from ._account_position_subscription import StoreAccountPositionSubscription

    current = store._account_position_subscription
    if current is not None:
        if current.account_ref != account_ref:
            raise ValueError("this store already subscribes another account's positions")
        return current
    subscription = StoreAccountPositionSubscription(
        store, account_ref, baseline_interval_seconds=baseline_interval_seconds
    )
    # Install the listener before the first read: pushes during a verified
    # cut's snapshot read are buffered and replayed by the SDK bootstrap.
    store._account_position_subscription = subscription
    subscription.start()
    return subscription

def position_stream_cut_capability(store, account_ref):
    """``(capability, reason)``: the provider's declared query/push cut, if any.

    Resolution and the per-provider missing facts belong to the SDK
    (``bt_api_py.position_stream_bootstrap.resolve_position_stream_cut``).
    """

    try:
        from bt_api_py.position_stream_bootstrap import resolve_position_stream_cut
    except ImportError:
        return None, "SDK_CUT_CONTRACT_UNAVAILABLE"
    return resolve_position_stream_cut(store._api, store.provider)

def account_session_snapshot(store, exchange_name: str):
    """Return an SDK-typed account/session observation for one explicit route.

    Connection, authentication, trading readiness, and settlement status
    are observations; none grants write authority.
    """
    try:
        from bt_api_py.facade_protocol import (
            AccountSessionSnapshot,
            AccountSessionWorkflowFacade,
        )
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py account-session workflow contracts are required"
        ) from exc

    with store._sdk_api_activity() as admitted:
        if not admitted:
            raise BtApiStoreError(
                "store_sdk_lifecycle_transition_in_progress"
            )
        api = store._ensure_api_ready()
        if not store._sdk_mode or store._service_read_only:
            raise BtApiStoreError(
                "account-session capabilities require the unified SDK facade"
            )
        selected = store._resolve_sdk_route_name(api, exchange_name)
        if not isinstance(api, AccountSessionWorkflowFacade):
            raise BtApiStoreError(
                "SDK facade does not expose AccountSessionWorkflowFacade"
            )
        snapshot = api.account_session_snapshot(selected)
        if type(snapshot) is not AccountSessionSnapshot:
            raise BtApiStoreError(
                "SDK account-session workflow returned an invalid snapshot"
            )
        return snapshot

def account_preflight(store, request):
    """Return request-bound neutral readiness evidence from the SDK.

    The SDK workflow owns receipt, lease, and route-currentness checks.
    Readiness never substitutes for execution authorization.
    """
    try:
        from bt_api_py.facade_protocol import (
            AccountPreflightRequest,
            AccountPreflightSnapshot,
            AccountSessionWorkflowFacade,
        )
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py.facade_protocol AccountPreflightRequest is required"
        ) from exc
    if type(request) is not AccountPreflightRequest:
        raise TypeError("request must be an exact AccountPreflightRequest")
    with store._sdk_api_activity() as admitted:
        if not admitted:
            raise BtApiStoreError(
                "store_sdk_lifecycle_transition_in_progress"
            )
        api = store._ensure_api_ready()
        if not store._sdk_mode or store._service_read_only:
            raise BtApiStoreError(
                "account-session capabilities require the unified SDK facade"
            )
        selected = store._resolve_sdk_route_name(api, request.exchange_name)
        if request.exchange_name != selected:
            raise BtApiStoreError("account preflight route does not match the selected SDK route")
        if not isinstance(api, AccountSessionWorkflowFacade):
            raise BtApiStoreError(
                "SDK facade does not expose AccountSessionWorkflowFacade"
            )
        snapshot = api.account_preflight(request)
        if type(snapshot) is not AccountPreflightSnapshot:
            raise BtApiStoreError("SDK account-session workflow returned an invalid preflight")
        return snapshot

def verify_account_settlement(store, exchange_name: str, *, deadline):
    """Perform an SDK-owned active, read-only settlement server readback."""
    try:
        from bt_api_py.facade_protocol import (
            AccountSessionWorkflowFacade,
            SettlementVerificationReceipt,
        )
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py account-session workflow contracts are required"
        ) from exc

    if (
        type(deadline) is not _dt.datetime
        or deadline.tzinfo is None
        or deadline.utcoffset() != _dt.timedelta(0)
    ):
        raise ValueError("deadline must be a timezone-aware UTC datetime")
    if deadline <= _dt.datetime.now(_UTC):
        raise ValueError("deadline must be in the future")
    with store._sdk_api_activity() as admitted:
        if not admitted:
            raise BtApiStoreError(
                "store_sdk_lifecycle_transition_in_progress"
            )
        api = store._ensure_api_ready()
        if not store._sdk_mode or store._service_read_only:
            raise BtApiStoreError(
                "account-session capabilities require the unified SDK facade"
            )
        selected = store._resolve_sdk_route_name(api, exchange_name)
        if not isinstance(api, AccountSessionWorkflowFacade):
            raise BtApiStoreError(
                "SDK facade does not expose AccountSessionWorkflowFacade"
            )
        receipt = api.verify_account_settlement(selected, deadline=deadline)
        if type(receipt) is not SettlementVerificationReceipt:
            raise BtApiStoreError(
                "SDK account-session workflow returned an invalid settlement receipt"
            )
        return receipt

def confirm_account_settlement(store, request):
    """Attempt one separately authorized settlement confirmation.

    The SDK owns the one-shot claim, command, and readback workflow. This
    Store passes through its injected authorization unchanged and never
    derives authority from a preflight, route, mode, or order token.
    """
    try:
        from bt_api_py.facade_protocol import (
            SettlementConfirmationOutcome,
            SettlementConfirmationRequest,
            SettlementConfirmationWorkflowFacade,
        )
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py.facade_protocol settlement confirmation workflow is required"
        ) from exc
    if type(request) is not SettlementConfirmationRequest:
        raise TypeError("request must be an exact SettlementConfirmationRequest")
    authorization = store._settlement_authorization
    if authorization is None:
        raise BtApiStoreError("SDK settlement confirmation authorization is unavailable")
    api = store._ensure_api_ready()
    if not store._sdk_mode or store._service_read_only:
        raise BtApiStoreError("settlement confirmation requires the unified SDK facade")
    selected = store._resolve_sdk_route_name(api, request.exchange_name)
    if request.exchange_name != selected:
        raise BtApiStoreError("settlement confirmation route does not match the SDK route")
    if not isinstance(api, SettlementConfirmationWorkflowFacade):
        raise BtApiStoreError(
            "SDK facade does not expose SettlementConfirmationWorkflowFacade"
        )
    confirm_once = getattr(api, "confirm_settlement_once", None)
    if not callable(confirm_once):
        raise BtApiStoreError("SDK facade lacks optional confirm_settlement_once() capability")
    try:
        outcome = confirm_once(
            selected,
            request,
            authorization=authorization,
        )
    except Exception:
        raise BtApiStoreError("SDK settlement confirmation claim was rejected") from None
    if (
        type(outcome) is not SettlementConfirmationOutcome
        or outcome.receipt.request is not request
    ):
        raise BtApiStoreError("SDK settlement confirmation projection is invalid")
    return outcome

def get_venue_balances(store, force: bool = False):
    """Return verified balances and valuation separately for each route."""
    if store._sdk_mode:
        with store._sdk_api_activity() as admitted:
            if not admitted:
                raise BtApiStoreError(
                    "store_sdk_lifecycle_transition_in_progress"
                )
            api = store._ensure_api_ready()
            routes = tuple(store._sdk_exchanges)
            try:
                live_names = store._facade_exchange_names(api)
                snapshots = store._sdk_account_read_adapter.snapshots_for_live_routes(
                    api,
                    routes,
                    live_names,
                    force=force,
                    cache_ttl=store._account_cache_ttl,
                )
                balances = {
                    route: store._project_sdk_venue_balance_snapshot(
                        route, snapshots[route]
                    )
                    for route in routes
                }
            except BtApiStoreError:
                raise
            except Exception as exc:
                store.sanitize_exception(exc)
                error = BtApiStoreError(
                    "SDK per-route account balance snapshots are unavailable"
                )
                error.code = "account_balance_snapshot_unavailable"
                raise error from None
            return deepcopy(balances)

    raise BtApiStoreError("Per-venue balances require the unified SDK snapshot interface")

def get_venue_balance(store, dataname: str, force: bool = False):
    """Return the account snapshot for the route bound to ``dataname``.

    Each SDK route is independently read and lease-validated; rows and any
    valuation remain scoped to that route and are never cross-aggregated.
    """
    if store._sdk_mode:
        with store._sdk_api_activity() as admitted:
            if not admitted:
                raise BtApiStoreError(
                    "store_sdk_lifecycle_transition_in_progress"
                )
            api = store._ensure_api_ready()
            venue = store._sdk_exchange(dataname)
            route = store._resolve_sdk_route_name(api, venue)
            snapshot = store._sdk_balance_snapshot_for_route(
                api,
                route,
                force=force,
            )
            return deepcopy(
                store._project_sdk_venue_balance_snapshot(route, snapshot)
            )

    raise BtApiStoreError("Per-venue balances require the unified SDK snapshot interface")

def get_cached_venue_balance(store, dataname: str):
    """Return a previously hydrated venue balance without transport I/O."""
    if store._sdk_mode:
        # The generic SDK lease verifier may perform provider I/O (for
        # example, authenticated identity readback). Without a separate
        # SDK contract that guarantees local-only currentness validation,
        # this Store cannot promise that a cache-only getter stays offline.
        error = BtApiStoreError(
            "SDK cached venue balance cannot be validated without transport"
        )
        error.code = "account_balance_snapshot_unavailable"
        raise error

    venue = store._sdk_routes.get(dataname)
    if venue not in store._venue_balance_cache:
        raise BtApiStoreError(f"No cached account balance is available for venue {venue!r}")
    return deepcopy(store._venue_balance_cache[venue])

def _sdk_exchange(store, dataname):
    """Resolve a Backtrader feed binding to an SDK exchange name."""
    venue = store._sdk_routes.get(str(dataname))
    if venue is None and len(store._sdk_exchanges) == 1:
        venue = next(iter(store._sdk_exchanges))
    if venue not in store._sdk_exchanges:
        raise BtApiStoreError("A symbol_routes entry is required for this feed")
    return venue

def _sdk_account_id(store, venue, supplied=None):
    """Resolve the explicitly configured neutral account request label."""
    from bt_api_py.account_request_labels import (
        AccountRequestLabelError,
        validate_supplied_account_request_label,
    )

    account_id = store._configured_sdk_account_id(venue)
    try:
        return validate_supplied_account_request_label(account_id, supplied)
    except AccountRequestLabelError:
        raise BtApiStoreError(
            "The requested account_id differs from explicit SDK execution config"
        ) from None

def _configured_sdk_account_id(store, venue):
    """Return only an explicitly configured neutral account request label."""
    from bt_api_py.account_request_labels import (
        AccountRequestLabelError,
        configured_account_request_label,
    )

    configured = store._sdk_execution_config_value("account_ids")
    try:
        return configured_account_request_label(configured, venue)
    except AccountRequestLabelError as exc:
        if exc.code == "account_labels_missing":
            raise BtApiStoreError(
                "correlated order writes require explicit account_ids configuration"
            ) from None
        raise BtApiStoreError(
            "correlated order writes require an explicit account_ids entry for the exchange"
        ) from None

def get_symbol_routes(store) -> Dict[str, str]:
    """Return a copy of the framework symbol-to-SDK venue bindings."""
    return dict(store._sdk_routes)

def _apply_sdk_account_push(store, venue, event):
    """Refresh cached venue cash/value from a partial WSS account push.

    Single-denomination pushes carry top-level ``cash``/``value`` and may
    replace the stale REST snapshot for this venue only; multi-coin pushes
    stay audit-only. Local order/position accounting is never touched.
    """
    projected = _project_sdk_account_push_values(event)
    if projected is None:
        store.emit_runtime_event("venue_account_update", venue=venue)
        return
    cash, value = projected
    cache = dict(store._venue_balance_cache.get(venue) or {})
    cache.update(cash=cash, value=value)
    store._venue_balance_cache[venue] = cache
    store.emit_runtime_event("venue_account_update", venue=venue)
