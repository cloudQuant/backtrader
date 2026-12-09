"""1m + Intrabar Tick Nasdaq-100 ETF-vs-Futures Basis Arbitrage (IB_WEB___STK QQQ vs IB_WEB___FUT MNQ).

Directly subclasses ``bt.Strategy`` (no custom strategy base class).
"""

from __future__ import annotations

from collections import deque
import contextlib
import math
import time
from typing import Any

import backtrader as bt


class MfArb1mQqqMnqTechBasisStrategy(bt.Strategy):
    """Medium-frequency 1m + notify_tick QQQ vs MNQ basis Z-score arbitrage."""

    params = (
        ("qqq_symbol", "QQQ"),
        ("mnq_feed_name", "FUT:MNQ"),
        ("fut_route", "IB_WEB___FUT"),
        ("qqq_shares", 82),
        ("mnq_contracts", 1),
        ("lookback", 24),
        ("entry_z", 1.8),
        ("exit_z", 0.3),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 2.5),
        ("position_read_backoff_seconds", 1.5),
        ("order_cooldown_seconds", 0.4),
    )

    def __init__(self) -> None:
        self.d_qqq = self.resolve_data(self.p.qqq_symbol)
        self.d_mnq = self.resolve_data(self.p.mnq_feed_name)
        self.log_ratio_hist: deque[float] = deque(maxlen=max(10, int(self.p.lookback)))
        self.mean_r: float = 0.0
        self.std_r: float = 0.0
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

    def resolve_data(self, name: str) -> Any:
        with contextlib.suppress(Exception):
            found = self.getdatabyname(name)
            if found is not None:
                return found
        return self.datas[0]

    def is_live_ready(self) -> bool:
        if any(getattr(d, "_in_warmup", False) for d in self.datas):
            return False
        for d in (self.d_qqq, self.d_mnq):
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
        if order.status in (bt.Order.Partial, bt.Order.Completed):
            self.completed_orders += 1
            self._pos_backoff_until.clear()
        elif order.status == bt.Order.Rejected:
            self._refusal_backoff_until = time.monotonic() + float(self.p.reject_backoff_seconds)
        if not order.alive():
            self.pending_orders.pop(order.ref, None)

    def _qqq_pos(self) -> float:
        now_m = time.monotonic()
        if now_m < self._pos_backoff_until.get("QQQ", 0.0):
            return float(self.position_cache.get("QQQ", 0.0))
        try:
            reader = getattr(self.broker, "get_strategy_position", None)
            pos = reader(self, self.d_qqq) if callable(reader) else self.broker.getposition(self.d_qqq)
            sz = float(getattr(pos, "size", 0.0) or 0.0)
            self.position_cache["QQQ"] = sz
            return sz
        except Exception:
            self._pos_backoff_until["QQQ"] = now_m + float(self.p.position_read_backoff_seconds)
            return float(self.position_cache.get("QQQ", 0.0))

    def _mnq_pos(self) -> float:
        sec = (getattr(self.broker, "secondary_brokers", {}) or {}).get(self.p.fut_route)
        if sec is None:
            return 0.0
        now_m = time.monotonic()
        if now_m < self._pos_backoff_until.get("MNQ", 0.0):
            return float(self.position_cache.get("MNQ", 0.0))
        try:
            reader = getattr(sec, "get_strategy_position", None)
            pos = reader(self, self.d_mnq) if callable(reader) else sec.getposition(self.d_mnq)
            sz = float(getattr(pos, "size", 0.0) or 0.0)
            self.position_cache["MNQ"] = sz
            return sz
        except Exception:
            self._pos_backoff_until["MNQ"] = now_m + float(self.p.position_read_backoff_seconds)
            return float(self.position_cache.get("MNQ", 0.0))

    def _trade_pair(self, qqq_side: str, qqq_sh: int, mnq_side: str, mnq_ct: int, tag: str, close_only: bool = False) -> None:
        fn_q = self.buy if qqq_side == "buy" else self.sell
        o_q = fn_q(
            data=self.d_qqq,
            size=int(abs(qqq_sh)),
            exectype=bt.Order.Market,
            offset="close" if close_only else "open",
            reduce_only=close_only,
            signal_tag=f"{tag}_qqq",
        )
        if o_q is not None:
            self.signal_count += 1
            if o_q.alive():
                self.pending_orders[o_q.ref] = o_q
        sec = (getattr(self.broker, "secondary_brokers", {}) or {}).get(self.p.fut_route)
        if sec is not None and mnq_ct > 0:
            fn_m = sec.buy if mnq_side == "buy" else sec.sell
            fn_m(
                owner=self,
                data=self.d_mnq,
                size=int(abs(mnq_ct)),
                exectype=bt.Order.Market,
                offset="close" if close_only else "open",
                signal_tag=f"{tag}_mnq",
            )
            self.signal_count += 1

    def next(self) -> None:
        if len(self.d_qqq) == 0 or len(self.d_mnq) == 0:
            return
        q_px, m_px = float(self.d_qqq.close[0]), float(self.d_mnq.close[0])
        if q_px > 0 and m_px > 0:
            self.log_ratio_hist.append(math.log(m_px / q_px))
        if len(self.log_ratio_hist) >= 10:
            m = sum(self.log_ratio_hist) / float(len(self.log_ratio_hist))
            v = sum((x - m) ** 2 for x in self.log_ratio_hist) / float(len(self.log_ratio_hist))
            self.mean_r = m
            self.std_r = math.sqrt(max(1e-10, v))
        if self.is_live_ready():
            self._check_signal(q_px, m_px)

    def notify_tick(self, tick: Any) -> None:
        del tick
        if not self.is_live_ready() or self.std_r <= 0:
            return
        tk_q = getattr(self.d_qqq, "latest_ticker", None)
        tk_m = getattr(self.d_mnq, "latest_ticker", None)
        q_px = float(tk_q.last_price) if (tk_q and tk_q.last_price) else float(self.d_qqq.close[0])
        m_px = float(tk_m.last_price) if (tk_m and tk_m.last_price) else float(self.d_mnq.close[0])
        self._check_signal(q_px, m_px)

    def _check_signal(self, q_px: float, m_px: float) -> None:
        now_m = time.monotonic()
        if not self.p.enable_trading or now_m < self._refusal_backoff_until or self.std_r <= 1e-7:
            return
        if any(o.alive() for o in self.pending_orders.values()):
            return
        if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
            return
        if q_px <= 0 or m_px <= 0:
            return

        z = (math.log(m_px / q_px) - self.mean_r) / self.std_r
        qp = self._qqq_pos()
        mp = self._mnq_pos()
        if abs(qp) >= 1 or abs(mp) >= 1:
            if abs(z) <= float(self.p.exit_z):
                self._trade_pair(
                    "sell" if qp > 0 else "buy",
                    int(round(abs(qp))) if abs(qp) >= 1 else int(self.p.qqq_shares),
                    "sell" if mp > 0 else "buy",
                    int(round(abs(mp))),
                    "tech_basis_exit",
                    close_only=True,
                )
                self._last_submit_at = now_m
            return

        if z >= float(self.p.entry_z):
            self._trade_pair("buy", int(self.p.qqq_shares), "sell", int(self.p.mnq_contracts), "tech_basis_long_qqq")
            self._last_submit_at = now_m
        elif z <= -float(self.p.entry_z):
            self._trade_pair("sell", int(self.p.qqq_shares), "buy", int(self.p.mnq_contracts), "tech_basis_short_qqq")
            self._last_submit_at = now_m
