"""Iteration 78 broker migration regressions. All observations are synthetic."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from backtrader.brokers.btapibroker.base_btapi_broker import BaseBtApiBroker
from backtrader.brokers.btapibroker import _broker_commands
from backtrader.brokers.btapibroker import _execution_parent_projection as parent
from backtrader.brokers.btapibroker import _execution_routing_apply as routing
from backtrader.brokers.btapibroker.service_execution_adapter import _submission_projection


def test_direction_and_reconciliation_callbacks_are_bound():
    assert BaseBtApiBroker._trade_update_is_buy({"side": "buy"}) is True
    assert BaseBtApiBroker._trade_update_is_buy({"side": "sell"}) is False
    assert BaseBtApiBroker._trade_update_is_buy({}, SimpleNamespace(isbuy=lambda: False)) is False
    observation = {
        "local_ref": 7,
        "client_order_id": "client",
        "intent_ref": "intent",
        "data_name": "BTC",
        "order": {
            "order_id": "remote",
            "symbol": "BTC",
            "status": "open",
            "terminal_confirmed": False,
            "side": "buy",
            "quantity": "2",
            "filled_quantity": "0",
            "quantity_unit": "base",
            "price": "100",
        },
    }
    projected = BaseBtApiBroker._neutral_order_update(observation)
    assert projected["bt_order_ref"] == 7
    assert projected["side"] == "buy" and projected["status"] == "accepted"
    assert BaseBtApiBroker._neutral_order_update({**observation, "client_order_id": ""}) is None
    fill = {
        "local_ref": 7,
        "client_order_id": "client",
        "intent_ref": "intent",
        "data_name": "BTC",
        "fill_id": "fill",
        "order_id": "remote",
        "symbol": "BTC",
        "side": "sell",
        "quantity": "1",
        "quantity_unit": "base",
        "price": "100",
    }
    projected_fill = BaseBtApiBroker._neutral_fill_update(fill, 7, "client", "intent", "BTC")
    assert projected_fill["side"] == "sell" and projected_fill["trade_id"] == "fill"
    assert BaseBtApiBroker._neutral_fill_update(fill, 7, "other", "intent", "BTC") is None


def test_batch_cancel_collects_distinct_remote_ids_and_reports_unusable_client_only():
    local = SimpleNamespace(
        ref=12,
        data=SimpleNamespace(_name="BTC"),
        alive=lambda: True,
        info={"external_order_id": "venue-1", "client_order_id": "client-1"},
    )
    remote = [
        {
            "order_id": "venue-1",
            "client_order_id": "client-1",
            "symbol": "BTC",
            "data_name": "BTC",
            "instrument_ref": "instrument-btc",
            "local_ref": 12,
        },
        {
            "order_id": "venue-2",
            "client_order_id": "client-2",
            "symbol": "BTC",
            "data_name": "BTC",
            "instrument_ref": "instrument-btc",
        },
        {
            "order_id": "venue-2",
            "client_order_id": "client-2",
            "symbol": "BTC",
            "data_name": "BTC",
            "instrument_ref": "instrument-btc",
        },
        {"client_order_id": "client-only", "symbol": "BTC"},
        {"symbol": "BTC"},
    ]

    class Broker:
        _remote_order_id = BaseBtApiBroker._remote_order_id
        _remote_external_order_id = BaseBtApiBroker._remote_external_order_id
        _remote_client_order_id = BaseBtApiBroker._remote_client_order_id
        _batch_cancel_candidates = _broker_commands._batch_cancel_candidates
        _order_info_get = staticmethod(lambda order, key: order.info.get(key))
        _position_key = staticmethod(lambda data: data._name)
        _is_market_data_only = lambda self: False
        get_orders_open = lambda self: [local]
        _sync_remote_open_orders = lambda self, **kw: remote
        _order_runtime_details = lambda self, order: {"ref": order.ref}
        _remote_order_details = lambda self, item: dict(item)
        _emit_runtime_event = MagicMock()
        _redact_runtime_value = staticmethod(str)
        cancel = MagicMock()

        def _cancel_remote_open_order(self, item):
            if "order_id" not in item:
                raise ValueError("client id alone does not prove a cancel target")
            self.remote_canceled.append(item["order_id"])

    broker = Broker()
    broker.remote_canceled = []
    assert broker._remote_order_id({"client_order_id": "client-only"}) == "client-only"
    canceled = _broker_commands.batch_cancel(broker)
    assert canceled == [local, remote[1]]
    assert broker.remote_canceled == ["venue-2"]
    broker.cancel.assert_called_once_with(local)
    assert broker._emit_runtime_event.call_args.args[0] == "batch_cancel_failed"


def test_required_binding_fields_and_restore_are_validated_with_optional_keys():
    app = routing.ExecutionRoutingApplication(facts=None)
    valid = {
        "bt_ref": 1,
        "side": "buy",
        "offset": "open",
        "quantity": "1",
        "price": "2",
        "strategy_ref": "s",
    }
    assert app.register(request_id="request", binding=valid) is None
    for field in routing._BINDING_REQUIRED:
        invalid = dict(valid)
        invalid.pop(field)
        assert (
            routing.ExecutionRoutingApplication(facts=None).register(
                request_id="request", binding=invalid
            )
            == "EXECUTION_RECORD_INVALID"
        )
        snapshot = app.snapshot()
        snapshot["records"]["request"]["binding"] = invalid
        with pytest.raises(routing.ExecutionRoutingApplyError, match="EXECUTION_RECORD_INVALID"):
            routing.ExecutionRoutingApplication(facts=None, restore=snapshot)
        with pytest.raises(parent._Refusal):
            parent._parse_binding("request", invalid)


@pytest.mark.parametrize(
    "name,parser,exception",
    [
        ("_CHILD_REQUIRED", lambda v: parent._parse_child(v), parent._FactUnreadable),
        ("_STATUS_REQUIRED", lambda v: parent._parse_status("request", v), parent._FactUnreadable),
        ("_FILL_REQUIRED", lambda v: parent._parse_fill(v), parent._FactUnreadable),
        ("_CANCEL_REQUIRED", lambda v: parent._parse_cancel(v), parent._FactUnreadable),
        ("_COMPLETION_REQUIRED", lambda v: parent._parse_completion(v), parent._FactUnreadable),
    ],
)
def test_all_parent_record_types_reject_every_missing_required_field(name, parser, exception):
    required = getattr(parent, name)
    for missing in required:
        raw = {key: None for key in required if key != missing}
        raw["extra"] = "optional"
        with pytest.raises((exception, parent._Refusal)):
            parser(raw)


def test_cancelled_managed_projection_never_synthesizes_filled_quantity():
    def projection(**values):
        defaults = {
            "state": "CANCELLED",
            "intent_id": "intent",
            "provider_order_id": "provider-1",
            "filled_quantity": None,
            "average_price": None,
            "cumulative_commission": None,
            "cumulative_commission_currency": None,
            "updated_at_ns": 5,
            "is_terminal": True,
            "review_required": False,
        }
        defaults.update(values)
        return _submission_projection(SimpleNamespace(**defaults), data_name="BTC")

    known = projection(
        filled_quantity="2",
        average_price="100",
        cumulative_commission="0.1",
        cumulative_commission_currency="USD",
    )
    assert known["filled"] == "2" and known["avg_price"] == "100"
    assert known["cumulative_commission"] == "0.1" and known["fee_currency"] == "USD"
    assert "filled" not in projection()
    assert projection(filled_quantity=0)["filled"] == "0"


def _broker_and_order(*, dual=False, size=3):
    from backtrader.order import BuyOrder
    from tests.unit.brokers.direct._fakes import make_feed

    broker = BaseBtApiBroker(position_mode="dual_side" if dual else "net")
    broker.store = SimpleNamespace(managed_execution_active=True, uses_async_commands=False)
    feed = make_feed()
    order = BuyOrder(owner=None, data=feed, size=size, price=3500)
    order.submit(broker)
    order.accept(broker)
    order.addcomminfo(broker.getcommissioninfo(feed))
    order.addinfo(managed_intent_id="intent", external_order_id="provider-1")
    if dual:
        order.addinfo(position_side="long", offset="open")
    broker.orders[order.ref] = order
    return broker, order


def test_real_dual_side_fill_chain_deduplicates_and_rejects_wrong_direction():
    broker, order = _broker_and_order(dual=True)
    fill = {
        "kind": "trade",
        "bt_order_ref": order.ref,
        "data_name": broker._position_key(order.data),
        "trade_id": "fill-1",
        "side": "buy",
        "quantity": "1",
        "price": "3500",
    }
    assert broker._apply_trade_update_impl(fill) == "applied"
    assert broker.long_positions[broker._position_key(order.data)].size == 1
    assert order.executed.size == 1
    broker._apply_trade_update_impl(fill)
    assert order.executed.size == 1
    wrong = {**fill, "trade_id": "fill-2", "side": "sell"}
    assert broker._apply_trade_update_impl(wrong) != "applied"
    assert broker.long_positions[broker._position_key(order.data)].size == 1


def test_two_nonempty_reconciliation_snapshots_project_fill_and_fence():
    broker, order = _broker_and_order()
    name = broker._position_key(order.data)
    broker._position_quantity_units[name] = "base"
    broker._order_execution_contracts[order.ref] = {"quantity_unit": "base"}
    record = {
        "order_id": "venue-order",
        "symbol": name,
        "instrument_ref": "instrument",
        "status": "partially_filled",
        "terminal_confirmed": False,
        "side": "buy",
        "quantity": "3",
        "filled_quantity": "1",
        "quantity_unit": "base",
        "price": "3500",
    }
    binding = {
        "local_ref": order.ref,
        "client_order_id": "client",
        "intent_ref": "intent",
        "data_name": name,
    }
    fill = {
        **binding,
        "order_id": "venue-order",
        "instrument_ref": "instrument",
        "symbol": name,
        "fill_id": "fill-1",
        "side": "buy",
        "quantity": "1",
        "quantity_unit": "base",
        "price": "3500",
    }
    snapshot = {
        "complete": True,
        "safe_to_resume": True,
        "consistency_digest": "digest",
        "snapshot_id": "snapshot-1",
        "orders": [{**binding, "order": record}],
        "fills": [fill],
        "positions": [
            {
                "data_name": name,
                "instrument_ref": "instrument",
                "position_side": "net",
                "quantity": "1",
                "quantity_unit": "base",
                "average_price": "3500",
            }
        ],
    }
    broker._begin_execution_reconciliation("test")
    first = broker.record_reconciliation(snapshot)
    assert first["required"] and first["consecutive_complete_rounds"] == 1
    second = broker.record_reconciliation({**snapshot, "snapshot_id": "snapshot-2"})
    assert second["complete"] is True
    assert order.executed.size == 1 and broker.positions[name].size == 1
    assert order.status == order.Partial

    broker, order = _broker_and_order()
    mismatch = {**snapshot, "snapshot_id": "snapshot-3"}
    mismatch["orders"] = [
        {**binding, "local_ref": order.ref, "data_name": "wrong", "order": record}
    ]
    broker._begin_execution_reconciliation("test")
    broker.record_reconciliation(mismatch)
    result = broker.record_reconciliation({**mismatch, "snapshot_id": "snapshot-4"})
    assert result["required"] and result["reason"] == "order_feed_binding_mismatch"
    assert order.executed.size == 0


@pytest.mark.parametrize(
    "leg,offset,is_buy,initial,expected",
    [
        ("long", "open", True, 0, 1),
        ("short", "open", False, 0, 1),
        ("long", "close", False, 2, 1),
        ("short", "close", True, 2, 1),
    ],
)
def test_dual_side_open_and_close_use_real_trade_update(leg, offset, is_buy, initial, expected):
    from backtrader.order import BuyOrder, SellOrder
    from tests.unit.brokers.direct._fakes import make_feed

    broker = BaseBtApiBroker(position_mode="dual_side")
    broker.store = SimpleNamespace(managed_execution_active=True, uses_async_commands=False)
    data = make_feed()
    name = broker._position_key(data)
    position = (broker.long_positions if leg == "long" else broker.short_positions)[name]
    if initial:
        position.update(initial, 3500)
    order = (BuyOrder if is_buy else SellOrder)(owner=None, data=data, size=2, price=3500)
    order.submit(broker)
    order.accept(broker)
    order.addcomminfo(broker.getcommissioninfo(data))
    order.addinfo(position_side=leg, offset=offset)
    broker.orders[order.ref] = order
    update = {
        "kind": "trade",
        "bt_order_ref": order.ref,
        "data_name": name,
        "trade_id": "fill-1",
        "side": "buy" if is_buy else "sell",
        "quantity": "1",
        "price": "3500",
    }
    assert broker._apply_trade_update_impl(update) == "applied"
    assert position.size == expected and abs(order.executed.size) == 1
    assert broker.notifs[-1].ref == order.ref


def _managed_cancel(
    *,
    filled="2",
    price="3500",
    fee="0.2",
    currency="USD",
    intent="intent",
    revision=5,
    provider="provider-1",
):
    view = SimpleNamespace(
        state="CANCELLED",
        intent_id=intent,
        provider_order_id=provider,
        filled_quantity=filled,
        average_price=price,
        cumulative_commission=fee,
        cumulative_commission_currency=currency,
        updated_at_ns=revision,
        is_terminal=True,
        review_required=False,
    )
    return _submission_projection(view, data_name=None)


def _managed_fill(broker, order, trade_id, *, price="3500", fee="0.1", currency="USD"):
    return {
        "kind": "trade",
        "bt_order_ref": order.ref,
        "data_name": broker._position_key(order.data),
        "trade_id": trade_id,
        "side": "buy",
        "quantity": "1",
        "price": price,
        "fee": fee,
        "fee_currency": currency,
        "fee_unit": "currency",
    }


def test_managed_cancel_waits_for_correlated_fills_before_closing():
    broker, order = _broker_and_order()
    projection = _managed_cancel()
    assert broker._apply_managed_record(order, projection)
    assert order.alive() and order.executed.size == 0
    assert order.info.get("remote_terminal_filled") == "2"
    assert order.info.get("managed_terminal_target")["revision"] == 5
    # A repeat of the durable read has no execution side effects.
    broker._apply_managed_record(order, projection)
    assert order.executed.size == 0 and broker.positions[broker._position_key(order.data)].size == 0
    first = _managed_fill(broker, order, "f1")
    second = _managed_fill(broker, order, "f2")
    assert broker._apply_trade_update_impl(first) == "applied"
    assert order.status == order.Partial and order.executed.size == 1
    assert broker._apply_trade_update_impl(first) == "ignored"
    assert broker._apply_trade_update_impl(second) == "applied"
    assert order.status == order.Canceled and order.executed.size == 2
    assert broker.positions[broker._position_key(order.data)].size == 2
    assert order.executed.comm == pytest.approx(0.2)
    assert broker._apply_trade_update_impl(second) == "ignored"
    assert order.executed.size == 2


def test_managed_cancel_after_one_previously_projected_fill_only_applies_the_remaining_fill():
    broker, order = _broker_and_order()
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f1"))
    broker._apply_managed_record(order, _managed_cancel())
    assert order.alive() and order.executed.size == 1
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f2"))
    assert order.status == order.Canceled and order.executed.size == 2


@pytest.mark.parametrize(
    "overrides",
    [
        {"price": None},
        {"intent": None},
        {"revision": None},
        {"provider": None},
        {"provider": "wrong-provider"},
    ],
)
def test_managed_cancel_missing_economics_or_identity_stays_unknown(overrides):
    broker, order = _broker_and_order()
    broker._apply_managed_record(order, _managed_cancel(**overrides))
    assert order.alive() and order.info.get("execution_unknown") is True
    assert order.executed.size == 0
    assert order.info.get("error_code") == "managed_terminal_evidence_incomplete"


def test_managed_cancel_rejects_missing_correlated_fee_and_zero_fill_cancels():
    broker, order = _broker_and_order()
    broker._apply_managed_record(order, _managed_cancel())
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f1", fee=None))
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f2"))
    assert order.alive() and order.executed.size == 2
    assert order.info.get("execution_unknown") is True
    assert order.info.get("error_code") == "managed_terminal_fill_evidence_incomplete"
    broker, order = _broker_and_order()
    broker._apply_managed_record(
        order, _managed_cancel(filled="0", price=None, fee=None, currency=None)
    )
    assert order.status == order.Canceled and order.executed.size == 0


def test_terminal_target_can_be_rebuilt_by_rereading_after_restart_without_dispatch():
    broker, order = _broker_and_order()
    projection = _managed_cancel()
    broker._apply_managed_record(order, projection)
    assert order.executed.size == 0
    restarted, restored = _broker_and_order()
    restarted.store.make_order = MagicMock(side_effect=AssertionError("must not dispatch"))
    restarted._apply_managed_record(restored, projection)
    assert restored.executed.size == 0 and restored.alive()
    restarted.store.make_order.assert_not_called()
    restarted._apply_trade_update_impl(_managed_fill(restarted, restored, "f1"))
    restarted._apply_trade_update_impl(_managed_fill(restarted, restored, "f2"))
    assert restored.status == restored.Canceled and restored.executed.size == 2
    restarted.store.make_order.assert_not_called()


def test_managed_progress_snapshot_never_synthesizes_fills_before_terminal_cancel():
    broker, order = _broker_and_order()
    view = SimpleNamespace(
        state="PARTIALLY_FILLED",
        intent_id="intent",
        filled_quantity="1",
        average_price="3500",
        cumulative_commission="0.1",
        updated_at_ns=2,
        is_terminal=False,
    )
    broker._apply_managed_record(order, _submission_projection(view, data_name=None))
    assert order.executed.size == 0
    broker._apply_managed_record(order, _managed_cancel())
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f1"))
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f2"))
    assert order.status == order.Canceled and order.executed.size == 2


def test_completed_snapshot_without_price_or_terminal_confirmation_is_unknown():
    broker, order = _broker_and_order()
    view = SimpleNamespace(
        state="FILLED",
        intent_id="intent",
        provider_order_id="provider-1",
        filled_quantity="3",
        average_price=None,
        cumulative_commission="0.3",
        cumulative_commission_currency="USD",
        updated_at_ns=2,
        is_terminal=True,
        review_required=False,
    )
    broker._apply_managed_record(order, _submission_projection(view, data_name=None))
    assert order.alive() and order.info.get("execution_unknown") is True
    assert order.executed.size == 0
    broker, order = _broker_and_order()
    view.state, view.filled_quantity, view.average_price, view.is_terminal = (
        "CANCELLED",
        "0",
        None,
        False,
    )
    broker._apply_managed_record(order, _submission_projection(view, data_name=None))
    assert order.alive() and order.info.get("execution_unknown") is True


@pytest.mark.parametrize(
    "change",
    [
        {"price": "3600"},
        {"fee": "0.2"},
        {"currency": "EUR"},
    ],
)
def test_full_fill_quantity_with_economic_mismatch_remains_unknown(change):
    broker, order = _broker_and_order()
    broker._apply_managed_record(order, _managed_cancel())
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f1"))
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f2", **change))
    assert order.alive() and order.executed.size == 2
    assert order.info.get("execution_unknown") is True
    assert order.info.get("error_code") == "managed_terminal_fill_evidence_incomplete"


def test_unidentified_late_fill_is_not_projected():
    broker, order = _broker_and_order()
    broker._apply_managed_record(order, _managed_cancel())
    unknown_fill = _managed_fill(broker, order, "unused")
    unknown_fill.pop("trade_id")
    assert broker._apply_trade_update_impl(unknown_fill) == "mismatch"
    assert order.executed.size == 0 and order.alive()
    assert order.info.get("error_code") == "trade_id_unavailable"


def _actual_sdk_cancel_view():
    from decimal import Decimal
    from bt_api_py.service_execution import OrderRecordView

    return OrderRecordView(
        intent_id="intent",
        scope_key="scope",
        state="CANCELLED",
        provider_order_id="provider-1",
        filled_quantity=Decimal("2"),
        average_price=Decimal("3500"),
        cumulative_commission=Decimal("0.2"),
        permit_reference=None,
        dispatch_attempts=1,
        unknown_reason=None,
        review_required=False,
        is_terminal=True,
        created_at_ns=1,
        updated_at_ns=5,
    )


def test_actual_sdk_terminal_view_uses_explicit_individual_fees_without_guessing_currency():
    broker, order = _broker_and_order()
    view = _actual_sdk_cancel_view()
    assert not hasattr(view, "cumulative_commission_currency")
    projection = _submission_projection(view, data_name=None)
    assert "fee_currency" not in projection
    broker._apply_managed_record(order, projection)
    assert order.alive() and order.executed.size == 0
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f1", fee="0.1"))
    # The bare cumulative 0.2 is not treated as USD or compared to 0.4 USD.
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f2", fee="0.3"))
    assert order.status == order.Canceled and order.executed.size == 2
    assert broker.positions[broker._position_key(order.data)].size == 2
    assert order.executed.comm == pytest.approx(0.4)


@pytest.mark.parametrize("fee,currency", [(None, "USD"), ("0.1", None)])
def test_actual_sdk_terminal_view_remains_unknown_without_each_fill_fee(fee, currency):
    broker, order = _broker_and_order()
    broker._apply_managed_record(
        order, _submission_projection(_actual_sdk_cancel_view(), data_name=None)
    )
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f1", fee=fee, currency=currency))
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f2"))
    assert order.alive() and order.executed.size == 2
    assert order.info.get("execution_unknown") is True


def test_managed_filled_snapshot_waits_for_individual_fill_coverage():
    broker, order = _broker_and_order()
    view = SimpleNamespace(
        state="FILLED",
        intent_id="intent",
        provider_order_id="provider-1",
        filled_quantity="3",
        average_price="3500",
        cumulative_commission="0.3",
        cumulative_commission_currency="USD",
        updated_at_ns=9,
        is_terminal=True,
        review_required=False,
    )
    broker._apply_managed_record(order, _submission_projection(view, data_name=None))
    assert order.alive() and order.executed.size == 0
    for trade_id in ("f1", "f2", "f3"):
        broker._apply_trade_update_impl(_managed_fill(broker, order, trade_id))
    assert order.status == order.Completed and order.executed.size == 3
    assert broker.positions[broker._position_key(order.data)].size == 3


def test_conflicting_or_older_terminal_revision_cannot_replace_target():
    broker, order = _broker_and_order()
    broker._apply_managed_record(order, _managed_cancel())
    broker._apply_managed_record(order, _managed_cancel(filled="1", revision=4))
    assert order.info.get("managed_terminal_target")["filled"] == "2"
    broker._apply_managed_record(order, _managed_cancel(filled="1", revision=5))
    assert order.info.get("managed_terminal_target")["filled"] == "2"
    assert order.info.get("execution_unknown") is True
    assert order.info.get("error_code") == "managed_terminal_revision_conflict"
    assert order.executed.size == 0


def test_missing_or_evicted_individual_fill_index_does_not_accept_executed_size_as_proof():
    broker, order = _broker_and_order()
    broker._apply_managed_record(
        order, _submission_projection(_actual_sdk_cancel_view(), data_name=None)
    )
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f1"))
    broker.__dict__["_applied_fill_fees"].clear()
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f2"))
    assert order.alive() and order.executed.size == 2
    assert order.info.get("execution_unknown") is True
    assert broker.positions[broker._position_key(order.data)].size == 2


def test_different_fill_fee_currencies_keep_terminal_and_pnl_incomplete():
    broker, order = _broker_and_order()
    broker._apply_managed_record(
        order, _submission_projection(_actual_sdk_cancel_view(), data_name=None)
    )
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f1", currency="USD"))
    broker._apply_trade_update_impl(_managed_fill(broker, order, "f2", currency="EUR"))
    assert order.alive() and order.executed.size == 2
    assert order.info.get("execution_unknown") is True
    assert order.info.get("pnl_status") == "PNL_INCOMPLETE"
    assert order.info.get("provider_fee_totals") == {"USD": "0.1", "EUR": "0.1"}


def test_actual_sdk_terminal_requiring_review_does_not_close():
    from dataclasses import replace

    broker, order = _broker_and_order()
    view = replace(_actual_sdk_cancel_view(), review_required=True)
    broker._apply_managed_record(order, _submission_projection(view, data_name=None))
    assert order.alive() and order.info.get("execution_unknown") is True
    assert order.executed.size == 0


def test_batch_cancel_deduplication_requires_bound_scope_and_consistent_identity():
    local = SimpleNamespace(
        ref=12,
        data=SimpleNamespace(_name="route-a:BTC"),
        info={"external_order_id": "shared", "client_order_id": "local-client"},
    )
    matching_local = {
        "local_ref": 12,
        "bt_order_ref": 12,
        "data_name": "route-a:BTC",
        "instrument_ref": "btc-ref",
        "symbol": "BTC",
        "order_id": "shared",
        "client_order_id": "local-client",
    }
    first = {
        "data_name": "route-a:BTC",
        "instrument_ref": "btc-ref",
        "symbol": "BTC",
        "order_id": "remote",
        "client_order_id": "remote-client",
    }
    different_instrument = {**first, "instrument_ref": "eth-ref", "symbol": "ETH"}
    different_route = {**first, "data_name": "route-b:BTC"}
    missing_scope = {"symbol": "BTC", "order_id": "remote", "client_order_id": "remote-client"}
    wrong_local_feed = {**matching_local, "data_name": "route-b:BTC"}
    conflicting_client = {**matching_local, "client_order_id": "different-client"}
    rows = [
        matching_local,
        first,
        dict(first),
        different_instrument,
        different_route,
        missing_scope,
        dict(missing_scope),
        wrong_local_feed,
        conflicting_client,
    ]

    class Broker:
        _remote_external_order_id = BaseBtApiBroker._remote_external_order_id
        _remote_client_order_id = BaseBtApiBroker._remote_client_order_id
        _order_info_get = staticmethod(lambda order, key: order.info.get(key))
        _position_key = staticmethod(lambda data: data._name)
        get_orders_open = lambda self: [local]
        _sync_remote_open_orders = lambda self, **kwargs: rows

    candidates = _broker_commands._batch_cancel_candidates(Broker())
    assert candidates == [
        ("local", local),
        ("remote", first),
        ("remote", different_instrument),
        ("remote", different_route),
        ("remote", missing_scope),
        ("remote", rows[6]),
        ("remote", wrong_local_feed),
        ("remote", conflicting_client),
    ]


@pytest.mark.parametrize(
    "first,second,conflict",
    [
        (
            {"order_id": "A"},
            {"order_id": "A", "client_order_id": "B"},
            {"order_id": "A", "client_order_id": "C"},
        ),
        (
            {"client_order_id": "B"},
            {"order_id": "A", "client_order_id": "B"},
            {"order_id": "C", "client_order_id": "B"},
        ),
    ],
)
def test_batch_cancel_remembers_identity_completed_by_duplicate(first, second, conflict):
    scope = {"data_name": "route-a:BTC", "instrument_ref": "btc-ref", "symbol": "BTC"}
    rows = [{**scope, **first}, {**scope, **second}, {**scope, **conflict}]

    class Broker:
        _remote_external_order_id = BaseBtApiBroker._remote_external_order_id
        _remote_client_order_id = BaseBtApiBroker._remote_client_order_id
        get_orders_open = lambda self: []
        _sync_remote_open_orders = lambda self, **kwargs: rows

    assert _broker_commands._batch_cancel_candidates(Broker()) == [
        ("remote", rows[0]),
        ("remote", rows[2]),
    ]
    # Missing scope never permits the same inference, even for identical IDs.
    rows[:] = [{**first}, {**second}, {**conflict}]
    assert _broker_commands._batch_cancel_candidates(Broker()) == [
        ("remote", rows[0]),
        ("remote", rows[1]),
        ("remote", rows[2]),
    ]
