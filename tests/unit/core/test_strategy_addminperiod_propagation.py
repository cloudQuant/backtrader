#!/usr/bin/env python
"""Unit tests for explicit Strategy minimum-period tracking (_user_minperiod) and multi-clock propagation."""

from __future__ import annotations

import datetime
import pandas as pd
import pytest

import backtrader as bt
from backtrader.lineseries import LineSeriesStub


def _make_df(dates: list[str], base: float = 10.0) -> pd.DataFrame:
    idx = pd.to_datetime(dates)
    vals = [base + i for i in range(len(dates))]
    return pd.DataFrame(
        {
            "open": vals,
            "high": [v + 1.0 for v in vals],
            "low": [v - 1.0 for v in vals],
            "close": vals,
            "volume": [100.0] * len(dates),
            "openinterest": [0.0] * len(dates),
        },
        index=idx,
    )


@pytest.mark.parametrize("runonce", [True, False])
def test_01_single_feed_no_indicator_strategy_addminperiod(runonce: bool) -> None:
    """Scenario 1 & 8: Single feed, no child indicators (exercises _next_fast_simple when runonce=False)."""
    events: list[tuple[str, int]] = []

    class S(bt.Strategy):
        def __init__(self):
            self.addminperiod(5)

        def prenext(self):
            events.append(("prenext", len(self.data)))

        def nextstart(self):
            events.append(("nextstart", len(self.data)))
            super().nextstart()

        def next(self):
            events.append(("next", len(self.data)))

    cerebro = bt.Cerebro()
    df = _make_df([f"2024-01-{d:02d}" for d in range(1, 8)])
    cerebro.adddata(bt.feeds.PandasData(dataname=df))
    cerebro.addstrategy(S)
    strat = cerebro.run(runonce=runonce)[0]

    assert strat._user_minperiod == 5
    assert strat._minperiods == [5]
    assert strat._minperiod == 5
    assert events == [
        ("prenext", 1),
        ("prenext", 2),
        ("prenext", 3),
        ("prenext", 4),
        ("nextstart", 5),
        ("next", 5),
        ("next", 6),
        ("next", 7),
    ]


@pytest.mark.parametrize("runonce", [True, False])
def test_02_single_feed_small_indicator_dominated_by_strategy_addminperiod(runonce: bool) -> None:
    """Scenario 2: Child indicator has smaller minperiod (3) than Strategy.addminperiod(6)."""
    next_bars: list[int] = []

    class S(bt.Strategy):
        def __init__(self):
            self.sma = bt.indicators.SMA(self.data, period=3)
            self.addminperiod(6)

        def next(self):
            # Must never raise IndexError when reading [-5]
            _ = self.data.close[-5]
            next_bars.append(len(self.data))

    cerebro = bt.Cerebro()
    df = _make_df([f"2024-01-{d:02d}" for d in range(1, 9)])
    cerebro.adddata(bt.feeds.PandasData(dataname=df))
    cerebro.addstrategy(S)
    strat = cerebro.run(runonce=runonce)[0]

    assert strat._minperiods == [6]
    assert strat._minperiod == 6
    assert next_bars == [6, 7, 8]


@pytest.mark.parametrize("runonce", [True, False])
def test_03_single_feed_large_indicator_dominates_smaller_strategy_addminperiod(runonce: bool) -> None:
    """Scenario 3: Child indicator minperiod (7) dominates Strategy.addminperiod(4)."""
    next_bars: list[int] = []

    class S(bt.Strategy):
        def __init__(self):
            self.addminperiod(4)
            self.sma = bt.indicators.SMA(self.data, period=7)

        def next(self):
            next_bars.append(len(self.data))

    cerebro = bt.Cerebro()
    df = _make_df([f"2024-01-{d:02d}" for d in range(1, 10)])
    cerebro.adddata(bt.feeds.PandasData(dataname=df))
    cerebro.addstrategy(S)
    strat = cerebro.run(runonce=runonce)[0]

    assert strat._user_minperiod == 4
    assert strat._minperiods == [7]
    assert strat._minperiod == 7
    assert next_bars == [7, 8, 9]


@pytest.mark.parametrize("runonce", [True, False])
def test_04_dual_clock_three_construction_traces_no_cross_contamination(runonce: bool) -> None:
    """Scenario 4: Primary slow (2 bars on Jan 3..4) + Secondary fast (4 bars on Jan 1..4) with SMA(3).
    Verifies all 3 construction traces:
      - S1: no Strategy period declaration -> _minperiods == [1, 3] (no deadlock!)
      - S2: SMA(datas[1], 3) then self.addminperiod(2) -> _minperiods == [2, 3]
      - S3: self.addminperiod(2) then SMA(datas[1], 3) -> _minperiods == [2, 3]
    """
    df_slow = _make_df(["2024-01-03", "2024-01-04"], base=10.0)
    df_fast = _make_df(["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04"], base=20.0)

    def run_cls(cls):
        ev: list[tuple[str, int, int]] = []
        cls._ev = ev
        c = bt.Cerebro()
        c.adddata(bt.feeds.PandasData(dataname=df_slow))
        c.adddata(bt.feeds.PandasData(dataname=df_fast))
        c.addstrategy(cls)
        st = c.run(runonce=runonce)[0]
        return st, list(ev)

    class BaseTrace(bt.Strategy):
        _ev: list = []

        def prenext(self):
            self._ev.append(("prenext", len(self.datas[0]), len(self.datas[1])))

        def nextstart(self):
            self._ev.append(("nextstart", len(self.datas[0]), len(self.datas[1])))
            super().nextstart()

        def next(self):
            self._ev.append(("next", len(self.datas[0]), len(self.datas[1])))

    class S1(BaseTrace):
        def __init__(self):
            self.sma = bt.indicators.SMA(self.datas[1], period=3)

    class S2(BaseTrace):
        def __init__(self):
            self.sma = bt.indicators.SMA(self.datas[1], period=3)
            self.addminperiod(2)

    class S3(BaseTrace):
        def __init__(self):
            self.addminperiod(2)
            self.sma = bt.indicators.SMA(self.datas[1], period=3)

    st1, ev1 = run_cls(S1)
    assert getattr(st1, "_user_minperiod", None) is None
    assert st1._minperiods == [1, 3]
    assert st1._minperiod == 3
    assert ("nextstart", 1, 3) in ev1
    assert ("next", 2, 4) in ev1

    st2, ev2 = run_cls(S2)
    assert st2._user_minperiod == 2
    assert st2._minperiods == [2, 3]
    assert st2._minperiod == 3
    assert ("prenext", 1, 3) in ev2
    assert ("nextstart", 2, 4) in ev2

    st3, ev3 = run_cls(S3)
    assert st3._user_minperiod == 2
    assert st3._minperiods == [2, 3]
    assert st3._minperiod == 3
    assert ev3 == ev2


def test_05_dual_feed_primary_fast_secondary_slow_with_strategy_addminperiod() -> None:
    """Scenario 5: Strategy.addminperiod(4) raises only primary slot 0, leaving secondary slot 1 at 1."""
    class S(bt.Strategy):
        def __init__(self):
            self.addminperiod(4)

    df0 = _make_df([f"2024-01-{d:02d}" for d in range(1, 7)])
    df1 = _make_df(["2024-01-02", "2024-01-05"])
    c = bt.Cerebro()
    c.adddata(bt.feeds.PandasData(dataname=df0))
    c.adddata(bt.feeds.PandasData(dataname=df1))
    c.addstrategy(S)
    st = c.run()[0]
    assert st._minperiods == [4, 1]
    assert st._minperiod == 4


@pytest.mark.parametrize("use_line_clock", [False, True])
def test_06_explicit_secondary_clock_and_linebuffer_clock(use_line_clock: bool) -> None:
    """Scenario 6: self._clock bound to datas[1] or datas[1].close propagates _user_minperiod to slot 1."""
    class S(bt.Strategy):
        def __init__(self):
            self._clock = self.datas[1].close if use_line_clock else self.datas[1]
            self.addminperiod(3)

    df0 = _make_df([f"2024-01-{d:02d}" for d in range(1, 6)])
    df1 = _make_df([f"2024-01-{d:02d}" for d in range(1, 6)])
    c = bt.Cerebro()
    c.adddata(bt.feeds.PandasData(dataname=df0))
    c.adddata(bt.feeds.PandasData(dataname=df1))
    c.addstrategy(S)
    st = c.run()[0]
    assert st._minperiods == [1, 3]
    assert st._minperiod == 3


def test_07_lineseriesstub_minimalclock_and_unmapped_external_clock() -> None:
    """Scenario 7: LineSeriesStub unwraps to its feed slot; MinimalClock defaults to slot 0; unmapped object does not overwrite slot 0."""
    df0 = _make_df([f"2024-01-{d:02d}" for d in range(1, 6)])
    df1 = _make_df([f"2024-01-{d:02d}" for d in range(1, 6)])

    class StubClockStrat(bt.Strategy):
        def __init__(self):
            self._clock = LineSeriesStub(self.datas[1], slave=False)
            self.addminperiod(4)

    c1 = bt.Cerebro()
    c1.adddata(bt.feeds.PandasData(dataname=df0))
    c1.adddata(bt.feeds.PandasData(dataname=df1))
    c1.addstrategy(StubClockStrat)
    st_stub = c1.run()[0]
    assert st_stub._minperiods == [1, 4]

    class MinimalClock:
        pass

    class MinClockStrat(bt.Strategy):
        def __init__(self):
            self.addminperiod(3)

    c2 = bt.Cerebro()
    c2.adddata(bt.feeds.PandasData(dataname=df0))
    c2.adddata(bt.feeds.PandasData(dataname=df1))
    c2.addstrategy(MinClockStrat)
    st_min = c2.run()[0]
    st_min._clock = MinimalClock()
    st_min._periodset()
    assert st_min._minperiods == [3, 1]

    st_min._clock = object()
    st_min._periodset()
    assert st_min._minperiods == [1, 1]
    assert st_min._minperiod == 3


@pytest.mark.parametrize("runonce", [True, False])
def test_09_cheat_on_open_exact_event_sequence(runonce: bool) -> None:
    """Scenario 9: Single feed 6 bars, addminperiod(3), cheat_on_open=True.
    Open dispatch reads prior-cycle _minperstatus, so bar 3 fires prenext_open -> nextstart -> next,
    and bar 4 fires nextstart_open -> next_open -> next.
    """
    events: list[tuple[str, int]] = []

    class S(bt.Strategy):
        def __init__(self):
            self.addminperiod(3)

        def prenext_open(self):
            events.append(("prenext_open", len(self.data)))

        def nextstart_open(self):
            events.append(("nextstart_open", len(self.data)))
            super().nextstart_open()

        def next_open(self):
            events.append(("next_open", len(self.data)))

        def prenext(self):
            events.append(("prenext", len(self.data)))

        def nextstart(self):
            events.append(("nextstart", len(self.data)))
            super().nextstart()

        def next(self):
            events.append(("next", len(self.data)))

    c = bt.Cerebro(cheat_on_open=True)
    df = _make_df([f"2024-01-{d:02d}" for d in range(1, 7)])
    c.adddata(bt.feeds.PandasData(dataname=df))
    c.addstrategy(S)
    c.run(runonce=runonce)

    assert events == [
        ("prenext_open", 1),
        ("prenext", 1),
        ("prenext_open", 2),
        ("prenext", 2),
        ("prenext_open", 3),
        ("nextstart", 3),
        ("next", 3),
        ("nextstart_open", 4),
        ("next_open", 4),
        ("next", 4),
        ("next_open", 5),
        ("next", 5),
        ("next_open", 6),
        ("next", 6),
    ]


@pytest.mark.parametrize("runonce", [True, False])
def test_10_period_api_combinations_and_multidata_threshold_plateau(runonce: bool) -> None:
    """Scenario 10: setminperiod / multiple addminperiod / incminperiod combinations + multi-data plateau."""
    first_next_bar: list[int] = []

    class SCombo(bt.Strategy):
        def __init__(self):
            self.setminperiod(10)
            self.incminperiod(5)

        def next(self):
            first_next_bar.append(len(self.data))

    df18 = _make_df([f"2024-01-{d:02d}" for d in range(1, 19)])
    c1 = bt.Cerebro()
    c1.adddata(bt.feeds.PandasData(dataname=df18))
    c1.addstrategy(SCombo)
    st1 = c1.run(runonce=runonce)[0]
    assert st1._user_minperiod == 15
    assert st1._minperiod == 15
    assert st1.lines.datetime._minperiod == 6
    assert st1._minperiods == [15]
    assert first_next_bar == [15, 16, 17, 18]

    class SMultiAdd(bt.Strategy):
        def __init__(self):
            self.sma = bt.indicators.SMA(self.data, period=4)
            self.addminperiod(3)
            self.addminperiod(5)  # 1 + (3-1) + (5-1) = 7

    c2 = bt.Cerebro()
    c2.adddata(bt.feeds.PandasData(dataname=df18))
    c2.addstrategy(SMultiAdd)
    st2 = c2.run(runonce=runonce)[0]
    assert st2._user_minperiod == 7
    assert st2._minperiod == 7
    assert st2._minperiods == [7]

    # Multi-data threshold plateau: fast feed advances while slow feed sits at exact minperiod=2
    plateau_events: list[tuple[str, int, int]] = []

    class SPlateau(bt.Strategy):
        def __init__(self):
            self.sma_slow = bt.indicators.SMA(self.datas[1], period=2)

        def prenext(self):
            plateau_events.append(("prenext", len(self.datas[0]), len(self.datas[1])))

        def nextstart(self):
            plateau_events.append(("nextstart", len(self.datas[0]), len(self.datas[1])))
            super().nextstart()

        def next(self):
            plateau_events.append(("next", len(self.datas[0]), len(self.datas[1])))

    df_fast = _make_df(["2024-01-01", "2024-01-02", "2024-01-03", "2024-01-04", "2024-01-05"])
    df_slow = _make_df(["2024-01-01", "2024-01-02", "2024-01-05"])
    c3 = bt.Cerebro()
    c3.adddata(bt.feeds.PandasData(dataname=df_fast))
    c3.adddata(bt.feeds.PandasData(dataname=df_slow))
    c3.addstrategy(SPlateau)
    st3 = c3.run(runonce=runonce)[0]
    assert st3._minperiods == [1, 2]
    assert ("prenext", 1, 1) in plateau_events
    assert ("nextstart", 2, 2) in plateau_events
    assert ("next", 5, 3) in plateau_events
