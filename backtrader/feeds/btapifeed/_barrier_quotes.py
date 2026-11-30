"""Pure quote validation for the Feed's immutable closed-bar barrier.

No source clock or trading qualification is created here. Callers supply the
bar and quote evidence; this module only rejects incomplete/conflicting input.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Dict, Optional

from ._barrier_clock import _freeze
from ._barrier_primitives import (
    _MISSING,
    _alias,
    _datetime,
    _number,
    _time_is_explicitly_aware,
    _value,
)

if TYPE_CHECKING:
    from .barrier import BarEvidence, QuoteCutoffResult

_GOOD_QUALITY = frozenset({"GOOD", "OK", "COMPLETE", "VALID"})


def _quote_mapping(event: Any, *, bar: BarEvidence) -> Optional[Dict[str, Any]]:
    """Detach a neutral quote snapshot without provider-specific adaptation."""

    if isinstance(event, Mapping):
        return dict(event)
    if hasattr(event, "__dict__"):
        return dict(vars(event))
    return None


def _quote_monotonic_seconds(event: Mapping[str, Any]) -> float:
    """Normalize seconds and nanosecond aliases without guessing units."""

    seconds = _alias(
        event,
        "received_monotonic",
        "recv_monotonic",
        "receive_monotonic",
        default=_MISSING,
    )
    nanoseconds = _alias(
        event,
        "received_monotonic_ns",
        "recv_monotonic_ns",
        "receive_monotonic_ns",
        default=_MISSING,
    )
    parsed_seconds = None
    parsed_nanoseconds = None
    if seconds is not _MISSING:
        parsed_seconds = _number(seconds, "quote.received_monotonic", nonnegative=True)
    if nanoseconds is not _MISSING:
        if type(nanoseconds) is not int or nanoseconds < 0:
            raise ValueError("quote monotonic nanosecond fields must be integers")
        parsed_nanoseconds = nanoseconds / 1_000_000_000.0
    if parsed_seconds is None and parsed_nanoseconds is None:
        raise ValueError("quote receive monotonic evidence is required")
    if (
        parsed_seconds is not None
        and parsed_nanoseconds is not None
        and not math.isclose(parsed_seconds, parsed_nanoseconds, rel_tol=0.0, abs_tol=1.0e-12)
    ):
        raise ValueError("conflicting aliases: quote receive monotonic units")
    return parsed_seconds if parsed_seconds is not None else parsed_nanoseconds


def _runtime_barrier_types():
    from .barrier import BarBarrierReason, QuoteCutoffResult

    return BarBarrierReason, QuoteCutoffResult


def _quote_filter(
    event: Any,
    *,
    bar: BarEvidence,
    max_skew_ms: float,
) -> QuoteCutoffResult:
    BarBarrierReason, QuoteCutoffResult = _runtime_barrier_types()
    data = _quote_mapping(event, bar=bar)
    if data is None:
        return QuoteCutoffResult(False, BarBarrierReason.BLOCKED_QUOTE_CUTOFF)
    try:
        symbol = _alias(data, "symbol", "instrument_id", default=_MISSING)
        exchange = _alias(data, "exchange", "exchange_id", default=_MISSING)
        sequence = _alias(data, "ingest_seq", "sequence", default=_MISSING)
        generation = _alias(data, "generation", "connection_generation", default=_MISSING)
        trading_day = _alias(data, "trading_day", "trading_date", default=_MISSING)
        rules_hash = _alias(data, "rules_hash", default=_MISSING)
        domain = _alias(data, "clock_domain", "clock_domain_id", default=_MISSING)
        mode = _alias(data, "clock_mode", default=_MISSING)
        quality = _alias(data, "quality", "quote_quality", "quality_status", default=_MISSING)
        volume_complete = _alias(data, "volume_complete", default=_MISSING)
        session = _alias(data, "session_segment", "session", default=_MISSING)
        candidate = _alias(data, "candidate_id", default=_MISSING)
        event_time_raw = _alias(
            data,
            "event_time",
            "event_time_utc",
            "exchange_time",
            default=_MISSING,
        )
        receive_time_raw = _alias(
            data,
            "received_at",
            "recv_time_utc",
            "received_wall_time",
            "receive_time",
            default=_MISSING,
        )
        if symbol != bar.symbol:
            return QuoteCutoffResult(False, BarBarrierReason.QUOTE_SCOPE_MISMATCH, symbol=symbol)
        if exchange != bar.exchange:
            return QuoteCutoffResult(False, BarBarrierReason.QUOTE_EXCHANGE_MISMATCH, symbol=symbol)
        if type(sequence) is not int or sequence <= 0:
            return QuoteCutoffResult(False, BarBarrierReason.BLOCKED_QUOTE_CUTOFF, symbol=symbol)
        if sequence > bar.quote_cutoff_seq:
            return QuoteCutoffResult(False, BarBarrierReason.QUOTE_AFTER_CUTOFF, symbol=symbol)
        if type(generation) is not int or generation <= 0:
            return QuoteCutoffResult(False, BarBarrierReason.QUOTE_IDENTITY_MISSING, symbol=symbol)
        if generation != bar.generation:
            return QuoteCutoffResult(False, BarBarrierReason.GENERATION_MISMATCH, symbol=symbol)
        if not isinstance(trading_day, str):
            return QuoteCutoffResult(False, BarBarrierReason.QUOTE_IDENTITY_MISSING, symbol=symbol)
        if trading_day != bar.trading_day:
            return QuoteCutoffResult(
                False, BarBarrierReason.QUOTE_TRADING_DAY_MISMATCH, symbol=symbol
            )
        if not isinstance(rules_hash, str):
            return QuoteCutoffResult(False, BarBarrierReason.QUOTE_IDENTITY_MISSING, symbol=symbol)
        if rules_hash != bar.rules_hash:
            return QuoteCutoffResult(
                False, BarBarrierReason.QUOTE_RULES_HASH_MISMATCH, symbol=symbol
            )
        if not isinstance(domain, str):
            return QuoteCutoffResult(False, BarBarrierReason.QUOTE_IDENTITY_MISSING, symbol=symbol)
        if domain != bar.clock_domain:
            return QuoteCutoffResult(False, BarBarrierReason.CLOCK_DOMAIN_MISMATCH, symbol=symbol)
        if mode is _MISSING or mode != bar.clock_mode:
            return QuoteCutoffResult(False, BarBarrierReason.CLOCK_MODE_MISMATCH, symbol=symbol)
        if not isinstance(session, str) or session != bar.session_segment:
            return QuoteCutoffResult(False, BarBarrierReason.QUOTE_SCOPE_MISMATCH, symbol=symbol)
        if bar.candidate_id and (candidate is _MISSING or candidate != bar.candidate_id):
            return QuoteCutoffResult(False, BarBarrierReason.QUOTE_SCOPE_MISMATCH, symbol=symbol)
        if (
            quality is _MISSING
            or not isinstance(quality, str)
            or quality.upper() not in _GOOD_QUALITY
        ):
            return QuoteCutoffResult(False, BarBarrierReason.QUOTE_QUALITY_INVALID, symbol=symbol)
        if volume_complete is not True:
            return QuoteCutoffResult(False, BarBarrierReason.BLOCKED_QUOTE_CUTOFF, symbol=symbol)
        if event_time_raw is _MISSING or receive_time_raw is _MISSING:
            return QuoteCutoffResult(False, BarBarrierReason.BLOCKED_QUOTE_CUTOFF, symbol=symbol)
        if bar.clock_mode == "live" and (
            not _time_is_explicitly_aware(event_time_raw)
            or not _time_is_explicitly_aware(receive_time_raw)
        ):
            return QuoteCutoffResult(False, BarBarrierReason.BLOCKED_QUOTE_CUTOFF, symbol=symbol)
        received_mono = _quote_monotonic_seconds(data)
    except (TypeError, ValueError) as error:
        symbol = _value(data, "symbol", "instrument_id")
        reason = (
            BarBarrierReason.QUOTE_IDENTITY_CONFLICT
            if str(error).startswith("conflicting aliases")
            else BarBarrierReason.BLOCKED_QUOTE_CUTOFF
        )
        return QuoteCutoffResult(False, reason, symbol=symbol)
    try:
        event_time = _datetime(event_time_raw, "quote.event_time")
        receive_time = _datetime(receive_time_raw, "quote.received_at")
    except ValueError:
        return QuoteCutoffResult(False, BarBarrierReason.BLOCKED_QUOTE_CUTOFF, symbol=symbol)
    if event_time >= bar.bucket_end:
        return QuoteCutoffResult(False, BarBarrierReason.QUOTE_FUTURE_DATA, symbol=symbol)
    if receive_time > bar.seal_received_at:
        return QuoteCutoffResult(False, BarBarrierReason.QUOTE_AFTER_SEAL, symbol=symbol)
    if received_mono > bar.seal_received_mono:
        return QuoteCutoffResult(False, BarBarrierReason.QUOTE_AFTER_SEAL, symbol=symbol)
    if event_time > receive_time:
        return QuoteCutoffResult(False, BarBarrierReason.QUOTE_FUTURE_DATA, symbol=symbol)
    try:
        # Receive wall time and monotonic time are one observation.  Validate
        # them against the bar's frozen mapping before admitting the event;
        # comparing each field only with its own cutoff would permit a stale
        # monotonic value to masquerade as a historical quote.
        bar.clock_mapping.validate_pair(receive_time, received_mono)
    except ValueError:
        return QuoteCutoffResult(False, BarBarrierReason.CLOCK_MAPPING_MISMATCH, symbol=symbol)
    # This function is a frozen-bar cutoff check. Provider mapping and clock
    # qualification belong to the SDK tick boundary; this layer only accepts
    # an already normalized neutral snapshot with explicit frozen scope.
    del max_skew_ms
    data.update(
        {
            "symbol": symbol,
            "exchange": exchange,
            "event_time": event_time,
            "received_at": receive_time,
            "received_monotonic": received_mono,
            "ingest_seq": sequence,
            "generation": generation,
            "trading_day": trading_day,
            "rules_hash": rules_hash,
            "session_segment": session,
            "clock_domain": domain,
            "clock_mode": mode,
            "quality": quality,
            "volume_complete": volume_complete,
        }
    )
    return QuoteCutoffResult(True, BarBarrierReason.READY, symbol=symbol, event=_freeze(data))


def validate_quote_against_bar(
    event: Any, *, bar: BarEvidence, max_skew_ms: float = 500.0
) -> QuoteCutoffResult:
    """Validate one quote without mutating a barrier or its decision input."""

    return _quote_filter(event, bar=bar, max_skew_ms=max_skew_ms)
