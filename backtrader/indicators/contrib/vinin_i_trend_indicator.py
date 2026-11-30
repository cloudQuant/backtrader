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
    "VininITrendIndicator",
]


def resolve_ma_class(name):
    """Resolve MA method identifier to a Backtrader MA class.

    Args:
        name: Method name from configuration.

    Returns:
        Backtrader MA class.
    """
    mode = str(name).lower()
    if mode in {"sma", "mode_sma"}:
        return SimpleMovingAverage
    if mode in {"ema", "mode_ema"}:
        return ExponentialMovingAverage
    if mode in {"smma", "mode_smma"}:
        return SmoothedMovingAverage
    return WeightedMovingAverage


def resolve_price_line(data, mode):
    """Resolve an applied price variant from raw data lines.

    Args:
        data: Backtrader feed or data object.
        mode: Price selector key.

    Returns:
        backtrader line: Selected price series.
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
        return (data.high + data.low + data.close + data.close) / 4.0
    return data.close


class VininITrendIndicator(Indicator):
    """Indicator that calculates a smoothed trend score from MA comparisons."""

    lines = ("trend",)
    params = (
        ("ma_method1", "sma"),
        ("length1", 3),
        ("phase1", 15),
        ("ma_step", 10),
        ("ma_count", 10),
        ("ma_method2", "jjma"),
        ("length2", 20),
        ("phase2", 100),
        ("ipc", "price_close"),
    )

    def __init__(self):
        """Build MA lines and required warmup length."""
        price_line = resolve_price_line(self.data, self.p.ipc)
        periods = [
            int(self.p.length1 + idx * self.p.ma_step) for idx in range(int(self.p.ma_count))
        ]
        self._ma_lines = [
            resolve_ma_class(self.p.ma_method1)(price_line, period=max(1, p)) for p in periods
        ]
        self._score_period = max(periods)
        self._score_window = deque(maxlen=max(1, int(self.p.length2)))
        self._smooth_prev = None
        self._bar_length = None
        self._bar_base_window = ()
        self._bar_base_prev = None
        self.addminperiod(max(periods) + int(self.p.length2) + 5)

    def next(self):
        """Smooth the raw MA fan score using the selected moving average."""
        if len(self.data) < self._score_period:
            return
        bar_length = len(self.data)
        if self._bar_length is not None and bar_length < self._bar_length:
            raise ValueError("VininITrendIndicator cannot rewind committed state")
        if bar_length != self._bar_length:
            self._bar_base_window = tuple(self._score_window)
            self._bar_base_prev = self._smooth_prev
            self._bar_length = bar_length
        self._score_window = deque(self._bar_base_window, maxlen=self._score_window.maxlen)
        close_value = float(self.data.close[0])
        averages = [float(ma_line[0]) for ma_line in self._ma_lines]
        if not all(math.isfinite(v) for v in (close_value, *averages)):
            self._score_window.clear()
            self._smooth_prev = None
            self.lines.trend[0] = float("nan")
            return
        score = 0
        for average in averages:
            if close_value > average:
                score += 1
            else:
                score -= 1
        raw = 100.0 * score / max(1, len(self._ma_lines))
        period = max(1, int(self.p.length2))
        self._score_window.append(raw)
        if len(self._score_window) < period:
            self._smooth_prev = None
            self.lines.trend[0] = float("nan")
            return
        mode = str(self.p.ma_method2).lower()
        if mode in {"sma", "mode_sma"}:
            value = sum(self._score_window) / period
        elif mode in {"ema", "mode_ema", "smma", "mode_smma"}:
            alpha = 1.0 / period if mode in {"smma", "mode_smma"} else 2.0 / (period + 1.0)
            prev = self._bar_base_prev
            value = (
                sum(self._score_window) / period if prev is None else prev + alpha * (raw - prev)
            )
        else:
            value = sum(i * x for i, x in enumerate(self._score_window, 1)) / (
                period * (period + 1) / 2
            )
        self._smooth_prev = value
        self.lines.trend[0] = value

    prenext = next
