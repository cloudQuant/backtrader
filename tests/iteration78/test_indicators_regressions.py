"""Independent numerical regressions for the iteration 78 indicator repairs."""
import math
import operator

import pandas as pd
import pytest

import backtrader as bt


VALUES = [1, 2, 3, 4, 7, 10, 11, 9, 8, 5, 7, 12, 15, 14, 13]


def run(strategy, values=VALUES, runonce=False):
    data = pd.DataFrame(
        {"open": [0.0] * len(values), "high": values, "low": [0.0] * len(values),
         "close": values, "volume": [1.0] * len(values)},
        index=pd.date_range("2020-01-01", periods=len(values)),
    )
    cerebro = bt.Cerebro(runonce=runonce, stdstats=False)
    cerebro.adddata(bt.feeds.PandasData(dataname=data))
    cerebro.addstrategy(strategy)
    return cerebro.run()[0]


def ema(values, period):
    result = [math.nan] * (period - 1)
    result.append(sum(values[:period]) / period)
    alpha = 2 / (period + 1)
    for value in values[period:]:
        result.append(result[-1] * (1 - alpha) + value * alpha)
    return result


@pytest.mark.parametrize("runonce", [False, True])
def test_nested_smoothing_and_reduce(runonce):
    class Strategy(bt.Strategy):
        def __init__(self):
            self.sma = bt.ind.SMA(self.data.close, period=3)
            self.smooth = bt.ind.ExponentialSmoothing(self.sma, period=3)
            self.implicit = bt.ind.ReduceN(operator.add, period=2, initializer=10)
            self.explicit = bt.ind.ReduceN(self.data.close, operator.add, period=2, initializer=-2)
    result = run(Strategy, runonce=runonce)
    smas = [sum(VALUES[i - 2:i + 1]) / 3 for i in range(2, len(VALUES))]
    assert list(result.smooth.array)[4:] == pytest.approx(ema(smas, 3)[2:])
    assert list(result.implicit.array)[1:] == pytest.approx(
        [10 + VALUES[i - 1] + VALUES[i] for i in range(1, len(VALUES))])
    assert list(result.explicit.array)[1:] == pytest.approx(
        [-2 + VALUES[i - 1] + VALUES[i] for i in range(1, len(VALUES))])


@pytest.mark.parametrize("runonce", [False, True])
def test_cross_and_dpo_formula(runonce):
    class Strategy(bt.Strategy):
        def __init__(self):
            self.up = bt.ind.CrossUp(self.data.close, self.data.open)
            self.down = bt.ind.CrossDown(self.data.close, self.data.open)
            self.dpo = bt.ind.DPO(self.data.close, period=4)
    values = [-1, 0, 1, 2, 1, 0, -1, -2, 1]
    result = run(Strategy, values, runonce=runonce)
    up, down = list(result.up.array), list(result.down.array)
    assert up[2] == 1.0
    assert sum(up[1:]) == 2.0
    assert sum(down[1:]) == 1.0
    dpo = list(result.dpo.array)
    assert math.isnan(dpo[5])
    assert dpo[6] == pytest.approx(values[6] - sum(values[:4]) / 4)


@pytest.mark.parametrize("runonce", [False, True])
def test_weighted_standard_deviation_and_large_base(runonce):
    values = [1_000_000_000 + x for x in VALUES]
    class Strategy(bt.Strategy):
        def __init__(self):
            self.sma = bt.ind.StdDev(self.data.close, period=3)
            self.wma = bt.ind.StdDev(self.data.close, period=3, movav=bt.ind.WMA)
    result = run(Strategy, values, runonce)
    expected_sma = []
    expected_wma = []
    for i in range(2, len(values)):
        window = [x - 1_000_000_000 for x in values[i-2:i+1]]
        mean = sum(window) / 3
        expected_sma.append(math.sqrt(sum((x - mean) ** 2 for x in window) / 3))
        mean = sum(x*w for x, w in zip(window, (1, 2, 3), strict=True)) / 6
        expected_wma.append(math.sqrt(sum(w*(x-mean)**2 for x, w in zip(window, (1, 2, 3), strict=True)) / 6))
    assert list(result.sma.array)[2:] == pytest.approx(expected_sma)
    assert list(result.wma.array)[2:] == pytest.approx(expected_wma)


@pytest.mark.parametrize("runonce", [False, True])
def test_hadelta_and_nested_macd_and_trix_seeds(runonce):
    class Strategy(bt.Strategy):
        def __init__(self):
            self.ha = bt.ind.HaDelta(self.data, period=3, autoheikin=False, movav=bt.ind.EMA)
            source = bt.ind.SMA(self.data.close, period=3)
            self.macd = bt.ind.MACD(source, period_me1=2, period_me2=4, period_signal=3)
            self.trix = bt.ind.TrixSignal(self.data.close, period=3, sigperiod=3)
    result = run(Strategy, runonce=runonce)
    assert list(result.ha.smoothed.array)[2:] == pytest.approx(ema(VALUES, 3)[2:])
    macd = list(result.macd.macd.array)
    signal = list(result.macd.signal.array)
    assert math.isnan(signal[6])
    assert signal[7] == pytest.approx(sum(macd[5:8]) / 3)
    trix = list(result.trix.trix.array)
    tsignal = list(result.trix.signal.array)
    assert math.isnan(tsignal[8])
    assert tsignal[9] == pytest.approx(sum(trix[7:10]) / 3)

@pytest.mark.parametrize("runonce", [False, True])
def test_kst_uses_selected_signal_average(runonce):
    class Strategy(bt.Strategy):
        def __init__(self):
            self.kst = bt.ind.KST(self.data.close, rp1=1, rp2=2, rp3=3, rp4=4,
                                  rma1=2, rma2=2, rma3=2, rma4=2,
                                  rsignal=3, _smovav=bt.ind.EMA)
    result = run(Strategy, runonce=runonce)
    kst = list(result.kst.kst.array)
    signal = list(result.kst.signal.array)
    valid = next(i for i, value in enumerate(kst) if math.isfinite(value))
    assert signal[valid + 2] == pytest.approx(sum(kst[valid:valid + 3]) / 3)
    assert signal[valid + 3:] == pytest.approx(ema(kst[valid:], 3)[3:])


@pytest.mark.parametrize("runonce", [False, True])
def test_directional_indicators_are_zero_for_flat_market(runonce):
    class Strategy(bt.Strategy):
        def __init__(self):
            self.plus = bt.ind.PlusDirectionalIndicator(self.data, period=3)
            self.minus = bt.ind.MinusDirectionalIndicator(self.data, period=3)
    # Constant high/low/close and open imply zero true range.
    class FlatStrategy(Strategy):
        pass
    values = [100.0] * 12
    data = pd.DataFrame(dict.fromkeys(("open", "high", "low", "close", "volume"), values),
                        index=pd.date_range("2020-01-01", periods=len(values)))
    cerebro = bt.Cerebro(runonce=runonce, stdstats=False)
    cerebro.adddata(bt.feeds.PandasData(dataname=data))
    cerebro.addstrategy(FlatStrategy)
    result = cerebro.run()[0]
    assert list(result.plus.array)[-1] == 0.0
    assert list(result.minus.array)[-1] == 0.0

@pytest.mark.parametrize("runonce", [False, True])
def test_ols_transformation_waits_for_full_spread_window(runonce):
    pytest.importorskip("statsmodels")
    x = [1, 2, 4, 3, 5, 8, 7, 9, 12, 11]
    y = [3, 3, 7, 6, 8, 13, 15, 14, 20, 19]
    class Strategy(bt.Strategy):
        def __init__(self):
            self.transform = bt.ind.OLS_TransformationN(self.data0, self.data1, period=3)
    cerebro = bt.Cerebro(runonce=runonce, stdstats=False)
    for values in (y, x):
        frame = pd.DataFrame(dict.fromkeys(("open", "high", "low", "close", "volume"), values),
                             index=pd.date_range("2020-01-01", periods=len(values)))
        cerebro.adddata(bt.feeds.PandasData(dataname=frame))
    cerebro.addstrategy(Strategy)
    result = cerebro.run()[0].transform
    assert result.slint.p.period == 3
    spreads = []
    for i in range(2, len(x)):
        xs, ys = x[i-2:i+1], y[i-2:i+1]
        xm, ym = sum(xs)/3, sum(ys)/3
        slope = sum((a-xm)*(b-ym) for a,b in zip(xs,ys, strict=True)) / sum((a-xm)**2 for a in xs)
        spreads.append(y[i] - (slope * x[i] + ym - slope*xm))
    assert list(result.spread.array)[2:] == pytest.approx(spreads, abs=1e-12)
    means = [sum(spreads[i-2:i+1])/3 for i in range(2,len(spreads))]
    assert list(result.spread_mean.array)[4:] == pytest.approx(means, abs=1e-12)

@pytest.mark.parametrize("runonce", [False, True])
def test_cross_with_numeric_threshold(runonce):
    class Strategy(bt.Strategy):
        def __init__(self):
            self.up = bt.ind.CrossUp(self.data.close, 3.0)
    result = run(Strategy, runonce=runonce)
    assert list(result.up.array)[3] == 1.0

@pytest.mark.parametrize("runonce", [False, True])
def test_standard_deviation_remains_stable_after_large_level_shift(runonce):
    values = [1.0, 2.0, 10**16, 10**16 + 2, 10**16 + 4, 10**16 + 6]
    class Strategy(bt.Strategy):
        def __init__(self):
            self.sma = bt.ind.StdDev(self.data.close, period=3)
            self.wma = bt.ind.StdDev(self.data.close, period=3, movav=bt.ind.WMA)
    result = run(Strategy, values, runonce)
    assert list(result.sma.array)[-1] == pytest.approx(math.sqrt(8 / 3))
    assert list(result.wma.array)[-1] == pytest.approx(math.sqrt(20 / 9))

@pytest.mark.parametrize("runonce", [False, True])
def test_sma_stddev_resumes_after_missing_full_window(runonce):
    values = [1, 2, 3, float("nan"), 5, 6, 7, 8]
    class Strategy(bt.Strategy):
        def __init__(self):
            self.std = bt.ind.StdDev(self.data.close, period=3)
            self.expstd = bt.ind.StdDev(self.data.close, period=3, movav=bt.ind.EMA)
    result = run(Strategy, values, runonce)
    assert math.isnan(result.expstd.array[-1])
    assert math.isnan(result.std.array[3])
    assert math.isnan(result.std.array[5])
    assert result.std.array[6] == pytest.approx(math.sqrt(2/3))

@pytest.mark.parametrize("runonce", [False, True])
def test_ema_standard_deviation_stable_long_after_large_level_shift(runonce):
    values = [1.0, 2.0, 3.0] + [1e16] * 100
    class Strategy(bt.Strategy):
        def __init__(self):
            self.std = bt.ind.StdDev(self.data.close, period=3, movav=bt.ind.EMA)
    result = run(Strategy, values, runonce)
    mean, variance = 2.0, 2 / 3
    for value in values[3:]:
        delta = value - mean
        variance = 0.5 * (variance + 0.5 * delta * delta)
        mean += 0.5 * delta
    assert result.std.array[-1] == pytest.approx(math.sqrt(variance))

@pytest.mark.parametrize("runonce", [False, True])
def test_configured_custom_average_is_used_by_hadelta_and_kst(runonce):
    class CustomWMA(bt.ind.WMA):
        pass
    class Strategy(bt.Strategy):
        def __init__(self):
            self.ha = bt.ind.HaDelta(self.data, period=3, autoheikin=False, movav=CustomWMA)
            self.kst = bt.ind.KST(self.data.close, rp1=1, rp2=2, rp3=3, rp4=4,
                                  rma1=2, rma2=2, rma3=2, rma4=2,
                                  rsignal=3, _smovav=CustomWMA)
    result = run(Strategy, runonce=runonce)
    weighted = lambda seq: sum(value * weight for value, weight in zip(seq, (1, 2, 3), strict=True)) / 6
    assert list(result.ha.smoothed.array)[2:] == pytest.approx(
        [weighted(VALUES[i-2:i+1]) for i in range(2, len(VALUES))])
    kst = list(result.kst.kst.array)
    valid = next(i for i, value in enumerate(kst) if math.isfinite(value))
    assert list(result.kst.signal.array)[valid + 2:] == pytest.approx(
        [weighted(kst[i-2:i+1]) for i in range(valid + 2, len(kst))])


def test_hadelta_and_macd_with_bounded_buffers():
    class Strategy(bt.Strategy):
        def __init__(self):
            self.ha = bt.ind.HaDelta(self.data, period=3, autoheikin=False, movav=bt.ind.EMA)
            self.macd = bt.ind.MACD(bt.ind.SMA(self.data.close, period=3),
                                    period_me1=2, period_me2=4, period_signal=3)
            self.observed = []
        def next(self):
            self.observed.append((len(self), self.ha.smoothed[0], self.macd.signal[0]))
    frame = pd.DataFrame({"open": [0.0] * len(VALUES), "high": VALUES,
                          "low": [0.0] * len(VALUES), "close": VALUES,
                          "volume": [1.0] * len(VALUES)},
                         index=pd.date_range("2020-01-01", periods=len(VALUES)))
    cerebro = bt.Cerebro(exactbars=1, stdstats=False)
    cerebro.adddata(bt.feeds.PandasData(dataname=frame))
    cerebro.addstrategy(Strategy)
    strategy = cerebro.run()[0]
    assert strategy.observed
    expected = ema(VALUES, 3)
    for length, ha_value, macd_value in strategy.observed:
        assert ha_value == pytest.approx(expected[length - 1])
        assert math.isfinite(macd_value)

@pytest.mark.parametrize("runonce", [False, True])
def test_external_mean_is_respected(runonce):
    values = [1_000_000 + value for value in VALUES]
    class Strategy(bt.Strategy):
        def __init__(self):
            self.mean = bt.ind.SMA(self.data.close, period=3)
            self.std = bt.ind.StdDev(self.data.close, self.mean, period=3)
    result = run(Strategy, values, runonce)
    for i in range(result.std._minperiod - 1, len(values)):
        window = [value - 1_000_000 for value in values[i-2:i+1]]
        avg = sum(window) / 3
        assert result.std.array[i] == pytest.approx(
            math.sqrt(sum((value-avg)**2 for value in window) / 3), abs=1e-9)


def test_exponential_smoothing_segmented_batch_preserves_previous_state():
    class Strategy(bt.Strategy):
        def __init__(self):
            self.smooth = bt.ind.ExponentialSmoothing(bt.ind.SMA(self.data.close, period=3),
                                                     period=3)
    result = run(Strategy, runonce=True)
    line = result.smooth
    expected = list(line.array)
    for index in range(5, len(line.array)):
        line.array[index] = float("nan")
    line.once(5, 8)
    line.once(8, len(line.array))
    assert list(line.array)[4:] == pytest.approx(expected[4:])

@pytest.mark.parametrize("runonce", [False, True])
def test_subclassed_weighted_average_remains_stable_after_level_shift(runonce):
    class CustomWMA(bt.ind.WMA):
        @staticmethod
        def stddev_weights(period):
            return range(1, period + 1)
        def next(self):
            return super().next()
        def once(self, start, end):
            return super().once(start, end)
    values = [1.0, 2.0, 3.0, 1e16, 1e16 + 2, 1e16 + 4, 1e16 + 6]
    class Strategy(bt.Strategy):
        def __init__(self):
            self.std = bt.ind.StdDev(self.data.close, period=3, movav=CustomWMA)
    result = run(Strategy, values, runonce)
    assert result.std.array[-1] == pytest.approx(math.sqrt(20 / 9))

@pytest.mark.parametrize("runonce", [False, True])
def test_ema_standard_deviation_handles_entirely_missing_source(runonce):
    class Strategy(bt.Strategy):
        def __init__(self):
            self.std = bt.ind.StdDev(self.data.close, period=3, movav=bt.ind.EMA)
    result = run(Strategy, [float("nan")] * 8, runonce)
    assert math.isnan(result.std.array[-1])


def test_unknown_custom_stddev_average_is_rejected_with_adaptation_help():
    class UndeclaredWMA(bt.ind.WMA):
        pass
    class Strategy(bt.Strategy):
        def __init__(self):
            self.std = bt.ind.StdDev(self.data.close, period=3, movav=UndeclaredWMA)
    with pytest.raises(TypeError, match=r"stddev_weights\(period\).*stddev_alpha"):
        run(Strategy)


@pytest.mark.parametrize("name,declaration,error", [
    ("stddev_weights", [True, 1, 2], TypeError),
    ("stddev_weights", [1, -1, 2], ValueError),
    ("stddev_weights", [1, float("nan"), 2], ValueError),
    ("stddev_weights", [1, float("inf"), 2], ValueError),
    ("stddev_weights", [0, 0, 0], ValueError),
    ("stddev_weights", [1, 2], ValueError),
    ("stddev_alpha", True, TypeError),
    ("stddev_alpha", float("nan"), ValueError),
    ("stddev_alpha", float("inf"), ValueError),
    ("stddev_alpha", 0, ValueError),
    ("stddev_alpha", 1.1, ValueError),
])
def test_custom_stddev_contract_validation(name, declaration, error):
    from backtrader.indicators.deviation import _stddev_kernel
    average = type("InvalidAverage", (), {name: staticmethod(lambda period: declaration)})
    with pytest.raises(error):
        _stddev_kernel(average, 3)


def test_custom_stddev_cannot_declare_two_kernels():
    from backtrader.indicators.deviation import _stddev_kernel
    class InvalidAverage:
        @staticmethod
        def stddev_weights(period):
            return [1] * period
        @staticmethod
        def stddev_alpha(period):
            return 0.5
    with pytest.raises(TypeError, match="exactly one"):
        _stddev_kernel(InvalidAverage, 3)


@pytest.mark.parametrize("runonce", [False, True])
def test_custom_stddev_recursive_kernel_matches_stable_reference(runonce):
    class ExplicitEMA(bt.ind.EMA):
        @staticmethod
        def stddev_alpha(period):
            return 2 / (period + 1)
        def next(self):
            return super().next()
        def once(self, start, end):
            return super().once(start, end)
    values = [1.0, 2.0, 3.0] + [1e16] * 100
    class Strategy(bt.Strategy):
        def __init__(self):
            self.std = bt.ind.StdDev(self.data.close, period=3, movav=ExplicitEMA)
    result = run(Strategy, values, runonce)
    mean, variance = 2.0, 2/3
    for value in values[3:]:
        delta = value - mean
        variance = 0.5 * (variance + 0.5 * delta**2)
        mean += 0.5 * delta
    assert result.std.array[-1] == pytest.approx(math.sqrt(variance))


@pytest.mark.parametrize("runonce", [False, True])
def test_external_mean_uses_difference_of_second_moments(runonce):
    values = [2.0, 4.0, 6.0, 8.0]
    frame = pd.DataFrame({"open": [1.0] * len(values), "high": values,
                          "low": values, "close": values, "volume": values},
                         index=pd.date_range("2020-01-01", periods=len(values)))
    class Strategy(bt.Strategy):
        def __init__(self):
            self.std = bt.ind.StdDev(self.data.close, self.data.open, period=3)
    cerebro = bt.Cerebro(runonce=runonce, stdstats=False)
    cerebro.adddata(bt.feeds.PandasData(dataname=frame))
    cerebro.addstrategy(Strategy)
    result = cerebro.run()[0]
    assert result.std.array[2] == pytest.approx(math.sqrt((4 + 16 + 36) / 3 - 1))

@pytest.mark.parametrize("runonce", [False, True])
def test_custom_weighted_stddev_missing_recovery(runonce):
    class CustomWMA(bt.ind.WMA):
        @staticmethod
        def stddev_weights(period):
            return list(range(1, period + 1))
        def next(self):
            return super().next()
        def once(self, start, end):
            return super().once(start, end)
    class Strategy(bt.Strategy):
        def __init__(self):
            self.std = bt.ind.StdDev(self.data.close, period=3, movav=CustomWMA)
    result = run(Strategy, [1, 2, 3, float("nan"), 5, 6, 7, 8], runonce)
    assert math.isnan(result.std.array[5])
    assert result.std.array[6] == pytest.approx(math.sqrt(5 / 9))


@pytest.mark.parametrize("runonce", [False, True])
@pytest.mark.parametrize("safepow", [False, True])
def test_external_mean_negative_square_difference_respects_safepow(runonce, safepow):
    values = [2., 4., 6., 8.]
    frame = pd.DataFrame({"open": [10.] * len(values), "high": values,
                          "low": values, "close": values, "volume": values},
                         index=pd.date_range("2020-01-01", periods=len(values)))
    class Strategy(bt.Strategy):
        def __init__(self):
            self.std = bt.ind.StdDev(self.data.close, self.data.open, period=3, safepow=safepow)
    cerebro = bt.Cerebro(runonce=runonce, stdstats=False)
    cerebro.adddata(bt.feeds.PandasData(dataname=frame))
    cerebro.addstrategy(Strategy)
    value = cerebro.run()[0].std.array[2]
    expected = math.sqrt(100 - (4 + 16 + 36) / 3) if safepow else 0
    assert value == pytest.approx(expected)

@pytest.mark.parametrize("runonce", [False, True])
def test_stddev_extreme_finite_values_avoid_intermediate_overflow(runonce):
    values = [-1e308, -1e308, -1e308, 1e308]
    class Strategy(bt.Strategy):
        def __init__(self):
            self.simple = bt.ind.StdDev(self.data.close, period=3)
            self.exp = bt.ind.StdDev(self.data.close, period=3, movav=bt.ind.EMA)
    result = run(Strategy, values, runonce)
    assert result.simple.array[-1] == pytest.approx(math.sqrt(8/9) * 1e308)
    assert result.exp.array[-1] == pytest.approx(1e308)


def test_compensated_rolling_mean_and_std_follow_independent_reference():
    import statistics
    from backtrader.indicators.deviation import _RollingSimpleMoments
    period = 200
    values = [1e12 + math.sin(i / 23.0) * 3 + i * 0.001 for i in range(3500)]
    values[1100:1104] = [float("nan")] * 4
    values[2200:2400] = [1e16] * 200
    state = _RollingSimpleMoments(values[:period])
    for index in range(period - 1, len(values)):
        if index >= period:
            state.update(values[index])
        window = values[index-period+1:index+1]
        mean, sigma = state.result()
        if not all(map(math.isfinite, window)):
            assert math.isnan(mean) and math.isnan(sigma)
        else:
            assert mean == pytest.approx(statistics.mean(window), rel=1e-15)
            assert sigma == pytest.approx(statistics.pstdev(window), rel=2e-11, abs=1e-12)


def test_compensated_rolling_same_bar_replaces_value_without_accumulation():
    import statistics
    from backtrader.indicators.deviation import _RollingSimpleMoments
    values = [1e12 + i for i in range(10)]
    state = _RollingSimpleMoments(values)
    for value in (1e12 + 20, 1e12 - 13, 1e12 + 10):
        values[-1] = value
        state.update(value, replace=True)
        assert state.result()[1] == pytest.approx(statistics.pstdev(values), rel=1e-13)
    values = values[1:] + [1e12 + 5]
    state.update(values[-1])
    assert state.result()[1] == pytest.approx(statistics.pstdev(values), rel=1e-13)


def test_standard_deviation_once_segments_recompute_state_independently():
    values = [1e10 + math.sin(i / 9.0) * 10 for i in range(260)]
    class Strategy(bt.Strategy):
        def __init__(self):
            self.std = bt.ind.StdDev(self.data.close, period=20)
    result = run(Strategy, values, runonce=True)
    moments = result.std._moments
    expected_mean = list(moments.mean.array)
    expected_sigma = list(moments.sigma.array)
    for index in range(100, len(values)):
        moments.mean.array[index] = float("nan")
        moments.sigma.array[index] = float("nan")
    moments.once(100, 177)
    moments.once(177, len(values))
    assert list(moments.mean.array)[100:] == pytest.approx(expected_mean[100:], rel=1e-15)
    assert list(moments.sigma.array)[100:] == pytest.approx(expected_sigma[100:], rel=2e-11)


def test_sma_stddev_replay_same_bar_uses_latest_value_once():
    import statistics
    values = [100 + math.sin(i / 3) * 5 for i in range(40)]
    frame = pd.DataFrame(dict.fromkeys(("open", "high", "low", "close", "volume"), values),
                         index=pd.date_range("2020-01-01", periods=len(values), freq="min"))
    class Strategy(bt.Strategy):
        def __init__(self):
            self.std = bt.ind.StdDev(self.data.close, period=3)
            self.observed = []
        def next(self):
            window = list(self.data.close.get(size=3))
            self.observed.append((len(self.data), self.std[0], statistics.pstdev(window)))
    cerebro = bt.Cerebro(stdstats=False)
    cerebro.replaydata(bt.feeds.PandasData(dataname=frame, timeframe=bt.TimeFrame.Minutes),
                       timeframe=bt.TimeFrame.Minutes, compression=2)
    cerebro.addstrategy(Strategy)
    seen = cerebro.run()[0].observed
    assert any(a[0] == b[0] for a, b in zip(seen, seen[1:], strict=False))
    for _, actual, expected in seen:
        assert actual == pytest.approx(expected, rel=1e-11, abs=1e-12)


def test_constant_simple_windows_do_not_rebuild_on_every_bar():
    from backtrader.indicators.deviation import _RollingSimpleMoments
    state = _RollingSimpleMoments([1e12] * 200)
    for _ in range(800):
        state.update(1e12)
        assert state.result() == (1e12, 0.0)
    assert state.steps == 800


def test_trix_public_alias_does_not_resolve_to_signal_subclass():
    from backtrader.indicators.trix import Trix, TrixSignal
    assert bt.ind.TRIX is Trix
    assert bt.ind.TrixSignal is TrixSignal
    assert bt.ind.TRIX is not TrixSignal


def test_trix_signal_independent_batch_segment_reconstructs_full_window_seed():
    class Strategy(bt.Strategy):
        def __init__(self):
            self.trix = bt.ind.TrixSignal(self.data.close, period=3, sigperiod=3)
    result = run(Strategy, runonce=True)
    indicator = result.trix
    expected = list(indicator.signal.array)
    for index in range(len(indicator.signal.array)):
        indicator.signal.array[index] = float("nan")
    indicator.once(12, len(VALUES))
    assert all(math.isnan(value) for value in indicator.signal.array[:12])
    assert list(indicator.signal.array)[12:] == pytest.approx(expected[12:])
