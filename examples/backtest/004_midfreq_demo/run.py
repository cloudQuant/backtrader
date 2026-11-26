"""Mid-frequency demo with mixed bar+orderbook data.

This example demonstrates a mid-frequency strategy that uses orderbook ratio
and SMA indicators to generate trading signals.
"""
import backtrader as bt

from backtrader.channel import DataChannel
from backtrader.brokers.mixbroker import MixBroker
from backtrader.events import BarEvent, OrderBookSnapshot, TickEvent
from backtrader.feeds.mixed_channel import MixedChannel
from backtrader.order import Order


class MemoryChannel(DataChannel):
    """In-memory data channel for demo purposes."""

    def __init__(self, channel_type, symbol, events):
        """Initialize memory channel.

        Args:
            channel_type: Type of the channel (tick, orderbook, etc.).
            symbol: Symbol for the channel.
            events: List of events to store.
        """
        super().__init__(symbol=symbol, validate=False, auto_fix=False)
        self.channel_type = channel_type
        self._events = list(events)

    def load(self):
        """Load events from the queue.

        Yields:
            Event objects from the internal queue.
        """
        for event in self._events:
            yield event


class DemoStrategy(bt.Strategy):
    """Demo strategy using orderbook ratio and SMA indicators."""

    params = (("symbol", "BTC/USDT"),)

    def __init__(self):
        """Initialize demo strategy."""
        self.pending_order = None
        self._data_obj = type("Data", (), {"_name": self.p.symbol, "symbol": self.p.symbol})()

    def notify_order(self, order):
        """Handle order status updates.

        Args:
            order: Order object with status information.
        """
        if order.status == order.Completed:
            side = "BUY" if order.isbuy() else "SELL"
            print(f"{side} filled @ {order.executed.price:.2f} size={order.executed.size:.2f}")
        if not order.alive():
            self.pending_order = None

    def notify_tick(self, tick):
        """Handle tick data and generate trading signals.

        Args:
            tick: Tick event data.
        """
        if self.pending_order is not None:
            return

        last_bar = self.context.get_last_bar(self.p.symbol)
        ratio = self.context.get_ob_ratio(self.p.symbol, levels=1, window=1)
        sma = self.context.get_sma(self.p.symbol, period=20)
        position = self.context.get_position(self.p.symbol)
        pos_size = position.size if position is not None else 0.0

        if last_bar is None or sma is None or ratio is None:
            return

        if pos_size <= 0.0 and ratio > 1.0 and last_bar.close > sma:
            print("signal: buy")
            self.pending_order = self.buy(data=self._data_obj, size=1, exectype=Order.Market)
        elif pos_size > 0.0 and ratio < 1.0 and last_bar.close < sma:
            print("signal: sell")
            self.pending_order = self.sell(data=self._data_obj, size=1, exectype=Order.Market)


def build_demo_queue(symbol):
    """Build demo event queue with tick, orderbook, and bar events.

    Args:
        symbol: Symbol for the demo events.

    Returns:
        MixedChannel: Channel containing all demo events.
    """
    tick_channel = MemoryChannel(
        "tick",
        symbol,
        [
            TickEvent(timestamp=21.0, symbol=symbol, price=20.0, volume=1.0),
            TickEvent(timestamp=22.0, symbol=symbol, price=20.0, volume=1.0),
            TickEvent(timestamp=24.0, symbol=symbol, price=1.0, volume=1.0),
            TickEvent(timestamp=25.0, symbol=symbol, price=1.0, volume=1.0),
        ],
    )
    orderbook_channel = MemoryChannel(
        "orderbook",
        symbol,
        [
            OrderBookSnapshot(
                timestamp=20.1,
                symbol=symbol,
                bids=[(20.0, 5.0)],
                asks=[(21.0, 1.0)],
            ),
            OrderBookSnapshot(
                timestamp=23.1,
                symbol=symbol,
                bids=[(1.0, 1.0)],
                asks=[(2.0, 5.0)],
            ),
        ],
    )
    bars = [
        BarEvent(
            timestamp=float(close_idx),
            symbol=symbol,
            open=float(close_idx),
            high=float(close_idx) + 0.5,
            low=max(float(close_idx) - 0.5, 0.1),
            close=float(close_idx),
            volume=10.0,
        )
        for close_idx in range(1, 21)
    ]
    bars.append(
        BarEvent(
            timestamp=23.0,
            symbol=symbol,
            open=1.0,
            high=1.5,
            low=0.5,
            close=1.0,
            volume=10.0,
        )
    )
    class _EventBundle:
        pass

    bundle = _EventBundle()
    bundle.tick_events = list(tick_channel.load())
    bundle.orderbook_events = list(orderbook_channel.load())
    bundle.bar_events = bars
    return bundle


def main():
    """Run the mid-frequency demo strategy through Store/Feed/Broker."""
    import os
    import sys

    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from _iter75_memory import memory_source

    from backtrader.stores.mixstore import MixStore

    symbol = "BTC/USDT"
    events = build_demo_queue(symbol)
    tick_events = events.tick_events
    ob_events = events.orderbook_events
    bar_events = events.bar_events

    store = MixStore(
        sources={
            symbol: {
                "tick": memory_source(tick_events),
                "orderbook": memory_source(ob_events),
                "bar": memory_source(bar_events),
            }
        },
        bar_mode="external",
    )
    cerebro = bt.Cerebro()
    broker = store.getbroker(cash=1000.0)
    broker.setcommission(commission=0.0, name=symbol)
    cerebro.setbroker(broker)
    cerebro.adddata(store.getdata(dataname=symbol), name=symbol)
    cerebro.addstrategy(DemoStrategy, symbol=symbol)

    print(f"initial cash: {broker.getcash():.2f}")
    results = cerebro.run()
    strat = results[0]
    print(f"final cash: {broker.getcash():.2f}")
    print(f"order history: {broker.order_history}")
    print(f"context attached: {hasattr(strat, 'context')}")


if __name__ == "__main__":
    main()
