"""Iteration 75 A05/F3: MixStore/MixFeed minute grouping with missing bars."""

import os
import tempfile
import unittest

import backtrader as bt
from backtrader import DataSubscription
from backtrader.stores.mixstore import MixStore

START = 1767225600  # 2026-01-01T00:00:00Z


def _write_bars(path, rows):
    with open(path, "w", encoding="utf-8") as f:
        f.write("timestamp,symbol,open,high,low,close,volume\n")
        for ts, symbol, close in rows:
            f.write(
                "%d,%s,%s,%s,%s,%s,1\n"
                % (START + ts, symbol, close, close, close, close)
            )


class _F3Strategy(bt.Strategy):
    subscribe = DataSubscription.BAR

    def __init__(self):
        self.bars = []
        self.steps = []

    def notify_bar(self, bar):
        self.bars.append((bar.timestamp, bar.symbol, bar.close))

    def next(self):
        self.steps.append(
            (
                self.datetime[0],
                tuple(len(d) for d in self.datas),
                tuple(d.datetime[0] if len(d) else 0 for d in self.datas),
                tuple(d.close[0] if len(d) else 0 for d in self.datas),
            )
        )


class P2MixStoreTest(unittest.TestCase):
    def test_f3_three_symbols_missing_middle_bar(self):
        with tempfile.TemporaryDirectory() as td:
            paths = {}
            for sym in ("A", "B", "C"):
                paths[sym] = os.path.join(td, "%s.csv" % sym)
            _write_bars(paths["A"], [(60, "A", 10), (120, "A", 11), (180, "A", 12)])
            _write_bars(paths["B"], [(60, "B", 20), (180, "B", 22)])
            _write_bars(paths["C"], [(60, "C", 30), (120, "C", 31), (180, "C", 32)])

            store = MixStore(
                sources={s: {"bar": p} for s, p in paths.items()},
                bar_mode="external",
            )
            cerebro = bt.Cerebro(stdstats=False)
            cerebro.setbroker(store.getbroker(cash=1000.0))
            feeds = []
            for sym in ("A", "B", "C"):
                feed = store.getdata(dataname=sym)
                feeds.append(feed)
                cerebro.adddata(feed, name=sym)
            cerebro.addstrategy(_F3Strategy)
            strat = cerebro.run()[0]

            self.assertEqual(len(strat.bars), 8)
            self.assertEqual(len(strat.steps), 3)
            self.assertEqual([s[1] for s in strat.steps], [(1, 1, 1), (2, 1, 2), (3, 2, 3)])
            # Missing B at minute 120 keeps its previous timestamp and price.
            self.assertEqual(strat.steps[1][2][1], strat.steps[0][2][1])
            self.assertEqual(strat.steps[1][3][1], 20)
            for feed in feeds:
                self.assertEqual(len(feed), 3 if feed._name != "B" else 2)

    def test_f3_missing_symbol_as_data0(self):
        with tempfile.TemporaryDirectory() as td:
            paths = {}
            for sym in ("A", "B", "C"):
                paths[sym] = os.path.join(td, "%s.csv" % sym)
            _write_bars(paths["A"], [(60, "A", 10), (120, "A", 11), (180, "A", 12)])
            _write_bars(paths["B"], [(60, "B", 20), (180, "B", 22)])
            _write_bars(paths["C"], [(60, "C", 30), (120, "C", 31), (180, "C", 32)])
            store = MixStore(
                sources={s: {"bar": p} for s, p in paths.items()},
                bar_mode="external",
            )
            cerebro = bt.Cerebro(stdstats=False)
            cerebro.setbroker(store.getbroker())
            for sym in ("B", "A", "C"):
                cerebro.adddata(store.getdata(dataname=sym), name=sym)
            cerebro.addstrategy(_F3Strategy)
            strat = cerebro.run()[0]
            self.assertEqual(len(strat.bars), 8)
            self.assertEqual(len(strat.steps), 3)
            self.assertEqual([s[1] for s in strat.steps], [(1, 1, 1), (1, 2, 2), (2, 3, 3)])
            # Strategy clock still advances to minute 120 even though data0(B) has no bar.
            self.assertEqual(
                [bt.num2date(s[0]).minute for s in strat.steps], [1, 2, 3]
            )

    def test_config_rejects_missing_bar_source(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "tick.csv")
            with open(path, "w", encoding="utf-8") as f:
                f.write("timestamp,symbol,price,volume,direction\n")
            with self.assertRaises(Exception):
                MixStore(sources={"A": {"tick": path}}, bar_mode="external")


if __name__ == "__main__":
    unittest.main()
