"""Feed tick-quality flags and helpers (moved from base_btapi_feed.py, iter 77 G3a)."""

from __future__ import annotations

import collections
import datetime as _dt
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Optional, Tuple

from ...utils.log_message import get_logger
from ...utils.redaction import redact_diagnostic as _redact_diagnostic
from ._btapi_cohort import _tick_value
from .market_tick_adapter import MARKET_TICK_QUALIFICATION_REASONS

logger = get_logger(__name__)
_LOGGING_HEALTH: "collections.Counter[str]" = collections.Counter()

logger = get_logger(__name__)
_LOGGING_HEALTH: "collections.Counter[str]" = collections.Counter()


def _safe_log(level, message, *args):
    """Keep a failing log sink outside feed control flow."""
    try:
        getattr(logger, level)(_redact_diagnostic(message), *map(_redact_diagnostic, args))
    except Exception:
        # The sink itself failed. Calling it again would escape this guard
        # before its health counter is incremented and disrupt feed callbacks.
        _LOGGING_HEALTH["logging_errors"] += 1


_UTC = _dt.timezone.utc
# China Standard Time has no DST; the published windows keep their own zones.
_SHANGHAI = _dt.timezone(_dt.timedelta(hours=8), "Asia/Shanghai")
_TICK_PRICE_FIELDS = ("price", "last_price")
_MAX_DIAGNOSTIC_TEXT = 128

# Tick quality flags that only concern live-order use of a typed SDK tick
# admitted by ``ingest_market_tick_event`` (iteration 62, D62-27): clock and
# freshness evidence, the SDK's execution verdict and the two age limits.
# They keep such a tick ``execution_eligible=False`` and ``quality="INVALID"``
# but do not stop its data from entering bars, lines and indicators, and do
# not by themselves degrade the feed's continuity status.
_TRADE_ONLY_TICK_FLAGS = frozenset(
    {
        "UPSTREAM_EXECUTION_INELIGIBLE",
        "SOURCE_CLOCK_UNVERIFIED",
        "RECEIVE_CLOCK_UNVERIFIED",
        "FRESHNESS_UNVERIFIED",
        "STREAM_UNREADY",
        "EVENT_TIME_STALE",
        "RECEIVE_TIME_STALE",
    }
) | MARKET_TICK_QUALIFICATION_REASONS

# A Gateway-mode feed without ``qcheck`` waits this long after a poll that
# returned nothing (see ``_load``); a configured ``qcheck`` takes precedence.
_GATEWAY_IDLE_POLL_SECONDS = 0.02

# Iteration 62, D62-38 (user decision 2026-11-06): feed health (LIVE/DELAYED)
# and live-order use gate only on price freshness, the current connection
# without local message loss, quote validity and the trading phase. The flag
# families below describe other dimensions; on an ordinary (non-cohort) feed
# they never degrade the feed by themselves.
#
# Continuity values with which a provider attests the current connection and
# no local message loss (the same values that restore LIVE).
_ATTESTED_CONTINUITY = frozenset({"ok", "continuous", "recovered", "snapshot"})
# Volume accounting (CTP baseline/reset, OKX/Binance trade-id jumps): only
# marks the tick's bar when the continuity is attested; it never blocks orders.
_VOLUME_ACCOUNTING_TICK_FLAGS = frozenset({"VOLUME_INCOMPLETE", "VOLUME_DISCONTINUITY"})
# Quote-shape warnings: a locked book, an empty side, or a one-sided book at
# the snapshot's own limit price is a valid quote. Kept on the tick and as the
# bar's ``quality_warnings``; never a data defect.
_QUOTE_WARNING_TICK_FLAGS = frozenset(
    {
        "LOCKED_BOOK",
        "ZERO_DEPTH",
        "BID_DEPTH_ZERO",
        "ASK_DEPTH_ZERO",
        "LIMIT_LOCKED_UP",
        "LIMIT_LOCKED_DOWN",
    }
)
# Bar construction: the tick cannot enter its bar (bucket already closed or
# behind the event-time watermark, or the first tick of a newer connection or
# subscription scope, whose open bars were invalidated). Not a feed defect.
_BAR_CONSTRUCTION_TICK_FLAGS = frozenset(
    {
        "BUCKET_ALREADY_CLOSED",
        "LATE_AFTER_WATERMARK",
        "CONNECTION_GENERATION_CHANGED",
        "SUBSCRIPTION_EPOCH_CHANGED",
    }
)

# Provider continuity values that leave the feed's healthy LIVE state.
_UNHEALTHY_CONTINUITY = frozenset(
    {"gap", "stale", "disconnected", "checksum_failed", "out_of_order", "invalid"}
)
_BAR_HEALTH_MISSING = object()

# Iteration 62 decision 2: the only flags of a bar that is volume-incomplete
# rather than invalid (its prices come from healthy ticks).
_VOLUME_INCOMPLETE_BAR_FLAGS = frozenset(
    {"VOLUME_INCOMPLETE", "VOLUME_BASELINE", "VOLUME_DISCONTINUITY", "ORDERING_VOLUME_GAP"}
)
_INCOMPLETE_VOLUME_BAR_MODES = ("lines", "notify_only")


def _separates_trade_qualification(tick):
    """Whether the tick came from the qualification-separating SDK ingest path."""
    return type(getattr(tick, "trade_qualified_at_receipt", None)) is bool


def _data_quality_flags(tick):
    """Tick quality flags that describe its data (all flags on other paths).

    Quote-shape warnings are never data defects of a bar (D62-38).
    """
    flags = _tick_value(tick, "quality_flags", default=()) or ()
    if not _separates_trade_qualification(tick):
        return tuple(flag for flag in flags if flag not in _QUOTE_WARNING_TICK_FLAGS)
    return tuple(
        flag
        for flag in flags
        if flag not in _TRADE_ONLY_TICK_FLAGS and flag not in _QUOTE_WARNING_TICK_FLAGS
    )


def _quote_warning_flags(tick):
    """Quote-shape warnings of one tick (D62-38); they never make a bar incomplete."""
    flags = _tick_value(tick, "quality_flags", default=()) or ()
    return tuple(flag for flag in flags if flag in _QUOTE_WARNING_TICK_FLAGS)


def _limit_locked_side(tick, price, bid, ask, bid_size, ask_size):
    """``"UP"``/``"DOWN"`` for a one-sided book at the snapshot's own limit (D62-38).

    Limit up: no ask (missing or non-positive price, zero size) and the bid
    exactly equal to this snapshot's upper limit price; limit down mirrors it.
    The last price must be positive and inside the limits. Anything else (an
    unknown limit, a near miss, both sides missing) is not a limit lock, so
    the missing side's price stays an invalid quote (fail closed).
    """
    if price is None or price <= 0:
        return None
    from ._btapi_feed_time import _finite_market_number

    upper = _finite_market_number(
        _tick_value(tick, "upper_limit_price", "upper_limit", default=None)
    )
    lower = _finite_market_number(
        _tick_value(tick, "lower_limit_price", "lower_limit", default=None)
    )
    bid_missing = bid is None or bid <= 0
    ask_missing = ask is None or ask <= 0
    if (
        ask_missing
        and not bid_missing
        and ask_size == 0
        and upper is not None
        and upper > 0
        and bid == upper
        and price <= upper
        and (lower is None or price >= lower)
    ):
        return "UP"
    if (
        bid_missing
        and not ask_missing
        and bid_size == 0
        and lower is not None
        and lower > 0
        and ask == lower
        and price >= lower
        and (upper is None or price <= upper)
    ):
        return "DOWN"
    return None


def _tick_continuity(tick):
    """Lower-case provider continuity status of one tick; ``"unknown"`` when absent."""
    return str(
        _tick_value(tick, "continuity_status", "continuity", default="unknown") or "unknown"
    ).lower()


def _trade_only_flags(tick):
    """Trade-only flags of an ingest-path tick (none on other paths)."""
    if not _separates_trade_qualification(tick):
        return ()
    flags = _tick_value(tick, "quality_flags", default=()) or ()
    return tuple(flag for flag in flags if flag in _TRADE_ONLY_TICK_FLAGS)


@dataclass(frozen=True)
class FeedLineBarQuality:
    """Quality of the bar at ``[0]`` on a :class:`BtApiFeed`'s lines (iteration 62).

    ``complete`` is False only for a bar that entered the lines with
    incomplete volume (``incomplete_volume_bars="lines"``); its
    ``quality_flags`` then name the volume defect(s). ``volume_complete`` is
    ``None`` when the source did not say (e.g. a provider or history bar).
    ``source`` is the line source label (see ``valuation_mark_sources``).
    """

    complete: bool
    volume_complete: Optional[bool]
    quality_flags: Tuple[str, ...]
    source: str


@dataclass(frozen=True)
class FeedTradeQualification:
    """Whether a :class:`BtApiFeed` may back a live order right now (D62-21).

    ``ok`` holds only when the feed is in LIVE status, its last real-time
    tick was trade-qualified at receipt (source and receive clocks VERIFIED,
    freshness FRESH, SDK execution eligible, event-to-receive latency within
    ``event_time_max_age``), no later tick failed ingestion, and the time
    since that tick's local receipt is within ``receive_time_max_age``.
    ``reasons`` lists finite codes for every failed condition; LIVE status is
    reported separately in ``live`` (D62-15b). Times are timezone-aware UTC.
    """

    ok: bool
    reasons: Tuple[str, ...]
    live: bool
    last_event_time_utc: Optional[_dt.datetime]
    last_received_at_utc: Optional[_dt.datetime]
    receive_age_seconds: Optional[float]
    expires_monotonic_ns: Optional[int] = None
    dispatch_market_ref: Optional[Mapping] = None


# Iteration 67 (D67-11): finite codes for read-only calendar projections.
# Result codes come from the Store's validated query; the Feed only adds its
# own binding/scope state. Any other value is reported as CALENDAR_UNAVAILABLE.
