"""High-Frequency Avellaneda-Stoikov Market-Making Strategy on OKX___SWAP (``ETH-USDT``).

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Quotes passive Post-Only bidirectional limit orders around an inventory-skewed
reservation price on real-time ticks:
- Tracks rolling micro-volatility over ``vol_window`` ticks;
- Shifts reservation price downward when net long and upward when net short;
- Refreshes passive bid/ask quotes only when mid-price drifts beyond
  ``requote_threshold_bps`` or quote age exceeds ``quote_refresh_seconds``;
- Enforces hard inventory cap ``max_inventory_contracts`` with automatic excess trim.
"""

from __future__ import annotations

from collections import deque
import contextlib
import math
import time
from typing import Any

import backtrader as bt


def _round_to_tick(price: float, price_tick: float) -> float:
    if price_tick <= 0:
        return round(price, 8)
    return round(round(price / price_tick) * price_tick, 8)


class HfMarketMakingEthStrategy(bt.Strategy):
    """Avellaneda-Stoikov inventory-skewed passive market maker for OKX ETH-USDT Swap."""

    params = (
        ("symbol", "ETH-USDT"),
        ("price_tick", 0.01),
        ("quote_size_contracts", 1),
        ("max_inventory_contracts", 4),
        ("vol_window", 50),
        ("min_half_spread_bps", 3.5),
        ("vol_spread_mult", 1.6),
        ("inventory_skew_bps_per_contract", 2.2),
        ("requote_threshold_bps", 2.8),
        ("quote_refresh_seconds", 12.0),
        ("order_cooldown_seconds", 0.4),
        ("slippage_ticks", 2),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 3.0),
        ("position_read_backoff_seconds", 2.0),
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

        self.eth_data = self.resolve_data(self.p.symbol)
        self.mid_history: deque[float] = deque(maxlen=max(10, int(self.p.vol_window)))
        self.active_bid_order: Any = None
        self.active_ask_order: Any = None
        self.last_quoted_mid: float = 0.0
        self.last_quoted_at: float = 0.0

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
            if len(self._last_order_status) > 512:
                active_refs = set(self.pending_orders.keys())
                for k in list(self._last_order_status.keys())[:-256]:
                    if k not in active_refs:
                        self._last_order_status.pop(k, None)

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
        size: float | int,
        signal_tag: str,
        exectype: int = bt.Order.Market,
        price: float | None = None,
        offset: str = "auto",
        post_only: bool = False,
        reduce_only: bool = False,
        price_tick: float | None = None,
    ) -> Any:
        if not self.p.enable_trading or size <= 0 or not self._can_submit(f"{symbol}:{side}"):
            return None
        data = self.resolve_data(symbol)
        ptick = float(price_tick if price_tick is not None else self.p.price_tick)
        kwargs: dict[str, Any] = {
            "data": data,
            "size": size,
            "exectype": exectype,
            "offset": offset,
            "signal_tag": signal_tag,
            "post_only": post_only,
            "reduce_only": reduce_only,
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
            self._refusal_backoff_until[f"{symbol}:{side}"] = now_m + float(
                self.p.reject_backoff_seconds
            )
            return None

        if order is not None:
            self._last_submit_at[f"{symbol}:{side}"] = now_m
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

    def notify_tick(self, tick: Any) -> None:
        sym = str(getattr(tick, "symbol", "") or "")
        px = float(getattr(tick, "price", 0.0) or 0.0)
        if sym == self.p.symbol and px > 0:
            self.latest_tick_prices[sym] = px
            self._step_market_maker()

    def next(self) -> None:
        if not self.is_live_ready():
            return
        self._step_market_maker()

    def _estimate_vol_bps(self) -> float:
        if len(self.mid_history) < 6:
            return float(self.p.min_half_spread_bps)
        pts = list(self.mid_history)
        rets = [
            ((pts[i] - pts[i - 1]) / pts[i - 1]) * 10000.0
            for i in range(1, len(pts))
            if pts[i - 1] > 0
        ]
        if len(rets) < 4:
            return float(self.p.min_half_spread_bps)
        mean_r = sum(rets) / float(len(rets))
        var_r = sum((r - mean_r) ** 2 for r in rets) / float(len(rets) - 1)
        std_bps = math.sqrt(max(0.0, var_r))
        return max(1.5, min(35.0, std_bps))

    def _cancel_quote_leg(self, attr_name: str) -> None:
        ord_obj = getattr(self, attr_name, None)
        if ord_obj is not None and ord_obj.alive():
            with contextlib.suppress(Exception):
                self.cancel(ord_obj)
        setattr(self, attr_name, None)

    def _step_market_maker(self) -> None:
        bid_px, ask_px, mid_px = self.get_bbo(self.eth_data)
        if mid_px <= 0:
            return
        if not self.mid_history or abs(mid_px - self.mid_history[-1]) > 1e-9:
            self.mid_history.append(mid_px)
        if len(self.mid_history) < 5:
            return

        if self.active_bid_order is not None and not self.active_bid_order.alive():
            self.active_bid_order = None
        if self.active_ask_order is not None and not self.active_ask_order.alive():
            self.active_ask_order = None

        inv = self.get_net_position(self.p.symbol)
        max_inv = int(self.p.max_inventory_contracts)

        if abs(inv) > max_inv:
            self._cancel_quote_leg("active_bid_order")
            self._cancel_quote_leg("active_ask_order")
            excess = int(round(abs(inv) - max_inv))
            if excess > 0:
                trim_side = "sell" if inv > 0 else "buy"
                self.submit_order(
                    symbol=self.p.symbol,
                    side=trim_side,
                    size=excess,
                    signal_tag="hf_mm_inventory_trim",
                    exectype=bt.Order.Market,
                    offset="close",
                    reduce_only=True,
                )
            return

        now_m = time.monotonic()
        drift_bps = (
            abs(mid_px - self.last_quoted_mid) / self.last_quoted_mid * 10000.0
            if self.last_quoted_mid > 0
            else 999.0
        )
        age_s = now_m - self.last_quoted_at
        both_resting = (
            (self.active_bid_order is not None or inv >= max_inv)
            and (self.active_ask_order is not None or inv <= -max_inv)
        )
        if (
            both_resting
            and drift_bps < float(self.p.requote_threshold_bps)
            and age_s < float(self.p.quote_refresh_seconds)
        ):
            return

        self._cancel_quote_leg("active_bid_order")
        self._cancel_quote_leg("active_ask_order")

        fresh_bid, fresh_ask, fresh_mid = self.get_bbo(self.eth_data)
        if fresh_mid > 0:
            bid_px, ask_px, mid_px = fresh_bid, fresh_ask, fresh_mid

        vol_bps = self._estimate_vol_bps()
        half_spread_bps = max(
            float(self.p.min_half_spread_bps),
            float(self.p.vol_spread_mult) * vol_bps,
        )
        skew_bps = inv * float(self.p.inventory_skew_bps_per_contract)
        reservation_px = mid_px * (1.0 - (skew_bps / 10000.0))

        ptick = float(self.p.price_tick)
        raw_bid = reservation_px * (1.0 - (half_spread_bps / 10000.0))
        raw_ask = reservation_px * (1.0 + (half_spread_bps / 10000.0))
        quote_bid = _round_to_tick(min(bid_px - 2.0 * ptick, raw_bid), ptick)
        quote_ask = _round_to_tick(max(ask_px + 2.0 * ptick, raw_ask), ptick)
        if quote_bid <= 0 or quote_ask <= quote_bid:
            return

        q_sz = int(self.p.quote_size_contracts)
        if inv < max_inv:
            self.active_bid_order = self.submit_order(
                symbol=self.p.symbol,
                side="buy",
                size=q_sz,
                signal_tag="hf_mm_quote_bid",
                exectype=bt.Order.Limit,
                price=quote_bid,
                offset="open" if inv >= 0 else "close",
                post_only=True,
                price_tick=ptick,
            )
        if inv > -max_inv:
            self.active_ask_order = self.submit_order(
                symbol=self.p.symbol,
                side="sell",
                size=q_sz,
                signal_tag="hf_mm_quote_ask",
                exectype=bt.Order.Limit,
                price=quote_ask,
                offset="open" if inv <= 0 else "close",
                post_only=True,
                price_tick=ptick,
            )

        self.last_quoted_mid = mid_px
        self.last_quoted_at = now_m
