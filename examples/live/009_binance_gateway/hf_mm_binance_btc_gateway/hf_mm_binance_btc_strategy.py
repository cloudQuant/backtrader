"""High-Frequency OBI Microprice + Avellaneda-Stoikov Passive Market Maker (BINANCE___SWAP).

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Quotes symmetric/inventory-skewed passive ``post_only`` limit orders on ``BTC-USDT``:
- Computes L1 Order-Book Imbalance (OBI) microprice from real-time `@bookTicker` sizes;
- Applies Avellaneda-Stoikov inventory reservation-price skew (`inventory_skew_bps`) and
  volatility-adaptive half-spread (`base_half_spread_bps` + rolling realized volatility);
- Re-quotes only when fair price drifts past `requote_drift_bps` or quotes expire.
"""

from __future__ import annotations

from collections import deque
import contextlib
import math
import time
from typing import Any

import backtrader as bt


def _floor_tick(price: float, tick: float) -> float:
    return round(math.floor(price / tick + 1e-9) * tick, 8) if tick > 0 else round(price, 8)


def _ceil_tick(price: float, tick: float) -> float:
    return round(math.ceil(price / tick - 1e-9) * tick, 8) if tick > 0 else round(price, 8)


class HfMmBinanceBtcStrategy(bt.Strategy):
    """Tick-driven passive post-only market-making strategy on BINANCE___SWAP BTC-USDT."""

    params = (
        ("symbol", "BTC-USDT"),
        ("quote_qty", 0.005),
        ("max_inventory_btc", 0.025),
        ("base_half_spread_bps", 4.0),
        ("vol_spread_mult", 1.5),
        ("inventory_skew_bps", 6.0),
        ("requote_drift_bps", 2.5),
        ("quote_refresh_seconds", 12.0),
        ("vol_window", 40),
        ("price_tick", 0.1),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 2.0),
        ("position_read_backoff_seconds", 1.5),
        ("order_cooldown_seconds", 0.4),
    )

    def __init__(self) -> None:
        self.data_feed = self.resolve_data(self.p.symbol)
        self.mid_window: deque[float] = deque(maxlen=max(10, int(self.p.vol_window)))
        self.active_bid_order: Any = None
        self.active_ask_order: Any = None
        self.last_quoted_fair: float = 0.0
        self.last_quoted_at: float = 0.0
        self.position_cache: float = 0.0
        self._pos_backoff_until: float = 0.0
        self._refusal_backoff_until: float = 0.0
        self._last_submit_at: float = 0.0
        self._last_order_status: dict[int, int] = {}
        self.completed_orders: int = 0
        self.signal_count: int = 0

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
            self.log(f"maker fill ref={order.ref} status={order.getstatusname()}")
        elif order.status == bt.Order.Rejected:
            self._refusal_backoff_until = time.monotonic() + float(self.p.reject_backoff_seconds)
        if not order.alive():
            if self.active_bid_order is not None and order.ref == self.active_bid_order.ref:
                self.active_bid_order = None
            if self.active_ask_order is not None and order.ref == self.active_ask_order.ref:
                self.active_ask_order = None
            if len(self._last_order_status) > 512:
                keep_refs = {
                    o.ref for o in (self.active_bid_order, self.active_ask_order) if o is not None
                }
                for k in list(self._last_order_status.keys())[:-256]:
                    if k not in keep_refs:
                        self._last_order_status.pop(k, None)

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

    def _cancel_active_quotes(self) -> None:
        for attr in ("active_bid_order", "active_ask_order"):
            ord_obj = getattr(self, attr)
            if ord_obj is not None and ord_obj.alive():
                with contextlib.suppress(Exception):
                    self.cancel(ord_obj)
            setattr(self, attr, None)

    def notify_tick(self, tick: Any) -> None:
        del tick
        self._refresh_quotes()

    def next(self) -> None:
        if len(self.data_feed) == 0:
            return
        self._refresh_quotes()

    def _refresh_quotes(self) -> None:
        now_m = time.monotonic()
        if not self.p.enable_trading or now_m < self._refusal_backoff_until:
            return
        if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
            return
        tk = getattr(self.data_feed, "latest_ticker", None)
        if tk is None or tk.last_price is None or float(tk.last_price) <= 0:
            return
        bid_px = float(tk.bid_price or tk.last_price)
        ask_px = float(tk.ask_price or tk.last_price)
        if bid_px <= 0 or ask_px <= 0 or ask_px < bid_px:
            return
        bid_sz = max(0.001, float(tk.bid_size or 1.0))
        ask_sz = max(0.001, float(tk.ask_size or 1.0))
        mid = 0.5 * (bid_px + ask_px)
        microprice = (bid_px * ask_sz + ask_px * bid_sz) / (bid_sz + ask_sz)
        fair = 0.6 * microprice + 0.4 * mid
        self.mid_window.append(mid)
        if len(self.mid_window) < 6:
            return

        rets_bps = [
            abs((self.mid_window[i] - self.mid_window[i - 1]) / self.mid_window[i - 1]) * 10000.0
            for i in range(1, len(self.mid_window))
        ]
        vol_bps = sum(rets_bps) / float(len(rets_bps))
        half_spread_bps = float(self.p.base_half_spread_bps) + float(self.p.vol_spread_mult) * vol_bps

        inv_btc = self.get_net_position()
        max_inv = max(0.001, float(self.p.max_inventory_btc))
        inv_ratio = max(-1.0, min(1.0, inv_btc / max_inv))
        reservation_px = fair * (1.0 - (inv_ratio * float(self.p.inventory_skew_bps) / 10000.0))

        drift_bps = (
            abs((reservation_px - self.last_quoted_fair) / reservation_px) * 10000.0
            if self.last_quoted_fair > 0
            else 999.0
        )
        bid_alive = self.active_bid_order is not None and self.active_bid_order.alive()
        ask_alive = self.active_ask_order is not None and self.active_ask_order.alive()
        need_refresh = (
            (not bid_alive and not ask_alive)
            or drift_bps >= float(self.p.requote_drift_bps)
            or (now_m - self.last_quoted_at) >= float(self.p.quote_refresh_seconds)
        )
        if not need_refresh:
            return

        self._cancel_active_quotes()
        fresh_tk = getattr(self.data_feed, "latest_ticker", None)
        if fresh_tk is not None and fresh_tk.last_price is not None and float(fresh_tk.last_price) > 0:
            bid_px = float(fresh_tk.bid_price or fresh_tk.last_price)
            ask_px = float(fresh_tk.ask_price or fresh_tk.last_price)
        ptick = float(self.p.price_tick)
        raw_bid = min(bid_px - 2.0 * ptick, reservation_px * (1.0 - half_spread_bps / 10000.0))
        raw_ask = max(ask_px + 2.0 * ptick, reservation_px * (1.0 + half_spread_bps / 10000.0))
        q_bid = _floor_tick(raw_bid, ptick)
        q_ask = _ceil_tick(raw_ask, ptick)
        qty = round(float(self.p.quote_qty), 4)

        if inv_btc < max_inv and q_bid > 0 and q_bid < ask_px:
            with contextlib.suppress(Exception):
                self.active_bid_order = self.buy(
                    data=self.data_feed,
                    size=qty,
                    price=q_bid,
                    exectype=bt.Order.Limit,
                    post_only=True,
                    offset="auto",
                    signal_tag="hf_mm_post_bid",
                )
                self.signal_count += 1
        if inv_btc > -max_inv and q_ask > bid_px:
            with contextlib.suppress(Exception):
                self.active_ask_order = self.sell(
                    data=self.data_feed,
                    size=qty,
                    price=q_ask,
                    exectype=bt.Order.Limit,
                    post_only=True,
                    offset="auto",
                    signal_tag="hf_mm_post_ask",
                )
                self.signal_count += 1

        self.last_quoted_fair = reservation_px
        self.last_quoted_at = now_m
        self._last_submit_at = now_m
