"""Primitive field, time and number readers shared by the Feed barrier."""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime
from typing import Any, Optional

from ...utils.log_message import get_logger

logger = get_logger("backtrader.feeds.btapifeed.barrier")
UTC = __import__("datetime").timezone.utc
_MAX_ABS_NUMBER = 1.0e30
_MISSING = object()
_PROVENANCE_PLACEHOLDERS = frozenset(
    {"unknown", "unverified", "n/a", "na", "none", "null", "unset", "placeholder"}
)


__all__ = (
    "UTC",
    "_MAX_ABS_NUMBER",
    "_MISSING",
    "_PROVENANCE_PLACEHOLDERS",
    "_alias",
    "_bar_seal_monotonic",
    "_datetime",
    "_delta_nanoseconds",
    "_mono",
    "_number",
    "_optional_datetime",
    "_provenance_text",
    "_text",
    "_time_is_explicitly_aware",
    "_valid_trading_day",
    "_value",
)


def _value(item: Any, *names: str, default: Any = None) -> Any:
    if isinstance(item, Mapping):
        for name in names:
            if name in item:
                return item[name]
        return default
    for name in names:
        if hasattr(item, name):
            result = getattr(item, name)
            if result is not None:
                return result
    return default


def _alias(item: Any, *names: str, default: Any = _MISSING) -> Any:
    """Read aliases only when every supplied spelling carries the same value."""

    values = []
    if isinstance(item, Mapping):
        values = [(name, item[name]) for name in names if name in item]
    else:
        values = [(name, getattr(item, name)) for name in names if hasattr(item, name)]
    if not values:
        return default
    first = values[0][1]
    if any(value != first for _, value in values[1:]):
        fields = ", ".join(name for name, _ in values)
        raise ValueError(f"conflicting aliases: {fields}")
    return first


def _text(value: Any, field: str, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str) or (not allow_empty and not value) or value.strip() != value:
        raise ValueError(f"{field} must be an exact non-empty string")
    return value


def _provenance_text(value: Any, field: str) -> str:
    value = _text(value, field)
    if value.casefold() in _PROVENANCE_PLACEHOLDERS:
        raise ValueError(f"{field} must identify a verified provenance scope")
    return value


def _number(value: Any, field: str, *, nonnegative: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a finite number")
    result = float(value)
    if not math.isfinite(result) or abs(result) >= _MAX_ABS_NUMBER:
        raise ValueError(f"{field} must be a finite number")
    if not nonnegative and result <= 0:
        raise ValueError(f"{field} must be positive")
    if nonnegative and result < 0:
        raise ValueError(f"{field} must be non-negative")
    return result


def _datetime(value: Any, field: str) -> datetime:
    """Return an aware UTC time.

    Naive datetimes are interpreted as UTC only for deterministic local
    replay fixtures.  Live producers should provide an aware UTC value.
    """

    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            parsed = datetime.fromtimestamp(float(value), UTC)
        except (OverflowError, OSError, ValueError) as error:
            logger.error("barrier:109 re-raising OverflowError,OSError,ValueError", exc_info=True)
            raise ValueError(f"{field} must be a valid UTC time") from error
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as error:
            logger.error("barrier:114 re-raising ValueError", exc_info=True)
            raise ValueError(f"{field} must be a valid UTC time") from error
    else:
        raise ValueError(f"{field} must be a valid UTC time")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=UTC)
    else:
        parsed = parsed.astimezone(UTC)
    return parsed


def _optional_datetime(value: Any, field: str) -> Optional[datetime]:
    return None if value is None else _datetime(value, field)


def _valid_trading_day(value: str) -> bool:
    if len(value) != 8 or not value.isascii() or not value.isdecimal():
        return False
    try:
        datetime.strptime(value, "%Y%m%d")
    except ValueError:
        return False
    return True


def _mono(value: Any, field: str) -> float:
    """Normalize a caller-supplied monotonic reading to seconds.

    ``seal_received_mono`` is intentionally in seconds because the public
    barrier deadlines are seconds.  A nanosecond alias is accepted and
    converted exactly once for integration with provider event metadata.
    """

    return _number(value, field, nonnegative=True)


def _bar_seal_monotonic(item: Any) -> Any:
    """Adapt explicit seconds/ns feed aliases without inferring units."""

    seconds = _alias(item, "seal_received_mono", "received_monotonic", default=_MISSING)
    nanoseconds = _alias(
        item,
        "seal_received_monotonic_ns",
        "received_monotonic_ns",
        "recv_monotonic_ns",
        default=_MISSING,
    )
    if seconds is _MISSING and nanoseconds is _MISSING:
        return _MISSING
    converted = None
    if nanoseconds is not _MISSING:
        if type(nanoseconds) is not int or nanoseconds <= 0:
            raise ValueError("seal monotonic nanosecond fields must be positive integers")
        converted = nanoseconds / 1_000_000_000.0
    if seconds is not _MISSING:
        parsed = _mono(seconds, "seal_received_mono")
        if converted is not None and not math.isclose(
            parsed, converted, rel_tol=0.0, abs_tol=1.0e-12
        ):
            raise ValueError("conflicting aliases: seal monotonic units")
        return parsed
    return converted


def _time_is_explicitly_aware(value: Any) -> bool:
    if isinstance(value, datetime):
        return value.tzinfo is not None and value.utcoffset() is not None
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return False
        return parsed.tzinfo is not None and parsed.utcoffset() is not None
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _delta_nanoseconds(later: datetime, earlier: datetime) -> int:
    """Return an exact integral nanosecond delta for two UTC datetimes."""

    delta = later - earlier
    return (
        (delta.days * 24 * 60 * 60) + delta.seconds
    ) * 1_000_000_000 + delta.microseconds * 1_000
