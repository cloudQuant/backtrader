"""High-Frequency G10 FX Triangular Parity Arbitrage (MT5___FX EURUSD / GBPUSD / EURGBP).

Directly subclasses ``bt.Strategy`` (no custom strategy base class).
"""

from __future__ import annotations

from collections import deque
import contextlib
import math
import time
from typing import Any

import backtrader as bt


class HfTriArbMt5EurGbpUsdStrategy(bt.Strategy):
    """Tick-driven 3-leg FX triangular parity arbitrage across EURUSD, GBPUSD, and EURGBP."""

    params = (
        ("eurusd_symbol", "EURUSD"),
        ("gbpusd_symbol", "GBPUSD"),
        ("eurgbp_symbol", "EURGBP"),
        ("base_lots", 0.10),
        ("entry_edge_bps", 4.5),
        ("exit_edge_bps", 0.8),
        ("min_warmup_ticks", 6),
        ("parity_window", 40),
        ("max_hold_seconds", 120.0),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 2.0),
        ("position_read_backoff_seconds", 1.5),
        ("order_cooldown_seconds", 0.25),
    )

    def __init__(self) -> None:
        self.d_eu = self.resolve_data(self.p.eurusd_symbol)
        self.d_gu = self.resolve_data(self.p.gbpusd_symbol)
        self.d_eg = self.resolve_data(self.p.eurgbp_symbol)
        self.parity_window: deque[float] = deque(maxlen=max(10, int(self.p.parity_window)))
        self.pending_orders: dict[int, Any] = {}
        self.position_cache: dict[str, float] = {}
        self._pos_backoff_until: dict[str, float] = {}
        self._refusal_backoff_until: float = 0.0
        self._last_submit_at: float = 0.0
        self._last_order_status: dict[int, int] = {}
        self._last_stamp: Any = None
        self.tri_dir: int = 0  # +1 = Buy EURGBP / Sell EURUSD / Buy GBPUSD; -1 = Sell EURGBP / Buy EURUSD / Sell GBPUSD
        self.opened_at_mono: float = 0.0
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

    @staticmethod
    def _mid(data: Any) -> tuple[float, float, float, Any]:
        tk = getattr(data, "latest_ticker", None)
        if tk is not None and tk.last_price is not None and float(tk.last_price) > 0:
            lp = float(tk.last_price)
            bp = float(tk.bid_price or lp)
            ap = float(tk.ask_price or lp)
            return bp, ap, 0.5 * (bp + ap), tk.observed_at_utc
        return 0.0, 0.0, 0.0, None

    def _send_leg(self, symbol: str, side: str, lots: float, tag: str, close_only: bool = False) -> Any:
        d = self.resolve_data(symbol)
        fn = self.buy if side == "buy" else self.sell
        try:
            order = fn(
                data=d,
                size=round(max(0.01, abs(lots)), 2),
                exectype=bt.Order.Market,
                offset="close" if close_only else "open",
                reduce_only=close_only,
                signal_tag=tag,
            )
        except Exception as exc:
            self.log(f"order submit skipped ({symbol} {tag}): {exc}")
            self._refusal_backoff_until = time.monotonic() + float(self.p.reject_backoff_seconds)
            self._pos_backoff_until.pop(symbol, None)
            return None
        if order is not None:
            self.signal_count += 1
            if order.alive():
                self.pending_orders[order.ref] = order
        return order

    def notify_tick(self, tick: Any) -> None:
        del tick
        self._evaluate_triangle()

    def next(self) -> None:
        self._evaluate_triangle()

    def _evaluate_triangle(self) -> None:
        now_m = time.monotonic()
        if not self.p.enable_trading or now_m < self._refusal_backoff_until:
            return
        if any(o.alive() for o in self.pending_orders.values()):
            return
        if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
            return

        eu_b, eu_a, eu_m, ts1 = self._mid(self.d_eu)
        gu_b, gu_a, gu_m, ts2 = self._mid(self.d_gu)
        eg_b, eg_a, eg_m, ts3 = self._mid(self.d_eg)
        if eu_m <= 0 or gu_m <= 0 or eg_m <= 0:
            return

        implied_eg = eu_m / gu_m
        parity_bps = ((eg_m - implied_eg) / implied_eg) * 10000.0
        if not math.isfinite(parity_bps):
            return

        stamp = (ts1, ts2, ts3)
        if stamp != self._last_stamp:
            self._last_stamp = stamp
            if len(self.parity_window) < int(self.p.min_warmup_ticks) or self.tri_dir == 0:
                if len(self.parity_window) < int(self.p.min_warmup_ticks) or abs(parity_bps) < float(self.p.entry_edge_bps):
                    self.parity_window.append(parity_bps)
        if len(self.parity_window) < int(self.p.min_warmup_ticks):
            return

        s_vals = sorted(self.parity_window)
        fair_bps = s_vals[len(s_vals) // 2]
        adj_bps = parity_bps - fair_bps

        p_eu = self.get_net_position(self.p.eurusd_symbol)
        p_gu = self.get_net_position(self.p.gbpusd_symbol)
        p_eg = self.get_net_position(self.p.eurgbp_symbol)
        has_open = abs(p_eu) > 1e-5 or abs(p_gu) > 1e-5 or abs(p_eg) > 1e-5

        if has_open:
            held = (now_m - self.opened_at_mono) if self.opened_at_mono > 0 else 0.0
            if abs(adj_bps) <= float(self.p.exit_edge_bps) or held >= float(self.p.max_hold_seconds):
                for sym, cur_p in (
                    (self.p.eurusd_symbol, p_eu),
                    (self.p.gbpusd_symbol, p_gu),
                    (self.p.eurgbp_symbol, p_eg),
                ):
                    if abs(cur_p) >= 0.01:
                        self._send_leg(sym, "sell" if cur_p > 0 else "buy", abs(cur_p), "tri_arb_unwind", close_only=True)
                self.tri_dir = 0
                self.opened_at_mono = 0.0
                self._last_submit_at = now_m
            return

        base_lots = round(float(self.p.base_lots), 2)
        gbp_lots = round(max(0.01, base_lots * eg_m), 2)
        # Direct EURGBP rich vs EURUSD/GBPUSD -> Sell EURGBP, Buy EURUSD, Sell GBPUSD
        exec_sell_eg_bps = (((eg_b - (eu_a / gu_b)) / implied_eg) * 10000.0) - fair_bps
        exec_buy_eg_bps = ((((eu_b / gu_a) - eg_a) / implied_eg) * 10000.0) + fair_bps

        if exec_sell_eg_bps >= float(self.p.entry_edge_bps):
            self._send_leg(self.p.eurgbp_symbol, "sell", base_lots, "tri_sell_eurgbp")
            self._send_leg(self.p.eurusd_symbol, "buy", base_lots, "tri_buy_eurusd")
            self._send_leg(self.p.gbpusd_symbol, "sell", gbp_lots, "tri_sell_gbpusd")
            self.tri_dir = -1
            self.opened_at_mono = now_m
            self._last_submit_at = now_m
        elif exec_buy_eg_bps >= float(self.p.entry_edge_bps):
            self._send_leg(self.p.eurgbp_symbol, "buy", base_lots, "tri_buy_eurgbp")
            self._send_leg(self.p.eurusd_symbol, "sell", base_lots, "tri_sell_eurusd")
            self._send_leg(self.p.gbpusd_symbol, "buy", gbp_lots, "tri_buy_gbpusd")
            self.tri_dir = 1
            self.opened_at_mono = now_m
            self._last_submit_at = now_m
