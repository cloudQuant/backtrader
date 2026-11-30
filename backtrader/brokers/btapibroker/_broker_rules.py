"""Broker parameter, execution-rule and local error/notification projections.

The SDK retains neutral rules and provider evidence. These helpers preserve
Backtrader's parameter descriptors, local validation and finite error mapping;
no missing evidence is converted into write authorization.
"""

from __future__ import annotations

from decimal import Decimal

from . import _btapi_reconciliation as _reconciliation
from ...position import (
    POSITION_MODE_DUAL_SIDE,
    normalize_order_position_meta,
    normalize_position_mode,
)
from ...utils.redaction import redact_diagnostic as _redact_diagnostic
from ._broker_logging import _safe_log


def set_param(broker, name, value, validate=True):
    """Override :meth:`BrokerBase.set_param` for runtime safety parameters.

    The ``position_mode`` parameter is treated specially: it is
    immutable once :meth:`start` has run (frozen via
    :meth:`_freeze_position_mode`), and its raw value is normalized
    through :func:`normalize_position_mode` so that the broker
    always stores one of the canonical ``"net"`` /
    ``"dual_side"`` strings.

    Args:
        name: Name of the parameter to set.
        value: New value for the parameter. For ``position_mode`` the
            value is normalized before being applied.
        validate: When ``True`` (default), delegate to the base class
            so that the registered validator runs. Set to ``False``
            to bypass validation (used internally when applying
            normalized values).

    Returns:
        The return value of :meth:`BrokerBase.set_param` after the
        value has been applied.

    Raises:
        ValueError: If a startup-frozen safety parameter is changed after
            :meth:`start`.
    """
    if name == "position_mode":
        broker._ensure_position_mode_mutable()
        value = normalize_position_mode(value)
    if name == "market_data_only":
        if not isinstance(value, bool):
            raise ValueError("market_data_only must be a boolean")
        if (
            getattr(broker, "_startup_ready", False)
            or getattr(broker, "_live_started", False)
            or getattr(broker, "_market_data_only_mode_frozen", False)
        ):
            raise ValueError("market_data_only is frozen after broker startup")
    if name == "startup_account_state" and getattr(broker, "_startup_ready", False):
        raise ValueError("startup_account_state is frozen after broker startup")
    if name == "position_sync_policy":
        if value not in {"periodic", "startup"}:
            raise ValueError("position_sync_policy must be periodic or startup")
        if getattr(broker, "_positions_snapshot_loaded", False):
            raise ValueError("position_sync_policy is frozen after initial position sync")
    from ...parameters import ParameterizedBase

    result = ParameterizedBase.set_param(broker, name, value, validate=validate)
    if name == "market_data_only" and value:
        broker._trading_enabled = False
    if name == "startup_account_state":
        broker._startup_account_state_evidence = broker._normalise_startup_account_state(value)
    return result


def _freeze_position_mode(broker, reason):
    broker._position_mode_frozen = True
    broker._position_mode_frozen_reason = reason


def _ensure_position_mode_mutable(broker):
    if getattr(broker, "_position_mode_frozen", False):
        raise ValueError(
            "position_mode is frozen after "
            f"{broker._position_mode_frozen_reason} and cannot be changed at runtime"
        )


def _is_dual_side_mode(broker):
    return normalize_position_mode(broker.get_param("position_mode")) == POSITION_MODE_DUAL_SIDE


def _uses_async_commands(broker):
    return bool(getattr(broker.store, "uses_async_commands", False))


def _is_market_data_only(broker):
    """Return whether this broker instance must remain observation-only."""
    return bool(broker.get_param("market_data_only"))


def _normalise_startup_account_state(value):
    if value is None:
        # No evidence was supplied: the summary is fixed and needs no SDK import, so a
        # broker can be constructed where the optional SDK is not installed. It equals
        # what bt_api_py.startup_recovery returns for None (a test compares the two).
        return {
            "provided": False,
            "validation_status": "not_provided",
            "is_final_state": False,
            "proves_nonflat": False,
            "requires_nonflat": False,
            "nonzero_position_record_count": None,
            "gross_position_lots": None,
            "active_orders_count": None,
            "validation_errors": [],
        }
    from bt_api_py.startup_recovery import normalise_startup_account_state

    return normalise_startup_account_state(
        value, on_unreadable=lambda: _safe_log("warning", "btapibroker:881 fallback on Exception")
    )


def supports_position_mode(broker, mode):
    """Return whether the broker can operate in the requested position mode.

    Any non-dual-side mode (``"net"`` or its aliases) is always
    supported because it does not require special handling from the
    underlying store. Dual-side mode is supported when:

    * the underlying store advertises it via
      ``store.supports_position_mode("dual_side")``, or
    * the broker can maintain separate long and short Backtrader ledgers.

    Args:
        mode: Position mode to check. Any value accepted by
            :func:`normalize_position_mode` may be passed.

    Returns:
        bool: ``True`` if the broker can run in ``mode``, ``False``
        otherwise.
    """
    mode = normalize_position_mode(mode)
    if bool(getattr(broker.store, "_service_read_only", False)):
        supports = getattr(broker.store, "supports_position_mode", None)
        return bool(callable(supports) and supports(mode))
    if mode != POSITION_MODE_DUAL_SIDE:
        return True
    if broker.store is not None and hasattr(broker.store, "supports_position_mode"):
        try:
            return bool(broker.store.supports_position_mode(mode))
        except Exception as exc:
            _safe_log("warning", "btapibroker:969 fallback on Exception")
            _safe_log("debug", "Failed to query store position mode capability: %s", exc)
    return True


def _normalize_order_meta(broker, isbuy, kwargs):
    local_kwargs = dict(kwargs)
    position_side = local_kwargs.pop("position_side", None)
    offset = local_kwargs.pop("offset", None)
    broker_mode = normalize_position_mode(broker.get_param("position_mode"))
    requested_mode = local_kwargs.pop("position_mode", None)
    if requested_mode not in (None, "") and normalize_position_mode(requested_mode) != broker_mode:
        raise ValueError("Per-order position_mode conflicts with the broker session")
    position_side, offset = normalize_order_position_meta(
        broker_mode,
        isbuy,
        position_side=position_side,
        offset=offset,
    )
    local_kwargs["position_mode"] = broker_mode
    return position_side, offset, local_kwargs


def _attach_position_meta(order, position_side=None, offset=None, **kwargs):
    if position_side is not None:
        order.addinfo(position_side=position_side)
    if offset is not None:
        order.addinfo(offset=offset)
    if kwargs:
        order.addinfo(**kwargs)
    return order


def _rule_position_quantity(position, *, absolute=False):
    size = _reconciliation._neutral_decimal(getattr(position, "size", None))
    if size is None:
        return None
    if absolute:
        size = abs(size)
    return format(size, "f")


def _execution_rule_position_facts(broker, order):
    """Project BT-local positions as context, never as provider authority."""
    mode = normalize_position_mode(broker.get_param("position_mode"))
    if mode == POSITION_MODE_DUAL_SIDE:
        long_position = broker._get_leg_position(order.data, "long")
        short_position = broker._get_leg_position(order.data, "short")
        net_size = None
        long_size = broker._rule_position_quantity(long_position, absolute=True)
        short_size = broker._rule_position_quantity(short_position, absolute=True)
    else:
        position = broker.getposition(order.data, clone=False)
        net_size = broker._rule_position_quantity(position)
        long_size = None
        short_size = None
    return {
        "position_mode": mode,
        "net_position_size": net_size,
        "long_position_size": long_size,
        "short_position_size": short_size,
        "long_close_today_size": None,
        "long_close_yesterday_size": None,
        "short_close_today_size": None,
        "short_close_yesterday_size": None,
    }


def _bounded_decision_code(value, default):
    if type(value) is not str or not value or len(value) > 128:
        return default
    if not all(character.isalnum() or character in "._:-" for character in value):
        return default
    return value


def _execution_rules_error(broker, order):
    """Require SDK rule and affordability decisions bound by the Store."""
    if broker.store is None:
        return "order_rules_unavailable", "The SDK order-rules port is unavailable"
    evaluate_rules = getattr(broker.store, "evaluate_order_rules", None)
    verify_rules = getattr(broker.store, "verify_order_rules", None)
    evaluate_economics = getattr(broker.store, "evaluate_order_economics", None)
    verify_economics = getattr(broker.store, "verify_order_economics", None)
    if not all(
        callable(method)
        for method in (evaluate_rules, verify_rules, evaluate_economics, verify_economics)
    ):
        return (
            "execution_preflight_unavailable",
            "SDK order rules and economic evidence are required before dispatch",
        )

    current_position = broker._execution_rule_position_facts(order)
    try:
        rules = evaluate_rules(
            order,
            market_instrument_key=None,
            current_position=current_position,
        )
        verified_rules = verify_rules(order, rules)
    except Exception as exc:
        broker._sanitize_exception(exc)
        return (
            "order_rules_unavailable",
            "The SDK could not verify current instrument execution rules",
        )
    if type(verified_rules) is not bool or verified_rules is not True:
        return (
            "order_rules_unverified",
            "The SDK order-rules decision is not bound to this order and session",
        )
    status = getattr(rules, "status", None)
    if status != "accepted":
        code = broker._bounded_decision_code(
            getattr(rules, "reason_code", None),
            "order_rules_unavailable" if status == "unavailable" else "order_rules_rejected",
        )
        return code, "The SDK execution rules did not accept this order"

    offset = getattr(rules, "normalized_offset", None)
    position_side = getattr(rules, "normalized_position_side", None)
    time_in_force = getattr(rules, "normalized_time_in_force", None)
    if (
        offset not in {"open", "close", "close_today", "close_yesterday"}
        or position_side not in {"long", "short"}
        or type(time_in_force) is not str
        or not time_in_force
    ):
        return (
            "order_rules_projection_invalid",
            "The verified SDK decision has no supported neutral order projection",
        )

    try:
        economics = evaluate_economics(order, rules)
        verified_economics = verify_economics(order, economics)
    except Exception as exc:
        broker._sanitize_exception(exc)
        return (
            "order_economics_unavailable",
            "The SDK could not verify current account affordability",
        )
    if type(verified_economics) is not bool or verified_economics is not True:
        return (
            "order_economics_unverified",
            "The SDK affordability decision is not bound to this order and account session",
        )
    economics_status = getattr(economics, "status", None)
    if economics_status != "accepted":
        code = broker._bounded_decision_code(
            getattr(economics, "reason_code", None),
            (
                "order_economics_unavailable"
                if economics_status == "unavailable"
                else "order_economics_rejected"
            ),
        )
        return code, "The SDK affordability decision did not accept this order"

    order.addinfo(
        offset=offset,
        position_side=position_side,
        time_in_force=time_in_force,
    )
    if offset in {"close", "close_today", "close_yesterday"}:
        broker._verified_risk_reducing_orders.add(id(order))
    return None


def _order_type_name(order):
    """Lower-case Backtrader order type name (``limit``, ``market``, ...)."""
    try:
        return str(order.getordername() or "").strip().lower()
    except Exception:
        _safe_log("warning", "btapibroker: order type name unavailable")
        return ""


def _validate_order(broker, order):
    """Validate Backtrader order shape without interpreting venue rules."""
    size = broker._neutral_decimal(getattr(order, "size", None))
    if size is None or size == 0:
        return "invalid_order_size", "Order size must be a finite non-zero amount"
    if broker.p.max_order_size:
        if abs(size) > Decimal(str(broker.p.max_order_size)):
            return "max_order_size_exceeded", "Order exceeds the configured local size cap"
    if broker._order_type_name(order) == "limit":
        raw_price = (
            getattr(order, "price", None)
            if getattr(order, "price", None) is not None
            else getattr(getattr(order, "created", None), "price", None)
        )
        price = broker._neutral_decimal(raw_price)
        if price is None or price <= 0:
            return "invalid_order_price", "Limit order price must be finite and positive"
    return None


def _reject_order(broker, order, error_code, error_msg):
    """Reject an order locally and emit a structured runtime event."""
    broker._verified_risk_reducing_orders.discard(id(order))
    broker._abort_recovery_dispatch(order, "execution_recovery_dispatch_failed")
    error_code = str(broker._redact_runtime_value(error_code))
    error_msg = str(broker._redact_runtime_value(error_msg))
    order.addinfo(error_code=error_code, error_msg=error_msg)
    order.reject(broker)
    broker._clear_order_mappings(order)
    broker.orders[order.ref] = order
    broker.notify(order)
    details = {
        "data_name": broker._position_key(order.data),
        "side": "buy" if order.isbuy() else "sell",
        "size": abs(float(order.size or 0.0)),
        "price": (
            order.price if order.price is not None else getattr(order.created, "price", None)
        ),
    }
    broker._emit_runtime_event(
        "order_reject_local",
        level="ERROR",
        order_ref=order.ref,
        error_code=error_code,
        error_msg=error_msg,
        status="rejected",
        details=details,
    )
    broker._emit_runtime_event(
        "order_validation_rejected",
        level="ERROR",
        order_ref=order.ref,
        error_code=error_code,
        error_msg=error_msg,
        status="rejected",
        details=details,
    )
    return order


def _attach_remote_error_code(broker, order, response):
    """Retain a bounded code from a verified neutral rejection envelope."""
    from bt_api_py.broker_event_envelope import verified_submit_rejection_code

    value = verified_submit_rejection_code(response)
    if value is not None:
        order.addinfo(remote_error_code=value)


def _submit_response_error(broker, response):
    """Project only the Store's already-verified neutral submit result."""
    from bt_api_py.broker_event_envelope import verified_submit_ack_error

    return verified_submit_ack_error(response)


def _emit_runtime_event(broker, event_type, **kwargs):
    """Proxy runtime events through the store notification queue when available."""
    if broker.store is not None and hasattr(broker.store, "emit_runtime_event"):
        return broker.store.emit_runtime_event(event_type, **broker._redact_runtime_value(kwargs))
    return None


def _redact_runtime_value(broker, value):
    """Use Store credential context when available and remain safe standalone."""
    sanitizer = getattr(broker.store, "redact_runtime_value", None)
    if callable(sanitizer):
        try:
            return sanitizer(value)
        except Exception:
            _safe_log("warning", "btapibroker:6018 suppressed Exception")
    return _redact_diagnostic(value)


def _sanitize_exception(broker, exc):
    """Preserve exception type while removing credential-bearing fields."""
    sanitizer = getattr(broker.store, "sanitize_exception", None)
    if callable(sanitizer):
        try:
            return sanitizer(exc)
        except Exception:
            _safe_log("warning", "btapibroker:6028 suppressed Exception")
    try:
        exc.args = tuple(_redact_diagnostic(item) for item in exc.args)
    except Exception:
        _safe_log("warning", "btapibroker:6032 suppressed Exception")
    return exc


def _order_runtime_details(broker, order):
    """Build a stable runtime-event payload for an order object."""
    external_order_id = broker._order_info_get(order, "external_order_id")
    client_order_id = broker._order_info_get(order, "client_order_id")
    return {
        "backtrader_order_ref": getattr(order, "ref", None),
        "external_order_id": external_order_id,
        "client_order_id": client_order_id,
        "data_name": broker._position_key(order.data),
        "side": "buy" if order.isbuy() else "sell",
        "size": abs(float(order.size or 0.0)),
        "price": (
            order.price if order.price is not None else getattr(order.created, "price", None)
        ),
        "status": order.getstatusname(),
    }
