"""Regression tests for iteration 78 contrib indicators."""
import math

import backtrader as bt
import numpy as np
import pandas as pd
import pytest


def run_indicator(name, prices, params=None, *, runonce=False, exactbars=0, repeat=False, revisions=None):
    prices = list(prices)
    frame = pd.DataFrame({
        'open': [p - .3 for p in prices],
        'high': [p + 2 for p in prices],
        'low': [p - 1 for p in prices],
        'close': prices,
        'volume': [100 + 2 * i for i in range(len(prices))],
    }, index=pd.date_range('2020-01-01', periods=len(prices)))
    rows = []

    class Collect(bt.Strategy):
        def __init__(self):
            self.ind = getattr(bt.ind, name)(self.data, **(params or {}))

        def next(self):
            if revisions and len(self.data) - 1 in revisions:
                price = revisions[len(self.data) - 1]
                self.data.open[0] = price - .3
                self.data.high[0] = price + 2
                self.data.low[0] = price - 1
                self.data.close[0] = price
                self.ind.next()
            values = tuple(float(line[0]) for line in self.ind.lines)
            if repeat:
                self.ind.next()
                repeated = tuple(float(line[0]) for line in self.ind.lines)
                assert repeated == pytest.approx(values, nan_ok=True)
            rows.append((len(self.data) - 1, values))

    cerebro = bt.Cerebro(stdstats=False)
    cerebro.adddata(bt.feeds.PandasData(dataname=frame))
    cerebro.addstrategy(Collect)
    cerebro.run(runonce=runonce, exactbars=exactbars)
    return dict(rows)


def aligned(a, b):
    assert a.keys() == b.keys()
    for key in a:
        assert a[key] == pytest.approx(b[key], nan_ok=True)


@pytest.mark.parametrize('once', [False, True])
def test_kama_seed_and_recurrence(once):
    rows = run_indicator('KAMAIndicator', [100 + i for i in range(50)], runonce=once)
    first = min(rows)
    assert rows[first][0] == 100 + first
    expected = 100 + first + (2 / 3) ** 2
    assert rows[first + 1][0] == pytest.approx(expected)
    constant = run_indicator('KAMAIndicator', [100] * 50, runonce=once)
    assert all(v[0] == pytest.approx(100) for v in constant.values())


@pytest.mark.parametrize('name', ['BrakeParbIndicator', 'BrakeExpIndicator'])
@pytest.mark.parametrize('once', [False, True])
def test_brake_signal_matches_transition(name, once):
    rows = run_indicator(name, [100.] * 6 + [101., 102., 90., 91., 105., 104.], runonce=once)
    # Parb exposes buy/sell/up/down, Exp exposes up/down/buy/sell.
    buy_sell = [(v[0], v[1]) if name == 'BrakeParbIndicator' else (v[2], v[3]) for v in rows.values()]
    assert any(sell and not buy for buy, sell in buy_sell)
    assert any(buy and not sell for buy, sell in buy_sell)
    assert buy_sell[-4][1] > 0  # price collapse: sell
    assert buy_sell[-2][0] > 0  # upward reversal: buy


def test_brake_repeated_bar_is_idempotent():
    prices = [100.] * 6 + [101., 102., 90., 91., 105., 104.]
    for name in ['BrakeParbIndicator', 'BrakeExpIndicator']:
        aligned(run_indicator(name, prices), run_indicator(name, prices, repeat=True))


def test_stalin_requires_cross_without_rsi():
    params = {'fast': 2, 'slow': 4, 'ma_method': 'sma', 'rsi_period': 0}
    prices = list(range(30, 40)) + [38, 35, 32, 35, 40, 45]
    expected = {}
    for i in range(4, len(prices)):
        f0 = np.mean(prices[i-1:i+1]); s0 = np.mean(prices[i-3:i+1])
        f1 = np.mean(prices[i-2:i]); s1 = np.mean(prices[i-4:i])
        expected[i] = (prices[i]-1 if f1 < s1 and f0 > s0 else 0,
                       prices[i]+2 if f1 > s1 and f0 < s0 else 0)
    for once in (False, True):
        rows = run_indicator('StalinIndicator', prices, params, runonce=once)
        assert any(v[0] for v in rows.values()) and any(v[1] for v in rows.values())
        for i, pair in rows.items():
            assert pair == pytest.approx(expected[i])


def test_lsma_endpoint_and_mode_equivalence():
    prices = [100 + i + .05 * i * i for i in range(50)]
    params = {'lsma_period': 5, 'start_shift': 4, 'end_shift': 0}
    a = run_indicator('LsmaAngleIndicator', prices, params)
    b = run_indicator('LsmaAngleIndicator', prices, params, runonce=True)
    aligned(a, b)
    for i, (angle, _) in a.items():
        def endpoint(shift):
            vals = prices[i-shift-4:i-shift+1]
            return np.polyval(np.polyfit(range(5), vals, 1), 4)
        assert angle == pytest.approx((1000 / 4) * (endpoint(0)-endpoint(4)) / 2)


def test_brain_lwma_warmup_and_repeated_bars():
    prices = [100 + i for i in range(45)]
    for name, param in [('BrainTrend2Indicator', {'atr_period': 7}), ('AbsolutelyNoLagLwmaIndicator', {'length': 7})]:
        a = run_indicator(name, prices, param)
        b = run_indicator(name, prices, param, runonce=True)
        aligned(a, b)
        assert math.isfinite(next(iter(a.values()))[0])
        aligned(a, run_indicator(name, prices, param, repeat=True))
        if name.startswith('Absolutely'):
            # Linearly increasing input: two 7-point LWMAs lag by 2 each.
            for i, vals in a.items():
                assert vals[0] == pytest.approx(prices[i] - 4)


def test_ccc_warmup_independent_expected_and_repeated():
    prices = [100 + i for i in range(70)]
    params = {'fast_ma_period': 2, 'slow_ma_period': 3, 'ma_method': 'SMA',
              'cci_period': 3, 'momentum_period': 2, 'xma_method': 'SMA', 'x_length': 3}
    a = run_indicator('KwanCccIndicator', prices, params)
    aligned(a, run_indicator('KwanCccIndicator', prices, params, runonce=True))
    aligned(a, run_indicator('KwanCccIndicator', prices, params, repeat=True))
    # Each bar contributes -volume/3 to ADL. Verify three consecutive raw values.
    def raw(i):
        adl = np.cumsum([-(100 + 2*j) / 3 for j in range(i+1)])
        chaikin = np.mean(adl[-2:]) - np.mean(adl[-3:])
        cci = 1 / (.015 * (2/3))  # median price is close + 0.5
        momentum = 100 * prices[i] / prices[i-2]
        return chaikin * cci / momentum
    for i, (val, _) in a.items():
        assert val == pytest.approx(np.mean([raw(i-j) for j in range(3)]))


@pytest.mark.parametrize('mode,offset', [('CLOSE',0),('OPEN',-.3),('HIGH',2),('LOW',-1),('MEDIAN',.5),('TYPICAL',1/3),('WEIGHTED',.25)])
def test_rdp_price_history(mode, offset):
    prices = [100 + i for i in range(50)]
    params = {'demarker_period': 2, 'mfi_period': 2, 'momentum_period': 2, 'momentum_price': mode, 'x_length': 2}
    a = run_indicator('KwanRdpIndicator', prices, params)
    aligned(a, run_indicator('KwanRdpIndicator', prices, params, runonce=True))
    aligned(a, run_indicator('KwanRdpIndicator', prices, params, repeat=True))
    # Increasing highs/lows => DeMarker=1, MFI=100, zero negative flow.
    # Sampling starts at the declared minimum period; two preceding samples
    # are then required before momentum becomes available.
    alpha = min(.99, (2/3) * 1.35)
    smooth = None
    first = min(a)
    for i in range(first, len(prices)):
        if i < first + 2:
            assert a[i][0] == 0
            continue
        momentum = 100 * (prices[i]+offset) / (prices[i-2]+offset)
        raw = 10000 / momentum
        smooth = raw if smooth is None else smooth + alpha * (raw - smooth)
        if i in a:
            assert a[i][0] == pytest.approx(smooth)


def test_asctrend_bounded_buffer_matches_unbounded():
    prices = [100 + 3 * math.sin(i / 4) + i / 100 for i in range(150)]
    a = run_indicator('ASCtrendIndicator', prices)
    b = run_indicator('ASCtrendIndicator', prices, exactbars=1)
    aligned(a, b)
    aligned(a, run_indicator('ASCtrendIndicator', prices, repeat=True))


@pytest.mark.parametrize('mode,price_fn', [
    ('price_close', lambda x: x), ('price_open', lambda x: x-.3), ('price_high', lambda x: x+2),
    ('price_low', lambda x: x-1), ('price_median', lambda x: x+.5),
    ('price_typical', lambda x: x+1/3), ('price_weighted', lambda x: x+.25),
    ('price_simpl', lambda x: x-.15), ('price_quarter', lambda x: x+.175),
])
def test_efdistance_price_modes(mode, price_fn):
    prices = [100 + i*i/10 for i in range(25)]
    params = {'length': 3, 'power': 2., 'ipc': mode}
    a = run_indicator('EFDistanceIndicator', prices, params)
    aligned(a, run_indicator('EFDistanceIndicator', prices, params, runonce=True))
    for i, (value,) in a.items():
        samples = [price_fn(prices[i-j]) for j in range(5)]
        weights = [sum((samples[k]-samples[k+j])**2 for j in range(3)) for k in range(3)]
        expected = sum(weights[k]*samples[k] for k in range(3))/sum(weights)
        assert value == pytest.approx(expected)


def test_revised_bar_uses_pre_bar_state():
    prices = [100 + 3 * math.sin(i / 4) for i in range(65)]
    revisions = {25: 110.0, 40: 90.0}
    final_prices = prices.copy()
    for i, price in revisions.items():
        final_prices[i] = price
    cases = [
        ('BrakeParbIndicator', {}), ('BrakeExpIndicator', {}),
        ('BrainTrend2Indicator', {'atr_period': 7}),
        ('AbsolutelyNoLagLwmaIndicator', {'length': 7}),
        ('KwanCccIndicator', {'cci_period': 4, 'momentum_period': 3, 'x_length': 3}),
        ('KwanRdpIndicator', {'demarker_period': 4, 'mfi_period': 4, 'momentum_period': 3, 'x_length': 3}),
        ('ASCtrendIndicator', {}),
    ]
    for name, params in cases:
        expected = run_indicator(name, final_prices, params)
        actual = run_indicator(name, prices, params, revisions=revisions)
        aligned(expected, actual)


def test_kama_missing_price_holds_previous_until_window_complete():
    prices = [100 + i for i in range(55)]
    prices[40] = float('nan')
    a = run_indicator('KAMAIndicator', prices)
    aligned(a, run_indicator('KAMAIndicator', prices, runonce=True))
    for i in range(40, 50):
        assert a[i][0] == pytest.approx(a[39][0])
    assert a[50][0] != pytest.approx(a[39][0])


def test_ccc_and_rdp_zero_momentum_denominator_is_unavailable():
    prices = [100 + i for i in range(55)]
    prices[35] = 0
    cases = [('KwanCccIndicator', {'cci_period': 3, 'momentum_period': 2, 'x_length': 1}),
             ('KwanRdpIndicator', {'demarker_period': 3, 'mfi_period': 3, 'momentum_period': 2, 'x_length': 1})]
    for name, params in cases:
        a = run_indicator(name, prices, params)
        aligned(a, run_indicator(name, prices, params, runonce=True))
        if name == 'KwanCccIndicator':
            assert math.isnan(a[37][0])
        else:
            # Existing RDP contract emits a neutral output when not calculable.
            assert a[37][0] == 0


@pytest.mark.parametrize('risk', [1, 4, 8])
def test_asctrend_matches_unbounded_history_oracle(risk):
    prices = [100 + 7 * math.sin(i / 5) + 2 * math.sin(i / 19) for i in range(180)]
    rows = run_indicator('ASCtrendIndicator', prices, {'risk': risk}, exactbars=1)
    periods = [3, 4, 3 + risk * 2]
    x1, x2 = 67 + risk, 33 - risk

    def value(i, period):
        if i < period:
            return 100.0
        high = max(prices[j] + 2 for j in range(i-period+1, i+1))
        low = min(prices[j] - 1 for j in range(i-period+1, i+1))
        raw = -100 * (high-prices[i]) / (high-low) if high != low else 0
        return 100 - abs(raw)

    for i, actual in rows.items():
        chosen = 2
        for k in range(1, risk * 2 + 1):
            if value(i-k, periods[0]) > x1:
                chosen = 0
                break
        for k in range(1, risk * 2 + 1):
            if value(i-k, periods[1]) < x2:
                chosen = 1
                break
        current = value(i, periods[chosen])
        prior = None
        for j in range(i-1, -1, -1):
            v = value(j, periods[chosen])
            if v < x2 or v > x1:
                prior = v
                break
        half_range = sum(max(3, abs(prices[j]+2-prices[j-1]), abs(prices[j]-1-prices[j-1]))
                         for j in range(i-10, i)) / 20
        buy = prices[i]-1-half_range if current > x1 and prior is not None and prior < x2 else 0
        sell = prices[i]+2+half_range if current < x2 and prior is not None and prior > x1 else 0
        assert actual == pytest.approx((buy, sell))
