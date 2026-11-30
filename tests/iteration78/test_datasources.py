"""Regression for per-source ordering and tick-to-bar cursor delivery."""

import csv

import pytest

import backtrader as bt
from backtrader import errors
from backtrader.events import FundingEvent, TickEvent
from backtrader.feeds.data_sources import MergeCursor, SourceCursor, TickBarCursor
from backtrader.stores.mixstore import MixStore
from backtrader.stores.tickstore import TickStore


def _tick(ts, price=100, volume=1):
    return TickEvent(timestamp=ts, symbol="X", price=price, volume=volume, direction="buy")


def _source(source_id, entries, order=0):
    return SourceCursor(source_id, "tick", lambda: iter(entries), "X", order)


def _drain(cursor):
    result = []
    while True:
        best = cursor.peek()
        if best is None:
            return result
        head = best[2]
        assert cursor.peek()[2] is head
        assert cursor.pop() is head
        result.append(head)


def _tick_rows(times):
    return [
        (time, "tick", _tick(time, price=100 + i, volume=i + 1), i + 1)
        for i, time in enumerate(times)
    ]


def test_tick_bars_do_not_consume_boundary_ticks_or_publish_before_crossing():
    rows = _tick_rows([10, 20, 61, 61, 181])
    cursor = MergeCursor([TickBarCursor(_source("ticks", rows), 60, end_watermark=240)])
    cursor.open()
    try:
        actual = _drain(cursor)
    finally:
        cursor.close()
    assert [(t, kind, event.timestamp) for t, kind, event, _ in actual] == [
        (10, "tick", 10),
        (20, "tick", 20),
        (61, "tick", 61),
        (61, "tick", 61),
        (61, "bar", 60),
        (181, "tick", 181),
        (181, "bar", 120),
        (240, "bar", 240),
    ]
    bars = [event for _, kind, event, _ in actual if kind == "bar"]
    assert [(b.open, b.high, b.low, b.close, b.volume) for b in bars] == [
        (100, 101, 100, 101, 3),
        (102, 103, 102, 103, 7),
        (104, 104, 104, 104, 5),
    ]
    assert [event for _, kind, event, _ in actual if kind == "tick"] == [x[2] for x in rows]


def test_same_time_priority_across_sources_and_no_unproven_eof_bar():
    rows = _tick_rows([10, 60, 60])
    funding = FundingEvent(timestamp=60, symbol="X", rate=0.01)
    other = SourceCursor("funding", "funding", lambda: iter([(60, "funding", funding, 1)]), "X", 1)
    cursor = MergeCursor([TickBarCursor(_source("ticks", rows), 60), other])
    cursor.open()
    try:
        actual = _drain(cursor)
    finally:
        cursor.close()
    assert [(t, kind) for t, kind, _, _ in actual] == [
        (10, "tick"),
        (60, "funding"),
        (60, "tick"),
        (60, "tick"),
        (60, "bar"),
    ]
    assert actual[-1][2].timestamp == 60


@pytest.mark.parametrize("as_csv", [False, True])
def test_decreasing_source_fails_closed_even_with_multiple_sources(tmp_path, as_csv):
    if as_csv:
        path = tmp_path / "ticks.csv"
        with path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["timestamp", "price", "volume", "direction"])
            writer.writerows([[1, 100, 1, "buy"], [3, 101, 1, "buy"], [2, 102, 1, "buy"]])
        source = SourceCursor("bad", "tick", str(path), "X", 0)
    else:
        source = _source("bad", _tick_rows([1, 3, 2]))
    other = _source("good", _tick_rows([1, 2, 4]), 1)
    cursor = MergeCursor([source, other])
    cursor.open()
    try:
        with pytest.raises(
            errors.DataError, match=r"bad.*decreasing timestamp.*previous=3.*current=2"
        ):
            _drain(cursor)
        with pytest.raises(errors.DataError):
            source.peek()
    finally:
        cursor.close()


def test_source_equal_times_are_legal_and_stable():
    cursor = MergeCursor([_source("a", _tick_rows([1, 1]), 0), _source("b", _tick_rows([1, 1]), 1)])
    cursor.open()
    try:
        assert [row[2].price for row in _drain(cursor)] == [100, 101, 100, 101]
    finally:
        cursor.close()


@pytest.mark.parametrize("store_class", [TickStore, MixStore])
def test_real_store_cerebro_does_not_return_success_for_reversed_source(store_class):
    source = lambda: iter(_tick_rows([1, 3, 2]))
    kwargs = {"sources": {"X": {"tick": source}}}
    if store_class is MixStore:
        kwargs.update(bar_mode="from_ticks", bar_seconds=60)
    store = store_class(**kwargs)
    engine = bt.Cerebro(stdstats=False)
    engine.adddata(store.getdata(dataname="X"))
    engine.addstrategy(bt.Strategy)
    with pytest.raises(errors.DataError, match="decreasing timestamp"):
        engine.run()


def test_mixstore_delivers_crossing_tick_before_completed_bar():
    class Recorder(bt.Strategy):
        def __init__(self):
            self.events = []

        def notify_tick(self, tick):
            self.events.append(("tick", tick.timestamp, tick.price))

        def notify_bar(self, bar):
            self.events.append(("bar", bar.timestamp, bar.close))

    rows = _tick_rows([10, 65, 181])
    store = MixStore(
        sources={"X": {"tick": lambda: iter(rows)}}, bar_mode="from_ticks", bar_seconds=60
    )
    engine = bt.Cerebro(stdstats=False)
    engine.setbroker(store.getbroker())
    engine.adddata(store.getdata(dataname="X"))
    engine.addstrategy(Recorder)
    (strategy,) = engine.run()
    assert strategy.events == [
        ("tick", 10, 100),
        ("tick", 65, 101),
        ("bar", 60, 100),
        ("tick", 181, 102),
        ("bar", 120, 101),
    ]


@pytest.mark.parametrize("timestamp", [float("nan"), float("inf"), "10", True])
def test_invalid_callable_timestamp_is_rejected(timestamp):
    source = _source("bad", [(timestamp, "tick", _tick(1), 1)])
    with pytest.raises(errors.DataError, match="invalid or decreasing timestamp"):
        source.open()
    source.close()


@pytest.mark.parametrize("as_csv", [False, True])
def test_timestamp_regression_after_a_large_prefix_is_detected(tmp_path, as_csv):
    times = list(range(2048)) + [1024]
    if as_csv:
        path = tmp_path / "long.csv"
        with path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(["timestamp", "price", "volume", "direction"])
            writer.writerows((time, 100, 1, "buy") for time in times)
        source = SourceCursor("long", "tick", str(path), "X", 0)
    else:
        source = _source("long", _tick_rows(times))
    cursor = MergeCursor([source])
    cursor.open()
    try:
        with pytest.raises(errors.DataError, match=r"previous=2047.*current=1024"):
            _drain(cursor)
    finally:
        cursor.close()
