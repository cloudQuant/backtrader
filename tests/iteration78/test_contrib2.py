import math
import random

import backtrader as bt
import pandas as pd
import pytest

from backtrader.indicators.contrib.trvi_indicator import RollingWeightedAverage


def frame(values, times=None, volume=None, real=None):
    n = len(values)
    return pd.DataFrame(
        {
            "open": values,
            "high": [v + 1 for v in values],
            "low": [v - 1 for v in values],
            "close": values,
            "volume": volume or [1.0] * n,
            "openinterest": real or [10.0] * n,
        },
        index=pd.to_datetime(times) if times else pd.date_range("2020-01-01", periods=n),
    )


def execute(df, cls, params=None, *, once=False, exactbars=0, replay=False, compression=1):
    class Strategy(bt.Strategy):
        def __init__(self):
            self.ind = cls(self.data, **(params or {}))
            self.rows = []

        def next(self):
            self.rows.append((len(self.data), *(line[0] for line in self.ind.lines)))

    cerebro = bt.Cerebro(stdstats=False, exactbars=exactbars)
    feed = bt.feeds.PandasData(
        dataname=df,
        timeframe=bt.TimeFrame.Seconds if replay else bt.TimeFrame.Days,
        compression=compression,
    )
    if replay:
        cerebro.replaydata(feed, timeframe=bt.TimeFrame.Minutes)
    else:
        cerebro.adddata(feed)
    cerebro.addstrategy(Strategy)
    return cerebro.run(runonce=once)[0].rows


def same(a, b):
    assert len(a) == len(b)
    for ar, br in zip(a, b):
        assert len(ar) == len(br)
        for x, y in zip(ar, br):
            if math.isnan(x):
                assert math.isnan(y)
            else:
                assert x == pytest.approx(y)


def test_timeline_cross_date_missing_end_and_replay_revision():
    cls = bt.ind.TimeLine
    df = frame([100.0, 200.0], ["2020-01-01 14:59", "2020-01-02 09:00"])
    assert [r[1] for r in execute(df, cls)] == [100.0, 200.0]
    same(execute(df, cls), execute(df, cls, once=True))
    df = frame(
        [100.0, 200.0, 300.0, 400.0],
        [
            "2020-01-01 14:59:01",
            "2020-01-01 15:00:01",
            "2020-01-01 15:00:02",
            "2020-01-01 15:01:01",
        ],
    )
    assert [r[1] for r in execute(df, cls, replay=True)] == [100.0, 150.0, 200.0, 400.0]
    same(execute(df, cls, replay=True), execute(df, cls, replay=True, once=True))
    assert [r[1] for r in execute(df, cls, {"day_end_time": (14, 59, 0)}, replay=True)] == [
        100.0,
        200.0,
        300.0,
        350.0,
    ]


def test_kalman_revision_matches_single_update_and_next_bar():
    times = [
        "2020-01-01 09:00:01",
        "2020-01-01 09:01:01",
        "2020-01-01 09:02:01",
        "2020-01-01 09:03:02",
        "2020-01-01 09:04:01",
    ]
    a = frame([100.0, 101.0, 102.0, 103.0, 104.0], times)
    b = frame(
        [100.0, 101.0, 102.0, 130.0, 103.0, 104.0], times[:3] + ["2020-01-01 09:03:01"] + times[3:]
    )
    # The provisional close differs, but the replayed bar's final OHLC must
    # be the same in both paths (high/low in a replay bar retain extremes).
    a.iloc[3, a.columns.get_loc("open")] = 103.0
    a.iloc[3, a.columns.get_loc("high")] = 130.0
    a.iloc[3, a.columns.get_loc("low")] = 100.0
    for i in (3, 4):
        b.iloc[i, b.columns.get_loc("open")] = 103.0
        b.iloc[i, b.columns.get_loc("high")] = 130.0
        b.iloc[i, b.columns.get_loc("low")] = 100.0
    for cls in (bt.ind.KalmanFilterLine, bt.ind.KalmanFilterCandleIndicator):
        single, revised = execute(a, cls, replay=True), execute(b, cls, replay=True)
        same(single[-2:], revised[-2:])
        same(execute(a, cls), execute(a, cls, once=True))


def test_candle_stop_full_shifted_window_and_exactbars():
    df = frame([float(i) for i in range(1, 31)])
    p = {"up_trail_periods": 3, "up_trail_shift": 2, "dn_trail_periods": 2, "dn_trail_shift": 1}
    rows = execute(df, bt.ind.CandleStopColor, p)
    assert rows[0] == (5, 3.0, 4.0, 2.0)
    same(rows, execute(df, bt.ind.CandleStopColor, p, exactbars=1))
    same(rows, execute(df, bt.ind.CandleStopColor, p, once=True))
    for key, val in [("up_trail_periods", 0), ("dn_trail_shift", -1)]:
        with pytest.raises(ValueError):
            execute(df, bt.ind.CandleStopColor, {key: val})


@pytest.mark.parametrize("mode", ["sma", "ema", "smma", "lwma"])
def test_coppock_zero_nan_and_recovery_in_both_modes(mode):
    values = [100.0] * 80
    values[25:27] = [0.0, 0.0]
    df = frame(values)
    p = {"roc1_period": 3, "roc2_period": 4, "xma_period": 3, "xma_method": mode}
    a = execute(df, bt.ind.ColorCoppockIndicator, p)
    b = execute(df, bt.ind.ColorCoppockIndicator, p, once=True)
    same(a, b)
    assert any(math.isnan(row[1]) for row in a if 29 <= row[0] <= 34)
    assert a[-1][1] == pytest.approx(0.0, abs=1e-7)


def test_trvi_weight_and_real_volume_source():
    average = RollingWeightedAverage(3)
    assert [average.update(x) for x in (1, 2, 9)] == pytest.approx([1.0, 5 / 3, 32 / 6])
    values = [100.0 + (i % 7) for i in range(60)]
    real = [1.0 + (i % 11) for i in range(60)]
    df1 = frame(values, volume=[1.0] * 60, real=real)
    df2 = frame(values, volume=[1000.0 + i for i in range(60)], real=real)
    # Price movement varies to make the numerator nontrivial.
    for df in (df1, df2):
        df["open"] = [v - (i % 3) for i, v in enumerate(values)]
    p = {"period": 3, "volume_type": "real"}
    same(execute(df1, bt.ind.TRVIIndicator, p), execute(df2, bt.ind.TRVIIndicator, p))
    same(execute(df1, bt.ind.TRVIIndicator, p), execute(df1, bt.ind.TRVIIndicator, p, once=True))
    assert execute(df1, bt.ind.TRVIIndicator, {"period": 3, "volume_type": "tick"}) != execute(
        df2, bt.ind.TRVIIndicator, {"period": 3, "volume_type": "tick"}
    )
    downstream = {"fast_rvi": 3, "slow_trvi": 3, "signal_xma": 3, "volume_type": "real"}
    same(
        execute(df1, bt.ind.ColorRMACDIndicator, downstream),
        execute(df2, bt.ind.ColorRMACDIndicator, downstream),
    )


def test_xma_first_complete_window_in_both_modes():
    values = [float(i + 20) for i in range(40)]
    df = frame(values)
    p = {"up_period": 2, "dn_period": 2, "x_length": 3}
    a = execute(df, bt.ind.XmaIchimoku, p)
    same(a, execute(df, bt.ind.XmaIchimoku, p, once=True))
    same(a, execute(df, bt.ind.XmaIchimoku, p, exactbars=1))
    # At bar 10 the last three 2-bar midpoints are 26.5, 27.5, 28.5.
    assert a[0] == pytest.approx((10.0, 27.5))
    assert a[1] == pytest.approx((11.0, 28.5))


def test_rounding_uses_price_units_not_feed_compression():
    df = frame([100.0 + i * 0.2 for i in range(60)])
    cls = bt.ind.MARoundingChannelIndicator
    p = {"xlength": 2, "atr_period": 2, "ma_round": 10000}
    a = execute(df, cls, p, compression=1)
    same(a, execute(df, cls, p, compression=5))
    b = execute(df, cls, {**p, "ma_round": 1})
    assert any(x[1] != y[1] for x, y in zip(a, b))
    same(a, execute(df, cls, {**p, "point": 0.01}))
    with pytest.raises(ValueError):
        execute(df, cls, {**p, "point": 0})


def test_f2a_latch_same_in_segmented_runonce():
    rng = random.Random(2)
    x = []
    value = 100.0
    for _ in range(100):
        value += rng.choice([-3, -1, 0, 1, 3])
        x.append(value)
    df = frame(x)
    p = {"ma_filtr": 2, "ma_fast": 3, "ma_slow": 5}
    a = execute(df, bt.ind.F2aAOIndicator, p)
    same(a, execute(df, bt.ind.F2aAOIndicator, p, once=True))
    signals = [1 if r[2] else -1 for r in a if r[1] or r[2]]
    assert signals and all(a != b for a, b in zip(signals, signals[1:]))


def test_vinin_smoothing_methods_against_independent_scores():
    values = [100 + math.sin(i * 0.3) * 8 + i * 0.03 for i in range(100)]
    df = frame(values)
    scores = []
    for i, close in enumerate(values):
        if i >= 5:
            scores.append(
                100
                * sum(1 if close > sum(values[i - p + 1 : i + 1]) / p else -1 for p in (2, 4, 6))
                / 3
            )
        else:
            scores.append(math.nan)
    outputs = {}
    for mode in ("sma", "ema", "smma", "wma"):
        p = {"ma_method2": mode, "length1": 2, "ma_step": 2, "ma_count": 3, "length2": 4}
        a = execute(df, bt.ind.VininITrendIndicator, p)
        same(a, execute(df, bt.ind.VininITrendIndicator, p, once=True))
        same(a, execute(df, bt.ind.VininITrendIndicator, p, exactbars=1))
        expected = {}
        prev = None
        for i in range(8, len(values)):
            window = scores[i - 3 : i + 1]
            if mode == "sma":
                v = sum(window) / 4
            elif mode == "wma":
                v = sum(j * x for j, x in enumerate(window, 1)) / 10
            else:
                alpha = 0.4 if mode == "ema" else 0.25
                v = sum(window) / 4 if prev is None else prev + alpha * (scores[i] - prev)
            expected[i + 1] = v
            prev = v
        for length, value in a:
            assert value == pytest.approx(expected[length])
        outputs[mode] = [r[1] for r in a]
    assert outputs["sma"] != outputs["ema"] != outputs["smma"] != outputs["wma"]


def test_vinin_missing_price_requires_a_new_complete_score_window():
    values = [100 + math.sin(i * 0.3) * 8 for i in range(80)]
    values[40] = float("nan")
    df = frame(values)
    p = {
        "ma_method1": "sma",
        "ma_method2": "sma",
        "length1": 2,
        "ma_step": 2,
        "ma_count": 3,
        "length2": 4,
    }
    a = execute(df, bt.ind.VininITrendIndicator, p)
    same(a, execute(df, bt.ind.VininITrendIndicator, p, once=True))
    by_bar = {int(length): value for length, value in a}
    assert math.isnan(by_bar[41])
    assert math.isnan(by_bar[49])
    assert math.isfinite(by_bar[50])


def test_three_line_break_preserves_documented_direction_contract():
    data = frame([10.0, 11.0, 12.0, 13.0, 9.0, 8.0, 10.0, 14.0, 15.0])
    rows = execute(data, bt.ind.ThreeLineBreakIndicator, {"lines_break": 2})
    # Starting bullish, a low below the preceding two lows turns bearish;
    # a subsequent high above the preceding two highs returns bullish.
    assert [(int(r[0]), r[1]) for r in rows] == [
        (4, 0.0),
        (5, 1.0),
        (6, 1.0),
        (7, 0.0),
        (8, 0.0),
        (9, 0.0),
    ]
    same(rows, execute(data, bt.ind.ThreeLineBreakIndicator, {"lines_break": 2}, once=True))
