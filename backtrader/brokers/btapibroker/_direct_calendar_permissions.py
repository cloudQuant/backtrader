"""Direct Broker calendar bindings and read-only trading-permission observations.

Feed/provider bindings are validated by the Store/SDK. These helpers preserve
the Broker's finite refusal reasons and never turn unavailable observations
into authorization or a direct write.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any, Dict, List, Optional, Tuple

from ...order import Order

from ...utils.log_message import get_logger, throttled_warning
from ._direct_helpers import (
    _calendar_instant_text,
    _calendar_ref,
    _finite_calendar_code,
    _published_calendar_ref,
    _trading_day_date,
    _utc_now,
    _valid_trading_day,
)

_log = get_logger("backtrader.brokers.btapibroker._btapi_direct_mode")
_MAX_PERMISSION_REPORT_SYMBOLS = 32
INSTRUMENT_STATUS_PAUSED = "instrument_status_paused"
INSTRUMENT_STATUS_CLOSED = "instrument_status_closed"
INSTRUMENT_STATUS_UNKNOWN = "instrument_status_unknown"
INSTRUMENT_STATUS_NO_OBSERVATION = "instrument_status_no_observation"
INSTRUMENT_STATUS_UNAVAILABLE = "instrument_status_unavailable"
INSTRUMENT_STATUS_SCOPE_INVALID = "instrument_status_scope_invalid"
INSTRUMENT_STATUS_CODES = frozenset(
    (
        INSTRUMENT_STATUS_PAUSED,
        INSTRUMENT_STATUS_CLOSED,
        INSTRUMENT_STATUS_UNKNOWN,
        INSTRUMENT_STATUS_NO_OBSERVATION,
        INSTRUMENT_STATUS_UNAVAILABLE,
        INSTRUMENT_STATUS_SCOPE_INVALID,
    )
)


def _direct_read_permissions(broker) -> None:
    """Read the strategy instruments' trading-permission facts once.

    Only on routes that send an explicit offset (CTP); facades or
    providers without the read leave the Broker unchanged.  The SDK/
    provider own the facts; the Broker keeps only the definitive
    negatives of a complete result for :meth:`_direct_precheck` and a
    bounded, value-free summary under ``report["permissions"]``.  Unknown
    or incomplete facts never refuse an order (the venue stays
    authoritative), and they are never treated as a permission either.
    The BT ``net``/``dual_side`` projection plays no part here.
    """
    broker._direct_permissions = None
    broker._direct_permission_denials = {}
    if not broker._direct_require_offset or not broker.p.direct_permission_check:
        return
    reader = getattr(broker._direct_api, "direct_trading_permissions", None)
    if not callable(reader):
        return
    symbols = sorted(str(name) for name in (getattr(broker.store, "_sdk_routes", None) or {}))
    if not symbols:
        return
    venues = {
        symbol: broker._direct_symbol_venue[symbol]
        for symbol in symbols
        if broker._direct_symbol_venue.get(symbol)
    }
    try:
        facts = reader(
            broker._direct_exchange,
            symbols,
            exchange_ids=venues or None,
            timeout=float(broker.p.direct_permission_timeout),
            max_duration=float(broker.p.direct_permission_max_duration),
        )
    except Exception as exc:
        code = str(getattr(exc, "code", None) or type(exc).__name__)[:80]
        if code != "capability_not_supported":
            broker._direct_report["permissions"] = {"status": "read_failed", "reason": code}
            _log.warning("direct trading-permission read failed: %s", code)
        return
    try:
        report = broker._direct_permission_report(facts)
        denials: Dict[str, str] = {}
        if facts.complete is True and facts.session_consistent is True:
            for entry in facts.instruments:
                reasons = tuple(entry.denial_reasons or ())
                if entry.outcome == "known_negative" and reasons:
                    denials[str(entry.symbol)] = str(reasons[0])
    except Exception as exc:  # an unreadable result proves nothing
        broker._direct_report["permissions"] = {
            "status": "unreadable",
            "reason": type(exc).__name__,
        }
        return
    broker._direct_permissions = facts
    broker._direct_permission_denials = denials
    broker._direct_report["permissions"] = report
    for symbol, reason in sorted(denials.items()):
        _log.warning("direct orders for %s will be refused: %s", symbol, reason)


def _direct_permission_report(facts: Any) -> Dict[str, Any]:
    instruments: Dict[str, Any] = {}
    for entry in tuple(facts.instruments)[:_MAX_PERMISSION_REPORT_SYMBOLS]:
        instruments[str(entry.symbol)] = {
            "venue": entry.venue,
            "outcome": str(entry.outcome),
            "denial_reasons": [str(reason) for reason in entry.denial_reasons][:5],
            "facts": {str(fact.name): f"{fact.status}:{fact.reason}" for fact in entry.facts},
            "trading_code_kinds": [str(kind) for kind in getattr(entry, "trading_code_kinds", ())][
                :5
            ],
        }
    return {
        "status": "complete" if facts.complete is True else "incomplete",
        "current": True,
        "trading_day": facts.trading_day,
        "session_generation": facts.session_generation,
        "native_queries": int(getattr(facts, "native_queries", 0) or 0),
        # Codes only: the bracketed native detail is dropped.
        "blockers": [str(item).split("[", 1)[0] for item in facts.blockers][:8],
        "proves_permission": False,
        "instruments": instruments,
    }


def _direct_permissions_current(broker) -> bool:
    """The stored facts belong to the provider's current session and day."""
    facts = broker._direct_permissions
    if facts is None:
        return False
    try:
        provider = broker._direct_api.direct_writes().provider(broker._direct_exchange)
        generation = provider.session_generation()
        trading_day = provider.trading_day()
    except Exception:
        return False
    return (
        generation is not None
        and generation == facts.session_generation
        and trading_day is not None
        and str(trading_day) == str(facts.trading_day)
    )


def _direct_permission_denial(broker, symbol: str) -> Optional[str]:
    """A definitive negative for ``symbol`` that still applies, else ``None``."""
    reason = broker._direct_permission_denials.get(symbol)
    if reason is None:
        return None
    if not broker._direct_permissions_current():
        # Facts of another session or trading day are unknown now (D62-25).
        broker._direct_permission_denials = {}
        report = broker._direct_report.get("permissions")
        if isinstance(report, dict):
            report["current"] = False
        _log.info("direct trading-permission facts expired with their session")
        return None
    return reason


def _direct_phase(broker, symbol: str, at: Optional[_dt.datetime] = None):
    if broker._direct_schedule is None:
        return None
    try:
        return broker._direct_schedule.session_state(symbol, at or _utc_now())
    except Exception:
        return None


def _direct_waiting_instrument_status(
    broker, order: Order, meta: Dict[str, Any], now, *, calendar_version=None
):
    """Compose a waiting order's current phase without changing its target.

    The SDK result is only a phase observation; it does not authorize a
    write or replace the existing target, market and execution checks.
    An attached but unavailable source leaves the FIFO order waiting.
    """
    store = broker.store
    configured = getattr(store, "instrument_status_source_configured", None)
    if not callable(configured):
        return None, False
    try:
        selected = configured()
    except Exception:
        return INSTRUMENT_STATUS_UNAVAILABLE, False
    if selected is False:
        return None, False
    if selected is not True:
        return INSTRUMENT_STATUS_UNAVAILABLE, False
    target = meta.get("target_session")
    if type(target) is not dict or target.get("trading_day") != broker._direct_trading_day:
        return INSTRUMENT_STATUS_SCOPE_INVALID, False
    scope = broker._direct_instrument_status_scope(order, meta, at=now)
    if scope is None:
        return INSTRUMENT_STATUS_SCOPE_INVALID, False
    reader = getattr(store, "instrument_status", None)
    if not callable(reader):
        return INSTRUMENT_STATUS_UNAVAILABLE, False
    try:
        from bt_api_py.instrument_status_composition import InstrumentStatusComposition

        if calendar_version is None:
            calendar_version = getattr(
                broker._direct_feed_binding(order.data), "calendar_ref", None
            )
        status = reader(**scope)
        if (
            type(status) is not InstrumentStatusComposition
            or status.venue != scope["venue"]
            or status.instrument != scope["instrument"]
            or status.trading_day != scope["trading_day"].isoformat()
            or status.calendar_state != "COMPLETE"
            or status.calendar_ref != calendar_version
            or status.authorizes_trading is not False
        ):
            return INSTRUMENT_STATUS_UNAVAILABLE, False
    except Exception:
        return INSTRUMENT_STATUS_UNAVAILABLE, False
    state = status.state
    if state == "PAUSED":
        code = INSTRUMENT_STATUS_PAUSED
    elif state == "CLOSED":
        code = INSTRUMENT_STATUS_CLOSED
    elif state != "TRADABLE" or status.session_phase != "CONTINUOUS":
        code = INSTRUMENT_STATUS_UNKNOWN
    elif (
        status.observation_state == "CURRENT"
        and status.source == "OBSERVATION"
        and status.observation_generation == scope["session_generation"]
        and status.observation_trading_day == scope["trading_day"].strftime("%Y%m%d")
    ):
        broker._direct_note_instrument_status(order, status, None)
        return None, True
    else:
        # Neither ABSENT nor NEVER_OBSERVED proves that the source recovered
        # after losing an old observation. D67-16 needs a provider/SDK
        # recovery contract before such a result can release this queue.
        code = INSTRUMENT_STATUS_NO_OBSERVATION
    broker._direct_note_instrument_status(order, status, code)
    return code, False


def _direct_instrument_status_scope(
    broker, order: Order, meta: Dict[str, Any], *, at=None
) -> Optional[Dict[str, Any]]:
    """The exact scope the composition must answer, or ``None`` if unproven.

    Route and calendar identity come from the Feed's explicit read-only
    ``calendar_*`` parameters (the same scope its own calendar queries use);
    the trading day and session generation come from this run's reconciled
    provider facts.  An unproven identity, a contract other than the
    order's native symbol, or a missing day/generation is refused, never
    guessed or taken from an account-wide value.
    """
    params = getattr(order.data, "p", None)
    route = getattr(params, "calendar_route", None) or broker._direct_exchange
    venue = getattr(params, "calendar_venue", None)
    kind = getattr(params, "calendar_kind", None)
    product = getattr(params, "calendar_product", None)
    contract = getattr(params, "calendar_contract", None)
    symbol = meta.get("symbol")
    day = broker._direct_trading_day
    generation = broker._direct_session_generation
    if (
        not isinstance(route, str)
        or not route
        or not isinstance(venue, str)
        or not venue
        or not isinstance(kind, str)
        or not kind
        or not isinstance(product, str)
        or not product
        or not isinstance(contract, str)
        or not contract
        or not isinstance(symbol, str)
        or not symbol
        or contract != symbol
        or not _valid_trading_day(day)
        or isinstance(generation, bool)
        or not isinstance(generation, int)
    ):
        return None
    try:
        trading_day = _dt.date(int(day[:4]), int(day[4:6]), int(day[6:8]))
    except ValueError:
        return None
    return {
        "route": route,
        "venue": venue,
        "kind": kind,
        "product": product,
        "instrument": symbol,
        "trading_day": trading_day,
        "session_generation": str(generation),
        "at": at if at is not None else _utc_now(),
    }


def _direct_note_instrument_status(broker, order: Order, status: Any, code: Optional[str]) -> None:
    """Keep the composition's finite diagnostics on the order and in the log."""
    details = {
        "state": getattr(status, "state", None),
        "reason_code": getattr(status, "reason_code", None),
        "session_phase": getattr(status, "session_phase", None),
        "observation_state": getattr(status, "observation_state", None),
        "calendar_state": getattr(status, "calendar_state", None),
        "calendar_reason": getattr(status, "calendar_reason", None),
        "calendar_phase": getattr(status, "calendar_phase", None),
        "calendar_ref": getattr(status, "calendar_ref", None),
        "conflict": getattr(status, "conflict", None),
        "calendar_stale": getattr(status, "calendar_stale", None),
        "source": getattr(status, "source", None),
    }
    order.addinfo(instrument_status=details)
    if code is None:
        return
    throttled_warning(
        _log,
        "direct_waiting_held:" + code,
        "direct waiting order held for %s: %s (status: %s/%s, calendar: %s/%s)",
        broker._direct_symbol(order.data),
        code,
        details["state"],
        details["reason_code"],
        details["calendar_state"],
        details["calendar_reason"],
        exc_info=False,
    )


def _direct_feed_binding(broker, data: Any) -> Any:
    """This Feed's read-only published calendar binding, or ``None``."""
    accessor = getattr(data, "trading_calendar_binding", None)
    if not callable(accessor):
        return None
    try:
        return accessor()
    except Exception:
        # Unknown is fail-closed for every caller; report it without
        # payload and keep the per-bar dispatch path quiet.
        throttled_warning(
            _log,
            "direct_feed_calendar_binding",
            "feed calendar binding read failed: feed_calendar_binding_failed",
            exc_info=False,
        )
        return None


def _direct_feed_calendar_ref(broker, data: Any) -> Optional[str]:
    """The published identity this Feed currently uses, else ``None``."""
    return _published_calendar_ref(broker._direct_feed_binding(data))


def _direct_symbol_calendar_ref(broker, symbol: str) -> Optional[str]:
    data = broker._direct_data_for_symbol(symbol)
    if data is None:
        return None
    return broker._direct_feed_calendar_ref(data)


def _direct_calendar_feed_row(
    broker,
    feed: Any,
    state: Any,
    *,
    previous: Any = None,
    reason: Optional[str] = None,
) -> Dict[str, Any]:
    name = feed if type(feed) is str and 0 < len(feed) <= 128 else None
    if state is None:
        return {
            "feed": name,
            "status": "UNAVAILABLE",
            "reason": _finite_calendar_code(reason, None) or "CALENDAR_UNAVAILABLE",
            "trading_day": None,
            "version": None,
            "publication_id": None,
            "source_ids": [],
            "source_classification": "UNVERIFIED",
            "coverage_status": "UNKNOWN",
            "coverage_end_utc": None,
            "stale": False,
            "last_reread": _finite_calendar_code(reason, None) or "CALENDAR_UNAVAILABLE",
            "environment": "SIMULATION_ONLY",
            "bound": "NOT_BOUND",
            "account_use": "NOT_AUTHORIZED",
            "previous_version": None,
            "previous_publication_id": None,
        }
    status = getattr(state, "status", None)
    current_reason = None
    if status not in ("BOUND", "STALE", "UNBOUND", "UNAVAILABLE"):
        status = "UNAVAILABLE"
        current_reason = "CALENDAR_BINDING_INVALID"
    else:
        current_reason = _finite_calendar_code(getattr(state, "reason", None), None)
    current_reason = _finite_calendar_code(reason, None) or current_reason or "CALENDAR_UNAVAILABLE"
    day = getattr(state, "trading_day", None)
    source_ids = getattr(state, "source_ids", ())
    if type(source_ids) is not tuple:
        source_ids = ()
    sources = [item for item in source_ids[:32] if type(item) is str and 0 < len(item) <= 128]
    return {
        "feed": name,
        "status": status,
        "reason": current_reason,
        "trading_day": day.isoformat() if type(day) is _dt.date else None,
        "version": _calendar_ref(getattr(state, "calendar_ref", None)),
        "publication_id": _calendar_ref(getattr(state, "publication_id", None)),
        "source_ids": sources,
        "source_classification": _finite_calendar_code(
            getattr(state, "source_classification", None), "UNVERIFIED"
        ),
        "coverage_status": _finite_calendar_code(
            getattr(state, "coverage_status", None), "UNKNOWN"
        ),
        "coverage_end_utc": _calendar_instant_text(getattr(state, "coverage_end_utc", None)),
        "stale": bool(getattr(state, "stale", False)),
        "last_reread": current_reason,
        "environment": _finite_calendar_code(
            getattr(state, "environment", None), "SIMULATION_ONLY"
        ),
        "bound": _finite_calendar_code(getattr(state, "bound", None), "NOT_BOUND"),
        "account_use": _finite_calendar_code(getattr(state, "account_use", None), "NOT_AUTHORIZED"),
        "previous_version": _calendar_ref(getattr(previous, "calendar_ref", None)),
        "previous_publication_id": _calendar_ref(getattr(previous, "publication_id", None)),
    }


def _direct_calendar_aggregate(rows: List[Dict[str, Any]]) -> Tuple[str, str]:
    statuses = [row["status"] for row in rows]
    if not statuses:
        return "UNKNOWN", "CALENDAR_BINDING_UNAVAILABLE"
    usable = [status for status in statuses if status in ("BOUND", "STALE")]
    if not usable:
        return "UNKNOWN", "CALENDAR_UNAVAILABLE"
    if len(usable) != len(statuses):
        return "PARTIAL", "PARTIAL_ROUTE_RESULTS"
    if "STALE" in statuses:
        return "STALE", "STALE_RETAINED"
    return "BOUND", "EXPLICIT_DATA"


def _direct_trading_calendar_report(broker) -> Dict[str, Any]:
    """Aggregated calendar section built only from each Feed's binding."""
    rows: List[Dict[str, Any]] = []
    for data in list(getattr(broker.store, "_data_feeds", []) or []):
        symbol = broker._direct_symbol(data)
        accessor = getattr(data, "trading_calendar_binding", None)
        if not callable(accessor):
            rows.append(
                broker._direct_calendar_feed_row(
                    symbol, None, reason="CALENDAR_CONTRACT_UNAVAILABLE"
                )
            )
            continue
        try:
            state = accessor()
        except Exception:
            throttled_warning(
                _log,
                "direct_trading_calendar_report",
                "calendar report binding read failed: feed_calendar_binding_failed",
                exc_info=False,
            )
            rows.append(
                broker._direct_calendar_feed_row(
                    symbol, None, reason="CALENDAR_BINDING_UNAVAILABLE"
                )
            )
            continue
        rows.append(broker._direct_calendar_feed_row(symbol, state))
    status, reason = broker._direct_calendar_aggregate(rows)
    reload_result = getattr(broker, "_direct_report", {}).get("trading_calendar_reload")
    return {
        "status": status,
        "reason": reason,
        "feeds": rows,
        "reload": dict(reload_result) if type(reload_result) is dict else None,
    }


def _direct_refresh_feed_calendars(broker, to_day: str) -> Dict[str, Any]:
    """Qualified day switch: one re-read request per bound attached Feed.

    Only a Feed that already holds a ``BOUND``/``STALE`` binding is asked;
    ``UNBOUND``/``UNAVAILABLE`` Feeds are surfaced as explicit rows and are
    not queried (no first read is invented here).  The Feed's contract owns
    the day-advance rule, the same-day no-op, the regression refusal and
    the retained-version STALE answer; this bridge copies its answer and
    never upgrades an UNKNOWN re-read to "current".
    """
    result: Dict[str, Any] = {
        "trading_day": to_day,
        "status": "UNKNOWN",
        "reason": "TRADING_DAY_REQUIRED",
        "feeds": [],
    }
    day = _trading_day_date(to_day)
    rows: List[Dict[str, Any]] = result["feeds"]
    if day is None:
        return result
    for data in list(getattr(broker.store, "_data_feeds", []) or []):
        accessor = getattr(data, "trading_calendar_binding", None)
        reader = getattr(data, "refresh_trading_calendar", None)
        if not callable(accessor) or not callable(reader):
            continue
        symbol = broker._direct_symbol(data)
        try:
            before = accessor()
        except Exception:
            throttled_warning(
                _log,
                "direct_feed_calendar_reload_binding",
                "day-switch calendar binding read failed: feed_calendar_binding_failed",
                exc_info=False,
            )
            rows.append(
                broker._direct_calendar_feed_row(
                    symbol, None, reason="CALENDAR_BINDING_UNAVAILABLE"
                )
            )
            continue
        if getattr(before, "status", None) not in ("BOUND", "STALE"):
            rows.append(broker._direct_calendar_feed_row(symbol, before))
            continue
        try:
            after = reader(day)
        except Exception:
            throttled_warning(
                _log,
                "direct_feed_calendar_reload",
                "day-switch calendar re-read failed: feed_calendar_refresh_failed",
                exc_info=False,
            )
            rows.append(
                broker._direct_calendar_feed_row(symbol, before, reason="CALENDAR_REFRESH_FAILED")
            )
            continue
        rows.append(broker._direct_calendar_feed_row(symbol, after, previous=before))
    if not rows:
        result["reason"] = "CALENDAR_BINDING_UNAVAILABLE"
        return result
    result["status"], result["reason"] = broker._direct_calendar_aggregate(rows)
    return result


def _direct_calendar_check(broker, symbol: str, to_day: str) -> str:
    """``match``/``mismatch`` of the venue calendar's trading day now, else ``unknown``."""
    state = broker._direct_phase(symbol)
    day = getattr(state, "trading_day", None) if state is not None else None
    if state is None or getattr(state, "reason", None) or not isinstance(day, _dt.date):
        return "unknown"
    return "match" if day.strftime("%Y%m%d") == to_day else "mismatch"
