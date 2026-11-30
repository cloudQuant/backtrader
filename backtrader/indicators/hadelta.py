#!/usr/bin/env python
"""HaDelta Indicator Module - Heikin Ashi Delta indicator.

This module provides the HaDelta indicator defined by Dan Valcu
for measuring Heikin Ashi candle body differences.

Classes:
    HaDelta: Heikin Ashi Delta indicator (aliases: haD, haDelta).

Example:
    class MyStrategy(bt.Strategy):
        def __init__(self):
            self.hadelta = bt.indicators.HaDelta(self.data)

        def next(self):
            if self.hadelta.smoothed[0] > 0:
                self.buy()
"""

from . import Indicator
from .sma import SMA

__all__ = ["HaDelta", "haD", "haDelta"]


class _HaDeltaSource(Indicator):
    """Produce candle deltas before the configured moving average runs."""

    lines = ("delta",)
    params = (("autoheikin", True),)

    def __init__(self):
        super().__init__()
        self._previous_open = 0.0
        self._previous_close = 0.0
        self._last_length = 0
        self._bar_open = 0.0
        self._bar_close = 0.0

    def next(self):
        o, h, low, c = (
            line[0] for line in (self.data.open, self.data.high, self.data.low, self.data.close)
        )
        if not self.p.autoheikin:
            self.lines.delta[0] = c - o
            return
        # Replay can update a single bar repeatedly. Its open must stay based on
        # the preceding completed bar, rather than the prior update of itself.
        length = len(self)
        if length != self._last_length:
            if self._last_length:
                self._previous_open, self._previous_close = self._bar_open, self._bar_close
            self._last_length = length
        ha_close = (o + h + low + c) / 4.0
        ha_open = (
            (self._previous_open + self._previous_close) / 2.0 if length > 1 else (o + c) / 2.0
        )
        self._bar_open, self._bar_close = ha_open, ha_close
        self.lines.delta[0] = ha_close - ha_open

    def once(self, start, end):
        arrays = [
            line.array for line in (self.data.open, self.data.high, self.data.low, self.data.close)
        ]
        out = self.lines.delta.array
        while len(out) < end:
            out.append(float("nan"))
        prev_open = prev_close = 0.0
        for i in range(min(end, *(len(a) for a in arrays))):
            o, h, low, c = (a[i] for a in arrays)
            if self.p.autoheikin:
                ha_close = (o + h + low + c) / 4.0
                ha_open = (prev_open + prev_close) / 2.0 if i else (o + c) / 2.0
                value = ha_close - ha_open
                prev_open, prev_close = ha_open, ha_close
            else:
                value = c - o
            if i >= start:
                out[i] = value


class HaDelta(Indicator):
    """Heikin Ashi Delta. Defined by Dan Valcu in his book "Heikin-Ashi: How to
    Trade Without Candlestick Patterns ".

    This indicator measures the difference between Heikin Ashi close and open of
    Heikin Ashi candles, the body of the candle.

    To get signals add haDelta smoothed by 3 period moving average.

    For correct use, the data for the indicator must have been previously
    passed by the Heikin Ahsi filter.

    Formula:
      - HaDelta = Heikin Ashi close - Heikin Ashi open
      - smoothed = movav(haDelta, period)

    """

    alias = ("haD",)

    lines = ("haDelta", "smoothed")

    params = (
        ("period", 3),
        ("movav", SMA),
        ("autoheikin", True),
    )

    plotinfo = {"subplot": True}

    plotlines = {
        "haDelta": {"color": "red"},
        "smoothed": {"color": "grey", "_fill_gt": (0, "green"), "_fill_lt": (0, "red")},
    }

    def __init__(self):
        super().__init__()
        self._delta = _HaDeltaSource(self.data, autoheikin=self.p.autoheikin)
        self._smoothed = self.p.movav(self._delta, period=self.p.period)
        self.updateminperiod(self._smoothed._minperiod)

    def prenext(self):
        self.lines.haDelta[0] = self._delta[0]

    def next(self):
        self.lines.haDelta[0] = self._delta[0]
        self.lines.smoothed[0] = self._smoothed[0]

    def preonce(self, start, end):
        self.once(start, end)

    def once(self, start, end):
        delta = self._delta.array
        smooth = self._smoothed.array
        for output in (self.lines.haDelta.array, self.lines.smoothed.array):
            while len(output) < end:
                output.append(float("nan"))
        for i in range(start, min(end, len(delta))):
            self.lines.haDelta.array[i] = delta[i]
            if i < len(smooth):
                self.lines.smoothed.array[i] = smooth[i]


haD = HaDelta
haDelta = HaDelta  # Alias for tests
