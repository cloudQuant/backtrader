"""1-Minute Triple-EMA Ribbon + ATR Volatility Breakout Trend Strategy (BINANCE___SWAP SOL-USDT).

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Combines a 3-EMA trend ribbon (`fast_ema > mid_ema > slow_ema`) with an ATR breakout
envelope and trailing ATR stop on ``SOL-USDT`` 1-minute bars.
"""

from __future__ import annotations

import contextlib
import time
from typing import Any

import backtrader as bt


class Trend1mSolEmaAtrBreakoutStrategy(bt.Strategy):
    """1m Triple-EMA + ATR breakout trend-following strategy on BINANCE___SWAP SOL-USDT."""

    params = (
        ("symbol", "SOL-USDT"),
        ("order_qty", 2.0),
        ("fast_period", 8),
        ("mid_period", 21),
        ("slow_period", 50),
        ("atr_period", 14),
        ("breakout_atr_mult", 0.9),
        ("trail_atr_mult", 1.8),
        ("price_tick", 0.01),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 3.0),
        ("position_read_backoff_seconds", 2.0),
        ("order_cooldown_seconds", 1.0),
    )

    def __init__(self) -> None:
        self.data_feed = self.resolve_data(self.p.symbol)
        self.ema_fast = bt.indicators.EMA(self.data_feed.close, period=int(self.p.fast_period))
        self.ema_mid = bt.indicators.EMA(self.data_feed.close, period=int(self.p.mid_period))
        self.ema_slow = bt.indicators.EMA(self.data_feed.close, period=int(self.p.slow_period))
        self.atr = bt.indicators.ATR(self.data_feed, period=int(self.p.atr_period))

        self.trailing_stop: float = 0.0
        self.pending_orders: dict[int, Any] = {}
        self.position_cache: float = 0.0
        self._pos_backoff_until: float = 0.0
        self._refusal_backoff_until: float = 0.0
        self._last_submit_at: float = 0.0
        self._last_order_status: dict[int, int] = {}
        self.signal_count: int = 0
        self.completed_orders: int = 0

    def log(self, message: str) -> None:
        if self.p.print_log:
            print(f"[{self.__class__.__name__}] {message}", flush=True)

    def notify_order(self, order: Any) -> None:
        prev = self._last_order_status.get(order.ref)
        if prev == order.status:
            return
        self._last_order_status[order.ref] = order.status
        if order.status in (bt.Order.Submitted, bt.Order.Accepted):
            return
        if order.status in (bt.Order.Partial, bt.Order.Completed):
            self.completed_orders += 1
            self._pos_backoff_until = 0.0
            self.get_net_position()
            self.log(f"order {order.ref} {order.getstatusname()} {self.p.symbol}")
        elif order.status == bt.Order.Rejected:
            self._refusal_backoff_until = time.monotonic() + float(self.p.reject_backoff_seconds)
        if not order.alive():
            self.pending_orders.pop(order.ref, None)

    def is_live_ready(self) -> bool:
        if any(getattr(d, "_in_warmup", False) for d in self.datas):
            return False
        q = getattr(self.data_feed, "_queue", None)
        return not (q is not None and len(q) > 0) and len(self.data_feed) > 0

    def resolve_data(self, symbol: str) -> Any:
        with contextlib.suppress(Exception):
            found = self.getdatabyname(symbol)
            if found is not None:
                return found
        return self.datas[0]

    def get_net_position(self) -> float:
        now_m = time.monotonic()
        if now_m < self._pos_backoff_until:
            return self.position_cache
        try:
            reader = getattr(self.broker, "get_strategy_position", None)
            pos = (
                reader(self, self.data_feed)
                if callable(reader)
                else self.broker.getposition(self.data_feed)
            )
            self.position_cache = float(getattr(pos, "size", 0.0) or 0.0)
            return self.position_cache
        except Exception:
            self._pos_backoff_until = now_m + float(self.p.position_read_backoff_seconds)
            return self.position_cache

    def _rebalance(self, target_qty: float, tag: str) -> None:
        now_m = time.monotonic()
        if not self.p.enable_trading or now_m < self._refusal_backoff_until:
            return
        if any(o.alive() for o in self.pending_orders.values()):
            return
        if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
            return
        cur = self.get_net_position()
        delta = round(target_qty - cur, 2)
        if abs(delta) < 1e-4:
            return
        side = "buy" if delta > 0 else "sell"
        close_only = abs(target_qty) < 1e-4
        try:
            fn = self.buy if side == "buy" else self.sell
            order = fn(
                data=self.data_feed,
                size=round(abs(delta), 2),
                exectype=bt.Order.Market,
                offset="close" if close_only else "auto",
                reduce_only=close_only,
                signal_tag=tag,
            )
            if order is not None:
                self._last_submit_at = now_m
                self.signal_count += 1
                if order.alive():
                    self.pending_orders[order.ref] = order
        except Exception as exc:
            self.log(f"{tag}: rebalance failed ({exc})")
            self._refusal_backoff_until = now_m + float(self.p.reject_backoff_seconds)

    def next(self) -> None:
        min_bars = max(int(self.p.slow_period), int(self.p.atr_period)) + 2
        if not self.is_live_ready() or len(self.data_feed) < min_bars:
            return
        close = float(self.data_feed.close[0])
        ef = float(self.ema_fast[0])
        em = float(self.ema_mid[0])
        es = float(self.ema_slow[0])
        atr_v = float(self.atr[0])
        if close <= 0 or atr_v <= 0:
            return

        cur_pos = self.get_net_position()
        qty = round(float(self.p.order_qty), 2)

        if cur_pos > 0:
            self.trailing_stop = max(
                self.trailing_stop, close - float(self.p.trail_atr_mult) * atr_v
            )
            if close <= self.trailing_stop or ef < em:
                self._rebalance(0.0, "sol_trend_exit_long")
                self.trailing_stop = 0.0
            return

        if cur_pos < 0:
            new_stop = close + float(self.p.trail_atr_mult) * atr_v
            self.trailing_stop = min(self.trailing_stop, new_stop) if self.trailing_stop > 0 else new_stop
            if close >= self.trailing_stop or ef > em:
                self._rebalance(0.0, "sol_trend_exit_short")
                self.trailing_stop = 0.0
            return

        if ef > em > es and close >= (em + float(self.p.breakout_atr_mult) * atr_v):
            self.trailing_stop = close - float(self.p.trail_atr_mult) * atr_v
            self._rebalance(qty, "sol_ema_atr_breakout_long")
        elif ef < em < es and close <= (em - float(self.p.breakout_atr_mult) * atr_v):
            self.trailing_stop = close + float(self.p.trail_atr_mult) * atr_v
            self._rebalance(-qty, "sol_ema_atr_breakout_short")
