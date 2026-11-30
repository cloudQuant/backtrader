#!/usr/bin/env python
"""TRIX Indicator Module - Triple exponential moving average slope.

This module provides the TRIX indicator developed by Jack Hutson in the
1980s to show the rate of change of a triple smoothed moving average.

Classes:
    Trix: TRIX indicator (alias: TRIX).
    TrixSignal: TRIX with signal line.

Example:
    class MyStrategy(bt.Strategy):
        def __init__(self):
            self.trix = bt.indicators.TRIX(self.data.close, period=15)

        def next(self):
            if self.trix[0] > 0:
                self.buy()
"""

from . import Indicator
from .ema import EMA


class Trix(Indicator):
    """
    Defined by Jack Hutson in the 80s and shows the Rate of Change (%) or slope
    of a triple exponentially smoothed moving average

    Formula:
      - ema1 = EMA(data, period)
      - ema2 = EMA(ema1, period)
      - ema3 = EMA(ema2, period)
      - trix = 100 * (ema3 - ema3(-1)) / ema3(-1)

      The final formula can be simplified to: 100 * (ema3 / ema3(-1) - 1)

    The moving average used is the one originally defined by Wilder,
    the SmoothedMovingAverage

    See:
      - https://en.wikipedia.org/wiki/Trix_(technical_analysis)
      - http://stockcharts.com/school/doku.php?id=chart_school:technical_indicators:trix
    """

    alias = ("TRIX",)
    lines = ("trix",)
    params = (
        ("period", 15),
        ("_rocperiod", 1),
        ("_movav", EMA),
    )

    plotinfo = {"plothlines": [0.0]}

    def _plotlabel(self):
        plabels = [self.p.period]
        plabels += [self.p._rocperiod] * self.p.notdefault("_rocperiod")
        plabels += [self.p._movav] * self.p.notdefault("_movav")
        return plabels

    def __init__(self):
        """Initialize the TRIX indicator.

        Creates triple EMA structure for TRIX calculation.
        """
        super().__init__()
        self.ema1 = self.p._movav(self.data, period=self.p.period)
        self.ema2 = self.p._movav(self.ema1, period=self.p.period)
        self.ema3 = self.p._movav(self.ema2, period=self.p.period)
        # The rate-of-change needs ``rocperiod`` bars beyond the last EMA's
        # first value.  Include an upstream source's minperiod as well as the
        # three EMA stages themselves.
        self._minperiod = max(
            self.ema3._minperiod + self.p._rocperiod,
            3 * self.p.period + self.p._rocperiod - 2,
        )

    def _value_at(self, index, ema3_array):
        """Return one TRIX value using the same zero-denominator rule as next."""
        if index < getattr(self, "_trix_minperiod", self._minperiod) - 1:
            return float("nan")

        previous_index = index - self.p._rocperiod
        if previous_index < 0 or previous_index >= len(ema3_array) or index >= len(ema3_array):
            return float("nan")

        ema3_curr = float(ema3_array[index])
        ema3_prev = float(ema3_array[previous_index])
        if ema3_prev != 0:
            return 100.0 * (ema3_curr / ema3_prev - 1.0)
        return 0.0

    def next(self):
        """Calculate TRIX for the current bar.

        Formula: TRIX = 100 * (ema3 / ema3_rocperiod_ago - 1.0)
        """
        rocperiod = self.p._rocperiod
        ema3_curr = self.ema3[0]
        ema3_prev = self.ema3[-rocperiod]
        if ema3_prev != 0:
            self.lines.trix[0] = 100.0 * (ema3_curr / ema3_prev - 1.0)
        else:
            self.lines.trix[0] = 0.0

    def once(self, start, end):
        """Calculate TRIX in runonce mode.

        Computes triple EMA rate of change percentage for ``[start, end)``.
        """
        ema3_array = self.ema3.lines[0].array
        larray = self.lines.trix.array

        if start >= end:
            return

        while len(larray) < end:
            larray.append(float("nan"))

        write_start = max(0, start)
        write_end = min(end, len(ema3_array))

        for i in range(write_start, write_end):
            larray[i] = self._value_at(i, ema3_array)

        for i in range(max(write_start, write_end), end):
            larray[i] = float("nan")


class TrixSignal(Trix):
    """
    Extension of Trix with a signal line (ala MACD)

    Formula:
      - trix = Trix(data, period)
      - signal = EMA(trix, sigperiod)

    See:
      - http://stockcharts.com/school/doku.php?id=chart_school:technical_indicators:trix
    """

    # Do not let subclass registration replace the public TRIX alias with
    # this longer-warmup, two-line variant.
    alias = ()
    lines = ("signal",)
    params = (("sigperiod", 9),)

    def __init__(self):
        super().__init__()
        self._trix_minperiod = self._minperiod
        self._minperiod += self.p.sigperiod - 1
        self.signal_alpha = 2.0 / (1.0 + self.p.sigperiod)
        self.signal_alpha1 = 1.0 - self.signal_alpha
        for line in self.lines:
            line.updateminperiod(self._minperiod)

    def prenext(self):
        if len(self) >= self._trix_minperiod:
            Trix.next(self)

    def preonce(self, start, end):
        Trix.once(self, start, end)

    def nextstart(self):
        Trix.next(self)
        values = [self.lines.trix[-i] for i in range(self.p.sigperiod)]
        self.lines.signal[0] = sum(values) / self.p.sigperiod

    def next(self):
        Trix.next(self)
        self.lines.signal[0] = (
            self.lines.signal[-1] * self.signal_alpha1 + self.lines.trix[0] * self.signal_alpha
        )

    def once(self, start, end):
        Trix.once(self, start, end)
        out = self.lines.signal.array
        trix = self.lines.trix.array
        while len(out) < end:
            out.append(float("nan"))
        seed = self._minperiod - 1
        if start <= seed < min(end, len(trix)):
            out[seed] = sum(trix[seed - self.p.sigperiod + 1 : seed + 1]) / self.p.sigperiod
        first = max(start, seed + 1)
        if first >= min(end, len(trix)):
            return
        previous = out[first - 1]
        if previous != previous:
            # An independently requested segment may not have a computed
            # signal prefix. Reconstruct its state without writing that prefix.
            ema3 = self.ema3.lines[0].array
            previous = (
                sum(self._value_at(i, ema3) for i in range(seed - self.p.sigperiod + 1, seed + 1))
                / self.p.sigperiod
            )
            for i in range(seed + 1, first):
                previous = (
                    previous * self.signal_alpha1 + self._value_at(i, ema3) * self.signal_alpha
                )
        for i in range(first, min(end, len(trix))):
            previous = previous * self.signal_alpha1 + trix[i] * self.signal_alpha
            out[i] = previous
