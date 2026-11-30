"""Framework Broker projection of SDK-verified reconciliation observations.

SDK owns account and reconciliation facts; the mixin owns framework order,
position and callback state projected into the running Broker.
"""

from __future__ import annotations

import collections
import math
from collections.abc import Mapping
from copy import deepcopy
from decimal import Decimal


def _begin_execution_reconciliation(broker, reason):
    """Latch the generic reopen barrier until two SDK-proven snapshots agree."""
    broker._execution_reconciliation_required = True
    broker._execution_reconciliation_rounds = 0
    broker._execution_reconciliation_consistency_digest = None
    broker._execution_reconciliation_snapshot_id = None
    broker._execution_reconciliation_event_epoch = 0
    broker._execution_reconciliation_round_event_epoch = None
    broker._execution_reconciliation_reason = str(reason or "reconciliation_required")


def _reset_execution_reconciliation_rounds(broker, reason):
    broker._execution_reconciliation_rounds = 0
    broker._execution_reconciliation_consistency_digest = None
    broker._execution_reconciliation_snapshot_id = None
    broker._execution_reconciliation_round_event_epoch = None
    broker._execution_reconciliation_reason = str(reason or "reconciliation_incomplete")


def _neutral_record_value(record, name, default=None):
    """Read one neutral DTO field without inspecting its raw provider payload."""
    from bt_api_py.broker_event_envelope import neutral_record_value

    return neutral_record_value(record, name, default)


def _neutral_decimal(value, *, positive=False):
    from bt_api_py.broker_event_envelope import neutral_decimal

    return neutral_decimal(value, positive=positive)


def _neutral_side_value(broker, record):
    from bt_api_py.broker_event_envelope import neutral_record_side

    return neutral_record_side(record, read_value=_neutral_record_value)


def _order_observation_parts(broker, observation):
    """Return the local envelope fields and neutral SDK order snapshot."""
    local_ref = _neutral_record_value(observation, "local_ref")
    client_order_id = _neutral_record_value(observation, "client_order_id")
    intent_ref = _neutral_record_value(observation, "intent_ref")
    data_name = _neutral_record_value(observation, "data_name")
    order_snapshot = _neutral_record_value(observation, "order")
    if order_snapshot is None:
        order_snapshot = _neutral_record_value(observation, "snapshot")
    if order_snapshot is None:
        order_snapshot = observation
    if (
        type(client_order_id) is not str
        or not client_order_id
        or client_order_id != client_order_id.strip()
        or type(intent_ref) is not str
        or not intent_ref
        or intent_ref != intent_ref.strip()
        or type(data_name) is not str
        or not data_name
        or data_name != data_name.strip()
    ):
        return None, None, None, None, None
    return local_ref, client_order_id, intent_ref, data_name, order_snapshot


def _neutral_order_update(broker, observation):
    local_ref, client_order_id, intent_ref, data_name, record = _order_observation_parts(
        broker, observation
    )
    if client_order_id is None:
        return None
    try:
        from bt_api_py.broker_event_envelope import neutral_reconciliation_order_fields
    except ImportError:
        return None
    fields = neutral_reconciliation_order_fields(
        record, read_value=_neutral_record_value, read_side=broker._neutral_side_value
    )
    if fields is None:
        return None
    status = {
        "open": "accepted",
        "partially_filled": "partial",
    }.get(fields["status"], fields["status"])
    return {
        "kind": "order",
        "local_ref": local_ref,
        "bt_order_ref": local_ref,
        "client_order_id": client_order_id,
        "intent_ref": intent_ref,
        "order_id": fields["order_id"],
        "symbol": fields["symbol"],
        "data_name": data_name,
        "status": status,
        "terminal_confirmed": fields["terminal_confirmed"],
        "side": fields["side"],
        "size": fields["quantity"],
        "quantity": fields["quantity"],
        "filled_quantity": fields["filled_quantity"],
        "quantity_unit": fields["quantity_unit"],
        "price": fields["price"],
        "average_price": _neutral_record_value(record, "average_price"),
    }


def _neutral_fill_update(broker, fill, local_ref, client_order_id, intent_ref, data_name):
    if (
        _neutral_record_value(fill, "local_ref") != local_ref
        or _neutral_record_value(fill, "client_order_id") != client_order_id
        or _neutral_record_value(fill, "intent_ref") != intent_ref
        or _neutral_record_value(fill, "data_name") != data_name
    ):
        return None
    try:
        from bt_api_py.broker_event_envelope import neutral_reconciliation_fill_fields
    except ImportError:
        return None
    fields = neutral_reconciliation_fill_fields(
        fill, read_value=_neutral_record_value, read_side=broker._neutral_side_value
    )
    if fields is None:
        return None
    return {
        "kind": "trade",
        "local_ref": local_ref,
        "bt_order_ref": local_ref,
        "client_order_id": client_order_id,
        "intent_ref": intent_ref,
        "order_id": fields["order_id"],
        "trade_id": fields["fill_id"],
        "symbol": fields["symbol"],
        "data_name": data_name,
        "side": fields["side"],
        "size": fields["quantity"],
        "quantity": fields["quantity"],
        "quantity_unit": fields["quantity_unit"],
        "price": fields["price"],
        "fee": fields["fee"],
        "fee_currency": fields["fee_currency"],
        "fee_unit": fields["fee_unit"],
        "timestamp": _neutral_record_value(fill, "timestamp"),
    }


def _reconciliation_positions_match(broker, rows):
    if type(rows) not in (list, tuple):
        return False
    expected = {}
    instruments_by_data = {}
    data_by_instrument = {}
    for row in rows:
        try:
            from bt_api_py.broker_event_envelope import neutral_reconciliation_position_fields
        except ImportError:
            return False
        fields = neutral_reconciliation_position_fields(
            row, read_value=broker._neutral_record_value, read_decimal=broker._neutral_decimal
        )
        if fields is None:
            return False
        data_name, instrument_ref, side, quantity, unit, average_price = fields
        previous_instrument = instruments_by_data.setdefault(data_name, instrument_ref)
        previous_data = data_by_instrument.setdefault(instrument_ref, data_name)
        if previous_instrument != instrument_ref or previous_data != data_name:
            return False
        known_unit = broker._position_quantity_units.get(data_name)
        if known_unit is None or known_unit != unit:
            return False
        price = broker._neutral_decimal(average_price)
        if quantity != 0 and (price is None or price <= 0):
            return False
        key = (data_name, side)
        if key in expected:
            return False
        expected[key] = (quantity, price or Decimal("0"), unit)

    if broker._is_dual_side_mode():
        if any(side == "net" for _, side in expected):
            return False
        local = {}
        for side, store in (("long", broker.long_positions), ("short", broker.short_positions)):
            for data_name, position in store.items():
                local[(str(data_name), side)] = (
                    broker._neutral_decimal(position.size or 0) or Decimal("0"),
                    broker._neutral_decimal(position.price or 0) or Decimal("0"),
                    broker._position_quantity_units.get(str(data_name)),
                )
    else:
        if any(side != "net" for _, side in expected):
            return False
        local = {
            (str(data_name), "net"): (
                broker._neutral_decimal(position.size or 0) or Decimal("0"),
                broker._neutral_decimal(position.price or 0) or Decimal("0"),
                broker._position_quantity_units.get(str(data_name)),
            )
            for data_name, position in broker.positions.items()
        }

    for key in set(expected) | set(local):
        wanted = expected.get(
            key, (Decimal("0"), Decimal("0"), broker._position_quantity_units.get(key[0]))
        )
        actual = local.get(
            key, (Decimal("0"), Decimal("0"), broker._position_quantity_units.get(key[0]))
        )
        if wanted[2] is None or actual[2] != wanted[2]:
            return False
        if not math.isclose(float(wanted[0]), float(actual[0]), rel_tol=1e-10, abs_tol=1e-10):
            return False
        if wanted[0] != 0 and not math.isclose(
            float(wanted[1]), float(actual[1]), rel_tol=1e-9, abs_tol=1e-9
        ):
            return False
    return True


def _apply_neutral_reconciliation_records(broker, snapshot):
    """Map SDK-verified records to BT orders and compare the position book."""
    observations = snapshot.get("orders")
    fills = snapshot.get("fills")
    positions = snapshot.get("positions")
    if (
        type(observations) not in (list, tuple)
        or type(fills) not in (list, tuple)
        or type(positions) not in (list, tuple)
    ):
        return False, "reconciliation_records_missing"

    order_bindings = {}
    updates = []
    for observation in observations:
        update = broker._neutral_order_update(observation)
        local_ref, client_order_id, intent_ref, data_name, order_record = (
            broker._order_observation_parts(observation)
        )
        if update is None:
            return False, "order_observation_incomplete"
        if type(local_ref) is not int or local_ref <= 0:
            if update["terminal_confirmed"] is not True:
                return False, "order_correlation_unresolved"
            order = None
        else:
            order = broker.orders.get(local_ref)
            if order is None:
                if update["terminal_confirmed"] is not True:
                    return False, "order_correlation_unresolved"
            elif broker._position_key(order.data) != data_name:
                return False, "order_feed_binding_mismatch"
            elif update["side"] != ("buy" if order.isbuy() else "sell"):
                return False, "order_side_mismatch"
            elif broker._neutral_decimal(
                update["quantity"], positive=True
            ) != broker._neutral_decimal(abs(order.size), positive=True):
                return False, "order_quantity_mismatch"
        neutral_order_id = broker._neutral_record_value(order_record, "order_id")
        instrument_ref = broker._neutral_record_value(order_record, "instrument_ref")
        intent_order_id = (str(instrument_ref or ""), str(neutral_order_id or ""))
        if not intent_order_id[0] or not intent_order_id[1] or intent_order_id in order_bindings:
            return False, "order_observation_ambiguous"
        update["intent_ref"] = intent_ref
        update["instrument_ref"] = broker._neutral_record_value(order_record, "instrument_ref")
        order_bindings[intent_order_id] = {
            "order": order,
            "client_order_id": client_order_id,
            "intent_ref": intent_ref,
            "local_ref": local_ref,
            "data_name": data_name,
            "record": order_record,
            "update": update,
        }
        if order is not None:
            updates.append((order, update))

    fill_updates = []
    filled_totals = collections.defaultdict(Decimal)
    seen_fill_ids = set()
    for fill in fills:
        fill_order_id = broker._neutral_record_value(fill, "order_id")
        fill_instrument_ref = broker._neutral_record_value(fill, "instrument_ref")
        fill_key = (str(fill_instrument_ref or ""), str(fill_order_id or ""))
        binding = order_bindings.get(fill_key) if fill_order_id not in (None, "") else None
        if binding is None:
            return False, "fill_correlation_unresolved"
        fill_id = broker._neutral_record_value(fill, "fill_id")
        fill_quantity = broker._neutral_decimal(
            broker._neutral_record_value(fill, "quantity"), positive=True
        )
        fill_price = broker._neutral_decimal(
            broker._neutral_record_value(fill, "price"), positive=True
        )
        parent = binding["record"]
        if (
            type(fill_id) is not str
            or not fill_id
            or fill_id in seen_fill_ids
            or broker._neutral_record_value(fill, "client_order_id") != binding["client_order_id"]
            or broker._neutral_record_value(fill, "intent_ref") != binding["intent_ref"]
            or broker._neutral_record_value(fill, "local_ref") != binding["local_ref"]
            or broker._neutral_record_value(fill, "data_name") != binding["data_name"]
            or broker._neutral_record_value(fill, "instrument_ref")
            != broker._neutral_record_value(parent, "instrument_ref")
            or broker._neutral_record_value(fill, "symbol")
            != broker._neutral_record_value(parent, "symbol")
            or broker._neutral_record_value(fill, "side")
            != broker._neutral_record_value(parent, "side")
            or broker._neutral_record_value(fill, "quantity_unit")
            != broker._neutral_record_value(parent, "quantity_unit")
            or fill_quantity is None
            or fill_price is None
        ):
            return False, "fill_identity_or_quantity_mismatch"
        seen_fill_ids.add(fill_id)
        filled_totals[fill_key] += fill_quantity
        update = broker._neutral_fill_update(
            fill,
            binding["local_ref"],
            binding["client_order_id"],
            binding["intent_ref"],
            binding["data_name"],
        )
        if update is None:
            return False, "fill_observation_incomplete"
        if binding["order"] is not None:
            fill_updates.append((binding["order"], update))

    for order_id, binding in order_bindings.items():
        expected = broker._neutral_decimal(
            broker._neutral_record_value(binding["record"], "filled_quantity")
        )
        if expected is None or expected != filled_totals[order_id]:
            return False, "order_fill_coverage_mismatch"
        status = binding["update"]["status"]
        quantity = broker._neutral_decimal(binding["update"]["quantity"], positive=True)
        if status == "accepted" and expected != 0:
            return False, "open_order_has_fill"
        if status == "partial" and not (0 < expected < quantity):
            return False, "partial_order_fill_mismatch"
        if status == "completed" and expected != quantity:
            return False, "completed_order_fill_mismatch"

    for order, update in fill_updates:
        outcome = broker._apply_trade_update(update, defer_unmatched=False)
        if outcome not in {"applied", "ignored"}:
            return False, "fill_projection_unresolved"
    for order, update in updates:
        broker._apply_order_update(update, from_query=True)
    if broker._pending_trade_updates:
        return False, "pending_trade_updates"
    if any(
        order.alive() and bool(broker._order_info_get(order, "execution_unknown", False))
        for order in broker.orders.values()
    ):
        return False, "local_order_not_terminal"
    if not broker._reconciliation_positions_match(positions):
        return False, "position_snapshot_mismatch"
    return True, None


def get_execution_reconciliation_state(broker):
    """Return the provider-neutral execution reconciliation barrier state."""
    return {
        "required": bool(broker._execution_reconciliation_required),
        "complete": not broker._execution_reconciliation_required,
        "consecutive_complete_rounds": int(broker._execution_reconciliation_rounds),
        "required_rounds": 2,
        "consistency_digest": broker._execution_reconciliation_consistency_digest,
        "snapshot_id": broker._execution_reconciliation_snapshot_id,
        "event_epoch": broker._execution_reconciliation_event_epoch,
        "reason": broker._execution_reconciliation_reason,
    }


def record_reconciliation(broker, snapshot):
    """Advance the reopen barrier only from SDK-proven neutral snapshots."""
    if not isinstance(snapshot, Mapping) or snapshot.get("complete") is not True:
        broker._reset_execution_reconciliation_rounds("reconciliation_evidence_incomplete")
        return broker.get_execution_reconciliation_state()
    if snapshot.get("safe_to_resume") is not True:
        reason = snapshot.get("reason")
        broker._reset_execution_reconciliation_rounds(
            reason if isinstance(reason, str) and reason else "reconciliation_not_safe"
        )
        return broker.get_execution_reconciliation_state()
    consistency_digest = snapshot.get("consistency_digest")
    snapshot_id = snapshot.get("snapshot_id")
    if (
        type(consistency_digest) is not str
        or not consistency_digest
        or consistency_digest != consistency_digest.strip()
        or type(snapshot_id) is not str
        or not snapshot_id
        or snapshot_id != snapshot_id.strip()
    ):
        broker._reset_execution_reconciliation_rounds("reconciliation_proof_incomplete")
        return broker.get_execution_reconciliation_state()
    if broker._pending_trade_updates:
        broker._reset_execution_reconciliation_rounds("pending_trade_updates")
        return broker.get_execution_reconciliation_state()

    same_snapshot = (
        broker._execution_reconciliation_consistency_digest == consistency_digest
        and broker._execution_reconciliation_round_event_epoch
        == broker._execution_reconciliation_event_epoch
    )
    if same_snapshot and broker._execution_reconciliation_snapshot_id == snapshot_id:
        broker._execution_reconciliation_reason = "reconciliation_snapshot_replayed"
        return broker.get_execution_reconciliation_state()
    broker._execution_reconciliation_rounds = (
        broker._execution_reconciliation_rounds + 1 if same_snapshot else 1
    )
    broker._execution_reconciliation_consistency_digest = consistency_digest
    broker._execution_reconciliation_snapshot_id = snapshot_id
    broker._execution_reconciliation_round_event_epoch = (
        broker._execution_reconciliation_event_epoch
    )
    broker._execution_reconciliation_reason = "awaiting_second_consistent_snapshot"
    if broker._execution_reconciliation_rounds < 2:
        return broker.get_execution_reconciliation_state()

    mapped, reason = broker._apply_neutral_reconciliation_records(snapshot)
    if not mapped:
        broker._reset_execution_reconciliation_rounds(reason or "reconciliation_mapping_failed")
        return broker.get_execution_reconciliation_state()
    broker._execution_reconciliation_required = False
    broker._execution_reconciliation_reason = "two_sdk_verified_snapshots_agree"
    return broker.get_execution_reconciliation_state()


def reconcile_execution(broker, *, timeout=5.0):
    """Read one provider-neutral, SDK-verified execution snapshot."""
    method = getattr(broker.store, "reconciliation_snapshot", None)
    if not callable(method):
        broker._reset_execution_reconciliation_rounds("reconciliation_unsupported")
        return broker.get_execution_reconciliation_state()
    try:
        snapshot = method(timeout=timeout)
    except Exception as exc:
        from ._broker_projection import _safe_log

        _safe_log("warning", "btapibroker: execution snapshot failed")
        broker._sanitize_exception(exc)
        broker._reset_execution_reconciliation_rounds(
            broker._safe_exception_code(exc, "reconciliation_failed")
        )
        return broker.get_execution_reconciliation_state()
    state = broker.record_reconciliation(snapshot)
    if isinstance(snapshot, Mapping):
        state["snapshot"] = deepcopy(broker._redact_runtime_value(snapshot))
    return state


def request_reconciliation(broker, callback=None, *, correlation=None, timeout=5.0):
    """Queue provider-neutral reconciliation and deliver on the Broker thread."""
    if callback is not None and not callable(callback):
        return {"queued": False, "error_code": "reconciliation_callback_not_callable"}
    callbacks = [callback] if callback is not None else []
    if callback is None:
        cerebro = getattr(broker, "cerebro", None)
        for strategy in getattr(cerebro, "runningstrats", ()) or ():
            notifier = getattr(strategy, "notify_reconciliation", None)
            if callable(notifier):
                callbacks.append(notifier)
    for notifier in callbacks:
        if notifier not in broker._execution_reconciliation_callbacks:
            broker._execution_reconciliation_callbacks.append(notifier)
    if broker._execution_reconciliation_pending:
        return {"queued": True, "status": "already_pending"}
    method = getattr(broker.store, "enqueue_reconciliation", None)
    if not callable(method):
        broker._execution_reconciliation_callbacks.clear()
        return {"queued": False, "error_code": "reconciliation_unsupported"}
    try:
        receipt = method(correlation=correlation, timeout=max(float(timeout), 0.0))
    except Exception as exc:
        from ._broker_projection import _safe_log

        _safe_log("warning", "btapibroker: reconciliation enqueue failed")
        broker._sanitize_exception(exc)
        broker._execution_reconciliation_callbacks.clear()
        return {
            "queued": False,
            "error_code": broker._safe_exception_code(exc, "reconciliation_request_failed"),
        }
    safe_receipt = deepcopy(broker._redact_runtime_value(receipt))
    broker._execution_reconciliation_pending = bool(
        isinstance(safe_receipt, dict) and safe_receipt.get("queued") is True
    )
    if not broker._execution_reconciliation_pending:
        broker._execution_reconciliation_callbacks.clear()
    return safe_receipt


def get_last_reconciliation_result(broker):
    """Return the most recent callback-safe result without issuing a read."""
    return deepcopy(broker._redact_runtime_value(broker._last_execution_reconciliation_result))


def _reconciliation_callback_snapshot(broker, snapshot, state):
    """Attach BT-local diagnostics without adding provider-specific evidence."""
    result = deepcopy(broker._redact_runtime_value(snapshot))
    local_active = sum(1 for order in broker.orders.values() if order.alive())
    local_unknown = sum(
        1
        for order in broker.orders.values()
        if bool(broker._order_info_get(order, "execution_unknown", False))
    )
    result.update(
        local_active_order_count=local_active,
        local_unknown_order_count=local_unknown,
        broker_reconciliation_state=deepcopy(state),
    )
    return result
