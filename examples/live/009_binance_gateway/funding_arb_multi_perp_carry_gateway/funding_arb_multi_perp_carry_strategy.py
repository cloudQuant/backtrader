"""Multi-Symbol Perpetual-vs-Perpetual Cross-Sectional Funding Rate Arbitrage (BINANCE___SWAP).

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Trades ``BTC-USDT``, ``ETH-USDT``, and ``SOL-USDT`` USD-M perpetuals on 1-minute bars:
- Reads live perpetual funding rates across all 3 symbols from `BINANCE___SWAP`
  `AccountSummary.venue_extensions["funding_rates_json"]`;
- Applies a short-term momentum squeeze penalty so extreme parabolic breakouts are not shorted;
- Ranks symbols cross-sectionally and opens a dollar-neutral pair (`leg_notional_usdt` per leg):
  **Short** the highest-funding perpetual (collects high funding) and **Long** the lowest-funding
  perpetual (pays lowest or collects negative funding) when spread >= `entry_diff_bps`;
- Flattens or rotates legs when funding spread compresses (`<= exit_diff_bps`), leadership
  inverts, or pair relative return breaches `stop_loss_bps`.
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


def _quantize_lot(qty: float, lot_step: float) -> float:
    if lot_step <= 0:
        return round(qty, 4)
    steps = math.floor(qty / lot_step + 1e-9)
    return round(max(lot_step, steps * lot_step), 4)


class FundingArbMultiPerpCarryStrategy(bt.Strategy):
    """Cross-sectional multi-perpetual funding-rate carry arbitrage across BTC, ETH, and SOL."""

    params = (
        ("symbols", ("BTC-USDT", "ETH-USDT", "SOL-USDT")),
        ("leg_notional_usdt", 1000.0),
        ("entry_diff_bps", 1.2),
        ("exit_diff_bps", 0.3),
        ("momentum_lookback", 10),
        ("momentum_penalty_weight", 0.02),
        ("stop_loss_bps", 95.0),
        ("min_warmup_bars", 12),
        ("funding_poll_seconds", 2.0),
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
        self.signal_count: int = 0
        self.completed_orders: int = 0
        self._last_order_status: dict[int, int] = {}
        self._refusal_backoff_until: dict[str, float] = {}
        self._pos_backoff_until: dict[str, float] = {}
        self._last_submit_at: dict[str, float] = {}
        self._rollback = TwoLegRollbackCoordinator(self)

        self.lot_steps: dict[str, float] = {
            "BTC-USDT": 0.001,
            "ETH-USDT": 0.001,
            "SOL-USDT": 0.1,
        }
        self.funding_rates: dict[str, float] = {s: 0.0 for s in self.p.symbols}
        self._last_funding_poll_mono: float = 0.0
        self.short_symbol: str | None = None
        self.long_symbol: str | None = None
        self.entry_prices: dict[str, float] = {}

    def log(self, message: str) -> None:
        if self.p.print_log:
            print(f"[{self.__class__.__name__}] {message}", flush=True)

    def start(self) -> None:
        take_over = getattr(self.broker, "take_over_restored_orders", None)
        if callable(take_over):
            for rec in take_over(self):
                sym = str(getattr(rec, "symbol", "") or "")
                self._rollback.register_order(
                    rec,
                    key=sym or f"restored:{rec.ref}",
                    broker=getattr(rec, "broker", None) or self.broker,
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
            self._rollback.on_notify_order(order)
            self.pending_orders.pop(order.ref, None)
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

    def resolve_data(self, symbol: str) -> Any:
        with contextlib.suppress(Exception):
            found = self.getdatabyname(symbol)
            if found is not None:
                return found
        for d in self.datas:
            if getattr(d, "_name", None) == symbol or getattr(d, "symbol_code", None) == symbol:
                return d
        return self.datas[0]

    def has_any_pending(self) -> bool:
        if self._rollback.has_pending_rollback():
            return True
        for sym, refs in list(self.pending_by_symbol.items()):
            alive = {r for r in refs if r in self.pending_orders and self.pending_orders[r].alive()}
            self.pending_by_symbol[sym] = alive
            if alive:
                return True
        return False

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

    def _refresh_funding_rates(self) -> dict[str, float]:
        now_m = time.monotonic()
        if (now_m - self._last_funding_poll_mono) < float(self.p.funding_poll_seconds):
            return self.funding_rates
        self._last_funding_poll_mono = now_m
        store = getattr(self.broker, "store", None)
        sess = getattr(store, "session", None)
        if sess is not None and hasattr(sess, "get_account_summary"):
            with contextlib.suppress(Exception):
                acct = sess.get_account_summary("BINANCE___SWAP")
                raw = acct.venue_extensions.get("funding_rates_json")
                if raw:
                    doc = json.loads(str(raw))
                    if isinstance(doc, dict):
                        for s in self.p.symbols:
                            if s in doc and doc[s] is not None:
                                self.funding_rates[s] = float(doc[s])
        return self.funding_rates

    def _submit_market(
        self,
        symbol: str,
        side: str,
        qty: float,
        tag: str,
        *,
        close_only: bool = False,
        bypass_cooldown: bool = False,
    ) -> Any:
        now_m = time.monotonic()
        if not self.p.enable_trading or qty <= 0:
            return None
        if not bypass_cooldown and now_m < self._refusal_backoff_until.get(symbol, 0.0):
            return None
        cooldown = float(self.p.order_cooldown_seconds or 0.0)
        if (
            not bypass_cooldown
            and cooldown > 0
            and (now_m - self._last_submit_at.get(symbol, 0.0)) < cooldown
        ):
            return None
        data = self.resolve_data(symbol)
        try:
            fn = self.buy if side.lower() == "buy" else self.sell
            order = fn(
                data=data,
                size=round(qty, 4),
                exectype=bt.Order.Market,
                offset="close" if close_only else "open",
                reduce_only=close_only,
                signal_tag=tag,
            )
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
        except Exception as exc:
            self.log(f"{tag}: {side.upper()} {symbol} failed ({exc})")
            self._refusal_backoff_until[symbol] = now_m + float(self.p.reject_backoff_seconds)
            return None

    def _flatten_all(self, reason: str, *, bypass_cooldown: bool = False) -> None:
        for s in self.p.symbols:
            pos = self.get_net_position(s)
            if abs(pos) > 1e-6:
                self._submit_market(
                    s,
                    "sell" if pos > 0 else "buy",
                    round(abs(pos), 4),
                    f"multi_perp_carry_close_{s}_{reason}",
                    close_only=True,
                    bypass_cooldown=bypass_cooldown,
                )
        self.short_symbol = None
        self.long_symbol = None
        self.entry_prices.clear()

    def next(self) -> None:
        if not self.is_live_ready() or self.has_any_pending():
            return
        lb = max(2, int(self.p.momentum_lookback))
        min_bars = max(int(self.p.min_warmup_bars), lb + 1)
        prices: dict[str, float] = {}
        roc_bps: dict[str, float] = {}
        for s in self.p.symbols:
            d = self.resolve_data(s)
            if len(d) < min_bars:
                return
            cur_px = float(d.close[0])
            prev_px = float(d.close[-lb])
            if cur_px <= 0 or prev_px <= 0:
                return
            prices[s] = cur_px
            roc_bps[s] = ((cur_px - prev_px) / prev_px) * 10000.0

        rates = self._refresh_funding_rates()
        # Adjusted carry score in bps per 8h (penalize strong upward squeeze on short candidates)
        carry_scores_bps: dict[str, float] = {}
        for s in self.p.symbols:
            raw_bps = rates.get(s, 0.0) * 10000.0
            carry_scores_bps[s] = raw_bps - float(self.p.momentum_penalty_weight) * roc_bps[s]

        ranked = sorted(self.p.symbols, key=lambda s: carry_scores_bps[s], reverse=True)
        top_short = ranked[0]
        top_long = ranked[-1]
        spread_bps = carry_scores_bps[top_short] - carry_scores_bps[top_long]

        open_positions = {s: self.get_net_position(s) for s in self.p.symbols}
        active_syms = [s for s, q in open_positions.items() if abs(q) > 1e-6]

        if active_syms:
            if len(active_syms) != 2:
                self._flatten_all("leg_mismatch_repair")
                return
            cur_short = next((s for s in active_syms if open_positions[s] < 0), None)
            cur_long = next((s for s in active_syms if open_positions[s] > 0), None)
            if cur_short is None or cur_long is None:
                self._flatten_all("same_side_repair")
                return
            cur_diff_bps = carry_scores_bps[cur_short] - carry_scores_bps[cur_long]
            pnl_bps = 0.0
            if cur_short in self.entry_prices and cur_long in self.entry_prices:
                short_ret = (self.entry_prices[cur_short] - prices[cur_short]) / self.entry_prices[cur_short]
                long_ret = (prices[cur_long] - self.entry_prices[cur_long]) / self.entry_prices[cur_long]
                pnl_bps = 0.5 * (short_ret + long_ret) * 10000.0

            if cur_diff_bps <= float(self.p.exit_diff_bps):
                self._flatten_all("carry_compressed")
            elif pnl_bps <= -float(self.p.stop_loss_bps):
                self._flatten_all("pair_stop_loss")
            return

        if spread_bps >= float(self.p.entry_diff_bps) and top_short != top_long:
            notional = float(self.p.leg_notional_usdt)
            short_qty = _quantize_lot(notional / prices[top_short], self.lot_steps.get(top_short, 0.001))
            long_qty = _quantize_lot(notional / prices[top_long], self.lot_steps.get(top_long, 0.001))
            o_short = self._submit_market(
                top_short, "sell", short_qty, f"multi_perp_carry_short_{top_short}"
            )
            if o_short is not None:
                o_long = self._submit_market(
                    top_long, "buy", long_qty, f"multi_perp_carry_long_{top_long}"
                )
                if o_long is None:
                    self._rollback.rollback_leg1(
                        o_short,
                        leg_key=top_short,
                        requested_qty=short_qty,
                        broker=self.broker,
                        submit_close_fn=lambda q, _s=top_short: self._submit_market(
                            _s,
                            "buy",
                            round(q, 4),
                            f"multi_perp_carry_rollback_{_s}",
                            close_only=True,
                            bypass_cooldown=True,
                        ),
                    )
                else:
                    self.short_symbol = top_short
                    self.long_symbol = top_long
                    self.entry_prices = {
                        top_short: prices[top_short],
                        top_long: prices[top_long],
                    }
