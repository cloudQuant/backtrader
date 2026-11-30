"""Gateway broker UNIT/FAKE behavioral probes; no provider or account access.

The binding probe uses the current Store/Broker/SDK stream with a synthetic
runtime; the separate event probe injects observations at the older broker
projection boundary. Neither establishes dispatch authority or a before/after
comparison with an old implementation.
"""

from collections import deque
from types import SimpleNamespace
import os
import time

import pytest

pytest.importorskip("bt_api_py")
pytest.importorskip("bt_api_base")

import backtrader as bt
from backtrader.brokers.btapibroker._btapi_gateway_events import (
    GatewayExecutionProjectionStore,
    _GatewayExecutionBinding,
)
from backtrader.stores import ProcessModeFence
from bt_api_base.execution_row_observation_protocol import EXECUTION_ORDER_EVENT_KIND
from tests.iter77.tools.i77_04_capture_gateway_golden import _setup_gateway
from tests.unit.brokers.direct._fakes import make_feed


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    import socket

    def forbid(*args, **kwargs):
        raise AssertionError("no socket calls in this UNIT/FAKE test")

    monkeypatch.setattr(socket, "socket", forbid)
    monkeypatch.setattr(socket, "create_connection", forbid)
    ProcessModeFence._reset_for_tests()
    store, broker, _, _, _ = _setup_gateway(tmp_path)
    yield store, broker
    ProcessModeFence._reset_for_tests()


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_unbound_gateway_submit_fails_closed(gateway, side):
    store, broker = gateway
    feed = make_feed("rb2701")
    owner = SimpleNamespace(datas=[feed], broker=broker)
    with pytest.raises(RuntimeError, match="GATEWAY_STREAM_SESSION_LOST"):
        getattr(broker, side)(owner, feed, 1, price=3500, exectype=bt.Order.Limit,
                              offset="open")
    assert broker.orders == {}
    assert store.gateway_api is None


def test_unbound_gateway_cancel_fails_closed(gateway):
    store, broker = gateway
    feed = make_feed("rb2701")
    owner = SimpleNamespace(datas=[feed], broker=broker)
    order = bt.BuyOrder(owner=owner, data=feed, size=1, price=3500,
                        exectype=bt.Order.Limit)
    with pytest.raises(RuntimeError, match="GATEWAY_STREAM_SESSION_LOST"):
        broker.cancel(order)
    assert order.status == bt.Order.Created
    assert broker.orders == {}
    assert store.gateway_api is None


def test_unstarted_gateway_stop_does_not_claim_clean_stop(gateway):
    store, broker = gateway
    broker.stop()
    summary = broker.get_shutdown_summary()
    assert summary["mode"] == "gateway"
    assert summary["status"] != "STOPPED"
    assert store.gateway_api is None


def test_store_binds_real_sdk_session_and_pending_host_without_network(gateway, monkeypatch):
    """Exercise the production bind with synthetic registration, not venue authority."""
    from bt_api_base.gateway_execution_stream_protocol import (
        GatewayExecutionObservation, GatewayExecutionStreamEvent, GatewayExecutionStreamPage,
        GatewayExecutionStreamProgress, gateway_execution_consumer_ref,
    )
    from bt_api_base.direct_write_protocol import DirectExecutionEventKind, DirectOrderStatus, NativeOrderIdentity
    from bt_api_base.market_protocol import MarketInstrumentKey, MarketSubscriptionKey
    from bt_api_base.service_protocol import WireIdentity, WireRole, WireScope
    from bt_api_py.gateway_api import GatewayBtApi
    from bt_api_py.gateway_direct_client import GatewayClientRoute
    from bt_api_py.gateway_execution_time import GatewayExecutionTimePolicy
    from bt_api_py.gateway_strategy_client import GatewayStrategyClientSession
    from bt_api_py.service_config import parse_client_config
    from bt_api_py.service_runtime import ClientCurveKeys
    import bt_api_py.gateway_strategy_client as session_module
    from backtrader.brokers.btapi_state.gateway_pending import GatewayPendingHost
    from tests.unit.live_state.test_gateway_framework_checkpoint import _framework
    from tests.unit.live_state.test_gateway_pending import observe
    from tests.unit.live_state.test_gateway_pending_cancel import record as cancel_record

    store, broker = gateway
    state = store._gateway_state
    host = store._gateway_host
    binding = host._binding
    identity = WireIdentity(WireRole.STRATEGY_CLIENT, binding.principal, binding.strategy_scope)
    scope = WireScope("paper:synthetic", account_ref=binding.account_scope,
                      strategy_ref=binding.strategy_scope, run_id="run-golden")
    route = GatewayClientRoute("broker.direct_write", "gateway", "instance", "scope", scope, identity)
    operations = frozenset({"direct.events.read_after", "direct.events.progress", "direct.events.ack",
                            "direct.reserve", "direct.command_status", "direct.dispatch",
                            "direct.cancel", "direct.cancel_status"})
    config = parse_client_config({
        "client_config_schema_version": 1,
        "process_role": "strategy_client",
        "registration": {"strategy_ref": binding.strategy_scope},
        "clients": {"gateway": {"config_schema_version": 1, "settings": {"bindings": [{
            "mount": route.mount, "service_id": route.service_id, "instance_id": route.instance_id,
            "scope_ref": route.scope_ref, "account_ref": binding.account_scope,
            "transport_ref": "transport",
        }]}}},
        "communication": {"config_schema_version": 1, "profiles": {"transport": {
            "backend": "zmq", "config_schema_version": 1,
            "endpoints": {"rpc_connect": "tcp://127.0.0.1:12345"},
            "security_profile_ref": "security",
        }}},
    })

    calls = []
    command_advanced = {"value": False}
    events = []
    acknowledged = {"sequence": 0}

    class FakeRuntime:
        def __init__(self, config, **kwargs):
            self.identity, self.run_id = kwargs["identity"], kwargs["run_id"]
            self.bindings = (SimpleNamespace(
                registration_id="synthetic-registration", service_epoch="synthetic-epoch",
                active=True, mount=route.mount, service_id=route.service_id,
                instance_id=route.instance_id, scope_ref=route.scope_ref, scope=scope,
                operations=operations, required=True, lease_deadline=time.monotonic() + 1000,
            ),)
            self.healthy = True
            self.cleanup_failures = self.unregister_uncertainties = 0

        def start(self):
            pass

        def maintain(self):
            pass

        def next_maintenance_delay(self):
            return 1.0

        def close(self):
            self.healthy = False

        def call(self, mount, operation, arguments, **kwargs):
            calls.append((mount, operation, arguments))
            if operation == "direct.events.read_after":
                empty_page = GatewayExecutionStreamPage(
                    binding, consumer, "e" * 64, 4, acknowledged["sequence"], False,
                    tuple(event for event in events if event.sequence > arguments["after_sequence"]),
                )
                return {"status": "OK", "page": empty_page.to_mapping()}
            if operation == "direct.events.ack":
                acknowledged["sequence"] = arguments["sequence"]
                progress = GatewayExecutionStreamProgress(
                    binding, consumer, "e" * 64, 4, acknowledged["sequence"]
                )
                return {"status": "OK", "progress": progress.to_mapping()}
            if operation in ("direct.reserve", "direct.command_status", "direct.dispatch"):
                intent = host.load_intent(arguments["request_key"])
                assert intent is not None  # persisted before every fake RPC
                if operation == "direct.dispatch":
                    assert host.load_context(intent.request_key).marker_id is not None
                    return {"status": "OK", "record": host.load_record(intent.request_key).to_mapping(),
                            "dispatch_queue_state": "QUEUED"}
                if operation == "direct.command_status" and command_advanced["value"]:
                    native = NativeOrderIdentity("CTP___FUTURE", "synthetic-ref",
                                                 {"front_id": 1, "trading_day": "20261108"}, 7)
                    row = observe(intent, state="DISPATCHING", version=2, native=native,
                                  strong=("1" * 64,))
                else:
                    row = observe(intent)
                return {"status": "OK", "record": row.to_mapping()}
            if operation == "direct.cancel":
                plan = host.load_cancel_plan(arguments["operation_id"])
                assert plan is not None  # the SDK saved the cancel intent first
                return {"status": "OK", "record": cancel_record(plan).to_mapping(),
                        "cancel_queue_state": "QUEUED"}
            raise AssertionError("unexpected synthetic runtime operation")

    monkeypatch.setattr(session_module, "ServiceClientRuntime", FakeRuntime)
    monkeypatch.setattr(session_module, "ZmqTransportFactory", lambda profiles: object())
    args = (state.strategy_dir, state.strategy_uuid, binding)
    GatewayPendingHost.upgrade_for_cancellation(*args)
    consumer = gateway_execution_consumer_ref(
        principal_ref=identity.principal_ref, actor_ref=identity.actor_ref,
        execution_domain_ref=scope.execution_domain_ref, account_scope=binding.account_scope,
        strategy_scope=binding.strategy_scope,
    )
    GatewayPendingHost.upgrade_for_execution(*args, consumer_ref=consumer)
    host = GatewayPendingHost.upgrade_for_order_state(
        *args, max_order_snapshot_bytes=1024 * 1024, lock_timeout=5.0
    )
    session = GatewayStrategyClientSession(
        config, binding=binding, route=route,
        peer=WireIdentity(WireRole.SERVICE, "service-principal", "gateway"),
        security_profiles={"security": ClientCurveKeys(b"a" * 40, b"b" * 40, b"c" * 40)},
        host=host, cancel_host=host, requested_operations=operations,
    )
    api = GatewayBtApi(session, exchange_name="CTP___FUTURE")
    run_lock = state.acquire_run_lock()
    try:
        status = session.start(timeout_seconds=2)
        assert status.state == "running" and status.healthy
        feed, strategy, _ = _framework()
        strategy.broker = broker
        key = MarketInstrumentKey("ctp", "SHFE", "paper", "future", "rb", "rb")
        store._api, store._connected, store._started = api, True, True
        store._gateway_pid, store._gateway_run_lock, store._gateway_host = os.getpid(), run_lock, host
        store._gateway_strategy_config = SimpleNamespace(
            instruments_by_ref={"rb": key},
            execution_time_policy=GatewayExecutionTimePolicy("CTP___FUTURE", "UTC"),
            risk_selection=None,
        )
        checkpoint = store.bind_gateway_strategy(strategy, data_by_ref={"rb": feed})
        stream = broker._gateway_stream_binding
        assert stream.api is api and stream.host is host and stream.strategy is strategy
        assert stream.stream is session.execution_stream_client
        assert stream.sequence is state.sequence and checkpoint.consumer_ref == consumer
        assert checkpoint.stored_sequence == checkpoint.applied_sequence == 0
        # A loaded historical Pandas feed cannot establish a live quote
        # qualification: the production submit path must stop before writing
        # an intent or making any runtime call.
        broker._trading_enabled = True
        store.contract_metadata = {"rb": {
            "instrument_key": key, "exchange_name": "CTP___FUTURE",
            "quantity_unit": "contracts", "time_in_force": "GFD",
        }}
        with pytest.raises(RuntimeError, match="GATEWAY_STREAM_FEED_NOT_TRADABLE"):
            broker.buy(strategy, feed, 1, price=10, exectype=bt.Order.Limit, offset="open")
        assert host.list_intents() == () and broker.orders == {}
        assert host.load_execution_checkpoint().stored_sequence == 0
        assert calls == []
        broker._gateway_stream_next()
        assert [entry[1] for entry in calls] == ["direct.events.read_after"]
        read_checkpoint = host.load_execution_checkpoint()
        assert read_checkpoint.epoch == "e" * 64 and read_checkpoint.stored_sequence == 0
        stream.next_idle_read = 0
        broker._gateway_stream_next()
        assert [entry[1] for entry in calls] == ["direct.events.read_after"] * 2
        assert calls[1][2]["after_sequence"] == 0
        assert calls[1][2]["expected_epoch"] == "e" * 64
        assert host.load_execution_checkpoint().stored_sequence == 0

        # Adapter-only positive path: inject a synthetic qualification at the
        # Broker boundary. This is NOT a verified feed or source-clock proof.
        subscription = MarketSubscriptionKey("test-source", "test-entitlement", key, "tick")
        fake_market_ref = {"key": subscription.to_dict(), "epoch": "test-epoch",
                           "sequence": 1, "message_id": "test-message"}
        monkeypatch.setattr(broker, "_gateway_require_trade_qualification",
                            lambda data, instrument: fake_market_ref)
        order = broker.buy(strategy, feed, 2, price=10, exectype=bt.Order.Limit, offset="open")
        request_key = order.info["gateway_request_key"]
        assert order.status == bt.Order.Submitted
        assert host.load_intent(request_key) is not None
        assert host.load_context(request_key).marker_id is not None
        assert [entry[1] for entry in calls].count("direct.reserve") == 1
        assert [entry[1] for entry in calls].count("direct.dispatch") == 1
        command_advanced["value"] = True
        status = api.command_status("CTP___FUTURE", request_key)
        assert status.outcome == "OBSERVED" and status.record.state == "DISPATCHING"
        broker.cancel(order)
        assert [entry[1] for entry in calls].count("direct.cancel") == 1
        assert order.status == bt.Order.Submitted  # queued cancel is not a venue result

        # Deliver the locally queued notification through the real Strategy
        # callback/receipt path before ingesting synthetic remote facts.
        strategy._quicknotify = True
        submitted_notice = broker.get_notification()
        strategy._addnotification(submitted_notice, quicknotify=True)
        assert host.local_order_notifications()[request_key]["status"] == "confirmed"
        strategy.clear()  # normal framework end-of-cycle cleanup
        current = host.load_record(request_key)
        observation = GatewayExecutionObservation(
            account_scope=binding.account_scope, route="CTP___FUTURE", instrument=key,
            trading_day="20261108", kind=DirectExecutionEventKind.ORDER,
            native_identity_digest="c" * 64, identity_key_digests=("1" * 64,),
            binding_key_digests=("1" * 64,), venue_key_digest="1" * 64,
            side="buy", offset="open", order_quantity="2", filled_quantity="0",
            remaining_quantity="2", limit_price="10", status=DirectOrderStatus.ACCEPTED,
        )
        events.append(GatewayExecutionStreamEvent(
            1, request_key, current.reservation_id, current.digest, binding.principal,
            "a" * 64, observation,
        ))
        stream.next_idle_read = 0
        broker._gateway_stream_next()
        assert order.status == bt.Order.Accepted
        assert host.load_execution_checkpoint().stored_sequence == 1
        strategy._addnotification(broker.get_notification(), quicknotify=True)
        assert host.load_execution_checkpoint().applied_sequence == 1
        strategy.clear()
        stream.next_idle_read = 0
        broker._gateway_stream_next()
        assert acknowledged["sequence"] == 1
    finally:
        session.close(timeout_seconds=2)
        run_lock.release()


class _Consumer:
    def __init__(self):
        self.pages = deque()
        self.committed = []

    def read(self):
        return SimpleNamespace(events=self.pages.popleft())

    def commit(self, page):
        self.committed.append(page)


def _order_event(event_id, cursor, instrument, *, status="open", filled="0"):
    record = SimpleNamespace(
        client_order_id="key-a", intent_binding="verified", order_id="venue-1",
        instrument=instrument, status=status, filled_quantity=filled, side="buy",
        quantity="2", qty_unit="contracts",
    )
    return SimpleNamespace(event_id=event_id, cursor=cursor,
                           kind=EXECUTION_ORDER_EVENT_KIND,
                           observation=SimpleNamespace(order=record))


def _trade_event(event_id, cursor, instrument):
    record = SimpleNamespace(order_id="venue-1", instrument=instrument,
                             trade_id="trade-1", side="buy", quantity="1",
                             price="3500", qty_unit="contracts", traded_at_utc=None)
    return SimpleNamespace(event_id=event_id, cursor=cursor, kind="trade",
                           observation=SimpleNamespace(trade=record, fee=None))


def test_injected_event_projection_deduplicates_and_orders_deferred_fill(gateway, tmp_path):
    _, broker = gateway
    feed = make_feed("rb2701")
    owner = SimpleNamespace(datas=[feed])
    order = bt.BuyOrder(owner=owner, data=feed, size=2, price=3500,
                        exectype=bt.Order.Limit)
    order.addinfo(client_order_id="key-a")
    order.addcomminfo(broker.getcommissioninfo(feed))
    order.submit(broker)
    broker.orders[order.ref] = order
    consumer = _Consumer()
    projection = GatewayExecutionProjectionStore(tmp_path / "projection.sqlite", {"test": "gateway"})
    binding = _GatewayExecutionBinding(owner, "strategy-a", consumer, projection,
                                       {"rb2701": "rb2701"}, "manual")
    instrument = SimpleNamespace(instrument_id="rb2701", native_symbol="rb2701")
    trade = _trade_event("trade-event", 1, instrument)
    accepted = _order_event("order-event", 2, instrument)
    cancelled = _order_event("cancel-event", 3, instrument, status="canceled", filled="1")
    consumer.pages.extend([(trade, trade, accepted), (trade, accepted), (cancelled,)])
    try:
        assert broker._poll_gateway_binding(binding) == 1
        assert order.executed.size == 1
        assert broker.positions[broker._position_key(feed)].size == 1
        assert binding.counters["deferred"] == 1
        assert broker._poll_gateway_binding(binding) == 0
        assert order.executed.size == 1 and broker.positions[broker._position_key(feed)].size == 1
        assert binding.counters["skipped"] == 3
        assert broker._poll_gateway_binding(binding) == 1
        assert order.status == bt.Order.Canceled and order.executed.size == 1
    finally:
        projection.close()
    reopened = GatewayExecutionProjectionStore(tmp_path / "projection.sqlite", {"test": "gateway"})
    try:
        assert all(reopened.has_fact(key) for key in ("trade-event", "order-event", "cancel-event"))
        assert reopened.deferred_for("venue-1") == []
        binding.store = reopened
        consumer.pages.append((trade, accepted, cancelled))
        assert broker._poll_gateway_binding(binding) == 0
        assert order.status == bt.Order.Canceled and order.executed.size == 1
    finally:
        reopened.close()
