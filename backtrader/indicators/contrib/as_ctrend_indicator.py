#!/usr/bin/env python
"""Functional-test indicators migrated to contrib.

Generated from a single functional strategy module to preserve file-local
helper functions and constants without cross-test name collisions.
"""

from collections import deque

from .. import Indicator

__all__ = [
    "ASCtrendIndicator",
]


def _wpr(highs, lows, close, period):
    """Return Williams %R for the last bar given arrays of length >= period."""
    hh = max(highs[-period:])
    ll = min(lows[-period:])
    if hh == ll:
        return 0.0
    return -100.0 * (hh - close) / (hh - ll)


class ASCtrendIndicator(Indicator):
    """Reconstructs ASCtrend from its MQ5 source.

    Outputs:
      - buy_arrow : non-zero price level when a buy arrow fires
      - sell_arrow: non-zero price level when a sell arrow fires
    """

    lines = ("buy_arrow", "sell_arrow")
    params = (("risk", 4),)

    def __init__(self):
        """Derive %R thresholds/periods from ``risk`` and reserve warm-up bars."""
        self._x1 = 67 + int(self.p.risk)
        self._x2 = 33 - int(self.p.risk)
        self._wpr_periods = [3, 4, 3 + int(self.p.risk) * 2]
        self._value10 = 2  # default WPR index
        min_period = max(3 + int(self.p.risk) * 2, 4) + 1
        # need enough history for ATR-style range calc (10 bars) + WPR look-back
        self.addminperiod(max(min_period, 12))
        self._history = [deque(maxlen=max(1, int(self.p.risk) * 2)) for _ in range(3)]
        self._last_extreme = [None, None, None]
        self._state_bar = None
        self._state_before_bar = None

    def prenext(self):
        self.next()

    # -- helpers operating on self.data (signal-timeframe feed) --
    def _get_wpr_val(self, period_idx, ago):
        """Compute WPR(period) at bar shifted by -ago from current."""
        period = self._wpr_periods[period_idx]
        if len(self.data) - 1 - ago < period:
            return 0.0
        highs = [float(self.data.high[-(ago + i)]) for i in range(period)]
        lows = [float(self.data.low[-(ago + i)]) for i in range(period)]
        close_val = float(self.data.close[-ago])
        return _wpr(highs, lows, close_val, period)

    def next(self):
        """Emit ASCtrend buy/sell arrows from the %R band transitions per bar."""
        # Recompute revisions of a replay bar from its pre-bar state.
        if self._state_bar == len(self.data):
            histories, extremes = self._state_before_bar
            self._history = [h.copy() for h in histories]
            self._last_extreme = extremes.copy()
        else:
            self._state_bar = len(self.data)
            self._state_before_bar = ([h.copy() for h in self._history], self._last_extreme.copy())

        x1, x2 = self._x1, self._x2
        values = [100.0 - abs(self._get_wpr_val(i, 0)) for i in range(3)]
        value11 = self._value10
        if any(value > x1 for value in self._history[0]):
            value11 = 0
        if any(value < x2 for value in self._history[1]):
            value11 = 1
        value2 = values[value11]
        previous_extreme = self._last_extreme[value11]

        buy_val = sell_val = 0.0
        if len(self.data) >= 12:
            total_range = 0.0
            for i in range(1, 11):
                hi = float(self.data.high[-i])
                lo = float(self.data.low[-i])
                prev_close = float(self.data.close[-(i + 1)]) if len(self.data) > i + 1 else lo
                total_range += max(hi - lo, abs(hi - prev_close), abs(prev_close - lo))
            half_range = total_range / 20.0
            if value2 < x2 and previous_extreme is not None and previous_extreme > x1:
                sell_val = float(self.data.high[0]) + half_range
            if value2 > x1 and previous_extreme is not None and previous_extreme < x2:
                buy_val = float(self.data.low[0]) - half_range
            self.lines.buy_arrow[0] = buy_val
            self.lines.sell_arrow[0] = sell_val
        else:
            self.lines.buy_arrow[0] = float("nan")
            self.lines.sell_arrow[0] = float("nan")

        for i, value in enumerate(values):
            self._history[i].append(value)
            if value < x2 or value > x1:
                self._last_extreme[i] = value
