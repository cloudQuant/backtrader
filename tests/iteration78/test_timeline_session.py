"""Wall-clock session boundaries for TimeLine, including revised replay bars."""

import backtrader as bt
import pandas as pd
import pytest


def run_timeline(times, values, *, runonce, replay=False):
    frame = pd.DataFrame(
        {name: values for name in ("open", "high", "low", "close", "volume")},
        index=pd.to_datetime(times),
    )

    class S(bt.Strategy):
        def __init__(self):
            self.timeline = bt.ind.TimeLine(self.data)
            self.values = []

        def next(self):
            self.values.append(self.timeline[0])

    c = bt.Cerebro(stdstats=False)
    data = bt.feeds.PandasData(
        dataname=frame, timeframe=bt.TimeFrame.Seconds if replay else bt.TimeFrame.Minutes
    )
    if replay:
        c.replaydata(data, timeframe=bt.TimeFrame.Minutes)
    else:
        c.adddata(data)
    c.addstrategy(S)
    return c.run(runonce=runonce)[0].values


@pytest.mark.parametrize("runonce", [True, False])
def test_night_to_morning_in_same_wall_clock_window(runonce):
    times = [
        "2024-06-03 14:55",
        "2024-06-03 15:00",
        "2024-06-03 21:00",
        "2024-06-03 23:59",
        "2024-06-04 00:01",
        "2024-06-04 09:00",
        "2024-06-04 15:00",
        "2024-06-04 21:00",
    ]
    values = [10.0, 20.0, 100.0, 200.0, 300.0, 400.0, 500.0, 600.0]
    assert run_timeline(times, values, runonce=runonce) == pytest.approx(
        [10.0, 15.0, 100.0, 150.0, 200.0, 250.0, 300.0, 600.0]
    )


@pytest.mark.parametrize("runonce", [True, False])
def test_missing_end_bar_resets_after_boundary(runonce):
    times = [
        "2024-06-03 14:55",
        "2024-06-03 21:00",
        "2024-06-04 09:00",
        "2024-06-04 14:55",
        "2024-06-05 09:00",
    ]
    assert run_timeline(
        times, [10.0, 100.0, 200.0, 300.0, 400.0], runonce=runonce
    ) == pytest.approx([10.0, 100.0, 150.0, 200.0, 400.0])


def test_weekend_gap_uses_wall_clock_not_assumed_exchange_calendar():
    assert run_timeline(
        ["2024-06-07 21:00", "2024-06-10 09:00"], [100.0, 200.0], runonce=False
    ) == pytest.approx([100.0, 200.0])


@pytest.mark.parametrize("runonce", [True, False])
def test_replay_replaces_same_bar_both_sides_of_missing_end_boundary(runonce):
    times = [
        "2024-06-03 14:58:01",
        "2024-06-03 14:59:01",
        "2024-06-03 14:59:30",
        "2024-06-03 21:00:01",
        "2024-06-03 21:00:30",
        "2024-06-03 21:01:01",
    ]
    assert run_timeline(
        times, [100.0, 200.0, 300.0, 400.0, 500.0, 600.0], runonce=runonce, replay=True
    ) == pytest.approx([100.0, 150.0, 200.0, 400.0, 500.0, 550.0])
