"""1m G10 FX Overnight Swap Carry + EMA Trend Filter Strategy (MT5___FX).

Directly subclasses ``bt.Strategy`` (no custom strategy base class).
Polls live ``swap_rates_json`` from ``MT5___FX`` account summary extensions and enters the
highest positive-swap G10 currency pair when confirmed by EMA momentum alignment.
"""

from __future__ import annotations

import contextlib
import json
import time
from typing import Any

import backtrader as bt


class Carry1mFxG10SwapYieldStrategy(bt.Strategy):
    """G10 FX overnight swap carry + momentum confirmation strategy on MT5___FX."""

    params = (
        ("symbols", ("USDJPY", "EURUSD", "AUDUSD")),
        ("order_lots", 0.10),
        ("fast_period", 8),
        ("slow_period", 21),
        ("min_entry_swap_points", 2.0),
        ("exit_swap_points", -0.5),
        ("swap_poll_seconds", 10.0),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 2.5),
        ("position_read_backoff_seconds", 1.5),
        ("order_cooldown_seconds", 0.5),
    )

    def __init__(self) -> None:
        self.feeds_map = {s: self.resolve_data(s) for s in self.p.symbols}
        self.ema_fast = {
            s: bt.indicators.EMA(d, period=int(self.p.fast_period))
            for s, d in self.feeds_map.items()
        }
        self.ema_slow = {
            s: bt.indicators.EMA(d, period=int(self.p.slow_period))
            for s, d in self.feeds_map.items()
        }
        self.swap_rates: dict[str, tuple[float, float]] = {}
        self._last_swap_poll: float = 0.0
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
        for d in self.feeds_map.values():
            q = getattr(d, "_queue", None)
            if q is not None and len(q) > 0:
                return False
            if len(d) < int(self.p.slow_period):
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

    def _poll_swaps(self) -> None:
        now_m = time.monotonic()
        if self.swap_rates and (now_m - self._last_swap_poll) < float(self.p.swap_poll_seconds):
            return
        self._last_swap_poll = now_m
        store = getattr(self.broker, "store", None)
        sess = getattr(store, "session", None)
        if sess is None:
            return
        with contextlib.suppress(Exception):
            acct = sess.get_account_summary("MT5___FX")
            raw_json = acct.venue_extensions.get("swap_rates_json")
            if raw_json:
                parsed = json.loads(raw_json)
                for sym, row in parsed.items():
                    self.swap_rates[str(sym)] = (
                        float(row.get("long", 0.0)),
                        float(row.get("short", 0.0)),
                    )

    def _rebalance_symbol(self, symbol: str, target_lots: float, tag: str) -> None:
        cur = self.get_net_position(symbol)
        delta = round(target_lots - cur, 2)
        if abs(delta) < 0.01:
            return
        d = self.feeds_map[symbol]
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
        now_m = time.monotonic()
        if not self.p.enable_trading or now_m < self._refusal_backoff_until:
            return
        if any(o.alive() for o in self.pending_orders.values()):
            return
        if (now_m - self._last_submit_at) < float(self.p.order_cooldown_seconds):
            return

        self._poll_swaps()
        if not self.swap_rates:
            return

        best_sym: str | None = None
        best_dir: int = 0
        best_swap: float = float(self.p.min_entry_swap_points)

        for sym in self.p.symbols:
            sw_long, sw_short = self.swap_rates.get(sym, (0.0, 0.0))
            fast_v = float(self.ema_fast[sym][0])
            slow_v = float(self.ema_slow[sym][0])
            cur_pos = self.get_net_position(sym)
            if cur_pos > 0 and (sw_long <= float(self.p.exit_swap_points) or fast_v < slow_v):
                self._rebalance_symbol(sym, 0.0, f"carry_exit_long_{sym}")
                self._last_submit_at = now_m
                return
            if cur_pos < 0 and (sw_short <= float(self.p.exit_swap_points) or fast_v > slow_v):
                self._rebalance_symbol(sym, 0.0, f"carry_exit_short_{sym}")
                self._last_submit_at = now_m
                return
            if fast_v >= slow_v and sw_long >= best_swap:
                best_swap = sw_long
                best_sym = sym
                best_dir = 1
            elif fast_v < slow_v and sw_short >= best_swap:
                best_swap = sw_short
                best_sym = sym
                best_dir = -1

        if best_sym is not None and best_dir != 0:
            for sym in self.p.symbols:
                if sym != best_sym and abs(self.get_net_position(sym)) >= 0.01:
                    self._rebalance_symbol(sym, 0.0, f"carry_rotate_out_{sym}")
            target = round(float(self.p.order_lots) * best_dir, 2)
            if abs(self.get_net_position(best_sym) - target) >= 0.01:
                self._rebalance_symbol(best_sym, target, f"carry_enter_{best_sym}")
                self._last_submit_at = now_m
