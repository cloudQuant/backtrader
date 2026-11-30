"""PairSpreadStrategy: Two-symbol 5-second bar spread-arbitrage strategy.

Self-contained: this file holds the configurable futures strategy base and
``PairSpreadStrategy``, which ``run.py`` in this directory imports. The backtest example and
the live example of the same name carry identical copies of this file.
"""

from __future__ import annotations

import datetime as _dt
import math
import time
from collections import defaultdict, deque

import backtrader as bt


class _ScalarLine:
    """Simple scalar line implementation for placeholder data."""

    def __init__(self, value=0.0):
        """Initialize scalar line.

        Args:
            value: Initial value.
        """
        self.value = value

    def __getitem__(self, index):
        return self.value

    def __setitem__(self, index, value):
        self.value = value

    def datetime(self, index=0):
        """Get datetime value.

        Args:
            index: Line index (unused for scalar).

        Returns:
            Datetime value or epoch if conversion fails.
        """
        try:
            return bt.num2date(self.value)
        except Exception:
            return _dt.datetime.fromtimestamp(0.0)

    def date(self, index=0):
        """Get date value.

        Args:
            index: Line index (unused for scalar).

        Returns:
            Date portion of datetime.
        """
        return self.datetime(index).date()


class _PlaceholderParams:
    """Placeholder parameters for PlaceholderData."""

    def __init__(self):
        """Initialize with default session end time."""
        self.sessionend = _dt.time(23, 59, 59, 999990)


class PlaceholderData:
    """Placeholder data feed for testing without real data connection.

    This class provides a minimal data feed implementation that can be
    used for testing strategies in environments without real market data.
    """

    def __init__(self, symbol):
        """Initialize placeholder data feed.

        Args:
            symbol: Symbol name.
        """
        self._name = str(symbol)
        self.name = self._name
        self.symbol = self._name
        self._compensate = None
        self._len = 0
        self.p = _PlaceholderParams()
        self.datetime = _ScalarLine(0.0)
        self.close = _ScalarLine(0.0)

    def __len__(self):
        """Return data length."""
        return int(self._len)

    def __bool__(self):
        """Return True for truthiness check."""
        return True

    @staticmethod
    def date2num(value):
        """Convert datetime to backtrader numeric format."""
        return bt.date2num(value)

    @staticmethod
    def num2date(value):
        """Convert backtrader numeric format to datetime."""
        return bt.num2date(value)


BASE_FUTURES_STRATEGY_PARAMS = (
    ("printlog", True),
    ("enable_trading", True),
    ("stop_after_ticks", 0),
    ("open_offset", "open"),
    ("close_offset", "close_today"),
    ("force_entry_after_ticks", 0),
    ("force_exit_after_ticks", 0),
    ("cancel_pending_after_ticks", 0),
    # Iteration 62 live CTP (direct / Gateway) settings; the defaults keep the
    # backtest behaviour unchanged.  ``order_exectype="limit"`` sends marketable
    # limit orders priced ``slippage_ticks * price_tick`` through the last price
    # (D62-33); ``close_offset="auto"`` plans explicit close_today /
    # close_yesterday (SHFE/INE) or close orders from the broker's closable view
    # (D62-18/22/26) instead of a fixed offset.
    ("order_exectype", "market"),
    ("price_tick", 1.0),
    ("slippage_ticks", 2),
    ("reject_backoff_seconds", 3.0),
    ("position_read_backoff_seconds", 3.0),
)


class ConfigurableFuturesStrategyBase(bt.Strategy):
    """Base strategy class for configurable futures trading.

    This base class provides common functionality for futures trading
    strategies including order management, position tracking, and
    configurable trading parameters.
    """

    params = BASE_FUTURES_STRATEGY_PARAMS

    def __init__(self):
        """Initialize strategy state."""
        self.pending_refs = set()
        self.pending_orders = {}
        self.pending_order_submitted_ticks = {}
        self.position_cache = {}
        self.placeholder_data = {}
        self.signal_count = 0
        self.completed_roundtrips = 0
        self.data_status = {}
        self._last_order_status = {}

    def log(self, message):
        """Log message if printlog parameter is enabled.

        Args:
            message: Message to log.
        """
        if self.p.printlog:
            print(f"[{self.__class__.__name__}] {message}")

    def notify_data(self, data, status, *args, **kwargs):
        """Handle data feed status changes.

        Args:
            data: Data feed that changed status.
            status: New status value.
            *args: Additional positional arguments.
            **kwargs: Additional keyword arguments.
        """
        status_name = data._getstatusname(status)
        self.data_status[getattr(data, "_name", "")] = status_name
        self.log(f"data {getattr(data, '_name', '')} -> {status_name}")

    def _resolve_data(self, symbol):
        """Resolve data feed by symbol name.

        Args:
            symbol: Symbol name to resolve.

        Returns:
            Data feed for the symbol, or a PlaceholderData if not found.
        """
        symbol = str(symbol)
        resolved_data = None
        if getattr(self, "datas", None):
            try:
                resolved_data = self.getdatabyname(symbol)
            except Exception:
                resolved_data = None

            if resolved_data is None:
                for data in self.datas:
                    if getattr(data, "_name", None) == symbol:
                        resolved_data = data
                        break
                    if getattr(data, "_dataname", None) == symbol:
                        resolved_data = data
                        break

        if resolved_data is not None:
            try:
                if len(resolved_data) > 0:
                    return resolved_data
            except Exception:
                return resolved_data

        data = self.placeholder_data.get(symbol)
        if data is None:
            data = PlaceholderData(symbol)
            self.placeholder_data[symbol] = data
        return data

    def _position_read_backoff(self):
        """Per-symbol monotonic time until which failed position reads back off."""
        backoff = getattr(self, "_position_read_backoff_until", None)
        if backoff is None:
            backoff = self._position_read_backoff_until = {}
        return backoff

    def _refresh_position(self, symbol):
        """Refresh and cache position size for symbol.

        Args:
            symbol: Symbol name.

        Returns:
            Current position size.
        """
        symbol = str(symbol)
        data = self._resolve_data(symbol)
        try:
            # Gateway mode: several strategies share the account, so only this
            # strategy's own position (the Gateway's ledger of it) counts. The
            # account-scope broker.getposition() is not available here.
            position = self.get_strategy_position(data)
            size = float(getattr(position, "size", 0.0) or 0.0)
            self._unreadable_positions().discard(symbol)
            self._position_read_backoff().pop(symbol, None)
        except Exception:
            # Not readable right now. The cached value is kept only so that the
            # numeric comparisons keep working; the symbol is marked and no
            # order is sent for it until a read has succeeded again. An unknown
            # position is not a flat one. Back off before retrying so tick-driven
            # callbacks never stall behind synchronous Gateway RPCs (Iter 73.07).
            size = float(self.position_cache.get(symbol, 0.0))
            self._unreadable_positions().add(symbol)
            delay = float(getattr(self.p, "position_read_backoff_seconds", 3.0) or 0.0)
            if delay > 0:
                self._position_read_backoff()[symbol] = time.monotonic() + delay
        self.position_cache[symbol] = size
        return size

    def _unreadable_positions(self):
        """Symbols whose own position could not be read at the last attempt."""
        return self.__dict__.setdefault("_position_unreadable", set())

    def _position_size(self, symbol):
        """Get cached position size for symbol.

        Args:
            symbol: Symbol name.

        Returns:
            Cached position size.
        """
        symbol = str(symbol)
        if symbol not in self.position_cache:
            return self._refresh_position(symbol)
        if symbol in self._unreadable_positions():
            # A value kept from a failed read is not a position: retry once
            # backoff expires so a decision never rests on stale data without
            # stalling tick ingestion on every tick during a Gateway ledger gap.
            if time.monotonic() >= self._position_read_backoff().get(symbol, 0.0):
                return self._refresh_position(symbol)
        return float(self.position_cache[symbol])

    def start(self):
        """Take over orders restored by a direct-mode live broker (R-6/7).

        A direct ``BtApiBroker`` recovers this strategy directory's working
        venue orders and waiting orders at startup; they are tracked like
        orders submitted by this run.  Other brokers have no restored orders.
        """
        take_over = getattr(self.broker, "take_over_restored_orders", None)
        if not callable(take_over):
            return
        for order in take_over(self):
            self.pending_refs.add(order.ref)
            self.pending_orders[order.ref] = order
            self.pending_order_submitted_ticks[order.ref] = int(getattr(self, "_tick_count", 0))
            self.log(f"took over restored order {order.ref} offset={order.info.get('offset')}")

    def _refusal_backoff(self):
        """Per-instrument monotonic time until which new orders wait after a refusal."""
        backoff = getattr(self, "_refusal_backoff_until", None)
        if backoff is None:
            backoff = self._refusal_backoff_until = {}
        return backoff

    def _limit_price(self, data, side):
        """Marketable limit price: ``slippage_ticks`` ticks through the last price.

        The last price is the strategy's latest tick of the instrument when it
        tracks one, else the feed line: tick callbacks can run while a feed is
        loading its next line, whose values are not written yet (``close[0]``
        reads 0), so the last written line follows. Returns ``None`` when no
        valid last price is known.
        """
        last = None
        for value in self._last_price_candidates(data):
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value > 0:
                last = value
                break
        if last is None:
            return None
        tick = float(self.p.price_tick)
        offset = float(self.p.slippage_ticks) * tick
        price = last + offset if side == "buy" else last - offset
        if tick > 0:
            # Stay on the price grid: with a fractional tick (0.2, 0.005, ...) the
            # sum carries binary rounding dust that is not a valid order price.
            price = round(round(price / tick) * tick, 10)
        return price if price > 0 else None

    def _last_price_candidates(self, data):
        """Most recent first: tracked tick prices, then the feed lines."""
        symbol = str(getattr(data, "_name", None) or getattr(data, "_dataname", None) or "")
        latest = getattr(self, "latest_prices", None)
        if isinstance(latest, dict):
            yield latest.get(symbol)
        bars = getattr(self, "_tick_bars", None)
        if isinstance(bars, dict) and isinstance(bars.get(symbol), dict):
            yield bars[symbol].get("close")
        if symbol and symbol == str(getattr(self.p, "symbol", "") or ""):
            yield getattr(self, "latest_tick_price", None)
            prices = getattr(self, "prices", None)
            if prices:
                yield prices[-1]
        for ago in (0, -1):
            try:
                yield data.close[ago]
            except (IndexError, TypeError, ValueError):
                continue

    def _close_plan(self, data, side, quantity):
        """Explicit close offsets for ``close_offset="auto"`` (never a fixed close_today).

        Uses the broker's closable view of the side being closed: separate
        close_yesterday / close_today orders on SHFE/INE, ``close`` elsewhere.
        Returns an empty plan when the split or the closable quantity is unknown.
        """
        reader = getattr(self.broker, "get_closable", None)
        if not callable(reader):
            return [("close", quantity)]
        try:
            view = reader(data, "short" if side == "buy" else "long")
        except RuntimeError as exc:
            # Not answerable now (Gateway restarting, ledger not ready): no close.
            self.log(f"closable view unavailable ({exc}): no close planned")
            return []
        if view.get("venue") in ("SHFE", "INE"):
            today, yesterday = view.get("closable_today"), view.get("closable_yesterday")
            if today is None or yesterday is None:
                return []
            plan = []
            if yesterday:
                plan.append(("close_yesterday", min(int(yesterday), quantity)))
            rest = quantity - sum(qty for _, qty in plan)
            if rest > 0 and today:
                plan.append(("close_today", min(int(today), rest)))
            return plan
        closable = int(view.get("closable") or 0)
        return [("close", min(closable, quantity))] if closable else []

    def _submit_market(self, side, symbol, size, offset, signal_tag):
        """Submit an order for a signal (market by default, see ``order_exectype``).

        Args:
            side: Order side ('buy' or 'sell').
            symbol: Symbol name.
            size: Order size.
            offset: Order offset ('open', 'close', 'close_today', 'close_yesterday'
                or 'auto' to plan explicit close offsets).
            signal_tag: Signal identifier tag.

        Returns:
            The last submitted order instance, or None.
        """
        requested = abs(float(size or 0.0))
        if not requested.is_integer():
            self.log(f"non-integral futures quantity refused for {signal_tag}: {requested}")
            return None
        quantity = int(requested)
        if quantity <= 0:
            return None
        if str(symbol) in self._unreadable_positions():
            # The decision behind this order used a position that could not be
            # read. Retry only once backoff expires so tick callbacks never stall
            # behind synchronous Gateway RPCs; fail closed until a read succeeds.
            if time.monotonic() >= self._position_read_backoff().get(str(symbol), 0.0):
                self._refresh_position(str(symbol))
                self.log(f"{signal_tag}: own position of {symbol} was not readable, no order on stale data")
            return None
        backoff = self._refusal_backoff().get(str(symbol), 0.0) - time.monotonic()
        if backoff > 0:
            self.log(f"refusal backoff for {symbol}: {signal_tag} skipped ({backoff:.1f}s left)")
            return None

        if not self.p.enable_trading:
            self.log(
                f"signal only {signal_tag}: {side.upper()} {symbol} size={quantity} offset={offset}"
            )
            return None

        data = self._resolve_data(symbol)
        if offset != "auto":
            return self._submit_one(side, symbol, data, quantity, offset, signal_tag)
        plan = self._close_plan(data, side, quantity)
        if not plan:
            self.log(f"no closable position for {signal_tag}: {side.upper()} {symbol}")
            return None
        order = None
        for close_offset, close_size in plan:
            order = self._submit_one(side, symbol, data, close_size, close_offset, signal_tag)
        return order

    def _submit_one(self, side, symbol, data, quantity, offset, signal_tag):
        if isinstance(data, PlaceholderData):
            # Gateway mode binds every order to the feed it was built on. Before
            # the feed has its first line there is nothing to bind to, and a
            # placeholder would only be refused (GATEWAY_STREAM_INSTRUMENT_SCOPE).
            self.log(f"{signal_tag}: {symbol} feed has no line yet, order not sent")
            return None
        kwargs = {"data": data, "size": quantity}
        if str(self.p.order_exectype).lower() == "limit":
            price = self._limit_price(data, side)
            if price is None:
                self.log(f"no valid price for {symbol}: {signal_tag} skipped")
                return None
            kwargs["exectype"] = bt.Order.Limit
            kwargs["price"] = price
        else:
            kwargs["exectype"] = bt.Order.Market
        extra_info = {"offset": offset, "signal_tag": signal_tag}
        broker_cls = type(self.broker)
        broker_module = str(broker_cls.__module__ or "").lower()
        broker_name = str(broker_cls.__name__ or "").lower()
        is_live_btapi_broker = (
            "btapibroker" in broker_module
            or "btapi_broker" in broker_module
            or "btapibroker" in broker_name
        )
        if is_live_btapi_broker:
            kwargs.update(extra_info)
        try:
            order = self.buy(**kwargs) if side == "buy" else self.sell(**kwargs)
        except RuntimeError as exc:
            # The Gateway-mode broker refuses, before anything is sent, an order
            # it cannot stand behind (feed not tradable, more than this strategy
            # can close, Gateway unreachable). Wait as after a rejection.
            self.log(f"{signal_tag}: {side.upper()} {symbol} refused before sending ({exc})")
            self._refusal_backoff()[str(symbol)] = time.monotonic() + float(
                self.p.reject_backoff_seconds or 0.0
            )
            return None
        if order is not None:
            if not is_live_btapi_broker:
                order.addinfo(**extra_info)
            self.pending_refs.add(order.ref)
            self.pending_orders[order.ref] = order
            self.pending_order_submitted_ticks[order.ref] = int(getattr(self, "_tick_count", 0))
            self.signal_count += 1
            self.log(
                f"submit {side.upper()} {symbol} size={quantity} offset={offset} ref={order.ref}"
            )
        return order

    def notify_order(self, order):
        """Handle order status updates.

        Args:
            order: Order instance.
        """
        symbol = (
            getattr(order.data, "_name", None) or getattr(order.data, "symbol", None) or "UNKNOWN"
        )
        status_name = order.getstatusname()
        previous_status = self._last_order_status.get(order.ref)
        if previous_status == order.status:
            return
        self._last_order_status[order.ref] = order.status

        if order.info.get("restored") and order.alive() and order.ref not in self.pending_refs:
            # A working or waiting order restored by a direct-mode broker after
            # start(): track it like the orders of this run (R-6/7).
            self.pending_refs.add(order.ref)
            self.pending_orders[order.ref] = order
            self.pending_order_submitted_ticks[order.ref] = int(getattr(self, "_tick_count", 0))
            self.log(f"took over restored order {order.ref} offset={order.info.get('offset')}")

        if order.status in (order.Submitted, order.Accepted):
            self.log(f"order {order.ref} {status_name} {symbol}")
            return

        if order.status in (order.Partial, order.Completed):
            self._refresh_position(symbol)
            self.log(
                f"order {order.ref} {status_name} {symbol} "
                f"price={float(order.executed.price or 0.0):.2f} "
                f"size={float(order.executed.size or 0.0):.0f}"
            )
        elif order.status in (order.Canceled, order.Margin, order.Rejected):
            error_msg = getattr(order.info, "error_msg", "")
            suffix = f" error={error_msg}" if error_msg else ""
            self.log(f"order {order.ref} {status_name} {symbol}{suffix}")
            if order.status == order.Rejected:
                # A refusal (e.g. stale or unqualified data) usually holds for
                # the next ticks too: pause new orders for this instrument.
                self._refusal_backoff()[str(symbol)] = time.monotonic() + float(
                    self.p.reject_backoff_seconds or 0.0
                )

        if not order.alive():
            self.pending_refs.discard(order.ref)
            self.pending_orders.pop(order.ref, None)
            self.pending_order_submitted_ticks.pop(order.ref, None)
            self._refresh_position(symbol)
            self.after_terminal_order(order)

    def after_terminal_order(self, order):
        """Hook called after a terminal order (filled/canceled/rejected).

        Args:
            order: Terminal order instance.
        """

    def forced_order_mode_enabled(self):
        """Check if forced order mode is enabled.

        Returns:
            True if force entry or force exit after tick limits are set.
        """
        return (
            int(self.p.force_entry_after_ticks or 0) > 0
            or int(self.p.force_exit_after_ticks or 0) > 0
        )

    def reconcile_pending_order_states(self):
        """Reconcile all pending order states by calling notify_order."""
        for order in list(self.pending_orders.values()):
            self.notify_order(order)

    def maybe_cancel_stale_orders(self):
        """Cancel stale orders that have exceeded tick threshold.

        Returns:
            True if any orders were canceled.
        """
        cancel_after_ticks = int(self.p.cancel_pending_after_ticks or 0)
        if cancel_after_ticks <= 0:
            return False

        current_tick = int(getattr(self, "_tick_count", 0))
        canceled_any = False
        for ref in list(self.pending_refs):
            order = self.pending_orders.get(ref)
            submitted_tick = self.pending_order_submitted_ticks.get(ref)
            if order is None or submitted_tick is None:
                continue
            if current_tick - int(submitted_tick) < cancel_after_ticks:
                continue
            self.log(
                f"cancel stale order ref={ref} after {current_tick - int(submitted_tick)} ticks"
            )
            self.cancel(order)
            canceled_any = True
        return canceled_any

    def maybe_stop_after_tick_limit(self):
        """Stop strategy if tick limit is reached and no pending orders.

        Returns:
            True if strategy was stopped.
        """
        limit = int(self.p.stop_after_ticks or 0)
        if limit > 0 and self._tick_count >= limit and not self.pending_refs:
            self.log(f"tick limit reached ({limit}), stopping")
            self.cerebro.runstop()
            return True
        return False

    def stop_if_roundtrips_complete(self, target_roundtrips):
        """Stop strategy if target roundtrips reached and no pending orders.

        Args:
            target_roundtrips: Target number of completed roundtrips.

        Returns:
            True if strategy was stopped.
        """
        target = int(target_roundtrips or 0)
        if target > 0 and self.completed_roundtrips >= target and not self.pending_refs:
            self.log(f"roundtrip target reached ({target}), stopping")
            self.cerebro.runstop()
            return True
        return False

    def get_summary(self):
        """Get strategy execution summary.

        Returns:
            Dictionary with strategy statistics.
        """
        return {
            "strategy": self.__class__.__name__,
            "tick_count": int(getattr(self, "_tick_count", 0)),
            "event_count": int(getattr(self, "_event_count", 0)),
            "signals": int(self.signal_count),
            "roundtrips": int(self.completed_roundtrips),
            "positions": {key: float(value) for key, value in sorted(self.position_cache.items())},
            "pending_refs": sorted(self.pending_refs),
        }


BAR_STRATEGY_PARAMS = BASE_FUTURES_STRATEGY_PARAMS + (
    ("bar_source", "datafeed"),
    ("bar_seconds", 5),
    ("stop_after_bars", 0),
    ("stop_after_open_position", False),
    ("force_entry_after_bars", 0),
    ("force_exit_after_bars", 0),
    ("max_bar_history", 64),
)


class FiveSecondBarStrategyBase(ConfigurableFuturesStrategyBase):
    """Base strategy for 5-second bar generation from tick data.

    This strategy aggregates tick data into fixed-interval bars and provides
    callbacks for bar completion events.
    """

    params = BAR_STRATEGY_PARAMS

    def __init__(self):
        """Initialize bar strategy state."""
        super().__init__()
        self.bar_history = defaultdict(lambda: deque(maxlen=max(int(self.p.max_bar_history), 8)))
        self.bar_counts = defaultdict(int)
        self.latest_bars = {}
        self._last_bar_keys = {}
        self._tick_bars = {}

    def _bar_source(self):
        """Get bar source setting.

        Returns:
            'datafeed' or 'broker' as lowercase string.
        """
        return str(self.p.bar_source or "datafeed").strip().lower()

    def _bar_key(self, timestamp):
        """Convert timestamp to bar key for deduplication.

        Args:
            timestamp: Timestamp value.

        Returns:
            Integer millisecond timestamp or original value.
        """
        try:
            return int(round(float(timestamp) * 1000.0))
        except (TypeError, ValueError):
            return timestamp

    def _record_completed_bar(self, symbol, timestamp, open_, high, low, close, volume):
        """Record a completed bar to history.

        Args:
            symbol: Symbol name.
            timestamp: Bar timestamp.
            open_: Open price.
            high: High price.
            low: Low price.
            close: Close price.
            volume: Volume.

        Returns:
            Bar dict if completed, None if duplicate.
        """
        symbol = str(symbol)
        key = self._bar_key(timestamp)
        if self._last_bar_keys.get(symbol) == key:
            return None

        bar = {
            "symbol": symbol,
            "timestamp": float(timestamp),
            "open": float(open_),
            "high": float(high),
            "low": float(low),
            "close": float(close),
            "volume": float(volume or 0.0),
        }
        values = (bar["timestamp"], bar["open"], bar["high"], bar["low"], bar["close"], bar["volume"])
        if (not all(math.isfinite(value) for value in values)
                or bar["volume"] < 0 or bar["low"] > min(bar["open"], bar["close"])
                or bar["high"] < max(bar["open"], bar["close"])):
            raise ValueError("invalid completed bar")
        self._last_bar_keys[symbol] = key
        self.latest_bars[symbol] = bar
        self.bar_history[symbol].append(bar)
        self.bar_counts[symbol] += 1
        return bar

    def _ingest_tick_as_bar(self, tick):
        """Ingest tick and aggregate into bar if interval complete.

        Args:
            tick: Tick object with symbol, price, volume, timestamp.

        Returns:
            Completed bar dict or None if interval not complete.
        """
        bar_seconds = max(int(self.p.bar_seconds or 5), 1)
        symbol = str(tick.symbol)
        tick_timestamp = float(getattr(tick, "timestamp", getattr(tick, "local_time", 0.0)) or 0.0)
        bucket_start = int(tick_timestamp // bar_seconds) * bar_seconds
        bucket_end = bucket_start + bar_seconds
        price = float(tick.price)
        volume = float(getattr(tick, "volume", 0.0) or 0.0)

        completed = None
        current = self._tick_bars.get(symbol)
        if current is not None and current["bucket_start"] != bucket_start:
            completed = self._record_completed_bar(
                symbol=symbol,
                timestamp=current["bucket_end"],
                open_=current["open"],
                high=current["high"],
                low=current["low"],
                close=current["close"],
                volume=current["volume"],
            )
            current = None

        if current is None:
            current = {
                "bucket_start": bucket_start,
                "bucket_end": bucket_end,
                "open": price,
                "high": price,
                "low": price,
                "close": price,
                "volume": volume,
            }
        else:
            current["high"] = max(current["high"], price)
            current["low"] = min(current["low"], price)
            current["close"] = price
            current["volume"] += volume
        self._tick_bars[symbol] = current
        return completed

    def notify_tick(self, tick):
        """Handle incoming tick notification.

        Args:
            tick: Tick object.
        """
        self.reconcile_pending_order_states()
        if self._bar_source() != "ticks":
            return
        completed_bar = self._ingest_tick_as_bar(tick)
        if completed_bar is not None:
            self.on_completed_bar(completed_bar)

    def notify_bar(self, bar):
        """Handle incoming bar notification.

        Args:
            bar: Bar object.
        """
        self.reconcile_pending_order_states()
        if self._bar_source() not in {"channel_bar", "bar_event"}:
            return
        completed_bar = self._record_completed_bar(
            symbol=bar.symbol,
            timestamp=float(getattr(bar, "timestamp", getattr(bar, "local_time", 0.0)) or 0.0),
            open_=bar.open,
            high=bar.high,
            low=bar.low,
            close=bar.close,
            volume=getattr(bar, "volume", 0.0),
        )
        if completed_bar is not None:
            self.on_completed_bar(completed_bar)

    def next(self):
        """Process next bar for datafeed source."""
        if self._bar_source() != "datafeed":
            return

        self.reconcile_pending_order_states()
        for data in self.datas:
            if len(data) <= 0:
                continue
            dt = data.datetime.datetime(0)
            completed_bar = self._record_completed_bar(
                symbol=getattr(data, "_name", getattr(data, "_dataname", "UNKNOWN")),
                timestamp=dt.timestamp(),
                open_=data.open[0],
                high=data.high[0],
                low=data.low[0],
                close=data.close[0],
                volume=getattr(data.volume, "__getitem__", lambda _i: 0.0)(0),
            )
            if completed_bar is not None:
                self.on_completed_bar(completed_bar)

    def maybe_stop_after_bar_limit(self):
        """Stop strategy if bar limit reached and no pending orders.

        Returns:
            True if strategy was stopped.
        """
        limit = int(self.p.stop_after_bars or 0)
        if limit > 0 and self.total_completed_bars() >= limit and not self.pending_refs:
            self.log(f"bar limit reached ({limit}), stopping")
            self.cerebro.runstop()
            return True
        return False

    def total_completed_bars(self):
        """Get total count of completed bars across all symbols.

        Returns:
            Total bar count.
        """
        return sum(int(value) for value in self.bar_counts.values())

    def symbol_bar_count(self, symbol):
        """Get completed bar count for a symbol.

        Args:
            symbol: Symbol name.

        Returns:
            Bar count for symbol.
        """
        return int(self.bar_counts.get(str(symbol), 0))

    def pair_bar_progress(self, symbol_a, symbol_b):
        """Get minimum bar count for a symbol pair.

        Args:
            symbol_a: First symbol.
            symbol_b: Second symbol.

        Returns:
            Minimum bar count of the pair.
        """
        return min(self.symbol_bar_count(symbol_a), self.symbol_bar_count(symbol_b))

    def mean_close(self, symbol, window):
        """Calculate mean close price over window.

        Args:
            symbol: Symbol name.
            window: Number of bars to average.

        Returns:
            Mean close or None if insufficient data.
        """
        history = self.bar_history[str(symbol)]
        window = int(window)
        if window <= 0 or len(history) < window:
            return None
        values = [bar["close"] for bar in list(history)[-window:]]
        return sum(values) / float(window)

    def on_completed_bar(self, bar):
        """Handle completed bar - override in subclass.

        Args:
            bar: Completed bar dictionary.

        Raises:
            NotImplementedError: Must be implemented by subclass.
        """
        raise NotImplementedError

    def get_summary(self):
        """Get strategy summary including bar statistics.

        Returns:
            Summary dictionary.
        """
        summary = super().get_summary()
        summary.update(
            {
                "bar_counts": {key: int(value) for key, value in sorted(self.bar_counts.items())},
                "latest_bars": {
                    key: {
                        "timestamp": float(value["timestamp"]),
                        "close": float(value["close"]),
                    }
                    for key, value in sorted(self.latest_bars.items())
                },
            }
        )
        return summary


class PairSpreadStrategy(FiveSecondBarStrategyBase):
    """Pair spread strategy for two-symbol arbitrage.

    This strategy monitors the spread between two symbols and enters/exits
    positions when the spread crosses configurable thresholds.
    """

    params = BAR_STRATEGY_PARAMS + (
        ("symbol_a", "rb2701"),
        ("symbol_b", "hc2701"),
        ("spread_window", 3),
        ("entry_edge", 1.0),
        ("exit_edge", 0.2),
        ("order_size", 1),
        ("max_roundtrips", 1),
    )

    def __init__(self):
        """Initialize pair spread strategy state."""
        super().__init__()
        self._observed_open_pair = False
        self._pair_open_bar_at = None
        self._forced_phase = "idle"
        self._forced_legs = 2  # orders the forced phase waits for
        self._last_paired_bar_key = None
        self._decision_bars = None
        self._forced_entry_terminal_refs = {}
        self._forced_exit_terminal_refs = {}

    @staticmethod
    def _forced_terminals_complete(records):
        # A successful last notification is not proof that the other leg filled.
        if len(records) < 2:
            return False
        legs = set()
        for tag, completed, filled, requested in records.values():
            legs.add(tag.rsplit("_", 1)[-1])
            if not completed or requested <= 0 or abs(filled - requested) > 1e-12:
                return False
        return legs == {"a", "b"}

    def _forced_pair_target_open(self):
        a, b = self._pair_positions()
        target = abs(float(self.p.order_size))
        return target > 0 and abs(a + target) <= 1e-12 and abs(b - target) <= 1e-12

    def _pair_positions(self):
        """Get positions for both symbols.

        Returns:
            Tuple of (position_a, position_b).
        """
        return self._position_size(self.p.symbol_a), self._position_size(self.p.symbol_b)

    def _pair_is_flat(self):
        """Check if both positions are flat.

        Returns:
            True if both positions are near zero.
        """
        pos_a, pos_b = self._pair_positions()
        return abs(pos_a) < 1e-12 and abs(pos_b) < 1e-12

    def _pair_is_open(self):
        """Check if pair is open (short A, long B).

        Returns:
            True if pair position is open.
        """
        pos_a, pos_b = self._pair_positions()
        return pos_a < -1e-12 and pos_b > 1e-12

    def _paired_history(self, current_key):
        """Match completed bars by their end timestamp, never by deque offset."""
        a = {self._bar_key(bar["timestamp"]): bar for bar in self.bar_history[self.p.symbol_a]}
        b = {self._bar_key(bar["timestamp"]): bar for bar in self.bar_history[self.p.symbol_b]}
        keys = sorted(key for key in a.keys() & b.keys() if key <= current_key)
        return [(a[key], b[key]) for key in keys]

    def _mean_spread(self):
        window = int(self.p.spread_window)
        pairs = self._paired_history(self._decision_key)
        if window <= 0 or len(pairs) < window:
            return None
        return sum(float(a["close"]) - float(b["close"]) for a, b in pairs[-window:]) / window

    def _pair_legs_blocked(self, *legs):
        """Why the pair cannot send every leg now, else ``None``.

        A pair sends its legs together or not at all: a leg skipped alone (its
        refusal backoff, no valid price) would leave the other leg unhedged and
        the forced phases waiting for a second order that never comes.
        """
        now = time.monotonic()
        limit = str(self.p.order_exectype).lower() == "limit"
        for side, symbol in legs:
            if self._refusal_backoff().get(str(symbol), 0.0) > now:
                return f"refusal backoff for {symbol}"
            if limit and self._limit_price(self._resolve_data(symbol), side) is None:
                return f"no valid price for {symbol}"
        return None

    def _handle_forced_signals(self):
        """Handle forced entry/exit signals based on bar count.

        Returns:
            True if a forced signal was generated.
        """
        current_bar = self.pair_bar_progress(self.p.symbol_a, self.p.symbol_b)
        if (
            self._forced_phase == "idle"
            and self._pair_is_flat()
            and int(self.p.force_entry_after_bars or 0) > 0
            and current_bar >= int(self.p.force_entry_after_bars)
        ):
            blocked = self._pair_legs_blocked(("sell", self.p.symbol_a), ("buy", self.p.symbol_b))
            if blocked:
                self.log(f"forced pair entry waits: {blocked}")
                return True
            order_a = self._submit_market(
                side="sell",
                symbol=self.p.symbol_a,
                size=self.p.order_size,
                offset=self.p.open_offset,
                signal_tag="forced_pair_bar_open_short_a",
            )
            order_b = self._submit_market(
                side="buy",
                symbol=self.p.symbol_b,
                size=self.p.order_size,
                offset=self.p.open_offset,
                signal_tag="forced_pair_bar_open_long_b",
            )
            submitted = int(order_a is not None) + int(order_b is not None)
            if submitted:
                self._forced_phase = "entry_submitted"
                self._forced_legs = submitted
            return True

        if (
            self._forced_phase == "open"
            and int(self.p.force_exit_after_bars or 0) > 0
            and self._pair_open_bar_at is not None
            and current_bar - int(self._pair_open_bar_at) >= int(self.p.force_exit_after_bars)
        ):
            pos_a, pos_b = self._pair_positions()
            close_legs = []
            if pos_a < 0:
                close_legs.append(("buy", self.p.symbol_a, abs(pos_a), "forced_pair_bar_close_buy_a"))
            elif pos_a > 0:
                close_legs.append(("sell", self.p.symbol_a, abs(pos_a), "forced_pair_bar_close_sell_a"))
            if pos_b > 0:
                close_legs.append(("sell", self.p.symbol_b, abs(pos_b), "forced_pair_bar_close_sell_b"))
            elif pos_b < 0:
                close_legs.append(("buy", self.p.symbol_b, abs(pos_b), "forced_pair_bar_close_buy_b"))
            if not close_legs:
                return False
            blocked = self._pair_legs_blocked(*[(s, sym) for s, sym, _, _ in close_legs])
            if blocked:
                self.log(f"forced pair exit waits: {blocked}")
                return True
            submitted = 0
            for side, sym, qty, tag in close_legs:
                order = self._submit_market(
                    side=side,
                    symbol=sym,
                    size=qty,
                    offset=self.p.close_offset,
                    signal_tag=tag,
                )
                if order is not None:
                    submitted += 1
            if submitted:
                self._forced_phase = "exit_submitted"
                self._forced_legs = submitted
            return True

        return False

    def on_completed_bar(self, bar):
        """Handle completed bar for pair spread strategy.

        Args:
            bar: Completed bar dictionary.
        """
        if self._forced_phase == "unbalanced":
            return  # reconcile both legs explicitly before trading again

        if bar["symbol"] not in (self.p.symbol_a, self.p.symbol_b):
            self.maybe_stop_after_bar_limit()
            return

        key = self._bar_key(bar["timestamp"])
        pairs = self._paired_history(key)
        if not pairs or self._bar_key(pairs[-1][0]["timestamp"]) != key:
            return  # the other leg for this exact completed period is missing
        if self._last_paired_bar_key is not None and key <= self._last_paired_bar_key:
            return
        self._last_paired_bar_key = key
        self._decision_key = key
        self._decision_bars = pairs[-1]

        if self._forced_phase != "entry_submitted" and self._pair_is_open():
            self._observed_open_pair = True
            if self._forced_phase == "idle":
                self._forced_phase = "open"
            if self._pair_open_bar_at is None:
                self._pair_open_bar_at = self.pair_bar_progress(self.p.symbol_a, self.p.symbol_b)

        if self.pending_refs:
            self.maybe_stop_after_bar_limit()
            return

        if self._handle_forced_signals():
            self.maybe_stop_after_bar_limit()
            return

        mean_spread = self._mean_spread()
        latest_a, latest_b = self._decision_bars
        if mean_spread is None or latest_a is None or latest_b is None:
            self.maybe_stop_after_bar_limit()
            return

        if int(self.p.max_roundtrips or 0) > 0 and self.completed_roundtrips >= int(
            self.p.max_roundtrips
        ):
            self.maybe_stop_after_bar_limit()
            return

        current_spread = float(latest_a["close"]) - float(latest_b["close"])
        spread_edge = current_spread - mean_spread

        if (
            self._pair_is_flat()
            and spread_edge >= float(self.p.entry_edge)
            and not self._pair_legs_blocked(("sell", self.p.symbol_a), ("buy", self.p.symbol_b))
        ):
            self._submit_market(
                side="sell",
                symbol=self.p.symbol_a,
                size=self.p.order_size,
                offset=self.p.open_offset,
                signal_tag="pair_bar_open_short_a",
            )
            self._submit_market(
                side="buy",
                symbol=self.p.symbol_b,
                size=self.p.order_size,
                offset=self.p.open_offset,
                signal_tag="pair_bar_open_long_b",
            )
        elif (
            self._pair_is_open()
            and spread_edge <= float(self.p.exit_edge)
            and not self._pair_legs_blocked(("buy", self.p.symbol_a), ("sell", self.p.symbol_b))
        ):
            pos_a, pos_b = self._pair_positions()
            self._submit_market(
                side="buy",
                symbol=self.p.symbol_a,
                size=abs(pos_a),
                offset=self.p.close_offset,
                signal_tag="pair_bar_close_buy_a",
            )
            self._submit_market(
                side="sell",
                symbol=self.p.symbol_b,
                size=abs(pos_b),
                offset=self.p.close_offset,
                signal_tag="pair_bar_close_sell_b",
            )
        self.maybe_stop_after_bar_limit()

    def after_terminal_order(self, order):
        """Handle terminal order for pair spread strategy.

        Args:
            order: Terminal order instance.
        """

        def _maybe_stop_after_open_position():
            if bool(getattr(self.p, "stop_after_open_position", False)) and not self.pending_refs:
                self.log("open position observed, stopping")
                self.cerebro.runstop()

        info = getattr(order, "info", None)
        signal_tag = (
            info.get("signal_tag", "") if hasattr(info, "get") else getattr(info, "signal_tag", "")
        )
        if signal_tag.startswith("forced_pair_bar_open_"):
            self._forced_entry_terminal_refs[order.ref] = (
                signal_tag, order.status == order.Completed,
                abs(float(getattr(getattr(order, "executed", None), "size", 0.0) or 0.0)),
                abs(float(getattr(getattr(order, "created", None), "size", 0.0) or 0.0)),
            )
            if not self.pending_refs:
                if not self._forced_terminals_complete(self._forced_entry_terminal_refs) or not self._forced_pair_target_open():
                    self._forced_phase = "unbalanced"
                elif len(self._forced_entry_terminal_refs) >= 2:
                    self._observed_open_pair = True
                    self._pair_open_bar_at = self.pair_bar_progress(
                        self.p.symbol_a, self.p.symbol_b
                    )
                    self._forced_phase = "open"
                    _maybe_stop_after_open_position()
            return

        if signal_tag.startswith("forced_pair_bar_close_"):
            self._forced_exit_terminal_refs[order.ref] = (
                signal_tag, order.status == order.Completed,
                abs(float(getattr(getattr(order, "executed", None), "size", 0.0) or 0.0)),
                abs(float(getattr(getattr(order, "created", None), "size", 0.0) or 0.0)),
            )
            if not self.pending_refs:
                if not self._forced_terminals_complete(self._forced_exit_terminal_refs) or not self._pair_is_flat():
                    self._forced_phase = "unbalanced"
                elif len(self._forced_exit_terminal_refs) >= self._forced_legs:
                    self.completed_roundtrips += 1
                    self._observed_open_pair = False
                    self._pair_open_bar_at = None
                    self._forced_phase = "done"
                    self.log(f"pair bar roundtrip completed: {self.completed_roundtrips}")
                    self.stop_if_roundtrips_complete(self.p.max_roundtrips)
            return

        if self._forced_phase != "entry_submitted" and self._pair_is_open():
            self._observed_open_pair = True
            if self._pair_open_bar_at is None:
                self._pair_open_bar_at = self.pair_bar_progress(self.p.symbol_a, self.p.symbol_b)
            _maybe_stop_after_open_position()
            return

        if self._pair_is_flat() and self._observed_open_pair and not self.pending_refs:
            self.completed_roundtrips += 1
            self._observed_open_pair = False
            self._pair_open_bar_at = None
            self.log(f"pair bar roundtrip completed: {self.completed_roundtrips}")
            self.stop_if_roundtrips_complete(self.p.max_roundtrips)
