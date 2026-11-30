"""Thin shared Store base class for Direct and Gateway bt_api_py live stores.

Intentionally defines NO class-level ``params`` tuple (``StoreParams`` does not
merge parent class ``params`` tuples). All configuration enters through explicit
``__init__`` arguments and an immutable ``LiveRunBinding``.
"""

from __future__ import annotations

from typing import Any, Optional

from ...errors import LiveCompositionError
from .btapi_composition import LiveRunBinding, verify_run_binding
from ..livestore import LiveStoreBase

__all__ = ["BaseBtApiStore"]


from ._store_helpers import _WRITE_ROUTE_API_UNSET
from . import _store_execution_bridge as _managed_bridge
from . import _store_reconciliation as _reconciliation_bridge
from . import _store_bootstrap as _bootstrap
from . import _store_execution as _execution
from . import _store_lifecycle as _lifecycle
from . import _store_security as _security
from . import _store_account_reads as _account_reads
from . import _store_market as _market
from . import _store_market_delivery as _delivery
from . import _store_metadata as _metadata
from . import _store_calendar as _calendar
from . import _store_account_risk as _risk


class BaseBtApiStore(LiveStoreBase):
    """Shared base class for ``BtApiStore``, ``DirectBtApiStore``, and ``GatewayBtApiStore``."""

    BrokerCls: Any = None
    DataCls: Any = None

    def __init__(self, **kwargs) -> None:
        _bootstrap.__init__(self, **kwargs)

    @property
    def _broker(self) -> Any:
        """Compatibility alias for the inherited single broker field."""
        return self.broker

    @_broker.setter
    def _broker(self, broker: Any) -> None:
        self.broker = broker

    @property
    def _data_feeds(self) -> list:
        """Compatibility alias for the inherited Store data list."""
        if self.datas is None:
            self.datas = []
        return self.datas

    @_data_feeds.setter
    def _data_feeds(self, feeds: Optional[list]) -> None:
        self.datas = feeds

    @property
    def run_binding(self) -> Optional[LiveRunBinding]:
        """Immutable composition-root run binding for this Store, if bound."""
        return self._run_binding

    @property
    def live_mode(self) -> Optional[str]:
        """Explicit live mode ('direct' | 'gateway') when bound, else inferred compat mode."""
        if self._run_binding is not None:
            return self._run_binding.mode
        if getattr(self, "_gateway_mode", False):
            return "gateway"
        if getattr(self, "_sdk_mode", False):
            return "direct"
        return None

    @property
    def is_direct_mode(self) -> bool:
        return self.live_mode == "direct"

    @property
    def is_gateway_mode(self) -> bool:
        return self.live_mode == "gateway"

    def verify_run_binding_for(self, candidate: Any) -> None:
        """Fail closed if *candidate* carries an incompatible LiveRunBinding."""
        if self._run_binding is None:
            return
        if isinstance(candidate, LiveRunBinding):
            verify_run_binding(self._run_binding, candidate)
            return
        other = getattr(candidate, "run_binding", getattr(candidate, "_run_binding", None))
        if other is None:
            raise LiveCompositionError("RUN_BINDING_MISMATCH", detail="missing_component_binding")
        verify_run_binding(self._run_binding, other)

    def _resolve_provider(self, provider):
        return _execution._resolve_provider(self, provider)

    def _configure_execution_routing(
        self, service_client_config, gateway_client_config, execution_parent_port
    ):
        return _execution._configure_execution_routing(
            self, service_client_config, gateway_client_config, execution_parent_port
        )

    execution_routing_selection = _execution.execution_routing_selection

    execution_routing_db_path = _execution.execution_routing_db_path

    is_connected = _execution.is_connected

    def gateway_session_state(self):
        return _execution.gateway_session_state(self)

    def gateway_session_recoverable(self):
        return _execution.gateway_session_recoverable(self)

    def gateway_reconnect(self, timeout=None):
        return _execution.gateway_reconnect(self, timeout)

    gateway_session_generation = _execution.gateway_session_generation

    uses_async_commands = _execution.uses_async_commands

    direct_write_mode = _execution.direct_write_mode

    sdk_api = _execution.sdk_api

    gateway_api = _execution.gateway_api

    gateway_host = _execution.gateway_host

    gateway_strategy_config = _execution.gateway_strategy_config

    gateway_sequence = _execution.gateway_sequence

    def bind_gateway_strategy(
        self,
        strategy,
        *,
        data_by_ref,
        sequence=None,
        orders_by_key=None,
        page_limit=128,
        timeout_seconds=1.0,
    ):
        return _execution.bind_gateway_strategy(
            self,
            strategy,
            data_by_ref=data_by_ref,
            sequence=sequence,
            orders_by_key=orders_by_key,
            page_limit=page_limit,
            timeout_seconds=timeout_seconds,
        )

    def _bind_managed_runtime_api(self, api):
        return _execution._bind_managed_runtime_api(self, api)

    requires_account_risk = _execution.requires_account_risk

    def _require_async_sdk_commands(self, *, require_writes=False):
        return _execution._require_async_sdk_commands(self, require_writes=require_writes)

    def __repr__(self):
        return _execution.__repr__(self)

    @classmethod
    def _is_sensitive_key(cls, key):
        return _security._is_sensitive_key(cls, key)

    @classmethod
    def _masked_copy(cls, value, _active=None):
        return _security._masked_copy(cls, value, _active)

    @classmethod
    def _credential_values(cls, value, sensitive_parent=False, _active=None):
        return _security._credential_values(cls, value, sensitive_parent, _active)

    @staticmethod
    def _replace_secret_values(value, secret_values):
        return _security._replace_secret_values(value, secret_values)

    def redact_runtime_value(self, value):
        return _security.redact_runtime_value(self, value)

    def sanitize_exception(self, exc):
        return _security.sanitize_exception(self, exc)

    def _sdk_execution_config_snapshot(self):
        return _execution._sdk_execution_config_snapshot(self)

    def _sdk_execution_config_value(self, name, default=None):
        return _execution._sdk_execution_config_value(self, name, default)

    def _update_sdk_execution_config(self, updates):
        return _execution._update_sdk_execution_config(self, updates)

    @classmethod
    def _mask_sensitive(cls, mapping):
        return _security._mask_sensitive(cls, mapping)

    @staticmethod
    def _safe_exception_code(exc, default):
        return _security._safe_exception_code(exc, default)

    def _force_sdk_market_data_only(self, reason, *, clear_authorization=False):
        return _security._force_sdk_market_data_only(
            self, reason, clear_authorization=clear_authorization
        )

    def _prepare_sdk_execution_authorization(self, reason):
        return _execution._prepare_sdk_execution_authorization(self, reason)

    def _live_bar_event_snapshot(self):
        return _lifecycle._live_bar_event_snapshot(self)

    def _wait_live_bar_event(self, generation, timeout):
        return _lifecycle._wait_live_bar_event(self, generation, timeout)

    def _register_live_bar_event_waker(self, callback):
        return _lifecycle._register_live_bar_event_waker(self, callback)

    def _unregister_live_bar_event_waker(self, token):
        return _lifecycle._unregister_live_bar_event_waker(self, token)

    def _signal_live_bar_event(self):
        return _lifecycle._signal_live_bar_event(self)

    def _bind_live_bar_event_notifier(self, api, callback):
        return _lifecycle._bind_live_bar_event_notifier(self, api, callback)

    def _unbind_live_bar_event_notifier(self):
        return _lifecycle._unbind_live_bar_event_notifier(self)

    def start(self, data=None, broker=None):
        return _lifecycle.start(self, data, broker)

    def _sdk_partial_start_requires_verified_stop(self):
        return _lifecycle._sdk_partial_start_requires_verified_stop(self)

    @staticmethod
    def _bounded_metadata_probe_shutdown_proven(health):
        return _metadata._bounded_metadata_probe_shutdown_proven(health)

    def _configure_bounded_metadata_probe_sdk_market_data_only(self):
        return _metadata._configure_bounded_metadata_probe_sdk_market_data_only(self)

    def _verify_bounded_metadata_probe_sdk_market_data_only(self):
        return _metadata._verify_bounded_metadata_probe_sdk_market_data_only(self)

    def run_bounded_read_only_metadata_probe(self, *, datanames, timeout_seconds):
        return _metadata.run_bounded_read_only_metadata_probe(
            self, datanames=datanames, timeout_seconds=timeout_seconds
        )

    def _reset_sdk_stream_generation(self):
        return _lifecycle._reset_sdk_stream_generation(self)

    def _prepare_sdk_start(self):
        return _lifecycle._prepare_sdk_start(self)

    def _prepare_funding_refresh_start(self):
        return _lifecycle._prepare_funding_refresh_start(self)

    def _begin_funding_refresh_generation(self):
        return _lifecycle._begin_funding_refresh_generation(self)

    def freeze_openings(self, reason="shutdown"):
        return _lifecycle.freeze_openings(self, reason)

    def latch_execution_evidence_loss(self, reason):
        return _lifecycle.latch_execution_evidence_loss(self, reason)

    def enable_openings_after_account_risk(self):
        return _lifecycle.enable_openings_after_account_risk(self)

    def _enable_openings_after_safety_gate(self):
        return _lifecycle._enable_openings_after_safety_gate(self)

    def _signal_funding_refresh_stop(self):
        return _lifecycle._signal_funding_refresh_stop(self)

    def _stop_funding_refresh_worker(self, timeout):
        return _lifecycle._stop_funding_refresh_worker(self, timeout)

    def _start_command_worker(self):
        return _lifecycle._start_command_worker(self)

    def _update_sdk_correlation_state(self, command, state):
        return _lifecycle._update_sdk_correlation_state(self, command, state)

    def _observe_sdk_execution_error(self, exc):
        return _lifecycle._observe_sdk_execution_error(self, exc)

    def _on_sdk_command_worker_failure(self, exc, code):
        return _lifecycle._on_sdk_command_worker_failure(self, exc, code)

    @staticmethod
    def _unsent_command_completion(command, reason):
        return _lifecycle._unsent_command_completion(command, reason)

    def _reject_pending_openings_after_unknown(self, reason, *, reserve_publications=False):
        return _execution._reject_pending_openings_after_unknown(
            self, reason, reserve_publications=reserve_publications
        )

    def _latch_risk_state_unknown(self, reason):
        return _execution._latch_risk_state_unknown(self, reason)

    def _current_risk_incident_epoch(self):
        return _execution._current_risk_incident_epoch(self)

    def wait_for_commands(self, timeout=None, *, stop_on_timeout=False):
        return _lifecycle.wait_for_commands(self, timeout, stop_on_timeout=stop_on_timeout)

    def _stop_command_worker(self, timeout, *, discard_pending=False):
        return _lifecycle._stop_command_worker(self, timeout, discard_pending=discard_pending)

    _sdk_close_thread = _lifecycle._sdk_close_thread

    _sdk_close_generation = _lifecycle._sdk_close_generation

    _sdk_api_close_state = _lifecycle._sdk_api_close_state

    _last_successfully_closed_api = _lifecycle._last_successfully_closed_api

    def _get_sdk_close_controller(self):
        return _lifecycle._get_sdk_close_controller(self)

    def _mark_sdk_close_pending(self):
        return _lifecycle._mark_sdk_close_pending(self)

    def _record_sdk_close_failure(self, error, sanitize, type_only):
        return _lifecycle._record_sdk_close_failure(self, error, sanitize, type_only)

    def _record_sdk_close_timeout(self):
        return _lifecycle._record_sdk_close_timeout(self)

    def _record_sdk_close_success(self):
        return _lifecycle._record_sdk_close_success(self)

    @staticmethod
    def _log_sdk_close_worker_error():
        return _lifecycle._log_sdk_close_worker_error()

    def _bounded_sdk_close(self, api, timeout):
        return _lifecycle._bounded_sdk_close(self, api, timeout)

    def stop(self, timeout=None):
        return _lifecycle.stop(self, timeout)

    def _sdk_partial_start_stop_proven(self, result):
        return _lifecycle._sdk_partial_start_stop_proven(self, result)

    def _stop_synchronous_sdk(self, timeout=None):
        return _lifecycle._stop_synchronous_sdk(self, timeout)

    def getbroker(self, *args, **kwargs):
        return _lifecycle.getbroker(self, *args, **kwargs)

    def getdata(self, *args, **kwargs):
        return _lifecycle.getdata(self, *args, **kwargs)

    def set_source_stop_callback(self, callback):
        return _lifecycle.set_source_stop_callback(self, callback)

    def get_cash(self):
        return _account_reads.get_cash(self)

    def get_value(self):
        return _account_reads.get_value(self)

    def supports_position_mode(self, mode):
        return _account_reads.supports_position_mode(self, mode)

    def _clear_sdk_balance_snapshot(self):
        return _account_reads._clear_sdk_balance_snapshot(self)

    def _sdk_balance_snapshot_for_route(self, api, route, *, force):
        return _account_reads._sdk_balance_snapshot_for_route(self, api, route, force=force)

    def _project_sdk_venue_balance_snapshot(self, route, snapshot):
        return _account_reads._project_sdk_venue_balance_snapshot(self, route, snapshot)

    def get_balance(self, force=False, raise_errors=False):
        return _account_reads.get_balance(self, force, raise_errors)

    def getcash(self):
        return _account_reads.getcash(self)

    def getvalue(self, datas=None):
        return _account_reads.getvalue(self, datas)

    def _sdk_position_query_timeout(self):
        return _account_reads._sdk_position_query_timeout(self)

    def get_positions(self, force=False, raise_errors=False):
        return _account_reads.get_positions(self, force, raise_errors)

    def _get_sdk_account_positions(self):
        return _account_reads._get_sdk_account_positions(self)

    def getpositions(self):
        return _account_reads.getpositions(self)

    def register(self, feed):
        return _market.register(self, feed)

    uses_sdk_market_streams = _market.uses_sdk_market_streams

    def claim_tick_consumer(self, dataname, feed):
        return _market.claim_tick_consumer(self, dataname, feed)

    def release_tick_consumer(self, dataname, feed):
        return _market.release_tick_consumer(self, dataname, feed)

    @staticmethod
    def _normalize_market_channels(channels):
        return _market._normalize_market_channels(channels)

    @staticmethod
    def _normalize_orderbook_depth(depth):
        return _market._normalize_orderbook_depth(depth)

    def _mark_market_stream_unavailable(self, symbol, channel, code):
        return _market._mark_market_stream_unavailable(self, symbol, channel, code)

    def _resolve_market_stream_route_context(self, api, symbol):
        return _market._resolve_market_stream_route_context(self, api, symbol)

    def _assert_market_stream_route_current(self, api):
        return _market._assert_market_stream_route_current(self, api)

    def _observe_market_stream_queue_depth(self, symbol, channel, depth, clear_unavailable):
        return _market._observe_market_stream_queue_depth(
            self, symbol, channel, depth, clear_unavailable
        )

    def _project_market_stream_binding_closed(self, symbol, channel):
        return _market._project_market_stream_binding_closed(self, symbol, channel)

    def _project_market_stream_close_failure(self, symbol, channel, code):
        return _market._project_market_stream_close_failure(self, symbol, channel, code)

    def _start_sdk_market_stream_subscription(self, dataname, channel="tick", depth=None, api=None):
        return _market._start_sdk_market_stream_subscription(self, dataname, channel, depth, api)

    def market_stream_identity(self, dataname, channel="tick", depth=None):
        return _market.market_stream_identity(self, dataname, channel, depth)

    def market_session_resolver(self, dataname):
        return _market.market_session_resolver(self, dataname)

    def _record_market_stream_queue_state(self, dataname, channel, result, previous):
        return _market._record_market_stream_queue_state(self, dataname, channel, result, previous)

    def _poll_sdk_market_stream(
        self, dataname, api=None, *, channel="tick", depth=None, pump_only=False
    ):
        return _market._poll_sdk_market_stream(
            self, dataname, api, channel=channel, depth=depth, pump_only=pump_only
        )

    def tick_stream_recovery_reason(self, dataname):
        return _market.tick_stream_recovery_reason(self, dataname)

    def _resync_tick_stream(self, symbol, route):
        return _market._resync_tick_stream(self, symbol, route)

    def _sdk_market_stream_queue_depth(self, dataname, channel="tick", depth=None):
        return _market._sdk_market_stream_queue_depth(self, dataname, channel, depth)

    def _close_sdk_market_stream_subscriptions(self):
        return _market._close_sdk_market_stream_subscriptions(self)

    def subscribe(self, dataname, *, channels=None, orderbook_depth=None):
        return _market.subscribe(self, dataname, channels=channels, orderbook_depth=orderbook_depth)

    def fetch_history(self, dataname, timeframe=None, compression=1, since=None, limit=None):
        return _market.fetch_history(self, dataname, timeframe, compression, since, limit)

    def _fetch_service_history(self, dataname, timeframe, compression, since, limit):
        return _market._fetch_service_history(self, dataname, timeframe, compression, since, limit)

    def _fetch_sdk_history(self, dataname, timeframe, compression, since, limit, default_request):
        return _market._fetch_sdk_history(
            self, dataname, timeframe, compression, since, limit, default_request
        )

    def fetch_open_orders(self, force=False, raise_errors=False):
        return _market.fetch_open_orders(self, force, raise_errors)

    def get_open_orders(self):
        return _market.get_open_orders(self)

    def getopenorders(self):
        return _market.getopenorders(self)

    def _pop_live_bar_for_generation(self, dataname):
        return _market._pop_live_bar_for_generation(self, dataname)

    def poll_live(self, dataname):
        return _market.poll_live(self, dataname)

    def has_pending_live_bar(self, dataname):
        return _market.has_pending_live_bar(self, dataname)

    def poll_tick(self, dataname):
        return _market.poll_tick(self, dataname)

    def get_latest_tick_snapshot(self, dataname):
        return _market.get_latest_tick_snapshot(self, dataname)

    def poll_orderbook(self, dataname, *, depth=None):
        return _market.poll_orderbook(self, dataname, depth=depth)

    def has_pending_tick(self, dataname):
        return _market.has_pending_tick(self, dataname)

    def is_source_exhausted(self, dataname):
        return _market.is_source_exhausted(self, dataname)

    def get_source_event_time_watermark(self, dataname):
        return _market.get_source_event_time_watermark(self, dataname)

    def has_pending_orderbook(self, dataname):
        return _market.has_pending_orderbook(self, dataname)

    def supports_live_ticks(self, dataname):
        return _market.supports_live_ticks(self, dataname)

    def supports_live_orderbook(self, dataname):
        return _market.supports_live_orderbook(self, dataname)

    def accept_market_stream_resync(
        self, dataname, channel="tick", depth=None, *, acknowledge_data_loss
    ):
        return _market.accept_market_stream_resync(
            self, dataname, channel, depth, acknowledge_data_loss=acknowledge_data_loss
        )

    def poll_execution_maintenance(self):
        return _delivery.poll_execution_maintenance(self)

    def _sdk_borrowed_event_lifecycle_error(self):
        return _delivery._sdk_borrowed_event_lifecycle_error(self)

    def _begin_sdk_api_activity(self):
        return _delivery._begin_sdk_api_activity(self)

    def _finish_sdk_api_activity(self):
        return _delivery._finish_sdk_api_activity(self)

    _sdk_api_activity = _delivery._sdk_api_activity
    _sdk_pending_broker_update_activity = _delivery._sdk_pending_broker_update_activity

    def poll_broker_update(self):
        return _delivery.poll_broker_update(self)

    def _append_sdk_update(self, update):
        return _delivery._append_sdk_update(self, update)

    def _sdk_pending_broker_update_count(self):
        return _delivery._sdk_pending_broker_update_count(self)

    def _clear_sdk_updates(self, reason):
        return _delivery._clear_sdk_updates(self, reason)

    def _enqueue_sdk_command(self, command, *, priority_name, emit_event=True):
        return _execution._enqueue_sdk_command(
            self, command, priority_name=priority_name, emit_event=emit_event
        )

    def _is_sdk_market_data_only(self):
        return _execution._is_sdk_market_data_only(self)

    def _reject_market_data_only_command(
        self, operation, *, bt_order_ref=None, client_order_id=None
    ):
        return _execution._reject_market_data_only_command(
            self, operation, bt_order_ref=bt_order_ref, client_order_id=client_order_id
        )

    def record_market_data_only_broker_rejection(self, operation):
        return _execution.record_market_data_only_broker_rejection(self, operation)

    def _invoke_account_risk_command(self, command):
        return _execution._invoke_account_risk_command(self, command)

    def _execute_sdk_command(self, command):
        return _execution._execute_sdk_command(self, command)

    def _invoke_sdk_command(self, operation, command):
        return _execution._invoke_sdk_command(self, operation, command)

    def subscribe_account_positions(self, account_ref, *, baseline_interval_seconds=10.0):
        return _account_reads.subscribe_account_positions(
            self, account_ref, baseline_interval_seconds=baseline_interval_seconds
        )

    def position_stream_cut_capability(self, account_ref):
        return _account_reads.position_stream_cut_capability(self, account_ref)

    def bind_account_owner_fence(self, fence):
        return _execution.bind_account_owner_fence(self, fence)

    @staticmethod
    def _validate_approval_lease_command(command):
        return _execution._validate_approval_lease_command(command)

    @staticmethod
    def _public_sdk_venue(venue):
        return _execution._public_sdk_venue(venue)

    def _sdk_identity_expectations(self):
        return _execution._sdk_identity_expectations(self)

    def _capture_sdk_identity_binding(self, api, expectations, *, stream_generation):
        return _execution._capture_sdk_identity_binding(
            self, api, expectations, stream_generation=stream_generation
        )

    def _validate_sdk_identity_binding(self, api, binding, expectations, *, stream_generation):
        return _execution._validate_sdk_identity_binding(
            self, api, binding, expectations, stream_generation=stream_generation
        )

    def prepare_order_correlation(self, order):
        return _execution.prepare_order_correlation(self, order)

    def verify_order_response(self, correlation, response):
        return _execution.verify_order_response(self, correlation, response)

    def verify_cancel_response(self, correlation, response):
        return _execution.verify_cancel_response(self, correlation, response)

    def _verify_correlated_response(self, correlation, response, expected_operation):
        return _execution._verify_correlated_response(
            self, correlation, response, expected_operation
        )

    def _validate_order_response_route(self):
        return _execution._validate_order_response_route(self)

    def _clear_sdk_order_correlations(self):
        return _execution._clear_sdk_order_correlations(self)

    def enqueue_order(self, order):
        return _execution.enqueue_order(self, order)

    def _enqueue_order_command(self, order):
        return _execution._enqueue_order_command(self, order)

    def enqueue_cancel(self, order_ref, dataname=None):
        return _execution.enqueue_cancel(self, order_ref, dataname)

    def _cancel_queued_opening_before_send(self, venue, request, binding):
        return _execution._cancel_queued_opening_before_send(self, venue, request, binding)

    def enqueue_query(self, order_ref, dataname=None):
        return _execution.enqueue_query(self, order_ref, dataname)

    def _prepare_account_risk_refresh(self):
        return _execution._prepare_account_risk_refresh(self)

    def _clear_account_risk_refresh_pending(self, refresh_token):
        return _execution._clear_account_risk_refresh_pending(self, refresh_token)

    def _dispatch_prepared_account_risk_refresh(self, refresh_token):
        return _execution._dispatch_prepared_account_risk_refresh(self, refresh_token)

    def enqueue_account_risk_refresh(self):
        return _execution.enqueue_account_risk_refresh(self)

    def get_command_health(self):
        return _execution.get_command_health(self)

    def submit_order(self, order):
        return _execution.submit_order(self, order)

    def _dispatch_sdk_order(self, order):
        return _execution._dispatch_sdk_order(self, order)

    def refresh_managed_order_projection(self, order):
        return _execution.refresh_managed_order_projection(self, order)

    def cancel_order(self, order):
        return _execution.cancel_order(self, order)

    def cancel_order_ref(self, order_ref, dataname=None):
        return _execution.cancel_order_ref(self, order_ref, dataname)

    def _cancel_managed(self, order_or_ref, dataname=None):
        return _execution._cancel_managed(self, order_or_ref, dataname)

    def _dispatch_sdk_cancel(self, order_ref, dataname=None):
        return _execution._dispatch_sdk_cancel(self, order_ref, dataname)

    def push_live_bar(self, dataname, bar):
        return _delivery.push_live_bar(self, dataname, bar)

    def set_history(self, dataname, bars):
        return _delivery.set_history(self, dataname, bars)

    def emit_runtime_event(
        self,
        event_type,
        *,
        level="INFO",
        status="",
        details=None,
        order_ref=None,
        error_code="",
        error_msg="",
        **extra,
    ):
        return _execution.emit_runtime_event(
            self,
            event_type,
            level=level,
            status=status,
            details=details,
            order_ref=order_ref,
            error_code=error_code,
            error_msg=error_msg,
            **extra,
        )

    def _facade_exchange_names(self, api):
        return _execution._facade_exchange_names(self, api)

    def _assert_write_route_identity(
        self, *, require_live_route=False, expected_api=_WRITE_ROUTE_API_UNSET
    ):
        return _execution._assert_write_route_identity(
            self, require_live_route=require_live_route, expected_api=expected_api
        )

    def get_contract_metadata(self, dataname=None):
        return _metadata.get_contract_metadata(self, dataname)

    def get_instrument_spec(self, dataname):
        return _metadata.get_instrument_spec(self, dataname)

    def get_typed_instrument_spec(self, dataname):
        return _metadata.get_typed_instrument_spec(self, dataname)

    def get_symbol_info(self, dataname):
        return _metadata.get_symbol_info(self, dataname)

    def _funding_cache_key(self, dataname):
        return _metadata._funding_cache_key(self, dataname)

    def _read_funding_snapshot_from_api(self, api, dataname):
        return _metadata._read_funding_snapshot_from_api(self, api, dataname)

    def _observe_funding_refresh_error(self, exc):
        return _metadata._observe_funding_refresh_error(self, exc)

    def _validate_funding_snapshot_contract(self, snapshot, now_epoch, key):
        return _metadata._validate_funding_snapshot_contract(self, snapshot, now_epoch, key)

    def _assert_sdk_api_lanes_quiescent(self, expected_api, *, allow_store_stopping=False):
        return _execution._assert_sdk_api_lanes_quiescent(
            self, expected_api, allow_store_stopping=allow_store_stopping
        )

    def _close_stale_api_after_funding_timeout(
        self, stale_api, *, allow_store_stopping=False, timeout=None
    ):
        return _metadata._close_stale_api_after_funding_timeout(
            self, stale_api, allow_store_stopping=allow_store_stopping, timeout=timeout
        )

    def _read_funding_snapshot(self, dataname):
        return _metadata._read_funding_snapshot(self, dataname)

    def request_funding_refresh(self, dataname, *, force=False):
        return _metadata.request_funding_refresh(self, dataname, force=force)

    def enqueue_funding_refresh(self, dataname, *, force=False):
        return _metadata.enqueue_funding_refresh(self, dataname, force=force)

    def wait_for_funding_refreshes(self, timeout=None):
        return _metadata.wait_for_funding_refreshes(self, timeout)

    def get_cached_funding_snapshot(self, dataname, *, max_age_seconds=None, request_refresh=True):
        return _metadata.get_cached_funding_snapshot(
            self, dataname, max_age_seconds=max_age_seconds, request_refresh=request_refresh
        )

    def get_funding_refresh_health(self, dataname=None):
        return _metadata.get_funding_refresh_health(self, dataname)

    def get_funding_snapshot(self, dataname):
        return _metadata.get_funding_snapshot(self, dataname)

    def get_funding_rate(self, dataname):
        return _metadata.get_funding_rate(self, dataname)

    def get_typed_funding_snapshot(self, dataname):
        return _metadata.get_typed_funding_snapshot(self, dataname)

    def get_fee_schedule(self, dataname, account_id=None):
        return _metadata.get_fee_schedule(self, dataname, account_id)

    def get_typed_fee_schedule(self, dataname, account_id=None):
        return _metadata.get_typed_fee_schedule(self, dataname, account_id)

    def get_account_config(self, dataname):
        return _metadata.get_account_config(self, dataname)

    def get_environment_info(self, dataname):
        return _metadata.get_environment_info(self, dataname)

    def get_trading_readiness(
        self,
        dataname,
        quantity_native,
        *,
        margin_mode="cross",
        expected_position_mode=None,
        account_id=None,
    ):
        return _metadata.get_trading_readiness(
            self,
            dataname,
            quantity_native,
            margin_mode=margin_mode,
            expected_position_mode=expected_position_mode,
            account_id=account_id,
        )

    def get_order_readiness(
        self, dataname, quantity_native, *, margin_mode="cross", position_mode=None
    ):
        return _metadata.get_order_readiness(
            self, dataname, quantity_native, margin_mode=margin_mode, position_mode=position_mode
        )

    def _resolve_sdk_route_name(self, api, exchange_name):
        return _metadata._resolve_sdk_route_name(self, api, exchange_name)

    def query_facade(self, exchange_name):
        return _metadata.query_facade(self, exchange_name)

    def get_futures_contracts(
        self, route, exchange_id, product_id, *, environment, allow_reference=False, **limits
    ):
        return _metadata.get_futures_contracts(
            self,
            route,
            exchange_id,
            product_id,
            environment=environment,
            allow_reference=allow_reference,
            **limits,
        )

    def _install_package_calendar_seed(self, config_file):
        return _calendar._install_package_calendar_seed(self, config_file)

    def _configure_owned_facade_calendar(self, api):
        return _calendar._configure_owned_facade_calendar(self, api)

    def trading_calendar_status(self, exchange_name=None):
        return _calendar.trading_calendar_status(self, exchange_name)

    def trading_calendar_query(
        self, route, *, venue, kind, product, contract, trading_day, mode=None
    ):
        return _calendar.trading_calendar_query(
            self,
            route,
            venue=venue,
            kind=kind,
            product=product,
            contract=contract,
            trading_day=trading_day,
            mode=mode,
        )

    def trading_calendar_range_query(
        self,
        route,
        *,
        venue,
        kind,
        product,
        contract,
        start_utc,
        end_utc,
        closure,
        policy,
        mode=None,
    ):
        return _calendar.trading_calendar_range_query(
            self,
            route,
            venue=venue,
            kind=kind,
            product=product,
            contract=contract,
            start_utc=start_utc,
            end_utc=end_utc,
            closure=closure,
            policy=policy,
            mode=mode,
        )

    def _gateway_trading_calendar_query(
        self, route, *, venue, kind, product, contract, trading_day
    ):
        return _calendar._gateway_trading_calendar_query(
            self,
            route,
            venue=venue,
            kind=kind,
            product=product,
            contract=contract,
            trading_day=trading_day,
        )

    def trading_calendar_windows(
        self, route, *, venue, kind, product, contract, start_utc, end_utc, mode=None
    ):
        return _calendar.trading_calendar_windows(
            self,
            route,
            venue=venue,
            kind=kind,
            product=product,
            contract=contract,
            start_utc=start_utc,
            end_utc=end_utc,
            mode=mode,
        )

    def gateway_instrument_status(self, route, instrument, *, timeout_seconds=5.0):
        return _calendar.gateway_instrument_status(
            self, route, instrument, timeout_seconds=timeout_seconds
        )

    def configure_instrument_status_port(self, port):
        return _calendar.configure_instrument_status_port(self, port)

    def instrument_status_source_configured(self):
        return _calendar.instrument_status_source_configured(self)

    def _attach_configured_instrument_status_ports(self, api):
        return _calendar._attach_configured_instrument_status_ports(self, api)

    def instrument_status(
        self,
        route,
        *,
        venue,
        kind,
        product,
        instrument,
        trading_day,
        session_generation,
        window_id=None,
        at=None,
        observation=None,
        apply_result=None,
    ):
        return _calendar.instrument_status(
            self,
            route,
            venue=venue,
            kind=kind,
            product=product,
            instrument=instrument,
            trading_day=trading_day,
            session_generation=session_generation,
            window_id=window_id,
            at=at,
            observation=observation,
            apply_result=apply_result,
        )

    def order_capacity_facts(self, exchange_name=None):
        return _calendar.order_capacity_facts(self, exchange_name)

    def get_market_instrument_key(self, dataname):
        return _calendar.get_market_instrument_key(self, dataname)

    def evaluate_order_rules(self, order, *, market_instrument_key=None, current_position=None):
        return _risk.evaluate_order_rules(
            self,
            order,
            market_instrument_key=market_instrument_key,
            current_position=current_position,
        )

    def verify_order_rules(self, order, decision):
        return _risk.verify_order_rules(self, order, decision)

    def evaluate_order_economics(self, order, rules_decision):
        return _risk.evaluate_order_economics(self, order, rules_decision)

    def verify_order_economics(self, order, decision):
        return _risk.verify_order_economics(self, order, decision)

    def account_session_snapshot(self, exchange_name):
        return _account_reads.account_session_snapshot(self, exchange_name)

    def account_preflight(self, request):
        return _account_reads.account_preflight(self, request)

    def verify_account_settlement(self, exchange_name, *, deadline):
        return _account_reads.verify_account_settlement(self, exchange_name, deadline=deadline)

    def confirm_account_settlement(self, request):
        return _account_reads.confirm_account_settlement(self, request)

    def get_venue_balances(self, force=False):
        return _account_reads.get_venue_balances(self, force)

    def get_venue_balance(self, dataname, force=False):
        return _account_reads.get_venue_balance(self, dataname, force)

    def get_cached_venue_balance(self, dataname):
        return _account_reads.get_cached_venue_balance(self, dataname)

    def apply_reconcile_snapshot(self, snapshot):
        return _risk.apply_reconcile_snapshot(self, snapshot)

    def verify_reconciliation_snapshot(self, snapshot):
        return _risk.verify_reconciliation_snapshot(self, snapshot)

    def verify_order_reconciliation(self, correlation, response):
        return _risk.verify_order_reconciliation(self, correlation, response)

    def get_execution_summary(self):
        return _risk.get_execution_summary(self)

    @staticmethod
    def _copy_execution_summary_value(value):
        return _risk._copy_execution_summary_value(value)

    def _cache_account_risk_snapshot_before_shutdown(self):
        return _risk._cache_account_risk_snapshot_before_shutdown(self)

    def _cache_account_risk_snapshot(self, snapshot):
        return _risk._cache_account_risk_snapshot(self, snapshot)

    def _cached_account_risk_unavailable(self):
        return _risk._cached_account_risk_unavailable(self)

    def get_callback_account_risk_state(self):
        return _risk.get_callback_account_risk_state(self)

    def get_cached_account_risk_snapshot(self):
        return _risk.get_cached_account_risk_snapshot(self)

    def get_account_risk_snapshot(self):
        return _risk.get_account_risk_snapshot(self)

    def initialize_account_risk_baseline(self):
        return _risk.initialize_account_risk_baseline(self)

    def get_reconcile_snapshot(self):
        return _risk.get_reconcile_snapshot(self)

    def _read_account_risk_snapshot(self, api, *, initialize_baseline=False):
        return _risk._read_account_risk_snapshot(self, api, initialize_baseline=initialize_baseline)

    def _sdk_exchange(self, dataname):
        return _account_reads._sdk_exchange(self, dataname)

    def _sdk_account_id(self, venue, supplied=None):
        return _account_reads._sdk_account_id(self, venue, supplied)

    def _configured_sdk_account_id(self, venue):
        return _account_reads._configured_sdk_account_id(self, venue)

    def get_symbol_routes(self):
        return _account_reads.get_symbol_routes(self)

    def _sdk_order_request(self, venue, payload, *, correlation, framework_order=None):
        return _delivery._sdk_order_request(
            self, venue, payload, correlation=correlation, framework_order=framework_order
        )

    def _sdk_broker_event(self, venue, event):
        return _delivery._sdk_broker_event(self, venue, event)

    def _record_unverified_sdk_execution_event(self, venue, event):
        return _delivery._record_unverified_sdk_execution_event(self, venue, event)

    def _sdk_cancel_request(self, reference, dataname):
        return _delivery._sdk_cancel_request(self, reference, dataname)

    def _apply_sdk_account_push(self, venue, event):
        return _account_reads._apply_sdk_account_push(self, venue, event)

    def get_orderbook_drop_counts(self):
        return _delivery.get_orderbook_drop_counts(self)

    @staticmethod
    def _market_event_kind(event):
        return _delivery._market_event_kind(event)

    def _mark_feed_inflight(self, event):
        return _delivery._mark_feed_inflight(self, event)

    def _record_market_drop(
        self,
        event,
        reason,
        *,
        safety_impact="stream_marked_stale",
        mark_stale=True,
        symbol=None,
        kind=None,
    ):
        return _delivery._record_market_drop(
            self,
            event,
            reason,
            safety_impact=safety_impact,
            mark_stale=mark_stale,
            symbol=symbol,
            kind=kind,
        )

    def _mark_live_bar_queue_stale(self, symbol, reason):
        return _delivery._mark_live_bar_queue_stale(self, symbol, reason)

    def _project_live_bar_queue_stale(self, symbol, reason):
        return _delivery._project_live_bar_queue_stale(self, symbol, reason)

    def _record_live_bar_queue_eviction(self, symbol, bar):
        return _delivery._record_live_bar_queue_eviction(self, symbol, bar)

    def _record_live_bar_enqueued(self, symbol, event_id):
        return _delivery._record_live_bar_enqueued(self, symbol, event_id)

    def _seed_live_bar_queue(self, live_bars):
        return _delivery._seed_live_bar_queue(self, live_bars)

    def _enqueue_live_bar(self, symbol, bar):
        return _delivery._enqueue_live_bar(self, symbol, bar)

    def mark_feed_dropped(self, event, reason):
        return _delivery.mark_feed_dropped(self, event, reason)

    def _mark_feed_dropped_preserving_health(self, event, reason):
        """Account for an older rejected bar without undoing newer recovery."""
        return _delivery.mark_feed_dropped(self, event, reason, mark_stale=False)

    def mark_strategy_delivered(self, event):
        return _delivery.mark_strategy_delivered(self, event)

    def get_stream_health(self, dataname=None):
        return _delivery.get_stream_health(self, dataname)

    def is_stream_ready(self, dataname):
        return _delivery.is_stream_ready(self, dataname)

    def _record_sdk_market_event(self, venue, raw_event):
        return _delivery._record_sdk_market_event(self, venue, raw_event)

    def _accept_sdk_market_event(self, event, native_event):
        return _delivery._accept_sdk_market_event(self, event, native_event)

    def _mark_stream_disconnected(self, venue, event):
        return _delivery._mark_stream_disconnected(self, venue, event)

    def _begin_sdk_event_drain(self):
        return _delivery._begin_sdk_event_drain(self)

    def _finish_sdk_event_drain(self):
        return _delivery._finish_sdk_event_drain(self)

    def _drain_sdk_events(self):
        return _delivery._drain_sdk_events(self)

    def _drain_sdk_events_locked(self):
        return _delivery._drain_sdk_events_locked(self)

    def _copy_or_normalize_bar(self, bar):
        return _market._copy_or_normalize_bar(self, bar)

    def _copy_history_bar_sequence(self, bars):
        return _market._copy_history_bar_sequence(self, bars)

    preserve_raw_bars = _market.preserve_raw_bars

    @staticmethod
    def _is_default_history_request(timeframe, compression, since, limit):
        return _market._is_default_history_request(timeframe, compression, since, limit)

    @staticmethod
    def _history_request_key(dataname, timeframe, compression, since, limit):
        return _market._history_request_key(dataname, timeframe, compression, since, limit)

    def _clear_history_query_cache(self, dataname):
        return _market._clear_history_query_cache(self, dataname)

    def _recover_sdk_startup_journal(self):
        return _execution._recover_sdk_startup_journal(self)

    def _ensure_sdk_direct_api_assembly(self):
        return _execution._ensure_sdk_direct_api_assembly(self)

    def _ensure_api_ready(self):
        return _execution._ensure_api_ready(self)

    def _ensure_api_ready_under_activity(self):
        return _execution._ensure_api_ready_under_activity(self)

    def _ensure_sdk_event_batch_consumer_claimed(self):
        return _execution._ensure_sdk_event_batch_consumer_claimed(self)

    def _claim_sdk_event_batch_consumer_locked(self):
        return _execution._claim_sdk_event_batch_consumer_locked(self)

    def _sdk_event_batch_stop_unproven(self):
        return _execution._sdk_event_batch_stop_unproven(self)

    def _retain_unproven_sdk_event_batch(self):
        return _execution._retain_unproven_sdk_event_batch(self)

    def _order_to_payload(self, order):
        return _execution._order_to_payload(self, order)

    @staticmethod
    def _order_type_to_payload(order):
        return _execution._order_type_to_payload(order)

    @staticmethod
    def _extract_dataname(data):
        return _execution._extract_dataname(data)

    def _masked_account_id(self):
        return _execution._masked_account_id(self)

    def _emit_broker_runtime_event(self, update):
        return _execution._emit_broker_runtime_event(self, update)

    @property
    def managed_execution_active(self):
        return _managed_bridge.managed_execution_active(self)

    @property
    def service_execution_group_active(self):
        return _managed_bridge.service_execution_group_active(self)

    def attach_service_execution_group_adapter(self, adapter):
        return _managed_bridge.attach_service_execution_group_adapter(self, adapter)

    def bind_strategy_execution_group(self, strategy, broker):
        return _managed_bridge.bind_strategy_execution_group(self, strategy, broker)

    def submit_group_order(self, strategy, broker, intent):
        return _managed_bridge.submit_group_order(self, strategy, broker, intent)

    def query_group_order(self, strategy, broker, group_id):
        return _managed_bridge.query_group_order(self, strategy, broker, group_id)

    def submit_group_roll_exit(self, strategy, broker, group_id, source_leg_id, limit_price):
        return _managed_bridge.submit_group_roll_exit(
            self, strategy, broker, group_id, source_leg_id, limit_price
        )

    def query_group_roll_exit(self, strategy, broker, action_id):
        return _managed_bridge.query_group_roll_exit(self, strategy, broker, action_id)

    def recover_group_order(self, strategy, broker, group_id, cursor=None, *, limit=32):
        return _managed_bridge.recover_group_order(
            self, strategy, broker, group_id, cursor, limit=limit
        )

    def read_group_residuals(self, strategy, broker, cursor=None, *, limit=32):
        return _managed_bridge.read_group_residuals(self, strategy, broker, cursor, limit=limit)

    def attach_managed_execution_adapter(self, adapter):
        return _managed_bridge.attach_managed_execution_adapter(self, adapter)

    def get_strategy_allocation(self, strategy_id):
        return _managed_bridge.get_strategy_allocation(self, strategy_id)

    def validate_managed_framework_projection(self, response, order):
        return _managed_bridge.validate_managed_framework_projection(self, response, order)

    def complete_managed_framework_projection(self, response, order):
        return _managed_bridge.complete_managed_framework_projection(self, response, order)

    def fail_managed_framework_projection(self, response, reason):
        return _managed_bridge.fail_managed_framework_projection(self, response, reason)

    @property
    def managed_provider_projection_enabled(self):
        return _managed_bridge.managed_provider_projection_enabled(self)

    @property
    def managed_provider_projection_blocked(self):
        return _managed_bridge.managed_provider_projection_blocked(self)

    def prepare_managed_provider_projection(self, update, order):
        return _managed_bridge.prepare_managed_provider_projection(self, update, order)

    def validate_managed_provider_projection(self, update, order):
        return _managed_bridge.validate_managed_provider_projection(self, update, order)

    def complete_managed_provider_projection(self, update, order):
        return _managed_bridge.complete_managed_provider_projection(self, update, order)

    def fail_managed_provider_projection(self, update, reason):
        return _managed_bridge.fail_managed_provider_projection(self, update, reason)

    @staticmethod
    def _incomplete_reconciliation_snapshot(reason):
        return _reconciliation_bridge._incomplete_reconciliation_snapshot(reason)

    @staticmethod
    def _reconciliation_timeout(timeout):
        return _reconciliation_bridge._reconciliation_timeout(timeout)

    def _active_sdk_reconciliation_api(self):
        return _reconciliation_bridge._active_sdk_reconciliation_api(self)

    def _select_reconciliation_route(self, api, exchange_name=None):
        return _reconciliation_bridge._select_reconciliation_route(self, api, exchange_name)

    def _reconciliation_facade(self, api, route):
        return _reconciliation_bridge._reconciliation_facade(self, api, route)

    def _prepare_reconciliation_handle(self, facade, *, correlation=None):
        return _reconciliation_bridge._prepare_reconciliation_handle(
            self, facade, correlation=correlation
        )

    def _queue_reconciliation_command(
        self,
        operation,
        *,
        api,
        route,
        facade,
        handle,
        timeout,
        local_ref=None,
        client_order_id=None,
        correlation=None,
    ):
        return _reconciliation_bridge._queue_reconciliation_command(
            self,
            operation,
            api=api,
            route=route,
            facade=facade,
            handle=handle,
            timeout=timeout,
            local_ref=local_ref,
            client_order_id=client_order_id,
            correlation=correlation,
        )

    def enqueue_order_reconciliation(self, local_ref, *, timeout=5.0):
        return _reconciliation_bridge.enqueue_order_reconciliation(self, local_ref, timeout=timeout)

    def enqueue_reconciliation(self, correlation=None, *, timeout=5.0):
        return _reconciliation_bridge.enqueue_reconciliation(self, correlation, timeout=timeout)

    def enqueue_reconcile(self):
        return _reconciliation_bridge.enqueue_reconcile(self)

    def reconciliation_snapshot(self, *, timeout=5.0):
        return _reconciliation_bridge.reconciliation_snapshot(self, timeout=timeout)

    def _invoke_sdk_reconciliation(self, command):
        return _reconciliation_bridge._invoke_sdk_reconciliation(self, command)

    def _project_reconciliation_result_async(self, api, route, facade, handle, result, *, command):
        return _reconciliation_bridge._project_reconciliation_result_async(
            self, api, route, facade, handle, result, command=command
        )

    def _project_reconciliation_result(
        self,
        api,
        route,
        facade,
        handle,
        result,
        *,
        verified=None,
        retain_for_apply=False,
        order_specific=False,
        retain_for_order=False,
        order_local_ref=None,
        expected_correlation=None,
    ):
        return _reconciliation_bridge._project_reconciliation_result(
            self,
            api,
            route,
            facade,
            handle,
            result,
            verified=verified,
            retain_for_apply=retain_for_apply,
            order_specific=order_specific,
            retain_for_order=retain_for_order,
            order_local_ref=order_local_ref,
            expected_correlation=expected_correlation,
        )
