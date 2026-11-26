"""Focused runtime-event integration tests for TradeLogger."""

from __future__ import annotations

import datetime as dt
import json

import backtrader as bt
import pytest

from backtrader.brokers.tickbroker import TickBroker
from backtrader.channel import DataChannel, StreamingEventQueue
from backtrader.events import BarEvent, TickEvent

from tests.fixtures.fake_btapi import (
    DEFAULT_SYMBOL,
    FakeBtApiClient,
    make_bar,
    make_store,
    make_tick,
)


def _read_json_lines(path):
    """Read JSON lines from a file and return a list of parsed objects."""
    with open(path, "r", encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


class MemoryChannel(DataChannel):
    """In-memory data channel for testing."""

    def __init__(self, channel_type, symbol, events):
        """Initialize the memory channel.

        Args:
            channel_type: Type of the channel.
            symbol: Symbol for the channel.
            events: Iterable of events to yield.
        """
        super().__init__(symbol=symbol, validate=False, auto_fix=False)
        self.channel_type = channel_type
        self._events = list(events)

    def load(self):
        """Yield events from the internal list."""
        for event in self._events:
            yield event


class _ScalarLine:
    """Minimal line-like object for testing."""

    def __init__(self, value=0.0):
        """Initialize with a scalar value.

        Args:
            value: Scalar value to return for all indices.
        """
        self.value = value

    def __getitem__(self, index):
        """Return the scalar value."""
        return self.value

    def __setitem__(self, index, value):
        """Set the scalar value."""
        self.value = value

    def datetime(self, index=0):
        """Convert value to datetime using backtrader's num2date."""
        return bt.num2date(self.value)

    def date(self, index=0):
        """Return date portion of datetime."""
        return self.datetime(index).date()


class _PlaceholderParams:
    """Placeholder params object with a default sessionend time."""

    def __init__(self):
        """Initialize with default session end time."""
        self.sessionend = dt.time(23, 59, 59, 999990)


class ChannelPlaceholderData:
    """Minimal data feed placeholder for testing."""

    def __init__(self, symbol):
        """Initialize with the given symbol.

        Args:
            symbol: The symbol name.
        """
        self._name = symbol
        self.symbol = symbol
        self._compensate = None
        self._len = 0
        self.p = _PlaceholderParams()
        self.datetime = _ScalarLine(0.0)
        self.close = _ScalarLine(0.0)

    def __len__(self):
        """Return the current length."""
        return int(self._len)

    def __bool__(self):
        """Always return True."""
        return True

    @staticmethod
    def date2num(value):
        """Convert date to backtrader numeric format."""
        return bt.date2num(value)

    @staticmethod
    def num2date(value):
        """Convert backtrader numeric format to date."""
        return bt.num2date(value)














@pytest.mark.integration
def test_trade_logger_channel_run_entry_removed(tmp_path):
    """Iteration 75 requirement 7: channel run entry is removed."""
    cerebro = bt.Cerebro()
    cerebro.addstrategy(bt.Strategy)
    with pytest.raises(RuntimeError, match="ITER75_CHANNEL_RUN_ENTRY_REMOVED"):
        cerebro.run(channel=[])
    with pytest.raises(RuntimeError, match="ITER75_CHANNEL_RUN_ENTRY_REMOVED"):
        cerebro.run(channel=True)


@pytest.mark.integration
def test_channel_placeholder_datetime_supports_market_order_construction():
    """Channel placeholder data should expose datetime() for order initialization."""
    data = ChannelPlaceholderData("rb2610")
    sample_dt = dt.datetime(2024, 1, 1, 9, 0, 0)
    data.datetime[0] = bt.date2num(sample_dt)

    order = bt.BuyOrder(
        owner=None,
        data=data,
        size=1,
        exectype=bt.Order.Market,
    )

    assert order is not None
    assert order.data is data
    assert order.created.dt == bt.date2num(sample_dt)
