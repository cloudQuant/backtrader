"""Store workflow functions extracted from the retired monolith."""

from __future__ import annotations

import time
from collections.abc import Mapping, Sequence
from copy import deepcopy
from typing import Any, Dict, List, Optional, Tuple, cast

from ._store_helpers import (

    BtApiMissingDependencyError,
    BtApiStoreError,


    StoreBarHistoryCache,
    _safe_log,


    history_timeframe,


)

def register(store, feed):
    """Register a feed instance with this store."""
    if feed not in store._data_feeds:
        store._data_feeds.append(feed)

@property
def uses_sdk_market_streams(store) -> bool:
    """Whether this Store routes live tick/book channels through BtApi."""
    return store._sdk_mode and not store._service_read_only

def claim_tick_consumer(store, dataname: str, feed: Any) -> None:
    """Reserve a symbol's destructive tick cursor for one authoritative Feed."""
    key = str(dataname)
    owner = store._tick_consumers.get(key)
    if owner is not None and owner is not feed:
        raise BtApiStoreError(
            f"Live ticks for {key!r} already have an authoritative Feed consumer"
        )
    store._tick_consumers[key] = feed

def release_tick_consumer(store, dataname: str, feed: Any) -> None:
    """Release a tick cursor only when it is still owned by *feed*."""
    key = str(dataname)
    if store._tick_consumers.get(key) is feed:
        store._tick_consumers.pop(key, None)

def _normalize_market_channels(channels: Any) -> Tuple[str, ...]:
    """Validate explicit provider-neutral live market channel selection."""
    from bt_api_py.market_stream_contracts import normalize_market_channels

    return normalize_market_channels(channels)

def _normalize_orderbook_depth(depth: Any) -> Optional[int]:
    """Accept only an explicitly configured provider-neutral depth."""
    from bt_api_py.market_stream_contracts import normalize_orderbook_depth

    return normalize_orderbook_depth(depth)

def _mark_market_stream_unavailable(store, symbol: str, channel: str, code: str) -> None:
    store._market_delivery_state.mark_unavailable(symbol, channel, code)

def _resolve_market_stream_route_context(store, api, symbol: str):
    """Project a BT data name to the SDK's selected route and instrument."""
    route = store._resolve_sdk_route_name(api, store._sdk_exchange(symbol))
    instrument = store.get_market_instrument_key(symbol)
    return route, instrument

def _assert_market_stream_route_current(store, api) -> None:
    store._assert_write_route_identity(expected_api=api, require_live_route=True)

def _observe_market_stream_queue_depth(
    store,
    symbol: str,
    channel: str,
    depth: int,
    clear_unavailable: bool,
) -> None:
    store._market_delivery_state.observe_queue_depth(
        symbol, channel, depth, clear_unavailable
    )

def _project_market_stream_binding_closed(store, symbol: str, channel: str) -> None:
    store._market_delivery_state.project_binding_closed(symbol, channel)

def _project_market_stream_close_failure(
    store, symbol: str, channel: str, code: str
) -> None:
    store._command_health["market_stream_unsubscribe_failures"] += 1
    if channel == "tick":
        store._mark_market_stream_unavailable(
            symbol, channel, "sdk_market_stream_close_incomplete"
        )
    else:
        store._market_delivery_state.update_state(
            symbol,
            orderbook_stale=True,
            orderbook_stale_reason="sdk_market_stream_close_incomplete",
            orderbook_continuity_status="disconnected",
        )
    _safe_log("warning", "btapistore: market stream unsubscribe failed (%s)", code)

def _start_sdk_market_stream_subscription(
    store,
    dataname: str,
    channel: str = "tick",
    depth: Optional[int] = None,
    api=None,
) -> bool:
    """Bind one exact SDK-owned market stream subscription."""
    if not store._sdk_mode or store._service_read_only:
        raise BtApiStoreError("typed market streams require the unified SDK Store")
    if channel not in {"tick", "orderbook"}:
        raise BtApiStoreError("unsupported SDK market stream channel")
    depth = store._normalize_orderbook_depth(depth)
    if channel == "tick" and depth is not None:
        raise BtApiStoreError("tick market streams cannot request depth")
    if channel == "orderbook" and depth is None:
        store._mark_market_stream_unavailable(
            str(dataname), channel, "MARKET_STREAM_DEPTH_UNCONFIGURED"
        )
        return False
    api = store._ensure_api_ready() if api is None else api
    return store._market_stream_adapter.start_subscription(
        dataname,
        channel=channel,
        depth=depth,
        api=api,
    )

def market_stream_identity(
    store, dataname: str, channel: str = "tick", depth: Optional[int] = None
):
    """Return identity facts from one exact SDK stream subscription."""
    if type(dataname) is not str or not dataname or dataname != dataname.strip():
        raise ValueError("dataname must be non-empty trimmed text")
    if channel not in {"tick", "orderbook"}:
        raise ValueError("channel must be tick or orderbook")
    depth = store._normalize_orderbook_depth(depth)
    if channel == "tick" and depth is not None:
        raise ValueError("tick market streams cannot request depth")
    api = store._api
    if store._market_stream_adapter.has_binding(dataname, channel, depth) and (
        not store._sdk_mode or api is None
    ):
        raise BtApiStoreError("market stream identity is not bound to the active Store API")
    return store._market_stream_adapter.identity(
        dataname,
        channel=channel,
        depth=depth,
        api=api,
    )

def market_session_resolver(store, dataname: str):
    """Select an SDK-owned neutral session resolver for one exact feed key."""
    try:
        from bt_api_py.facade_protocol import (
            MarketSessionResolver,
            MarketSessionResolverSelector,
        )
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py market-session resolver contracts are required"
        ) from exc
    if type(dataname) is not str or not dataname or dataname != dataname.strip():
        raise ValueError("dataname must be non-empty trimmed text")
    if not store._sdk_mode or store._service_read_only:
        raise BtApiStoreError("market-session resolution requires the unified SDK Store")

    api = store._ensure_api_ready()
    route = store._resolve_sdk_route_name(api, store._sdk_exchange(dataname))
    instrument = store.get_market_instrument_key(dataname)
    store._assert_write_route_identity(expected_api=api, require_live_route=True)
    if not isinstance(api, MarketSessionResolverSelector):
        raise BtApiStoreError("SDK facade lacks the optional market-session resolver selector")
    resolver = api.market_session_resolver(route, instrument)
    if not isinstance(resolver, MarketSessionResolver):
        raise BtApiStoreError("SDK market-session selector returned an invalid resolver")
    return resolver

def _record_market_stream_queue_state(
    store, dataname: str, channel: str, result: Any, previous: int
) -> bool:
    """Project one SDK queue's depth and loss into channel health."""
    return store._market_delivery_state.record_queue_state(
        dataname,
        channel,
        result,
        previous,
        stream_generation=store._stream_generation,
        error_type=BtApiStoreError,
    )

def _poll_sdk_market_stream(
    store,
    dataname: str,
    api=None,
    *,
    channel: str = "tick",
    depth: Optional[int] = None,
    pump_only: bool = False,
):
    """Poll or non-consumingly pump one SDK-owned channel queue."""
    symbol = str(dataname)
    api = store._api if api is None else api
    result, route, is_active, cleanup_unverified, previous_dropped = (
        store._market_stream_adapter.poll_result(
            symbol,
            api,
            channel=channel,
            depth=depth,
            pump_only=pump_only,
        )
    )
    event = store._market_delivery_state.project_polled_event(
        symbol, channel, result, route, is_active, cleanup_unverified,
        previous_dropped, pump_only=pump_only,
        record_queue_state=store._record_market_stream_queue_state,
        record_drop=store._record_market_drop,
    )
    if result is None or channel != "tick" or pump_only:
        return event
    resync = store._tick_stream_resync
    if is_active:
        resync.observe_active(symbol)
        store._tick_stream_recovery.pop(symbol, None)
        return event
    # D62-38 point 7: remember why this channel delivers nothing, e.g. a
    # lost source still being replaced (PROVIDER_POLL_FAILED) or a restart
    # awaiting its resync; the Feed reads it through tick_stream_recovery_reason.
    store._tick_stream_recovery[symbol] = (
        "CLEANUP_UNVERIFIED"
        if cleanup_unverified
        else str(getattr(result, "recovery_code", None) or "RECOVERY_REQUIRED")
    )
    # RECOVERY_REQUIRED (CLEANUP_UNVERIFIED is never resynced). Only a
    # provider-declared restart is acknowledged here, with a backoff, and
    # never once this Store was asked to stop (continuity-7).
    if (
        not cleanup_unverified
        and resync.due(symbol, getattr(result, "recovery_code", None))
        and store._started
        and store._connected
    ):
        return store._resync_tick_stream(symbol, route)
    return event

def tick_stream_recovery_reason(store, dataname: str) -> Optional[str]:
    """Why this Store's SDK tick channel for ``dataname`` delivers nothing, if so.

    Iteration 62, D62-38 point 7 (DELAYED during a disconnect or a
    recovery): the recovery code of the last polled result that was not
    ACTIVE -- ``PROVIDER_POLL_FAILED`` while a lost CTP source is replaced,
    ``PROVIDER_RESYNC_REQUIRED`` while a restart awaits its resync,
    ``CLEANUP_UNVERIFIED`` -- and ``None`` once the channel is ACTIVE again
    or was resynced. A disconnected source delivers no tick that could
    degrade the Feed, so the Feed reads this when a poll returns nothing.
    """
    return store._tick_stream_recovery.get(str(dataname))

def _resync_tick_stream(store, symbol: str, route):
    """Acknowledge one provider-declared tick-stream restart (continuity-7).

    Iteration 62, D62-38 point 7: after a front disconnect the provider
    declares ``PROVIDER_RESYNC_REQUIRED`` once its new session ticks; the
    data loss of the lost session is acknowledged and the channel bound to
    the new session under a new epoch (the Feed treats it as a new scope
    and invalidates its open bar). A failed attempt (the provider is still
    recovering) keeps the stale/gap state and is retried after the backoff.
    """
    resync = store._tick_stream_resync
    attempt, warn_now = resync.begin_attempt(symbol)
    if warn_now:
        _safe_log(
            "warning",
            "btapistore: tick stream %s: provider market source restarted "
            "(PROVIDER_RESYNC_REQUIRED); acknowledging the data loss and resyncing",
            symbol,
        )
    try:
        result = store.accept_market_stream_resync(symbol, "tick", acknowledge_data_loss=True)
    except BtApiStoreError as exc:
        # The provider is still recovering (or the binding is unusable):
        # the stale/gap state stays; the restart stays open for a retry.
        store._market_delivery_state.increment(symbol, "tick_sdk_resync_failures")
        _safe_log(
            "debug",
            "btapistore: tick stream %s resync attempt %s failed (%s); retry_in=%.0fs",
            symbol,
            attempt,
            store._safe_exception_code(exc, "market_stream_resync_unavailable"),
            resync.retry_in(symbol),
        )
        return None
    attempts = resync.succeeded(symbol)
    store._tick_stream_recovery.pop(symbol, None)
    store._market_delivery_state.increment(symbol, "tick_sdk_resyncs")
    _safe_log(
        "info",
        "btapistore: tick stream %s resynced on a new epoch (attempts=%s)",
        symbol,
        attempts,
    )
    # A recovery event delivered with the resync is the new epoch's first
    # event; its queue state was recorded by accept_market_stream_resync.
    return store._market_delivery_state.project_polled_event(
        symbol,
        "tick",
        result,
        route,
        True,
        False,
        result.dropped_events,
        pump_only=False,
        record_queue_state=store._record_market_stream_queue_state,
        record_drop=store._record_market_drop,
    )

def _sdk_market_stream_queue_depth(
    store, dataname: str, channel: str = "tick", depth: Optional[int] = None
) -> int:
    """Observe, but never mirror, one SDK-owned channel queue depth."""
    return store._market_stream_adapter.queue_depth(dataname, channel, depth)

def _close_sdk_market_stream_subscriptions(store) -> bool:
    """Unsubscribe Store tokens on the SDK owner thread before API close."""
    return store._market_stream_adapter.close_all()

def subscribe(
    store,
    dataname: str,
    *,
    channels: Optional[Sequence[str]] = None,
    orderbook_depth: Optional[int] = None,
):
    """Subscribe selected market channels without inferring book depth."""
    if store._gateway_mode:
        raise BtApiStoreError("GATEWAY_MARKET_FEED_UNAVAILABLE")
    with store._sdk_api_activity() as admitted:
        if not admitted:
            raise BtApiStoreError("store_sdk_lifecycle_transition_in_progress")
        api = store._ensure_api_ready()
        dataname = str(dataname)

        if store._service_read_only:
            if dataname in store._subscribed_datanames:
                return
            api.subscribe(dataname)
            store._subscribed_datanames.add(dataname)
            store.emit_runtime_event(
                "market_data_subscribe_request",
                details={"data_name": dataname},
                status="submitted",
            )
            return

        selected_channels = store._normalize_market_channels(
            store._market_channels if channels is None else channels
        )
        selected_depth = store._normalize_orderbook_depth(
            store._configured_orderbook_depth
            if orderbook_depth is None
            else orderbook_depth
        )
        channel_status = {}
        for channel in selected_channels:
            if channel == "orderbook" and selected_depth is None:
                store._mark_market_stream_unavailable(
                    dataname, channel, "MARKET_STREAM_DEPTH_UNCONFIGURED"
                )
                channel_status[channel] = "unavailable"
                continue
            subscribed = store._start_sdk_market_stream_subscription(
                dataname,
                channel=channel,
                depth=selected_depth if channel == "orderbook" else None,
                api=api,
            )
            channel_status[channel] = "subscribed" if subscribed else "unavailable"
        store._subscribed_datanames.add(dataname)
        store.emit_runtime_event(
            "market_data_subscribe_request",
            details={
                "data_name": dataname,
                "channels": selected_channels,
                "channel_status": channel_status,
                "orderbook_depth": (
                    selected_depth if "orderbook" in selected_channels else None
                ),
            },
            status="submitted",
        )

def fetch_history(
    store,
    dataname: str,
    timeframe=None,
    compression: int = 1,
    since=None,
    limit: Optional[int] = None,
) -> List[Any]:
    """Fetch historical bars through the configured route and local BT cache."""
    if store._service_read_only:
        with store._sdk_api_activity() as admitted:
            if not admitted:
                raise BtApiStoreError(
                    "store_sdk_lifecycle_transition_in_progress"
                )
            return store._fetch_service_history(
                dataname, timeframe, compression, since, limit
            )

    if compression is None:
        history_compression = 1
    elif type(compression) is int and compression > 0:
        history_compression = compression
    else:
        raise BtApiStoreError("history compression must be a positive integer")
    cache = store._history_cache
    hit, _key, _default_request, cached = cache.lookup(
        dataname, timeframe, history_compression, since, limit,
    )
    if hit:
        # A local cache hit does not use the SDK and remains readable after
        # Store stop, even when the borrowed API generation is retired.
        return cached

    with store._sdk_api_activity() as admitted:
        if not admitted:
            raise BtApiStoreError(
                "store_sdk_lifecycle_transition_in_progress"
            )
        # Keep the lease through SDK collection, Backtrader projection,
        # and cache publication so stop cannot close the API between a
        # successful fetch and its local history commit.
        return cache.fetch(
            dataname, timeframe, history_compression, since, limit,
            lambda default_request: store._fetch_sdk_history(
                dataname, timeframe, history_compression, since, limit,
                default_request,
            ),
        )

def _fetch_service_history(store, dataname, timeframe, compression, since, limit):
    api = store._ensure_api_ready()
    bars = api.fetch_bars(
        dataname, timeframe=timeframe, compression=compression,
        since=since, limit=limit,
    )
    if type(bars) is not list:
        raise BtApiStoreError("read-only service history is incomplete")
    return [store._copy_or_normalize_bar(bar) for bar in bars]

def _fetch_sdk_history(store, dataname, timeframe, compression, since, limit, default_request):
    cache = store._history_cache
    api = store._ensure_api_ready()
    try:
        from bt_api_py.facade_protocol import is_market_history_facade
        from bt_api_py.market_history_composition import (
            MarketHistoryCompositionError,
            market_history_collection_invalid,
        )
    except ImportError as exc:
        raise BtApiMissingDependencyError(
            "bt_api_py market-history facade contracts are required"
        ) from exc

    if not is_market_history_facade(api):
        fallback, bars = cache.default_fallback(dataname, default_request)
        if fallback:
            return bars, False
        raise BtApiStoreError("SDK facade does not expose typed market history")

    neutral_timeframe = history_timeframe(timeframe, compression)
    exchange_name = store._sdk_exchange(dataname)
    instrument = store.get_market_instrument_key(dataname)
    try:
        bars = api.fetch_market_history(
            exchange_name, instrument, neutral_timeframe, since=since,
            limit=limit, preserve_raw_bars=cache.preserve_raw_bars,
        )
    except MarketHistoryCompositionError as exc:
        if exc.code == "MARKET_HISTORY_PROVIDER_CAPABILITY_UNAVAILABLE":
            fallback, bars = cache.default_fallback(dataname, default_request)
            if fallback:
                return bars, False
        raise

    if market_history_collection_invalid(bars):
        raise BtApiStoreError("SDK market history returned an invalid typed bar collection")
    if cache.preserve_raw_bars:
        # Typed MarketBar rows do not retain provider-specific fields.
        raise BtApiStoreError("SDK market history does not preserve raw source fields")

    return bars, True

def fetch_open_orders(
    store,
    force: bool = False,
    raise_errors: bool = False,
) -> List[Dict[str, Any]]:
    """Fetch the provider's currently open orders, if supported."""
    if store._service_read_only:
        with store._sdk_api_activity() as admitted:
            if not admitted:
                raise BtApiStoreError(
                    "store_sdk_lifecycle_transition_in_progress"
                )
            api = store._ensure_api_ready()
            orders = api.fetch_open_orders()
            if type(orders) is not list or any(
                not isinstance(order, Mapping) for order in orders
            ):
                raise BtApiStoreError(
                    "read-only service open-order snapshot is incomplete"
                )
            store._open_orders_cache = [dict(order) for order in orders]
            store._last_open_orders_refresh = time.monotonic()
            return deepcopy(store._open_orders_cache)
    if store._sdk_mode:
        try:
            with store._sdk_api_activity() as admitted:
                if not admitted:
                    raise BtApiStoreError(
                        "SDK open-order snapshot is incomplete or unverified"
                    )
                snapshot = store.reconciliation_snapshot()
                if snapshot.get("complete") is not True or snapshot.get("safe_to_resume") is not True:
                    raise BtApiStoreError("SDK open-order snapshot is incomplete or unverified")
                orders = snapshot.get("open_orders")
                if type(orders) is not list or any(not isinstance(item, Mapping) for item in orders):
                    raise BtApiStoreError("SDK open-order projection is incomplete")
                store._open_orders_cache = [dict(order) for order in orders]
                store._last_open_orders_refresh = time.monotonic()
                return deepcopy(store._open_orders_cache)
        except BtApiStoreError:
            # Before the activity fence, a stopped borrowed facade reached
            # reconciliation_snapshot(), which projected this lifecycle
            # failure as an incomplete snapshot and the same public error.
            if store._sdk_borrowed_event_lifecycle_error() is not None:
                raise BtApiStoreError(
                    "SDK open-order snapshot is incomplete or unverified"
                ) from None
            raise
    raise BtApiStoreError("open-order reads require the unified SDK or read-only service facade")

def get_open_orders(store) -> List[Dict[str, Any]]:
    """Alias for fetch_open_orders()."""
    return store.fetch_open_orders()

def getopenorders(store) -> List[Dict[str, Any]]:
    """Compatibility alias for fetch_open_orders()."""
    return store.fetch_open_orders()

def _pop_live_bar_for_generation(store, dataname: str) -> Tuple[bool, Optional[Any]]:
    """Consume one bar atomically with respect to Store generation reset."""
    if not store._sdk_mode:
        return store._live_bar_queue.pop(dataname)
    with store._sdk_event_drain_lock:
        generation = store._stream_generation
        has_bar, bar, bar_generation = store._live_bar_queue.pop_entry(dataname)
    if (
        has_bar
        and bar_generation is not None
        and (
            bar_generation != generation
            or generation != store._stream_generation
        )
    ):
        store._record_market_drop(
            bar,
            "store_live_bar_generation_changed_during_poll",
            safety_impact="bar_not_delivered_across_store_generations",
            symbol=dataname,
            kind="bar",
        )
        store._mark_live_bar_queue_stale(
            dataname, "store_live_bar_generation_changed_during_poll"
        )
        return False, None
    return has_bar, bar

def poll_live(store, dataname: str) -> Optional[Any]:
    """Poll a live bar, preserving source fields when explicitly requested."""
    if store._service_read_only:
        with store._sdk_api_activity() as admitted:
            if not admitted:
                return None
            api = store._ensure_api_ready()
            bar = api.poll_bar(dataname)
            return None if bar is None else store._copy_or_normalize_bar(bar)
    if store._sdk_mode:
        with store._sdk_api_activity() as admitted:
            if not admitted:
                # Preserve the existing local-only handoff during the
                # first Store start.  Start owns the transition slot (so
                # stop cannot finish concurrently), and no earlier
                # successful generation exists whose bars could be stale.
                # No API readiness or event polling is allowed.
                with store._sdk_start_state_lock:
                    start_in_progress = (
                        store._sdk_start_in_progress
                        and not store._sdk_stop_in_progress
                        and not store._has_successful_sdk_stream_generation
                    )
                if not start_in_progress:
                    return None
                has_queued_bar, bar = store._pop_live_bar_for_generation(dataname)
                if not has_queued_bar:
                    return None
                return cast(Optional[Dict[str, Any]], bar)
            # Admission and the local FIFO handoff form one Store activity:
            # stop cannot finish between the generation check and pop.
            with store._sdk_start_state_lock:
                if (
                    store._has_successful_sdk_stream_generation
                    and not store._started
                ):
                    borrowed_event_error = (
                        store._sdk_borrowed_event_lifecycle_error()
                    )
                    if borrowed_event_error is not None:
                        raise BtApiStoreError(borrowed_event_error)
                    return None
            has_queued_bar, bar = store._pop_live_bar_for_generation(dataname)
            if has_queued_bar:
                return cast(Optional[Dict[str, Any]], bar)
            store._ensure_api_ready()
            store._drain_sdk_events()
            _has_queued_bar, bar = store._pop_live_bar_for_generation(dataname)
    else:
        has_queued_bar, bar = store._pop_live_bar_for_generation(dataname)
        if has_queued_bar:
            return cast(Optional[Dict[str, Any]], bar)
        store._ensure_api_ready()
        store._drain_sdk_events()
        _has_queued_bar, bar = store._pop_live_bar_for_generation(dataname)

    if bar is None:
        return None

    return store._copy_or_normalize_bar(bar)

def has_pending_live_bar(store, dataname: str) -> bool:
    """Return whether a Backtrader completed-bar handoff is queued."""
    return store._live_bar_queue.snapshot(dataname)[0] > 0

def poll_tick(store, dataname: str):
    """Poll a single live tick from the API."""
    if not store._connected:
        return None

    if store._sdk_mode:
        with store._sdk_api_activity() as admitted:
            if not admitted or not store._connected:
                return None
            api = store._ensure_api_ready()
            tick = store._poll_sdk_market_stream(dataname, api)
            if tick is not None:
                store._mark_feed_inflight(tick)
            if tick is not None:
                store._latest_tick_cache.store(dataname, tick)
            return tick

    with store._sdk_api_activity() as admitted:
        if not admitted or not store._connected:
            return None
        api = store._ensure_api_ready()
        if hasattr(api, "poll_tick"):
            tick = api.poll_tick(dataname)
        elif hasattr(api, "get_next_tick"):
            tick = api.get_next_tick(dataname)
        else:
            tick = None
        if tick is not None:
            store._latest_tick_cache.store(dataname, tick)
        return tick

def get_latest_tick_snapshot(store, dataname: str):
    """Return the last consumed tick without issuing market-data I/O."""
    from bt_api_py.instrument_metadata_aliases import find_alias_match

    return store._latest_tick_cache.snapshot(
        dataname,
        find_alias_match=find_alias_match,
    )

def poll_orderbook(store, dataname: str, *, depth: Optional[int] = None):
    """Poll a single live orderbook snapshot from the API."""
    if not store._connected:
        return None

    if store._sdk_mode:
        with store._sdk_api_activity() as admitted:
            if not admitted or not store._connected:
                return None
            api = store._ensure_api_ready()
            book = store._poll_sdk_market_stream(
                dataname,
                api,
                channel="orderbook",
                depth=depth,
            )
            if book is not None:
                store._mark_feed_inflight(book)
            return book

    with store._sdk_api_activity() as admitted:
        if not admitted or not store._connected:
            return None
        api = store._ensure_api_ready()
        if hasattr(api, "poll_orderbook"):
            return api.poll_orderbook(dataname)
        if hasattr(api, "get_next_orderbook"):
            return api.get_next_orderbook(dataname)
        return None

def has_pending_tick(store, dataname: str) -> bool:
    """Return whether the API has queued live ticks for a symbol."""
    if not store._connected:
        return False

    if store._sdk_mode:
        with store._sdk_api_activity() as admitted:
            if not admitted or not store._connected:
                return False
            api = store._ensure_api_ready()
            store._poll_sdk_market_stream(dataname, api, pump_only=True)
            if not store._market_stream_adapter.has_binding(str(dataname), "tick"):
                return False
            depth = store._sdk_market_stream_queue_depth(dataname, "tick")
            store._market_delivery_state.set_state(str(dataname), "tick_queue_depth", depth)
            return depth > 0

    with store._sdk_api_activity() as admitted:
        if not admitted or not store._connected:
            return False
        api = store._ensure_api_ready()
        if hasattr(api, "has_pending_tick"):
            return bool(api.has_pending_tick(dataname))

        live_ticks = getattr(api, "live_ticks", None)
        if live_ticks is not None:
            return bool(live_ticks.get(dataname))

        return False

def is_source_exhausted(store, dataname: str) -> bool:
    """Return explicit EOF for a finite fixture/replay source.

    Absence of the capability always means "still live".  Network clients
    therefore retain their existing idle behavior, while a deterministic
    source can let a feed end naturally after all buffered bars have been
    delivered.
    """

    if not store._connected:
        return False
    with store._sdk_api_activity() as admitted:
        if not admitted or not store._connected:
            return False
        api = store._ensure_api_ready()
        method = getattr(api, "is_source_exhausted", None)
        return bool(method(dataname)) if callable(method) else False

def get_source_event_time_watermark(store, dataname: str):
    """Return a finite source's final event-time watermark, if declared."""

    if not store._connected:
        return None
    with store._sdk_api_activity() as admitted:
        if not admitted or not store._connected:
            return None
        api = store._ensure_api_ready()
        method = getattr(api, "get_source_event_time_watermark", None)
        return method(dataname) if callable(method) else None

def has_pending_orderbook(store, dataname: str) -> bool:
    """Return whether the API has queued live orderbooks for a symbol."""
    if not store._connected:
        return False

    if store._sdk_mode:
        with store._sdk_api_activity() as admitted:
            if not admitted or not store._connected:
                return False
            api = store._ensure_api_ready()
            store._poll_sdk_market_stream(
                dataname, api, channel="orderbook", pump_only=True
            )
            if not store._market_stream_adapter.has_binding(dataname, "orderbook"):
                return False
            return store._sdk_market_stream_queue_depth(dataname, "orderbook") > 0

    with store._sdk_api_activity() as admitted:
        if not admitted or not store._connected:
            return False
        api = store._ensure_api_ready()
        if hasattr(api, "has_pending_orderbook"):
            return bool(api.has_pending_orderbook(dataname))

        live_orderbooks = getattr(api, "live_orderbooks", None)
        if live_orderbooks is not None:
            return bool(live_orderbooks.get(dataname))

        return False

def supports_live_ticks(store, dataname: str) -> bool:
    """Return whether a symbol is configured for live tick streaming."""
    if not store._connected:
        return False

    if store._sdk_mode:
        with store._sdk_api_activity() as admitted:
            if not admitted or not store._connected:
                return False
            api = store._ensure_api_ready()
            return store._market_stream_adapter.supports_channel(
                str(dataname), api, channel="tick", depth=None
            )

    with store._sdk_api_activity() as admitted:
        if not admitted or not store._connected:
            return False
        api = store._ensure_api_ready()
        if hasattr(api, "supports_live_ticks"):
            return bool(api.supports_live_ticks(dataname))

        live_ticks = getattr(api, "live_ticks", None)
        if live_ticks is not None:
            return dataname in live_ticks

        return False

def supports_live_orderbook(store, dataname: str) -> bool:
    """Return whether a symbol is configured for live orderbook streaming."""
    if not store._connected:
        return False

    if store._sdk_mode:
        with store._sdk_api_activity() as admitted:
            if not admitted or not store._connected:
                return False
            api = store._ensure_api_ready()
            return store._market_stream_adapter.supports_channel(
                str(dataname), api, channel="orderbook", depth=None
            )

    with store._sdk_api_activity() as admitted:
        if not admitted or not store._connected:
            return False
        api = store._ensure_api_ready()
        if hasattr(api, "supports_live_orderbook"):
            return bool(api.supports_live_orderbook(dataname))

        live_orderbooks = getattr(api, "live_orderbooks", None)
        if live_orderbooks is not None:
            return dataname in live_orderbooks

        return False

def accept_market_stream_resync(
    store,
    dataname: str,
    channel: str = "tick",
    depth: Optional[int] = None,
    *,
    acknowledge_data_loss: bool,
):
    """Accept one SDK recovery only after an explicit data-loss decision.

    The exact SDK poll result is returned because the SDK may deliver a
    recovery snapshot as part of this call. This method never acknowledges
    recovery implicitly and never converts its event into a bar.
    """
    if type(acknowledge_data_loss) is not bool or acknowledge_data_loss is not True:
        raise BtApiStoreError(
            "market-stream recovery requires explicit data-loss acknowledgement"
        )
    if channel not in {"tick", "orderbook"}:
        raise ValueError("channel must be tick or orderbook")
    depth = store._normalize_orderbook_depth(depth)
    if channel == "tick" and depth is not None:
        raise ValueError("tick market streams cannot request depth")
    with store._sdk_api_activity() as admitted:
        if not admitted:
            raise BtApiStoreError("store_sdk_lifecycle_transition_in_progress")
        api = store._ensure_api_ready()
        result, previous_dropped = store._market_stream_adapter.accept_resync(
            dataname,
            api,
            channel=channel,
            depth=depth,
            acknowledge_data_loss=True,
        )
        store._record_market_stream_queue_state(
            str(dataname), channel, result, previous_dropped
        )
        return result

def _copy_or_normalize_bar(store, bar):
    """Preserve raw values only for callers that explicitly opt in."""
    return store._history_cache.copy_or_normalize_bar(bar)

def _copy_history_bar_sequence(store, bars):
    """Return independent history rows while preserving opted-in immutable PIT maps."""
    return store._history_cache.copy_history_sequence(bars)

@property
def preserve_raw_bars(store) -> bool:
    """Whether this Store preserves source bar fields for strict consumers."""
    return store._history_cache.preserve_raw_bars

def _is_default_history_request(timeframe, compression, since, limit) -> bool:
    return StoreBarHistoryCache.is_default_request(timeframe, compression, since, limit)

def _history_request_key(dataname, timeframe, compression, since, limit):
    return StoreBarHistoryCache.request_key(dataname, timeframe, compression, since, limit)

def _clear_history_query_cache(store, dataname: str) -> None:
    store._history_cache.clear_query_cache(dataname)
