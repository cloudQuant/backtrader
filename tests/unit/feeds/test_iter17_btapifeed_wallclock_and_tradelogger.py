"""Iteration 17 I17-08 unit tests: BaseBtApiFeed wall-clock bucket closing & TradeLogger empty-data guard."""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import logging
from types import SimpleNamespace
from typing import Any

import backtrader as bt
from backtrader.feeds.btapifeed.base_btapi_feed import BtApiFeed
from backtrader.observers.trade_logger import TradeLogger
from bt_api_base.contracts import TickerSnapshot


def test_btapi_feed_closes_subminute_bucket_on_wall_clock_expiry_without_next_tick() -> None:
    cur_wall = [datetime(2026, 12, 7, 1, 0, 1, tzinfo=UTC)]
    feed = BtApiFeed(
        dataname="SA705",
        symbol="SA705",
        timeframe=bt.TimeFrame.Seconds,
        compression=5,
    )
    feed._wall_clock_utc = lambda: cur_wall[0]  # type: ignore[attr-defined]
    feed.start()

    # Push 2 ticks inside [01:00:00, 01:00:05)
    feed.push_market_payload(
        TickerSnapshot(
            route="CTP___FUTURE",
            symbol="SA705",
            last_price=Decimal("1410"),
            bid_size=Decimal("3"),
            observed_at_utc=datetime(2026, 12, 7, 1, 0, 1, tzinfo=UTC),
        )
    )
    cur_wall[0] = datetime(2026, 12, 7, 1, 0, 3, tzinfo=UTC)
    feed.push_market_payload(
        TickerSnapshot(
            route="CTP___FUTURE",
            symbol="SA705",
            last_price=Decimal("1415"),
            bid_size=Decimal("2"),
            observed_at_utc=datetime(2026, 12, 7, 1, 0, 3, tzinfo=UTC),
        )
    )

    # Before 01:00:05 wall clock, bucket is still accumulating
    feed._flush_expired_bucket()
    assert len(feed._queue) == 0

    # At 01:00:05 wall clock with ZERO new ticks arriving, _flush_expired_bucket seals the 5s bar!
    cur_wall[0] = datetime(2026, 12, 7, 1, 0, 5, tzinfo=UTC)
    feed._flush_expired_bucket()
    assert len(feed._queue) == 1
    closed = feed._queue.popleft()
    assert not isinstance(closed, tuple)
    assert closed.open == Decimal("1410")
    assert closed.high == Decimal("1415")
    assert closed.low == Decimal("1410")
    assert closed.close == Decimal("1415")
    assert closed.volume == Decimal("5")


def test_trade_logger_current_position_price_emits_zero_warning_on_empty_feed(
    caplog: Any,
) -> None:
    feed = BtApiFeed(dataname="SA705", symbol="SA705", timeframe=bt.TimeFrame.Minutes, compression=1)
    assert len(feed) == 0
    obs = TradeLogger.__new__(TradeLogger)
    obs._owner = SimpleNamespace(
        broker=SimpleNamespace(get_cached_mark_price=lambda _d: 1412.5)
    )
    pos = SimpleNamespace(size=1, price=1400.0)

    with caplog.at_level(logging.WARNING):
        px = obs._current_position_price(feed, pos)

    assert px == 1412.5
    assert not [r for r in caplog.records if "suppressed Exception" in r.getMessage()]
