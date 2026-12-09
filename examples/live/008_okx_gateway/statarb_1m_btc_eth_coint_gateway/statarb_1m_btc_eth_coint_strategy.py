"""1-Minute Medium/Low-Frequency Statistical Arbitrage Strategy: BTC-USDT vs ETH-USDT Cointegration.

Directly subclasses ``bt.Strategy`` (self-contained, no custom strategy base class).
Timeframe: 1m (``timeframe: minutes, compression: 1``) on ``OKX___SWAP`` (``environment: demo``).
- Estimates rolling OLS log-price hedge ratio ``ln(P_BTC) = alpha + beta * ln(P_ETH) + eps``
  over ``ols_window`` (60) 1-minute bars;
- Sizes beta-neutral USDT notional legs (``1`` BTC contract = ``0.01 BTC``, ``1`` ETH contract = ``0.1 ETH``);
- Enters Short BTC / Long ETH when ``z_score >= +entry_z`` (+2.10), Long BTC / Short ETH when
  ``z_score <= -entry_z`` (-2.10), and flattens both legs when ``abs(z_score) <= exit_z`` (0.35)
  or ``abs(z_score) >= stop_z`` (3.80), gated by ``min_bars_between_trades`` for low turnover.
"""

from __future__ import annotations

import contextlib
import math
import time
from typing import Any

import backtrader as bt


class StatArbBtcEthCointStrategy(bt.Strategy):
    """1m BTC-USDT / ETH-USDT rolling OLS log-spread statistical arbitrage strategy."""

    params = (
        ("symbol_a", "BTC-USDT"),
        ("symbol_b", "ETH-USDT"),
        ("btc_contracts", 1),
        ("btc_contract_mult", 0.01),
        ("eth_contract_mult", 0.1),
        ("max_eth_contracts", 6),
        ("ols_window", 60),
        ("entry_z", 2.10),
        ("exit_z", 0.35),
        ("stop_z", 3.80),
        ("min_bars_between_trades", 3),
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
        self.data_status: dict[str, str] = {}
        self.signal_count: int = 0
        self.completed_orders: int = 0
        self._last_order_status: dict[int, int] = {}
        self._refusal_backoff_until: dict[str, float] = {}
        self._pos_backoff_until: dict[str, float] = {}
        self._last_submit_at: dict[str, float] = {}

        self.btc = self.resolve_data(self.p.symbol_a)
        self.eth = self.resolve_data(self.p.symbol_b)
        self.bars_seen: int = 0
        self.last_trade_bar: int = -999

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

    def rebalance_to_target(
        self,
        symbol: str,
        target_size: int,
        *,
        signal_tag: str,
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

    def _compute_ols_zscore(self) -> tuple[float, float, float, float] | None:
        win = int(self.p.ols_window)
        if len(self.btc) < win or len(self.eth) < win:
            return None
        xs: list[float] = []
        ys: list[float] = []
        for ago in range(-win + 1, 1):
            pa = float(self.btc.close[ago])
            pb = float(self.eth.close[ago])
            if not (math.isfinite(pa) and math.isfinite(pb) and pa > 0 and pb > 0):
                return None
            ys.append(math.log(pa))
            xs.append(math.log(pb))

        mean_x = sum(xs) / float(win)
        mean_y = sum(ys) / float(win)
        var_x = sum((x - mean_x) ** 2 for x in xs)
        if var_x <= 1e-12:
            beta = 1.0
        else:
            cov_xy = sum((x - mean_x) * (y - mean_y) for x, y in zip(xs, ys))
            beta = max(0.35, min(2.50, cov_xy / var_x))
        alpha = mean_y - beta * mean_x
        residuals = [y - (alpha + beta * x) for x, y in zip(xs, ys)]
        res_var = sum(r * r for r in residuals) / float(max(1, win - 1))
        res_std = max(math.sqrt(max(0.0, res_var)), 0.0004)
        z_score = residuals[-1] / res_std
        return float(self.btc.close[0]), float(self.eth.close[0]), beta, z_score

    def next(self) -> None:
        if not self.is_live_ready():
            return
        self.bars_seen += 1
        stats = self._compute_ols_zscore()
        if stats is None:
            return
        px_btc, px_eth, beta, z_score = stats
        if not math.isfinite(z_score):
            return

        pos_btc = self.get_net_position(self.p.symbol_a)
        pos_eth = self.get_net_position(self.p.symbol_b)
        has_pair = abs(pos_btc) > 0 or abs(pos_eth) > 0

        if has_pair:
            is_short_spread = pos_btc < 0 or pos_eth > 0
            converged = (
                (is_short_spread and z_score <= float(self.p.exit_z))
                or ((not is_short_spread) and z_score >= -float(self.p.exit_z))
            )
            stopped = abs(z_score) >= float(self.p.stop_z)
            if converged or stopped:
                tag = "statarb_converged" if converged else "statarb_stop"
                self.rebalance_to_target(
                    self.p.symbol_a, 0, signal_tag=f"{tag}_btc", price_tick=0.1
                )
                self.rebalance_to_target(
                    self.p.symbol_b, 0, signal_tag=f"{tag}_eth", price_tick=0.01
                )
                self.last_trade_bar = self.bars_seen
            return

        if (self.bars_seen - self.last_trade_bar) < int(self.p.min_bars_between_trades):
            return

        btc_qty = int(self.p.btc_contracts)
        btc_notional = btc_qty * float(self.p.btc_contract_mult) * px_btc
        eth_unit_notional = float(self.p.eth_contract_mult) * px_eth
        raw_eth_contracts = round((beta * btc_notional) / max(1.0, eth_unit_notional))
        eth_qty = max(1, min(int(self.p.max_eth_contracts), int(raw_eth_contracts)))

        if z_score >= float(self.p.entry_z):
            self.rebalance_to_target(
                self.p.symbol_a, -btc_qty, signal_tag="statarb_short_btc", price_tick=0.1
            )
            self.rebalance_to_target(
                self.p.symbol_b, eth_qty, signal_tag="statarb_long_eth", price_tick=0.01
            )
            self.last_trade_bar = self.bars_seen
        elif z_score <= -float(self.p.entry_z):
            self.rebalance_to_target(
                self.p.symbol_a, btc_qty, signal_tag="statarb_long_btc", price_tick=0.1
            )
            self.rebalance_to_target(
                self.p.symbol_b, -eth_qty, signal_tag="statarb_short_eth", price_tick=0.01
            )
            self.last_trade_bar = self.bars_seen
