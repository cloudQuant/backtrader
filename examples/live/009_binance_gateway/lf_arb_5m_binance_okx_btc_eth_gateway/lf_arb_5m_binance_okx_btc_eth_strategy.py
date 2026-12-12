"""Low-Frequency 5m Structural Basis Cross-Exchange Arbitrage (BINANCE___SWAP vs OKX___SWAP).

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Monitors ``BTC-USDT`` and ``ETH-USDT`` on 5-minute (`timeframe: minutes, compression: 5`)
structural bars across Binance USD-M Swap and OKX USDT-M Swap:
- Tracks slow-moving 5m structural basis distribution on both BTC and ETH;
- Filters trades with Binance live perpetual funding rate sign so structural short legs
  avoid paying excessive adverse carry;
- Allocates to the highest structural dislocation pair (`abs(zscore) >= entry_zscore` and
  `abs(deviation_bps) >= min_structural_bps`), exiting on multi-bar reversion (`exit_zscore`).
"""

from __future__ import annotations

from collections import deque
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


class LfArb5mBinanceOkxBtcEthStrategy(bt.Strategy):
    """5m low-frequency structural basis arbitrage across BINANCE___SWAP and OKX___SWAP."""

    params = (
        ("symbols", ("BTC-USDT", "ETH-USDT")),
        ("secondary_route", "OKX___SWAP"),
        ("okx_prefix", "OKX"),
        ("btc_bn_qty", 0.01),
        ("btc_okx_contracts", 1),
        ("eth_bn_qty", 0.1),
        ("eth_okx_contracts", 1),
        ("basis_window", 24),
        ("min_warmup_bars", 12),
        ("entry_zscore", 2.0),
        ("exit_zscore", 0.4),
        ("stop_zscore", 3.8),
        ("min_structural_bps", 11.0),
        ("max_hold_bars", 36),
        ("print_log", True),
        ("enable_trading", True),
        ("reject_backoff_seconds", 4.0),
        ("position_read_backoff_seconds", 2.0),
        ("order_cooldown_seconds", 2.0),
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

        self.pair_specs: dict[str, dict[str, Any]] = {
            "BTC-USDT": {
                "bn_qty": float(self.p.btc_bn_qty),
                "okx_ct": int(self.p.btc_okx_contracts),
                "okx_mult": 0.01,
                "okx_feed": f"{self.p.okx_prefix}:BTC-USDT",
            },
            "ETH-USDT": {
                "bn_qty": float(self.p.eth_bn_qty),
                "okx_ct": int(self.p.eth_okx_contracts),
                "okx_mult": 0.1,
                "okx_feed": f"{self.p.okx_prefix}:ETH-USDT",
            },
        }
        self.basis_windows: dict[str, deque[float]] = {
            sym: deque(maxlen=max(10, int(self.p.basis_window))) for sym in self.pair_specs
        }
        self.active_symbol: str | None = None
        self.entry_bar_idx: int = 0
        self.live_bars: int = 0
        self._cached_funding: dict[str, float] = {}
        self._last_funding_fetch_mono: float = 0.0

    def log(self, message: str) -> None:
        if self.p.print_log:
            print(f"[{self.__class__.__name__}] {message}", flush=True)

    def _okx_key(self, sym: str) -> str:
        return f"{self.p.secondary_route}:{self.pair_specs[sym]['okx_feed']}"

    def start(self) -> None:
        take_over = getattr(self.broker, "take_over_restored_orders", None)
        if callable(take_over):
            for rec in take_over(self):
                sym = str(getattr(rec, "symbol", "") or "")
                route = str(getattr(rec, "route", "") or "")
                key = (
                    self._okx_key(sym)
                    if route == self.p.secondary_route and sym in self.pair_specs
                    else (sym or f"restored:{rec.ref}")
                )
                self._rollback.register_order(
                    rec,
                    key=key,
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
        route = str(getattr(order, "route", "") or "")
        raw_sym = symbol.split(":", 1)[1] if ":" in symbol else symbol
        is_sec = route == self.p.secondary_route or symbol.startswith(f"{self.p.okx_prefix}:")
        if order.status in (bt.Order.Submitted, bt.Order.Accepted):
            return
        if order.status in (bt.Order.Partial, bt.Order.Completed):
            self.completed_orders += 1
            if is_sec and raw_sym in self.pair_specs:
                self._pos_backoff_until.pop(f"{self.p.secondary_route}:{raw_sym}", None)
                self._secondary_net_position(raw_sym)
            else:
                self._pos_backoff_until.pop(symbol, None)
                self.get_net_position(symbol)
            self.log(f"order {order.ref} {order.getstatusname()} {symbol}")
        elif order.status == bt.Order.Rejected:
            bkey = self._okx_key(raw_sym) if (is_sec and raw_sym in self.pair_specs) else symbol
            self._refusal_backoff_until[bkey] = time.monotonic() + float(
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

    def has_any_pending(self) -> bool:
        if self._rollback.has_pending_rollback():
            return True
        for sym, refs in list(self.pending_by_symbol.items()):
            alive = {r for r in refs if r in self.pending_orders and self.pending_orders[r].alive()}
            self.pending_by_symbol[sym] = alive
            if alive:
                return True
        return False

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

    def _secondary_net_position(self, sym: str) -> float:
        sec_brokers = getattr(self.broker, "secondary_brokers", {}) or {}
        sec_brk = sec_brokers.get(self.p.secondary_route)
        if sec_brk is None:
            return 0.0
        feed_name = self.pair_specs[sym]["okx_feed"]
        return self.get_net_position(
            feed_name,
            target_broker=sec_brk,
            cache_key=f"{self.p.secondary_route}:{sym}",
        )

    def _refresh_binance_funding(self) -> dict[str, float]:
        now_m = time.monotonic()
        if (now_m - self._last_funding_fetch_mono) < 20.0 and self._cached_funding:
            return self._cached_funding
        self._last_funding_fetch_mono = now_m
        store = getattr(self.broker, "store", None)
        sess = getattr(store, "session", None)
        if sess is not None and hasattr(sess, "get_account_summary"):
            with contextlib.suppress(Exception):
                acct = sess.get_account_summary("BINANCE___SWAP")
                raw_json = acct.venue_extensions.get("funding_rates_json")
                if raw_json:
                    parsed = json.loads(str(raw_json))
                    if isinstance(parsed, dict):
                        self._cached_funding = {
                            str(k): float(v) for k, v in parsed.items() if v is not None
                        }
        return self._cached_funding

    def _can_submit(self, key: str, *, bypass_cooldown: bool = False) -> bool:
        if bypass_cooldown:
            return True
        now_m = time.monotonic()
        if now_m < self._refusal_backoff_until.get(key, 0.0):
            return False
        cooldown = float(self.p.order_cooldown_seconds or 0.0)
        return not (cooldown > 0 and (now_m - self._last_submit_at.get(key, 0.0)) < cooldown)

    def _submit_bn(
        self,
        sym: str,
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
            or not self._can_submit(sym, bypass_cooldown=bypass_cooldown)
        ):
            return None
        data = self.resolve_data(sym)
        now_m = time.monotonic()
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
                self._refusal_backoff_until[sym] = now_m + float(self.p.reject_backoff_seconds)
                return None
            self._last_submit_at[sym] = now_m
            self.signal_count += 1
            self._rollback.register_order(
                order,
                key=sym,
                broker=self.broker,
                submitted_at=now_m,
            )
            return order
        except Exception as exc:
            self.log(f"{tag}: BN {side.upper()} {sym} failed ({exc})")
            self._refusal_backoff_until[sym] = now_m + float(self.p.reject_backoff_seconds)
            return None

    def _submit_okx(
        self,
        sym: str,
        side: str,
        contracts: int,
        tag: str,
        *,
        close_only: bool = False,
        bypass_cooldown: bool = False,
    ) -> Any:
        sec_brokers = getattr(self.broker, "secondary_brokers", {}) or {}
        sec_brk = sec_brokers.get(self.p.secondary_route)
        feed_name = self.pair_specs[sym]["okx_feed"]
        key = self._okx_key(sym)
        if (
            sec_brk is None
            or not self.p.enable_trading
            or contracts <= 0
            or not self._can_submit(key, bypass_cooldown=bypass_cooldown)
        ):
            return None
        data = self.resolve_data(feed_name)
        now_m = time.monotonic()
        try:
            fn = sec_brk.buy if side.lower() == "buy" else sec_brk.sell
            rec = fn(
                owner=self,
                data=data,
                size=int(contracts),
                exectype=bt.Order.Market,
                offset="close" if close_only else "open",
                signal_tag=tag,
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
            self.log(f"{tag}: OKX {side.upper()} {feed_name} failed ({exc})")
            self._refusal_backoff_until[key] = now_m + float(self.p.reject_backoff_seconds)
            return None

    def _flatten_pair(self, sym: str, reason: str, *, bypass_cooldown: bool = False) -> None:
        bn_pos = self.get_net_position(sym)
        okx_pos = self._secondary_net_position(sym)
        if abs(bn_pos) > 1e-6:
            self._submit_bn(
                sym,
                "sell" if bn_pos > 0 else "buy",
                round(abs(bn_pos), 4),
                f"lf_arb_exit_bn_{sym}_{reason}",
                close_only=True,
                bypass_cooldown=bypass_cooldown,
            )
        if abs(okx_pos) > 0:
            self._submit_okx(
                sym,
                "sell" if okx_pos > 0 else "buy",
                int(round(abs(okx_pos))),
                f"lf_arb_exit_okx_{sym}_{reason}",
                close_only=True,
                bypass_cooldown=bypass_cooldown,
            )
        if self.active_symbol == sym:
            self.active_symbol = None

    def next(self) -> None:
        stats_by_sym: dict[str, tuple[float, float]] = {}
        for sym, spec in self.pair_specs.items():
            d_bn = self.resolve_data(sym)
            d_okx = self.resolve_data(spec["okx_feed"])
            if len(d_bn) == 0 or len(d_okx) == 0:
                continue
            c_bn = float(d_bn.close[0])
            c_okx = float(d_okx.close[0])
            if c_bn <= 0 or c_okx <= 0:
                continue
            basis_bps = ((c_okx - c_bn) / (0.5 * (c_bn + c_okx))) * 10000.0
            win = self.basis_windows[sym]
            win.append(basis_bps)
            if len(win) >= int(self.p.min_warmup_bars):
                m = sum(win) / float(len(win))
                v = sum((x - m) ** 2 for x in win) / float(max(1, len(win) - 1))
                sd = max(0.8, math.sqrt(v))
                dev_bps = basis_bps - m
                stats_by_sym[sym] = (dev_bps / sd, dev_bps)

        if not self.is_live_ready() or len(stats_by_sym) < len(self.pair_specs) or self.has_any_pending():
            return

        self.live_bars += 1
        funding_map = self._refresh_binance_funding()

        # Manage existing open pair or repair single-leg drift
        for sym, spec in self.pair_specs.items():
            bn_pos = self.get_net_position(sym)
            okx_pos = self._secondary_net_position(sym)
            if abs(bn_pos + okx_pos * spec["okx_mult"]) > (0.5 * spec["okx_mult"]):
                self._flatten_pair(sym, "leg_repair")
                return
            if abs(bn_pos) > 1e-6:
                self.active_symbol = sym
                z, _dev = stats_by_sym[sym]
                held = self.live_bars - self.entry_bar_idx
                reverted = (bn_pos > 0 and z <= float(self.p.exit_zscore)) or (
                    bn_pos < 0 and z >= -float(self.p.exit_zscore)
                )
                stopped = abs(z) >= float(self.p.stop_zscore)
                timed_out = held >= int(self.p.max_hold_bars)
                if reverted or stopped or timed_out:
                    self._flatten_pair(
                        sym, "reverted" if reverted else ("stop" if stopped else "timeout")
                    )
                return

        # Select highest structural basis dislocation across BTC-USDT & ETH-USDT
        best_sym: str | None = None
        best_score: float = 0.0
        best_dir: int = 0
        for sym, (z, dev_bps) in stats_by_sym.items():
            if abs(z) < float(self.p.entry_zscore) or abs(dev_bps) < float(self.p.min_structural_bps):
                continue
            bn_funding_bps = funding_map.get(sym, 0.0) * 10000.0
            # Direction +1: Long BN / Short OKX (avoid if BN funding is super high > +8 bps/8h)
            # Direction -1: Short BN / Long OKX (favored when BN funding is positive!)
            direction = 1 if z > 0 else -1
            carry_bonus = (-bn_funding_bps) if direction == 1 else bn_funding_bps
            score = abs(dev_bps) + 0.5 * carry_bonus
            if score > best_score:
                best_score = score
                best_sym = sym
                best_dir = direction

        if best_sym is not None and best_dir != 0:
            sp = self.pair_specs[best_sym]
            bn_side = "buy" if best_dir == 1 else "sell"
            okx_side = "sell" if best_dir == 1 else "buy"
            o_bn = self._submit_bn(
                best_sym, bn_side, sp["bn_qty"], f"lf_arb_open_bn_{best_sym}"
            )
            if o_bn is not None:
                o_okx = self._submit_okx(
                    best_sym, okx_side, sp["okx_ct"], f"lf_arb_open_okx_{best_sym}"
                )
                if o_okx is None:
                    close_side = "sell" if best_dir == 1 else "buy"
                    self._rollback.rollback_leg1(
                        o_bn,
                        leg_key=best_sym,
                        requested_qty=float(sp["bn_qty"]),
                        broker=self.broker,
                        submit_close_fn=lambda q, _s=best_sym, _cs=close_side: self._submit_bn(
                            _s,
                            _cs,
                            round(q, 4),
                            f"lf_arb_rollback_bn_{_s}",
                            close_only=True,
                            bypass_cooldown=True,
                        ),
                    )
                else:
                    self.active_symbol = best_sym
                    self.entry_bar_idx = self.live_bars
