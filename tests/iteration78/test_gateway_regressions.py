"""Offline regressions for Gateway projection, index, and proof gates."""
from collections import deque
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
import sqlite3
import time

import pytest
import backtrader as bt
from backtrader.brokers.btapi_state import StrategyStateDir
from backtrader.brokers.btapi_state.gateway_pending import GatewayPendingHost
from backtrader.brokers.btapibroker._btapi_gateway_events import GatewayExecutionEventsError, GatewayExecutionProjectionStore, _GatewayExecutionBinding
from backtrader.brokers.btapibroker.strategy_notification_journal import NotificationScope, StrategyNotificationJournal, JournalIndexUpdate
from backtrader.brokers.gateway_btapi_broker import GatewayBtApiBroker
from backtrader.stores.btapistore.btapi_composition import GatewayReadinessProof, LiveRunBinding
from backtrader.errors import LiveCompositionError
from bt_api_base.gateway_direct_protocol import GatewayCommandBinding
from bt_api_base.market_protocol import MarketInstrumentKey
from bt_api_base.service_protocol import WireIdentity, WireRole, WireScope
from bt_api_py._contracts.models import OrderRequest, OrderType, Side
from bt_api_py.execution_routing import ExecutionOrderRouter, ExecutionRoutingOutcome, install_execution_routing_tables, parse_execution_routing
from bt_api_py.gateway_direct_client import GatewayClientRoute, build_gateway_order_intent
from tests.unit.brokers.direct._fakes import make_feed
from tests.iter77.test_i77_gateway_behavior_matrix import _Consumer, _order_event, _trade_event


def test_index_compaction_retains_exact_latest_order_fills_and_trades(tmp_path):
    path = tmp_path / "journal.sqlite"
    scope = NotificationScope("account", "route", "strategy", "run", "epoch")
    journal = StrategyNotificationJournal(path, scope, retain_orders=2)
    try:
        for key in ("a", "b", "c", "a"):
            journal.update_index(JournalIndexUpdate(
                orders=((key, b'{}'),), fills=((f"fill-{key}", key, b'{}'),),
                links=((key, f"trade-{key}"),), trades=((f"trade-{key}", b'{}'),),
            ))
    finally:
        journal.close()
    journal = StrategyNotificationJournal(path, scope, retain_orders=2)
    try:
        assert journal.indexed_order_keys() == ("c", "a")
        assert journal.indexed_fill("fill-b") is None
        assert journal.indexed_fill("fill-a") == ("a", b'{}')
        assert journal.index_stats() == {"orders": 2, "fills": 2, "trades": 2}
        # Trigger periodic compaction; the oldest tied rows must not delete all.
        for i in range(256):
            key = f"n{i}"
            journal.update_index(JournalIndexUpdate(orders=((key, b'{}'),)))
        assert journal.indexed_order_keys() == ("n254", "n255")
    finally:
        journal.close()


def _binding_fixture(tmp_path, deferred):
    broker = GatewayBtApiBroker()
    a, b = make_feed("rb2701"), make_feed("hc2701")
    owner = SimpleNamespace(datas=[a, b])
    order = bt.BuyOrder(owner=owner, data=a, size=2, price=3500, exectype=bt.Order.Limit)
    order.addinfo(client_order_id="key-a")
    order.addcomminfo(broker.getcommissioninfo(a))
    order.submit(broker)
    broker.orders[order.ref] = order
    projection = GatewayExecutionProjectionStore(tmp_path / "projection.sqlite", {"test": "gateway"})
    consumer = _Consumer()
    binding = _GatewayExecutionBinding(owner, "strategy-a", consumer, projection,
                                       {"rb2701":"rb2701", "hc2701":"hc2701"}, "manual")
    ia = SimpleNamespace(instrument_id="rb2701", native_symbol="rb2701")
    ib = SimpleNamespace(instrument_id="hc2701", native_symbol="hc2701")
    order_event = _order_event("order", 2 if deferred else 1, ia)
    trade_event = _trade_event("wrong", 1 if deferred else 2, ib)
    consumer.pages.extend([(trade_event,), (order_event,)] if deferred else [(order_event,), (trade_event,)])
    return broker, a, order, projection, consumer, binding


@pytest.mark.parametrize("deferred", [False, True])
def test_mismatched_instrument_fences_before_fill_and_cursor(tmp_path, deferred):
    broker, a, order, store, consumer, binding = _binding_fixture(tmp_path, deferred)
    try:
        broker._poll_gateway_binding(binding)
        prior_commits = len(consumer.committed)
        with pytest.raises(GatewayExecutionEventsError, match="EXECUTION_INSTRUMENT_MISMATCH"):
            broker._poll_gateway_binding(binding)
        assert len(consumer.committed) == prior_commits
        assert order.executed.size == 0
        assert broker.positions[broker._position_key(a)].size == 0
        assert not store.has_fact("wrong")
        assert binding.state == "FAILED"
    finally:
        store.close()


def _proof():
    now = time.time_ns()
    return GatewayReadinessProof(
        schema_version=1, proof_generation=1, issued_at_ns=now-1000,
        expires_at_ns=now+60_000_000_000, gateway_service_id="gateway",
        gateway_instance_id="instance", gateway_scope_ref="scope", account_scope="acct",
        strategy_scope="strategy", route="CTP___FUTURE", strategy_principal_has_submit=False,
        strategy_principal_has_reserve=False, delegated_cancel_enabled=True, risk_required=True,
        risk_service_ref="risk", risk_protocol_version="v1", risk_state="READY",
        execution_required=True, execution_service_ref="exec", execution_protocol_version="v1",
        execution_state="READY", execution_direct_path_disabled=True, monitor_required=True,
        monitor_service_ref="monitor", monitor_protocol_version="v1", last_acked_heartbeat_age_ms=0,
        monitor_stop_new_active=False, runtime_supervision_expected=True,
        runtime_service_ref="runtime", registered_run_id="run",
    )


def test_broker_submit_and_cancel_enforce_live_readiness(monkeypatch):
    from backtrader.brokers.btapibroker import _btapi_gateway_stream as stream
    store = SimpleNamespace(_gateway_mode=True, gateway_readiness_proof=None)
    broker = GatewayBtApiBroker(store=store, expected_run_id="run", require_readiness_proof=True,
        run_binding=LiveRunBinding(mode="gateway", account_scope="acct", strategy_scope="strategy", route="CTP___FUTURE"))
    broker._gateway_stream_binding = object()
    feed = make_feed("rb2701")
    owner = SimpleNamespace(datas=[feed])
    sent = []
    monkeypatch.setattr(stream, "_gateway_submit_order", lambda b, o: sent.append(o) or o)
    monkeypatch.setattr(stream, "_gateway_cancel_order", lambda b, o: sent.append(o) or o)
    with pytest.raises(LiveCompositionError):
        broker.buy(owner, feed, 1, price=10, exectype=bt.Order.Limit, offset="open")
    assert not sent
    proof = _proof()
    store.gateway_readiness_proof = replace(proof, expires_at_ns=time.time_ns()-1)
    with pytest.raises(LiveCompositionError):
        broker.buy(owner, feed, 1, price=10, exectype=bt.Order.Limit, offset="open")
    store.gateway_readiness_proof = replace(proof, monitor_stop_new_active=True)
    with pytest.raises(LiveCompositionError):
        broker.buy(owner, feed, 1, price=10, exectype=bt.Order.Limit, offset="open")
    close = broker.buy(owner, feed, 1, price=10, exectype=bt.Order.Limit, offset="close")
    assert sent == [close]
    store.gateway_readiness_proof = replace(proof, risk_state="UNREACHABLE", execution_state="UNREACHABLE")
    with pytest.raises(LiveCompositionError):
        broker.buy(owner, feed, 1, price=10, exectype=bt.Order.Limit, offset="close")
    broker.cancel(close)
    assert sent == [close, close]
    store.gateway_readiness_proof = proof
    opened = broker.buy(owner, feed, 1, price=10, exectype=bt.Order.Limit, offset="open")
    assert sent[-1] is opened
    store.gateway_readiness_proof = replace(proof, account_scope="other")
    with pytest.raises(LiveCompositionError):
        broker.buy(owner, feed, 1, price=10, exectype=bt.Order.Limit, offset="open")


def _snapshot(key, ref, status):
    return {"schema_version": 1, "state": {"codec": 1, "feeds": {},
        "orders": {key: {"ref": ref, "status": status}}, "positions": {}, "trades": {}, "groups": {}}}


def _direct_rig(tmp_path, *, prepare=True):
    (tmp_path / "strategy").mkdir()
    state = StrategyStateDir.initialize(tmp_path / "strategy", mode="gateway")
    bind = GatewayCommandBinding("journal", "acct", "strategy", "principal-a")
    route = GatewayClientRoute("broker.direct_write", "gw-service", "gw-instance", "gw-scope",
        WireScope("paper", account_ref="acct", strategy_ref="strategy", run_id="run-1"),
        WireIdentity(WireRole.STRATEGY_CLIENT, "principal-a", "strategy"))
    args = (state.strategy_dir, state.strategy_uuid, bind)
    GatewayPendingHost.upgrade_for_gateway(*args)
    GatewayPendingHost.upgrade_for_cancellation(*args)
    GatewayPendingHost.upgrade_for_execution(*args, consumer_ref="gexec:" + "a"*64)
    host = GatewayPendingHost.upgrade_for_order_state(*args, max_order_snapshot_bytes=1024*1024, lock_timeout=5.0)
    host.upgrade_for_local_notifications()
    host.upgrade_for_risk_routing()
    host.upgrade_for_execution_routing()
    instrument = MarketInstrumentKey("ctp", "SHFE", "simnow", "future", "rb", "rb")
    rule = {"id":"rule-1", "match":{"instrument":instrument.to_dict(), "side":"buy", "offset":"open",
        "order_types":["limit"], "minimum_quantity":"1", "quantity_unit":"lots"},
        "schedule_binding":{"quantity_step":"1", "price_step":"1", "retry_limit":2},
        "scheme":{"name":"pass-v1", "version":1}, "algorithm":{"class":"PASS", "version":1, "params":{}},
        "deadline":{"kind":"absolute", "at":"2099-12-31T08:00:00+08:00"}, "time_in_force":"DAY", "trading_day":"20261109"}
    cfg = parse_execution_routing({"schema_version":2, "algorithm_build_id":"build-1", "component":"exec-instance",
        "account_ref":"acct", "strategy_ref":"strategy", "execution_domain_ref":"paper", "grant_revision":"grant-v1",
        "delegation":{"delegation_id":"delegation-1", "principal_ref":"principal-a"}, "instruments":[instrument.to_dict()], "rules":[rule]})
    db = sqlite3.connect(tmp_path / "router.sqlite", isolation_level=None)
    db.execute("BEGIN IMMEDIATE")
    install_execution_routing_tables(db)
    db.commit()
    router = ExecutionOrderRouter(db=db, config=cfg, execution_port=None, risk_selected=False, clock=lambda: 1)
    request = OrderRequest(symbol="rb", side=Side.SELL, order_type=OrderType.LIMIT, quantity=Decimal("5"),
        account_id="acct", client_order_id="bt-1", idempotency_key="bt-1", price=Decimal("10"),
        quantity_unit="lots", exchange_id="SHFE", offset="open")
    intent = build_gateway_order_intent(bind, route, request)
    token = None
    if prepare:
        host.save_execution_routing_intent(intent, local_seq=1, bt_ref=1, snapshot=_snapshot("bt-1",1,1), configuration_id=cfg.configuration_id)
        result = router.route(intent)
        assert result.outcome is ExecutionRoutingOutcome.DIRECT_PATH and result.direct_decision is not None
        token = result.direct_decision
    return state, bind, host, db, router, token


def test_direct_no_match_sdk_proof_is_consumed_and_rejection_survives_restart(tmp_path):
    state, binding, host, db, router, token = _direct_rig(tmp_path)
    try:
        code = "GATEWAY_DIRECT_PATH_BYPASS_FORBIDDEN"
        notice = host.reject_execution_direct_before_submit("bt-1", bt_ref=1,
            snapshot=_snapshot("bt-1",1,8), code=code, direct_decision=token)
        assert notice["code"] == code and notice["status"] == "pending"
        restored = GatewayPendingHost(state.strategy_dir, state.strategy_uuid, binding)
        assert restored.load_execution_route("bt-1").kind == "EXECUTION_REJECTED"
        assert restored.local_order_notifications()["reject:bt-1"]["notification_id"] == notice["notification_id"]
        with pytest.raises(ValueError):
            host.reject_execution_direct_before_submit("bt-1", bt_ref=1,
                snapshot=_snapshot("bt-1",1,8), code=code, direct_decision=token)
    finally:
        db.close()


def test_direct_no_match_failed_persistence_leaves_unknown_and_retires_token(tmp_path, monkeypatch):
    state, binding, host, db, router, token = _direct_rig(tmp_path)
    original = host._store._store
    try:
        def fail(*args, **kwargs):
            raise OSError("synthetic write failure")
        monkeypatch.setattr(host._store, "_store", fail)
        with pytest.raises(OSError):
            host.reject_execution_direct_before_submit("bt-1", bt_ref=1,
                snapshot=_snapshot("bt-1",1,8), code="GATEWAY_DIRECT_PATH_BYPASS_FORBIDDEN", direct_decision=token)
        monkeypatch.setattr(host._store, "_store", original)
        restored = GatewayPendingHost(state.strategy_dir, state.strategy_uuid, binding)
        assert restored.load_execution_route("bt-1").kind == "PENDING"
        assert "reject:bt-1" not in restored.local_order_notifications()
        with pytest.raises(ValueError):
            host.reject_execution_direct_before_submit("bt-1", bt_ref=1,
                snapshot=_snapshot("bt-1",1,8), code="GATEWAY_DIRECT_PATH_BYPASS_FORBIDDEN", direct_decision=token)
    finally:
        db.close()


@pytest.mark.parametrize("fail_reject", [False, True])
def test_broker_direct_no_match_real_host_sdk_and_notification(tmp_path, monkeypatch, fail_reject):
    from tests.unit.live_state.test_gateway_framework_checkpoint import _framework
    from backtrader.brokers.btapibroker._btapi_gateway_notifications import _Binding
    from backtrader.brokers.btapibroker._btapi_gateway_stream import _StreamBinding
    from bt_api_py.gateway_execution_time import GatewayExecutionTimePolicy
    state, binding, host, db, router, _ = _direct_rig(tmp_path, prepare=False)
    feed, owner, _ = _framework()
    instrument = MarketInstrumentKey("ctp", "SHFE", "simnow", "future", "rb", "rb")
    route = GatewayClientRoute("broker.direct_write", "gw-service", "gw-instance", "gw-scope",
        WireScope("paper", account_ref="acct", strategy_ref="strategy", run_id="run-1"),
        WireIdentity(WireRole.STRATEGY_CLIENT, "principal-a", "strategy"))
    calls = []
    class Api:
        execution_selected = True
        risk_selected = False
        execution_configuration_id = router._config.configuration_id
        def route_execution_order(self, exchange, intent, *, before_submit):
            calls.append((exchange, intent.request_key))
            return router.route(intent)
        def reserve_order(self, *args, **kwargs):
            pytest.fail("strict gateway must not reserve direct")
        def dispatch_order(self, *args, **kwargs):
            pytest.fail("strict gateway must not dispatch direct")
    store = SimpleNamespace(_gateway_mode=False, gateway_readiness_proof=None,
        contract_metadata={"rb":{"instrument_key":instrument, "exchange_name":"CTP___FUTURE",
                                  "quantity_unit":"lots", "time_in_force":"DAY"}})
    broker = GatewayBtApiBroker(store=store)
    owner.broker = broker
    notice_binding = _Binding(owner, host, {"rb":feed}, {})
    stream = _StreamBinding(owner, Api(), host, SimpleNamespace(_route=route),
        GatewayExecutionTimePolicy("CTP___FUTURE", "UTC"), {"rb":instrument}, {"rb":feed},
        False, 100, 1.0, 0, None, sequence=state.sequence)
    broker._gateway_stream_binding = stream
    monkeypatch.setattr(broker, "_gateway_stream_check", lambda binding: None)
    monkeypatch.setattr(broker, "_gateway_binding", lambda strategy, **kwargs: notice_binding)
    monkeypatch.setattr(broker, "_gateway_require_trade_qualification", lambda *args: {"qualified":True})
    if fail_reject:
        def fail_rejection(*args, **kwargs):
            raise OSError("synthetic persistence failure")
        monkeypatch.setattr(host, "reject_execution_direct_before_submit", fail_rejection)
    try:
        order = broker.sell(owner, feed, 5, price=10, exectype=bt.Order.Limit, offset="open")
        assert len(calls) == 1
        key = order.info["gateway_request_key"]
        if fail_reject:
            assert order.status == bt.Order.Submitted
            assert order.info["execution_routing_outcome"] == "EXECUTION_UNKNOWN"
            assert stream.state == "EXECUTION_RECOVERY_PENDING"
            assert host.load_execution_route(key).kind == "PENDING"
            assert "reject:" + key not in host.local_order_notifications()
            assert len(broker.notifs) == 1
            return
        assert order.status == bt.Order.Rejected
        assert host.load_execution_route(key).kind == "EXECUTION_REJECTED"
        assert len(broker.notifs) == 2
        submitted, rejected = broker.notifs
        assert (submitted.status, rejected.status) == (bt.Order.Submitted, bt.Order.Rejected)
        broker._gateway_validate_notification_entry(owner, rejected)
        saved = host.local_order_notifications()["reject:" + key]
        assert saved["notification_id"] == rejected.notification_id
        reopened = GatewayPendingHost(state.strategy_dir, state.strategy_uuid, binding)
        assert reopened.load_execution_route(key).kind == "EXECUTION_REJECTED"
        assert reopened.local_order_notifications()["reject:" + key]["status"] == "pending"
        broker._gateway_validate_notification_entry(owner, submitted)
        reopened.confirm_local_order_notifications({key: submitted.notification_id})
        reopened.confirm_local_order_notifications({"reject:" + key: rejected.notification_id})
        rereopened = GatewayPendingHost(state.strategy_dir, state.strategy_uuid, binding)
        assert rereopened.local_order_notifications()["reject:" + key]["status"] == "confirmed"
    finally:
        db.close()


@pytest.mark.parametrize("deferred", [False, True])
def test_matching_instrument_applies_once_and_commits(tmp_path, deferred):
    broker, a, order, store, consumer, binding = _binding_fixture(tmp_path, deferred)
    same = SimpleNamespace(instrument_id="rb2701", native_symbol="rb2701")
    consumer.pages = deque([(_trade_event("right", 1, same),), (_order_event("order", 2, same),)]
        if deferred else [(_order_event("order", 1, same),), (_trade_event("right", 2, same),)])
    try:
        broker._poll_gateway_binding(binding)
        broker._poll_gateway_binding(binding)
        assert order.executed.size == 1
        assert broker.positions[broker._position_key(a)].size == 1
        assert store.has_fact("right") and len(consumer.committed) == 2
    finally:
        store.close()


@pytest.mark.parametrize("deferred", [False, True])
def test_two_instruments_mapped_to_same_feed_still_conflict(tmp_path, deferred):
    broker, a, order, store, consumer, binding = _binding_fixture(tmp_path, deferred)
    same_feed_different_id = SimpleNamespace(instrument_id="different-id", native_symbol="rb2701")
    binding.data_names["different-id"] = "rb2701"
    correct = SimpleNamespace(instrument_id="rb2701", native_symbol="rb2701")
    consumer.pages = deque([(_trade_event("wrong", 1, same_feed_different_id),), (_order_event("order", 2, correct),)]
        if deferred else [(_order_event("order", 1, correct),), (_trade_event("wrong", 2, same_feed_different_id),)])
    try:
        broker._poll_gateway_binding(binding)
        with pytest.raises(GatewayExecutionEventsError, match="EXECUTION_INSTRUMENT_MISMATCH"):
            broker._poll_gateway_binding(binding)
        assert order.executed.size == 0 and not store.has_fact("wrong")
        assert len(consumer.committed) == 1
    finally:
        store.close()


def test_legacy_external_order_without_instrument_fails_closed_until_reobserved(tmp_path):
    broker, a, order, store, consumer, binding = _binding_fixture(tmp_path, False)
    try:
        broker._poll_gateway_binding(binding)
        store._db.execute("DELETE FROM external_order_instruments WHERE order_id='venue-1'")
        correct = SimpleNamespace(instrument_id="rb2701", native_symbol="rb2701")
        consumer.pages = deque([(_trade_event("right", 2, correct),)])
        with pytest.raises(GatewayExecutionEventsError, match="EXECUTION_INSTRUMENT_MISMATCH"):
            broker._poll_gateway_binding(binding)
        assert order.executed.size == 0 and not store.has_fact("right")
        assert len(consumer.committed) == 1
    finally:
        store.close()


@pytest.mark.parametrize("field,value", [("side", "sell"), ("qty_unit", "lots"), ("price", "NaN"), ("quantity", "-1")])
def test_conflicting_trade_contract_is_not_committed(tmp_path, field, value):
    broker, a, order, store, consumer, binding = _binding_fixture(tmp_path, False)
    try:
        broker._poll_gateway_binding(binding)
        instrument = SimpleNamespace(instrument_id="rb2701", native_symbol="rb2701")
        event = _trade_event("wrong", 2, instrument)
        setattr(event.observation.trade, field, value)
        consumer.pages = deque([(event,)])
        with pytest.raises(GatewayExecutionEventsError):
            broker._poll_gateway_binding(binding)
        assert order.executed.size == 0 and not store.has_fact("wrong")
        assert len(consumer.committed) == 1
    finally:
        store.close()


def test_forged_direct_token_cannot_mark_local_order_rejected(tmp_path):
    state, binding, host, db, router, token = _direct_rig(tmp_path)
    try:
        with pytest.raises(ValueError, match="DECISION_UNAVAILABLE"):
            host.reject_execution_direct_before_submit("bt-1", bt_ref=1,
                snapshot=_snapshot("bt-1", 1, 8), code="GATEWAY_DIRECT_PATH_BYPASS_FORBIDDEN", direct_decision=object())
        assert host.load_execution_route("bt-1").kind == "PENDING"
        assert "reject:bt-1" not in host.local_order_notifications()
        with pytest.raises(ValueError):
            host.reject_execution_direct_before_submit("bt-1", bt_ref=1,
                snapshot=_snapshot("bt-1", 1, 8), code="GATEWAY_DIRECT_PATH_BYPASS_FORBIDDEN", direct_decision=token)
    finally:
        db.close()
