"""Unknown account economics never erase fills or become invented PnL."""

from types import SimpleNamespace

import pytest

from backtrader.brokers.btapibroker._btapi_gateway_projection import (
    capture_framework_state,
    restore_framework_state,
)
from backtrader.position import Position, trade_key_from_order
from backtrader.utils.trade_economics import availability
from tests.iteration78.test_btbroker_repairs import _broker_and_order, _managed_fill
from tests.unit.live_state.test_gateway_framework_checkpoint import _fill, _framework, _order


def _live_broker(dual=False):
    broker, order = _broker_and_order(dual=dual)
    broker.store._sdk_mode = True
    broker._order_execution_contracts[order.ref] = {"quantity_unit": "base"}
    return broker, order


@pytest.mark.parametrize("dual", [False, True])
def test_unbound_native_fees_stay_per_currency_and_do_not_become_account_commission(dual):
    broker, order = _live_broker(dual)
    first = {
        **_managed_fill(broker, order, "f1", fee="2", currency="USDT"),
        "quantity_unit": "base",
    }
    second = {
        **_managed_fill(broker, order, "f2", fee="3", currency="BNB"),
        "quantity_unit": "base",
    }
    assert broker._apply_trade_update_impl(first) == "applied"
    assert broker._apply_trade_update_impl(second) == "applied"
    assert order.executed.size == 2
    assert order.executed.comm == 0  # internal arithmetic placeholder; never a known fee
    assert order.info.get("execution_commission_unavailable") is True
    assert order.info.get("execution_pnl_unavailable") is True
    assert order.info.get("pnl_status") == "PNL_INCOMPLETE"
    assert order.info.get("provider_fee_totals") == {"USDT": "2.0", "BNB": "3.0"}
    entries = list(broker.__dict__["_applied_fill_fees"].values())
    assert [(str(e[3]), e[4]) for e in entries] == [("2.0", "USDT"), ("3.0", "BNB")]
    # A later native fee correction does not change the account scalar.
    corrected = {**first, "fee": "2.5"}
    assert broker._apply_trade_update_impl(corrected) == "fee_corrected"
    assert order.executed.comm == 0
    assert order.info.get("provider_fee_totals") == {"USDT": "2.5", "BNB": "3.0"}


def test_local_comminfo_keeps_existing_account_commission_behavior():
    broker, order = _broker_and_order()
    broker.setcommission(commission=0.01)
    order.addcomminfo(broker.getcommissioninfo(order.data))
    fill = _managed_fill(broker, order, "local", fee=None, currency=None)
    assert broker._apply_trade_update_impl(fill) == "applied"
    assert order.executed.comm == pytest.approx(35.0)
    assert not order.info.get("execution_commission_unavailable", False)


def test_unknown_trade_views_survive_gateway_snapshot_and_internal_trade_can_continue():
    data, owner, broker = _framework()
    owner._tradehistoryon = False
    position = Position()
    order = _order(owner, broker, data, size=3, tradeid=101)
    order.addinfo(
        execution_commission_unavailable=True,
        execution_pnl_unavailable=True,
        pnl_status="PNL_INCOMPLETE",
    )
    notification = _fill(owner, order, position, 1, 10.0)
    internal = owner._trades[data][trade_key_from_order(order)][-1]
    outgoing = owner._tradespending[-1]
    assert availability(internal) == (False, False)
    assert internal.commission is not None and internal.pnlcomm is not None
    assert outgoing.commission is None and outgoing.pnl is None and outgoing.pnlcomm is None
    snapshot = capture_framework_state(
        orders={"live": order, "notification": notification},
        positions={"rb": position},
        trades={"live": internal, "notification": outgoing},
        data_by_ref={"rb": data},
        owner=owner,
        broker=broker,
    )
    assert snapshot["state"]["codec"] == 2
    assert snapshot["state"]["trades"]["live"]["economic_role"] == "internal"
    assert snapshot["state"]["trades"]["notification"]["economic_role"] == "notification"
    assert snapshot["state"]["trades"]["live"]["economic_status"]["version"] == 1
    assert snapshot["state"]["trades"]["notification"]["numbers"]["commission"] is None
    restored = restore_framework_state(
        snapshot,
        data_by_ref={"rb": data},
        owner=owner,
        broker=broker,
        commission_for_data=broker.getcommissioninfo,
    )
    live = restored.trades["live"]
    visible = restored.trades["notification"]
    assert availability(live) == (False, False) and live.commission is not None
    assert visible.commission is None and visible.pnlcomm is None
    owner._trades[data][trade_key_from_order(restored.orders["live"])].append(live)
    _fill(owner, restored.orders["live"], restored.positions["rb"], 1, 12.0)
    assert live.size == 2 and availability(live) == (False, False)
    import backtrader as bt

    close_order = bt.SellOrder(owner=owner, data=data, size=2, price=12.0, tradeid=101)
    close_order.addcomminfo(broker.getcommissioninfo(data))
    close_order.submit(broker)
    close_order.accept(broker)
    restored.positions["rb"].update(-2, 12.0)
    close_order.execute(data.datetime[0], -2, 12.0, -2, 24.0, 0.0, 0, 0.0, 0.0, 0.0, 0.0, 0, 0.0)
    owner._addnotification(close_order.clone(), quicknotify=False)
    assert live.isclosed and availability(live) == (False, False)
    assert owner._tradespending[-1].isclosed
    assert owner._tradespending[-1].commission is None and owner._tradespending[-1].pnlcomm is None
    bad = __import__("copy").deepcopy(snapshot)
    del bad["state"]["trades"]["notification"]["economic_status"]
    with pytest.raises(ValueError):
        restore_framework_state(
            bad,
            data_by_ref={"rb": data},
            owner=owner,
            broker=broker,
            commission_for_data=broker.getcommissioninfo,
        )
    bad_internal = __import__("copy").deepcopy(snapshot)
    del bad_internal["state"]["trades"]["live"]["economic_status"]
    with pytest.raises(ValueError):
        restore_framework_state(
            bad_internal,
            data_by_ref={"rb": data},
            owner=owner,
            broker=broker,
            commission_for_data=broker.getcommissioninfo,
        )
    bad_internal = __import__("copy").deepcopy(snapshot)
    bad_internal["state"]["trades"]["live"]["numbers"]["commission"] = None
    with pytest.raises(ValueError):
        restore_framework_state(
            bad_internal,
            data_by_ref={"rb": data},
            owner=owner,
            broker=broker,
            commission_for_data=broker.getcommissioninfo,
        )


def test_user_callbacks_receive_none_for_unknown_economics():
    data, owner, broker = _framework()
    owner._tradehistoryon = False
    order = _order(owner, broker, data, size=3, tradeid=101)
    order.addinfo(execution_commission_unavailable=True, execution_pnl_unavailable=True)
    notification = _fill(owner, order, Position(), 1, 10.0)
    outgoing = owner._tradespending[-1]
    seen = {}
    owner._quicknotify = True
    owner.notify_order = lambda o: seen.update(
        order=(o.executed.comm, o.executed.pnl),
        bit=(
            o.executed.exbits[0].closedcomm,
            o.executed.exbits[0].openedcomm,
            o.executed.exbits[0].comm,
            o.executed.exbits[0].pnl,
        ),
    )
    owner.notify_trade = lambda t: seen.update(trade=(t.commission, t.pnl, t.pnlcomm))
    owner._notify_order_to_observers = lambda order: None
    owner._notify_trade_to_observers = lambda trade: None
    owner._all_analyzers_cache = []
    owner._notify_inner(qorders=[notification], qtrades=[outgoing])
    assert seen == {
        "order": (None, None),
        "bit": (None, None, None, None),
        "trade": (None, None, None),
    }
    assert notification.executed.comm is not None  # internal snapshot stays arithmetic-safe
    assert notification.executed.exbits[0].openedcomm is not None


def test_live_late_fee_callback_exposes_no_unknown_numeric_economics():
    data, owner, broker = _framework()
    owner._tradehistoryon = False
    order = _order(owner, broker, data, size=3, tradeid=101)
    order.addinfo(execution_commission_unavailable=True, execution_pnl_unavailable=True)
    notification = _fill(owner, order, Position(), 1, 10.0)
    internal = owner._trades[data][trade_key_from_order(order)][-1]
    seen = []
    owner.notify_fee_correction = lambda o, t, delta, cur: seen.append(
        (o.executed.comm, t.commission, t.pnlcomm, delta, cur)
    )
    owner._iter_observers_for_notification = lambda: ()
    owner._notify_fee_correction_inner(notification, internal, 2.0, "USDT")
    assert seen == [(None, None, None, 2.0, "USDT")]
    assert internal.commission is not None and internal.pnlcomm is not None


def test_trade_analyzers_report_unknown_instead_of_zero_or_win():
    from backtrader.analyzers.tradeanalyzer import TradeAnalyzer
    from backtrader.analyzers.sqn import SQN

    status = {"version": 1, "commission_available": False, "pnl_available": False}
    opened = SimpleNamespace(justopened=True)
    closed = SimpleNamespace(
        justopened=False,
        status=2,
        Closed=2,
        pnl=None,
        pnlcomm=None,
        ref=123,
        economic_status=status,
    )
    analyzer = TradeAnalyzer()
    analyzer.notify_trade(opened)
    analyzer.notify_trade(closed)
    assert analyzer.get_analysis().pnl is None
    analyzer.stop()
    result = analyzer.get_analysis()
    assert result.total.closed == 1 and result.unknown_closed_trades == 1
    assert result.pnl_status == "PNL_INCOMPLETE" and result.pnl is None
    assert result.won is None and result.lost is None
    assert result.len is None
    sqn = SQN()
    sqn.start()
    sqn.notify_trade(closed)
    sqn.stop()
    assert sqn.get_analysis().sqn is None and sqn.get_analysis().pnl_status == "PNL_INCOMPLETE"


def _unknown_fee_journal_index():
    from backtrader.brokers.btapibroker.strategy_notification_journal import JournalIndexUpdate
    from tests.unit.execution.test_iter77_notification_journal_recovery import encode, order_record

    status = {"version": 1, "commission_available": False, "pnl_available": False}
    record = order_record()
    record["executed"]["comm"] = None
    record["economic_status"] = dict(status)
    order_state = {"v": 1, "order": record, "fee_totals": {"USD": "1"}}
    fill = {"fee": "1", "currency": "USD", "quantity": "1", "price": "100"}
    trade = {
        "v": 2,
        "ref": 1,
        "commission": None,
        "pnl": None,
        "pnlcomm": None,
        "economic_status": dict(status),
    }
    return JournalIndexUpdate(
        orders=(("order-1", encode(order_state)),),
        fills=(("fill-1", "order-1", encode(fill)),),
        links=(("order-1", "trade-1"),),
        trades=(("trade-1", encode(trade)),),
    )


def test_durable_native_fee_correction_keeps_unknown_account_economics_after_reopen(tmp_path):
    import json
    from decimal import Decimal
    from tests.unit.execution.test_iter77_notification_journal_recovery import (
        FakeLedger,
        Strategy,
        direct_broker,
    )

    class CaptureStrategy(Strategy):
        def notify_fee_correction(self, order, trade, delta, currency):
            self.fees.append(
                (order.executed.comm, trade.commission, trade.pnlcomm, delta, currency)
            )

    ledger, strategy = FakeLedger("1"), CaptureStrategy()
    broker = direct_broker(ledger)
    broker.bind_strategy_notification_recovery(strategy, tmp_path, deployment_ref="deployment")
    recovery = broker._strategy_notification_recovery[id(strategy)]
    recovery.journal.update_index(_unknown_fee_journal_index())
    order_key, fill = recovery.durable_fill("fill-1")
    delivery = recovery.book_durable_correction(
        "fill-1", order_key, fill, Decimal("3"), "USD", ledger
    )
    assert len(delivery.entries) == 2 and ledger.fee == Decimal("3")
    state = json.loads(recovery.journal.indexed_order("order-1")[0])
    trade = json.loads(recovery.journal.indexed_order("order-1")[2])
    assert state["fee_totals"] == {"USD": "3"} and state["order"]["executed"]["comm"] is None
    assert trade["commission"] is None and trade["pnlcomm"] is None
    assert trade["economic_status"]["commission_available"] is False
    recovery.deliver_durable(delivery)
    assert strategy.fees == [(None, None, None, 2.0, "USD")]
    broker.close_strategy_notification_recovery()
    restarted, new_strategy = direct_broker(ledger), Strategy()
    restarted.bind_strategy_notification_recovery(
        new_strategy, tmp_path, deployment_ref="deployment"
    )
    restored = restarted._strategy_notification_recovery[id(new_strategy)]
    state = json.loads(restored.journal.indexed_order("order-1")[0])
    trade = json.loads(restored.journal.indexed_order("order-1")[2])
    assert state["order"]["executed"]["comm"] is None and trade["commission"] is None
    assert state["fee_totals"] == {"USD": "3"}
    restarted.close_strategy_notification_recovery()


def test_startup_ledger_fee_replay_keeps_unknown_account_economics(tmp_path):
    import json
    from decimal import Decimal
    from tests.unit.execution.test_iter77_notification_journal_recovery import (
        FakeLedger,
        Strategy,
        direct_broker,
    )

    ledger, strategy = FakeLedger("1"), Strategy()
    broker = direct_broker(ledger)
    broker.bind_strategy_notification_recovery(strategy, tmp_path, deployment_ref="deployment")
    recovery = broker._strategy_notification_recovery[id(strategy)]
    recovery.journal.update_index(_unknown_fee_journal_index())
    recovery.write_ledger_fee_intent("order-1", {"USD": Decimal("3")})
    broker.close_strategy_notification_recovery()
    restarted, new_strategy = direct_broker(ledger), Strategy()
    restarted.bind_strategy_notification_recovery(
        new_strategy, tmp_path, deployment_ref="deployment"
    )
    restored = restarted._strategy_notification_recovery[id(new_strategy)]
    state = json.loads(restored.journal.indexed_order("order-1")[0])
    trade = json.loads(restored.journal.indexed_order("order-1")[2])
    assert state["fee_totals"] == {"USD": "3"} and state["order"]["executed"]["comm"] is None
    assert trade["commission"] is None and trade["pnlcomm"] is None
    assert len(restarted.notifs) == 1
    new_strategy._addnotification(restarted.notifs.popleft())
    assert new_strategy.fees[0][1:] == (2.0, "USD")
    restarted.close_strategy_notification_recovery()


def test_real_order_notification_record_and_replay_keep_fee_unknown():
    from backtrader.brokers.btapibroker._btapi_strategy_events import RecoveredOrder, _order_record

    broker, order = _live_broker()
    fill = {**_managed_fill(broker, order, "f1", fee="2", currency="USDT"), "quantity_unit": "base"}
    broker._apply_trade_update_impl(fill)
    record = _order_record(order, "synthetic-order")
    assert record["executed"]["comm"] is None
    assert record["economic_status"]["commission_available"] is False
    replay = RecoveredOrder(record, "synthetic-event")
    assert replay.executed.comm is None
    assert replay.info["execution_commission_unavailable"] is True


def test_trade_observers_do_not_plot_unknown_pnl_as_zero():
    import math
    import backtrader as bt

    data = object()
    trade = SimpleNamespace(
        data=data,
        isclosed=True,
        pnl=None,
        pnlcomm=None,
        economic_status={"version": 1, "commission_available": False, "pnl_available": False},
    )
    observer = object.__new__(bt.observers.Trades)
    observer._owner = SimpleNamespace(_tradespending=[trade])
    observer.ddatas = [data]
    observer.p = SimpleNamespace(pnlcomm=True)
    observer.lines = SimpleNamespace(pnlplus=[0.0], pnlminus=[0.0])
    observer.next()
    assert math.isnan(observer.lines.pnlplus[0]) and math.isnan(observer.lines.pnlminus[0])
    data_observer = object.__new__(bt.observers.DataTrades)
    data_observer._owner = SimpleNamespace(_tradespending=[trade])
    data_observer.ddatas = [data]
    data_observer.lines = [[0.0]]
    data_observer.next()
    assert math.isnan(data_observer.lines[0][0])


def test_trade_logger_uses_null_and_unknown_for_unavailable_economics():
    from backtrader.observers.trade_logger import TradeLogger

    logger = object.__new__(TradeLogger)
    logger._log_time_str = lambda: "time"
    logger._trade_time_fields = lambda trade, now: (now, now, now)
    logger._get_strategy_name = lambda: "strategy"
    trade = SimpleNamespace(
        data=SimpleNamespace(_name="test"),
        ref=1,
        size=1,
        price=100.0,
        value=100.0,
        pnl=None,
        pnlcomm=None,
        commission=None,
        isclosed=True,
        isopen=False,
        baropen=1,
        barclose=2,
        barlen=1,
        economic_status={"version": 1, "commission_available": False, "pnl_available": False},
    )
    row = logger._format_trade(trade)
    assert row["pnl"] is row["pnlcomm"] is row["commission"] is None
    assert "commission=unknown" in logger._format_trade_text(trade)


def test_gateway_sqlite_order_rebuild_preserves_unknown_commission_and_native_correction(tmp_path):
    import json
    from backtrader.brokers.btapibroker._btapi_gateway_events import (
        GatewayExecutionProjectionStore,
        _order_record,
    )
    from backtrader.brokers.gateway_btapi_broker import GatewayBtApiBroker

    broker, order = _live_broker()
    order.addinfo(client_order_id="client-1", quantity_unit="base")
    fill = {
        **_managed_fill(broker, order, "f1", fee="2", currency="USDT"),
        "quantity_unit": "base",
        "client_order_id": "client-1",
    }
    assert broker._apply_trade_update_impl(fill) == "applied"
    key = next(iter(broker._seen_trade_ids))
    binding_data = {"account": "synthetic", "generation": "test"}
    path = tmp_path / "gateway.sqlite"
    store = GatewayExecutionProjectionStore(path, binding_data)
    record = _order_record(broker, order, "strategy", "client-1")
    store.record_fact(
        "event-1",
        1,
        "applied",
        orders=[("client-1", record)],
        fills=[
            (
                json.dumps(key),
                "client-1",
                {"quantity": "1", "price": "3500", "fee": "2", "currency": "USDT"},
            )
        ],
    )
    store.close()
    store = GatewayExecutionProjectionStore(path, binding_data)
    new_broker = GatewayBtApiBroker()
    new_broker.store = SimpleNamespace(_sdk_mode=True, uses_async_commands=False)
    strategy = SimpleNamespace(datas=[order.data])
    binding = SimpleNamespace(
        strategy=strategy, strategy_ref="strategy", store=store, live={}, _persisted_orders=set()
    )
    assert new_broker._rehydrate_gateway_orders(binding) == 1
    rebuilt = binding.live["client-1"]
    assert rebuilt.executed.size == 1 and rebuilt.executed.comm == 0
    assert rebuilt.info.get("execution_commission_unavailable") is True
    assert rebuilt.info.get("execution_pnl_unavailable") is True
    repeated = {**fill, "bt_order_ref": rebuilt.ref, "fee": "2.5"}
    assert new_broker._apply_trade_update_impl(repeated) == "fee_corrected"
    assert rebuilt.executed.size == 1 and rebuilt.executed.comm == 0
    assert rebuilt.info.get("provider_fee_totals") == {"USDT": "2.5"}
    next_fill = {**repeated, "trade_id": "f2", "fee": "3", "fee_currency": "BNB"}
    assert new_broker._apply_trade_update_impl(next_fill) == "applied"
    assert rebuilt.executed.size == 2 and rebuilt.executed.comm == 0
    assert rebuilt.info.get("execution_commission_unavailable") is True
    assert rebuilt.info.get("provider_fee_totals") == {"USDT": "2.5", "BNB": "3.0"}
    store.close()


def test_callback_cannot_mutate_live_economic_availability():
    data, owner, broker = _framework()
    owner._tradehistoryon = False
    order = _order(owner, broker, data, size=3, tradeid=101)
    order.addinfo(execution_commission_unavailable=True, execution_pnl_unavailable=True)
    notification = _fill(owner, order, Position(), 1, 10.0)
    internal = owner._trades[data][trade_key_from_order(order)][-1]
    outgoing = owner._tradespending[-1]
    assert outgoing.economic_status is not internal.economic_status
    owner._quicknotify = True

    def mutate_order(view):
        view.info["execution_commission_unavailable"] = False
        view.info["execution_pnl_unavailable"] = False

    def mutate_trade(view):
        view.economic_status["commission_available"] = True
        view.economic_status["pnl_available"] = True

    owner.notify_order = mutate_order
    owner.notify_trade = mutate_trade
    owner._notify_order_to_observers = lambda order: None
    owner._notify_trade_to_observers = lambda trade: None
    seen = []
    owner._all_analyzers_cache = [
        SimpleNamespace(
            _notify_order=lambda order: None,
            _notify_trade=lambda trade: seen.append(availability(trade)),
        )
    ]
    owner._notify_inner(qorders=[notification], qtrades=[outgoing])
    assert order.info.get("execution_commission_unavailable") is True
    assert notification.info.get("execution_pnl_unavailable") is True
    assert availability(internal) == (False, False)
    assert availability(outgoing) == (False, False)
    assert seen == [(False, False)]


def test_malformed_trade_status_cannot_be_recast_as_known():
    from backtrader.utils.trade_economics import notification_copy

    trade = SimpleNamespace(commission=0.0, pnl=0.0, pnlcomm=0.0, economic_status=None)
    assert availability(trade) == (False, False)
    visible = notification_copy(trade)
    assert availability(visible) == (False, False)
    assert visible.commission is None and visible.pnl is None and visible.pnlcomm is None
    visible.economic_status["commission_available"] = True
    assert availability(trade) == (False, False)


def test_late_fee_listeners_cannot_modify_each_others_unknown_views():
    data, owner, broker = _framework()
    owner._tradehistoryon = False
    order = _order(owner, broker, data, size=3, tradeid=101)
    order.addinfo(execution_commission_unavailable=True, execution_pnl_unavailable=True)
    notification = _fill(owner, order, Position(), 1, 10.0)
    internal = owner._trades[data][trade_key_from_order(order)][-1]
    seen = []

    def first(order_view, trade_view, delta, currency):
        order_view.info["execution_commission_unavailable"] = False
        order_view.info["execution_pnl_unavailable"] = False
        trade_view.economic_status["commission_available"] = True
        trade_view.economic_status["pnl_available"] = True

    def second(order_view, trade_view, delta, currency):
        seen.append(
            (
                order_view.info.get("execution_commission_unavailable"),
                order_view.info.get("execution_pnl_unavailable"),
                availability(trade_view),
                order_view.executed.comm,
                trade_view.commission,
                trade_view.pnlcomm,
                delta,
                currency,
            )
        )

    owner.notify_fee_correction = first
    owner.analyzers = [SimpleNamespace(notify_fee_correction=second)]
    owner._iter_observers_for_notification = lambda: ()
    owner._notify_fee_correction_inner(notification, internal, 2.0, "USDT")
    assert seen == [(True, True, (False, False), None, None, None, 2.0, "USDT")]
    assert order.info.get("execution_commission_unavailable") is True
    assert availability(internal) == (False, False)
