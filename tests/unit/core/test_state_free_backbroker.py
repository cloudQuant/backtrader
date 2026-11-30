"""Ordinary BackBroker orders do not use strategy-directory state."""

import builtins
import datetime
import io
import os
from pathlib import Path
import subprocess
import sys

import pytest

import backtrader as bt


class _Feed(bt.feeds.DataBase):
    def __init__(self):
        super().__init__()
        self.index = 0

    def _load(self):
        if self.index == 4:
            return False
        self.lines.datetime[0] = bt.date2num(
            datetime.datetime(2024, 1, 1) + datetime.timedelta(days=self.index)
        )
        for line in (self.lines.open, self.lines.high, self.lines.low, self.lines.close):
            line[0] = 10.0
        self.lines.volume[0] = 1
        self.lines.openinterest[0] = 0
        self.index += 1
        return True


class _TradingStrategy(bt.Strategy):
    def __init__(self):
        self.created_orders = []
        self.order_events = []

    def next(self):
        if len(self) == 1:
            self.created_orders.append(self.buy(size=2))
        elif len(self) == 2:
            self.created_orders.append(self.sell(size=1))

    def notify_order(self, order):
        self.order_events.append((order.ref, order.status))


@pytest.mark.parametrize("strategy_dir", [None, "some-strategy-directory"])
def test_removed_strategy_dir_is_explicitly_rejected(strategy_dir):
    with pytest.raises(TypeError, match="strategy_dir"):
        bt.brokers.BackBroker(strategy_dir=strategy_dir)
    with pytest.raises(TypeError, match="strategy_dir"):
        bt.brokers.BackBroker().set_param("strategy_dir", strategy_dir)


def test_broker_instances_have_no_state_registration_or_sequence():
    first, second = bt.brokers.BackBroker(), bt.brokers.BackBroker()
    for broker in (first, second):
        assert "strategy_dir" not in broker._get_parameter_descriptors()
        assert not hasattr(broker, "set_strategy_state_port")
        assert not hasattr(broker, "_open_local_sequence")
        assert not {"_local_sequence", "_strategy_state_port", "_strategy_state_active"} & set(
            vars(broker)
        )
        broker.start()
        broker.stop()


def test_backbroker_order_path_runs_with_state_and_sdk_imports_blocked():
    script = """
import importlib.abc, sys
class BlockState(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith(("bt_api_", "backtrader._strategy_state")):
            raise ModuleNotFoundError("state or SDK import forbidden: " + fullname)
sys.meta_path.insert(0, BlockState())
import backtrader as bt
class Data:
    _name = "offline"
    def __len__(self): return 1
broker = bt.brokers.BackBroker()
broker.start()
order = bt.BuyOrder(data=Data(), size=1, price=10, simulated=True)
assert broker.submit(order) is order
assert order.ref > 0 and "local_seq" not in order.info
broker.stop()
assert not any(name.startswith(("bt_api_", "backtrader._strategy_state")) for name in sys.modules)
"""
    subprocess.run([sys.executable, "-c", script], check=True, capture_output=True, text=True)


def test_real_orders_and_notifications_never_touch_strategy_state(tmp_path, monkeypatch):
    root = tmp_path / "strategy"
    state = root / "state"
    state.mkdir(parents=True)
    originals = {
        "identity.json": b'{"historical":"identity"}',
        "sequence.json": b'{"historical":"high-water"}',
        "pending.json": b'{"status":"UNKNOWN"}',
    }
    for name, content in originals.items():
        (state / name).write_bytes(content)

    engine = bt.Cerebro(stdstats=False, preload=False, runonce=False)
    engine.broker.setcash(100)
    feed = _Feed()
    engine.adddata(feed)
    engine.addstrategy(_TradingStrategy)
    accesses = []
    state_absolute = os.path.abspath(state)

    def record(operation, value):
        if isinstance(value, int):
            return
        try:
            path = os.path.abspath(os.fsdecode(value))
        except (TypeError, ValueError):
            return
        if path == state_absolute or path.startswith(state_absolute + os.sep):
            accesses.append((operation, path))

    def wrap(operation, original):
        def monitored(path, *args, **kwargs):
            record(operation, path)
            return original(path, *args, **kwargs)

        return monitored

    with monkeypatch.context() as patch:
        patch.chdir(root)
        patch.setattr(builtins, "open", wrap("open", builtins.open))
        patch.setattr(io, "open", wrap("io.open", io.open))
        patch.setattr(os, "open", wrap("os.open", os.open))
        patch.setattr(os, "stat", wrap("stat", os.stat))
        patch.setattr(os, "lstat", wrap("lstat", os.lstat))
        patch.setattr(Path, "mkdir", wrap("mkdir", Path.mkdir))
        patch.setattr(Path, "open", wrap("Path.open", Path.open))
        results = engine.run()

    assert accesses == []
    assert {name: (state / name).read_bytes() for name in originals} == originals
    assert {path.name for path in state.iterdir()} == set(originals)
    strategy = results[0]
    assert len(strategy.created_orders) == 2
    assert len({order.ref for order in strategy.created_orders}) == 2
    assert all("local_seq" not in order.info for order in strategy.created_orders)
    for order in strategy.created_orders:
        statuses = {status for ref, status in strategy.order_events if ref == order.ref}
        assert {order.Submitted, order.Accepted, order.Completed} <= statuses
    assert engine.broker.getcash() == pytest.approx(90)
    assert engine.broker.getposition(feed).size == 1
