"""Regression tests for iteration 78 tick matching correctness."""

import csv
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from backtrader.brokers.matching import QueueExchangeModel, SimpleExchangeModel
from backtrader.brokers.matching.binance_bbo import convert_binance_bbo_zip_pair
from backtrader.brokers.mixbroker import MixBroker
from backtrader.brokers.tickbroker import TickBroker
from backtrader.events import BarEvent, OrderBookSnapshot, TickEvent
from backtrader.order import Order

DATA = SimpleNamespace(_name="S", name="S", symbol="S")


def book(t, bids=((99, 5),), asks=((101, 5),)):
    return OrderBookSnapshot(timestamp=t, symbol="S", bids=list(bids), asks=list(asks))


def tick(t, price=100, volume=1):
    return TickEvent(timestamp=t, symbol="S", price=price, volume=volume)


@pytest.mark.parametrize("model", [None, SimpleExchangeModel, QueueExchangeModel])
@pytest.mark.parametrize("side", ["buy", "sell"])
def test_same_book_depth_is_shared_in_order(model, side):
    broker = TickBroker(cash=10000, exchange_model=model() if model else None)
    submit = getattr(broker, side)
    orders = [
        submit(None, DATA, size=2, price=101 if side == "buy" else 99, exectype=Order.Limit)
        for _ in range(2)
    ]
    event = book(1, bids=((100, 1), (99, 2)), asks=((100, 1), (101, 2)))
    original = (list(event.bids), list(event.asks))
    broker.process_orderbook(event)
    assert [abs(o.executed.size) for o in orders] == [2, 1]
    assert (event.bids, event.asks) == original


def test_queue_preserves_position_and_fractional_trade_volume():
    broker = TickBroker(cash=10000, exchange_model=QueueExchangeModel())
    order = broker.buy(None, DATA, size=2, price=100, exectype=Order.Limit)
    broker.process_orderbook(book(1, bids=((100, 10),), asks=((101, 5),)))
    broker.process_tick(tick(2, volume=6))
    broker.process_orderbook(book(3, bids=((100, 4),), asks=((101, 5),)))
    broker.process_orderbook(book(4, bids=((100, 10),), asks=((101, 5),)))
    assert order._queue_ahead == 4
    broker.process_tick(tick(5, volume=4.6))
    assert order.executed.size == 0
    broker.process_tick(tick(6, volume=0.4))
    assert order.executed.size == 1


def test_maker_fractional_volume_not_duplicated_between_orders():
    broker = TickBroker(cash=10000, exchange_model=QueueExchangeModel())
    orders = [broker.buy(None, DATA, size=1, price=100, exectype=Order.Limit) for _ in range(2)]
    broker.process_orderbook(book(1))
    broker.process_tick(tick(2, volume=0.6))
    broker.process_tick(tick(3, volume=0.4))
    assert [o.executed.size for o in orders] == [1, 0]
    broker.process_tick(tick(4, volume=1))
    assert [o.executed.size for o in orders] == [1, 1]


@pytest.mark.parametrize("model", [None, SimpleExchangeModel, QueueExchangeModel])
@pytest.mark.parametrize("side", ["buy", "sell"])
@pytest.mark.parametrize("qty,expected", [(1, 0), (2, 2)])
def test_fok_all_or_none_for_each_book_model(model, side, qty, expected):
    broker = TickBroker(cash=10000, exchange_model=model() if model else None)
    price = 101 if side == "buy" else 99
    order = getattr(broker, side)(
        None, DATA, size=2, price=price, exectype=Order.Limit, time_in_force="FOK"
    )
    broker.process_orderbook(book(1, bids=((100, qty),), asks=((100, qty),)))
    assert abs(order.executed.size) == expected
    assert order.status == (Order.Completed if expected else Order.Rejected)


def test_fok_tick_and_cash_preflight():
    broker = TickBroker(cash=100)
    first = broker.buy(None, DATA, size=2, price=100, exectype=Order.Limit, time_in_force="FOK")
    broker.process_tick(tick(1, volume=2))
    assert first.status == Order.Rejected
    assert first.executed.size == 0
    assert broker.getcash() == 100
    broker = TickBroker(cash=1000)
    orders = [
        broker.buy(None, DATA, size=1, price=100, exectype=Order.Limit, time_in_force="FOK")
        for _ in range(2)
    ]
    broker.process_tick(tick(1, volume=1))
    assert [o.executed.size for o in orders] == [1, 0]
    assert orders[1].status == Order.Rejected


@pytest.mark.parametrize("mode", ["net", "dual_side"])
def test_failed_open_does_not_debit_cash(mode):
    broker = TickBroker(cash=100, position_mode=mode)
    broker.setcommission(commission=0.01)
    options = {} if mode == "net" else {"position_side": "long", "offset": "open"}
    order = broker.buy(None, DATA, size=2, exectype=Order.Market, **options)
    broker.process_tick(tick(1, volume=2))
    assert order.status == Order.Margin
    assert broker.getcash() == 100
    assert broker.getposition(DATA).size == 0


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_stoplimit_triggers_then_waits_for_price(side):
    broker = TickBroker(cash=10000)
    order = getattr(broker, side)(
        None,
        DATA,
        size=2,
        price=101 if side == "buy" else 99,
        plimit=102 if side == "buy" else 98,
        exectype=Order.StopLimit,
    )
    first = book(1, bids=((97, 5),), asks=((103, 5),))
    broker.process_orderbook(first)
    assert order._stop_triggered and order.executed.size == 0
    broker.process_orderbook(book(2, bids=((98, 1),), asks=((102, 1),)))
    assert abs(order.executed.size) == 1
    broker.process_tick(tick(3, price=100, volume=2))
    assert abs(order.executed.size) == 2


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_impact_price_respects_limit(side):
    class Impact:
        def calculate_impact(self, price, size):
            return 2

    broker = TickBroker(cash=10000, enable_impact=True, impact_model=Impact())
    order = getattr(broker, side)(
        None, DATA, size=1, price=101 if side == "buy" else 99, exectype=Order.Limit
    )
    broker.process_orderbook(book(1, bids=((100, 1),), asks=((100, 1),)))
    assert order.executed.size == 0


def test_sma_configured_default_and_other_periods():
    broker = MixBroker(default_sma_period=3, max_bar_history=30)
    context = broker.get_context()
    for n in range(1, 21):
        broker.process_bar(
            BarEvent(timestamp=n, symbol="S", open=n, high=n, low=n, close=n, volume=1)
        )
    assert context.get_sma("S", 3) == 19
    assert context.get_sma("S", 20) == 10.5
    assert context.get_sma("S", 21) is None


def test_binance_converter_does_not_use_future_book(tmp_path):
    book_zip = tmp_path / "BTCUSDT-bookTicker-2024-01-01.zip"
    trade_zip = tmp_path / "BTCUSDT-trades-2024-01-01.zip"
    with ZipFile(book_zip, "w") as z:
        z.writestr(
            "data.csv",
            "transaction_time,event_time,best_bid_price,best_bid_qty,best_ask_price,best_ask_qty\n2000,2000,200,3,201,4\n",
        )
    with ZipFile(trade_zip, "w") as z:
        z.writestr(
            "data.csv", "id,price,qty,time,is_buyer_maker\n1,100,1,1000,false\n2,200,1,2000,false\n"
        )
    result = convert_binance_bbo_zip_pair(
        book_zip, trade_zip, tmp_path / "output", latency_policy="simulation_zero_before_first"
    )
    with result.backtrader_ticks_path.open() as stream:
        rows = list(csv.DictReader(stream))
    assert rows[0]["bid_price"] == rows[0]["ask_price"] == ""
    assert rows[1]["bid_price"] == "200" and rows[1]["ask_price"] == "201"


def test_reversal_with_insufficient_open_keeps_close_cash_and_projection():
    broker = TickBroker(cash=100)
    broker.sell(None, DATA, size=1, exectype=Order.Market)
    broker.process_tick(tick(1, volume=5))
    assert broker.getcash() == 200 and broker.getposition(DATA).size == -1
    order = broker.buy(None, DATA, size=3, exectype=Order.Market)
    broker.process_tick(tick(2, volume=5))
    assert order.status == Order.Margin
    assert order.executed.size == 1
    assert order.executed.psize == 0
    assert broker.getposition(DATA).size == 0
    assert broker.getcash() == 100


def test_fok_cannot_partially_close_when_reversal_open_lacks_cash():
    broker = TickBroker(cash=100)
    broker.sell(None, DATA, size=1, exectype=Order.Market)
    broker.process_tick(tick(1, volume=5))
    order = broker.buy(None, DATA, size=3, exectype=Order.Market, time_in_force="FOK")
    broker.process_tick(tick(2, volume=5))
    assert order.status == Order.Rejected
    assert order.executed.size == 0
    assert broker.getposition(DATA).size == -1
    assert broker.getcash() == 200


def test_quote_disappearance_does_not_fabricate_maker_fills():
    broker = TickBroker(cash=10000, exchange_model=QueueExchangeModel())
    orders = [broker.buy(None, DATA, size=1, price=100, exectype=Order.Limit) for _ in range(2)]
    broker.process_orderbook(book(1, bids=((100, 1),), asks=((101, 5),)))
    broker.process_tick(tick(2, volume=1))  # consumes the one displayed order ahead
    broker.process_orderbook(book(3, bids=((99, 5),), asks=((101, 5),)))
    broker.process_orderbook(book(4, bids=((99, 5),), asks=((101, 5),)))
    assert [o.executed.size for o in orders] == [0, 0]


def test_precomputed_bars_require_end_of_bucket_contract(tmp_path):
    import numpy as np
    from backtrader.brokers.matching.binance_bbo_compare import _load_precompute_data

    path = tmp_path / "precomputed.npz"
    data = np.array([(1.0, 100.0)], dtype=[("timestamp", "f8"), ("close", "f8")])
    np.savez_compressed(path, data=data)
    with pytest.raises(ValueError, match="regenerate"):
        _load_precompute_data(path)
    np.savez_compressed(path, data=data, availability_contract="bucket_start")
    with pytest.raises(ValueError, match="regenerate"):
        _load_precompute_data(path)
    np.savez_compressed(path, data=data, availability_contract="bucket_end_v1")
    np.testing.assert_array_equal(_load_precompute_data(path), data)


def test_queue_does_not_round_near_lot_up():
    from backtrader.brokers.matching.queue import ProbQueueModel

    model = ProbQueueModel(lot_size=1)
    order = SimpleNamespace(size=1, _queue_ahead=0)
    assert model.update_on_trade(order, SimpleNamespace(volume=0.9999999999999)) == 0
    assert model.update_on_trade(order, SimpleNamespace(volume=0.0000000000001)) == 1


@pytest.mark.parametrize("model", [None, SimpleExchangeModel, QueueExchangeModel])
def test_shared_book_fok_and_ioc_consume_only_available_volume(model):
    broker = TickBroker(cash=10000, exchange_model=model() if model else None)
    first = broker.buy(None, DATA, size=1, price=101, exectype=Order.Limit)
    fok = broker.buy(None, DATA, size=2, price=101, exectype=Order.Limit, time_in_force="FOK")
    ioc = broker.buy(None, DATA, size=2, price=101, exectype=Order.Limit, time_in_force="IOC")
    broker.process_orderbook(book(1, asks=((100, 2),)))
    assert first.executed.size == 1
    assert fok.status == Order.Rejected and fok.executed.size == 0
    assert ioc.status == Order.Canceled and ioc.executed.size == 1


@pytest.mark.parametrize("mode", ["net", "dual_side"])
def test_failed_futures_open_does_not_debit_margin(mode):
    broker = TickBroker(cash=100, position_mode=mode)
    broker.setcommission(commission=1, margin=100, mult=10)
    options = {} if mode == "net" else {"position_side": "long", "offset": "open"}
    order = broker.buy(None, DATA, size=2, exectype=Order.Market, **options)
    broker.process_tick(tick(1, volume=2))
    assert order.status == Order.Margin
    assert broker.getcash() == 100 and broker.getposition(DATA).size == 0


@pytest.mark.parametrize("model", [None, SimpleExchangeModel, QueueExchangeModel])
def test_matching_core_shares_depth_and_preserves_fills_before_fok_rejection(model):
    from backtrader.brokers.matching import MatchingCore

    broker = TickBroker(cash=10000)
    first = broker.buy(None, DATA, size=1, price=101, exectype=Order.Limit)
    fok = broker.buy(None, DATA, size=2, price=101, exectype=Order.Limit, time_in_force="FOK")
    core = MatchingCore(exchange_model=model() if model else None)
    core.submit_order(first)
    core.submit_order(fok)
    result = core.on_orderbook(book(1, asks=((100, 2),)))
    assert result.action == "REJECT"
    assert result.reject_reason == "FOK_INSUFFICIENT"
    assert len(result.fills) == 1 and result.fills[0].order is first
    assert result.fills[0].fill_size == 1


def test_matching_core_tick_fok_respects_remaining_trade_volume():
    from backtrader.brokers.matching import MatchingCore

    broker = TickBroker(cash=10000)
    first = broker.buy(None, DATA, size=1, price=100, exectype=Order.Limit)
    fok = broker.buy(None, DATA, size=1, price=100, exectype=Order.Limit, time_in_force="FOK")
    core = MatchingCore()
    core.submit_order(first)
    core.submit_order(fok)
    result = core.on_tick(tick(1, price=100, volume=1))
    assert result.action == "REJECT" and result.reject_reason == "FOK_INSUFFICIENT"
    assert len(result.fills) == 1 and result.fills[0].order is first


def test_fok_does_not_accept_volume_slightly_below_size():
    broker = TickBroker(cash=1000)
    order = broker.buy(None, DATA, size=1, price=101, exectype=Order.Limit, time_in_force="FOK")
    broker.process_orderbook(book(1, asks=((100, 0.9999999999999),)))
    assert order.status == Order.Rejected and order.executed.size == 0


@pytest.mark.parametrize("model", [None, SimpleExchangeModel, QueueExchangeModel])
def test_tickbroker_gtc_and_ioc_share_trade_volume(model):
    broker = TickBroker(cash=10000, exchange_model=model() if model else None)
    first = broker.buy(None, DATA, size=1, price=100, exectype=Order.Limit)
    second = broker.buy(None, DATA, size=1, price=100, exectype=Order.Limit, time_in_force="IOC")
    broker.process_tick(tick(1, price=100, volume=1.5))
    assert first.executed.size == 1
    assert second.executed.size == 0.5 and second.status == Order.Canceled


def test_tick_fractional_maker_reservation_is_not_reused_by_taker():
    broker = TickBroker(cash=10000, exchange_model=QueueExchangeModel())
    maker = broker.buy(None, DATA, size=1, price=100, exectype=Order.Limit)
    broker.process_orderbook(book(1))
    taker = broker.buy(None, DATA, size=1, exectype=Order.Market)
    broker.process_tick(tick(2, volume=0.6))
    assert maker.executed.size == taker.executed.size == 0
    broker.process_tick(tick(3, volume=0.4))
    assert maker.executed.size == 1 and taker.executed.size == 0
    broker.process_tick(tick(4, volume=1))
    assert taker.executed.size == 1


@pytest.mark.parametrize("model", [None, SimpleExchangeModel, QueueExchangeModel])
def test_matching_core_batch_identifies_each_rejection_and_keeps_later_fills(model):
    broker = TickBroker(cash=10000, exchange_model=model() if model else None)
    first = broker.buy(None, DATA, size=1, price=101, exectype=Order.Limit)
    rejected = broker.buy(None, DATA, size=2, price=101, exectype=Order.Limit, time_in_force="FOK")
    last = broker.buy(None, DATA, size=1, price=101, exectype=Order.Limit)
    event = book(1, asks=((100, 2),))
    result = broker._matching_core.on_orderbook(event)
    assert result.action == "REJECT"
    assert [(item.order, item.reason) for item in result.rejections] == [
        (rejected, "FOK_INSUFFICIENT")
    ]
    assert [item.order for item in result.fills] == [first, last]
    # A public consumer must process both collections; prior and later
    # fills remain attached to the originating order.
    consumed = {id(item.order): item.fill_size for item in result.fills}
    assert consumed == {id(first): 1, id(last): 1}
    for fill in result.fills:
        broker._execute(fill.order, fill.fill_price, fill.fill_size, event, source=fill.role)
    for rejection in result.rejections:
        broker._reject_matching_order(rejection.order, event, "orderbook_depth", rejection.reason)
    assert first.status == last.status == Order.Completed
    assert rejected.status == Order.Rejected
    assert broker.getposition(DATA).size == 2 and broker.getcash() == 9800


def test_matching_core_tick_regular_orders_share_volume_and_reject_by_order():
    from backtrader.brokers.matching import MatchingCore

    broker = TickBroker(cash=10000)
    first = broker.buy(None, DATA, size=1, price=100, exectype=Order.Limit)
    rejected = broker.buy(None, DATA, size=2, price=100, exectype=Order.Limit, time_in_force="FOK")
    last = broker.buy(None, DATA, size=1, price=100, exectype=Order.Limit)
    core = MatchingCore()
    for order in (first, rejected, last):
        core.submit_order(order)
    result = core.on_tick(tick(1, volume=2))
    assert [(item.order, item.reason) for item in result.rejections] == [
        (rejected, "FOK_INSUFFICIENT")
    ]
    assert [item.order for item in result.fills] == [first, last]


def test_depth_callback_fill_consumes_shared_book_before_new_orders():
    from backtrader.brokers.matching import FillRole

    class DepthFill(SimpleExchangeModel):
        def on_depth_update(self, event, pending):
            return [(pending[0], 100, 1, FillRole.TAKER)]

    broker = TickBroker(cash=10000, exchange_model=DepthFill())
    first = broker.buy(None, DATA, size=1, exectype=Order.Market)
    second = broker.buy(None, DATA, size=1, exectype=Order.Market)
    broker.process_orderbook(book(1, asks=((100, 1),)))
    assert first.executed.size == 1 and second.executed.size == 0


def test_depth_callback_fill_exceeding_book_is_rejected_before_mutation():
    from backtrader.brokers.matching import FillRole

    class BadDepth(SimpleExchangeModel):
        def on_depth_update(self, event, pending):
            return [(pending[0], 100, 2, FillRole.TAKER)]

    broker = TickBroker(cash=10000, exchange_model=BadDepth())
    order = broker.buy(None, DATA, size=2, exectype=Order.Market)
    with pytest.raises(ValueError, match="depth"):
        broker.process_orderbook(book(1, asks=((100, 1),)))
    assert order.executed.size == 0 and broker.getcash() == 10000


def test_fok_preflight_uses_actual_price_of_selected_exchange_model():
    from backtrader.brokers.matching import FillRole, OrderResult

    class Expensive(SimpleExchangeModel):
        def on_new_order(self, order, event):
            return OrderResult(action="FILL", fills=[(110, 1, FillRole.TAKER)])

    broker = TickBroker(cash=105, exchange_model=Expensive())
    order = broker.buy(None, DATA, size=1, price=115, exectype=Order.Limit, time_in_force="FOK")
    broker.process_orderbook(book(1, asks=((100, 1),)))
    assert order.status == Order.Rejected and order.executed.size == 0
    assert broker.getcash() == 105


def test_fok_depth_callback_uses_actual_maker_fee_role():
    from backtrader.brokers.matching import FillRole

    class MakerFill(SimpleExchangeModel):
        def on_depth_update(self, event, pending):
            return [(pending[0], 100, 1, FillRole.MAKER)]

    broker = TickBroker(cash=105, exchange_model=MakerFill())
    broker.setcommission(commission=0, maker_commission=0, taker_commission=0.1, percabs=True)
    order = broker.buy(None, DATA, size=1, price=101, exectype=Order.Limit, time_in_force="FOK")
    broker.process_orderbook(book(1, asks=((100, 1),)))
    assert order.status == Order.Completed and order.executed.size == 1
    assert broker.getcash() == 5 and broker.order_history[-1]["role"] == "maker"


@pytest.mark.parametrize("model", [None, SimpleExchangeModel, QueueExchangeModel])
def test_fok_taker_fees_checked_before_any_execution(model):
    broker = TickBroker(cash=105, exchange_model=model() if model else None)
    broker.setcommission(commission=0, maker_commission=0, taker_commission=0.1, percabs=True)
    order = broker.buy(None, DATA, size=1, price=101, exectype=Order.Limit, time_in_force="FOK")
    broker.process_orderbook(book(1, asks=((100, 1),)))
    assert order.status == Order.Rejected and order.executed.size == 0
    assert broker.getcash() == 105 and broker.getposition(DATA).size == 0


def test_fok_preflight_matches_each_model_impact_path():
    class Impact:
        def calculate_impact(self, price, size):
            return 10

    for model, expected in ((None, Order.Rejected), (SimpleExchangeModel(), Order.Completed)):
        broker = TickBroker(
            cash=105, exchange_model=model, enable_impact=True, impact_model=Impact()
        )
        order = broker.buy(None, DATA, size=1, price=115, exectype=Order.Limit, time_in_force="FOK")
        broker.process_orderbook(book(1, asks=((100, 1),)))
        assert order.status == expected
        assert order.executed.size == (1 if expected == Order.Completed else 0)
        assert broker.getcash() == (5 if expected == Order.Completed else 105)


def test_binance_converter_rejects_unknown_timing_without_overwriting_output(tmp_path):
    import hashlib

    book_zip = tmp_path / "BTCUSDT-bookTicker-2024-01-01.zip"
    trade_zip = tmp_path / "BTCUSDT-trades-2024-01-01.zip"
    with ZipFile(book_zip, "w") as z:
        z.writestr(
            "data.csv",
            "transaction_time,event_time,best_bid_price,best_bid_qty,best_ask_price,best_ask_qty\n2000,3000,200,3,201,4\n",
        )
    with ZipFile(trade_zip, "w") as z:
        z.writestr("data.csv", "id,price,qty,time,is_buyer_maker\n1,100,1,1000,false\n")
    out = tmp_path / "output"
    out.mkdir()
    previous = out / "tick_BTCUSDT_20240101.csv"
    previous.write_text("preserve previous result")
    before = [hashlib.sha256(path.read_bytes()).hexdigest() for path in (book_zip, trade_zip)]
    with pytest.raises(ValueError, match="simulation_zero_before_first"):
        convert_binance_bbo_zip_pair(book_zip, trade_zip, out)
    assert previous.read_text() == "preserve previous result"
    assert sorted(p.name for p in out.iterdir()) == [previous.name]
    assert [
        hashlib.sha256(path.read_bytes()).hexdigest() for path in (book_zip, trade_zip)
    ] == before


def test_binance_converter_causal_simulated_latency_and_sorted_outputs(tmp_path):
    import numpy as np

    book_zip = tmp_path / "BTCUSDT-bookTicker-2024-01-01.zip"
    trade_zip = tmp_path / "BTCUSDT-trades-2024-01-01.zip"
    # A late-arriving exchange-time-1900 sample must not influence trades at
    # exchange time 2000, even though its exchange time is earlier.
    with ZipFile(book_zip, "w") as z:
        z.writestr(
            "data.csv",
            "transaction_time,event_time,best_bid_price,best_bid_qty,best_ask_price,best_ask_qty\n1900,2600,200,3,201,4\n1600,1700,100,2,101,3\n3000,4000,300,5,301,6\n",
        )
    with ZipFile(trade_zip, "w") as z:
        z.writestr(
            "data.csv",
            "id,price,qty,time,is_buyer_maker\n4,300,1,5000,false\n2,102,1,2000,false\n1,90,1,1000,false\n3,103,1,1800,false\n5,104,1,2500,false\n",
        )
    result = convert_binance_bbo_zip_pair(
        book_zip, trade_zip, tmp_path / "output", latency_policy="simulation_zero_before_first"
    )
    with result.backtrader_ticks_path.open() as f:
        rows = list(csv.DictReader(f))
    assert [row["trade_id"] for row in rows] == ["1", "3", "2", "5", "4"]
    assert [float(row["timestamp"]) for row in rows] == [1.0, 1.9, 2.1, 2.6, 6.0]
    assert [row["latency_provenance"] for row in rows] == ["unknown_zero_simulation"] + [
        "causal_historical_estimate"
    ] * 4
    assert [row["latency_reference_timestamp"] for row in rows] == [
        "",
        "1.700000",
        "1.700000",
        "1.700000",
        "4.000000",
    ]
    assert [row["bid_price"] for row in rows] == ["", "100", "100", "200", "300"]
    with np.load(result.hft_npz_path) as payload:
        assert payload["timing_contract"].item() == "simulated_trade_local_time_v1"
        assert (
            payload["book_local_time_provenance"].item() == "exchange_event_time_proxy_not_receive"
        )
        assert payload["trade_ids"].tolist() == ["1", "3", "2", "5", "4"]
        assert payload["trade_exchange_ms"].tolist() == [1000, 1800, 2000, 2500, 5000]
        assert payload["trade_simulated_local_ms"].tolist() == [1000, 1900, 2100, 2600, 6000]
        assert payload["trade_latency_reference_local_ms"].tolist() == [-1, 1700, 1700, 1700, 4000]
        assert (
            payload["trade_latency_provenance"].tolist()
            == ["unknown_zero_simulation"] + ["causal_historical_estimate"] * 4
        )
        locally_delivered = payload["data"][(payload["data"]["ev"] & (1 << 30)) != 0]
        assert np.all(np.diff(locally_delivered["local_ts"]) >= 0)

    import json
    from backtrader.brokers.matching.binance_bbo import generate_latency_from_hft_events

    first_book = json.loads(result.backtrader_orderbook_path.read_text().splitlines()[0])
    assert first_book["timestamp_provenance"] == "exchange_event_time_proxy_not_receive"
    latency_result = generate_latency_from_hft_events(result.hft_npz_path, tmp_path / "latency.npz")
    with np.load(latency_result.latency_npz_path) as payload:
        assert payload["source_timing_contract"].item() == "simulated_trade_local_time_v1"
