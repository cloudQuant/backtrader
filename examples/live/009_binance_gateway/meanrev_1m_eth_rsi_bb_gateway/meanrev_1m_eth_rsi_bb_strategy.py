"""1-Minute Bollinger Band + RSI Exhaustion Mean-Reversion Strategy (BINANCE___SWAP ETH-USDT).

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Fades short-term 1-minute volatility spikes on ``ETH-USDT`` when price pierces outer
Bollinger Bands concurrent with RSI exhaustion (`<= rsi_oversold` or `>= rsi_overbought`),
targeting mean reversion back to the Bollinger midline with a hard band-width stop-loss.
"""

from __future__ import annotations

import contextlib
import time
from typing import Any

import backtrader as bt


class MeanRev1mEthRsiBbStrategy(bt.Strategy):
    """1m Bollinger Band + RSI mean-reversion strategy on BINANCE___SWAP ETH-USDT."""

    params = (
        ("symbol", "ETH-USDT"),
        ("order_qty", 0.1),
        ("bb_period", 20),
        ("bb_devfactor", 2.1),
        ("rsi_period", 14),
        ("rsi_oversold", 30.0),
        ("rsi_overbought", 70.0),
        ("stop_loss_bps", 55.0),
        ("max_hold_bars", 20),
        ("price_tick", 0.01),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 3.0),
        ("position_read_backoff_seconds", 2.0),
        ("order_cooldown_seconds", 1.0),
    )

    def __init__(self) -> None:
        self.data_feed = self.resolve_data(self.p.symbol)
        self.bb = bt.indicators.BollingerBands(
            self.data_feed.close,
            period=int(self.p.bb_period),
            devfactor=float(self.p.bb_devfactor),
        )
        self.rsi = bt.indicators.RSI(
            self.data_feed.close,
            period=int(self.p.rsi_period),
            safediv=True,
        )
        self.entry_price: float = 0.0
        self.entry_bar: int = 0
        self.live_bars: int = 0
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

    def _rebalance(self, target_qty: float, tag: str) -> bool:
        now_m = time.monotonic()
        if not self.p.enable_trading or now_m < self._refusal_backoff_until:
            return False
        if any(o.alive() for o in self.pending_orders.values()):
            return False
        if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
            return False
        cur = self.get_net_position()
        delta = round(target_qty - cur, 4)
        if abs(delta) < 1e-6:
            return False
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
                return True
        except Exception as exc:
            self.log(f"{tag}: rebalance failed ({exc})")
            self._refusal_backoff_until = now_m + float(self.p.reject_backoff_seconds)
        return False

    def next(self) -> None:
        min_bars = max(int(self.p.bb_period), int(self.p.rsi_period)) + 2
        if not self.is_live_ready() or len(self.data_feed) < min_bars:
            return
        self.live_bars += 1
        close = float(self.data_feed.close[0])
        mid = float(self.bb.mid[0])
        top = float(self.bb.top[0])
        bot = float(self.bb.bot[0])
        rsi_v = float(self.rsi[0])
        if close <= 0 or mid <= 0:
            return

        cur_pos = self.get_net_position()
        qty = round(float(self.p.order_qty), 4)

        if cur_pos > 0:
            loss_bps = (
                ((self.entry_price - close) / self.entry_price) * 10000.0
                if self.entry_price > 0
                else 0.0
            )
            if (
                close >= mid
                or loss_bps >= float(self.p.stop_loss_bps)
                or (self.live_bars - self.entry_bar) >= int(self.p.max_hold_bars)
            ):
                self._rebalance(0.0, "eth_meanrev_exit_long")
            return

        if cur_pos < 0:
            loss_bps = (
                ((close - self.entry_price) / self.entry_price) * 10000.0
                if self.entry_price > 0
                else 0.0
            )
            if (
                close <= mid
                or loss_bps >= float(self.p.stop_loss_bps)
                or (self.live_bars - self.entry_bar) >= int(self.p.max_hold_bars)
            ):
                self._rebalance(0.0, "eth_meanrev_exit_short")
            return

        if close <= bot and rsi_v <= float(self.p.rsi_oversold):
            if self._rebalance(qty, "eth_meanrev_open_long"):
                self.entry_price = close
                self.entry_bar = self.live_bars
        elif close >= top and rsi_v >= float(self.p.rsi_overbought):
            if self._rebalance(-qty, "eth_meanrev_open_short"):
                self.entry_price = close
                self.entry_bar = self.live_bars
