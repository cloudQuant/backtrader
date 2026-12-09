"""1m IDEALPRO Spot FX Dual-Pair Carry & Momentum Strategy (IB_WEB___CASH EUR.USD & USD.JPY).

Directly subclasses ``bt.Strategy`` (no custom strategy base class).
"""

from __future__ import annotations

import contextlib
import time
from typing import Any

import backtrader as bt


class Fx1mIbEurUsdUsdJpyCarryTrendStrategy(bt.Strategy):
    """IDEALPRO EUR.USD & USD.JPY dual-EMA + positive USD/JPY carry tilt strategy."""

    params = (
        ("eurusd_symbol", "EUR.USD"),
        ("usdjpy_symbol", "USD.JPY"),
        ("order_units", 10000),
        ("fast_period", 9),
        ("slow_period", 24),
        ("carry_bias_usdjpy_bps", 1.2),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 2.5),
        ("position_read_backoff_seconds", 1.5),
        ("order_cooldown_seconds", 0.5),
    )

    def __init__(self) -> None:
        self.d_eu = self.resolve_data(self.p.eurusd_symbol)
        self.d_uj = self.resolve_data(self.p.usdjpy_symbol)
        self.eu_fast = bt.indicators.EMA(self.d_eu, period=int(self.p.fast_period))
        self.eu_slow = bt.indicators.EMA(self.d_eu, period=int(self.p.slow_period))
        self.uj_fast = bt.indicators.EMA(self.d_uj, period=int(self.p.fast_period))
        self.uj_slow = bt.indicators.EMA(self.d_uj, period=int(self.p.slow_period))
        self.pending_orders: dict[int, Any] = {}
        self.position_cache: dict[str, float] = {}
        self._pos_backoff_until: dict[str, float] = {}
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
        for d in (self.d_eu, self.d_uj):
            q = getattr(d, "_queue", None)
            if q is not None and len(q) > 0:
                return False
            if len(d) < int(self.p.slow_period) + 1:
                return False
        return True

    def notify_order(self, order: Any) -> None:
        prev = self._last_order_status.get(order.ref)
        if prev == order.status:
            return
        self._last_order_status[order.ref] = order.status
        if order.status in (bt.Order.Submitted, bt.Order.Accepted):
            return
        sym = str(getattr(getattr(order, "data", None), "_name", "") or "")
        if order.status in (bt.Order.Partial, bt.Order.Completed):
            self.completed_orders += 1
            self._pos_backoff_until.pop(sym, None)
            if sym:
                self.get_net_position(sym)
        elif order.status == bt.Order.Rejected:
            self._refusal_backoff_until = time.monotonic() + float(self.p.reject_backoff_seconds)
        if not order.alive():
            self.pending_orders.pop(order.ref, None)

    def get_net_position(self, symbol: str) -> float:
        now_m = time.monotonic()
        if now_m < self._pos_backoff_until.get(symbol, 0.0):
            return float(self.position_cache.get(symbol, 0.0))
        d = self.resolve_data(symbol)
        try:
            reader = getattr(self.broker, "get_strategy_position", None)
            pos = reader(self, d) if callable(reader) else self.broker.getposition(d)
            sz = float(getattr(pos, "size", 0.0) or 0.0)
            self.position_cache[symbol] = sz
            return sz
        except Exception:
            self._pos_backoff_until[symbol] = now_m + float(self.p.position_read_backoff_seconds)
            return float(self.position_cache.get(symbol, 0.0))

    def _rebalance(self, symbol: str, target_units: int, tag: str) -> bool:
        cur = int(round(self.get_net_position(symbol)))
        delta = target_units - cur
        if abs(delta) < 1000:
            return False
        d = self.resolve_data(symbol)
        fn = self.buy if delta > 0 else self.sell
        close_only = target_units == 0
        try:
            o = fn(
                data=d,
                size=abs(delta),
                exectype=bt.Order.Market,
                offset="close" if close_only else "auto",
                reduce_only=close_only,
                signal_tag=tag,
            )
        except Exception as exc:
            self.log(f"order submit skipped ({symbol} {tag}): {exc}")
            self._refusal_backoff_until = time.monotonic() + float(self.p.reject_backoff_seconds)
            self._pos_backoff_until.pop(symbol, None)
            return False
        if o is not None:
            self.signal_count += 1
            if o.alive():
                self.pending_orders[o.ref] = o
            return True
        return False

    def next(self) -> None:
        if not self.is_live_ready():
            return
        now_m = time.monotonic()
        if not self.p.enable_trading or now_m < self._refusal_backoff_until:
            return
        if any(o.alive() for o in self.pending_orders.values()):
            return
        if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
            return

        units = int(self.p.order_units)
        uj_edge_bps = ((float(self.uj_fast[0]) - float(self.uj_slow[0])) / float(self.uj_slow[0])) * 10000.0 + float(self.p.carry_bias_usdjpy_bps)
        eu_edge_bps = ((float(self.eu_fast[0]) - float(self.eu_slow[0])) / float(self.eu_slow[0])) * 10000.0

        uj_target = units if uj_edge_bps >= 1.5 else (-units if uj_edge_bps <= -2.5 else 0)
        eu_target = units if eu_edge_bps >= 2.0 else (-units if eu_edge_bps <= -2.0 else 0)

        s1 = self._rebalance(self.p.usdjpy_symbol, uj_target, "ib_fx_usdjpy")
        s2 = self._rebalance(self.p.eurusd_symbol, eu_target, "ib_fx_eurusd")
        if s1 or s2:
            self._last_submit_at = now_m
