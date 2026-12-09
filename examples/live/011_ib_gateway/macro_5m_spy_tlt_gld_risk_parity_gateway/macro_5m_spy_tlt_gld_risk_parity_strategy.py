"""5m Multi-Asset ETF Inverse-Volatility Risk-Parity & Momentum Allocation (IB_WEB___STK SPY/TLT/GLD).

Directly subclasses ``bt.Strategy`` (no custom strategy base class).
"""

from __future__ import annotations

from collections import deque
import contextlib
import math
import time
from typing import Any

import backtrader as bt


class Macro5mSpyTltGldRiskParityStrategy(bt.Strategy):
    """5m inverse-volatility risk-parity ETF allocator across SPY, TLT, and GLD."""

    params = (
        ("symbols", ("SPY", "TLT", "GLD")),
        ("portfolio_budget_usd", 18000.0),
        ("vol_window", 16),
        ("rebalance_drift_shares", 2),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 3.0),
        ("position_read_backoff_seconds", 2.0),
        ("order_cooldown_seconds", 1.0),
    )

    def __init__(self) -> None:
        self.feeds_map = {s: self.resolve_data(s) for s in self.p.symbols}
        self.rets_map = {
            s: deque(maxlen=max(8, int(self.p.vol_window)))
            for s in self.p.symbols
        }
        self.sma_map = {
            s: bt.indicators.SMA(d, period=max(8, int(self.p.vol_window)))
            for s, d in self.feeds_map.items()
        }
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
        min_b = max(8, int(self.p.vol_window)) + 1
        for d in self.feeds_map.values():
            q = getattr(d, "_queue", None)
            if q is not None and len(q) > 0:
                return False
            if len(d) < min_b:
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
            if sym in self.feeds_map:
                self.get_net_position(sym)
        elif order.status == bt.Order.Rejected:
            self._refusal_backoff_until = time.monotonic() + float(self.p.reject_backoff_seconds)
        if not order.alive():
            self.pending_orders.pop(order.ref, None)

    def get_net_position(self, symbol: str) -> float:
        now_m = time.monotonic()
        if now_m < self._pos_backoff_until.get(symbol, 0.0):
            return float(self.position_cache.get(symbol, 0.0))
        d = self.feeds_map[symbol]
        try:
            reader = getattr(self.broker, "get_strategy_position", None)
            pos = reader(self, d) if callable(reader) else self.broker.getposition(d)
            sz = float(getattr(pos, "size", 0.0) or 0.0)
            self.position_cache[symbol] = sz
            return sz
        except Exception:
            self._pos_backoff_until[symbol] = now_m + float(self.p.position_read_backoff_seconds)
            return float(self.position_cache.get(symbol, 0.0))

    def next(self) -> None:
        for s, d in self.feeds_map.items():
            if len(d) >= 2 and float(d.close[-1]) > 0:
                r = (float(d.close[0]) - float(d.close[-1])) / float(d.close[-1])
                self.rets_map[s].append(r)
        if not self.is_live_ready():
            return
        now_m = time.monotonic()
        if not self.p.enable_trading or now_m < self._refusal_backoff_until:
            return
        if any(o.alive() for o in self.pending_orders.values()):
            return
        if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
            return

        inv_vols: dict[str, float] = {}
        for s, d in self.feeds_map.items():
            rets = list(self.rets_map[s])
            if len(rets) < 6:
                return
            m = sum(rets) / float(len(rets))
            vol = math.sqrt(max(1e-8, sum((x - m) ** 2 for x in rets) / float(len(rets))))
            tilt = 1.15 if float(d.close[0]) >= float(self.sma_map[s][0]) else 0.65
            inv_vols[s] = tilt / vol

        tot_iv = sum(inv_vols.values())
        if tot_iv <= 0:
            return

        submitted = False
        for s, iv in inv_vols.items():
            px = float(self.feeds_map[s].close[0])
            if px <= 0:
                continue
            weight = iv / tot_iv
            target_sh = int(round((float(self.p.portfolio_budget_usd) * weight) / px))
            cur_sh = int(round(self.get_net_position(s)))
            diff = target_sh - cur_sh
            if abs(diff) >= int(self.p.rebalance_drift_shares):
                fn = self.buy if diff > 0 else self.sell
                close_only = target_sh == 0
                try:
                    o = fn(
                        data=self.feeds_map[s],
                        size=abs(diff),
                        exectype=bt.Order.Market,
                        offset="close" if close_only else "auto",
                        reduce_only=close_only,
                        signal_tag=f"risk_parity_{s}",
                    )
                except Exception as exc:
                    self.log(f"order submit skipped ({s}): {exc}")
                    self._refusal_backoff_until = now_m + float(self.p.reject_backoff_seconds)
                    self._pos_backoff_until.pop(s, None)
                    o = None
                if o is not None:
                    self.signal_count += 1
                    submitted = True
                    if o.alive():
                        self.pending_orders[o.ref] = o
        if submitted:
            self._last_submit_at = now_m
