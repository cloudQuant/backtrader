"""Non-blocking framework projections for optional run observers.

None represents unknown information. These helpers do not perform RPC,
database or file I/O and do not confer execution authority.
"""

from collections.abc import Mapping
from types import MappingProxyType
from typing import Any, Optional, Tuple, cast
import math
import re

_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
_SECRET_MARKERS = (
    "password",
    "passwd",
    "secret",
    "token",
    "credential",
    "authorization",
    "api_key",
    "apikey",
    "private_key",
)


def _is_code(value):
    return type(value) is str and _CODE_RE.match(value) is not None


def _facts(
    *,
    write_block_reasons=None,
    unknown_unresolved_count=None,
    active_order_count=None,
    last_error_code=None,
):
    return MappingProxyType(
        {
            "write_block_reasons": write_block_reasons,
            "unknown_unresolved_count": unknown_unresolved_count,
            "active_order_count": active_order_count,
            "last_error_code": last_error_code,
        }
    )


def _codes_from(values: Any) -> Optional[Tuple[str, ...]]:
    """Sorted finite codes; anything else collapses to one ``unclassified`` code.

    A value that is not a finite lowercase code, or that looks like a secret,
    is never published as itself: the status file cannot carry free text.
    """
    if values is None or isinstance(values, (str, bytes, bytearray)):
        return None
    try:
        items = list(values)
    except TypeError:
        return None
    codes = set()
    for item in items:
        code = _publishable_code(item)
        codes.add(code if code is not None else "unclassified")
    return tuple(sorted(codes))


def _publishable_code(value: Any) -> Optional[str]:
    if not _is_code(value):
        return None
    lowered = value.lower()
    if any(marker in lowered for marker in _SECRET_MARKERS):
        return None
    return cast(str, value)


def direct_run_facts(broker: Any):
    """Read a direct-mode Broker's publishable facts without blocking the heartbeat.

    Runs on the heartbeat thread, so it takes ``_direct_lock`` only when it is
    free: a contended lock means the strategy thread is inside a live-state
    operation, and waiting there could deadlock against the file lock it holds.
    Contention or any read failure yields an all-``None`` mapping
    (UNKNOWN), never a zero count.  Reads no file and no provider.
    """
    lock = None
    acquired = False
    try:
        lock = getattr(broker, "_direct_lock", None)
        if lock is not None:
            acquired = lock.acquire(blocking=False)
            if not acquired:
                return _facts()
        if not bool(getattr(broker, "_direct_active", lambda: False)()):
            return _facts()
        blocked = broker.direct_writes_blocked()
        reasons = _codes_from(dict(blocked).values())
        orders = broker.orders
        active = sum(1 for order in list(orders.values()) if order.alive())
        meta_map = getattr(broker, "_direct_meta", None)
        gaps = getattr(broker, "_direct_fill_gaps", None)
        if not isinstance(meta_map, Mapping) or not isinstance(gaps, Mapping):
            return _facts()
        metas = list(meta_map.values())
        unknown = sum(1 for meta in metas if meta.get("unknown") or meta.get("day_unknown"))
        for entry in list(gaps.values()):
            if entry.get("state") == "unknown":
                unknown += 1
        settlement = getattr(broker, "_direct_settlement", None)
        if settlement is not None and settlement.get("status") == "manual_required":
            unknown += 1
        return _facts(
            write_block_reasons=reasons,
            unknown_unresolved_count=int(unknown),
            active_order_count=int(active),
            last_error_code=None,
        )
    except Exception:  # a status read is never allowed to break the heartbeat
        return _facts()
    finally:
        if acquired and lock is not None:
            lock.release()


def gateway_run_facts(broker: Any):
    """Read a Gateway-mode Broker's publishable facts without blocking the heartbeat.

    Reads only in-memory Store/Broker state (never performs RPC, SQLite, or
    file I/O).  Before the Gateway store has started or after it has closed,
    returns an all-``None`` mapping (UNKNOWN), never a fabricated
    empty block list or zero count.
    """
    try:
        store = getattr(broker, "store", None)
        if store is None or not bool(getattr(store, "_gateway_mode", False)):
            return _facts()
        if not bool(getattr(store, "_gateway_start_attempted", False)):
            return _facts()
        if bool(getattr(store, "_gateway_closed", False)):
            return _facts()

        reasons = []
        run_binding = getattr(broker, "_run_binding", None)
        params = getattr(broker, "p", None)
        if bool(getattr(params, "market_data_only", False)) or (
            run_binding is not None and bool(getattr(run_binding, "market_data_only", False))
        ):
            reasons.append("market_data_only")
        if bool(getattr(store, "_gateway_composition_uncertain", False)):
            reasons.append("gateway_composition_uncertain")
        broker_dict = getattr(broker, "__dict__", {})
        if not bool(getattr(store, "is_connected", False)) or bool(
            broker_dict.get("_gateway_waiting_for_session")
        ):
            reasons.append("gateway_unavailable")

        gw_cfg = getattr(store, "gateway_strategy_config", None)
        api = getattr(store, "gateway_api", None)
        risk_selected = bool(
            getattr(gw_cfg, "risk_selection", None) is not None
            or (api is not None and getattr(api, "risk_selected", False) is True)
        )
        if risk_selected:
            risk_avail = getattr(api, "risk_available", None) if api is not None else None
            if risk_avail is False:
                reasons.append("risk_unavailable")
            elif risk_avail is not True:
                reasons.append("risk_status_unknown")

        exec_selected = bool(
            getattr(gw_cfg, "execution_selection", None) is not None
            or (api is not None and getattr(api, "execution_selected", False) is True)
        )
        if exec_selected:
            exec_avail = getattr(api, "execution_available", None) if api is not None else None
            if exec_avail is False:
                reasons.append("execution_unavailable")
            elif exec_avail is not True:
                reasons.append("execution_status_unknown")

        proof = getattr(store, "gateway_readiness_proof", None)
        if proof is not None and bool(getattr(proof, "monitor_stop_new_active", False)):
            reasons.append("monitor_stop_new_active")

        # Inspect execution stream binding in memory only; never call
        # _gateway_stream_check(), which is thread-affine to the strategy thread.
        stream_binding = broker_dict.get("_gateway_stream_binding")
        if stream_binding is None:
            if bool(broker_dict.get("_gateway_waiting_for_feed")):
                reasons.append("waiting_feed")
            elif not reasons:
                reasons.append("stream_unbound")
        else:
            state = getattr(stream_binding, "state", None)
            if state != "ACTIVE":
                state_code = (
                    state.strip().lower()
                    if isinstance(state, str) and state.strip()
                    else "stream_not_active"
                )
                reasons.append(state_code)

        orders_map = getattr(broker, "orders", None)
        if not isinstance(orders_map, Mapping):
            return _facts()
        orders = list(orders_map.values())
        active = sum(1 for order in orders if order.alive())
        unknown = 0
        for order in orders:
            info = getattr(order, "info", None)
            if not isinstance(info, Mapping):
                return _facts()
            if bool(info.get("execution_unknown", False)) or bool(
                info.get("cancel_execution_unknown", False)
            ):
                unknown += 1
        if stream_binding is not None:
            reserve_unknown = getattr(stream_binding, "reserve_unknown", None)
            if not isinstance(reserve_unknown, Mapping):
                return _facts()
            unknown += len(list(reserve_unknown))

        return _facts(
            write_block_reasons=_codes_from(reasons),
            unknown_unresolved_count=int(unknown),
            active_order_count=int(active),
            last_error_code=None,
        )
    except Exception:  # a status read is never allowed to break the heartbeat
        return _facts()


def _feed_data_state(feed: Any) -> str:
    """LIVE/WARMUP/UNKNOWN of one data feed, from its public qualification."""
    try:
        reader = getattr(feed, "trade_qualification", None)
        if not callable(reader):
            return "UNKNOWN"
        qualification = reader()
        ok = getattr(qualification, "ok", None)
    except Exception:
        return "UNKNOWN"
    if ok is True:
        return "LIVE"
    if ok is False:
        return "WARMUP"
    return "UNKNOWN"


def get_run_facts(broker):
    """Read one mode's facts without waiting; any unreadable state is UNKNOWN."""
    try:
        if bool(getattr(broker, "_direct_active", lambda: False)()):
            return direct_run_facts(broker)
        store = getattr(broker, "store", None)
        binding = getattr(broker, "_run_binding", None)
        if bool(getattr(store, "_gateway_mode", False)) or (
            binding is not None and getattr(binding, "mode", None) == "gateway"
        ):
            return gateway_run_facts(broker)
        return direct_run_facts(broker)
    except Exception:
        return _facts()


def get_run_stop_parameters(broker):
    """Return JSON-scalar stop-budget inputs; invalid values stay unknown."""
    try:
        params = getattr(broker, "p", None)
    except Exception:
        params = None
    fields = {
        "stop_cancel_timeout": "stop_cancel_timeout",
        "direct_stop_write_timeout": "direct_stop_write_timeout",
        "startup_facts_attempts": "direct_startup_facts_attempts",
        "direct_facts_timeout": "direct_facts_timeout",
        "startup_facts_retry_delay": "direct_startup_facts_retry_delay",
    }
    values = {}
    for target, name in fields.items():
        try:
            value = getattr(params, name, None) if params is not None else None
            if target == "startup_facts_attempts":
                value = value if type(value) is int and value >= 1 else None
            elif type(value) not in (int, float) or not math.isfinite(value) or value < 0:
                value = None
        except Exception:
            value = None
        values[target] = value
    return MappingProxyType(values)


def get_run_data_state(feeds, overrides=None):
    """Project Feed qualifications and explicit states to indexed pure data."""
    overrides = {} if overrides is None else dict(overrides)
    feeds = tuple(feeds)
    indexes = sorted(set(overrides) | set(range(len(feeds))))
    result = []
    for index in indexes:
        state = overrides.get(index)
        if state is None:
            state = _feed_data_state(feeds[index] if index < len(feeds) else None)
        result.append({"index": index, "state": state})
    return result


__all__ = [
    "direct_run_facts",
    "gateway_run_facts",
    "get_run_facts",
    "get_run_stop_parameters",
    "get_run_data_state",
]
