"""MixBroker Medium-Frequency Strategy #1: 1m BTC-USDT Keltner Impulse + Intrabar Tick Execution.

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Timeframe: 1m (``timeframe: minutes, compression: 1``) + intrabar ``notify_tick(tick)`` on ``OKX___SWAP``.
- 1m Bar Signal (``next``): Keltner Channel (``EMA(20) +- 1.6 * ATR(14)``) + 5-bar ROC impulse
  arms a directional execution intent (``+1`` / ``-1`` / ``0``) with ATR pullback target & stop levels;
- Intrabar Tick Execution (``notify_tick``): Places passive limit entry on intrabar micro-pullback
  (or chases after ``chase_after_seconds``), cancels stale pending limit orders, and enforces
  sub-minute tick-level ATR stop-loss and take-profit.
"""

from __future__ import annotations

import contextlib
import math
import time
from typing import Any

import backtrader as bt


def _round_to_tick(price: float, price_tick: float) -> float:
    if price_tick <= 0:
        return round(price, 8)
    return round(round(price / price_tick) * price_tick, 8)


class MixBtcKeltnerImpulseStrategy(bt.Strategy):
    """1m Keltner impulse signal paired with MixBroker intrabar tick limit & stop execution."""

    params = (
        ("symbol", "BTC-USDT"),
        ("price_tick", 0.1),
        ("order_contracts", 1),
        ("ema_period", 20),
        ("atr_period", 14),
        ("keltner_mult", 1.6),
        ("roc_period", 5),
        ("min_roc_bps", 12.0),
        ("pullback_atr_frac", 0.25),
        ("stop_atr_mult", 2.0),
        ("take_profit_atr_mult", 3.0),
        ("chase_after_seconds", 35.0),
        ("stale_order_seconds", 18.0),
        ("slippage_ticks", 2),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 3.0),
        ("position_read_backoff_seconds", 2.0),
        ("order_cooldown_seconds", 1.0),
    )

    def __init__(self) -> None:
        self.pending_orders: dict[int, Any] = {}
        self.pending_submitted_at: dict[int, float] = {}
        self.pending_by_symbol: dict[str, set[int]] = {}
        self.position_cache: dict[str, float] = {}
        self.latest_tick_prices: dict[str, float] = {}
        self.data_status: dict[str, str] = {}
        self.signal_count: int = 0
        self.completed_orders: int = 0
        self._last_order_status: dict[int, int] = {}
        self._refusal_backoff_until: dict[str, float] = {}
        self._pos_backoff_until: dict[str, float] = {}
        self._last_submit_at: dict[str, float] = {}

        self.btc = self.resolve_data(self.p.symbol)
        self.ema = bt.indicators.EMA(self.btc.close, period=int(self.p.ema_period))
        self.atr = bt.indicators.ATR(self.btc, period=int(self.p.atr_period))
        self.armed_dir: int = 0
        self.armed_ref_px: float = 0.0
        self.armed_atr: float = 0.0
        self.armed_at_mono: float = 0.0
        self.entry_anchor_px: float = 0.0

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
                    self.log(f"cancel stale order ref={ref} symbol={ord_sym}")
        return canceled

    def _can_submit(self, key: str) -> bool:
        now_m = time.monotonic()
        if now_m < self._refusal_backoff_until.get(key, 0.0):
            return False
        cooldown = float(self.p.order_cooldown_seconds or 0.0)
        if cooldown > 0 and (now_m - self._last_submit_at.get(key, 0.0)) < cooldown:
            return False
        return True

    def submit_order(
        self,
        *,
        symbol: str,
        side: str,
        size: int,
        signal_tag: str,
        exectype: int = bt.Order.Market,
        price: float | None = None,
        offset: str = "auto",
        reduce_only: bool = False,
        price_tick: float | None = None,
    ) -> Any:
        if not self.p.enable_trading or size <= 0 or not self._can_submit(symbol):
            return None
        data = self.resolve_data(symbol)
        ptick = float(price_tick if price_tick is not None else self.p.price_tick)
        kwargs: dict[str, Any] = {
            "data": data,
            "size": size,
            "exectype": exectype,
            "offset": offset,
            "reduce_only": reduce_only,
            "signal_tag": signal_tag,
        }
        if exectype == bt.Order.Limit:
            if price is None or price <= 0:
                return None
            kwargs["price"] = _round_to_tick(price, ptick)

        now_m = time.monotonic()
        try:
            order = self.buy(**kwargs) if side.lower() == "buy" else self.sell(**kwargs)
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
            self.log(
                f"submit {side.upper()} {symbol} size={size} "
                f"type={'LIMIT@' + str(kwargs.get('price')) if exectype == bt.Order.Limit else 'MKT'} "
                f"tag={signal_tag} ref={order.ref}"
            )
        return order

    def rebalance_to_target(self, symbol: str, target_size: int, *, signal_tag: str) -> Any:
        self.cancel_stale_orders(symbol=symbol)
        if self.has_pending_for(symbol):
            return None
        current = self.get_net_position(symbol)
        delta = float(target_size) - current
        qty = int(round(abs(delta)))
        if qty <= 0:
            return None
        side = "buy" if delta > 0 else "sell"
        is_closing_only = (current > 0 and target_size == 0) or (current < 0 and target_size == 0)
        return self.submit_order(
            symbol=symbol,
            side=side,
            size=qty,
            signal_tag=signal_tag,
            exectype=bt.Order.Market,
            offset="close" if is_closing_only else "auto",
            reduce_only=is_closing_only,
        )

    def next(self) -> None:
        if not self.is_live_ready():
            return
        if len(self.btc) <= int(self.p.roc_period):
            return
        close_px = float(self.btc.close[0])
        prev_px = float(self.btc.close[-int(self.p.roc_period)])
        ema_val = float(self.ema[0])
        atr_val = float(self.atr[0])
        if not all(math.isfinite(v) and v > 0 for v in (close_px, prev_px, ema_val)):
            return

        eff_atr = max(atr_val if math.isfinite(atr_val) and atr_val > 0 else 0.0, close_px * 0.001)
        upper = ema_val + float(self.p.keltner_mult) * eff_atr
        lower = ema_val - float(self.p.keltner_mult) * eff_atr
        roc_bps = ((close_px - prev_px) / prev_px) * 10000.0

        pos = self.get_net_position(self.p.symbol)
        now_m = time.monotonic()

        if pos > 0 and close_px < ema_val:
            self.armed_dir = 0
            self.rebalance_to_target(
                self.p.symbol, 0, signal_tag="mix_btc_keltner_bar_mid_exit_long"
            )
            return
        if pos < 0 and close_px > ema_val:
            self.armed_dir = 0
            self.rebalance_to_target(
                self.p.symbol, 0, signal_tag="mix_btc_keltner_bar_mid_exit_short"
            )
            return

        if close_px > upper and roc_bps >= float(self.p.min_roc_bps):
            self.armed_dir = 1
            self.armed_ref_px = close_px
            self.armed_atr = eff_atr
            self.armed_at_mono = now_m
        elif close_px < lower and roc_bps <= -float(self.p.min_roc_bps):
            self.armed_dir = -1
            self.armed_ref_px = close_px
            self.armed_atr = eff_atr
            self.armed_at_mono = now_m
        elif abs(close_px - ema_val) < 0.4 * eff_atr:
            self.armed_dir = 0

    def notify_tick(self, tick: Any) -> None:
        sym = str(getattr(tick, "symbol", "") or "")
        px = float(getattr(tick, "price", 0.0) or 0.0)
        if sym != self.p.symbol or px <= 0:
            return
        self.latest_tick_prices[sym] = px
        if not self.is_live_ready():
            return

        self.cancel_stale_orders(symbol=self.p.symbol)
        if self.has_pending_for(self.p.symbol):
            return

        pos = self.get_net_position(self.p.symbol)
        eff_atr = max(self.armed_atr, px * 0.001)

        if pos > 0 and self.entry_anchor_px > 0:
            stop_px = self.entry_anchor_px - float(self.p.stop_atr_mult) * eff_atr
            tp_px = self.entry_anchor_px + float(self.p.take_profit_atr_mult) * eff_atr
            if px <= stop_px:
                self.armed_dir = 0
                self.entry_anchor_px = 0.0
                self.rebalance_to_target(
                    self.p.symbol, 0, signal_tag="mix_btc_tick_stop_long"
                )
                return
            if px >= tp_px:
                self.armed_dir = 0
                self.entry_anchor_px = 0.0
                self.rebalance_to_target(
                    self.p.symbol, 0, signal_tag="mix_btc_tick_tp_long"
                )
                return

        if pos < 0 and self.entry_anchor_px > 0:
            stop_px = self.entry_anchor_px + float(self.p.stop_atr_mult) * eff_atr
            tp_px = self.entry_anchor_px - float(self.p.take_profit_atr_mult) * eff_atr
            if px >= stop_px:
                self.armed_dir = 0
                self.entry_anchor_px = 0.0
                self.rebalance_to_target(
                    self.p.symbol, 0, signal_tag="mix_btc_tick_stop_short"
                )
                return
            if px <= tp_px:
                self.armed_dir = 0
                self.entry_anchor_px = 0.0
                self.rebalance_to_target(
                    self.p.symbol, 0, signal_tag="mix_btc_tick_tp_short"
                )
                return

        if abs(pos) < 1e-9 and self.armed_dir != 0 and self.armed_ref_px > 0:
            elapsed = time.monotonic() - self.armed_at_mono
            if elapsed > 120.0:
                self.armed_dir = 0
                return
            ptick = float(self.p.price_tick)
            qty = int(self.p.order_contracts)
            pullback = float(self.p.pullback_atr_frac) * eff_atr

            if self.armed_dir == 1:
                limit_target = _round_to_tick(self.armed_ref_px - pullback, ptick)
                if px <= limit_target:
                    ord_obj = self.submit_order(
                        symbol=self.p.symbol,
                        side="buy",
                        size=qty,
                        signal_tag="mix_btc_tick_pullback_buy",
                        exectype=bt.Order.Limit,
                        price=limit_target,
                        offset="open",
                        price_tick=ptick,
                    )
                    if ord_obj is not None:
                        self.entry_anchor_px = px
                        self.armed_dir = 0
                elif elapsed >= float(self.p.chase_after_seconds):
                    ord_obj = self.submit_order(
                        symbol=self.p.symbol,
                        side="buy",
                        size=qty,
                        signal_tag="mix_btc_tick_chase_buy",
                        exectype=bt.Order.Market,
                        offset="open",
                    )
                    if ord_obj is not None:
                        self.entry_anchor_px = px
                        self.armed_dir = 0
            elif self.armed_dir == -1:
                limit_target = _round_to_tick(self.armed_ref_px + pullback, ptick)
                if px >= limit_target:
                    ord_obj = self.submit_order(
                        symbol=self.p.symbol,
                        side="sell",
                        size=qty,
                        signal_tag="mix_btc_tick_pullback_sell",
                        exectype=bt.Order.Limit,
                        price=limit_target,
                        offset="open",
                        price_tick=ptick,
                    )
                    if ord_obj is not None:
                        self.entry_anchor_px = px
                        self.armed_dir = 0
                elif elapsed >= float(self.p.chase_after_seconds):
                    ord_obj = self.submit_order(
                        symbol=self.p.symbol,
                        side="sell",
                        size=qty,
                        signal_tag="mix_btc_tick_chase_sell",
                        exectype=bt.Order.Market,
                        offset="open",
                    )
                    if ord_obj is not None:
                        self.entry_anchor_px = px
                        self.armed_dir = 0
