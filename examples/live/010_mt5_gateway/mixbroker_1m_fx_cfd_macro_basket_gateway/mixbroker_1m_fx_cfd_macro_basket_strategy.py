"""1m + Intrabar Tick Cross-Asset Macro Spillover Strategy (MT5___FX + MT5___CFD).

Directly subclasses ``bt.Strategy`` (no custom strategy base class).
Uses 1m macro regime signals from S&P 500 CFD (`CFD:US500`) vs Spot Gold CFD (`CFD:XAUUSD`)
to arm intrabar `notify_tick` execution on `USDJPY` and `EURUSD`.
"""

from __future__ import annotations

import contextlib
import time
from typing import Any

import backtrader as bt


class MixBroker1mFxCfdMacroBasketStrategy(bt.Strategy):
    """Cross-route FX + CFD macro risk-on / risk-off spillover strategy."""

    params = (
        ("eurusd_symbol", "EURUSD"),
        ("usdjpy_symbol", "USDJPY"),
        ("us500_feed_name", "CFD:US500"),
        ("xau_feed_name", "CFD:XAUUSD"),
        ("fx_lots", 0.08),
        ("roc_period", 10),
        ("impulse_threshold_bps", 6.0),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 2.5),
        ("position_read_backoff_seconds", 1.5),
        ("order_cooldown_seconds", 0.5),
    )

    def __init__(self) -> None:
        self.d_eu = self.resolve_data(self.p.eurusd_symbol)
        self.d_uj = self.resolve_data(self.p.usdjpy_symbol)
        self.d_sp = self.resolve_data(self.p.us500_feed_name)
        self.d_au = self.resolve_data(self.p.xau_feed_name)
        self.macro_regime: int = 0  # +1 Risk-On, -1 Risk-Off, 0 Neutral
        self.armed_bar_len: int = 0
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
        min_b = int(self.p.roc_period) + 2
        for d in (self.d_eu, self.d_uj, self.d_sp, self.d_au):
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
            if sym in {self.p.eurusd_symbol, self.p.usdjpy_symbol}:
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

    def _rebalance_fx(self, symbol: str, target_lots: float, tag: str) -> None:
        cur = self.get_net_position(symbol)
        delta = round(target_lots - cur, 2)
        if abs(delta) < 0.01:
            return
        d = self.resolve_data(symbol)
        fn = self.buy if delta > 0 else self.sell
        close_only = abs(target_lots) < 0.01
        try:
            order = fn(
                data=d,
                size=round(abs(delta), 2),
                exectype=bt.Order.Market,
                offset="close" if close_only else "auto",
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
        if not self.is_live_ready():
            return
        n = int(self.p.roc_period)
        sp0, sp_n = float(self.d_sp.close[0]), float(self.d_sp.close[-n])
        au0, au_n = float(self.d_au.close[0]), float(self.d_au.close[-n])
        if sp_n <= 0 or au_n <= 0:
            return
        sp_bps = ((sp0 - sp_n) / sp_n) * 10000.0
        au_bps = ((au0 - au_n) / au_n) * 10000.0
        score_bps = sp_bps - au_bps
        thr = float(self.p.impulse_threshold_bps)
        if score_bps >= thr:
            self.macro_regime = 1
        elif score_bps <= -thr:
            self.macro_regime = -1
        else:
            self.macro_regime = 0
        self.armed_bar_len = len(self.d_uj)
        self._execute_macro_targets()

    def notify_tick(self, tick: Any) -> None:
        del tick
        if self.is_live_ready() and self.armed_bar_len > 0:
            self._execute_macro_targets()

    def _execute_macro_targets(self) -> None:
        now_m = time.monotonic()
        if not self.p.enable_trading or now_m < self._refusal_backoff_until:
            return
        if any(o.alive() for o in self.pending_orders.values()):
            return
        if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
            return
        lots = round(float(self.p.fx_lots), 2)
        if self.macro_regime == 1:
            self._rebalance_fx(self.p.usdjpy_symbol, lots, "macro_risk_on_long_usdjpy")
            self._rebalance_fx(self.p.eurusd_symbol, lots, "macro_risk_on_long_eurusd")
            self._last_submit_at = now_m
        elif self.macro_regime == -1:
            self._rebalance_fx(self.p.usdjpy_symbol, -lots, "macro_risk_off_short_usdjpy")
            self._rebalance_fx(self.p.eurusd_symbol, -lots, "macro_risk_off_short_eurusd")
            self._last_submit_at = now_m
        elif abs(self.get_net_position(self.p.usdjpy_symbol)) >= 0.01 or abs(self.get_net_position(self.p.eurusd_symbol)) >= 0.01:
            self._rebalance_fx(self.p.usdjpy_symbol, 0.0, "macro_neutral_flat_usdjpy")
            self._rebalance_fx(self.p.eurusd_symbol, 0.0, "macro_neutral_flat_eurusd")
            self._last_submit_at = now_m
