"""Backtests do not consume or inspect the live strategy sequence."""

from __future__ import annotations

import datetime as dt
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

import backtrader as bt
from backtrader.brokers.btapibroker._btapi_direct_mode import DirectModeError

from ._fakes import SYMBOL, T0, YESTERDAY, crash, position, window


class _ListData(bt.feeds.DataBase):
    params = (("rows", ()),)

    def start(self):
        super().start()
        self._i = 0

    def _load(self):
        if self._i >= len(self.p.rows):
            return False
        when, price = self.p.rows[self._i]
        self._i += 1
        self.lines.datetime[0] = bt.date2num(when)
        for name in ("open", "high", "low", "close"):
            getattr(self.lines, name)[0] = price
        self.lines.volume[0] = 10.0
        self.lines.openinterest[0] = 0.0
        return True


class _ThreeOrders(bt.Strategy):
    def __init__(self):
        self.seqs = []

    def next(self):
        if len(self.seqs) < 3:
            order = self.buy(size=1)
            self.seqs.append(order.info.get("local_seq"))


def _backtest():
    cerebro = bt.Cerebro(stdstats=False)
    rows = [(dt.datetime(2026, 11, 2) + dt.timedelta(days=i), 100.0 + i) for i in range(6)]
    cerebro.adddata(_ListData(rows=rows), name=SYMBOL)
    cerebro.addstrategy(_ThreeOrders)
    (strategy,) = cerebro.run()
    return strategy.seqs


def _files(directory):
    return {
        str(path.relative_to(directory)): path.read_bytes()
        for path in directory.rglob("*")
        if path.is_file()
    }


def test_backtest_in_live_directory_neither_accesses_nor_changes_live_state(env):
    broker = env.start(first_init=True)
    order = broker.buy(
        env.strategy, env.feed, 1, price=3500.0, exectype=bt.Order.Limit, offset="open"
    )
    assert order.info["local_seq"] == 1
    before = _files(env.strategy_dir)
    seq_before = env.state().sequence.read()
    repo = Path(__file__).resolve().parents[4]
    code = """
import json, os, sys
from tests.unit.brokers.direct.test_direct_shared_sequence import _backtest
root = os.path.abspath(sys.argv[1])
accesses = []
def record(event, value):
    if not isinstance(value, (str, bytes, os.PathLike)):
        return
    path = os.path.abspath(os.fsdecode(value))
    if path == root or path.startswith(root + os.sep):
        accesses.append((event, path))
def audit(event, args):
    if event not in ("open", "os.listdir", "os.scandir", "os.remove", "os.mkdir", "os.rename"):
        return
    for value in args[:2] if event == "os.rename" else args[:1]:
        record(event, value)
for name in ("stat", "lstat", "access", "readlink"):
    original = getattr(os, name)
    def monitored(path, *args, _original=original, _name=name, **kwargs):
        record("os." + _name, path)
        return _original(path, *args, **kwargs)
    setattr(os, name, monitored)
sys.addaudithook(audit)
print(json.dumps({"sequences": _backtest(), "accesses": accesses}))
"""
    env_vars = dict(os.environ)
    env_vars["PYTHONPATH"] = os.pathsep.join(filter(None, (str(repo), env_vars.get("PYTHONPATH"))))
    result = subprocess.run(
        [sys.executable, "-c", code, str(env.strategy_dir)],
        cwd=env.strategy_dir,
        env=env_vars,
        capture_output=True,
        text=True,
        check=True,
    )
    observed = json.loads(result.stdout)
    assert observed["sequences"] == [None, None, None]
    assert observed["accesses"] == []
    assert _files(env.strategy_dir) == before
    assert env.state().sequence.read() == seq_before


def test_backbroker_rejects_old_strategy_dir_parameter(tmp_path):
    with pytest.raises(TypeError, match="strategy_dir"):
        bt.brokers.BackBroker(strategy_dir=str(tmp_path))
    assert list(tmp_path.iterdir()) == []


def test_live_first_init_after_backtest_uses_first_live_sequence(env):
    assert _backtest() == [None, None, None]
    assert not (env.strategy_dir / "state").exists()
    broker = env.start(first_init=True)
    order = broker.buy(
        env.strategy, env.feed, 1, price=3500.0, exectype=bt.Order.Limit, offset="open"
    )
    assert order.info["local_seq"] == 1
    assert env.state().snapshot.read()["mode"] == "live"


def test_live_first_init_after_backtest_still_needs_a_flat_account(env):
    assert _backtest() == [None, None, None]
    env.api.positions = [position("long", 1, 1, 0)]
    with pytest.raises(DirectModeError) as info:
        env.start(first_init=True)
    assert info.value.code == "first_init_requires_flat_account"


def _legacy_unbound_backtest_state(directory):
    """Generate the v1 unbound identity and sequence written by old backtests."""
    from backtrader.brokers.btapi_state import SequenceAllocator, initialize_identity

    identity = initialize_identity(directory)
    sequence = SequenceAllocator(directory, identity.strategy_uuid)
    for ref in (101, 202, 303):
        sequence.allocate(ref)
    return identity, sequence.read()


def test_old_unbound_backtest_state_binds_only_on_flat_first_init(env, monkeypatch):
    monkeypatch.setattr(bt.OrderBase, "refbasis", itertools.count(1))
    identity, original = _legacy_unbound_backtest_state(env.strategy_dir)
    state = env.state()
    assert identity.version == 1 and identity.account_binding is None
    assert original["local_seq"] == 3 and original["ref_high_water"] == 303
    identity_bytes = Path(state.paths.identity).read_bytes()
    with pytest.raises(DirectModeError) as error:
        env.start(first_init=False)
    assert error.value.code == "first_init_required"
    assert state.sequence.read() == original
    assert env.state().identity.account_binding is None
    assert Path(state.paths.identity).read_bytes() == identity_bytes
    assert state.pending.active() == [] and state.waiting.active() == []

    env.api.positions = [position("long", 1, 1, 0)]
    with pytest.raises(DirectModeError) as error:
        env.start(first_init=True)
    assert error.value.code == "first_init_requires_flat_account"
    assert state.sequence.read() == original
    assert env.state().identity.account_binding is None
    assert Path(state.paths.identity).read_bytes() == identity_bytes
    assert state.pending.active() == [] and state.waiting.active() == []
    assert env.api.place_calls == [] and env.api.settlement_calls == []

    env.api.positions = []
    broker = env.start(first_init=True)
    assert env.state().identity.strategy_uuid == identity.strategy_uuid
    assert env.state().identity.account_binding is not None
    assert state.sequence.read() == original
    order = broker.buy(
        env.strategy, env.feed, 1, price=3500.0, exectype=bt.Order.Limit, offset="open"
    )
    assert order.info["local_seq"] == 4 and order.ref > 303
    updated = state.sequence.read()
    assert updated["strategy_uuid"] == identity.strategy_uuid
    assert updated["local_seq"] == 4 and updated["ref_high_water"] >= order.ref


def test_old_live_unknown_and_dispatching_waiting_are_not_resent(env, clock):
    from bt_api_base.trading_session_protocol import TradingPhase

    first = env.start(first_init=True)
    env.api.schedule.phase = TradingPhase.CLOSED
    env.api.schedule.next_window = window(T0 + dt.timedelta(hours=1), T0 + dt.timedelta(hours=3))
    order = first.buy(
        env.strategy, env.feed, 1, price=3500.0, exectype=bt.Order.Limit, offset="open"
    )
    waiting_id = order.info["waiting_id"]
    crash(first)
    state = env.state()
    assert state.waiting.transition(waiting_id, "WAITING", "DISPATCHING")
    marker_id, _ = env.seed_marker(
        "000000000301",
        trading_day=YESTERDAY,
        local_seq=order.info["local_seq"],
        bt_ref=order.ref,
        status="UNKNOWN",
    )
    assert env.api.place_calls == []

    restarted = env.start()
    assert state.pending.get(marker_id)["status"] == "UNKNOWN"
    waiting = state.waiting.get(waiting_id)
    assert waiting["status"] == "DISPATCHED"
    assert waiting["facts"]["marker_id"] == marker_id
    assert waiting["facts"]["reason"] == "restart_marker_found"
    assert restarted.direct_writes_blocked()[SYMBOL] == "pending_unknown"
    restarted.next()
    rejected = restarted.buy(
        env.strategy, env.feed, 1, price=3500.0, exectype=bt.Order.Limit, offset="open"
    )
    assert rejected.info["error_code"] == "pending_unknown"
    assert env.api.place_calls == []


def test_old_sequence_allocator_reads_and_continues_new_written_format(env, tmp_path):
    """Only sequential writers on this isolated synthetic directory are exercised."""
    identity, _ = _legacy_unbound_backtest_state(env.strategy_dir)
    state = env.state()
    assert state.sequence.allocate(404) == 4
    before = state.sequence.read()

    repo = Path(__file__).resolve().parents[4]
    package = tmp_path / "old_state_fixture"
    package.mkdir()
    (package / "__init__.py").write_text("", encoding="utf-8")
    for name in ("_common.py", "atomic.py", "sequence.py"):
        result = subprocess.run(
            ["git", "show", f"768747fe4:backtrader/live_state/{name}"],
            cwd=repo,
            capture_output=True,
        )
        if result.returncode:
            pytest.skip("historical baseline sources unavailable for isolated rollback rehearsal")
        (package / name).write_bytes(result.stdout)

    code = """
import json, sys
from old_state_fixture.sequence import SequenceAllocator
allocator = SequenceAllocator(sys.argv[1], sys.argv[2])
before = allocator.read()
allocated = allocator.allocate(505)
print(json.dumps({'before': before, 'allocated': allocated, 'after': allocator.read()}))
"""
    result = subprocess.run(
        [sys.executable, "-c", code, str(env.strategy_dir), identity.strategy_uuid],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    old = json.loads(result.stdout)
    assert old["before"] == before
    assert old["allocated"] == 5
    assert old["after"]["ref_high_water"] == 505
    assert state.sequence.read() == old["after"]
