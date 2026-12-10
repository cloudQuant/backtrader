"""Isomorphic Backtrader live & historical backfill feed over ``UnifiedTradingSessionProtocol`` (I16-S08 / Iter 25)."""

from __future__ import annotations

import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from bt_api_base.contracts import BarSnapshot, TickerSnapshot

from ...dataseries import TimeFrame, date2num
from ...feed import DataBase


@dataclass(frozen=True, slots=True)
class _LiveTickEvent:
    symbol: str
    price: float
    volume: float
    timestamp: float
    datetime: datetime


@dataclass(frozen=True, slots=True)
class _WarmupBarItem:
    bar: BarSnapshot


@dataclass(frozen=True, slots=True)
class _LiveChannelEnvelope:
    channel_type: str
    data: Any
    channel_name: str
    _source_feed: Any


class BaseBtApiFeed(DataBase):
    """Data feed ingesting historical ``get_bars`` backfill, live bars, and real-time ticks."""

    params = (
        ("symbol", ""),
        ("timeframe_label", "1m"),
        ("backfill_limit", 100),
        ("backfill_start", True),
        ("prime_live_ticker", False),
        ("historical_only", False),
        ("qcheck", 0.05),
        ("price_tick", 0.01),
        ("event_time_max_age", 5.0),
        ("receive_time_max_age", 5.0),
        ("incomplete_volume_bars", "lines"),
        ("allow_stale_market_feed", True),
    )

    def __init__(self, store: Any = None, **kwargs: Any) -> None:
        self._explicit_timeframe_label = "timeframe_label" in kwargs
        self._extra_options: dict[str, Any] = {}
        known_keys = set(self.params._getkeys())
        clean_kwargs: dict[str, Any] = {}
        for k, v in kwargs.items():
            if k in known_keys or k in {"dataname", "name", "timeframe", "compression", "tz"}:
                clean_kwargs[k] = v
            else:
                self._extra_options[k] = v
        super().__init__(**clean_kwargs)
        self.store = store
        self._queue: deque[_WarmupBarItem | BarSnapshot | tuple[BarSnapshot, TickerSnapshot | None]] = deque()
        self._pending_ticks: deque[_LiveTickEvent] = deque()
        self._last_open_time_utc: datetime | None = None
        self._live_notified = False
        self._in_warmup = False
        self._had_warmup = False
        self._primed_live = False
        self._active_bucket: dict[str, Any] | None = None
        self._wall_clock_utc: Any = None
        self.latest_ticker: TickerSnapshot | None = None
        if self.store is not None:
            self.store.register_feed(self)

    @property
    def symbol_code(self) -> str:
        sym = getattr(self.p, "symbol", "") or getattr(self.p, "dataname", "")
        return str(sym)

    def _resolved_timeframe_label(self) -> str:
        if self._explicit_timeframe_label:
            return str(getattr(self.p, "timeframe_label", "1m"))
        comp = max(1, int(getattr(self, "_compression", 1) or 1))
        if self._timeframe == TimeFrame.Seconds:
            return f"{comp}s"
        if self._timeframe == TimeFrame.Minutes:
            return f"{comp}m"
        return str(getattr(self.p, "timeframe_label", "1m"))

    def _now_wall_utc(self) -> datetime:
        fn = getattr(self, "_wall_clock_utc", None)
        if callable(fn):
            val = fn()
            return val if val.tzinfo is not None else val.replace(tzinfo=UTC)
        return datetime.now(UTC)

    def _flush_expired_bucket(self) -> bool:
        """Close active sub-minute/minute tick bucket once wall-clock crosses bucket end (I17-08)."""
        cur = self._active_bucket
        if cur is None or not bool(cur.get("live_wall_eligible", False)):
            return False
        bucket_sec = int(cur.get("bucket_sec", 0) or 0)
        if bucket_sec <= 0:
            return False
        now_sec = int(self._now_wall_utc().timestamp())
        if now_sec < int(cur["bucket_start"]) + bucket_sec:
            return False
        self._active_bucket = None
        closed_bar = BarSnapshot(
            route=cur["route"],
            symbol=cur["symbol"],
            timeframe=f"{bucket_sec}s",
            open_time_utc=cur["open_time_utc"],
            open=cur["open"],
            high=cur["high"],
            low=cur["low"],
            close=cur["close"],
            volume=cur["volume"],
            is_closed=True,
        )
        if (
            self._last_open_time_utc is None
            or closed_bar.open_time_utc > self._last_open_time_utc
        ):
            self._last_open_time_utc = closed_bar.open_time_utc
            self._queue.append(closed_bar)
            return True
        return False

    def enqueue_warmup_bars(self, bars: Sequence[BarSnapshot]) -> int:
        """Enqueue historical backfill bars without premature ``LIVE`` status notification."""
        added = 0
        for bar in bars:
            if bar.symbol != self.symbol_code:
                continue
            if (
                self._last_open_time_utc is not None
                and bar.open_time_utc <= self._last_open_time_utc
            ):
                continue
            self._last_open_time_utc = bar.open_time_utc
            self._queue.append(_WarmupBarItem(bar=bar))
            added += 1
        if added > 0 and self.islive():
            self._in_warmup = True
            self._had_warmup = True
        return added

    def start(self) -> None:
        super().start()
        self._live_notified = False
        self._in_warmup = False
        self._had_warmup = False
        self._primed_live = False
        self._active_bucket = None
        if self.store is not None:
            self.store.start(data=self)
            limit = int(getattr(self.p, "backfill_limit", 0))
            do_backfill = bool(getattr(self.p, "backfill_start", True))
            if do_backfill and limit > 0 and self.symbol_code:
                supports_kline = True
                try:
                    cap = self.store.session.capabilities(self.store.route)
                    supports_kline = bool(getattr(cap, "supports", lambda _c: True)("kline_history"))
                except Exception:
                    supports_kline = True
                if supports_kline:
                    try:
                        bars = self.store.session.get_bars(
                            self.store.route,
                            self.symbol_code,
                            self._resolved_timeframe_label(),
                            limit=limit,
                        )
                        self.enqueue_warmup_bars(bars)
                    except Exception:
                        pass
            if bool(getattr(self.p, "prime_live_ticker", False)) and self.islive() and self.symbol_code:
                try:
                    tk = self.store.session.get_ticker(self.store.route, self.symbol_code)
                    if tk.last_price is not None and tk.last_price > 0:
                        self.latest_ticker = tk
                        self._primed_live = True
                        if not self._had_warmup:
                            self.push_market_payload(tk)
                except Exception:
                    pass

    def islive(self) -> bool:
        return not bool(getattr(self.p, "historical_only", False))

    def _end_warmup_if_drained(self) -> None:
        if not self._queue or not isinstance(self._queue[0], _WarmupBarItem):
            if self._in_warmup:
                self._in_warmup = False
            if self._had_warmup or self._primed_live:
                self._emit_live_status_once()

    def haslivedata(self) -> bool:
        self._end_warmup_if_drained()
        self._flush_expired_bucket()
        return bool(self._queue or self._pending_ticks)

    def do_qcheck(self, onoff: bool, qlapse: float) -> None:
        if not onoff or self.haslivedata():
            return
        raw_qcheck = float(getattr(self.p, "qcheck", 0.05) or 0.05)
        # Iteration 26 WP26-03: event-driven ZMQ SUB wakeup cuts tick latency from ~25-50ms
        # down to <1.5ms while keeping idle poll frequency low.
        sess = getattr(self.store, "sdk_api", None) if self.store is not None else None
        if sess is not None and bool(getattr(sess, "has_push_wakeup", False)):
            is_bar_tf = int(getattr(self, "_timeframe", 0) or 0) >= int(TimeFrame.Minutes)
            wait_cap = 0.90 if is_bar_tf else 0.15
            wait_s = max(0.005, min(wait_cap, max(raw_qcheck, wait_cap) - float(qlapse or 0.0)))
            self.store.wait_for_event(wait_s)
            return
        qwait = max(0.0, raw_qcheck - float(qlapse or 0.0))
        if qwait > 0:
            cap = 0.20 if (self._timeframe == TimeFrame.Minutes and raw_qcheck >= 0.05) else 0.05
            time.sleep(min(qwait, cap))

    def _emit_live_status_once(self) -> None:
        if not self._live_notified and self.islive() and not self._in_warmup:
            self._live_notified = True
            self.put_notification(self.LIVE)

    def _bucket_seconds(self) -> int:
        comp = max(1, int(getattr(self, "_compression", 1) or 1))
        if self._timeframe == TimeFrame.Seconds:
            return comp
        if self._timeframe == TimeFrame.Minutes:
            return comp * 60
        return 0

    def _dispatch_tick_to_cerebro(self, tick_evt: _LiveTickEvent) -> None:
        owner_cerebro = getattr(getattr(self, "_env", None), "dispatch_channel_event", None)
        if not callable(owner_cerebro):
            broker = getattr(self._env, "_broker", None) if hasattr(self, "_env") else None
            owner_cerebro = getattr(getattr(broker, "cerebro", None), "dispatch_channel_event", None)
        if callable(owner_cerebro):
            owner_cerebro(
                _LiveChannelEnvelope(
                    channel_type="tick",
                    data=tick_evt,
                    channel_name=self.symbol_code,
                    _source_feed=self,
                )
            )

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
            self._emit_live_status_once()
            self._queue.append(payload)
            return

        if isinstance(payload, TickerSnapshot):
            if payload.symbol != self.symbol_code or payload.last_price is None:
                return
            self.latest_ticker = payload
            self._emit_live_status_once()
            px = payload.last_price
            vol = payload.bid_size if payload.bid_size is not None else Decimal(0)
            obs_utc = payload.observed_at_utc
            if obs_utc.tzinfo is None:
                obs_utc = obs_utc.replace(tzinfo=UTC)

            bucket_sec = self._bucket_seconds()
            if bucket_sec > 0:
                ts_sec = int(obs_utc.timestamp())
                b_start = (ts_sec // bucket_sec) * bucket_sec
                b_start_utc = datetime.fromtimestamp(b_start, tz=UTC)
                live_wall_ok = bool(
                    self.islive()
                    and (
                        callable(getattr(self, "_wall_clock_utc", None))
                        or abs((self._now_wall_utc() - obs_utc).total_seconds()) <= 300.0
                    )
                )
                cur = self._active_bucket
                if cur is not None and b_start < cur["bucket_start"]:
                    # CR28-26: ignore out-of-order late ticks belonging to an older bar bucket.
                    return
                if self._last_open_time_utc is not None and b_start_utc <= self._last_open_time_utc:
                    return
                if cur is not None and b_start > cur["bucket_start"]:
                    closed_bar = BarSnapshot(
                        route=payload.route,
                        symbol=payload.symbol,
                        timeframe=f"{bucket_sec}s",
                        open_time_utc=cur["open_time_utc"],
                        open=cur["open"],
                        high=cur["high"],
                        low=cur["low"],
                        close=cur["close"],
                        volume=cur["volume"],
                        is_closed=True,
                    )
                    if (
                        self._last_open_time_utc is None
                        or closed_bar.open_time_utc > self._last_open_time_utc
                    ):
                        self._last_open_time_utc = closed_bar.open_time_utc
                        self._queue.append(closed_bar)
                    cur = None
                if cur is None:
                    self._active_bucket = {
                        "route": payload.route,
                        "symbol": payload.symbol,
                        "bucket_sec": bucket_sec,
                        "bucket_start": b_start,
                        "open_time_utc": b_start_utc,
                        "open": px,
                        "high": px,
                        "low": px,
                        "close": px,
                        "volume": max(Decimal(0), vol),
                        "live_wall_eligible": live_wall_ok,
                    }
                else:
                    cur["high"] = max(cur["high"], px)
                    cur["low"] = min(cur["low"], px)
                    cur["close"] = px
                    cur["volume"] += max(Decimal(0), vol)
                    if live_wall_ok:
                        cur["live_wall_eligible"] = True
                self._pending_ticks.append(
                    _LiveTickEvent(
                        symbol=payload.symbol,
                        price=float(px),
                        volume=float(max(Decimal(0), vol)),
                        timestamp=obs_utc.timestamp(),
                        datetime=obs_utc,
                    )
                )
                return

            if self._last_open_time_utc is not None and obs_utc <= self._last_open_time_utc:
                return
            synth = BarSnapshot(
                route=payload.route,
                symbol=payload.symbol,
                timeframe=str(getattr(self.p, "timeframe_label", "tick")),
                open_time_utc=obs_utc,
                open=px,
                high=px,
                low=px,
                close=px,
                volume=max(Decimal(0), vol),
                is_closed=True,
            )
            self._last_open_time_utc = obs_utc
            self._queue.append((synth, payload))

    def _check(self, forcedata: Any = None) -> None:
        del forcedata
        self._end_warmup_if_drained()
        if self.store is not None and not self._queue:
            poller = getattr(self.store, "poll_market_events", None)
            if callable(poller):
                poller()
            else:
                self.store.drain_events()
        self._flush_expired_bucket()
        while self._pending_ticks and len(self) > 0:
            self._dispatch_tick_to_cerebro(self._pending_ticks.popleft())

    def _load(self) -> bool | None:
        self._end_warmup_if_drained()
        if not self._queue and self.store is not None:
            poller = getattr(self.store, "poll_market_events", None)
            if callable(poller):
                poller()
            else:
                self.store.drain_events()
        self._flush_expired_bucket()
        while self._pending_ticks and len(self) > 0:
            self._dispatch_tick_to_cerebro(self._pending_ticks.popleft())
        if not self._queue:
            return False if bool(getattr(self.p, "historical_only", False)) else None

        item = self._queue.popleft()
        if isinstance(item, _WarmupBarItem):
            self._in_warmup = self.islive()
            bar, raw_tick = item.bar, None
        elif isinstance(item, tuple):
            self._in_warmup = False
            self._emit_live_status_once()
            bar, raw_tick = item
        else:
            self._in_warmup = False
            self._emit_live_status_once()
            bar, raw_tick = item, None

        self.lines.datetime[0] = date2num(bar.open_time_utc)
        self.lines.open[0] = float(bar.open)
        self.lines.high[0] = float(bar.high)
        self.lines.low[0] = float(bar.low)
        self.lines.close[0] = float(bar.close)
        self.lines.volume[0] = float(bar.volume)
        self.lines.openinterest[0] = 0.0

        if raw_tick is not None and raw_tick.last_price is not None:
            obs_utc = raw_tick.observed_at_utc
            if obs_utc.tzinfo is None:
                obs_utc = obs_utc.replace(tzinfo=UTC)
            self._dispatch_tick_to_cerebro(
                _LiveTickEvent(
                    symbol=raw_tick.symbol,
                    price=float(raw_tick.last_price),
                    volume=float(raw_tick.bid_size or 0),
                    timestamp=obs_utc.timestamp(),
                    datetime=obs_utc,
                )
            )
        return True


class BtApiFeed(BaseBtApiFeed):
    """Primary public live data feed class."""


__all__ = ["BaseBtApiFeed", "BtApiFeed"]
