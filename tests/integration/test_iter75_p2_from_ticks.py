"""Iteration 75 A06/F2: bar synthesis from ticks."""

import os
import tempfile
import unittest

import backtrader as bt
from backtrader import DataSubscription
from backtrader.stores.mixstore import MixStore

START = 1767225600


class _BarStrategy(bt.Strategy):
    subscribe = DataSubscription.BAR

    def __init__(self):
        self.bars = []
        self.steps = []

    def notify_bar(self, bar):
        self.bars.append((bar.timestamp, bar.open, bar.high, bar.low, bar.close, bar.volume))

    def next(self):
        self.steps.append((self.data.close[0], self.data.volume[0]))


class FromTicksTest(unittest.TestCase):
    def test_bucket_boundary_and_ohlcv(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "tick.csv")
            with open(path, "w", encoding="utf-8") as f:
                f.write("timestamp,symbol,price,volume,direction\n")
                for offset, price, vol in (
                    (1, 100, 2),
                    (20, 103, 1),
                    (59, 99, 3),
                    (60, 105, 4),
                    (120, 106, 1),
                ):
                    f.write("%d,X,%s,%s,buy\n" % (START + offset, price, vol))

            store = MixStore(
                sources={"X": {"tick": path}}, bar_mode="from_ticks", bar_seconds=60
            )
            cerebro = bt.Cerebro(stdstats=False)
            cerebro.setbroker(store.getbroker())
            cerebro.adddata(store.getdata(dataname="X"), name="X")
            cerebro.addstrategy(_BarStrategy)
            strat = cerebro.run()[0]

            self.assertEqual(
                strat.bars,
                [
                    (float(START + 60), 100.0, 103.0, 99.0, 99.0, 6.0),
                    (float(START + 120), 105.0, 105.0, 105.0, 105.0, 4.0),
                ],
            )
            self.assertEqual(strat.steps, [(99.0, 6.0), (105.0, 4.0)])

    def test_from_ticks_rejects_bar_source(self):
        with tempfile.TemporaryDirectory() as td:
            tick = os.path.join(td, "tick.csv")
            bar = os.path.join(td, "bar.csv")
            for p in (tick, bar):
                with open(p, "w", encoding="utf-8") as f:
                    f.write("timestamp,symbol\n")
            with self.assertRaises(Exception):
                MixStore(
                    sources={"X": {"tick": tick, "bar": bar}},
                    bar_mode="from_ticks",
                    bar_seconds=60,
                )


if __name__ == "__main__":
    unittest.main()
