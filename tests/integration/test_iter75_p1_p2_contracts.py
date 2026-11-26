"""Iteration 75 A03/A04/A08/A10: subscription, ordering, parsing, cleanup."""

import os
import tempfile
import unittest

import backtrader as bt
from backtrader import DataSubscription
from backtrader.events import TickEvent
from backtrader.feeds._iter75_feed import Iter75EventFeed
from backtrader.feeds._iter75_source import MergeCursor, SourceCursor, read_ticks
from backtrader.stores.mixstore import MixStore
from backtrader.stores.tickstore import TickStore

DATA = os.path.join(os.path.dirname(__file__), "..", "datas", "tick_data")
SYMBOL = "BTC/USDT"


class _Counter(bt.Strategy):
    def __init__(self):
        self.ticks = []
        self.obs = []
        self.funding = []
        self.bars = 0

    def notify_tick(self, tick):
        self.ticks.append(tick)

    def notify_orderbook(self, ob):
        self.obs.append(ob)

    def notify_funding(self, funding):
        self.funding.append(funding)

    def next(self):
        self.bars += 1


class _SubTick(_Counter):
    subscribe = DataSubscription.TICK


class _SubOB(_Counter):
    subscribe = DataSubscription.ORDERBOOK | DataSubscription.BAR


class _BadMask(_Counter):
    subscribe = 0


class Iter75ContractsTest(unittest.TestCase):
    def test_a03_subscription_filters_per_strategy(self):
        store = TickStore(
            sources={
                SYMBOL: {
                    "tick": os.path.join(DATA, "tick_BTC_USDT.csv"),
                    "orderbook": os.path.join(DATA, "orderbook_BTC_USDT.jsonl"),
                }
            }
        )
        cerebro = bt.Cerebro(stdstats=False)
        cerebro.setbroker(store.getbroker())
        cerebro.adddata(store.getdata(dataname=SYMBOL), name=SYMBOL)
        cerebro.addstrategy(_SubTick)
        cerebro.addstrategy(_SubOB)
        s1, s2 = cerebro.run()
        self.assertEqual(len(s1.ticks), 5000)
        self.assertEqual(s1.obs, [])
        self.assertEqual(s2.ticks, [])
        self.assertEqual(len(s2.obs), 5000)

    def test_a03_zero_and_unknown_mask_rejected(self):
        store = TickStore(
            sources={SYMBOL: {"tick": os.path.join(DATA, "tick_BTC_USDT.csv")}}
        )
        cerebro = bt.Cerebro(stdstats=False)
        cerebro.adddata(store.getdata(dataname=SYMBOL), name=SYMBOL)
        cerebro.addstrategy(_BadMask)
        with self.assertRaises(Exception):
            cerebro.run()

    def test_a04_merge_order_across_sources(self):
        with tempfile.TemporaryDirectory() as td:
            a = os.path.join(td, "a.csv")
            b = os.path.join(td, "b.csv")
            with open(a, "w", encoding="utf-8") as f:
                f.write("timestamp,symbol,price,volume,direction\n")
                for i in (1, 2, 3):
                    f.write("%d,X,%d,1,buy\n" % (i, i))
            with open(b, "w", encoding="utf-8") as f:
                f.write("timestamp,symbol,price,volume,direction\n")
                for i in (10, 11, 12):
                    f.write("%d,X,%d,1,buy\n" % (i, i))
            src_a = SourceCursor("a", "tick", a, "X", 0)
            src_b = SourceCursor("b", "tick", b, "X", 1)
            merge = MergeCursor([src_a, src_b])
            merge.open()
            try:
                prices = [merge.pop()[2].price for _ in range(6)]
                self.assertEqual(prices, [1.0, 2.0, 3.0, 10.0, 11.0, 12.0])
            finally:
                merge.close()

    def test_a08_bad_lines_skipped_with_diagnostics(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "bad.csv")
            with open(path, "w", encoding="utf-8") as f:
                f.write("timestamp,symbol,price,volume,direction\n")
                f.write("1,X,100,1,buy\n")
                f.write("2,X,nan,1,buy\n")
                f.write("3,X,101,-1,buy\n")
                f.write("4,X,102,1,sideways\n")
                f.write("5,X,103,1,sell\n")
            events = list(read_ticks(path, "X"))
            self.assertEqual([e[2].price for e in events], [100.0, 103.0])
            self.assertEqual([e[3] for e in events], [2, 6])

    def test_a10_open_failure_surfaces_before_events(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "tick.csv")
            with open(path, "w", encoding="utf-8") as f:
                f.write("timestamp,symbol,price,volume,direction\n1,X,100,1,buy\n")
            store = TickStore(sources={SYMBOL: {"tick": path}})
            os.remove(path)
            cerebro = bt.Cerebro(stdstats=False)
            cerebro.adddata(store.getdata(dataname=SYMBOL), name=SYMBOL)
            cerebro.addstrategy(_Counter)
            with self.assertRaises(Exception):
                cerebro.run()


if __name__ == "__main__":
    unittest.main()
