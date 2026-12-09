"""1m Rolling OLS Cointegration Pair Statistical Arbitrage (IB_WEB___STK NVDA vs MSFT).

Directly subclasses ``bt.Strategy`` (no custom strategy base class).
"""

from __future__ import annotations

from collections import deque
import contextlib
import math
import time
from typing import Any

import backtrader as bt


class StatArb1mNvdaMsftCointStrategy(bt.Strategy):
    """Rolling log-price OLS beta & spread Z-score pair trade across NVDA and MSFT."""

    params = (
        ("sym_a", "NVDA"),
        ("sym_b", "MSFT"),
        ("leg_notional_usd", 5000.0),
        ("ols_window", 30),
        ("entry_z", 1.85),
        ("exit_z", 0.35),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 2.5),
        ("position_read_backoff_seconds", 1.5),
        ("order_cooldown_seconds", 0.5),
    )

    def __init__(self) -> None:
        self.da = self.resolve_data(self.p.sym_a)
        self.db = self.resolve_data(self.p.sym_b)
        self.hist_a: deque[float] = deque(maxlen=max(12, int(self.p.ols_window)))
        self.hist_b: deque[float] = deque(maxlen=max(12, int(self.p.ols_window)))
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
        for d in (self.da, self.db):
            q = getattr(d, "_queue", None)
            if q is not None and len(q) > 0:
                return False
            if len(d) == 0:
                return False
        return len(self.hist_a) >= 15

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

    def _send(self, symbol: str, side: str, shares: int, tag: str, close_only: bool = False) -> None:
        if shares <= 0:
            return
        d = self.resolve_data(symbol)
        fn = self.buy if side == "buy" else self.sell
        try:
            order = fn(
                data=d,
                size=int(shares),
                exectype=bt.Order.Market,
                offset="close" if close_only else "open",
                reduce_only=close_only,
                signal_tag=tag,
            )
        except Exception as exc:
            self.log(f"order submit skipped ({symbol} {tag}): {exc}")
            self._refusal_backoff_until = time.monotonic() + float(self.p.reject_backoff_seconds)
            self._pos_backoff_until.pop(symbol, None)
            return
        if order is not None:
            self.signal_count += 1
            if order.alive():
                self.pending_orders[order.ref] = order

    def next(self) -> None:
        if len(self.da) == 0 or len(self.db) == 0:
            return
        pa, pb = float(self.da.close[0]), float(self.db.close[0])
        if pa <= 0 or pb <= 0:
            return
        self.hist_a.append(math.log(pa))
        self.hist_b.append(math.log(pb))
        if not self.is_live_ready():
            return
        now_m = time.monotonic()
        if not self.p.enable_trading or now_m < self._refusal_backoff_until:
            return
        if any(o.alive() for o in self.pending_orders.values()):
            return
        if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
            return

        n = len(self.hist_a)
        ma = sum(self.hist_a) / float(n)
        mb = sum(self.hist_b) / float(n)
        var_b = sum((x - mb) ** 2 for x in self.hist_b) / float(n)
        cov_ab = sum((self.hist_a[i] - ma) * (self.hist_b[i] - mb) for i in range(n)) / float(n)
        beta = max(0.3, min(2.5, cov_ab / var_b)) if var_b > 1e-10 else 1.0
        spreads = [self.hist_a[i] - beta * self.hist_b[i] for i in range(n)]
        ms = sum(spreads) / float(n)
        sd = math.sqrt(max(1e-10, sum((s - ms) ** 2 for s in spreads) / float(n)))
        z = (spreads[-1] - ms) / sd

        pos_a = self.get_net_position(self.p.sym_a)
        pos_b = self.get_net_position(self.p.sym_b)
        if abs(pos_a) >= 1 or abs(pos_b) >= 1:
            if abs(z) <= float(self.p.exit_z):
                if abs(pos_a) >= 1:
                    self._send(self.p.sym_a, "sell" if pos_a > 0 else "buy", int(round(abs(pos_a))), "coint_exit_a", close_only=True)
                if abs(pos_b) >= 1:
                    self._send(self.p.sym_b, "sell" if pos_b > 0 else "buy", int(round(abs(pos_b))), "coint_exit_b", close_only=True)
                self._last_submit_at = now_m
            return

        sh_a = max(1, int(round(float(self.p.leg_notional_usd) / pa)))
        sh_b = max(1, int(round((float(self.p.leg_notional_usd) * beta) / pb)))
        if z >= float(self.p.entry_z):
            self._send(self.p.sym_a, "sell", sh_a, "coint_short_nvda")
            self._send(self.p.sym_b, "buy", sh_b, "coint_long_msft")
            self._last_submit_at = now_m
        elif z <= -float(self.p.entry_z):
            self._send(self.p.sym_a, "buy", sh_a, "coint_long_nvda")
            self._send(self.p.sym_b, "sell", sh_b, "coint_short_msft")
            self._last_submit_at = now_m
