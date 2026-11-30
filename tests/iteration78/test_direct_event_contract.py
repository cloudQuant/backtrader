"""Direct fill direction and offset must be bound to local intent."""

import pytest

pytest.importorskip("bt_api_py")
import backtrader as bt
from tests.unit.brokers.direct._fakes import Env, SYMBOL, order_event, position, quiet, trade_event


@pytest.fixture
def env(tmp_path):
    instance = Env(tmp_path)
    try:
        yield instance
    finally:
        instance.close()


def place(env, broker, side, offset, sys_id):
    fn = broker.buy if side == "buy" else broker.sell
    order = fn(env.strategy, env.feed, 1, price=3500, exectype=bt.Order.Limit, offset=offset)
    call = env.api.place_calls[-1]
    env.api.push(order_event(call.identity, "accepted", sys_id=sys_id, side=side, offset=offset))
    broker.next()
    return order, call


@pytest.mark.parametrize("opening,closing", [("buy", "sell"), ("sell", "buy")])
@pytest.mark.parametrize("close_offset", ["close", "close_today", "close_yesterday"])
def test_valid_buy_sell_open_and_close(env, opening, closing, close_offset):
    broker = env.start(first_init=True)
    quiet(broker)
    order, _ = place(env, broker, opening, "open", "2101")
    env.api.push(trade_event("open", sys_id="2101", side=opening, offset="open"))
    broker.next()
    assert order.executed.size == (1 if opening == "buy" else -1)
    if close_offset == "close_yesterday":
        split = broker._direct_split_of(SYMBOL)
        leg = "long" if opening == "buy" else "short"
        split["today"][leg] = 0
        split["yesterday"][leg] = 1
    close, _ = place(env, broker, closing, close_offset, "2102")
    env.api.push(trade_event("close", sys_id="2102", side=closing, offset=close_offset))
    broker.next()
    assert close.executed.size == (1 if closing == "buy" else -1)
    assert broker.getposition(env.feed).size == 0


@pytest.mark.parametrize(
    "side,offset,local_offset",
    [
        (None, "open", "open"),
        ("BUY", "open", "open"),
        ("invalid", "open", "open"),
        ("sell", "open", "open"),
        ("buy", "OPEN", "open"),
        ("buy", "invalid", "open"),
        ("buy", "close", "open"),
        ("buy", "close_today", "open"),
        ("buy", "open", None),
        ("buy", None, None),
    ],
)
def test_bad_event_is_persisted_and_blocked_before_projection(env, side, offset, local_offset):
    broker = env.start(first_init=True)
    quiet(broker)
    order, call = place(env, broker, "buy", "open", "2201")
    meta = broker._direct_meta[order.ref]
    if local_offset is None:
        meta["offset"] = None
    original_commission = broker.getcommissioninfo
    calls = []
    broker.getcommissioninfo = lambda data: calls.append(data) or original_commission(data)
    event = trade_event("bad", sys_id="2201", side=side, offset=offset)
    env.api.push(event)
    broker.next()
    assert not calls
    assert broker.getposition(env.feed).size == 0
    assert order.executed.size == 0
    assert not meta["trade_keys"]
    assert not broker._direct_applied_set()
    assert env.state().pending.get(call.marker_id)["status"] == "UNKNOWN"
    fences = list(env.state().snapshot.read()["projection_fences"].values())
    assert len(fences) == 1
    assert fences[0]["identity"]["stage"] == "INVALID_EVENT"
    assert fences[0]["identity"]["event"]["side"] == side
    assert fences[0]["identity"]["event"]["offset"] == offset
    assert broker.direct_writes_blocked()[SYMBOL] == "trade_projection_unknown"


def test_missing_event_offset_uses_bound_local_offset(env):
    broker = env.start(first_init=True)
    quiet(broker)
    order, _ = place(env, broker, "buy", "open", "2301")
    env.api.push(trade_event("valid", sys_id="2301", side="buy", offset=None))
    broker.next()
    assert order.executed.size == 1
    assert broker.getposition(env.feed).size == 1


def test_optional_offset_route_accepts_explicit_event_offset(env):
    broker = env.start(first_init=True, require_offset=False)
    quiet(broker)
    order, _ = place(env, broker, "buy", None, "2303")
    env.api.push(trade_event("valid", sys_id="2303", side="buy", offset="open"))
    broker.next()
    assert order.executed.size == 1
    assert broker.getposition(env.feed).size == 1


def test_optional_offset_route_rejects_missing_event_offset(env):
    broker = env.start(first_init=True, require_offset=False)
    quiet(broker)
    order, call = place(env, broker, "buy", None, "2304")
    env.api.push(trade_event("missing", sys_id="2304", side="buy", offset=None))
    broker.next()
    assert order.executed.size == 0
    assert env.state().pending.get(call.marker_id)["status"] == "UNKNOWN"


def test_buy_fill_cannot_apply_to_sell_order(env):
    broker = env.start(first_init=True)
    quiet(broker)
    order, call = place(env, broker, "sell", "open", "2302")
    env.api.push(trade_event("reverse", sys_id="2302", side="buy", offset="open"))
    broker.next()
    assert order.executed.size == 0
    assert broker.getposition(env.feed).size == 0
    assert not broker._direct_applied_set()
    assert env.state().pending.get(call.marker_id)["status"] == "UNKNOWN"


@pytest.mark.parametrize(
    "side,offset,summary,valid",
    [
        ("buy", "open", {"side": "buy", "offset": "open"}, True),
        ("sell", "open", {"side": "buy", "offset": "open"}, False),
        (None, "open", {"side": "buy", "offset": "open"}, False),
        ("BUY", "open", {"side": "buy", "offset": "open"}, False),
        ("buy", "close", {"side": "buy", "offset": "open"}, False),
        ("buy", None, {"side": "buy", "offset": "open"}, True),
        ("buy", None, {"side": "buy"}, False),
        ("buy", "open", {}, False),
    ],
)
def test_startup_trade_requires_local_marker_contract(env, side, offset, summary, valid):
    env.init_flat()
    marker, identity = env.seed_marker("000000000099", summary=summary)
    env.api.orders = [order_event(identity, "filled", sys_id="2401", qty=1, filled=1)]
    env.api.trades = [trade_event("startup", sys_id="2401", side=side, offset=offset)]
    env.api.positions = [position("long", 1, 1, 0)] if valid else []
    broker = env.start()
    if valid:
        assert broker.getposition(env.feed).size == 1
        assert broker.get_direct_reconcile_report()["applied_missing_trades"] == 1
    else:
        assert broker.getposition(env.feed).size == 0
        assert not broker._direct_applied_set()
        assert env.state().pending.get(marker)["status"] == "UNKNOWN"
        assert SYMBOL in broker.direct_writes_blocked()
        fences = list(env.state().snapshot.read()["projection_fences"].values())
        assert fences[0]["identity"]["event"]["side"] == side
        assert fences[0]["identity"]["event"]["offset"] == offset


def test_startup_optional_offset_route_accepts_explicit_event_offset(env):
    env.init_flat()
    _, identity = env.seed_marker("000000000100", summary={"side": "buy"})
    env.api.orders = [order_event(identity, "filled", sys_id="2402", qty=1, filled=1)]
    env.api.trades = [trade_event("startup-optional", sys_id="2402", offset="open")]
    env.api.positions = [position("long", 1, 1, 0)]
    broker = env.start(require_offset=False)
    assert broker.getposition(env.feed).size == 1
    assert broker.get_direct_reconcile_report()["applied_missing_trades"] == 1


def test_invalid_startup_trade_does_not_resolve_existing_unknown_marker(env):
    env.init_flat()
    marker, identity = env.seed_marker(
        "000000000101", status="UNKNOWN", summary={"side": "buy", "offset": "open"}
    )
    env.api.orders = [order_event(identity, "filled", sys_id="2403", qty=1, filled=1)]
    env.api.trades = [trade_event("startup-mismatch", sys_id="2403", side="sell")]
    broker = env.start()
    assert env.state().pending.get(marker)["status"] == "UNKNOWN"
    assert broker.getposition(env.feed).size == 0
    assert marker in broker.get_direct_reconcile_report()["unknown_markers"]
