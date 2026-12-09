"""1m + Intrabar Tick CME MNQ -> NVDA Lead-Lag Spillover Strategy (IB_WEB___STK + IB_WEB___FUT).

Directly subclasses ``bt.Strategy`` (no custom strategy base class).
Detects CME Micro Nasdaq-100 (`FUT:MNQ`) impulse moves where `NVDA` has lagged its beta-adjusted
expected move, executing catch-up entries intrabar via `notify_tick`.
"""

from __future__ import annotations

import contextlib
import time
from typing import Any

import backtrader as bt


class MixBroker1mMnqNvdaLeadLagStrategy(bt.Strategy):
    """Cross-market CME MNQ futures lead-lag spillover into NVDA equity."""

    params = (
        ("target_symbol", "NVDA"),
        ("leader_feed_name", "FUT:MNQ"),
        ("order_shares", 30),
        ("beta_nvda_to_mnq", 1.65),
        ("min_leader_impulse_bps", 12.0),
        ("min_lag_gap_bps", 8.0),
        ("max_hold_bars", 6),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 2.5),
        ("position_read_backoff_seconds", 1.5),
        ("order_cooldown_seconds", 0.4),
    )

    def __init__(self) -> None:
        self.d_nvda = self.resolve_data(self.p.target_symbol)
        self.d_mnq = self.resolve_data(self.p.leader_feed_name)
        self.armed_dir: int = 0
        self.entry_bar: int = 0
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

    def resolve_data(self, name: str) -> Any:
        with contextlib.suppress(Exception):
            found = self.getdatabyname(name)
            if found is not None:
                return found
        return self.datas[0]

    def is_live_ready(self) -> bool:
        if any(getattr(d, "_in_warmup", False) for d in self.datas):
            return False
        for d in (self.d_nvda, self.d_mnq):
            q = getattr(d, "_queue", None)
            if q is not None and len(q) > 0:
                return False
            if len(d) < 5:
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
            self._pos_backoff_until = 0.0
            self.get_net_position()
        elif order.status == bt.Order.Rejected:
            self._refusal_backoff_until = time.monotonic() + float(self.p.reject_backoff_seconds)
        if not order.alive():
            self.pending_orders.pop(order.ref, None)

    def get_net_position(self) -> float:
        now_m = time.monotonic()
        if now_m < self._pos_backoff_until:
            return self.position_cache
        try:
            reader = getattr(self.broker, "get_strategy_position", None)
            pos = reader(self, self.d_nvda) if callable(reader) else self.broker.getposition(self.d_nvda)
            self.position_cache = float(getattr(pos, "size", 0.0) or 0.0)
            return self.position_cache
        except Exception:
            self._pos_backoff_until = now_m + float(self.p.position_read_backoff_seconds)
            return self.position_cache

    def _rebalance(self, target_shares: int, tag: str) -> None:
        now_m = time.monotonic()
        if not self.p.enable_trading or now_m < self._refusal_backoff_until:
            return
        if any(o.alive() for o in self.pending_orders.values()):
            return
        if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
            return
        cur = int(round(self.get_net_position()))
        delta = target_shares - cur
        if delta == 0:
            return
        fn = self.buy if delta > 0 else self.sell
        close_only = target_shares == 0
        try:
            o = fn(
                data=self.d_nvda,
                size=abs(delta),
                exectype=bt.Order.Market,
                offset="close" if close_only else "auto",
                reduce_only=close_only,
                signal_tag=tag,
            )
        except Exception as exc:
            self.log(f"order submit skipped ({tag}): {exc}")
            self._refusal_backoff_until = now_m + float(self.p.reject_backoff_seconds)
            self._pos_backoff_until = 0.0
            return
        if o is not None:
            self._last_submit_at = now_m
            self.signal_count += 1
            if o.alive():
                self.pending_orders[o.ref] = o

    def next(self) -> None:
        if not self.is_live_ready():
            return
        m0, m3 = float(self.d_mnq.close[0]), float(self.d_mnq.close[-3])
        n0, n3 = float(self.d_nvda.close[0]), float(self.d_nvda.close[-3])
        if m3 <= 0 or n3 <= 0:
            return
        mnq_bps = ((m0 - m3) / m3) * 10000.0
        nvda_bps = ((n0 - n3) / n3) * 10000.0
        expected_nvda_bps = float(self.p.beta_nvda_to_mnq) * mnq_bps
        lag_gap_bps = expected_nvda_bps - nvda_bps

        cur = int(round(self.get_net_position()))
        if cur != 0 and (len(self.d_nvda) - self.entry_bar) >= int(self.p.max_hold_bars):
            self._rebalance(0, "mnq_leadlag_time_exit")
            self.armed_dir = 0
            return

        if mnq_bps >= float(self.p.min_leader_impulse_bps) and lag_gap_bps >= float(self.p.min_lag_gap_bps):
            self.armed_dir = 1
        elif mnq_bps <= -float(self.p.min_leader_impulse_bps) and lag_gap_bps <= -float(self.p.min_lag_gap_bps):
            self.armed_dir = -1
        else:
            self.armed_dir = 0

        if self.armed_dir != 0 and cur == 0:
            self._rebalance(int(self.p.order_shares) * self.armed_dir, "mnq_leadlag_bar_entry")
            self.entry_bar = len(self.d_nvda)
            self.armed_dir = 0

    def notify_tick(self, tick: Any) -> None:
        del tick
        if not self.is_live_ready() or self.armed_dir == 0:
            return
        if int(round(self.get_net_position())) == 0:
            self._rebalance(int(self.p.order_shares) * self.armed_dir, "mnq_leadlag_tick_entry")
            self.entry_bar = len(self.d_nvda)
            self.armed_dir = 0
