"""1-Minute SuperTrend + ADX Trend-Following Strategy (BINANCE___SWAP BTC-USDT).

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Computes stateful ATR SuperTrend upper/lower ratcheting bands plus Wilder ADX trend
strength filter on 1-minute bars:
- Enters Long when SuperTrend flips bullish and `ADX >= min_adx`;
- Enters Short when SuperTrend flips bearish and `ADX >= min_adx`;
- Exits immediately when SuperTrend band breaks against the open position.
"""

from __future__ import annotations

import contextlib
import time
from typing import Any

import backtrader as bt


class Trend1mBtcSuperTrendAdxStrategy(bt.Strategy):
    """1m SuperTrend + ADX trend-following strategy on BINANCE___SWAP BTC-USDT."""

    params = (
        ("symbol", "BTC-USDT"),
        ("order_qty", 0.01),
        ("atr_period", 10),
        ("supertrend_mult", 2.4),
        ("adx_period", 14),
        ("min_adx", 20.0),
        ("price_tick", 0.1),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 3.0),
        ("position_read_backoff_seconds", 2.0),
        ("order_cooldown_seconds", 1.0),
    )

    def __init__(self) -> None:
        self.data_feed = self.resolve_data(self.p.symbol)
        self.atr = bt.indicators.ATR(self.data_feed, period=int(self.p.atr_period))
        self.adx = bt.indicators.DirectionalMovementIndex(
            self.data_feed, period=int(self.p.adx_period)
        )
        self.final_upper: float = 0.0
        self.final_lower: float = 0.0
        self.st_dir: int = 0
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
        delta = round(target_qty - cur, 4)
        if abs(delta) < 1e-6:
            return
        side = "buy" if delta > 0 else "sell"
        close_only = abs(target_qty) < 1e-6
        try:
            fn = self.buy if side == "buy" else self.sell
            order = fn(
                data=self.data_feed,
                size=round(abs(delta), 4),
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
        min_bars = max(int(self.p.atr_period), int(self.p.adx_period) * 2) + 2
        if len(self.data_feed) < min_bars:
            return
        high = float(self.data_feed.high[0])
        low = float(self.data_feed.low[0])
        close = float(self.data_feed.close[0])
        prev_close = float(self.data_feed.close[-1])
        atr_val = float(self.atr[0])
        adx_val = float(self.adx.adx[0])
        if close <= 0 or atr_val <= 0:
            return

        hl2 = 0.5 * (high + low)
        basic_upper = hl2 + float(self.p.supertrend_mult) * atr_val
        basic_lower = hl2 - float(self.p.supertrend_mult) * atr_val

        if self.final_upper == 0.0 and self.final_lower == 0.0:
            self.final_upper = basic_upper
            self.final_lower = basic_lower
            self.st_dir = 1
            return

        if basic_upper < self.final_upper or prev_close > self.final_upper:
            self.final_upper = basic_upper
        if basic_lower > self.final_lower or prev_close < self.final_lower:
            self.final_lower = basic_lower

        prev_dir = self.st_dir
        if prev_dir == -1 and close > self.final_upper:
            self.st_dir = 1
        elif prev_dir == 1 and close < self.final_lower:
            self.st_dir = -1

        if not self.is_live_ready():
            return

        cur_pos = self.get_net_position()
        qty = round(float(self.p.order_qty), 4)
        if cur_pos > 0 and self.st_dir == -1:
            if adx_val >= float(self.p.min_adx):
                self._rebalance(-qty, "supertrend_flip_short")
            else:
                self._rebalance(0.0, "supertrend_exit_long")
        elif cur_pos < 0 and self.st_dir == 1:
            if adx_val >= float(self.p.min_adx):
                self._rebalance(qty, "supertrend_flip_long")
            else:
                self._rebalance(0.0, "supertrend_exit_short")
        elif abs(cur_pos) < 1e-6 and adx_val >= float(self.p.min_adx):
            if self.st_dir == 1 and prev_dir == -1:
                self._rebalance(qty, "supertrend_breakout_long")
            elif self.st_dir == -1 and prev_dir == 1:
                self._rebalance(-qty, "supertrend_breakout_short")
