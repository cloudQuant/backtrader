"""Stateless Direct Broker time, calendar, identity and quantity helpers.

They never open a session, read account state or establish provider authority.
The Broker mode module re-exports these names for its existing callers/tests.
"""

from __future__ import annotations

import datetime as _dt
import math
import time
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Dict, List, Optional

from ...order import Order
from ...position import Position

_CALENDAR_REF_MAX_LEN = 256

_QTY_REL_TOL = 1e-9

_REFUSAL_REASON_PRIORITY = (
    "RECEIVE_TIME_MAX_AGE_INVALID",
    "EVENT_TIME_MAX_AGE_INVALID",
    "NOW_MONOTONIC_INVALID",
    "RECEIVE_AGE_INVALID",
    "REALTIME_TICK_UNAVAILABLE",
    "TICK_EVENT_TIME_UNAVAILABLE",
    "TICK_RECEIVE_TIME_UNAVAILABLE",
    "TICK_RECEIVE_MONOTONIC_UNAVAILABLE",
    "SOURCE_CLOCK_UNVERIFIED",
    "RECEIVE_CLOCK_UNVERIFIED",
    "EVENT_TIME_AFTER_RECEIVE",
    "FRESHNESS_UNAVAILABLE",
    "FRESHNESS_INVALID",
    "RECEIVE_TIME_STALE",
    "EVENT_TIME_STALE",
    "FRESHNESS_STALE",
    "UPSTREAM_EXECUTION_INELIGIBLE",
)
_REFUSAL_REASON_RANK = {code: rank for rank, code in enumerate(_REFUSAL_REASON_PRIORITY)}


def _utc_now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def _monotonic() -> float:
    """Monotonic seconds of the trade re-match window (patched by tests)."""
    return time.monotonic()


def _utc_text(value: Optional[_dt.datetime] = None) -> str:
    return (value or _utc_now()).astimezone(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _parse_utc(text: Optional[str]) -> Optional[_dt.datetime]:
    if not text:
        return None
    try:
        value = _dt.datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=_dt.timezone.utc)


def _num(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) else 0.0


def _valid_trading_day(value: Any) -> bool:
    """``YYYYMMDD`` text of a real date (the provider session trading-day form)."""
    if type(value) is not str or len(value) != 8 or not value.isdigit():
        return False
    try:
        _dt.datetime.strptime(value, "%Y%m%d")
    except ValueError:
        return False
    return True


def _calendar_ref(value: Any) -> Optional[str]:
    """A usable calendar reference string, else ``None`` (never a guess)."""
    if (
        type(value) is not str
        or not value
        or value != value.strip()
        or len(value) > _CALENDAR_REF_MAX_LEN
    ):
        return None
    return value


def _target_calendar_ref(target: Any) -> Optional[str]:
    if type(target) is not dict:
        return None
    return _calendar_ref(target.get("calendar_ref"))


def _trading_day_date(value: Any) -> Optional[_dt.date]:
    """``YYYYMMDD`` text as its date, else ``None`` (never a guess)."""
    if not _valid_trading_day(value):
        return None
    # ``_valid_trading_day`` already parsed this exact text as a real date.
    return _dt.date(int(value[0:4]), int(value[4:6]), int(value[6:8]))


def _published_calendar_ref(binding: Any) -> Optional[str]:
    """The published file calendar identity in use: version + publication.

    Only a ``BOUND``/``STALE`` Feed binding with both Store-validated
    identifiers names a usable identity; a retained version stays usable after
    a failed re-read (``STALE``). Anything else (``UNBOUND``/``UNAVAILABLE``,
    a missing identifier or an over-long composite) is unknown, never matched.
    """
    if binding is None or getattr(binding, "status", None) not in ("BOUND", "STALE"):
        return None
    version = _calendar_ref(getattr(binding, "calendar_ref", None))
    publication = _calendar_ref(getattr(binding, "publication_id", None))
    if version is None or publication is None:
        return None
    if version == publication:
        return version
    return _calendar_ref(version + "#" + publication)


def _finite_calendar_code(value: Any, default: Optional[str]) -> Optional[str]:
    """A report-safe finite code (uppercase/digits/underscore), else ``default``."""
    if type(value) is str and 0 < len(value) <= 64:
        if all(
            character.isupper() or character.isdigit() or character == "_" for character in value
        ):
            return value
    return default


def _calendar_instant_text(value: Any) -> Optional[str]:
    """A timezone-aware instant as UTC text, else ``None``."""
    if type(value) is not _dt.datetime or value.utcoffset() is None:
        return None
    return _utc_text(value)


def _settlement_class(outcome: Optional[Dict[str, Any]]) -> str:
    """Classify one settlement step of a trading-day switch (D62-29).

    ``unclear`` means a confirmation was durably committed (so it may have been
    sent) without a confirmed result: it is never repeated automatically.
    ``unverified`` means nothing was committed, hence nothing was sent, and a
    later read-first attempt is allowed.
    """
    if not outcome:
        return "not_run"
    if outcome.get("skipped"):
        return "skipped"
    if outcome.get("error") is None and outcome.get("value") == "confirmed":
        return "confirmed"
    if outcome.get("marker_id"):
        return "unclear"
    return "unverified"


def _positive_finite(value: Any, *, absolute: bool = False) -> bool:
    """``value`` is a finite number above zero (its magnitude when ``absolute``)."""
    if value is None or isinstance(value, bool):
        return False
    try:
        number = float(value)
    except (TypeError, ValueError):
        return False
    if absolute:
        number = abs(number)
    return math.isfinite(number) and number > 0


def main_refusal_reason(reasons: Any) -> str:
    """The main cause among a refused qualification's ``reasons`` (decision 6).

    The highest-priority known code (see ``_REFUSAL_REASON_PRIORITY``), else
    the first reported code, else ``UNSPECIFIED``.
    """
    reasons = tuple(str(reason) for reason in reasons or ())
    known = [reason for reason in reasons if reason in _REFUSAL_REASON_RANK]
    if known:
        return min(known, key=_REFUSAL_REASON_RANK.__getitem__)
    return reasons[0] if reasons else "UNSPECIFIED"


def _trade_qualification_reader(data: Any) -> Any:
    """The ``trade_qualification`` of ``data``, or of the feed it was cloned from.

    A resampled/replayed clone (``DataClone``) keeps its source feed in
    ``.data`` but has no qualification of its own; the source feed's is the
    one that proves LIVE status and clock quality. Anything else without the
    contract (e.g. a strategy placeholder) yields ``None``.
    """
    for candidate in (data, getattr(data, "data", None)):
        reader = getattr(candidate, "trade_qualification", None) if candidate is not None else None
        if callable(reader):
            return reader
    return None


def identity_keys(fields: Dict[str, Any], client_order_id: Optional[str]) -> List[tuple]:
    """Lookup keys of one native identity.

    CTP ``OrderRef`` is unique only inside one FrontID/SessionID, so the
    session triple is the order key; the venue order id (``ExchangeID`` +
    ``OrderSysID``) is learned from returns and keys trades.  Venues without a
    session identity fall back to their client order id.
    """
    keys = []
    front, session, ref = fields.get("front_id"), fields.get("session_id"), fields.get("order_ref")
    if front is not None and session is not None and ref:
        keys.append(("s", int(front), int(session), str(ref)))
    venue, sys_id = fields.get("exchange_id"), fields.get("order_sys_id")
    if venue and sys_id:
        keys.append(("x", str(venue), str(sys_id).strip()))
    if not keys and client_order_id:
        keys.append(("c", str(client_order_id)))
    return keys


def _strong_identity(keys: List[tuple]) -> bool:
    """A strong native identity: CTP session triple or ``ExchangeID`` + ``OrderSysID``.

    D63-38 (user decision 2026-11-07) concludes "not at the venue" from a
    complete same-day order query only for such an identity; a client order
    id alone (OKX/Binance routes) keeps today's recovery behaviour.
    """
    return any(key[0] in ("s", "x") for key in keys)


def _qty_tol(*scale: Any) -> float:
    """Residue tolerance of quantities of this ``scale``: 1e-9, relative above 1."""
    return _QTY_REL_TOL * max([1.0] + [abs(float(value)) for value in scale])


def _qty_sum(*values: Any) -> float:
    """Decimal sum of quantities (each its shortest float text) as a float."""
    total = Decimal(0)
    for value in values:
        total += Decimal(repr(float(value)))
    return float(total)


def _exact_execution(order: Order, before: float, size: float) -> None:
    """Exact ``executed.size``/``remsize`` after ``order.execute`` applied ``size``.

    ``OrderData.addbit`` subtracts in binary floats; the direct path recomputes
    both from the decimal fill sum and completes a remainder within the
    tolerance of the order size (backtest ``Order`` semantics are unchanged).
    """
    executed = order.executed
    filled = _qty_sum(before, size)
    remaining = _qty_sum(order.size, -filled)
    if abs(remaining) <= _qty_tol(order.size):
        filled, remaining = float(order.size), 0.0
    executed.size = filled
    executed.remsize = remaining


def _exact_leg_update(signed: Position, before: float, size: float, result: tuple) -> tuple:
    """Exact signed leg after ``Position.update(size)``; returns its result tuple.

    A residue of a full close is flat, never a remaining or a reversed
    position (``Position.update`` reads -1e-16 as a new opposite position).
    """
    psize, pprice, opened, closed = result
    exact = _qty_sum(before, size)
    if abs(exact) <= _qty_tol(before, size):
        signed.size, signed.price = 0.0, 0.0
        signed.upopened, signed.upclosed = 0, size
        return 0.0, 0.0, 0, size
    if opened and closed:  # a real reversal: the opened part is the new size
        opened = signed.upopened = exact
    signed.size = exact
    return exact, pprice, opened, closed


def _snapshot_qty(value: Any) -> Any:
    """Whole lots stay integers; fractional venue quantities are kept exactly.

    CTP lots are integers; OKX contracts and Binance base quantities can be
    fractional (e.g. 0.002 BTC) and must never be rounded away.
    """
    number = round(float(value), 12)
    if abs(number) < 1e-12:
        return 0
    return int(number) if number.is_integer() else number


def _snapshot_position_side(
    split: Mapping[str, Mapping[str, Any]], name: str, total: Any
) -> Dict[str, Any]:
    """Build one snapshot side from the split for its own symbol."""
    today = split["today"][name]
    yesterday = split["yesterday"][name]
    return {
        "total": total,
        "today": None if today is None else _snapshot_qty(today),
        "yesterday": None if yesterday is None else _snapshot_qty(yesterday),
    }


def _leg_fact(fact: Any) -> Any:
    """Map a one-way (``net``) venue position onto the long or short leg."""
    if fact.side in ("long", "short"):
        return fact
    total = _num(fact.total)
    if not total:
        return None
    import dataclasses

    return dataclasses.replace(
        fact, side="long" if total > 0 else "short", total=abs(total), today=None, yesterday=None
    )


def capture_valid_intent(valid: Any) -> Dict[str, Any]:
    """Original ``valid`` intent, captured before ``Order`` converts it (D62-31)."""
    if valid is None:
        return {"kind": "unspecified", "value": None}
    if valid == Order.DAY or (isinstance(valid, _dt.timedelta) and valid == _dt.timedelta()):
        return {"kind": "day", "value": None}
    if isinstance(valid, _dt.timedelta):
        return {"kind": "timedelta", "value": valid.total_seconds()}
    return {"kind": "absolute", "value": str(valid)}
