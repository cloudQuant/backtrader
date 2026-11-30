#!/usr/bin/env python
"""Deviation Indicator Module - Standard deviation and mean deviation.

This module provides deviation indicators for measuring data dispersion.

Classes:
    StandardDeviation: Standard deviation indicator (alias: StdDev).
    MeanDeviation: Mean absolute deviation (alias: MeanDev).

Example:
    class MyStrategy(bt.Strategy):
        def __init__(self):
            self.sma = bt.indicators.SMA(self.data.close, period=20)
            self.stddev = bt.indicators.StdDev(self.data.close, period=20)
            self.upper_band = self.sma + 2 * self.stddev
            self.lower_band = self.sma - 2 * self.stddev

        def next(self):
            if self.data.close[0] > self.upper_band[0]:
                self.sell()
            elif self.data.close[0] < self.lower_band[0]:
                self.buy()
"""

import math
from collections import deque
from numbers import Real

from . import Indicator, MovAv


def _positive_finite(value, label):
    if isinstance(value, bool) or not isinstance(value, Real):
        raise TypeError(f"{label} must be a finite number, not {type(value).__name__}")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ValueError(f"{label} must be finite") from exc
    if not math.isfinite(result):
        raise ValueError(f"{label} must be finite")
    return result


def _stddev_kernel(movav, period):
    """Resolve a built-in kernel or an explicit custom moving-average contract."""
    from .wma import WeightedMovingAverage

    if isinstance(period, bool) or not isinstance(period, int) or period < 1:
        raise ValueError("StdDev period must be a positive integer")
    if movav is MovAv.Simple:
        return tuple([1.0 / period] * period), None
    if movav is WeightedMovingAverage:
        total = period * (period + 1) / 2
        return tuple(i / total for i in range(1, period + 1)), None
    if movav is MovAv.Exponential:
        return None, 2.0 / (period + 1)
    if movav is MovAv.Smoothed:
        return None, 1.0 / period

    # Require an explicit declaration on this class.  Inheriting an arbitrary
    # parent's declaration does not prove that an override retains its maths.
    namespace = vars(movav) if isinstance(movav, type) else {}
    has_weights = "stddev_weights" in namespace
    has_alpha = "stddev_alpha" in namespace
    if has_weights == has_alpha:
        raise TypeError(
            "StdDev custom movav must declare exactly one of "
            "stddev_weights(period) or stddev_alpha(period), matching its mathematical semantics"
        )
    method_name = "stddev_weights" if has_weights else "stddev_alpha"
    method = getattr(movav, method_name)
    if not callable(method):
        raise TypeError(f"StdDev {method_name} must be callable")
    declaration = method(period)
    if has_alpha:
        alpha = _positive_finite(declaration, "StdDev alpha")
        if not 0.0 < alpha <= 1.0:
            raise ValueError("StdDev alpha must be in (0, 1]")
        return None, alpha
    try:
        weights = tuple(_positive_finite(value, "StdDev weight") for value in declaration)
    except TypeError as exc:
        raise TypeError("StdDev weights must be an iterable of finite numbers") from exc
    if len(weights) != period or any(weight < 0 for weight in weights):
        raise ValueError("StdDev weights must be nonnegative and have period entries")
    # Scale first to avoid overflowing the sum of otherwise finite weights.
    maximum = max(weights)
    if maximum <= 0:
        raise ValueError("StdDev weights must have a positive sum")
    scaled = tuple(weight / maximum for weight in weights)
    total = math.fsum(scaled)
    return tuple(weight / total for weight in scaled), None


def _two_diff(value, origin):
    """Return the rounded difference and its exact rounding residual."""
    high = value - origin
    if not math.isfinite(high):
        return high, 0.0
    origin_virtual = value - high
    value_virtual = high + origin_virtual
    low = (value - value_virtual) + (origin_virtual - origin)
    return high, low


def _stable_window(values, weights):
    if len(values) != len(weights) or not all(map(math.isfinite, values)):
        return float("nan"), float("nan")
    origin = values[-1]
    parts = [_two_diff(value, origin) for value in values]
    offsets = [high for high, _ in parts]
    if not all(map(math.isfinite, offsets)):
        scale = max(abs(value) for value in values)
        normalized = [value / scale for value in values]
        mean = math.fsum(weight * value for weight, value in zip(weights, normalized, strict=True))
        sigma = math.hypot(
            *(
                math.sqrt(weight) * (value - mean)
                for weight, value in zip(weights, normalized, strict=True)
            )
        )
        return scale * mean, scale * sigma
    centered_mean = math.fsum(
        term
        for weight, (high, low) in zip(weights, parts, strict=True)
        for term in (weight * high, weight * low)
    )
    mean = origin + centered_mean
    sigma = math.hypot(
        *(
            math.sqrt(weight) * ((high - centered_mean) + low)
            for weight, (high, low) in zip(weights, parts, strict=True)
        )
    )
    return mean, sigma


class _RollingSimpleMoments:
    """Compensated local-origin moments, rebased before cancellation dominates."""

    _REBASE_INTERVAL = 1024
    _CANCELLATION_LIMIT = 2.0**-10

    def __init__(self, values):
        self.values = deque(values)
        self.anchor = 0.0
        self.total = self.total_error = 0.0
        self.squares = self.squares_error = 0.0
        self.square_error_bound = 0.0
        self.steps = 0
        self.valid = False
        self._rebuild()

    @staticmethod
    def _add(total, error, value):
        result = total + value
        if abs(total) >= abs(value):
            error += (total - result) + value
        else:
            error += (value - result) + total
        return result, error

    def _rebuild(self, anchor=None):
        values = self.values
        self.steps = 0
        self.valid = False
        if not values or not all(map(math.isfinite, values)):
            return
        self.anchor = values[-1] if anchor is None else anchor
        parts = [_two_diff(value, self.anchor) for value in values]
        offsets = [high for high, _ in parts]
        if not all(math.isfinite(value) and math.isfinite(value * value) for value in offsets):
            return
        try:
            self.total = math.fsum(term for high, low in parts for term in (high, low))
            self.squares = math.fsum(
                term for high, low in parts for term in (high * high, 2.0 * high * low, low * low)
            )
            self.square_error_bound = math.fsum(
                math.ulp(high * high) + math.ulp(2.0 * high * low) + math.ulp(low * low)
                for high, low in parts
            )
        except OverflowError:
            return
        self.total_error = self.squares_error = 0.0
        self.valid = math.isfinite(self.total) and math.isfinite(self.squares)

    def update(self, value, replace=False):
        outgoing = self.values.pop() if replace else self.values.popleft()
        self.values.append(value)
        if not self.valid or not math.isfinite(value):
            self._rebuild()
            return
        old, old_error = _two_diff(outgoing, self.anchor)
        new, new_error = _two_diff(value, self.anchor)
        if not all(math.isfinite(x) for x in (old, new, old * old, new * new)):
            self._rebuild()
            return
        self.total, self.total_error = self._add(self.total, self.total_error, -old)
        self.total, self.total_error = self._add(self.total, self.total_error, -old_error)
        self.total, self.total_error = self._add(self.total, self.total_error, new)
        self.total, self.total_error = self._add(self.total, self.total_error, new_error)
        self.squares, self.squares_error = self._add(self.squares, self.squares_error, -(old * old))
        self.squares, self.squares_error = self._add(
            self.squares, self.squares_error, -(2.0 * old * old_error + old_error * old_error)
        )
        self.squares, self.squares_error = self._add(self.squares, self.squares_error, new * new)
        self.squares, self.squares_error = self._add(
            self.squares, self.squares_error, 2.0 * new * new_error + new_error * new_error
        )
        self.square_error_bound += (
            math.ulp(old * old)
            + math.ulp(new * new)
            + math.ulp(2.0 * old * old_error)
            + math.ulp(2.0 * new * new_error)
            + math.ulp(old_error * old_error)
            + math.ulp(new_error * new_error)
        )
        self.steps += 1
        if not all(
            map(
                math.isfinite,
                (
                    self.total,
                    self.total_error,
                    self.squares,
                    self.squares_error,
                    self.square_error_bound,
                ),
            )
        ):
            self._rebuild()

    def result(self):
        values = self.values
        if not self.valid:
            weights = (1.0 / len(values),) * len(values)
            return _stable_window(values, weights)
        count = len(values)
        total = self.total + self.total_error
        squares = self.squares + self.squares_error
        average = total / count
        second = squares / count
        square_mean = average * average
        variance = second - square_mean
        mean = self.anchor + average
        mean_cancellation = abs(mean) < abs(self.anchor) * 0.125
        if (
            self.steps >= max(self._REBASE_INTERVAL, count * 8)
            or not math.isfinite(variance)
            or variance < 0.0
            or mean_cancellation
            or (second > 0 and self.square_error_bound > variance * count * 2.0**-38)
            or (second > 0 and variance <= second * self._CANCELLATION_LIMIT)
        ):
            # Use a fresh, independent centered window on this bar as well as
            # reseeding the compensated state for following bars.
            weights = (1.0 / len(values),) * len(values)
            result = _stable_window(values, weights)
            self._rebuild(anchor=result[0] if mean_cancellation else None)
            return result
        return mean, math.sqrt(variance)


class _StableDeviationMoments(Indicator):
    """Calculate weighted mean and standard deviation without squared moments."""

    lines = ("mean", "sigma")
    params = (("period", 1), ("weights", None), ("alpha", None))

    def __init__(self):
        super().__init__()
        self.addminperiod(self.p.period)
        self._seed_weights = tuple([1.0 / self.p.period] * self.p.period)
        self._uniform = self.p.alpha is None and all(
            value == self.p.weights[0] for value in self.p.weights
        )
        self._rolling = None
        self._rolling_length = None

    def _calculate(self, values, previous=None):
        if self.p.alpha is None:
            return _stable_window(values, self.p.weights)
        if previous is None:
            return _stable_window(values, self._seed_weights)
        mean, sigma = previous
        current = float(values[-1])
        if not all(map(math.isfinite, (mean, sigma, current))):
            return float("nan"), float("nan")
        alpha = self.p.alpha
        delta = current - mean
        if not math.isfinite(delta):
            scale = max(abs(current), abs(mean))
            normalized_delta = current / scale - mean / scale
            updated_mean = scale * (mean / scale + alpha * normalized_delta)
            updated_sigma = math.hypot(
                math.sqrt(1.0 - alpha) * sigma,
                scale * (math.sqrt(alpha * (1.0 - alpha)) * normalized_delta),
            )
            return updated_mean, updated_sigma
        updated_mean = mean + alpha * delta
        updated_sigma = math.hypot(
            math.sqrt(1.0 - alpha) * sigma, math.sqrt(alpha * (1.0 - alpha)) * delta
        )
        return updated_mean, updated_sigma

    def next(self):
        length = len(self)
        if self._uniform:
            if self._rolling is None or length not in (
                self._rolling_length,
                self._rolling_length + 1,
            ):
                values = [float(self.data[i]) for i in range(1 - self.p.period, 1)]
                self._rolling = _RollingSimpleMoments(values)
            else:
                self._rolling.update(float(self.data[0]), replace=length == self._rolling_length)
            self._rolling_length = length
            mean, sigma = self._rolling.result()
        else:
            values = [float(self.data[i]) for i in range(1 - self.p.period, 1)]
            previous = (
                None if length == self._minperiod else (self.lines.mean[-1], self.lines.sigma[-1])
            )
            mean, sigma = self._calculate(values, previous)
        self.lines.mean[0], self.lines.sigma[0] = mean, sigma

    def once(self, start, end):
        data = self.data.array
        means, sigmas = self.lines.mean.array, self.lines.sigma.array
        while len(means) < end:
            means.append(float("nan"))
        while len(sigmas) < end:
            sigmas.append(float("nan"))
        first = self._minperiod - 1
        rolling = None
        for i in range(max(start, first), min(end, len(data))):
            if self._uniform:
                if rolling is None:
                    rolling = _RollingSimpleMoments(data[i - self.p.period + 1 : i + 1])
                else:
                    rolling.update(data[i])
                means[i], sigmas[i] = rolling.result()
            else:
                values = data[i - self.p.period + 1 : i + 1]
                previous = None if i == first else (means[i - 1], sigmas[i - 1])
                means[i], sigmas[i] = self._calculate(values, previous)


class StandardDeviation(Indicator):
    """Moving standard deviation, with a declared stable smoothing kernel.

    Built-in SMA, WMA, EMA and SMMA are supported. A custom moving average
    must declare exactly one class-level callable:

    * ``stddev_weights(period)`` returns ``period`` finite nonnegative weights
      in oldest-to-newest order, with a positive sum. The weights are normalized.
    * ``stddev_alpha(period)`` returns a finite alpha in ``(0, 1]`` for an
      exponentially weighted recurrence seeded with a period-sized SMA.

    The custom class author must ensure the declaration matches the moving
    average's actual mathematical semantics. Other classes, including
    subclasses without their own declaration, are rejected at initialization.

    With a second data argument, the result retains the historical formula
    ``sqrt(E[x**2] - external_mean**2)`` (absolute difference when safepow
    is true), rather than computing variance around the external mean.
    Missing observations propagate through recursive EMA/SMMA, while finite
    rolling windows recover after missing values leave the window.
    """

    alias = ("StdDev",)
    _mindatas = 2
    lines = ("stddev",)
    params = (("period", 20), ("movav", MovAv.Simple), ("safepow", True))

    def _plotlabel(self):
        labels = [self.p.period]
        labels += [self.p.movav] * self.p.notdefault("movav")
        return labels

    def __init__(self):
        super().__init__()
        weights, alpha = _stddev_kernel(self.p.movav, self.p.period)
        self._use_external_mean = len(self.datas) > 1
        self._moments = _StableDeviationMoments(
            self.data, period=self.p.period, weights=weights, alpha=alpha
        )
        self.updateminperiod(self._moments._minperiod)

    def _finish(self, mean, sigma, external):
        if not math.isfinite(mean) or not math.isfinite(sigma):
            return float("nan")
        if external is None:
            return sigma
        if not math.isfinite(external):
            return float("nan")
        if mean == external:
            return sigma
        scale = max(abs(mean), abs(sigma), abs(external))
        if scale == 0:
            return 0.0
        # Divide before multiplying to keep finite large means from overflowing.
        delta = mean - external
        delta = delta / scale if math.isfinite(delta) else mean / scale - external / scale
        difference = (sigma / scale) ** 2 + delta * (mean / scale + external / scale)
        if self.p.safepow:
            difference = abs(difference)
        return scale * math.sqrt(max(0.0, difference))

    def next(self):
        external = float(self.data1[0]) if self._use_external_mean else None
        self.lines.stddev[0] = self._finish(self._moments.mean[0], self._moments.sigma[0], external)

    def once(self, start, end):
        means = self._moments.mean.array
        sigmas = self._moments.sigma.array
        external = self.data1.array if self._use_external_mean else None
        output = self.lines.stddev.array
        while len(output) < end:
            output.append(float("nan"))
        limit = min(end, len(means), len(sigmas), len(external) if external is not None else end)
        for i in range(start, limit):
            output[i] = self._finish(
                means[i], sigmas[i], external[i] if external is not None else None
            )


# Average deviation
class MeanDeviation(Indicator):
    """MeanDeviation (alias MeanDev)

    Calculates the Mean Deviation of the passed data for a given period

    Note:
      - If 2 datas are provided as parameters, the second is considered to be the
        mean of the first

    Formula:
      - mean = MovingAverage(data, period) (or provided mean)
      - absdeviation = abs (data - mean)
      - meandev = MovingAverage(absdeviation, period)

    See:
      - https://en.wikipedia.org/wiki/Average_absolute_deviation
    """

    alias = ("MeanDev",)

    lines = ("meandev",)
    params = (
        ("period", 20),
        ("movav", MovAv.Simple),
    )

    def _plotlabel(self):
        plabels = [self.p.period]
        plabels += [self.p.movav] * self.p.notdefault("movav")
        return plabels

    def __init__(self):
        """Initialize the Mean Deviation indicator.

        Creates the mean deviation calculation using either
        external mean or calculated moving average.
        """
        # CRITICAL: Match master branch behavior
        # If 2 datas are provided, the 2nd is considered to be the mean of the first
        if len(self.datas) > 1:
            mean = self.data1
        else:
            mean = self.p.movav(self.data, period=self.p.period)

        absdev = abs(self.data - mean)
        self.lines.meandev = self.p.movav(absdev, period=self.p.period)


StdDev = StandardDeviation
MeanDev = MeanDeviation
