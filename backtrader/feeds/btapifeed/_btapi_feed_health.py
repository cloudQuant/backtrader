"""BtApiFeed health and quality projection logic (plan-B split, iter 77 G3a).

Plan-B split: the logic lives here as module functions; ``BtApiFeed``
keeps thin delegating methods in ``base_btapi_feed.py``.  Every function
receives the feed instance as its first ``feed`` argument.  This module
does not import the feed class (no import cycle) and owns no state.
"""

from __future__ import annotations

import datetime as _dt
import math
import time as _time
from collections.abc import Mapping
from types import SimpleNamespace

from ._btapi_feed_flags import (
    FeedLineBarQuality,
    _ATTESTED_CONTINUITY,
    _BAR_HEALTH_MISSING,
    FeedTradeQualification,
    _UNHEALTHY_CONTINUITY,
    _UTC,
    _safe_log,
    _LOGGING_HEALTH,
    _separates_trade_qualification,
    _tick_continuity,
)
from ._btapi_cohort import _tick_value
from ...utils.log_message import throttled_warning
from ._btapi_feed_time import _as_utc_datetime, _set_tick_value
from ...dataseries import TimeFrame
from ...utils import date2num
from ...utils.bar_projection import normalize_bar as _normalize_bar
from ...utils.redaction import redact_diagnostic as _redact_diagnostic
from ...utils.log_message import get_logger

logger = get_logger("backtrader.feeds.btapifeed.base_btapi_feed")


def bar_integrity_counts(feed):
    """Counts of dropped bars, including unknown and unfinished finality."""
    return dict(feed._bar_integrity)


def tick_ingest_error_counts(feed):
    """Counts of real-time SDK ticks dropped per finite ingestion error code.

    ``OUT_OF_ORDER_EVENT_TIME`` counts ticks dropped because their exchange
    time went backwards (D62-38).
    """
    return dict(feed._tick_ingest_errors)


def _record_tick_ingest_error(feed, event, code):
    """Drop one SDK tick that cannot enter data lines (D62-27).

    The tick is never projected with a substituted time. The feed stays
    non-tradable until a later tick is admitted; the drop is counted,
    closed in Store accounting, and logged through the throttled logger
    (full message once per code, repeats summarized).
    """
    feed._tick_ingest_errors[code] += 1
    feed._tick_trade_state = (feed._tick_trade_state[0], code)
    instrument = event.key.instrument
    feed._mark_event_dropped(
        SimpleNamespace(symbol=instrument.instrument_id, key=event.key, cursor=event.cursor),
        code.lower(),
    )
    try:
        throttled_warning(
            logger,
            "btapifeed.tick_ingest_error." + code,
            "btapifeed: dropped real-time tick for %s: %s",
            _redact_diagnostic(feed._dataname),
            code,
            exc_info=False,
        )
    except Exception:
        _LOGGING_HEALTH["logging_errors"] += 1


def _drop_regressed_tick(feed, tick):
    """Drop one real-time tick whose exchange time went backwards (D62-38).

    Counted under ``OUT_OF_ORDER_EVENT_TIME`` in
    :meth:`tick_ingest_error_counts`, closed in Store accounting and logged
    through the throttled logger. It is not dispatched, does not enter a
    bar, does not move the event-time watermark and does not replace the
    last admitted tick's trade qualification.
    """
    code = "OUT_OF_ORDER_EVENT_TIME"
    feed._tick_ingest_errors[code] += 1
    feed._mark_event_dropped(tick, code.lower())
    try:
        throttled_warning(
            logger,
            "btapifeed.tick_ingest_error." + code,
            "btapifeed: dropped real-time tick for %s: %s",
            _redact_diagnostic(feed._dataname),
            code,
            exc_info=False,
        )
    except Exception:
        _LOGGING_HEALTH["logging_errors"] += 1


def _bar_health_failure(bar):
    """Return a finite reason when a bar carries invalid continuity evidence."""
    getter = (
        bar.get
        if isinstance(bar, Mapping)
        else lambda name, default=None: getattr(bar, name, default)
    )
    try:
        stale = getter("stale", _BAR_HEALTH_MISSING)
    except Exception:
        return "invalid_bar_health_marker"
    if stale is not _BAR_HEALTH_MISSING:
        if type(stale) is not bool:
            return "invalid_bar_health_marker"
        if stale:
            return "stale_source_bar"

    try:
        continuity = getter("continuity_status", _BAR_HEALTH_MISSING)
        if continuity is _BAR_HEALTH_MISSING:
            continuity = getter("continuity", _BAR_HEALTH_MISSING)
    except Exception:
        return "invalid_bar_health_marker"
    if continuity is _BAR_HEALTH_MISSING or continuity is None:
        return None
    if type(continuity) is not str:
        return "invalid_bar_health_marker"
    if continuity.strip().lower() in _UNHEALTHY_CONTINUITY:
        return "noncontinuous_source_bar"
    return None


def _live_store_health_failure(feed):
    """Read optional Store readiness without breaking legacy Store adapters."""
    store = feed.store or getattr(feed, "_store", None)
    if store is None:
        return None

    readiness = getattr(store, "is_stream_ready", None)
    if callable(readiness):
        try:
            ready = readiness(feed._dataname)
        except Exception:
            return "store_stream_health_unavailable"
        if type(ready) is not bool:
            return "store_stream_health_invalid"
        return None if ready else "store_stream_not_ready"

    health_reader = getattr(store, "get_stream_health", None)
    if not callable(health_reader):
        # Older and simple Store implementations expose no health API;
        # explicit per-bar markers are still checked by _publish_bar.
        return None
    try:
        health = health_reader(feed._dataname)
    except Exception:
        return "store_stream_health_unavailable"
    if not isinstance(health, Mapping):
        return "store_stream_health_invalid"

    stale = health.get("stale", _BAR_HEALTH_MISSING)
    continuity = health.get("continuity_status", health.get("continuity", _BAR_HEALTH_MISSING))
    if stale is not _BAR_HEALTH_MISSING and type(stale) is not bool:
        return "store_stream_health_invalid"
    if continuity is not _BAR_HEALTH_MISSING and continuity is not None:
        if type(continuity) is not str:
            return "store_stream_health_invalid"
        if continuity.strip().lower() in _UNHEALTHY_CONTINUITY:
            return "store_stream_not_ready"
    if stale is True:
        return "store_stream_not_ready"
    if stale is _BAR_HEALTH_MISSING and continuity not in _ATTESTED_CONTINUITY:
        return "store_stream_health_invalid"
    return None


def _mark_stream_unhealthy(feed, reason):
    """Project a finite Store/bar failure through the existing status path."""
    feed._handle_event_health(
        SimpleNamespace(
            stale=True,
            stale_reason=reason,
            continuity_status="gap",
            event_id="",
        )
    )


def _recover_live_bar_continuity(feed, bar):
    """Restore a delayed Feed only after an accepted bar attests recovery."""
    if not feed._continuity_degraded:
        return
    getter = (
        bar.get
        if isinstance(bar, Mapping)
        else lambda name, default=None: getattr(bar, name, default)
    )
    continuity = getter("continuity_status", _BAR_HEALTH_MISSING)
    if continuity is _BAR_HEALTH_MISSING:
        continuity = getter("continuity", _BAR_HEALTH_MISSING)
    if type(continuity) is str and continuity.strip().lower() in _ATTESTED_CONTINUITY:
        feed._continuity_degraded = False
        _safe_log("info", "btapifeed: %s LIVE again", feed._dataname)


def _mark_live_bar_dropped(feed, bar, reason, *, preserve_current_health=False):
    """Optionally close Store accounting for one refused live bar."""
    store = feed.store or getattr(feed, "_store", None)
    marker = None
    if store is not None and preserve_current_health:
        marker = getattr(store, "_mark_feed_dropped_preserving_health", None)
    if not callable(marker) and store is not None:
        marker = getattr(store, "mark_feed_dropped", None)
    if not callable(marker):
        return
    event = bar
    if isinstance(bar, Mapping):
        event = SimpleNamespace(
            symbol=bar.get("symbol") or feed._dataname,
            event_id=bar.get("event_id", ""),
            event_type="bar",
            key=bar.get("key"),
        )
    marker(event, reason)


def _record_line_bar_quality(feed, bar, line_time, source):
    """Remember the quality of the bar about to be written to the lines."""
    if isinstance(bar, Mapping):
        complete = bar.get("bar_complete")
        volume_complete = bar.get("volume_complete")
        flags = bar.get("quality_flags") or ()
    else:
        complete = getattr(bar, "bar_complete", None)
        volume_complete = getattr(bar, "volume_complete", None)
        flags = getattr(bar, "quality_flags", None) or ()
    flags = tuple(flag for flag in flags if type(flag) is str)
    feed._line_bar_quality = (
        line_time,
        FeedLineBarQuality(
            complete=complete if type(complete) is bool else not flags,
            volume_complete=volume_complete if type(volume_complete) is bool else None,
            quality_flags=flags,
            source=source,
        ),
    )


def line_bar_quality(feed):
    """Quality of the bar now at ``[0]`` on this feed's lines (iteration 62).

    Returns a :class:`FeedLineBarQuality`, or ``None`` when no bar was
    published by this feed or the lines no longer hold the bar it
    published last. A bar that entered the lines with incomplete volume
    (``incomplete_volume_bars="lines"``) has ``complete=False``,
    ``volume_complete=False`` and its volume flags in ``quality_flags``;
    the same facts are on its BarEvent in ``notify_bar``.
    """
    record = feed._line_bar_quality
    if record is None or len(feed) == 0:
        return None
    try:
        on_lines = float(feed.lines.datetime[0])
    except (IndexError, TypeError, ValueError):
        return None
    line_time, quality = record
    return quality if on_lines == line_time else None


#: Upper bound in seconds on how old the close of the current bar may be
#: for :meth:`valuation_mark`; ``None`` means one bar period plus
#: ``receive_time_max_age``. A caller may only tighten it.
valuation_mark_max_age = None

#: Line sources :meth:`valuation_mark` accepts: a provider bar that the
#: provider declared final (``bar_final=True``), a bar this feed closed
#: from typed, quality-checked ticks by the event-time watermark, and,
#: on a Tick timeframe, one typed tick whose own source and quality made
#: it bar-eligible. Replayed bars and anything built from legacy
#: (untyped) ticks are never a live mark.
valuation_mark_sources = frozenset({"provider_bar", "local_aggregation", "market_tick"})


def valuation_mark(feed, max_age=None):
    """Price on this feed's lines for strategy valuation (iteration 60, 60.11-A5/F6).

    Returns ``(price: Decimal, as_of_utc: datetime, source: str)``.
    ``as_of_utc`` is the provider/exchange event time the price belongs
    to: a bar's close time, or a tick's own event time. Eligible only
    when the value on the lines is the one this feed itself published
    from an accepted source (:attr:`valuation_mark_sources`), its price
    is finite and positive, and ``now - as_of_utc`` (``now`` from this
    feed's injected ``clock`` param, the wall clock otherwise) is neither
    negative beyond ``receive_time_max_age`` nor greater than the
    tighter of :attr:`valuation_mark_max_age` and ``max_age`` seconds.
    Otherwise raises ``ValueError`` whose ``code`` attribute is a finite
    reason; never guesses.
    """
    from decimal import Decimal

    def refuse(code):
        error = ValueError(f"valuation mark unavailable ({code})")
        error.code = code
        raise error

    record = getattr(feed, "_valuation_bar", None)
    if record is None or len(feed) == 0:
        refuse("MARK_NOT_PUBLISHED")
    line_time, close, close_time, source = record
    try:
        on_lines = float(feed.lines.datetime[0])
        line_close = float(feed.lines.close[0])
    except (IndexError, TypeError, ValueError):
        refuse("MARK_NOT_PUBLISHED")
    if on_lines != line_time or line_close != close:
        refuse("MARK_NOT_PUBLISHED")  # the lines do not hold the published value
    if source not in feed.valuation_mark_sources:
        refuse("MARK_SOURCE_UNTRUSTED")
    price = Decimal(str(close))
    if not price.is_finite() or price <= 0:
        refuse("MARK_PRICE_INVALID")
    if not isinstance(close_time, _dt.datetime):
        refuse("MARK_TIME_UNKNOWN")
    as_of = close_time if close_time.tzinfo else close_time.replace(tzinfo=_UTC)
    limit = feed.valuation_mark_max_age
    if limit is None:
        if feed._timeframe == TimeFrame.Ticks:
            limit = float(feed.p.receive_time_max_age or 0.0)
        else:
            period = (feed._get_bucket_end(close_time) - close_time).total_seconds()
            limit = period + float(feed.p.receive_time_max_age or 0.0)
    bounds = [limit] if max_age is None else [limit, max_age]
    try:
        bounds = [float(item) for item in bounds]
    except (TypeError, ValueError, OverflowError):
        refuse("MARK_AGE_INVALID")
    if any(type(item) is bool for item in (limit, max_age)) or not all(
        math.isfinite(item) and item >= 0 for item in bounds
    ):
        refuse("MARK_AGE_INVALID")
    now = feed._now_wall_ns() / 1_000_000_000
    age = now - as_of.timestamp()
    if age < -float(feed.p.receive_time_max_age or 0.0):
        refuse("MARK_FROM_FUTURE")
    if age > min(bounds):
        refuse("MARK_STALE")
    return price, as_of, source


def _now_wall_ns(feed):
    clock = feed.p.clock
    for name in ("time_ns", "wall_time_ns"):
        method = getattr(clock, name, None) if clock is not None else None
        if callable(method):
            return int(method())
    for name in ("time", "wall_time"):
        method = getattr(clock, name, None) if clock is not None else None
        if callable(method):
            return int(float(method()) * 1_000_000_000)
    return _time.time_ns()


def _mark_event_dropped(feed, event_data, reason):
    """Close Store conservation accounting for an undispatched feed event."""
    marker = getattr(feed.store, "mark_feed_dropped", None)
    if callable(marker):
        marker(event_data, reason)


def _handle_event_health(feed, event_data):
    """Emit feed status transitions and tell callers whether data is unsafe."""
    continuity = _tick_continuity(event_data)
    if _separates_trade_qualification(event_data):
        # D62-27: an unverified clock, unavailable or stale freshness, or
        # an SDK execution verdict only withholds trade qualification
        # (see trade_qualification()). Data defects and provider
        # continuity problems still degrade the feed as before.
        stale = False
        execution_unavailable = _tick_value(event_data, "data_quality", default=None) != "GOOD"
    else:
        stale = bool(_tick_value(event_data, "stale", default=False))
        execution_unavailable = getattr(event_data, "execution_eligible", None) is False
    observer_only_orderbook = execution_unavailable and (
        getattr(event_data, "event_type", None) == "orderbook"
        or getattr(getattr(event_data, "key", None), "channel", None) == "orderbook"
    )
    if observer_only_orderbook:
        # Keep unknown book clock/freshness on this event without
        # degrading the Feed's independent tick/bar continuity state.
        return True
    unhealthy = execution_unavailable or stale or continuity in _UNHEALTHY_CONTINUITY
    if unhealthy:
        if not feed._continuity_degraded:
            feed.put_notification(
                feed.DELAYED,
                stale_reason=_tick_value(event_data, "stale_reason", default=continuity or "stale"),
                event_id=_tick_value(event_data, "event_id", default=""),
            )
            # A later verified recovery is a fresh LIVE transition.
            feed._live_notified = False
            feed._log_degraded(event_data, continuity, stale)
        feed._continuity_degraded = True
        return True
    if feed._continuity_degraded and continuity in {
        "ok",
        "continuous",
        "recovered",
        "snapshot",
    }:
        feed._continuity_degraded = False
        feed._mark_live()
        _safe_log("info", "btapifeed: %s LIVE again", feed._dataname)
    return False


def _note_stream_recovery(feed):
    """Leave LIVE while the Store's tick channel is in recovery (D62-38 point 7).

    A disconnected source delivers no tick, so no tick can degrade this
    feed: SimNow 2026-11-07 showed a feed staying LIVE through a front
    disconnect. When a poll returns nothing and the Store reports its
    channel in recovery (e.g. a lost CTP source being replaced), the feed
    turns DELAYED; the next healthy tick of the resynced channel makes it
    LIVE again (see ``_handle_event_health``). Called only while LIVE.
    """
    reader = feed._stream_recovery_reader
    if reader is None:
        return
    try:
        reason = reader(feed._dataname)
    except Exception:
        _safe_log("warning", "btapifeed: stream recovery reason unavailable")
        return
    if not reason:
        return
    stale_reason = "sdk_market_stream_recovery:" + str(reason)
    feed.put_notification(feed.DELAYED, stale_reason=stale_reason, event_id="")
    feed._live_notified = False
    feed._continuity_degraded = True
    try:
        feed._warn_delayed("stream_recovery", stale_reason, ())
    except Exception:
        _LOGGING_HEALTH["logging_errors"] += 1


def _log_degraded(feed, event_data, continuity, stale):
    """Log at a LIVE -> DELAYED transition why the feed left LIVE.

    The DELAYED status alone does not say whether the provider's continuity,
    a stale clock or this feed's own data checks stopped it; e.g. every
    price off the configured ``price_tick`` grid (a contract configured
    with the wrong tick) keeps a feed DELAYED with no order ever tried.
    Throttled per feed: repeated transitions of a flapping source within
    the throttle window are summarized, not logged one by one.
    """
    try:
        if continuity in _UNHEALTHY_CONTINUITY:
            cause = "continuity_" + str(continuity)
        elif stale:
            cause = "stale"
        else:
            cause = "data_not_executable"
        flags = _tick_value(event_data, "quality_flags", default=()) or ()
        feed._warn_delayed(cause, _tick_value(event_data, "stale_reason", default="") or "-", flags)
    except Exception:
        _LOGGING_HEALTH["logging_errors"] += 1


def _warn_delayed(feed, cause, stale_reason, flags):
    """One throttled DELAYED line per feed: cause, reason, quality flags, tick."""
    throttled_warning(
        logger,
        "btapifeed.feed_delayed." + str(feed._dataname),
        "btapifeed: %s DELAYED (cause=%s, stale_reason=%s, flags=%s, price_tick=%s)",
        _redact_diagnostic(feed._dataname),
        cause,
        _redact_diagnostic(stale_reason),
        ",".join(str(flag) for flag in flags) or "-",
        feed._cached_price_tick(),
        exc_info=False,
    )


def get_logging_health(feed):
    """Return the number of feed log-sink failures observed in this process."""
    return dict(_LOGGING_HEALTH)


def gateway_trade_qualification(feed, *, expected_store, expected_instrument):
    """Qualify only the Gateway Feed bound to this Store and instrument."""
    from dataclasses import replace
    from .gateway_market_adapter import GatewayMarketAdapter

    adapter = feed.__dict__.get("_gateway_market_adapter")
    if type(adapter) is not GatewayMarketAdapter or not adapter.matches(
        expected_store, feed, expected_instrument
    ):
        return FeedTradeQualification(
            False, ("GATEWAY_FEED_BINDING_MISMATCH",), False, None, None, None
        )
    result = trade_qualification(feed)
    if not adapter.matches(expected_store, feed, expected_instrument):
        return replace(
            result, ok=False, reasons=result.reasons + ("GATEWAY_FEED_BINDING_MISMATCH",)
        )
    return result


def trade_qualification(feed, now_monotonic_ns=None):
    """Whether this feed's data may back a live order now (D62-21/27/28).

    Separate from LIVE status (D62-15b) and computed afresh on every call:
    a quiet market makes the last tick expire. ``now_monotonic_ns``
    defaults to this feed's monotonic clock (the ``clock`` param when
    injected, otherwise ``time.monotonic_ns()``); it must be in the same
    monotonic domain as the ticks' ``received_monotonic_ns``. Never raises
    for an unusable input: it is reported as a finite reason.

    Returns:
        FeedTradeQualification: ``ok`` and the finite failure ``reasons``.
    """
    adapter = feed.__dict__.get("_gateway_market_adapter")
    if adapter is not None:
        return _gateway_clock_trade_qualification(feed, adapter, now_monotonic_ns)
    qualification, ingest_error = feed._tick_trade_state
    live = bool(
        feed._replay_tick_adapter is None
        and feed._session_active
        and feed._live_notified
        and not feed._continuity_degraded
    )
    reasons = []
    if not live:
        reasons.append("FEED_NOT_LIVE")
    if ingest_error is not None:
        reasons.append(ingest_error)
    receive_age = None
    if qualification is None:
        reasons.append("REALTIME_TICK_UNAVAILABLE")
    else:
        reasons.extend(qualification.qualification_reasons)
        if now_monotonic_ns is None:
            now_monotonic_ns = feed._now_monotonic_ns()
        if type(now_monotonic_ns) is not int:
            reasons.append("NOW_MONOTONIC_INVALID")
        else:
            age_ns = now_monotonic_ns - qualification.received_monotonic_ns
            if age_ns < 0:
                # ``now`` precedes the receipt: not the same clock domain.
                reasons.append("RECEIVE_AGE_INVALID")
            else:
                receive_age = age_ns / 1_000_000_000.0
                limit = feed.p.receive_time_max_age
                try:
                    limit = None if type(limit) is bool else float(limit)
                except (TypeError, ValueError, OverflowError):
                    limit = None
                if limit is None or not math.isfinite(limit) or limit < 0:
                    reasons.append("RECEIVE_TIME_MAX_AGE_INVALID")
                elif receive_age > limit:
                    reasons.append("RECEIVE_TIME_STALE")
    return FeedTradeQualification(
        ok=not reasons,
        reasons=tuple(reasons),
        live=live,
        last_event_time_utc=(qualification.event_time_utc if qualification is not None else None),
        last_received_at_utc=(qualification.received_at_utc if qualification is not None else None),
        receive_age_seconds=receive_age,
    )


def _gateway_clock_trade_qualification(feed, adapter, now_monotonic_ns):
    live = bool(feed._session_active and feed._live_notified and not feed._continuity_degraded)
    pair = adapter.latest_realtime()
    if (
        not live
        or pair is None
        or pair[0] is not feed.__dict__.get("_gateway_last_data_event")
        or feed._tick_trade_state[1] is not None
        or not adapter.matches(feed.store, feed, adapter._key.instrument)
    ):
        return FeedTradeQualification(
            False, ("GATEWAY_REALTIME_UNAVAILABLE",), live, None, None, None
        )
    qualified = adapter.qualify_latest()
    pair_after = adapter.latest_realtime()
    if (
        qualified is None
        or pair_after is None
        or pair_after[0] is not pair[0]
        or pair_after[1] is not pair[1]
        or not feed._session_active
        or not feed._live_notified
        or feed._continuity_degraded
        or feed.__dict__.get("_gateway_last_data_event") is not pair[0]
        or feed._tick_trade_state[1] is not None
        or not adapter.matches(feed.store, feed, adapter._key.instrument)
    ):
        return FeedTradeQualification(False, ("GATEWAY_CLOCK_UNAVAILABLE",), live, None, None, None)
    result, market_ref = qualified
    now = _time.monotonic_ns()
    if now_monotonic_ns is not None:
        if type(now_monotonic_ns) is not int:
            return FeedTradeQualification(False, ("NOW_MONOTONIC_INVALID",), live, None, None, None)
        now = max(now, now_monotonic_ns)
    received = result.client_received_monotonic_ns
    try:
        age = (now - received) / 1e9
        limit = float(feed.p.receive_time_max_age)
        event_time = _as_utc_datetime(result.event_time_utc)
        receive_time = _as_utc_datetime(result.client_received_at_utc)
        valid = (
            type(received) is int
            and type(feed.p.receive_time_max_age) is not bool
            and math.isfinite(limit)
            and 0 <= age <= limit
            and now < result.expires_monotonic_ns
            and event_time is not None
            and receive_time is not None
        )
    except (TypeError, ValueError, OverflowError):
        valid, age, event_time, receive_time = False, None, None, None
    return FeedTradeQualification(
        valid,
        () if valid else ("GATEWAY_CLOCK_EXPIRED",),
        live,
        event_time,
        receive_time,
        age,
        result.expires_monotonic_ns if valid else None,
        market_ref if valid else None,
    )


def _publish_bar(feed, bar, *, live_source=False) -> bool:
    if feed._event_profile == "tick":
        feed._mark_live_bar_dropped(bar, "event_profile_tick_suppressed")
        return False
    if live_source:
        store_failure = feed._live_store_health_failure()
        if store_failure is not None:
            feed._mark_stream_unhealthy(store_failure)
            feed._mark_live_bar_dropped(bar, store_failure)
            return False

    health_failure = feed._bar_health_failure(bar)
    if health_failure is not None:
        feed._mark_stream_unhealthy(health_failure)
        if live_source:
            # Store readiness was checked above.  This bar's own old health
            # must not overwrite a later snapshot already accepted by Store.
            feed._mark_live_bar_dropped(bar, health_failure, preserve_current_health=True)
        return False

    final = bar.get("bar_final") if isinstance(bar, Mapping) else getattr(bar, "bar_final", None)
    if final is False:
        # D60-15: a provider bar still forming is never published.
        return feed._drop_bar("unfinished")
    if final is not True:
        # No completion claim, or a non-boolean claim, is not a closed bar.
        return feed._drop_bar("unknown_finality")
    if isinstance(bar, Mapping):
        source = bar.get("bar_source")
    else:
        source = getattr(bar, "bar_source", None)
    source = source if type(source) is str and source else "provider_bar"
    if feed._timeframe == TimeFrame.Ticks:
        normalized = _normalize_bar(bar)
        when = normalized["datetime"]
        # A tick's mark time is its own event time, not a bucket end.
        feed._valuation_bar = (date2num(when), normalized["close"], when, source)
        feed._record_line_bar_quality(bar, date2num(when), source)
        loaded = feed._load_bar(normalized)
        if loaded and live_source:
            feed._recover_live_bar_continuity(bar)
        return loaded
    normalized = _normalize_bar(bar)
    when = normalized["datetime"]
    values = tuple(
        normalized[name] for name in ("open", "high", "low", "close", "volume", "openinterest")
    )
    last = feed._last_published_bar
    if last is not None:
        last_when, last_values = last
        if when < last_when:
            return feed._drop_bar("late")
        if when == last_when:
            return feed._drop_bar("duplicates" if values == last_values else "revisions_refused")
    feed._last_published_bar = (when, values)
    feed._valuation_bar = (date2num(when), normalized["close"], feed._get_bucket_end(when), source)
    feed._record_line_bar_quality(bar, date2num(when), source)
    loaded = feed._load_bar(normalized)
    if loaded and live_source:
        feed._recover_live_bar_continuity(bar)
    return loaded


def _attach_market_decision_now(feed, tick):
    """Attach caller-owned decision-boundary time to a qualified SDK tick.

    Parent receipt time is useful evidence but cannot measure time spent
    in the Store/Feed path.  A live caller must explicitly provide a
    calibrated same-domain provider; raw tick fields never supply this
    boundary.  Replay code can provide its own deterministic evidence
    without involving this Feed.
    """

    from bt_api_py.market_tick_contracts import TYPED_MARKET_TICK_SCHEMA_VERSIONS

    schema_version = _tick_value(tick, "schema_version", default=None)
    if schema_version not in TYPED_MARKET_TICK_SCHEMA_VERSIONS:
        return
    decision_fields = (
        "cohort_decision_now_monotonic_ns",
        "cohort_decision_now_epoch",
        "cohort_decision_now_clock_domain_id",
        "cohort_decision_now_receive_clock_error_ms",
        "cohort_decision_now_receive_clock_quality",
        "cohort_decision_now_freshness_verified",
    )
    # These fields belong to this dispatch boundary.  A raw transport
    # payload must never pre-populate them and masquerade as a later local
    # decision timestamp.
    for name in decision_fields:
        _set_tick_value(tick, name, None)
    provider = feed.p.market_decision_now_provider
    if not callable(provider):
        return
    try:
        now = provider(tick)
    except Exception:
        _safe_log("warning", "btapifeed:1431 fallback on Exception")
        return
    from bt_api_py.market_cohort import MarketCohortNow

    if not isinstance(now, MarketCohortNow):
        return
    if now.clock_domain_id != _tick_value(tick, "clock_domain_id", default=None):
        return
    for name, value in (
        ("cohort_decision_now_monotonic_ns", now.now_monotonic_ns),
        ("cohort_decision_now_epoch", now.now_epoch),
        ("cohort_decision_now_clock_domain_id", now.clock_domain_id),
        ("cohort_decision_now_receive_clock_error_ms", now.receive_clock_error_ms),
        ("cohort_decision_now_receive_clock_quality", now.receive_clock_quality),
        ("cohort_decision_now_freshness_verified", now.freshness_verified),
    ):
        _set_tick_value(tick, name, value)
