"""Spot vs. Perpetual Cash-and-Carry Funding Rate Arbitrage (BINANCE___SWAP + BINANCE___SPOT).

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Trades ``BTC-USDT`` across Binance USD-M Perpetual (`BINANCE___SWAP`, primary) and
Binance Spot (`BINANCE___SPOT`, secondary feed `SPOT:BTC-USDT`):
- Queries live 8-hour funding rate from `BINANCE___SWAP` `AccountSummary.venue_extensions`
  and combines it with executable perp-over-spot basis `((perp_bid - spot_ask) / spot_mid)`;
- Opens a delta-neutral Cash-and-Carry position (Buy Spot BTC + Sell Short Perp BTC) when
  live funding rate >= `entry_funding_rate` and combined carry >= `entry_carry_bps`;
- Automatically repairs any single-leg residual delta;
- Unwinds both legs (Sell Spot BTC + Buy to Close Perp Short) when funding turns negative
  (`<= exit_funding_rate`) or combined carry collapses (`<= exit_carry_bps`).
"""

from __future__ import annotations

import contextlib
import json
import math
import time
from typing import Any

import backtrader as bt
from backtrader.utils.two_leg_rollback import (
    TwoLegRollbackCoordinator,
    is_order_accepted_or_filled,
)


class FundingArbSpotPerpBtcStrategy(bt.Strategy):
    """Delta-neutral Spot + Perpetual funding-rate cash-and-carry strategy on BTC-USDT."""

    params = (
        ("symbol", "BTC-USDT"),
        ("spot_feed_name", "SPOT:BTC-USDT"),
        ("spot_route", "BINANCE___SPOT"),
        ("btc_qty", 0.01),
        ("entry_funding_rate", 0.00008),
        ("exit_funding_rate", -0.00001),
        ("entry_carry_bps", 1.0),
        ("exit_carry_bps", -1.5),
        ("basis_weight", 0.25),
        ("max_adverse_basis_bps", 45.0),
        ("min_warmup_bars", 3),
        ("funding_poll_seconds", 2.0),
        ("price_tick", 0.1),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 3.0),
        ("position_read_backoff_seconds", 2.0),
        ("order_cooldown_seconds", 0.5),
    )

    def __init__(self) -> None:
        self.pending_orders: dict[int, Any] = {}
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

        self.perp_data = self.resolve_data(self.p.symbol)
        self.spot_data = self.resolve_data(self.p.spot_feed_name)
        self.latest_funding_rate: float = 0.0
        self._last_funding_poll_mono: float = 0.0
        self.entry_basis_bps: float = 0.0
        self.carry_active: bool = False

    def log(self, message: str) -> None:
        if self.p.print_log:
            print(f"[{self.__class__.__name__}] {message}", flush=True)

    def start(self) -> None:
        take_over = getattr(self.broker, "take_over_restored_orders", None)
        if callable(take_over):
            for rec in take_over(self):
                sym = str(getattr(getattr(rec, "data", None), "_name", None) or getattr(rec, "symbol", "") or "")
                self.pending_orders[rec.ref] = rec
                if sym:
                    self.pending_by_symbol.setdefault(sym, set()).add(rec.ref)

    def notify_order(self, order: Any) -> None:
        prev = self._last_order_status.get(order.ref)
        if prev == order.status:
            return
        self._last_order_status[order.ref] = order.status
        ord_data = getattr(order, "data", None)
        symbol = str(
            getattr(ord_data, "_name", None) or getattr(order, "symbol", None) or "UNKNOWN"
        )
        if order.status in (bt.Order.Submitted, bt.Order.Accepted):
            return
        if order.status in (bt.Order.Partial, bt.Order.Completed):
            self.completed_orders += 1
            self._pos_backoff_until.pop(symbol, None)
            self.get_net_position(symbol)
            self.log(f"order {order.ref} {order.getstatusname()} {symbol}")
        elif order.status == bt.Order.Rejected:
            self._refusal_backoff_until[symbol] = time.monotonic() + float(
                self.p.reject_backoff_seconds
            )
        if not order.alive():
            self.pending_orders.pop(order.ref, None)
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

    def _spot_net_position(self) -> float:
        sec_brokers = getattr(self.broker, "secondary_brokers", {}) or {}
        spot_brk = sec_brokers.get(self.p.spot_route)
        if spot_brk is None:
            return 0.0
        return self.get_net_position(
            self.p.spot_feed_name,
            target_broker=spot_brk,
            cache_key=f"{self.p.spot_route}:{self.p.symbol}",
        )

    def _refresh_funding_rate(self) -> float:
        now_m = time.monotonic()
        if (now_m - self._last_funding_poll_mono) < float(self.p.funding_poll_seconds):
            return self.latest_funding_rate
        self._last_funding_poll_mono = now_m
        store = getattr(self.broker, "store", None)
        sess = getattr(store, "session", None)
        if sess is not None and hasattr(sess, "get_account_summary"):
            with contextlib.suppress(Exception):
                acct = sess.get_account_summary("BINANCE___SWAP")
                raw = acct.venue_extensions.get("funding_rates_json")
                if raw:
                    doc = json.loads(str(raw))
                    if isinstance(doc, dict) and self.p.symbol in doc:
                        self.latest_funding_rate = float(doc[self.p.symbol])
        return self.latest_funding_rate

    def _can_submit(self, key: str, *, bypass_cooldown: bool = False) -> bool:
        if bypass_cooldown:
            return True
        now_m = time.monotonic()
        if now_m < self._refusal_backoff_until.get(key, 0.0):
            return False
        cooldown = float(self.p.order_cooldown_seconds or 0.0)
        return not (cooldown > 0 and (now_m - self._last_submit_at.get(key, 0.0)) < cooldown)

    def _submit_perp_order(
        self,
        side: str,
        qty: float,
        tag: str,
        *,
        close_only: bool = False,
        bypass_cooldown: bool = False,
    ) -> Any:
        if (
            not self.p.enable_trading
            or qty <= 0
            or not self._can_submit(self.p.symbol, bypass_cooldown=bypass_cooldown)
        ):
            return None
        now_m = time.monotonic()
        try:
            fn = self.buy if side.lower() == "buy" else self.sell
            order = fn(
                data=self.perp_data,
                size=round(float(qty), 4),
                exectype=bt.Order.Market,
                offset="close" if close_only else "open",
                reduce_only=close_only,
                signal_tag=tag,
            )
        except Exception as exc:
            self.log(f"{tag}: PERP {side.upper()} failed ({exc})")
            self._refusal_backoff_until[self.p.symbol] = now_m + float(
                self.p.reject_backoff_seconds
            )
            return None

        if not is_order_accepted_or_filled(order):
            self._refusal_backoff_until[self.p.symbol] = now_m + float(
                self.p.reject_backoff_seconds
            )
            return None

        self._last_submit_at[self.p.symbol] = now_m
        self.signal_count += 1
        self._rollback.register_order(
            order, key=self.p.symbol, broker=self.broker, submitted_at=now_m
        )
        return order

    def _submit_spot_order(
        self,
        side: str,
        qty: float,
        tag: str,
        *,
        close_only: bool = False,
        bypass_cooldown: bool = False,
    ) -> Any:
        sec_brokers = getattr(self.broker, "secondary_brokers", {}) or {}
        spot_brk = sec_brokers.get(self.p.spot_route)
        key = f"{self.p.spot_route}:{self.p.spot_feed_name}"
        if (
            spot_brk is None
            or not self.p.enable_trading
            or qty <= 0
            or not self._can_submit(key, bypass_cooldown=bypass_cooldown)
        ):
            return None
        now_m = time.monotonic()
        try:
            fn = spot_brk.buy if side.lower() == "buy" else spot_brk.sell
            rec = fn(
                owner=self,
                data=self.spot_data,
                size=round(float(qty), 4),
                exectype=bt.Order.Market,
                offset="close" if close_only else "open",
                reduce_only=close_only,
                signal_tag=tag,
            )
        except Exception as exc:
            self.log(f"{tag}: SPOT {side.upper()} failed ({exc})")
            self._refusal_backoff_until[key] = now_m + float(self.p.reject_backoff_seconds)
            return None

        if not is_order_accepted_or_filled(rec):
            self._refusal_backoff_until[key] = now_m + float(self.p.reject_backoff_seconds)
            return None

        self._last_submit_at[key] = now_m
        self.signal_count += 1
        self._rollback.register_order(
            rec, key=self.p.spot_feed_name, broker=spot_brk, submitted_at=now_m
        )
        self.log(f"submit_spot {side.upper()} {self.p.spot_feed_name} size={qty} tag={tag}")
        return rec

    def _unwind_cash_and_carry(self, reason: str, *, bypass_cooldown: bool = False) -> None:
        perp_pos = self.get_net_position(self.p.symbol)
        spot_pos = self._spot_net_position()
        if abs(perp_pos) > 1e-6:
            self._submit_perp_order(
                "buy" if perp_pos < 0 else "sell",
                round(abs(perp_pos), 4),
                f"funding_spot_perp_close_perp_{reason}",
                close_only=True,
                bypass_cooldown=bypass_cooldown,
            )
        if spot_pos > 1e-6:
            self._submit_spot_order(
                "sell",
                round(spot_pos, 4),
                f"funding_spot_perp_close_spot_{reason}",
                close_only=True,
                bypass_cooldown=bypass_cooldown,
            )
        self.carry_active = False

    def notify_tick(self, tick: Any) -> None:
        sym = str(getattr(tick, "symbol", "") or "")
        px = float(getattr(tick, "price", 0.0) or 0.0)
        if sym and px > 0:
            self.latest_tick_prices[sym] = px
        if not self.is_live_ready():
            return
        self._evaluate_funding_carry()

    def next(self) -> None:
        if not self.is_live_ready() or len(self.perp_data) < int(self.p.min_warmup_bars):
            return
        self._evaluate_funding_carry()

    def _evaluate_funding_carry(self) -> None:
        if (
            self._rollback.has_pending_rollback()
            or self.has_pending_for(self.p.symbol)
            or self.has_pending_for(self.p.spot_feed_name)
        ):
            return
        bid_perp, ask_perp, mid_perp = self.get_bbo(self.perp_data)
        bid_spot, ask_spot, mid_spot = self.get_bbo(self.spot_data)
        if mid_perp <= 0 or mid_spot <= 0:
            return

        funding_rate = self._refresh_funding_rate()
        funding_bps = funding_rate * 10000.0
        entry_basis_bps = ((bid_perp - ask_spot) / mid_spot) * 10000.0
        exit_basis_bps = ((ask_perp - bid_spot) / mid_spot) * 10000.0
        carry_bps = funding_bps + float(self.p.basis_weight) * entry_basis_bps

        perp_pos = self.get_net_position(self.p.symbol)
        spot_pos = self._spot_net_position()
        target_qty = round(float(self.p.btc_qty), 4)

        # Single-leg delta repair (Spot Long + Perp Short must sum near 0)
        if abs(spot_pos + perp_pos) > (0.5 * target_qty):
            if (spot_pos > 1e-6) != (perp_pos < -1e-6):
                self._unwind_cash_and_carry("leg_repair")
                return

        if spot_pos > 1e-6 or perp_pos < -1e-6:
            self.carry_active = True
            funding_flipped = funding_rate <= float(self.p.exit_funding_rate)
            carry_collapsed = (funding_bps + float(self.p.basis_weight) * exit_basis_bps) <= float(
                self.p.exit_carry_bps
            )
            basis_stop = (exit_basis_bps - self.entry_basis_bps) >= float(
                self.p.max_adverse_basis_bps
            )
            if funding_flipped or carry_collapsed or basis_stop:
                reason = (
                    "funding_flip"
                    if funding_flipped
                    else ("carry_collapse" if carry_collapsed else "basis_stop")
                )
                self._unwind_cash_and_carry(reason)
            return

        if (
            funding_rate >= float(self.p.entry_funding_rate)
            and carry_bps >= float(self.p.entry_carry_bps)
        ):
            o_spot = self._submit_spot_order(
                "buy", target_qty, "funding_spot_perp_open_spot_long"
            )
            if o_spot is not None:
                o_perp = self._submit_perp_order(
                    "sell", target_qty, "funding_spot_perp_open_perp_short"
                )
                if o_perp is None:
                    spot_brk = (getattr(self.broker, "secondary_brokers", {}) or {}).get(
                        self.p.spot_route
                    )
                    self._rollback.rollback_leg1(
                        o_spot,
                        leg_key=self.p.spot_feed_name,
                        requested_qty=target_qty,
                        broker=spot_brk,
                        submit_close_fn=lambda q: self._submit_spot_order(
                            "sell",
                            round(q, 4),
                            "funding_spot_perp_rollback_spot",
                            close_only=True,
                            bypass_cooldown=True,
                        ),
                    )
                else:
                    self.carry_active = True
                    self.entry_basis_bps = entry_basis_bps
