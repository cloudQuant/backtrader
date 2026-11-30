#!/usr/bin/env python
"""Example 3: Order book depth backtesting with TickBroker.

Demonstrates using OrderBookChannel + TickBroker + Cerebro for precise
order matching against order book depth, including market impact.

Usage:
    # First generate test data:
    python tools/generate_test_data.py --type orderbook --rows 5000

    # Then run:
    python examples/backtest/011_hft_backtest/orderbook_backtest.py
"""

import backtrader as bt
from backtrader.brokers.matching import LinearImpactModel
from backtrader.brokers.tickbroker import TickBroker
from backtrader.stores.tickstore import TickStore
from backtrader.utils.paths import data_path


class OBSpreadStrategy(bt.Strategy):
    """Strategy that trades based on order book spread and depth.

    Buys when spread narrows and bid depth is strong,
    sells when spread widens and ask depth is strong.

    Attributes:
        spreads: List of recent spread values for averaging.
        pos: Current position count (positive=long, negative=short).
        trades: Total number of trades executed.
    """

    params = (("symbol", "BTC/USDT"),)

    def __init__(self):
        """Initialize the strategy with empty tracking variables."""
        self.spreads = []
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

    def notify_orderbook(self, ob):
        """Process order book updates and generate trading signals.

        Maintains a rolling window of spreads and calculates bid/ask
        depth ratios to identify trading opportunities.

        Args:
            ob: OrderBook object with bids, asks, and spread data.
        """
        if ob.symbol != self.p.symbol:
            return

        if not ob.bids or not ob.asks:
            return

        spread = ob.spread
        self.spreads.append(spread)
        if len(self.spreads) > 100:
            self.spreads.pop(0)

        if len(self.spreads) < 20:
            return

        avg_spread = sum(self.spreads) / len(self.spreads)

        # Calculate bid/ask depth ratio
        bid_depth = sum(v for _, v in ob.bids[:5])
        ask_depth = sum(v for _, v in ob.asks[:5])
        depth_ratio = bid_depth / ask_depth if ask_depth > 0 else 1.0

        # Tight spread + strong bid depth → buy
        data = self.get_hft_data(self.p.symbol)
        if self.pending_order is not None:
            return
        position = self.getposition(data).size
        if spread < avg_spread * 0.8 and depth_ratio > 1.5 and position <= 0:
            self.pending_order = self.buy(data=data, size=0.05, exectype=0)

        # Wide spread + strong ask depth → sell
        elif spread > avg_spread * 1.2 and depth_ratio < 0.7 and position > 0:
            self.pending_order = self.sell(data=data, size=position, exectype=0)

    def stop(self):
        """Print final statistics when backtesting completes."""
        print(f"Strategy finished: {self.trades} trades")


def main():
    """Run the order book backtest demonstration.

    Loads order book data from JSONL file, initializes the Cerebro
    engine with TickBroker, and executes the OBSpreadStrategy.

    Raises:
        SystemExit: If the required data file is not found.
    """
    symbol = "BTC/USDT"
    fixture = "tests/datas/tick_data/orderbook_%s.jsonl" % symbol.replace("/", "_")
    try:
        ob_file = data_path(fixture)
    except FileNotFoundError:
        print(f"BLOCKED: Data file not found: {fixture}")
        print("Generate test data first: python tools/generate_test_data.py --type orderbook")
        raise SystemExit(2) from None

    # 1. Assemble the historical Store/Feed/Broker trio.
    store = TickStore(sources={symbol: {"orderbook": str(ob_file)}})

    # 2. TickBroker handles order-book depth matching; enable_impact activates
    # the supplied impact model.
    impact_model = LinearImpactModel(coefficient=0.0005)
    broker = store.getbroker(
        cash=100000.0, impact_model=impact_model, enable_impact=True
    )
    cerebro = bt.Cerebro()
    cerebro.setbroker(broker)
    cerebro.adddata(store.getdata(dataname=symbol, depth=20), name=symbol)
    cerebro.addstrategy(OBSpreadStrategy, symbol=symbol)

    # 3. Run
    print(f"Running order book backtest on {ob_file}...")
    print(f"Initial cash: {cerebro.broker.getcash():.2f}")
    print("Market impact model: LinearImpactModel(coefficient=0.0005)")

    results = cerebro.run()

    # 4. Report
    strat = results[0]
    broker = cerebro.broker
    print(f"\n{'='*50}")
    print("Order Book Backtest Results")
    print(f"{'='*50}")
    print(f"OB snapshots processed: {strat._event_count}")
    print(f"Trades executed:        {strat.trades}")
    print(f"Final cash:             {broker.getcash():.2f}")
    print(f"Portfolio value:        {broker.getvalue():.2f}")
    print(f"P&L:                    {broker.getvalue() - 100000:.2f}")


if __name__ == "__main__":
    main()
