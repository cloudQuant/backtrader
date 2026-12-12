"""Medium-Frequency 1m + Intrabar Tick Cross-Exchange Arbitrage (BINANCE___SWAP vs OKX___SWAP).

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Trades ``ETH-USDT`` across Binance USD-M Swap (``0.1 ETH`` base quantity) and OKX USDT-M Swap
(``1`` contract = ``0.1 ETH``):
- Computes rolling 1-minute log-basis Z-score on completed 1m bars (`next()`);
- Arms a medium-frequency cross-venue regime signal when `abs(zscore) >= entry_zscore`;
- Executes delta-neutral hedged pairs on intrabar `notify_tick` once live executable BBO
  spread confirms edge above fee threshold (`min_confirm_edge_bps`);
- Unwinds both legs on 1m Z-score reversion, stop-Z threshold, or max holding bars.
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


class MfArb1mBinanceOkxEthStrategy(bt.Strategy):
    """1m + intrabar notify_tick cross-exchange arbitrage on ETH-USDT (Binance vs OKX)."""

    params = (
        ("symbol", "ETH-USDT"),
        ("okx_feed_name", "OKX:ETH-USDT"),
        ("secondary_route", "OKX___SWAP"),
        ("binance_eth_qty", 0.1),
        ("okx_contracts", 1),
        ("okx_contract_eth", 0.1),
        ("zscore_window", 25),
        ("min_warmup_bars", 15),
        ("entry_zscore", 1.8),
        ("exit_zscore", 0.35),
        ("stop_zscore", 3.6),
        ("min_confirm_edge_bps", 7.5),
        ("max_hold_bars", 25),
        ("price_tick", 0.01),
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
        self.signal_count: int = 0
        self.completed_orders: int = 0
        self._last_order_status: dict[int, int] = {}
        self._refusal_backoff_until: dict[str, float] = {}
        self._pos_backoff_until: dict[str, float] = {}
        self._last_submit_at: dict[str, float] = {}
        self._rollback = TwoLegRollbackCoordinator(self)

        self.bn_data = self.resolve_data(self.p.symbol)
        self.okx_data = self.resolve_data(self.p.okx_feed_name)
        self.spread_bps_hist: deque[float] = deque(maxlen=max(10, int(self.p.zscore_window)))
        self.fair_spread_bps: float = 0.0
        self.latest_zscore: float = 0.0
        self.armed_direction: int = 0  # +1 = Long BN / Short OKX; -1 = Short BN / Long OKX
        self.entry_bar_index: int = 0
        self.live_bars_seen: int = 0

    def log(self, message: str) -> None:
        if self.p.print_log:
            print(f"[{self.__class__.__name__}] {message}", flush=True)

    def _okx_pending_key(self) -> str:
        return f"{self.p.secondary_route}:{self.p.okx_feed_name}"

    def start(self) -> None:
        take_over = getattr(self.broker, "take_over_restored_orders", None)
        if callable(take_over):
            now_m = time.monotonic()
            for rec in take_over(self):
                sym = str(getattr(rec, "symbol", "") or "")
                route = str(getattr(rec, "route", "") or "")
                key = (
                    self._okx_pending_key()
                    if route == self.p.secondary_route
                    else (sym or f"restored:{rec.ref}")
                )
                self._rollback.register_order(
                    rec,
                    key=key,
                    broker=getattr(rec, "broker", None) or self.broker,
                    submitted_at=now_m,
                )

    def notify_order(self, order: Any) -> None:
        prev = self._last_order_status.get(order.ref)
        if prev == order.status:
            return
        self._last_order_status[order.ref] = order.status
        ord_data = getattr(order, "data", None)
        symbol = str(
            getattr(ord_data, "_name", None) or getattr(order, "symbol", None) or "UNKNOWN"
        )
        route = str(getattr(order, "route", "") or "")
        is_sec = route == self.p.secondary_route or symbol == self.p.okx_feed_name
        if order.status in (bt.Order.Submitted, bt.Order.Accepted):
            return
        if order.status in (bt.Order.Partial, bt.Order.Completed):
            self.completed_orders += 1
            if is_sec:
                ckey = f"{self.p.secondary_route}:{self.p.symbol}"
                self._pos_backoff_until.pop(ckey, None)
                self._secondary_net_position()
            else:
                self._pos_backoff_until.pop(symbol, None)
                self.get_net_position(symbol)
            self.log(f"order {order.ref} {order.getstatusname()} {symbol}")
        elif order.status == bt.Order.Rejected:
            bkey = self._okx_pending_key() if is_sec else symbol
            self._refusal_backoff_until[bkey] = time.monotonic() + float(
                self.p.reject_backoff_seconds
            )
        if not order.alive():
            self._rollback.on_notify_order(order)
            self.pending_orders.pop(order.ref, None)
            self.pending_submitted_at.pop(order.ref, None)
            if symbol in self.pending_by_symbol:
                self.pending_by_symbol[symbol].discard(order.ref)

    def is_live_ready(self) -> bool:
        if any(getattr(d, "_in_warmup", False) for d in self.datas):
            return False
        if not self.datas:
            return False
        for d in self.datas:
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

    def has_any_pair_pending(self) -> bool:
        return (
            self._rollback.has_pending_rollback()
            or self.has_pending_for(self.p.symbol)
            or self.has_pending_for(self._okx_pending_key())
        )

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

    def _can_submit(self, key: str, *, bypass_cooldown: bool = False) -> bool:
        if bypass_cooldown:
            return True
        now_m = time.monotonic()
        if now_m < self._refusal_backoff_until.get(key, 0.0):
            return False
        cooldown = float(self.p.order_cooldown_seconds or 0.0)
        return not (cooldown > 0 and (now_m - self._last_submit_at.get(key, 0.0)) < cooldown)

    def submit_order(
        self,
        *,
        symbol: str,
        side: str,
        size: float,
        signal_tag: str,
        offset: str = "auto",
        reduce_only: bool = False,
        bypass_cooldown: bool = False,
    ) -> Any:
        if (
            not self.p.enable_trading
            or size <= 0
            or not self._can_submit(symbol, bypass_cooldown=bypass_cooldown)
        ):
            return None
        data = self.resolve_data(symbol)
        now_m = time.monotonic()
        try:
            fn = self.buy if side.lower() == "buy" else self.sell
            order = fn(
                data=data,
                size=round(float(size), 4),
                exectype=bt.Order.Market,
                offset=offset,
                signal_tag=signal_tag,
                reduce_only=reduce_only,
            )
        except Exception as exc:
            self.log(f"{signal_tag}: {side.upper()} {symbol} failed ({exc})")
            self._refusal_backoff_until[symbol] = now_m + float(self.p.reject_backoff_seconds)
            return None
        if not is_order_accepted_or_filled(order):
            self._refusal_backoff_until[symbol] = now_m + float(self.p.reject_backoff_seconds)
            return None
        self._last_submit_at[symbol] = now_m
        self.signal_count += 1
        self._rollback.register_order(
            order,
            key=symbol,
            broker=self.broker,
            submitted_at=now_m,
        )
        return order

    def submit_secondary_order(
        self,
        *,
        side: str,
        size: int,
        signal_tag: str,
        offset: str = "auto",
        bypass_cooldown: bool = False,
    ) -> Any:
        sec_brokers = getattr(self.broker, "secondary_brokers", {}) or {}
        sec_brk = sec_brokers.get(self.p.secondary_route)
        key = self._okx_pending_key()
        if (
            sec_brk is None
            or not self.p.enable_trading
            or size <= 0
            or not self._can_submit(key, bypass_cooldown=bypass_cooldown)
        ):
            return None
        data = self.resolve_data(self.p.okx_feed_name)
        now_m = time.monotonic()
        try:
            fn = sec_brk.buy if side.lower() == "buy" else sec_brk.sell
            rec = fn(
                owner=self,
                data=data,
                size=int(size),
                exectype=bt.Order.Market,
                offset=offset,
                signal_tag=signal_tag,
            )
            if not is_order_accepted_or_filled(rec):
                self._refusal_backoff_until[key] = now_m + float(self.p.reject_backoff_seconds)
                return None
            self._last_submit_at[key] = now_m
            self.signal_count += 1
            self._rollback.register_order(
                rec,
                key=key,
                broker=sec_brk,
                submitted_at=now_m,
            )
            return rec
        except Exception as exc:
            self.log(f"{signal_tag}: OKX secondary {side.upper()} failed ({exc})")
            self._refusal_backoff_until[key] = now_m + float(self.p.reject_backoff_seconds)
            return None

    def _secondary_net_position(self) -> float:
        sec_brokers = getattr(self.broker, "secondary_brokers", {}) or {}
        sec_brk = sec_brokers.get(self.p.secondary_route)
        if sec_brk is None:
            return 0.0
        return self.get_net_position(
            self.p.okx_feed_name,
            target_broker=sec_brk,
            cache_key=f"{self.p.secondary_route}:{self.p.symbol}",
        )

    def _close_both_legs(self, reason: str, *, bypass_cooldown: bool = False) -> None:
        bn_pos = self.get_net_position(self.p.symbol)
        okx_pos = self._secondary_net_position()
        if abs(bn_pos) > 1e-6:
            self.submit_order(
                symbol=self.p.symbol,
                side="sell" if bn_pos > 0 else "buy",
                size=round(abs(bn_pos), 4),
                signal_tag=f"mf_arb_close_bn_{reason}",
                offset="close",
                reduce_only=True,
                bypass_cooldown=bypass_cooldown,
            )
        if abs(okx_pos) > 0:
            self.submit_secondary_order(
                side="sell" if okx_pos > 0 else "buy",
                size=int(round(abs(okx_pos))),
                signal_tag=f"mf_arb_close_okx_{reason}",
                offset="close",
                bypass_cooldown=bypass_cooldown,
            )
        self.armed_direction = 0

    def next(self) -> None:
        if len(self.bn_data) == 0 or len(self.okx_data) == 0:
            return
        c_bn = float(self.bn_data.close[0])
        c_okx = float(self.okx_data.close[0])
        if c_bn <= 0 or c_okx <= 0:
            return
        spread_bps = math.log(c_okx / c_bn) * 10000.0
        self.spread_bps_hist.append(spread_bps)
        if (
            not self.is_live_ready()
            or len(self.spread_bps_hist) < int(self.p.min_warmup_bars)
            or self.has_any_pair_pending()
        ):
            return

        self.live_bars_seen += 1
        n = len(self.spread_bps_hist)
        mean_bps = sum(self.spread_bps_hist) / float(n)
        var_bps = sum((x - mean_bps) ** 2 for x in self.spread_bps_hist) / float(max(1, n - 1))
        std_bps = max(0.5, math.sqrt(var_bps))
        z = (spread_bps - mean_bps) / std_bps
        self.fair_spread_bps = mean_bps
        self.latest_zscore = z

        bn_pos = self.get_net_position(self.p.symbol)
        okx_pos = self._secondary_net_position()

        # Single-leg delta repair on 1m boundary
        if abs(bn_pos + okx_pos * float(self.p.okx_contract_eth)) > (0.5 * float(self.p.okx_contract_eth)):
            self._close_both_legs("leg_repair")
            return

        if abs(bn_pos) > 1e-6:
            held_bars = self.live_bars_seen - self.entry_bar_index
            reverted = (bn_pos > 0 and z <= float(self.p.exit_zscore)) or (
                bn_pos < 0 and z >= -float(self.p.exit_zscore)
            )
            stopped = abs(z) >= float(self.p.stop_zscore)
            timed_out = held_bars >= int(self.p.max_hold_bars)
            if reverted or stopped or timed_out:
                self._close_both_legs(
                    "reverted" if reverted else ("stop" if stopped else "timeout")
                )
            return

        if z >= float(self.p.entry_zscore):
            # OKX rich vs Binance -> arm Long Binance / Short OKX
            self.armed_direction = 1
            self._try_execute_armed_intrabar()
        elif z <= -float(self.p.entry_zscore):
            # Binance rich vs OKX -> arm Short Binance / Long OKX
            self.armed_direction = -1
            self._try_execute_armed_intrabar()
        else:
            self.armed_direction = 0

    def notify_tick(self, tick: Any) -> None:
        sym = str(getattr(tick, "symbol", "") or "")
        px = float(getattr(tick, "price", 0.0) or 0.0)
        if sym and px > 0:
            self.latest_tick_prices[sym] = px
        if not self.is_live_ready() or self.armed_direction == 0:
            return
        self._try_execute_armed_intrabar()

    def _try_execute_armed_intrabar(self) -> None:
        if self.armed_direction == 0 or self.has_any_pair_pending():
            return
        if abs(self.get_net_position(self.p.symbol)) > 1e-6:
            self.armed_direction = 0
            return
        bid_bn, ask_bn, mid_bn = self.get_bbo(self.bn_data)
        bid_okx, ask_okx, mid_okx = self.get_bbo(self.okx_data)
        if mid_bn <= 0 or mid_okx <= 0:
            return
        ref_mid = 0.5 * (mid_bn + mid_okx)
        eth_qty = round(float(self.p.binance_eth_qty), 4)
        okx_ct = int(self.p.okx_contracts)

        if self.armed_direction == 1:
            exec_edge = (((bid_okx - ask_bn) / ref_mid) * 10000.0) - self.fair_spread_bps
            if exec_edge < float(self.p.min_confirm_edge_bps):
                return
            o_bn = self.submit_order(
                symbol=self.p.symbol,
                side="buy",
                size=eth_qty,
                signal_tag="mf_arb_open_long_bn",
                offset="open",
            )
            if o_bn is not None:
                o_okx = self.submit_secondary_order(
                    side="sell",
                    size=okx_ct,
                    signal_tag="mf_arb_open_short_okx",
                    offset="open",
                )
                if o_okx is None:
                    self.armed_direction = 0
                    self._rollback.rollback_leg1(
                        o_bn,
                        leg_key=self.p.symbol,
                        requested_qty=eth_qty,
                        broker=self.broker,
                        submit_close_fn=lambda q: self.submit_order(
                            symbol=self.p.symbol,
                            side="sell",
                            size=round(q, 4),
                            signal_tag="mf_arb_rollback_bn",
                            offset="close",
                            reduce_only=True,
                            bypass_cooldown=True,
                        ),
                    )
                else:
                    self.entry_bar_index = self.live_bars_seen
                    self.armed_direction = 0
        elif self.armed_direction == -1:
            exec_edge = (((bid_bn - ask_okx) / ref_mid) * 10000.0) + self.fair_spread_bps
            if exec_edge < float(self.p.min_confirm_edge_bps):
                return
            o_bn = self.submit_order(
                symbol=self.p.symbol,
                side="sell",
                size=eth_qty,
                signal_tag="mf_arb_open_short_bn",
                offset="open",
            )
            if o_bn is not None:
                o_okx = self.submit_secondary_order(
                    side="buy",
                    size=okx_ct,
                    signal_tag="mf_arb_open_long_okx",
                    offset="open",
                )
                if o_okx is None:
                    self.armed_direction = 0
                    self._rollback.rollback_leg1(
                        o_bn,
                        leg_key=self.p.symbol,
                        requested_qty=eth_qty,
                        broker=self.broker,
                        submit_close_fn=lambda q: self.submit_order(
                            symbol=self.p.symbol,
                            side="buy",
                            size=round(q, 4),
                            signal_tag="mf_arb_rollback_bn",
                            offset="close",
                            reduce_only=True,
                            bypass_cooldown=True,
                        ),
                    )
                else:
                    self.entry_bar_index = self.live_bars_seen
                    self.armed_direction = 0
