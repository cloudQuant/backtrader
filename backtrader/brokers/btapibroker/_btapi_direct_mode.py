"""Direct write mode of :class:`~backtrader.brokers.btapibroker.BtApiBroker` (iteration 62).

When the Store runs the SDK direct path (write admission enabled for the route
and no optional execution component configured), ``BtApiBroker`` routes its
lifecycle through this mixin instead of the managed-execution path:

* writes go through ``BtApi.make_order/cancel_order`` with a pre-dispatch commit
  port (SDK admission -> provider native identity -> durable host marker ->
  one-shot grant -> native send);
* durable local state (strategy UUID, local order sequence, pending markers,
  waiting orders, the versioned position snapshot) lives in
  :mod:`backtrader.live_state` under one strategy directory;
* startup reconciles that snapshot with a complete read-only account
  observation before any write is allowed (D62-05/13/16/17/22);
* identity-matched venue returns are projected onto the Broker's own orders,
  position legs and notifications; nothing is inferred from silence;
* a provider trading-day change while running (R-3) freezes new orders until
  the new day is re-verified: session and account, the new day's settlement
  (D62-29), one complete account observation, old-day pending markers
  (verified or UNKNOWN, D62-14) and the venue's today/yesterday split (D62-22).

One strategy instance per strategy directory.  Stopping cancels only this
strategy's working orders and never flattens (D62-19).  The mixin reuses the
Broker's ``orders``, ``positions``/``long_positions``/``short_positions``,
``notify`` and ``_reject_order``; it holds no second order book.
"""

from __future__ import annotations

import collections
import threading
import time
from collections.abc import Mapping
from decimal import Decimal
from typing import Any, Dict, List, Optional

from ...order import Order
from ...utils.log_message import get_logger, throttled_warning
from . import _direct_helpers
from . import _direct_waiting
from . import _direct_recovery
from . import _direct_day_switch
from . import _direct_fills_gaps
from . import _direct_calendar_permissions
from . import _direct_settlement
from . import _direct_execution_projection
from . import _direct_stop as _stop_workflow
from ._direct_recovery import DirectModeError

_log = get_logger(__name__)

__all__ = ("DirectModeError", "DirectStartStopped", "direct_params")

OFFSETS = ("open", "close", "close_today", "close_yesterday")
_CLOSE_OFFSETS = frozenset(("close", "close_today", "close_yesterday"))
# Venues whose "close" never closes today's position (explicit today/yesterday).
_SPLIT_VENUES = frozenset(("SHFE", "INE"))
# Bounded per-day applied trade keys stored in snapshot.json; if a single day
# exceeds this cap, a reserved sentinel (without "|") is persisted so restart
# reconciliation fails closed instead of replaying evicted trades.
_DIRECT_APPLIED_TRADES_CAP = 5000
_DIRECT_APPLIED_TRADES_TRUNCATED_SENTINEL = "__APPLIED_TRADES_TRUNCATED__"
_DIRECT_PARAMS = (
    ("strategy_dir", None),
    ("first_init", False),
    ("require_offset", None),
    ("direct_funds_refresh_interval", 60.0),
    ("direct_position_audit_interval", 300.0),
    ("waiting_orders", True),
    ("stop_cancel_timeout", 10.0),
    ("direct_facts_timeout", 10.0),
    # The complete startup observation may be transiently incomplete right
    # after login (e.g. CTP query flow control); retry it, then fail closed.
    ("direct_startup_facts_attempts", 3),
    ("direct_startup_facts_retry_delay", 2.0),
    ("direct_max_events", 256),
    ("check_host_path", True),
    # Trading-permission facts (D62-25): read once after the startup
    # reconciliation on routes that need an explicit offset (CTP); an order
    # is refused locally only on a complete, current, definitive negative.
    ("direct_permission_check", True),
    ("direct_permission_timeout", 5.0),
    ("direct_permission_max_duration", 60.0),
    # R-3: seconds between verification attempts of a pending trading-day
    # switch (new orders stay frozen until one attempt verifies everything).
    ("direct_day_switch_retry_interval", 15.0),
    # Seconds stop() waits for a settlement confirmation the facts poller
    # committed before stop() began (no poller write starts after it).  Must
    # exceed the provider's worst case after the commit (CTP: 15 s confirm wait
    # + 15 s readback, about 31 s); past it the run lock stays with the write.
    ("direct_stop_write_timeout", 35.0),
    # Automatic resolution attempts of an unclear settlement confirmation of
    # the current trading day (D62-29, user decision 2026-11-06).  Attempts are
    # spaced by ``direct_day_switch_retry_interval`` doubling up to 8x (15, 30,
    # 60, then 120 s: 10 attempts span about 15 minutes, enough for a CTP front
    # reconnect or query throttling; each costs one read-only readback, plus
    # one confirmation only after a readback proved the earlier one absent).
    # Then the block stays and the report says ``manual_required``.
    ("direct_settlement_resolution_attempts", 10),
    # Seconds a trade return that matches no own order is held for a re-match
    # after later order returns (decision 8 of the continuity analysis, user
    # decision 2026-11-06): a CTP fill can overtake the order return that
    # carries its OrderSysID when the SDK delivers them in one poll in the
    # wrong order or across polls.  Both are pushed on one private stream
    # milliseconds apart, so 5 s covers several event polls and a burst of
    # throttled returns while a foreign fill is still reported promptly.
    # Expiry is checked after each event poll, once that poll's returns were
    # processed; 0 keeps only the same poll.  Then the trade is not ours.
    ("direct_trade_match_window", 5.0),
    # Return gap (a same-day provider session change, i.e. a TD reconnect
    # whose QUICK private flow does not replay the gap, or a provider event
    # drop): new orders stay blocked until one complete account observation
    # was reconciled.  Seconds before a retry of an incomplete observation,
    # doubled per failure up to 8x (2, 4, 8, then 16 s); writes stay blocked.
    ("direct_return_gap_retry_interval", 2.0),
    # Seconds the gap's complete order query waits after the last order this
    # Broker sent, so an insert sent just before the gap had time to reach the
    # venue's order list (its absence there resolves ``not_found_at_venue``).
    ("direct_return_gap_quiet_period", 2.0),
    # Iteration 65 (65.07): an explicitly injected read-only Execution parent
    # facts port and the bounded owner-thread application of its projection.
    # Absent (the default) means no projection is constructed and every
    # existing behaviour is unchanged.  The port answers ``status`` plus the
    # optional ``fills``/``cancel``/``completion`` readers, each taking the
    # parent ``request_id``; it must never send, cancel or reserve.
    ("direct_execution_facts", None),
    # Seconds between projection rounds on the owner thread (0 = every broker
    # lifecycle call, still never inside a per-bar calculation).
    ("direct_execution_projection_interval", 1.0),
    # Parents projected per round; the next round continues where this stopped.
    ("direct_execution_projection_max_orders", 32),
)
_MAX_BUFFERED_TRADES = 256
_MAX_PERMISSION_REPORT_SYMBOLS = 32
_MAX_NOT_FOUND_REPORT = 200
# Return-gap reconcile retries back off up to this factor of the base interval.
_RETURN_GAP_BACKOFF_FACTOR_MAX = 8
_SETTLEMENT_BACKOFF_FACTOR_MAX = 8
_MAX_SETTLEMENT_READBACK_ENTRIES = 20
# Resolution results no later automatic attempt can change (operator needed).
_SETTLEMENT_MANUAL_RESULTS = frozenset(
    ("account_unverified", "readback_unavailable", "write_admission_disabled")
)
# Global blocks a trading-day switch cannot clear by itself (operator restart).
_DAY_SWITCH_TERMINAL_BLOCKS = frozenset(("trading_day_regressed", "account_binding_mismatch"))
# Iteration 67.06 (D67-08 B): a read-only instrument-status gate in front of an
# Finite diagnostics for the waiting-order status composition. These do not
# reject, retarget, dispatch or authorize an order.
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
# Main cause of a target-data refusal (iteration 62 decision 6): the first
# failed dimension in this order is reported in ``error_code``; every reason
# goes to ``order.info["refusal_reasons"]`` and the log.  Earlier groups make
# the later ones unmeasurable or are their cause:
#   1. invalid limits or clock domain: no age can be measured at all;
#   2. no admitted real-time tick (none yet, or the latest failed ingestion);
#   3. clock evidence: an unverified source/receive clock or freshness makes
#      every latency figure (and the SDK verdict) meaningless;
#   4. receive staleness: nothing arrived within receive_time_max_age, so the
#      last tick's receipt-time verdicts are old facts (quiet or stalled feed);
#   5. event staleness: the latest tick was already late when received (BT's
#      configured limit first, then the SDK's own FRESHNESS_STALE);
#   6. the SDK's execution verdict, the least specific (it also covers
#      continuity); unknown codes come after all known ones, in order.
# FEED_NOT_LIVE is reported separately as ``target_feed_not_live``.
_REFUSAL_REASON_RANK = _direct_helpers._REFUSAL_REASON_RANK


class DirectStartStopped(DirectModeError):
    """A latched stop request aborted a direct start (iteration 66, §5.2 B4).

    ``detail`` is the side-effect boundary that observed the request.  Raised
    only after the start's own bookkeeping recorded whether anything reached
    the account: a start aborted before any account write is cleaned up as
    ``NOT_STARTED``; one aborted after a committed (or unclear) settlement
    write keeps its durable marker and the run lock and reports ``UNKNOWN``.
    """

    def __init__(self, boundary: str) -> None:
        super().__init__("stop_requested", boundary)


# Waiting orders bind their target session to the versioned calendar reference
# of the session answer that produced it (D67-15/17, INV67-08).  A recorded
# refusal always keeps the order, its identity and its original target.
_CALENDAR_REF_MAX_LEN = 256
_STICKY_CALENDAR_DISPOSITIONS = _direct_waiting._STICKY_CALENDAR_DISPOSITIONS


# Fill and position quantities (OKX demo rerun 2026-11-08): binary float sums of
# fractional venue quantities leave residues (1.0 - 0.13 - 0.01 * 7 - 0.8 is
# -1.1e-16) that a truthiness or zero check reads as an open quantity, so an
# order stayed Partial after its last fill and a closed leg kept 1e-16.  Venue
# quantities arrive as the shortest float of a decimal text: they are summed in
# decimal, and a residue within the tolerance (1e-9 like the comparisons in this
# module, relative to the quantity above one unit) is zero.
_QTY_REL_TOL = 1e-9


class _StopFencedPort:
    """Pre-dispatch commit port that refuses the commit once ``stop()`` began.

    The SDK commits the host marker immediately before the native send and
    sends nothing when the commit is refused, so no settlement confirmation
    can start after ``stop()`` set ``_direct_stopping`` (checked under the
    gate ``_direct_stop`` takes).  Everything else is the wrapped port's.
    """

    __slots__ = ("_port", "_broker")

    def __init__(self, port: Any, broker: Any) -> None:
        self._port = port
        self._broker = broker

    @property
    def store(self) -> Any:
        return self._port.store

    @property
    def last_marker_id(self) -> Optional[str]:
        return self._port.last_marker_id

    def commit(self, record: Any) -> Optional[str]:
        broker = self._broker
        with broker._direct_write_gate:
            if broker._direct_stopping:
                return None
            if broker._direct_stop_requested():
                # B4: a latched stop request refuses the commit, so the SDK
                # sends nothing.  Recorded as the settlement step's boundary so
                # the failed start is provably write-free (a refusal during the
                # running poller has no start to describe).
                if not broker._direct_on:
                    broker._direct_start_stop = {
                        "boundary": "before_settlement_commit",
                        "write": None,
                        "marker_id": None,
                    }
                return None
            marker_id = self._port.commit(record)
            if broker._direct_poller_write is not None:
                broker._direct_poller_write["marker_id"] = marker_id
            return marker_id


def direct_params():
    """Params appended to ``BtApiBroker.params`` for direct mode."""
    return _DIRECT_PARAMS


def _direct_init_state(broker) -> None:
    broker._direct_on = False
    broker._direct_attempted = False  # direct mode was selected by start()
    broker._direct_stopping = False
    # Start-abort bookkeeping (iteration 66, B4): which side-effect boundary
    # observed a latched stop request and what the settlement step did
    # before it (``None``: nothing committed, so nothing could be sent).
    broker._direct_start_stop: Optional[Dict[str, Any]] = None
    broker._direct_settle_marker_id: Optional[str] = None
    broker._direct_start_write: Optional[str] = None
    broker._direct_api: Any = None
    broker._direct_exchange: Optional[str] = None
    broker._direct_state: Any = None
    broker._direct_run_lock: Any = None
    broker._direct_uuid: Optional[str] = None
    broker._direct_account_hash: Optional[str] = None
    broker._direct_trading_day: Optional[str] = None
    broker._direct_writes_enabled = False
    broker._direct_require_offset = False
    broker._direct_meta: Dict[int, Dict[str, Any]] = {}
    broker._direct_index: Dict[tuple, int] = {}
    broker._direct_split: Dict[str, Dict[str, Dict[str, Optional[float]]]] = {}
    broker._direct_symbol_venue: Dict[str, str] = {}
    broker._direct_data_symbol: Dict[int, str] = {}
    broker._direct_applied: Dict[str, List[str]] = {}
    broker._direct_applied_truncated: set[str] = set()
    broker._direct_applied_trades_cap: int = _DIRECT_APPLIED_TRADES_CAP
    broker._direct_blocked: Dict[str, str] = {}
    broker._direct_global_block: Optional[str] = None
    broker._direct_foreign_orders: List[Any] = []
    # Trade returns waiting for their order return (decision 8): key
    # (trading day, trade key) -> {"event", "deadline"}; strategy thread.
    broker._direct_trade_buffer: "collections.OrderedDict[tuple, Dict[str, Any]]" = (
        collections.OrderedDict()
    )
    broker._direct_restored: List[Order] = []
    broker._direct_deferred_waiting: List[Dict[str, Any]] = []
    broker._direct_deferred_restore: List[Any] = []
    broker._direct_awaiting_bar: List[Any] = []
    broker._direct_strategy: Any = None
    broker._direct_report: Dict[str, Any] = {}
    broker._direct_permissions: Any = None
    broker._direct_permission_denials: Dict[str, str] = {}
    broker._direct_schedule: Any = None
    broker._direct_facts_thread: Optional[threading.Thread] = None
    broker._direct_facts_stop = threading.Event()
    broker._direct_facts_results: collections.deque = collections.deque(maxlen=8)
    broker._direct_last_funds = 0.0
    broker._direct_last_audit = 0.0
    broker._direct_refresh_counts = {
        "funds": 0,
        "audit": 0,
        "failed": 0,
        "day_switch": 0,
        "settlement_resolution": 0,
        "return_gap": 0,
    }
    broker._direct_lock = threading.RLock()
    # R-3 trading-day switch: state owned by the strategy thread; the
    # request (target day, run settlement) is handed to the facts poller.
    broker._direct_session_generation: Optional[int] = None
    broker._direct_day_switch: Optional[Dict[str, Any]] = None
    broker._direct_day_switch_lock = threading.Lock()
    broker._direct_day_switch_request: Optional[tuple] = None
    broker._direct_day_switch_inflight = False
    broker._direct_day_switch_due = 0.0
    # The facts poller's only venue write (a switch settlement) is fenced
    # against stop(): ``_direct_stopping`` is set and checked under this
    # gate; stop() waits on it for a write already in flight.
    broker._direct_write_gate = threading.Condition(threading.Lock())
    broker._direct_poller_write: Optional[Dict[str, Any]] = None  # in flight
    broker._direct_poller_outcome: Optional[Dict[str, Any]] = None  # last ended
    broker._direct_poller_handoff = False  # stop() returned first: the poller finishes
    # Resolution of an unclear settlement confirmation (D62-29): the state
    # (also the report's ``settlement_resolution``) is owned by the strategy
    # thread; the trading day under resolution is handed to the facts
    # poller (request/due/inflight under ``_direct_day_switch_lock``).
    broker._direct_settlement: Optional[Dict[str, Any]] = None
    broker._direct_settlement_request: Optional[str] = None
    broker._direct_settlement_due = 0.0
    broker._direct_settlement_inflight = False
    # Return gap (same-day session change or provider event drop): the
    # state (also the report's ``return_gap``) is owned by the strategy
    # thread; the request (signal sequence) is handed to the facts poller
    # (request/due/inflight under ``_direct_day_switch_lock``).
    broker._direct_return_gap: Optional[Dict[str, Any]] = None
    broker._direct_gap_seq = 0
    broker._direct_gap_request: Optional[int] = None
    broker._direct_gap_due = 0.0
    broker._direct_gap_inflight = False
    broker._direct_dropped_seen: Optional[int] = None
    broker._direct_last_place_at: Optional[float] = None  # monotonic, last make_order
    # The pending gap read waits for the quiet period (account scope only).
    broker._direct_gap_quiet = True
    # Fill gaps (re-review 2026-11-07 §4 item 1): own orders whose trusted
    # venue cumulative exceeds their locally applied fills; marker id ->
    # entry (strategy thread).  Restore bases proven by the startup trade
    # list: marker id -> applied quantity (CTP-style routes).
    broker._direct_fill_gaps: Dict[str, Dict[str, Any]] = {}
    broker._direct_restore_base: Dict[str, float] = {}
    # Rejected notices of plain orders not found at the venue (D63-38 a/b):
    # marker ids queued in this run, and those waiting for their feed.
    broker._direct_notice_ids: set = set()
    broker._direct_deferred_notices: List[Dict[str, Any]] = []
    # Iteration 65 (65.07): the routed-parent projection application.  It
    # exists only when a read-only Execution facts port is injected; no
    # port means no projection, no read and no state change.
    broker._direct_execution_app: Any = None
    broker._direct_execution_app_port: Any = None
    broker._direct_execution_facts_override: Any = None
    broker._direct_execution_facts_overridden = False
    broker._direct_execution_projection_restore: Optional[Dict[str, Any]] = None
    broker._direct_execution_projection_last: Optional[Dict[str, Any]] = None


def _direct_selected(broker) -> bool:
    """Direct mode: the Store chose the SDK direct write path (I62-08)."""
    if broker._is_market_data_only():
        return False
    if broker._managed_runtime_session is not None or broker._service_execution_session is not None:
        return False
    return bool(getattr(broker.store, "direct_write_mode", False))


def _direct_active(broker) -> bool:
    return bool(getattr(broker, "_direct_on", False))


def _direct_owns_stop(broker) -> bool:
    """``stop()`` takes the direct path once direct mode was selected.

    Also after a failed or already finished direct start: the managed
    shutdown path must never run for a direct-mode Broker.
    """
    return broker._direct_active() or bool(getattr(broker, "_direct_attempted", False))


def _direct_stop_requested(broker) -> bool:
    """Whether ``stop()`` began or ``runstop()`` was requested on the owner.

    Iteration 62's latch turns a signal (or a stop-file request once that
    channel exists) into ``cerebro.runstop()``, which only sets the run's
    stop event: the start in progress has to look at it.  The event is
    consulted without any lock; a missing owner or event means "no
    request", which is the pre-66 behavior.
    """
    if getattr(broker, "_direct_stopping", False):
        return True
    owner = getattr(broker, "cerebro", None)
    event = getattr(owner, "_event_stop", None)
    if event is None:
        return False
    try:
        check = getattr(event, "is_set", None)
        return bool(check()) if callable(check) else bool(event)
    except Exception:
        return False


def _direct_start_stop_boundary(broker, boundary: str) -> None:
    """Abort the start when a stop request was latched (B4).

    ``boundary`` is the last side-effect boundary that completed.  Before
    the settlement step nothing has been written to the account, so
    ``stop()`` cleans up locally (``NOT_STARTED``); afterwards the outcome
    depends on whether a settlement confirmation was committed.
    """
    if not broker._direct_stop_requested():
        return
    write = broker._direct_start_write if boundary == "after_settlement_step" else None
    write = write if write in ("committed", "unknown") else None
    broker._direct_start_stop = {
        "boundary": boundary,
        "write": write,
        "marker_id": broker._direct_settle_marker_id if write else None,
    }
    raise DirectStartStopped(boundary)


def _direct_start_write_pending(broker) -> bool:
    """Whether a stop-aborted start must keep the run lock (B4).

    True only when this start was abandoned *by a latched stop request*
    after a settlement confirmation was committed (or left unclear): the
    write may have reached the venue, so the marker and the lock stay and
    ``stop()`` reports ``UNKNOWN``.  Other failed starts keep the pre-66
    behavior (the lock is released; a durable marker, if any, stays).
    """
    start_stop = getattr(broker, "_direct_start_stop", None) or {}
    return start_stop.get("write") in ("committed", "unknown")


def _direct_settle(broker) -> None:
    """Startup settlement step under admission (D62-20/29): read first, then decide.

    An unclear confirmation of today (an earlier run or switch) gets its
    first resolution attempt now, before the Broker reports started, and
    never a second confirmation while its outcome is unclear.  Otherwise
    the SDK step runs; its unclear outcome leaves the marker UNKNOWN and
    starts the resolution loop.
    """
    day = broker._direct_trading_day
    if broker._direct_resolvable_settlement_markers(day):
        resolution = broker._direct_begin_settlement_resolution(day, "restart", schedule=False)
        if resolution is not None and resolution["status"] == "pending":
            payload = broker._direct_settlement_attempt(
                day, broker._direct_settle_call, generation=broker._direct_session_generation
            )
            broker._direct_apply_settlement_attempt(payload)
        return
    outcome = broker._direct_settle_call()
    if outcome is None:
        return
    kind = broker._direct_day_switch_settlement(outcome)
    if kind == "unverified":
        # Nothing was committed, hence nothing sent: blocked for this run.
        if broker._direct_global_block not in _DAY_SWITCH_TERMINAL_BLOCKS:
            broker._direct_global_block = "settlement_unconfirmed"
        _log.warning("direct settlement not confirmed: %s", outcome["error"] or outcome["value"])


def _direct_submit(broker, order: Order) -> Order:
    with broker._direct_lock:
        symbol = broker._direct_symbol(order.data)
        seq = broker._direct_state.sequence.allocate(order.ref)
        meta = {
            "symbol": symbol,
            "local_seq": seq,
            "offset": order.info.get("offset"),
            "position_side": order.info.get("position_side"),
            "valid_intent": order.info.get("valid_intent")
            or {"kind": "unspecified", "value": None},
            "identity": None,
            "marker_id": None,
            "waiting_id": None,
            "calendar_block": None,
            "trade_keys": set(),
        }
        order.addinfo(local_seq=seq)
        if getattr(order, "comminfo", None) is None:
            # BT trade bookkeeping reads the order's commission info on fills.
            order.addcomminfo(broker.getcommissioninfo(order.data))
        broker.orders[order.ref] = order
        broker._direct_meta[order.ref] = meta
        reason = broker._direct_precheck(order, meta, switch_may_wait=True)
        if reason is not None:
            return broker._direct_reject(order, reason)
        route = broker._direct_route(order)
        if route == "wait":
            # D62-30: a trusted closure keeps the order local and durable,
            # also during a pending switch (the queue is held until then).
            return broker._direct_enqueue_waiting(order, meta)
        if broker._direct_day_switch is not None:
            return broker._direct_reject(order, "trading_day_switch_pending")
        if route != "dispatch":
            return broker._direct_reject(order, route)
        return broker._direct_dispatch(order, meta)


def _direct_precheck(
    broker, order: Order, meta: Dict[str, Any], *, switch_may_wait: bool = False
) -> Optional[str]:
    if broker._direct_stopping:
        return "broker_stopping"
    if not broker._direct_writes_enabled:
        return "write_admission_disabled"
    # R-3: a provider trading day other than the reconciled one freezes
    # every new venue write of the route until the new day is re-verified;
    # ``switch_may_wait`` leaves the decision to the route (D62-30 wait).
    switching = broker._direct_day_switch_active()
    if broker._direct_global_block:
        return broker._direct_global_block
    if "*" in broker._direct_blocked:
        return broker._direct_blocked["*"]
    if broker._direct_account_gap_pending():
        # Returns may be missing: no new order until the gap is reconciled.
        return "return_gap_reconcile"
    if switching and not switch_may_wait:
        return "trading_day_switch_pending"
    if broker._direct_restored and broker._direct_strategy is None:
        return "restored_orders_not_taken_over"
    if broker._direct_strategy is None and order.owner is not None:
        broker._direct_strategy = order.owner  # one strategy per directory
    symbol = meta["symbol"]
    if symbol in broker._direct_blocked:
        return broker._direct_blocked[symbol]
    if broker._direct_fill_gaps:
        reason = broker._direct_fill_gap_block(symbol)
        if reason is not None:
            return reason
    denial = broker._direct_permission_denial(symbol)
    if denial is not None:
        return f"trading_permission_denied:{denial}"
    if order.exectype not in (Order.Limit, Order.Market):
        return "order_type_unrepresentable"
    if not _positive_finite(order.size, absolute=True):
        return "order_size_invalid"
    if order.exectype == Order.Limit and not _positive_finite(order.price):
        # e.g. a price computed from a feed line that is not written yet
        # (SimNow 2026-11-06: 0 + 2 ticks); refused here, never sent.
        return "limit_price_invalid"
    if meta["valid_intent"].get("kind") not in ("unspecified", "day"):
        return "order_validity_unrepresentable"
    offset = meta["offset"]
    if offset is None and broker._direct_require_offset:
        return "explicit_offset_required"
    if offset is not None and offset not in OFFSETS:
        return "offset_invalid"
    if broker._is_dual_side_mode() and meta["position_side"] not in ("long", "short"):
        return "position_side_required"
    if offset in _CLOSE_OFFSETS:
        side = "short" if order.isbuy() else "long"
        meta["close_side"] = side
        view = broker._direct_closable(symbol, side, exclude_ref=order.ref)
        available = view[
            {
                "close": "closable",
                "close_today": "closable_today",
                "close_yesterday": "closable_yesterday",
            }[offset]
        ]
        if available is None:
            return "closable_unknown"
        if abs(order.size) > available + 1e-9:
            return "insufficient_closable_position"
    return None


def _direct_route(broker, order: Order) -> str:
    """``dispatch``, ``wait`` (trusted closure, D62-30) or a reject reason."""
    data = order.data
    warming = getattr(data, "historical_warmup_active", None)
    if callable(warming) and warming():
        return "target_feed_warming_up"  # D62-15a: historical bars still replaying
    qualify = _trade_qualification_reader(data)
    if qualify is None:
        # No BtApiFeed trade-qualification contract (e.g. a placeholder
        # data object of a strategy): nothing proves LIVE status or clock
        # quality, now or at a later dispatch, so nothing is sent unchecked.
        return "target_data_unqualified"
    qualification = qualify()
    reasons = tuple(getattr(qualification, "reasons", ()) or ())
    phase = broker._direct_phase(broker._direct_symbol(data))
    if phase is not None and not phase.reason and phase.phase.value in ("closed", "auction"):
        # D62-30 / 5.3c: a real-time feed during a trusted closure creates a
        # durable waiting order; no fresh quote or LIVE status is required
        # now (both are rechecked before the actual dispatch).
        return "wait" if broker.p.waiting_orders else "market_closed"
    if qualification is None:
        return "target_data_unqualified"
    if "FEED_NOT_LIVE" in reasons:
        # D62-15a/15b: target not LIVE
        return broker._direct_note_refusal(order, "target_feed_not_live", reasons)
    if not getattr(qualification, "ok", False):
        # Decision 6: the main cause only; the prefix stays for log consumers.
        code = "target_data_not_tradable:" + main_refusal_reason(reasons)
        return broker._direct_note_refusal(order, code, reasons)
    return "dispatch"


def _direct_note_refusal(broker, order: Order, code: str, reasons: tuple) -> str:
    """Keep every reason of a target-data refusal on the order and in the log."""
    reasons = tuple(str(reason) for reason in reasons)
    order.addinfo(refusal_reasons=reasons)
    throttled_warning(
        _log,
        "direct_order_refused:" + code,
        "direct order refused for %s: %s (all reasons: %s)",
        broker._direct_symbol(order.data),
        code,
        ",".join(reasons) or "-",
        exc_info=False,
    )
    return code


def _direct_reject(broker, order: Order, reason: str) -> Order:
    meta = broker._direct_meta.get(order.ref)
    if meta is not None:
        meta["rejected"] = reason
    message = f"direct mode refused the order: {reason}"
    reasons = order.info.get("refusal_reasons")
    if reasons and (
        reason == "target_feed_not_live" or reason.startswith("target_data_not_tradable:")
    ):
        message += " (all reasons: " + ",".join(reasons) + ")"
    broker._reject_order(order, reason, message)
    return order


def _direct_unclassified_dispatch(broker, order, meta, port, reason):
    """Never convert a possibly committed write into a definite rejection."""
    marker_id = port.last_marker_id
    if marker_id:
        meta["marker_id"] = marker_id
        broker._direct_state.pending.mark(
            marker_id, "UNKNOWN", reason="dispatch_result_unavailable"
        )
    broker._direct_blocked[meta["symbol"]] = "pending_unknown"
    meta["unknown"] = True
    order.addinfo(outcome_unknown=True, error_code=reason)
    order.submit(broker)
    broker.notify(order)
    return order


def _direct_dispatch(broker, order: Order, meta: Dict[str, Any]) -> Order:
    try:
        request = broker._direct_request(order, meta)
    except (TypeError, ValueError, ArithmeticError) as exc:
        # The SDK request DTO refused a field: a local refusal, never an
        # exception into strategy code; nothing was reserved or sent.
        # ``ArithmeticError`` covers ``decimal.InvalidOperation``: a price
        # ``float()`` accepts whose text is no decimal literal (e.g. a
        # one-element numpy array) fails the ``Decimal`` conversion.
        detail = str(exc)[:80] or type(exc).__name__
        return broker._direct_reject(order, f"request_unrepresentable:{detail}")
    routed_key = meta.get("execution_request_key")
    if broker._direct_execution_routing() is not None and routed_key is None:
        # A selected router needs one stable key for every place; without a
        # proven identity this Broker never guesses one and never sends.
        return broker._direct_reject(order, "execution_request_identity_unavailable")
    port = broker._direct_state.pending.bind(local_seq=meta["local_seq"], bt_ref=order.ref)
    summary = {
        "local_seq": meta["local_seq"],
        "bt_ref": order.ref,
        "side": "buy" if order.isbuy() else "sell",
        "size": abs(float(order.size)),
        "price": order.price,
        "offset": meta["offset"],
    }
    dispatch_fence = None
    if routed_key is not None:
        # A selected Execution route can submit without this Direct pending
        # marker. Persist the intent before entering the SDK so an exception
        # or process death cannot erase a possibly dispatched parent.
        try:
            dispatch_fence = _direct_fills_gaps._projection_begin(
                broker,
                "dispatch_unknown",
                meta["symbol"],
                {
                    "request_key": routed_key,
                    "local_seq": meta["local_seq"],
                    "bt_ref": order.ref,
                    "side": summary["side"],
                    "size": str(summary["size"]),
                    "price": None if summary["price"] is None else str(summary["price"]),
                    "offset": summary["offset"],
                },
            )
        except Exception:
            return broker._direct_reject(order, "execution_dispatch_fence_unavailable")
    broker._direct_last_place_at = time.monotonic()  # return-gap quiet period
    try:
        outcome = broker._direct_api.make_order(
            broker._direct_exchange,
            request,
            pre_dispatch_commit=port,
            host_scope=broker._direct_uuid,
            request_summary=summary,
        )
    except Exception as exc:
        code = getattr(exc, "code", None) or getattr(exc, "reason", None) or type(exc).__name__
        if port.last_marker_id is None:
            try:
                candidates = [
                    marker
                    for marker in broker._direct_state.pending.active()
                    if marker.get("operation") == "place"
                    and marker.get("local_seq") == meta["local_seq"]
                ]
            except Exception:
                return _direct_unclassified_dispatch(broker, order, meta, port, str(code))
            if candidates:
                port.last_marker_id = candidates[-1]["marker_id"]
        if port.last_marker_id is not None or routed_key is not None:
            return _direct_unclassified_dispatch(broker, order, meta, port, str(code))
        # For direct writes the SDK's bound pre-dispatch port is required to
        # commit before any provider write. No commit means no dispatch.
        return broker._direct_reject(order, f"direct_write_refused:{code}")
    if routed_key is not None:
        from bt_api_py.direct_write import DirectWriteOutcome
        from bt_api_py.execution_routing import ExecutionRoutingOutcome, ExecutionRoutingResult

        if type(outcome) not in (DirectWriteOutcome, ExecutionRoutingResult):
            return _direct_unclassified_dispatch(
                broker, order, meta, port, "invalid_dispatch_result"
            )
        try:
            routed = broker._direct_routed_place_outcome(order, meta, outcome)
        except Exception as exc:
            return _direct_unclassified_dispatch(broker, order, meta, port, type(exc).__name__)
        if routed is not None:
            if outcome.outcome is ExecutionRoutingOutcome.EXECUTION_UNKNOWN:
                broker._direct_blocked[meta["symbol"]] = "pending_unknown"
            else:
                try:
                    _direct_fills_gaps._projection_end(broker, dispatch_fence)
                except Exception as exc:
                    return _direct_unclassified_dispatch(
                        broker, order, meta, port, type(exc).__name__
                    )
            return routed
    try:
        marker_id = outcome.marker_id
        identity = outcome.identity
        sent = outcome.sent
        error_code = outcome.error_code
        fields = dict(identity.fields) if identity is not None else {}
        keys = identity_keys(fields, identity.client_order_id) if identity is not None else []
    except Exception as exc:
        return _direct_unclassified_dispatch(broker, order, meta, port, type(exc).__name__)
    if (port.last_marker_id is not None and marker_id != port.last_marker_id) or (
        sent is True and not marker_id
    ):
        return _direct_unclassified_dispatch(
            broker, order, meta, port, "dispatch_identity_unverified"
        )
    meta["marker_id"] = marker_id
    meta["identity"] = identity
    if identity is not None:
        broker._direct_index_order(keys, order.ref, fields.get("trading_day"))
        if fields.get("exchange_id"):
            broker._direct_symbol_venue.setdefault(meta["symbol"], str(fields["exchange_id"]))
    if dispatch_fence is not None and (marker_id is not None or sent is False):
        try:
            _direct_fills_gaps._projection_end(broker, dispatch_fence)
        except Exception as exc:
            return _direct_unclassified_dispatch(broker, order, meta, port, type(exc).__name__)
    if sent is True:
        broker._direct_mark(meta, "DISPATCHED")
        order.submit(broker)
        broker.notify(order)
        return order
    if sent is False:
        broker._direct_mark(
            meta,
            "TERMINAL",
            final_status="not_sent",
            resolution_evidence=str(error_code or "not_sent"),
        )
        return broker._direct_reject(order, f"not_sent:{error_code}")
    # Unknown send outcome: keep the marker DISPATCHED (to be verified by
    # identity-matched returns or at restart) and block the instrument.
    broker._direct_mark(meta, "DISPATCHED", send_outcome="unknown", error=str(error_code))
    broker._direct_blocked[meta["symbol"]] = "pending_unknown"
    meta["unknown"] = True
    order.addinfo(outcome_unknown=True)
    order.submit(broker)
    broker.notify(order)
    return order


def _direct_request(broker, order: Order, meta: Dict[str, Any]):
    from bt_api_py._contracts.models import OrderRequest, OrderType, Side

    is_limit = order.exectype == Order.Limit
    price = Decimal(str(order.price)) if is_limit and order.price is not None else None
    dual = broker._is_dual_side_mode()
    # Iteration 65: a routing-selected Store needs the stable request key
    # and the Gateway account scope on the exact request the SDK builds its
    # intent from. Without a selection both keep their existing values.
    identity = broker._direct_execution_intent_identity(meta)
    routed_key, account_scope = ("", "direct") if identity is None else identity
    if routed_key:
        meta["execution_request_key"] = routed_key
    return OrderRequest(
        symbol=meta["symbol"],
        side=Side.BUY if order.isbuy() else Side.SELL,
        order_type=OrderType.LIMIT if is_limit else OrderType.MARKET,
        quantity=Decimal(str(abs(float(order.size)))),
        account_id=account_scope,
        client_order_id=f"bt{(broker._direct_uuid or '').replace('-', '')[:12]}s{meta['local_seq']}",
        price=price,
        # unspecified / DAY validity is the venue's trading-day order;
        # other validities were refused in the precheck (D62-31/33).
        time_in_force="GFD" if broker._direct_require_offset else "GTC",
        offset=meta["offset"],
        position_side=meta["position_side"] if dual else None,
        position_mode="dual_side" if dual else None,
        exchange_id=(
            broker._direct_symbol_venue.get(meta["symbol"])
            if broker._direct_require_offset
            else None
        ),
        quantity_unit=broker._direct_quantity_unit(meta["symbol"]),
        idempotency_key=routed_key,
    )


def _direct_seed_configured_venues(broker) -> None:
    """Start from the venues the host configured for its instruments.

    CTP orders carry an explicit ``ExchangeID``. A venue configured in the
    Store's ``contract_metadata`` (``instrument_key`` or ``exchange``) is
    used until the venue itself reports one (account position facts
    overwrite it; order identities and trades only fill a missing venue,
    since their exchange id echoes the request), so an order never waits for the provider's
    instrument-catalog lookup: on SimNow (2026-11-06) the full catalog
    query outlasted its order-path budget and a restored waiting order was
    refused ``ctp_direct_exchange_id_required``. A wrong configured venue
    is rejected by the venue, not trusted for anything else.
    """
    if not broker._direct_require_offset:
        return  # only CTP-style routes send an exchange id
    metadata = getattr(broker.store, "contract_metadata", None) or {}
    for symbol, entry in dict(metadata).items():
        if not isinstance(entry, Mapping):
            continue
        key = entry.get("instrument_key")
        venue = getattr(key, "venue", None) if key is not None else None
        venue = venue or entry.get("exchange_id") or entry.get("exchange")
        if isinstance(venue, str) and venue.strip():
            broker._direct_symbol_venue.setdefault(str(symbol), venue.strip().upper())


def _direct_quantity_unit(broker, symbol: str) -> str:
    """Order quantity unit of ``symbol`` (``contract_metadata`` ``quantity_unit``).

    CTP lots and spot/USD-M base quantities use ``base``; OKX SWAP orders
    are contract counts and must be configured as ``contracts``.
    """
    metadata = getattr(broker.store, "contract_metadata", None) or {}
    row = metadata.get(symbol) if isinstance(metadata, dict) else None
    unit = row.get("quantity_unit") if isinstance(row, dict) else None
    return str(unit) if unit in ("base", "contracts", "lots", "native") else "base"


def _direct_mark(broker, meta: Dict[str, Any], status: str, **facts: Any) -> None:
    marker = meta.get("marker_id")
    if marker:
        clean = {key: value for key, value in facts.items() if value is not None}
        broker._direct_state.pending.mark(marker, status, **clean)


def _direct_cancel(broker, order: Order) -> Order:
    with broker._direct_lock:
        order = broker.orders.get(order.ref, order)
        meta = broker._direct_meta.get(order.ref)
        if meta is None or not order.alive():
            return order
        if meta.get("waiting_id"):
            if broker._direct_state.waiting.transition(
                meta["waiting_id"], "WAITING", "CANCELLED", reason="strategy_cancel"
            ):
                order.cancel()
                broker.notify(order)
            return order
        if meta.get("execution_routed"):
            # Only a parent the router actually recorded is cancelled by
            # key; an unmatched order went to the venue and keeps its own
            # identity cancel below.
            return broker._direct_cancel_routed(order, meta)
        if meta.get("identity") is None or meta.get("cancel_requested"):
            return order
        refusal = broker._direct_cancel_refusal(meta)
        if refusal is not None:
            order.addinfo(cancel_error=refusal)
            _log.warning("direct cancel of %s refused: %s", order.ref, refusal)
            return order
        port = broker._direct_state.pending.bind(bt_ref=order.ref)
        try:
            outcome = broker._direct_api.cancel_order(
                broker._direct_exchange,
                meta["symbol"],
                pre_dispatch_commit=port,
                target_identity=broker._direct_cancel_identity(meta),
                host_scope=broker._direct_uuid,
            )
        except Exception as exc:
            _log.warning("direct cancel refused for %s: %s", order.ref, type(exc).__name__)
            return order
        meta["cancel_requested"] = outcome.sent is not False
        if outcome.marker_id:
            if outcome.sent is False:
                broker._direct_state.pending.mark(
                    outcome.marker_id, "TERMINAL", final_status="not_sent"
                )
            else:
                broker._direct_state.pending.mark(
                    outcome.marker_id,
                    "DISPATCHED",
                    **({"send_outcome": "unknown"} if outcome.sent is None else {}),
                )
            meta.setdefault("cancel_markers", []).append(outcome.marker_id)
        return order


def _direct_cancel_routed(broker, order: Order, meta: Dict[str, Any]) -> Order:
    """Cancel a routed parent by its own stable request key.

    There is no venue order and no native identity behind a routed parent,
    so this uses the SDK's key-based cancel entry point instead of the
    direct venue cancel. ``DIRECT_PATH`` means the router holds no parent
    for this key: a blind venue cancel would target another order, so it is
    a finite local refusal. The SDK never resends an operation id, so a
    repeated strategy cancel replays the stored outcome.
    """
    selection = broker._direct_execution_routing()
    if selection is None:
        order.addinfo(cancel_error="execution_routing_unavailable")
        return order
    from bt_api_py.execution_routing import (
        ExecutionCancelTarget,
        ExecutionRoutingOutcome,
        ExecutionRoutingResult,
    )

    key = meta["execution_request_key"]
    run_id = getattr(getattr(selection.route, "scope", None), "run_id", None)
    if type(run_id) is not str or not run_id:
        order.addinfo(cancel_error="execution_cancel_identity_unavailable")
        return order
    try:
        result = selection.router.cancel_target(
            ExecutionCancelTarget(request_key=key, run_id=run_id)
        )
    except Exception as exc:
        code = getattr(exc, "code", None) or type(exc).__name__
        order.addinfo(cancel_error="execution_cancel_refused:" + str(code))
        _log.warning("routed cancel of %s refused: %s", order.ref, code)
        return order
    if type(result) is not ExecutionRoutingResult:
        order.addinfo(cancel_error="execution_cancel_reply_invalid")
        return order
    meta["execution_cancel"] = {
        "outcome": result.outcome.value,
        "code": result.code,
        "request_id": result.request_id,
        "request_sha256": result.request_sha256,
        "parent_ref": result.parent_ref,
        "request_key": key,
    }
    order.addinfo(
        execution_cancel_outcome=result.outcome.value,
        execution_cancel_code=result.code,
    )
    if result.outcome is ExecutionRoutingOutcome.DIRECT_PATH:
        order.addinfo(cancel_error="execution_parent_not_recorded")
        return order
    if result.outcome is ExecutionRoutingOutcome.EXECUTION_CANCEL_ACCEPTED:
        meta["cancel_requested"] = True
        return order
    if result.outcome is ExecutionRoutingOutcome.EXECUTION_UNKNOWN:
        # Keep the order Submitted with the finite reason; the stored
        # operation id proves the cancel was not resent.
        order.addinfo(
            cancel_error=result.code or "EXECUTION_UNKNOWN",
            execution_cancel_unknown=True,
        )
        return order
    if result.outcome is ExecutionRoutingOutcome.EXECUTION_UNAVAILABLE:
        order.addinfo(cancel_error=result.code or "EXECUTION_CANCEL_UNAVAILABLE")
        return order
    order.addinfo(cancel_error=result.code or "EXECUTION_CANCEL_REJECTED")
    return order


def _direct_cancel_refusal(broker, meta: Dict[str, Any]) -> Optional[str]:
    """Why a venue cancel of this order takes no automatic write (R-3), else ``None``.

    CTP session and venue order ids are unique within one trading day
    only and may be reused on a later day's session.  An unresolved order
    of a previous day (``day_unknown``, after a switch was applied) is
    refused; so is, while a switch is pending, an order whose identity's
    trading day is not the provider session's current one (unreadable
    days prove nothing either).  Same-day orders and routes without venue
    offsets (no switch state) are unaffected.
    """
    if meta.get("day_unknown"):
        return "previous_day_pending_unknown"
    if not broker._direct_require_offset or not broker._direct_day_switch_active():
        return None
    identity = meta.get("identity")
    own_day = dict(identity.fields).get("trading_day") if identity is not None else None
    try:
        _generation, provider_day = broker._direct_session_probe()
    except Exception:
        provider_day = None
    own_day = None if own_day is None else str(own_day)
    if provider_day is None or not _valid_trading_day(own_day):
        return "trading_day_switch_pending"
    if own_day != provider_day:
        return "previous_day_pending_unknown"
    return None


def _direct_cancel_identity(broker, meta: Dict[str, Any]):
    identity = meta["identity"]
    learned = meta.get("learned_fields") or {}
    if not learned:
        return identity
    from bt_api_base.direct_write_protocol import NativeOrderIdentity

    fields = dict(identity.fields)
    fields.update({key: value for key, value in learned.items() if value})
    return NativeOrderIdentity(
        exchange_name=identity.exchange_name,
        client_order_id=identity.client_order_id,
        fields=fields,
        session_generation=identity.session_generation,
    )


def _direct_next(broker) -> None:
    with broker._direct_lock:
        if broker._direct_awaiting_bar:
            broker._direct_build_awaiting()
        if broker._direct_deferred_restore:
            # Every feed of this run has started: a working order of ours
            # without a feed cannot be managed here.
            for marker, event in broker._direct_deferred_restore:
                broker._direct_blocked[event.symbol] = "restored_order_without_data"
            broker._direct_deferred_restore = []
        broker._direct_drain_events()
        broker._direct_consume_facts()
        broker._direct_dispatch_waiting()
        # Iteration 65: bounded owner-thread projection of routed parents
        # (no facts port or no routed live parent means no read at all).
        broker._direct_execution_projection_poll()


def _direct_drain_events(broker) -> None:
    try:
        items = broker._direct_api.poll_direct_execution_events(
            broker._direct_exchange, int(broker.p.direct_max_events)
        )
    except Exception as exc:
        _log.warning("direct event poll failed: %s", type(exc).__name__)
        items = ()
    for item in items:
        try:
            broker._direct_process_event(item.event)
        except Exception:
            _log.exception("direct event projection failed")
    if broker._direct_trade_buffer:
        # The poll's order returns may have taught the venue order id of a
        # held fill: re-match first, then release what is past its window.
        broker._direct_expire_buffered_trades()
    if not broker._direct_stopping:
        broker._direct_check_return_gap()
        if broker._direct_fill_gaps or broker._direct_return_gap is not None:
            broker._direct_check_fill_gaps()


def _direct_event_keys(broker, event: Any) -> tuple:
    """``(fields, keys)`` of a return: identity keys plus its venue order id."""
    identity = event.identity
    fields = dict(identity.fields)
    keys = identity_keys(fields, identity.client_order_id)
    if event.exchange_order_id and fields.get("exchange_id"):
        keys.append(("x", str(fields["exchange_id"]), str(event.exchange_order_id)))
    return fields, keys


def _direct_day_keys(broker, keys: List[tuple], day: Any) -> List[tuple]:
    """Index entries binding the day-scoped ``keys`` to trading day ``day`` (R-3).

    On routes with explicit offsets (CTP) the session triple and
    ``ExchangeID``/``OrderSysID`` restart every trading day: the entry
    ``("d", day, *key)`` keeps own orders of different days with reused
    ids apart.  Client order ids, unknown days and routes without offsets
    (OKX/Binance) have none; they use the plain key only.
    """
    if not broker._direct_require_offset or not day:
        return []
    return [("d", str(day)) + key for key in keys if key[0] != "c"]


def _direct_index_order(
    broker, keys: List[tuple], ref: int, day: Any, *, replace: bool = True
) -> None:
    """Index ``ref`` under ``keys`` and their day-bound entries (same write mode)."""
    for key in list(keys) + broker._direct_day_keys(keys, day):
        if replace:
            broker._direct_index[key] = ref
        else:
            broker._direct_index.setdefault(key, ref)


def _direct_order_day(broker, ref: Optional[int]) -> Optional[str]:
    """Trading day of an own order's native identity, if known."""
    meta = broker._direct_meta.get(ref) if ref is not None else None
    identity = meta.get("identity") if meta is not None else None
    day = dict(identity.fields).get("trading_day") if identity is not None else None
    return str(day) if day else None


def _direct_order_for_event(broker, event: Any) -> Optional[Order]:
    if event.identity is None:
        return None
    fields, keys = broker._direct_event_keys(event)
    # R-3: a return of a known trading day resolves to the own order of
    # that day; the plain keys below never bind a known other day.
    for key in broker._direct_day_keys(keys, fields.get("trading_day")):
        ref = broker._direct_index.get(key)
        if ref is not None:
            return broker.orders.get(ref)
    for key in keys:
        ref = broker._direct_index.get(key)
        if ref is not None and broker._direct_same_trading_day(ref, key, fields):
            return broker.orders.get(ref)
    return None


def _direct_note_other_day_return(broker, event: Any) -> None:
    """R-3: a day-scoped return that names only an own order of another day.

    The venue reused the ids on a new day, so it is not booked there.
    Like any return without an own order of its day it stays unmatched
    (a fill is first held for ``direct_trade_match_window`` in case its
    order return follows), but it is never silent: it is counted under
    ``other_day_returns`` in the reconcile report and logged.
    """
    if not broker._direct_require_offset or event.identity is None:
        return
    fields, keys = broker._direct_event_keys(event)
    day = fields.get("trading_day")
    if not day:
        return
    for key in keys:
        ref = broker._direct_index.get(key) if key[0] != "c" else None
        own_day = broker._direct_order_day(ref)
        if own_day is not None and own_day != str(day):
            break
    else:
        return
    entry = broker._direct_report.setdefault("other_day_returns", {"count": 0, "last": None})
    entry["count"] += 1
    entry["last"] = {
        "kind": event.kind.value,
        "symbol": event.symbol,
        "exchange_order_id": event.exchange_order_id,
        "trade_id": getattr(event, "trade_id", None),
        "trading_day": str(day),
        "order_trading_day": own_day,
        "order_local_seq": (broker._direct_meta.get(ref) or {}).get("local_seq"),
    }
    throttled_warning(
        _log,
        "direct_other_day_return",
        "direct %s return of trading day %s names only an own order of %s "
        "(ids reused by the venue): not booked",
        event.kind.value,
        day,
        own_day,
        exc_info=False,
    )


def _direct_same_trading_day(broker, ref: int, key: tuple, fields: Dict[str, Any]) -> bool:
    """A day-scoped key matches only an order of the same trading day (R-3).

    CTP ``FrontID``/``SessionID``/``OrderRef`` and ``ExchangeID``/
    ``OrderSysID`` are unique within one trading day only; a return of a
    later day carrying a reused value is another order.  Client order ids
    (``c`` keys) are not day-scoped.  Unknown days keep the match.  Routes
    without venue offsets (OKX/Binance GTC orders span UTC days) never
    bind a match to the day.
    """
    if key[0] == "c" or not broker._direct_require_offset:
        return True
    event_day = fields.get("trading_day")
    meta = broker._direct_meta.get(ref)
    identity = meta.get("identity") if meta is not None else None
    own_day = dict(identity.fields).get("trading_day") if identity is not None else None
    return not (event_day and own_day and str(event_day) != str(own_day))


def _direct_process_event(broker, event: Any) -> None:
    order = broker._direct_order_for_event(event)
    if order is None:
        if event.kind.value == "trade":
            # Possibly ahead of its order return: re-matched for a short
            # window, then not ours (decision 8).
            broker._direct_buffer_trade(event)
            return
        broker._direct_note_other_day_return(event)
        return  # another client's order: visible to audits, never adopted
    broker._direct_process_matched(order, event)


def _direct_finish(broker, order: Order, meta: Dict[str, Any], final: str) -> None:
    order.cancel()
    broker.notify(order)
    broker._direct_mark(meta, "TERMINAL", final_status=final)
    for marker in meta.pop("cancel_markers", []):
        broker._direct_state.pending.mark(marker, "TERMINAL", final_status="order_cancelled")


def _direct_resolve_unknown(broker, meta: Dict[str, Any], status: Optional[str]) -> None:
    if not meta.get("unknown") or status is None:
        return
    meta["unknown"] = False
    symbol = meta["symbol"]
    if broker._direct_blocked.get(symbol) == "pending_unknown" and not any(
        other.get("unknown") and other.get("symbol") == symbol
        for other in broker._direct_meta.values()
    ):
        broker._direct_blocked.pop(symbol, None)


def _direct_start_facts_poller(broker) -> None:
    if broker._direct_facts_thread is not None:
        return
    broker._direct_facts_stop.clear()
    thread = threading.Thread(target=broker._direct_facts_loop, name="bt-direct-facts", daemon=True)
    broker._direct_facts_thread = thread
    thread.start()


def _direct_facts_loop(broker) -> None:
    funds_every = max(float(broker.p.direct_funds_refresh_interval or 0.0), 0.0)
    audit_every = max(float(broker.p.direct_position_audit_interval or 0.0), 0.0)
    while not broker._direct_facts_stop.wait(1.0):
        if broker._direct_day_switch_request is not None:
            # R-3: the switch verification replaces funds/audit reads (one
            # query stream per session) until the switch is applied.
            try:
                broker._direct_day_switch_poll()
            except Exception as exc:
                broker._direct_refresh_counts["failed"] += 1
                _log.warning("direct day-switch reads failed: %s", type(exc).__name__)
            continue
        if broker._direct_gap_request is not None:
            # Return gap: its complete observation replaces funds/audit
            # reads (an audit now would see the missed fills) until applied.
            try:
                broker._direct_return_gap_poll()
            except Exception as exc:
                broker._direct_refresh_counts["failed"] += 1
                _log.warning("direct return-gap reads failed: %s", type(exc).__name__)
            continue
        if broker._direct_settlement_request is not None:
            # D62-29: a due resolution attempt of an unclear settlement
            # confirmation replaces this round's funds/audit reads.
            try:
                if broker._direct_settlement_poll():
                    continue
            except Exception as exc:
                broker._direct_refresh_counts["failed"] += 1
                _log.warning("direct settlement resolution failed: %s", type(exc).__name__)
                continue
        now = time.monotonic()
        want_audit = bool(audit_every) and now - broker._direct_last_audit >= audit_every
        want_funds = bool(funds_every) and now - broker._direct_last_funds >= funds_every
        if not (want_audit or want_funds):
            continue
        try:
            if want_audit:
                facts = broker._direct_read_facts()
                broker._direct_last_audit = broker._direct_last_funds = time.monotonic()
                broker._direct_refresh_counts["audit"] += 1
                broker._direct_facts_results.append(("audit", facts))
            else:
                facts = broker._direct_read_facts(positions=False, active_orders=False)
                broker._direct_last_funds = time.monotonic()
                broker._direct_refresh_counts["funds"] += 1
                broker._direct_facts_results.append(("funds", facts))
        except Exception as exc:
            broker._direct_refresh_counts["failed"] += 1
            broker._direct_last_funds = time.monotonic()
            _log.warning("direct facts refresh failed: %s", type(exc).__name__)


def _direct_consume_facts(broker) -> None:
    while broker._direct_facts_results:
        kind, facts = broker._direct_facts_results.popleft()
        if kind == "day_switch":
            broker._direct_apply_day_switch(facts)
            continue
        if kind == "settlement_resolution":
            broker._direct_apply_settlement_attempt(facts)
            continue
        if kind == "return_gap":
            broker._direct_apply_return_gap(facts)
            continue
        broker._direct_apply_balance(facts.balance)
        if broker._direct_require_offset:
            broker._direct_note_trading_day(facts.trading_day, kind)
            if broker._direct_day_switch is not None:
                continue  # R-3: the switch reconciliation replaces this audit
        if broker._direct_return_gap is not None:
            continue  # read before the gap was reconciled: its fills may be missing
        if kind == "audit" and facts.positions is not None and facts.active_orders is not None:
            broker._direct_audit(facts)


def _direct_audit(broker, facts: Any) -> None:
    if (
        not broker._direct_require_offset
        and facts.trading_day
        and facts.trading_day != broker._direct_trading_day
    ):
        # Routes without venue offsets (OKX/Binance: the UTC date; GTC
        # orders span days) only adopt the new day; R-3 is CTP-style only.
        broker._direct_roll_trading_day(facts.trading_day)
    busy = {
        meta["symbol"]
        for ref, meta in broker._direct_meta.items()
        if ref in broker.orders and broker.orders[ref].alive() and meta.get("identity") is not None
    }
    remote: Dict[str, Dict[str, Any]] = {}
    for fact in facts.positions:
        fact = _leg_fact(fact)
        if fact is not None:
            remote.setdefault(fact.symbol, {})[fact.side] = fact
    broker._direct_foreign_orders = [
        event for event in facts.active_orders if broker._direct_order_for_event(event) is None
    ]
    for symbol in sorted(set(broker.long_positions) | set(broker.short_positions)):
        if symbol in busy:
            continue  # in-flight orders make the comparison racy
        split = broker._direct_split_of(symbol)
        for side in ("long", "short"):
            leg = (
                broker.long_positions[symbol] if side == "long" else broker.short_positions[symbol]
            )
            fact = remote.get(symbol, {}).get(side)
            venue_total = fact.total if fact is not None else 0.0
            if abs(venue_total - abs(leg.size)) > 1e-9:
                broker._direct_blocked[symbol] = "position_audit_mismatch"
                _log.warning("direct position audit mismatch on %s %s", symbol, side)
            elif fact is not None:
                split["today"][side] = fact.today
                split["yesterday"][side] = fact.yesterday


def _direct_roll_trading_day(broker, trading_day: str) -> None:
    """R-3 (minimal): on a new trading day today's positions become history."""
    broker._direct_trading_day = trading_day
    for symbol in set(broker.long_positions) | set(broker.short_positions):
        split = broker._direct_split_of(symbol)
        for side in ("long", "short"):
            leg = (
                broker.long_positions[symbol] if side == "long" else broker.short_positions[symbol]
            )
            split["today"][side] = 0.0
            split["yesterday"][side] = abs(leg.size)
    broker._direct_write_snapshot()


# Stateless Direct helpers retain their existing import and monkeypatch surface.
_REFUSAL_REASON_PRIORITY = _direct_helpers._REFUSAL_REASON_PRIORITY
_calendar_instant_text = _direct_helpers._calendar_instant_text
_calendar_ref = _direct_helpers._calendar_ref
_exact_execution = _direct_helpers._exact_execution
_exact_leg_update = _direct_helpers._exact_leg_update
_finite_calendar_code = _direct_helpers._finite_calendar_code
_leg_fact = _direct_helpers._leg_fact
_monotonic = _direct_helpers._monotonic
_num = _direct_helpers._num
_parse_utc = _direct_helpers._parse_utc
_positive_finite = _direct_helpers._positive_finite
_published_calendar_ref = _direct_helpers._published_calendar_ref
_qty_sum = _direct_helpers._qty_sum
_qty_tol = _direct_helpers._qty_tol
_settlement_class = _direct_helpers._settlement_class
_snapshot_position_side = _direct_helpers._snapshot_position_side
_snapshot_qty = _direct_helpers._snapshot_qty
_strong_identity = _direct_helpers._strong_identity
_target_calendar_ref = _direct_helpers._target_calendar_ref
_trade_qualification_reader = _direct_helpers._trade_qualification_reader
_trading_day_date = _direct_helpers._trading_day_date
_utc_now = _direct_helpers._utc_now
_utc_text = _direct_helpers._utc_text
_valid_trading_day = _direct_helpers._valid_trading_day
capture_valid_intent = _direct_helpers.capture_valid_intent
identity_keys = _direct_helpers.identity_keys
main_refusal_reason = _direct_helpers.main_refusal_reason

# Waiting-order workflows retain their existing function objects.
_direct_adopt_waiting = _direct_waiting._direct_adopt_waiting
_direct_build_awaiting = _direct_waiting._direct_build_awaiting
_direct_build_waiting_order = _direct_waiting._direct_build_waiting_order
_direct_data_started = _direct_waiting._direct_data_started
_direct_dispatch_waiting = _direct_waiting._direct_dispatch_waiting
_direct_dispatch_waiting_order = _direct_waiting._direct_dispatch_waiting_order
_direct_enqueue_waiting = _direct_waiting._direct_enqueue_waiting
_direct_hand_over = _direct_waiting._direct_hand_over
_direct_pause_waiting = _direct_waiting._direct_pause_waiting
_direct_restore_waiting = _direct_waiting._direct_restore_waiting
_direct_waiting_calendar_block = _direct_waiting._direct_waiting_calendar_block
_direct_waiting_calendar_disposition = _direct_waiting._direct_waiting_calendar_disposition
_direct_waiting_notices = _direct_waiting._direct_waiting_notices

# Startup/recovery helpers retain their existing call surface.
_direct_account_reference = _direct_recovery._direct_account_reference
_direct_apply_balance = _direct_recovery._direct_apply_balance
_direct_catalog_counters = _direct_recovery._direct_catalog_counters
_direct_closable = _direct_recovery._direct_closable
_direct_getposition = _direct_recovery._direct_getposition
_direct_load_local = _direct_recovery._direct_load_local
_direct_read_facts = _direct_recovery._direct_read_facts
_direct_read_startup_facts = _direct_recovery._direct_read_startup_facts
_direct_reconcile = _direct_recovery._direct_reconcile
_direct_require_flat_account = _direct_recovery._direct_require_flat_account
_direct_resolve_exchange = _direct_recovery._direct_resolve_exchange
_direct_split_of = _direct_recovery._direct_split_of
_direct_start = _direct_recovery._direct_start
_direct_symbol = _direct_recovery._direct_symbol
_direct_sync_net = _direct_recovery._direct_sync_net
_direct_tag_order = _direct_recovery._direct_tag_order
direct_writes_blocked = _direct_recovery.direct_writes_blocked
get_closable = _direct_recovery.get_closable
get_direct_reconcile_report = _direct_recovery.get_direct_reconcile_report
get_direct_refresh_counts = _direct_recovery.get_direct_refresh_counts
get_restored_orders = _direct_recovery.get_restored_orders
take_over_restored_orders = _direct_recovery.take_over_restored_orders

# Stop and restored-order workflows retain their existing call surface.
_direct_data_for_symbol = _stop_workflow._direct_data_for_symbol
_direct_finish_handoff = _stop_workflow._direct_finish_handoff
_direct_poller_settle = _stop_workflow._direct_poller_settle
_direct_record_poller_outcome = _stop_workflow._direct_record_poller_outcome
_direct_release_lock = _stop_workflow._direct_release_lock
_direct_restore_order = _stop_workflow._direct_restore_order
_direct_stop = _stop_workflow._direct_stop
_direct_stop_after_failed_start = _stop_workflow._direct_stop_after_failed_start
_direct_stop_poller_write = _stop_workflow._direct_stop_poller_write

# Execution parent projection adapters preserve their original call surface.
_direct_apply_routed_place = _direct_execution_projection._direct_apply_routed_place
_direct_execution_application = _direct_execution_projection._direct_execution_application
_direct_execution_facts_port = _direct_execution_projection._direct_execution_facts_port
_direct_execution_intent_identity = _direct_execution_projection._direct_execution_intent_identity
_direct_execution_projection_poll = _direct_execution_projection._direct_execution_projection_poll
_direct_execution_registry = _direct_execution_projection._direct_execution_registry
_direct_execution_routing = _direct_execution_projection._direct_execution_routing
_direct_execution_run_id = _direct_execution_projection._direct_execution_run_id
_direct_projected_delta = _direct_execution_projection._direct_projected_delta
_direct_projected_fact = _direct_execution_projection._direct_projected_fact
_direct_projected_notification = _direct_execution_projection._direct_projected_notification
_direct_routed_place_outcome = _direct_execution_projection._direct_routed_place_outcome
execution_projection_metadata = _direct_execution_projection.execution_projection_metadata
execution_projection_snapshot = _direct_execution_projection.execution_projection_snapshot
get_execution_projection_status = _direct_execution_projection.get_execution_projection_status
restore_execution_projection = _direct_execution_projection.restore_execution_projection
set_direct_execution_facts_port = _direct_execution_projection.set_direct_execution_facts_port

# Settlement and unknown-marker helpers preserve their original call surface.
_direct_apply_settlement_attempt = _direct_settlement._direct_apply_settlement_attempt
_direct_begin_settlement_resolution = _direct_settlement._direct_begin_settlement_resolution
_direct_build_notice = _direct_settlement._direct_build_notice
_direct_close_settlement_marker = _direct_settlement._direct_close_settlement_marker
_direct_end_settlement_resolution = _direct_settlement._direct_end_settlement_resolution
_direct_note_not_found = _direct_settlement._direct_note_not_found
_direct_note_settlement_write = _direct_settlement._direct_note_settlement_write
_direct_notice_summary = _direct_settlement._direct_notice_summary
_direct_queue_not_found_notices = _direct_settlement._direct_queue_not_found_notices
_direct_queue_notice = _direct_settlement._direct_queue_notice
_direct_record_takeover = _direct_settlement._direct_record_takeover
_direct_resolvable_settlement_markers = _direct_settlement._direct_resolvable_settlement_markers
_direct_resolve_unknown_marker = _direct_settlement._direct_resolve_unknown_marker
_direct_schedule_settlement_attempt = _direct_settlement._direct_schedule_settlement_attempt
_direct_settle_call = _direct_settlement._direct_settle_call
_direct_settle_marker_without_order = _direct_settlement._direct_settle_marker_without_order
_direct_settlement_attempt = _direct_settlement._direct_settlement_attempt
_direct_settlement_poll = _direct_settlement._direct_settlement_poll
_direct_settlement_resolvable = _direct_settlement._direct_settlement_resolvable

# Calendar and permission projections preserve their existing call surface.
_direct_calendar_aggregate = _direct_calendar_permissions._direct_calendar_aggregate
_direct_calendar_check = _direct_calendar_permissions._direct_calendar_check
_direct_calendar_feed_row = _direct_calendar_permissions._direct_calendar_feed_row
_direct_feed_binding = _direct_calendar_permissions._direct_feed_binding
_direct_feed_calendar_ref = _direct_calendar_permissions._direct_feed_calendar_ref
_direct_instrument_status_scope = _direct_calendar_permissions._direct_instrument_status_scope
_direct_note_instrument_status = _direct_calendar_permissions._direct_note_instrument_status
_direct_permission_denial = _direct_calendar_permissions._direct_permission_denial
_direct_permission_report = _direct_calendar_permissions._direct_permission_report
_direct_permissions_current = _direct_calendar_permissions._direct_permissions_current
_direct_phase = _direct_calendar_permissions._direct_phase
_direct_read_permissions = _direct_calendar_permissions._direct_read_permissions
_direct_refresh_feed_calendars = _direct_calendar_permissions._direct_refresh_feed_calendars
_direct_symbol_calendar_ref = _direct_calendar_permissions._direct_symbol_calendar_ref
_direct_trading_calendar_report = _direct_calendar_permissions._direct_trading_calendar_report
_direct_waiting_instrument_status = _direct_calendar_permissions._direct_waiting_instrument_status

# Fill/gap and day-scoped projections preserve their existing call surface.
_direct_applied_set = _direct_fills_gaps._direct_applied_set
_direct_apply_trade = _direct_fills_gaps._direct_apply_trade
_direct_apply_trade_to_legs = _direct_fills_gaps._direct_apply_trade_to_legs
_direct_buffer_trade = _direct_fills_gaps._direct_buffer_trade
_direct_check_fill_gaps = _direct_fills_gaps._direct_check_fill_gaps
_direct_day_bound_event = _direct_fills_gaps._direct_day_bound_event
_direct_day_switch_active = _direct_fills_gaps._direct_day_switch_active
_direct_day_switch_markers = _direct_fills_gaps._direct_day_switch_markers
_direct_day_switch_positions = _direct_fills_gaps._direct_day_switch_positions
_direct_day_switch_trades = _direct_fills_gaps._direct_day_switch_trades
_direct_expire_buffered_trades = _direct_fills_gaps._direct_expire_buffered_trades
_direct_fill_gap_block = _direct_fills_gaps._direct_fill_gap_block
_direct_fill_gap_stats = _direct_fills_gaps._direct_fill_gap_stats
_direct_fill_gaps_after_read = _direct_fills_gaps._direct_fill_gaps_after_read
_direct_fill_progress = _direct_fills_gaps._direct_fill_progress
_direct_is_applied_truncated = _direct_fills_gaps._direct_is_applied_truncated
_direct_mark_fill_gap = _direct_fills_gaps._direct_mark_fill_gap
_direct_open_restart_fill_gap = _direct_fills_gaps._direct_open_restart_fill_gap
_direct_process_matched = _direct_fills_gaps._direct_process_matched
_direct_publish_fill_gap = _direct_fills_gaps._direct_publish_fill_gap
_direct_remember_trade = _direct_fills_gaps._direct_remember_trade
_direct_retry_buffered_trades = _direct_fills_gaps._direct_retry_buffered_trades
_direct_session_probe = _direct_fills_gaps._direct_session_probe
_direct_switch_terminal = _direct_fills_gaps._direct_switch_terminal
_direct_trade_buffer_stats = _direct_fills_gaps._direct_trade_buffer_stats
_direct_trade_key = _direct_fills_gaps._direct_trade_key
_direct_unmatched_trade = _direct_fills_gaps._direct_unmatched_trade
_direct_write_snapshot = _direct_fills_gaps._direct_write_snapshot

# Return-gap and trading-day workflows preserve their existing call surface.
_direct_account_gap_pending = _direct_day_switch._direct_account_gap_pending
_direct_apply_day_switch = _direct_day_switch._direct_apply_day_switch
_direct_apply_return_gap = _direct_day_switch._direct_apply_return_gap
_direct_check_return_gap = _direct_day_switch._direct_check_return_gap
_direct_complete_day_switch = _direct_day_switch._direct_complete_day_switch
_direct_day_switch_poll = _direct_day_switch._direct_day_switch_poll
_direct_day_switch_reads = _direct_day_switch._direct_day_switch_reads
_direct_day_switch_settlement = _direct_day_switch._direct_day_switch_settlement
_direct_end_return_gap = _direct_day_switch._direct_end_return_gap
_direct_enter_day_switch = _direct_day_switch._direct_enter_day_switch
_direct_finish_day_switch = _direct_day_switch._direct_finish_day_switch
_direct_gap_order_absent = _direct_day_switch._direct_gap_order_absent
_direct_generation_probe = _direct_day_switch._direct_generation_probe
_direct_note_trading_day = _direct_day_switch._direct_note_trading_day
_direct_read_dropped = _direct_day_switch._direct_read_dropped
_direct_reconcile_return_gap = _direct_day_switch._direct_reconcile_return_gap
_direct_request_day_switch = _direct_day_switch._direct_request_day_switch
_direct_retry_return_gap = _direct_day_switch._direct_retry_return_gap
_direct_return_gap_poll = _direct_day_switch._direct_return_gap_poll
_direct_return_gap_reads = _direct_day_switch._direct_return_gap_reads
_direct_signal_return_gap = _direct_day_switch._direct_signal_return_gap
