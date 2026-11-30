#!/usr/bin/env python
"""Example 1: Pure tick-level backtesting.

Demonstrates using TickChannel + TickBroker + Cerebro for tick-level order
matching with a standard bt.Strategy subclass.

Usage:
    # First generate test data:
    python tools/generate_test_data.py --type tick --rows 10000

    # Then run:
    python examples/backtest/011_hft_backtest/tick_backtest.py
"""

import backtrader as bt
from backtrader.brokers.tickbroker import TickBroker
from backtrader.stores.tickstore import TickStore
from backtrader.utils.paths import data_path


class SimpleTickStrategy(bt.Strategy):
    """Simple mean-reversion strategy on tick data.

    Buys when price drops below moving average, sells when above.
    Uses a simple rolling average of last N tick prices.
    """

    params = (
        ("symbol", "BTC/USDT"),
        ("window", 50),
    )

    def __init__(self):
        """Initialize the strategy with price tracking and position state."""
        self.prices = []
        self.pending_order = None
        self._counted_fills = set()
        self.trades = 0

    def notify_order(self, order):
        """Count orders with real fills once; keep a live partial order pending."""
        if order.executed.size and order.ref not in self._counted_fills:
            self._counted_fills.add(order.ref)
            self.trades += 1
        if (self.pending_order is not None and order.ref == self.pending_order.ref
                and not order.alive()):
            self.pending_order = None

    def notify_tick(self, tick):
        """Process incoming tick data and execute mean-reversion logic.

        Args:
            tick: The tick object containing price data.
        """
        if tick.symbol != self.p.symbol:
            return

        self.prices.append(tick.price)
        if len(self.prices) > self.p.window:
            self.prices.pop(0)

        if len(self.prices) < self.p.window:
            return

        avg = sum(self.prices) / len(self.prices)
        data = self.get_hft_data(self.p.symbol)

        if self.pending_order is not None:
            return
        position = self.getposition(data).size

        # Simple mean reversion
        if tick.price < avg * 0.999 and position <= 0:
            self.pending_order = self.buy(data=data, size=0.1, exectype=0)

        elif tick.price > avg * 1.001 and position > 0:
            self.pending_order = self.sell(data=data, size=position, exectype=0)

    def log(self, txt, dt=None, level="info"):
        """Log a message with strategy prefix.

        Args:
            txt: The message text to log.
            dt: Deprecated timestamp parameter (unused).
            level: Log level (unused).
        """
        print(f"[Strategy] {txt}")

    def stop(self):
        """Print strategy completion statistics."""
        print(f"Strategy finished: {self.trades} trades, " f"ticks processed: {self._tick_count}")


def main():
    """Run the tick-level backtest example.

    Creates a TickChannel with test data, sets up Cerebro with TickBroker,
    runs the strategy, and prints results.
    """
    symbol = "BTC/USDT"
    fixture = "tests/datas/tick_data/tick_%s.csv" % symbol.replace("/", "_")
    try:
        data_file = data_path(fixture)
    except FileNotFoundError:
        print(f"BLOCKED: Data file not found: {fixture}")
        print("Generate test data first: python tools/generate_test_data.py --type tick")
        raise SystemExit(2) from None

    # 1. Assemble the historical Store/Feed/Broker trio.
    store = TickStore(sources={symbol: {"tick": str(data_file)}})
    cerebro = bt.Cerebro()
    cerebro.setbroker(store.getbroker(cash=100000.0, slippage_perc=0.0001))
    cerebro.adddata(store.getdata(dataname=symbol), name=symbol)
    cerebro.addstrategy(SimpleTickStrategy, symbol=symbol, window=100)

    print(f"Running tick backtest on {data_file}...")
    print(f"Initial cash: {cerebro.broker.getcash():.2f}")

    results = cerebro.run()

    # 4. Report
    strat = results[0]
    broker = cerebro.broker
    print(f"\n{'='*50}")
    print("Tick Backtest Results")
    print(f"{'='*50}")
    print(f"Events processed: {strat._event_count}")
    print(f"Trades executed:  {strat.trades}")
    print(f"Final cash:       {broker.getcash():.2f}")
    print(f"Portfolio value:  {broker.getvalue():.2f}")
    print(f"P&L:              {broker.getvalue() - 100000:.2f}")
    print(f"Ticks processed:  {broker.tick_count}")


if __name__ == "__main__":
    main()
