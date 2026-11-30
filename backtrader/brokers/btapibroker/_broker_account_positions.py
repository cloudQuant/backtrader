"""Backtrader Broker account, position and remote-order read projections.

The SDK supplies neutral observations. This module only binds them to the
existing Broker/Position objects; it owns no provider session or second cache.
"""

from __future__ import annotations

import collections
import math
import time
from collections.abc import Mapping
from copy import deepcopy

from ...position import Position, normalize_position_side, signed_position_size
from ._broker_logging import _safe_log


def _get_leg_store(broker, position_side):
    position_side = normalize_position_side(position_side)
    if position_side == "long":
        return broker.long_positions
    if position_side == "short":
        return broker.short_positions
    raise ValueError(f"Unsupported position_side {position_side!r}")


def _get_leg_position(broker, data, position_side):
    return broker._get_leg_store(position_side)[broker._position_key(data)]


def _make_signed_position(broker, position_side, position):
    signed_position = position.clone()
    signed_position.size = signed_position_size(position_side, position.size)
    if not signed_position.size:
        signed_position.price = 0.0
        signed_position.price_orig = 0.0
    return signed_position


def _apply_signed_position(broker, position_side, leg_position, signed_position):
    leg_position.size = abs(float(signed_position.size or 0.0))
    leg_position.price = signed_position.price if leg_position.size else 0.0
    leg_position.price_orig = signed_position.price_orig if leg_position.size else 0.0
    leg_position.adjbase = signed_position.adjbase
    leg_position.datetime = signed_position.datetime
    leg_position.updt = signed_position.updt
    leg_position.upopened = abs(float(signed_position.upopened or 0.0))
    leg_position.upclosed = abs(float(signed_position.upclosed or 0.0))
    return leg_position


def _sync_net_position(broker, data):
    key = broker._position_key(data)
    long_pos = broker.long_positions[key]
    short_pos = broker.short_positions[key]
    net_pos = broker.positions[key]
    net_size = long_pos.size - short_pos.size
    if net_size > 0:
        net_price = long_pos.price
    elif net_size < 0:
        net_price = short_pos.price
    else:
        net_price = 0.0
    net_pos.fix(net_size, net_price)
    if long_pos.datetime is not None and short_pos.datetime is not None:
        net_pos.datetime = max(long_pos.datetime, short_pos.datetime)
    else:
        net_pos.datetime = long_pos.datetime or short_pos.datetime
    net_pos.adjbase = long_pos.adjbase if long_pos.size else short_pos.adjbase
    return net_pos


def _refresh_account(broker, force=False, raise_errors=False):
    """Refresh cached cash and value from the store."""
    service_read_only = bool(getattr(broker.store, "_service_read_only", False))
    if service_read_only:
        force = True
        raise_errors = True
    if broker.store is None or not broker._live_started or not broker.store.is_connected:
        if service_read_only:
            raise RuntimeError("read-only service account snapshot is unavailable")
        return
    if not force and not broker._should_refresh(
        broker._last_account_refresh,
        float(broker.p.account_refresh_interval or 0.0),
    ):
        return

    try:
        try:
            balance = broker.store.get_balance(force=force, raise_errors=raise_errors)
        except TypeError:
            if service_read_only:
                raise
            balance = broker.store.get_balance()
        broker._cash = float(balance.get("cash", broker._cash))
        broker._value = float(balance.get("value", broker._value))
        broker._last_account_refresh = time.monotonic()
    except Exception as e:
        _safe_log("warning", "btapibroker:3896 fallback on Exception")
        _safe_log("debug", "Failed to refresh account: %s", e)
        if raise_errors:
            raise


def _sync_positions(broker, force=False, raise_errors=False):
    """Import provider positions according to the explicit accounting policy.

    Startup-only sessions keep actual fills as their accounting authority.
    A later remote snapshot may already contain an unreported execution,
    so neither a timed refresh nor ``force`` may replace that baseline.
    Remote audit reads remain available directly on the store.
    """
    service_read_only = bool(getattr(broker.store, "_service_read_only", False))
    if service_read_only:
        force = True
        raise_errors = True
    if broker.store is None or not broker._live_started or not broker.store.is_connected:
        if service_read_only:
            raise RuntimeError("read-only service positions are unavailable")
        return
    if (
        broker.p.position_sync_policy == "startup"
        and broker._positions_snapshot_loaded
        and not service_read_only
    ):
        return
    if not force and not broker._should_refresh(
        broker._last_positions_refresh,
        float(broker.p.positions_refresh_interval or 0.0),
    ):
        return

    try:
        synced: "collections.defaultdict[str, Position]" = collections.defaultdict(Position)
        long_synced: "collections.defaultdict[str, Position]" = collections.defaultdict(Position)
        short_synced: "collections.defaultdict[str, Position]" = collections.defaultdict(Position)
        quantity_units = {}
        try:
            position_rows = broker.store.get_positions(
                force=force,
                raise_errors=raise_errors,
            )
        except TypeError:
            if service_read_only:
                raise
            position_rows = broker.store.get_positions()
        tracked_aliases = broker._tracked_position_alias_map()
        for item in position_rows:
            key = broker._position_row_canonical_key(item, tracked_aliases)
            # An execution broker tracks feed-bound positions only so it
            # cannot accidentally act on unrelated account exposure.  An
            # observation-only broker has no mutation path and therefore
            # retains every hydrated account position for reporting.
            if key is None:
                raise ValueError("SDK position lacks a unique typed instrument binding")
            broker._sync_one_position(
                item,
                synced,
                long_synced,
                short_synced,
                key=key,
                quantity_units=quantity_units,
            )

        if any(
            broker._position_quantity_units.get(key) not in (None, unit)
            for key, unit in quantity_units.items()
        ):
            raise ValueError("SDK position quantity units changed without a new session")
        if broker._is_dual_side_mode():
            broker.long_positions = long_synced
            broker.short_positions = short_synced
            broker.positions = collections.defaultdict(Position)
            for key in set(long_synced) | set(short_synced):
                broker._sync_net_position(key)
        else:
            broker.positions = synced
        broker._position_quantity_units = quantity_units
        broker._last_positions_refresh = time.monotonic()
        broker._positions_snapshot_loaded = True
    except Exception as e:
        _safe_log("warning", "btapibroker:3955 fallback on Exception")
        _safe_log("debug", "Failed to sync positions: %s", e)
        if raise_errors:
            raise


def _sync_one_position(
    broker,
    item,
    synced: "collections.defaultdict[str, Position]",
    long_synced: "collections.defaultdict[str, Position]",
    short_synced: "collections.defaultdict[str, Position]",
    key=None,
    quantity_units=None,
):
    """Map one SDK-neutral position snapshot into a Backtrader Position.

    Extracted from ``_sync_positions``' loop body; behavior unchanged.
    Mutates the supplied ``synced`` / ``long_synced`` / ``short_synced``
    defaultdicts in place and returns nothing.
    """
    key = key or broker._position_row_key(item)
    if not key:
        return

    size_value = broker._neutral_record_value(item, "quantity")
    unit = broker._neutral_record_value(item, "quantity_unit")
    account_position_unit = broker._neutral_record_value(item, "qty_unit")
    if unit not in (None, "") and account_position_unit not in (None, ""):
        if unit != account_position_unit:
            raise ValueError("SDK position row has conflicting quantity units")
    if type(unit) is not str or not unit or unit != unit.strip():
        unit = account_position_unit
    if type(unit) is not str or not unit or unit != unit.strip():
        raise ValueError("SDK position quantity unit is unavailable")
    if quantity_units is not None:
        prior_unit = quantity_units.get(key)
        if prior_unit is not None and prior_unit != unit:
            raise ValueError("SDK position rows use conflicting quantity units")
        quantity_units[key] = unit
    prior_unit = broker._position_quantity_units.get(key)
    if prior_unit is not None and prior_unit != unit:
        raise ValueError("SDK position quantity unit changed")
    try:
        size = float(size_value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("SDK position quantity is invalid") from exc
    if not math.isfinite(size):
        raise ValueError("SDK position quantity is invalid")
    from bt_api_py.broker_event_envelope import neutral_position_direction

    direction = neutral_position_direction(item)

    price_value = broker._neutral_record_value(item, "average_price")
    if price_value in (None, ""):
        price = 0.0
        if size:
            raise ValueError("SDK position average price is unavailable")
    else:
        try:
            price = float(price_value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise ValueError("SDK position average price is invalid") from exc
        if not math.isfinite(price) or price < 0:
            raise ValueError("SDK position average price is invalid")

    if broker._is_dual_side_mode():
        if direction not in {"long", "short"} or size < 0:
            raise ValueError("dual_side mode requires non-negative typed long/short quantities")
        if direction == "short":
            short_synced[key].update(abs(size), price)
        else:
            long_synced[key].update(abs(size), price)
    else:
        if direction != "net":
            raise ValueError("net mode requires a signed net position quantity")
        current = synced[key]
        if current.size and size and (current.size > 0) != (size > 0):
            raise ValueError(
                "net mode received opposing position rows for one instrument; "
                "verify the remote account position mode"
            )
        current.update(size, price)


def _tracked_position_alias_map(broker):
    """Bind exact configured feed names to SDK-typed instrument identities."""
    from bt_api_py.broker_event_envelope import neutral_instrument_identity

    identities_by_route = collections.defaultdict(set)
    alias_routes = collections.defaultdict(set)
    identity_routes = collections.defaultdict(set)

    def add_route(route, symbols, instrument_key=None):
        if not isinstance(route, str) or not route.strip():
            return
        route = route.strip()
        for value in symbols:
            if isinstance(value, str) and value.strip():
                alias_routes[value.strip()].add(route)
        identity = neutral_instrument_identity(instrument_key)
        if identity is not None:
            identities_by_route[route].add(identity)
            identity_routes[identity].add(route)

    store = broker.store
    for data in getattr(store, "_data_feeds", ()) or ():
        route = broker._position_key(data)
        symbols = (
            route,
            getattr(data, "_dataname", None),
            getattr(getattr(data, "p", None), "dataname", None),
        )
        instrument_key = None
        resolver = getattr(store, "get_market_instrument_key", None)
        if callable(resolver):
            try:
                instrument_key = resolver(route)
            except Exception as exc:
                _safe_log("warning", "btapibroker: instrument key lookup failed")
                broker._sanitize_exception(exc)
        add_route(route, symbols, instrument_key)

    for order in broker.orders.values():
        data = getattr(order, "data", None)
        if data is not None:
            route = broker._position_key(data)
            add_route(route, (route,), broker._order_info_get(order, "instrument_key"))

    for dataname in getattr(store, "_subscribed_datanames", ()) or ():
        if not isinstance(dataname, str):
            continue
        routes = alias_routes.get(dataname.strip(), ())
        if len(routes) == 1:
            add_route(next(iter(routes)), (dataname,))

    return {
        "aliases": {key: frozenset(routes) for key, routes in alias_routes.items()},
        "identities": {identity: frozenset(routes) for identity, routes in identity_routes.items()},
        "route_identities": {
            route: frozenset(identities) for route, identities in identities_by_route.items()
        },
    }


def _position_row_canonical_key(broker, item, alias_map):
    """Resolve a position row against the Store's configured feed bindings."""
    from bt_api_py.broker_event_envelope import resolve_neutral_position_route

    return resolve_neutral_position_route(item, alias_map)


def _position_row_key(broker, item):
    """Return only an explicit Store-bound data name."""
    if isinstance(item, Mapping):
        data_name = item.get("data_name")
        if isinstance(data_name, str) and data_name.strip():
            return data_name
    return None


def _sync_remote_open_orders(broker, force=False, raise_errors=False):
    """Refresh the cached provider-side open-order snapshot."""
    service_read_only = bool(getattr(broker.store, "_service_read_only", False))
    if service_read_only:
        force = True
        raise_errors = True
    if broker.store is None or not broker._live_started or not broker.store.is_connected:
        if service_read_only:
            raise RuntimeError("read-only service open-order snapshot is unavailable")
        return deepcopy(broker._remote_open_orders_snapshot)
    if not force and not broker._should_refresh(
        broker._last_open_orders_refresh,
        float(broker.p.open_orders_refresh_interval or 0.0),
    ):
        return deepcopy(broker._remote_open_orders_snapshot)

    try:
        try:
            orders = list(
                broker.store.fetch_open_orders(force=force, raise_errors=raise_errors) or []
            )
        except TypeError:
            if service_read_only:
                raise
            orders = list(broker.store.fetch_open_orders() or [])
        broker._remote_open_orders_snapshot = orders
        broker._last_open_orders_refresh = time.monotonic()
        broker._emit_runtime_event(
            "open_orders_sync_completed",
            status="completed",
            details={
                "open_order_count": len(orders),
                "orders": list(orders),
            },
        )
        return deepcopy(broker._remote_open_orders_snapshot)
    except Exception as e:
        _safe_log("warning", "btapibroker:4127 fallback on Exception")
        _safe_log("debug", "Failed to sync remote open orders: %s", e)
        broker._emit_runtime_event(
            "open_orders_sync_failed",
            level="ERROR",
            status="failed",
            error_code=type(e).__name__,
            error_msg=str(broker._redact_runtime_value(e)),
            details={
                "open_order_count": len(broker._remote_open_orders_snapshot),
                "orders": list(broker._remote_open_orders_snapshot),
            },
        )
        if raise_errors:
            raise
        return deepcopy(broker._remote_open_orders_snapshot)


def _should_refresh(last_refresh, interval):
    """Return whether a throttled live refresh should run now."""
    if interval <= 0 or last_refresh <= 0:
        return True

    return (time.monotonic() - last_refresh) >= interval


def _position_key(data):
    """Extract a stable position key from a data feed."""
    if isinstance(data, str):
        return data
    return (
        getattr(data, "_name", None)
        or getattr(data, "_dataname", None)
        or getattr(getattr(data, "p", None), "dataname", None)
        or repr(data)
    )
