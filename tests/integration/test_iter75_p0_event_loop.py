"""Iteration 75 A01: normal cerebro.run() consumes events before any bar."""

import unittest

import backtrader as bt
from backtrader.events import DataSubscription, TickEvent
from backtrader.feeds._iter75_feed import Iter75EventFeed
from backtrader.feeds._iter75_source import SourceCursor


class _ListSource:
    def __init__(self, rows):
        self._rows = list(rows)
        self._head = None

    def open(self):
        self._pull()

    def _pull(self):
        self._head = self._rows.pop(0) if self._rows else None

    def peek(self):
        return self._head

    def pop(self):
        head = self._head
        self._pull()
        return head

    def close(self):
        self._head = None


class _ListCursor:
    def __init__(self, rows):
        self.source = _ListSource(rows)

    def open(self):
        self.source.open()

    def close(self):
        self.source.close()

    def peek(self):
        head = self.source.peek()
        if head is None:
            return None
        return (head[0], 20, 0, head[3]), self.source, head

    def pop(self):
        return self.source.pop()


class _ProbeFeed(Iter75EventFeed):
    pass


class _ProbeStrategy(bt.Strategy):
    subscribe = DataSubscription.TICK

    def __init__(self):
        self.calls = []

    def start(self):
        self.calls.append(("start", len(self.data)))

    def notify_tick(self, tick):
        self.calls.append(("tick", tick.price, len(self.data)))

    def prenext(self):
        self.calls.append(("prenext",))

    def nextstart(self):
        self.calls.append(("nextstart",))

    def next(self):
        self.calls.append(("next",))

    def stop(self):
        self.calls.append(("stop", len(self.data)))


class P0EventLoopTest(unittest.TestCase):
    def test_two_ticks_no_bar_step(self):
        rows = []
        for ts, price in ((1.0, 100.0), (2.0, 101.0)):
            rows.append(
                (ts, "tick", TickEvent(timestamp=ts, symbol="X", price=price, volume=1.0), 1)
            )
        feed = _ProbeFeed(symbol="X", cursor=_ListCursor(rows))
        cerebro = bt.Cerebro(stdstats=False)
        cerebro.adddata(feed, name="X")
        cerebro.addstrategy(_ProbeStrategy)
        results = cerebro.run()
        strat = results[0]
        tick_calls = [c for c in strat.calls if c[0] == "tick"]
        bar_calls = [c[0] for c in strat.calls if c[0] in ("prenext", "nextstart", "next")]
        self.assertEqual(strat.calls[0][0], "start")
        self.assertEqual(strat.calls[-1][0], "stop")
        self.assertEqual([c[1] for c in tick_calls], [100.0, 101.0])
        self.assertEqual([c[2] for c in tick_calls], [0, 0])
        self.assertEqual(bar_calls, [])
        self.assertEqual(len(feed), 0)

    def test_default_and_stepwise_flags_both_deliver(self):
        for preload, runonce in ((True, True), (False, False)):
            with self.subTest(preload=preload, runonce=runonce):
                rows = [
                    (
                        1.0,
                        "tick",
                        TickEvent(timestamp=1.0, symbol="X", price=100.0, volume=1.0),
                        1,
                    )
                ]
                feed = _ProbeFeed(symbol="X", cursor=_ListCursor(rows))
                cerebro = bt.Cerebro(stdstats=False, preload=preload, runonce=runonce)
                cerebro.adddata(feed, name="X")
                cerebro.addstrategy(_ProbeStrategy)
                strat = cerebro.run()[0]
                self.assertEqual([c for c in strat.calls if c[0] == "tick"], [("tick", 100.0, 0)])
                self.assertEqual(len(feed), 0)


if __name__ == "__main__":
    unittest.main()
