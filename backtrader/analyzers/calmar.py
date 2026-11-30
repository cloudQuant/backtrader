#!/usr/bin/env python
"""Calmar Ratio Analyzer Module - Calmar ratio calculation.

This module provides the Calmar analyzer for calculating the Calmar
ratio (annual return divided by maximum drawdown).

Classes:
    Calmar: Analyzer that calculates Calmar ratio.

Example:
    >>> cerebro = bt.Cerebro()
    >>> cerebro.addanalyzer(bt.analyzers.Calmar, _name='calmar')
    >>> results = cerebro.run()
    >>> print(results[0].analyzers.calmar.get_analysis())
"""

import calendar
import collections
import datetime
import math

from ..analyzer import TimeFrameAnalyzerBase
from ..dataseries import TimeFrame
from ..metabase import OwnerContext
from ._strategy_scope import portfolio_observation, record_result_gap, scoped_missing_input
from .drawdown import TimeDrawDown

__all__ = ["Calmar"]


# Calculate Calmar ratio. Overall, this Calmar calculation is not very successful, or the analyzer/observer series indicators are not very efficient in usage
# Consider creating an analysis module similar to pyfolio
class Calmar(TimeFrameAnalyzerBase):
    """This analyzer calculates the CalmarRatio
    timeframe which can be different from the one used in the underlying data
    Params:

      - ``timeframe`` (default: ``None``)
        If ``None`` the ``timeframe`` of the first data in the system will be
        used

        Pass ``TimeFrame.NoTimeFrame`` to consider the entire dataset with no
        time constraints

      - ``compression`` (default: ``None``)

        Only used for sub-day timeframes to, for example, work on an hourly
        timeframe by specifying "TimeFrame.Minutes" and 60 as compression

        If compression is None, then the compression of the first data in the system will be
        used
      - *None*

      - ``fund`` (default: ``None``)

        If ``None``, the actual mode of the broker (fundmode - True/False) will
        be autodetected to decide if the returns are based on the total net
        asset value or on the fund value. See ``set_fundmode`` in the broker
        documentation

        Set it to ``True`` or ``False`` for a specific behavior

      - ``tann``: actual compressed periods per year, required for sub-day
        or custom periods. Defaults to 252 daily, 52 weekly, 12 monthly,
        and 1 yearly, divided by the requested compression.

    The ratio uses the most recent ``period`` completed period returns and
    their rolling period-close maximum drawdown, including the opening value. Until the
    window is complete, or if its drawdown is zero, the ratio is NaN.
    Compressed calendar buckets are anchored at Gregorian year 1; weeks begin
    on Monday. An explicit ``tann`` is not divided by compression.

    See also:

      - https://en.wikipedia.org/wiki/Calmar_ratio

    Methods:
      - ``get_analysis``

        Returns a OrderedDict with a key for the time period and the
        corresponding rolling Calmar ratio

    Attributes:
      - ``calmar`` the latest calculated calmar ratio
    """

    # Modules used
    packages = (
        "collections",
        "math",
    )
    # Parameters
    params = (
        ("timeframe", TimeFrame.Months),  # default in calmar
        ("period", 36),
        ("fund", None),
        ("tann", None),
    )

    # Calculate max drawdown
    def __init__(self, *args, **kwargs):
        """Initialize the Calmar analyzer.

        Args:
            *args: Positional arguments.
            **kwargs: Keyword arguments for analyzer parameters.
        """
        # Call parent class __init__ method to support timeframe and compression parameters
        super().__init__(*args, **kwargs)

        self.calmar = None
        self._fundmode = None
        self._values = None
        self._mdd = None
        # Use OwnerContext so child analyzer can find this as its parent
        with OwnerContext.set_owner(self):
            self._maxdd = TimeDrawDown(
                timeframe=self.p.timeframe, compression=self.p.compression, fund=self.p.fund
            )

    # Start
    def start(self):
        """Initialize the analyzer at the start of the backtest.

        Sets up the maximum drawdown tracking, value history queue,
        and fund mode.
        """
        # Max drawdown rate
        if not isinstance(self.p.period, int) or self.p.period <= 0:
            raise ValueError("Calmar period must be a positive integer")
        if self.p.tann is not None:
            self._annual_periods = self.p.tann
        else:
            base_periods = {
                TimeFrame.Days: 252.0,
                TimeFrame.Weeks: 52.0,
                TimeFrame.Months: 12.0,
                TimeFrame.Years: 1.0,
            }.get(self.timeframe)
            self._annual_periods = (
                base_periods / self.compression if base_periods is not None else None
            )
        if (
            self._annual_periods is None
            or not math.isfinite(self._annual_periods)
            or self._annual_periods <= 0
        ):
            raise ValueError("Calmar requires positive tann for this timeframe")
        self._values = collections.deque(maxlen=self.p.period + 1)
        self._current_value = None
        self._current_key = None
        # fundmode
        if self.p.fund is None:
            self._fundmode = self.strategy.broker.fundmode
        else:
            self._fundmode = self.p.fund
        # Add different values to self._values based on fundmode
        if not self._fundmode:
            self._values.append(portfolio_observation(self.strategy, consumer=self))
        else:
            self._values.append(portfolio_observation(self.strategy, fund=True, consumer=self))

    def on_dt_over(self):
        """Finish the preceding period before sampling the new one."""
        if self._current_key is not None:
            self._finish_period()
        self._current_key = self.dtkey

    def _get_dt_cmpkey(self, dt, tf=None):
        """Group calendar timeframes by compression, unlike the base helper."""
        tf = self.timeframe if tf is None else tf
        compression = self.compression
        if isinstance(compression, bool) or not isinstance(compression, int) or compression < 1:
            raise ValueError("Calmar compression must be a positive integer")
        if tf == TimeFrame.Years:
            group = (dt.year - 1) // compression
            year = min((group + 1) * compression, 9999)
            return group, datetime.date(year, 12, 31)
        if tf == TimeFrame.Months:
            group = ((dt.year - 1) * 12 + dt.month - 1) // compression
            last_month = min((group + 1) * compression - 1, 9999 * 12 - 1)
            year, month = divmod(last_month, 12)
            year, month = year + 1, month + 1
            return group, datetime.datetime(year, month, calendar.monthrange(year, month)[1])
        if tf in (TimeFrame.Weeks, TimeFrame.Days):
            # Gregorian ordinal 1 is a Monday, so weeks are Monday-Sunday.
            span = compression * (7 if tf == TimeFrame.Weeks else 1)
            group = (dt.toordinal() - 1) // span
            end = min((group + 1) * span, datetime.date.max.toordinal())
            return group, datetime.datetime.combine(datetime.date.fromordinal(end), datetime.time())
        return super()._get_dt_cmpkey(dt, tf)

    def next(self):
        self._current_value = portfolio_observation(
            self.strategy, fund=self._fundmode, consumer=self
        )

    def _finish_period(self):
        self._values.append(self._current_value)
        self.calmar = float("nan")
        values = list(self._values)
        try:
            if len(values) == self.p.period + 1 and all(math.isfinite(v) and v > 0 for v in values):
                peak = values[0]
                drawdown = 0.0
                for value in values:
                    peak = max(peak, value)
                    drawdown = max(drawdown, 1.0 - value / peak)
                if drawdown:
                    annual_return = (values[-1] / values[0]) ** (
                        self._annual_periods / self.p.period
                    ) - 1.0
                    self.calmar = annual_return / drawdown
        except (TypeError, ValueError, OverflowError, ZeroDivisionError):
            pass
        if scoped_missing_input(self.strategy, *values):
            record_result_gap(self)
        self.rets[self._current_key] = self.calmar

    def stop(self):
        """Finalize the analysis when backtest ends.

        Triggers one final Calmar ratio calculation.
        """
        if self._current_key is not None:
            self._finish_period()
