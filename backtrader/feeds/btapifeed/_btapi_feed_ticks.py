"""BtApiFeed tick-ingestion and bar-aggregation logic (plan-B split, iter 77 G3a).

Plan-B split: the logic lives here as module functions; ``BtApiFeed``
keeps thin delegating methods in ``base_btapi_feed.py``.  Every function
receives the feed instance as its first ``feed`` argument (``_prepare_tick``
is the per-tick hot path).  This module does not import the feed class
(no import cycle) and owns no state.
"""

from __future__ import annotations

import copy
import datetime as _dt
import math
import time as _time
from types import MappingProxyType, SimpleNamespace

from ._btapi_feed_flags import (
    _ATTESTED_CONTINUITY,
    _BAR_CONSTRUCTION_TICK_FLAGS,
    _QUOTE_WARNING_TICK_FLAGS,
    _TRADE_ONLY_TICK_FLAGS,
    _UTC,
    _VOLUME_ACCOUNTING_TICK_FLAGS,
    _VOLUME_INCOMPLETE_BAR_FLAGS,
    _data_quality_flags,
    _limit_locked_side,
    _quote_warning_flags,
    _separates_trade_qualification,
    _tick_continuity,
    _trade_only_flags,
)
from ._btapi_feed_time import (
    _as_utc_datetime,
    _bounded_context_value,
    _causal_event_kwargs,
    _finite_market_number,
    _local_bar_source,
    _set_tick_value,
    _tick_datetime,
    _tick_mark_source,
    _tick_timestamp,
)
from ._btapi_cohort import _COHORT_MISSING, _LIVE_COHORT_EXTRA_LINES, _tick_value
from .barrier import BarEvidence
from .market_tick_adapter import (
    MarketTickAdapterError,
    adapt_market_tick_event,
    ingest_market_tick_event,
    qualify_market_tick_event,
)
from ...utils import date2num
from ...utils.bar_projection import normalize_bar as _normalize_bar
from ...dataseries import TimeFrame
from ...channel import EventPriority
from ...events import BarEvent
from ...utils.log_message import get_logger

logger = get_logger(__name__)

def _load_bar(feed, bar) -> bool:
    """Write a normalized bar into line buffers."""
    bar = _normalize_bar(bar)
    feed.lines.datetime[0] = date2num(bar["datetime"])
    feed.lines.open[0] = bar["open"]
    feed.lines.high[0] = bar["high"]
    feed.lines.low[0] = bar["low"]
    feed.lines.close[0] = bar["close"]
    feed.lines.volume[0] = bar["volume"]
    feed.lines.openinterest[0] = bar["openinterest"]
    for name in _LIVE_COHORT_EXTRA_LINES:
        getattr(feed.lines, name)[0] = math.nan
    return True

def _drain_live_ticks(
    feed,
    limit=None,
    *,
    stop_after_queued_bar=True,
    deadline_ns=None,
    quote_only=False,
):
    """Drain available ticks subject to the caller's count and bar bounds.

    Normal load and cohort collection stop after the next queued bar so
    its callback stays paired with the matching line turn.  The legacy
    Tick-timeframe ``_check`` path may opt out of that queued-bar stop.
    Completed aggregate bars still end a drain on every path.  The private
    quote-only mode is reserved for a bounded, already-armed cohort
    winddown: it uses the same source validation and tick dispatch but
    never mutates or closes a bar builder.  Its integer return is the
    number of source ticks consumed; the ordinary path keeps its historic
    boolean return contract.
    """
    if quote_only and feed._live_bar_cohort is None:
        raise RuntimeError("quote-only tick drain requires an active live bar cohort")
    if feed._replay_tick_adapter is None and (
        feed.__dict__.get("_gateway_market_adapter") is None
        and (feed.store is None or not hasattr(feed.store, "poll_tick"))
    ):
        return 0 if quote_only else False

    drained = False

    drained_count = 0
    while limit is None or drained_count < limit:
        if feed._cohort_prepare_deadline_expired(deadline_ns):
            break
        bar_sequence_before = feed._bar_sequence
        queued_bars_before = len(feed._live)
        try:
            if feed._replay_tick_adapter is not None:
                tick = feed._replay_tick_adapter.poll()
            elif feed.__dict__.get("_gateway_market_adapter") is not None:
                tick = feed._gateway_market_adapter.poll()
            else:
                tick = feed.store.poll_tick(feed._dataname)
        except Exception:
            if quote_only:
                # The cohort cannot be trusted after its bounded quote
                # source failed. Mark it frozen while preserving the
                # provider exception and traceback for the caller.
                feed._freeze_cohort_source_state("winddown_quote_poll_failed")
            raise
        feed._check_cohort_stream_health()
        if tick is None:
            if feed._live_notified and not feed._continuity_degraded:
                feed._note_stream_recovery()
            break
        if feed.__dict__.get("_gateway_market_adapter") is not None:
            feed._gateway_last_data_event = None
        previous_trade_state = feed._tick_trade_state
        if feed._replay_tick_adapter is None:
            event = tick
            try:
                if feed._live_bar_cohort is not None:
                    # The research cohort keeps its strict source boundary:
                    # an unqualified clock still freezes the epoch.
                    tick = adapt_market_tick_event(event)
                    ingest = qualify_market_tick_event(
                        event,
                        event_time_max_age=feed.p.event_time_max_age,
                        allow_stale_event_time=feed.p.allow_stale_market_feed,
                    )
                else:
                    ingest = ingest_market_tick_event(
                        event,
                        event_time_max_age=feed.p.event_time_max_age,
                        allow_stale_event_time=feed.p.allow_stale_market_feed,
                    )
                    tick = ingest.tick
            except MarketTickAdapterError as error:
                feed._freeze_cohort_source_state(error.code)
                raise
            if ingest.error_code is None:
                feed._tick_trade_state = (ingest.qualification, None)
            elif feed._live_bar_cohort is None:
                # D62-27: no substituted time; drop, count, stay non-tradable.
                drained_count += 1
                feed._record_tick_ingest_error(event, ingest.error_code)
                continue
            else:
                # The cohort's own gates still decide this strict tick.
                feed._tick_trade_state = (feed._tick_trade_state[0], ingest.error_code)
        expired_after_poll = feed._cohort_prepare_deadline_expired(deadline_ns)
        drained = True
        drained_count += 1
        market_factor_planned_minute = True

        if feed._market_factor_source_binding is not None:
            try:
                projection = feed._market_factor_source_projector(
                    feed._market_factor_source_binding, tick
                )
                cursor_sequence = projection.cursor_sequence
                if (
                    type(cursor_sequence) is not int
                    or cursor_sequence <= feed._market_factor_source_last_cursor_sequence
                ):
                    raise feed._market_factor_source_error_type(
                        "MARKET_FACTOR_SOURCE_SEQUENCE_INVALID"
                    )
                feed._market_factor_source_last_cursor_sequence = cursor_sequence
            except feed._market_factor_source_error_type:
                feed._freeze_cohort_source_state("market_factor_source_invalid")
                raise
            market_factor_planned_minute = projection.planned_close_time is not None
            tick.event_time_utc = projection.event_time_utc
            tick.clock_domain_id = projection.clock_domain_id
            tick.market_factor_calendar_digest = projection.calendar_digest
            tick.market_factor_target_id = feed._market_factor_source_binding.target_id
            tick.market_factor_product = (
                feed._market_factor_source_binding.product.exchange_id,
                feed._market_factor_source_binding.product.product_id,
            )
            tick.market_factor_trading_date = projection.trading_date.isoformat()
            tick.market_factor_session_date = projection.session_date.isoformat()
            tick.market_factor_event_session_date = projection.event_session_date.isoformat()
            tick.exchange_id = projection.venue
            tick.exchange_id_source = projection.identity_source
            tick.session_segment = projection.session_segment

        if feed._validate_raw_cohort_tick_price(tick) is False:
            feed._mark_event_dropped(tick, "invalid_market_tick")
            continue
        feed._prepare_tick(
            tick,
            quote_only=quote_only or not market_factor_planned_minute,
        )
        if _tick_value(tick, "event_time_regressed", default=False) is True:
            # D62-38: dropped; the last admitted tick keeps deciding trade
            # qualification (its receipt age keeps growing).
            feed._tick_trade_state = previous_trade_state
            feed._drop_regressed_tick(tick)
            continue
        expired_after_normalize = feed._cohort_prepare_deadline_expired(deadline_ns)

        if feed._handle_event_health(tick):
            if feed._live_bar_cohort is not None:
                feed._freeze_cohort_source(
                    "unhealthy_source_tick", "unhealthy tick cannot continue a live cohort"
                )
            if feed.p.dispatch_ticks:
                feed._dispatch_event(
                    channel_type="tick",
                    priority=EventPriority.TICK,
                    event_data=tick,
                )
            else:
                feed._mark_event_dropped(tick, "tick_dispatch_disabled")
            if (
                expired_after_poll
                or expired_after_normalize
                or feed._cohort_prepare_deadline_expired(deadline_ns)
            ):
                break
            continue

        if (feed.__dict__.get("_gateway_market_adapter") is not None
                and _tick_value(tick, "data_quality", default=None) == "GOOD"):
            feed._gateway_last_data_event = event

        if not quote_only:
            feed._record_initial_volume_baseline(tick)

        if feed.p.dispatch_ticks:
            feed._dispatch_event(
                channel_type="tick",
                priority=EventPriority.TICK,
                event_data=tick,
            )
        else:
            feed._mark_event_dropped(tick, "tick_dispatch_disabled")
        if quote_only or not market_factor_planned_minute:
            if (
                expired_after_poll
                or expired_after_normalize
                or feed._cohort_prepare_deadline_expired(deadline_ns)
            ):
                break
            continue
        feed._ingest_tick(tick)
        feed._flush_ready_bars(reason="tick")
        # _bar_sequence tracks completed aggregate bars. Tick-timeframe
        # bars instead use the queue length; only ordinary _check may
        # preserve its historical all-available-ticks behavior.
        if (
            expired_after_poll
            or expired_after_normalize
            or feed._cohort_prepare_deadline_expired(deadline_ns)
        ):
            break
        if feed._bar_sequence != bar_sequence_before or (
            stop_after_queued_bar and len(feed._live) > queued_bars_before
        ):
            break
    return drained_count if quote_only else drained

def _record_initial_volume_baseline(feed, tick):
    """Handle the bucket of a healthy volume-baseline tick (delta 0, incomplete).

    Such a tick (first after subscribe, reconnect or a trading-day change,
    or a volume reset) carries no volume of its own, so its bucket was only
    partially observed. An ordinary feed builds that bucket and marks it
    ``VOLUME_BASELINE`` (iteration 62 decision 2: it then follows
    ``incomplete_volume_bars``). The live bar cohort keeps skipping the
    first such bucket of a scope (cold start).
    """
    event = getattr(tick, "market_tick_event", None)
    if event is None or feed._timeframe == TimeFrame.Ticks:
        return False
    data = event.data
    if data.volume_complete:
        return False
    cohort = feed._live_bar_cohort is not None
    continuity = _tick_continuity(tick)
    attested = continuity == "continuous" if cohort else continuity in _ATTESTED_CONTINUITY
    if attested and (data.delta_volume or 0) > 0:
        # Bar-only incomplete volume on an attested stream (2026-11-06,
        # D62-38) is not a cold-start baseline: its bucket is built and marked.
        return False
    moment = getattr(tick, "event_time_utc", None)
    if not isinstance(moment, _dt.datetime) or moment.tzinfo is None:
        return False
    bucket_start = feed._get_bucket_start(moment.astimezone(_UTC).replace(tzinfo=None))
    if not cohort:
        feed._add_bar_quality_override(bucket_start, "VOLUME_BASELINE")
        return True
    if data.cumulative_volume is None:
        return False
    trading_date = data.trading_date
    if type(trading_date) is not str or not trading_date:
        return False
    scope = (
        data.provider_connection_generation,
        data.provider_subscription_epoch,
        trading_date,
    )
    if feed._initial_volume_baseline_scope != scope:
        feed._initial_volume_baseline_scope = scope
        feed._initial_volume_baseline_start = bucket_start
    elif feed._initial_volume_baseline_start is None:
        feed._initial_volume_baseline_start = bucket_start
    return True

def _cohort_drain_winddown_quotes(feed, *, limit, deadline_ns):
    """Consume a bounded source-backed quote prefix without bar work."""
    if feed._live_bar_cohort is None:
        return 0
    if feed._live_bar_cohort.frozen or feed._cohort_delivery_failed:
        return 0
    return feed._drain_live_ticks(
        limit=limit,
        stop_after_queued_bar=False,
        deadline_ns=deadline_ns,
        quote_only=True,
    )

def _validate_raw_cohort_tick_price(feed, tick):
    """Reject an invalid neutral quote before tolerant line conversion."""
    cohort = feed._live_bar_cohort
    if cohort is None:
        return True

    raw_price = _tick_value(tick, "price", "last_price", default=None)
    price = _finite_market_number(raw_price)
    if price is not None and price > 0:
        return True

    member = cohort.member_for_feed(feed)
    instrument = member.instrument if member is not None else feed._dataname
    report = {
        "source": "BtApiFeed.tick",
        "instrument": _bounded_context_value(instrument),
        "field": "price",
        "category": "missing_or_invalid",
        "generation": _bounded_context_value(
            _tick_value(tick, "connection_generation", default=None)
        ),
        "sequence": _bounded_context_value(
            _tick_value(tick, "sequence", default=None)
        ),
        "reason": "LAST_PRICE_INVALID",
    }
    cohort._freeze("invalid_source_tick_price")
    feed._cohort_delivery_failed = True
    from ...research.live_cohort import LiveCohortValidationError

    error = LiveCohortValidationError("tick price rejected: LAST_PRICE_INVALID")
    error.code = "LAST_PRICE_INVALID"
    error.report = MappingProxyType(report)
    raise error


def _handle_source_exhaustion(feed):
    """Finalize an explicitly finite source and report natural EOF.

    Live transports do not expose this contract and therefore continue to
    return ``None`` while idle.  Deterministic replay sources may declare
    both exhaustion and their final event-time watermark.  A missing or
    insufficient watermark invalidates any residual bucket rather than
    promoting a partial bar to executable data.
    """

    if feed.__dict__.get("_gateway_market_adapter") is not None:
        return False
    store = feed.store
    if feed._replay_tick_adapter is not None:
        if not feed._replay_tick_adapter.exhausted:
            return False
        watermark_dt = feed._replay_tick_adapter.final_event_time_watermark_utc
    else:
        exhausted = getattr(store, "is_source_exhausted", None) if store is not None else None
        if not callable(exhausted) or not exhausted(feed._dataname):
            return False

        watermark_reader = (
            getattr(store, "get_source_event_time_watermark", None)
            if store is not None
            else None
        )
        watermark = watermark_reader(feed._dataname) if callable(watermark_reader) else None
        watermark_dt = _as_utc_datetime(watermark)
    if watermark_dt is not None:
        watermark_ts = watermark_dt.timestamp()
        if feed._max_event_timestamp is None or watermark_ts > feed._max_event_timestamp:
            feed._max_event_timestamp = watermark_ts
            if feed._replay_tick_adapter is None:
                feed._last_ingest_monotonic_ns = feed._now_monotonic_ns()
        feed._flush_ready_bars(reason="source_exhausted")

    if feed._bar_builders:
        feed._flush_ready_bars(reason="source_exhausted_incomplete", force_invalid=True)
    return True


def _drain_live_orderbooks(feed, limit=None, *, deadline_ns=None):
    if feed.__dict__.get("_gateway_market_adapter") is not None:
        return False
    if feed.store is None or not hasattr(feed.store, "poll_orderbook"):
        return False

    drained = False

    drained_count = 0
    while limit is None or drained_count < limit:
        if feed._cohort_prepare_deadline_expired(deadline_ns):
            break
        orderbook = feed.store.poll_orderbook(
            feed._dataname, depth=feed.p.orderbook_depth
        )
        if orderbook is None:
            break
        expired_after_poll = feed._cohort_prepare_deadline_expired(deadline_ns)
        observer_only = getattr(orderbook, "execution_eligible", None) is False
        drained = drained or not observer_only
        drained_count += 1

        feed._handle_event_health(orderbook)

        if feed.p.dispatch_orderbooks:
            feed._dispatch_event(
                channel_type="orderbook",
                priority=EventPriority.ORDERBOOK,
                event_data=orderbook,
            )
        else:
            feed._mark_event_dropped(orderbook, "orderbook_dispatch_disabled")
        if expired_after_poll or feed._cohort_prepare_deadline_expired(deadline_ns):
            break
    return drained

def _ingest_tick(feed, tick):
    """Update the current bar builder from a live tick."""
    tick_dt = _tick_datetime(tick)
    tick_ts = _tick_timestamp(tick)

    bucket_start = None
    market_tick_event = getattr(tick, "market_tick_event", None)
    if market_tick_event is not None and feed._timeframe != TimeFrame.Ticks:
        data = market_tick_event.data
        scope = (
            data.provider_connection_generation,
            data.provider_subscription_epoch,
            data.trading_date,
        )
        bucket_start = feed._get_bucket_start(tick_dt)
        if (
            scope == feed._initial_volume_baseline_scope
            and bucket_start == feed._initial_volume_baseline_start
        ):
            # The SDK's neutral volume contract marks an incomplete
            # baseline explicitly. Skip only that partially observed
            # bucket; do not re-difference cumulative volume in Backtrader.
            cohort = feed._live_bar_cohort
            if cohort is not None:
                bucket_end = feed._get_tick_bucket_end(bucket_start)
                if isinstance(bucket_end, _dt.datetime):
                    cohort.note_cold_start_skipped_slot(
                        bucket_end.replace(tzinfo=_UTC)
                    )
            return

    price = _finite_market_number(
        _tick_value(tick, "price", "last_price", default=None)
    )
    if price is None or price <= 0 or not bool(_tick_value(tick, "bar_eligible", default=False)):
        return

    volume = _finite_market_number(
        _tick_value(tick, "delta_volume", "volume", default=0.0)
    )
    if volume is None or volume <= 0:
        return
    openinterest = _finite_market_number(
        _tick_value(tick, "openinterest", "open_interest", default=0.0)
    )
    openinterest = max(openinterest or 0.0, 0.0)

    if feed._timeframe == TimeFrame.Ticks:
        tick_bar = BarEvent(
            timestamp=tick_ts,
            symbol=feed._dataname,
            exchange=_tick_value(tick, "exchange", "exchange_id", default=""),
            asset_type=_tick_value(tick, "asset_type", default="futures"),
            local_time=_tick_value(tick, "local_time", default=None),
            **_causal_event_kwargs(tick),
            open=price,
            high=price,
            low=price,
            close=price,
            volume=volume,
            openinterest=openinterest,
        )
        trade_flags = _trade_only_flags(tick)
        if trade_flags:
            tick_bar.trade_qualification_flags = tuple(sorted(trade_flags))
        warnings = _quote_warning_flags(tick)
        if warnings:
            tick_bar.quality_warnings = tuple(sorted(warnings))
        feed._enqueue_bar_event(tick_bar, tick_dt, bar_source=_tick_mark_source(tick))
        return

    if bucket_start is None:  # same tick_dt: computed above for SDK ticks
        bucket_start = feed._get_bucket_start(tick_dt)
    current = feed._bar_builders.get(bucket_start)
    if current is None:
        current = feed._new_bar_builder(bucket_start, tick, price, volume, openinterest)
        feed._capture_quote(current, tick)
        feed._bar_builders[bucket_start] = current
        feed._bar_builders.move_to_end(bucket_start)
        feed._bar_builder = current
        return

    if bucket_start == current["bucket_start"]:
        current["high"] = max(current["high"], price)
        current["low"] = min(current["low"], price)
        current["close"] = price
        current["volume"] += volume
        current["openinterest"] = openinterest
        current["last_timestamp"] = tick_ts
        current["last_ingest_seq"] = _tick_value(
            tick, "ingest_seq", "sequence", default=current["last_ingest_seq"]
        )
        if current.get("source_mode") in {"replay", "synthetic"}:
            current["last_replay_sequence"] = _tick_value(
                tick, "replay_sequence", default=current["last_replay_sequence"]
            )
        current["trade_count"] += 1
        for field, aliases, mismatch_flag in (
            ("rules_hash", ("rules_hash",), "RULES_HASH_CHANGED"),
            ("session_segment", ("session_segment",), "SESSION_SEGMENT_CHANGED"),
            ("trading_day", ("trading_day", "trading_date"), "TRADING_DAY_CHANGED"),
        ):
            value = _tick_value(tick, *aliases, default=current[field])
            if value != current[field]:
                current["quality_flags"].add(mismatch_flag)
        resolved_event_session_date = _tick_value(
            tick, "market_factor_event_session_date", default=None
        )
        if (
            current["event_session_date"] is not None
            and resolved_event_session_date != current["event_session_date"]
        ):
            # A bar spanning distinct or unresolved event dates has no
            # single resolver-backed session date.
            current["event_session_date"] = None
            current["market_factor_event_session_date"] = None
            current["quality_flags"].add("EVENT_SESSION_DATE_NOT_UNIFORM")
        current["quality_flags"].update(_data_quality_flags(tick))
        current["trade_qualification_flags"].update(_trade_only_flags(tick))
        current["quality_warnings"].update(_quote_warning_flags(tick))
        feed._capture_quote(current, tick)
        return

def _new_bar_builder(feed, bucket_start, tick, price, volume, openinterest):
    """Create the mutable state for an in-progress aggregated bar."""
    ingest_seq = _tick_value(tick, "ingest_seq", "sequence", default=0)
    replay_mode = _tick_value(tick, "source_mode", default=None)
    replay_sequence = _tick_value(tick, "replay_sequence", default=None)
    replay = replay_mode in {"replay", "synthetic"}
    builder = {
        "bucket_start": bucket_start,
        "bucket_end": feed._get_tick_bucket_end(bucket_start),
        "open": price,
        "high": price,
        "low": price,
        "close": price,
        "volume": volume,
        "openinterest": openinterest,
        "last_timestamp": _tick_timestamp(tick),
        "causal": _causal_event_kwargs(tick),
        "exchange": _tick_value(tick, "exchange", "exchange_id", default=""),
        "asset_type": _tick_value(tick, "asset_type", default="futures"),
        "trading_day": _tick_value(tick, "trading_day", "trading_date", default=""),
        "quote_events": [],
        "action_day": _tick_value(tick, "action_day", "event_session_date", default=""),
        # This is populated only by the exact-event SDK session resolver
        # projection above; provider event-date claims alone are not enough.
        "event_session_date": _tick_value(
            tick, "market_factor_event_session_date", default=None
        ),
        "rules_hash": _tick_value(tick, "quality_contract_ref", default=None),
        "session_segment": _tick_value(tick, "session_segment", default=None),
        "clock_domain_id": _tick_value(tick, "clock_domain_id", default=None),
        "market_factor_calendar_digest": _tick_value(
            tick, "market_factor_calendar_digest", default=None
        ),
        "market_factor_target_id": _tick_value(
            tick, "market_factor_target_id", default=None
        ),
        "market_factor_product": _tick_value(
            tick, "market_factor_product", default=None
        ),
        "market_factor_trading_date": _tick_value(
            tick, "market_factor_trading_date", default=None
        ),
        "market_factor_session_date": _tick_value(
            tick, "market_factor_session_date", default=None
        ),
        "market_factor_event_session_date": _tick_value(
            tick, "market_factor_event_session_date", default=None
        ),
        "exchange_id_source": _tick_value(tick, "exchange_id_source", default=None),
        "connection_generation": _tick_value(
            tick, "connection_generation", default=None
        ),
        "first_ingest_seq": ingest_seq,
        "last_ingest_seq": ingest_seq,
        "trade_count": 1,
        "volume_complete": bool(_tick_value(tick, "volume_complete", default=False)),
        "quality_flags": set(_data_quality_flags(tick)),
        # Trade-only flags never make a bar incomplete; they mark it as
        # built from at least one tick that was not trade-qualified.
        "trade_qualification_flags": set(_trade_only_flags(tick)),
        # Quote-shape warnings (D62-38) never make a bar incomplete.
        "quality_warnings": set(_quote_warning_flags(tick)),
    }
    if replay:
        # Replay-local identity is intentionally disjoint from live stream
        # generation and provider ingress sequence fields.
        builder.update(
            {
                "source_mode": replay_mode,
                "replay_source_ref": _tick_value(tick, "replay_source_ref", default=""),
                "replay_epoch": _tick_value(tick, "replay_epoch", default=""),
                "first_replay_sequence": replay_sequence,
                "last_replay_sequence": replay_sequence,
                "connection_generation": None,
                "first_ingest_seq": None,
                "last_ingest_seq": None,
            }
        )
    return builder

def _capture_quote(feed, builder, tick):
    """Freeze one prepared tick into the bucket's bounded quote window."""
    if not bool(feed.p.closed_bar_quote_capture):
        return
    mapping = feed._quote_capture_mapping(tick)
    if mapping is None:
        return
    events = builder.get("quote_events")
    if events is None:
        events = builder["quote_events"] = []
    limit = int(feed.p.closed_bar_quote_limit or 0)
    if limit > 0 and len(events) >= limit:
        builder["quality_flags"].add("QUOTE_CAPTURE_OVERFLOW")
        events.pop(0)
    events.append(mapping)

def _evidence_symbol(feed):
    """Return the display identity used by legacy bars and quote evidence.

    ``dataname`` remains the provider subscription key.  Cerebro's
    explicit feed name is preserved for ordinary display and quote-window
    records when present.  Cohort bars use the exact source route instead.
    """
    name = getattr(feed, "_name", None)
    return name if isinstance(name, str) and name else feed._dataname

def _completed_bar_symbol(feed):
    """Use the exact provider route for cohort bars, display name otherwise."""
    if feed._live_bar_cohort is not None:
        return feed._dataname
    return feed._evidence_symbol()

def _quote_capture_mapping(feed, tick):
    """Project the tick with this Feed's configured display identity."""
    from bt_api_py.market_tick_contracts import quote_capture_mapping

    return quote_capture_mapping(tick, symbol=feed._evidence_symbol())

def _attach_closed_bar_evidence(feed, bar_event):
    """Attach only a scope-consistent caller-produced BarEvidence object.

    The adapter receives a detached snapshot after the Feed has frozen
    its closed-bar metadata but before the channel callback.  Validation
    remains against the Feed-owned event, so a provider cannot mutate its
    input and make a forged result appear scope-consistent.  The hand-off
    stays narrow: unlike a strategy it cannot reconstruct evidence from
    mutable line buffers, and unlike the Feed it cannot invent a clock
    mapping or candidate identity.
    """

    provider = feed.p.closed_bar_evidence_provider
    if provider is None:
        return
    provider_input = SimpleNamespace(**copy.deepcopy(vars(bar_event)))
    evidence = provider(provider_input)
    if not isinstance(evidence, BarEvidence):
        raise ValueError("closed_bar_evidence_provider must return BarEvidence")
    if evidence.symbol != bar_event.symbol or evidence.exchange != bar_event.exchange:
        raise ValueError("closed BarEvidence identity does not match BarEvent")
    for name in (
        "bucket_start",
        "bucket_end",
        "available_at",
        "trading_day",
        "connection_generation",
        "rules_hash",
        "session_segment",
        "first_ingest_seq",
        "last_ingest_seq",
        "quote_cutoff_seq",
        "bar_id",
        "bar_sequence",
        "complete",
    ):
        event_name = "generation" if name == "connection_generation" else name
        if getattr(evidence, event_name) != getattr(bar_event, name):
            raise ValueError(f"closed BarEvidence {event_name} does not match BarEvent")
    for name in ("quality", "volume_complete", "closure_reason", "trade_count", "watermark"):
        if getattr(evidence, name) != getattr(bar_event, name):
            raise ValueError(f"closed BarEvidence {name} does not match BarEvent")
    if evidence.max_event_time != getattr(bar_event, "max_event_time"):
        raise ValueError("closed BarEvidence max_event_time does not match BarEvent")
    for name in ("open", "high", "low", "close", "volume", "openinterest"):
        if getattr(evidence, name) != float(getattr(bar_event, name)):
            raise ValueError(f"closed BarEvidence {name} does not match BarEvent")
    if evidence.clock_domain != getattr(bar_event, "clock_domain_id", None):
        raise ValueError("closed BarEvidence clock domain does not match BarEvent")
    setattr(bar_event, "closed_bar_evidence", evidence)

def _has_sealed_closed_bar_evidence(feed, bar_event, evidence):
    """Return whether this exact event/evidence pair is still in dispatch."""

    return feed._sealed_closed_bar_evidence_by_event_id.get(id(bar_event)) is evidence

def _enqueue_bar_event(feed, bar_event, bar_datetime, *, deliver_lines=True, bar_source=None):
    """Queue a completed bar for both notify_bar and line delivery.

    ``bar_source`` names where the line value came from, for
    :meth:`valuation_mark`; by default it is derived from the event:
    replayed bars are ``replay``, local bars built from any legacy
    (untyped) tick are ``local_aggregation_legacy``, otherwise
    ``local_aggregation``.
    """
    if bar_source is None:
        bar_source = _local_bar_source(bar_event)
    if feed._live_bar_cohort is not None:
        if feed._cohort_completed_lookahead is not _COHORT_MISSING:
            feed._live_bar_cohort._freeze("feed_completed_bar_queue_overflow")
            feed._cohort_delivery_failed = True
            raise RuntimeError("BtApiFeed completed-bar lookahead is full")
        # Preserve the provider/feed-produced event intact.  Validation,
        # line delivery, and notify_bar are deferred to the batch barrier.
        feed._cohort_completed_lookahead = bar_event
        return
    bar_event.datetime = bar_datetime
    if feed.p.dispatch_bars:
        feed._dispatch_event(
            channel_type="bar",
            priority=EventPriority.BAR,
            event_data=bar_event,
        )
    if deliver_lines:
        feed._live.append(
            {
                "datetime": bar_datetime,
                "open": bar_event.open,
                "high": bar_event.high,
                "low": bar_event.low,
                "close": bar_event.close,
                "volume": bar_event.volume,
                "openinterest": bar_event.openinterest,
                # This path receives only the local aggregation's line-
                # eligible closure (or an individual tick event).
                "bar_final": True,
                "bar_source": bar_source,
                # Read back by line_bar_quality() once on the lines.
                "bar_complete": getattr(bar_event, "complete", None),
                "volume_complete": getattr(bar_event, "volume_complete", None),
                "quality_flags": tuple(getattr(bar_event, "quality_flags", None) or ()),
            }
        )

def _now_monotonic_ns(feed):
    clock = feed.p.clock
    if clock is None:
        return _time.monotonic_ns()
    method = getattr(clock, "monotonic_ns", None) if clock is not None else None
    if callable(method):
        return int(method())
    method = getattr(clock, "monotonic_now", None) if clock is not None else None
    if callable(method):
        return int(float(method()) * 1_000_000_000)
    method = getattr(clock, "monotonic", None) if clock is not None else None
    if callable(method):
        return int(float(method()) * 1_000_000_000)
    return _time.monotonic_ns()

def _event_time_watermark(feed):
    if feed._max_event_timestamp is None:
        return None
    if feed._replay_tick_adapter is not None:
        # Replay advances only from the next recorded event or the source's
        # explicit final watermark. Host idle time must not move its clock.
        return feed._max_event_timestamp
    elapsed = 0.0
    if feed._last_ingest_monotonic_ns is not None:
        elapsed = (
            max(
                feed._now_monotonic_ns() - feed._last_ingest_monotonic_ns,
                0,
            )
            / 1_000_000_000.0
        )
    return feed._max_event_timestamp + elapsed

def _cached_price_tick(feed):
    configured = _finite_market_number(feed.p.price_tick)
    if configured is not None and configured > 0:
        return configured
    store = feed.store
    metadata = getattr(store, "contract_metadata", {}) if store is not None else {}
    from bt_api_py.instrument_metadata_aliases import configured_metadata_price_tick

    return configured_metadata_price_tick(
        metadata, feed._dataname, finite_number=_finite_market_number,
    )

def _on_price_grid(value, price_tick):
    if value is None or price_tick is None:
        return True
    scaled = value / price_tick
    return math.isfinite(scaled) and abs(scaled - round(scaled)) <= 1e-8

def _add_bar_quality_override(feed, bucket_start, *flags):
    """Retain blocking evidence only while its bucket can still be built."""
    if bucket_start is None:
        return
    bucket_end = feed._get_tick_bucket_end(bucket_start)
    if feed._last_closed_bucket_end is not None and bucket_end <= feed._last_closed_bucket_end:
        return
    feed._bar_quality_overrides[bucket_start].update(flag for flag in flags if flag)

def _prune_bar_quality_overrides(feed, watermark=None):
    """Discard override-only buckets after their watermark can no longer admit data."""
    if not feed._bar_quality_overrides:
        return
    watermark = feed._event_time_watermark() if watermark is None else watermark
    watermark_delay = max(float(feed.p.bar_watermark_ms or 0.0), 0.0) / 1000.0
    for bucket_start in list(feed._bar_quality_overrides):
        if bucket_start in feed._bar_builders:
            continue
        bucket_end = feed._get_tick_bucket_end(bucket_start)
        already_closed = (
            feed._last_closed_bucket_end is not None
            and bucket_end <= feed._last_closed_bucket_end
        )
        deadline = bucket_end.replace(tzinfo=_UTC).timestamp() + watermark_delay
        if already_closed or (watermark is not None and deadline <= watermark):
            feed._bar_quality_overrides.pop(bucket_start, None)

def _prepare_tick(feed, tick, *, quote_only=False):
    """Normalize one tick's schema, quality, ordering and volume semantics."""
    from bt_api_py.market_tick_contracts import (
        classify_market_scope,
        prepare_market_tick_fields,
        prepare_market_tick_timing,
    )

    (
        typed_market_tick, replay_market_tick, replay_binding_invalid, flags, delta,
        price, bid, ask, bid_size, ask_size,
    ) = prepare_market_tick_fields(
        tick, replay_adapter_available=feed._replay_tick_adapter is not None,
        legacy_schema="backtrader.tick.v1",
    )
    # The research cohort keeps its strict source boundary: every flag
    # that blocked before D62-38 still blocks there.
    relaxed = feed._live_bar_cohort is None
    locked = None
    if typed_market_tick and relaxed:
        locked = _limit_locked_side(tick, price, bid, ask, bid_size, ask_size)
        if locked is not None:
            # D62-38 (decision 6b): a one-sided book at this snapshot's own
            # limit price is a valid quote; the empty side is not invalid.
            # A crossed-book flag there compares against the empty side's
            # transported 0.0 (CTP's DBL_MAX sentinel), not a real price.
            flags.discard("ASK_PRICE_INVALID" if locked == "UP" else "BID_PRICE_INVALID")
            flags.discard("CROSSED_BOOK")
            flags.add("LIMIT_LOCKED_" + locked)

    price_tick = feed._cached_price_tick()
    if typed_market_tick and price_tick is None:
        flags.add("PRICE_TICK_UNKNOWN")
    elif price_tick is not None:
        for name, value in (("LAST", price), ("BID", bid), ("ASK", ask)):
            if value is not None and value > 0 and not feed._on_price_grid(value, price_tick):
                flags.add(f"{name}_PRICE_OFF_GRID")

    upstream_execution_eligible = _tick_value(
        tick,
        "execution_eligible",
        default=None,
    )
    separate_trade_qualification = typed_market_tick and _separates_trade_qualification(tick)
    if separate_trade_qualification:
        # Receipt-time trade qualification stays visible on the tick and
        # keeps it non-executable; it is not a data-integrity defect.
        flags.update(_tick_value(tick, "qualification_reasons", default=()) or ())
    if typed_market_tick:
        # ``BtApiFeed`` is a consumer-side quality boundary, not an
        # authority that may promote a hand-built or incomplete V2 quote.
        # The SDK/Store must explicitly attest the upstream decision; this
        # Feed only keeps it false when any local gate also fails.
        from bt_api_py.market_tick_contracts import market_execution_evidence_flags

        flags.update(market_execution_evidence_flags(
            execution_eligible=upstream_execution_eligible,
            source_clock_quality=_tick_value(tick, "source_clock_quality", default=""),
            receive_clock_quality=_tick_value(tick, "receive_clock_quality", default=""),
            freshness_verified=_tick_value(tick, "freshness_verified", default=False),
            stale=_tick_value(tick, "stale", default=None),
            stale_reason=_tick_value(tick, "stale_reason", default=None),
        ))
    event_dt, tick_ts, timing_flags = prepare_market_tick_timing(
        tick,
        typed_market_tick=typed_market_tick,
        now_monotonic_ns=feed._now_monotonic_ns,
        event_time_max_age=lambda: feed.p.event_time_max_age,
        receive_time_max_age=lambda: feed.p.receive_time_max_age,
    )
    flags.update(timing_flags)
    prior_watermark = feed._event_time_watermark()
    bucket_start = (
        feed._get_bucket_start(event_dt.replace(tzinfo=None)) if event_dt is not None else None
    )
    bucket_end = feed._get_tick_bucket_end(bucket_start) if bucket_start is not None else None
    bucket_end_ts = (
        bucket_end.replace(tzinfo=_UTC).timestamp() if bucket_end is not None else None
    )
    watermark_delay = max(float(feed.p.bar_watermark_ms or 0.0), 0.0) / 1000.0
    # The exchange event time went backwards (also when the tick is late).
    regressed = (
        feed._max_event_timestamp is not None
        and tick_ts is not None
        and tick_ts < feed._max_event_timestamp
    )
    if (
        feed._timeframe != TimeFrame.Ticks
        and prior_watermark is not None
        and bucket_end_ts is not None
        and bucket_end_ts + watermark_delay <= prior_watermark
    ):
        flags.add("LATE_AFTER_WATERMARK")
    elif (
        feed._max_event_timestamp is not None
        and tick_ts is not None
        and tick_ts < feed._max_event_timestamp
    ):
        flags.add("OUT_OF_ORDER_EVENT_TIME")
        if delta > 0:
            flags.add("ORDERING_VOLUME_GAP")
            if bucket_start is not None and not quote_only:
                feed._add_bar_quality_override(bucket_start, "ORDERING_VOLUME_GAP")
            current_start = feed._get_bucket_start(
                _dt.datetime.fromtimestamp(feed._max_event_timestamp, _UTC).replace(tzinfo=None)
            )
            if not quote_only:
                feed._add_bar_quality_override(current_start, "ORDERING_VOLUME_GAP")

    generation = _tick_value(tick, "connection_generation", default=None)
    subscription_epoch = _tick_value(tick, "subscription_epoch", default=None)
    scope, retired_market_scope, scope_flag, advance_generation = classify_market_scope(
        typed_market_tick=typed_market_tick,
        generation=generation,
        subscription_epoch=subscription_epoch,
        highest_scope=feed._highest_market_scope,
        last_generation=feed._last_connection_generation,
    )
    if scope_flag in {"MARKET_SCOPE_INVALID", "RETIRED_CONNECTION_SCOPE"}:
        flags.add(scope_flag)
    elif scope_flag is not None:
        if not quote_only:
            for builder in feed._bar_builders.values():
                builder["quality_flags"].add(scope_flag)
            feed._flush_ready_bars(
                reason=(
                    "generation"
                    if scope_flag == "CONNECTION_GENERATION_CHANGED"
                    else "subscription_epoch"
                ),
                force_invalid=True,
            )
        feed._max_event_timestamp = None
        flags.add(scope_flag)
        if not quote_only:
            feed._add_bar_quality_override(bucket_start, scope_flag)
    if advance_generation:
        if typed_market_tick:
            feed._highest_market_scope = scope
            feed._last_market_scope = scope
        feed._last_connection_generation = generation

    if (
        feed._timeframe != TimeFrame.Ticks
        and bucket_end is not None
        and feed._last_closed_bucket_end is not None
        and bucket_end <= feed._last_closed_bucket_end
    ):
        flags.add("BUCKET_ALREADY_CLOSED")

    # D62-38 (user decision 2026-11-06): one tick whose exchange time went
    # backwards (e.g. a front re-delivering an older snapshot) is dropped
    # by the caller without degrading the feed. ``event_time_regression_
    # limit`` consecutive ones are a sustained clock problem: from then on
    # each degrades the feed as before, until a tick that is not behind.
    # Live Store ticks only; the cohort and replay keep the old handling.
    drop_regressed = False
    if scope_flag is not None and scope_flag not in {
        "MARKET_SCOPE_INVALID",
        "RETIRED_CONNECTION_SCOPE",
    }:
        feed._event_time_regression_run = 0  # a newer scope starts a new timeline
    if regressed and relaxed and feed._replay_tick_adapter is None:
        feed._event_time_regression_run += 1
        if feed._event_time_regression_run < feed._event_time_regression_limit:
            drop_regressed = True
        else:
            flags.add("OUT_OF_ORDER_EVENT_TIME")
    elif tick_ts is not None and not regressed:
        feed._event_time_regression_run = 0

    if (
        tick_ts is not None
        and "EVENT_TIME_CONFLICT" not in flags
        and not retired_market_scope
        and not drop_regressed
    ):
        if feed._max_event_timestamp is None or tick_ts >= feed._max_event_timestamp:
            feed._max_event_timestamp = tick_ts
        if not replay_market_tick:
            feed._last_ingest_monotonic_ns = feed._now_monotonic_ns()

    blocking = {
        flag
        for flag in flags
        if flag
        not in {
            "LEGACY_SCHEMA",
            "NO_TRADE",
            "VOLUME_BASELINE",
        }
    }
    volume_complete = bool(_tick_value(tick, "volume_complete", default=False))
    if typed_market_tick and not volume_complete and delta == 0:
        flags.add("VOLUME_BASELINE")
    if typed_market_tick and not volume_complete and delta > 0:
        flags.add("VOLUME_INCOMPLETE")
        blocking.add("VOLUME_INCOMPLETE")
    # D62-38 (user decisions 2026-11-06): volume accounting is a bar-only
    # flag whenever the provider attests the current connection without
    # local loss (an OKX/Binance trade-id jump, a CTP baseline or volume
    # reset): the tick stays healthy and tradable, enters its bar with its
    # own size, and that bar is marked. Gap/unknown continuity still blocks.
    # The cohort keeps the narrower 2026-11-06 rule (``continuous`` only).
    continuity = _tick_continuity(tick)
    strict_volume = getattr(feed, "_strict_volume_continuity", False)
    if strict_volume and typed_market_tick and not volume_complete and delta == 0:
        # Strict mode (decision 3): the volume baseline blocks too.
        blocking.add("VOLUME_BASELINE")
    volume_flags = blocking & _VOLUME_ACCOUNTING_TICK_FLAGS
    if volume_flags and not strict_volume and (
        continuity in _ATTESTED_CONTINUITY if relaxed else continuity == "continuous"
    ):
        blocking -= volume_flags
        if bucket_start is not None and not quote_only:
            feed._add_bar_quality_override(bucket_start, *sorted(volume_flags))
    # Bar-construction flags keep the tick out of its bar only.
    bar_only = blocking & _BAR_CONSTRUCTION_TICK_FLAGS if relaxed else frozenset()
    if relaxed:
        # Quote-shape warnings never block (D62-38 decision 6b).
        blocking -= _QUOTE_WARNING_TICK_FLAGS
        blocking -= bar_only
    # D62-27: on the qualification-separating path only data-integrity
    # flags stop bar building; every blocking flag still stops execution.
    data_blocking = (
        blocking - _TRADE_ONLY_TICK_FLAGS if separate_trade_qualification else blocking
    )
    # A rejected snapshot can still prove that an already-open bucket is
    # incomplete. Preserve that evidence before _ingest_tick declines to
    # mutate OHLCV. Otherwise a later watermark could publish the earlier
    # trades as a deceptively complete bar after a volume/order/time gap.
    if (
        bucket_start is not None
        and (data_blocking or bar_only)
        and not quote_only
        and not drop_regressed  # its lost volume is marked ORDERING_VOLUME_GAP
    ):
        already_closed = (
            feed._last_closed_bucket_end is not None
            and bucket_end is not None
            and bucket_end <= feed._last_closed_bucket_end
        )
        if not already_closed:
            feed._add_bar_quality_override(bucket_start, *data_blocking, *bar_only)
    execution_eligible = (
        (
            not replay_market_tick
            and (not typed_market_tick or upstream_execution_eligible is True)
        )
        and not blocking
        and all(
            value is not None and value > 0
            for value in (
                # A verified limit lock needs only its quoting side (D62-38).
                (bid, bid_size)
                if locked == "UP"
                else (ask, ask_size) if locked == "DOWN" else (bid, ask, bid_size, ask_size)
            )
        )
    )
    bar_eligible = (
        not data_blocking and not bar_only and price is not None and price > 0 and delta > 0
    )
    _set_tick_value(tick, "quality_flags", tuple(sorted(flags)))
    _set_tick_value(
        tick,
        "quality",
        "REPLAY_ONLY" if replay_market_tick else ("GOOD" if not blocking else "INVALID"),
    )
    if separate_trade_qualification:
        _set_tick_value(tick, "data_quality", "GOOD" if not data_blocking else "INVALID")
    _set_tick_value(tick, "execution_eligible", execution_eligible)
    _set_tick_value(tick, "bar_eligible", bar_eligible and not replay_binding_invalid)
    if drop_regressed:
        _set_tick_value(tick, "event_time_regressed", True)
        _set_tick_value(tick, "bar_eligible", False)
    if not quote_only:
        feed._prune_bar_quality_overrides()

def _flush_ready_bars(feed, *, reason, force_invalid=False):
    """Close trade-backed buckets once the event-time watermark has passed."""
    watermark = feed._event_time_watermark()
    if not feed._bar_builders:
        feed._prune_bar_quality_overrides(watermark)
        return 0
    watermark_delay = max(float(feed.p.bar_watermark_ms or 0.0), 0.0) / 1000.0
    closed = 0
    for bucket_start in sorted(feed._bar_builders):
        current = feed._bar_builders[bucket_start]
        bucket_end = current["bucket_end"]
        deadline = bucket_end.replace(tzinfo=_UTC).timestamp() + watermark_delay
        if not force_invalid and (watermark is None or watermark < deadline):
            continue
        flags = set(current["quality_flags"])
        flags.update(feed._bar_quality_overrides.pop(bucket_start, set()))
        if force_invalid:
            flags.add("FORCED_INVALIDATION")
        complete = bool(current["volume_complete"] and not flags.difference({"LEGACY_SCHEMA"}))
        # Decision 2: volume accounting is the only defect (explicitly
        # flagged; a forced invalidation adds FORCED_INVALIDATION).
        volume_only = bool(not complete and flags and flags <= _VOLUME_INCOMPLETE_BAR_FLAGS)
        available_ts = max(deadline, watermark or deadline)
        available_at = _dt.datetime.fromtimestamp(available_ts, _UTC)
        feed._bar_sequence += 1
        first_seq = current["first_ingest_seq"]
        last_seq = current["last_ingest_seq"]
        generation = current["connection_generation"]
        replay = current.get("source_mode") in {"replay", "synthetic"}
        if replay:
            from .replay_market_adapter import ReplayBarEvent

            replay_first = current["first_replay_sequence"]
            replay_last = current["last_replay_sequence"]
            replay_source_ref = current["replay_source_ref"]
            replay_epoch = current["replay_epoch"]
            completed = ReplayBarEvent(
                timestamp=bucket_end.replace(tzinfo=_UTC).timestamp(),
                symbol=feed._completed_bar_symbol(),
                exchange=current["exchange"],
                venue=current["exchange"],
                asset_type=current["asset_type"],
                source_mode=current["source_mode"],
                replay_source_ref=replay_source_ref,
                replay_epoch=replay_epoch,
                replay_bar_sequence=feed._bar_sequence,
                first_replay_sequence=replay_first,
                last_replay_sequence=replay_last,
                replay_bucket_start=bucket_start.replace(tzinfo=_UTC),
                replay_bucket_end=bucket_end.replace(tzinfo=_UTC),
                replay_available_at=available_at,
                replay_bar_status=(
                    "fixture_projection" if complete else "incomplete_projection"
                ),
                replay_close_reason=(
                    "event_time_watermark" if reason in {"tick", "load", "idle"} else reason
                ),
                trading_day=str(current["trading_day"] or ""),
                event_session_date=str(current["action_day"] or ""),
                open=current["open"],
                high=current["high"],
                low=current["low"],
                close=current["close"],
                volume=current["volume"],
                openinterest=current["openinterest"],
                replay_volume_complete=bool(current["volume_complete"]),
                replay_quality_flags=tuple(sorted(flags)),
                replay_bar_id=(
                    f"{replay_source_ref}:{replay_epoch}:{feed._dataname}:"
                    f"{bucket_start.isoformat()}:{replay_first}-{replay_last}"
                ),
            )
        else:
            bar_id = (
                f"{feed._dataname}:{bucket_start.isoformat()}:{generation}:"
                f"{first_seq}-{last_seq}"
            )
            completed = BarEvent(
                timestamp=bucket_end.replace(tzinfo=_UTC).timestamp(),
                symbol=feed._completed_bar_symbol(),
                exchange=current["exchange"],
                asset_type=current["asset_type"],
                local_time=available_ts,
                **current["causal"],
                open=current["open"],
                high=current["high"],
                low=current["low"],
                close=current["close"],
                volume=current["volume"],
                openinterest=current["openinterest"],
            )
            extensions = {
                "bucket_start": bucket_start.replace(tzinfo=_UTC),
                "bucket_end": bucket_end.replace(tzinfo=_UTC),
                "closed_at": available_at,
                "available_at": available_at,
                "bar_available_at": available_at,
                "complete": complete,
                "quality": "GOOD" if complete else "INVALID",
                "quality_flags": tuple(sorted(flags)),
                # False also when a later tick or override flagged volume.
                "volume_complete": bool(
                    current["volume_complete"] and not flags & _VOLUME_INCOMPLETE_BAR_FLAGS
                ),
                "first_ingest_seq": first_seq,
                "last_ingest_seq": last_seq,
                "quote_cutoff_seq": last_seq,
                "trading_day": current["trading_day"],
                "action_day": current["action_day"],
                "event_session_date": current["event_session_date"],
                "rules_hash": current["rules_hash"],
                "session_segment": current["session_segment"],
                "connection_generation": generation,
                "bar_id": bar_id,
                "decision_version": bar_id,
                "closure_reason": reason,
                "bar_sequence": feed._bar_sequence,
                "trade_count": current["trade_count"],
                "watermark": _dt.datetime.fromtimestamp(watermark or available_ts, _UTC),
                "max_event_time": _dt.datetime.fromtimestamp(current["last_timestamp"], _UTC),
            }
            if bool(feed.p.closed_bar_quote_capture):
                extensions["quote_events"] = tuple(current.get("quote_events") or ())
            trade_flags = current.get("trade_qualification_flags")
            if trade_flags:
                # Present only when some tick in the bucket was not
                # trade-qualified; the bar's data quality is unaffected.
                extensions["trade_qualification_flags"] = tuple(sorted(trade_flags))
            warnings = current.get("quality_warnings")
            if warnings:
                # Present only when some tick in the bucket had a valid but
                # unusual quote shape (D62-38); the bar stays complete.
                extensions["quality_warnings"] = tuple(sorted(warnings))
            for name in (
                "clock_domain_id",
                "market_factor_calendar_digest",
                "market_factor_target_id",
                "market_factor_product",
                "market_factor_trading_date",
                "market_factor_session_date",
                "market_factor_event_session_date",
                "exchange_id_source",
            ):
                value = current.get(name)
                if value is not None:
                    extensions[name] = value
            for name, value in extensions.items():
                setattr(completed, name, value)
            feed._attach_closed_bar_evidence(completed)
            if getattr(completed, "closed_bar_evidence", None) is not None:
                setattr(
                    completed,
                    "_closed_bar_evidence_dispatch_token",
                    feed._closed_bar_evidence_dispatch_token,
                )
        if not replay and volume_only and feed._incomplete_volume_bars == "lines":
            feed._enqueue_bar_event(
                completed,
                bucket_start,
                deliver_lines=True,
                bar_source="local_aggregation_volume_incomplete",
            )
        else:
            feed._enqueue_bar_event(completed, bucket_start, deliver_lines=complete)
        del feed._bar_builders[bucket_start]
        feed._last_closed_bucket_end = bucket_end
        closed += 1
    feed._bar_builder = next(reversed(feed._bar_builders.values()), None)
    feed._prune_bar_quality_overrides(watermark)
    return closed


def _validate_tick_bucket_config(feed):
    """Reject tick aggregation periods without a defined bucket model."""
    if feed._timeframe == TimeFrame.Ticks:
        return

    if feed._timeframe not in (
        TimeFrame.Seconds,
        TimeFrame.Minutes,
        TimeFrame.Days,
    ):
        raise ValueError("BTAPI_FEED_TIMEFRAME_UNSUPPORTED_FOR_TICK_AGGREGATION")

    compression = feed._compression
    if type(compression) is not int or compression <= 0:
        raise ValueError("BTAPI_FEED_COMPRESSION_UNSUPPORTED_FOR_TICK_AGGREGATION")

def _floor_tick_bucket_boundary(dt_value, interval_seconds):
    """Floor a timestamp to an interval anchored at the Unix epoch."""
    aware = dt_value.utcoffset() is not None
    epoch = _dt.datetime(1970, 1, 1, tzinfo=_UTC if aware else None)
    value = dt_value.astimezone(_UTC) if aware else dt_value
    delta = value - epoch
    elapsed_microseconds = (
        (delta.days * 86400 + delta.seconds) * 1_000_000
        + delta.microseconds
    )
    interval_microseconds = interval_seconds * 1_000_000
    bucket_microseconds = (
        elapsed_microseconds // interval_microseconds * interval_microseconds
    )
    try:
        bucket_start = epoch + _dt.timedelta(microseconds=bucket_microseconds)
        return bucket_start.astimezone(dt_value.tzinfo) if aware else bucket_start
    except OverflowError as exc:
        raise ValueError("BTAPI_FEED_BUCKET_OUT_OF_RANGE") from exc

def _get_bucket_start(feed, dt_value):
    """Floor a tick timestamp to its UTC-epoch aggregation interval.

    Daily compression represents fixed 24-hour UTC intervals anchored at
    the Unix epoch. It does not represent an exchange trading-session day.
    Naive timestamps are interpreted as UTC. Provider-supplied bars use
    their own timestamps and are not bucketed through this method.
    """
    feed._validate_tick_bucket_config()
    if feed._timeframe == TimeFrame.Ticks:
        return dt_value

    if feed._timeframe in (TimeFrame.Seconds, TimeFrame.Minutes):
        interval_seconds = feed._compression
        if feed._timeframe == TimeFrame.Minutes:
            interval_seconds *= 60
        return feed._floor_tick_bucket_boundary(dt_value, interval_seconds)

    # Multi-day buckets start on fixed Unix-epoch day boundaries so the
    # bucket width and the exclusive end remain consistent.
    return feed._floor_tick_bucket_boundary(dt_value, feed._compression * 86400)

def _get_bucket_end(feed, bucket_start):
    """Return the exclusive right edge for a feed bucket."""
    if feed._timeframe == TimeFrame.Ticks:
        return bucket_start
    if feed._timeframe == TimeFrame.Seconds:
        return bucket_start + _dt.timedelta(seconds=feed._compression)
    if feed._timeframe == TimeFrame.Minutes:
        return bucket_start + _dt.timedelta(minutes=feed._compression)
    if feed._timeframe == TimeFrame.Days:
        return bucket_start + _dt.timedelta(days=feed._compression)
    return bucket_start + _dt.timedelta(minutes=feed._compression)

def _get_tick_bucket_end(feed, bucket_start):
    """Return the UTC elapsed-time edge for a supported tick bucket."""
    feed._validate_tick_bucket_config()
    if feed._timeframe == TimeFrame.Ticks:
        return bucket_start
    if feed._timeframe == TimeFrame.Seconds:
        interval_seconds = feed._compression
    elif feed._timeframe == TimeFrame.Minutes:
        interval_seconds = feed._compression * 60
    else:
        interval_seconds = feed._compression * 86400
    try:
        interval = _dt.timedelta(seconds=interval_seconds)
        if bucket_start.tzinfo is None:
            return bucket_start + interval
        return (bucket_start.astimezone(_UTC) + interval).astimezone(bucket_start.tzinfo)
    except OverflowError as exc:
        raise ValueError("BTAPI_FEED_BUCKET_OUT_OF_RANGE") from exc

def _load_orderbook_tick(feed):
    """Load one snapshot per turn so neither another venue nor the broker starves."""
    if feed.store is None:
        return False
    orderbook = feed.store.poll_orderbook(
        feed._dataname, depth=feed.p.orderbook_depth
    )
    if orderbook is None:
        return False
    if getattr(orderbook, "execution_eligible", None) is False:
        feed._handle_event_health(orderbook)
        if feed.p.dispatch_orderbooks:
            feed._dispatch_event("orderbook", EventPriority.ORDERBOOK, orderbook)
        else:
            feed._mark_event_dropped(orderbook, "orderbook_dispatch_disabled")
        return False
    if feed._handle_event_health(orderbook):
        if feed.p.dispatch_orderbooks:
            feed._dispatch_event("orderbook", EventPriority.ORDERBOOK, orderbook)
        else:
            feed._mark_event_dropped(orderbook, "orderbook_dispatch_disabled")
        return False
    bids = _tick_value(orderbook, "bids", default=[]) or []
    asks = _tick_value(orderbook, "asks", default=[]) or []
    from bt_api_py.market_stream_contracts import orderbook_midpoint

    midpoint, error = orderbook_midpoint(bids, asks)
    if error is not None:
        feed._mark_event_dropped(orderbook, f"orderbook_{error}")
        return False
    stamp = _tick_timestamp(orderbook)
    bar = BarEvent(
        timestamp=stamp,
        symbol=feed._dataname,
        exchange=_tick_value(orderbook, "exchange", default=""),
        asset_type=_tick_value(orderbook, "asset_type", default="futures"),
        local_time=_tick_value(orderbook, "local_time", default=stamp),
        **_causal_event_kwargs(orderbook),
        open=midpoint,
        high=midpoint,
        low=midpoint,
        close=midpoint,
        volume=0.0,
    )
    feed._load_bar(
        {
            "datetime": _tick_datetime(orderbook),
            "open": midpoint,
            "high": midpoint,
            "low": midpoint,
            "close": midpoint,
            "volume": 0.0,
            "openinterest": 0.0,
        }
    )
    feed._mark_live()
    if feed.p.dispatch_orderbooks:
        feed._dispatch_event("orderbook", EventPriority.ORDERBOOK, orderbook)
    else:
        feed._mark_event_dropped(orderbook, "orderbook_dispatch_disabled")
    if feed.p.dispatch_bars:
        feed._dispatch_event("bar", EventPriority.BAR, bar)
    return True

def _uses_sdk_market_streams(feed) -> bool:
    """Read the Store's explicit stream-mode contract without API probing."""
    return getattr(feed.store, "uses_sdk_market_streams", False) is True

def _tick_aggregation_configured(feed) -> bool:
    """Whether this feed configuration can deliver ticks for bar building."""
    if feed._timeframe == TimeFrame.Ticks:
        return False
    if feed._replay_tick_adapter is not None:
        return True
    store = feed.store or getattr(feed, "_store", None)
    if store is None:
        return False
    if getattr(store, "_gateway_strategy_config", None) is not None:
        return True
    if getattr(store, "_service_read_only", False):
        return True
    channels = feed.p.market_channels
    if channels is None:
        channels = getattr(store, "_market_channels", None)
    if channels is None:
        # A Store without an explicit channel contract may deliver ticks;
        # fail closed before its start/subscribe methods are called.
        return True
    if isinstance(channels, str):
        channels = (channels,)
    try:
        return "tick" in channels
    except TypeError:
        return True
