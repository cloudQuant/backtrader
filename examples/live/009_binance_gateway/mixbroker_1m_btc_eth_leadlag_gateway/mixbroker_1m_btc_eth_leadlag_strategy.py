"""1-Minute MixBroker BTC-Leads-ETH Momentum Spillover Strategy (BINANCE___SWAP).

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Combines 1-minute bar lead-lag factor calculation (`next()`) with intrabar `notify_tick`
limit-order entry and active market chase:
- On completed 1m bars, measures BTC short-horizon impulse (`btc_roc_bps`) vs. beta-adjusted
  ETH lag residual (`lag_residual_bps = beta * btc_roc_bps - eth_roc_bps`);
- When BTC surges/drops beyond `btc_impulse_bps` while ETH lags by >= `min_eth_lag_bps`,
  arms an intrabar catch-up signal on `ETH-USDT`;
- Inside `notify_tick`, places a passive BBO limit order on ETH-USDT and chases at market
  if unfilled after `chase_after_seconds`, exiting on catch-up completion, stop-loss, or timeout.
"""

from __future__ import annotations

import contextlib
import math
import time
from typing import Any

import backtrader as bt


def _round_tick(px: float, tick: float) -> float:
    return round(round(px / tick) * tick, 8) if tick > 0 else round(px, 8)


class MixBtcEthLeadLagStrategy(bt.Strategy):
    """1m MixBroker BTC-to-ETH momentum spillover + intrabar notify_tick execution."""

    params = (
        ("leader_symbol", "BTC-USDT"),
        ("follower_symbol", "ETH-USDT"),
        ("eth_qty", 0.1),
        ("impulse_bars", 3),
        ("beta_eth_btc", 1.15),
        ("btc_impulse_bps", 18.0),
        ("min_eth_lag_bps", 10.0),
        ("take_profit_bps", 24.0),
        ("stop_loss_bps", 32.0),
        ("max_hold_bars", 12),
        ("chase_after_seconds", 4.0),
        ("eth_price_tick", 0.01),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 3.0),
        ("position_read_backoff_seconds", 2.0),
        ("order_cooldown_seconds", 0.4),
    )

    def __init__(self) -> None:
        self.btc_data = self.resolve_data(self.p.leader_symbol)
        self.eth_data = self.resolve_data(self.p.follower_symbol)

        self.armed_dir: int = 0
        self.resting_entry_order: Any = None
        self.resting_placed_at: float = 0.0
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
            exec_obj = getattr(order, "executed", None)
            px = float(getattr(exec_obj, "price", 0.0) or getattr(order, "avg_fill_price", 0.0) or 0.0)
            if px > 0 and self.entry_price <= 0:
                self.entry_price = px
            self._pos_backoff_until = 0.0
            self.get_eth_position()
            self.armed_dir = 0
            self.log(f"order {order.ref} {order.getstatusname()} ETH-USDT fill_px={px:.2f}")
        elif order.status == bt.Order.Rejected:
            self._refusal_backoff_until = time.monotonic() + float(self.p.reject_backoff_seconds)
        if not order.alive():
            self.pending_orders.pop(order.ref, None)
            if self.resting_entry_order is not None and order.ref == self.resting_entry_order.ref:
                self.resting_entry_order = None

    def is_live_ready(self) -> bool:
        if any(getattr(d, "_in_warmup", False) for d in self.datas):
            return False
        for d in (self.btc_data, self.eth_data):
            q = getattr(d, "_queue", None)
            if q is not None and len(q) > 0:
                return False
            if len(d) == 0:
                return False
        return True

    def resolve_data(self, symbol: str) -> Any:
        with contextlib.suppress(Exception):
            found = self.getdatabyname(symbol)
            if found is not None:
                return found
        for d in self.datas:
            if getattr(d, "_name", None) == symbol or getattr(d, "symbol_code", None) == symbol:
                return d
        return self.datas[0]

    def get_eth_position(self) -> float:
        now_m = time.monotonic()
        if now_m < self._pos_backoff_until:
            return self.position_cache
        try:
            reader = getattr(self.broker, "get_strategy_position", None)
            pos = (
                reader(self, self.eth_data)
                if callable(reader)
                else self.broker.getposition(self.eth_data)
            )
            self.position_cache = float(getattr(pos, "size", 0.0) or 0.0)
            return self.position_cache
        except Exception:
            self._pos_backoff_until = now_m + float(self.p.position_read_backoff_seconds)
            return self.position_cache

    def _get_eth_bbo(self) -> tuple[float, float, float]:
        tk = getattr(self.eth_data, "latest_ticker", None)
        if tk is not None and tk.last_price is not None and float(tk.last_price) > 0:
            lp = float(tk.last_price)
            return float(tk.bid_price or lp), float(tk.ask_price or lp), lp
        if len(self.eth_data) > 0 and float(self.eth_data.close[0]) > 0:
            cp = float(self.eth_data.close[0])
            return cp, cp, cp
        return 0.0, 0.0, 0.0

    def _close_eth(self, reason: str) -> None:
        if self.resting_entry_order is not None and self.resting_entry_order.alive():
            with contextlib.suppress(Exception):
                self.cancel(self.resting_entry_order)
            self.resting_entry_order = None
        pos = self.get_eth_position()
        if abs(pos) < 1e-6:
            return
        now_m = time.monotonic()
        if now_m < self._refusal_backoff_until:
            return
        with contextlib.suppress(Exception):
            fn = self.sell if pos > 0 else self.buy
            order = fn(
                data=self.eth_data,
                size=round(abs(pos), 4),
                exectype=bt.Order.Market,
                offset="close",
                reduce_only=True,
                signal_tag=f"leadlag_exit_eth_{reason}",
            )
            if order is not None:
                self._last_submit_at = now_m
                self.signal_count += 1
                self.entry_price = 0.0
                if order.alive():
                    self.pending_orders[order.ref] = order

    def next(self) -> None:
        k = max(1, int(self.p.impulse_bars))
        if not self.is_live_ready() or len(self.btc_data) <= k or len(self.eth_data) <= k:
            return
        self.live_bars += 1
        btc_now = float(self.btc_data.close[0])
        btc_prev = float(self.btc_data.close[-k])
        eth_now = float(self.eth_data.close[0])
        eth_prev = float(self.eth_data.close[-k])
        if btc_now <= 0 or btc_prev <= 0 or eth_now <= 0 or eth_prev <= 0:
            return

        btc_roc_bps = ((btc_now - btc_prev) / btc_prev) * 10000.0
        eth_roc_bps = ((eth_now - eth_prev) / eth_prev) * 10000.0
        expected_eth_bps = float(self.p.beta_eth_btc) * btc_roc_bps
        lag_bps = expected_eth_bps - eth_roc_bps

        eth_pos = self.get_eth_position()
        if abs(eth_pos) > 1e-6:
            if (self.live_bars - self.entry_bar) >= int(self.p.max_hold_bars):
                self._close_eth("max_hold_bars")
            return

        if btc_roc_bps >= float(self.p.btc_impulse_bps) and lag_bps >= float(self.p.min_eth_lag_bps):
            self.armed_dir = 1
        elif btc_roc_bps <= -float(self.p.btc_impulse_bps) and lag_bps <= -float(self.p.min_eth_lag_bps):
            self.armed_dir = -1
        else:
            self.armed_dir = 0

    def notify_tick(self, tick: Any) -> None:
        del tick
        if not self.is_live_ready() or not self.p.enable_trading:
            return
        now_m = time.monotonic()
        if now_m < self._refusal_backoff_until:
            return
        bid_px, ask_px, last_px = self._get_eth_bbo()
        if last_px <= 0:
            return

        eth_pos = self.get_eth_position()
        if abs(eth_pos) > 1e-6 and self.entry_price > 0:
            pnl_bps = (
                ((last_px - self.entry_price) / self.entry_price) * 10000.0
                if eth_pos > 0
                else ((self.entry_price - last_px) / self.entry_price) * 10000.0
            )
            if pnl_bps >= float(self.p.take_profit_bps):
                self._close_eth("take_profit")
            elif pnl_bps <= -float(self.p.stop_loss_bps):
                self._close_eth("stop_loss")
            return

        if self.resting_entry_order is not None and self.resting_entry_order.alive():
            if (now_m - self.resting_placed_at) >= float(self.p.chase_after_seconds):
                is_buy = self.resting_entry_order.isbuy()
                with contextlib.suppress(Exception):
                    self.cancel(self.resting_entry_order)
                self.resting_entry_order = None
                fn = self.buy if is_buy else self.sell
                with contextlib.suppress(Exception):
                    ord_mkt = fn(
                        data=self.eth_data,
                        size=round(float(self.p.eth_qty), 4),
                        exectype=bt.Order.Market,
                        offset="open",
                        signal_tag="leadlag_chase_mkt_eth",
                    )
                    if ord_mkt is not None:
                        self.entry_price = last_px
                        self.entry_bar = self.live_bars
                        self.armed_dir = 0
                        self.signal_count += 1
            return

        if self.armed_dir != 0 and abs(eth_pos) < 1e-6:
            if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
                return
            ptick = float(self.p.eth_price_tick)
            qty = round(float(self.p.eth_qty), 4)
            if self.armed_dir == 1:
                lim_px = _round_tick(bid_px, ptick)
                fn = self.buy
                tag = "leadlag_pullback_bid_eth"
            else:
                lim_px = _round_tick(ask_px, ptick)
                fn = self.sell
                tag = "leadlag_pullback_ask_eth"
            if lim_px > 0 and math.isfinite(lim_px):
                with contextlib.suppress(Exception):
                    ord_lim = fn(
                        data=self.eth_data,
                        size=qty,
                        price=lim_px,
                        exectype=bt.Order.Limit,
                        offset="open",
                        signal_tag=tag,
                    )
                    if ord_lim is not None:
                        self.resting_entry_order = ord_lim
                        self.resting_placed_at = now_m
                        self._last_submit_at = now_m
                        self.entry_bar = self.live_bars
                        self.signal_count += 1
