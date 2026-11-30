"""Thin shared Broker base class and unified shutdown summary normalization (T-030/T-031).

Owns ONLY shared broker parameters (never Direct-only parameters from
``direct_params()``), immutable ``LiveRunBinding`` enforcement, and canonical
``get_shutdown_summary()`` normalization aligned with
:mod:`backtrader.live_trading.run_status`.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Dict, FrozenSet, Optional, Tuple

import backtrader.brokers.btapibroker._broker_projection as _broker_projection
import backtrader.brokers.btapibroker._btapi_gateway_events as _gateway_events
import backtrader.brokers.btapibroker._btapi_gateway_notifications as _gateway_notifications
import backtrader.brokers.btapibroker._btapi_gateway_stream as _gateway_stream
import backtrader.brokers.btapibroker._btapi_owner_fence as _owner_fence
import backtrader.brokers.btapibroker._btapi_reconciliation as _reconciliation
import backtrader.brokers.btapibroker._btapi_recovery as _recovery
import backtrader.brokers.btapibroker._btapi_strategy_events as _strategy_events
import backtrader.brokers.btapibroker._btapi_strategy_events as _ledger_events
import backtrader.brokers.btapibroker._btapi_strategy_ledger as _strategy_ledger

from ...broker import BrokerBase
from ...stores.btapistore.btapi_composition import LiveRunBinding, verify_run_binding
from ._btapi_direct_mode import direct_params

__all__ = [
    "CANONICAL_SHUTDOWN_OUTCOMES",
    "DIRECT_ONLY_BROKER_PARAM_NAMES",
    "SHARED_BTAPI_BROKER_PARAMS",
    "BaseBtApiBroker",
    "normalize_shutdown_summary",
]

SHARED_BTAPI_BROKER_PARAMS: Tuple[Tuple[str, Any], ...] = (
    ("store", None),
    ("cash", 0.0),
    ("value", None),
    ("account_refresh_interval", 1.0),
    ("positions_refresh_interval", 1.0),
    ("position_sync_policy", "periodic"),
    ("position_audit_interval", 0.0),
    ("open_orders_refresh_interval", 1.0),
    ("cancel_wait_remote", False),
    ("cancel_confirmation_timeout", 1.0),
    ("cancel_retry_max_attempts", 3),
    ("reconcile_retry_max_attempts", 3),
    ("reconcile_retry_backoff", 0.05),
    ("force_refresh_queries", True),
    ("max_order_size", 0),
    ("pending_trade_update_limit", 256),
    ("position_mode", "net"),
    ("sdk_preflight", True),
    ("shutdown_timeout", 2.0),
    ("flatten_on_stop", True),
    ("market_data_only", False),
    ("startup_account_state", None),
    ("approval_expires_at_utc", None),
    ("approval_max_order_count", None),
    ("execution_recovery", None),
)


CANONICAL_SHUTDOWN_OUTCOMES: FrozenSet[str] = frozenset(
    {
        "STOPPED",
        "STOPPED_WITH_WORKING_ORDERS",
        "STOPPED_WITH_WRITE_IN_FLIGHT",
        "UNKNOWN",
        "BLOCKED",
        "CRASHED",
        "KILLED",
    }
)


def normalize_shutdown_summary(
    summary: Any, *, mode: Optional[str] = None
) -> Optional[Dict[str, Any]]:
    """Normalize a Direct or Gateway broker shutdown summary into canonical run_status vocabulary.

    Lifts and supersedes the example-local ``gateway_client_runner.contract_broker_summary``
    bridge (T-031 / R62S-10). Never upgrades an unproven or incomplete stop to ``STOPPED``.
    """
    if not isinstance(summary, Mapping):
        return None
    translated: Dict[str, Any] = dict(summary)
    if mode is not None:
        translated.setdefault("mode", mode)

    status = translated.get("status")
    has_gateway_fields = (
        mode == "gateway"
        or "gateway_status" in translated
        or "gateway_working_orders" in translated
    )

    if has_gateway_fields:
        working = translated.get("gateway_working_orders")
        working_map = working if isinstance(working, Mapping) else None
        unresolved = (
            working_map.get("unresolved_working_orders") if working_map is not None else None
        )
        gateway_status = translated.get("gateway_status", status)
        translated["gateway_status"] = gateway_status
        market_data_only = translated.get("market_data_only") is True

        if type(unresolved) is int and unresolved > 0:
            translated["status"] = "STOPPED_WITH_WORKING_ORDERS"
            translated["unresolved_working_orders"] = unresolved
            return translated
        if translated.get("write_in_flight") is True or status == "STOPPED_WITH_WRITE_IN_FLIGHT":
            translated["status"] = "STOPPED_WITH_WRITE_IN_FLIGHT"
            return translated
        if gateway_status == "PASS" and unresolved == 0:
            translated["status"] = "STOPPED"
            return translated
        if (
            market_data_only
            and gateway_status == "OBSERVATION_ONLY"
            and not unresolved
            and translated.get("active_order_count") == 0
        ):
            translated["status"] = "STOPPED"
            return translated
        if status in CANONICAL_SHUTDOWN_OUTCOMES and gateway_status in (None, status):
            return translated
        translated["status"] = "UNKNOWN"
        return translated

    # Direct / generic path
    if status == "NOT_STARTED":
        return translated
    if status in CANONICAL_SHUTDOWN_OUTCOMES:
        return translated
    if translated.get("write_in_flight") is True:
        translated["status"] = "STOPPED_WITH_WRITE_IN_FLIGHT"
        return translated
    unresolved_direct = translated.get("unresolved_working_orders")
    if type(unresolved_direct) is int and unresolved_direct > 0:
        translated["status"] = "STOPPED_WITH_WORKING_ORDERS"
        return translated
    if status in ("PASS", "OK", "CLEAN") and unresolved_direct in (0, None):
        translated["status"] = "STOPPED"
        return translated
    translated["status"] = "UNKNOWN"
    return translated


DIRECT_ONLY_BROKER_PARAM_NAMES: FrozenSet[str] = frozenset(name for name, _ in direct_params())


class BaseBtApiBroker(BrokerBase):
    """Shared framework Broker with explicit delegation to function modules."""

    next_without_bar = True
    params = SHARED_BTAPI_BROKER_PARAMS
    _run_binding: Optional[LiveRunBinding] = None

    def __init__(self, **kwargs):
        # Defaults formerly supplied by mixin class attributes are per-Broker
        # state; sharing a mutable recovery registry across instances is not
        # permitted by the function-based design.
        self._gateway_execution_bindings = None
        self._account_owner_fence = None
        self._strategy_notification_recovery = None
        self._strategy_notification_recovery_states = None
        self._direct_strategy_event_feeds = None
        self._direct_strategy_ledger = None
        _broker_projection.__init__(self, **kwargs)

    def _direct_active(self):
        return False

    def _direct_owns_stop(self):
        return False

    def _direct_selected(self):
        return False

    def _direct_start(self):
        raise RuntimeError("direct mode requires DirectBtApiBroker")

    def _direct_stop(self):
        raise RuntimeError("direct mode requires DirectBtApiBroker")

    def _direct_execution_routing(self):
        return None

    def _direct_data_started(self, data):
        raise RuntimeError("direct mode requires DirectBtApiBroker")

    @property
    def run_binding(self):
        return self._run_binding

    @property
    def live_mode(self):
        if self._run_binding is not None:
            return self._run_binding.mode
        store = getattr(self, "store", None)
        return getattr(store, "live_mode", None) if store is not None else None

    @property
    def is_direct_mode(self):
        return self.live_mode == "direct"

    @property
    def is_gateway_mode(self):
        return self.live_mode == "gateway"

    def verify_run_binding_for(self, expected: LiveRunBinding) -> None:
        verify_run_binding(expected, self._run_binding)

    def _gateway_check_live_scope(self, binding):
        return _gateway_notifications._gateway_check_live_scope(self, binding)

    def _gateway_stop_working_orders(self):
        return _gateway_stream._gateway_stop_working_orders(self)

    def gateway_risk_summary(self):
        return _gateway_stream.gateway_risk_summary(self)

    def _gateway_auto_bind(self, strategy=None):
        return _gateway_stream._gateway_auto_bind(self, strategy)

    def _gateway_position_view(self, data, side):
        return _gateway_stream._gateway_position_view(self, data, side)

    def _gateway_stream_check(self, binding):
        return _gateway_stream._gateway_stream_check(self, binding)

    def _gateway_submit_order(self, order):
        return _gateway_stream._gateway_submit_order(self, order)

    def _gateway_cancel_order(self, order):
        return _gateway_stream._gateway_cancel_order(self, order)

    def _gateway_stream_next(self):
        return _gateway_stream._gateway_stream_next(self)

    def _poll_gateway_execution_events(self):
        return _gateway_events._poll_gateway_execution_events(self)

    def _gateway_previous_process_duplicate(self, order, event_id):
        return _gateway_events._gateway_previous_process_duplicate(self, order, event_id)

    def get_shutdown_summary(self):
        return _broker_projection.get_shutdown_summary(self)

    def get_futures_contracts(
        self, route, exchange_id, product_id, *, environment, allow_reference=False, **limits
    ):
        return _broker_projection.get_futures_contracts(
            self,
            route,
            exchange_id,
            product_id,
            environment=environment,
            allow_reference=allow_reference,
            **limits,
        )

    def get_main_contract(self, *args, **kwargs):
        return _broker_projection.get_main_contract(self, *args, **kwargs)

    def get_secondary_contract(self, *args, **kwargs):
        return _broker_projection.get_secondary_contract(self, *args, **kwargs)

    def _validate_execution_recovery_startup(self, remote_open_orders):
        return _broker_projection._validate_execution_recovery_startup(self, remote_open_orders)

    def start(self):
        return _broker_projection.start(self)

    def get_execution_recovery(self):
        return _broker_projection.get_execution_recovery(self)

    def abort_execution_recovery(self, reason="execution_recovery_aborted"):
        return _broker_projection.abort_execution_recovery(self, reason)

    def _abort_recovery_dispatch(self, order, reason):
        return _broker_projection._abort_recovery_dispatch(self, order, reason)

    def complete_execution_recovery(self, *, recovery_token_sha256):
        return _broker_projection.complete_execution_recovery(
            self, recovery_token_sha256=recovery_token_sha256
        )

    def _reject_execution_recovery_completion(self, error_code):
        return _broker_projection._reject_execution_recovery_completion(self, error_code)

    def request_execution_recovery_completion(self, callback, *, recovery_token_sha256):
        return _broker_projection.request_execution_recovery_completion(
            self, callback, recovery_token_sha256=recovery_token_sha256
        )

    def _run_sdk_preflight(self):
        return _broker_projection._run_sdk_preflight(self)

    def set_param(self, name, value, validate=True):
        return _broker_projection.set_param(self, name, value, validate)

    def _freeze_position_mode(self, reason):
        return _broker_projection._freeze_position_mode(self, reason)

    def _ensure_position_mode_mutable(self):
        return _broker_projection._ensure_position_mode_mutable(self)

    def _is_dual_side_mode(self):
        return _broker_projection._is_dual_side_mode(self)

    def _uses_async_commands(self):
        return _broker_projection._uses_async_commands(self)

    def _is_market_data_only(self):
        return _broker_projection._is_market_data_only(self)

    @staticmethod
    def _normalise_startup_account_state(value):
        return _broker_projection._normalise_startup_account_state(value)

    def supports_position_mode(self, mode):
        return _broker_projection.supports_position_mode(self, mode)

    def _normalize_order_meta(self, isbuy, kwargs):
        return _broker_projection._normalize_order_meta(self, isbuy, kwargs)

    @staticmethod
    def _attach_position_meta(order, position_side=None, offset=None, **kwargs):
        return _broker_projection._attach_position_meta(order, position_side, offset, **kwargs)

    def _get_leg_store(self, position_side):
        return _broker_projection._get_leg_store(self, position_side)

    def _get_leg_position(self, data, position_side):
        return _broker_projection._get_leg_position(self, data, position_side)

    def _make_signed_position(self, position_side, position):
        return _broker_projection._make_signed_position(self, position_side, position)

    def _apply_signed_position(self, position_side, leg_position, signed_position):
        return _broker_projection._apply_signed_position(
            self, position_side, leg_position, signed_position
        )

    def _sync_net_position(self, data):
        return _broker_projection._sync_net_position(self, data)

    def attach_service_execution_session(self, session):
        return _broker_projection.attach_service_execution_session(self, session)

    def attach_managed_runtime_session(self, session):
        return _broker_projection.attach_managed_runtime_session(self, session)

    @staticmethod
    def _store_shutdown_reserve(store, shutdown_timeout):
        return _broker_projection._store_shutdown_reserve(store, shutdown_timeout)

    def stop(self):
        return _broker_projection.stop(self)

    def _stop_registered_session(self):
        return _broker_projection._stop_registered_session(self)

    def _stop_live_resources(self):
        return _broker_projection._stop_live_resources(self)

    def _stop_service_execution_recovery(self):
        return _broker_projection._stop_service_execution_recovery(self)

    def _stop_market_data_only(self):
        return _broker_projection._stop_market_data_only(self)

    def _wait_and_drain(self, deadline):
        return _broker_projection._wait_and_drain(self, deadline)

    def _submit_known_position_closes(self):
        return _broker_projection._submit_known_position_closes(self)

    def _reconcile_proves_flat(self, result):
        return _broker_projection._reconcile_proves_flat(self, result)

    def _reconcile_proves_clean_execution(self, result):
        return _broker_projection._reconcile_proves_clean_execution(self, result)

    def get_shutdown_state(self):
        return _broker_projection.get_shutdown_state(self)

    def get_market_data_only_audit(self):
        return _broker_projection.get_market_data_only_audit(self)

    def _market_data_only_submit(self, order):
        return _broker_projection._market_data_only_submit(self, order)

    def _market_data_only_cancel(self, order):
        return _broker_projection._market_data_only_cancel(self, order)

    def _record_market_data_only_rejection(self, operation):
        return _broker_projection._record_market_data_only_rejection(self, operation)

    def get_last_reconcile_result(self):
        return _broker_projection.get_last_reconcile_result(self)

    def request_reconcile(self):
        return _broker_projection.request_reconcile(self)

    def get_execution_summary(self):
        return _broker_projection.get_execution_summary(self)

    def _execution_summary_view(self):
        return _broker_projection._execution_summary_view(self)

    @staticmethod
    def _account_risk_snapshot_incomplete(snapshot, error_code):
        return _broker_projection._account_risk_snapshot_incomplete(snapshot, error_code)

    def _account_risk_snapshot_unavailable(self, error_code="account_risk_snapshot_unavailable"):
        return _broker_projection._account_risk_snapshot_unavailable(self, error_code)

    def _get_callback_account_risk_snapshot(self):
        return _broker_projection._get_callback_account_risk_snapshot(self)

    def get_account_risk_snapshot(self):
        return _broker_projection.get_account_risk_snapshot(self)

    def get_order_reconciliation_state(self, order_or_ref):
        return _broker_projection.get_order_reconciliation_state(self, order_or_ref)

    def get_logging_health(self):
        return _broker_projection.get_logging_health(self)

    def get_approval_lease_status(self):
        return _broker_projection.get_approval_lease_status(self)

    def get_strategy_allocation(self, strategy_id):
        return _broker_projection.get_strategy_allocation(self, strategy_id)

    def get_strategy_account_book_view(self, *, strategy_ref, account_ref):
        return _broker_projection.get_strategy_account_book_view(
            self, strategy_ref=strategy_ref, account_ref=account_ref
        )

    def bind_strategy_account_book(self, strategy, *, strategy_ref, account_ref):
        return _broker_projection.bind_strategy_account_book(
            self, strategy, strategy_ref=strategy_ref, account_ref=account_ref
        )

    def bind_direct_strategy_account_book(self, strategy, reader):
        return _broker_projection.bind_direct_strategy_account_book(self, strategy, reader)

    def bind_strategy_execution_group(self, strategy):
        return _broker_projection.bind_strategy_execution_group(self, strategy)

    def submit_group_order(self, strategy, intent):
        return _broker_projection.submit_group_order(self, strategy, intent)

    def query_group_order(self, strategy, group_id):
        return _broker_projection.query_group_order(self, strategy, group_id)

    def submit_group_roll_exit(self, strategy, group_id, source_leg_id, limit_price):
        return _broker_projection.submit_group_roll_exit(
            self, strategy, group_id, source_leg_id, limit_price
        )

    def query_group_roll_exit(self, strategy, action_id):
        return _broker_projection.query_group_roll_exit(self, strategy, action_id)

    def recover_group_order(self, strategy, group_id, cursor=None, *, limit=32):
        return _broker_projection.recover_group_order(self, strategy, group_id, cursor, limit=limit)

    def read_group_residuals(self, strategy, cursor=None, *, limit=32):
        return _broker_projection.read_group_residuals(self, strategy, cursor, limit=limit)

    @property
    def gateway_financial_unavailable(self):
        return _broker_projection.gateway_financial_unavailable(self)

    def getcash(self):
        return _broker_projection.getcash(self)

    def getvalue(self, datas=None):
        return _broker_projection.getvalue(self, datas)

    def getposition(self, data, clone=True, side=None):
        return _broker_projection.getposition(self, data, clone, side)

    def get_strategy_position(self, strategy, data, side=None):
        return _broker_projection.get_strategy_position(self, strategy, data, side)

    def get_strategy_cash(self, strategy, *, currency=None):
        return _broker_projection.get_strategy_cash(self, strategy, currency=currency)

    def get_strategy_value(self, strategy, *, datas=None, currency=None):
        return _broker_projection.get_strategy_value(self, strategy, datas=datas, currency=currency)

    def _gateway_strategy_financial(self, strategy, currency, field):
        return _broker_projection._gateway_strategy_financial(self, strategy, currency, field)

    def execution_position_snapshot(self, data):
        return _broker_projection.execution_position_snapshot(self, data)

    def execution_order_snapshot(self):
        return _broker_projection.execution_order_snapshot(self)

    def get_cached_report_state(self):
        return _broker_projection.get_cached_report_state(self)

    def submit(self, order):
        return _broker_projection.submit(self, order)

    def cancel(self, order):
        return _broker_projection.cancel(self, order)

    def _accept_unknown_submission(self, order, exc, error_code):
        return _broker_projection._accept_unknown_submission(self, order, exc, error_code)

    @staticmethod
    def _safe_exception_code(exc, default):
        return _broker_projection._safe_exception_code(exc, default)

    def _is_risk_reducing_order(self, order):
        return _broker_projection._is_risk_reducing_order(self, order)

    @staticmethod
    def _parse_approval_expiry(value):
        return _broker_projection._parse_approval_expiry(value)

    def _consume_approval_operation(self, order, *, risk_reducing, operation):
        return _broker_projection._consume_approval_operation(
            self, order, risk_reducing=risk_reducing, operation=operation
        )

    def _placement_safety_error(self, order):
        return _broker_projection._placement_safety_error(self, order)

    def next(self):
        return _broker_projection.next(self)

    def _ensure_cancel_deadline(self, order):
        return _broker_projection._ensure_cancel_deadline(self, order)

    def _execution_deadline(self, order):
        return _broker_projection._execution_deadline(self, order)

    def _process_order_deadlines(self):
        return _broker_projection._process_order_deadlines(self)

    def _retry_due_order_actions(self, order, now_ns):
        return _broker_projection._retry_due_order_actions(self, order, now_ns)

    def _schedule_sdk_reconcile(self):
        return _broker_projection._schedule_sdk_reconcile(self)

    def _maybe_audit_positions(self):
        return _broker_projection._maybe_audit_positions(self)

    def _position_audit_diff(self, rows):
        return _broker_projection._position_audit_diff(self, rows)

    def _position_audit_order_error(self, order):
        return _broker_projection._position_audit_order_error(self, order)

    def get_notification(self):
        return _broker_projection.get_notification(self)

    def orderstatus(self, order):
        return _broker_projection.orderstatus(self, order)

    def get_orders_open(self, safe=False):
        return _broker_projection.get_orders_open(self, safe)

    def fetch_open_orders(self):
        return _broker_projection.fetch_open_orders(self)

    def get_open_orders(self):
        return _broker_projection.get_open_orders(self)

    def getopenorders(self):
        return _broker_projection.getopenorders(self)

    def buy(
        self,
        owner,
        data,
        size,
        price=None,
        plimit=None,
        exectype=None,
        valid=None,
        tradeid=0,
        oco=None,
        trailamount=None,
        trailpercent=None,
        parent=None,
        transmit=True,
        histnotify=False,
        _checksubmit=True,
        **kwargs,
    ):
        return _broker_projection.buy(
            self,
            owner,
            data,
            size,
            price,
            plimit,
            exectype,
            valid,
            tradeid,
            oco,
            trailamount,
            trailpercent,
            parent,
            transmit,
            histnotify,
            _checksubmit,
            **kwargs,
        )

    def sell(
        self,
        owner,
        data,
        size,
        price=None,
        plimit=None,
        exectype=None,
        valid=None,
        tradeid=0,
        oco=None,
        trailamount=None,
        trailpercent=None,
        parent=None,
        transmit=True,
        histnotify=False,
        _checksubmit=True,
        **kwargs,
    ):
        return _broker_projection.sell(
            self,
            owner,
            data,
            size,
            price,
            plimit,
            exectype,
            valid,
            tradeid,
            oco,
            trailamount,
            trailpercent,
            parent,
            transmit,
            histnotify,
            _checksubmit,
            **kwargs,
        )

    def notify(
        self,
        order,
        *,
        recovery_receipt_id=None,
        recovery_restore_only=False,
        recovery_fill_projection=None,
    ):
        return _broker_projection.notify(
            self,
            order,
            recovery_receipt_id=recovery_receipt_id,
            recovery_restore_only=recovery_restore_only,
            recovery_fill_projection=recovery_fill_projection,
        )

    def data_started(self, data):
        return _broker_projection.data_started(self, data)

    def disable_trading(self, reason="manual"):
        return _broker_projection.disable_trading(self, reason)

    def enable_trading(self, reason="manual"):
        return _broker_projection.enable_trading(self, reason)

    def pause_strategy(self, reason="manual"):
        return _broker_projection.pause_strategy(self, reason)

    def resume_strategy(self, reason="manual"):
        return _broker_projection.resume_strategy(self, reason)

    def force_logout(self, reason="manual"):
        return _broker_projection.force_logout(self, reason)

    def batch_cancel(self, orders=None):
        return _broker_projection.batch_cancel(self, orders)

    def _batch_cancel_candidates(self, orders=None):
        return _broker_projection._batch_cancel_candidates(self, orders)

    @classmethod
    def _remote_order_id(cls, item):
        return _broker_projection._remote_order_id(cls, item)

    @classmethod
    def _remote_external_order_id(cls, update):
        return _broker_projection._remote_external_order_id(cls, update)

    @classmethod
    def _remote_client_order_id(cls, update):
        return _broker_projection._remote_client_order_id(cls, update)

    @staticmethod
    def _remote_order_data_name(item):
        return _broker_projection._remote_order_data_name(item)

    def _remote_order_details(self, item):
        return _broker_projection._remote_order_details(self, item)

    def _cancel_remote_open_order(self, item):
        return _broker_projection._cancel_remote_open_order(self, item)

    def _refresh_account(self, force=False, raise_errors=False):
        return _broker_projection._refresh_account(self, force, raise_errors)

    def _sync_positions(self, force=False, raise_errors=False):
        return _broker_projection._sync_positions(self, force, raise_errors)

    def _sync_one_position(
        self, item, synced, long_synced, short_synced, key=None, quantity_units=None
    ):
        return _broker_projection._sync_one_position(
            self, item, synced, long_synced, short_synced, key, quantity_units
        )

    def _tracked_position_alias_map(self):
        return _broker_projection._tracked_position_alias_map(self)

    @classmethod
    def _position_row_canonical_key(cls, item, alias_map):
        return _broker_projection._position_row_canonical_key(cls, item, alias_map)

    @classmethod
    def _position_row_key(cls, item):
        return _broker_projection._position_row_key(cls, item)

    def _sync_remote_open_orders(self, force=False, raise_errors=False):
        return _broker_projection._sync_remote_open_orders(self, force, raise_errors)

    @staticmethod
    def _should_refresh(last_refresh, interval):
        return _broker_projection._should_refresh(last_refresh, interval)

    @staticmethod
    def _position_key(data):
        return _broker_projection._position_key(data)

    @staticmethod
    def _rule_position_quantity(position, *, absolute=False):
        return _broker_projection._rule_position_quantity(position, absolute=absolute)

    def _execution_rule_position_facts(self, order):
        return _broker_projection._execution_rule_position_facts(self, order)

    @staticmethod
    def _bounded_decision_code(value, default):
        return _broker_projection._bounded_decision_code(value, default)

    def _execution_rules_error(self, order):
        return _broker_projection._execution_rules_error(self, order)

    @staticmethod
    def _order_type_name(order):
        return _broker_projection._order_type_name(order)

    def _validate_order(self, order):
        return _broker_projection._validate_order(self, order)

    def _reject_order(self, order, error_code, error_msg):
        return _broker_projection._reject_order(self, order, error_code, error_msg)

    @classmethod
    def _attach_remote_error_code(cls, order, response):
        return _broker_projection._attach_remote_error_code(cls, order, response)

    @classmethod
    def _submit_response_error(cls, response):
        return _broker_projection._submit_response_error(cls, response)

    def _emit_runtime_event(self, event_type, **kwargs):
        return _broker_projection._emit_runtime_event(self, event_type, **kwargs)

    def _redact_runtime_value(self, value):
        return _broker_projection._redact_runtime_value(self, value)

    def _sanitize_exception(self, exc):
        return _broker_projection._sanitize_exception(self, exc)

    def _order_runtime_details(self, order):
        return _broker_projection._order_runtime_details(self, order)

    def _drain_store_updates(self):
        return _broker_projection._drain_store_updates(self)

    def _apply_broker_update_row(self, update):
        return _broker_projection._apply_broker_update_row(self, update)

    def _apply_command_completion(self, update):
        return _broker_projection._apply_command_completion(self, update)

    def _apply_order_reconciliation_completion(self, update):
        return _broker_projection._apply_order_reconciliation_completion(self, update)

    def _apply_reconcile_read_model(self, snapshot):
        return _broker_projection._apply_reconcile_read_model(self, snapshot)

    def _retry_delay_ns(self, attempts):
        return _broker_projection._retry_delay_ns(self, attempts)

    def _schedule_order_reconcile_retry(self, order, reason):
        return _broker_projection._schedule_order_reconcile_retry(self, order, reason)

    def _schedule_cancel_retry(self, order, reason, *, immediate=False):
        return _broker_projection._schedule_cancel_retry(self, order, reason, immediate=immediate)

    def _request_order_reconcile(self, order):
        return _broker_projection._request_order_reconcile(self, order)

    @classmethod
    def _iter_broker_update_rows(cls, update):
        return _broker_projection._iter_broker_update_rows(cls, update)

    def _trade_dedupe_key(self, update, order=None):
        return _broker_projection._trade_dedupe_key(self, update, order)

    def _trade_update_details(self, update, order=None, **extra):
        return _broker_projection._trade_update_details(self, update, order, **extra)

    @staticmethod
    def _order_remaining_qty(order):
        return _broker_projection._order_remaining_qty(order)

    @classmethod
    def _is_confirmed_terminal_order_response(cls, response):
        return _broker_projection._is_confirmed_terminal_order_response(cls, response)

    def _order_is_uncertain(self, order):
        return _broker_projection._order_is_uncertain(self, order)

    def _has_non_cancel_uncertainty_flag(self, order):
        return _broker_projection._has_non_cancel_uncertainty_flag(self, order)

    def _mark_cancel_execution_unknown(self, order, **extra_info):
        return _broker_projection._mark_cancel_execution_unknown(self, order, **extra_info)

    def _cancel_rejection_unknown_clear_fields(self, order):
        return _broker_projection._cancel_rejection_unknown_clear_fields(self, order)

    def _apply_managed_submit_projection(self, order, response):
        return _broker_projection._apply_managed_submit_projection(self, order, response)

    def refresh_managed_orders(self, *, limit=32):
        return _broker_projection.refresh_managed_orders(self, limit=limit)

    def _bind_managed_external_order_id(self, order, projection):
        return _broker_projection._bind_managed_external_order_id(self, order, projection)

    def _apply_managed_cancel_projection(self, order, response):
        return _broker_projection._apply_managed_cancel_projection(self, order, response)

    def _apply_managed_record(self, order, projection):
        return _broker_projection._apply_managed_record(self, order, projection)

    def apply_confirmed_terminal_observation(self, order, observation, *, source=None):
        return _broker_projection.apply_confirmed_terminal_observation(
            self, order, observation, source=source
        )

    def _pending_trade_update_limit(self):
        return _broker_projection._pending_trade_update_limit(self)

    def _defer_trade_update(self, update):
        return _broker_projection._defer_trade_update(self, update)

    def _retry_pending_trade_updates(self):
        return _broker_projection._retry_pending_trade_updates(self)

    def _apply_order_update(self, update, *, from_query=False, from_store_callback=False):
        return _broker_projection._apply_order_update(
            self, update, from_query=from_query, from_store_callback=from_store_callback
        )

    def _apply_trade_terminal_status(self, order, update, status):
        return _broker_projection._apply_trade_terminal_status(self, order, update, status)

    @staticmethod
    def _normalize_remote_order_status(status):
        return _broker_projection._normalize_remote_order_status(status)

    def _apply_trade_from_order_update(self, order, update, *, managed_route=False):
        return _broker_projection._apply_trade_from_order_update(
            self, order, update, managed_route=managed_route
        )

    def _apply_trade_update(
        self, update, *, defer_unmatched=True, from_cumulative_status=False, position_override=None
    ):
        return _broker_projection._apply_trade_update(
            self,
            update,
            defer_unmatched=defer_unmatched,
            from_cumulative_status=from_cumulative_status,
            position_override=position_override,
        )

    def _apply_trade_update_impl(
        self, update, *, defer_unmatched=True, from_cumulative_status=False, position_override=None
    ):
        return _broker_projection._apply_trade_update_impl(
            self,
            update,
            defer_unmatched=defer_unmatched,
            from_cumulative_status=from_cumulative_status,
            position_override=position_override,
        )

    def _remember_applied_fill(self, trade_key, order, quantity, price, update):
        return _broker_projection._remember_applied_fill(
            self, trade_key, order, quantity, price, update
        )

    def _apply_repeated_fill_fee(self, trade_key, update):
        return _broker_projection._apply_repeated_fill_fee(self, trade_key, update)

    def _record_provider_fee(self, order, update, amount):
        return _broker_projection._record_provider_fee(self, order, update, amount)

    def _block_trade_identity_mismatch(self, order, update, error_code, error_msg):
        return _broker_projection._block_trade_identity_mismatch(
            self, order, update, error_code, error_msg
        )

    def _freeze_order_execution_contract(self, order, *, replace=False):
        return _broker_projection._freeze_order_execution_contract(self, order, replace=replace)

    def _trade_position_identity_error(self, order, update):
        return _broker_projection._trade_position_identity_error(self, order, update)

    def _set_status_after_fill(self, order):
        return _broker_projection._set_status_after_fill(self, order)

    def _apply_dual_side_trade_update(self, order, update, fill_qty, fill_price):
        return _broker_projection._apply_dual_side_trade_update(
            self, order, update, fill_qty, fill_price
        )

    def _apply_error_update(self, update):
        return _broker_projection._apply_error_update(self, update)

    def _clear_order_mappings(self, order):
        return _broker_projection._clear_order_mappings(self, order)

    def _client_ref_scope(self, *, order=None, update=None):
        return _broker_projection._client_ref_scope(self, order=order, update=update)

    def _remember_client_ref(self, order, order_ref, update=None):
        return _broker_projection._remember_client_ref(self, order, order_ref, update)

    def _order_for_client_ref(self, order_ref, update=None):
        return _broker_projection._order_for_client_ref(self, order_ref, update)

    def _lookup_order(self, update):
        return _broker_projection._lookup_order(self, update)

    def _prepare_order_correlation(self, order):
        return _broker_projection._prepare_order_correlation(self, order)

    def _verify_order_response(self, correlation, response):
        return _broker_projection._verify_order_response(self, correlation, response)

    def _verify_order_reconciliation(self, correlation, response):
        return _broker_projection._verify_order_reconciliation(self, correlation, response)

    def _verify_reconciliation_snapshot(self, response):
        return _broker_projection._verify_reconciliation_snapshot(self, response)

    def _verify_cancel_response(self, correlation, response):
        return _broker_projection._verify_cancel_response(self, correlation, response)

    def _cache_order_identifiers(self, order, update, *, from_store_callback=False):
        return _broker_projection._cache_order_identifiers(
            self, order, update, from_store_callback=from_store_callback
        )

    @staticmethod
    def _order_info_get(order, key, default=None):
        return _broker_projection._order_info_get(order, key, default)

    @classmethod
    def _trade_update_is_buy(cls, update, order=None):
        return _broker_projection._trade_update_is_buy(cls, update, order)

    @classmethod
    def _explicit_trade_side(cls, update):
        return _broker_projection._explicit_trade_side(cls, update)

    @staticmethod
    def _extract_update_value(update, *keys):
        return _broker_projection._extract_update_value(update, *keys)

    @classmethod
    def _normalized_commission(cls, update):
        return _broker_projection._normalized_commission(cls, update)

    @classmethod
    def _execution_commissions(
        cls,
        comminfo,
        price,
        opened_qty,
        closed_qty,
        offset=None,
        actual_commission=None,
        allow_local_estimate=True,
    ):
        return _broker_projection._execution_commissions(
            cls,
            comminfo,
            price,
            opened_qty,
            closed_qty,
            offset,
            actual_commission,
            allow_local_estimate,
        )

    @staticmethod
    def _execution_value(comminfo, size, price):
        return _broker_projection._execution_value(comminfo, size, price)

    @staticmethod
    def _execution_datetime(update):
        return _broker_projection._execution_datetime(update)

    def _order_execution_dt(self, order):
        return _broker_projection._order_execution_dt(self, order)

    def bind_account_owner(self, handoff, owner_id):
        return _owner_fence.bind_account_owner(self, handoff, owner_id)

    def _account_owner_fence_error(self):
        return _owner_fence._account_owner_fence_error(self)

    def _account_owner_dispatch_intent(self, order, operation):
        return _owner_fence._account_owner_dispatch_intent(self, order, operation)

    def _acquire_account_owner_lease(self, operation, order):
        return _owner_fence._acquire_account_owner_lease(self, operation, order)

    def _begin_execution_reconciliation(self, reason):
        return _reconciliation._begin_execution_reconciliation(self, reason)

    def _reset_execution_reconciliation_rounds(self, reason):
        return _reconciliation._reset_execution_reconciliation_rounds(self, reason)

    @staticmethod
    def _neutral_record_value(record, name, default=None):
        return _reconciliation._neutral_record_value(record, name, default)

    @staticmethod
    def _neutral_decimal(value, *, positive=False):
        return _reconciliation._neutral_decimal(value, positive=positive)

    @classmethod
    def _neutral_side_value(cls, record):
        return _reconciliation._neutral_side_value(cls, record)

    @classmethod
    def _order_observation_parts(cls, observation):
        return _reconciliation._order_observation_parts(cls, observation)

    @classmethod
    def _neutral_order_update(cls, observation):
        return _reconciliation._neutral_order_update(cls, observation)

    @classmethod
    def _neutral_fill_update(cls, fill, local_ref, client_order_id, intent_ref, data_name):
        return _reconciliation._neutral_fill_update(
            cls, fill, local_ref, client_order_id, intent_ref, data_name
        )

    def _reconciliation_positions_match(self, rows):
        return _reconciliation._reconciliation_positions_match(self, rows)

    def _apply_neutral_reconciliation_records(self, snapshot):
        return _reconciliation._apply_neutral_reconciliation_records(self, snapshot)

    def get_execution_reconciliation_state(self):
        return _reconciliation.get_execution_reconciliation_state(self)

    def record_reconciliation(self, snapshot):
        return _reconciliation.record_reconciliation(self, snapshot)

    def reconcile_execution(self, *, timeout=5.0):
        return _reconciliation.reconcile_execution(self, timeout=timeout)

    def request_reconciliation(self, callback=None, *, correlation=None, timeout=5.0):
        return _reconciliation.request_reconciliation(
            self, callback, correlation=correlation, timeout=timeout
        )

    def get_last_reconciliation_result(self):
        return _reconciliation.get_last_reconciliation_result(self)

    def _reconciliation_callback_snapshot(self, snapshot, state):
        return _reconciliation._reconciliation_callback_snapshot(self, snapshot, state)

    def _bind_live_recovery_order(self, order):
        return _recovery._bind_live_recovery_order(self, order)

    def _defer_service_execution_recovery_snapshot_notification(self, order):
        return _recovery._defer_service_execution_recovery_snapshot_notification(self, order)

    def _flush_service_execution_recovery_snapshot_notifications(
        self, *, before_sequence=None, startup_cursor=None
    ):
        return _recovery._flush_service_execution_recovery_snapshot_notifications(
            self, before_sequence=before_sequence, startup_cursor=startup_cursor
        )

    def _restore_service_execution_order(self, order, response):
        return _recovery._restore_service_execution_order(self, order, response)

    @staticmethod
    def _recovery_number(value, *, nonnegative=False):
        return _recovery._recovery_number(value, nonnegative=nonnegative)

    def _set_service_recovery_order_scalars(self, order, row):
        return _recovery._set_service_recovery_order_scalars(self, order, row)

    def _process_service_execution_recovery(self):
        return _recovery._process_service_execution_recovery(self)

    def _reconstruct_service_execution_recovery_order(self, intent_id, receipt):
        return _recovery._reconstruct_service_execution_recovery_order(self, intent_id, receipt)

    @staticmethod
    def _service_recovery_match_datetime(match_time_ns):
        return _recovery._service_recovery_match_datetime(match_time_ns)

    def _apply_service_execution_recovery_v2_event(self, order, receipt_id, event, projection):
        return _recovery._apply_service_execution_recovery_v2_event(
            self, order, receipt_id, event, projection
        )

    def _recovery_order_row_from_event(self, order, event, event_facts):
        return _recovery._recovery_order_row_from_event(self, order, event, event_facts)

    def _apply_service_execution_recovery_event(self, order, event):
        return _recovery._apply_service_execution_recovery_event(self, order, event)

    def _apply_fee_only_correction(self, order, cumulative_fee, currency):
        return _recovery._apply_fee_only_correction(self, order, cumulative_fee, currency)

    def _book_fee_correction(self, order, delta, cumulative, currency):
        return _recovery._book_fee_correction(self, order, delta, cumulative, currency)

    def _fence_unprojectable_recovery_fee(self, order):
        return _recovery._fence_unprojectable_recovery_fee(self, order)

    def _fence_service_execution_recovery(self, order, reason):
        return _recovery._fence_service_execution_recovery(self, order, reason)

    def fail_service_execution_recovery_projection(self, order, reason):
        return _recovery.fail_service_execution_recovery_projection(self, order, reason)

    def acknowledge_service_execution_recovery_receipt(self, receipt_id):
        return _recovery.acknowledge_service_execution_recovery_receipt(self, receipt_id)

    def release_service_execution_recovery_receipt(self, receipt_id):
        return _recovery.release_service_execution_recovery_receipt(self, receipt_id)

    def _uses_service_execution_recovery(self):
        return _recovery._uses_service_execution_recovery(self)

    def _uses_service_execution_recovery_v2(self):
        return _recovery._uses_service_execution_recovery_v2(self)

    @staticmethod
    def _service_recovery_feed_name(data):
        return _recovery._service_recovery_feed_name(data)

    @staticmethod
    def _service_recovery_context_scalar(value):
        return _recovery._service_recovery_context_scalar(value)

    @classmethod
    def _service_recovery_comminfo_context(cls, comminfo):
        return _recovery._service_recovery_comminfo_context(cls, comminfo)

    @classmethod
    def _service_recovery_feed_context(cls, data, data_name, instrument):
        return _recovery._service_recovery_feed_context(cls, data, data_name, instrument)

    @classmethod
    def _service_recovery_quote_binding(
        cls, data, *, data_name, instrument, bar_index, datetime_hex
    ):
        return _recovery._service_recovery_quote_binding(
            cls,
            data,
            data_name=data_name,
            instrument=instrument,
            bar_index=bar_index,
            datetime_hex=datetime_hex,
        )

    def configure_service_execution_recovery_feeds(self, feeds):
        return _recovery.configure_service_execution_recovery_feeds(self, feeds)

    def service_execution_recovery_feed(self, data_name):
        return _recovery.service_execution_recovery_feed(self, data_name)

    def bind_service_execution_recovery_strategy(self, strategy):
        return _recovery.bind_service_execution_recovery_strategy(self, strategy)

    @staticmethod
    def _service_recovery_decimal(value, *, positive=False, nonnegative=False):
        return _recovery._service_recovery_decimal(
            value, positive=positive, nonnegative=nonnegative
        )

    @staticmethod
    def _service_recovery_local_decimal(value, *, positive=False, nonnegative=False):
        return _recovery._service_recovery_local_decimal(
            value, positive=positive, nonnegative=nonnegative
        )

    def recovery_intent_context(self, order):
        return _recovery.recovery_intent_context(self, order)

    def resolve_service_execution_recovery_event_context(
        self, namespace, event, manifest, execution_context
    ):
        return _recovery.resolve_service_execution_recovery_event_context(
            self, namespace, event, manifest, execution_context
        )

    def bind_strategy_notification_recovery(
        self,
        strategy,
        directory,
        *,
        deployment_ref,
        generation=None,
        resync=False,
        retain_acked=1024,
        retain_fee_orders=10000,
    ):
        return _strategy_events.bind_strategy_notification_recovery(
            self,
            strategy,
            directory,
            deployment_ref=deployment_ref,
            generation=generation,
            resync=resync,
            retain_acked=retain_acked,
            retain_fee_orders=retain_fee_orders,
        )

    def strategy_notification_recovery_state(self, strategy):
        return _strategy_events.strategy_notification_recovery_state(self, strategy)

    def _journal_strategy_notification(self, order):
        return _strategy_events._journal_strategy_notification(self, order)

    def _stash_durable_fill(self, trade_key, order, quantity, price, fee, currency, update):
        return _strategy_events._stash_durable_fill(
            self, trade_key, order, quantity, price, fee, currency, update
        )

    def _flush_durable_fills(self, order):
        return _strategy_events._flush_durable_fills(self, order)

    def _mark_fee_corrections_delivered(self, order):
        return _strategy_events._mark_fee_corrections_delivered(self, order)

    def _journal_ledger_fee_intent(self, order):
        return _strategy_events._journal_ledger_fee_intent(self, order)

    def fee_correction_fence(self):
        return _strategy_events.fee_correction_fence(self)

    def _fence_durable_fee(self, reason):
        return _strategy_events._fence_durable_fee(self, reason)

    def _apply_durable_fill_fee(self, trade_key, update):
        return _strategy_events._apply_durable_fill_fee(self, trade_key, update)

    def _correct_durable_fill(self, recovery, fill_key, order_key, fill, update):
        return _strategy_events._correct_durable_fill(
            self, recovery, fill_key, order_key, fill, update
        )

    def close_strategy_notification_recovery(self):
        return _strategy_events.close_strategy_notification_recovery(self)

    def _bind_strategy_ledger_events(self, strategy, ledger, strategy_ref, cursor_path):
        return _ledger_events._bind_strategy_ledger_events(
            self, strategy, ledger, strategy_ref, cursor_path
        )

    def deliver_strategy_ledger_events(self, strategy=None):
        return _ledger_events.deliver_strategy_ledger_events(self, strategy)

    def _deliver_after_ledger_update(self, order):
        return _ledger_events._deliver_after_ledger_update(self, order)

    def close_strategy_ledger_events(self):
        return _ledger_events.close_strategy_ledger_events(self)

    def bind_direct_strategy_ledger(
        self,
        strategy,
        ledger,
        *,
        account_positions=None,
        unreconciled=False,
        event_cursor_path=None,
    ):
        return _strategy_ledger.bind_direct_strategy_ledger(
            self,
            strategy,
            ledger,
            account_positions=account_positions,
            unreconciled=unreconciled,
            event_cursor_path=event_cursor_path,
        )

    def _bound_strategy_ref(self, strategy):
        return _strategy_ledger._bound_strategy_ref(self, strategy)

    def _direct_ledger_admission_error(self, order):
        return _strategy_ledger._direct_ledger_admission_error(self, order)

    def _sync_direct_ledger(self, order):
        return _strategy_ledger._sync_direct_ledger(self, order)

    def _apply_ledger_status(self, ledger, intent_id, order):
        return _strategy_ledger._apply_ledger_status(self, ledger, intent_id, order)
