"""BtApiFeed trading-calendar projection logic (plan-B split, iter 77 G3a).

Plan-B split: the logic lives here as module functions; ``BtApiFeed``
keeps thin delegating methods in ``base_btapi_feed.py``.  Every function
receives the feed instance as its first ``feed`` argument.  This module
does not import the feed class (no import cycle) and owns no state.
"""

from __future__ import annotations

import datetime as _dt
import time as _time
from dataclasses import replace

from ...utils.log_message import get_logger
from ._btapi_feed_calendar import (
    _CALENDAR_WINDOW_MAX_DAYS,
    FeedGatewayCalendarBinding,
    FeedGatewayCalendarRangePolicy,
    FeedTradingCalendarState,
    FeedTradingSession,
    FeedTradingWindowGap,
    FeedTradingWindows,
    _bounded_calendar_reason,
    _FeedCalendarBinding,
    _FeedGatewayQuery,
    _FeedGatewayWindow,
    _retained_coverage_end,
)
from ._btapi_feed_flags import (
    _SHANGHAI,
    _UTC,
)

logger = get_logger(__name__)


def _calendar_query_scope(feed, overrides):
    """Resolve one exact query scope without deriving it from the symbol."""
    store = feed.store or getattr(feed, "_store", None)
    if store is None:
        return None, "STORE_UNAVAILABLE"
    resolved = dict(feed._calendar_scope)
    for name in ("route", "venue", "kind", "product", "contract"):
        value = overrides.get(name)
        if value is not None:
            if type(value) is not str or not value or value != value.strip():
                return None, "INVALID_QUERY_SCOPE"
            resolved[name] = value
    if resolved["route"] is None:
        resolver = getattr(store, "_sdk_exchange", None)
        if callable(resolver):
            try:
                resolved["route"] = resolver(getattr(feed, "_dataname", None))
            except Exception:
                resolved["route"] = None
    if any(resolved[name] is None for name in ("route", "venue", "kind", "product", "contract")):
        return None, "CALENDAR_SCOPE_UNAVAILABLE"
    return (
        resolved["route"],
        resolved["venue"],
        resolved["kind"],
        resolved["product"],
        resolved["contract"],
    ), None


def _calendar_query(feed, scope, trading_day):
    """Query one exact trading day; failures become finite reason codes."""
    store = feed.store or getattr(feed, "_store", None)
    query = getattr(store, "trading_calendar_query", None) if store is not None else None
    if not callable(query):
        return None, "STORE_UNAVAILABLE"
    route, venue, kind, product, contract = scope
    try:
        result = query(
            route,
            venue=venue,
            kind=kind,
            product=product,
            contract=contract,
            trading_day=trading_day,
            mode="SIMULATION_ONLY",
        )
    except Exception:
        return None, "READ_UNAVAILABLE"
    reason = _bounded_calendar_reason(getattr(result, "reason", None))
    if getattr(store, "_gateway_mode", False):
        try:
            from bt_api_py.gateway_strategy_calendar import GatewayCalendarQueryResult

            if type(result) is not GatewayCalendarQueryResult:
                raise ValueError("gateway binding unavailable")
            if result.status != "COMPLETE" and (
                result.binding is None or result.binding["load_status"] != "STALE"
            ):
                return None, reason
            if result.binding is None:
                raise ValueError("gateway binding unavailable")
            values = dict(result.binding)
            for name in ("bound_trading_day", "coverage_start", "coverage_end"):
                values[name] = _dt.date.fromisoformat(values[name])
            binding = FeedGatewayCalendarBinding(
                registration_id=result.registration_id,
                service_epoch=result.service_epoch,
                **values,
            )
            windows = []
            for item in result.windows:
                start = _dt.datetime.fromisoformat(item["start_utc"].replace("Z", "+00:00"))
                end = _dt.datetime.fromisoformat(item["end_utc"].replace("Z", "+00:00"))
                windows.append(
                    _FeedGatewayWindow(
                        window_id=item["window_id"],
                        phase=item["phase"],
                        trading_day=trading_day,
                        start_utc=start,
                        end_utc=end,
                        start_local=start.astimezone(_SHANGHAI),
                        end_local=end.astimezone(_SHANGHAI),
                    )
                )
            return (
                _FeedGatewayQuery(
                    tuple(windows),
                    binding,
                    status="COMPLETE" if result.status == "COMPLETE" else "STALE",
                    reason="EXPLICIT_DATA" if result.status == "COMPLETE" else reason,
                ),
                reason,
            )
        except Exception:
            return None, "READ_UNAVAILABLE"
    if getattr(result, "status", None) != "COMPLETE":
        return None, reason
    return result, reason


def _calendar_binding_from(scope, trading_day, result):
    """Capture one Store-validated COMPLETE result as an immutable binding."""
    try:
        windows = tuple(result.windows)
        source_ids = tuple(result.source_ids)
    except Exception:
        return None
    if (
        type(result.windows) is not tuple
        or type(result.source_ids) is not tuple
        or any(
            type(value) is not str
            for value in (
                result.calendar_ref,
                result.publication_id,
                result.content_sha256,
                result.coverage_status,
                result.environment,
                result.bound,
                result.account_use,
                result.source_classification,
                result.trading_day_transition,
            )
        )
    ):
        return None
    return _FeedCalendarBinding(
        public=FeedTradingCalendarState(
            status="BOUND",
            reason="EXPLICIT_DATA",
            trading_day=trading_day,
            calendar_ref=result.calendar_ref,
            publication_id=result.publication_id,
            content_sha256=result.content_sha256,
            coverage_status=result.coverage_status,
            environment=result.environment,
            bound=result.bound,
            account_use=result.account_use,
            source_ids=source_ids,
            source_classification=result.source_classification,
            coverage_end_utc=_retained_coverage_end(windows),
            gateway_binding=getattr(result, "gateway_binding", None),
        ),
        scope=scope,
        windows=windows,
        version_sha256=result.version_sha256,
        source_ids=source_ids,
        source_classification=result.source_classification,
        trading_day_transition=result.trading_day_transition,
        gateway_binding=getattr(result, "gateway_binding", None),
    )


def trading_calendar_binding(feed):
    """Return this Feed's current calendar binding without any I/O.

    The value is a :class:`FeedTradingCalendarState`: ``UNBOUND`` before
    the first read, ``BOUND`` after a COMPLETE read, ``STALE`` while a
    previous published version is retained after a failed re-read, and
    ``UNAVAILABLE`` when none could be read. A Gateway result is a prior
    observation, reported as STALE until the next explicit query. This
    accessor performs no I/O or source authentication.
    """
    with feed._calendar_lock:
        state = feed._calendar_binding.public
    if state.gateway_binding is not None:
        return replace(state, status="STALE", reason="FRESH_QUERY_REQUIRED", stale=True)
    return state


def refresh_trading_calendar(
    feed,
    trading_day=None,
    *,
    route=None,
    venue=None,
    kind=None,
    product=None,
    contract=None,
    force=False,
):
    """Re-read CURRENT when the qualified trading day advances (D67-05 B).

    ``trading_day`` is an exact ``datetime.date`` and must be supplied by
    the caller (for example from a provider/BT qualified day switch). It is
    never derived from the wall clock or weekday rules. A call for the
    bound day does not re-read unless ``force=True``; a call for an earlier
    day is refused as ``TRADING_DAY_REGRESSION`` so the binding never
    rewinds silently. When the day advances, one Store query reads
    CURRENT; COMPLETE replaces the binding, while failure keeps the
    previous version and reports ``STALE`` with the bounded failure code.
    Gateway instead makes a bounded SDK query on each explicit call; it
    does not reuse local cached windows or fall back to local CURRENT.
    Scope keywords default to the Feed's ``calendar_*`` parameters. The
    method is read-only: it does not write the calendar store or start an
    updater.
    """
    if type(force) is not bool:
        raise TypeError("force must be a bool")
    if trading_day is not None and type(trading_day) is not _dt.date:
        return FeedTradingCalendarState(
            status="UNAVAILABLE", reason="INVALID_QUERY_SCOPE", stale=True
        )
    scope, error = feed._calendar_query_scope(
        {
            "route": route,
            "venue": venue,
            "kind": kind,
            "product": product,
            "contract": contract,
        }
    )
    if error is not None:
        return FeedTradingCalendarState(status="UNAVAILABLE", reason=error)
    store = feed.store or getattr(feed, "_store", None)
    gateway = bool(getattr(store, "_gateway_mode", False))
    with feed._calendar_lock:
        current = feed._calendar_binding
        same_scope = current.scope == scope
        if trading_day is None and same_scope:
            trading_day = current.public.trading_day
        if type(trading_day) is not _dt.date:
            return FeedTradingCalendarState(status="UNAVAILABLE", reason="TRADING_DAY_REQUIRED")
        if not gateway and same_scope and current.public.trading_day is not None:
            if trading_day == current.public.trading_day and not force:
                return replace(current.public, reason="SAME_DAY")
            if trading_day < current.public.trading_day:
                return replace(
                    current.public,
                    status="STALE",
                    reason="TRADING_DAY_REGRESSION",
                    stale=True,
                )
        result, reason = feed._calendar_query(scope, trading_day)
        if result is not None:
            binding = feed._calendar_binding_from(scope, trading_day, result)
            if binding is not None:
                if current.scope != scope or current.public.trading_day is None:
                    bind_reason = "CALENDAR_BOUND"
                elif trading_day > current.public.trading_day:
                    bind_reason = "CALENDAR_ADVANCED"
                else:
                    bind_reason = "CALENDAR_REFRESHED"
                binding = replace(binding, public=replace(binding.public, reason=bind_reason))
                if gateway and binding.gateway_binding.load_status == "STALE":
                    binding = replace(
                        binding,
                        public=replace(
                            binding.public,
                            status="STALE",
                            reason="GATEWAY_BINDING_STALE",
                            stale=True,
                        ),
                    )
                feed._calendar_binding = binding
                return binding.public
            reason = "CALENDAR_UNAVAILABLE"
        if not gateway and same_scope and current.public.trading_day is not None:
            stale = replace(current.public, status="STALE", reason=reason, stale=True)
            feed._calendar_binding = replace(current, public=stale)
            return stale
        unavailable = FeedTradingCalendarState(
            status="UNAVAILABLE", reason=reason, trading_day=trading_day
        )
        feed._calendar_binding = _FeedCalendarBinding(unavailable, scope)
        return unavailable


def trading_session(
    feed,
    at=None,
    *,
    trading_day=None,
    route=None,
    venue=None,
    kind=None,
    product=None,
    contract=None,
):
    """Return this Feed's neutral read-only session projection (D67-11).

    ``trading_day`` is an exact ``datetime.date``. ``at`` may be a
    timezone-aware ``datetime`` (phase/active lookup inside that day's
    windows) or a ``date`` (equivalent to ``trading_day``); leaving both
    unset uses the Feed's bound trading day. A ``datetime`` never derives
    the trading day: overnight windows belong to their published trading
    day, so the day must be bound or supplied. With an explicit day that
    differs from the binding, the day-advance rule above re-reads CURRENT.

    Returns a :class:`FeedTradingSession`. ``COMPLETE`` describes the
    window query; empty windows or an instant outside the returned windows
    do not establish a closed session. A missing or unavailable calendar
    yields ``UNKNOWN`` with no fabricated default session or weekday guess.
    """
    if trading_day is not None and type(trading_day) is not _dt.date:
        return FeedTradingSession("UNKNOWN", "INVALID_QUERY_SCOPE", None)
    if at is not None and type(at) not in (_dt.date, _dt.datetime):
        return FeedTradingSession("UNKNOWN", "INVALID_QUERY_SCOPE", trading_day)
    instant = at if type(at) is _dt.datetime else None
    if type(at) is _dt.date:
        if trading_day is not None and trading_day != at:
            return FeedTradingSession("UNKNOWN", "INVALID_QUERY_SCOPE", trading_day)
        trading_day = at
    if instant is not None and (instant.tzinfo is None or instant.utcoffset() is None):
        return FeedTradingSession("UNKNOWN", "INVALID_QUERY_SCOPE", trading_day)
    scope, error = feed._calendar_query_scope(
        {
            "route": route,
            "venue": venue,
            "kind": kind,
            "product": product,
            "contract": contract,
        }
    )
    if error is not None:
        return FeedTradingSession("UNKNOWN", error, trading_day)
    with feed._calendar_lock:
        binding = feed._calendar_binding
    if trading_day is None and binding.scope == scope:
        trading_day = binding.public.trading_day
    if trading_day is None:
        return FeedTradingSession("UNKNOWN", "TRADING_DAY_REQUIRED", None)
    store = feed.store or getattr(feed, "_store", None)
    gateway = bool(getattr(store, "_gateway_mode", False))
    if gateway or binding.scope != scope or binding.public.trading_day != trading_day:
        feed.refresh_trading_calendar(
            trading_day,
            route=route,
            venue=venue,
            kind=kind,
            product=product,
            contract=contract,
        )
        with feed._calendar_lock:
            binding = feed._calendar_binding
    state = binding.public
    if (
        binding.scope != scope
        or state.trading_day != trading_day
        or state.status not in ("BOUND", "STALE")
    ):
        return FeedTradingSession(
            status="UNKNOWN",
            reason=state.reason,
            trading_day=trading_day,
            stale=state.stale,
        )
    phase, active, active_window = "unknown", None, None
    reason = "EXPLICIT_DATA" if binding.windows else "NO_WINDOWS_RETURNED"
    gateway_stale = gateway and state.stale
    if gateway_stale:
        reason = "GATEWAY_BINDING_STALE"
    if instant is not None and not gateway_stale:
        moment = instant.astimezone(_UTC)
        for window in binding.windows:
            if window.start_utc <= moment < window.end_utc:
                active_window = window
                break
        if active_window is not None:
            phase, active = active_window.phase, True
        elif binding.windows:
            reason = "INSTANT_OUTSIDE_WINDOWS"
    return FeedTradingSession(
        status="STALE" if gateway_stale else "COMPLETE",
        reason=reason,
        trading_day=trading_day,
        phase=phase,
        active=active,
        active_window=active_window,
        windows=binding.windows,
        calendar_ref=state.calendar_ref,
        publication_id=state.publication_id,
        content_sha256=state.content_sha256,
        version_sha256=binding.version_sha256,
        coverage_status=state.coverage_status,
        source_ids=binding.source_ids,
        source_classification=binding.source_classification,
        environment=state.environment,
        bound=state.bound,
        account_use=state.account_use,
        stale=state.stale,
        trading_day_transition=binding.trading_day_transition,
        gateway_binding=binding.gateway_binding,
    )


def _gateway_calendar_windows(feed, scope, start_utc, end_utc):
    """Project a single SDK-validated fixed-view range without re-querying days."""
    store = feed.store or getattr(feed, "_store", None)
    reader = getattr(store, "trading_calendar_windows", None)
    if not callable(reader):
        return FeedTradingWindows(
            "UNKNOWN", "CAPABILITY_UNAVAILABLE", start_utc, end_utc, incomplete=True
        )
    route, venue, kind, product, contract = scope
    try:
        result = reader(
            route,
            venue=venue,
            kind=kind,
            product=product,
            contract=contract,
            start_utc=start_utc,
            end_utc=end_utc,
            mode="SIMULATION_ONLY",
        )
        from bt_api_py.gateway_strategy_calendar import GatewayCalendarWindowsResult

        if type(result) is not GatewayCalendarWindowsResult:
            reason = _bounded_calendar_reason(getattr(result, "reason", None))
            return FeedTradingWindows("UNKNOWN", reason, start_utc, end_utc, incomplete=True)
        binding = None
        if result.binding is not None:
            values = dict(result.binding)
            for name in ("bound_trading_day", "coverage_start", "coverage_end"):
                values[name] = _dt.date.fromisoformat(values[name])
            binding = FeedGatewayCalendarBinding(
                registration_id=result.registration_id, service_epoch=result.service_epoch, **values
            )
        policy = None
        if result.policy is not None:
            values = dict(result.policy)
            for name in ("first_owner_day", "last_owner_day"):
                if values[name] is not None:
                    values[name] = _dt.date.fromisoformat(values[name])
            policy = FeedGatewayCalendarRangePolicy(**values)
        gaps = tuple(
            FeedTradingWindowGap(
                _dt.date.fromisoformat(item["trading_day"]), None, None, item["reason"]
            )
            for item in result.gaps
        )
        windows = []
        for item in result.windows:
            start = _dt.datetime.fromisoformat(item["start_utc"].replace("Z", "+00:00"))
            end = _dt.datetime.fromisoformat(item["end_utc"].replace("Z", "+00:00"))
            windows.append(
                _FeedGatewayWindow(
                    window_id=item["window_id"],
                    phase=item["phase"],
                    trading_day=_dt.date.fromisoformat(item["trading_day"]),
                    start_utc=start,
                    end_utc=end,
                    start_local=start.astimezone(_SHANGHAI),
                    end_local=end.astimezone(_SHANGHAI),
                )
            )
        stale = binding is not None and binding.load_status == "STALE"
        status = "UNKNOWN" if result.status != "COMPLETE" else "STALE" if stale else "COMPLETE"
        reason = (
            _bounded_calendar_reason(result.reason)
            if status == "UNKNOWN"
            else "GATEWAY_BINDING_STALE" if stale else "EXPLICIT_DATA"
        )
        return FeedTradingWindows(
            status,
            reason,
            start_utc,
            end_utc,
            windows=tuple(windows),
            gaps=gaps,
            calendar_ref=binding.calendar_ref if binding else None,
            publication_id=binding.publication_id if binding else None,
            content_sha256=binding.content_sha256 if binding else None,
            coverage_status=binding.coverage_status if binding else "UNKNOWN",
            stale=stale,
            incomplete=result.status != "COMPLETE",
            gateway_binding=binding,
            gateway_policy=policy,
        )
    except Exception:
        return FeedTradingWindows(
            "UNKNOWN", "READ_UNAVAILABLE", start_utc, end_utc, incomplete=True
        )


def trading_windows(
    feed,
    start,
    end,
    *,
    route=None,
    venue=None,
    kind=None,
    product=None,
    contract=None,
    simulation_closure=None,
    range_policy=None,
):
    """Return published windows intersecting ``[start, end)`` in UTC (D67-11).

    ``start``/``end`` are timezone-aware datetimes; the range is half-open
    and converted to UTC. Direct reads query bounded ``Asia/Shanghai``
    local dates; Gateway uses one bounded RPC against a fixed view and its
    declared simulation policy. Windows keep their original half-open
    boundaries and are returned only when they intersect the range.

    Returns a :class:`FeedTradingWindows`: direct reads without an explicit
    simulation closure are ``PARTIAL`` because a later trading day may own
    an earlier night session. With explicit closure and range policy, the SDK
    may return structurally complete data under that unverified declaration.
    ``PARTIAL`` also carries ``gaps`` for incomplete direct reads,
    ``STALE`` for an explicitly stale Gateway view, and ``UNKNOWN`` for
    an unanswered Gateway day or unavailable calendar. A concurrent version
    change across days discards the whole read as
    ``CONFIGURATION_CHANGED`` instead of mixing versions. Gateway makes one
    SDK call with a five-second total timeout and never reuses local cached
    windows. The policy is a deployment declaration, not source proof. This
    read-only method never changes the Feed's day binding.
    """
    if (
        type(start) is not _dt.datetime
        or type(end) is not _dt.datetime
        or start.tzinfo is None
        or end.tzinfo is None
        or start.utcoffset() is None
        or end.utcoffset() is None
        or start >= end
    ):
        return FeedTradingWindows("UNKNOWN", "INVALID_QUERY_RANGE", None, None)
    start_utc = start.astimezone(_UTC)
    end_utc = end.astimezone(_UTC)
    scope, error = feed._calendar_query_scope(
        {
            "route": route,
            "venue": venue,
            "kind": kind,
            "product": product,
            "contract": contract,
        }
    )
    if error is not None:
        return FeedTradingWindows("UNKNOWN", error, start_utc, end_utc)
    store = feed.store or getattr(feed, "_store", None)
    gateway = bool(getattr(store, "_gateway_mode", False))
    if gateway:
        if simulation_closure is not None or range_policy is not None:
            return FeedTradingWindows(
                "UNKNOWN", "INVALID_QUERY_SCOPE", start_utc, end_utc, incomplete=True
            )
        return feed._gateway_calendar_windows(scope, start_utc, end_utc)
    if simulation_closure is not None or range_policy is not None:
        if simulation_closure is None or range_policy is None:
            return FeedTradingWindows(
                "UNKNOWN", "CLOSURE_UNAVAILABLE", start_utc, end_utc, incomplete=True
            )
        query = getattr(store, "trading_calendar_range_query", None)
        if not callable(query):
            return FeedTradingWindows(
                "UNKNOWN", "CAPABILITY_UNAVAILABLE", start_utc, end_utc, incomplete=True
            )
        try:
            from bt_api_py.trading_calendar_direct_range import TradingCalendarDirectRange
            from bt_api_py.trading_calendar_runtime_status import TradingCalendarQueryWindow

            route, venue, kind, product, contract = scope
            result = query(
                route,
                venue=venue,
                kind=kind,
                product=product,
                contract=contract,
                start_utc=start_utc,
                end_utc=end_utc,
                closure=simulation_closure,
                policy=range_policy,
                mode="SIMULATION_ONLY",
            )
            if type(result) is not TradingCalendarDirectRange or result.status != "COMPLETE":
                reason = _bounded_calendar_reason(getattr(result, "reason", None))
                return FeedTradingWindows("UNKNOWN", reason, start_utc, end_utc, incomplete=True)
            if (
                result.reason != "EXPLICIT_DATA"
                or result.environment != "SIMULATION_ONLY"
                or result.bound != "NOT_BOUND"
                or result.account_use != "NOT_AUTHORIZED"
                or result.source_authentication != "NOT_PROVEN"
                or result.closure_assumption != "CALLER_DECLARED_SIMULATION_ONLY"
                or type(result.windows) is not tuple
                or any(
                    type(w) is not TradingCalendarQueryWindow
                    or not (w.start_utc < end_utc and w.end_utc > start_utc)
                    for w in result.windows
                )
            ):
                raise ValueError("invalid direct calendar range")
            return FeedTradingWindows(
                "COMPLETE",
                "EXPLICIT_DATA",
                start_utc,
                end_utc,
                windows=result.windows,
                calendar_ref=result.calendar_ref,
                publication_id=result.publication_id,
                content_sha256=result.content_sha256,
                coverage_status=result.coverage_status,
                source_ids=result.source_ids,
                source_classification=result.source_classification,
                environment=result.environment,
                bound=result.bound,
                account_use=result.account_use,
                direct_policy=range_policy,
                closure_assumption=result.closure_assumption,
            )
        except Exception:
            return FeedTradingWindows(
                "UNKNOWN", "READ_UNAVAILABLE", start_utc, end_utc, incomplete=True
            )
    first = start_utc.astimezone(_SHANGHAI).date()
    last = (end_utc - _dt.timedelta(microseconds=1)).astimezone(_SHANGHAI).date()
    if (last - first).days + 1 > _CALENDAR_WINDOW_MAX_DAYS:
        return FeedTradingWindows("UNKNOWN", "RANGE_TOO_LARGE", start_utc, end_utc)
    with feed._calendar_lock:
        binding = feed._calendar_binding
    days = [first + _dt.timedelta(days=offset) for offset in range((last - first).days + 1)]
    cached = (
        binding
        if (
            not gateway
            and binding.scope == scope
            and binding.public.trading_day in days
            and binding.public.status in ("BOUND", "STALE")
        )
        else None
    )
    windows, gaps = [], []
    identity, metadata = None, None
    complete_days = 0
    stale = False
    for day in days:
        if cached is not None and cached.public.trading_day == day:
            day_windows = cached.windows
            day_identity = (
                cached.public.calendar_ref,
                cached.public.publication_id,
            )
            day_metadata = (
                cached.public.calendar_ref,
                cached.public.publication_id,
                cached.public.content_sha256,
                cached.public.coverage_status,
                cached.source_ids,
                cached.source_classification,
                cached.public.environment,
                cached.public.bound,
                cached.public.account_use,
            )
            stale = stale or cached.public.stale
        else:
            result, reason = feed._calendar_query(scope, day)
            if result is None:
                gaps.append(FeedTradingWindowGap(day, None, None, reason))
                if gateway:
                    return FeedTradingWindows(
                        "UNKNOWN", reason, start_utc, end_utc, gaps=tuple(gaps)
                    )
                continue
            if gateway and result.status != "COMPLETE":
                return FeedTradingWindows(
                    "UNKNOWN",
                    result.reason,
                    start_utc,
                    end_utc,
                    gaps=(FeedTradingWindowGap(day, None, None, result.reason),),
                    calendar_ref=result.calendar_ref,
                    publication_id=result.publication_id,
                    content_sha256=result.content_sha256,
                    coverage_status=result.coverage_status,
                    source_ids=result.source_ids,
                    source_classification=result.source_classification,
                    environment=result.environment,
                    bound=result.bound,
                    account_use=result.account_use,
                    stale=True,
                    incomplete=True,
                    gateway_binding=result.gateway_binding,
                )
            try:
                day_windows = tuple(result.windows)
                day_source_ids = tuple(result.source_ids)
            except Exception:
                gaps.append(FeedTradingWindowGap(day, None, None, "CALENDAR_UNAVAILABLE"))
                continue
            day_identity = (
                result.gateway_binding if gateway else (result.calendar_ref, result.publication_id)
            )
            if gateway:
                stale = stale or result.gateway_binding.load_status == "STALE"
            day_metadata = (
                result.calendar_ref,
                result.publication_id,
                result.content_sha256,
                result.coverage_status,
                day_source_ids,
                result.source_classification,
                result.environment,
                result.bound,
                result.account_use,
            )
        if identity is None:
            identity, metadata = day_identity, day_metadata
        elif day_identity != identity:
            # A concurrent CURRENT change must not mix two versions.
            return FeedTradingWindows("UNKNOWN", "CONFIGURATION_CHANGED", start_utc, end_utc)
        complete_days += 1
        for window in day_windows:
            if window.start_utc < end_utc and window.end_utc > start_utc:
                windows.append(window)
    windows.sort(key=lambda window: (window.start_utc, window.end_utc, window.window_id))
    if not complete_days:
        return FeedTradingWindows(
            "UNKNOWN",
            gaps[0].reason if gaps else "CALENDAR_UNAVAILABLE",
            start_utc,
            end_utc,
            gaps=tuple(gaps),
        )
    (
        calendar_ref,
        publication_id,
        content_sha256,
        coverage_status,
        source_ids,
        source_classification,
        environment,
        bound,
        account_use,
    ) = metadata
    # The direct SDK interface only answers queries for a specified trading
    # day; it does not attest which later days may own a window overlapping
    # this range.  A successful query of all natural dates is not a closure
    # proof, including for an empty result or a long holiday.
    gaps.append(FeedTradingWindowGap(None, start_utc, end_utc, "CLOSURE_UNAVAILABLE"))
    return FeedTradingWindows(
        status="PARTIAL" if gaps else "STALE" if stale and gateway else "COMPLETE",
        reason=(
            "RANGE_PARTIAL"
            if gaps
            else "GATEWAY_BINDING_STALE" if stale and gateway else "EXPLICIT_DATA"
        ),
        start_utc=start_utc,
        end_utc=end_utc,
        windows=tuple(windows),
        gaps=tuple(gaps),
        calendar_ref=calendar_ref,
        publication_id=publication_id,
        content_sha256=content_sha256,
        coverage_status=coverage_status,
        source_ids=source_ids,
        source_classification=source_classification,
        environment=environment,
        bound=bound,
        account_use=account_use,
        stale=stale,
        gateway_binding=identity if gateway else None,
        incomplete=bool(gaps),
    )


def instrument_status_observation(feed, *, timeout_seconds=5.0):
    """Read only this active Gateway binding; the result grants no trading authority.

    Before a Gateway subscription is bound, or after it is cleared, there
    is no exact instrument to put in the SDK result and ValueError is raised.
    An existing binding that becomes invalid returns SDK UNAVAILABLE.
    """
    from ...stores.btapistore.base_btapi_store import BaseBtApiStore
    from ...stores.btapistore.btapistore import BtApiStore
    from ...stores.btapistore.gateway_instrument_status import (
        detached_instrument,
        detached_result,
        unavailable,
        validate_timeout,
    )
    from ...stores.direct_btapi_store import DirectBtApiStore
    from .gateway_market_adapter import GatewayMarketAdapter

    timeout = validate_timeout(timeout_seconds)
    adapter = feed.__dict__.get("_gateway_market_adapter")
    if type(adapter) is not GatewayMarketAdapter:
        raise ValueError("GATEWAY_INSTRUMENT_BINDING_UNAVAILABLE")
    try:
        key = detached_instrument(adapter._key.instrument)
    except Exception:
        raise ValueError("GATEWAY_INSTRUMENT_BINDING_UNAVAILABLE") from None
    deadline = _time.monotonic() + timeout
    store = feed.store
    symbol = feed._dataname
    try:
        if (
            not isinstance(store, BaseBtApiStore)
            or isinstance(store, DirectBtApiStore)
            or feed._session_active is not True
            or type(symbol) is not str
            or symbol not in (key.instrument_id, key.native_symbol)
            or not adapter.matches(store, feed, key)
        ):
            return unavailable(key)
        config = store.gateway_strategy_config
        route = config.exchange_name
        remaining = deadline - _time.monotonic()
        if remaining <= 0:
            return unavailable(key)
        result = BtApiStore.gateway_instrument_status(store, route, key, timeout_seconds=remaining)
        checked = detached_result(result, key)
        if (
            _time.monotonic() >= deadline
            or feed.store is not store
            or feed._dataname != symbol
            or feed._session_active is not True
            or feed.__dict__.get("_gateway_market_adapter") is not adapter
            or store.gateway_strategy_config is not config
            or config.exchange_name != route
            or not adapter.matches(store, feed, key)
        ):
            return unavailable(key)
        return checked
    except Exception:
        return unavailable(key)
