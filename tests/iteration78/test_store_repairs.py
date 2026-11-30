"""Focused, offline regressions for iteration 78 Store migration defects."""
import asyncio
import threading
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from backtrader.errors import BtApiStoreError
from backtrader.stores.btapistore.base_btapi_store import BaseBtApiStore
from backtrader.stores.btapistore import _store_execution_bridge as bridge
from backtrader.stores.btapistore._market_delivery_state import StoreMarketDeliveryState
from backtrader.stores.btapistore.store_event_notifier import StoreEventNotifier
from backtrader.stores.service_observation import ServiceObservationSession


def test_managed_and_group_bridge_delegates_store_and_errors(monkeypatch):
    store = object.__new__(BaseBtApiStore)
    store._managed_execution_adapter = None
    store._service_execution_group_adapter = None
    store._started = store._connected = False
    assert store.managed_execution_active is False
    assert store.service_execution_group_active is False
    assert not store.managed_provider_projection_enabled
    assert not store.managed_provider_projection_blocked
    with pytest.raises(BtApiStoreError, match='group route is unavailable'):
        store.bind_strategy_execution_group(object(), object())
    with pytest.raises(BtApiStoreError, match='allocation reader is unavailable'):
        store.get_strategy_allocation('a')
    monkeypatch.setattr(bridge, 'require_managed_execution_adapter', lambda value: value)
    import backtrader.stores.btapistore.service_execution_group as groups
    monkeypatch.setattr(groups, 'require_service_execution_group_adapter', lambda value: value)
    managed, group = MagicMock(), MagicMock()
    store.attach_managed_execution_adapter(managed)
    store.attach_service_execution_group_adapter(group)
    assert store.managed_execution_active and store.service_execution_group_active
    s, b, intent = object(), object(), object()
    store.bind_strategy_execution_group(s, b)
    store.submit_group_order(s, b, intent)
    store.query_group_order(s, b, 'g')
    store.submit_group_roll_exit(s, b, 'g', 'leg', 2)
    store.query_group_roll_exit(s, b, 'a')
    store.recover_group_order(s, b, 'g', 'c', limit=5)
    store.read_group_residuals(s, b, 'c', limit=5)
    group.bind_strategy.assert_called_once_with(s, b)
    group.submit.assert_called_once_with(s, b, intent)
    group.query.assert_called_once_with(s, b, 'g')
    group.roll_exit.assert_called_once_with(s, b, 'g', 'leg', 2)
    group.query_roll_exit.assert_called_once_with(s, b, 'a')
    group.recover.assert_called_once_with(s, b, 'g', 'c', limit=5)
    group.read_residuals.assert_called_once_with(s, b, 'c', limit=5)
    store.get_strategy_allocation('s')
    store.validate_managed_framework_projection(s, b)
    store.complete_managed_framework_projection(s, b)
    store.fail_managed_framework_projection(s, 'error')
    store.prepare_managed_provider_projection(s, b)
    store.validate_managed_provider_projection(s, b)
    store.complete_managed_provider_projection(s, b)
    store.fail_managed_provider_projection(s, 'error')
    managed.get_strategy_allocation.assert_called_once_with('s')
    managed.validate_framework_projection.assert_called_once_with(s, b)
    managed.complete_framework_projection.assert_called_once_with(s, b)
    managed.fail_framework_projection.assert_called_once_with(s, 'error')
    managed.prepare_managed_provider_projection.assert_called_once_with(s, b)
    managed.validate_managed_provider_projection.assert_called_once_with(s, b)
    managed.complete_managed_provider_projection.assert_called_once_with(s, b)
    managed.fail_managed_provider_projection.assert_called_once_with(s, 'error')
    store.sanitize_exception = lambda exc: None
    managed.validate_framework_projection.side_effect = ValueError('bad')
    assert store.validate_managed_framework_projection(s, b) is False


class Api:
    def __init__(self):
        self.callbacks = {}
    def register_event_waker(self, callback):
        token = object()
        self.callbacks[token] = callback
        return token
    def unregister_event_waker(self, token):
        self.callbacks.pop(token)


def test_notifier_last_unregister_cannot_unbind_new_waiter():
    notifier = StoreEventNotifier()
    api = Api()
    entered, resume = threading.Event(), threading.Event()
    original = api.unregister_event_waker
    def paused(token):
        entered.set()
        assert resume.wait(3)
        original(token)
    api.unregister_event_waker = paused
    first = notifier.register(lambda: None, api=api, signal_callback=notifier.signal)
    leave = threading.Thread(target=notifier.unregister, args=(first,))
    leave.start()
    assert entered.wait(3)
    woke = []
    result = []
    join = threading.Thread(target=lambda: result.append(notifier.register(
        lambda: woke.append(True), api=api, signal_callback=notifier.signal)))
    join.start()
    join.join(2)
    assert not join.is_alive() and len(result) == 1
    # A concurrent lifecycle unbind must not certify cleanup while the
    # previous token is still being released.
    assert notifier.has_sdk_binding
    resume.set()
    leave.join(3)
    join.join(3)
    assert not leave.is_alive() and not join.is_alive()
    assert len(result) == 1 and len(api.callbacks) == 1 and notifier.has_sdk_binding
    next(iter(api.callbacks.values()))()
    assert woke == [True]
    notifier.unregister(result[0])


def test_notifier_failed_switch_preserves_previous_binding():
    notifier, old, broken = StoreEventNotifier(), Api(), Api()
    calls = []
    token = notifier.register(lambda: calls.append(1), api=old, signal_callback=notifier.signal)
    def fail(callback):
        raise RuntimeError('registration failed')
    broken.register_event_waker = fail
    with pytest.raises(RuntimeError):
        notifier.register(lambda: None, api=broken, signal_callback=notifier.signal)
    assert notifier.has_wakers and notifier.has_sdk_binding and len(old.callbacks) == 1
    next(iter(old.callbacks.values()))()
    assert calls == [1]
    notifier.unregister(token)


def test_reconciliation_dispatch_and_snapshot_validation():
    from backtrader.stores.btapistore._store_execution import _invoke_sdk_command
    from backtrader.stores.btapistore._store_reconciliation import (
        _invoke_sdk_reconciliation, _project_reconciliation_result_async,
    )
    api, facade, handle, snapshot = object(), object(), object(), object()
    adapter = SimpleNamespace(
        is_request_handle=lambda value: value is handle,
        snapshot=lambda f, h, timeout: snapshot,
        validate_snapshot=lambda f, h, r, now: r is snapshot,
    )
    projected = []
    store = SimpleNamespace(
        _api=api, _connected=True, _started=True,
        _reconciliation_timeout=lambda value: value,
        _select_reconciliation_route=lambda a, r: r,
        _reconciliation_facade=lambda a, r: facade,
        _sdk_reconciliation_adapter=adapter,
        _incomplete_reconciliation_snapshot=lambda reason: {'complete': False, 'reason': reason},
        _project_reconciliation_result=lambda *args, **kwargs: projected.append(kwargs) or kwargs,
        sanitize_exception=lambda exc: None,
        _safe_exception_code=lambda exc, fallback: fallback,
    )
    async def project(*args, **kwargs):
        return await _project_reconciliation_result_async(store, *args, **kwargs)
    async def invoke(command):
        return await _invoke_sdk_reconciliation(store, command)
    store._project_reconciliation_result_async = project
    store._invoke_sdk_reconciliation = invoke
    command = {'reconciliation_api': api, 'venue': 'v', 'reconciliation_facade': facade,
               'reconciliation_handle': handle, 'reconciliation_timeout': 1,
               'operation': 'order_reconciliation', 'bt_order_ref': 12}
    result = asyncio.run(_invoke_sdk_command(store, 'order_reconciliation', command))
    assert result['verified'] is True and result['order_specific'] is True
    assert result['order_local_ref'] == 12 and result['retain_for_order'] is True
    command['operation'] = 'reconciliation'
    result = asyncio.run(_invoke_sdk_command(store, 'reconciliation', command))
    assert result['verified'] is True and result['retain_for_apply'] is True
    store._select_reconciliation_route = lambda a, r: 'different'
    result = asyncio.run(_invoke_sdk_command(store, 'order_reconciliation', command))
    assert result['reason'] == 'reconciliation_route_changed'
    store._select_reconciliation_route = lambda a, r: r
    adapter.validate_snapshot = lambda *a, **k: (_ for _ in ()).throw(ValueError())
    result = asyncio.run(_invoke_sdk_command(store, 'order_reconciliation', command))
    assert result['verified'] is False


@pytest.mark.parametrize('state', ['INCOMPLETE', 'FAIL', None, 'exception'])
def test_service_session_unconfirmed_store_retains_runtime(state):
    from bt_api_py.service_observation_assembly import ServiceObservationError
    class Store:
        def stop(self):
            if state == 'exception':
                raise RuntimeError()
            return {'shutdown_state': state}
    clients = SimpleNamespace(runtime=object(), account_client=None, metadata={}, market_clients={},
        assert_owner=lambda: None, close=MagicMock(), close_report=None)
    session = ServiceObservationSession(clients, proxy=object(), store=Store(), bindings={}, timeout_seconds=1)
    with pytest.raises(ServiceObservationError):
        session.close()
    assert session.cleanup_report['status'] == 'UNCONFIRMED'
    assert session.cleanup_report['facades_closed'] is False
    clients.close.assert_not_called()
    with pytest.raises(ServiceObservationError):
        session.close()
    clients.close.assert_not_called()


def test_service_session_confirmed_store_passes_proof():
    clients = SimpleNamespace(runtime=object(), account_client=None, metadata={}, market_clients={},
        assert_owner=lambda: None, close=MagicMock(return_value={'status': 'PASS'}))
    session = ServiceObservationSession(clients, proxy=object(),
        store=SimpleNamespace(stop=lambda: {'shutdown_state': 'PASS'}), bindings={}, timeout_seconds=1)
    assert session.close()['status'] == 'PASS'
    clients.close.assert_called_once_with(close_facades=False, facades_confirmed=True, facade_errors=())


@pytest.mark.parametrize('admitted', [False, True])
def test_unconfirmed_store_preserves_real_sdk_runtime_and_admission(admitted):
    from bt_api_py.service_observation_assembly import ServiceObservationError
    from bt_api_py.service_observation_clients import (
        ServiceObservationAdmission, ServiceObservationClients,
    )
    runtime = SimpleNamespace(close=MagicMock(), state='running')
    admission = ServiceObservationAdmission(1)
    lease = admission._reserve() if admitted else None
    clients = ServiceObservationClients(runtime=runtime, account_client=None, account_view=None,
        metadata={}, clients={}, keys={}, resources={}, account_config={}, admission_lease=lease)
    session = ServiceObservationSession(clients, proxy=object(),
        store=SimpleNamespace(stop=lambda: {'shutdown_state': 'INCOMPLETE'}),
        bindings={}, timeout_seconds=1)
    with pytest.raises(ServiceObservationError):
        session.close()
    runtime.close.assert_not_called()
    assert clients.close_report is None
    assert session.cleanup_report['status'] == 'UNCONFIRMED'
    assert admission.in_use == int(admitted)


def test_tick_drop_once_and_counter_reset_and_orderbook():
    delivery = StoreMarketDeliveryState(delivery_id_limit=10, drop_record_limit=10)
    def record(channel, dropped, previous):
        return delivery.record_queue_state('s', channel, SimpleNamespace(dropped_events=dropped, queue_depth=0),
                                           previous, stream_generation=1, error_type=ValueError)
    assert not record('tick', 3, 0)
    assert record('tick', 3, 3)
    assert not record('tick', 5, 3)
    assert not record('tick', 0, 5)
    assert not record('orderbook', 2, 0)
    health = delivery._stream_health['s']
    assert health['tick_sdk_dropped'] == health['sdk_tick_dropped'] == 5
    assert health['tick_sdk_drop_counter_resets'] == 1
    assert health['orderbook_sdk_dropped'] == 2
    assert delivery._stream_state['s']['stale'] is True


def test_metadata_shutdown_proof_real_store_entrypoint():
    health = {'shutdown_state': 'PASS', 'broker_update_conservation': True}
    assert BaseBtApiStore._bounded_metadata_probe_shutdown_proven(health)
    assert not BaseBtApiStore._bounded_metadata_probe_shutdown_proven({**health, 'worker_alive': True})
    assert not BaseBtApiStore._bounded_metadata_probe_shutdown_proven({**health, 'shutdown_state': 'INCOMPLETE'})


def test_real_sdk_unregister_waits_for_inflight_signal_without_deadlock():
    from bt_api_py.bt_api import BtApi
    sdk = object.__new__(BtApi)
    sdk._initialize_event_waker_state()
    notifier = StoreEventNotifier()
    entered, proceed, leave_done = threading.Event(), threading.Event(), threading.Event()
    def sdk_signal():
        entered.set()
        assert proceed.wait(3)
        notifier.signal()
    token = notifier.register(lambda: None, api=sdk, signal_callback=sdk_signal)
    producer = threading.Thread(target=sdk._notify_event_wakers)
    producer.start()
    assert entered.wait(3)
    def leave():
        notifier.unregister(token)
        leave_done.set()
    stopper = threading.Thread(target=leave)
    stopper.start()
    proceed.set()
    producer.join(3)
    stopper.join(3)
    assert leave_done.is_set() and not producer.is_alive() and not stopper.is_alive()


def test_notifier_failed_unbind_is_retained_and_not_reported_clean():
    notifier, api = StoreEventNotifier(), Api()
    token = notifier.register(lambda: None, api=api, signal_callback=notifier.signal)
    api.unregister_event_waker = lambda token: (_ for _ in ()).throw(RuntimeError('unknown'))
    with pytest.raises(RuntimeError, match='unknown'):
        notifier.unregister(token)
    assert notifier.has_sdk_binding
    with pytest.raises(RuntimeError, match='remains unconfirmed'):
        notifier.unbind_api_notifier()


def test_lifecycle_does_not_report_cleanup_during_inflight_unbind():
    notifier, api = StoreEventNotifier(), Api()
    entered, resume = threading.Event(), threading.Event()
    original = api.unregister_event_waker
    def paused(token):
        entered.set()
        assert resume.wait(3)
        original(token)
    api.unregister_event_waker = paused
    token = notifier.register(lambda: None, api=api, signal_callback=notifier.signal)
    worker = threading.Thread(target=notifier.unregister, args=(token,))
    worker.start()
    assert entered.wait(3)
    assert notifier.has_sdk_binding
    with pytest.raises(RuntimeError, match='remains unconfirmed'):
        notifier.unbind_api_notifier()
    resume.set()
    worker.join(3)
    assert not worker.is_alive()
    assert not notifier.has_sdk_binding
    notifier.unbind_api_notifier()
