#!/usr/bin/env python
"""Functional-test indicators migrated to contrib.

Generated from a single functional strategy module to preserve file-local
helper functions and constants without cross-test name collisions.
"""

import math
from collections import deque

from .. import (
    ExponentialMovingAverage,
    Indicator,
    SimpleMovingAverage,
    SmoothedMovingAverage,
    WeightedMovingAverage,
)

__all__ = [
    "ColorCoppockIndicator",
]


def resolve_ma_class(name):
    """Map configured MA mode strings to Backtrader MA classes.

    Args:
        name: MA mode token from configuration.

    Returns:
        MA indicator class.
    """
    mode = str(name).lower()
    if mode in {"mode_sma", "sma"}:
        return SimpleMovingAverage
    if mode in {
        "mode_ema",
        "ema",
        "mode_jjma",
        "jjma",
        "mode_jurx",
        "jurx",
        "mode_parma",
        "parma",
        "mode_t3",
        "t3",
        "mode_vidya",
        "vidya",
        "mode_ama",
        "ama",
    }:
        return ExponentialMovingAverage
    if mode in {"mode_smma", "smma"}:
        return SmoothedMovingAverage
    return WeightedMovingAverage


def resolve_price_line(data, mode):
    """Resolve a price selector key to a data line for indicator input.

    Args:
        data: Backtrader data feed.
        mode: Price selector token.

    Returns:
        Price series corresponding to the requested selector.
    """
    price_mode = str(mode).lower()
    if price_mode in {"price_open", "open"}:
        return data.open
    if price_mode in {"price_high", "high"}:
        return data.high
    if price_mode in {"price_low", "low"}:
        return data.low
    if price_mode in {"price_median", "median"}:
        return (data.high + data.low) / 2.0
    if price_mode in {"price_typical", "typical"}:
        return (data.high + data.low + data.close) / 3.0
    if price_mode in {"price_weighted", "weighted"}:
        return (2.0 * data.close + data.high + data.low) / 4.0
    if price_mode in {"price_simpl", "simpl"}:
        return (data.open + data.close) / 2.0
    if price_mode in {"price_quarter", "quarter"}:
        return (data.high + data.low + data.open + data.close) / 4.0
    return data.close


class _CoppockROCSum(Indicator):
    """Sum fractional rates, with an undefined return for a zero base."""

    lines = ("value",)
    params = (("period1", 14), ("period2", 10))

    def __init__(self):
        self.addminperiod(max(self.p.period1, self.p.period2) + 1)

    @staticmethod
    def _value(price, old1, old2):
        if old1 == 0.0 or old2 == 0.0:
            return float("nan")
        return (price - old1) / old1 + (price - old2) / old2

    def next(self):
        self.lines.value[0] = self._value(
            float(self.data[0]),
            float(self.data[-self.p.period1]),
            float(self.data[-self.p.period2]),
        )

    def once(self, start, end):
        data, dest = self.data.array, self.lines.value.array
        for i in range(start, min(end, len(data))):
            dest[i] = self._value(
                float(data[i]), float(data[i - self.p.period1]), float(data[i - self.p.period2])
            )


class _CoppockRecursiveMA(Indicator):
    """Recursive mean that re-seeds after an undefined return."""

    lines = ("value",)
    params = (("period", 1), ("smoothed", False))

    def __init__(self):
        self.addminperiod(self.p.period)
        self._window = deque(maxlen=self.p.period)
        self._previous = None
        self._bar_length = None
        self._base_window = ()
        self._base_previous = None

    def next(self):
        bar_length = len(self.data)
        if self._bar_length is not None and bar_length < self._bar_length:
            raise ValueError("Coppock smoothing cannot rewind committed state")
        if bar_length != self._bar_length:
            self._bar_length = bar_length
            self._base_window = tuple(self._window)
            self._base_previous = self._previous
        self._window = deque(self._base_window, maxlen=self.p.period)
        value = float(self.data[0])
        if not math.isfinite(value):
            self._window.clear()
            self._previous = None
            self.lines.value[0] = float("nan")
            return
        self._window.append(value)
        if len(self._window) < self.p.period:
            self._previous = None
            self.lines.value[0] = float("nan")
            return
        alpha = 1.0 / self.p.period if self.p.smoothed else 2.0 / (self.p.period + 1)
        previous = self._base_previous
        self._previous = (
            sum(self._window) / self.p.period
            if previous is None
            else previous + alpha * (value - previous)
        )
        self.lines.value[0] = self._previous

    prenext = next

    def once(self, start, end):
        # Recompute from the beginning so split once calls and re-evaluation
        # use the same seed and do not depend on mutable next-mode state.
        window = deque(maxlen=self.p.period)
        previous = None
        alpha = 1.0 / self.p.period if self.p.smoothed else 2.0 / (self.p.period + 1)
        source, output = self.data.array, self.lines.value.array
        for i in range(min(end, len(source))):
            value = float(source[i])
            if not math.isfinite(value):
                window.clear()
                previous = None
            else:
                window.append(value)
                if len(window) == self.p.period:
                    previous = (
                        sum(window) / self.p.period
                        if previous is None
                        else previous + alpha * (value - previous)
                    )
            output[i] = float("nan") if previous is None else previous


class ColorCoppockIndicator(Indicator):
    """Compute Coppock oscillator value and its directional color state."""

    lines = ("value", "color")
    params = (
        ("roc1_period", 14),
        ("roc2_period", 10),
        ("xma_method", "lwma"),
        ("xma_period", 12),
        ("xma_phase", 100),
        ("applied_price", "price_close"),
    )

    def __init__(self):
        """Initialize ROC sum and the final smoothing moving average."""
        price_line = resolve_price_line(self.data, self.p.applied_price)
        self._roc_sum = _CoppockROCSum(
            price_line, period1=int(self.p.roc1_period), period2=int(self.p.roc2_period)
        )
        ma_cls = resolve_ma_class(self.p.xma_method)
        period = max(1, int(self.p.xma_period))
        if ma_cls in (ExponentialMovingAverage, SmoothedMovingAverage):
            self._smooth = _CoppockRecursiveMA(
                self._roc_sum, period=period, smoothed=ma_cls is SmoothedMovingAverage
            )
        else:
            self._smooth = ma_cls(self._roc_sum, period=period)
        self.addminperiod(
            max(int(self.p.roc1_period), int(self.p.roc2_period)) + int(self.p.xma_period) + 3
        )

    def next(self):
        """Update value and color for the current bar."""
        value = float(self._smooth[0])
        prev = float(self._smooth[-1])
        self.lines.value[0] = value
        color = 2
        if value > 0:
            if value > prev:
                color = 4
            elif value < prev:
                color = 3
        if value < 0:
            if value < prev:
                color = 0
            elif value > prev:
                color = 1
        self.lines.color[0] = color

    def once(self, start, end):
        """Fill value/color lines for preloaded bars in a batch run."""
        smooth = self._smooth.array
        value_line = self.lines.value.array
        color_line = self.lines.color.array
        for line in (value_line, color_line):
            while len(line) < end:
                line.append(float("nan"))

        actual_end = min(end, len(smooth))
        for i in range(start, actual_end):
            value = float(smooth[i])
            prev = float(smooth[i - 1]) if i > 0 else value
            color = 2
            if value > 0:
                if value > prev:
                    color = 4
                elif value < prev:
                    color = 3
            if value < 0:
                if value < prev:
                    color = 0
                elif value > prev:
                    color = 1
            value_line[i] = value
            color_line[i] = color
