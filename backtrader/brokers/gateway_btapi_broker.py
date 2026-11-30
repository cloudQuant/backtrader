"""Strict Gateway-mode bt_api_py Broker implementation (T-033).

Implements the frozen Scheme A + Scheme A2 Gateway execution boundary:
- Exposes ONLY shared Broker parameters (strips all 24 ``direct_params()``
  keys from its parameter descriptors and rejects them on construction with
  ``GATEWAY_CONFIGURATION_CONFLICT``).
- Enforces immutable ``LiveRunBinding(mode='gateway', ...)`` and rejects
  Direct Stores.
- Checkpoint 1 pre-dispatch gate (``contracts/readiness_and_auth_proof_v1.md``):
  verifies valid non-expired ``GatewayReadinessProof``, enforces mandatory
  Risk (``D62S-04``) and Execution (``D62S-05``), forbids ``DIRECT_PATH``
  bypass (``GATEWAY_DIRECT_PATH_BYPASS_FORBIDDEN``), refuses BOTH new opens
  AND close/reduce orders when Execution is unavailable (``D62S-09b``), blocks
  new opens when ``monitor_stop_new_active=True`` while allowing closes and
  ``direct.delegated_cancel``, and keeps running open/close/cancel unaffected
  when Runtime supervision control disconnects (``D62S-09c``).
- Emits canonical :mod:`backtrader.live_trading.run_status` shutdown summaries
  directly (retiring ``gateway_client_runner.contract_broker_summary``).
"""

from __future__ import annotations

from typing import Any, Optional

from ..errors import LiveCompositionError
from ..stores.btapistore.btapi_composition import (
    GatewayReadinessProof,
    LiveRunBinding,
    validate_gateway_readiness_proof,
    verify_run_binding,
)
from .btapibroker import _btapi_gateway_events as _gateway_events
from .btapibroker import _btapi_gateway_notifications as _gateway_notifications
from .btapibroker import _btapi_gateway_stream as _gateway_stream
from .btapibroker.base_btapi_broker import (
    DIRECT_ONLY_BROKER_PARAM_NAMES,
    SHARED_BTAPI_BROKER_PARAMS,
    normalize_shutdown_summary,
)
from .btapibroker.base_btapi_broker import BaseBtApiBroker

__all__ = ["GatewayBtApiBroker"]

_CLOSE_OFFSETS = frozenset({"close", "close_today", "close_yesterday", "reduce", "reduce_only"})


class GatewayBtApiBroker(BaseBtApiBroker):
    """Concrete Gateway-mode live Broker (strict five-component Scheme A + A2)."""

    params = SHARED_BTAPI_BROKER_PARAMS

    def __init__(self, **kwargs: Any) -> None:
        explicit_binding: Optional[LiveRunBinding] = kwargs.pop("run_binding", None)
        expected_run_id: Optional[str] = kwargs.pop("expected_run_id", None)
        require_readiness_proof: bool = bool(kwargs.pop("require_readiness_proof", False))

        # Reject Direct-only parameters before ParameterizedBase touches them.
        for key in sorted(DIRECT_ONLY_BROKER_PARAM_NAMES):
            if key in kwargs:
                raise LiveCompositionError("GATEWAY_CONFIGURATION_CONFLICT", detail=key)

        store = kwargs.get("store")
        from ..stores.direct_btapi_store import DirectBtApiStore

        if isinstance(store, DirectBtApiStore) or (
            store is not None
            and not getattr(store, "_gateway_mode", False)
            and getattr(store, "live_mode", None) == "direct"
        ):
            raise LiveCompositionError(
                "RUN_BINDING_MISMATCH", detail="direct_store_on_gateway_broker"
            )

        store_binding = getattr(store, "run_binding", None) if store is not None else None
        if explicit_binding is not None:
            if (
                not isinstance(explicit_binding, LiveRunBinding)
                or explicit_binding.mode != "gateway"
            ):
                raise LiveCompositionError(
                    "RUN_BINDING_MISMATCH", detail="gateway_broker_binding_mode"
                )
            if store_binding is not None:
                verify_run_binding(store_binding, explicit_binding)
            resolved_binding = explicit_binding
        elif store_binding is not None:
            if store_binding.mode != "gateway":
                raise LiveCompositionError(
                    "RUN_BINDING_MISMATCH", detail="gateway_broker_store_mode"
                )
            resolved_binding = store_binding
        else:
            resolved_binding = LiveRunBinding(
                mode="gateway",
                position_mode=str(kwargs.get("position_mode", "net")),
                market_data_only=bool(kwargs.get("market_data_only", False)),
            )

        if resolved_binding.market_data_only:
            kwargs["market_data_only"] = True

        super().__init__(run_binding=resolved_binding, **kwargs)
        self._strict_gateway_no_direct_path = True
        self._direct_on = False
        self._direct_attempted = False
        self._direct_stopping = False
        self._direct_execution_routing = None
        self._direct_exchange = None
        self._direct_strategy = None
        self._expected_run_id = expected_run_id
        self._require_readiness_proof = require_readiness_proof
        self._runtime_control_connected = True

    def set_runtime_control_connected(self, connected: bool) -> None:
        """Record Runtime supervisor channel connectivity (D62S-09c: informational only)."""
        self._runtime_control_connected = bool(connected)

    @property
    def runtime_control_connected(self) -> bool:
        return self._runtime_control_connected

    def check_gateway_dispatch_preconditions(
        self,
        *,
        action: str = "open",
        now_ns: Optional[int] = None,
    ) -> Optional[GatewayReadinessProof]:
        """Checkpoint 1 pre-dispatch gate implementing D62S-01..D62S-05 & D62S-09b/c.

        ``action`` is one of ``"open"``, ``"close"``, or ``"cancel"``.
        - ``"cancel"`` (``direct.delegated_cancel``): remains allowed even when
          Risk or Execution is unavailable, or Monitor ``STOP_NEW`` is active, or
          Runtime control is disconnected; still blocked if ``market_data_only=True``.
        - ``"open"`` and ``"close"``: require ``mode == "gateway"``,
          ``not market_data_only``, Risk ``READY`` (D62S-04), Execution ``READY``
          with ``execution_direct_path_disabled=True`` (D62S-05 / D62S-09b), and
          strategy principal stripped of ``SUBMIT``/``RESERVE`` (D62S-03).
          ``"open"`` additionally fails closed when ``monitor_stop_new_active=True``.
          Runtime control disconnection (``runtime_control_connected=False``) NEVER
          blocks an already-running strategy's open/close/cancel (D62S-09c).
        """
        if self._run_binding is None or self._run_binding.mode != "gateway":
            raise LiveCompositionError("RUN_BINDING_MISMATCH", detail="non_gateway_broker")
        if self.p.market_data_only or self._run_binding.market_data_only:
            raise LiveCompositionError("MODE_CONFLICT", detail="market_data_only_forbids_write")

        norm_action = str(action or "open").strip().lower()
        if norm_action in _CLOSE_OFFSETS:
            norm_action = "close"

        proof = (
            getattr(self.store, "gateway_readiness_proof", None) if self.store is not None else None
        )
        if proof is None:
            if self._require_readiness_proof:
                raise LiveCompositionError(
                    "GATEWAY_READINESS_COMPONENT_NOT_READY", detail="proof_missing"
                )
            return None

        if norm_action == "cancel":
            # D62S-04 / D62S-09b: delegated_cancel remains allowed during Risk/Execution outage,
            # while still checking Gateway reachability/version/principal/delegated_cancel_enabled.
            parsed = validate_gateway_readiness_proof(
                proof,
                expected_binding=self._run_binding,
                expected_run_id=self._expected_run_id,
                now_ns=now_ns,
                require_ready_for_write=False,
                allow_cancel_during_outage=True,
            )
            return parsed

        # Open and close both require full Risk + Execution readiness (D62S-04, D62S-05, D62S-09b).
        parsed = validate_gateway_readiness_proof(
            proof,
            expected_binding=self._run_binding,
            expected_run_id=self._expected_run_id,
            now_ns=now_ns,
            require_ready_for_write=True,
        )
        if norm_action == "open" and parsed.monitor_stop_new_active:
            raise LiveCompositionError(
                "GATEWAY_READINESS_COMPONENT_NOT_READY", detail="monitor_stop_new_active"
            )
        return parsed

    def get_shutdown_summary(self) -> Any:
        raw = super().get_shutdown_summary()
        return normalize_shutdown_summary(raw, mode="gateway")

    def _direct_active(self):
        return False

    def _direct_owns_stop(self):
        return False

    def _direct_selected(self):
        return False

    def _direct_start(self):
        raise LiveCompositionError("RUN_BINDING_MISMATCH", detail="direct_start_on_gateway_broker")

    def _direct_stop(self):
        raise LiveCompositionError("RUN_BINDING_MISMATCH", detail="direct_stop_on_gateway_broker")

    def _direct_execution_routing(self):
        return None

    def _direct_ledger_admission_error(self, order):
        return None

    def _direct_data_started(self, data):
        raise LiveCompositionError("RUN_BINDING_MISMATCH", detail="direct_data_on_gateway_broker")

    def poll_gateway_execution_events(self, strategy=None):
        return _gateway_events.poll_gateway_execution_events(self, strategy)

    def acknowledge_gateway_execution_events(self, strategy=None):
        return _gateway_events.acknowledge_gateway_execution_events(self, strategy)

    def gateway_execution_events_state(self, strategy):
        return _gateway_events.gateway_execution_events_state(self, strategy)

    def remember_gateway_order(self, order):
        return _gateway_events.remember_gateway_order(self, order)

    def close_gateway_execution_events(self):
        return _gateway_events.close_gateway_execution_events(self)

    def _poll_gateway_execution_events(self):
        return _gateway_events._poll_gateway_execution_events(self)

    def _gateway_targets(self, strategy):
        return _gateway_events._gateway_targets(self, strategy)

    def _poll_gateway_binding(self, binding):
        return _gateway_events._poll_gateway_binding(self, binding)

    def _fail_gateway_binding(self, binding, code):
        return _gateway_events._fail_gateway_binding(self, binding, code)

    def _gateway_data_name(self, binding, instrument):
        return _gateway_events._gateway_data_name(self, binding, instrument)

    def _remember_gateway_order(self, binding, order):
        return _gateway_events._remember_gateway_order(self, binding, order)

    def _apply_gateway_event(self, binding, event):
        return _gateway_events._apply_gateway_event(self, binding, event)

    def _apply_gateway_order(self, binding, event, observation):
        return _gateway_events._apply_gateway_order(self, binding, event, observation)

    def _apply_gateway_trade(self, binding, event, observation):
        return _gateway_events._apply_gateway_trade(self, binding, event, observation)

    def _gateway_fill_rows(self, row, client_order_id):
        return _gateway_events._gateway_fill_rows(self, row, client_order_id)

    def _gateway_order_snapshot(self, binding, client_order_id, order):
        return _gateway_events._gateway_order_snapshot(self, binding, client_order_id, order)

    def _rehydrate_gateway_orders(self, binding):
        return _gateway_events._rehydrate_gateway_orders(self, binding)

    def _restore_gateway_fills(self, binding, client_order_id, order):
        return _gateway_events._restore_gateway_fills(self, binding, client_order_id, order)

    def _gateway_previous_process_duplicate(self, order, event_id):
        return _gateway_events._gateway_previous_process_duplicate(self, order, event_id)

    def _gateway_binding(self, strategy, *, required=False, check_live=True):
        return _gateway_notifications._gateway_binding(
            self, strategy, required=required, check_live=check_live
        )

    def _gateway_check_live_scope(self, binding):
        return _gateway_notifications._gateway_check_live_scope(self, binding)

    def bind_gateway_notification_state(self, strategy, *, host, data_by_ref, orders_by_key):
        return _gateway_notifications.bind_gateway_notification_state(
            self, strategy, host=host, data_by_ref=data_by_ref, orders_by_key=orders_by_key
        )

    def _gateway_register_order(self, binding, request_key, order):
        return _gateway_notifications._gateway_register_order(self, binding, request_key, order)

    def register_gateway_notification_order(self, strategy, request_key, order):
        return _gateway_notifications.register_gateway_notification_order(
            self, strategy, request_key, order
        )

    def bind_strategy_notification_recovery(self, strategy, *args, **kwargs):
        return _gateway_notifications.bind_strategy_notification_recovery(
            self, strategy, *args, **kwargs
        )

    @staticmethod
    def _resolve_notification_order_key(binding, raw_key, candidate_keys=None):
        return _gateway_notifications._resolve_notification_order_key(
            binding, raw_key, candidate_keys
        )

    def arm_gateway_notification_state(self, strategy, through_sequence):
        return _gateway_notifications.arm_gateway_notification_state(
            self, strategy, through_sequence
        )

    def commit_gateway_trade_metadata(self, strategy, through_sequence):
        return _gateway_notifications.commit_gateway_trade_metadata(
            self, strategy, through_sequence
        )

    def _gateway_request(self, binding, order):
        return _gateway_notifications._gateway_request(self, binding, order)

    def _gateway_graph(self, binding, qorders, qtrades):
        return _gateway_notifications._gateway_graph(self, binding, qorders, qtrades)

    def _gateway_notice(self, binding, kind, ordinal, object_key, payload):
        return _gateway_notifications._gateway_notice(
            self, binding, kind, ordinal, object_key, payload
        )

    def _gateway_commit(self, binding, orders, trades, *, fee=None):
        return _gateway_notifications._gateway_commit(self, binding, orders, trades, fee=fee)

    def _gateway_prepare_notifications(self, strategy, orders, trades):
        return _gateway_notifications._gateway_prepare_notifications(self, strategy, orders, trades)

    def _gateway_validate_notification_entry(self, strategy, order=None):
        return _gateway_notifications._gateway_validate_notification_entry(self, strategy, order)

    def _gateway_validate_fee_notifications(self, strategy, order, corrections, done):
        return _gateway_notifications._gateway_validate_fee_notifications(
            self, strategy, order, corrections, done
        )

    def _gateway_validate_fee_inner(self, binding, order, corrections, done):
        return _gateway_notifications._gateway_validate_fee_inner(
            self, binding, order, corrections, done
        )

    def _gateway_prepare_fee_notification(self, strategy, order, trade, delta, currency, sequence):
        return _gateway_notifications._gateway_prepare_fee_notification(
            self, strategy, order, trade, delta, currency, sequence
        )

    def _gateway_confirm_notifications(self, strategy, receipt):
        return _gateway_notifications._gateway_confirm_notifications(self, strategy, receipt)

    def _gateway_abort_notifications(self, strategy, receipt):
        return _gateway_notifications._gateway_abort_notifications(self, strategy, receipt)

    def _gateway_resume_notifications(self, strategy, qorders=None, qtrades=None):
        return _gateway_notifications._gateway_resume_notifications(
            self, strategy, qorders, qtrades
        )

    def _gateway_metadata_checkpoint(self, binding, checkpoint, batch, *, require_order):
        return _gateway_notifications._gateway_metadata_checkpoint(
            self, binding, checkpoint, batch, require_order=require_order
        )

    def assert_gateway_notifications_ackable(self, strategy, sequence):
        return _gateway_notifications.assert_gateway_notifications_ackable(self, strategy, sequence)

    def restore_gateway_notification_state(self, strategy):
        return _gateway_notifications.restore_gateway_notification_state(self, strategy)

    def replay_gateway_notifications(self, strategy):
        return _gateway_notifications.replay_gateway_notifications(self, strategy)

    def _gateway_auto_bind(self, strategy=None):
        return _gateway_stream._gateway_auto_bind(self, strategy)

    def bind_gateway_execution_events(self, *args, **kwargs):
        return _gateway_stream.bind_gateway_execution_events(self, *args, **kwargs)

    def bind_gateway_execution_stream(
        self,
        strategy,
        *,
        api,
        host,
        data_by_ref,
        orders_by_key,
        time_policy,
        instrument_by_ref,
        page_limit=128,
        timeout_seconds=1.0,
        sequence=None,
    ):
        return _gateway_stream.bind_gateway_execution_stream(
            self,
            strategy,
            api=api,
            host=host,
            data_by_ref=data_by_ref,
            orders_by_key=orders_by_key,
            time_policy=time_policy,
            instrument_by_ref=instrument_by_ref,
            page_limit=page_limit,
            timeout_seconds=timeout_seconds,
            sequence=sequence,
        )

    def gateway_risk_summary(self):
        return _gateway_stream.gateway_risk_summary(self)

    def gateway_execution_stream_status(self):
        return _gateway_stream.gateway_execution_stream_status(self)

    def _gateway_notify_local(self, binding, order):
        return _gateway_stream._gateway_notify_local(self, binding, order)

    def _gateway_require_trade_qualification(self, data, instrument):
        return _gateway_stream._gateway_require_trade_qualification(self, data, instrument)

    def _gateway_strategy_position_observation(
        self, binding, instrument, unit, *, order=None, close=None
    ):
        return _gateway_stream._gateway_strategy_position_observation(
            self, binding, instrument, unit, order=order, close=close
        )

    def _gateway_position_scope(self, data):
        return _gateway_stream._gateway_position_scope(self, data)

    @staticmethod
    def _gateway_exact_float(size):
        return _gateway_stream._gateway_exact_float(size)

    def get_closable(self, data, side):
        return _gateway_stream.get_closable(self, data, side)

    def _gateway_position_view(self, data, side=None):
        return _gateway_stream._gateway_position_view(self, data, side)

    def _gateway_submit_order(self, order):
        if not self._is_market_data_only():
            self._check_gateway_order_readiness(order)
        return _gateway_stream._gateway_submit_order(self, order)

    def _check_gateway_order_readiness(self, order):
        # The readiness contract is opt-in, or applies whenever a proof was
        # supplied. Preserve the ordinary optional-component route otherwise.
        if (
            self._require_readiness_proof
            or getattr(self.store, "gateway_readiness_proof", None) is not None
        ):
            offset = order.info.get("offset")
            action = (
                "close"
                if offset in _CLOSE_OFFSETS or order.info.get("reduce_only") is True
                else "open"
            )
            return self.check_gateway_dispatch_preconditions(action=action)
        return None

    def _gateway_reservation_absent(self, binding, key):
        return _gateway_stream._gateway_reservation_absent(self, binding, key)

    def _gateway_release_unsent(self, binding, order, key):
        return _gateway_stream._gateway_release_unsent(self, binding, order, key)

    def _gateway_finalize_rejection(self, binding, order, key, code, info=None):
        return _gateway_stream._gateway_finalize_rejection(self, binding, order, key, code, info)

    def _gateway_cancel_order(self, order):
        if not self._is_market_data_only() and (
            self._require_readiness_proof
            or getattr(self.store, "gateway_readiness_proof", None) is not None
        ):
            self.check_gateway_dispatch_preconditions(action="cancel")
        return _gateway_stream._gateway_cancel_order(self, order)

    def _gateway_finalize_release(self, binding, order, key):
        return _gateway_stream._gateway_finalize_release(self, binding, order, key)

    def _gateway_risk_prepare(self, binding, key, permit):
        return _gateway_stream._gateway_risk_prepare(self, binding, key, permit)

    def _gateway_risk_observation(self, binding, key):
        return _gateway_stream._gateway_risk_observation(self, binding, key)

    def _gateway_risk_learn(self, binding, key):
        return _gateway_stream._gateway_risk_learn(self, binding, key)

    def _gateway_risk_release_unsent(self, binding, order, key):
        return _gateway_stream._gateway_risk_release_unsent(self, binding, order, key)

    def _gateway_risk_cancel(self, binding, order, key):
        return _gateway_stream._gateway_risk_cancel(self, binding, order, key)

    def _gateway_risk_recover(self, binding, order, key):
        return _gateway_stream._gateway_risk_recover(self, binding, order, key)

    def _gateway_risk_step(self, binding, notice, key):
        return _gateway_stream._gateway_risk_step(self, binding, notice, key)

    def _gateway_stop_working_orders(self):
        return _gateway_stream._gateway_stop_working_orders(self)

    def _gateway_unreachable(self, *, reconnect=False):
        return _gateway_stream._gateway_unreachable(self, reconnect=reconnect)

    def _gateway_session_stale(self, binding):
        return _gateway_stream._gateway_session_stale(self, binding)

    def _gateway_rebind_session(self, binding):
        return _gateway_stream._gateway_rebind_session(self, binding)

    def _gateway_stream_check(self, binding, *, connected_required=True):
        return _gateway_stream._gateway_stream_check(
            self, binding, connected_required=connected_required
        )

    def _gateway_stream_order(self, binding, key, order, *, allow_unreserved=False):
        return _gateway_stream._gateway_stream_order(
            self, binding, key, order, allow_unreserved=allow_unreserved
        )

    def _gateway_stream_events(self, host, after=0, *, page_size=None, max_events=None):
        return _gateway_stream._gateway_stream_events(
            self, host, after, page_size=page_size, max_events=max_events
        )

    @staticmethod
    def _ensure_gateway_trade_facts(binding):
        return _gateway_stream._ensure_gateway_trade_facts(binding)

    @staticmethod
    def _reset_gateway_trade_facts(binding):
        return _gateway_stream._reset_gateway_trade_facts(binding)

    @staticmethod
    def _index_gateway_trade_fact(binding, candidate):
        return _gateway_stream._index_gateway_trade_fact(binding, candidate)

    def _refresh_gateway_trade_facts(self, binding, checkpoint, *, target_sequence=0):
        return _gateway_stream._refresh_gateway_trade_facts(
            self, binding, checkpoint, target_sequence=target_sequence
        )

    @staticmethod
    def _gateway_host_pass_snapshot(host):
        return _gateway_stream._gateway_host_pass_snapshot(host)

    @staticmethod
    def _gateway_snapshot_record(host, pass_snapshot, key):
        return _gateway_stream._gateway_snapshot_record(host, pass_snapshot, key)

    @staticmethod
    def _gateway_snapshot_context(pass_snapshot, key):
        return _gateway_stream._gateway_snapshot_context(pass_snapshot, key)

    @staticmethod
    def _resolve_execution_parent_child_key(binding, notice, request_key):
        return _gateway_stream._resolve_execution_parent_child_key(binding, notice, request_key)

    def _gateway_execution_parent_event_binding(self, binding, event, order, parent_key):
        return _gateway_stream._gateway_execution_parent_event_binding(
            self, binding, event, order, parent_key
        )

    def _gateway_stream_event_binding(self, binding, event, order):
        return _gateway_stream._gateway_stream_event_binding(self, binding, event, order)

    def _gateway_stream_next(self):
        return _gateway_stream._gateway_stream_next(self)
