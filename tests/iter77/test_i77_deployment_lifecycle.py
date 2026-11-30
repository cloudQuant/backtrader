"""Local process evidence for Backtrader lifecycle primitives (no providers).

These tests do not claim to start Direct, an external supervisor, or an
in-process Runtime session. Separate existing integration tests cover parts of
those paths; the run lock below belongs to live_state, not RunStatusWriter.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _child(tmp_path, program, *args):
    script = tmp_path / "child.py"
    script.write_text(textwrap.dedent(program), encoding="utf-8")
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT), env.get("PYTHONPATH", ""))))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, str(script), *map(str, args)],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=20,
    )


def test_default_backtest_runs_without_importing_runtime(tmp_path):
    result = _child(
        tmp_path,
        """
        import datetime, importlib.abc, sys
        class RuntimeForbidden(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname == 'bt_api_runtime' or fullname.startswith('bt_api_runtime.'):
                    raise RuntimeError('unexpected Runtime import: ' + fullname)
        sys.meta_path.insert(0, RuntimeForbidden())
        import backtrader as bt
        class Feed(bt.feeds.DataBase):
            def start(self):
                super().start()
                self.sent = False
            def _load(self):
                if self.sent: return False
                self.sent = True
                self.lines.datetime[0] = bt.date2num(datetime.datetime(2026, 1, 1))
                for key in ('open', 'high', 'low', 'close', 'volume', 'openinterest'):
                    getattr(self.lines, key)[0] = 1.0
                return True
        class Strategy(bt.Strategy):
            def next(self): self.observed = self.data.close[0]
        cerebro = bt.Cerebro(stdstats=False)
        cerebro.adddata(Feed())
        cerebro.addstrategy(Strategy)
        runs = cerebro.run()
        assert runs[0].observed == 1.0
        assert not any(k == 'bt_api_runtime' or k.startswith('bt_api_runtime.') for k in sys.modules)
    """,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    "failure,expected,exit_code", [(False, "STOPPED", 0), (True, "CRASHED", 1)]
)
def test_child_heartbeat_and_finish(tmp_path, failure, expected, exit_code):
    pytest.importorskip("bt_api_runtime.run_control")
    result = _child(
        tmp_path,
        "\n        import json, sys, time, uuid\n        from pathlib import Path\n        from bt_api_runtime.run_control import RunStatusWriter, read_run_status\n        root, fail = Path(sys.argv[1]), sys.argv[2] == 'True'\n        writer = RunStatusWriter(root, run_id=str(uuid.uuid4()), strategy_uuid=str(uuid.uuid4()),\n                                 heartbeat_interval_s=0.05)\n        writer.start()\n        first = read_run_status(writer.path)['heartbeat_sequence']\n        deadline = time.monotonic() + 5\n        while time.monotonic() < deadline:\n            if read_run_status(writer.path)['heartbeat_sequence'] > first: break\n            time.sleep(.01)\n        else: raise AssertionError('heartbeat did not advance')\n        error = None\n        try:\n            if fail: raise ValueError('test failure')\n        except ValueError as exc:\n            error = exc\n        finally:\n            conclusion = writer.finish(broker_summary={'status': 'STOPPED'}, exception=error)\n        print(json.dumps({'outcome': conclusion.outcome, 'exit_code': conclusion.exit_code,\n                          'summary_written': conclusion.summary_written}))\n    ",
        tmp_path,
        failure,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {
        "outcome": expected,
        "exit_code": exit_code,
        "summary_written": True,
    }
    status = json.loads((tmp_path / "state/run_status.json").read_text())
    summary = json.loads((tmp_path / "state/last_run.json").read_text())
    details = json.loads((tmp_path / "state/last_run_details.json").read_text())
    assert status["phase"] == "STOPPED" and status["heartbeat_sequence"] >= 2
    assert summary["outcome"] == expected and details["exit_code"] == exit_code
    if failure:
        assert details["exception_type"] == "ValueError"


@pytest.mark.skipif(os.name != "posix", reason="requires a catchable POSIX SIGTERM")
def test_signal_before_run_active_is_latched_in_child(tmp_path):
    pytest.importorskip("bt_api_runtime.run_control")
    result = _child(
        tmp_path,
        """
        import os, signal, time
        from bt_api_runtime.run_control import stop_on_terminate
        class Run:
            stops = 0
            def request_stop(self):
                self.stops += 1
                return True
            def create_stop_request(self): return self.request_stop
        run = Run()
        with stop_on_terminate(run) as stop:
            os.kill(os.getpid(), signal.SIGTERM)
            deadline = time.monotonic() + 3
            while not run.stops and time.monotonic() < deadline: time.sleep(.01)
            assert stop.source == 'SIGTERM' and run.stops == 1 and stop.count == 1
        """,
    )
    assert result.returncode == 0, result.stderr


def test_live_state_run_lock_rejects_second_process(tmp_path):
    from backtrader.brokers.btapi_state import StrategyStateDir

    state = StrategyStateDir.initialize(tmp_path)
    with state.acquire_run_lock():
        result = _child(
            tmp_path,
            "\n            import sys\n            from backtrader.brokers.btapi_state import StrategyStateDir\n            from bt_api_runtime.strategy_state.atomic import LiveStateLocked\n            try:\n                StrategyStateDir(sys.argv[1]).acquire_run_lock()\n            except LiveStateLocked:\n                print('live_run_active')\n            else:\n                raise AssertionError('second live run lock acquired')\n        ",
            tmp_path,
        )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "live_run_active"


def test_fake_direct_start_requires_runtime_before_store_side_effects(tmp_path):
    pytest.importorskip("bt_api_py")
    result = _child(
        tmp_path,
        """
        import importlib.abc, sys
        from types import SimpleNamespace
        class RuntimeForbidden(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname == 'bt_api_runtime' or fullname.startswith('bt_api_runtime.'):
                    raise ModuleNotFoundError('runtime deliberately unavailable', name=fullname)
        sys.meta_path.insert(0, RuntimeForbidden())
        from backtrader.brokers.direct_btapi_broker import DirectBtApiBroker
        calls = []
        store = SimpleNamespace(direct_write_mode=True,
                                start=lambda **kwargs: calls.append('start'))
        broker = DirectBtApiBroker(store=store, strategy_dir=sys.argv[1], first_init=True)
        try:
            broker.start()
        except ImportError as exc:
            assert getattr(exc, 'code', None) == 'strategy_state_runtime_unavailable'
        else:
            raise AssertionError('Direct broker started without Runtime')
        assert calls == []
        assert not any(k == 'bt_api_runtime' or k.startswith('bt_api_runtime.') for k in sys.modules)
    """,
        tmp_path,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.skipif(os.name != "posix", reason="requires a catchable POSIX SIGTERM")
def test_fake_direct_child_lifecycle_with_explicit_runtime(tmp_path):
    """The process explicitly opts into Runtime's writer and termination adapter."""
    pytest.importorskip("bt_api_runtime.run_control")
    import queue
    import signal
    import threading
    import time

    pytest.importorskip("bt_api_py")
    from tests.unit.live_trading.test_run_contract_process import _CHILD

    script = tmp_path / "direct_child.py"
    script.write_text(_CHILD, encoding="utf-8")
    run_dir = tmp_path / "run"
    run_dir.mkdir()
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (str(ROOT), env.get("PYTHONPATH", ""))))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    process = subprocess.Popen(
        [sys.executable, str(script), str(run_dir)],
        cwd=tmp_path,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    output = queue.Queue()

    def collect():
        for line in process.stdout:
            output.put(line.strip())
        output.put(None)

    threading.Thread(target=collect, daemon=True).start()
    seen = []
    try:
        deadline = time.monotonic() + 30
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f"direct child did not become ready: {seen}")
            try:
                line = output.get(timeout=remaining)
            except queue.Empty:
                raise AssertionError(f"direct child did not become ready: {seen}") from None
            if line is None:
                raise AssertionError(
                    f"direct child exited before ready: {seen}; {process.stderr.read()}"
                )
            seen.append(line)
            if line == "READY":
                break
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=30)
        while True:
            line = output.get(timeout=5)
            if line is None:
                break
            seen.append(line)
        assert process.returncode == 0, process.stderr.read()
        assert json.loads(seen[-1]) == {
            "outcome": "STOPPED",
            "exit_code": 0,
            "summary_written": True,
            "cancels": 1,
            "places": 1,
        }
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()
        process.stderr.close()
