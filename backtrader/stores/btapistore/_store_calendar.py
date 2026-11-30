"""Store workflow functions extracted from the retired monolith."""

from __future__ import annotations

import datetime as _dt
import os
import re
import time
from collections.abc import Mapping
from typing import Optional

from ._store_helpers import (
    _UTC,
    BtApiMissingDependencyError,
    BtApiStoreError,
    _CalendarStatusUnavailable,
    _InstrumentStatusUnavailable,
    _safe_calendar_mixed_provenance,
    _safe_calendar_observation,
    _safe_log,
)


def _install_package_calendar_seed(store, config_file):
    """Materialize the committed in-package seed and return its store root.

    D67-01: ``root: package_seed`` is an explicit selection of the
    synthetic in-package calendar, not a daily-updated directory.  The
    runtime needs a readable published CURRENT, so the seed is installed
    into a deterministic Store runtime directory beside the explicit
    configuration file (``calendar_package_seed``) using the committed SDK
    loader/installer.  Installation is single-writer, reports UNKNOWN
    separately and never replaces a different CURRENT; any failure is a
    finite Store refusal, never a silently empty calendar.
    """
    from pathlib import Path

    try:
        config_path = Path(config_file)
        if not config_path.is_absolute() or not config_path.name:
            raise ValueError("calendar config file is not absolute")
        root = config_path.parent / "calendar_package_seed"
        root.mkdir(mode=0o700, exist_ok=True)
    except Exception:
        raise BtApiStoreError("calendar_package_seed_install_failed") from None
    try:
        from bt_api_py.trading_calendar_package_seed import (
            INSTALL_INSTALLED,
            INSTALL_NOT_COMMITTED,
            INSTALL_UNCHANGED,
            INSTALL_UNKNOWN,
            install_package_seed,
        )
        from bt_api_py.trading_calendar_store import TradingCalendarStore

        result = install_package_seed(str(root))
        if result.status == INSTALL_NOT_COMMITTED and result.reason == "STORE_NOT_INITIALIZED":
            # The installer refuses to invent store policy; initialize the
            # explicit auto policy first, then retry exactly once.
            TradingCalendarStore(root).initialize_review_policy(config_read_succeeded=True)
            result = install_package_seed(str(root))
    except BtApiStoreError:
        raise
    except Exception:
        raise BtApiStoreError("calendar_package_seed_install_failed") from None
    if result.status == INSTALL_UNKNOWN:
        raise BtApiStoreError("calendar_package_seed_unknown")
    if result.status not in (INSTALL_INSTALLED, INSTALL_UNCHANGED):
        raise BtApiStoreError("calendar_package_seed_install_failed")
    return root


def _configure_owned_facade_calendar(store, api):
    """Mirror explicit calendar routes into a Store-owned facade once.

    A borrowed facade, or one returned by a caller factory, can be shared
    with other Stores whose calendar directories differ; rewriting it
    would break their isolation, so it is never touched.  Only a facade
    this Store created itself is configured, and only after the Store
    proved the route roots.
    """
    with store._calendar_status_lock:
        roots = store._calendar_facade_route_roots
        if not roots or store._calendar_facade_attempted_api is api:
            return
        if not store._sdk_owned_api or store._sdk_custom_api_factory:
            return
        store._calendar_facade_attempted_api = api
        store._calendar_facade_configuration = "CONFIGURING"
    try:
        configure = getattr(api, "configure_trading_calendar_status", None)
        if not callable(configure):
            raise ValueError("facade calendar configuration is unavailable")
        configure(route_roots=dict(roots))
    except Exception:
        with store._calendar_status_lock:
            store._calendar_facade_configuration = "FAILED"
        _safe_log("warning", "btapistore:calendar_facade_configuration_failed")
        return
    with store._calendar_status_lock:
        store._calendar_facade_configuration = "CONFIGURED"


def trading_calendar_status(store, exchange_name: Optional[str] = None):
    """Observe local SDK calendar status for exact configured routes.

    Return ``{status, reason, routes}`` for both single and multiple routes;
    each successful value in ``routes`` is the unchanged SDK observation.
    The aggregate is ``OBSERVED`` if every route observed CURRENT,
    ``PARTIAL`` if only some did, and ``UNKNOWN`` if none did.
    Store-side failures have ``status`` and ``reason`` attributes. No route
    argument selects every configured route; an explicit argument must be
    an exact configured key. With local configuration, ``sources`` maps
    routes to ``LOCAL_CONFIG`` or ``SDK_FACADE``. Local observations are
    unauthenticated and not bound to strategy use or trading authorization.
    """
    with store._calendar_status_lock:
        configured_routes = tuple(store._sdk_exchanges)
        generation = store._calendar_status_generation
        stream_generation = store._stream_generation
        api = store._api
        local_reader = store._calendar_local_reader
        local_routes = store._calendar_local_routes
        package_seed_routes = store._calendar_package_seed_routes
        ready = (
            store._sdk_mode
            and not store._gateway_mode
            and not store._service_read_only
            and store._started
            and store._connected
            and store._sdk_configured
            and api is not None
            and not store._calendar_status_transitions
            and not store._calendar_status_stopping
        )

    routes = tuple(
        route
        for route in configured_routes
        if type(route) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", route)
    )
    invalid_routes = len(routes) != len(configured_routes)
    if exchange_name is not None:
        if type(exchange_name) is not str or exchange_name not in routes:
            return {"status": "UNKNOWN", "reason": "ROUTE_UNCONFIGURED", "routes": {}}
        routes = (exchange_name,)
        invalid_routes = False
    if not routes:
        return {
            "status": "UNKNOWN",
            "reason": "INVALID_CONFIGURED_ROUTE" if invalid_routes else "ROUTE_UNAVAILABLE",
            "routes": {},
        }

    def unavailable(reason):
        return {route: _CalendarStatusUnavailable(reason=reason) for route in routes}

    def valid_live_routes(value):
        return (
            type(value) is list
            and all(
                type(route) is str and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", route)
                for route in value
            )
            and len(set(value)) == len(value)
        )

    if not ready:
        return {
            "status": "UNKNOWN",
            "reason": "STORE_UNAVAILABLE",
            "routes": unavailable("STORE_UNAVAILABLE"),
        }
    try:
        from bt_api_py.trading_calendar_runtime_status import TradingCalendarStatus

        list_routes = getattr(api, "list_exchanges", None)
        if local_reader is not None and all(route in local_routes for route in routes):
            reader = None
        else:
            try:
                reader = getattr(api, "trading_calendar_status", None)
            except Exception:
                if local_reader is None:
                    raise
                reader = None
        if not callable(list_routes) or (local_reader is None and not callable(reader)):
            return {
                "status": "UNKNOWN",
                "reason": "CAPABILITY_UNAVAILABLE",
                "routes": unavailable("CAPABILITY_UNAVAILABLE"),
            }
        live_routes = list_routes()
        if not valid_live_routes(live_routes):
            raise ValueError("invalid route projection")
    except Exception:
        return {
            "status": "UNKNOWN",
            "reason": "ROUTE_UNAVAILABLE",
            "routes": unavailable("ROUTE_UNAVAILABLE"),
        }

    observations = {}
    sources = {}
    observed_count = 0
    for route in routes:
        is_local = local_reader is not None and route in local_routes
        if local_reader is not None:
            sources[route] = (
                "LOCAL_CONFIG_PACKAGE_SEED"
                if route in package_seed_routes
                else "LOCAL_CONFIG" if is_local else "SDK_FACADE"
            )
        if route not in live_routes:
            observations[route] = _CalendarStatusUnavailable(reason="ROUTE_UNAVAILABLE")
            continue
        try:
            selected_reader = local_reader.status if is_local else reader
            if not callable(selected_reader):
                observations[route] = _CalendarStatusUnavailable(reason="CAPABILITY_UNAVAILABLE")
                continue
            value = selected_reader(route)
            if not _safe_calendar_observation(value, TradingCalendarStatus):
                raise ValueError("invalid status")
            observations[route] = value
            if value.status == "OBSERVED_UNAUTHENTICATED":
                observed_count += 1
        except Exception:
            observations[route] = _CalendarStatusUnavailable(reason="READ_UNAVAILABLE")

    try:
        list_routes_after = getattr(api, "list_exchanges", None)
        if not callable(list_routes_after):
            raise ValueError("route projection unavailable")
        live_routes_after = list_routes_after()
        if not valid_live_routes(live_routes_after) or set(live_routes_after) != set(live_routes):
            raise ValueError("route projection changed")
    except Exception:
        return {
            "status": "UNKNOWN",
            "reason": "ROUTE_SET_CHANGED",
            "routes": unavailable("ROUTE_SET_CHANGED"),
        }

    with store._calendar_status_lock:
        current = (
            generation == store._calendar_status_generation
            and stream_generation == store._stream_generation
            and store._api is api
            and tuple(store._sdk_exchanges) == configured_routes
            and store._started
            and store._connected
            and store._sdk_configured
            and not store._calendar_status_transitions
            and not store._calendar_status_stopping
        )
        if not current:
            return {
                "status": "UNKNOWN",
                "reason": "STORE_CHANGED",
                "routes": unavailable("STORE_CHANGED"),
            }
        if not observed_count:
            status = "UNKNOWN"
        elif invalid_routes or observed_count != len(routes):
            status = "PARTIAL"
        else:
            status = "OBSERVED"
        result = {
            "status": status,
            "reason": (
                "INVALID_CONFIGURED_ROUTE"
                if invalid_routes
                else (
                    "ROUTE_RESULTS"
                    if status == "OBSERVED"
                    else "PARTIAL_ROUTE_RESULTS" if status == "PARTIAL" else "ROUTES_UNAVAILABLE"
                )
            ),
            "routes": observations,
        }
        if local_reader is not None:
            result["sources"] = sources
        return result


def trading_calendar_range_query(
    store, route, *, venue, kind, product, contract, start_utc, end_utc, closure, policy, mode=None
):
    """Read a direct simulation range under explicit owner-closure declarations."""

    def unavailable(reason):
        return _CalendarStatusUnavailable(reason=reason)

    if mode != "SIMULATION_ONLY" or type(mode) is not str:
        return unavailable("SIMULATION_MODE_REQUIRED")
    with store._calendar_status_lock:
        routes = tuple(store._sdk_exchanges)
        generation = store._calendar_status_generation
        stream_generation = store._stream_generation
        api, local_reader, local_routes = (
            store._api,
            store._calendar_local_reader,
            store._calendar_local_routes,
        )
        ready = (
            store._sdk_mode
            and not store._gateway_mode
            and not store._service_read_only
            and store._started
            and store._connected
            and store._sdk_configured
            and api is not None
            and not store._calendar_status_transitions
            and not store._calendar_status_stopping
        )
    if route not in routes:
        return unavailable("ROUTE_UNCONFIGURED")
    if not ready:
        return unavailable("STORE_UNAVAILABLE")
    try:
        from bt_api_py.bt_api import BtApi
        from bt_api_py.trading_calendar_direct_range import TradingCalendarDirectRange
        from bt_api_py.trading_calendar_runtime_status import TradingCalendarStatusReader

        is_local = local_reader is not None and route in local_routes
        if not isinstance(api, BtApi) or (
            is_local and type(local_reader) is not TradingCalendarStatusReader
        ):
            return unavailable("CAPABILITY_UNAVAILABLE")
        reader = local_reader if is_local else api
        token = (
            reader.configuration_token()
            if is_local
            else reader.trading_calendar_configuration_token()
        )
        before = api.list_exchanges()
        if (
            type(before) is not list
            or len(before) != len(set(before))
            or any(type(item) is not str for item in before)
            or route not in before
        ):
            return unavailable("ROUTE_UNAVAILABLE")
        query = reader.query_range if is_local else reader.trading_calendar_range_query
        result = query(
            route,
            venue=venue,
            kind=kind,
            product=product,
            contract=contract,
            start_utc=start_utc,
            end_utc=end_utc,
            closure=closure,
            policy=policy,
            mode=mode,
        )
        after = api.list_exchanges()
        if type(after) is not list or len(after) != len(set(after)) or set(after) != set(before):
            return unavailable("ROUTE_SET_CHANGED")
        current = (
            reader.configuration_is_current(token)
            if is_local
            else reader.trading_calendar_configuration_is_current(token)
        )
        if current is not True:
            return unavailable("CONFIGURATION_CHANGED")
        if (
            type(result) is not TradingCalendarDirectRange
            or result.environment != "SIMULATION_ONLY"
            or result.bound != "NOT_BOUND"
            or result.account_use != "NOT_AUTHORIZED"
            or result.source_authentication != "NOT_PROVEN"
            or result.identity_authentication != "NOT_PROVEN"
            or result.publication_authentication != "NOT_PROVEN"
            or result.route_mapping != "CALLER_DECLARED_ONLY"
            or result.trading_day_transition != "NOT_PROVEN"
            or result.closure_assumption != "CALLER_DECLARED_SIMULATION_ONLY"
            or result.status not in ("UNKNOWN", "COMPLETE")
            or type(result.windows) is not tuple
            or (result.status == "UNKNOWN" and result.windows)
        ):
            return unavailable("READ_UNAVAILABLE")
    except Exception:
        return unavailable("READ_UNAVAILABLE")
    with store._calendar_status_lock:
        if not (
            generation == store._calendar_status_generation
            and stream_generation == store._stream_generation
            and store._api is api
            and tuple(store._sdk_exchanges) == routes
            and store._calendar_local_reader is local_reader
            and store._calendar_local_routes == local_routes
            and store._sdk_mode
            and not store._gateway_mode
            and not store._service_read_only
            and store._started
            and store._connected
            and store._sdk_configured
            and not store._calendar_status_transitions
            and not store._calendar_status_stopping
        ):
            return unavailable("STORE_CHANGED")
    return result


def trading_calendar_query(store, route, *, venue, kind, product, contract, trading_day, mode=None):
    """Read a CTP-format simulation calendar for one explicit configured route.

    Route selects a local root or SDK facade route; it does not authenticate
    provider identity. Results do not bind a strategy or authorize account use.
    """

    def unavailable(reason):
        return _CalendarStatusUnavailable(reason=reason)

    if type(mode) is not str or mode != "SIMULATION_ONLY":
        return unavailable("SIMULATION_MODE_REQUIRED")
    route_pattern = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"
    if (
        type(route) is not str
        or re.fullmatch(route_pattern, route) is None
        or any(
            type(value) is not str or re.fullmatch(route_pattern, value) is None
            for value in (venue, kind, product, contract)
        )
        or type(trading_day) is not _dt.date
    ):
        return unavailable("INVALID_QUERY_SCOPE")
    if store._gateway_mode:
        return store._gateway_trading_calendar_query(
            route,
            venue=venue,
            kind=kind,
            product=product,
            contract=contract,
            trading_day=trading_day,
        )
    with store._calendar_status_lock:
        configured_routes = tuple(store._sdk_exchanges)
        generation = store._calendar_status_generation
        stream_generation = store._stream_generation
        api = store._api
        local_reader = store._calendar_local_reader
        local_routes = store._calendar_local_routes
        ready = (
            store._sdk_mode
            and not store._gateway_mode
            and not store._service_read_only
            and store._started
            and store._connected
            and store._sdk_configured
            and api is not None
            and not store._calendar_status_transitions
            and not store._calendar_status_stopping
        )
    if route not in configured_routes:
        return unavailable("ROUTE_UNCONFIGURED")
    if not ready:
        return unavailable("STORE_UNAVAILABLE")

    def valid_live_routes(value):
        return (
            type(value) is list
            and all(
                type(item) is str and re.fullmatch(route_pattern, item) is not None
                for item in value
            )
            and len(set(value)) == len(value)
        )

    try:
        from zoneinfo import ZoneInfo

        from bt_api_py.bt_api import BtApi
        from bt_api_py.trading_calendar_runtime_status import (
            TradingCalendarCurrentQuery,
            TradingCalendarQueryWindow,
            TradingCalendarStatusReader,
        )

        list_routes = getattr(api, "list_exchanges", None)
        is_local = local_reader is not None and route in local_routes
        reader = (
            getattr(local_reader, "query", None)
            if is_local
            else getattr(api, "trading_calendar_query", None)
        )
        if (is_local and type(local_reader) is not TradingCalendarStatusReader) or (
            not is_local and not isinstance(api, BtApi)
        ):
            return unavailable("CAPABILITY_UNAVAILABLE")
        token_owner = local_reader if is_local else api
        token_method = getattr(
            token_owner,
            "configuration_token" if is_local else "trading_calendar_configuration_token",
            None,
        )
        token_check = getattr(
            token_owner,
            "configuration_is_current" if is_local else "trading_calendar_configuration_is_current",
            None,
        )
        if not callable(token_method) or not callable(token_check):
            return unavailable("CAPABILITY_UNAVAILABLE")
        try:
            reader_token = token_method()
        except Exception:
            return unavailable("CAPABILITY_UNAVAILABLE")
        if reader_token is None:
            return unavailable("CAPABILITY_UNAVAILABLE")
        if not callable(list_routes) or not callable(reader):
            return unavailable("CAPABILITY_UNAVAILABLE")
        live_routes = list_routes()
        if not valid_live_routes(live_routes):
            return unavailable("ROUTE_UNAVAILABLE")
    except Exception:
        return unavailable("ROUTE_UNAVAILABLE")

    value = unavailable("ROUTE_UNAVAILABLE")
    if route in live_routes:
        try:
            result = reader(
                route,
                venue=venue,
                kind=kind,
                product=product,
                contract=contract,
                trading_day=trading_day,
                mode=mode,
            )
            enums = {
                "source_authentication": "NOT_PROVEN",
                "identity_authentication": "NOT_PROVEN",
                "publication_authentication": "NOT_PROVEN",
                "route_mapping": "CALLER_DECLARED_ONLY",
                "bound": "NOT_BOUND",
                "observation": "CURRENT_NOT_PINNED",
                "trading_day_transition": "NOT_PROVEN",
                "environment": "SIMULATION_ONLY",
                "account_use": "NOT_AUTHORIZED",
                "provider": "CTP",
                "provider_selection": "EXPLICIT_CTP_ONLY_ROUTE_UNVERIFIED",
            }
            if (
                type(result) is not TradingCalendarCurrentQuery
                or any(
                    type(getattr(result, key)) is not str
                    for key in ("status", "reason", "coverage_status", "source_classification")
                )
                or any(
                    type(getattr(result, key)) is not str or getattr(result, key) != expected
                    for key, expected in enums.items()
                )
                or type(result.windows) is not tuple
                or len(result.windows) > 10000
                or type(result.source_ids) is not tuple
                or len(result.source_ids) > 1000
                or any(
                    type(item) is not str or re.fullmatch(route_pattern, item) is None
                    for item in result.source_ids
                )
                or len(set(result.source_ids)) != len(result.source_ids)
            ):
                raise ValueError("invalid query result")
            if result.status == "UNKNOWN":
                if (
                    result.reason
                    not in {
                        "SIMULATION_MODE_REQUIRED",
                        "INVALID_ROUTE",
                        "INVALID_QUERY_SCOPE",
                        "ROUTE_UNCONFIGURED",
                        "CURRENT_UNAVAILABLE",
                        "PROVIDER_UNAVAILABLE",
                        "COVERAGE_UNAVAILABLE",
                        "CALENDAR_UNAVAILABLE",
                        "SCOPE_OR_DATA_UNAVAILABLE",
                        "CONFIGURATION_CHANGED",
                    }
                    or result.windows
                    or result.source_ids
                    or result.source_classification != "UNVERIFIED"
                    or result.coverage_status != "UNKNOWN"
                    or getattr(result, "data_origin", "UNSPECIFIED") != "UNSPECIFIED"
                    or getattr(result, "simulation_provenance", None) is not None
                    or any(
                        item is not None
                        for item in (
                            result.calendar_ref,
                            result.publication_id,
                            result.content_sha256,
                            result.version_sha256,
                        )
                    )
                ):
                    raise ValueError("invalid unknown query result")
            elif result.status == "COMPLETE":
                origin = getattr(result, "data_origin", "UNSPECIFIED")
                provenance = getattr(result, "simulation_provenance", None)
                if type(origin) is not str or origin not in {
                    "UNSPECIFIED",
                    "AKSHARE_MOCK",
                    "SYNTHETIC_MOCK",
                }:
                    raise ValueError("invalid query origin")
                if "AKSHARE.simulation_unverified" in result.source_ids and (
                    origin != "AKSHARE_MOCK" or provenance is None
                ):
                    raise ValueError("missing mixed query provenance")
                if provenance is not None:
                    expected_classification = "AKSHARE_MOCK"
                    if origin != "AKSHARE_MOCK":
                        raise ValueError("invalid mixed query origin")
                elif origin == "AKSHARE_MOCK":
                    expected_classification = (
                        "DECLARED_MOCK"
                        if set(result.source_ids) == {"MOCK.simulation_only"}
                        else "UNVERIFIED"
                    )
                else:
                    expected_classification = (
                        "DECLARED_MOCK"
                        if "MOCK.simulation_only" in result.source_ids
                        else "UNVERIFIED"
                    )
                if (
                    result.reason != "EXPLICIT_DATA"
                    or result.coverage_status != "DECLARED_UNVERIFIED"
                    or result.source_classification != expected_classification
                    or not result.source_ids
                    or any(
                        type(item) is not str
                        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,127}", item) is None
                        for item in (result.calendar_ref, result.publication_id)
                    )
                    or any(
                        type(item) is not str or re.fullmatch(r"[0-9a-f]{64}", item) is None
                        for item in (result.content_sha256, result.version_sha256)
                    )
                ):
                    raise ValueError("invalid complete query result")
                previous_end = None
                for window in result.windows:
                    if (
                        type(window) is not TradingCalendarQueryWindow
                        or type(window.window_id) is not str
                        or re.fullmatch(route_pattern, window.window_id) is None
                        or type(window.phase) is not str
                        or window.phase not in {"continuous", "auction"}
                        or type(window.trading_day) is not _dt.date
                        or window.trading_day != trading_day
                        or type(window.interval_semantics) is not str
                        or window.interval_semantics != "START_INCLUSIVE_END_EXCLUSIVE"
                        or any(
                            type(item) is not _dt.datetime
                            for item in (
                                window.start_utc,
                                window.end_utc,
                                window.start_local,
                                window.end_local,
                            )
                        )
                        or window.start_utc.tzinfo is not _UTC
                        or window.end_utc.tzinfo is not _UTC
                        or type(window.start_local.tzinfo) is not ZoneInfo
                        or type(window.end_local.tzinfo) is not ZoneInfo
                        or window.start_local.tzinfo.key != "Asia/Shanghai"
                        or window.end_local.tzinfo.key != "Asia/Shanghai"
                        or window.start_local.astimezone(_UTC) != window.start_utc
                        or window.end_local.astimezone(_UTC) != window.end_utc
                        or window.start_utc >= window.end_utc
                        or (previous_end is not None and window.start_utc < previous_end)
                    ):
                        raise ValueError("invalid query window")
                    previous_end = window.end_utc
                if provenance is not None and not _safe_calendar_mixed_provenance(
                    result, venue, kind, product, contract, trading_day
                ):
                    raise ValueError("invalid mixed query provenance")
            else:
                raise ValueError("invalid query status")
            value = result
        except Exception:
            value = unavailable("READ_UNAVAILABLE")

    try:
        list_routes_after = getattr(api, "list_exchanges", None)
        live_routes_after = list_routes_after() if callable(list_routes_after) else None
        if not valid_live_routes(live_routes_after) or set(live_routes_after) != set(live_routes):
            return unavailable("ROUTE_SET_CHANGED")
    except Exception:
        return unavailable("ROUTE_SET_CHANGED")
    try:
        token_current = token_check(reader_token)
    except Exception:
        return unavailable("CAPABILITY_UNAVAILABLE")
    if token_current is False:
        return unavailable("CONFIGURATION_CHANGED")
    if token_current is not True:
        return unavailable("CAPABILITY_UNAVAILABLE")
    with store._calendar_status_lock:
        if not (
            generation == store._calendar_status_generation
            and stream_generation == store._stream_generation
            and store._api is api
            and tuple(store._sdk_exchanges) == configured_routes
            and store._calendar_local_reader is local_reader
            and store._calendar_local_routes == local_routes
            and store._sdk_mode
            and not store._gateway_mode
            and not store._service_read_only
            and store._started
            and store._connected
            and store._sdk_configured
            and not store._calendar_status_transitions
            and not store._calendar_status_stopping
        ):
            return unavailable("STORE_CHANGED")
        return value


def _gateway_trading_calendar_query(store, route, *, venue, kind, product, contract, trading_day):
    """Read one SDK-owned Gateway observation; never open local CURRENT."""

    def unavailable(reason):
        return _CalendarStatusUnavailable(reason=reason)

    with store._calendar_status_lock:
        api = store._api
        config = store._gateway_strategy_config
        run_lock = store._gateway_run_lock
        generation = store._gateway_session_generation
        status_generation = store._calendar_status_generation
        stream_generation = store._stream_generation
        routes = tuple(store._sdk_exchanges)
        ready = (
            store._gateway_mode
            and not store._service_read_only
            and store._started
            and store._connected
            and not store._gateway_closed
            and store._gateway_pid == os.getpid()
            and api is not None
            and run_lock is not None
            and run_lock.held
            and not store._calendar_status_transitions
            and not store._calendar_status_stopping
        )
    if route not in routes:
        return unavailable("ROUTE_UNCONFIGURED")
    if not ready:
        return unavailable("STORE_UNAVAILABLE")
    try:
        from bt_api_py.gateway_api import GatewayBtApi
        from bt_api_py.gateway_strategy_calendar import GatewayCalendarQueryResult

        settings = None if config is None else config.calendar_settings
        if type(api) is not GatewayBtApi or settings is None:
            return unavailable("CAPABILITY_UNAVAILABLE")
        if config.calendar_settings != settings or not store.is_connected:
            return unavailable("STORE_UNAVAILABLE")
        result = api.trading_calendar_query(
            route,
            route=route,
            venue=venue,
            kind=kind,
            product=product,
            contract=contract,
            trading_day=trading_day.isoformat(),
            timeout_seconds=5.0,
        )
        if type(result) is not GatewayCalendarQueryResult:
            raise ValueError("invalid Gateway calendar result")

        def plain(value):
            if isinstance(value, Mapping):
                return {key: plain(item) for key, item in value.items()}
            if type(value) is tuple:
                return [plain(item) for item in value]
            return value

        wire = {key: plain(getattr(result, key)) for key in result.__dataclass_fields__}
        checked = GatewayCalendarQueryResult.from_wire(wire)
        expected = {
            "mode": "SIMULATION_ONLY",
            "route": route,
            "venue": venue,
            "kind": kind,
            "product": product,
            "contract": contract,
            "trading_day": trading_day.isoformat(),
        }
        if checked != result or dict(result.scope) != expected:
            raise ValueError("Gateway calendar scope changed")
        if config.calendar_settings != settings or not store.is_connected:
            return unavailable("STORE_CHANGED")
    except Exception:
        return unavailable("READ_UNAVAILABLE")
    with store._calendar_status_lock:
        if not (
            store._gateway_mode
            and not store._service_read_only
            and store._api is api
            and store._gateway_strategy_config is config
            and store._gateway_run_lock is run_lock
            and run_lock.held
            and store._gateway_pid == os.getpid()
            and not store._gateway_closed
            and store._gateway_session_generation == generation
            and store._calendar_status_generation == status_generation
            and store._stream_generation == stream_generation
            and tuple(store._sdk_exchanges) == routes
            and store._started
            and store._connected
            and not store._calendar_status_transitions
            and not store._calendar_status_stopping
        ):
            return unavailable("STORE_CHANGED")
        return result


def trading_calendar_windows(
    store, route, *, venue, kind, product, contract, start_utc, end_utc, mode=None
):
    """Read one explicitly enabled Gateway simulation range, with no local fallback."""

    def unavailable(reason):
        return _CalendarStatusUnavailable(reason=reason)

    if type(mode) is not str or mode != "SIMULATION_ONLY":
        return unavailable("SIMULATION_MODE_REQUIRED")
    pattern = r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}"
    if any(
        type(value) is not str or re.fullmatch(pattern, value) is None
        for value in (route, venue, kind, product, contract)
    ):
        return unavailable("INVALID_QUERY_SCOPE")
    if (
        type(start_utc) is not _dt.datetime
        or type(end_utc) is not _dt.datetime
        or start_utc.tzinfo is None
        or end_utc.tzinfo is None
        or start_utc.utcoffset() is None
        or end_utc.utcoffset() is None
    ):
        return unavailable("INVALID_QUERY_RANGE")
    start_utc, end_utc = start_utc.astimezone(_UTC), end_utc.astimezone(_UTC)
    if not start_utc < end_utc or end_utc - start_utc > _dt.timedelta(days=366):
        return unavailable("INVALID_QUERY_RANGE")
    with store._calendar_status_lock:
        api, config, run_lock = store._api, store._gateway_strategy_config, store._gateway_run_lock
        generation, status_generation = (
            store._gateway_session_generation,
            store._calendar_status_generation,
        )
        stream_generation, routes = store._stream_generation, tuple(store._sdk_exchanges)
        ready = (
            store._gateway_mode
            and not store._service_read_only
            and store._started
            and store._connected
            and not store._gateway_closed
            and store._gateway_pid == os.getpid()
            and api is not None
            and run_lock is not None
            and run_lock.held
            and not store._calendar_status_transitions
            and not store._calendar_status_stopping
        )
    if route not in routes:
        return unavailable("ROUTE_UNCONFIGURED")
    if not ready:
        return unavailable("STORE_UNAVAILABLE")
    try:
        from bt_api_py.gateway_api import GatewayBtApi
        from bt_api_py.gateway_strategy_calendar import GatewayCalendarWindowsResult

        settings = None if config is None else config.calendar_settings
        if type(api) is not GatewayBtApi or settings is None or settings.range_read is not True:
            return unavailable("CAPABILITY_UNAVAILABLE")
        if config.calendar_settings != settings or not store.is_connected:
            return unavailable("STORE_UNAVAILABLE")
        start_text = start_utc.isoformat().replace("+00:00", "Z")
        end_text = end_utc.isoformat().replace("+00:00", "Z")
        result = api.trading_calendar_windows(
            route,
            route=route,
            venue=venue,
            kind=kind,
            product=product,
            contract=contract,
            start_utc=start_text,
            end_utc=end_text,
            timeout_seconds=5.0,
        )
        if type(result) is not GatewayCalendarWindowsResult:
            raise ValueError("invalid Gateway calendar range result")

        def plain(value):
            if isinstance(value, Mapping):
                return {key: plain(item) for key, item in value.items()}
            if type(value) is tuple:
                return [plain(item) for item in value]
            return value

        wire = {key: plain(getattr(result, key)) for key in result.__dataclass_fields__}
        checked = GatewayCalendarWindowsResult.from_wire(wire)
        expected = {
            "mode": "SIMULATION_ONLY",
            "route": route,
            "venue": venue,
            "kind": kind,
            "product": product,
            "contract": contract,
            "start_utc": start_text,
            "end_utc": end_text,
        }
        if checked != result or dict(result.scope) != expected:
            raise ValueError("Gateway calendar range scope changed")
        if (
            config.calendar_settings != settings
            or settings.range_read is not True
            or not store.is_connected
        ):
            return unavailable("STORE_CHANGED")
    except Exception:
        return unavailable("READ_UNAVAILABLE")
    with store._calendar_status_lock:
        if not (
            store._gateway_mode
            and not store._service_read_only
            and store._api is api
            and store._gateway_strategy_config is config
            and store._gateway_run_lock is run_lock
            and run_lock.held
            and store._gateway_pid == os.getpid()
            and not store._gateway_closed
            and store._gateway_session_generation == generation
            and store._calendar_status_generation == status_generation
            and store._stream_generation == stream_generation
            and tuple(store._sdk_exchanges) == routes
            and store._started
            and store._connected
            and not store._calendar_status_transitions
            and not store._calendar_status_stopping
        ):
            return unavailable("STORE_CHANGED")
        return result


def gateway_instrument_status(store, route, instrument, *, timeout_seconds=5.0):
    """Read one configured Gateway instrument diagnostic; never authorize trading."""
    from bt_api_py.gateway_api import GatewayBtApi
    from bt_api_py.gateway_strategy_config import GatewayStrategyConfig

    from .gateway_instrument_status import (
        detached_instrument,
        detached_result,
        unavailable,
        validate_timeout,
    )

    key = detached_instrument(instrument)
    timeout = validate_timeout(timeout_seconds)
    if type(route) is not str or not route or route != route.strip():
        raise ValueError("INVALID_INSTRUMENT_STATUS_ROUTE")
    deadline = time.monotonic() + timeout
    try:
        with store._calendar_status_lock:
            api, config, run_lock = (
                store._api,
                store._gateway_strategy_config,
                store._gateway_run_lock,
            )
            generation = store._gateway_session_generation
            status_generation = store._calendar_status_generation
            stream_generation = store._stream_generation
            routes = tuple(store._sdk_exchanges)
            ready = (
                store._gateway_mode
                and not store._service_read_only
                and store._started
                and store._connected
                and not store._gateway_closed
                and store._gateway_pid == os.getpid()
                and api is not None
                and run_lock is not None
                and run_lock.held is True
                and not store._calendar_status_transitions
                and not store._calendar_status_stopping
            )
        if not ready or type(api) is not GatewayBtApi or type(config) is not GatewayStrategyConfig:
            return unavailable(key)
        config_snapshot = config.to_public_dict()
        if route not in routes or config.exchange_name != route:
            return unavailable(key, "SCOPE_DENIED")
        if sum(item == key for item in config.instruments_by_ref.values()) != 1:
            return unavailable(key, "SCOPE_DENIED")
        if "direct.instrument_status" not in config.requested_operations:
            return unavailable(key)
        if not store.is_connected:
            return unavailable(key)
        with store._calendar_status_lock:
            if not (
                store._gateway_mode
                and not store._service_read_only
                and store._api is api
                and store._gateway_strategy_config is config
                and config.to_public_dict() == config_snapshot
                and store._gateway_run_lock is run_lock
                and run_lock.held is True
                and store._gateway_pid == os.getpid()
                and not store._gateway_closed
                and store._gateway_session_generation == generation
                and store._calendar_status_generation == status_generation
                and store._stream_generation == stream_generation
                and tuple(store._sdk_exchanges) == routes
                and store._started
                and store._connected
                and not store._calendar_status_transitions
                and not store._calendar_status_stopping
            ):
                return unavailable(key)
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return unavailable(key)
        result = detached_result(
            api.query_instrument_status(route, key, timeout_seconds=remaining), key
        )
        if time.monotonic() >= deadline or not store.is_connected:
            return unavailable(key)
        with store._calendar_status_lock:
            if not (
                store._gateway_mode
                and not store._service_read_only
                and store._api is api
                and store._gateway_strategy_config is config
                and config.to_public_dict() == config_snapshot
                and store._gateway_run_lock is run_lock
                and run_lock.held is True
                and store._gateway_pid == os.getpid()
                and not store._gateway_closed
                and store._gateway_session_generation == generation
                and store._calendar_status_generation == status_generation
                and store._stream_generation == stream_generation
                and tuple(store._sdk_exchanges) == routes
                and store._started
                and store._connected
                and not store._calendar_status_transitions
                and not store._calendar_status_stopping
                and time.monotonic() < deadline
            ):
                return unavailable(key)
            return result
    except Exception:
        return unavailable(key)


def configure_instrument_status_port(store, port):
    """Attach the explicit read-only instrument-status observation source.

    ``port`` must expose ``observation(scope)`` and return either ``None``
    (an explicit absence of an effective observation) or the provider's SDK
    ``InstrumentStatusView`` for exactly that scope.  ``None`` detaches it.
    This explicit call performs no I/O and never constructs a provider; an
    explicit port replaces any Store-attached route ports.  Separately, for
    an SDK direct-write Store with an explicit calendar route, the Store
    attaches the configured provider's read-only port once the facade is
    ready (G3).  Once attached, the direct-order gate consults it and fails
    closed; without any port the gate stays inactive and the existing
    direct-order path is unchanged.
    """
    if port is not None and not callable(getattr(port, "observation", None)):
        raise BtApiStoreError("instrument_status_port_invalid")
    with store._calendar_status_lock:
        store._instrument_status_port = port
        # An explicit port is authoritative; drop any Store-attached
        # route map so it cannot answer for the same routes instead.
        store._instrument_status_ports = {}
        store._instrument_status_ports_bound_for = None


def instrument_status_source_configured(store):
    """Whether an explicit or Store-attached route status port is present."""
    with store._calendar_status_lock:
        return getattr(store, "_instrument_status_port", None) is not None or bool(
            getattr(store, "_instrument_status_ports", None)
        )


def _attach_configured_instrument_status_ports(store, api):
    """Attach one read-only provider port per explicitly configured route.

    Only the Store's own SDK direct-write mode with an explicit calendar
    route is wired: a provider view is a neutral observation fed by the
    native callback ingress, never a calendar, a guessed status or an
    account-wide value.  A route without a port, a provider that cannot
    answer, or any construction failure leaves every gate inactive rather
    than half-configured; an explicit port already set by the caller is
    never replaced.
    """
    if not (
        store._sdk_mode
        and not store._gateway_mode
        and not store._service_read_only
        and getattr(store, "_direct_write_mode", False)
    ):
        return
    routes = tuple(getattr(store, "_sdk_exchanges", {}) or {})
    local_routes = getattr(store, "_calendar_local_routes", frozenset())
    if not routes or not local_routes or set(routes) - set(local_routes):
        return
    with store._calendar_status_lock:
        if (
            store._instrument_status_port is not None
            or store._instrument_status_ports
            or store._instrument_status_ports_bound_for is api
        ):
            return
    try:
        coordinator = getattr(api, "direct_writes", None)
        if not callable(coordinator):
            return
        coordinator = coordinator()
        factory = getattr(coordinator, "instrument_status_port", None)
        if not callable(factory):
            return
        ports = {}
        for route in routes:
            port = factory(route)
            if port is None or not callable(getattr(port, "observation", None)):
                return
            ports[route] = port
    except Exception:
        _safe_log("warning", "btapistore:instrument_status_port_unavailable")
        return
    with store._calendar_status_lock:
        if store._api is not api or store._instrument_status_port is not None:
            return
        if store._instrument_status_ports:
            return
        store._instrument_status_ports = ports
        store._instrument_status_ports_bound_for = api


def instrument_status(
    store,
    route,
    *,
    venue,
    kind,
    product,
    instrument,
    trading_day,
    session_generation,
    window_id=None,
    at=None,
    observation=None,
    apply_result=None,
):
    """Compose one read-only per-instrument status for the exact scope (67.06).

    Delegates to the SDK's committed composition.  The Store supplies only
    its configured read-only calendar and one read-only observation port
    (an explicitly injected port, else the Store-attached port for this
    route); it writes nothing, sends no order, and contacts no provider
    beyond that port's pure read.  The answer is the SDK's frozen
    ``InstrumentStatusComposition`` or a Store-side
    ``_InstrumentStatusUnavailable``; it never authorizes trading and a
    missing answer is never reported as ``TRADABLE``.

    ``instrument`` is both the provider-native identity the observation is
    checked against and the exact calendar contract queried.  ``window_id``
    names the exact declared calendar window; when omitted, ``at`` (a
    timezone-aware instant) selects the unique published window containing
    it, so an open day without a selected window has no classified phase
    and composes ``UNKNOWN``.  The selection is a lookup of declared UTC
    half-open intervals, never an inferred session boundary.
    """

    def unavailable(reason):
        return _InstrumentStatusUnavailable(reason_code=reason)

    for value in (route, venue, kind, product, instrument):
        if type(value) is not str or not value or value != value.strip():
            return unavailable("INVALID_SCOPE")
    if type(session_generation) is not str or not session_generation:
        return unavailable("INVALID_SCOPE")
    if type(trading_day) is not _dt.date:
        return unavailable("INVALID_SCOPE")
    if window_id is not None and (
        type(window_id) is not str or not window_id or window_id != window_id.strip()
    ):
        return unavailable("INVALID_SCOPE")
    if at is not None and (
        type(at) is not _dt.datetime or at.tzinfo is None or at.utcoffset() is None
    ):
        return unavailable("INVALID_SCOPE")
    try:
        from bt_api_py.instrument_status_composition import (
            InstrumentStatusScope,
            calendar_answer_from_current_query,
            compose_instrument_status,
        )
    except ImportError:
        return unavailable("CAPABILITY_UNAVAILABLE")
    try:
        scope = InstrumentStatusScope(venue, instrument, trading_day, session_generation)
    except Exception:
        return unavailable("INVALID_SCOPE")
    with store._calendar_status_lock:
        configured_routes = tuple(store._sdk_exchanges)
        generation = store._calendar_status_generation
        stream_generation = store._stream_generation
        api = store._api
        port = getattr(store, "_instrument_status_port", None)
        ports = getattr(store, "_instrument_status_ports", None)
        routed_port = (
            port if port is not None else (ports.get(route) if isinstance(ports, dict) else None)
        )
        ready = (
            store._sdk_mode
            and not store._gateway_mode
            and not store._service_read_only
            and store._started
            and store._connected
            and store._sdk_configured
            and api is not None
            and not store._calendar_status_transitions
            and not store._calendar_status_stopping
        )
    if route not in configured_routes:
        return unavailable("ROUTE_UNCONFIGURED")
    if not ready:
        return unavailable("STORE_UNAVAILABLE")
    if observation is None and routed_port is not None:
        reader = getattr(routed_port, "observation", None)
        if not callable(reader):
            return unavailable("STATUS_PORT_UNAVAILABLE")
        try:
            observation = reader(scope)
        except Exception:
            return unavailable("STATUS_PORT_UNAVAILABLE")
    query = None
    query_reader = getattr(store, "trading_calendar_query", None)
    if callable(query_reader):
        try:
            query = query_reader(
                route,
                venue=venue,
                kind=kind,
                product=product,
                contract=instrument,
                trading_day=trading_day,
                mode="SIMULATION_ONLY",
            )
        except Exception:
            query = None
    selected = window_id
    if selected is None and at is not None and query is not None:
        try:
            from bt_api_py.trading_calendar_runtime_status import (
                TradingCalendarCurrentQuery,
            )

            if type(query) is TradingCalendarCurrentQuery and query.status == "COMPLETE":
                moment = at.astimezone(_UTC)
                matches = [
                    window.window_id
                    for window in query.windows
                    if type(getattr(window, "window_id", None)) is str
                    and window.start_utc <= moment < window.end_utc
                ]
                if len(matches) == 1:
                    selected = matches[0]
        except Exception:
            selected = None
    try:
        calendar = calendar_answer_from_current_query(query, scope=scope, window_id=selected)
        composition = compose_instrument_status(
            scope=scope,
            observation=observation,
            calendar=calendar,
            apply_result=apply_result,
        )
    except Exception:
        return unavailable("CAPABILITY_UNAVAILABLE")
    with store._calendar_status_lock:
        if not (
            generation == store._calendar_status_generation
            and stream_generation == store._stream_generation
            and store._api is api
            and tuple(store._sdk_exchanges) == configured_routes
            and getattr(store, "_instrument_status_ports", None) is ports
            and getattr(store, "_instrument_status_port", None) is port
        ):
            return unavailable("STORE_CHANGED")
    return composition


def order_capacity_facts(store, exchange_name: Optional[str] = None):
    """Return SDK-owned order-capacity facts for one exact route.

    With no explicit route, this selects only a single live Store route.
    Missing or ambiguous routes and absent capacity capability produce a
    typed unavailable snapshot; Store order lists are never used to invent
    SDK capacity evidence.
    """
    try:
        from bt_api_py.execution_capacity import (
            read_order_capacity_facts,
            unavailable_order_capacity_snapshot,
        )
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py execution-capacity contracts are required"
        ) from exc

    if not store._sdk_mode or store._service_read_only:
        return unavailable_order_capacity_snapshot(None, "order_capacity_capability_unavailable")
    api = store._api
    if api is None or not store._connected:
        return unavailable_order_capacity_snapshot(None, "order_capacity_route_unavailable")
    try:
        store._assert_write_route_identity(expected_api=api, require_live_route=True)
        if exchange_name is None:
            live_names = store._facade_exchange_names(api)
            if len(live_names) != 1:
                return unavailable_order_capacity_snapshot(
                    None, "order_capacity_route_resolution_failed"
                )
            selected = store._resolve_sdk_route_name(api, live_names[0])
        else:
            selected = store._resolve_sdk_route_name(api, exchange_name)
    except Exception:
        return unavailable_order_capacity_snapshot(None, "order_capacity_route_resolution_failed")

    return read_order_capacity_facts(api, selected)


def get_market_instrument_key(store, dataname: str):
    """Return an explicitly configured exact neutral instrument key.

    Store does not construct instrument identity from a ticker.  The SDK
    route-bound rules and market selectors remain responsible for checking
    the key against their selected provider and environment.
    """
    try:
        from bt_api_py.facade_protocol import MarketInstrumentKey
        from bt_api_py.instrument_metadata_aliases import configured_market_instrument_key
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py.facade_protocol.MarketInstrumentKey is required"
        ) from exc
    if type(dataname) is not str or not dataname or dataname != dataname.strip():
        raise ValueError("dataname must be non-empty trimmed text")
    if not store._sdk_mode or store._service_read_only:
        raise BtApiStoreError("neutral instrument keys require the unified SDK Store")
    store._sdk_exchange(dataname)
    return configured_market_instrument_key(
        store.contract_metadata,
        dataname,
        instrument_type=MarketInstrumentKey,
        error_type=BtApiStoreError,
    )
