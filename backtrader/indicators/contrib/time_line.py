#!/usr/bin/env python
"""Functional-test indicators migrated to contrib.

Generated from a single functional strategy module to preserve file-local
helper functions and constants without cross-test name collisions.
"""

from datetime import time

from backtrader.utils.dateintern import num2date

from .. import Indicator

__all__ = [
    "TimeLine",
]


class TimeLine(Indicator):
    """Time average price line indicator

    Calculate the cumulative average of the day's closing prices as the time average price line
    """

    lines = ("day_avg_price",)
    params = (("day_end_time", (15, 0, 0)),)

    def __init__(self):
        """Initialize the TimeLine indicator.

        Creates an empty list to store closing prices for the current day.
        The cumulative average of these prices will be calculated as the
        time average price line.
        """
        self.day_close_price_list = []
        self._current_bar_length = None
        self._bar_base_prices = []
        self._bar_date = None
        self._bar_is_end = False

    def next(self):
        """Calculate the time average price for the current bar.

        This method is called for each bar in the data series. It:
        1. Appends the current bar's close price to the day's price list
        2. Calculates the cumulative average of all prices in the list
        3. Resets the price list at the end of the trading day

        The time average price line is useful for intraday strategies as it
        represents the average entry price of all market participants throughout
        the day.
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
        # Sessions use the feed's calendar date. The configured end closes a
        # session after the current bar, even when more bars arrive that date.
        # Date changes also start a session when the end bar is absent.
        end_time = time(*self.p.day_end_time)
        reset = (current_datetime.hour, current_datetime.minute) == (end_time.hour, end_time.minute)
        if current_datetime.date() != self._bar_date:
            base_prices = []
        elif bar_length == self._current_bar_length:
            base_prices = self._bar_base_prices
        elif self._bar_is_end:
            base_prices = []
        else:
            base_prices = self.day_close_price_list[:]
        prices = base_prices + [close]
        average = sum(prices) / len(prices)

        self.lines.day_avg_price[0] = average
        self.day_close_price_list = prices
        self._current_bar_length = bar_length
        self._bar_base_prices = base_prices
        self._bar_is_end = reset
        self._bar_date = current_datetime.date()
        self.current_datetime = current_datetime
        self.current_hour = current_hour
        self.current_minute = current_minute
