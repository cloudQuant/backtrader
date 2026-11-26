"""Iteration 75 A02/F1: TickStore/TickFeed high-frequency closed loop."""

import os
import tempfile
import unittest

import backtrader as bt
from backtrader import DataSubscription
from backtrader.stores.tickstore import TickStore

DATA = os.path.join(os.path.dirname(__file__), "..", "datas", "tick_data")
SYMBOL = "BTC/USDT"


def _write_csv(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        f.write("timestamp,symbol,price,volume,direction\n")
        for row in rows:
            f.write(",".join(str(x) for x in row) + "\n")


class _F1Strategy(bt.Strategy):
    subscribe = DataSubscription.TICK | DataSubscription.ORDERBOOK

    def __init__(self):
        self.events = []

    def notify_orderbook(self, orderbook):
        self.events.append(("ob", orderbook.timestamp))
        if not self.position:
            self.buy(
                data=self.get_hft_data(SYMBOL),
                size=1.0,
                price=orderbook.asks[0][0],
                exectype=bt.Order.Market,
            )

    def notify_tick(self, tick):
        self.events.append(("tick", tick.price))
        self.events.append(("position", self.position.size))

    def notify_order(self, order):
        if order.status == order.Completed:
            self.events.append(("filled", order.price, order.data is self.get_hft_data(SYMBOL)))


class P1TickStoreTest(unittest.TestCase):
    def test_orderbook_order_fills_on_next_tick(self):
        with tempfile.TemporaryDirectory() as td:
            ob_path = os.path.join(td, "ob.jsonl")
            with open(ob_path, "w", encoding="utf-8") as f:
                import json

                f.write(
                    json.dumps(
                        {
                            "timestamp": 1.0,
                            "symbol": SYMBOL,
                            "bids": [[99.0, 10.0]],
                            "asks": [[101.0, 10.0]],
                        }
                    )
                    + "\n"
                )
            tick_path = os.path.join(td, "tick.csv")
            _write_csv(tick_path, [(2.0, SYMBOL, 100.0, 2.0, "buy")])

            store = TickStore(sources={SYMBOL: {"tick": tick_path, "orderbook": ob_path}})
            cerebro = bt.Cerebro(stdstats=False)
            cerebro.setbroker(store.getbroker(cash=1000.0))
            feed = store.getdata(dataname=SYMBOL)
            cerebro.adddata(feed, name=SYMBOL)
            cerebro.addstrategy(_F1Strategy)
            strat = cerebro.run()[0]

            self.assertEqual([e[0] for e in strat.events], ["ob", "filled", "tick", "position"])
            self.assertTrue(strat.events[1][2])
            self.assertEqual(strat.events[3][1], 1)
            self.assertEqual(len(feed), 0)
            self.assertIn(store, cerebro.stores)

    def test_real_sample_files_deliver(self):
        store = TickStore(
            sources={
                SYMBOL: {
                    "tick": os.path.join(DATA, "tick_BTC_USDT.csv"),
                    "orderbook": os.path.join(DATA, "orderbook_BTC_USDT.jsonl"),
                }
            }
        )
        cerebro = bt.Cerebro(stdstats=False)
        cerebro.setbroker(store.getbroker(cash=100000.0))
        cerebro.adddata(store.getdata(dataname=SYMBOL), name=SYMBOL)

        class Counter(bt.Strategy):
            def __init__(self):
                self.ticks = 0
                self.obs = 0
                self.bars = 0

            def notify_tick(self, tick):
                self.ticks += 1

            def notify_orderbook(self, orderbook):
                self.obs += 1

            def next(self):
                self.bars += 1

        cerebro.addstrategy(Counter)
        strat = cerebro.run()[0]
        self.assertEqual(strat.ticks, 5000)
        self.assertEqual(strat.obs, 5000)
        self.assertEqual(strat.bars, 0)

    def test_config_rejects_unknown_symbol(self):
        store = TickStore(
            sources={SYMBOL: {"tick": os.path.join(DATA, "tick_BTC_USDT.csv")}}
        )
        with self.assertRaises(Exception):
            store.getdata(dataname="UNKNOWN")


if __name__ == "__main__":
    unittest.main()
