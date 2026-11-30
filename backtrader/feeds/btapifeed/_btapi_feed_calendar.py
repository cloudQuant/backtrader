"""Feed trading-calendar state projections (moved from base_btapi_feed.py, iter 77 G3a)."""

from __future__ import annotations

import datetime as _dt
from dataclasses import dataclass
from typing import Optional, Tuple

_CALENDAR_REASON_CODES = frozenset(
    {
        "CALENDAR_ADVANCED",
        "CALENDAR_BOUND",
        "CALENDAR_REFRESHED",
        "CALENDAR_SCOPE_UNAVAILABLE",
        "CALENDAR_UNAVAILABLE",
        "DAY_OUT_OF_RANGE",
        "CLOSURE_UNAVAILABLE",
        "CONTRADICTORY_DATA",
        "FRESH_QUERY_REQUIRED",
        "GATEWAY_BINDING_STALE",
        "INVALID_RESULT",
        "OWNER_CHANGED",
        "OWNER_DATA_UNAVAILABLE",
        "OUT_OF_SCOPE",
        "PAST_OWNER_OVERLAP",
        "POLICY_CONTRADICTED",
        "POLICY_UNAVAILABLE",
        "QUERY_UNAVAILABLE",
        "SOURCE_UNAVAILABLE",
        "STORE_CHANGED",
        "CAPABILITY_UNAVAILABLE",
        "CONFIGURATION_CHANGED",
        "COVERAGE_UNAVAILABLE",
        "CURRENT_UNAVAILABLE",
        "EXPLICIT_DATA",
        "INVALID_QUERY_RANGE",
        "INVALID_QUERY_SCOPE",
        "NOT_BOUND",
        "PROVIDER_UNAVAILABLE",
        "RANGE_PARTIAL",
        "RANGE_TOO_LARGE",
        "READ_UNAVAILABLE",
        "ROUTE_SET_CHANGED",
        "ROUTE_UNAVAILABLE",
        "ROUTE_UNCONFIGURED",
        "SAME_DAY",
        "SCOPE_OR_DATA_UNAVAILABLE",
        "SIMULATION_MODE_REQUIRED",
        "STORE_UNAVAILABLE",
        "TRADING_DAY_REGRESSION",
        "TRADING_DAY_REQUIRED",
    }
)
# One trading_windows call queries at most this many local calendar dates; the
# bound is explicit instead of scanning an unbounded range.
_CALENDAR_WINDOW_MAX_DAYS = 32


def _bounded_calendar_reason(value, default="CALENDAR_UNAVAILABLE"):
    """Accept only this module's finite reason vocabulary."""
    return value if type(value) is str and value in _CALENDAR_REASON_CODES else default


def _retained_coverage_end(windows):
    """Last retained window end, or ``None`` when the binding has no windows."""
    end = None
    for window in windows:
        value = getattr(window, "end_utc", None)
        if type(value) is _dt.datetime and value.utcoffset() is not None:
            if end is None or value > end:
                end = value
    return end


@dataclass(frozen=True)
class FeedTradingCalendarState:
    """Read-only state of this Feed's per-process calendar binding (D67-11).

    ``status`` is ``UNBOUND`` before the first read, ``BOUND`` after a
    COMPLETE query, ``STALE`` when a re-read failed and the previous published
    version was retained, and ``UNAVAILABLE`` when no published version could
    be read. ``stale`` is True only while a retained version is being
    reported. ``source_ids``/``source_classification`` are the whole-result
    source references the Store validated, and ``coverage_end_utc`` is the
    last retained window end (``None`` when the binding has no windows: an
    explicit unknown, never a guess). ``bound``/``account_use`` remain
    ``NOT_BOUND``/``NOT_AUTHORIZED``: an observation never binds a strategy or
    authorizes trading.
    """

    status: str = "UNBOUND"
    reason: str = "NOT_BOUND"
    trading_day: Optional[_dt.date] = None
    calendar_ref: Optional[str] = None
    publication_id: Optional[str] = None
    content_sha256: Optional[str] = None
    coverage_status: str = "UNKNOWN"
    stale: bool = False
    environment: str = "SIMULATION_ONLY"
    bound: str = "NOT_BOUND"
    account_use: str = "NOT_AUTHORIZED"
    source_ids: Tuple[str, ...] = ()
    source_classification: str = "UNVERIFIED"
    coverage_end_utc: Optional[_dt.datetime] = None
    gateway_binding: Optional[FeedGatewayCalendarBinding] = None


_UNBOUND_CALENDAR = FeedTradingCalendarState()


@dataclass(frozen=True)
class FeedGatewayCalendarBinding:
    """Observed simulation binding identity, without source or trade authority."""

    registration_id: str
    service_epoch: str
    route: str
    source_generation: str
    bound_trading_day: _dt.date
    calendar_ref: str
    publication_id: str
    content_sha256: str
    coverage_manifest_sha256: str
    binding_sha256: str
    version_sha256: str
    coverage_status: str
    coverage_start: _dt.date
    coverage_end: _dt.date
    load_status: str
    data_origin: str
    source_authentication: str = "NOT_PROVEN"
    trade_authorization: str = "NONE"


@dataclass(frozen=True)
class FeedGatewayCalendarRangePolicy:
    """Bounded server declaration, not authenticated venue-day evidence."""

    policy_id: str
    declaration: str
    max_advance_days: int
    max_spill_days: int
    first_owner_day: Optional[_dt.date]
    last_owner_day: Optional[_dt.date]


@dataclass(frozen=True)
class FeedTradingSession:
    """Neutral session projection of one Feed-bound calendar scope (D67-11).

    ``status`` is ``COMPLETE`` only when a published calendar version answered
    for the exact trading day. An empty ``windows`` tuple does not prove a
    closed day. For an ``at`` instant inside a returned window, ``phase`` is
    that window's phase and ``active`` is True. Otherwise ``phase`` is
    ``unknown`` and ``active`` is None. ``stale`` reports that the answer came
    from a retained version after a failed re-read. No field here proves source
    identity, runtime binding or trading authority.
    """

    status: str
    reason: str
    trading_day: Optional[_dt.date]
    phase: str = "unknown"
    active: Optional[bool] = None
    active_window: Optional[object] = None
    windows: Tuple[object, ...] = ()
    calendar_ref: Optional[str] = None
    publication_id: Optional[str] = None
    content_sha256: Optional[str] = None
    version_sha256: Optional[str] = None
    coverage_status: str = "UNKNOWN"
    source_ids: Tuple[str, ...] = ()
    source_classification: str = "UNVERIFIED"
    environment: str = "SIMULATION_ONLY"
    bound: str = "NOT_BOUND"
    account_use: str = "NOT_AUTHORIZED"
    stale: bool = False
    trading_day_transition: str = "NOT_PROVEN"
    gateway_binding: Optional[FeedGatewayCalendarBinding] = None


@dataclass(frozen=True)
class FeedTradingWindowGap:
    """One candidate trading day the published calendar could not answer."""

    trading_day: Optional[_dt.date]
    start_utc: Optional[_dt.datetime]
    end_utc: Optional[_dt.datetime]
    reason: str


@dataclass(frozen=True)
class FeedTradingWindows:
    """UTC half-open window projection of one Feed-bound calendar scope (D67-11).

    ``status`` is ``COMPLETE`` only when the owner-day range is proven,
    ``PARTIAL`` for a direct read lacking that closure, ``STALE`` for a
    Gateway snapshot explicitly reported stale, and ``UNKNOWN`` when a range
    cannot be verified. Direct reads enumerate local dates; Gateway uses one pinned
    range result with its explicitly declared simulation policy. Returned
    windows keep their original boundaries and intersect the range.
    """

    status: str
    reason: str
    start_utc: Optional[_dt.datetime]
    end_utc: Optional[_dt.datetime]
    windows: Tuple[object, ...] = ()
    gaps: Tuple[FeedTradingWindowGap, ...] = ()
    calendar_ref: Optional[str] = None
    publication_id: Optional[str] = None
    content_sha256: Optional[str] = None
    coverage_status: str = "UNKNOWN"
    source_ids: Tuple[str, ...] = ()
    source_classification: str = "UNVERIFIED"
    environment: str = "SIMULATION_ONLY"
    bound: str = "NOT_BOUND"
    account_use: str = "NOT_AUTHORIZED"
    stale: bool = False
    incomplete: bool = False
    gateway_binding: Optional[FeedGatewayCalendarBinding] = None
    gateway_policy: Optional[FeedGatewayCalendarRangePolicy] = None
    direct_policy: Optional[object] = None
    closure_assumption: Optional[str] = None


@dataclass(frozen=True)
class _FeedGatewayWindow:
    window_id: str
    phase: str
    trading_day: _dt.date
    start_utc: _dt.datetime
    end_utc: _dt.datetime
    start_local: _dt.datetime
    end_local: _dt.datetime
    interval_semantics: str = "START_INCLUSIVE_END_EXCLUSIVE"


@dataclass(frozen=True)
class _FeedGatewayQuery:
    """BT projection of the distinct SDK Gateway DTO."""

    windows: Tuple[_FeedGatewayWindow, ...]
    gateway_binding: FeedGatewayCalendarBinding
    status: str = "COMPLETE"
    reason: str = "EXPLICIT_DATA"
    source_ids: Tuple[str, ...] = ()
    source_classification: str = "UNVERIFIED"
    environment: str = "SIMULATION_ONLY"
    bound: str = "NOT_BOUND"
    account_use: str = "NOT_AUTHORIZED"
    trading_day_transition: str = "NOT_PROVEN"

    @property
    def calendar_ref(self):
        return self.gateway_binding.calendar_ref

    @property
    def publication_id(self):
        return self.gateway_binding.publication_id

    @property
    def content_sha256(self):
        return self.gateway_binding.content_sha256

    @property
    def version_sha256(self):
        return self.gateway_binding.version_sha256

    @property
    def coverage_status(self):
        return self.gateway_binding.coverage_status


@dataclass(frozen=True)
class _FeedCalendarBinding:
    """One Feed-local binding: public state, exact query scope and its windows."""

    public: FeedTradingCalendarState = _UNBOUND_CALENDAR
    scope: Tuple[str, ...] = ()
    windows: Tuple[object, ...] = ()
    version_sha256: Optional[str] = None
    source_ids: Tuple[str, ...] = ()
    source_classification: str = "UNVERIFIED"
    trading_day_transition: str = "NOT_PROVEN"
    gateway_binding: Optional[FeedGatewayCalendarBinding] = None
