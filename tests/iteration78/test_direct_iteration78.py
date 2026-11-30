"""Focused synthetic regressions for Direct projection and shutdown."""

import pytest

pytest.importorskip("bt_api_py")
import backtrader as bt
from bt_api_base.direct_write_protocol import NativeOrderIdentity
from bt_api_runtime.strategy_state.atomic import LiveStateError
from backtrader.brokers.btapibroker._direct_waiting import _direct_build_waiting_order
from tests.unit.brokers.direct._fakes import Env, EXCHANGE, SYMBOL, quiet, order_event, trade_event


@pytest.fixture
def env(tmp_path):
    instance = Env(tmp_path)
    try:
        yield instance
    finally:
        instance.close()


@pytest.mark.parametrize(
    "store_result,expected",
    [
        ({"shutdown_state": "PASS"}, "STOPPED"),
        ({"shutdown_state": "FAIL"}, "UNKNOWN"),
        ({"shutdown_state": "INCOMPLETE"}, "UNKNOWN"),
        (None, "UNKNOWN"),
    ],
)
def test_store_shutdown_must_be_proven(env, store_result, expected):
    broker = env.start(first_init=True)
    quiet(broker)
    env.store.stop = lambda: store_result
    summary = broker.stop()
    assert summary["status"] == expected
    assert broker.get_shutdown_summary() == dict(summary, mode="direct")


def test_store_stop_exception_is_not_clean(env):
    broker = env.start(first_init=True)
    quiet(broker)

    def fail():
        raise RuntimeError("synthetic failure")

    env.store.stop = fail
    assert broker.stop()["status"] == "UNKNOWN"
    assert broker.get_shutdown_summary()["store_shutdown_state"] == "FAIL"


@pytest.mark.parametrize("after_next", [False, True])
def test_restored_working_marker_without_feed_is_counted(env, after_next):
    env.init_flat()
    marker, identity = env.seed_marker("000000000123")
    event = order_event(identity, "accepted", sys_id="123", qty=1)
    env.api.orders = [event]
    env.api.active_orders = [event]
    env.store._data_feeds = []
    broker = env.start()
    quiet(broker)
    env.store.stop = lambda: {"shutdown_state": "PASS"}
    if after_next:
        broker.next()
    result = broker.stop()
    assert result["status"] == "STOPPED_WITH_WORKING_ORDERS"
    assert result["unresolved_working_orders"] == 1
    assert env.state().pending.get(marker)["status"] == "ACCEPTED"
    assert not env.api.cancel_calls


def test_client_only_unknown_send_not_terminalized(env):
    env.init_flat()
    identity = NativeOrderIdentity(
        exchange_name=EXCHANGE, client_order_id="client-unknown-1", fields={}, session_generation=1
    )
    marker, _ = env.seed_marker("ignored", identity=identity, status="DISPATCHED")
    assert env.state().pending.mark(marker, "DISPATCHED", send_outcome="unknown")
    broker = env.start(require_offset=False)
    quiet(broker)
    assert env.state().pending.get(marker)["status"] == "UNKNOWN"
    assert broker.direct_writes_blocked()[SYMBOL] == "pending_unknown"
    assert not env.api.place_calls


def test_invalid_waiting_side_rejected_before_feed_access():
    with pytest.raises(LiveStateError):
        _direct_build_waiting_order(None, {"side": "BUY"}, None)


def test_failed_trade_projection_freezes_and_keeps_original_fill(env):
    broker = env.start(first_init=True)
    quiet(broker)
    order = broker.buy(
        env.strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open"
    )
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9001", qty=1))
    broker.next()
    original = broker.getcommissioninfo

    class BrokenCommission:
        def getoperationcost(self, size, price):
            raise ValueError("synthetic commission failure")

    broker.getcommissioninfo = lambda _: BrokenCommission()
    fill = trade_event("T9001", sys_id="9001", qty=1)
    env.api.push(fill)
    broker.next()
    broker.getcommissioninfo = original
    assert broker.getposition(env.feed).size == 0
    assert order.executed.size == 0
    assert broker.direct_writes_blocked()[SYMBOL] == "trade_projection_unknown"
    assert list(broker._direct_meta[order.ref]["projection_failures"].values()) == [fill]
    assert env.state().pending.get(call.marker_id)["status"] == "UNKNOWN"
    env.api.push(fill)
    broker.next()
    assert broker.getposition(env.feed).size == 0
    assert order.executed.size == 0
    broker.buy(env.strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open")
    assert len(env.api.place_calls) == 1


@pytest.mark.parametrize("failure_stage", ["snapshot", "notification"])
def test_partial_projection_failure_cannot_be_applied_twice(env, failure_stage):
    broker = env.start(first_init=True)
    quiet(broker)
    order = broker.buy(
        env.strategy, env.feed, 2, price=3500, exectype=bt.Order.Limit, offset="open"
    )
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9002", qty=2))
    broker.next()
    name = "_direct_write_snapshot" if failure_stage == "snapshot" else "notify"
    original = getattr(broker, name)
    calls = 0

    def fail(*args, **kwargs):
        nonlocal calls
        calls += 1
        if failure_stage == "snapshot" and calls <= 2:
            return original(*args, **kwargs)
        raise RuntimeError("synthetic failure")

    setattr(broker, name, fail)
    fill = trade_event("T9002", sys_id="9002", qty=1)
    env.api.push(fill)
    broker.next()
    setattr(broker, name, original)
    assert broker.getposition(env.feed).size == 1
    assert order.executed.size == 1
    assert broker.direct_writes_blocked()[SYMBOL] == "trade_projection_unknown"
    assert env.state().pending.get(call.marker_id)["status"] == "UNKNOWN"
    env.api.push(fill)
    broker.next()
    assert broker.getposition(env.feed).size == 1
    assert order.executed.size == 1


def test_routed_failed_commission_does_not_repeat_position(tmp_path):
    from tests.unit.brokers.direct.test_direct_execution_routing_apply import (
        ApplyEnv,
        place,
        status_of,
        child,
        fill,
    )

    env = ApplyEnv(tmp_path)
    try:
        broker = env.start(first_init=True, direct_execution_facts=env.facts)
        quiet(broker)
        order = place(env, broker, size=2)
        env.facts.status_value = status_of(order, children=[child(quantity="2")])
        env.facts.fills_value = [fill("f1")]
        original = broker.getcommissioninfo

        class BrokenCommission:
            def getoperationcost(self, size, price):
                raise ValueError("synthetic commission failure")

        broker.getcommissioninfo = lambda _: BrokenCommission()
        broker.next()
        broker.getcommissioninfo = original
        assert broker.long_positions[SYMBOL].size == 0
        assert order.executed.size == 0
        assert broker.direct_writes_blocked()[SYMBOL] == "execution_projection_unknown"
        broker.next()
        assert broker.long_positions[SYMBOL].size == 0
        assert order.executed.size == 0
    finally:
        env.close()


@pytest.mark.parametrize("failure", ["exception", "bad_result"])
def test_dispatch_error_after_committed_marker_is_unknown(env, failure):
    broker = env.start(first_init=True)
    quiet(broker)
    actual = env.api.make_order

    def dispatched_then_fail(*args, **kwargs):
        actual(*args, **kwargs)
        if failure == "exception":
            raise RuntimeError("synthetic post-dispatch failure")
        return object()

    env.api.make_order = dispatched_then_fail
    order = broker.buy(
        env.strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open"
    )
    assert order.status == bt.Order.Submitted
    assert order.info["outcome_unknown"] is True
    assert broker.direct_writes_blocked()[SYMBOL] == "pending_unknown"
    assert env.state().pending.get(env.api.place_calls[-1].marker_id)["status"] == "UNKNOWN"
    assert len(env.api.place_calls) == 1


def test_unfinished_trade_projection_fence_survives_restart(env):
    from tests.unit.brokers.direct._fakes import crash

    broker = env.start(first_init=True)
    quiet(broker)
    broker.buy(env.strategy, env.feed, 2, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9010", qty=2))
    broker.next()
    notify = broker.notify
    broker.notify = lambda *_: (_ for _ in ()).throw(RuntimeError("failure after projection"))
    env.api.push(trade_event("T9010", sys_id="9010", qty=1))
    broker.next()
    broker.notify = notify
    snapshot = env.state().snapshot.read()
    assert len(snapshot["projection_fences"]) == 1
    fence = next(iter(snapshot["projection_fences"].values()))
    assert fence["kind"] == "direct_trade"
    assert fence["identity"]["trade_id"] == "T9010"
    assert env.state().pending.get(call.marker_id)["status"] == "UNKNOWN"
    crash(broker)
    notices = []
    env.store.put_notification = lambda msg, *args, **kwargs: notices.append((msg, kwargs))
    restarted = env.start()
    quiet(restarted)
    assert restarted.direct_writes_blocked()[SYMBOL] == "projection_reconciliation_required"
    (reported,) = restarted.get_direct_reconcile_report()["projection_fences"]
    assert ("direct_projection_recovery_required", reported) in notices
    assert reported["kind"] == "direct_trade"
    restarted.buy(env.strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open")
    assert len(env.api.place_calls) == 1
    assert env.state().snapshot.read()["projection_fences"] == snapshot["projection_fences"]


def test_fence_write_failure_precedes_projection(env):
    broker = env.start(first_init=True)
    quiet(broker)
    order = broker.buy(
        env.strategy, env.feed, 2, price=3500, exectype=bt.Order.Limit, offset="open"
    )
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9011", qty=2))
    broker.next()
    original = broker._direct_write_snapshot
    broker._direct_write_snapshot = lambda: (_ for _ in ()).throw(OSError("storage unavailable"))
    env.api.push(trade_event("T9011", sys_id="9011", qty=1))
    broker.next()
    broker._direct_write_snapshot = original
    assert broker.getposition(env.feed).size == order.executed.size == 0
    assert broker.direct_writes_blocked()[SYMBOL] == "trade_projection_unknown"
    assert env.state().pending.get(call.marker_id)["status"] == "UNKNOWN"


def test_routed_unknown_dispatch_is_fenced_across_restart(tmp_path):
    from types import SimpleNamespace
    from tests.unit.brokers.direct.test_direct_execution_routing import RoutingEnv, place
    from tests.unit.brokers.direct._fakes import crash

    env = RoutingEnv(tmp_path)
    try:
        broker = env.start(first_init=True)
        quiet(broker)
        env.api.foreign_replies.append(SimpleNamespace(sent=True, marker_id="x"))
        order = place(env, broker)
        assert order.info["outcome_unknown"]
        fences = (
            env.state().snapshot.read()["projection_fences"]
            if hasattr(env, "state")
            else broker._direct_state.snapshot.read()["projection_fences"]
        )
        assert next(iter(fences.values()))["kind"] == "dispatch_unknown"
        crash(broker)
        restarted = env.start()
        quiet(restarted)
        assert restarted.direct_writes_blocked()[SYMBOL] == "projection_reconciliation_required"
        second = place(env, restarted)
        assert second.status == bt.Order.Rejected
    finally:
        env.close()


def test_routed_applied_delta_requires_order_reconciliation_after_attach(tmp_path):
    from types import SimpleNamespace
    from tests.unit.brokers.direct.test_direct_execution_routing_apply import ApplyEnv, place
    from backtrader.brokers.btapibroker._execution_parent_projection import PositionDelta
    from backtrader.brokers.btapibroker._direct_execution_projection import _direct_projected_delta

    env = ApplyEnv(tmp_path)
    try:
        broker = env.start(first_init=True)
        quiet(broker)
        order = place(env, broker, size=2)
        record = SimpleNamespace(
            order=order, request_key=order.info["execution_request_key"], request_id="r"
        )
        delta = PositionDelta(
            request_id="r",
            child_id="c",
            fill_id="f",
            side="buy",
            offset="open",
            quantity="1",
            price="3500",
            trading_day=None,
            exchange_trade_id=None,
            delta_key="c:f",
        )
        _direct_projected_delta(broker, record, delta)
        assert broker.long_positions[SYMBOL].size == order.executed.size == 1
        broker._direct_meta[order.ref].pop("execution_projection_applied")
        with pytest.raises(RuntimeError, match="order reconciliation"):
            _direct_projected_delta(broker, record, delta)
        assert broker.long_positions[SYMBOL].size == order.executed.size == 1
        assert (
            broker.direct_writes_blocked()[SYMBOL] == "execution_projection_reconciliation_required"
        )
    finally:
        env.close()


def test_client_unknown_send_with_matching_working_order_is_restored(env):
    env.init_flat()
    identity = NativeOrderIdentity(
        exchange_name=EXCHANGE, client_order_id="client-unknown-2", fields={}, session_generation=1
    )
    marker, _ = env.seed_marker("ignored", identity=identity, status="DISPATCHED")
    assert env.state().pending.mark(marker, "DISPATCHED", send_outcome="unknown")
    live = order_event(identity, "accepted", sys_id="c2", qty=1)
    env.api.orders = [live]
    env.api.active_orders = [live]
    broker = env.start(require_offset=False)
    quiet(broker)
    assert env.state().pending.get(marker)["status"] == "ACCEPTED"
    assert len(broker.get_restored_orders()) == 1
    assert not env.api.place_calls


def test_restored_order_waiting_for_first_bar_is_counted(env):
    from tests.unit.brokers.direct._fakes import ListFeed

    env.init_flat()
    marker, identity = env.seed_marker("000000000128")
    event = order_event(identity, "accepted", sys_id="128", qty=1)
    env.api.orders = [event]
    env.api.active_orders = [event]
    feed = ListFeed(dataname=SYMBOL, bars=())
    feed._start()
    env.store._data_feeds = [feed]
    broker = env.start()
    quiet(broker)
    assert broker._direct_awaiting_bar
    result = broker.stop()
    assert result["status"] == "STOPPED_WITH_WORKING_ORDERS"
    assert result["unresolved_working_orders"] == 1
    assert env.state().pending.get(marker)["status"] == "ACCEPTED"
    assert not env.api.cancel_calls


def test_client_unknown_terminal_result_not_silently_dropped(env):
    env.init_flat()
    identity = NativeOrderIdentity(
        exchange_name=EXCHANGE, client_order_id="client-unknown-3", fields={}, session_generation=1
    )
    marker, _ = env.seed_marker("ignored", identity=identity, status="DISPATCHED")
    assert env.state().pending.mark(marker, "DISPATCHED", send_outcome="unknown")
    env.api.orders = [order_event(identity, "cancelled", sys_id="c3", qty=1)]
    env.api.active_orders = []
    broker = env.start(require_offset=False)
    quiet(broker)
    record = env.state().pending.get(marker)
    assert record["status"] == "UNKNOWN"
    assert record["facts"]["reason"] == "terminal_projection_unavailable"
    assert broker.direct_writes_blocked()[SYMBOL] == "pending_unknown"
    assert not env.api.place_calls


def test_delayed_client_order_reports_unknown_to_strategy_without_resend(env):
    env.init_flat()
    identity = NativeOrderIdentity(
        exchange_name=EXCHANGE, client_order_id="client-late", fields={}, session_generation=1
    )
    marker, _ = env.seed_marker("ignored", identity=identity, status="UNKNOWN")
    env.api.orders = [order_event(identity, "accepted", sys_id="late", qty=1)]
    env.api.active_orders = list(env.api.orders)
    notices = []
    env.store.put_notification = lambda msg, *args, **kwargs: notices.append((msg, kwargs))
    broker = env.start(require_offset=False)
    quiet(broker)
    assert env.state().pending.get(marker)["status"] == "UNKNOWN"
    assert broker.direct_writes_blocked()[SYMBOL] == "pending_unknown"
    assert (
        "direct_reconciliation_unknown",
        {"marker_id": marker, "symbol": SYMBOL, "reason": "pending_unknown"},
    ) in notices
    assert not env.api.place_calls


def test_stop_does_not_cancel_while_fill_projection_is_unresolved(env):
    broker = env.start(first_init=True)
    quiet(broker)
    order = broker.buy(
        env.strategy, env.feed, 2, price=3500, exectype=bt.Order.Limit, offset="open"
    )
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9012", qty=2))
    broker.next()
    original = broker.notify
    broker.notify = lambda *_: (_ for _ in ()).throw(RuntimeError("notification failed"))
    env.api.push(trade_event("T9012", sys_id="9012", qty=1))
    broker.next()
    broker.notify = original
    summary = broker.stop()
    assert order.alive()
    assert summary["status"] == "UNKNOWN"
    assert summary["unresolved_projection_fences"] == 1
    assert summary["cancel_refused"] == {"projection_reconciliation_required": 1}
    assert not env.api.cancel_calls


class ProjectionStrategy:
    def __init__(self):
        from types import SimpleNamespace

        self.p = SimpleNamespace(strategy_ref="same-strategy", account_ref="same-account")
        self._tradespending = []
        self.order_notices = []
        self.trade_notices = []

    def notify_order(self, order):
        self.order_notices.append(order)

    def notify_trade(self, trade):
        self.trade_notices.append(trade)

    def _addnotification(self, order, quicknotify=False):
        if order.executed.size:
            trade = bt.Trade(data=order.data, tradeid=order.tradeid)
            bit = order.executed.exbits[-1]
            trade.update(
                order,
                bit.opened,
                bit.price,
                bit.openedvalue,
                bit.openedcomm,
                bit.pnl,
                order.comminfo,
            )
            self._tradespending.append(trade)


def test_pre_mutation_failure_can_be_recovered_with_bound_journal(env, tmp_path):
    strategy = ProjectionStrategy()
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9013", qty=1))
    broker.next()
    old_commission = broker.getcommissioninfo

    class BrokenCommission:
        def getoperationcost(self, size, price):
            raise ValueError("commission unavailable")

    broker.getcommissioninfo = lambda _: BrokenCommission()
    event = trade_event("T9013", sys_id="9013", qty=1)
    env.api.push(event)
    broker.next()
    broker.getcommissioninfo = old_commission
    assert order.executed.size == broker.getposition(env.feed).size == 0
    recovery = broker._strategy_notification_recovery[id(strategy)]
    generation = recovery.generation
    recovery.generation = "different-generation"
    with pytest.raises(RuntimeError, match="binding_unverified"):
        broker.recover_direct_trade_projection(order)
    recovery.generation = generation
    original_feeds = env.store._data_feeds
    env.store._data_feeds = [env.other_feed]
    with pytest.raises(RuntimeError, match="binding_unverified"):
        broker.recover_direct_trade_projection(order)
    env.store._data_feeds = original_feeds
    assert broker.recover_direct_trade_projection(order) == "NOTIFICATION_PENDING"
    assert order.executed.size == broker.getposition(env.feed).size == 1
    fence = next(iter(broker._direct_projection_fences))
    queued = [
        notice for notice in broker.notifs if notice.info.get("direct_projection_fence") == fence
    ]
    assert len(queued) == 1
    strategy._addnotification(queued[0])
    assert all(
        fence["kind"] == "strategy_graph_guard"
        for fence in broker._direct_projection_fences.values()
    )
    assert broker.direct_writes_blocked()[SYMBOL] == "pending_unknown"
    recovery = broker._strategy_notification_recovery[id(strategy)]
    assert any(entry.kind == "trade" for entry in recovery.journal.pending())
    recovery.redeliver()
    assert any(notice.executed.size == 1 for notice in strategy.order_notices)
    assert len(strategy.trade_notices) == 1
    with pytest.raises(RuntimeError, match="failure_not_unique"):
        broker.recover_direct_trade_projection(order)
    assert len(env.api.place_calls) == 1
    broker.close_strategy_notification_recovery()


def test_failed_projection_recovery_requires_original_journal_binding(env, tmp_path):
    from tests.unit.execution.test_iter77_notification_journal_recovery import Strategy

    strategy = Strategy()
    strategy._tradespending = []
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    order = broker.buy(strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9014", qty=1))
    broker.next()
    original = broker.getcommissioninfo

    class BrokenCommission:
        def getoperationcost(self, size, price):
            raise ValueError("commission unavailable")

    broker.getcommissioninfo = lambda _: BrokenCommission()
    env.api.push(trade_event("T9014", sys_id="9014", qty=1))
    broker.next()
    broker.getcommissioninfo = original
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    with pytest.raises(RuntimeError, match="binding_unverified"):
        broker.recover_direct_trade_projection(order)
    assert order.executed.size == broker.getposition(env.feed).size == 0
    assert broker.direct_writes_blocked()[SYMBOL] == "trade_projection_unknown"
    broker.close_strategy_notification_recovery()


@pytest.mark.parametrize("failure_stage", ["snapshot", "notification"])
def test_post_projection_failure_recovers_without_double_booking(env, tmp_path, failure_stage):
    strategy = ProjectionStrategy()
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 2, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9015", qty=2))
    broker.next()
    name = "_direct_write_snapshot" if failure_stage == "snapshot" else "notify"
    original = getattr(broker, name)
    calls = 0

    def fail(*args, **kwargs):
        nonlocal calls
        calls += 1
        if failure_stage == "snapshot" and calls <= 2:
            return original(*args, **kwargs)
        raise RuntimeError("synthetic failure")

    setattr(broker, name, fail)
    env.api.push(trade_event("T9015", sys_id="9015", qty=1))
    broker.next()
    setattr(broker, name, original)
    assert order.executed.size == broker.getposition(env.feed).size == 1
    assert broker.recover_direct_trade_projection(order) == "NOTIFICATION_PENDING"
    assert order.executed.size == broker.getposition(env.feed).size == 1
    fence = next(iter(broker._direct_projection_fences))
    notices = [item for item in broker.notifs if item.info.get("direct_projection_fence") == fence]
    assert len(notices) == 1
    strategy._addnotification(notices[0])
    assert all(
        fence["kind"] == "strategy_graph_guard"
        for fence in broker._direct_projection_fences.values()
    )
    recovery = broker._strategy_notification_recovery[id(strategy)]
    recovery.redeliver()
    assert any(item.executed.size == 1 for item in strategy.order_notices)
    assert len(strategy.trade_notices) == 1
    assert len(env.api.place_calls) == 1
    broker.close_strategy_notification_recovery()


@pytest.mark.parametrize("failure_stage", ["commission", "snapshot", "notification"])
def test_routed_fill_recovers_in_same_process_without_double_booking(tmp_path, failure_stage):
    from tests.unit.brokers.direct.test_direct_execution_routing_apply import (
        ApplyEnv,
        place,
        status_of,
        child,
        fill,
    )

    env = ApplyEnv(tmp_path)
    strategy = ProjectionStrategy()
    env.strategy = strategy
    try:
        broker = env.start(first_init=True, direct_execution_facts=env.facts)
        quiet(broker)
        broker.bind_strategy_notification_recovery(
            strategy,
            tmp_path / "notices",
            deployment_ref="deployment",
            generation=broker._direct_uuid,
        )
        order = place(env, broker, size=2)
        env.facts.status_value = status_of(order, children=[child(quantity="2")])
        env.facts.fills_value = [fill("f1")]
        if failure_stage == "commission":
            name = "getcommissioninfo"
            original = getattr(broker, name)

            class BrokenCommission:
                def getoperationcost(self, size, price):
                    raise ValueError("synthetic failure")

            setattr(broker, name, lambda _: BrokenCommission())
        else:
            name = "_direct_write_snapshot" if failure_stage == "snapshot" else "notify"
            original = getattr(broker, name)
            calls = 0

            def fail(*args, **kwargs):
                nonlocal calls
                calls += 1
                # Clear dispatch fence, then persist PREPARED and READY.
                # Fail only after the order/position projection.
                if failure_stage == "snapshot" and calls <= 3:
                    return original(*args, **kwargs)
                raise RuntimeError("synthetic failure")

            setattr(broker, name, fail)
        broker.next()
        setattr(broker, name, original)
        before = 0 if failure_stage == "commission" else 1
        assert broker.long_positions[SYMBOL].size == order.executed.size == before
        recovery = broker._strategy_notification_recovery[id(strategy)]
        generation = recovery.generation
        recovery.generation = "different-generation"
        with pytest.raises(RuntimeError, match="binding_unverified"):
            broker.recover_direct_routed_projection(order)
        recovery.generation = generation
        assert broker.recover_direct_routed_projection(order) == "NOTIFICATION_PENDING"
        assert broker.long_positions[SYMBOL].size == order.executed.size == 1
        fence = next(iter(broker._direct_projection_fences))
        notices = [
            item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
        ]
        assert len(notices) == 1
        strategy._addnotification(notices[0])
        assert all(
            fence["kind"] == "strategy_graph_guard"
            for fence in broker._direct_projection_fences.values()
        )
        broker.next()
        assert broker.long_positions[SYMBOL].size == order.executed.size == 1
        recovery = broker._strategy_notification_recovery[id(strategy)]
        recovery.redeliver()
        assert any(item.executed.size == 1 for item in strategy.order_notices)
        assert len(strategy.trade_notices) == 1
        assert not env.api.place_calls
        broker.close_strategy_notification_recovery()
    finally:
        env.close()


def test_real_strategy_quick_projection_journals_before_callbacks(env, tmp_path):
    class RealStrategy(bt.Strategy):
        params = (("strategy_ref", "strategy"), ("account_ref", "account"))

        def __init__(self):
            self.received_orders = []
            self.received_trades = []

        def notify_order(self, order):
            self.received_orders.append(order)

        def notify_trade(self, trade):
            self.received_trades.append(trade)

    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(env.feed, name=SYMBOL)
    cerebro.addstrategy(RealStrategy)
    strategy = cerebro.run(runonce=False)[0]
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    strategy.broker = broker
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9016", qty=1))
    broker.next()
    original = broker.getcommissioninfo

    class BrokenCommission:
        def getoperationcost(self, size, price):
            raise ValueError("synthetic failure")

    broker.getcommissioninfo = lambda _: BrokenCommission()
    env.api.push(trade_event("T9016", sys_id="9016", qty=1))
    broker.next()
    broker.getcommissioninfo = original
    broker.recover_direct_trade_projection(order)
    fence = next(iter(broker._direct_projection_fences))
    notice = next(
        item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
    )
    strategy._quicknotify = True
    strategy._addnotification(notice, quicknotify=True)
    assert len(strategy.received_orders) == 1
    assert len(strategy.received_trades) == 1
    assert strategy.received_orders[0].executed.size == 1
    assert strategy.received_trades[0].size == 1
    assert all(
        fence["kind"] == "strategy_graph_guard"
        for fence in broker._direct_projection_fences.values()
    )
    pending = broker._strategy_notification_recovery[id(strategy)].journal.pending()
    assert strategy.received_orders[0].notification_id not in {item.event_id for item in pending}
    assert strategy.received_trades[0].notification_id not in {item.event_id for item in pending}
    assert broker.getposition(env.feed).size == 1
    broker.close_strategy_notification_recovery()


def test_bound_normal_fill_releases_fence_after_trade_journal(env, tmp_path):
    strategy = ProjectionStrategy()
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    broker.buy(strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9017", qty=1))
    broker.next()
    env.api.push(trade_event("T9017", sys_id="9017", qty=1))
    broker.next()
    assert broker.direct_writes_blocked()[SYMBOL] == "projection_notification_pending"
    fence = next(iter(broker._direct_projection_fences))
    notice = next(
        item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
    )
    strategy._addnotification(notice)
    assert all(
        fence["kind"] == "strategy_graph_guard"
        for fence in broker._direct_projection_fences.values()
    )
    assert SYMBOL not in broker.direct_writes_blocked()
    assert any(
        entry.kind == "trade"
        for entry in broker._strategy_notification_recovery[id(strategy)].journal.pending()
    )
    next_order = broker.buy(
        strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open"
    )
    assert next_order.status == bt.Order.Submitted
    assert len(env.api.place_calls) == 2
    next_call = env.api.place_calls[-1]
    env.api.push(order_event(next_call.identity, "accepted", sys_id="9017b", qty=1))
    broker.next()
    env.api.push(trade_event("T9017b", sys_id="9017b", qty=1))
    broker.next()
    assert next_order.executed.size == 1 and broker.getposition(env.feed).size == 2
    second_fence = next(
        key
        for key, value in broker._direct_projection_fences.items()
        if value["kind"] == "direct_trade"
    )
    second_notice = next(
        item for item in broker.notifs if item.info.get("direct_projection_fence") == second_fence
    )
    strategy._addnotification(second_notice)
    assert all(
        value["kind"] == "strategy_graph_guard"
        for value in broker._direct_projection_fences.values()
    )
    assert SYMBOL not in broker.direct_writes_blocked()
    broker.close_strategy_notification_recovery()


def test_trade_journal_failure_keeps_fence_and_blocks_exposure(env, tmp_path):
    strategy = ProjectionStrategy()
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9018", qty=1))
    broker.next()
    env.api.push(trade_event("T9018", sys_id="9018", qty=1))
    broker.next()
    fence = next(iter(broker._direct_projection_fences))
    notice = next(
        item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
    )
    recovery = broker._strategy_notification_recovery[id(strategy)]
    append_many = recovery.append_many
    recovery.append_many = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        OSError("journal failed")
    )
    strategy._addnotification(notice)
    assert broker._direct_projection_fences
    assert recovery.state == "FAILED"
    assert broker._trading_enabled is False
    assert broker.getposition(env.feed).size == order.executed.size == 1
    recovery.append_many = append_many
    assert broker.recover_direct_notification_projection(order) == "NOTIFICATIONS_JOURNALED"
    assert all(
        fence["kind"] == "strategy_graph_guard"
        for fence in broker._direct_projection_fences.values()
    )
    assert broker._trading_enabled is False
    recovery.redeliver()
    assert any(item.executed.size == 1 for item in strategy.order_notices)
    assert len(strategy.trade_notices) == 1
    assert broker.getposition(env.feed).size == order.executed.size == 1
    broker.close_strategy_notification_recovery()


def test_quick_trade_callback_failure_redelivers_from_journal(env, tmp_path):
    class RealStrategy(bt.Strategy):
        params = (("strategy_ref", "strategy"), ("account_ref", "account"))

        def __init__(self):
            self.fail_trade = True
            self.trades_seen = []

        def notify_trade(self, trade):
            if self.fail_trade:
                raise RuntimeError("user callback failed")
            self.trades_seen.append(trade.notification_id)

    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(env.feed, name=SYMBOL)
    cerebro.addstrategy(RealStrategy)
    strategy = cerebro.run(runonce=False)[0]
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    strategy.broker = broker
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9019", qty=1))
    broker.next()
    env.api.push(trade_event("T9019", sys_id="9019", qty=1))
    broker.next()
    fence = next(iter(broker._direct_projection_fences))
    notice = next(
        item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
    )
    strategy._quicknotify = True
    with pytest.raises(RuntimeError, match="user callback failed"):
        strategy._addnotification(notice, quicknotify=True)
    recovery = broker._strategy_notification_recovery[id(strategy)]
    pending_trades = [
        entry.event_id for entry in recovery.journal.pending() if entry.kind == "trade"
    ]
    assert len(pending_trades) == 1
    assert all(
        fence["kind"] == "strategy_graph_guard"
        for fence in broker._direct_projection_fences.values()
    )
    strategy.fail_trade = False
    recovery.redeliver()
    assert strategy.trades_seen == pending_trades
    assert order.executed.size == broker.getposition(env.feed).size == 1
    broker.close_strategy_notification_recovery()


def test_trade_journal_retry_refuses_changed_trade_state(env, tmp_path):
    strategy = ProjectionStrategy()
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9020", qty=1))
    broker.next()
    env.api.push(trade_event("T9020", sys_id="9020", qty=1))
    broker.next()
    fence = next(iter(broker._direct_projection_fences))
    notice = next(
        item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
    )
    recovery = broker._strategy_notification_recovery[id(strategy)]
    original = recovery.append_many
    recovery.append_many = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        OSError("journal failed")
    )
    strategy._addnotification(notice)
    recovery.append_many = original
    strategy._tradespending[0].size = 99
    with pytest.raises(Exception, match="DIRECT_NOTIFICATION_STATE_CHANGED"):
        broker.recover_direct_notification_projection(order)
    assert broker._direct_projection_fences
    assert recovery.state == "FAILED"
    assert broker.getposition(env.feed).size == 1
    broker.close_strategy_notification_recovery()


def test_real_quick_trade_journal_failure_recovers_without_replaying_trade(env, tmp_path):
    class RealStrategy(bt.Strategy):
        params = (("strategy_ref", "strategy"), ("account_ref", "account"))

        def __init__(self):
            self.received_orders = []
            self.received_trades = []

        def notify_order(self, order):
            self.received_orders.append(order)

        def notify_trade(self, trade):
            self.received_trades.append(trade)

    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(env.feed, name=SYMBOL)
    cerebro.addstrategy(RealStrategy)
    strategy = cerebro.run(runonce=False)[0]
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    strategy.broker = broker
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9021", qty=1))
    broker.next()
    env.api.push(trade_event("T9021", sys_id="9021", qty=1))
    broker.next()
    fence = next(iter(broker._direct_projection_fences))
    notice = next(
        item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
    )
    recovery = broker._strategy_notification_recovery[id(strategy)]
    original = recovery.append_many
    recovery.append_many = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        OSError("journal failed")
    )
    strategy._quicknotify = True
    strategy._addnotification(notice, quicknotify=True)
    assert len(strategy.received_orders) == len(strategy.received_trades) == 0
    assert broker._direct_projection_fences
    recovery.append_many = original
    assert broker.recover_direct_notification_projection(order) == "NOTIFICATIONS_JOURNALED"
    assert len(strategy.received_orders) == len(strategy.received_trades) == 1
    assert strategy.received_trades[0].size == 1
    assert order.executed.size == broker.getposition(env.feed).size == 1
    assert all(
        fence["kind"] == "strategy_graph_guard"
        for fence in broker._direct_projection_fences.values()
    )
    broker.close_strategy_notification_recovery()


def test_journal_trade_graph_guard_blocks_restart_not_current_run(env, tmp_path):
    from tests.unit.brokers.direct._fakes import crash, position

    strategy = ProjectionStrategy()
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    broker.buy(strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9022", qty=1))
    broker.next()
    env.api.push(trade_event("T9022", sys_id="9022", qty=1))
    broker.next()
    fill_fence = next(
        key
        for key, value in broker._direct_projection_fences.items()
        if value["kind"] == "direct_trade"
    )
    notice = next(
        item for item in broker.notifs if item.info.get("direct_projection_fence") == fill_fence
    )
    strategy._addnotification(notice)
    snapshot = env.state().snapshot.read()
    assert [item["kind"] for item in snapshot["projection_fences"].values()] == [
        "strategy_graph_guard"
    ]
    assert SYMBOL not in broker.direct_writes_blocked()
    next_order = broker.buy(
        strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open"
    )
    assert next_order.status == bt.Order.Submitted
    # Resolve only the synthetic next order before the simulated process crash.
    env.state().pending.mark(env.api.place_calls[-1].marker_id, "TERMINAL", final_status="not_sent")
    env.api.positions = [position("long", 1)]
    broker.close_strategy_notification_recovery()
    crash(broker)
    restarted = env.start()
    quiet(restarted)
    assert restarted.direct_writes_blocked()[SYMBOL] == "projection_reconciliation_required"
    assert restarted.getposition(env.feed).size == 1
    assert restarted.get_restored_orders() == []
    assert [
        item["kind"] for item in restarted.get_direct_reconcile_report()["projection_fences"]
    ] == ["strategy_graph_guard"]
    assert len(env.api.place_calls) == 2


@pytest.mark.parametrize(
    "commission_available,pnl_available", [(False, False), (False, True), (True, False)]
)
def test_unknown_trade_economics_survive_durable_notification_replay(
    env, tmp_path, commission_available, pnl_available
):
    from backtrader.brokers.direct_btapi_broker import DirectBtApiBroker

    strategy = ProjectionStrategy()
    broker = env.start(first_init=True)
    quiet(broker)
    directory = tmp_path / "economics-notices"
    broker.bind_strategy_notification_recovery(
        strategy, directory, deployment_ref="deployment", generation="generation"
    )
    recovery = broker._strategy_notification_recovery[id(strategy)]
    trade = bt.Trade(data=env.feed, tradeid=1)
    trade.commission, trade.pnl, trade.pnlcomm = 3.0, 7.0, 4.0
    trade.economic_status = {
        "version": 1,
        "commission_available": commission_available,
        "pnl_available": pnl_available,
    }
    recovery.journal_trade(trade, "order-event", 0)
    broker.close_strategy_notification_recovery()
    restarted, receiver = DirectBtApiBroker(), ProjectionStrategy()
    assert (
        restarted.bind_strategy_notification_recovery(
            receiver, directory, deployment_ref="deployment", generation="generation"
        )
        == 1
    )
    (record,) = receiver.trade_notices
    assert record.economic_status == trade.economic_status
    assert record.commission == (3.0 if commission_available else None)
    assert record.pnl == (7.0 if pnl_available else None)
    assert record.pnlcomm is None
    restarted.close_strategy_notification_recovery()


@pytest.mark.parametrize("stage", ["before_legs", "after_legs", "after_remember", "after_execute"])
@pytest.mark.parametrize("fill_offset", ["open", None])
def test_direct_each_intermediate_phase_recovers_once(env, tmp_path, stage, fill_offset):
    import json

    strategy = ProjectionStrategy()
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 2, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9030", qty=2))
    broker.next()
    target = order if stage == "after_execute" else broker
    name = (
        "execute"
        if stage == "after_execute"
        else (
            "_direct_remember_trade" if stage == "after_remember" else "_direct_apply_trade_to_legs"
        )
    )
    original = getattr(target, name)

    def injected(*args, **kwargs):
        if stage != "before_legs":
            original(*args, **kwargs)
        raise RuntimeError("synthetic stage failure")

    setattr(target, name, injected)
    env.api.push(trade_event("T9030", sys_id="9030", qty=1, offset=fill_offset))
    broker.next()
    setattr(target, name, original)
    intent = next(
        value
        for value in broker._direct_projection_fences.values()
        if value["kind"] == "direct_trade"
    )
    assert intent["identity"]["stage"] == "READY"
    assert intent["identity"]["event"]["offset"] == fill_offset
    assert intent["identity"]["offset"] == "open"
    assert len(json.dumps(intent["identity"], ensure_ascii=False).encode("utf-8")) < 8192
    assert broker.recover_direct_trade_projection(order) == "NOTIFICATION_PENDING"
    assert order.executed.size == broker.getposition(env.feed).size == 1
    assert len(env.api.place_calls) == 1
    fence = next(
        key
        for key, value in broker._direct_projection_fences.items()
        if value["kind"] == "direct_trade"
    )
    notice = next(
        item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
    )
    strategy._addnotification(notice)
    with pytest.raises(RuntimeError, match="failure_not_unique"):
        broker.recover_direct_trade_projection(order)
    assert order.executed.size == broker.getposition(env.feed).size == 1
    broker.close_strategy_notification_recovery()


def test_direct_intermediate_phase_rejects_position_drift(env, tmp_path):
    strategy = ProjectionStrategy()
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 2, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9031", qty=2))
    broker.next()
    original = broker._direct_apply_trade_to_legs

    def injected(event):
        original(event)
        raise RuntimeError("synthetic stage failure")

    broker._direct_apply_trade_to_legs = injected
    env.api.push(trade_event("T9031", sys_id="9031", qty=1))
    broker.next()
    broker._direct_apply_trade_to_legs = original
    broker.long_positions[SYMBOL].price += 1
    with pytest.raises(RuntimeError, match="phase_unverified"):
        broker.recover_direct_trade_projection(order)
    assert order.executed.size == 0 and broker.long_positions[SYMBOL].size == 1
    assert broker.direct_writes_blocked()[SYMBOL] == "trade_projection_unknown"
    broker.close_strategy_notification_recovery()


@pytest.mark.parametrize(
    "stage", ["after_legs", "before_execute", "after_execute", "after_remember"]
)
def test_routed_each_intermediate_phase_recovers_once(tmp_path, monkeypatch, stage):
    import json
    from tests.unit.brokers.direct.test_direct_execution_routing_apply import (
        ApplyEnv,
        place,
        status_of,
        child,
        fill,
    )
    from backtrader.brokers.btapibroker import _direct_execution_projection as module

    env = ApplyEnv(tmp_path)
    strategy = ProjectionStrategy()
    env.strategy = strategy
    try:
        broker = env.start(first_init=True, direct_execution_facts=env.facts)
        quiet(broker)
        broker.bind_strategy_notification_recovery(
            strategy,
            tmp_path / "notices",
            deployment_ref="deployment",
            generation=broker._direct_uuid,
        )
        order = place(env, broker, size=2)
        env.facts.status_value = status_of(order, children=[child(quantity="2")])
        env.facts.fills_value = [fill("f1")]
        target = order if stage in ("before_execute", "after_execute") else module
        name = (
            "execute"
            if target is order
            else (
                "_remember_applied_key" if stage == "after_remember" else "_apply_routed_position"
            )
        )
        original = getattr(target, name)

        def injected(*args, **kwargs):
            if stage != "before_execute":
                original(*args, **kwargs)
            raise RuntimeError("synthetic stage failure")

        monkeypatch.setattr(target, name, injected)
        broker.next()
        monkeypatch.setattr(target, name, original)
        intent = next(
            value
            for value in broker._direct_projection_fences.values()
            if value["kind"] == "routed_delta"
        )
        assert intent["identity"]["stage"] == "READY"
        assert len(json.dumps(intent["identity"], ensure_ascii=False).encode("utf-8")) < 8192
        assert broker.recover_direct_routed_projection(order) == "NOTIFICATION_PENDING"
        assert order.executed.size == broker.long_positions[SYMBOL].size == 1
        fence = next(
            key
            for key, value in broker._direct_projection_fences.items()
            if value["kind"] == "routed_delta"
        )
        notice = next(
            item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
        )
        strategy._addnotification(notice)
        broker.next()
        assert order.executed.size == broker.long_positions[SYMBOL].size == 1
        assert not env.api.place_calls
        with pytest.raises(RuntimeError, match="failure_missing"):
            broker.recover_direct_routed_projection(order)
        broker.close_strategy_notification_recovery()
    finally:
        env.close()


def test_direct_commission_failure_durably_retains_fill_before_restart(env):
    from dataclasses import replace
    import json
    from tests.unit.brokers.direct._fakes import crash

    broker = env.start(first_init=True)
    quiet(broker)
    order = broker.buy(
        env.strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open"
    )
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9032", qty=1))
    broker.next()
    original = broker.getcommissioninfo

    class BrokenCommission:
        def getoperationcost(self, size, price):
            raise ValueError("synthetic failure")

    broker.getcommissioninfo = lambda _: BrokenCommission()
    event = trade_event("T9032", sys_id="9032", qty=1)
    event = replace(
        event,
        identity=NativeOrderIdentity(
            exchange_name=EXCHANGE,
            client_order_id=None,
            fields={"exchange_id": "SHFE", "order_sys_id": "9032", "front_id": 1},
            session_generation=1,
        ),
    )
    env.api.push(event)
    broker.next()
    broker.getcommissioninfo = original
    snapshot = env.state().snapshot.read()
    fence = next(
        item for item in snapshot["projection_fences"].values() if item["kind"] == "direct_trade"
    )
    assert fence["identity"]["stage"] == "PREPARED"
    assert fence["identity"]["trade_id"] == "T9032"
    assert fence["identity"]["quantity"] == "1"
    assert fence["identity"]["event"]["trade_qty"] == 1
    assert fence["identity"]["native_identity"]["fields"]["front_id"] == 1
    assert type(fence["identity"]["native_identity"]["fields"]["front_id"]) is int
    assert fence["identity"]["order"]["ref"] == order.ref
    assert len(json.dumps(fence["identity"], ensure_ascii=False).encode("utf-8")) < 8192
    assert order.executed.size == broker.getposition(env.feed).size == 0
    crash(broker)
    restarted = env.start()
    quiet(restarted)
    assert restarted.direct_writes_blocked()[SYMBOL] == "projection_reconciliation_required"
    assert env.state().snapshot.read()["projection_fences"] == snapshot["projection_fences"]
    assert len(env.api.place_calls) == 1


def test_routed_commission_failure_durably_retains_fill_before_restart(tmp_path):
    import json
    from tests.unit.brokers.direct._fakes import crash
    from tests.unit.brokers.direct.test_direct_execution_routing_apply import (
        ApplyEnv,
        place,
        status_of,
        child,
        fill,
    )

    env = ApplyEnv(tmp_path)
    try:
        broker = env.start(first_init=True, direct_execution_facts=env.facts)
        quiet(broker)
        order = place(env, broker, size=2)
        env.facts.status_value = status_of(order, children=[child(quantity="2")])
        env.facts.fills_value = [fill("f1")]
        original = broker.getcommissioninfo

        class BrokenCommission:
            def getoperationcost(self, size, price):
                raise ValueError("synthetic failure")

        broker.getcommissioninfo = lambda _: BrokenCommission()
        broker.next()
        broker.getcommissioninfo = original
        snapshot = broker._direct_state.snapshot.read()
        fence = next(
            item
            for item in snapshot["projection_fences"].values()
            if item["kind"] == "routed_delta"
        )
        assert fence["identity"]["stage"] == "PREPARED"
        assert fence["identity"]["delta"]["fill_id"] == "f1"
        assert len(json.dumps(fence["identity"], ensure_ascii=False).encode("utf-8")) < 8192
        assert order.executed.size == broker.long_positions[SYMBOL].size == 0
        crash(broker)
        restarted = env.start(direct_execution_facts=env.facts)
        quiet(restarted)
        assert restarted.direct_writes_blocked()[SYMBOL] == "projection_reconciliation_required"
        assert (
            restarted._direct_state.snapshot.read()["projection_fences"]
            == snapshot["projection_fences"]
        )
        assert not env.api.place_calls
    finally:
        env.close()


def test_direct_intermediate_phase_rejects_order_execution_drift(env, tmp_path):
    strategy = ProjectionStrategy()
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 2, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9033", qty=2))
    broker.next()
    original = broker._direct_apply_trade_to_legs

    def injected(event):
        original(event)
        raise RuntimeError("synthetic stage failure")

    broker._direct_apply_trade_to_legs = injected
    env.api.push(trade_event("T9033", sys_id="9033", qty=1))
    broker.next()
    broker._direct_apply_trade_to_legs = original
    order.executed.comm = 99
    with pytest.raises(RuntimeError, match="phase_unverified"):
        broker.recover_direct_trade_projection(order)
    assert broker.long_positions[SYMBOL].size == 1 and order.executed.size == 0
    assert broker.direct_writes_blocked()[SYMBOL] == "trade_projection_unknown"
    broker.close_strategy_notification_recovery()


def test_routed_intermediate_phase_rejects_split_drift(tmp_path, monkeypatch):
    from tests.unit.brokers.direct.test_direct_execution_routing_apply import (
        ApplyEnv,
        place,
        status_of,
        child,
        fill,
    )
    from backtrader.brokers.btapibroker import _direct_execution_projection as module

    env = ApplyEnv(tmp_path)
    strategy = ProjectionStrategy()
    env.strategy = strategy
    try:
        broker = env.start(first_init=True, direct_execution_facts=env.facts)
        quiet(broker)
        broker.bind_strategy_notification_recovery(
            strategy,
            tmp_path / "notices",
            deployment_ref="deployment",
            generation=broker._direct_uuid,
        )
        order = place(env, broker, size=2)
        env.facts.status_value = status_of(order, children=[child(quantity="2")])
        env.facts.fills_value = [fill("f1")]
        original = module._apply_routed_position

        def injected(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("synthetic stage failure")

        monkeypatch.setattr(module, "_apply_routed_position", injected)
        broker.next()
        monkeypatch.setattr(module, "_apply_routed_position", original)
        broker._direct_split_of(SYMBOL)["today"]["long"] += 1
        with pytest.raises(RuntimeError, match="phase_unverified"):
            broker.recover_direct_routed_projection(order)
        assert broker.long_positions[SYMBOL].size == 1 and order.executed.size == 0
        assert broker.direct_writes_blocked()[SYMBOL] == "execution_projection_unknown"
        broker.close_strategy_notification_recovery()
    finally:
        env.close()


def test_commission_side_effects_fail_closed_before_projection(env, tmp_path):
    strategy = ProjectionStrategy()
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9034", qty=1))
    broker.next()
    original = broker.getcommissioninfo

    class MutatingCommission:
        def getoperationcost(self, size, price):
            broker.long_positions[SYMBOL].size = 99
            return 1

        def getcommission(self, size, price):
            return 0

        def getvaluesize(self, size, price):
            return 1

    broker.getcommissioninfo = lambda _: MutatingCommission()
    env.api.push(trade_event("T9034", sys_id="9034", qty=1))
    broker.next()
    broker.getcommissioninfo = original
    assert order.executed.size == 0
    assert broker.long_positions[SYMBOL].size == 99
    assert broker.direct_writes_blocked()[SYMBOL] == "trade_projection_unknown"
    with pytest.raises(RuntimeError, match="phase_unverified"):
        broker.recover_direct_trade_projection(order)
    assert broker.long_positions[SYMBOL].size == 99
    broker.close_strategy_notification_recovery()


def test_direct_recovery_rejects_impossible_dedup_drift(env, tmp_path):
    strategy = ProjectionStrategy()
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 2, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9035", qty=2))
    broker.next()
    original = broker._direct_apply_trade_to_legs

    def injected(event):
        original(event)
        raise RuntimeError("synthetic stage failure")

    broker._direct_apply_trade_to_legs = injected
    env.api.push(trade_event("T9035", sys_id="9035", qty=1))
    broker.next()
    broker._direct_apply_trade_to_legs = original
    broker._direct_meta[order.ref]["trade_keys"].clear()
    with pytest.raises(RuntimeError, match="phase_unverified"):
        broker.recover_direct_trade_projection(order)
    assert broker.long_positions[SYMBOL].size == 1 and order.executed.size == 0
    assert broker.direct_writes_blocked()[SYMBOL] == "trade_projection_unknown"
    broker.close_strategy_notification_recovery()


def test_real_strategy_routed_recovery_binds_original_commission_after_legs(tmp_path, monkeypatch):
    from tests.unit.brokers.direct.test_direct_execution_routing_apply import (
        ApplyEnv,
        place,
        status_of,
        child,
        fill,
    )
    from backtrader.brokers.btapibroker import _direct_execution_projection as module

    class RealStrategy(bt.Strategy):
        params = (("strategy_ref", "strategy"), ("account_ref", "account"))

    env = ApplyEnv(tmp_path)
    try:
        cerebro = bt.Cerebro(stdstats=False)
        cerebro.adddata(env.feed, name=SYMBOL)
        cerebro.addstrategy(RealStrategy)
        strategy = cerebro.run(runonce=False)[0]
        env.strategy = strategy
        broker = env.start(first_init=True, direct_execution_facts=env.facts)
        quiet(broker)
        strategy.broker = broker
        broker.bind_strategy_notification_recovery(
            strategy,
            tmp_path / "notices",
            deployment_ref="deployment",
            generation=broker._direct_uuid,
        )
        order = place(env, broker, size=2)
        order.comminfo = None
        env.facts.status_value = status_of(order, children=[child(quantity="2")])
        env.facts.fills_value = [fill("f1")]
        original = module._apply_routed_position

        def fail_after_legs(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("synthetic failure after legs")

        monkeypatch.setattr(module, "_apply_routed_position", fail_after_legs)
        broker.next()
        monkeypatch.setattr(module, "_apply_routed_position", original)
        assert order.comminfo is None and order.executed.size == 0
        original_lookup = broker.getcommissioninfo
        broker.getcommissioninfo = lambda _: object()
        with pytest.raises(RuntimeError, match="commission_unverified"):
            broker.recover_direct_routed_projection(order)
        broker.getcommissioninfo = original_lookup
        assert broker.recover_direct_routed_projection(order) == "NOTIFICATION_PENDING"
        assert order.comminfo is broker.getcommissioninfo(env.feed)
        fence = next(
            key
            for key, value in broker._direct_projection_fences.items()
            if value["kind"] == "routed_delta"
        )
        notice = next(
            item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
        )
        strategy._addnotification(notice, quicknotify=False)
        assert len(strategy._tradespending) == 1
        assert strategy._tradespending[0].size == 1
        assert broker.long_positions[SYMBOL].size == order.executed.size == 1
        broker.close_strategy_notification_recovery()
    finally:
        env.close()


def test_real_strategy_direct_recovery_binds_original_commission_after_legs(env, tmp_path):
    class RealStrategy(bt.Strategy):
        params = (("strategy_ref", "strategy"), ("account_ref", "account"))

    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(env.feed, name=SYMBOL)
    cerebro.addstrategy(RealStrategy)
    strategy = cerebro.run(runonce=False)[0]
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    strategy.broker = broker
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 2, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9036", qty=2))
    broker.next()
    order.comminfo = None
    original = broker._direct_apply_trade_to_legs

    def fail_after_legs(event):
        original(event)
        raise RuntimeError("synthetic failure after legs")

    broker._direct_apply_trade_to_legs = fail_after_legs
    env.api.push(trade_event("T9036", sys_id="9036", qty=1))
    broker.next()
    broker._direct_apply_trade_to_legs = original
    assert order.comminfo is None and order.executed.size == 0
    lookup = broker.getcommissioninfo
    broker.getcommissioninfo = lambda _: object()
    with pytest.raises(RuntimeError, match="commission_unverified"):
        broker.recover_direct_trade_projection(order)
    broker.getcommissioninfo = lookup
    assert broker.recover_direct_trade_projection(order) == "NOTIFICATION_PENDING"
    assert order.comminfo is broker.getcommissioninfo(env.feed)
    fence = next(
        key
        for key, value in broker._direct_projection_fences.items()
        if value["kind"] == "direct_trade"
    )
    notice = next(
        item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
    )
    strategy._addnotification(notice, quicknotify=False)
    assert len(strategy._tradespending) == 1 and strategy._tradespending[0].size == 1
    assert broker.long_positions[SYMBOL].size == order.executed.size == 1
    broker.close_strategy_notification_recovery()


@pytest.mark.parametrize("mode", ["direct", "routed"])
def test_already_enqueued_notification_is_recognized_without_recloning(tmp_path, mode):
    from tests.unit.brokers.direct.test_direct_execution_routing_apply import (
        ApplyEnv,
        place,
        status_of,
        child,
        fill,
    )

    env = Env(tmp_path) if mode == "direct" else ApplyEnv(tmp_path)
    strategy = ProjectionStrategy()
    env.strategy = strategy
    try:
        broker = env.start(
            first_init=True, **({"direct_execution_facts": env.facts} if mode == "routed" else {})
        )
        quiet(broker)
        broker.bind_strategy_notification_recovery(
            strategy,
            tmp_path / "notices",
            deployment_ref="deployment",
            generation=broker._direct_uuid,
        )
        if mode == "direct":
            order = broker.buy(
                strategy, env.feed, 2, price=3500, exectype=bt.Order.Limit, offset="open"
            )
            call = env.api.place_calls[-1]
            env.api.push(order_event(call.identity, "accepted", sys_id="9037", qty=2))
            broker.next()
        else:
            order = place(env, broker, size=2)
            env.facts.status_value = status_of(order, children=[child(quantity="2")])
            env.facts.fills_value = [fill("f1")]
        notify = broker.notify

        def enqueue_then_fail(item):
            notify(item)
            raise RuntimeError("synthetic failure after notification enqueue")

        broker.notify = enqueue_then_fail
        if mode == "direct":
            env.api.push(trade_event("T9037", sys_id="9037", qty=1))
        broker.next()
        broker.notify = notify
        kind = "direct_trade" if mode == "direct" else "routed_delta"
        fence = next(
            key for key, value in broker._direct_projection_fences.items() if value["kind"] == kind
        )
        notices = [
            item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
        ]
        assert len(notices) == 1
        recover = (
            broker.recover_direct_trade_projection
            if mode == "direct"
            else broker.recover_direct_routed_projection
        )
        broker.notifs.append(notices[0])
        with pytest.raises(RuntimeError, match="phase_unverified"):
            recover(order)
        broker.notifs.pop()
        assert recover(order) == "NOTIFICATION_PENDING"
        assert (
            len(
                [
                    item
                    for item in broker.notifs
                    if item.info.get("direct_projection_fence") == fence
                ]
            )
            == 1
        )
        strategy._addnotification(notices[0])
        assert all(
            item["kind"] == "strategy_graph_guard"
            for item in broker._direct_projection_fences.values()
        )
        if mode == "routed":
            broker.next()
        assert broker.long_positions[SYMBOL].size == order.executed.size == 1
        recovery = broker._strategy_notification_recovery[id(strategy)]
        recovery.redeliver()
        assert len(strategy.trade_notices) == 1
        assert len(env.api.place_calls) == (1 if mode == "direct" else 0)
        broker.close_strategy_notification_recovery()
    finally:
        env.close()


def test_already_enqueued_notification_without_pending_journal_cannot_be_recovered(env, tmp_path):
    strategy = ProjectionStrategy()
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 2, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9038", qty=2))
    broker.next()
    notify = broker.notify

    def enqueue_then_fail(item):
        notify(item)
        raise RuntimeError("synthetic failure after enqueue")

    broker.notify = enqueue_then_fail
    env.api.push(trade_event("T9038", sys_id="9038", qty=1))
    broker.next()
    broker.notify = notify
    fence = next(
        key
        for key, value in broker._direct_projection_fences.items()
        if value["kind"] == "direct_trade"
    )
    notice = next(
        item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
    )
    recovery = broker._strategy_notification_recovery[id(strategy)]
    recovery.journal.acknowledge(notice.notification_id)
    with pytest.raises(RuntimeError, match="phase_unverified"):
        broker.recover_direct_trade_projection(order)
    assert broker.getposition(env.feed).size == 1 and order.executed.size == 1
    assert broker.direct_writes_blocked()[SYMBOL] == "trade_projection_unknown"
    broker.close_strategy_notification_recovery()


def test_direct_recovery_can_retry_after_interrupted_remember(env, tmp_path):
    strategy = ProjectionStrategy()
    env.strategy = strategy
    broker = env.start(first_init=True)
    quiet(broker)
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path / "notices", deployment_ref="deployment", generation=broker._direct_uuid
    )
    order = broker.buy(strategy, env.feed, 2, price=3500, exectype=bt.Order.Limit, offset="open")
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9039", qty=2))
    broker.next()
    original_legs = broker._direct_apply_trade_to_legs
    broker._direct_apply_trade_to_legs = lambda *_: (_ for _ in ()).throw(
        RuntimeError("before legs")
    )
    env.api.push(trade_event("T9039", sys_id="9039", qty=1))
    broker.next()
    broker._direct_apply_trade_to_legs = original_legs
    original_remember = broker._direct_remember_trade

    def remember_then_fail(event):
        original_remember(event)
        raise RuntimeError("after remember")

    broker._direct_remember_trade = remember_then_fail
    with pytest.raises(RuntimeError, match="after remember"):
        broker.recover_direct_trade_projection(order)
    broker._direct_remember_trade = original_remember
    assert broker.long_positions[SYMBOL].size == 1 and order.executed.size == 0
    assert broker.recover_direct_trade_projection(order) == "NOTIFICATION_PENDING"
    assert broker.long_positions[SYMBOL].size == order.executed.size == 1
    fence = next(
        key
        for key, value in broker._direct_projection_fences.items()
        if value["kind"] == "direct_trade"
    )
    notice = next(
        item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
    )
    strategy._addnotification(notice)
    assert len(env.api.place_calls) == 1
    broker.close_strategy_notification_recovery()


def test_routed_recovery_can_retry_after_interrupted_execute(tmp_path, monkeypatch):
    from tests.unit.brokers.direct.test_direct_execution_routing_apply import (
        ApplyEnv,
        place,
        status_of,
        child,
        fill,
    )
    from backtrader.brokers.btapibroker import _direct_execution_projection as module

    env = ApplyEnv(tmp_path)
    strategy = ProjectionStrategy()
    env.strategy = strategy
    try:
        broker = env.start(first_init=True, direct_execution_facts=env.facts)
        quiet(broker)
        broker.bind_strategy_notification_recovery(
            strategy,
            tmp_path / "notices",
            deployment_ref="deployment",
            generation=broker._direct_uuid,
        )
        order = place(env, broker, size=2)
        env.facts.status_value = status_of(order, children=[child(quantity="2")])
        env.facts.fills_value = [fill("f1")]
        original_legs = module._apply_routed_position

        def legs_then_fail(*args, **kwargs):
            original_legs(*args, **kwargs)
            raise RuntimeError("after legs")

        monkeypatch.setattr(module, "_apply_routed_position", legs_then_fail)
        broker.next()
        monkeypatch.setattr(module, "_apply_routed_position", original_legs)
        original_execute = order.execute

        def execute_then_fail(*args, **kwargs):
            original_execute(*args, **kwargs)
            raise RuntimeError("after execute")

        order.execute = execute_then_fail
        with pytest.raises(RuntimeError, match="after execute"):
            broker.recover_direct_routed_projection(order)
        order.execute = original_execute
        assert broker.long_positions[SYMBOL].size == order.executed.size == 1
        assert broker.recover_direct_routed_projection(order) == "NOTIFICATION_PENDING"
        assert broker.long_positions[SYMBOL].size == order.executed.size == 1
        fence = next(
            key
            for key, value in broker._direct_projection_fences.items()
            if value["kind"] == "routed_delta"
        )
        notice = next(
            item for item in broker.notifs if item.info.get("direct_projection_fence") == fence
        )
        strategy._addnotification(notice)
        broker.next()
        assert broker.long_positions[SYMBOL].size == order.executed.size == 1
        assert not env.api.place_calls
        broker.close_strategy_notification_recovery()
    finally:
        env.close()


def test_oversized_neutral_intent_is_refused_before_commission_or_position(env):
    from dataclasses import replace

    broker = env.start(first_init=True)
    quiet(broker)
    order = broker.buy(
        env.strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset="open"
    )
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id="9040", qty=1))
    broker.next()
    original = broker.getcommissioninfo
    calls = []

    def commission(data):
        calls.append(data)
        return original(data)

    broker.getcommissioninfo = commission
    event = trade_event("T9040", sys_id="9040", qty=1)
    event = replace(
        event,
        identity=NativeOrderIdentity(
            exchange_name=EXCHANGE,
            client_order_id=None,
            fields={"exchange_id": "SHFE", "order_sys_id": "9040", "opaque": "x" * 9000},
        ),
    )
    env.api.push(event)
    broker.next()
    broker.getcommissioninfo = original
    assert not calls
    assert broker.long_positions[SYMBOL].size == order.executed.size == 0
    assert broker.direct_writes_blocked()[SYMBOL] == "trade_projection_unknown"
    assert env.state().pending.get(call.marker_id)["status"] == "UNKNOWN"
