"""1m SuperTrend + ADX Trend Strategy on Spot Gold CFD (MT5___CFD XAUUSD).

Directly subclasses ``bt.Strategy`` (no custom strategy base class).
"""

from __future__ import annotations

import contextlib
import time
from typing import Any

import backtrader as bt


class Trend1mXauUsdSuperTrendAtrStrategy(bt.Strategy):
    """SuperTrend + Wilder ADX trend strategy on MT5___CFD XAUUSD."""

    params = (
        ("symbol", "XAUUSD"),
        ("order_lots", 0.05),
        ("atr_period", 10),
        ("supertrend_mult", 2.3),
        ("adx_period", 14),
        ("min_adx", 19.0),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 2.5),
        ("position_read_backoff_seconds", 1.5),
        ("order_cooldown_seconds", 0.5),
    )

    def __init__(self) -> None:
        self.data_feed = self.resolve_data(self.p.symbol)
        self.atr = bt.indicators.ATR(self.data_feed, period=int(self.p.atr_period))
        self.adx = bt.indicators.DirectionalMovementIndex(self.data_feed, period=int(self.p.adx_period))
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

    def resolve_data(self, symbol: str) -> Any:
        with contextlib.suppress(Exception):
            found = self.getdatabyname(symbol)
            if found is not None:
                return found
        return self.datas[0]

    def is_live_ready(self) -> bool:
        if any(getattr(d, "_in_warmup", False) for d in self.datas):
            return False
        q = getattr(self.data_feed, "_queue", None)
        return not (q is not None and len(q) > 0) and len(self.data_feed) > 0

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
        elif order.status == bt.Order.Rejected:
            self._refusal_backoff_until = time.monotonic() + float(self.p.reject_backoff_seconds)
        if not order.alive():
            self.pending_orders.pop(order.ref, None)

    def get_net_position(self) -> float:
        now_m = time.monotonic()
        if now_m < self._pos_backoff_until:
            return self.position_cache
        try:
            reader = getattr(self.broker, "get_strategy_position", None)
            pos = reader(self, self.data_feed) if callable(reader) else self.broker.getposition(self.data_feed)
            self.position_cache = float(getattr(pos, "size", 0.0) or 0.0)
            return self.position_cache
        except Exception:
            self._pos_backoff_until = now_m + float(self.p.position_read_backoff_seconds)
            return self.position_cache

    def _rebalance(self, target_lots: float, tag: str) -> None:
        now_m = time.monotonic()
        if not self.p.enable_trading or now_m < self._refusal_backoff_until:
            return
        if any(o.alive() for o in self.pending_orders.values()):
            return
        if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
            return
        cur = self.get_net_position()
        delta = round(target_lots - cur, 2)
        if abs(delta) < 0.01:
            return
        fn = self.buy if delta > 0 else self.sell
        close_only = abs(target_lots) < 0.01
        try:
            order = fn(
                data=self.data_feed,
                size=round(abs(delta), 2),
                exectype=bt.Order.Market,
                offset="close" if close_only else "auto",
                reduce_only=close_only,
                signal_tag=tag,
            )
        except Exception as exc:
            self.log(f"order submit skipped ({tag}): {exc}")
            self._refusal_backoff_until = now_m + float(self.p.reject_backoff_seconds)
            self._pos_backoff_until = 0.0
            return
        if order is not None:
            self._last_submit_at = now_m
            self.signal_count += 1
            if order.alive():
                self.pending_orders[order.ref] = order

    def next(self) -> None:
        min_bars = max(int(self.p.atr_period), int(self.p.adx_period) * 2) + 2
        if len(self.data_feed) < min_bars:
            return
        high, low = float(self.data_feed.high[0]), float(self.data_feed.low[0])
        close, prev_close = float(self.data_feed.close[0]), float(self.data_feed.close[-1])
        atr_v, adx_v = float(self.atr[0]), float(self.adx.adx[0])
        if close <= 0 or atr_v <= 0:
            return
        hl2 = 0.5 * (high + low)
        bu = hl2 + float(self.p.supertrend_mult) * atr_v
        bl = hl2 - float(self.p.supertrend_mult) * atr_v
        if self.final_upper == 0.0 and self.final_lower == 0.0:
            self.final_upper, self.final_lower, self.st_dir = bu, bl, 1
            return
        if bu < self.final_upper or prev_close > self.final_upper:
            self.final_upper = bu
        if bl > self.final_lower or prev_close < self.final_lower:
            self.final_lower = bl
        prev_dir = self.st_dir
        if prev_dir == -1 and close > self.final_upper:
            self.st_dir = 1
        elif prev_dir == 1 and close < self.final_lower:
            self.st_dir = -1
        if not self.is_live_ready():
            return
        cur = self.get_net_position()
        qty = round(float(self.p.order_lots), 2)
        if cur > 0 and self.st_dir == -1:
            self._rebalance(-qty if adx_v >= float(self.p.min_adx) else 0.0, "xau_st_flip_short")
        elif cur < 0 and self.st_dir == 1:
            self._rebalance(qty if adx_v >= float(self.p.min_adx) else 0.0, "xau_st_flip_long")
        elif abs(cur) < 0.01 and adx_v >= float(self.p.min_adx):
            if self.st_dir == 1 and prev_dir == -1:
                self._rebalance(qty, "xau_st_breakout_long")
            elif self.st_dir == -1 and prev_dir == 1:
                self._rebalance(-qty, "xau_st_breakout_short")
