"""1m Triple-EMA Ribbon + Wilder ADX Trend Strategy (MT5___FX EURUSD).

Directly subclasses ``bt.Strategy`` (no custom strategy base class).
"""

from __future__ import annotations

import contextlib
import time
from typing import Any

import backtrader as bt


class Trend1mEurUsdEmaAdxStrategy(bt.Strategy):
    """Triple-EMA (8/21/55) + ADX trend-following strategy on MT5___FX EURUSD."""

    params = (
        ("symbol", "EURUSD"),
        ("order_lots", 0.10),
        ("fast_period", 8),
        ("mid_period", 21),
        ("slow_period", 55),
        ("adx_period", 14),
        ("min_adx", 18.0),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 2.5),
        ("position_read_backoff_seconds", 1.5),
        ("order_cooldown_seconds", 0.5),
    )

    def __init__(self) -> None:
        self.data_feed = self.resolve_data(self.p.symbol)
        self.ema_fast = bt.indicators.EMA(self.data_feed, period=int(self.p.fast_period))
        self.ema_mid = bt.indicators.EMA(self.data_feed, period=int(self.p.mid_period))
        self.ema_slow = bt.indicators.EMA(self.data_feed, period=int(self.p.slow_period))
        self.adx = bt.indicators.DirectionalMovementIndex(self.data_feed, period=int(self.p.adx_period))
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
        return not (q is not None and len(q) > 0) and len(self.data_feed) >= int(self.p.slow_period)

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
        if not self.is_live_ready():
            return
        f, m, s = float(self.ema_fast[0]), float(self.ema_mid[0]), float(self.ema_slow[0])
        adx_v = float(self.adx.adx[0])
        cur = self.get_net_position()
        qty = round(float(self.p.order_lots), 2)
        if cur > 0 and f < m:
            self._rebalance(0.0, "eurusd_ema_exit_long")
        elif cur < 0 and f > m:
            self._rebalance(0.0, "eurusd_ema_exit_short")
        elif abs(cur) < 0.01 and adx_v >= float(self.p.min_adx):
            if f > m > s:
                self._rebalance(qty, "eurusd_ema_enter_long")
            elif f < m < s:
                self._rebalance(-qty, "eurusd_ema_enter_short")
