"""1m + Intrabar Tick Gold/Silver (XAUUSD / XAGUSD) Mint-Ratio Statistical Arbitrage (MT5___CFD).

Directly subclasses ``bt.Strategy`` (no custom strategy base class).
"""

from __future__ import annotations

from collections import deque
import contextlib
import math
import time
from typing import Any

import backtrader as bt


class CrossArb1mXauXagMintRatioStrategy(bt.Strategy):
    """Dollar-neutral Gold/Silver Mint-Ratio Z-score statistical arbitrage on MT5___CFD."""

    params = (
        ("gold_symbol", "XAUUSD"),
        ("silver_symbol", "XAGUSD"),
        ("gold_lots", 0.06),
        ("silver_lots", 0.10),
        ("lookback", 25),
        ("entry_z", 1.8),
        ("exit_z", 0.35),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 2.5),
        ("position_read_backoff_seconds", 1.5),
        ("order_cooldown_seconds", 0.5),
    )

    def __init__(self) -> None:
        self.d_gold = self.resolve_data(self.p.gold_symbol)
        self.d_silver = self.resolve_data(self.p.silver_symbol)
        self.log_ratio_hist: deque[float] = deque(maxlen=max(10, int(self.p.lookback)))
        self.ratio_mean: float = 0.0
        self.ratio_std: float = 0.0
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
        for d in (self.d_gold, self.d_silver):
            q = getattr(d, "_queue", None)
            if q is not None and len(q) > 0:
                return False
            if len(d) == 0:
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

    def _submit_leg(self, symbol: str, side: str, lots: float, tag: str, close_only: bool = False) -> None:
        d = self.resolve_data(symbol)
        fn = self.buy if side == "buy" else self.sell
        try:
            order = fn(
                data=d,
                size=round(abs(lots), 2),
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
        if len(self.d_gold) == 0 or len(self.d_silver) == 0:
            return
        g_px = float(self.d_gold.close[0])
        s_px = float(self.d_silver.close[0])
        if g_px > 0 and s_px > 0:
            self.log_ratio_hist.append(math.log(g_px / s_px))
        if len(self.log_ratio_hist) >= 10:
            m = sum(self.log_ratio_hist) / float(len(self.log_ratio_hist))
            var = sum((x - m) ** 2 for x in self.log_ratio_hist) / float(len(self.log_ratio_hist))
            self.ratio_mean = m
            self.ratio_std = math.sqrt(max(1e-10, var))
        if self.is_live_ready():
            self._evaluate_spread(g_px, s_px)

    def notify_tick(self, tick: Any) -> None:
        del tick
        if not self.is_live_ready() or self.ratio_std <= 0:
            return
        tk_g = getattr(self.d_gold, "latest_ticker", None)
        tk_s = getattr(self.d_silver, "latest_ticker", None)
        g_px = float(tk_g.last_price) if (tk_g and tk_g.last_price) else float(self.d_gold.close[0])
        s_px = float(tk_s.last_price) if (tk_s and tk_s.last_price) else float(self.d_silver.close[0])
        self._evaluate_spread(g_px, s_px)

    def _evaluate_spread(self, g_px: float, s_px: float) -> None:
        now_m = time.monotonic()
        if not self.p.enable_trading or now_m < self._refusal_backoff_until or self.ratio_std <= 1e-7:
            return
        if any(o.alive() for o in self.pending_orders.values()):
            return
        if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
            return
        if g_px <= 0 or s_px <= 0:
            return

        z = (math.log(g_px / s_px) - self.ratio_mean) / self.ratio_std
        g_pos = self.get_net_position(self.p.gold_symbol)
        s_pos = self.get_net_position(self.p.silver_symbol)

        if abs(g_pos) >= 0.01 or abs(s_pos) >= 0.01:
            if abs(z) <= float(self.p.exit_z):
                if abs(g_pos) >= 0.01:
                    self._submit_leg(self.p.gold_symbol, "sell" if g_pos > 0 else "buy", abs(g_pos), "mint_exit_gold", close_only=True)
                if abs(s_pos) >= 0.01:
                    self._submit_leg(self.p.silver_symbol, "sell" if s_pos > 0 else "buy", abs(s_pos), "mint_exit_silver", close_only=True)
                self._last_submit_at = now_m
            return

        if z >= float(self.p.entry_z):
            self._submit_leg(self.p.gold_symbol, "sell", float(self.p.gold_lots), "mint_short_gold")
            self._submit_leg(self.p.silver_symbol, "buy", float(self.p.silver_lots), "mint_long_silver")
            self._last_submit_at = now_m
        elif z <= -float(self.p.entry_z):
            self._submit_leg(self.p.gold_symbol, "buy", float(self.p.gold_lots), "mint_long_gold")
            self._submit_leg(self.p.silver_symbol, "sell", float(self.p.silver_lots), "mint_short_silver")
            self._last_submit_at = now_m
