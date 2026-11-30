"""Bounded regression for the historical abs(SMA - EMA) once path."""

import math
import os
from pathlib import Path
import signal
import subprocess
import sys

import pandas as pd
import pytest

import backtrader as bt
from backtrader.linebuffer import LineActions, LineOwnOperation, LinesOperation

ROOT = Path(__file__).resolve().parents[2]
PRICES = [10.0] * 6 + [14.0, 8.0, 15.0, 7.0, 13.0, 6.0, 12.0, 8.0, 11.0, 9.0, 12.0, 7.0, 10.0, 10.0]


def test_history_runonce_in_isolated_process():
    # Invoke the historical test function directly so pytest's old skip marker
    # does not hide a crash or hang. Kill its process group on timeout so the
    # worker cannot leave child processes behind.
    program = """
import importlib.util, sys
spec = importlib.util.spec_from_file_location("history_abs_probe", sys.argv[1])
module = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = module
spec.loader.exec_module(module)
module.TestExactBarsModes().test_runonce_true_with_indicator_chain()
print("HISTORICAL_CASE_PASSED")
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    executable = [sys.executable]
    process = subprocess.Popen(
        [*executable, "-c", program, str(ROOT / "tests/unit/core/test_core_unit_coverage.py")],
        cwd=ROOT,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=os.name == "posix",
    )
    try:
        stdout, stderr = process.communicate(timeout=30)
    except BaseException:
        try:
            if os.name == "posix":
                os.killpg(process.pid, signal.SIGKILL)
            else:
                process.kill()
        except ProcessLookupError:
            pass
        process.communicate()
        raise
    assert process.returncode == 0, stderr
    assert "HISTORICAL_CASE_PASSED" in stdout


def independent_values(prices, sma_period, ema_period):
    ema = None
    values = []
    alpha = 2.0 / (ema_period + 1)
    for i, price in enumerate(prices):
        if i == ema_period - 1:
            ema = sum(prices[:ema_period]) / ema_period
        elif i >= ema_period:
            ema = alpha * price + (1 - alpha) * ema
        if i >= max(sma_period, ema_period) - 1:
            sma = sum(prices[i - sma_period + 1 : i + 1]) / sma_period
            diff = sma - ema
            values.append((sma, ema, diff, abs(diff)))
    return values


def assert_acyclic_actions(root):
    visiting, completed = set(), set()

    def visit(action):
        if not isinstance(action, LineActions):
            return
        identity = id(action)
        assert identity not in visiting, "unary/binary dependency cycle"
        if identity in completed:
            return
        visiting.add(identity)
        for name in ("_parent_a", "_parent_b"):
            parent = getattr(action, name, None)
            if isinstance(parent, LineActions):
                visit(parent)
        visiting.remove(identity)
        completed.add(identity)

    visit(root)


def run_chain(sma_period, ema_period, runonce):
    class Strategy(bt.Strategy):
        def __init__(self):
            self.sma = bt.ind.SMA(self.data.close, period=sma_period)
            self.ema = bt.ind.EMA(self.data.close, period=ema_period)
            self.diff = self.sma - self.ema
            self.absolute = abs(self.diff)
            self.trace = []
            assert isinstance(self.diff, LinesOperation)
            assert isinstance(self.absolute, LineOwnOperation)
            assert self.absolute.a is self.diff
            assert self.absolute._parent_a is self.diff
            assert self.absolute._owner is self and self.diff._owner is self
            assert self.absolute._minperiod == max(sma_period, ema_period)
            assert_acyclic_actions(self.absolute)

        def prenext(self):
            self.trace.append((len(self), "prenext", None))

        def nextstart(self):
            self.trace.append((len(self), "nextstart", None))
            self.next()

        def next(self):
            self.trace.append(
                (len(self), "next", (self.sma[0], self.ema[0], self.diff[0], self.absolute[0]))
            )

    data = pd.DataFrame(
        {k: PRICES for k in ("open", "high", "low", "close", "volume")},
        index=pd.date_range("2024-01-01", periods=len(PRICES)),
    )
    cerebro = bt.Cerebro(stdstats=False, runonce=runonce)
    cerebro.adddata(bt.feeds.PandasData(dataname=data))
    cerebro.addstrategy(Strategy)
    return cerebro.run()[0].trace


@pytest.mark.parametrize("sma_period,ema_period", [(3, 5), (5, 3), (3, 3), (1, 4)])
def test_abs_graph_and_values_match_independent_oracle(sma_period, ema_period):
    expected = independent_values(PRICES, sma_period, ema_period)
    first = max(sma_period, ema_period)
    traces = [run_chain(sma_period, ema_period, mode) for mode in (True, False)]
    for trace in traces:
        assert [(n, phase) for n, phase, _ in trace] == (
            [(n, "prenext") for n in range(1, first)]
            + [(first, "nextstart")]
            + [(n, "next") for n in range(first, len(PRICES) + 1)]
        )
        values = [value for _, phase, value in trace if phase == "next"]
        assert len(values) == len(expected)
        for actual, expected_row in zip(values, expected):
            assert actual == pytest.approx(expected_row, rel=1e-12, abs=1e-12)
        diffs = [row[2] for row in values]
        assert any(math.isclose(value, 0.0, abs_tol=1e-12) for value in diffs)
        assert any(value > 1e-9 for value in diffs)
        assert any(value < -1e-9 for value in diffs)
    assert [(n, phase) for n, phase, _ in traces[0]] == [(n, phase) for n, phase, _ in traces[1]]
