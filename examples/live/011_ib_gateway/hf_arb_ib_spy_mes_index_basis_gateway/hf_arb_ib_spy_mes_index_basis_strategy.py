"""High-Frequency S&P 500 ETF-vs-Futures Index Basis Arbitrage (IB_WEB___STK SPY vs IB_WEB___FUT MES).

Directly subclasses ``bt.Strategy`` (no custom strategy base class).
50 shares of SPY (~$605.20 * 50 = $30,260) hedges 1 CME MES Micro E-mini S&P 500 contract
($5 multiplier * ~6055.50 = $30,277.50) with 1:1 delta neutrality (`index_scale = 10.0`).
"""

from __future__ import annotations

from collections import deque
import contextlib
import math
import time
from typing import Any

import backtrader as bt


class HfArbIbSpyMesIndexBasisStrategy(bt.Strategy):
    """Tick-driven ETF-vs-Micro-Futures index basis arbitrage across IB_WEB___STK and IB_WEB___FUT."""

    params = (
        ("spy_symbol", "SPY"),
        ("mes_feed_name", "FUT:MES"),
        ("fut_route", "IB_WEB___FUT"),
        ("spy_shares", 50),
        ("mes_contracts", 1),
        ("index_scale", 10.0),
        ("entry_edge_bps", 7.5),
        ("exit_edge_bps", 1.2),
        ("min_warmup_ticks", 6),
        ("basis_window", 50),
        ("max_hold_seconds", 180.0),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 2.5),
        ("position_read_backoff_seconds", 1.5),
        ("order_cooldown_seconds", 0.2),
    )

    def __init__(self) -> None:
        self.d_spy = self.resolve_data(self.p.spy_symbol)
        self.d_mes = self.resolve_data(self.p.mes_feed_name)
        self.basis_window: deque[float] = deque(maxlen=max(8, int(self.p.basis_window)))
        self.pending_orders: dict[int, Any] = {}
        self.position_cache: dict[str, float] = {}
        self._pos_backoff_until: dict[str, float] = {}
        self._refusal_backoff_until: float = 0.0
        self._last_submit_at: float = 0.0
        self._last_order_status: dict[int, int] = {}
        self._last_quote_stamp: Any = None
        self.arb_dir: int = 0  # +1 = Long SPY / Short MES; -1 = Short SPY / Long MES
        self.opened_at_mono: float = 0.0
        self.signal_count: int = 0
        self.completed_orders: int = 0

    def log(self, message: str) -> None:
        if self.p.print_log:
            print(f"[{self.__class__.__name__}] {message}", flush=True)

    def resolve_data(self, name: str) -> Any:
        with contextlib.suppress(Exception):
            found = self.getdatabyname(name)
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
        if order.status in (bt.Order.Partial, bt.Order.Completed):
            self.completed_orders += 1
            self._pos_backoff_until.clear()
        elif order.status == bt.Order.Rejected:
            self._refusal_backoff_until = time.monotonic() + float(self.p.reject_backoff_seconds)
        if not order.alive():
            self.pending_orders.pop(order.ref, None)

    def _spy_pos(self) -> float:
        now_m = time.monotonic()
        if now_m < self._pos_backoff_until.get("SPY", 0.0):
            return float(self.position_cache.get("SPY", 0.0))
        try:
            reader = getattr(self.broker, "get_strategy_position", None)
            pos = reader(self, self.d_spy) if callable(reader) else self.broker.getposition(self.d_spy)
            sz = float(getattr(pos, "size", 0.0) or 0.0)
            self.position_cache["SPY"] = sz
            return sz
        except Exception:
            self._pos_backoff_until["SPY"] = now_m + float(self.p.position_read_backoff_seconds)
            return float(self.position_cache.get("SPY", 0.0))

    def _mes_pos(self) -> float:
        sec = (getattr(self.broker, "secondary_brokers", {}) or {}).get(self.p.fut_route)
        if sec is None:
            return 0.0
        now_m = time.monotonic()
        if now_m < self._pos_backoff_until.get("MES", 0.0):
            return float(self.position_cache.get("MES", 0.0))
        try:
            reader = getattr(sec, "get_strategy_position", None)
            pos = reader(self, self.d_mes) if callable(reader) else sec.getposition(self.d_mes)
            sz = float(getattr(pos, "size", 0.0) or 0.0)
            self.position_cache["MES"] = sz
            return sz
        except Exception:
            self._pos_backoff_until["MES"] = now_m + float(self.p.position_read_backoff_seconds)
            return float(self.position_cache.get("MES", 0.0))

    def _submit_spy(self, side: str, shares: int, tag: str, close_only: bool = False) -> Any:
        fn = self.buy if side == "buy" else self.sell
        try:
            order = fn(
                data=self.d_spy,
                size=int(abs(shares)),
                exectype=bt.Order.Market,
                offset="close" if close_only else "open",
                reduce_only=close_only,
                signal_tag=tag,
            )
        except Exception as exc:
            self.log(f"SPY order submit skipped ({tag}): {exc}")
            self._refusal_backoff_until = time.monotonic() + float(self.p.reject_backoff_seconds)
            self._pos_backoff_until.pop("SPY", None)
            return None
        if order is not None:
            self.signal_count += 1
            if order.alive():
                self.pending_orders[order.ref] = order
        return order

    def _submit_mes(self, side: str, contracts: int, tag: str, close_only: bool = False) -> Any:
        sec = (getattr(self.broker, "secondary_brokers", {}) or {}).get(self.p.fut_route)
        if sec is None:
            return None
        fn = sec.buy if side == "buy" else sec.sell
        try:
            rec = fn(
                owner=self,
                data=self.d_mes,
                size=int(abs(contracts)),
                exectype=bt.Order.Market,
                offset="close" if close_only else "open",
                signal_tag=tag,
            )
        except Exception as exc:
            self.log(f"MES order submit skipped ({tag}): {exc}")
            self._refusal_backoff_until = time.monotonic() + float(self.p.reject_backoff_seconds)
            self._pos_backoff_until.pop("MES", None)
            return None
        if rec is not None:
            self.signal_count += 1
        return rec

    def notify_tick(self, tick: Any) -> None:
        del tick
        self._evaluate_basis()

    def next(self) -> None:
        self._evaluate_basis()

    def _evaluate_basis(self) -> None:
        now_m = time.monotonic()
        if not self.p.enable_trading or now_m < self._refusal_backoff_until:
            return
        if any(o.alive() for o in self.pending_orders.values()):
            return
        if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
            return

        tk_s = getattr(self.d_spy, "latest_ticker", None)
        tk_f = getattr(self.d_mes, "latest_ticker", None)
        if tk_s is None or tk_f is None or tk_s.last_price is None or tk_f.last_price is None:
            return
        s_bid = float(tk_s.bid_price or tk_s.last_price)
        s_ask = float(tk_s.ask_price or tk_s.last_price)
        f_bid = float(tk_f.bid_price or tk_f.last_price)
        f_ask = float(tk_f.ask_price or tk_f.last_price)
        scale = float(self.p.index_scale)
        s_mid_idx = 0.5 * (s_bid + s_ask) * scale
        f_mid_idx = 0.5 * (f_bid + f_ask)
        if s_mid_idx <= 0 or f_mid_idx <= 0:
            return

        ref_idx = 0.5 * (s_mid_idx + f_mid_idx)
        raw_basis_bps = ((f_mid_idx - s_mid_idx) / ref_idx) * 10000.0
        if not math.isfinite(raw_basis_bps):
            return

        stamp = (tk_s.observed_at_utc, tk_f.observed_at_utc)
        if stamp != self._last_quote_stamp:
            self._last_quote_stamp = stamp
            if len(self.basis_window) < int(self.p.min_warmup_ticks):
                self.basis_window.append(raw_basis_bps)
            elif self.arb_dir == 0:
                cur_s = sorted(self.basis_window)
                med = cur_s[len(cur_s) // 2]
                if abs(raw_basis_bps - med) < float(self.p.entry_edge_bps):
                    self.basis_window.append(raw_basis_bps)
        if len(self.basis_window) < int(self.p.min_warmup_ticks):
            return

        s_win = sorted(self.basis_window)
        fair_bps = s_win[len(s_win) // 2]

        spy_p = self._spy_pos()
        mes_p = self._mes_pos()
        target_sh = int(self.p.spy_shares)
        target_ct = int(self.p.mes_contracts)

        if abs(spy_p) >= 1 or abs(mes_p) >= 1:
            held = (now_m - self.opened_at_mono) if self.opened_at_mono > 0 else 0.0
            if spy_p > 0:
                close_edge = (((s_bid * scale - f_ask) / ref_idx) * 10000.0) + fair_bps
            else:
                close_edge = (((f_bid - s_ask * scale) / ref_idx) * 10000.0) - fair_bps
            if close_edge >= -float(self.p.exit_edge_bps) or held >= float(self.p.max_hold_seconds):
                if abs(spy_p) >= 1:
                    self._submit_spy("sell" if spy_p > 0 else "buy", int(round(abs(spy_p))), "ib_basis_close_spy", close_only=True)
                if abs(mes_p) >= 1:
                    self._submit_mes("sell" if mes_p > 0 else "buy", int(round(abs(mes_p))), "ib_basis_close_mes", close_only=True)
                self.arb_dir = 0
                self.opened_at_mono = 0.0
                self._last_submit_at = now_m
            return

        long_spy_short_mes_bps = (((f_bid - s_ask * scale) / ref_idx) * 10000.0) - fair_bps
        short_spy_long_mes_bps = (((s_bid * scale - f_ask) / ref_idx) * 10000.0) + fair_bps

        if long_spy_short_mes_bps >= float(self.p.entry_edge_bps):
            o_s = self._submit_spy("buy", target_sh, "ib_basis_long_spy")
            if o_s is not None:
                self._submit_mes("sell", target_ct, "ib_basis_short_mes")
                self.arb_dir = 1
                self.opened_at_mono = now_m
                self._last_submit_at = now_m
        elif short_spy_long_mes_bps >= float(self.p.entry_edge_bps):
            o_s = self._submit_spy("sell", target_sh, "ib_basis_short_spy")
            if o_s is not None:
                self._submit_mes("buy", target_ct, "ib_basis_long_mes")
                self.arb_dir = -1
                self.opened_at_mono = now_m
                self._last_submit_at = now_m
