"""Gateway Broker risk steps, reconnect fences and trade-fact observations.

The Gateway/host owns provider routing and durable streams. These helpers only
consume existing typed observations and preserve the Broker's local fences;
they never create a direct connection or infer provider acknowledgement.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import threading
import time
from decimal import Decimal

from ...utils.log_message import get_logger
from ._gateway_observations import GatewayExecutionStreamError, _fail, _TradeFactEntry

_DISPATCH_RECHECK_SECONDS = 2.0

_logger = get_logger("backtrader.brokers.btapibroker._btapi_gateway_stream")


def _gateway_risk_prepare(broker, binding, key, permit):
    if broker._is_market_data_only():
        _fail("MARKET_DATA_ONLY")
    intent = binding.host.load_intent(key)
    binding.host.save_delegated_command(
        key,
        reservation_id=permit.reservation_id,
        digest=intent.digest,
        permit_id=permit.permit_id,
        view_digest=permit.view_digest,
    )
    broker._gateway_risk_learn(binding, key)


def _gateway_risk_observation(broker, binding, key):
    """One direct.delegated_command_status read, checked against this strategy."""
    try:
        result = binding.api.delegated_command_status(
            binding.policy.route, key, timeout_seconds=binding.timeout
        )
    except Exception as error:
        _logger.warning("delegated command status failed: %s", type(error).__name__)
        return None
    observation = getattr(result, "observation", None)
    if result.outcome != "OBSERVED" or observation is None:
        return None
    own = binding.host._binding
    intent = binding.host.load_intent(key)
    if (
        intent is None
        or observation.request_key != key
        or observation.account_scope != own.account_scope
        or observation.strategy_scope != own.strategy_scope
        or observation.digest != intent.digest
        or observation.actor_principal == own.principal
    ):
        binding.state = "RISK_BINDING_CONFLICT"
        return None
    return observation


def _gateway_risk_learn(broker, binding, key):
    """Persist the delegate principal (once) and the observed command state."""
    record = binding.host.load_delegated_command(key)
    if record is None:
        return None
    observation = broker._gateway_risk_observation(binding, key)
    if observation is None:
        return None
    if observation.reservation_id != record.reservation_id or (
        record.actor_principal is not None and observation.actor_principal != record.actor_principal
    ):
        # Never bind under another principal or reservation than recorded.
        binding.state = "RISK_BINDING_CONFLICT"
        return None
    if observation.state in ("RELEASED", "EXPIRED", "NOT_SENT", "UNKNOWN"):
        # A status from any generation does not prove earlier commands
        # were drained. Preserve the durable record and occupied order.
        binding.state = "RISK_RECOVERY_PENDING"
        return None
    try:
        binding.host.save_delegated_command(
            key,
            reservation_id=record.reservation_id,
            digest=record.digest,
            actor_principal=observation.actor_principal,
            gateway_state=observation.state,
            gateway_version=observation.version,
        )
    except ValueError:
        binding.state = "RISK_BINDING_CONFLICT"
        return None
    return observation


def _gateway_risk_release_unsent(broker, binding, order, key):
    """Keep an unsent claim until cross-generation absence is established."""
    # No available contract proves a prior host cannot still dispatch this
    # key. Do not send release or infer a terminal order from its status.
    binding.state = "RELEASE_PENDING"
    return False


def _gateway_risk_cancel(broker, binding, order, key):
    """Cancel through this strategy's delegated Gateway operations, never via Risk."""
    if broker._is_market_data_only():
        return broker._market_data_only_cancel(order)
    record = binding.host.load_delegated_command(key)
    if record is None:
        # Risk's reserve outcome is not known yet: nothing to name.
        binding.state = "CANCEL_UNKNOWN"
        return order
    if record.gateway_state in ("RELEASED", "EXPIRED", "NOT_SENT"):
        # Retain the stored record; its terminal status is not proof that
        # an earlier generation was drained.
        binding.state = "CANCEL_UNKNOWN"
        return order
    broker._gateway_risk_learn(binding, key)
    record = binding.host.load_delegated_command(key)
    if record.gateway_state in (None, "RESERVED"):
        # Not dispatched: withdraw it through Risk, which decides against a
        # concurrent dispatch atomically; a dispatch that won proceeds.
        if not broker._gateway_risk_release_unsent(binding, order, key):
            binding.state = "CANCEL_UNKNOWN"
        return order
    if record.actor_principal is None:
        binding.state = "CANCEL_UNKNOWN"
        return order
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    try:
        result = binding.api.cancel_order(
            binding.policy.route,
            key,
            operation_id="cancel-" + digest,
            timeout_seconds=binding.timeout,
        )
    except BaseException:
        if binding.state != "RESTART_REQUIRED":
            binding.state = "CANCEL_UNKNOWN"
        raise
    if result.outcome not in ("OBSERVED", "QUEUED"):
        binding.state = "CANCEL_UNKNOWN"
    return order


def _gateway_risk_recover(broker, binding, order, key):
    """A Risk-routed key without a record: Risk's reserve outcome was not learned.

    Read Risk (risk.order.status) and the Gateway
    (direct.delegated_command_status) for diagnostics; nothing is resent.
    Neither observation can establish the missing cross-generation binding.
    The outcome stays UNKNOWN and blocks new orders on the instrument until
    a trusted recovery contract is available (D63-04).
    """
    if order.status != order.Submitted or order.executed.size != 0:
        return
    observation = broker._gateway_risk_observation(binding, key)
    answer = None
    status = getattr(binding.api, "risk_order_status", None)
    if callable(status):
        try:
            call = status(binding.policy.route, key, timeout_seconds=binding.timeout)
            answer = call.answer if call.outcome == "ANSWERED" else None
        except Exception as error:
            _logger.warning("risk order status failed: %s", type(error).__name__)
    if observation is not None:
        if answer is not None and answer.outcome == "DENIED":
            # Both claims name this key but disagree about whether a
            # command exists. Without a cross-generation proof neither
            # may make this order terminal or free its instrument.
            binding.state = "RISK_BINDING_CONFLICT"
            return
    # A later non-denial cannot clear an earlier conflict: neither status
    # source proves it covers every prior host or in-flight request. Do not
    # create a local delegated record from these observations.
    if binding.state != "RISK_BINDING_CONFLICT":
        binding.state = "RISK_RECOVERY_PENDING"


def _gateway_risk_step(broker, binding, notice, key):
    """Drive one open Risk-routed order; True stops this step (like the own path)."""
    order = notice.orders[key]
    record = binding.host.load_delegated_command(key)
    if record is None:
        # A missing local record does not exclude an earlier host's command.
        # Wait without holding up the other orders' returns.
        broker._gateway_risk_recover(binding, order, key)
        if order.status == order.Rejected:
            binding.state = "WAITING_NOTIFICATIONS"
            return True
        return False
    undispatched = not record.dispatch_requested or key not in binding.dispatched
    if record.actor_principal is None or (
        record.gateway_state in (None, "RESERVED") and undispatched
    ):
        if broker._gateway_risk_learn(binding, key) is None:
            if binding.state != "RISK_BINDING_CONFLICT":
                binding.state = "RISK_RECOVERY_PENDING"
            # Still read other orders and matching execution events; the
            # event path checks its binding before applying or ACKing.
            return False
        record = binding.host.load_delegated_command(key)
    if record.gateway_state in ("RELEASED", "EXPIRED", "NOT_SENT", "UNKNOWN"):
        binding.state = "RISK_RECOVERY_PENDING"
        return False
    if record.gateway_state == "RESERVED" and undispatched:
        # A prior host may still have an in-flight dispatch. Keep the
        # reservation and continue processing independently bound events.
        if (
            order.status == order.Submitted
            and order.executed.size == 0
            and broker._gateway_risk_release_unsent(binding, order, key)
        ):
            binding.state = "WAITING_NOTIFICATIONS"
            return True
        binding.state = "RISK_RECOVERY_PENDING"
        return False
    if record.gateway_state in (None, "RESERVED"):
        # Dispatched by this process and still RESERVED: read it back now
        # and then, without treating a terminal status as not-sent proof.
        now = time.monotonic()
        due = binding.dispatch_recheck.get(key)
        if due is None:
            binding.dispatch_recheck[key] = now + _DISPATCH_RECHECK_SECONDS
        elif now >= due:
            binding.dispatch_recheck[key] = now + _DISPATCH_RECHECK_SECONDS
            broker._gateway_risk_learn(binding, key)
    return False


def _gateway_stop_working_orders(broker):
    """Stopping a Gateway-mode strategy: cancel its own working orders (D62-19).

    Only this strategy's orders are named, each by its original identity
    (an unsent reservation is released instead); nothing is flattened and
    no other strategy's order can be reached through this session. The
    stop then waits up to ``stop_cancel_timeout`` for the venue's answer.

    The summary never calls an order cancelled that was not observed so:
    ``confirmed_terminal`` are orders this process saw end,
    ``awaiting_confirmation`` are cancels that were requested but whose
    answer was not applied before the stop ended (the durable stream
    delivers it at the next start), ``refused`` are cancels that could not
    even be requested (for example while the Gateway is unreachable).
    Returns ``None`` when no Gateway stream is bound.
    """
    binding = broker.__dict__.get("_gateway_stream_binding")
    if binding is None:
        return None
    summary = {
        "cancel_requested": 0,
        "confirmed_terminal": 0,
        "awaiting_confirmation": 0,
        "refused": {},
        "unresolved_working_orders": 0,
    }
    try:
        notice = broker._gateway_binding(binding.strategy, required=True)
        working = [order for order in notice.orders.values() if order.alive()]
    except Exception as exc:
        summary["refused"][type(exc).__name__] = 1
        summary["unresolved_working_orders"] = None  # the working set could not be read
        return summary
    if broker._is_market_data_only():
        summary["unresolved_working_orders"] = len(working)
        if working:
            summary["refused"]["market_data_only"] = len(working)
        return summary
    requested = []
    attempted_unknown = []
    for order in working:
        try:
            key = broker._gateway_request(notice, order)
            binding.execution_cancel_attempted.discard(key)
            broker._gateway_cancel_order(order)
        except Exception as exc:
            code = str(exc) if type(exc) is GatewayExecutionStreamError else type(exc).__name__
            summary["refused"][code] = summary["refused"].get(code, 0) + 1
        else:
            route = binding.host.load_execution_route(key)
            if route is not None and route.kind in ("PENDING", "EXECUTION_PARENT"):
                if key in binding.execution_cancel_attempted:
                    attempted_unknown.append(order)
                else:
                    summary["refused"]["EXECUTION_CANCEL_UNRESOLVED"] = (
                        summary["refused"].get("EXECUTION_CANCEL_UNRESOLVED", 0) + 1
                    )
            else:
                requested.append(order)
    summary["cancel_requested"] = len(requested)
    if attempted_unknown:
        summary["cancel_attempted_unknown"] = len(attempted_unknown)
    timeout = getattr(broker.p, "stop_cancel_timeout", 10.0)
    timeout = float(timeout) if type(timeout) in (int, float) and math.isfinite(timeout) else 0.0
    deadline = time.monotonic() + max(timeout, 0.0)
    while time.monotonic() < deadline and any(
        order.alive() for order in requested + attempted_unknown
    ):
        try:
            broker._gateway_stream_next()
        except Exception:
            break
        time.sleep(0.05)
    summary["confirmed_terminal"] = sum(
        1 for order in requested + attempted_unknown if not order.alive()
    )
    summary["awaiting_confirmation"] = sum(
        1 for order in requested + attempted_unknown if order.alive()
    )
    summary["unresolved_working_orders"] = sum(1 for order in working if order.alive())
    if summary["unresolved_working_orders"]:
        _logger.warning(
            "Gateway stop left %d of this strategy's working orders unresolved "
            "(%d cancel(s) awaiting confirmation, %d not requested)",
            summary["unresolved_working_orders"],
            summary["awaiting_confirmation"],
            len(working) - len(requested) - len(attempted_unknown),
        )
    return summary


def _gateway_unreachable(broker, *, reconnect=False):
    """The Gateway session is not usable now: the strategy waits (D63-03).

    A strategy does not stop because its Gateway is paused, restarted or
    unreachable, and never falls back to a direct connection. A session
    that is only momentarily unhealthy comes back by itself. A lost one
    (lease expired, Gateway restarted with a new service epoch) is replaced
    by a new registration; only the per-step path asks for that
    (``reconnect=True``), spaced by the Store's backoff. The strategy ends
    with ``GATEWAY_STREAM_SESSION_LOST`` only when the Store itself was
    stopped or lost its run lock.
    """
    store = broker.store
    if not getattr(store, "_gateway_mode", False) or store.is_connected:
        return False
    if store.gateway_session_state() == "LOST":
        if not store.gateway_session_recoverable():
            _fail("SESSION_LOST")
        if reconnect and store.gateway_reconnect():
            return False
    return True


def _gateway_session_stale(broker, binding):
    """The binding still holds a session the Store replaced or is closing."""
    store = broker.store
    if not getattr(store, "_gateway_mode", False):
        return False
    return binding.api is not store.gateway_api or binding.api.lifecycle_state != "open"


def _gateway_rebind_session(broker, binding):
    """Adopt the Store's new SDK session after a reconnect (D63-03).

    Only the connection objects change. The durable host, its consumer
    cursor and every order stay; reading resumes after the stored
    sequence. Reservations whose dispatch the old session acknowledged are
    no longer trusted as queued (a restarted Gateway lost its queue): each
    is read back by its original identity and withdrawn or continued as
    the Gateway decides, never re-sent.
    """
    from bt_api_py.gateway_api import GatewayBtApi
    from bt_api_py.gateway_execution_stream_client import GatewayExecutionStreamClient

    api = broker.store.gateway_api
    try:
        stream = api.gateway_execution_stream(binding.policy.route)
        valid = (
            type(api) is GatewayBtApi
            and api._host is binding.host
            and api._exchange_name == binding.policy.route
            and type(stream) is GatewayExecutionStreamClient
            and stream._binding == binding.host._binding
            and stream._consumer_ref == binding.host.load_execution_checkpoint().consumer_ref
        )
    except Exception:
        valid = False
    if not valid:
        binding.state = "RESTART_REQUIRED"
        _fail("SCOPE")
    binding.api, binding.stream = api, stream
    binding.dispatched.clear()
    binding.reserve_unknown.clear()  # requests of the old connection cannot arrive any more
    binding.execution_status_recheck.clear()
    broker._reset_gateway_trade_facts(binding)


def _gateway_stream_check(broker, binding, *, connected_required=True):
    if binding.pid != os.getpid() or binding.thread is not threading.current_thread():
        _fail("SCOPE")
    if broker._gateway_session_stale(binding):
        # The session is being replaced (D63-03): its facade is closed, so
        # only the durable identity can be checked until the per-step path
        # adopts the new one. Nothing may be sent through it.
        if (
            binding.api._host is not binding.host
            or binding.stream._binding != binding.host._binding
            or binding.stream._consumer_ref != binding.host.load_execution_checkpoint().consumer_ref
        ):
            _fail("SCOPE")
        if connected_required:
            _fail("GATEWAY_UNAVAILABLE")
    elif (
        binding.api._host is not binding.host
        or binding.api.gateway_execution_stream(binding.policy.route) is not binding.stream
        or binding.stream._binding != binding.host._binding
        or binding.stream._consumer_ref != binding.host.load_execution_checkpoint().consumer_ref
    ):
        _fail("SCOPE")
    if connected_required and broker._gateway_unreachable():
        # Submits and cancels are refused while the Gateway is unreachable;
        # the per-step path waits instead (I63-E112).
        _fail("GATEWAY_UNAVAILABLE")
    broker._gateway_binding(binding.strategy, required=True)
    if broker.__dict__.get("_gateway_execution_bindings"):
        _fail("MODE_CONFLICT")


def _ensure_gateway_trade_facts(binding):
    if not hasattr(binding, "trade_fact_index"):
        binding.trade_fact_host = None
        binding.trade_fact_epoch = None
        binding.trade_fact_last_sequence = 0
        binding.trade_fact_index = {}


def _reset_gateway_trade_facts(binding):
    binding.trade_fact_host = None
    binding.trade_fact_epoch = None
    binding.trade_fact_last_sequence = 0
    index = getattr(binding, "trade_fact_index", None)
    if index is None:
        binding.trade_fact_index = {}
    else:
        index.clear()


def _index_gateway_trade_fact(binding, candidate):
    other = candidate.observation
    key = (candidate.request_key, other.trade_key_digest)
    entry = binding.trade_fact_index.get(key)
    if entry is None:
        entry = _TradeFactEntry()
        binding.trade_fact_index[key] = entry
    if not other.trade_metadata_only and (
        entry.min_non_metadata_seq is None or candidate.sequence < entry.min_non_metadata_seq
    ):
        entry.min_non_metadata_seq = candidate.sequence
    if other.trade_date is not None:
        if entry.date is None:
            entry.date = other.trade_date
            entry.date_digest = candidate.fact_digest
        elif entry.date != other.trade_date:
            entry.date_conflict = True
    if other.trade_time is not None:
        if entry.time is None:
            entry.time = other.trade_time
            entry.time_digest = candidate.fact_digest
        elif entry.time != other.trade_time:
            entry.time_conflict = True


def _refresh_gateway_trade_facts(broker, binding, checkpoint, *, target_sequence=0):
    broker._ensure_gateway_trade_facts(binding)
    if (
        binding.trade_fact_host is not binding.host
        or binding.trade_fact_epoch != checkpoint.epoch
        or checkpoint.stored_sequence < binding.trade_fact_last_sequence
    ):
        broker._reset_gateway_trade_facts(binding)
        binding.trade_fact_host = binding.host
        binding.trade_fact_epoch = checkpoint.epoch
    ceiling = max(checkpoint.stored_sequence, target_sequence)
    if binding.trade_fact_last_sequence >= ceiling:
        return
    for candidate in broker._gateway_stream_events(
        binding.host, after=binding.trade_fact_last_sequence
    ):
        broker._index_gateway_trade_fact(binding, candidate)
        binding.trade_fact_last_sequence = candidate.sequence


def _gateway_host_pass_snapshot(host):
    """Read durable pending state once for one ``_gateway_stream_next`` pass.

    Falls back to individual host methods if any of them was overridden on
    the instance or class (for example by test doubles).
    """
    from backtrader.brokers.btapi_state.gateway_execution_route import GatewayExecutionRoute
    from backtrader.brokers.btapi_state.gateway_pending import GatewayPendingHost

    if type(host) is not GatewayPendingHost:
        return None
    inst_dict = vars(host)
    for name in (
        "local_order_notifications",
        "load_execution_route",
        "load_record",
        "load_context",
    ):
        if name in inst_dict:
            return None
        func = GatewayPendingHost.__dict__.get(name)
        if func is None or getattr(func, "__module__", None) != GatewayPendingHost.__module__:
            return None

    with host._store._lock():
        state = host._store._load()
        entries = host._check_state(state)
        version = state["version"]
        gateway = state["gateway"]
        local_notices = gateway["local_notifications"] if version in (6, 7, 8) else {}
        routes = gateway["execution_routes"] if version == 8 else {}
        has_pending_local = any(item["status"] == "pending" for item in local_notices.values())
        notice_keys = frozenset(local_notices)
        execution_routes = {key: GatewayExecutionRoute(**value) for key, value in routes.items()}
        return {
            "has_pending_local": has_pending_local,
            "notice_keys": notice_keys,
            "execution_routes": execution_routes,
            "entries": entries,
        }


def _gateway_snapshot_record(host, pass_snapshot, key):
    from backtrader.brokers.btapi_state.gateway_pending import _record

    entry = pass_snapshot["entries"].get(key)
    return (
        None
        if entry is None or entry["record"] is None
        else _record(entry["record"], host._binding)
    )


def _gateway_snapshot_context(pass_snapshot, key):
    from backtrader.brokers.btapi_state.gateway_pending import GatewayPendingContext

    entry = pass_snapshot["entries"].get(key)
    if entry is None:
        return None
    return GatewayPendingContext(entry["marker_id"], entry["local_seq"], entry["bt_ref"])


def _resolve_execution_parent_child_key(binding, notice, request_key):
    if request_key in notice.orders:
        return None
    if type(request_key) is not str or not request_key.startswith("exec-child-"):
        return None
    from backtrader.brokers.btapi_state.gateway_execution_state import _execution_parent_child_key

    for parent_key in notice.orders:
        route = binding.host.load_execution_route(parent_key)
        if (
            route is not None
            and route.kind == "EXECUTION_PARENT"
            and type(route.parent_ref) is str
            and route.parent_ref
            and _execution_parent_child_key(route.parent_ref) == request_key
        ):
            return parent_key
    return None


def _gateway_execution_parent_event_binding(broker, binding, event, order, parent_key):
    from backtrader.brokers.btapi_state.gateway_execution_state import (
        _expected_execution_parent_child_digest,
    )

    intent, _, request = broker._gateway_stream_order(
        binding, parent_key, order, allow_unreserved=True
    )
    obs = event.observation
    feed_ref = next(ref for ref, data in binding.feeds.items() if data is order.data)
    payload = json.loads(intent.canonical_payload)
    expected_digest = _expected_execution_parent_child_digest(payload, event.request_key)
    if (
        type(event.command_principal) is not str
        or not event.command_principal
        or event.command_principal == intent.binding.principal
        or type(event.reservation_id) is not str
        or not event.reservation_id
        or event.command_digest != expected_digest
        or obs.account_scope != intent.binding.account_scope
        or obs.route != binding.policy.route
        or request.symbol != obs.instrument.native_symbol
        or obs.instrument != binding.instruments[feed_ref]
        or (request.instrument is not None and request.instrument != obs.instrument)
        or (obs.side is not None and obs.side != request.side.value.lower())
        or (obs.offset is not None and obs.offset != request.offset)
        or (obs.order_quantity is not None and Decimal(obs.order_quantity) != request.quantity)
    ):
        _fail("EVENT_BINDING")
    return request


def _gateway_stream_event_binding(broker, binding, event, order):
    from bt_api_base.direct_write_protocol import DirectExecutionEventKind

    from backtrader.brokers.btapi_state.gateway_execution_state import (
        verify_gateway_trade_attribution,
    )
    from backtrader.brokers.btapi_state.gateway_order_state import GatewayDelegatedCommandRecord

    intent, record, request = broker._gateway_stream_order(binding, event.request_key, order)
    obs = event.observation
    feed_ref = next(ref for ref, data in binding.feeds.items() if data is order.data)
    if type(record) is GatewayDelegatedCommandRecord:
        # Placed through Risk: bound by request key, reservation, digest and
        # the delegate principal persisted for this key (the delegate's own
        # identity keys are not visible to this strategy).
        principal = record.actor_principal
        identified = principal is not None and principal != intent.binding.principal
    else:
        principal = intent.binding.principal
        matched_identity = bool(
            set(record.strong_identity_key_digests).intersection(obs.binding_key_digests)
        )
        bridged_identity = verify_gateway_trade_attribution(event, record, binding.host._binding)
        request_error = (
            obs.kind is DirectExecutionEventKind.ORDER_ERROR and event.place_attribution is not None
        ) or (
            obs.kind is DirectExecutionEventKind.CANCEL_ERROR
            and event.cancel_attribution is not None
        )
        identified = matched_identity or bridged_identity or request_error
    if (
        event.reservation_id != record.reservation_id
        or event.command_digest != intent.digest
        or event.command_principal != principal
        or obs.account_scope != intent.binding.account_scope
        or obs.route != binding.policy.route
        or not identified
        or request.symbol != obs.instrument.native_symbol
        or obs.instrument != binding.instruments[feed_ref]
        or (request.instrument is not None and request.instrument != obs.instrument)
        or (obs.side is not None and obs.side != request.side.value.lower())
        or (obs.offset is not None and obs.offset != request.offset)
        or (obs.order_quantity is not None and Decimal(obs.order_quantity) != request.quantity)
    ):
        _fail("EVENT_BINDING")
    return request
