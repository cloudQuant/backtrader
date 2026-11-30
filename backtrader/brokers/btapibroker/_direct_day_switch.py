"""Direct Broker return-gap reconciliation and trading-day switch workflows.

The Store/provider supplies a session observation; live_state retains the
strategy's durable pending evidence. These helpers never infer a remote result
from silence, never retry an unresolved write, and never relax write fences.
"""

from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

from ...order import Order
from ...utils.log_message import get_logger, throttled_warning
from ._direct_helpers import _settlement_class, _valid_trading_day
from ._direct_recovery import DirectModeError

_log = get_logger("backtrader.brokers.btapibroker._btapi_direct_mode")
_RETURN_GAP_BACKOFF_FACTOR_MAX = 8
_DAY_SWITCH_TERMINAL_BLOCKS = frozenset(("trading_day_regressed", "account_binding_mismatch"))


def _utc_text(value=None):
    from . import _btapi_direct_mode as mode

    return mode._utc_text(value)


def _direct_read_dropped(broker) -> Optional[int]:
    """The provider's cumulative dropped-return count, else ``None`` (unknown).

    ``direct_execution_dropped_events`` is optional on the facade: a
    missing method, a failure or no count gives no gap signal.
    """
    reader = getattr(broker._direct_api, "direct_execution_dropped_events", None)
    if not callable(reader):
        return None
    try:
        value = reader(broker._direct_exchange)
    except Exception as exc:
        throttled_warning(
            _log,
            "direct_dropped_events_unreadable",
            "direct dropped-return count unreadable: %s",
            type(exc).__name__,
            exc_info=False,
        )
        return None
    return value if type(value) is int and value >= 0 else None


def _direct_generation_probe(broker) -> Optional[int]:
    """The provider session generation alone (the per-``next`` check)."""
    try:
        provider = broker._direct_api.direct_writes().provider(broker._direct_exchange)
        reader = getattr(provider, "session_generation", None)
        value = reader() if callable(reader) else None
    except Exception:
        return None
    return value if type(value) is int else None


def _direct_check_return_gap(broker) -> None:
    """After each event drain: open (or renew) a return gap on a new signal."""
    if (
        not broker._direct_on
        or broker._direct_day_switch is not None
        or broker._direct_global_block in _DAY_SWITCH_TERMINAL_BLOCKS
    ):
        # A pending switch makes its own complete read; drops counted
        # meanwhile are compared (and open a gap) once it ended.
        return
    dropped = broker._direct_read_dropped()
    if dropped is not None and dropped != broker._direct_dropped_seen:
        seen, broker._direct_dropped_seen = broker._direct_dropped_seen, dropped
        if seen is not None or dropped > 0:
            # A lower count (a reset provider) cannot prove nothing was lost.
            increased = seen is None or dropped > seen
            cause = "dropped_events" if increased else "dropped_events_reset"
            broker._direct_signal_return_gap(cause, dropped_events=dropped)
    generation = broker._direct_generation_probe()
    if generation is None or generation == broker._direct_session_generation:
        return
    gap = broker._direct_return_gap
    if gap is not None and gap.get("generation") == generation:
        return  # this session change already opened the pending gap
    if broker._direct_require_offset:
        try:
            _generation, day = broker._direct_session_probe()
        except Exception:
            day = None  # unreadable: the gap read verifies the day
        if day is not None and day != broker._direct_trading_day:
            # Another trading day: the R-3 switch verifies it (never both).
            broker._direct_note_trading_day(day, "provider_session")
            if (
                broker._direct_day_switch is not None
                or broker._direct_global_block in _DAY_SWITCH_TERMINAL_BLOCKS
            ):
                return
    broker._direct_signal_return_gap("session_generation_changed", generation=generation)


def _direct_account_gap_pending(broker) -> bool:
    """A return gap of account scope is pending (every new order and waiting dispatch waits).

    A gap opened only for fill gaps (scope ``fill``) blocks just their
    symbols (``_direct_fill_gap_block``).
    """
    gap = getattr(broker, "_direct_return_gap", None)
    return gap is not None and gap.get("scope") != "fill"


def _direct_signal_return_gap(broker, cause: str, **facts: Any) -> None:
    """Enter the gap, or renew it: only a read started after this signal counts.

    ``fill_gap`` opens a gap of scope ``fill`` (only the fill-gap symbols
    are blocked, no quiet period, no absent-order conclusion) and never
    renews a pending gap: that gap's read is evaluated for every fill gap.
    Any other cause makes (or keeps) the gap account-wide.
    """
    scope = "fill" if cause == "fill_gap" else "account"
    gap = broker._direct_return_gap
    if gap is not None and scope == "fill":
        return
    if gap is None:
        gap = {
            "status": "pending",
            "scope": scope,
            "detected_by": cause,
            "detected_at_utc": _utc_text(),
            "causes": [],
            "trading_day": broker._direct_trading_day,
            "from_generation": broker._direct_session_generation,
            "generation": None,
            "dropped_events": broker._direct_dropped_seen,
            "seq": 0,
            "attempts": 0,
            "failures": 0,
            "last_reason": None,
            "projected_orders": 0,
            "applied_trades": 0,
            "not_found_at_venue": [],
            "unverified_orders": [],
            "completed_at_utc": None,
        }
        broker._direct_return_gap = gap
        broker._direct_report["return_gap"] = gap
        _log.warning(
            "direct return gap detected (%s): new orders blocked (%s) until a complete "
            "account observation is reconciled",
            cause,
            "fill-gap symbols" if scope == "fill" else "all symbols",
        )
    else:
        gap["scope"] = "account"
        throttled_warning(
            _log,
            "direct_return_gap_renewed",
            "direct return gap renewed (%s): the pending reconcile reads again",
            cause,
            exc_info=False,
        )
    gap["causes"].append(cause)
    del gap["causes"][:-16]
    gap.update(facts)
    broker._direct_gap_seq += 1
    gap["seq"] = broker._direct_gap_seq
    with broker._direct_day_switch_lock:
        broker._direct_gap_request = gap["seq"]
        broker._direct_gap_due = 0.0
        broker._direct_gap_quiet = gap["scope"] == "account"


def _direct_return_gap_poll(broker) -> None:
    """Facts poller: one due reconcile read of the pending gap (not re-entrant)."""
    quiet = max(float(broker.p.direct_return_gap_quiet_period or 0.0), 0.0)
    with broker._direct_day_switch_lock:
        seq = broker._direct_gap_request
        now = time.monotonic()
        if seq is None or broker._direct_gap_inflight or now < broker._direct_gap_due:
            return
        last = broker._direct_last_place_at
        if last is not None and broker._direct_gap_quiet and now - last < quiet:
            broker._direct_gap_due = last + quiet  # writes are blocked: it only ages
            return
        broker._direct_gap_inflight = True
    payload = broker._direct_return_gap_reads(seq)
    # Publish before counting: whoever sees the count finds the payload.
    broker._direct_facts_results.append(("return_gap", payload))
    broker._direct_refresh_counts["return_gap"] += 1


def _direct_return_gap_reads(broker, seq: int) -> Dict[str, Any]:
    """Read-only complete observation for gap ``seq`` (facts poller thread)."""
    payload: Dict[str, Any] = {
        "seq": seq,
        "ok": False,
        "reason": None,
        "facts": None,
        "generation": None,
        "observed_day": None,
    }
    try:
        generation, day = broker._direct_session_probe()
        payload.update(generation=generation, observed_day=day)
        if generation is None and broker._direct_require_offset:
            payload["reason"] = "session_unavailable"
            return payload
        try:
            account_hash = broker._direct_account_reference()
        except DirectModeError:
            payload["reason"] = "account_reference_unavailable"
            return payload
        if account_hash != broker._direct_account_hash:
            payload["reason"] = "account_binding_mismatch"
            return payload
        facts = broker._direct_read_facts(trades=True, all_orders=True)
        payload["facts"] = facts
        sections = (facts.orders, facts.trades, facts.positions, facts.active_orders)
        if not facts.complete or any(section is None for section in sections):
            payload["reason"] = "account_facts_incomplete"
            payload["blockers"] = [str(item).split("[", 1)[0] for item in (facts.blockers or ())][
                :8
            ]
            return payload
        if generation is not None and facts.session_generation != generation:
            payload["reason"] = "session_changed"
            return payload
        if broker._direct_session_probe() != (generation, day):
            payload["reason"] = "session_changed"
            return payload
        payload["ok"] = True
    except Exception as exc:
        payload["reason"] = f"reconcile_read_failed:{type(exc).__name__}"
    return payload


def _direct_apply_return_gap(broker, payload: Dict[str, Any]) -> None:
    """Strategy thread: apply one reconcile read of the pending gap."""
    with broker._direct_day_switch_lock:
        broker._direct_gap_inflight = False
    gap = broker._direct_return_gap
    if gap is None or payload.get("seq") != gap["seq"]:
        return  # stale: superseded or ended, or a newer signal requested a new read
    gap["attempts"] += 1
    reason = payload.get("reason")
    facts = payload.get("facts")
    if reason == "account_binding_mismatch":
        broker._direct_global_block = "account_binding_mismatch"
        broker._direct_end_return_gap("failed", reason)
        return
    if reason is None and payload.get("ok"):
        day = facts.trading_day
        if broker._direct_require_offset:
            if not _valid_trading_day(day):
                reason = "trading_day_unverified"
            elif day != broker._direct_trading_day:
                # R-3: another trading day; the switch takes over (ends the gap).
                broker._direct_note_trading_day(day, "return_gap")
                if broker._direct_return_gap is None:
                    return
                reason = "trading_day_unverified"
        elif day and day != broker._direct_trading_day:
            broker._direct_roll_trading_day(day)  # routes without offsets: the new day
    elif reason is None:
        reason = "reconcile_read_unverified"
    if reason is not None:
        broker._direct_retry_return_gap(gap, reason, payload.get("blockers"))
        return
    broker._direct_reconcile_return_gap(facts, gap)
    if payload.get("generation") is not None:
        broker._direct_session_generation = payload["generation"]
    if broker._direct_fill_gaps_after_read(facts, gap):
        # The account part (if any) is reconciled; fills still missing from
        # the complete trade list keep their symbols blocked and read again.
        gap["scope"] = "fill"
        with broker._direct_day_switch_lock:
            broker._direct_gap_quiet = False
        broker._direct_retry_return_gap(gap, "fill_gap_unresolved", None)
        return
    broker._direct_end_return_gap("completed", None)


def _direct_retry_return_gap(
    broker, gap: Dict[str, Any], reason: str, blockers: Optional[List[str]]
) -> None:
    """Keep the block; the next read after a bounded backoff."""
    gap["failures"] += 1
    if reason != gap["last_reason"]:
        _log.warning("direct return gap not reconciled yet: %s (writes stay blocked)", reason)
    gap["last_reason"] = reason
    if blockers:
        gap["blockers"] = list(blockers)
    base = max(float(broker.p.direct_return_gap_retry_interval or 0.0), 0.0)
    factor = min(2 ** min(gap["failures"] - 1, 16), _RETURN_GAP_BACKOFF_FACTOR_MAX)
    with broker._direct_day_switch_lock:
        broker._direct_gap_due = time.monotonic() + base * factor


def _direct_reconcile_return_gap(broker, facts: Any, gap: Dict[str, Any]) -> None:
    """Project one complete same-day observation onto own orders (see above)."""
    listed = set()
    for event in tuple(facts.orders or ()) + tuple(facts.active_orders or ()):
        order = broker._direct_order_for_event(event)
        if order is None:
            continue  # another client's order: visible to audits, never adopted
        listed.add(order.ref)
        status = order.status
        broker._direct_process_matched(order, event)  # also learns the venue id
        if order.status != status:
            gap["projected_orders"] += 1
    applied: set = set()
    for keys in broker._direct_applied.values():
        applied.update(keys)
    for trade in facts.trades or ():
        order = broker._direct_order_for_event(trade)
        if order is None:
            continue  # not ours: the account query lists every client's fills
        meta = broker._direct_meta[order.ref]
        key = broker._direct_trade_key(trade)
        if key in applied or key in meta["trade_keys"]:
            continue  # applied before (live return, startup, or an earlier read)
        if broker._direct_is_applied_truncated(facts.trading_day):
            # Fail-closed (R71-135): applied_trades for this day was truncated;
            # cannot prove this trade was not already applied prior to restart.
            broker._direct_blocked[meta["symbol"]] = "applied_trades_truncated"
            continue
        broker._direct_process_matched(order, trade)
        if key in meta["trade_keys"]:
            applied.add(key)
            gap["applied_trades"] += 1
    if broker._direct_trade_buffer:
        broker._direct_retry_buffered_trades()
    # A fill-gap read is taken while other symbols may send: an absent
    # order may just not be listed yet, so nothing is concluded from it.
    absent_conclusive = gap.get("scope") != "fill"
    for ref, meta in list(broker._direct_meta.items()) if absent_conclusive else ():
        order = broker.orders.get(ref)
        if (
            order is None
            or ref in listed
            or not order.alive()
            or meta.get("identity") is None
            or meta.get("day_unknown")
        ):
            continue
        if broker._direct_require_offset and broker._direct_order_day(ref) != facts.trading_day:
            continue  # not bound to this day's complete list (R-3)
        broker._direct_gap_order_absent(order, meta, gap)
    broker._direct_audit(facts)
    broker._direct_apply_balance(facts.balance)
    broker._direct_write_snapshot()


def _direct_gap_order_absent(broker, order: Order, meta: Dict[str, Any], gap: Dict[str, Any]):
    """An own sent order missing from the complete order list of its day."""
    marker_id = meta.get("marker_id")
    learned = meta.get("learned_fields") or {}
    if order.status != Order.Submitted or learned.get("order_sys_id"):
        # The venue acknowledged this identity before: its absence now is a
        # contradiction, not proof of anything; kept and blocked (manual).
        broker._direct_blocked[meta["symbol"]] = "return_gap_order_unverified"
        gap["unverified_orders"].append(marker_id)
        order.addinfo(outcome_unknown=True)
        _log.warning(
            "direct return gap: acknowledged order (local_seq %s, %s) missing from the "
            "complete order list: kept, instrument blocked",
            meta.get("local_seq"),
            meta["symbol"],
        )
        return
    if marker_id:
        broker._direct_state.pending.mark(
            marker_id,
            "TERMINAL",
            final_status="not_found_at_venue",
            resolution_evidence="return_gap_complete_order_query",
        )
        marker = {"marker_id": marker_id, "symbol": meta["symbol"]}
        marker["local_seq"] = meta.get("local_seq")
        broker._direct_note_not_found(
            broker._direct_report, marker, "return_gap_complete_order_query"
        )
        gap["not_found_at_venue"].append(marker_id)
    for cancel_marker in meta.pop("cancel_markers", []):
        broker._direct_state.pending.mark(
            cancel_marker, "TERMINAL", final_status="order_not_found_at_venue"
        )
    broker._direct_resolve_unknown(meta, "rejected")
    order.addinfo(not_found_at_venue=True)
    broker._direct_reject(order, "not_found_at_venue")
    if marker_id and order.owner is not None:
        # Its strategy was told now: a restart does not repeat the notice;
        # if this record fails, a restart of this day re-delivers it.
        broker._direct_state.pending.record_takeover(marker_id)


def _direct_end_return_gap(broker, status: str, reason: Optional[str]) -> None:
    gap = broker._direct_return_gap
    if gap is None:
        return
    broker._direct_return_gap = None
    with broker._direct_day_switch_lock:
        broker._direct_gap_request = None
        broker._direct_gap_due = 0.0
    gap["status"] = status
    if reason is not None:
        gap["last_reason"] = reason
    gap["completed_at_utc"] = _utc_text()
    gap["blocked"] = broker.direct_writes_blocked()
    counts = broker._direct_report.setdefault("return_gaps", {})
    counts[status] = counts.get(status, 0) + 1
    notable = gap["blocked"] or gap["not_found_at_venue"] or gap["unverified_orders"]
    log = _log.warning if notable or status != "completed" else _log.info
    log(
        "direct return gap %s (%s): attempts=%d applied_trades=%d projected_orders=%d "
        "not_found=%d unverified=%d blocked=%s",
        status,
        gap["detected_by"],
        gap["attempts"],
        gap["applied_trades"],
        gap["projected_orders"],
        len(gap["not_found_at_venue"]),
        len(gap["unverified_orders"]),
        ",".join(f"{key}:{value}" for key, value in sorted(gap["blocked"].items())) or "-",
    )


def _direct_note_trading_day(broker, day: Any, source: str) -> None:
    """Enter (or retarget) the switch when a trusted provider day differs."""
    if not broker._direct_require_offset:
        return  # R-3 applies to CTP-style routes only (see ``_direct_audit``)
    current = broker._direct_trading_day
    if not _valid_trading_day(current) or not _valid_trading_day(day):
        return
    if broker._direct_global_block in _DAY_SWITCH_TERMINAL_BLOCKS:
        return  # already refused for good; an operator restart reconciles
    switch = broker._direct_day_switch
    if switch is None:
        if day != current:
            broker._direct_enter_day_switch(day, source)
        return
    if day < current:
        broker._direct_global_block = "trading_day_regressed"
        broker._direct_finish_day_switch(switch, "failed", "trading_day_regressed")
        return
    if day not in (switch["to_trading_day"], switch["from_trading_day"]):
        # A further change before the first was verified: verify the newest.
        _log.warning(
            "direct trading-day switch retargeted %s -> %s (%s)",
            switch["to_trading_day"],
            day,
            source,
        )
        switch["to_trading_day"] = day
        switch["retargeted"] += 1
        broker._direct_request_day_switch(day, settle=True)


def _direct_enter_day_switch(broker, day: str, source: str) -> None:
    # A pending return gap of the old day is superseded: the switch makes
    # its own complete observation (old-day markers verified or UNKNOWN,
    # positions compared); one reconciliation, never both.
    broker._direct_end_return_gap("superseded", "trading_day_switch")
    current = broker._direct_trading_day
    switch: Dict[str, Any] = {
        "status": "pending",
        "from_trading_day": current,
        "to_trading_day": day,
        "detected_by": source,
        "detected_at_utc": _utc_text(),
        "attempts": 0,
        "retargeted": 0,
        "last_reason": None,
        "session_generation": None,
        "reconnected": None,
        "settlement": None,
        "verified_markers": [],
        "resolved_markers": [],
        "superseded_markers": [],
        "unknown_markers": [],
        "mismatches": [],
        "unverified_positions": [],
        "split_sources": {},
        "calendar": {},
        "calendar_reload": None,
        "blocked": {},
        "completed_at_utc": None,
    }
    broker._direct_report["trading_day_switch"] = switch
    if day < current:
        # The venue day never moves backwards in a normal switch.
        broker._direct_global_block = "trading_day_regressed"
        switch.update(status="failed", last_reason="trading_day_regressed")
        switch["blocked"] = {"*": "trading_day_regressed"}
        _log.error("direct trading day regressed %s -> %s: writes blocked", current, day)
        return
    broker._direct_day_switch = switch
    broker._direct_request_day_switch(day, settle=True)
    _log.warning(
        "direct trading-day switch %s -> %s detected (%s): new orders frozen "
        "until the new day is re-verified",
        current,
        day,
        source,
    )


def _direct_request_day_switch(broker, day: Optional[str], *, settle: bool = True) -> None:
    with broker._direct_day_switch_lock:
        broker._direct_day_switch_request = None if day is None else (day, bool(settle))
        broker._direct_day_switch_due = 0.0


def _direct_day_switch_poll(broker) -> None:
    """Facts poller: run one verification attempt when one is due (not re-entrant)."""
    with broker._direct_day_switch_lock:
        request = broker._direct_day_switch_request
        if (
            request is None
            or broker._direct_day_switch_inflight
            or time.monotonic() < broker._direct_day_switch_due
        ):
            return
        broker._direct_day_switch_inflight = True
    target, settle = request
    payload = broker._direct_day_switch_reads(target, settle=settle)
    # Publish before counting: whoever sees the count finds the payload.
    broker._direct_facts_results.append(("day_switch", payload))
    broker._direct_refresh_counts["day_switch"] += 1


def _direct_day_switch_reads(broker, target: str, *, settle: bool = True) -> Dict[str, Any]:
    """Verification reads of a pending switch (facts poller thread).

    Read-only except the settlement step, which runs only after account,
    trading day and session were verified (D62-29) and goes through the
    SDK (read first, confirm under admission, durable marker first).
    Nothing here changes Broker state; the strategy thread applies it.
    """
    payload: Dict[str, Any] = {
        "target": target,
        "ok": False,
        "reason": None,
        "facts": None,
        "settlement": None,
        "generation": None,
        "observed_day": None,
    }
    try:
        generation, day = broker._direct_session_probe()
        payload.update(generation=generation, observed_day=day)
        if generation is None:
            payload["reason"] = "session_unavailable"
            return payload
        if day != target:
            payload["reason"] = "trading_day_unverified"
            return payload
        try:
            account_hash = broker._direct_account_reference()
        except DirectModeError:
            payload["reason"] = "account_reference_unavailable"
            return payload
        if account_hash != broker._direct_account_hash:
            payload["reason"] = "account_binding_mismatch"
            return payload
        facts = broker._direct_read_facts(trades=True, all_orders=True)
        payload["facts"] = facts
        if not facts.complete:
            payload["reason"] = "account_facts_incomplete"
            payload["blockers"] = [str(item).split("[", 1)[0] for item in (facts.blockers or ())][
                :8
            ]
            return payload
        if facts.trading_day != target:
            payload.update(reason="trading_day_unverified", observed_day=facts.trading_day)
            return payload
        if facts.session_generation is None or facts.session_generation != generation:
            payload["reason"] = "session_changed"
            return payload
        if settle:
            outstanding = [
                marker
                for marker in broker._direct_state.pending.active()
                if marker.get("operation") == "settlement_confirm"
                and marker.get("status") == "UNKNOWN"
                and marker.get("trading_day") == target
                and marker.get("exchange_name") == broker._direct_exchange
            ]
            if outstanding:
                # An unclear confirmation of the new day is outstanding: no
                # second one (D62-29); the resolution loop reads it back.
                payload["settlement"] = {
                    "value": None,
                    "error": None,
                    "marker_id": outstanding[0]["marker_id"],
                    "outstanding": True,
                }
            elif broker._direct_writes_enabled:
                outcome = broker._direct_poller_settle()
                if outcome is None:  # stop() began: it owns any outcome (F3)
                    payload["reason"] = "broker_stopping"
                    return payload
                payload["settlement"] = outcome
                if _settlement_class(outcome) == "unclear":
                    # Never repeat a confirmation that may have been sent.
                    with broker._direct_day_switch_lock:
                        if broker._direct_day_switch_request == (target, True):
                            broker._direct_day_switch_request = (target, False)
            else:
                payload["settlement"] = {"skipped": True}
        if broker._direct_session_probe() != (generation, day):
            payload["reason"] = "session_changed"
            return payload
        payload["ok"] = True
    except Exception as exc:
        payload["reason"] = f"verification_failed:{type(exc).__name__}"
    return payload


def _direct_day_switch_settlement(broker, outcome: Dict[str, Any]) -> str:
    """Record one settlement step (marker and block); return its class.

    Used by every settlement step (startup, switch, resolution, stop).
    An ``outstanding`` step sent nothing: it found an unclear confirmation
    the resolution loop owns (marker and block already recorded).
    """
    kind = _settlement_class(outcome)
    if outcome.get("outstanding"):
        return kind
    marker = outcome.get("marker_id")
    if kind == "confirmed" and marker:
        broker._direct_state.pending.mark(
            marker,
            "TERMINAL",
            final_status="confirmed",
            resolution_evidence="settlement_readback",
        )
    elif kind == "unclear":
        # D62-29: an unclear confirmation keeps its identity and is never
        # retried blindly; writes stay blocked until a readback decides.
        pending = broker._direct_state.pending
        pending.mark(marker, "UNKNOWN", reason="settlement_outcome_unknown")
        if broker._direct_global_block not in _DAY_SWITCH_TERMINAL_BLOCKS:
            broker._direct_global_block = "settlement_unconfirmed"
        _log.warning("direct settlement outcome unclear: writes blocked")
        record = pending.get(marker)
        if record is not None and not broker._direct_stopping:
            # Only an UNKNOWN marker of this route is resolved automatically.
            day = record.get("trading_day")
            if broker._direct_settlement_resolvable(record, day):
                broker._direct_begin_settlement_resolution(day, "unclear_outcome")
    return kind


def _direct_apply_day_switch(broker, payload: Dict[str, Any]) -> None:
    """Strategy thread: apply one verification attempt of the pending switch."""
    retry = max(float(broker.p.direct_day_switch_retry_interval or 0.0), 0.0)
    switch = broker._direct_day_switch
    outcome = payload.get("settlement")
    if switch is None or payload.get("target") != switch["to_trading_day"]:
        # Stale attempt (retargeted or already finished): a settlement it
        # committed is still recorded; nothing else is applied.
        if outcome:
            broker._direct_day_switch_settlement(outcome)
        with broker._direct_day_switch_lock:
            broker._direct_day_switch_inflight = False
        return
    switch["attempts"] += 1
    reason = payload.get("reason")
    if outcome:
        kind = broker._direct_day_switch_settlement(outcome)
        if switch["settlement"] != "unclear":
            switch["settlement"] = kind
    if reason == "account_binding_mismatch":
        broker._direct_global_block = "account_binding_mismatch"
        broker._direct_finish_day_switch(switch, "failed", reason)
        return
    observed = payload.get("observed_day")
    if reason == "trading_day_unverified" and _valid_trading_day(observed):
        if observed < broker._direct_trading_day:
            broker._direct_global_block = "trading_day_regressed"
            broker._direct_finish_day_switch(switch, "failed", "trading_day_regressed")
            return
        broker._direct_note_trading_day(observed, "verification")
    if not payload.get("ok") or switch["settlement"] not in ("confirmed", "skipped", "unclear"):
        reason = reason or "settlement_unverified"
        if reason != switch["last_reason"]:
            _log.warning(
                "direct trading-day switch to %s not verified yet: %s",
                switch["to_trading_day"],
                reason,
            )
        switch["last_reason"] = reason
        if payload.get("blockers"):
            switch["blockers"] = list(payload["blockers"])
        retargeted = switch["to_trading_day"] != payload.get("target")
        with broker._direct_day_switch_lock:
            broker._direct_day_switch_inflight = False
            broker._direct_day_switch_due = 0.0 if retargeted else time.monotonic() + retry
        return
    broker._direct_complete_day_switch(switch, payload)


def _direct_complete_day_switch(broker, switch: Dict[str, Any], payload: Dict[str, Any]) -> None:
    facts = payload["facts"]
    to_day = switch["to_trading_day"]
    generation = payload["generation"]
    switch["session_generation"] = generation
    switch["reconnected"] = (
        broker._direct_session_generation is not None
        and generation != broker._direct_session_generation
    )
    # Durable marker decisions first; the snapshot is written last.  A
    # crash in between restarts into the startup reconciliation, which
    # re-derives both from the venue (old-day markers -> UNKNOWN).
    broker._direct_day_switch_markers(facts, to_day, switch)
    broker._direct_day_switch_positions(facts, to_day, switch)
    broker._direct_foreign_orders = [
        event
        for event in facts.active_orders or ()
        if event.identity is not None and broker._direct_order_for_event(event) is None
    ]
    broker._direct_report["foreign_working_orders"] = len(broker._direct_foreign_orders)
    broker._direct_day_switch_trades(facts, to_day)
    broker._direct_trading_day = to_day
    broker._direct_session_generation = generation
    broker._direct_report["trading_day"] = to_day
    # D67-05 B: a publication becomes effective at this verified day
    # switch.  Each Feed holding a binding re-reads CURRENT for exactly the
    # qualified day; a failure keeps its previous version (STALE) and never
    # fails the already-verified switch.
    reload_result = broker._direct_refresh_feed_calendars(to_day)
    broker._direct_report["trading_calendar_reload"] = reload_result
    switch["calendar_reload"] = dict(reload_result)
    resolution = broker._direct_settlement
    if (
        resolution is not None
        and resolution["status"] == "pending"
        and resolution["trading_day"] != to_day
    ):
        # Another day's unclear confirmation is never resolved automatically:
        # its UNKNOWN markers stay for manual resolution (pending_unknown).
        broker._direct_end_settlement_resolution(resolution, "superseded", "trading_day_changed")
    if switch["settlement"] == "confirmed" and broker._direct_global_block == (
        "settlement_unconfirmed"
    ):
        # The previous day's unconfirmed settlement is superseded by the
        # verified confirmation of the new day.
        broker._direct_global_block = None
    broker._direct_apply_balance(facts.balance)
    broker._direct_write_snapshot()
    broker._direct_last_audit = time.monotonic()
    broker._direct_finish_day_switch(switch, "completed", None)


def _direct_finish_day_switch(
    broker, switch: Dict[str, Any], status: str, reason: Optional[str]
) -> None:
    broker._direct_day_switch = None
    broker._direct_request_day_switch(None)
    with broker._direct_day_switch_lock:
        broker._direct_day_switch_inflight = False
    switch["status"] = status
    if reason is not None:
        switch["last_reason"] = reason
    switch["completed_at_utc"] = _utc_text()
    switch["blocked"] = broker.direct_writes_blocked()
    log = _log.warning if switch["blocked"] or status != "completed" else _log.info
    log(
        "direct trading-day switch %s -> %s %s: attempts=%d reconnected=%s settlement=%s "
        "unknown=%d mismatches=%d blocked=%s",
        switch["from_trading_day"],
        switch["to_trading_day"],
        status,
        switch["attempts"],
        switch["reconnected"],
        switch["settlement"],
        len(switch["unknown_markers"]),
        len(switch["mismatches"]),
        ",".join(f"{key}:{value}" for key, value in sorted(switch["blocked"].items())) or "-",
    )
