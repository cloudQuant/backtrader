"""Isomorphic Backtrader live & historical backfill feed over ``UnifiedTradingSessionProtocol`` (I16-S08)."""

from __future__ import annotations

from collections import deque
from datetime import datetime
from typing import Any

from bt_api_base.contracts import BarSnapshot, TickerSnapshot

from ...dataseries import date2num
from ...feed import DataBase


class BaseBtApiFeed(DataBase):
    """Data feed ingesting historical ``get_bars`` backfill and live stream ``BarSnapshot``s."""

    params = (
        ("symbol", ""),
        ("timeframe_label", "1m"),
        ("backfill_limit", 100),
        ("historical_only", False),
    )

    def __init__(self, store: Any = None, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.store = store
        self._queue: deque[BarSnapshot] = deque()
        self._last_open_time_utc: datetime | None = None
        if self.store is not None:
            self.store.register_feed(self)

    @property
    def symbol_code(self) -> str:
        sym = getattr(self.p, "symbol", "") or getattr(self.p, "dataname", "")
        return str(sym)

    def start(self) -> None:
        super().start()
        if self.store is not None:
            self.store.start(data=self)
            limit = int(getattr(self.p, "backfill_limit", 0))
            if limit > 0 and self.symbol_code:
                bars = self.store.session.get_bars(
                    self.store.route,
                    self.symbol_code,
                    str(getattr(self.p, "timeframe_label", "1m")),
                    limit=limit,
                )
                for b in bars:
                    self.push_market_payload(b)

    def islive(self) -> bool:
        return not bool(getattr(self.p, "historical_only", False))

    def push_market_payload(self, payload: BarSnapshot | TickerSnapshot) -> None:
        if isinstance(payload, BarSnapshot):
            if payload.symbol != self.symbol_code:
                return
            if (
                self._last_open_time_utc is not None
                and payload.open_time_utc <= self._last_open_time_utc
            ):
                return
            self._last_open_time_utc = payload.open_time_utc
            self._queue.append(payload)
        elif isinstance(payload, TickerSnapshot):
            if payload.symbol != self.symbol_code or payload.last_price is None:
                return
            if (
                self._last_open_time_utc is not None
                and payload.observed_at_utc <= self._last_open_time_utc
            ):
                return
            px = payload.last_price
            synth = BarSnapshot(
                route=payload.route,
                symbol=payload.symbol,
                timeframe=str(getattr(self.p, "timeframe_label", "tick")),
                open_time_utc=payload.observed_at_utc,
                open=px,
                high=px,
                low=px,
                close=px,
                volume=payload.bid_size or px * 0,
                is_closed=True,
            )
            self._last_open_time_utc = payload.observed_at_utc
            self._queue.append(synth)

    def _load(self) -> bool | None:
        if not self._queue and self.store is not None:
            self.store.drain_events()
        if not self._queue:
            return False if bool(getattr(self.p, "historical_only", False)) else None

        bar = self._queue.popleft()
        self.lines.datetime[0] = date2num(bar.open_time_utc)
        self.lines.open[0] = float(bar.open)
        self.lines.high[0] = float(bar.high)
        self.lines.low[0] = float(bar.low)
        self.lines.close[0] = float(bar.close)
        self.lines.volume[0] = float(bar.volume)
        self.lines.openinterest[0] = 0.0
        return True


class BtApiFeed(BaseBtApiFeed):
    """Primary public live data feed class."""


__all__ = ["BaseBtApiFeed", "BtApiFeed"]
