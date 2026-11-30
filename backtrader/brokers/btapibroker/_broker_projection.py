#!/usr/bin/env python
"""Unified bt_api_py-backed live broker."""

from __future__ import annotations
import collections
import threading
import time
from collections.abc import Mapping, MutableSet
from copy import deepcopy
from typing import Any, Dict, Optional

from ...broker import BrokerBase
from ...order import OrderBase
from ...position import Position, normalize_position_mode
from ...utils.redaction import redact_diagnostic as _redact_diagnostic  # noqa: F401
from .service_execution_adapter import ServiceExecutionReadError  # noqa: F401
from . import _btapi_reconciliation as _reconciliation  # noqa: F401
from ._btapi_owner_fence import finish_dispatch_lease as _finish_owner_lease  # noqa: F401
from ._btapi_owner_fence import lease_outcome_for_error as _owner_lease_error_outcome  # noqa: F401
from ._btapi_owner_fence import lease_outcome_for_response as _owner_lease_response_outcome  # noqa: F401
from . import _broker_account_positions as _account_positions
from . import _broker_account_reads
from . import _broker_rules
from . import _broker_updates
from . import _broker_recovery_control
from . import _broker_commands
from . import _broker_lifecycle as _broker_lifecycle
from . import _broker_managed as _broker_managed
from . import _broker_fills as _broker_fills
from ._broker_fills import _BoundedAppliedFillFees
from ._broker_fills import _MAX_APPLIED_FILL_FEES
from ._broker_logging import _safe_log  # same logging contract

from ._broker_logging import _LOGGING_HEALTH


class _OrderCorrelationUnavailableError(RuntimeError):
    """A write cannot be dispatched without an SDK-bound neutral identity."""

    code = "order_correlation_unsupported"
    definite_reject = True


_DATA_NAME_KEYS = ("data_name",)
_CONFIRMED_TERMINAL_STATUSES = frozenset({"completed", "canceled", "rejected", "expired"})
_MAX_SEEN_TRADE_IDS = 100_000


class _BoundedTradeKeySet(MutableSet):
    """Bounded LRU set for fill dedupe/quarantine keys with ``set``-compatible API."""

    __slots__ = ("_entries", "maxsize")

    def __init__(self, iterable=(), *, maxsize: int = _MAX_SEEN_TRADE_IDS) -> None:
        if isinstance(maxsize, bool) or not isinstance(maxsize, int) or maxsize < 1:
            raise ValueError("maxsize must be a positive int")
        self.maxsize = maxsize
        self._entries: "collections.OrderedDict[Any, None]" = collections.OrderedDict()
        for item in iterable:
            self.add(item)

    def __contains__(self, value: Any) -> bool:
        return value in self._entries

    def __iter__(self):
        return iter(self._entries)

    def __len__(self) -> int:
        return len(self._entries)

    def add(self, value: Any) -> None:
        if value in self._entries:
            self._entries.move_to_end(value)
            return
        self._entries[value] = None
        while len(self._entries) > self.maxsize:
            self._entries.popitem(last=False)

    def discard(self, value: Any) -> None:
        self._entries.pop(value, None)

    def clear(self) -> None:
        self._entries.clear()

    def update(self, iterable) -> None:
        for item in iterable:
            self.add(item)


def get_futures_contracts(
    broker, route, exchange_id, product_id, *, environment, allow_reference=False, **limits
):
    """Refresh both ranks once through Store; no automatic bar refresh.

    ``route`` is the SDK route. ``exchange_id`` and ``product_id`` must
    match the provider's venue and product identifiers. The default fails
    closed because market freshness is unavailable. Reference-only use
    requires explicit opt-in and does not establish real-time data or
    trading authority.
    """
    if broker.store is None:
        raise RuntimeError("futures contract lookup requires a configured Store")
    return broker.store.get_futures_contracts(
        route,
        exchange_id,
        product_id,
        environment=environment,
        allow_reference=allow_reference,
        **limits,
    )


def get_main_contract(broker, *args, **kwargs):
    """Refresh and return rank one; use the combined result for both ranks."""
    return broker.get_futures_contracts(*args, **kwargs).main


def get_secondary_contract(broker, *args, **kwargs):
    """Refresh and return rank two, or None when no second rank exists."""
    return broker.get_futures_contracts(*args, **kwargs).secondary


def __init__(broker, **kwargs):
    """Initialize the broker, set up order/position state and freeze position mode.

    The constructor wires the broker to its underlying
    :class:`BtApiStore`, allocates the in-memory collections used to
    track orders, positions (split by long/short leg in dual-side
    mode) and outbound notifications, and seeds the cash/value
    snapshots that :meth:`getcash` / :meth:`getvalue` will report
    before the first :meth:`start`.

    Args:
        **kwargs: Parameter overrides. Any key matching a name in
            :attr:`params` overrides the corresponding default; unknown
            keys are forwarded to the :class:`BrokerBase` constructor.
    """
    explicit_run_binding = kwargs.pop("run_binding", None)
    BrokerBase.__init__(broker, **kwargs)
    if explicit_run_binding is not None:
        broker._run_binding = explicit_run_binding
    broker.store = broker.p.store
    broker.notifs: collections.deque = collections.deque()
    broker.orders = collections.OrderedDict()
    broker._service_execution_session = None
    broker._managed_runtime_session = None
    broker._recovery_queued_receipts = set()
    broker._recovery_applied_receipts = set()
    broker._recovery_orders_by_intent = {}
    broker._recovery_pending_snapshot_notifications = {}
    broker._service_execution_recovery_feeds = {}
    broker._service_execution_recovery_feed_names = {}
    broker._service_execution_recovery_strategy = None
    broker._service_execution_recovery_suppress_notifications = False
    broker.positions = collections.defaultdict(Position)
    broker.long_positions = collections.defaultdict(Position)
    broker.short_positions = collections.defaultdict(Position)
    broker._cash = float(broker.p.cash or 0.0)
    broker._value = float(broker.p.value if broker.p.value is not None else broker._cash)
    broker._live_started = False
    broker._startup_ready = False
    broker.startingcash = broker._cash
    broker.startingvalue = broker._value
    broker._last_account_refresh = 0.0
    broker._last_positions_refresh = 0.0
    broker._positions_snapshot_loaded = False
    if broker.p.position_sync_policy not in {"periodic", "startup"}:
        raise ValueError("position_sync_policy must be periodic or startup")
    broker._last_open_orders_refresh = 0.0
    broker._last_position_audit = 0.0
    broker._position_audit_mismatch = None
    broker._position_audit_error = None
    broker._position_audit_blocked = False
    broker._trading_enabled = not bool(broker.p.market_data_only)
    broker._startup_account_state_evidence = broker._normalise_startup_account_state(
        broker.p.startup_account_state
    )
    broker._strategy_paused = False
    # Market-data-only is a hard local write boundary.  Keep a public,
    # credential-free audit of rejected strategy write attempts so a
    # bounded observation can distinguish "no attempt" from "attempted
    # but stopped before reaching the Store".
    broker._market_data_only_rejections: collections.Counter[str] = collections.Counter()
    broker._market_gateway_cleanup_pending = False
    broker._market_data_only_mode_frozen = False
    broker._approval_lock = threading.Lock()
    broker._approval_operation_count = 0
    broker._approval_expires_at_utc = broker._parse_approval_expiry(
        broker.p.approval_expires_at_utc
    )
    maximum_approved_orders = broker.p.approval_max_order_count
    if maximum_approved_orders is None:
        broker._approval_max_order_count = None
    elif (
        isinstance(maximum_approved_orders, bool)
        or not isinstance(maximum_approved_orders, int)
        or maximum_approved_orders <= 0
    ):
        raise ValueError("approval_max_order_count must be a positive integer")
    else:
        broker._approval_max_order_count = maximum_approved_orders
    if (broker._approval_expires_at_utc is None) != (broker._approval_max_order_count is None):
        raise ValueError(
            "approval_expires_at_utc and approval_max_order_count must be configured together"
        )
    broker._orders_by_external_id = {}
    broker._orders_by_client_ref = {}
    broker._order_correlations = {}
    broker._verified_risk_reducing_orders = set()
    broker._position_quantity_units = {}
    broker._remote_open_orders_snapshot = []
    broker._seen_trade_ids = _BoundedTradeKeySet(maxsize=_MAX_SEEN_TRADE_IDS)
    broker._quarantined_trade_ids = _BoundedTradeKeySet(maxsize=_MAX_SEEN_TRADE_IDS)
    broker._applied_fill_fees = _BoundedAppliedFillFees(maxsize=_MAX_APPLIED_FILL_FEES)
    broker._order_execution_contracts = {}
    broker._pending_trade_updates: collections.deque[Any] = collections.deque()
    broker._position_mode_frozen = False
    broker._position_mode_frozen_reason = None
    broker._sdk_readiness = {}
    broker._last_reconcile_result: Optional[Dict[str, Any]] = None
    broker._periodic_reconcile_pending = False
    broker._execution_reconciliation_required = False
    broker._execution_reconciliation_rounds = 0
    broker._execution_reconciliation_consistency_digest = None
    broker._execution_reconciliation_snapshot_id = None
    broker._execution_reconciliation_event_epoch = 0
    broker._execution_reconciliation_round_event_epoch = None
    broker._execution_reconciliation_reason = ""
    broker._execution_reconciliation_pending = False
    broker._execution_reconciliation_callbacks = []
    broker._last_execution_reconciliation_result = None
    broker._execution_recovery_completion_pending = False
    broker._execution_recovery_completion_callbacks = []
    broker._execution_recovery_completion_lock = threading.RLock()
    broker._execution_recovery_completion_receipt = None
    broker._last_execution_recovery_completion = None
    broker._execution_recovery_close_attempted = False
    broker._execution_recovery_aborted = False
    broker._execution_recovery_abort_result = None
    broker._shutdown_summary = {"status": "NOT_STARTED"}
    broker._execution_recovery = deepcopy(broker.p.execution_recovery)
    BrokerBase.set_param(
        broker, "position_mode", normalize_position_mode(broker.get_param("position_mode"))
    )


def start(broker):
    """Start the broker and hydrate account state from the store."""
    for binding in broker.__dict__.get("_gateway_notification_bindings", {}).values():
        broker._gateway_check_live_scope(binding)
    session = broker._managed_runtime_session
    if session is None:
        session = broker._service_execution_session
    if session is not None:
        session.broker_starting(broker)
    BrokerBase.start(broker)

    if broker.store is None:
        raise ValueError("BtApiBroker requires a BtApiStore instance")

    if getattr(broker.store, "_gateway_mode", False):
        if broker._is_market_data_only():
            if broker._execution_recovery is not None:
                raise ValueError("market_data_only cannot be combined with execution_recovery")
            broker._trading_enabled = False
            broker._market_data_only_mode_frozen = True
            broker._market_gateway_cleanup_pending = True
        broker.store.start(broker=broker)
        broker._live_started = True
        return None

    if broker._direct_active():
        return None
    if broker._direct_selected():
        # Iteration 62 direct mode: no execution component (see
        # ``_btapi_direct_mode``); live_state reconciliation gates writes.
        return broker._direct_start()

    if broker._live_started and broker._startup_ready and broker.store.is_connected:
        return None

    is_service_read_only = bool(getattr(broker.store, "_service_read_only", False))
    if not broker.supports_position_mode(broker.get_param("position_mode")):
        raise ValueError("The SDK Store does not support the requested position mode")

    is_sdk = bool(getattr(broker.store, "_sdk_mode", False))
    service_recovery = broker._uses_service_execution_recovery()
    service_recovery_v2 = broker._uses_service_execution_recovery_v2()
    market_data_only = broker._is_market_data_only()
    if is_service_read_only and not market_data_only:
        raise ValueError("service read proxy requires market_data_only=True")
    broker._startup_account_state_evidence = broker._normalise_startup_account_state(
        broker.get_param("startup_account_state")
    )
    recovery_requested = broker._execution_recovery is not None
    if market_data_only and recovery_requested:
        raise ValueError("market_data_only cannot be combined with execution_recovery")
    if recovery_requested and not is_sdk:
        raise ValueError("Execution recovery requires the managed SDK broker")
    broker._startup_ready = False
    if is_sdk or market_data_only:
        # A connected Store is insufficient authority for opening orders.
        # Keep the route locked until every account, position, order, and
        # durable-risk startup proof below has completed.
        broker._trading_enabled = False
    try:
        broker.store.start(broker=broker)
        broker._live_started = True
        if market_data_only:
            freeze_openings = getattr(broker.store, "freeze_openings", None)
            if callable(freeze_openings):
                freeze_openings("market_data_only")
        if is_sdk and not market_data_only:
            required_store_methods = (
                "prepare_order_correlation",
                "submit_order",
                "cancel_order",
                "verify_order_response",
                "verify_cancel_response",
                "enqueue_order_reconciliation",
            )
            if any(
                not callable(getattr(broker.store, name, None)) for name in required_store_methods
            ):
                raise ValueError(
                    "SDK trading requires correlated write and typed reconciliation ports"
                )
        if not market_data_only and bool(broker.p.sdk_preflight) and broker._uses_async_commands():
            broker._run_sdk_preflight()
        broker._refresh_account(force=True, raise_errors=True)
        broker._sync_positions(force=True, raise_errors=True)
        remote_open_orders = broker._sync_remote_open_orders(
            force=True,
            raise_errors=is_sdk or is_service_read_only,
        )
        if (
            is_sdk
            and remote_open_orders
            and not recovery_requested
            and not service_recovery
            and not market_data_only
        ):
            raise ValueError("SDK startup requires a proven empty remote open-order set")
        if (
            not market_data_only
            and bool(getattr(broker.store, "requires_account_risk", False))
            and not recovery_requested
            and not service_recovery
        ):
            initialize_risk = getattr(broker.store, "initialize_account_risk_baseline", None)
            if not callable(initialize_risk):
                raise ValueError("SDK account-risk baseline capability is unavailable")
            risk_snapshot = initialize_risk()
            if not isinstance(risk_snapshot, dict) or (
                risk_snapshot.get("evidence_complete") is not True
                or risk_snapshot.get("durable") is not True
                or risk_snapshot.get("trading_blocked") is not False
                or not risk_snapshot.get("identity_binding_sha256")
            ):
                raise ValueError("SDK account-risk baseline is not proven")
        if is_sdk and not market_data_only:
            if service_recovery:
                # ServiceExecutionSession bound and reconciled the
                # authenticated recovery cut before entering Cerebro.
                if service_recovery_v2:
                    adapter = session.adapter
                    reconciliation = adapter.recovery_owner_position_reconciliation
                    if (
                        not isinstance(reconciliation, Mapping)
                        or reconciliation.get("trade_projection_available") is not True
                        or not broker._service_execution_recovery_feeds
                    ):
                        raise ValueError(
                            "managed paper recovery does not have a complete Trade projection"
                        )
                    baseline = adapter.recovery_baseline()
                    if (
                        not isinstance(baseline, Mapping)
                        or type(baseline.get("baseline_cursor")) is not int
                        or not baseline.get("journal_generation")
                    ):
                        raise ValueError("managed paper recovery baseline is unavailable")
            elif recovery_requested:
                broker._execution_recovery = broker._validate_execution_recovery_startup(
                    remote_open_orders
                )
            else:
                get_reconcile_snapshot = getattr(broker.store, "get_reconcile_snapshot", None)
                if not callable(get_reconcile_snapshot):
                    raise ValueError("SDK startup reconciliation capability is unavailable")
                startup_reconcile = get_reconcile_snapshot()
                if not broker._reconcile_proves_flat(startup_reconcile):
                    raise ValueError("SDK startup execution state is not proven clean and flat")
                broker._last_reconcile_result = deepcopy(startup_reconcile)
        broker.startingcash = broker._cash
        broker.startingvalue = broker._value
        broker._freeze_position_mode("start()")
        if market_data_only:
            # Keep the broker locked even after its read-only account
            # snapshot has hydrated.  The Store gate above is defensive
            # for callers that retain a reference to it directly.
            broker._trading_enabled = False
        elif is_sdk:
            if service_recovery:
                broker._trading_enabled = True
            elif recovery_requested:
                freeze_openings = getattr(broker.store, "freeze_openings", None)
                if callable(freeze_openings):
                    freeze_openings("execution_recovery_only")
                broker._trading_enabled = False
            else:
                enable_store_openings = getattr(
                    broker.store, "enable_openings_after_account_risk", None
                )
                if not callable(enable_store_openings):
                    raise ValueError("SDK opening-admission capability is unavailable")
                enable_store_openings()
                broker._trading_enabled = True
        broker._startup_ready = True
    except Exception:
        # A partially hydrated broker must not look live.  The Store may
        # remain connected so a transient account query can be retried.
        _safe_log("error", "btapibroker:545 exception before re-raise (Exception)")
        broker._live_started = False
        broker._startup_ready = False
        if is_sdk or is_service_read_only:
            if recovery_requested:
                try:
                    broker.abort_execution_recovery("execution_recovery_startup_failed")
                except Exception as exc:
                    _safe_log("warning", "btapibroker:554 fallback on Exception")
                    broker._sanitize_exception(exc)
            broker._trading_enabled = False
            broker._positions_snapshot_loaded = False
            broker._last_positions_refresh = 0.0
            broker.positions = collections.defaultdict(Position)
            broker.long_positions = collections.defaultdict(Position)
            broker.short_positions = collections.defaultdict(Position)
            broker._remote_open_orders_snapshot = []
            broker._last_open_orders_refresh = 0.0
            broker._last_reconcile_result = None
            broker._periodic_reconcile_pending = False
            broker._position_audit_mismatch = None
            broker._position_audit_error = None
            broker._position_audit_blocked = False
            if is_sdk:
                freeze_openings = getattr(broker.store, "freeze_openings", None)
                if callable(freeze_openings):
                    freeze_openings("broker_start_failed")
        raise


def _wait_and_drain(broker, deadline):
    waiter = getattr(broker.store, "wait_for_commands", None)
    if not callable(waiter):
        return False
    completed = waiter(max(deadline - time.monotonic(), 0.0))
    broker._drain_store_updates()
    return completed


def _submit_known_position_closes(broker):
    """Generate typed reduce-only orders only for locally proven position legs."""
    data_by_key = {
        broker._position_key(data): data for data in getattr(broker.store, "_data_feeds", []) or []
    }
    orders = []
    missing_data = []

    def submit_leg(key, position_side, size, is_buy):
        if abs(float(size or 0.0)) <= 1e-12:
            return
        data = data_by_key.get(key)
        if data is None:
            missing_data.append((key, position_side))
            return
        if broker._requires_explicit_offset(data):
            # Provider-specific close-price and offset selection belongs
            # to the SDK execution owner.  This Broker has no typed
            # managed-position-close capability yet.
            missing_data.append((key, position_side, "managed_close_unsupported"))
            return
        method = broker.buy if is_buy else broker.sell
        kwargs: "Dict[str, Any]" = {"exectype": OrderBase.Market}
        orders.append(
            method(
                None,
                data,
                size=abs(float(size)),
                position_side=position_side,
                offset="close",
                reduce_only=True,
                shutdown_order=True,
                **kwargs,
            )
        )

    if broker._is_dual_side_mode():
        for key, position in list(broker.long_positions.items()):
            submit_leg(key, "long", position.size, False)
        for key, position in list(broker.short_positions.items()):
            submit_leg(key, "short", position.size, True)
    else:
        for key, position in list(broker.positions.items()):
            size = float(position.size or 0.0)
            submit_leg(key, None, size, size < 0)
    return orders, missing_data


def _reconcile_proves_flat(broker, result):
    from bt_api_py.reconciliation_projection_inputs import has_flat_execution_projection

    return has_flat_execution_projection(
        result, is_clean=broker._reconcile_proves_clean_execution, zero_tolerance=1e-12
    )


def _reconcile_proves_clean_execution(broker, result):
    from bt_api_py.reconciliation_projection_inputs import has_clean_execution_projection

    return has_clean_execution_projection(result)


def get_shutdown_state(broker):
    """Return the last bounded winddown result."""
    return deepcopy(broker._shutdown_summary)


def get_shutdown_summary(broker):
    """Return the public bounded winddown evidence used by run acceptance."""
    return broker.get_shutdown_state()


def get_market_data_only_audit(broker):
    """Return local rejected-write counts for an observation-only Broker.

    The counts do not attest provider-side state; they only record calls
    rejected before any Store command can be routed.  They are useful to a
    strategy observation that must fail closed if callback logic attempts
    submit/cancel behavior despite its read-only contract.
    """

    counts = broker._market_data_only_rejections
    submit_rejected = int(counts["submit"])
    cancel_rejected = int(counts["cancel"])
    batch_cancel_rejected = int(counts["batch_cancel"])
    return {
        "submit_rejected": submit_rejected,
        "cancel_rejected": cancel_rejected,
        "batch_cancel_rejected": batch_cancel_rejected,
        "total_rejected": submit_rejected + cancel_rejected + batch_cancel_rejected,
    }


def _market_data_only_submit(broker, order):
    broker._trading_enabled = False
    broker._record_market_data_only_rejection("submit")
    # A restored or previously submitted order has an unknown external
    # outcome; only a new Created order can be rejected locally.
    if order.status != order.Created or order.ref in broker.orders:
        return order
    return broker._reject_order(
        order,
        "market_data_only",
        "Order routing is disabled for this observation-only broker session",
    )


def _market_data_only_cancel(broker, order):
    broker._trading_enabled = False
    if order is None or not order.alive():
        return order
    broker._record_market_data_only_rejection("cancel")
    order.addinfo(
        cancel_requested_remote=False,
        cancel_rejected_local=True,
        error_code="market_data_only",
        error_msg="Order cancellation is disabled for this observation-only broker session",
    )
    broker.notify(order)
    broker._emit_runtime_event(
        "order_cancel_rejected_local",
        level="ERROR",
        order_ref=getattr(order, "ref", None),
        error_code="market_data_only",
        error_msg="Order cancellation is disabled for this observation-only broker session",
        status="rejected",
        details={"data_name": broker._position_key(order.data)},
    )
    return order


def _record_market_data_only_rejection(broker, operation: str) -> None:
    """Record a local rejection on this Broker and its owning Store.

    The Store-level increment makes a bounded observation's audit cover
    every Broker attached to the same Store, including one created later
    through ``store.getbroker()``.  Older/custom Store doubles remain
    compatible because they need not expose the optional recorder.
    """

    broker._market_data_only_rejections[operation] += 1
    recorder = getattr(broker.store, "record_market_data_only_broker_rejection", None)
    if callable(recorder):
        recorder(operation)


def get_last_reconcile_result(broker):
    """Return a credential-safe copy of the latest remote risk snapshot."""
    return deepcopy(broker._redact_runtime_value(broker._last_reconcile_result))


def request_reconcile(broker):
    """Queue a public, read-only remote reconciliation request."""
    if broker._periodic_reconcile_pending:
        return {"queued": True, "status": "already_pending"}
    method = getattr(broker.store, "enqueue_reconcile", None)
    if not callable(method):
        return {
            "queued": False,
            "error_code": "reconcile_capability_unavailable",
        }
    try:
        receipt = method()
    except Exception as exc:
        _safe_log("warning", "btapibroker:1804 fallback on Exception")
        broker._sanitize_exception(exc)
        return {
            "queued": False,
            "error_code": broker._safe_exception_code(exc, "reconcile_request_failed"),
        }
    safe_receipt = deepcopy(broker._redact_runtime_value(receipt))
    broker._periodic_reconcile_pending = bool(
        isinstance(safe_receipt, dict) and safe_receipt.get("queued") is True
    )
    return safe_receipt


def get_execution_summary(broker):
    """Return the SDK execution-session summary through a safe public view.

    In Gateway mode the summary also carries ``risk``: whether this
    strategy's PLACE goes through Risk, the local reserve-route
    registration and runtime health observation, and Risk refusal codes
    projected by this process. That observation does not verify remote
    risk sources, order admission, or trading safety.
    """
    summary = broker._execution_summary_view()
    if getattr(broker.store, "_gateway_mode", False) and isinstance(summary, dict):
        summary["risk"] = broker.gateway_risk_summary()
    return summary


def _execution_summary_view(broker):
    reconcile = broker._last_reconcile_result
    if isinstance(reconcile, dict) and isinstance(reconcile.get("execution_summary"), dict):
        return deepcopy(broker._redact_runtime_value(reconcile["execution_summary"]))
    method = getattr(broker.store, "get_execution_summary", None)
    if not callable(method):
        return {
            "unknown_ids": ["execution_summary_unavailable"],
            "fee_unresolved_orders": ["execution_summary_unavailable"],
            "active_orders": None,
            "trading_blocked": True,
            "evidence_complete": False,
            "error_code": "execution_summary_unavailable",
        }
    try:
        summary = method()
    except Exception as exc:
        _safe_log("warning", "btapibroker:2378 fallback on Exception")
        broker._sanitize_exception(exc)
        return {
            "unknown_ids": ["execution_summary_failed"],
            "fee_unresolved_orders": ["execution_summary_failed"],
            "active_orders": None,
            "trading_blocked": True,
            "evidence_complete": False,
            "error_code": broker._safe_exception_code(exc, "execution_summary_failed"),
        }
    if not isinstance(summary, dict):
        return {
            "unknown_ids": ["execution_summary_invalid"],
            "fee_unresolved_orders": ["execution_summary_invalid"],
            "active_orders": None,
            "trading_blocked": True,
            "evidence_complete": False,
            "error_code": "execution_summary_invalid",
        }
    try:
        generation = int(summary.get("generation", summary.get("session_generation", 0)) or 0)
        fencing_epoch = int(summary.get("fencing_epoch", 0) or 0)
    except (TypeError, ValueError):
        generation = 0
        fencing_epoch = 0
    if broker._uses_async_commands() and (generation <= 0 or fencing_epoch <= 0):
        summary = {
            **summary,
            "trading_blocked": True,
            "evidence_complete": False,
            "evidence_errors": ["reconcile_snapshot_required"],
            "error_code": "reconcile_snapshot_required",
        }
    return deepcopy(broker._redact_runtime_value(summary))


def get_logging_health(broker):
    """Return broker log-sink failure counters."""
    return dict(_LOGGING_HEALTH)


# Account/position projections retain their original call path.
_apply_signed_position = _account_positions._apply_signed_position
_get_leg_position = _account_positions._get_leg_position
_get_leg_store = _account_positions._get_leg_store
_make_signed_position = _account_positions._make_signed_position
_position_key = _account_positions._position_key
_position_row_canonical_key = _account_positions._position_row_canonical_key
_position_row_key = _account_positions._position_row_key
_refresh_account = _account_positions._refresh_account
_should_refresh = _account_positions._should_refresh
_sync_net_position = _account_positions._sync_net_position
_sync_one_position = _account_positions._sync_one_position
_sync_positions = _account_positions._sync_positions
_sync_remote_open_orders = _account_positions._sync_remote_open_orders
_tracked_position_alias_map = _account_positions._tracked_position_alias_map

# Session attachment and stop retain their original function objects.
_stop_live_resources = _broker_lifecycle._stop_live_resources
_stop_market_data_only = _broker_lifecycle._stop_market_data_only
_stop_registered_session = _broker_lifecycle._stop_registered_session
_stop_service_execution_recovery = _broker_lifecycle._stop_service_execution_recovery
_store_shutdown_reserve = _broker_lifecycle._store_shutdown_reserve
attach_managed_runtime_session = _broker_lifecycle.attach_managed_runtime_session
attach_service_execution_session = _broker_lifecycle.attach_service_execution_session
stop = _broker_lifecycle.stop

# Managed adapter projections keep one Broker state and SDK authority boundary.
_accept_unknown_submission = _broker_managed._accept_unknown_submission
_account_risk_snapshot_incomplete = _broker_managed._account_risk_snapshot_incomplete
_apply_managed_cancel_projection = _broker_managed._apply_managed_cancel_projection
_apply_managed_record = _broker_managed._apply_managed_record
_apply_managed_submit_projection = _broker_managed._apply_managed_submit_projection
_bind_managed_external_order_id = _broker_managed._bind_managed_external_order_id
_is_risk_reducing_order = _broker_managed._is_risk_reducing_order
apply_confirmed_terminal_observation = _broker_managed.apply_confirmed_terminal_observation
refresh_managed_orders = _broker_managed.refresh_managed_orders

# Fill/correlation projections preserve the existing function call surface.
_apply_dual_side_trade_update = _broker_fills._apply_dual_side_trade_update
_apply_error_update = _broker_fills._apply_error_update
_apply_repeated_fill_fee = _broker_fills._apply_repeated_fill_fee
_apply_trade_from_order_update = _broker_fills._apply_trade_from_order_update
_apply_trade_terminal_status = _broker_fills._apply_trade_terminal_status
_apply_trade_update = _broker_fills._apply_trade_update
_block_trade_identity_mismatch = _broker_fills._block_trade_identity_mismatch
_cache_order_identifiers = _broker_fills._cache_order_identifiers
_clear_order_mappings = _broker_fills._clear_order_mappings
_client_ref_scope = _broker_fills._client_ref_scope
_explicit_trade_side = _broker_fills._explicit_trade_side
_extract_update_value = _broker_fills._extract_update_value
_lookup_order = _broker_fills._lookup_order
_normalize_remote_order_status = _broker_fills._normalize_remote_order_status
_order_for_client_ref = _broker_fills._order_for_client_ref
_order_info_get = _broker_fills._order_info_get
_record_provider_fee = _broker_fills._record_provider_fee
_remember_applied_fill = _broker_fills._remember_applied_fill
_remember_client_ref = _broker_fills._remember_client_ref
_trade_update_is_buy = _broker_fills._trade_update_is_buy

# Account/strategy read helpers retain the original public call surface.
_account_risk_snapshot_unavailable = _broker_account_reads._account_risk_snapshot_unavailable
_gateway_strategy_financial = _broker_account_reads._gateway_strategy_financial
_get_callback_account_risk_snapshot = _broker_account_reads._get_callback_account_risk_snapshot
bind_direct_strategy_account_book = _broker_account_reads.bind_direct_strategy_account_book
bind_strategy_account_book = _broker_account_reads.bind_strategy_account_book
bind_strategy_execution_group = _broker_account_reads.bind_strategy_execution_group
execution_order_snapshot = _broker_account_reads.execution_order_snapshot
execution_position_snapshot = _broker_account_reads.execution_position_snapshot
gateway_financial_unavailable = _broker_account_reads.gateway_financial_unavailable
get_account_risk_snapshot = _broker_account_reads.get_account_risk_snapshot
get_approval_lease_status = _broker_account_reads.get_approval_lease_status
get_cached_report_state = _broker_account_reads.get_cached_report_state
get_order_reconciliation_state = _broker_account_reads.get_order_reconciliation_state
get_strategy_account_book_view = _broker_account_reads.get_strategy_account_book_view
get_strategy_allocation = _broker_account_reads.get_strategy_allocation
get_strategy_cash = _broker_account_reads.get_strategy_cash
get_strategy_position = _broker_account_reads.get_strategy_position
get_strategy_value = _broker_account_reads.get_strategy_value
getcash = _broker_account_reads.getcash
getposition = _broker_account_reads.getposition
getvalue = _broker_account_reads.getvalue
query_group_order = _broker_account_reads.query_group_order
query_group_roll_exit = _broker_account_reads.query_group_roll_exit
read_group_residuals = _broker_account_reads.read_group_residuals
recover_group_order = _broker_account_reads.recover_group_order
submit_group_order = _broker_account_reads.submit_group_order
submit_group_roll_exit = _broker_account_reads.submit_group_roll_exit

# Order commands and control retain their existing function objects.
_batch_cancel_candidates = _broker_commands._batch_cancel_candidates
_cancel_remote_open_order = _broker_commands._cancel_remote_open_order
_consume_approval_operation = _broker_commands._consume_approval_operation
_ensure_cancel_deadline = _broker_commands._ensure_cancel_deadline
_execution_deadline = _broker_commands._execution_deadline
_maybe_audit_positions = _broker_commands._maybe_audit_positions
_parse_approval_expiry = _broker_commands._parse_approval_expiry
_placement_safety_error = _broker_commands._placement_safety_error
_position_audit_diff = _broker_commands._position_audit_diff
_position_audit_order_error = _broker_commands._position_audit_order_error
_process_order_deadlines = _broker_commands._process_order_deadlines
_remote_client_order_id = _broker_commands._remote_client_order_id
_remote_external_order_id = _broker_commands._remote_external_order_id
_remote_order_data_name = _broker_commands._remote_order_data_name
_remote_order_details = _broker_commands._remote_order_details
_remote_order_id = _broker_commands._remote_order_id
_retry_due_order_actions = _broker_commands._retry_due_order_actions
_safe_exception_code = _broker_commands._safe_exception_code
_schedule_sdk_reconcile = _broker_commands._schedule_sdk_reconcile
batch_cancel = _broker_commands.batch_cancel
buy = _broker_commands.buy
cancel = _broker_commands.cancel
data_started = _broker_commands.data_started
disable_trading = _broker_commands.disable_trading
enable_trading = _broker_commands.enable_trading
fetch_open_orders = _broker_commands.fetch_open_orders
force_logout = _broker_commands.force_logout
get_notification = _broker_commands.get_notification
get_open_orders = _broker_commands.get_open_orders
get_orders_open = _broker_commands.get_orders_open
getopenorders = _broker_commands.getopenorders
next = _broker_commands.next
notify = _broker_commands.notify
orderstatus = _broker_commands.orderstatus
pause_strategy = _broker_commands.pause_strategy
resume_strategy = _broker_commands.resume_strategy
sell = _broker_commands.sell
submit = _broker_commands.submit

# Recovery control keeps its existing Broker call surface.
_abort_recovery_dispatch = _broker_recovery_control._abort_recovery_dispatch
_reject_execution_recovery_completion = (
    _broker_recovery_control._reject_execution_recovery_completion
)
_run_sdk_preflight = _broker_recovery_control._run_sdk_preflight
_validate_execution_recovery_startup = _broker_recovery_control._validate_execution_recovery_startup
abort_execution_recovery = _broker_recovery_control.abort_execution_recovery
complete_execution_recovery = _broker_recovery_control.complete_execution_recovery
get_execution_recovery = _broker_recovery_control.get_execution_recovery
request_execution_recovery_completion = (
    _broker_recovery_control.request_execution_recovery_completion
)

# Store/SDK update projections retain their existing function objects.
_apply_broker_update_row = _broker_updates._apply_broker_update_row
_apply_command_completion = _broker_updates._apply_command_completion
_apply_order_reconciliation_completion = _broker_updates._apply_order_reconciliation_completion
_apply_order_update = _broker_updates._apply_order_update
_apply_reconcile_read_model = _broker_updates._apply_reconcile_read_model
_apply_trade_update_impl = _broker_updates._apply_trade_update_impl
_cancel_rejection_unknown_clear_fields = _broker_updates._cancel_rejection_unknown_clear_fields
_defer_trade_update = _broker_updates._defer_trade_update
_drain_store_updates = _broker_updates._drain_store_updates
_execution_commissions = _broker_updates._execution_commissions
_execution_datetime = _broker_updates._execution_datetime
_execution_value = _broker_updates._execution_value
_freeze_order_execution_contract = _broker_updates._freeze_order_execution_contract
_has_non_cancel_uncertainty_flag = _broker_updates._has_non_cancel_uncertainty_flag
_is_confirmed_terminal_order_response = _broker_updates._is_confirmed_terminal_order_response
_iter_broker_update_rows = _broker_updates._iter_broker_update_rows
_mark_cancel_execution_unknown = _broker_updates._mark_cancel_execution_unknown
_normalized_commission = _broker_updates._normalized_commission
_order_execution_dt = _broker_updates._order_execution_dt
_order_is_uncertain = _broker_updates._order_is_uncertain
_order_remaining_qty = _broker_updates._order_remaining_qty
_pending_trade_update_limit = _broker_updates._pending_trade_update_limit
_prepare_order_correlation = _broker_updates._prepare_order_correlation
_request_order_reconcile = _broker_updates._request_order_reconcile
_retry_delay_ns = _broker_updates._retry_delay_ns
_retry_pending_trade_updates = _broker_updates._retry_pending_trade_updates
_schedule_cancel_retry = _broker_updates._schedule_cancel_retry
_schedule_order_reconcile_retry = _broker_updates._schedule_order_reconcile_retry
_set_status_after_fill = _broker_updates._set_status_after_fill
_trade_dedupe_key = _broker_updates._trade_dedupe_key
_trade_position_identity_error = _broker_updates._trade_position_identity_error
_trade_update_details = _broker_updates._trade_update_details
_verify_cancel_response = _broker_updates._verify_cancel_response
_verify_order_reconciliation = _broker_updates._verify_order_reconciliation
_verify_order_response = _broker_updates._verify_order_response
_verify_reconciliation_snapshot = _broker_updates._verify_reconciliation_snapshot

# Parameter/rule projections preserve the existing Broker call surface.
_attach_position_meta = _broker_rules._attach_position_meta
_attach_remote_error_code = _broker_rules._attach_remote_error_code
_bounded_decision_code = _broker_rules._bounded_decision_code
_emit_runtime_event = _broker_rules._emit_runtime_event
_ensure_position_mode_mutable = _broker_rules._ensure_position_mode_mutable
_execution_rule_position_facts = _broker_rules._execution_rule_position_facts
_execution_rules_error = _broker_rules._execution_rules_error
_freeze_position_mode = _broker_rules._freeze_position_mode
_is_dual_side_mode = _broker_rules._is_dual_side_mode
_is_market_data_only = _broker_rules._is_market_data_only
_normalise_startup_account_state = _broker_rules._normalise_startup_account_state
_normalize_order_meta = _broker_rules._normalize_order_meta
_order_runtime_details = _broker_rules._order_runtime_details
_order_type_name = _broker_rules._order_type_name
_redact_runtime_value = _broker_rules._redact_runtime_value
_reject_order = _broker_rules._reject_order
_rule_position_quantity = _broker_rules._rule_position_quantity
_sanitize_exception = _broker_rules._sanitize_exception
_submit_response_error = _broker_rules._submit_response_error
_uses_async_commands = _broker_rules._uses_async_commands
_validate_order = _broker_rules._validate_order
set_param = _broker_rules.set_param
supports_position_mode = _broker_rules.supports_position_mode
