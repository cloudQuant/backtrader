"""Strict Direct-mode bt_api_py Broker implementation (T-032).

Owns Direct mode execution parameters (``direct_params()`` including
``waiting_orders``, ``direct_facts_timeout``, ``strategy_dir``), enforces
immutable ``LiveRunBinding(mode='direct', ...)``, rejects Gateway Stores,
and emits canonical :mod:`backtrader.live_trading.run_status` shutdown summaries.
"""

from __future__ import annotations

from typing import Any, Optional

from ..errors import LiveCompositionError
from ..stores.btapistore.btapi_composition import LiveRunBinding, verify_run_binding
from .btapibroker.base_btapi_broker import (
    SHARED_BTAPI_BROKER_PARAMS,
    normalize_shutdown_summary,
)
from .btapibroker._btapi_direct_mode import direct_params
from .btapibroker import _btapi_direct_mode as _direct_impl
from .btapibroker.base_btapi_broker import BaseBtApiBroker

__all__ = ["DirectBtApiBroker"]


class DirectBtApiBroker(BaseBtApiBroker):
    """Concrete Direct-mode live Broker."""

    params = SHARED_BTAPI_BROKER_PARAMS + direct_params()

    def __init__(self, **kwargs: Any) -> None:
        explicit_binding: Optional[LiveRunBinding] = kwargs.pop("run_binding", None)
        store = kwargs.get("store")
        from ..stores.gateway_btapi_store import GatewayBtApiStore

        if isinstance(store, GatewayBtApiStore) or getattr(store, "_gateway_mode", False):
            raise LiveCompositionError(
                "RUN_BINDING_MISMATCH", detail="gateway_store_on_direct_broker"
            )

        store_binding = getattr(store, "run_binding", None) if store is not None else None
        if explicit_binding is not None:
            if (
                not isinstance(explicit_binding, LiveRunBinding)
                or explicit_binding.mode != "direct"
            ):
                raise LiveCompositionError(
                    "RUN_BINDING_MISMATCH", detail="direct_broker_binding_mode"
                )
            if store_binding is not None:
                verify_run_binding(store_binding, explicit_binding)
            resolved_binding = explicit_binding
        elif store_binding is not None:
            if store_binding.mode != "direct":
                raise LiveCompositionError(
                    "RUN_BINDING_MISMATCH", detail="direct_broker_store_mode"
                )
            resolved_binding = store_binding
        else:
            resolved_binding = LiveRunBinding(
                mode="direct",
                position_mode=str(kwargs.get("position_mode", "net")),
                market_data_only=bool(kwargs.get("market_data_only", False)),
            )

        if resolved_binding.market_data_only:
            kwargs["market_data_only"] = True

        _direct_impl._direct_init_state(self)
        super().__init__(run_binding=resolved_binding, **kwargs)
        self._strict_gateway_no_direct_path = False

    def get_shutdown_summary(self) -> Any:
        raw = super().get_shutdown_summary()
        return normalize_shutdown_summary(raw, mode="direct")

    def _direct_init_state(self):
        return _direct_impl._direct_init_state(self)

    def _direct_selected(self):
        return _direct_impl._direct_selected(self)

    def _direct_active(self):
        return _direct_impl._direct_active(self)

    def _direct_owns_stop(self):
        return _direct_impl._direct_owns_stop(self)

    def _direct_stop_requested(self):
        return _direct_impl._direct_stop_requested(self)

    def _direct_start_stop_boundary(self, boundary):
        return _direct_impl._direct_start_stop_boundary(self, boundary)

    def _direct_start_write_pending(self):
        return _direct_impl._direct_start_write_pending(self)

    def _direct_start(self):
        return _direct_impl._direct_start(self)

    @staticmethod
    def _direct_require_flat_account(facts):
        return _direct_impl._direct_require_flat_account(facts)

    def _direct_resolve_exchange(self):
        return _direct_impl._direct_resolve_exchange(self)

    def _direct_account_reference(self):
        return _direct_impl._direct_account_reference(self)

    def _direct_read_startup_facts(self):
        return _direct_impl._direct_read_startup_facts(self)

    def _direct_read_facts(self, *, trades=False, all_orders=False, **sections):
        return _direct_impl._direct_read_facts(
            self, trades=trades, all_orders=all_orders, **sections
        )

    def _direct_reconcile(self, facts):
        return _direct_impl._direct_reconcile(self, facts)

    def _direct_settle_marker_without_order(self, marker, facts, report=None):
        return _direct_impl._direct_settle_marker_without_order(self, marker, facts, report)

    @staticmethod
    def _direct_note_not_found(report, marker, evidence):
        return _direct_impl._direct_note_not_found(report, marker, evidence)

    def _direct_resolve_unknown_marker(self, marker, order_event, live_event, day):
        return _direct_impl._direct_resolve_unknown_marker(
            self, marker, order_event, live_event, day
        )

    @staticmethod
    def _direct_notice_summary(marker):
        return _direct_impl._direct_notice_summary(marker)

    def _direct_queue_not_found_notices(self, day, report):
        return _direct_impl._direct_queue_not_found_notices(self, day, report)

    def _direct_queue_notice(self, marker):
        return _direct_impl._direct_queue_notice(self, marker)

    def _direct_build_notice(self, marker, data):
        return _direct_impl._direct_build_notice(self, marker, data)

    def _direct_record_takeover(self, order):
        return _direct_impl._direct_record_takeover(self, order)

    def _direct_settlement_resolvable(self, marker, day):
        return _direct_impl._direct_settlement_resolvable(self, marker, day)

    def _direct_resolvable_settlement_markers(self, day):
        return _direct_impl._direct_resolvable_settlement_markers(self, day)

    def _direct_begin_settlement_resolution(self, day, source, *, schedule=True):
        return _direct_impl._direct_begin_settlement_resolution(
            self, day, source, schedule=schedule
        )

    def _direct_schedule_settlement_attempt(self, resolution):
        return _direct_impl._direct_schedule_settlement_attempt(self, resolution)

    def _direct_end_settlement_resolution(self, resolution, status, reason=None):
        return _direct_impl._direct_end_settlement_resolution(self, resolution, status, reason)

    def _direct_close_settlement_marker(self, marker_id, day, generation, outcome):
        return _direct_impl._direct_close_settlement_marker(
            self, marker_id, day, generation, outcome
        )

    def _direct_settlement_attempt(self, day, settle, *, generation=None):
        return _direct_impl._direct_settlement_attempt(self, day, settle, generation=generation)

    def _direct_apply_settlement_attempt(self, payload):
        return _direct_impl._direct_apply_settlement_attempt(self, payload)

    def _direct_settlement_poll(self):
        return _direct_impl._direct_settlement_poll(self)

    def _direct_load_local(self, positions, prices, snapshot_day, trading_day):
        return _direct_impl._direct_load_local(self, positions, prices, snapshot_day, trading_day)

    def _direct_split_of(self, symbol):
        return _direct_impl._direct_split_of(self, symbol)

    def _direct_settle(self):
        return _direct_impl._direct_settle(self)

    def _direct_settle_call(self):
        return _direct_impl._direct_settle_call(self)

    def _direct_note_settlement_write(self, outcome):
        return _direct_impl._direct_note_settlement_write(self, outcome)

    def _direct_read_permissions(self):
        return _direct_impl._direct_read_permissions(self)

    @staticmethod
    def _direct_permission_report(facts):
        return _direct_impl._direct_permission_report(facts)

    def _direct_permissions_current(self):
        return _direct_impl._direct_permissions_current(self)

    def _direct_permission_denial(self, symbol):
        return _direct_impl._direct_permission_denial(self, symbol)

    def take_over_restored_orders(self, strategy):
        return _direct_impl.take_over_restored_orders(self, strategy)

    def get_restored_orders(self):
        return _direct_impl.get_restored_orders(self)

    def get_direct_reconcile_report(self):
        return _direct_impl.get_direct_reconcile_report(self)

    def direct_writes_blocked(self):
        return _direct_impl.direct_writes_blocked(self)

    def recover_direct_trade_projection(self, order):
        """Recover a verifiable local fill under its original journal binding."""
        return _direct_impl._direct_fills_gaps.recover_direct_trade_projection(self, order)

    def recover_direct_routed_projection(self, order):
        """Recover a verifiable routed fill under its original journal binding."""
        return _direct_impl._direct_execution_projection.recover_direct_routed_projection(
            self, order
        )

    def recover_direct_notification_projection(self, order):
        """Retry one failed Trade journal write against the same in-process objects."""
        with self._direct_lock:
            recovery = (self._strategy_notification_recovery or {}).get(id(order.owner))
            if recovery is None:
                raise RuntimeError("direct_notification_binding_unavailable")
            return recovery.recover_direct_notification(order)

    def get_direct_refresh_counts(self):
        return _direct_impl.get_direct_refresh_counts(self)

    def _direct_catalog_counters(self):
        return _direct_impl._direct_catalog_counters(self)

    def _direct_symbol(self, data):
        return _direct_impl._direct_symbol(self, data)

    def _direct_sync_net(self, symbol):
        return _direct_impl._direct_sync_net(self, symbol)

    def _direct_getposition(self, data, clone=True, side=None):
        return _direct_impl._direct_getposition(self, data, clone, side)

    def get_closable(self, data, side):
        return _direct_impl.get_closable(self, data, side)

    def _direct_closable(self, symbol, side, exclude_ref=None):
        return _direct_impl._direct_closable(self, symbol, side, exclude_ref)

    def _direct_apply_balance(self, balance):
        return _direct_impl._direct_apply_balance(self, balance)

    def _direct_tag_order(self, order, valid, offset):
        return _direct_impl._direct_tag_order(self, order, valid, offset)

    def _direct_execution_routing(self):
        return _direct_impl._direct_execution_routing(self)

    def _direct_execution_intent_identity(self, meta):
        return _direct_impl._direct_execution_intent_identity(self, meta)

    def _direct_routed_place_outcome(self, order, meta, outcome):
        return _direct_impl._direct_routed_place_outcome(self, order, meta, outcome)

    def _direct_apply_routed_place(self, order, meta, result):
        return _direct_impl._direct_apply_routed_place(self, order, meta, result)

    def _direct_execution_facts_port(self):
        return _direct_impl._direct_execution_facts_port(self)

    def set_direct_execution_facts_port(self, port):
        return _direct_impl.set_direct_execution_facts_port(self, port)

    def _direct_execution_application(self):
        return _direct_impl._direct_execution_application(self)

    def _direct_execution_registry(self, app):
        return _direct_impl._direct_execution_registry(self, app)

    def _direct_execution_run_id(self):
        return _direct_impl._direct_execution_run_id(self)

    def _direct_execution_projection_poll(self):
        return _direct_impl._direct_execution_projection_poll(self)

    def _direct_projected_fact(self, record, fact, code):
        return _direct_impl._direct_projected_fact(self, record, fact, code)

    def _direct_projected_notification(self, record, notification, *, status_changed=False):
        return _direct_impl._direct_projected_notification(
            self, record, notification, status_changed=status_changed
        )

    def _direct_projected_delta(self, record, delta):
        return _direct_impl._direct_projected_delta(self, record, delta)

    def execution_projection_snapshot(self):
        return _direct_impl.execution_projection_snapshot(self)

    def execution_projection_metadata(self):
        return _direct_impl.execution_projection_metadata(self)

    def restore_execution_projection(self, entries, *, state=None, orders=None):
        return _direct_impl.restore_execution_projection(self, entries, state=state, orders=orders)

    def get_execution_projection_status(self):
        return _direct_impl.get_execution_projection_status(self)

    def _direct_submit(self, order):
        return _direct_impl._direct_submit(self, order)

    def _direct_precheck(self, order, meta, *, switch_may_wait=False):
        return _direct_impl._direct_precheck(self, order, meta, switch_may_wait=switch_may_wait)

    def _direct_route(self, order):
        return _direct_impl._direct_route(self, order)

    def _direct_note_refusal(self, order, code, reasons):
        return _direct_impl._direct_note_refusal(self, order, code, reasons)

    def _direct_phase(self, symbol, at=None):
        return _direct_impl._direct_phase(self, symbol, at)

    def _direct_waiting_instrument_status(self, order, meta, now, *, calendar_version=None):
        return _direct_impl._direct_waiting_instrument_status(
            self, order, meta, now, calendar_version=calendar_version
        )

    def _direct_instrument_status_scope(self, order, meta, *, at=None):
        return _direct_impl._direct_instrument_status_scope(self, order, meta, at=at)

    def _direct_note_instrument_status(self, order, status, code):
        return _direct_impl._direct_note_instrument_status(self, order, status, code)

    def _direct_reject(self, order, reason):
        return _direct_impl._direct_reject(self, order, reason)

    def _direct_dispatch(self, order, meta):
        return _direct_impl._direct_dispatch(self, order, meta)

    def _direct_request(self, order, meta):
        return _direct_impl._direct_request(self, order, meta)

    def _direct_seed_configured_venues(self):
        return _direct_impl._direct_seed_configured_venues(self)

    def _direct_quantity_unit(self, symbol):
        return _direct_impl._direct_quantity_unit(self, symbol)

    def _direct_mark(self, meta, status, **facts):
        return _direct_impl._direct_mark(self, meta, status, **facts)

    def _direct_cancel(self, order):
        return _direct_impl._direct_cancel(self, order)

    def _direct_cancel_routed(self, order, meta):
        return _direct_impl._direct_cancel_routed(self, order, meta)

    def _direct_cancel_refusal(self, meta):
        return _direct_impl._direct_cancel_refusal(self, meta)

    def _direct_cancel_identity(self, meta):
        return _direct_impl._direct_cancel_identity(self, meta)

    def _direct_next(self):
        return _direct_impl._direct_next(self)

    def _direct_drain_events(self):
        return _direct_impl._direct_drain_events(self)

    def _direct_event_keys(self, event):
        return _direct_impl._direct_event_keys(self, event)

    def _direct_day_keys(self, keys, day):
        return _direct_impl._direct_day_keys(self, keys, day)

    def _direct_index_order(self, keys, ref, day, *, replace=True):
        return _direct_impl._direct_index_order(self, keys, ref, day, replace=replace)

    def _direct_order_day(self, ref):
        return _direct_impl._direct_order_day(self, ref)

    def _direct_order_for_event(self, event):
        return _direct_impl._direct_order_for_event(self, event)

    def _direct_note_other_day_return(self, event):
        return _direct_impl._direct_note_other_day_return(self, event)

    def _direct_same_trading_day(self, ref, key, fields):
        return _direct_impl._direct_same_trading_day(self, ref, key, fields)

    def _direct_process_event(self, event):
        return _direct_impl._direct_process_event(self, event)

    def _direct_trade_buffer_stats(self):
        return _direct_impl._direct_trade_buffer_stats(self)

    def _direct_buffer_trade(self, event):
        return _direct_impl._direct_buffer_trade(self, event)

    def _direct_retry_buffered_trades(self):
        return _direct_impl._direct_retry_buffered_trades(self)

    def _direct_expire_buffered_trades(self, *, reason=None):
        return _direct_impl._direct_expire_buffered_trades(self, reason=reason)

    def _direct_unmatched_trade(self, event, reason):
        return _direct_impl._direct_unmatched_trade(self, event, reason)

    def _direct_process_matched(self, order, event):
        return _direct_impl._direct_process_matched(self, order, event)

    def _direct_finish(self, order, meta, final):
        return _direct_impl._direct_finish(self, order, meta, final)

    def _direct_resolve_unknown(self, meta, status):
        return _direct_impl._direct_resolve_unknown(self, meta, status)

    @staticmethod
    def _direct_trade_key(event):
        return _direct_impl._direct_trade_key(event)

    def _direct_applied_set(self):
        return _direct_impl._direct_applied_set(self)

    def _direct_is_applied_truncated(self, day=None):
        return _direct_impl._direct_is_applied_truncated(self, day)

    def _direct_remember_trade(self, event):
        return _direct_impl._direct_remember_trade(self, event)

    def _direct_apply_trade_to_legs(self, event):
        return _direct_impl._direct_apply_trade_to_legs(self, event)

    def _direct_apply_trade(self, order, meta, event):
        return _direct_impl._direct_apply_trade(self, order, meta, event)

    def _direct_write_snapshot(self):
        return _direct_impl._direct_write_snapshot(self)

    def _direct_feed_binding(self, data):
        return _direct_impl._direct_feed_binding(self, data)

    def _direct_feed_calendar_ref(self, data):
        return _direct_impl._direct_feed_calendar_ref(self, data)

    def _direct_symbol_calendar_ref(self, symbol):
        return _direct_impl._direct_symbol_calendar_ref(self, symbol)

    def _direct_enqueue_waiting(self, order, meta):
        return _direct_impl._direct_enqueue_waiting(self, order, meta)

    def _direct_restore_waiting(self):
        return _direct_impl._direct_restore_waiting(self)

    def _direct_waiting_notices(self):
        return _direct_impl._direct_waiting_notices(self)

    def _direct_data_started(self, data):
        return _direct_impl._direct_data_started(self, data)

    def _direct_waiting_calendar_disposition(self, record):
        return _direct_impl._direct_waiting_calendar_disposition(self, record)

    def _direct_waiting_calendar_block(self, record):
        return _direct_impl._direct_waiting_calendar_block(self, record)

    def _direct_pause_waiting(self, record, disposition, *, order=None):
        return _direct_impl._direct_pause_waiting(self, record, disposition, order=order)

    def _direct_adopt_waiting(self, record, data):
        return _direct_impl._direct_adopt_waiting(self, record, data)

    def _direct_build_waiting_order(self, record, data):
        return _direct_impl._direct_build_waiting_order(self, record, data)

    def _direct_hand_over(self, order):
        return _direct_impl._direct_hand_over(self, order)

    def _direct_build_awaiting(self):
        return _direct_impl._direct_build_awaiting(self)

    def _direct_dispatch_waiting(self):
        return _direct_impl._direct_dispatch_waiting(self)

    def _direct_dispatch_waiting_order(self, order, meta):
        return _direct_impl._direct_dispatch_waiting_order(self, order, meta)

    def _direct_start_facts_poller(self):
        return _direct_impl._direct_start_facts_poller(self)

    def _direct_facts_loop(self):
        return _direct_impl._direct_facts_loop(self)

    def _direct_consume_facts(self):
        return _direct_impl._direct_consume_facts(self)

    def _direct_audit(self, facts):
        return _direct_impl._direct_audit(self, facts)

    def _direct_roll_trading_day(self, trading_day):
        return _direct_impl._direct_roll_trading_day(self, trading_day)

    def _direct_read_dropped(self):
        return _direct_impl._direct_read_dropped(self)

    def _direct_generation_probe(self):
        return _direct_impl._direct_generation_probe(self)

    def _direct_check_return_gap(self):
        return _direct_impl._direct_check_return_gap(self)

    def _direct_account_gap_pending(self):
        return _direct_impl._direct_account_gap_pending(self)

    def _direct_signal_return_gap(self, cause, **facts):
        return _direct_impl._direct_signal_return_gap(self, cause, **facts)

    def _direct_return_gap_poll(self):
        return _direct_impl._direct_return_gap_poll(self)

    def _direct_return_gap_reads(self, seq):
        return _direct_impl._direct_return_gap_reads(self, seq)

    def _direct_apply_return_gap(self, payload):
        return _direct_impl._direct_apply_return_gap(self, payload)

    def _direct_retry_return_gap(self, gap, reason, blockers):
        return _direct_impl._direct_retry_return_gap(self, gap, reason, blockers)

    def _direct_reconcile_return_gap(self, facts, gap):
        return _direct_impl._direct_reconcile_return_gap(self, facts, gap)

    def _direct_gap_order_absent(self, order, meta, gap):
        return _direct_impl._direct_gap_order_absent(self, order, meta, gap)

    def _direct_end_return_gap(self, status, reason):
        return _direct_impl._direct_end_return_gap(self, status, reason)

    def _direct_fill_gap_stats(self):
        return _direct_impl._direct_fill_gap_stats(self)

    def _direct_fill_gap_block(self, symbol):
        return _direct_impl._direct_fill_gap_block(self, symbol)

    def _direct_fill_progress(self, order, meta):
        return _direct_impl._direct_fill_progress(self, order, meta)

    def _direct_publish_fill_gap(self, key, entry):
        return _direct_impl._direct_publish_fill_gap(self, key, entry)

    def _direct_mark_fill_gap(self, key, entry, state):
        return _direct_impl._direct_mark_fill_gap(self, key, entry, state)

    def _direct_check_fill_gaps(self):
        return _direct_impl._direct_check_fill_gaps(self)

    def _direct_fill_gaps_after_read(self, facts, gap):
        return _direct_impl._direct_fill_gaps_after_read(self, facts, gap)

    def _direct_open_restart_fill_gap(self, marker, event, applied):
        return _direct_impl._direct_open_restart_fill_gap(self, marker, event, applied)

    def _direct_session_probe(self):
        return _direct_impl._direct_session_probe(self)

    def _direct_day_switch_active(self):
        return _direct_impl._direct_day_switch_active(self)

    def _direct_note_trading_day(self, day, source):
        return _direct_impl._direct_note_trading_day(self, day, source)

    def _direct_enter_day_switch(self, day, source):
        return _direct_impl._direct_enter_day_switch(self, day, source)

    def _direct_request_day_switch(self, day, *, settle=True):
        return _direct_impl._direct_request_day_switch(self, day, settle=settle)

    def _direct_day_switch_poll(self):
        return _direct_impl._direct_day_switch_poll(self)

    def _direct_day_switch_reads(self, target, *, settle=True):
        return _direct_impl._direct_day_switch_reads(self, target, settle=settle)

    def _direct_day_switch_settlement(self, outcome):
        return _direct_impl._direct_day_switch_settlement(self, outcome)

    def _direct_apply_day_switch(self, payload):
        return _direct_impl._direct_apply_day_switch(self, payload)

    def _direct_complete_day_switch(self, switch, payload):
        return _direct_impl._direct_complete_day_switch(self, switch, payload)

    def _direct_finish_day_switch(self, switch, status, reason):
        return _direct_impl._direct_finish_day_switch(self, switch, status, reason)

    @staticmethod
    def _direct_day_bound_event(events, keys, day):
        return _direct_impl._direct_day_bound_event(events, keys, day)

    def _direct_day_switch_markers(self, facts, to_day, switch):
        return _direct_impl._direct_day_switch_markers(self, facts, to_day, switch)

    def _direct_switch_terminal(self, order, meta, event):
        return _direct_impl._direct_switch_terminal(self, order, meta, event)

    def _direct_calendar_feed_row(self, feed, state, *, previous=None, reason=None):
        return _direct_impl._direct_calendar_feed_row(
            self, feed, state, previous=previous, reason=reason
        )

    @staticmethod
    def _direct_calendar_aggregate(rows):
        return _direct_impl._direct_calendar_aggregate(rows)

    def _direct_trading_calendar_report(self):
        return _direct_impl._direct_trading_calendar_report(self)

    def _direct_refresh_feed_calendars(self, to_day):
        return _direct_impl._direct_refresh_feed_calendars(self, to_day)

    def _direct_calendar_check(self, symbol, to_day):
        return _direct_impl._direct_calendar_check(self, symbol, to_day)

    def _direct_day_switch_positions(self, facts, to_day, switch):
        return _direct_impl._direct_day_switch_positions(self, facts, to_day, switch)

    def _direct_day_switch_trades(self, facts, to_day):
        return _direct_impl._direct_day_switch_trades(self, facts, to_day)

    def _direct_stop(self):
        return _direct_impl._direct_stop(self)

    def _direct_stop_after_failed_start(self):
        return _direct_impl._direct_stop_after_failed_start(self)

    def _direct_release_lock(self):
        return _direct_impl._direct_release_lock(self)

    def _direct_poller_settle(self):
        return _direct_impl._direct_poller_settle(self)

    def _direct_stop_poller_write(self, started):
        return _direct_impl._direct_stop_poller_write(self, started)

    def _direct_record_poller_outcome(self):
        return _direct_impl._direct_record_poller_outcome(self)

    def _direct_finish_handoff(self):
        return _direct_impl._direct_finish_handoff(self)

    def _direct_data_for_symbol(self, symbol):
        return _direct_impl._direct_data_for_symbol(self, symbol)

    def _direct_restore_order(self, marker, event):
        return _direct_impl._direct_restore_order(self, marker, event)
