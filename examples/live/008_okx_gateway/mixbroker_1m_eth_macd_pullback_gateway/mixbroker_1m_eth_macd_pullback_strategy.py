"""MixBroker Medium-Frequency Strategy #2: 1m ETH-USDT EMA+MACD Regime + Intrabar Tick Pullback.

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Timeframe: 1m (``timeframe: minutes, compression: 1``) + intrabar ``notify_tick(tick)`` on ``OKX___SWAP``.
- 1m Bar Signal (``next``): Trend filter ``EMA(40)`` combined with ``MACD(12, 26, 9)`` histogram
  sets the directional bias (``+1`` bullish, ``-1`` bearish, ``0`` neutral);
- Intrabar Tick Execution (``notify_tick``): Enters with passive/limit orders on intrabar
  ``dip_entry_bps`` pullback, refreshes stale resting limit orders, and trails an intrabar
  tick-level peak/trough profit lock and protective stop (``stop_loss_bps``).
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


class MixEthMacdPullbackStrategy(bt.Strategy):
    """1m ETH-USDT EMA(40)+MACD signal with MixBroker intrabar tick pullback & trailing stop."""

    params = (
        ("symbol", "ETH-USDT"),
        ("price_tick", 0.01),
        ("order_contracts", 2),
        ("trend_ema_period", 40),
        ("macd_fast", 12),
        ("macd_slow", 26),
        ("macd_signal", 9),
        ("dip_entry_bps", 5.5),
        ("stop_loss_bps", 45.0),
        ("trail_arm_bps", 40.0),
        ("trail_retrace_bps", 18.0),
        ("stale_order_seconds", 15.0),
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

        self.eth = self.resolve_data(self.p.symbol)
        self.ema_trend = bt.indicators.EMA(
            self.eth.close, period=int(self.p.trend_ema_period)
        )
        self.macd = bt.indicators.MACD(
            self.eth.close,
            period_me1=int(self.p.macd_fast),
            period_me2=int(self.p.macd_slow),
            period_signal=int(self.p.macd_signal),
        )
        self.regime_bias: int = 0
        self.signal_bar_close: float = 0.0
        self.signal_updated_at: float = 0.0
        self.entry_px: float = 0.0
        self.extreme_px: float = 0.0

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
        close_px = float(self.eth.close[0])
        ema_val = float(self.ema_trend[0])
        macd_line = float(self.macd.macd[0])
        sig_line = float(self.macd.signal[0])
        if not all(math.isfinite(v) for v in (close_px, ema_val, macd_line, sig_line)) or close_px <= 0:
            return

        hist = macd_line - sig_line
        prev_hist = float(self.macd.macd[-1] - self.macd.signal[-1]) if len(self.eth) > 2 else hist
        pos = self.get_net_position(self.p.symbol)

        if close_px > ema_val and hist > 0 and hist >= prev_hist:
            self.regime_bias = 1
            self.signal_bar_close = close_px
            self.signal_updated_at = time.monotonic()
        elif close_px < ema_val and hist < 0 and hist <= prev_hist:
            self.regime_bias = -1
            self.signal_bar_close = close_px
            self.signal_updated_at = time.monotonic()
        else:
            if (pos > 0 and hist < 0) or (pos < 0 and hist > 0):
                self.regime_bias = 0
                self.entry_px = 0.0
                self.extreme_px = 0.0
                self.rebalance_to_target(
                    self.p.symbol, 0, signal_tag="mix_eth_macd_bar_flip_exit"
                )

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

        if pos > 0 and self.entry_px > 0:
            self.extreme_px = max(self.extreme_px or px, px)
            pnl_bps = ((px - self.entry_px) / self.entry_px) * 10000.0
            peak_bps = ((self.extreme_px - self.entry_px) / self.entry_px) * 10000.0
            if pnl_bps <= -float(self.p.stop_loss_bps) or (
                peak_bps >= float(self.p.trail_arm_bps)
                and (peak_bps - pnl_bps) >= float(self.p.trail_retrace_bps)
            ):
                self.entry_px = 0.0
                self.extreme_px = 0.0
                self.regime_bias = 0
                self.rebalance_to_target(
                    self.p.symbol, 0, signal_tag="mix_eth_tick_exit_long"
                )
            return

        if pos < 0 and self.entry_px > 0:
            self.extreme_px = min(self.extreme_px, px) if self.extreme_px > 0 else px
            pnl_bps = ((self.entry_px - px) / self.entry_px) * 10000.0
            peak_bps = ((self.entry_px - self.extreme_px) / self.entry_px) * 10000.0
            if pnl_bps <= -float(self.p.stop_loss_bps) or (
                peak_bps >= float(self.p.trail_arm_bps)
                and (peak_bps - pnl_bps) >= float(self.p.trail_retrace_bps)
            ):
                self.entry_px = 0.0
                self.extreme_px = 0.0
                self.regime_bias = 0
                self.rebalance_to_target(
                    self.p.symbol, 0, signal_tag="mix_eth_tick_exit_short"
                )
            return

        if abs(pos) < 1e-9 and self.regime_bias != 0 and self.signal_bar_close > 0:
            if (time.monotonic() - self.signal_updated_at) > 90.0:
                self.regime_bias = 0
                return
            ptick = float(self.p.price_tick)
            qty = int(self.p.order_contracts)
            dip_frac = float(self.p.dip_entry_bps) / 10000.0

            if self.regime_bias == 1:
                target_buy_px = _round_to_tick(self.signal_bar_close * (1.0 - dip_frac), ptick)
                if px <= target_buy_px:
                    ord_obj = self.submit_order(
                        symbol=self.p.symbol,
                        side="buy",
                        size=qty,
                        signal_tag="mix_eth_tick_dip_buy",
                        exectype=bt.Order.Limit,
                        price=target_buy_px,
                        offset="open",
                        price_tick=ptick,
                    )
                    if ord_obj is not None:
                        self.entry_px = px
                        self.extreme_px = px
            elif self.regime_bias == -1:
                target_sell_px = _round_to_tick(self.signal_bar_close * (1.0 + dip_frac), ptick)
                if px >= target_sell_px:
                    ord_obj = self.submit_order(
                        symbol=self.p.symbol,
                        side="sell",
                        size=qty,
                        signal_tag="mix_eth_tick_rally_sell",
                        exectype=bt.Order.Limit,
                        price=target_sell_px,
                        offset="open",
                        price_tick=ptick,
                    )
                    if ord_obj is not None:
                        self.entry_px = px
                        self.extreme_px = px
