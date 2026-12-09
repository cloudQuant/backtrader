"""MixBroker Medium-Frequency Strategy #3: 1m Cross-Sectional Momentum Basket (BTC / ETH / SOL).

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Timeframe: 1m (``timeframe: minutes, compression: 1``) + intrabar ``notify_tick(tick)`` on ``OKX___SWAP``.
- 1m Cross-Sectional Signal (``next``): Every ``rebalance_every_bars`` (5) minutes, ranks
  ``{BTC-USDT, ETH-USDT, SOL-USDT}`` by volatility-normalized 30-minute return ``S_i = ROC_30 / sigma_30``.
  When top-vs-bottom dispersion exceeds ``min_score_spread``, sets dollar-matched target contracts
  (Long #1 leader, Short #3 laggard, Flat #2 middle);
- Intrabar Tick Execution (``notify_tick``): Executes pending basket leg adjustments when live
  L1 BBO spread is tight (``<= max_spread_bps``) or after ``max_exec_wait_seconds``, and monitors
  per-leg intrabar tick stop-loss (``leg_stop_loss_bps``).
"""

from __future__ import annotations

import contextlib
import math
import time
from typing import Any

import backtrader as bt

_CONTRACT_MULTIPLIERS = {
    "BTC-USDT": 0.01,
    "ETH-USDT": 0.1,
    "SOL-USDT": 1.0,
}

_PRICE_TICKS = {
    "BTC-USDT": 0.1,
    "ETH-USDT": 0.01,
    "SOL-USDT": 0.01,
}


class MixBtcEthSolBasketStrategy(bt.Strategy):
    """1m 3-asset cross-sectional momentum basket with MixBroker intrabar tick execution."""

    params = (
        ("symbols_csv", "BTC-USDT,ETH-USDT,SOL-USDT"),
        ("lookback_bars", 30),
        ("rebalance_every_bars", 5),
        ("leg_notional_usdt", 1050.0),
        ("max_leg_contracts", 8),
        ("min_score_spread", 1.15),
        ("max_spread_bps", 4.5),
        ("max_exec_wait_seconds", 25.0),
        ("leg_stop_loss_bps", 65.0),
        ("price_tick", 0.01),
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
        self.latest_tick_prices: dict[str, float] = {}
        self.data_status: dict[str, str] = {}
        self.signal_count: int = 0
        self.completed_orders: int = 0
        self._last_order_status: dict[int, int] = {}
        self._refusal_backoff_until: dict[str, float] = {}
        self._pos_backoff_until: dict[str, float] = {}
        self._last_submit_at: dict[str, float] = {}

        self.basket_symbols = [
            s.strip() for s in str(self.p.symbols_csv).split(",") if s.strip()
        ]
        self.feeds_by_sym = {s: self.resolve_data(s) for s in self.basket_symbols}
        self.desired_targets: dict[str, int] = {s: 0 for s in self.basket_symbols}
        self.target_armed_at: float = 0.0
        self.leg_entry_px: dict[str, float] = {}
        self.bar_counter: int = 0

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

    def get_bbo(self, data: Any) -> tuple[float, float, float]:
        tk = getattr(data, "latest_ticker", None)
        if tk is not None and tk.last_price is not None and float(tk.last_price) > 0:
            last_px = float(tk.last_price)
            bid_px = float(tk.bid_price) if tk.bid_price is not None and float(tk.bid_price) > 0 else last_px
            ask_px = float(tk.ask_price) if tk.ask_price is not None and float(tk.ask_price) > 0 else last_px
            return bid_px, ask_px, last_px
        sym = str(getattr(data, "_name", "") or getattr(data, "symbol_code", ""))
        if sym in self.latest_tick_prices and self.latest_tick_prices[sym] > 0:
            px = self.latest_tick_prices[sym]
            return px, px, px
        if len(data) > 0 and math.isfinite(float(data.close[0])) and float(data.close[0]) > 0:
            px = float(data.close[0])
            return px, px, px
        return 0.0, 0.0, 0.0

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

    def rebalance_to_target(
        self,
        symbol: str,
        target_size: int,
        *,
        signal_tag: str,
        exectype: int = bt.Order.Market,
        price_tick: float | None = None,
    ) -> Any:
        del price_tick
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
                exectype=exectype,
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

    def _compute_vol_adj_score(self, sym: str) -> tuple[float, float] | None:
        d = self.feeds_by_sym[sym]
        win = int(self.p.lookback_bars)
        if len(d) <= win:
            return None
        closes = [float(d.close[ago]) for ago in range(-win, 1)]
        if any((not math.isfinite(c) or c <= 0) for c in closes):
            return None
        rets = [
            (closes[i] - closes[i - 1]) / closes[i - 1]
            for i in range(1, len(closes))
        ]
        cum_ret = (closes[-1] - closes[0]) / closes[0]
        mean_r = sum(rets) / float(len(rets))
        var_r = sum((r - mean_r) ** 2 for r in rets) / float(max(1, len(rets) - 1))
        vol = max(math.sqrt(max(0.0, var_r)) * math.sqrt(float(win)), 0.0015)
        return closes[-1], (cum_ret / vol)

    def _contracts_for_notional(self, sym: str, px: float) -> int:
        mult = _CONTRACT_MULTIPLIERS.get(sym, 1.0)
        unit_notional = max(1.0, mult * px)
        raw = round(float(self.p.leg_notional_usdt) / unit_notional)
        return max(1, min(int(self.p.max_leg_contracts), int(raw)))

    def next(self) -> None:
        if not self.is_live_ready():
            return
        self.bar_counter += 1
        if (self.bar_counter % max(1, int(self.p.rebalance_every_bars))) != 0:
            return

        scored: list[tuple[float, str, float]] = []
        for sym in self.basket_symbols:
            res = self._compute_vol_adj_score(sym)
            if res is None:
                return
            px, score = res
            scored.append((score, sym, px))

        scored.sort(key=lambda item: item[0], reverse=True)
        top_score, top_sym, top_px = scored[0]
        bot_score, bot_sym, bot_px = scored[-1]
        spread = top_score - bot_score

        new_targets = {s: 0 for s in self.basket_symbols}
        if spread >= float(self.p.min_score_spread):
            new_targets[top_sym] = self._contracts_for_notional(top_sym, top_px)
            new_targets[bot_sym] = -self._contracts_for_notional(bot_sym, bot_px)

        self.desired_targets = new_targets
        self.target_armed_at = time.monotonic()

    def notify_tick(self, tick: Any) -> None:
        sym = str(getattr(tick, "symbol", "") or "")
        px = float(getattr(tick, "price", 0.0) or 0.0)
        if sym not in self.feeds_by_sym or px <= 0:
            return
        self.latest_tick_prices[sym] = px
        if not self.is_live_ready():
            return

        self.cancel_stale_orders(symbol=sym)
        if self.has_pending_for(sym):
            return

        pos = self.get_net_position(sym)
        ptick = _PRICE_TICKS.get(sym, 0.01)

        anchor = self.leg_entry_px.get(sym, 0.0)
        if abs(pos) > 0 and anchor > 0:
            adverse_bps = (
                ((anchor - px) / anchor) * 10000.0
                if pos > 0
                else ((px - anchor) / anchor) * 10000.0
            )
            if adverse_bps >= float(self.p.leg_stop_loss_bps):
                self.desired_targets[sym] = 0
                self.leg_entry_px.pop(sym, None)
                self.rebalance_to_target(
                    sym, 0, signal_tag=f"mix_basket_tick_stop_{sym}", price_tick=ptick
                )
                return

        target = int(self.desired_targets.get(sym, 0))
        if int(round(pos)) == target:
            return

        bid_px, ask_px, mid_px = self.get_bbo(self.feeds_by_sym[sym])
        spread_bps = ((ask_px - bid_px) / mid_px * 10000.0) if mid_px > 0 else 0.0
        waited = time.monotonic() - self.target_armed_at if self.target_armed_at > 0 else 999.0

        if spread_bps <= float(self.p.max_spread_bps) or waited >= float(self.p.max_exec_wait_seconds):
            ord_obj = self.rebalance_to_target(
                sym,
                target,
                signal_tag=f"mix_basket_exec_{sym}",
                exectype=bt.Order.Market,
                price_tick=ptick,
            )
            if ord_obj is not None:
                if target == 0:
                    self.leg_entry_px.pop(sym, None)
                else:
                    self.leg_entry_px[sym] = px
