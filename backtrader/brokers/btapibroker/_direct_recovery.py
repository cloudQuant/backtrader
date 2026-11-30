"""Direct Broker startup/recovery observations and local position projection.

live_state retains strategy-directory persistence. The Store/SDK facade retains
provider/session authority. This module preserves the original Broker recovery
ordering and fail-closed decisions, without another writer or cache owner.
"""

from __future__ import annotations

import collections
import hashlib
import math
from typing import Any, Dict, List, Optional

from ...order import Order
from ...position import Position
from ...utils.log_message import get_logger
from ._direct_fills_gaps import _direct_invalid_trade_fence, _direct_trade_contract
from ._direct_helpers import (
    _leg_fact,
    _num,
    _qty_sum,
    _strong_identity,
    capture_valid_intent,
    identity_keys,
)

_log = get_logger("backtrader.brokers.btapibroker._btapi_direct_mode")
_SPLIT_VENUES = frozenset(("SHFE", "INE"))
_SETTLEMENT_MANUAL_RESULTS = frozenset(
    ("account_unverified", "readback_unavailable", "write_admission_disabled")
)
_DIRECT_APPLIED_TRADES_TRUNCATED_SENTINEL = "__APPLIED_TRADES_TRUNCATED__"


class _TimeFacade:
    def __getattr__(self, name):
        from . import _btapi_direct_mode as mode

        return getattr(mode.time, name)


time = _TimeFacade()


class DirectModeError(RuntimeError):
    """A direct-mode precondition failed; ``code`` is a stable reason."""

    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


def _direct_start(broker) -> None:
    from backtrader.brokers import btapi_state as ls
    from backtrader.brokers.btapi_state.order_ref import restore_sequence_ref_basis

    ls._require_runtime_state()

    if broker._direct_on:
        return
    broker._direct_attempted = True
    broker._direct_stopping = False  # a retry after stop() of a failed start
    broker._direct_start_stop = None
    broker._direct_settle_marker_id = None
    broker._direct_start_write = None
    if not broker.p.strategy_dir:
        raise DirectModeError("strategy_dir_required")
    window = broker.p.direct_trade_match_window
    if (
        isinstance(window, bool)
        or not isinstance(window, (int, float))
        or not math.isfinite(window)
        or window < 0
    ):
        raise DirectModeError("direct_trade_match_window_invalid")
    # B4 boundary 1: a latched stop request before the Store even starts
    # (no connection, no account read, nothing written).
    broker._direct_start_stop_boundary("before_side_effects")
    store = broker.store
    store.start(broker=broker)
    broker._live_started = True
    api = getattr(store, "sdk_api", None)
    if api is None or not callable(getattr(api, "direct_account_facts", None)):
        raise DirectModeError("direct_sdk_facade_unavailable")
    broker._direct_api = api
    broker._direct_exchange = broker._direct_resolve_exchange()
    require = broker.p.require_offset
    broker._direct_require_offset = (
        broker._direct_exchange.upper().startswith("CTP") if require is None else bool(require)
    )
    admission = getattr(api, "write_admission", None)
    broker._direct_writes_enabled = bool(
        admission is not None and admission.is_enabled(broker._direct_exchange)
    )
    # Baseline of the provider's dropped-return count, read before the
    # complete startup observation: drops counted later may be missing from
    # it and open a return gap at the first event drain.
    broker._direct_dropped_seen = broker._direct_read_dropped()
    facts = broker._direct_read_startup_facts()
    broker._direct_trading_day = facts.trading_day
    broker._direct_session_generation = facts.session_generation
    # B4 boundary 2: the read-only startup observation is done; a stop now
    # aborts before any identity, marker or account write.
    broker._direct_start_stop_boundary("read_only_queries")
    account_hash = broker._direct_account_reference()
    binding = {"exchange": broker._direct_exchange, "account_hash": account_hash}
    check_host = bool(broker.p.check_host_path)
    run_binding = getattr(broker, "_run_binding", None)
    explicit_direct_mode = (
        "direct"
        if run_binding is not None and getattr(run_binding, "mode", None) == "direct"
        else None
    )
    try:
        state = ls.StrategyStateDir(
            broker.p.strategy_dir,
            check_host_path=check_host,
            expected_mode=explicit_direct_mode,
        )
        first = False
    except ls.LiveStateNotInitialized:
        if not broker.p.first_init:
            raise DirectModeError(
                "first_init_required",
                "no live state in strategy_dir; start once with first_init=True",
            ) from None
        broker._direct_require_flat_account(facts)
        state = ls.StrategyStateDir.initialize(
            broker.p.strategy_dir,
            account_binding=binding,
            check_host_path=check_host,
            mode=explicit_direct_mode,
        )
        first = True
    broker._direct_state = state
    # A directory whose identity was created by a backtest (D62-04b2) has
    # no account binding yet; a live-initialized one always has one.
    live_bound = state.identity.account_binding is not None
    broker._direct_uuid = state.strategy_uuid
    broker._direct_account_hash = account_hash
    broker._direct_run_lock = state.acquire_run_lock()
    try:
        if not first and not live_bound and state.snapshot.read() is None:
            # The directory identity exists (e.g. created by a backtest of
            # this strategy directory sharing its local sequence, D62-04b2)
            # but no live snapshot was ever written: this is the first live
            # start and needs the same explicit, flat-account first init.
            # Checked before binding the account so a refusal persists nothing.
            if not broker.p.first_init:
                raise DirectModeError(
                    "first_init_required",
                    "no live snapshot in strategy_dir; start once with first_init=True",
                )
            broker._direct_require_flat_account(facts)
            first = True
        try:
            ls.bind_account(state.strategy_dir, binding)
        except ls.LiveStateIdentityMismatch as exc:
            raise DirectModeError("account_binding_mismatch", getattr(exc, "code", "")) from None
        restore_sequence_ref_basis(state.sequence)
        if first:
            broker._direct_write_snapshot()
        broker._direct_reconcile(facts)
        broker._direct_read_permissions()
        # B4 boundary 3: reconciliation and permission reads are local; the
        # settlement step below is the first account write.  A request
        # arriving after this point can still be refused inside the port,
        # per commit (``_StopFencedPort.commit``).
        broker._direct_start_stop_boundary("before_settlement_commit")
        broker._direct_settle()
        # B4 boundary 4: the settlement step ended; ``_direct_start_write``
        # says whether a confirmation was committed (and may have been sent)
        # and whether its outcome is known.  Never claim NOT_STARTED here.
        broker._direct_start_stop_boundary("after_settlement_step")
        broker._direct_apply_balance(facts.balance)
        try:
            broker._direct_schedule = api.trading_session_schedule(broker._direct_exchange)
        except Exception:
            broker._direct_schedule = None
        broker._direct_restore_waiting()
    except BaseException:
        # Startup refused after the run lock was taken (unusable snapshot,
        # binding mismatch ...): never leak the lock (D62-13).  A start
        # abandoned by a latched stop request after a committed (or unclear)
        # settlement write keeps it: the durable marker and the lock stay
        # for the next reconciliation (B4; stop() reports UNKNOWN and the
        # facts poller never started).
        if (
            broker._direct_start_stop is None
            and broker._direct_start_write is not None
            and broker._direct_stop_requested()
        ):
            broker._direct_start_stop = {
                "boundary": "after_settlement_step",
                "write": broker._direct_start_write,
                "marker_id": broker._direct_settle_marker_id,
            }
        if not broker._direct_start_write_pending():
            broker._direct_release_lock()
        raise
    now = time.monotonic()
    broker._direct_last_funds = now
    broker._direct_last_audit = now
    broker._direct_on = True
    broker._startup_ready = True
    broker._trading_enabled = True
    broker._direct_start_facts_poller()
    _log.info(
        "direct mode started: exchange=%s writes=%s blocked=%d restored=%d",
        broker._direct_exchange,
        broker._direct_writes_enabled,
        len(broker._direct_blocked),
        len(broker._direct_restored),
    )


def _direct_require_flat_account(facts: Any) -> None:
    """D62-13: an explicit first initialization needs a flat account without orders."""
    occupied = sorted({f"{p.symbol}:{p.side}" for p in (facts.positions or ()) if p.total > 0})
    if occupied or facts.active_orders:
        raise DirectModeError(
            "first_init_requires_flat_account",
            f"positions={len(occupied)} working_orders={len(facts.active_orders or ())}",
        )


def _direct_resolve_exchange(broker) -> str:
    routes = list(getattr(broker.store, "_sdk_exchanges", {}) or {})
    if len(routes) != 1:
        raise DirectModeError("direct_mode_requires_one_route", ",".join(routes))
    return routes[0]


def _direct_account_reference(broker) -> str:
    """Secret-free stable account reference (hash of the provider reference)."""
    provider = broker._direct_api.direct_writes().provider(broker._direct_exchange)
    reader = getattr(provider, "account_reference", None)
    reference = reader() if callable(reader) else None
    if not reference:
        raise DirectModeError("account_reference_unavailable")
    text = f"{broker._direct_exchange}|{reference}"
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _direct_read_startup_facts(broker):
    """Complete startup observation with bounded retries; fails closed."""
    attempts = max(int(broker.p.direct_startup_facts_attempts or 1), 1)
    delay = max(float(broker.p.direct_startup_facts_retry_delay or 0.0), 0.0)
    for attempt in range(1, attempts + 1):
        facts = broker._direct_read_facts(trades=True, all_orders=True)
        if facts.complete:
            return facts
        blockers = ",".join(facts.blockers or ())
        if attempt == attempts:
            raise DirectModeError("startup_account_facts_incomplete", blockers)
        _log.warning(
            "direct startup facts incomplete (attempt %d/%d): %s", attempt, attempts, blockers
        )
        if delay:
            time.sleep(delay)
    raise AssertionError("unreachable")


def _direct_read_facts(broker, *, trades=False, all_orders=False, **sections):
    kwargs = {
        "positions": True,
        "active_orders": True,
        "trades": trades,
        "balance": True,
    }
    kwargs.update(sections)
    if all_orders:
        kwargs["all_orders"] = True
    kwargs["timeout"] = float(broker.p.direct_facts_timeout)
    symbols = sorted(str(name) for name in (getattr(broker.store, "_sdk_routes", None) or {}))
    if symbols:
        # Venues whose order/trade reads are per symbol (Binance) need the
        # strategy's instruments to prove completeness; others ignore it.
        kwargs["symbols"] = symbols
    return broker._direct_api.direct_account_facts(broker._direct_exchange, **kwargs)


def _direct_reconcile(broker, facts: Any) -> None:
    state = broker._direct_state
    snapshot = state.snapshot.read_for_live(
        broker._direct_account_hash, broker._direct_exchange, strategy_uuid=broker._direct_uuid
    )
    snapshot = snapshot or {}
    broker._direct_active_graph_guards = set()
    broker._direct_projection_fences = dict(snapshot.get("projection_fences") or {})
    for fence in broker._direct_projection_fences.values():
        broker._direct_blocked[fence["symbol"]] = "projection_reconciliation_required"
    local_positions = dict(snapshot.get("positions") or {})
    broker._direct_applied = {}
    broker._direct_applied_truncated = set()
    for day, keys in (snapshot.get("applied_trades") or {}).items():
        cleaned: List[str] = []
        for key in keys:
            if key == _DIRECT_APPLIED_TRADES_TRUNCATED_SENTINEL:
                broker._direct_applied_truncated.add(day)
            else:
                cleaned.append(key)
        broker._direct_applied[day] = cleaned
    prices = dict(snapshot.get("position_prices") or {})
    snapshot_day = snapshot.get("trading_day")
    broker._direct_seed_configured_venues()
    venue: Dict[str, Dict[str, Any]] = {}
    for fact in facts.positions or ():
        fact = _leg_fact(fact)
        if fact is None:
            continue
        venue.setdefault(fact.symbol, {})[fact.side] = fact
        if fact.venue:
            broker._direct_symbol_venue[fact.symbol] = fact.venue
    report: Dict[str, Any] = {
        "trading_day": facts.trading_day,
        "snapshot_trading_day": snapshot_day,
        "mismatches": [],
        "other_instruments": [],
        "unknown_markers": [],
        "not_found_at_venue": [],
        "restored_orders": 0,
        "applied_missing_trades": 0,
        "foreign_working_orders": 0,
        "projection_fences": [
            {
                "fence_id": key,
                "kind": fence["kind"],
                "symbol": fence["symbol"],
                "phase": fence["phase"],
            }
            for key, fence in sorted(broker._direct_projection_fences.items())
        ],
    }
    broker._direct_report = report  # sections added while reconciling (fill gaps) land here
    broker._direct_load_local(local_positions, prices, snapshot_day, facts.trading_day)
    orders_by_key: Dict[tuple, Any] = {}
    for event in tuple(getattr(facts, "orders", None) or ()) + tuple(facts.active_orders or ()):
        if event.identity is None:
            continue
        for key in identity_keys(dict(event.identity.fields), event.identity.client_order_id):
            orders_by_key[key] = event
    working: Dict[tuple, Any] = {}
    for event in facts.active_orders or ():
        if event.identity is None:
            continue
        for key in identity_keys(dict(event.identity.fields), event.identity.client_order_id):
            working[key] = event
    trades_by_order: Dict[tuple, List[Any]] = collections.defaultdict(list)
    for trade in facts.trades or ():
        fields = dict(trade.identity.fields) if trade.identity else {}
        venue_order_id = (
            trade.exchange_order_id
            or fields.get("order_sys_id")
            or fields.get("ord_id")
            or fields.get("order_id")
        )
        if venue_order_id:
            key = ("o", str(trade.symbol), str(venue_order_id).strip())
            trades_by_order[key].append(trade)
    claimed = set()
    for marker in state.pending.active():
        if marker.get("operation") != "place":
            broker._direct_settle_marker_without_order(marker, facts, report)
            continue
        # live_state stores the SDK identity flat: ``native_identity`` is
        # the venue field mapping; client id / exchange are marker keys.
        fields = dict(marker.get("native_identity") or {})
        keys = identity_keys(fields, marker.get("client_order_id"))
        marker_day = fields.get("trading_day") or marker.get("trading_day")
        symbol = str(marker.get("symbol"))
        unknown = marker.get("status") == "UNKNOWN"
        if any(fence["symbol"] == symbol for fence in broker._direct_projection_fences.values()):
            # A complete venue query cannot decide which local projection
            # stages completed; preserve the marker until local reconciliation.
            report["unknown_markers"].append(marker["marker_id"])
            continue
        if unknown and (marker.get("facts") or {}).get("reason") == "trade_projection_unknown":
            # An order query cannot determine whether the local order,
            # position, snapshot and strategy notification committed together.
            report["unknown_markers"].append(marker["marker_id"])
            broker._direct_blocked[symbol] = "trade_projection_unknown"
            continue
        # D63-38 c: a same-day UNKNOWN marker is resolved by the complete
        # order query of its own day when its identity is strong (CTP
        # session triple or ExchangeID+OrderSysID); client-order-id routes
        # (OKX/Binance) keep it UNKNOWN as before.
        queryable = (
            unknown
            and _strong_identity(keys)
            and marker_day == facts.trading_day
            and getattr(facts, "orders", None) is not None
        )
        if (unknown and not queryable) or (marker_day and marker_day != facts.trading_day):
            # Older trading day, or UNKNOWN without a conclusive query: the
            # current session cannot prove it; keep it and block (R-3).
            if not unknown:
                state.pending.mark(
                    marker["marker_id"], "UNKNOWN", reason="trading_day_not_queryable"
                )
            report["unknown_markers"].append(marker["marker_id"])
            broker._direct_blocked[symbol] = "pending_unknown"
            continue
        order_event = next((orders_by_key[k] for k in keys if k in orders_by_key), None)
        # A DISPATCHED marker can still carry an unknown send outcome.  An
        # empty query keyed only by client id cannot prove non-submission.
        if (
            not unknown
            and order_event is None
            and (marker.get("facts") or {}).get("send_outcome") == "unknown"
            and not _strong_identity(keys)
        ):
            state.pending.mark(marker["marker_id"], "UNKNOWN", reason="send_outcome_unverified")
            report["unknown_markers"].append(marker["marker_id"])
            broker._direct_blocked[symbol] = "pending_unknown"
            continue
        if order_event is None and getattr(facts, "orders", None) is None:
            # Without the complete same-day order list the absence of this
            # identity proves nothing: keep the marker and block the symbol.
            report["unknown_markers"].append(marker["marker_id"])
            broker._direct_blocked[symbol] = "pending_unverified"
            continue
        live_event = None
        if order_event is not None:
            live_event = next((working[k] for k in keys if k in working), None)
        if (
            not unknown
            and order_event is not None
            and live_event is None
            and (marker.get("facts") or {}).get("send_outcome") == "unknown"
            and not _strong_identity(keys)
        ):
            # A terminal fact does not itself rebuild the framework Order,
            # its fills, or the strategy notification. Keep the outcome
            # available for reconciliation instead of silently losing it.
            state.pending.mark(
                marker["marker_id"], "UNKNOWN", reason="terminal_projection_unavailable"
            )
            report["unknown_markers"].append(marker["marker_id"])
            broker._direct_blocked[symbol] = "pending_unknown"
            continue
        checked_trades = []
        if order_event is not None and order_event.exchange_order_id:
            sys_key = ("o", str(order_event.symbol), str(order_event.exchange_order_id).strip())
            marker_trades = trades_by_order.get(sys_key, ())
            summary = marker.get("request_summary") or {}
            invalid_trade = None
            for trade in marker_trades:
                try:
                    checked = _direct_trade_contract(
                        trade,
                        summary.get("side"),
                        summary.get("offset"),
                        require_bound=broker._direct_require_offset,
                    )
                except ValueError as exc:
                    invalid_trade = (trade, exc)
                    break
                checked_trades.append((trade, checked))
            if invalid_trade is not None:
                trade, exc = invalid_trade
                trade_key = broker._direct_trade_key(trade)
                try:
                    _direct_invalid_trade_fence(
                        broker,
                        trade,
                        trade_key,
                        marker["marker_id"],
                        exc,
                        order_contract={
                            "side": summary.get("side"),
                            "offset": summary.get("offset"),
                        },
                    )
                finally:
                    state.pending.mark(
                        marker["marker_id"],
                        "UNKNOWN",
                        reason="trade_projection_unknown",
                        trade_key=trade_key,
                    )
                    broker._direct_blocked[symbol] = "trade_projection_unknown"
                report["unknown_markers"].append(marker["marker_id"])
                claimed.update(k for k in keys if k in working)
                continue
        if unknown and not broker._direct_resolve_unknown_marker(
            marker, order_event, live_event, facts.trading_day
        ):
            report["unknown_markers"].append(marker["marker_id"])
            broker._direct_blocked[symbol] = "pending_unknown"
            continue
        if unknown:
            report.setdefault("resolved_unknown_markers", []).append(marker["marker_id"])
        if order_event is None:
            # A complete same-day order query without this identity: the
            # order is not at the venue (D63-38 a, the reading of D62-14's
            # "cleared": complete, same trading day, strong identity).  The
            # instrument is not blocked, but nothing is ever re-sent
            # automatically: a waiting order of this marker ends REJECTED
            # (``restart_not_found_at_venue``), a plain one is handed to
            # its strategy as a restored Rejected order (after this loop);
            # the strategy decides.
            if not unknown:
                state.pending.mark(
                    marker["marker_id"],
                    "TERMINAL",
                    final_status="not_found_at_venue",
                    resolution_evidence="startup_complete_order_query",
                )
            broker._direct_note_not_found(report, marker, "startup_complete_order_query")
            continue
        listed: Dict[str, float] = {}  # the order's fills the complete trade list proves
        unverified_truncated = False
        if order_event.exchange_order_id:
            day_truncated = broker._direct_is_applied_truncated(facts.trading_day)
            for trade, checked in checked_trades:
                trade_key = broker._direct_trade_key(trade)
                if trade_key not in broker._direct_applied_set():
                    if day_truncated:
                        # Fail-closed (R71-135): applied_trades for this day was
                        # truncated, so absence from the bounded tail cannot prove
                        # the fill was not already booked into local positions.
                        unverified_truncated = True
                        continue
                    broker._direct_apply_trade_to_legs(checked)
                    broker._direct_remember_trade(trade)
                    report["applied_missing_trades"] += 1
                listed[trade_key] = abs(_num(trade.trade_qty))
        if unverified_truncated:
            broker._direct_blocked[symbol] = "applied_trades_truncated"
            report.setdefault("applied_trades_truncated_markers", []).append(marker["marker_id"])
            if marker["marker_id"] not in report["unknown_markers"]:
                report["unknown_markers"].append(marker["marker_id"])
            if not unknown:
                state.pending.mark(
                    marker["marker_id"],
                    "UNKNOWN",
                    reason="applied_trades_truncated",
                )
            if live_event is not None:
                claimed.update(k for k in keys if k in working)
                if broker._direct_require_offset:
                    applied = _qty_sum(*listed.values())
                    broker._direct_restore_base[marker["marker_id"]] = applied
                    if _num(live_event.filled_qty) > applied + 1e-9:
                        broker._direct_open_restart_fill_gap(marker, live_event, applied)
                if broker._direct_restore_order(marker, live_event):
                    report["restored_orders"] += 1
            continue
        if live_event is not None:
            claimed.update(k for k in keys if k in working)
            if broker._direct_require_offset:
                # CTP-style day orders: every fill of the order is in the
                # day's complete trade list, so the restore base is what it
                # proves applied, never the bare cumulative; a cumulative
                # above it is a fill gap and blocks the symbol (T1).
                applied = _qty_sum(*listed.values())
                broker._direct_restore_base[marker["marker_id"]] = applied
                if _num(live_event.filled_qty) > applied + 1e-9:
                    broker._direct_open_restart_fill_gap(marker, live_event, applied)
            if broker._direct_restore_order(marker, live_event):
                report["restored_orders"] += 1
            if not unknown:
                state.pending.mark(
                    marker["marker_id"],
                    "ACCEPTED",
                    resolution_evidence="startup_working_order",
                    order_sys_id=live_event.exchange_order_id,
                )
        elif not unknown:
            final = order_event.status.value if order_event.status is not None else "terminal"
            state.pending.mark(
                marker["marker_id"],
                "TERMINAL",
                final_status=str(final),
                resolution_evidence="startup_complete_order_query",
            )
    # D63-38 a/b: plain orders not found at the venue (this start or an
    # earlier one of this trading day) are told to their strategy until
    # it took them over; waiting orders are told by the waiting path.
    broker._direct_queue_not_found_notices(facts.trading_day, report)
    broker._direct_foreign_orders = [
        event
        for event in facts.active_orders or ()
        if event.identity is not None
        and not any(
            key in claimed
            for key in identity_keys(dict(event.identity.fields), event.identity.client_order_id)
        )
    ]
    report["foreign_working_orders"] = len(broker._direct_foreign_orders)
    # Instruments this strategy is configured to trade (Store symbol routes)
    # are reconciled even with a flat snapshot (D62-16); others are only
    # reported (D62-17).
    configured = {str(name) for name in (getattr(broker.store, "_sdk_routes", None) or {})}
    symbols = (
        set(broker.long_positions)
        | set(broker.short_positions)
        | set(venue)
        | (configured & set(venue))
    )
    for symbol in sorted(symbols):
        local_long = abs(broker.long_positions[symbol].size)
        local_short = abs(broker.short_positions[symbol].size)
        if (
            not (local_long or local_short)
            and symbol not in local_positions
            and symbol not in configured
        ):
            if venue.get(symbol):
                report["other_instruments"].append(symbol)  # D62-17: report only
            continue
        split = broker._direct_split_of(symbol)
        for side, local_total in (("long", local_long), ("short", local_short)):
            fact = venue.get(symbol, {}).get(side)
            venue_total = fact.total if fact is not None else 0.0
            if abs(venue_total - local_total) > 1e-9:
                report["mismatches"].append(
                    {"symbol": symbol, "side": side, "local": local_total, "venue": venue_total}
                )
                broker._direct_blocked[symbol] = "startup_position_mismatch"
                continue
            if fact is None:
                continue
            local_today = split["today"][side]
            if fact.today is not None and local_today is not None:
                if abs(fact.today - local_today) > 1e-9:
                    report["mismatches"].append(
                        {
                            "symbol": symbol,
                            "side": side,
                            "field": "today",
                            "local": local_today,
                            "venue": fact.today,
                        }
                    )
                    broker._direct_blocked[symbol] = "startup_today_split_mismatch"
                    continue
            # Totals agree: the venue split is authoritative (D62-22).
            if any(
                fence["symbol"] == symbol for fence in broker._direct_projection_fences.values()
            ):
                continue  # preserve the uncertain local projection for review
            split["today"][side] = fact.today
            split["yesterday"][side] = fact.yesterday
    for fence in broker._direct_projection_fences.values():
        broker._direct_blocked[fence["symbol"]] = "projection_reconciliation_required"
    for symbol in list(broker.long_positions):
        broker._direct_sync_net(symbol)
    broker._direct_report = report
    broker._direct_write_snapshot()
    # Cerebro forwards Store notifications to each strategy.  Keep the
    # durable marker as authority and make each still-unknown startup
    # condition visible without fabricating an Order status or fill.
    notify = getattr(broker.store, "put_notification", None)
    if callable(notify) and report["unknown_markers"]:
        active_by_id = {item["marker_id"]: item for item in state.pending.active()}
        for marker_id in report["unknown_markers"]:
            marker = active_by_id.get(marker_id)
            if marker is None:
                continue
            try:
                notify(
                    "direct_reconciliation_unknown",
                    marker_id=marker_id,
                    symbol=marker.get("symbol"),
                    reason=broker._direct_blocked.get(str(marker.get("symbol")), "pending_unknown"),
                )
            except Exception:
                _log.exception("direct reconciliation diagnostic notification failed")
    if callable(notify):
        for fence in report["projection_fences"]:
            try:
                notify("direct_projection_recovery_required", **fence)
            except Exception:
                _log.exception("direct projection diagnostic notification failed")
    if report["mismatches"] or report["unknown_markers"]:
        _log.warning(
            "direct reconciliation blocked writes: mismatches=%d unknown=%d",
            len(report["mismatches"]),
            len(report["unknown_markers"]),
        )


def _direct_load_local(broker, positions, prices, snapshot_day, trading_day) -> None:
    for symbol, entry in positions.items():
        split = broker._direct_split_of(symbol)
        for side in ("long", "short"):
            leg_info = entry.get(side) or {}
            total = abs(_num(leg_info.get("total")))
            leg = (
                broker.long_positions[symbol] if side == "long" else broker.short_positions[symbol]
            )
            price = _num((prices.get(symbol) or {}).get(side))
            leg.size = total
            leg.price = price if total else 0.0
            leg.price_orig = leg.price
            if snapshot_day and trading_day and snapshot_day != trading_day:
                split["today"][side] = 0.0  # a new trading day: today -> history
                split["yesterday"][side] = total
            else:
                today, yesterday = leg_info.get("today"), leg_info.get("yesterday")
                split["today"][side] = None if today is None else _num(today)
                split["yesterday"][side] = None if yesterday is None else _num(yesterday)


def _direct_split_of(broker, symbol: str) -> Dict[str, Dict[str, Optional[float]]]:
    split = broker._direct_split.get(symbol)
    if split is None:
        split = broker._direct_split[symbol] = {
            "today": {"long": 0.0, "short": 0.0},
            "yesterday": {"long": 0.0, "short": 0.0},
        }
    return split


def take_over_restored_orders(broker, strategy: Any) -> List[Order]:
    """Bind the strategy of this directory and hand over restored orders.

    Restored orders (working venue orders and waiting orders recovered at
    startup) are notified with ``order.info['restored'] = True`` once
    taken over.  While restored orders exist and no strategy took them
    over, new orders are refused (``restored_orders_not_taken_over``).
    Rejected notices of orders not found at the venue (D63-38 a) record
    their takeover durably here, so a later restart does not repeat them.
    """
    with broker._direct_lock:
        if broker._direct_strategy is not None and broker._direct_strategy is not strategy:
            raise DirectModeError("strategy_already_bound")
        broker._direct_strategy = strategy
        restored, broker._direct_restored = list(broker._direct_restored), []
        for order in restored:
            order.owner = strategy
            broker.notify(order)
            broker._direct_record_takeover(order)
        return restored


def get_restored_orders(broker) -> List[Order]:
    return list(getattr(broker, "_direct_restored", ()))


def get_direct_reconcile_report(broker) -> Dict[str, Any]:
    report = dict(getattr(broker, "_direct_report", {}) or {})
    # D67-11/INV67-08: an aggregated projection of the published file
    # calendar each attached Feed is actually bound to.  It adds no facts
    # and never substitutes for the per-symbol switch view.
    report["trading_calendar"] = broker._direct_trading_calendar_report()
    return report


def direct_writes_blocked(broker) -> Dict[str, str]:
    blocked = dict(broker._direct_blocked)
    if broker._direct_global_block:
        blocked["*"] = broker._direct_global_block
    if broker._direct_account_gap_pending():
        blocked.setdefault("*", "return_gap_reconcile")
    for entry in getattr(broker, "_direct_fill_gaps", {}).values():
        if entry["state"] != "watch":
            blocked.setdefault(entry["symbol"], broker._direct_fill_gap_block(entry["symbol"]))
    if getattr(broker, "_direct_day_switch", None) is not None:
        blocked.setdefault("*", "trading_day_switch_pending")
    if not broker._direct_writes_enabled:
        blocked.setdefault("*", "write_admission_disabled")
    return blocked


def get_direct_refresh_counts(broker) -> Dict[str, Any]:
    counts: Dict[str, Any] = dict(broker._direct_refresh_counts)
    catalog = broker._direct_catalog_counters()
    if catalog is not None:
        counts["instrument_catalog"] = catalog
    return counts


def _direct_catalog_counters(broker) -> Optional[Dict[str, int]]:
    """Instrument-catalog query counters of the route's provider (D62-11), if any."""
    api = getattr(broker, "_direct_api", None)
    if api is None or not broker._direct_exchange:
        return None
    try:
        provider = api.direct_writes().provider(broker._direct_exchange)
        counters = getattr(provider, "instrument_catalog_counters", None)
        return dict(counters()) if callable(counters) else None
    except Exception:  # report only; never fail a summary
        return None


def _direct_symbol(broker, data) -> str:
    cached = broker._direct_data_symbol.get(id(data))
    if cached is not None:
        return cached
    params = getattr(data, "p", None)
    symbol = (
        getattr(params, "symbol", None)
        or getattr(params, "dataname", None)
        or getattr(data, "_dataname", None)
        or getattr(data, "_name", None)
    )
    symbol = str(symbol)
    broker._direct_data_symbol[id(data)] = symbol
    return symbol


def _direct_sync_net(broker, symbol: str) -> Position:
    long_leg = broker.long_positions[symbol]
    short_leg = broker.short_positions[symbol]
    net = broker.positions[symbol]
    long_size, short_size = abs(long_leg.size), abs(short_leg.size)
    # Both legs held (hedge mode): 0.3 - 0.1 is 0.19999999999999998 in floats.
    size = _qty_sum(long_size, -short_size) if long_size and short_size else long_size - short_size
    price = long_leg.price if size > 0 else (short_leg.price if size < 0 else 0.0)
    net.fix(size, price)
    return net


def _direct_getposition(broker, data, clone=True, side=None):
    symbol = broker._direct_symbol(data)
    if side is not None:
        if side not in ("long", "short"):
            raise ValueError(f"Unsupported position_side {side!r}")
        leg = broker.long_positions[symbol] if side == "long" else broker.short_positions[symbol]
        return leg.clone() if clone else leg
    net = broker._direct_sync_net(symbol)
    return net.clone() if clone else net


def get_closable(broker, data, side: str) -> Dict[str, Optional[float]]:
    """Closable view of one side (R-1); ``None`` means unknown, never zero."""
    if not broker._direct_active():
        raise DirectModeError("closable_view_requires_direct_mode")
    return broker._direct_closable(broker._direct_symbol(data), side)


def _direct_closable(
    broker, symbol: str, side: str, exclude_ref: Optional[int] = None
) -> Dict[str, Optional[float]]:
    leg = broker.long_positions[symbol] if side == "long" else broker.short_positions[symbol]
    total = abs(leg.size)
    split = broker._direct_split_of(symbol)
    today, yesterday = split["today"][side], split["yesterday"][side]
    frozen = {"close": 0.0, "close_today": 0.0, "close_yesterday": 0.0}
    for ref, meta in broker._direct_meta.items():
        if ref == exclude_ref:
            continue  # the order being checked never freezes against itself
        order = broker.orders.get(ref)
        if order is None or not order.alive() or meta.get("symbol") != symbol:
            continue
        offset = meta.get("offset")
        if offset in frozen and meta.get("close_side") == side:
            frozen[offset] = _qty_sum(
                frozen[offset],
                abs(order.executed.remsize) if order.executed.size else abs(order.size),
            )
    for event in broker._direct_foreign_orders:
        if event.symbol != symbol or event.offset not in frozen:
            continue
        if ("long" if event.side == "sell" else "short") == side:
            frozen[event.offset] = _qty_sum(frozen[event.offset], _num(event.remaining_qty))
    all_frozen = _qty_sum(*frozen.values())
    split_venue = broker._direct_symbol_venue.get(symbol) in _SPLIT_VENUES
    closable_today = None
    if today is not None:
        closable_today = max(
            _qty_sum(today, -frozen["close_today"], -(0.0 if split_venue else frozen["close"])),
            0.0,
        )
    closable_yesterday = None
    if yesterday is not None:
        closable_yesterday = max(
            _qty_sum(
                yesterday,
                -frozen["close_yesterday"],
                -(frozen["close"] if split_venue else 0.0),
            ),
            0.0,
        )
    return {
        "total": total,
        "today": today,
        "yesterday": yesterday,
        "frozen_close": all_frozen,
        "closable": max(_qty_sum(total, -all_frozen), 0.0),
        "closable_today": closable_today,
        "closable_yesterday": closable_yesterday,
        # CTP ExchangeID (e.g. "SHFE"), None while unknown: SHFE/INE need
        # separate close_today / close_yesterday orders.
        "venue": broker._direct_symbol_venue.get(symbol),
    }


def _direct_apply_balance(broker, balance: Any) -> None:
    if balance is None:
        return
    if balance.available is not None:
        broker._cash = float(balance.available)
    if balance.balance is not None:
        broker._value = float(balance.balance)


def _direct_tag_order(broker, order: Order, valid: Any, offset: Any) -> None:
    if broker._direct_selected():
        order.addinfo(valid_intent=capture_valid_intent(valid), offset_explicit=offset is not None)
