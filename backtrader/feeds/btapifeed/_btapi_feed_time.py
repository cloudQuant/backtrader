"""Feed tick/bar time and numeric helpers (moved from base_btapi_feed.py, iter 77 G3a)."""

from __future__ import annotations

from collections.abc import Mapping

from ...utils.bar_projection import normalize_bar as _normalize_bar
from ._btapi_cohort import _tick_value
from ._btapi_feed_flags import _MAX_DIAGNOSTIC_TEXT, _safe_log, _separates_trade_qualification

def _bounded_context_value(value):
    """Keep diagnostic identifiers finite without retaining arbitrary objects."""
    if type(value) is str:
        return value[:_MAX_DIAGNOSTIC_TEXT]
    if type(value) is int and -(2**63) <= value < 2**63:
        return value
    return None


def _set_tick_value(tick, name, value):
    """Set one normalized field on mapping and object event shapes."""
    if isinstance(tick, dict):
        tick[name] = value
    else:
        setattr(tick, name, value)


def _finite_market_number(value):
    """Delegate neutral number normalization to the SDK market contract."""
    from bt_api_py.market_tick_contracts import finite_market_number

    return finite_market_number(value)


def _normalize_bar_with_finality(bar):
    """Project a bar without discarding an explicitly supplied completion state."""
    source = dict(bar) if isinstance(bar, Mapping) else bar
    normalized = _normalize_bar(source)
    if isinstance(source, dict):
        for name in (
            "bar_final",
            "stale",
            "stale_reason",
            "continuity_status",
            "continuity",
            "event_id",
            "symbol",
        ):
            if name in source:
                normalized[name] = source[name]
    return normalized


def _as_utc_datetime(value):
    """Parse an event-time field without silently replacing invalid source time."""
    from bt_api_py.market_tick_contracts import parse_market_event_datetime

    return parse_market_event_datetime(value)


def _tick_timestamp(tick):
    from bt_api_py.market_tick_contracts import market_event_timestamp

    return market_event_timestamp(tick, on_invalid_datetime=_log_invalid_market_datetime)


def _tick_mark_source(tick):
    """Valuation source of one Tick-timeframe line value (iteration 60, F6).

    Only a typed SDK tick that passed this feed's source and quality gates
    (``quality == "GOOD"``, no ``LEGACY_SCHEMA``) is a ``market_tick``. A
    typed tick admitted with valid data but without trade qualification is
    ``market_tick_unqualified`` (not a trusted valuation source).
    """
    flags = _tick_value(tick, "quality_flags", default=()) or ()
    if _tick_value(tick, "quality", default=None) == "GOOD" and "LEGACY_SCHEMA" not in flags:
        return "market_tick"
    if (
        _separates_trade_qualification(tick)
        and _tick_value(tick, "data_quality", default=None) == "GOOD"
    ):
        return "market_tick_unqualified"
    return "legacy_tick"


def _local_bar_source(bar_event):
    """Valuation source of a bar this feed closed locally (iteration 60, F6)."""
    if getattr(bar_event, "replay_bar_status", None) is not None:
        return "replay"
    flags = getattr(bar_event, "quality_flags", None) or ()
    if "LEGACY_SCHEMA" in flags or getattr(bar_event, "quality", None) != "GOOD":
        return "local_aggregation_legacy"
    if getattr(bar_event, "trade_qualification_flags", None):
        # Complete data, but at least one tick was not trade-qualified.
        return "local_aggregation_unqualified"
    return "local_aggregation"


def _tick_datetime(tick):
    from bt_api_py.market_tick_contracts import market_event_utc_naive_datetime

    return market_event_utc_naive_datetime(tick, on_invalid_datetime=_log_invalid_market_datetime)


def _log_invalid_market_datetime(reason):
    messages = {
        "timestamp_datetime": "btapifeed:132 ignored ValueError",
        "datetime_timestamp": "btapifeed:147 ignored TypeError,ValueError",
        "datetime_datetime": "btapifeed:159 ignored ValueError",
    }
    _safe_log("debug", messages[reason])


def _causal_event_kwargs(event):
    """Copy standard timing and identity fields into derived events."""
    return {
        key: _tick_value(event, key, default=None)
        for key in (
            "exchange_time",
            "received_wall_time",
            "received_monotonic_ns",
            "clock_domain_id",
            "sequence",
            "previous_sequence",
            "snapshot_or_delta",
            "continuity_status",
            "stale",
            "stale_reason",
            "source",
            "event_id",
            "coalesced_count",
        )
        if _tick_value(event, key, default=None) is not None
    }


