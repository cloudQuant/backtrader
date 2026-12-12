"""High-Frequency Cross-Exchange Perpetual Arbitrage Strategy (OKX___SWAP vs BINANCE___SWAP).

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Trades canonical ``BTC-USDT`` across OKX USDT-M Swap (``1`` contract = ``0.01 BTC``) and
Binance USD-M Swap (``0.01 BTC`` base quantity) on real-time L1 BBO ticks:
- Demeans rolling cross-venue basis to isolate transient microstructure dislocations;
- Enters delta-neutral hedged pairs when executable BBO spread exceeds ``entry_edge_bps``;
- Exits both legs on spread convergence (``exit_edge_bps``), holding-time timeout, or stop-loss;
- Automatically repairs any single-leg partial execution on the following tick.
"""

from __future__ import annotations

from collections import deque
import contextlib
import math
import time
from typing import Any

import backtrader as bt
from backtrader.utils.two_leg_rollback import (
    TwoLegRollbackCoordinator,
    is_order_accepted_or_filled,
)


def _round_to_tick(price: float, price_tick: float) -> float:
    if price_tick <= 0:
        return round(price, 8)
    return round(round(price / price_tick) * price_tick, 8)


class HfArbOkxBinanceStrategy(bt.Strategy):
    """Tick-driven cross-exchange arbitrage across OKX___SWAP and BINANCE___SWAP."""

    params = (
        ("symbol", "BTC-USDT"),
        ("binance_feed_name", "BINANCE:BTC-USDT"),
        ("secondary_route", "BINANCE___SWAP"),
        ("okx_contracts", 1),
        ("okx_contract_btc", 0.01),
        ("basis_window", 60),
        ("min_warmup_ticks", 12),
        ("entry_edge_bps", 9.5),
        ("exit_edge_bps", 1.5),
        ("stop_loss_bps", 22.0),
        ("max_hold_seconds", 180.0),
        ("max_quote_skew_seconds", 5.0),
        ("price_tick", 0.1),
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
        self._rollback = TwoLegRollbackCoordinator(self)

        self.okx_data = self.resolve_data(self.p.symbol)
        self.bn_data = self.resolve_data(self.p.binance_feed_name)
        self.basis_bps_window: deque[float] = deque(maxlen=max(10, int(self.p.basis_window)))
        self.arb_direction: int = 0  # +1 = Long OKX / Short Binance; -1 = Short OKX / Long Binance
        self.entry_spread_bps: float = 0.0
        self.opened_at_mono: float = 0.0
        self.tick_evals: int = 0

    def log(self, message: str) -> None:
        if self.p.print_log:
            print(f"[{self.__class__.__name__}] {message}", flush=True)

    def start(self) -> None:
        take_over = getattr(self.broker, "take_over_restored_orders", None)
        if callable(take_over):
            now_m = time.monotonic()
            for rec in take_over(self):
                sym = str(getattr(getattr(rec, "data", None), "_name", None) or getattr(rec, "symbol", "") or "")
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
            self._rollback.on_notify_order(order)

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

    def get_net_position(
        self, symbol: str, *, target_broker: Any = None, cache_key: str | None = None
    ) -> float:
        brk = target_broker or self.broker
        ckey = cache_key or symbol
        now_m = time.monotonic()
        if now_m < self._pos_backoff_until.get(ckey, 0.0):
            return float(self.position_cache.get(ckey, 0.0))
        data = self.resolve_data(symbol)
        try:
            reader = getattr(brk, "get_strategy_position", None)
            pos = reader(self, data) if callable(reader) else brk.getposition(data)
            size = float(getattr(pos, "size", 0.0) or 0.0)
            self.position_cache[ckey] = size
            self._pos_backoff_until.pop(ckey, None)
            return size
        except Exception:
            self._pos_backoff_until[ckey] = now_m + float(self.p.position_read_backoff_seconds)
            return float(self.position_cache.get(ckey, 0.0))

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
            age = now_m - self.pending_submitted_at.get(ref, now_m)
            if age >= max_age:
                with contextlib.suppress(Exception):
                    self._rollback.cancel_order(order)
                    canceled += 1
        return canceled

    def _can_submit(self, key: str, *, bypass_cooldown: bool = False) -> bool:
        if bypass_cooldown:
            return True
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
        bypass_cooldown: bool = False,
    ) -> Any:
        if (
            not self.p.enable_trading
            or size <= 0
            or not self._can_submit(symbol, bypass_cooldown=bypass_cooldown)
        ):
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
                bid_px, ask_px, last_px = self.get_bbo(data)
                if last_px <= 0:
                    return None
                slip = float(self.p.slippage_ticks) * ptick
                raw_px = (ask_px + slip) if side.lower() == "buy" else (bid_px - slip)
                price = _round_to_tick(raw_px, ptick)
            else:
                price = _round_to_tick(price, ptick)
            if price <= 0:
                return None
            kwargs["price"] = price

        now_m = time.monotonic()
        try:
            order = self.buy(**kwargs) if side.lower() == "buy" else self.sell(**kwargs)
        except Exception as exc:
            self.log(f"{signal_tag}: {side.upper()} {symbol} rejected pre-send ({exc})")
            self._refusal_backoff_until[symbol] = now_m + float(self.p.reject_backoff_seconds)
            return None

        if not is_order_accepted_or_filled(order):
            self._refusal_backoff_until[symbol] = now_m + float(self.p.reject_backoff_seconds)
            return None

        self._last_submit_at[symbol] = now_m
        self.signal_count += 1
        self._rollback.register_order(
            order, key=symbol, broker=self.broker, submitted_at=now_m
        )
        self.log(
            f"submit {side.upper()} {symbol} size={size} "
            f"type={'LIMIT@' + str(kwargs.get('price')) if exectype == bt.Order.Limit else 'MKT'} "
            f"tag={signal_tag} ref={order.ref}"
        )
        return order

    def rebalance_to_target(
        self,
        symbol: str,
        target_size: float | int,
        *,
        signal_tag: str,
        exectype: int = bt.Order.Market,
        bypass_cooldown: bool = False,
    ) -> Any:
        self.cancel_stale_orders(symbol=symbol)
        if self.has_pending_for(symbol):
            return None
        current = self.get_net_position(symbol)
        delta = float(target_size) - current
        if abs(delta) < 1e-9:
            return None
        is_int = abs(delta - round(delta)) < 1e-8
        qty: int | float = int(round(abs(delta))) if is_int else round(abs(delta), 6)
        if qty <= 0:
            return None
        side = "buy" if delta > 0 else "sell"
        is_closing_only = (current > 0 and target_size == 0) or (current < 0 and target_size == 0)
        return self.submit_order(
            symbol=symbol,
            side=side,
            size=qty,
            signal_tag=signal_tag,
            exectype=exectype,
            offset="close" if is_closing_only else "auto",
            reduce_only=is_closing_only,
            bypass_cooldown=bypass_cooldown,
        )

    def submit_secondary_order(
        self,
        *,
        route: str,
        feed_name: str,
        side: str,
        size: float | int,
        signal_tag: str,
        exectype: int = bt.Order.Market,
        price: float | None = None,
        offset: str = "auto",
        reduce_only: bool = False,
        bypass_cooldown: bool = False,
    ) -> Any:
        sec_brokers = getattr(self.broker, "secondary_brokers", {}) or {}
        sec_brk = sec_brokers.get(route)
        if sec_brk is None or not self.p.enable_trading or size <= 0:
            return None
        key = f"{route}:{feed_name}"
        if not self._can_submit(key, bypass_cooldown=bypass_cooldown):
            return None
        data = self.resolve_data(feed_name)
        now_m = time.monotonic()
        try:
            fn = sec_brk.buy if side.lower() == "buy" else sec_brk.sell
            rec = fn(
                owner=self,
                data=data,
                size=size,
                price=price,
                exectype=exectype,
                offset=offset,
                reduce_only=reduce_only,
                signal_tag=signal_tag,
            )
        except Exception as exc:
            self.log(f"{signal_tag}: secondary [{route}] {side.upper()} failed ({exc})")
            self._refusal_backoff_until[key] = now_m + float(self.p.reject_backoff_seconds)
            return None

        if not is_order_accepted_or_filled(rec):
            self._refusal_backoff_until[key] = now_m + float(self.p.reject_backoff_seconds)
            return None

        self._last_submit_at[key] = now_m
        self.signal_count += 1
        self._rollback.register_order(
            rec, key=feed_name, broker=sec_brk, submitted_at=now_m
        )
        self.log(
            f"submit_secondary [{route}] {side.upper()} {feed_name} size={size} tag={signal_tag}"
        )
        return rec

    def notify_tick(self, tick: Any) -> None:
        sym = str(getattr(tick, "symbol", "") or "")
        px = float(getattr(tick, "price", 0.0) or 0.0)
        if sym and px > 0:
            self.latest_tick_prices[sym] = px
        self._evaluate_arbitrage()

    def next(self) -> None:
        if not self.is_live_ready():
            return
        self._evaluate_arbitrage()

    def _secondary_net_position(self) -> float:
        sec_brokers = getattr(self.broker, "secondary_brokers", {}) or {}
        sec_brk = sec_brokers.get(self.p.secondary_route)
        if sec_brk is None:
            return 0.0
        return self.get_net_position(
            self.p.binance_feed_name,
            target_broker=sec_brk,
            cache_key=f"{self.p.secondary_route}:{self.p.symbol}",
        )

    def _evaluate_arbitrage(self) -> None:
        self.cancel_stale_orders()
        bid_okx, ask_okx, mid_okx = self.get_bbo(self.okx_data)
        bid_bn, ask_bn, mid_bn = self.get_bbo(self.bn_data)
        if mid_okx <= 0 or mid_bn <= 0:
            return

        tk_okx = getattr(self.okx_data, "latest_ticker", None)
        tk_bn = getattr(self.bn_data, "latest_ticker", None)
        if tk_okx is not None and tk_bn is not None:
            skew_s = abs((tk_okx.observed_at_utc - tk_bn.observed_at_utc).total_seconds())
            if skew_s > float(self.p.max_quote_skew_seconds):
                return

        self.tick_evals += 1
        ref_mid = 0.5 * (mid_okx + mid_bn)
        raw_basis_bps = ((mid_bn - mid_okx) / ref_mid) * 10000.0
        if not math.isfinite(raw_basis_bps):
            return
        self.basis_bps_window.append(raw_basis_bps)
        if len(self.basis_bps_window) < int(self.p.min_warmup_ticks):
            return

        fair_basis_bps = sum(self.basis_bps_window) / float(len(self.basis_bps_window))
        if (
            self._rollback.has_pending_rollback()
            or self.has_pending_for(self.p.symbol)
            or self.has_pending_for(self.p.binance_feed_name)
        ):
            return

        okx_contracts_pos = self.get_net_position(self.p.symbol)
        bn_btc_pos = self._secondary_net_position()
        okx_btc_equiv = okx_contracts_pos * float(self.p.okx_contract_btc)
        target_btc = int(self.p.okx_contracts) * float(self.p.okx_contract_btc)

        # Single-leg mismatch repair: flatten residual unhedged delta immediately
        if abs(okx_btc_equiv + bn_btc_pos) > (0.5 * float(self.p.okx_contract_btc)):
            if abs(okx_contracts_pos) > 0 and abs(bn_btc_pos) < 1e-6:
                self.rebalance_to_target(
                    self.p.symbol, 0, signal_tag="hf_arb_repair_flatten_okx"
                )
                self.arb_direction = 0
                return
            if abs(bn_btc_pos) > 1e-6 and abs(okx_contracts_pos) == 0:
                side = "sell" if bn_btc_pos > 0 else "buy"
                self.submit_secondary_order(
                    route=self.p.secondary_route,
                    feed_name=self.p.binance_feed_name,
                    side=side,
                    size=round(abs(bn_btc_pos), 4),
                    signal_tag="hf_arb_repair_flatten_bn",
                    offset="close",
                    reduce_only=True,
                )
                self.arb_direction = 0
                return

        long_okx_short_bn_bps = (((bid_bn - ask_okx) / ref_mid) * 10000.0) - fair_basis_bps
        short_okx_long_bn_bps = (((bid_okx - ask_bn) / ref_mid) * 10000.0) + fair_basis_bps
        now_m = time.monotonic()

        if self.arb_direction != 0 or abs(okx_contracts_pos) > 0:
            held_s = now_m - self.opened_at_mono if self.opened_at_mono > 0 else 0.0
            if okx_contracts_pos > 0:
                close_spread_bps = (((bid_okx - ask_bn) / ref_mid) * 10000.0) + fair_basis_bps
                converged = close_spread_bps >= -float(self.p.exit_edge_bps)
                stopped = long_okx_short_bn_bps >= (
                    self.entry_spread_bps + float(self.p.stop_loss_bps)
                )
            else:
                close_spread_bps = (((bid_bn - ask_okx) / ref_mid) * 10000.0) - fair_basis_bps
                converged = close_spread_bps >= -float(self.p.exit_edge_bps)
                stopped = short_okx_long_bn_bps >= (
                    self.entry_spread_bps + float(self.p.stop_loss_bps)
                )
            timed_out = held_s >= float(self.p.max_hold_seconds)
            if converged or stopped or timed_out:
                reason = "converged" if converged else ("stop" if stopped else "timeout")
                okx_close_side = "sell" if okx_contracts_pos > 0 else "buy"
                bn_close_side = "buy" if okx_contracts_pos > 0 else "sell"
                o1 = self.submit_order(
                    symbol=self.p.symbol,
                    side=okx_close_side,
                    size=int(round(abs(okx_contracts_pos))),
                    signal_tag=f"hf_arb_exit_okx_{reason}",
                    exectype=bt.Order.Market,
                    offset="close",
                    reduce_only=True,
                )
                if o1 is not None and abs(bn_btc_pos) > 1e-6:
                    self.submit_secondary_order(
                        route=self.p.secondary_route,
                        feed_name=self.p.binance_feed_name,
                        side=bn_close_side,
                        size=round(abs(bn_btc_pos), 4),
                        signal_tag=f"hf_arb_exit_bn_{reason}",
                        offset="close",
                        reduce_only=True,
                    )
                self.arb_direction = 0
                self.opened_at_mono = 0.0
            return

        if long_okx_short_bn_bps >= float(self.p.entry_edge_bps):
            o_okx = self.submit_order(
                symbol=self.p.symbol,
                side="buy",
                size=int(self.p.okx_contracts),
                signal_tag="hf_arb_open_long_okx",
                exectype=bt.Order.Market,
                offset="open",
            )
            if o_okx is not None:
                o_bn = self.submit_secondary_order(
                    route=self.p.secondary_route,
                    feed_name=self.p.binance_feed_name,
                    side="sell",
                    size=round(target_btc, 4),
                    signal_tag="hf_arb_open_short_bn",
                    offset="open",
                )
                if o_bn is None:
                    self._rollback.rollback_leg1(
                        o_okx,
                        leg_key=self.p.symbol,
                        requested_qty=float(self.p.okx_contracts),
                        broker=self.broker,
                        submit_close_fn=lambda q: self.submit_order(
                            symbol=self.p.symbol,
                            side="sell",
                            size=max(1, int(round(q))),
                            signal_tag="hf_arb_rollback_okx",
                            exectype=bt.Order.Market,
                            offset="close",
                            reduce_only=True,
                            bypass_cooldown=True,
                        ),
                    )
                else:
                    self.arb_direction = 1
                    self.entry_spread_bps = long_okx_short_bn_bps
                    self.opened_at_mono = now_m
        elif short_okx_long_bn_bps >= float(self.p.entry_edge_bps):
            o_okx = self.submit_order(
                symbol=self.p.symbol,
                side="sell",
                size=int(self.p.okx_contracts),
                signal_tag="hf_arb_open_short_okx",
                exectype=bt.Order.Market,
                offset="open",
            )
            if o_okx is not None:
                o_bn = self.submit_secondary_order(
                    route=self.p.secondary_route,
                    feed_name=self.p.binance_feed_name,
                    side="buy",
                    size=round(target_btc, 4),
                    signal_tag="hf_arb_open_long_bn",
                    offset="open",
                )
                if o_bn is None:
                    self._rollback.rollback_leg1(
                        o_okx,
                        leg_key=self.p.symbol,
                        requested_qty=float(self.p.okx_contracts),
                        broker=self.broker,
                        submit_close_fn=lambda q: self.submit_order(
                            symbol=self.p.symbol,
                            side="buy",
                            size=max(1, int(round(q))),
                            signal_tag="hf_arb_rollback_okx",
                            exectype=bt.Order.Market,
                            offset="close",
                            reduce_only=True,
                            bypass_cooldown=True,
                        ),
                    )
                else:
                    self.arb_direction = -1
                    self.entry_spread_bps = short_okx_long_bn_bps
                    self.opened_at_mono = now_m
