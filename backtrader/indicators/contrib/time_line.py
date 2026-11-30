#!/usr/bin/env python
"""Functional-test indicators migrated to contrib.

Generated from a single functional strategy module to preserve file-local
helper functions and constants without cross-test name collisions.
"""

from datetime import time, timedelta

from backtrader.utils.dateintern import num2date

from .. import Indicator

__all__ = [
    "TimeLine",
]


class TimeLine(Indicator):
    """Time average price line indicator

    Calculate the cumulative average of closes in each wall-clock window.

    A window ends with the entire minute specified by ``day_end_time``;
    observations after that minute start the next window. Consequently a
    21:00 observation and the next calendar day's 09:00 observation belong
    to one window when the end is 15:00. If the exact ending bar is absent,
    the first observation after the boundary starts a new window. This is a
    wall-clock rule, not an exchange trading-day or holiday calendar: an
    interval with no data can cross one or more daily boundaries.
    """

    lines = ("day_avg_price",)
    params = (("day_end_time", (15, 0, 0)),)

    def __init__(self):
        """Initialize the TimeLine indicator.

        Creates an empty list of closing-price samples for the current
        wall-clock window.
        """
        self.day_close_price_list = []
        self._current_bar_length = None
        self._bar_base_prices = []
        self._bar_session_key = None
        self._bar_base_session_key = None

    def next(self):
        """Calculate the time average price for the current bar.

        Each completed or updated bar contributes its latest close exactly
        once to the current wall-clock window. The result is an unweighted
        mean of those close samples; it is not an exchange trading-day value
        or a volume-weighted measure of market participants' entry prices.
        """
        # Replay can deliver several updates for the same bar. Recalculate
        # from the completed bars so that only its latest close contributes.
        # Resolve all inputs before changing the running state, so a failed
        # conversion can be retried without committing a partial update.
        bar_length = len(self.data)
        close = self.data.close[0]
        current_datetime = num2date(self.data.datetime[0])
        current_hour = current_datetime.hour
        current_minute = current_datetime.minute
        # Label each wall-clock window by the date of its ending boundary.
        # Matching the entire ending minute preserves the existing contract.
        end_time = time(*self.p.day_end_time)
        session_key = current_datetime.date()
        if (current_hour, current_minute) > (end_time.hour, end_time.minute):
            session_key += timedelta(days=1)
        if bar_length == self._current_bar_length:
            base_prices = self._bar_base_prices
            base_session_key = self._bar_base_session_key
        else:
            base_prices = self.day_close_price_list[:]
            base_session_key = self._bar_session_key
        if session_key != base_session_key:
            base_prices = []
        prices = base_prices + [close]
        average = sum(prices) / len(prices)

        self.lines.day_avg_price[0] = average
        self.day_close_price_list = prices
        self._current_bar_length = bar_length
        self._bar_base_prices = base_prices
        self._bar_base_session_key = base_session_key
        self._bar_session_key = session_key
        self.current_datetime = current_datetime
        self.current_hour = current_hour
        self.current_minute = current_minute
