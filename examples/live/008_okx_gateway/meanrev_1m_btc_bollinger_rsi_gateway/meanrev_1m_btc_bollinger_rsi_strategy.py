"""1-Minute Mean-Reversion Strategy #1: BTC-USDT Bollinger Bands + RSI Confluence.

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Timeframe: 1m (``timeframe: minutes, compression: 1``) on ``OKX___SWAP`` (``environment: demo``).
- Entry: Fades 1m extremes outside Bollinger(20, 2.0) only when RSI(14) confirms
  exhaustion (``RSI <= 32`` for Long, ``RSI >= 68`` for Short) and Bollinger bandwidth is
  within ``max_bandwidth_pct`` (avoiding violent trend-expansion cascades);
- Exit: Reverts to Bollinger midline (``SMA(20)``) or exits on ``stop_dev_mult`` outlier breach.
"""

from __future__ import annotations

import contextlib
import math
import time
from typing import Any

import backtrader as bt


class MeanRevBtcBollingerRsiStrategy(bt.Strategy):
    """1m BTC-USDT Bollinger(20, 2.0) + RSI(14) mean-reversion strategy."""

    params = (
        ("symbol", "BTC-USDT"),
        ("price_tick", 0.1),
        ("order_contracts", 1),
        ("bb_period", 20),
        ("bb_devfactor", 2.0),
        ("rsi_period", 14),
        ("rsi_oversold", 32.0),
        ("rsi_overbought", 68.0),
        ("max_bandwidth_pct", 0.035),
        ("stop_dev_mult", 3.4),
        ("slippage_ticks", 2),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 3.0),
        ("position_read_backoff_seconds", 2.0),
        ("order_cooldown_seconds", 1.0),
        ("stale_order_seconds", 25.0),
    )

    def __init__(self) -> None:
        self.pending_orders: dict[int, Any] = {}
        self.pending_submitted_at: dict[int, float] = {}
        self.pending_by_symbol: dict[str, set[int]] = {}
        self.position_cache: dict[str, float] = {}
        self.data_status: dict[str, str] = {}
        self.signal_count: int = 0
        self.completed_orders: int = 0
        self._last_order_status: dict[int, int] = {}
        self._refusal_backoff_until: dict[str, float] = {}
        self._pos_backoff_until: dict[str, float] = {}
        self._last_submit_at: dict[str, float] = {}

        self.btc = self.resolve_data(self.p.symbol)
        self.bb = bt.indicators.BollingerBands(
            self.btc.close,
            period=int(self.p.bb_period),
            devfactor=float(self.p.bb_devfactor),
        )
        self.rsi = bt.indicators.RSI(
            self.btc.close,
            period=int(self.p.rsi_period),
            safediv=True,
        )

    def log(self, message: str) -> None:
        if self.p.print_log:
            print(f"[{self.__class__.__name__}] {message}", flush=True)

    def start(self) -> None:
        take_over = getattr(self.broker, "take_over_restored_orders", None)
        if callable(take_over):
            now_m = time.monotonic()
            for rec in take_over(self):
                sym = str(getattr(rec, "symbol", "") or "")
                self.pending_orders[rec.ref] = rec
                self.pending_submitted_at[rec.ref] = now_m
                if sym:
                    self.pending_by_symbol.setdefault(sym, set()).add(rec.ref)

    def notify_data(self, data: Any, status: int, *args: Any, **kwargs: Any) -> None:
        del args, kwargs
        name = str(getattr(data, "_name", "") or getattr(data, "symbol_code", ""))
        status_name = data._getstatusname(status)
        self.data_status[name] = status_name
        self.log(f"data {name} -> {status_name}")

    def notify_order(self, order: Any) -> None:
        prev = self._last_order_status.get(order.ref)
        if prev == order.status:
            return
        self._last_order_status[order.ref] = order.status
        ord_data = getattr(order, "data", None)
        symbol = str(
            getattr(ord_data, "_name", None) or getattr(order, "symbol", None) or "UNKNOWN"
        )
        status_name = order.getstatusname()
        if order.status in (bt.Order.Submitted, bt.Order.Accepted):
            return
        if order.status in (bt.Order.Partial, bt.Order.Completed):
            self.completed_orders += 1
            exec_obj = getattr(order, "executed", None)
            px = float(getattr(exec_obj, "price", 0.0) or getattr(order, "avg_fill_price", 0.0) or 0.0)
            sz = float(getattr(exec_obj, "size", 0.0) or getattr(order, "filled_quantity", 0.0) or 0.0)
            self._pos_backoff_until.pop(symbol, None)
            self.get_net_position(symbol)
            self.log(f"order {order.ref} {status_name} {symbol} fill_px={px:.4f} fill_sz={sz}")
        elif order.status in (bt.Order.Canceled, bt.Order.Margin, bt.Order.Rejected):
            self.log(f"order {order.ref} {status_name} {symbol}")
            if order.status == bt.Order.Rejected:
                self._refusal_backoff_until[symbol] = time.monotonic() + float(
                    self.p.reject_backoff_seconds
                )
        if not order.alive():
            self.pending_orders.pop(order.ref, None)
            self.pending_submitted_at.pop(order.ref, None)
            if symbol in self.pending_by_symbol:
                self.pending_by_symbol[symbol].discard(order.ref)

    def is_live_ready(self) -> bool:
        if not self.datas:
            return False
        for d in self.datas:
            if getattr(d, "_in_warmup", False):
                return False
            q = getattr(d, "_queue", None)
            if q is not None and len(q) > 0:
                return False
            if len(d) == 0:
                return False
        return True

    def resolve_data(self, name_or_symbol: str) -> Any:
        target = str(name_or_symbol)
        with contextlib.suppress(Exception):
            found = self.getdatabyname(target)
            if found is not None:
                return found
        for d in self.datas:
            if getattr(d, "_name", None) == target or getattr(d, "symbol_code", None) == target:
                return d
        return self.datas[0]

    def has_pending_for(self, symbol: str) -> bool:
        refs = self.pending_by_symbol.get(symbol)
        if not refs:
            return False
        alive_refs = {r for r in refs if r in self.pending_orders and self.pending_orders[r].alive()}
        self.pending_by_symbol[symbol] = alive_refs
        return bool(alive_refs)

    def get_net_position(self, symbol: str) -> float:
        now_m = time.monotonic()
        if now_m < self._pos_backoff_until.get(symbol, 0.0):
            return float(self.position_cache.get(symbol, 0.0))
        data = self.resolve_data(symbol)
        try:
            reader = getattr(self.broker, "get_strategy_position", None)
            pos = reader(self, data) if callable(reader) else self.broker.getposition(data)
            size = float(getattr(pos, "size", 0.0) or 0.0)
            self.position_cache[symbol] = size
            self._pos_backoff_until.pop(symbol, None)
            return size
        except Exception:
            self._pos_backoff_until[symbol] = now_m + float(self.p.position_read_backoff_seconds)
            return float(self.position_cache.get(symbol, 0.0))

    def cancel_stale_orders(self, *, symbol: str | None = None) -> int:
        max_age = float(self.p.stale_order_seconds)
        if max_age <= 0:
            return 0
        now_m = time.monotonic()
        canceled = 0
        for ref, order in list(self.pending_orders.items()):
            if not order.alive():
                self.pending_orders.pop(ref, None)
                self.pending_submitted_at.pop(ref, None)
                continue
            ord_sym = str(
                getattr(getattr(order, "data", None), "_name", None) or getattr(order, "symbol", "")
            )
            if symbol is not None and ord_sym != symbol:
                continue
            if (now_m - self.pending_submitted_at.get(ref, now_m)) >= max_age:
                with contextlib.suppress(Exception):
                    self.cancel(order)
                    canceled += 1
        return canceled

    def rebalance_to_target(self, symbol: str, target_size: int, *, signal_tag: str) -> Any:
        if not self.p.enable_trading:
            return None
        self.cancel_stale_orders(symbol=symbol)
        if self.has_pending_for(symbol):
            return None
        now_m = time.monotonic()
        if now_m < self._refusal_backoff_until.get(symbol, 0.0):
            return None
        if (now_m - self._last_submit_at.get(symbol, 0.0)) < float(self.p.order_cooldown_seconds):
            return None

        current = self.get_net_position(symbol)
        delta = float(target_size) - current
        qty = int(round(abs(delta)))
        if qty <= 0:
            return None
        side = "buy" if delta > 0 else "sell"
        is_closing_only = (current > 0 and target_size == 0) or (current < 0 and target_size == 0)
        data = self.resolve_data(symbol)
        try:
            fn = self.buy if side == "buy" else self.sell
            order = fn(
                data=data,
                size=qty,
                exectype=bt.Order.Market,
                offset="close" if is_closing_only else "auto",
                reduce_only=is_closing_only,
                signal_tag=signal_tag,
            )
        except Exception as exc:
            self.log(f"{signal_tag}: {side.upper()} {symbol} rejected pre-send ({exc})")
            self._refusal_backoff_until[symbol] = now_m + float(self.p.reject_backoff_seconds)
            return None
        if order is not None:
            self._last_submit_at[symbol] = now_m
            self.signal_count += 1
            if order.alive():
                self.pending_orders[order.ref] = order
                self.pending_submitted_at[order.ref] = now_m
                self.pending_by_symbol.setdefault(symbol, set()).add(order.ref)
            self.log(f"submit {side.upper()} {symbol} size={qty} type=MKT tag={signal_tag} ref={order.ref}")
        return order

    def next(self) -> None:
        if not self.is_live_ready():
            return
        close_px = float(self.btc.close[0])
        mid = float(self.bb.mid[0])
        top = float(self.bb.top[0])
        bot = float(self.bb.bot[0])
        rsi_val = float(self.rsi[0])
        if not all(math.isfinite(v) for v in (close_px, mid, top, bot, rsi_val)) or mid <= 0:
            return

        half_width = max(1e-6, (top - mid))
        unit_std = half_width / max(0.5, float(self.p.bb_devfactor))
        bandwidth_pct = (top - bot) / mid
        pos = self.get_net_position(self.p.symbol)
        qty = int(self.p.order_contracts)

        if pos > 0:
            hard_stop = mid - float(self.p.stop_dev_mult) * unit_std
            if close_px >= mid:
                self.rebalance_to_target(
                    self.p.symbol, 0, signal_tag="meanrev_btc_take_profit_long"
                )
            elif close_px <= hard_stop:
                self.rebalance_to_target(
                    self.p.symbol, 0, signal_tag="meanrev_btc_stop_long"
                )
            return

        if pos < 0:
            hard_stop = mid + float(self.p.stop_dev_mult) * unit_std
            if close_px <= mid:
                self.rebalance_to_target(
                    self.p.symbol, 0, signal_tag="meanrev_btc_take_profit_short"
                )
            elif close_px >= hard_stop:
                self.rebalance_to_target(
                    self.p.symbol, 0, signal_tag="meanrev_btc_stop_short"
                )
            return

        if bandwidth_pct > float(self.p.max_bandwidth_pct):
            return

        if close_px <= bot and rsi_val <= float(self.p.rsi_oversold):
            self.rebalance_to_target(
                self.p.symbol, qty, signal_tag="meanrev_btc_open_long"
            )
        elif close_px >= top and rsi_val >= float(self.p.rsi_overbought):
            self.rebalance_to_target(
                self.p.symbol, -qty, signal_tag="meanrev_btc_open_short"
            )
