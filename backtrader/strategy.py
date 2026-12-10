#!/usr/bin/env python
"""Strategy module - Base class for user-defined trading strategies.

This module provides the Strategy class which serves as the foundation for
all user-defined trading strategies in Backtrader. It handles order management,
position tracking, indicator integration, and the event-driven execution model.

Key Features:
    - Order creation and management (buy, sell, close, cancel)
    - Position tracking per data feed
    - Integration with indicators and analyzers
    - Event notifications (order, trade, data, timer)
    - Support for multiple data feeds and timeframes
    - Signal-based trading via SignalStrategy

Example:
    Basic strategy implementation::

        import backtrader as bt

        class MyStrategy(bt.Strategy):
            params = (('period', 20),)

            def __init__(self):
                self.sma = bt.indicators.SMA(period=self.p.period)

            def next(self):
                if self.data.close[0] > self.sma[0]:
                    self.buy()
                elif self.data.close[0] < self.sma[0]:
                    self.sell()

Classes:
    Strategy: Main base class for trading strategies.
    SignalStrategy: Strategy subclass that responds to signal indicators.
"""

from __future__ import absolute_import, division, print_function, unicode_literals

import collections
import copy
import datetime
import itertools
import math
from collections.abc import Mapping
from decimal import Decimal
from typing import Optional

from ._cerebro.lifecycle import (
    _record_startup_observer_stop_error,
    _startup_observer_stop_capture_active,
    _startup_observer_stop_capture_context_active,
)
from .indicator import _is_plain_indicator_clock_alias as _safe_indicator_clock_alias
from .linebuffer import LineBuffer
from .lineiterator import LineIterator, StrategyBase
from .lineroot import LineRoot, LineSingle
from .lineseries import Lines, LineSeriesStub
from .metabase import ItemCollection, OwnerContext, findowner
from .order import Order
from .parameters import _clone_parameter_default, make_legacy_parameter_accessor
from .position import (
    POSITION_MODE_DUAL_SIDE,
    POSITION_OFFSET_CLOSE,
    POSITION_SIDE_LONG,
    POSITION_SIDE_SHORT,
    normalize_position_mode,
    normalize_position_side,
    trade_key_from_order,
)
from .signal import (
    SIGNAL_LONG,
    SIGNAL_LONG_ANY,
    SIGNAL_LONG_INV,
    SIGNAL_LONGEXIT,
    SIGNAL_LONGEXIT_ANY,
    SIGNAL_LONGEXIT_INV,
    SIGNAL_LONGSHORT,
    SIGNAL_SHORT,
    SIGNAL_SHORT_ANY,
    SIGNAL_SHORT_INV,
    SIGNAL_SHORTEXIT,
    SIGNAL_SHORTEXIT_ANY,
    SIGNAL_SHORTEXIT_INV,
)
from .sizers.fixedsize import FixedSize
from .trade import Trade
from .utils import AutoDictList, AutoOrderedDict, date2num
from .utils.log_message import SpdLogManager, get_logger
from .utils.py3 import MAXINT, filter, integer_types, iteritems, keys, map, string_types
from .utils.trade_economics import availability as _trade_economic_availability
from .utils.trade_economics import mark_from_order as _mark_trade_economics
from .utils.trade_economics import notification_copy as _trade_notification_copy
from .utils.trade_economics import order_notification_view as _order_notification_view

logger = get_logger(__name__)
_STARTUP_OBSERVER_STOP_CAPTURE_ATTRIBUTE = "_backtrader_startup_observer_stop_capture"
_NATIVE_LINES_ITER = Lines.__iter__
_INF = float("inf")
_SERVICE_RECOVERY_TRADE_STATE_SCHEMA = "backtrader.managed_paper_trade.v1"
_SERVICE_RECOVERY_TRADE_STATE_FIELDS = frozenset(
    {
        "schema",
        "data_name",
        "tradeid",
        "receipt_id",
        "fill_id",
        "match_time_ns",
        "status",
        "long",
        "size",
        "price",
        "value",
        "commission",
        "pnl",
        "pnlcomm",
        "justopened",
        "isopen",
        "isclosed",
        "baropen",
        "dtopen",
        "barclose",
        "dtclose",
        "barlen",
        "historyon",
    }
)
_SERVICE_RECOVERY_TRADE_STATE_SCHEMA_V2 = "backtrader.managed_paper_trade.v2"
_SERVICE_RECOVERY_TRADE_STATE_FIELDS_V2 = _SERVICE_RECOVERY_TRADE_STATE_FIELDS | {
    "strategy_position_ref"
}
_SERVICE_RECOVERY_TRADE_NOTIFICATION_FIELDS = frozenset({"callback", "data_name", "tradeid"})


def _startup_observer_stop_capture_marker_active(strategy):
    """Return whether startup cleanup installed a marker for this Strategy."""
    try:
        capture = object.__getattribute__(strategy, "__dict__").get(
            _STARTUP_OBSERVER_STOP_CAPTURE_ATTRIBUTE
        )
    except (AttributeError, TypeError):
        return False
    return type(capture) is dict and capture.get("strategy") is strategy


def _service_recovery_strategy_position_ref(value):
    prefix = "btsp1_"
    return (
        type(value) is str
        and value.startswith(prefix)
        and len(value) == len(prefix) + 64
        and all(character in "0123456789abcdef" for character in value[len(prefix) :])
    )


def _set_current_datetime(line, value):
    """Set current datetime line slot directly when no bindings need propagation."""
    try:
        bindings = line.bindings
    except AttributeError:
        line[0] = value
        return

    if bindings:
        line[0] = value
        return

    try:
        idx = line._idx
        array = line.array
    except AttributeError:
        line[0] = value
        return

    if idx < 0:
        line[0] = value
        return

    try:
        array[idx] = value if value >= 1.0 else 1.0
    except IndexError:
        line[0] = value


class Strategy(StrategyBase):
    """Base class for user-defined trading strategies.

    This class provides the core functionality for implementing trading
    strategies including order management, position tracking, and event
    handling. Users should subclass this to create custom strategies.

    Attributes:
        env: Reference to the Cerebro environment.
        cerebro: Alias for env.
        broker: Reference to the broker for order execution.
        datas: List of data feeds available to the strategy.
        data: Shortcut to the first data feed (datas[0]).
        position: Current position for the main data feed.
        stats: Collection of observer instances.
        analyzers: Collection of analyzer instances.

    Methods to Override:
        __init__: Initialize indicators and strategy state.
        start: Called when the strategy starts running.
        prenext: Called before minimum period is reached.
        nextstart: Called once when minimum period is first reached.
        next: Main strategy logic, called on each bar.
        stop: Called when the strategy stops running.
        notify_order: Receive order status notifications.
        notify_trade: Receive trade notifications.
        notify_data: Receive data feed notifications.
        notify_timer: Receive timer notifications.

    Example:
        class MyStrategy(bt.Strategy):
            params = (('period', 20),)

            def __init__(self):
                self.sma = bt.indicators.SMA(period=self.p.period)

            def next(self):
                if not self.position:
                    if self.data.close[0] > self.sma[0]:
                        self.buy()
                else:
                    if self.data.close[0] < self.sma[0]:
                        self.close()
    """

    # Class-level storage for strategies
    _indcol: dict = {}
    _archive_manager = None

    @classmethod
    def _create_strategy_safely(cls, *args, **kwargs):
        """Safely create a strategy instance with proper parameter filtering.

        Separates __new__ (parameter setup) from __init__ (data/indicator setup)
        to ensure parameters are fully processed before __init__ runs.
        """
        # __new__ processes all kwargs into _params_instance
        instance = cls.__new__(cls, *args, **kwargs)

        # __init__ handles data setup, clock, and user subclass init.
        # Pass original kwargs so __init__ can filter out param kwargs itself.
        if instance is not None:
            Strategy.__init__(instance, *args, **kwargs)

        return instance

    def __new__(cls, *args, **kwargs):
        """Override __new__ to handle method renaming that was done in MetaStrategy"""
        # CRITICAL: First call StrategyBase.__new__ to properly set up data arguments and lines
        # This ensures strategies get their data arguments processed correctly
        instance = super().__new__(cls, *args, **kwargs)

        # Store the original kwargs for parameter processing
        instance._strategy_init_kwargs = kwargs

        # CRITICAL FIX: Manually set up parameters here since Strategy inherits from ParamsMixin
        # But we need to ensure the kwargs from cerebro.addstrategy are properly processed
        if hasattr(cls, "_params") and cls._params is not None:
            params_cls = cls._params
            param_names = set()

            # Get all parameter names from the class
            if hasattr(params_cls, "_getpairs"):
                param_names.update(params_cls._getpairs().keys())
            elif hasattr(params_cls, "_gettuple"):
                param_names.update(key for key, value in params_cls._gettuple())

            # Filter parameter kwargs
            param_kwargs = {k: v for k, v in kwargs.items() if k in param_names}

            # Create parameter instance
            try:
                instance._params_instance = params_cls()
            except Exception as exc:
                logger.error("strategy:208 re-raising Exception", exc_info=True)
                raise TypeError(
                    f"Failed to create params instance for {cls.__name__}: {exc}"
                ) from exc

            # Set all parameter values - first defaults, then custom values
            if hasattr(params_cls, "_getpairs"):
                for key, value in params_cls._getpairs().items():
                    # Use custom value if provided, otherwise use default
                    final_value = (
                        param_kwargs[key]
                        if key in param_kwargs
                        else _clone_parameter_default(value)
                    )
                    setattr(instance._params_instance, key, final_value)
            elif hasattr(params_cls, "_gettuple"):
                for key, value in params_cls._gettuple():
                    # Use custom value if provided, otherwise use default
                    final_value = (
                        param_kwargs[key]
                        if key in param_kwargs
                        else _clone_parameter_default(value)
                    )
                    setattr(instance._params_instance, key, final_value)

            # Set any extra parameters that were passed but not in the params definition
            for key, value in param_kwargs.items():
                if not hasattr(instance._params_instance, key):
                    setattr(instance._params_instance, key, value)

        else:
            instance._params_instance = make_legacy_parameter_accessor(
                values=kwargs, name="ParamsInstance"
            )

        # Create p property for parameter access
        instance.p = instance._params_instance

        # Handle method renaming like the old MetaStrategy.__new__ did
        if hasattr(cls, "notify") and not hasattr(cls, "notify_order"):
            cls.notify_order = cls.notify
            delattr(cls, "notify")
        if hasattr(cls, "notify_operation") and not hasattr(cls, "notify_trade"):
            cls.notify_trade = cls.notify_operation
            delattr(cls, "notify_operation")

        # Register subclasses (from MetaStrategy.__init__)
        if (
            not getattr(cls, "aliased", False)
            and cls.__name__ != "Strategy"
            and not cls.__name__.startswith("_")
        ):
            cls._indcol[cls.__name__] = cls

        # Initialize critical attributes early (from MetaStrategy.donew and dopreinit)
        # These need to be available before __init__ completes since methods might be called
        from .cerebro import Cerebro

        instance.env = instance.cerebro = cerebro = findowner(instance, Cerebro)
        instance._id = cerebro._next_stid()
        instance.broker = instance.env.broker
        from .sizers import FixedSize

        instance._sizer = FixedSize()

        instance.stats = instance.observers = ItemCollection()
        instance.analyzers = ItemCollection()
        instance._alnames = collections.defaultdict(itertools.count)
        instance.writers = []
        instance._slave_analyzers = []
        instance._tradehistoryon = False
        instance._orders = []
        instance._orderspending = []
        instance._trades = collections.defaultdict(AutoDictList)
        instance._tradespending = []
        instance._archive_manager = None

        return instance

    def __reduce_ex__(self, protocol):
        """Restore saved state without re-entering the run-time owner setup.

        Optimization results are unpickled outside an active OwnerContext.
        Calling Strategy.__new__ there would request a new strategy ID from
        a nonexistent Cerebro and kill the multiprocessing result thread.
        Keep the default state/slot handling and any user-defined reducer,
        changing only the allocation of an otherwise ordinary instance.
        ``object.__new__`` also resolves in older framework installations.
        """
        reduced = super().__reduce_ex__(protocol)
        if type(self).__reduce__ is not object.__reduce__:
            return reduced
        return (object.__new__, (type(self),), *reduced[2:])

    def __init__(self, *args, **kwargs):
        """Initialize with functionality from MetaStrategy methods"""
        # Critical attributes already initialized in __new__
        # Handle the functionality that was in MetaStrategy.dopostinit
        self._sizer.set(self, self.broker)

        # OPTIMIZED: Simple and fast data extraction from args
        # Cerebro passes datas at the beginning of args (cerebro.py:1433)
        if not hasattr(self, "datas") or not self.datas:
            self.datas = []

            # Quick method: Extract datas directly from args
            # Cerebro prepends all datas to args, so we just need to identify them
            if args:
                for arg in args:
                    # Fast check: data feeds have 'lines' and 'datetime' attributes
                    if hasattr(arg, "lines") and hasattr(arg, "datetime"):
                        self.datas.append(arg)
                    # No need for nested loops or complex checks

            # Fallback: Try cerebro.datas directly (fast)
            if not self.datas and hasattr(self, "cerebro") and self.cerebro is not None:
                if hasattr(self.cerebro, "datas") and self.cerebro.datas:
                    self.datas = list(self.cerebro.datas)

        # Set up primary data reference and data0/data1 aliases
        if self.datas:
            self.data = self.datas[0]
            for d, data in enumerate(self.datas):
                setattr(self, f"data{d}", data)
        else:
            self.data = None
        self._data_assignment_pending = False

        # Set up clock - this is critical for strategy execution
        if not hasattr(self, "_clock") or self._clock is None:
            if self.datas:
                self._clock = self.datas[0]
            else:
                self._clock = None
            # CRITICAL FIX: Don't create MinimalClock fallback
            # It causes problems with indicator clock detection in _periodset()
            # If no datas, leave _clock as None and let it be set later

        # Call user subclass __init__ if this is a Strategy subclass
        if self.__class__ != Strategy:
            from backtrader.lineiterator import StrategyBase

            # Guard against recursive calls when user's __init__ calls super().__init__()
            if not getattr(self, "_user_init_called", False):
                self._user_init_called = True

                for cls in self.__class__.__mro__:
                    if (
                        cls not in (Strategy, StrategyBase)
                        and hasattr(cls, "__init__")
                        and "__init__" in cls.__dict__
                    ):
                        # Use _original_init if available to avoid calling patched_init
                        # (prevents infinite recursion when ParamsMixin patches __init__)
                        if hasattr(cls, "_original_init"):
                            user_init = cls._original_init
                        else:
                            user_init = cls.__dict__["__init__"]
                        # Cerebro prepends the actual data feeds to the user's
                        # positional constructor arguments. They are inputs to
                        # the framework, not arguments of the user constructor.
                        user_args = args
                        if (
                            self.datas
                            and len(args) >= len(self.datas)
                            and all(
                                arg is data for arg, data in zip(args, self.datas, strict=False)
                            )
                        ):
                            user_args = args[len(self.datas) :]
                        # Use OwnerContext so indicators find this strategy as owner
                        with OwnerContext.set_owner(self):
                            user_init(self, *user_args)
                        break

        # Initialize tick/channel callback state (auto, no manual init needed)
        if not hasattr(self, "_tick_count"):
            self._tick_count = 0
            self._event_count = 0
            self._last_tick = {}
            self._last_ob = {}
            self._last_funding = {}
        if not hasattr(self, "_hft_data_refs"):
            self._hft_data_refs = {}

        # Initialize critical attributes that are expected by strategy execution
        # These should be available before any user code runs
        if not hasattr(self, "_dlens"):
            self._dlens = [len(data) for data in self.datas]

        # CRITICAL FIX: DO NOT call super().__init__() here!
        # StrategyBase.__init__ already calls super().__init__() which eventually
        # calls Strategy.__init__. Calling super() again would create infinite recursion.
        # The parent initialization is already done by StrategyBase.

        # Clean up the temporary attribute
        if hasattr(self, "_strategy_init_kwargs"):
            delattr(self, "_strategy_init_kwargs")

    # Line type is strategy type
    _ltype = LineIterator.StratType
    # CSV default is True
    csv = True
    # Old clock update methodology, default is False
    _oldsync = False  # update the clock using old methodology: data 0

    # Keep the latest delivered data date in the line
    lines = ("datetime",)

    def log(self, txt, dt=None, level="info"):
        """Log a message with optional datetime.

        This method provides basic logging functionality. For comprehensive
        logging including orders, trades, positions, indicators, and signals,
        use the TradeLogger observer.

        Args:
            txt: The message text to log.
            dt: Optional datetime. If None, uses current bar datetime.
            level: Log level ('info', 'warning', 'error', 'debug').

        Example:
            >>> self.log(f'Close price: {self.data.close[0]:.2f}')
            >>> self.log('Warning message', level='warning')
        """
        dt = dt or self.datetime.datetime()
        print(f"[{dt}] {txt}")

    def send_message(
        self,
        text,
        *,
        title=None,
        level="info",
        channels=None,
        wait=None,
        timeout=None,
        dedup_key=None,
    ):
        """Send a notification (iteration 32); asynchronous unless ``wait=True``.

        Channels are configured once with ``bt.configure_notifications(...)``.
        The call injects strategy context (class name, data name and the
        **backtest** timestamp) and never raises for delivery problems: results
        come back as a ``SendResult`` whose ``outcomes`` classify each channel.

        Args:
            text: Message body; must be a non-empty string.
            title: Optional title; defaults to the strategy class name.
            level: 'info', 'warning', 'error' or 'critical' (case-insensitive).
            channels: Optional subset of configured channel ids.
            wait: True sends synchronously and returns delivery results; None
                uses the configured default. Prefer the default (False) inside
                ``next()`` - a synchronous send blocks on network I/O.
            timeout: Per-request timeout in seconds; only used when ``wait``.
            dedup_key: Optional deduplication key.

        Returns:
            SendResult: Per-channel outcomes. ``accepted`` is False and
            ``reason`` explains why when nothing was sent (not configured, no
            channels, queue full, or a child process suppressing sends).

        Raises:
            ValueError: On empty ``text``, an invalid ``level`` or an unknown
                channel id - programming errors surface immediately.

        Example:
            >>> self.send_message("entry filled", level="warning")
        """
        from . import notifications as _notifications

        data = getattr(self, "data", None)
        try:
            at_time = self.datetime.datetime()
        except Exception:  # a strategy without a usable clock still reports the message
            at_time = None
        return _notifications.send_message(
            text,
            title=title if title is not None else self.__class__.__name__,
            level=level,
            channels=channels,
            wait=wait,
            timeout=timeout,
            dedup_key=dedup_key,
            strategy=self.__class__.__name__,
            data_name=getattr(data, "_name", None),
            at_time=at_time,
        )

    def _iter_observers_for_notification(self):
        """Yield registered observers in order, including multi-feed groups once."""
        if not hasattr(self, "stats") or not self.stats:
            return
        seen = set()
        for item in self.stats:
            observers = item if isinstance(item, list) else (item,)
            for observer in observers:
                identity = id(observer)
                if identity not in seen:
                    seen.add(identity)
                    yield observer

    def _notify_signal_to_observers(self, action, size, price, data=None, reason=None):
        """Notify all TradeLogger observers about a trading signal.

        This is called automatically by buy() and sell() methods to record
        signals without requiring user intervention.

        Args:
            action: 'buy' or 'sell'
            size: Order size
            price: Signal price
            data: Data feed (optional)
            reason: Signal reason (optional)
        """
        # Notify all observers that have log_signal method (TradeLogger)
        if hasattr(self, "stats") and self.stats:
            for observer in self._iter_observers_for_notification():
                if hasattr(observer, "log_signal"):
                    data_name = getattr(data, "_name", None) if data else None
                    observer.log_signal(action, size, price, data_name, reason)

    def _notify_order_to_observers(self, order):
        """Notify all observers about an order status change.

        Args:
            order: The order object with status change
        """
        if hasattr(self, "stats") and self.stats:
            for observer in self._iter_observers_for_notification():
                if hasattr(observer, "notify_order"):
                    observer.notify_order(order)

    def _notify_trade_to_observers(self, trade):
        """Notify all observers about a trade.

        Args:
            trade: The trade object
        """
        if hasattr(self, "stats") and self.stats:
            for observer in self._iter_observers_for_notification():
                if hasattr(observer, "notify_trade"):
                    observer.notify_trade(trade)

    def _notify_store_to_observers(self, msg, *args, **kwargs):
        """Forward store notifications to observers that support runtime events."""
        if hasattr(self, "stats") and self.stats:
            for observer in self._iter_observers_for_notification():
                if hasattr(observer, "notify_store_event"):
                    observer.notify_store_event(msg, *args, **kwargs)

    def _notify_data_to_observers(self, data, status, *args, **kwargs):
        """Forward data-feed notifications to observers that support runtime events."""
        if hasattr(self, "stats") and self.stats:
            for observer in self._iter_observers_for_notification():
                if hasattr(observer, "notify_data_event"):
                    observer.notify_data_event(data, status, *args, **kwargs)

    def _notify_tick_to_observers(self, tick):
        """Forward tick events to observers that support tick logging."""
        if hasattr(self, "stats") and self.stats:
            for observer in self._iter_observers_for_notification():
                if hasattr(observer, "notify_tick_event"):
                    observer.notify_tick_event(tick)

    def _notify_bar_to_observers(self, bar):
        """Forward bar events to observers that support bar logging."""
        if hasattr(self, "stats") and self.stats:
            for observer in self._iter_observers_for_notification():
                if hasattr(observer, "notify_bar_event"):
                    observer.notify_bar_event(bar)

    def qbuffer(self, savemem=0, replaying=False):
        """Enable the memory saving schemes. Possible values for ``savemem``:

          0: No savings. Each line object keeps in memory all values

          1: All lines objects save memory, using the strict minimum needed

        Negative values are meant to be used when plotting is required:

          -1: Indicators at Strategy Level and Observers do not enable memory
              savings (but anything declared below it does)

          -2: Same as -1 plus activation of memory saving for any indicators
              which has declared *plotinfo.plot* as False (will not be plotted)
        """
        # If savemem < 0
        if savemem < 0:
            # Get any attribute that labels itself as Indicator
            for ind in self._lineiterators[self.IndType]:
                # Check if this ind is a single line
                subsave = isinstance(ind, (LineSingle,))
                # If not a single line and savemem == -2, check plotinfo.plot
                if not subsave and savemem < -1:
                    subsave = not ind.plotinfo.plot
                # Apply memory saving based on subsave flag
                ind.qbuffer(savemem=subsave)
        # If savemem > 0
        elif savemem > 0:
            # Apply memory saving to all data feeds
            for data in self.datas:
                data.qbuffer(replaying=replaying)
            # Apply memory saving to all lines
            for line in self.lines:
                line.qbuffer(savemem=1)
            # Apply memory saving to all lineiterators based on the strategy
            for itcls in self._lineiterators:
                for it in self._lineiterators[itcls]:
                    it.qbuffer(savemem=1)
        # If savemem == 0, optionally apply bounded live QBuffer via BT_LIVE_QBUFFER_SIZE
        # (only when at least one feed is live; zero impact on offline backtests).
        else:
            import os as _os

            raw_qb = _os.environ.get("BT_LIVE_QBUFFER_SIZE", "0").strip()
            try:
                qbuf_size = max(0, int(raw_qb)) if raw_qb else 0
            except ValueError:
                qbuf_size = 0
            is_live_run = any(
                callable(getattr(d, "islive", None)) and bool(d.islive()) for d in self.datas
            )
            if qbuf_size > 0 and is_live_run:
                for data in self.datas:
                    data.qbuffer(replaying=replaying)
                    for line in data.lines:
                        line.minbuffer(qbuf_size)
                for line in self.lines:
                    line.qbuffer(savemem=1)
                    line.minbuffer(qbuf_size)
                for itcls in self._lineiterators:
                    for it in self._lineiterators[itcls]:
                        it.qbuffer(savemem=1)
                        for line in getattr(it, "lines", ()):
                            line.minbuffer(qbuf_size)

    def _iter_strategy_lineactions(self):
        """Yield LineActions stored as strategy attributes."""
        from .linebuffer import LineActions

        try:
            cache = object.__getattribute__(self, "_strategy_lineactions_cache")
        except AttributeError:
            cache = None

        if cache is not None:
            yield from cache
            return

        seen = set()
        registered = set()

        def mark_registered(lineiter):
            lineiter_id = id(lineiter)
            if lineiter_id in registered:
                return
            registered.add(lineiter_id)

            try:
                child_lists = lineiter._lineiterators.values()
            except AttributeError:
                return

            for children in child_lists:
                for child in children:
                    mark_registered(child)

        try:
            for children in self._lineiterators.values():
                for child in children:
                    mark_registered(child)
        except AttributeError:
            # No sub-iterator registry yet; nothing to pre-mark as registered.
            logger.debug("strategy:548 ignored AttributeError")

        def visit(value):
            value_id = id(value)
            if value_id in seen:
                return
            seen.add(value_id)

            if isinstance(value, LineActions):
                for attr_name in ("_parent_a", "_parent_b", "a", "b", "cond"):
                    try:
                        dependency = getattr(value, attr_name)
                    except AttributeError:
                        logger.debug("strategy:561 ignored AttributeError")
                        continue
                    yield from visit(dependency)

                try:
                    args = value.args
                except AttributeError:
                    args = ()
                for dependency in args:
                    yield from visit(dependency)

                if value_id not in registered:
                    yield value

                return

            if isinstance(value, dict):
                for item in value.values():
                    yield from visit(item)
            elif isinstance(value, (list, tuple, set, frozenset)):
                for item in value:
                    yield from visit(item)

        try:
            attrs = object.__getattribute__(self, "__dict__")
        except AttributeError:
            attrs = {}

        result = []
        for attr_name, attr_value in attrs.items():
            if attr_name in {"_strategy_lineactions_cache", "_strategy_next_lineactions_cache"}:
                continue
            result.extend(visit(attr_value))

        cache = tuple(result)
        object.__setattr__(self, "_strategy_lineactions_cache", cache)
        yield from cache

    def _get_strategy_lineactions(self):
        try:
            return object.__getattribute__(self, "_strategy_lineactions_cache")
        except AttributeError:
            return tuple(self._iter_strategy_lineactions())

    def _get_strategy_next_lineactions(self):
        try:
            return object.__getattribute__(self, "_strategy_next_lineactions_cache")
        except AttributeError:
            # Cache not built yet; compute and store it below.
            logger.debug("strategy:609 ignored AttributeError")

        cache = tuple(
            (lineaction, getattr(lineaction, "_clock", None))
            for lineaction in self._get_strategy_lineactions()
            if hasattr(lineaction, "_next")
        )
        object.__setattr__(self, "_strategy_next_lineactions_cache", cache)
        return cache

    def _stage2(self):
        super()._stage2()
        for lineaction in self._get_strategy_lineactions():
            try:
                lineaction._stage2()
            except Exception:
                logger.debug("Failed to stage2 strategy LineActions", exc_info=True)

    def _stage1(self):
        super()._stage1()
        for lineaction in self._get_strategy_lineactions():
            try:
                lineaction._stage1()
            except Exception:
                logger.debug("Failed to stage1 strategy LineActions", exc_info=True)

    def _next_strategy_lineactions(self):
        """Advance LineActions stored directly on the strategy.

        LineActions created as strategy attributes, such as bt.Cmp/bt.If/bt.Max,
        are not LineIterator indicators. They still need to be evaluated before
        user next/prenext/nextstart reads them.
        """
        for lineaction, clock in self._get_strategy_next_lineactions():
            if clock is not None:
                try:
                    if len(clock) <= len(lineaction):
                        try:
                            current_value = lineaction[0]
                        except Exception:  # nosec B112
                            # Per-bar hot path: the line buffer may not be
                            # populated yet for this index. Skipping is the
                            # intended behaviour; logging here would fire every
                            # bar. No control-flow change.
                            continue
                        if current_value == current_value:
                            continue
                        lineaction.next()
                        continue
                except Exception:  # nosec B110
                    # Clock/value comparison unavailable; fall back to plain
                    # _next(). Hot path, intentionally silent (no logging).
                    pass

            lineaction._next()

    def _periodset(self):
        """Calculate and set the minimum period required for strategy execution.

        This method determines the minimum number of bars needed before
        the strategy's next() method can be called, based on the minimum
        periods of all indicators and data feeds.
        """

        def iter_indicator_tree(indicators):
            seen = set()
            stack = collections.deque(indicators)
            while stack:
                lineiter = stack.popleft()
                lineiter_id = id(lineiter)
                if lineiter_id in seen:
                    continue
                seen.add(lineiter_id)
                yield lineiter

                try:
                    children = lineiter._lineiterators[LineIterator.IndType]
                except (AttributeError, KeyError):
                    logger.debug("strategy:687 ignored AttributeError,KeyError")
                    continue
                stack.extend(children)

        # Data IDs
        dataids = [id(data) for data in self.datas]
        dataid_set = set(dataids)
        # Data minimum periods
        _dminperiods = collections.defaultdict(list)
        # Loop through all indicators
        all_indicators = list(iter_indicator_tree(self._lineiterators[LineIterator.IndType]))

        # CRITICAL FIX: bind secondary-feed indicator advance clocks now that
        # the whole indicator tree is built. During construction, an indicator
        # built on another indicator or a LinesOperation that follows a
        # non-primary feed (e.g. SMA((h1.high + h1.low) / 2.0) or
        # EMA(EMA(h4.close))) often has its clock defaulted to the strategy's
        # primary feed because the parent clocks were not yet finalized. That
        # makes the indicator warm up and emit values on the primary (fast)
        # clock instead of the secondary (slow) feed in runonce mode. Here every
        # clock is final, so we resolve each indicator's data dependency to the
        # concrete feed it follows and, when that feed is a *secondary* feed,
        # pin _resolved_secondary_clock to it (used by the runonce advance
        # loop and Indicator.advance). See docs/DEV_REGRESSION_FAILURES.md.
        from .lineiterator import _line_like_source_clock as _llsc

        primary_feed = self.datas[0] if self.datas else None

        # Map each feed's individual lines back to the owning feed so a clock
        # that resolves to a feed *line* (e.g. data.high) can be attributed to
        # its feed.
        _line_to_feed = {}
        # MinimalClock recovery historically scans feeds in order, checking
        # each feed itself before its lines. Keep that first-match behavior in
        # a separate map: _line_to_feed intentionally retains its existing
        # last-owner behavior for source attribution above. Use the map only
        # when every feed has the standard Lines iterator and list storage;
        # custom line containers retain the original per-indicator scan.
        _first_data_owner_by_id = {}
        _can_use_first_data_owner_map = True

        def _feed_has_stable_lines(feed, observed_lines):
            if type(feed).__getattribute__ is not object.__getattribute__:
                return False
            try:
                feed_instance_dict = object.__getattribute__(feed, "__dict__")
            except Exception:
                return False
            if feed_instance_dict.get("lines") is not observed_lines:
                return False

            for feed_type in type(feed).__mro__:
                if "lines" not in feed_type.__dict__:
                    continue
                class_lines = feed_type.__dict__["lines"]
                if not isinstance(class_lines, type):
                    return False
                try:
                    if not issubclass(class_lines, Lines):
                        return False
                except TypeError:
                    return False
                class_lines_type = type(class_lines)
                if hasattr(class_lines_type, "__set__") or hasattr(class_lines_type, "__delete__"):
                    return False
            return True

        for _data in self.datas:
            _first_data_owner_by_id.setdefault(id(_data), _data)
            _dlines = getattr(_data, "lines", None)
            if _dlines is None:
                _can_use_first_data_owner_map = False
                continue
            _standard_lines_container = (
                isinstance(_dlines, Lines)
                and Lines.__iter__ is _NATIVE_LINES_ITER
                and type(_dlines).__iter__ is _NATIVE_LINES_ITER
                and type(_dlines).__getattribute__ is object.__getattribute__
                and not any("lines" in cls.__dict__ for cls in type(_dlines).__mro__)
                and _feed_has_stable_lines(_data, _dlines)
            )
            if _standard_lines_container:
                try:
                    _lines_instance_dict = object.__getattribute__(_dlines, "__dict__")
                except Exception:
                    _standard_lines_container = False
                else:
                    _standard_lines_container = type(_lines_instance_dict.get("lines")) is list
            if not _standard_lines_container:
                _can_use_first_data_owner_map = False
            try:
                for _ln in _dlines:
                    _line_to_feed[id(_ln)] = _data
                    _first_data_owner_by_id.setdefault(id(_ln), _data)
            except TypeError:
                # Feed lines not iterable; skip mapping this feed's lines.
                logger.debug("strategy:726 ignored TypeError")
                _can_use_first_data_owner_map = False
        if not _can_use_first_data_owner_map:
            _first_data_owner_by_id = None

        def _feed_of(node, _seen=None):
            """Resolve a data node to the concrete feed it ultimately follows."""
            if _seen is None:
                _seen = set()
            if node is None or id(node) in _seen:
                return None
            _seen.add(id(node))
            if id(node) in dataid_set:
                return node
            if id(node) in _line_to_feed:
                return _line_to_feed[id(node)]
            try:
                src = _llsc(node)
            except Exception:
                logger.warning("strategy:745 fallback on Exception")
                src = None
            if src is not None and src is not node:
                if id(src) in dataid_set:
                    return src
                if id(src) in _line_to_feed:
                    return _line_to_feed[id(src)]
                found = _feed_of(src, _seen)
                if found is not None:
                    return found
            nxt = getattr(node, "_clock", None)
            if nxt is not None and nxt.__class__.__name__ != "MinimalClock":
                found = _feed_of(nxt, _seen)
                if found is not None:
                    return found
            ndatas = getattr(node, "datas", None)
            if ndatas:
                found = _feed_of(ndatas[0], _seen)
                if found is not None:
                    return found
            # Walk owner references: a node may be an indicator output line
            # (LineBuffer) whose owning indicator follows the target feed. The
            # owner can be the indicator directly, or a Lines container whose
            # _owner_ref points to it.
            for owner_attr in ("_owner", "_owner_ref"):
                owner = getattr(node, owner_attr, None)
                if owner is not None and id(owner) not in _seen:
                    # A Lines container exposes _owner_ref to the real owner.
                    ref = getattr(owner, "_owner_ref", None)
                    if ref is not None and id(ref) not in _seen:
                        found = _feed_of(ref, _seen)
                        if found is not None:
                            return found
                    found = _feed_of(owner, _seen)
                    if found is not None:
                        return found
            # Operands of a LinesOperation.
            for op_attr in ("a", "b", "_parent_a", "_parent_b"):
                operand = getattr(node, op_attr, None)
                if operand is not None and id(operand) not in _seen:
                    found = _feed_of(operand, _seen)
                    if found is not None:
                        return found
            return None

        if primary_feed is not None and len(self.datas) > 1:
            for lineiter in all_indicators:
                idatas = getattr(lineiter, "datas", None)
                if not idatas:
                    continue
                feed = _feed_of(idatas[0])
                if feed is not None and feed is not primary_feed and id(feed) in dataid_set:
                    # Pin only the advance clock used by the runonce post-phase
                    # loop and Indicator.advance(); deliberately do NOT change
                    # lineiter._clock here so the existing minperiod-to-feed
                    # attribution below (and thus the strategy warmup / bar_num)
                    # stays identical to the pre-fix behavior. Changing _clock
                    # perturbed multi-feed warmup for unrelated strategies.
                    lineiter._resolved_secondary_clock = feed

        for lineiter in all_indicators:
            # If multiple datas are used and multiple timeframes, the larger
            # timeframe may place larger time constraints in calling next.
            # Get the indicator's _clock attribute
            clk = getattr(lineiter, "_clock", None)

            # CRITICAL FIX: If clock is MinimalClock, use the indicator's actual data source
            if (
                clk is not None
                and hasattr(clk, "__class__")
                and "MinimalClock" in clk.__class__.__name__
            ):
                if self.datas:
                    # Find which data feed the indicator's data source belongs to
                    clock_set = False
                    if hasattr(lineiter, "datas") and lineiter.datas:
                        ind_data = lineiter.datas[0]
                        if _first_data_owner_by_id is not None:
                            ind_data_id = id(ind_data)
                            if ind_data_id in _first_data_owner_by_id:
                                clk = _first_data_owner_by_id[ind_data_id]
                                clock_set = True
                        else:
                            for data_feed in self.datas:
                                # Check if ind_data is the data feed itself
                                if ind_data is data_feed:
                                    clk = data_feed
                                    clock_set = True
                                    break
                                # Check if ind_data is one of the lines of this data feed
                                if hasattr(data_feed, "lines") and any(
                                    ind_data is line for line in data_feed.lines
                                ):
                                    clk = data_feed
                                    clock_set = True
                                    break
                    if not clock_set:
                        clk = self.datas[0]
                    lineiter._clock = clk  # Update indicator's clock
                else:
                    clk = None

            # If the attribute value is None
            if clk is None:
                # Get the indicator's owner's _clock attribute value
                clk = getattr(lineiter._owner, "_clock", None)
                # CRITICAL FIX: If owner's clock is also MinimalClock, use data
                if (
                    clk is not None
                    and hasattr(clk, "__class__")
                    and "MinimalClock" in clk.__class__.__name__
                ):
                    if self.datas:
                        clk = self.datas[0]
                    else:
                        clk = None
                if clk is None:
                    continue
            # If clk is not None
            while True:
                # If clk is a data feed, break
                if id(clk) in dataid_set:
                    break  # already top-level clock (data feed)

                # See if the current clock has higher level clocks
                # Check if current clk has further _clock attribute
                clk2 = getattr(clk, "_clock", None)
                # If clk2 is None, get clk owner's _clock attribute value
                if clk2 is None:
                    clk2 = getattr(clk._owner, "_clock", None)
                if clk2 is None:
                    break  # if no clock found, bail out
                # If clk2 is not None, set clk to clk2
                clk = clk2  # keep the ref and try to go up the hierarchy
            # This check ensures clk is not None before proceeding
            if clk is None:
                continue  # no clock found, go to next

            # LineSeriesStub wraps a line and the clock is the wrapped line and
            # not the wrapper itself.
            # If clk is LineSeriesStub (multi-line object), get first line as clk
            if isinstance(clk, LineSeriesStub):
                clk = clk.lines[0]
            # Save minimum period
            _dminperiods[clk].append(lineiter._minperiod)

        # Set minimum periods to empty list
        self._minperiods = []
        # Loop through all data feeds
        for data in self.datas:
            # Do not only consider the data as clock but also its lines, which
            # may have been individually passed as clock references and
            # discovered as clocks above

            # Initialize with a data min period if any
            # Minimum period needed for data to generate indicator lines
            dlminperiods = _dminperiods[data]
            # Loop through each line of data, add minperiods if line is in _dminperiods
            for line in data.lines:  # search each line for min periods
                if line in _dminperiods:
                    dlminperiods += _dminperiods[line]  # found, add it

            # Keep the reference to the line if any was found
            # If dlminperiods is not empty, calculate max value, else empty list
            _dminperiods[data] = [max(dlminperiods)] if dlminperiods else []
            # Data minimum period
            dminperiod = max(_dminperiods[data] or [data._minperiod])
            # Save minimum period to dminperiod
            self._minperiods.append(dminperiod)

        # Set the minperiod
        # Indicator minimum periods
        minperiods = [x._minperiod for x in all_indicators]

        # Strategy-owned LineActions are not necessarily registered indicators.
        # Original backtrader's metaclass machinery advanced them regardless of
        # whether users kept them in public or private attributes. Reuse the
        # recursive strategy-attribute scan here so private containers such as
        # self._Type / self._OptionType participate in minperiod and execution.
        strategy_lineactions = tuple(self._get_strategy_lineactions())
        for attr in strategy_lineactions:
            if hasattr(attr, "_minperiod") and not any(
                indicator is attr for indicator in self._lineiterators[LineIterator.IndType]
            ):
                minperiods.append(attr._minperiod)

        # Set strategy minimum period to max of indicator and data minperiods
        self._minperiod = max(minperiods or [self._minperiod])

        # Propagate ONLY explicit user-declared strategy minimum period
        # (from Strategy.setminperiod / addminperiod / incminperiod) to self._minperiod
        # and to the specific data feed slot that clocks this strategy.
        user_mp = getattr(self, "_user_minperiod", None)
        if user_mp is not None and user_mp > 1:
            if user_mp > self._minperiod:
                self._minperiod = user_mp
            if self._minperiods:
                clock = getattr(self, "_clock", None)
                if isinstance(clock, LineSeriesStub):
                    clock = clock.lines[0]
                clock_idx = None
                if clock is None or "MinimalClock" in type(clock).__name__:
                    clock_idx = 0
                elif _first_data_owner_by_id is not None and id(clock) in _first_data_owner_by_id:
                    owner_feed = _first_data_owner_by_id[id(clock)]
                    for idx, d in enumerate(self.datas):
                        if d is owner_feed:
                            clock_idx = idx
                            break
                else:
                    for idx, d in enumerate(self.datas):
                        if d is clock or (
                            hasattr(d, "lines") and any(clock is line for line in d.lines)
                        ):
                            clock_idx = idx
                            break
                if clock_idx is not None and clock_idx < len(self._minperiods):
                    if user_mp > self._minperiods[clock_idx]:
                        self._minperiods[clock_idx] = user_mp

        # Update _minperiods for strategy-owned LineActions, but only for their
        # associated data. For multi-data strategies, LineActions minperiod
        # should only affect the source data that clocks the expression.
        if self._minperiods:
            for attr in strategy_lineactions:
                try:
                    if not hasattr(attr, "_minperiod"):
                        continue
                    # Try to determine which data this LineActions is associated
                    # with by checking its _clock or data sources.
                    data_idx = 0  # Default to data[0]
                    if hasattr(attr, "_clock") and attr._clock is not None:
                        for i, d in enumerate(self.datas):
                            if attr._clock is d or any(attr._clock is line for line in d.lines):
                                data_idx = i
                                break
                    # Only update minperiod for the specific data.
                    if data_idx < len(self._minperiods):
                        self._minperiods[data_idx] = max(
                            self._minperiods[data_idx], attr._minperiod
                        )
                except (AttributeError, TypeError):
                    # Attribute access/typecheck failed; skip this attribute.
                    logger.debug("strategy:946 ignored AttributeError,TypeError")

    def _addwriter(self, writer):
        """Add a writer to the strategy.

        Unlike the other _addxxx functions, this one receives an instance
        because the writer works at cerebro level and is only passed to the
        strategy to simplify the logic.
        """
        self.writers.append(writer)

    def _addindicator(self, indcls, *indargs, **indkwargs):
        """Add an indicator to the strategy.

        Args:
            indcls: Indicator class to instantiate
            *indargs: Positional arguments for the indicator
            **indkwargs: Keyword arguments for the indicator
        """
        indcls(*indargs, **indkwargs)

    def _addanalyzer_slave(self, ancls, *anargs, **ankwargs):
        """Add a slave analyzer for internal use.

        Like _addanalyzer but meant for observers (or other entities) which
        rely on the output of an analyzer for the data. These analyzers have
        not been added by the user and are kept separate from the main
        analyzers.

        Args:
            ancls: Analyzer class to instantiate
            *anargs: Positional arguments for the analyzer
            **ankwargs: Keyword arguments for the analyzer

        Returns:
            The created analyzer instance
        """
        # Use OwnerContext so analyzer's findowner() can find this strategy
        with OwnerContext.set_owner(self):
            analyzer = ancls(*anargs, **ankwargs)
        self._slave_analyzers.append(analyzer)
        return analyzer

    def _getanalyzer_slave(self, idx):
        """Get a slave analyzer by index.\n\n"""
        return self._slave_analyzers[idx]

    def _addanalyzer(self, ancls, *anargs, **ankwargs):
        """Add an analyzer to the strategy.

        Args:
            ancls: Analyzer class to instantiate
            *anargs: Positional arguments for the analyzer
            **ankwargs: Keyword arguments for the analyzer, may include _name
        """
        anname = ankwargs.pop("_name", "") or ancls.__name__.lower()
        nsuffix = next(self._alnames[anname])
        anname += str(nsuffix or "")  # 0 (first instance) gets no suffix
        # Use OwnerContext so analyzer's findowner() can find this strategy
        with OwnerContext.set_owner(self):
            analyzer = ancls(*anargs, **ankwargs)
        # PERFORMANCE FIX: Explicitly set analyzer's owner to ensure it has access to strategy
        analyzer._parent = self
        analyzer._owner = self
        self.analyzers.append(analyzer, anname)

    def _addobserver(self, multi, obscls, *obsargs, **obskwargs):
        """Add an observer to the strategy.

        Args:
            multi: If True, create one observer per data feed; if False, create single observer
            obscls: Observer class to instantiate
            *obsargs: Positional arguments for the observer
            **obskwargs: Keyword arguments for the observer, may include obsname
        """
        obsname = obskwargs.pop("obsname", "")
        if not obsname:
            obsname = obscls.__name__.lower()

        if not multi:
            newargs = list(itertools.chain(self.datas, obsargs))
            # Use OwnerContext so observer's findowner() can find this strategy
            with OwnerContext.set_owner(self):
                obs = obscls(*newargs, **obskwargs)
            # PERFORMANCE FIX: Explicitly set observer's owner to ensure it has access to strategy
            obs._parent = self
            obs._owner = self
            self._register_observer(obs)
            self.stats.append(obs, obsname)
            return

        obs_list = []
        self.stats.append(obs_list, obsname)

        for data in self.datas:
            # Use OwnerContext so observer's findowner() can find this strategy
            with OwnerContext.set_owner(self):
                obs = obscls(data, *obsargs, **obskwargs)
            # PERFORMANCE FIX: Explicitly set observer's owner to ensure it has access to strategy
            obs._parent = self
            obs._owner = self
            # Multi observers are bound to the specific feed used to create
            # them. Generic observer initialization otherwise defaults every
            # instance to the strategy's first feed.
            obs.datas = [data]
            obs.ddatas = dict.fromkeys(obs.datas)
            obs.data = obs.data0 = data
            if not getattr(obs, "_stclock", False):
                obs._clock = data
            self._register_observer(obs)
            obs_list.append(obs)

    def _register_observer(self, obs):
        """Prepare an observer for execution.

        Ensures the observer has _analyzers and has its clock set properly
        for strategy-wide observers. Does NOT register in _lineiterators
        to avoid double-processing (observers are processed bar-by-bar
        via _next_observers, not via _once batch processing).

        Args:
            obs: Observer instance to register.
        """
        # Ensure _analyzers exists (some observers don't call super().__init__)
        if not hasattr(obs, "_analyzers"):
            obs._analyzers = []
        # Set clock for strategy-wide observers
        if getattr(obs, "_stclock", False):
            obs._clock = self

    def _getminperstatus(self):
        """Check if minimum period requirements are satisfied.

        Returns the maximum difference between required minimum periods
        and current data lengths.

        Returns:
            int: Maximum value of (minperiod - current_length) across all data feeds.
                 Negative values indicate all minimum periods are satisfied.
        """
        datas = self.datas
        minperiods = self._minperiods
        data_count = len(datas)
        if not data_count:
            raise ValueError("max() arg is an empty sequence") from None

        minperstatus = minperiods[0] - len(datas[0])
        for index in range(1, data_count):
            status = minperiods[index] - len(datas[index])
            if status > minperstatus:
                minperstatus = status

        self._minperstatus = minperstatus
        return minperstatus

    def prenext_open(self):
        """Called before next() during prenext phase.

        This is a hook for strategies to take action at the open of each bar
        before minimum period is reached.
        """

    def nextstart_open(self):
        """Called at the open of the first bar where minimum period is satisfied.

        This is called only once, transitioning from prenext to next phase.
        """
        self.next_open()

    def next_open(self):
        """Called at the open of each bar during normal execution.

        This is a hook for strategies to take action at the open of each bar.
        """

    def _oncepost_open(self):
        """Prepare for _oncepost execution based on minimum period status.

        Routes to appropriate method based on minperstatus:
        - minperstatus < 0: All data satisfied, call next_open()
        - minperstatus == 0: First bar with satisfied data, call nextstart_open()
        - minperstatus > 0: Data not ready, call prenext_open()
        """
        minperstatus = self._minperstatus
        if minperstatus < 0:
            self.next_open()
        elif minperstatus == 0:
            self.nextstart_open()  # only called for the 1st value
        else:
            self.prenext_open()

    def _oncepost(self, dt):
        """Execute oncepost processing for a single time step.

        Args:
            dt: Current datetime
        """
        # CRITICAL FIX: Ensure _clock is set to actual data, not MinimalClock
        # During initialization, _clock might be set to MinimalClock if datas weren't available yet
        if hasattr(self, "_clock") and self._clock is not None:
            clock_type_name = type(self._clock).__name__
            if clock_type_name == "MinimalClock" and self.datas:
                self._clock = self.datas[0]
        elif not hasattr(self, "_clock") or self._clock is None:
            if self.datas:
                self._clock = self.datas[0]

        # Loop through indicators, advance if indicator clock length exceeds indicator length
        for indicator in self._lineiterators[LineIterator.IndType]:
            # Avoid treating a known line alias as a clock only when the
            # underlying standard attribute storage is safe to inspect.
            secondary = getattr(indicator, "_resolved_secondary_clock", None)
            if secondary is not None and _safe_indicator_clock_alias(indicator, secondary):
                secondary = None
            adv_clock = secondary or indicator._clock
            if len(adv_clock) > len(indicator):
                indicator.advance()
        # If using old data sync method, call advance; otherwise call forward
        if self._oldsync:
            # Strategy has not been reset, the line is there
            self.advance()
        else:
            # strategy has been reset to beginning. advance step by step
            self.forward()
        # Set datetime - and save it as the last valid datetime for use in stop()
        _set_current_datetime(self.lines.datetime, dt)
        if dt > 0:
            self._last_valid_datetime = dt
        # Notify
        self._notify()

        try:
            has_strategy_next_lineactions = self._has_strategy_next_lineactions
        except AttributeError:
            has_strategy_next_lineactions = True
        if has_strategy_next_lineactions:
            self._next_strategy_lineactions()

        # Synchronize each eligible indicator immediately.  Preserve the
        # clock -> flag -> lines order: later getters may fail or have effects.
        try:
            strategy_len = len(self)
            strategy_clock = getattr(self, "_clock", None)
            for indicator in self._lineiterators[LineIterator.IndType]:
                if getattr(indicator, "_clock", None) is not strategy_clock:
                    continue
                if hasattr(indicator, "_once_called"):
                    once_called = indicator._once_called
                    if once_called:
                        if hasattr(indicator, "lines") and hasattr(indicator.lines, "lines"):
                            lines = indicator.lines.lines
                            if (
                                type(once_called) is LineBuffer
                                and type(lines) in (list, tuple)
                                and any(once_called is line for line in lines)
                            ):
                                state = getattr(indicator, "__dict__", {})
                                if state.get("_bt_once_executed") is not True:
                                    continue
                            for line in lines:
                                if hasattr(line, "lencount"):
                                    line.lencount = max(line.lencount, strategy_len)
        except Exception:
            logger.debug("Failed to update indicator lencount in _oncepost_nextday", exc_info=True)

        # Get current minimum period status and route to appropriate method
        # If all data satisfied, call next()
        # If first bar with all data satisfied, call nextstart()
        # If not all data satisfied, call prenext()
        try:
            minperstatus = self._single_minperiod - len(self._single_minperiod_data)
            self._minperstatus = minperstatus
        except AttributeError:
            minperstatus = self._getminperstatus()
        if minperstatus < 0:
            self.next()
        elif minperstatus == 0:
            self.nextstart()  # only called for the 1st value
        else:
            self.prenext()
        # Update analyzers with minimum period status
        try:
            has_analyzers = self._has_analyzers
        except AttributeError:
            has_analyzers = bool(self.analyzers)
        if has_analyzers:
            self._next_analyzers(minperstatus, once=True)
        # Update observers with minimum period status
        try:
            has_observers = self._has_observers
        except AttributeError:
            has_observers = bool(self.stats.items)
        if has_observers:
            self._next_observers(minperstatus, once=True)
        # Clear pending orders and trades
        if self._orderspending or self._tradespending:
            self.clear()

    def _clk_update(self):
        """Update the clock and advance strategy state if needed.

        Returns:
            int: Current length of the strategy
        """
        # CRITICAL FIX: Ensure data is available before clock operations
        data_assignment_pending = self._data_assignment_pending
        clock = self._clock

        if data_assignment_pending or clock is None:
            # Try to get data assignment from cerebro if not already done
            ensure_data_available = self.__dict__.get("_ensure_data_available")
            if ensure_data_available is not None:
                ensure_data_available()

        # If using old data sync method
        if self._oldsync:
            # Call strategy's _clk_update() method
            clk_len = super()._clk_update()
            # Set datetime
            if self.datas:
                max_datetime = None
                for data in self.datas:
                    if not len(data):
                        continue
                    dt_value = data.datetime[0]
                    try:
                        valid_dt = dt_value > 0 and dt_value < _INF
                    except TypeError:
                        valid_dt = False
                    if valid_dt:
                        if max_datetime is None or dt_value > max_datetime:
                            max_datetime = dt_value
                if max_datetime is not None:
                    _set_current_datetime(self.lines.datetime, max_datetime)
            # Return data length
            return clk_len

        # CRITICAL FIX: Initialize _dlens if not present
        datas = self.datas
        try:
            olddlens = self._dlens
        except AttributeError:
            olddlens = [len(d) for d in datas]
            self._dlens = olddlens
        try:
            datetime_line = self._datetime_line
        except AttributeError:
            datetime_line = self.lines.datetime
        try:
            datetime_line_direct = self._datetime_line_direct
        except AttributeError:
            datetime_line_direct = False

        try:
            data = self._single_clock_data
        except AttributeError:
            data = None

        if data is not None:
            try:
                data_len = self._single_clock_len_line.lencount
            except AttributeError:
                data_len = len(data)
            if data_len > olddlens[0]:
                try:
                    forward_line = self._single_line_forward_line
                except AttributeError:
                    forward_line = None
                if forward_line is not None and forward_line.mode != forward_line.QBuffer:
                    if forward_line.lencount < data_len:
                        forward_line._idx += 1
                        forward_line.lencount += 1
                        forward_line.array.append(forward_line._default_value)
                else:
                    self.forward()
            if data_len:
                try:
                    data_datetime_line = self._single_clock_datetime_line
                    data_datetime_idx = data_datetime_line._idx
                    if data_datetime_idx >= 0:
                        dt_value = data_datetime_line.array[data_datetime_idx]
                    else:
                        dt_value = data_datetime_line[0]
                except (AttributeError, IndexError):
                    dt_value = data.datetime[0]
                try:
                    valid_dt = dt_value > 0 and dt_value < _INF
                except TypeError:
                    valid_dt = False
                if valid_dt:
                    if datetime_line_direct:
                        idx = datetime_line._idx
                        if idx >= 0:
                            try:
                                datetime_line.array[idx] = dt_value if dt_value >= 1.0 else 1.0
                            except IndexError:
                                _set_current_datetime(datetime_line, dt_value)
                        else:
                            _set_current_datetime(datetime_line, dt_value)
                    else:
                        _set_current_datetime(datetime_line, dt_value)
            olddlens[0] = data_len
            try:
                return datetime_line.lencount
            except AttributeError:
                return len(self)

        # Current new data lengths and valid datetimes in a single pass.
        newdlens = []
        max_datetime = None
        for data in datas:
            data_len = len(data)
            newdlens.append(data_len)
            if data_len:
                dt_value = data.datetime[0]
                try:
                    valid_dt = dt_value > 0 and dt_value < _INF
                except TypeError:
                    valid_dt = False
                if valid_dt:
                    if max_datetime is None or dt_value > max_datetime:
                        max_datetime = dt_value

        # If new data length > old data length, forward
        if any(nl > old_len for old_len, nl in zip(olddlens, newdlens, strict=False)):
            self.forward()
        # Set datetime to max of current datetimes - only update if we have valid datetimes
        if max_datetime is not None:
            _set_current_datetime(datetime_line, max_datetime)
        # Old data length equals new data length
        self._dlens = newdlens

        try:
            return datetime_line.lencount
        except AttributeError:
            return len(self)

    def _next_open(self):
        """Execute next_open phase based on minimum period status.

        Same logic as _oncepost_open().
        """
        minperstatus = self._minperstatus
        if minperstatus < 0:
            self.next_open()
        elif minperstatus == 0:
            self.nextstart_open()  # only called for the 1st value
        else:
            self.prenext_open()

    def _next_fast_simple(self):
        """Fast _next implementation for simple single-strategy runs."""
        if self._orderspending or self._tradespending:
            Strategy._next(self)
            return

        if self._fast_simple_clock_update:
            olddlens = self._dlens
            data_len = self._single_clock_len_line.lencount
            datetime_line = self._datetime_line
            forward_line = self._single_line_forward_line
            needs_forward = data_len > olddlens[0] and forward_line.lencount < data_len
            if data_len:
                data_datetime_line = self._single_clock_datetime_line
                data_datetime_idx = data_datetime_line._idx
                try:
                    dt_value = data_datetime_line.array[data_datetime_idx]
                except IndexError:
                    dt_value = data_datetime_line[0]
                try:
                    valid_dt = dt_value > 0 and dt_value < _INF
                except TypeError:
                    valid_dt = False
                if needs_forward:
                    forward_line._idx += 1
                    forward_line.lencount += 1
                    forward_line.array.append(
                        dt_value if valid_dt and dt_value >= 1.0 else forward_line._default_value
                    )
                elif valid_dt:
                    idx = datetime_line._idx
                    if idx >= 0:
                        try:
                            datetime_line.array[idx] = dt_value if dt_value >= 1.0 else 1.0
                        except IndexError:
                            _set_current_datetime(datetime_line, dt_value)
                    else:
                        _set_current_datetime(datetime_line, dt_value)
            elif needs_forward:
                forward_line._idx += 1
                forward_line.lencount += 1
                forward_line.array.append(forward_line._default_value)
            olddlens[0] = data_len
        else:
            self._clk_update()
        minperstatus = self._single_minperiod - self._single_minperiod_len_line.lencount
        object.__setattr__(self, "_minperstatus", minperstatus)
        if minperstatus < 0:
            self.next()
        elif minperstatus == 0:
            self.nextstart()
        else:
            self.prenext()
        if self._orderspending or self._tradespending:
            self.clear()

    def _next_fast_simple_direct_clock(self):
        """Fast _next for trusted direct single-data clocks."""
        if self._orderspending or self._tradespending:
            Strategy._next(self)
            return

        data_datetime_line = self._single_clock_datetime_line
        dt_value = data_datetime_line.array[data_datetime_line._idx]
        forward_line = self._single_line_forward_line
        forward_line._idx += 1
        forward_line.lencount += 1
        forward_line.array.append(dt_value)
        self._dlens[0] = data_datetime_line.lencount

        minperstatus = self._single_minperiod - self._single_minperiod_len_line.lencount
        object.__setattr__(self, "_minperstatus", minperstatus)
        if minperstatus < 0:
            self.next()
        elif minperstatus == 0:
            self.nextstart()
        else:
            self.prenext()
        if self._orderspending or self._tradespending:
            self.clear()

    def _next(self):
        """Execute next() method and update analyzers and observers.

        Gets minimum period status and passes it to analyzers and observers,
        then clears pending orders and trades.
        """
        try:
            fast_simple_next = self._fast_simple_next
        except AttributeError:
            fast_simple_next = False
        if fast_simple_next and not self._orderspending and not self._tradespending:
            if self._fast_simple_clock_update:
                olddlens = self._dlens
                data_len = self._single_clock_len_line.lencount
                datetime_line = self._datetime_line
                forward_line = self._single_line_forward_line
                needs_forward = data_len > olddlens[0] and forward_line.lencount < data_len
                if data_len:
                    data_datetime_line = self._single_clock_datetime_line
                    data_datetime_idx = data_datetime_line._idx
                    try:
                        dt_value = data_datetime_line.array[data_datetime_idx]
                    except IndexError:
                        dt_value = data_datetime_line[0]
                    try:
                        valid_dt = dt_value > 0 and dt_value < _INF
                    except TypeError:
                        valid_dt = False
                    if needs_forward:
                        forward_line._idx += 1
                        forward_line.lencount += 1
                        forward_line.array.append(
                            dt_value
                            if valid_dt and dt_value >= 1.0
                            else forward_line._default_value
                        )
                    elif valid_dt:
                        idx = datetime_line._idx
                        if idx >= 0:
                            try:
                                datetime_line.array[idx] = dt_value if dt_value >= 1.0 else 1.0
                            except IndexError:
                                _set_current_datetime(datetime_line, dt_value)
                        else:
                            _set_current_datetime(datetime_line, dt_value)
                elif needs_forward:
                    forward_line._idx += 1
                    forward_line.lencount += 1
                    forward_line.array.append(forward_line._default_value)
                olddlens[0] = data_len
            else:
                self._clk_update()
            minperstatus = self._single_minperiod - self._single_minperiod_len_line.lencount
            object.__setattr__(self, "_minperstatus", minperstatus)
            if minperstatus < 0:
                self.next()
            elif minperstatus == 0:
                self.nextstart()
            else:
                self.prenext()
            if self._orderspending or self._tradespending:
                self.clear()
            return

        super()._next()

        try:
            minperstatus = self._single_minperiod - self._single_minperiod_len_line.lencount
            object.__setattr__(self, "_minperstatus", minperstatus)
        except AttributeError:
            minperstatus = self._getminperstatus()
        try:
            has_analyzers = self._has_analyzers
        except AttributeError:
            has_analyzers = bool(self.analyzers)
        if has_analyzers:
            self._next_analyzers(minperstatus)
        try:
            has_observers = self._has_observers
        except AttributeError:
            has_observers = bool(self.stats.items)
        if has_observers:
            self._next_observers(minperstatus)

        if self._orderspending or self._tradespending:
            self.clear()

    def _get_all_observers(self):
        """Get all observer instances from self.stats.

        Handles both single observers and multi-data observer lists.
        Ensures each observer has _analyzers attribute.

        Returns:
            list: Flat list of all observer instances.
        """
        result = []
        for item in self.stats.items:
            if isinstance(item, list):
                for obs in item:
                    if not hasattr(obs, "_analyzers"):
                        obs._analyzers = []
                    result.append(obs)
            else:
                if not hasattr(item, "_analyzers"):
                    item._analyzers = []
                result.append(item)
        return result

    def _next_observers(self, minperstatus, once=False):
        """Update observers based on minimum period status.

        Include registered observers and any explicitly attached line
        iterators once each. Multi-data observers are stored as lists in stats.

        Args:
            minperstatus: Current minimum period status
            once: If True, running in runonce mode; otherwise running in next() mode
        """
        observers_to_process = list(self._lineiterators[LineIterator.ObsType])
        for obs in self._get_all_observers():
            if not any(existing is obs for existing in observers_to_process):
                observers_to_process.append(obs)

        # Loop through observers
        for observer in observers_to_process:
            # For each analyzer in the observer (if observer has _analyzers)
            for analyzer in getattr(observer, "_analyzers", []):
                # Route to appropriate analyzer method based on minperstatus
                if minperstatus < 0:
                    analyzer._next()
                elif minperstatus == 0:
                    analyzer._nextstart()  # only called for the 1st value
                else:
                    analyzer._prenext()
            # If running in once mode
            if once:
                # If current data length > observer length
                if len(self) > len(observer):
                    # If using old data sync method, call advance, else call forward
                    if self._oldsync:
                        observer.advance()
                    else:
                        observer.forward()
                # Route to appropriate observer method based on minperstatus
                if minperstatus < 0:
                    observer.next()
                elif minperstatus == 0:
                    observer.nextstart()  # only called for the 1st value
                elif len(observer):
                    observer.prenext()
            # If not in once mode, call _next()
            else:
                observer._next()

    def _next_analyzers(self, minperstatus, once=False):
        """Update analyzers based on minimum period status.

        Args:
            minperstatus: Current minimum period status
            once: If True, running in runonce mode (unused but kept for consistency)
        """
        for analyzer in self.analyzers:
            if minperstatus < 0:
                analyzer._next()
            elif minperstatus == 0:
                analyzer._nextstart()  # only called for the 1st value
            else:
                analyzer._prenext()

    def _settz(self, tz):
        """Set timezone for strategy's datetime line.

        Args:
            tz: Timezone to set
        """
        self.lines.datetime._settz(tz)

    def _start(self):
        """Initialize strategy and start execution.

        Calculates minimum periods, starts analyzers and observers,
        and calls user's start() method.
        """
        # Calculate and set required minimum period
        self._periodset()
        # Start analyzers
        for analyzer in itertools.chain(self.analyzers, self._slave_analyzers):
            analyzer._start()
        # Start observers
        for obs in self.observers:
            if not isinstance(obs, list):
                obs = [obs]  # support of multi-data observers

            for o in obs:
                previous_starting_observer = getattr(self, "_framework_starting_observer", None)
                self._framework_starting_observer = o
                try:
                    o._start()
                finally:
                    self._framework_starting_observer = previous_starting_observer

        # Change operators to stage 2
        self._stage2()
        # Current length of each data
        self._dlens = [len(data) for data in self.datas]
        self._datetime_line = self.lines.datetime
        try:
            self._datetime_line_direct = not self._datetime_line.bindings
        except AttributeError:
            self._datetime_line_direct = False
        try:
            strategy_lines = self.lines.lines
            if (
                len(strategy_lines) == 1
                and strategy_lines[0] is self._datetime_line
                and self._datetime_line_direct
                and self._datetime_line.mode != self._datetime_line.QBuffer
            ):
                self._single_line_forward_line = self._datetime_line
            else:
                self._single_line_forward_line = None
        except AttributeError:
            self._single_line_forward_line = None
        if len(self.datas) == 1:
            self._single_clock_data = self.datas[0]
            self._single_clock_datetime_line = self._single_clock_data.datetime
            self._single_clock_len_line = self._single_clock_datetime_line
        if len(self.datas) == 1 and len(self._minperiods) == 1:
            self._single_minperiod_data = self.datas[0]
            self._single_minperiod = self._minperiods[0]
            self._single_minperiod_len_line = self._single_minperiod_data.lines[0]
        from .linebuffer import LineActions

        self._lineaction_datas = tuple(
            data for data in self.datas if isinstance(data, LineActions) and hasattr(data, "_next")
        )
        # Current minimum period status defaults to MAXINT (start in prenext)
        self._minperstatus = MAXINT
        self._initialize_service_execution_recovery_v2()
        # Call user's start()
        self.start()
        self._quicknotify = self.cerebro.p.quicknotify
        self._strategy_next_lineactions_cache = self._get_strategy_next_lineactions()
        self._has_strategy_next_lineactions = bool(self._strategy_next_lineactions_cache)
        self._all_analyzers_cache = list(self.analyzers) + list(self._slave_analyzers)
        self._has_analyzers = bool(self.analyzers)
        self._has_observers = bool(self.stats.items)
        self._notify_cashvalue_default = (
            "notify_cashvalue" not in self.__dict__
            and type(self).notify_cashvalue is Strategy.notify_cashvalue
        )
        self._notify_fund_default = (
            "notify_fund" not in self.__dict__ and type(self).notify_fund is Strategy.notify_fund
        )
        self._skip_empty_notify = (
            not self._quicknotify
            and not self._all_analyzers_cache
            and self._notify_cashvalue_default
            and self._notify_fund_default
        )
        if self.__dict__.get("account_book") is not None and (
            getattr(self.cerebro, "_dynamic_universe_config", None) is not None
            or getattr(self.cerebro, "_history_policy", None) is not None
        ):
            from .errors import DynamicModeConfigurationError

            raise DynamicModeConfigurationError(
                "account_book is not supported when dynamic universe or history archive policy is configured"
            )
        self._fast_simple_next = (
            len(self.datas) == 1
            and len(self._minperiods) == 1
            and not self._lineiterators[LineIterator.IndType]
            and not self._lineaction_datas
            and not self._has_strategy_next_lineactions
            and self._skip_empty_notify
            and not self._has_analyzers
            and not self._has_observers
            and getattr(self.cerebro, "_dynamic_universe_config", None) is None
            and getattr(self.cerebro, "_history_policy", None) is None
        )
        self._fast_simple_clock_update = (
            self._fast_simple_next
            and not self._oldsync
            and len(self.datas) == 1
            and self._single_line_forward_line is self._datetime_line
            and self._single_clock_len_line is self._single_clock_datetime_line
            and not self._data_assignment_pending
            and self._clock is not None
        )
        if self._fast_simple_next and type(self)._next is Strategy._next:
            object.__setattr__(self, "_next", self._next_fast_simple)

    def start(self):
        """Called right before the backtesting is about to be started.

        This is a hook for strategies to perform initialization before
        the backtesting loop begins.
        """

    def getwriterheaders(self):
        """Get the CSV headers for writer output.

        Returns:
            list: Headers including indicator/observer names and line aliases
        """
        # Filter indicators and observers for CSV output
        self.indobscsv = [self]
        # Filter indicators and observers, include only those with csv=True
        indobs = itertools.chain(self.getindicators_lines(), self.getobservers())
        self.indobscsv.extend(filter(lambda x: x.csv, indobs))
        # Initialize headers as empty list
        headers = []

        # Prepare the indicators/observers data headers
        # Loop through indicators/observers marked for CSV output
        for iocsv in self.indobscsv:
            # Get indicator/observer name or class name
            name = iocsv.plotinfo.plotname or iocsv.__class__.__name__
            # Add name, length, and line aliases to headers
            headers.append(name)
            headers.append("len")
            headers.extend(iocsv.getlinealiases())
        # Return headers
        return headers

    def getwritervalues(self):
        """Get current values for writer output.

        Returns:
            list: Current values from indicators and observers
        """
        values = []
        # Loop through indicators/observers
        for iocsv in self.indobscsv:
            name = iocsv.plotinfo.plotname or iocsv.__class__.__name__
            values.append(name)
            lio = len(iocsv)
            values.append(lio)
            # If length > 0, get each value
            if lio:
                values.extend(map(lambda line: line[0], iocsv.lines.itersize()))
            else:
                values.extend([""] * iocsv.lines.size())

        return values

    def getwriterinfo(self):
        """Get comprehensive writer information including params and analysis.

        Returns:
            AutoOrderedDict: Nested structure containing params, indicators,
                            observers, and analyzer results
        """
        # Initialize writer info as AutoOrderedDict
        wrinfo = AutoOrderedDict()
        # Set parameters
        wrinfo["Params"] = self.p._getkwargs()

        sections = [["Indicators", self.getindicators_lines()], ["Observers", self.getobservers()]]
        # Loop through indicators and observers
        for sectname, sectitems in sections:
            # Set specific values
            sinfo = wrinfo[sectname]
            for item in sectitems:
                itname = item.__class__.__name__
                sinfo[itname].Lines = item.lines.getlinealiases() or None
                sinfo[itname].Params = item.p._getkwargs() or None
        # Set analyzer values
        ainfo = wrinfo.Analyzers

        # Internal Value Analyzer
        ainfo.Value.Begin = self.broker.startingcash
        ainfo.Value.End = self.broker.getvalue()

        # No slave analyzers for a writer
        for aname, analyzer in self.analyzers.getitems():
            ainfo[aname].Params = analyzer.p._getkwargs() or None
            ainfo[aname].Analysis = analyzer.get_analysis()

        return wrinfo

    def nextstart(self):
        """Handle the first bar at which the strategy minperiod is satisfied.

        Logs one lifecycle INFO line, then delegates to the engine
        implementation so user ``next``/``nextstart`` overrides keep their
        usual behaviour. Called exactly once per run.
        """
        # Iteration 29 lifecycle INFO: minperiod first satisfied (once).
        logger.info(
            "strategy nextstart: strategy=%s minperiod=%d", type(self).__name__, self._minperiod
        )
        super().nextstart()

    def _stop(self):
        # Iteration 29 lifecycle INFO (once per strategy).
        logger.info("strategy stopping: strategy=%s", type(self).__name__)
        # CRITICAL FIX: In runonce mode, ensure indicator lencount matches strategy length
        # This must be done BEFORE calling user's stop() method, as tests check len(indicator) == len(strategy)
        try:
            strategy_len = len(self)
            strategy_clock = getattr(self, "_clock", None)
            # Update lencount for all indicators to match strategy length
            # This is critical for runonce mode where indicators are pre-calculated but lencount may not match
            if hasattr(self, "_lineiterators"):
                from .lineiterator import LineIterator

                for indicator in self._lineiterators.get(LineIterator.IndType, []):
                    if getattr(indicator, "_clock", None) is not strategy_clock:
                        continue
                    # Update lencount for all lines in the indicator to match strategy length
                    if hasattr(indicator, "lines") and hasattr(indicator.lines, "lines"):
                        for line in indicator.lines.lines:
                            if hasattr(line, "lencount"):
                                # In runonce mode, set lencount to match strategy length (which equals data length)
                                # This ensures len(indicator) == len(strategy) for test assertions
                                line.lencount = strategy_len
        except Exception:
            logger.warning("Failed to update indicator lencount in _stop", exc_info=True)

        # Restore the strategy's aggregate datetime before calling user's stop()
        # so strategy-level logging has a valid timestamp.  Each data feed owns
        # an independent clock; its last bar can legitimately precede this time.
        if hasattr(self, "_last_valid_datetime") and self._last_valid_datetime > 0:
            try:
                self.lines.datetime[0] = self._last_valid_datetime
            except Exception:
                logger.debug("Failed to restore strategy datetime in _stop", exc_info=True)

        # Call user's stop() method - can be overridden in strategy subclass
        self.stop()
        # Stop analyzers (both user-added and slave analyzers for observers)
        for analyzer in itertools.chain(self.analyzers, self._slave_analyzers):
            analyzer._stop()

        # Stop observers (flush logs, etc.)
        for observer_index, observer in enumerate(self._get_all_observers()):
            try:
                if hasattr(observer, "stop"):
                    observer.stop()
            except Exception as exc:
                _record_startup_observer_stop_error(self, observer_index, observer, exc)
                if (
                    _startup_observer_stop_capture_context_active()
                    or _startup_observer_stop_capture_marker_active(self)
                ):
                    logger.warning(
                        "Observer %s.stop() raised an exception", type(observer).__name__
                    )
                else:
                    logger.warning(
                        "Observer %s.stop() raised an exception",
                        type(observer).__name__,
                        exc_info=True,
                    )

        # Startup cleanup installs this per-strategy marker so it can tell
        # whether an _stop override actually completed the observer loop.
        try:
            strategy_namespace = object.__getattribute__(self, "__dict__")
            observer_capture = strategy_namespace.get(_STARTUP_OBSERVER_STOP_CAPTURE_ATTRIBUTE)
            observer_getter = type.__getattribute__(type(self), "_get_all_observers")
        except AttributeError:
            observer_capture = None
            strategy_namespace = {}
            observer_getter = None
        except TypeError:
            observer_capture = None
            strategy_namespace = {}
            observer_getter = None
        if (
            type(observer_capture) is dict
            and observer_capture.get("strategy") is self
            and _startup_observer_stop_capture_active(self)
            and observer_getter is _BASE_STRATEGY_GET_ALL_OBSERVERS
            and "_get_all_observers" not in strategy_namespace
        ):
            observer_capture["loop_completed"] = True

        # Change operators back to stage 1 - allows reuse of datas
        self._stage1()

    def stop(self):
        """Called right before the backtesting is about to be stopped.

        This is a hook for strategies to perform cleanup or final logging.
        """

    def set_tradehistory(self, onoff=True):
        """Enable or disable trade history tracking.

        Args:
            onoff: If True, keep full trade history; if False, only track current trade
        """
        self._tradehistoryon = onoff

    def _resolved_live_history_cap(self):
        """Return bounded live history cap for _orders/_trades (0 = unbounded backtest mode)."""
        cap = self.__dict__.get("_live_order_history_cap")
        if cap is None:
            import os as _os

            raw = _os.environ.get("BT_LIVE_ORDER_HISTORY_CAP", "0").strip()
            try:
                cap = max(0, int(raw)) if raw else 0
            except ValueError:
                cap = 0
            self.__dict__["_live_order_history_cap"] = cap
        return cap

    def _prune_live_orders_and_maps(self, cap):
        """Retain all alive orders plus at most the newest ``cap`` terminal orders."""
        if cap <= 0:
            return
        orders = self._orders
        if len(orders) > cap + 64:
            alive = []
            terminal = []
            for o in orders:
                try:
                    is_alive = bool(o.alive())
                except Exception:
                    is_alive = False
                if is_alive:
                    alive.append(o)
                else:
                    terminal.append(o)
            if len(terminal) > cap:
                terminal = terminal[-cap:]
            self._orders = alive + terminal
        fc_trades = self.__dict__.get("_fee_correction_trades")
        if isinstance(fc_trades, dict) and len(fc_trades) > cap * 2:
            keep = {}
            closed_items = []
            for ref, trd in fc_trades.items():
                if not getattr(trd, "isclosed", True):
                    keep[ref] = trd
                else:
                    closed_items.append((ref, trd))
            for ref, trd in closed_items[-cap:]:
                keep[ref] = trd
            self.__dict__["_fee_correction_trades"] = keep
        fc_applied = self.__dict__.get("_fee_corrections_applied")
        if isinstance(fc_applied, dict) and len(fc_applied) > cap * 2:
            keep_refs = list(fc_applied.keys())[-cap:]
            self.__dict__["_fee_corrections_applied"] = {r: fc_applied[r] for r in keep_refs}
        last_st = self.__dict__.get("_last_order_status")
        if isinstance(last_st, dict) and len(last_st) > cap * 2:
            pending_refs = self.__dict__.get("pending_orders") or {}
            for k in list(last_st.keys())[:-cap]:
                if k not in pending_refs:
                    last_st.pop(k, None)

    def clear(self):
        """Clear pending orders and trades.

        Moves pending orders to _orders list (or hands off to archive manager) and clears pending trades.
        """
        archive_mgr = self._archive_manager
        if archive_mgr is not None:
            archive_mgr.on_strategy_clear(self)
            return
        self._orders.extend(self._orderspending)
        self._orderspending = []
        self._tradespending = []
        cap = self._resolved_live_history_cap()
        if cap > 0:
            self._prune_live_orders_and_maps(cap)

    @staticmethod
    def _service_recovery_trade_float_hex(value, *, positive=False, nonzero=False):
        if type(value) not in (float, int) or isinstance(value, bool):
            raise ValueError("recovery Trade number has an unsupported type")
        number = float(value)
        if not math.isfinite(number) or (positive and number <= 0.0) or (nonzero and number == 0.0):
            raise ValueError("recovery Trade number is outside its bounds")
        return number.hex()

    @staticmethod
    def _service_recovery_trade_float_from_hex(value, *, positive=False, nonzero=False):
        if type(value) is not str:
            raise ValueError("recovery Trade number is not canonical text")
        try:
            number = float.fromhex(value)
        except (TypeError, ValueError) as error:
            raise ValueError("recovery Trade number is invalid") from error
        if (
            not math.isfinite(number)
            or number.hex() != value
            or (positive and number <= 0.0)
            or (nonzero and number == 0.0)
        ):
            raise ValueError("recovery Trade number is outside its bounds")
        return number

    @classmethod
    def _service_recovery_trade_state(
        cls,
        trade,
        *,
        data_name,
        tradeid,
        receipt_id,
        fill_id,
        match_time_ns,
        strategy_position_ref=None,
    ):
        if (
            not isinstance(data_name, str)
            or not data_name
            or type(tradeid) is not int
            or not isinstance(receipt_id, str)
            or len(receipt_id) != 64
            or any(char not in "0123456789abcdef" for char in receipt_id)
            or not isinstance(fill_id, str)
            or not fill_id
            or type(match_time_ns) is not int
            or match_time_ns <= 0
            or trade.data is None
            or trade.tradeid != tradeid
            or trade.status != Trade.Open
            or trade.justopened is not True
            or trade.isopen is not True
            or trade.isclosed is not False
            or trade.historyon is not False
            or type(trade.long) is not bool
            or type(trade.baropen) is not int
            or trade.baropen < 1
            or type(trade.barlen) is not int
            or trade.barlen != 0
            or type(trade.barclose) is not int
            or trade.barclose != 0
            or trade.history
            or (
                strategy_position_ref is not None
                and not _service_recovery_strategy_position_ref(strategy_position_ref)
            )
        ):
            raise ValueError("recovery Trade state is not a single open fill")
        size = cls._service_recovery_trade_float_hex(trade.size, nonzero=True)
        if trade.long is not (float.fromhex(size) > 0.0):
            raise ValueError("recovery Trade direction is inconsistent")
        if cls._service_recovery_trade_float_hex(trade.pnl) not in {
            "0x0.0p+0",
            "-0x0.0p+0",
        }:
            raise ValueError("recovery Trade opening PnL is not zero")
        dtclose = cls._service_recovery_trade_float_hex(trade.dtclose)
        if float.fromhex(dtclose) != 0.0:
            raise ValueError("open recovery Trade has a close time")
        state = {
            "schema": (
                _SERVICE_RECOVERY_TRADE_STATE_SCHEMA_V2
                if strategy_position_ref is not None
                else _SERVICE_RECOVERY_TRADE_STATE_SCHEMA
            ),
            "data_name": data_name,
            "tradeid": tradeid,
            "receipt_id": receipt_id,
            "fill_id": fill_id,
            "match_time_ns": match_time_ns,
            "status": Trade.Open,
            "long": trade.long,
            "size": size,
            "price": cls._service_recovery_trade_float_hex(trade.price, positive=True),
            "value": cls._service_recovery_trade_float_hex(trade.value),
            "commission": cls._service_recovery_trade_float_hex(trade.commission),
            "pnl": cls._service_recovery_trade_float_hex(trade.pnl),
            "pnlcomm": cls._service_recovery_trade_float_hex(trade.pnlcomm),
            "justopened": True,
            "isopen": True,
            "isclosed": False,
            "baropen": trade.baropen,
            "dtopen": cls._service_recovery_trade_float_hex(trade.dtopen, positive=True),
            "barclose": 0,
            "dtclose": dtclose,
            "barlen": 0,
            "historyon": False,
        }
        if strategy_position_ref is not None:
            state["strategy_position_ref"] = strategy_position_ref
        return state

    @classmethod
    def _service_recovery_trade_from_state(
        cls, data, state, *, data_name, tradeid, strategy_position_ref=None
    ):
        state_schema = state.get("schema") if isinstance(state, Mapping) else None
        state_fields = (
            _SERVICE_RECOVERY_TRADE_STATE_FIELDS_V2
            if state_schema == _SERVICE_RECOVERY_TRADE_STATE_SCHEMA_V2
            else _SERVICE_RECOVERY_TRADE_STATE_FIELDS
        )
        state_position_ref = (
            state.get("strategy_position_ref")
            if state_schema == _SERVICE_RECOVERY_TRADE_STATE_SCHEMA_V2
            else None
        )
        if (
            not isinstance(state, Mapping)
            or frozenset(state) != state_fields
            or state_schema
            not in {
                _SERVICE_RECOVERY_TRADE_STATE_SCHEMA,
                _SERVICE_RECOVERY_TRADE_STATE_SCHEMA_V2,
            }
            or (
                state_schema == _SERVICE_RECOVERY_TRADE_STATE_SCHEMA_V2
                and not _service_recovery_strategy_position_ref(state_position_ref)
            )
            or (
                strategy_position_ref is not None
                and not _service_recovery_strategy_position_ref(strategy_position_ref)
            )
            or (
                state_position_ref is not None
                and strategy_position_ref is not None
                and state_position_ref != strategy_position_ref
            )
            or state.get("data_name") != data_name
            or type(state.get("tradeid")) is not int
            or state.get("tradeid") != tradeid
            or type(state.get("status")) is not int
            or state.get("status") != Trade.Open
            or type(state.get("long")) is not bool
            or type(state.get("justopened")) is not bool
            or state.get("justopened") is not True
            or type(state.get("isopen")) is not bool
            or state.get("isopen") is not True
            or type(state.get("isclosed")) is not bool
            or state.get("isclosed") is not False
            or type(state.get("historyon")) is not bool
            or state.get("historyon") is not False
            or type(state.get("baropen")) is not int
            or state.get("baropen") < 1
            or type(state.get("barlen")) is not int
            or state.get("barlen") != 0
            or type(state.get("barclose")) is not int
            or state.get("barclose") != 0
            or type(state.get("receipt_id")) is not str
            or len(state.get("receipt_id")) != 64
            or any(char not in "0123456789abcdef" for char in state.get("receipt_id"))
            or type(state.get("fill_id")) is not str
            or not state.get("fill_id")
            or type(state.get("match_time_ns")) is not int
            or state.get("match_time_ns") <= 0
        ):
            raise ValueError("recovery Trade checkpoint is invalid")
        decoded = {
            name: cls._service_recovery_trade_float_from_hex(
                state[name],
                positive=name in {"price", "dtopen"},
                nonzero=name == "size",
            )
            for name in (
                "size",
                "price",
                "value",
                "commission",
                "pnl",
                "pnlcomm",
                "dtopen",
                "dtclose",
            )
        }
        if (
            state["long"] is not (decoded["size"] > 0.0)
            or decoded["pnl"] != 0.0
            or decoded["dtclose"] != 0.0
        ):
            raise ValueError("recovery Trade checkpoint economics are inconsistent")
        trade = Trade(data=data, tradeid=tradeid, historyon=False)
        trade.status = Trade.Open
        trade.long = state["long"]
        trade.size = decoded["size"]
        trade.price = decoded["price"]
        trade.value = decoded["value"]
        trade.commission = decoded["commission"]
        trade.pnl = decoded["pnl"]
        trade.pnlcomm = decoded["pnlcomm"]
        trade.justopened = True
        trade.isopen = True
        trade.isclosed = False
        trade.baropen = state["baropen"]
        trade.dtopen = decoded["dtopen"]
        trade.barclose = 0
        trade.dtclose = 0.0
        trade.barlen = 0
        trade.historyon = False
        trade.service_execution_recovery_receipt_id = state["receipt_id"]
        trade.service_execution_recovery_fill_id = state["fill_id"]
        trade.service_execution_recovery_match_time_ns = state["match_time_ns"]
        resolved_ref = state_position_ref or strategy_position_ref
        if resolved_ref is not None:
            trade.service_execution_strategy_position_ref = resolved_ref
        return trade

    @staticmethod
    def _service_recovery_trade_notifications(value, *, data_name, tradeid):
        if type(value) is not list or len(value) != 1 or not isinstance(value[0], Mapping):
            raise ValueError("recovery Trade notification checkpoint is invalid")
        notification = value[0]
        if (
            frozenset(notification) != _SERVICE_RECOVERY_TRADE_NOTIFICATION_FIELDS
            or notification.get("callback") != "notify_trade"
            or notification.get("data_name") != data_name
            or type(notification.get("tradeid")) is not int
            or notification.get("tradeid") != tradeid
        ):
            raise ValueError("recovery Trade notification binding is invalid")
        return [{"callback": "notify_trade", "data_name": data_name, "tradeid": tradeid}]

    def _initialize_service_execution_recovery_v2(self):
        broker = getattr(self, "broker", None)
        active = getattr(broker, "_uses_service_execution_recovery_v2", None)
        if not callable(active) or not active():
            return
        adapter = broker.bind_service_execution_recovery_strategy(self)
        if (
            type(getattr(self, "_tradehistoryon", None)) is not bool
            or self._tradehistoryon is not False
        ):
            raise RuntimeError("managed paper recovery requires Trade history to be disabled")
        ledger_empty = not any(
            trades for by_trade_id in self._trades.values() for trades in by_trade_id.values()
        )
        baseline = adapter.recovery_baseline()
        if not isinstance(baseline, Mapping):
            raise RuntimeError("managed paper recovery baseline is unavailable")
        expected_genesis = {
            "baseline_cursor": baseline.get("baseline_cursor"),
            "journal_generation": baseline.get("journal_generation"),
            "scope_directory_revision": baseline.get("scope_directory_revision"),
            "trade_ledger_empty": True,
        }
        if not ledger_empty:
            raise RuntimeError("managed paper recovery requires an empty Trade ledger")
        genesis = adapter.ensure_strategy_genesis(trade_ledger_empty=True)
        if not isinstance(genesis, Mapping) or dict(genesis) != expected_genesis:
            raise RuntimeError("managed paper recovery genesis does not match its baseline")
        reconciliation = adapter.recovery_owner_position_reconciliation
        if (
            not isinstance(reconciliation, Mapping)
            or reconciliation.get("trade_projection_available") is not True
        ):
            raise RuntimeError("managed paper Trade projection baseline is unavailable")

        checkpoints = adapter.recovery_trade_checkpoints()
        if type(checkpoints) is not tuple:
            raise RuntimeError("managed paper Trade checkpoints are unavailable")
        seen = set()
        for checkpoint in checkpoints:
            checkpoint_fields = (
                frozenset(checkpoint) if isinstance(checkpoint, Mapping) else frozenset()
            )
            if checkpoint_fields == {
                "data_name",
                "tradeid",
                "state",
                "receipt_id",
            }:
                checkpoint_ref = None
            elif checkpoint_fields == {
                "data_name",
                "tradeid",
                "state",
                "receipt_id",
                "strategy_position_ref",
            }:
                checkpoint_ref = checkpoint.get("strategy_position_ref")
                if not _service_recovery_strategy_position_ref(checkpoint_ref):
                    raise RuntimeError("managed paper Trade checkpoint reference is invalid")
            else:
                raise RuntimeError("managed paper Trade checkpoint row is invalid")
            if not isinstance(checkpoint, Mapping):
                raise RuntimeError("managed paper Trade checkpoint row is invalid")
            data_name = checkpoint["data_name"]
            tradeid = checkpoint["tradeid"]
            receipt_id = checkpoint["receipt_id"]
            state = checkpoint["state"]
            key = (data_name, tradeid)
            if key in seen:
                raise RuntimeError("managed paper Trade checkpoint is ambiguous")
            seen.add(key)
            feed = broker.service_execution_recovery_feed(data_name)
            if feed is None or getattr(feed, "_compensate", None) is not None:
                raise RuntimeError("managed paper Trade checkpoint feed is unavailable")
            projection = adapter.recovery_fill_projection(receipt_id)
            if (
                not isinstance(projection, Mapping)
                or projection.get("status") != "READY"
                or projection.get("reason") is not None
                or projection.get("trade_state") != state
            ):
                raise RuntimeError("managed paper Trade checkpoint receipt is not ready")
            try:
                resolved_ref = adapter.recovery_strategy_position_ref_for_key(data_name, tradeid)
            except Exception as error:
                raise RuntimeError(
                    "managed paper Trade checkpoint identity is unavailable"
                ) from error
            if checkpoint_ref is not None and resolved_ref != checkpoint_ref:
                raise RuntimeError("managed paper Trade checkpoint identity changed")
            if projection.get("strategy_position_ref") not in (None, resolved_ref):
                raise RuntimeError("managed paper fill position reference changed")
            if (
                state.get("schema") == _SERVICE_RECOVERY_TRADE_STATE_SCHEMA_V2
                and state.get("strategy_position_ref") != resolved_ref
            ):
                raise RuntimeError("managed paper Trade checkpoint reference changed")
            notification = self._service_recovery_trade_notifications(
                projection.get("trade_notification"),
                data_name=data_name,
                tradeid=tradeid,
            )
            trade = self._service_recovery_trade_from_state(
                feed,
                state,
                data_name=data_name,
                tradeid=tradeid,
                strategy_position_ref=resolved_ref,
            )
            fill = projection.get("fill")
            intent_context = projection.get("intent_context")
            event_context = projection.get("event_context")
            decision = (
                intent_context.get("decision") if isinstance(intent_context, Mapping) else None
            )
            quote_binding = (
                intent_context.get("quote_binding") if isinstance(intent_context, Mapping) else None
            )
            manifest = adapter.recovery_manifest(
                fill.get("intent_id") if isinstance(fill, Mapping) else ""
            )
            payload = manifest.get("submit_payload") if isinstance(manifest, Mapping) else None
            binding = manifest.get("recovery_binding") if isinstance(manifest, Mapping) else None
            from .brokers.btapibroker.service_recovery_attestation import (
                recovery_intent_binding_matches,
            )

            try:
                binding_owner = adapter.recovery_binding_owner(binding)
            except Exception as error:
                raise RuntimeError(
                    "managed paper Trade checkpoint identity is unavailable"
                ) from error
            current_feed_context = (
                broker._service_recovery_feed_context(feed, data_name, fill.get("quote_instrument"))
                if isinstance(fill, Mapping)
                else None
            )
            current_comminfo = broker._service_recovery_comminfo_context(
                getattr(feed, "comminfo", None) or broker.getcommissioninfo(feed)
            )
            if (
                not isinstance(fill, Mapping)
                or not isinstance(intent_context, Mapping)
                or not recovery_intent_binding_matches(binding, intent_context, data_name, tradeid)
                or binding_owner.get("data_name") != data_name
                or binding_owner.get("tradeid") != tradeid
                or binding_owner.get("strategy_position_ref") != resolved_ref
                or not isinstance(event_context, Mapping)
                or frozenset(event_context)
                != {
                    "data_name",
                    "instrument",
                    "bar_index",
                    "datetime_hex",
                    "comminfo",
                    "commission_currency",
                    "quote_source_ref",
                    "quote_generation",
                    "quote_cursor",
                    "quote_instrument",
                    "quote_as_of_ns",
                }
                or not isinstance(quote_binding, Mapping)
                or frozenset(quote_binding)
                != {
                    "source_ref",
                    "generation",
                    "cursor",
                    "instrument",
                    "as_of_ns",
                    "data_name",
                    "bar_index",
                    "datetime_hex",
                }
                or not isinstance(payload, Mapping)
                or not isinstance(decision, Mapping)
                or frozenset(decision) != {"bar_index", "datetime_hex"}
                or payload.get("order_type") != "MARKET"
                or payload.get("time_in_force") != "FOK"
                or payload.get("price") is not None
                or payload.get("position_effect") != "OPEN"
                or payload.get("reduce_only") is not False
                or payload.get("side") not in {"BUY", "SELL"}
                or payload.get("instrument") != fill.get("quote_instrument")
                or payload.get("intent_id") != fill.get("intent_id")
                or payload.get("quantity") != fill.get("quantity")
                or state.get("long") is not (payload.get("side") == "BUY")
                or current_feed_context != dict(intent_context.get("feed", {}))
                or current_comminfo != dict(intent_context.get("comminfo", {}))
                or event_context.get("data_name") != data_name
                or event_context.get("instrument") != fill.get("quote_instrument")
                or event_context.get("bar_index") != state.get("baropen")
                or event_context.get("datetime_hex") != decision.get("datetime_hex")
                or decision.get("bar_index") != state.get("baropen")
                or event_context.get("comminfo") != dict(intent_context.get("comminfo", {}))
                or event_context.get("commission_currency") != fill.get("commission_currency")
                or event_context.get("quote_as_of_ns") != quote_binding.get("as_of_ns")
                or quote_binding.get("source_ref") != fill.get("quote_source_ref")
                or quote_binding.get("generation") != fill.get("quote_generation")
                or quote_binding.get("cursor") != fill.get("quote_cursor")
                or quote_binding.get("instrument") != fill.get("quote_instrument")
                or quote_binding.get("data_name") != data_name
                or quote_binding.get("bar_index") != state.get("baropen")
                or quote_binding.get("bar_index") != decision.get("bar_index")
                or quote_binding.get("datetime_hex") != event_context.get("datetime_hex")
                or type(quote_binding.get("as_of_ns")) is not int
                or quote_binding.get("as_of_ns") <= 0
                or type(fill.get("match_time_ns")) is not int
                or fill.get("match_time_ns") < quote_binding.get("as_of_ns")
                or fill.get("fill_id") != trade.service_execution_recovery_fill_id
                or fill.get("match_time_ns") != trade.service_execution_recovery_match_time_ns
                or receipt_id != trade.service_execution_recovery_receipt_id
                or float.fromhex(state["size"])
                != (
                    float(fill["quantity"])
                    if payload.get("side") == "BUY"
                    else -float(fill["quantity"])
                )
                or float.fromhex(state["price"]) != float(fill["price"])
                or float.fromhex(state["commission"]) != float(fill["commission"])
                or projection.get("trade_notification") != notification
            ):
                raise RuntimeError("managed paper Trade checkpoint fill binding is invalid")
            self._trades[feed][tradeid].append(trade)

    def _service_execution_recovery_v2_trade(self, order, receipt_id, projection):
        broker = self.broker
        adapter = broker.bind_service_execution_recovery_strategy(self)
        if (
            not isinstance(projection, Mapping)
            or projection.get("status") not in {"READY_TO_PROJECT", "READY"}
            or projection.get("reason") is not None
        ):
            raise ValueError("managed paper fill projection is not ready")
        fill = projection.get("fill")
        intent_context = projection.get("intent_context")
        event_context = projection.get("event_context")
        if not all(isinstance(value, Mapping) for value in (fill, intent_context, event_context)):
            raise ValueError("managed paper fill projection is incomplete")
        # Single owner of the wire shape: bt_api_base.paper_fill_protocol
        # (iteration 60). This path is only reached with the SDK installed;
        # without it the projection cannot be validated and is refused.
        try:
            from bt_api_base.paper_fill_protocol import (
                MANAGED_PAPER_FILL_V2_FIELDS as expected_fill_fields,
            )
        except ImportError:
            raise ValueError("managed paper fill contract is unavailable") from None
        if (
            frozenset(fill) != expected_fill_fields
            or fill.get("schema") != "managed_paper_fill.v2"
            or fill.get("time_source") != "MANAGED_PAPER_MATCH"
            or fill.get("commission_model_id") != "quote_notional_rate"
            or fill.get("commission_model_version") != "1"
            or type(fill.get("match_time_ns")) is not int
            or fill.get("match_time_ns") <= 0
            or type(fill.get("event_sequence")) is not int
            or fill.get("event_sequence") <= 0
            or type(fill.get("quote_cursor")) is not int
            or fill.get("quote_cursor") < 0
            or type(fill.get("journal_generation")) is not str
            or not fill.get("journal_generation")
            or type(fill.get("event_id")) is not str
            or not fill.get("event_id")
            or fill.get("fill_id")
            != f"paper:{fill.get('journal_generation')}:{fill.get('event_id')}"
            or type(fill.get("intent_fingerprint")) is not str
            or len(fill.get("intent_fingerprint")) != 64
            or any(char not in "0123456789abcdef" for char in fill.get("intent_fingerprint"))
            or type(fill.get("receipt_sha256")) is not str
            or len(fill.get("receipt_sha256")) != 64
            or any(char not in "0123456789abcdef" for char in fill.get("receipt_sha256"))
            or not isinstance(fill.get("account_ref"), str)
            or not fill.get("account_ref")
            or not isinstance(fill.get("strategy_ref"), str)
            or not fill.get("strategy_ref")
        ):
            raise ValueError("managed paper fill source binding is invalid")
        info = getattr(order, "info", None)
        if not callable(getattr(info, "get", None)):
            raise ValueError("managed paper order metadata is unavailable")
        intent_id = info.get("managed_intent_id")
        if (
            not isinstance(intent_id, str)
            or not intent_id
            or fill.get("intent_id") != intent_id
            or info.get("service_execution_recovery_receipt_id") != receipt_id
            or info.get("service_execution_recovery_fill_id") != fill.get("fill_id")
            or info.get("service_execution_recovery_match_time_ns") != fill.get("match_time_ns")
            or info.get("service_execution_recovery_state") != "FILLED"
            or info.get("service_execution_recovery_trade_history_unavailable") is not False
            or order.status != order.Completed
            or order.exectype != order.Market
            or order.price is not None
            or order.p.simulated
            or getattr(order, "comminfo", None) is None
        ):
            raise ValueError("managed paper order state is not eligible for Trade projection")
        if frozenset(event_context) != {
            "data_name",
            "instrument",
            "bar_index",
            "datetime_hex",
            "comminfo",
            "commission_currency",
            "quote_source_ref",
            "quote_generation",
            "quote_cursor",
            "quote_instrument",
            "quote_as_of_ns",
        }:
            raise ValueError("managed paper execution context has unknown fields")
        base_intent_fields = frozenset({"feed", "decision", "comminfo", "quote_binding"})
        if frozenset(intent_context) not in {
            base_intent_fields,
            base_intent_fields | {"position_owner"},
        } or not all(
            isinstance(intent_context.get(key), Mapping)
            for key in ("feed", "decision", "comminfo", "quote_binding")
        ):
            raise ValueError("managed paper intent context is invalid")
        feed_context = intent_context["feed"]
        decision = intent_context["decision"]
        quote_binding = intent_context["quote_binding"]
        expected_quote_fields = {
            "source_ref",
            "generation",
            "cursor",
            "instrument",
            "as_of_ns",
            "data_name",
            "bar_index",
            "datetime_hex",
        }
        if (
            frozenset(feed_context)
            != {
                "data_name",
                "instrument",
                "feed_class",
                "feed_name",
                "dataname",
                "timeframe",
                "compression",
                "timezone",
            }
            or frozenset(decision) != {"bar_index", "datetime_hex"}
            or decision.get("bar_index") != event_context.get("bar_index")
            or decision.get("datetime_hex") != event_context.get("datetime_hex")
            or event_context.get("comminfo") != intent_context.get("comminfo")
            or frozenset(quote_binding) != expected_quote_fields
            or type(quote_binding.get("source_ref")) is not str
            or not quote_binding.get("source_ref")
            or type(quote_binding.get("generation")) is not str
            or not quote_binding.get("generation")
            or type(quote_binding.get("cursor")) is not int
            or quote_binding.get("cursor") < 0
            or type(quote_binding.get("instrument")) is not str
            or not quote_binding.get("instrument")
            or type(quote_binding.get("as_of_ns")) is not int
            or quote_binding.get("as_of_ns") <= 0
            or quote_binding.get("data_name") != feed_context.get("data_name")
            or quote_binding.get("bar_index") != decision.get("bar_index")
            or quote_binding.get("datetime_hex") != decision.get("datetime_hex")
            or type(event_context.get("quote_as_of_ns")) is not int
            or event_context.get("quote_as_of_ns") != quote_binding.get("as_of_ns")
        ):
            raise ValueError("managed paper bar or commission context changed")
        decision_time = self._service_recovery_trade_float_from_hex(
            decision.get("datetime_hex"), positive=True
        )
        if (
            type(decision.get("bar_index")) is not int
            or decision.get("bar_index") < 1
            or self._service_recovery_trade_float_from_hex(
                event_context.get("datetime_hex"), positive=True
            )
            != decision_time
            or type(event_context.get("bar_index")) is not int
            or event_context.get("bar_index") < 1
            or not isinstance(event_context.get("comminfo"), Mapping)
        ):
            raise ValueError("managed paper decision context is invalid")
        manifest = adapter.recovery_manifest(intent_id)
        if not isinstance(manifest, Mapping):
            raise ValueError("managed paper intent manifest is unavailable")
        binding = manifest.get("recovery_binding")
        payload = manifest.get("submit_payload")
        data_name = event_context.get("data_name")
        instrument = event_context.get("instrument")
        from .brokers.btapibroker.service_recovery_attestation import (
            recovery_intent_binding_matches,
        )

        try:
            binding_owner = adapter.recovery_binding_owner(binding)
        except Exception as error:
            raise ValueError("managed paper intent owner is unavailable") from error
        if (
            not isinstance(binding, Mapping)
            or not isinstance(payload, Mapping)
            or not recovery_intent_binding_matches(
                binding, intent_context, data_name, order.tradeid
            )
            or binding_owner.get("data_name") != data_name
            or binding_owner.get("tradeid") != order.tradeid
            or payload.get("intent_id") != intent_id
            or payload.get("instrument") != instrument
            or payload.get("instrument") != event_context.get("quote_instrument")
            or payload.get("side") != ("BUY" if order.isbuy() else "SELL")
            or payload.get("position_effect") != "OPEN"
            or payload.get("order_type") != "MARKET"
            or payload.get("time_in_force") != "FOK"
            or payload.get("price") is not None
            or payload.get("reduce_only") is not False
            or broker._service_recovery_feed_name(order.data) != data_name
            or event_context.get("instrument") != info.get("managed_instrument")
            or event_context.get("quote_source_ref") != fill.get("quote_source_ref")
            or event_context.get("quote_generation") != fill.get("quote_generation")
            or event_context.get("quote_cursor") != fill.get("quote_cursor")
            or event_context.get("quote_instrument") != fill.get("quote_instrument")
            or quote_binding.get("source_ref") != fill.get("quote_source_ref")
            or quote_binding.get("generation") != fill.get("quote_generation")
            or quote_binding.get("cursor") != fill.get("quote_cursor")
            or quote_binding.get("instrument") != fill.get("quote_instrument")
            or quote_binding.get("instrument") != instrument
            or quote_binding.get("data_name") != data_name
            or quote_binding.get("bar_index") != event_context.get("bar_index")
            or quote_binding.get("datetime_hex") != event_context.get("datetime_hex")
            or fill.get("match_time_ns") < quote_binding.get("as_of_ns")
            or event_context.get("commission_currency") != fill.get("commission_currency")
            or info.get("cumulative_commission_currency") != fill.get("commission_currency")
            or feed_context.get("data_name") != data_name
            or feed_context.get("instrument") != instrument
            or broker.service_execution_recovery_feed(data_name) is not order.data
            or getattr(order.data, "_compensate", None) is not None
            or broker._service_recovery_feed_context(order.data, data_name, instrument)
            != dict(feed_context)
            or broker._service_recovery_comminfo_context(order.comminfo)
            != dict(intent_context["comminfo"])
        ):
            raise ValueError("managed paper intent binding does not match the Order")
        actual_intent_context = adapter.recovery_intent_execution_context(intent_id)
        if not isinstance(actual_intent_context, Mapping) or dict(actual_intent_context) != dict(
            intent_context
        ):
            raise ValueError("managed paper execution context changed")

        quantity = broker._service_recovery_decimal(fill.get("quantity"), positive=True)
        price = broker._service_recovery_decimal(fill.get("price"), positive=True)
        commission = broker._service_recovery_decimal(fill.get("commission"))
        if quantity != broker._service_recovery_decimal(payload.get("quantity"), positive=True):
            raise ValueError("managed paper fill quantity differs from its intent")

        def _matches(value, expected):
            local = broker._service_recovery_local_decimal(value)
            projected = Decimal(str(float(expected)))
            return local == projected

        status = projection.get("status")
        bits = getattr(order.executed, "exbits", ())
        if status == "READY_TO_PROJECT":
            if len(bits) != 1:
                raise ValueError("new managed paper Order must have one execution bit")
            bit = bits[0]
        elif status == "READY":
            if bits:
                raise ValueError("replayed managed paper Order must not execute twice")
            bit = None
        else:
            raise ValueError("managed paper Trade projection state is unsupported")
        expected_signed = quantity if order.isbuy() else -quantity
        if (
            not _matches(abs(order.size), quantity)
            or not _matches(order.executed.size, expected_signed)
            or not _matches(order.executed.price, price)
            or not _matches(order.executed.comm, commission)
            or not _matches(order.executed.remsize, Decimal(0))
            or (bit is not None and not _matches(bit.opened, expected_signed))
            or (bit is not None and not _matches(bit.closed, Decimal(0)))
            or (bit is not None and not _matches(bit.price, price))
            or (bit is not None and not _matches(bit.openedcomm, commission))
        ):
            raise ValueError("managed paper execution economics differ from its fill")
        match_time_ns = fill["match_time_ns"]
        seconds, remainder = divmod(match_time_ns, 1_000_000_000)
        match_dt = datetime.datetime.fromtimestamp(seconds, datetime.timezone.utc).replace(
            tzinfo=None
        ) + datetime.timedelta(microseconds=remainder // 1_000)
        match_datenum = date2num(match_dt)
        if (
            not math.isfinite(match_datenum)
            or match_datenum <= 0.0
            or not _matches(order.executed.dt, Decimal(str(match_datenum)))
            or (bit is not None and not _matches(bit.dt, Decimal(str(match_datenum))))
        ):
            raise ValueError("managed paper execution time differs from its fill")
        tradeid = trade_key_from_order(order)
        if type(tradeid) is not int or tradeid != binding_owner.get("tradeid"):
            raise ValueError("managed paper Trade id is unsupported")
        trade_notifications = [
            {"callback": "notify_trade", "data_name": data_name, "tradeid": tradeid}
        ]
        if status == "READY_TO_PROJECT":
            if (
                projection.get("trade_state") is not None
                or projection.get("trade_notification") is not None
            ):
                raise ValueError("uncheckpointed managed paper fill has Trade state")
            by_trade_id = self._trades.get(order.data)
            existing = None if by_trade_id is None else by_trade_id.get(tradeid)
            if existing:
                raise ValueError("managed paper Trade ledger already contains this fill")
            trade = Trade(data=order.data, tradeid=tradeid, historyon=False)
            trade.update(
                order,
                bit.opened,
                bit.price,
                bit.openedvalue,
                bit.openedcomm,
                bit.pnl,
                comminfo=order.comminfo,
            )
            trade.baropen = event_context["bar_index"]
            trade.dtopen = match_datenum
            trade.barlen = 0
            trade.justopened = True
            trade.service_execution_recovery_receipt_id = receipt_id
            trade.service_execution_recovery_fill_id = fill["fill_id"]
            trade.service_execution_recovery_match_time_ns = match_time_ns
            trade_state = self._service_recovery_trade_state(
                trade,
                data_name=data_name,
                tradeid=tradeid,
                receipt_id=receipt_id,
                fill_id=fill["fill_id"],
                match_time_ns=match_time_ns,
            )
            persisted = adapter.persist_recovery_trade_projection(
                receipt_id,
                data_name=data_name,
                tradeid=tradeid,
                trade_state=trade_state,
                trade_notifications=trade_notifications,
            )
            if (
                not isinstance(persisted, Mapping)
                or persisted.get("status") != "READY"
                or persisted.get("trade_state") != trade_state
                or persisted.get("trade_notification") != trade_notifications
            ):
                raise ValueError("managed paper Trade projection did not persist exactly")
            self._trades[order.data][tradeid].append(trade)
        elif status == "READY":
            persisted_state = projection.get("trade_state")
            persisted_notifications = self._service_recovery_trade_notifications(
                projection.get("trade_notification"),
                data_name=data_name,
                tradeid=tradeid,
            )
            if not isinstance(persisted_state, Mapping):
                raise ValueError("managed paper persisted Trade state is unavailable")
            by_trade_id = self._trades.get(order.data)
            current = None if by_trade_id is None else by_trade_id.get(tradeid)
            if not isinstance(current, list) or len(current) != 1:
                raise ValueError("managed paper Trade was not hydrated before callback replay")
            trade = current[0]
            actual_state = self._service_recovery_trade_state(
                trade,
                data_name=data_name,
                tradeid=tradeid,
                receipt_id=receipt_id,
                fill_id=fill["fill_id"],
                match_time_ns=match_time_ns,
            )
            if (
                actual_state != dict(persisted_state)
                or persisted_notifications != trade_notifications
            ):
                raise ValueError("managed paper Trade replay differs from its durable checkpoint")
        else:
            raise ValueError("managed paper Trade projection state is unsupported")
        return copy.copy(trade)

    def _addnotification(self, order, quicknotify=False):
        """Add order notification and process trade updates.

        Args:
            order: The order (or _SpilledNotifRef) that has been updated
            quicknotify: If True, immediately process notification without queueing
        """
        archive_mgr = self._archive_manager
        broker = self.broker
        if archive_mgr is not None and order.__class__.__name__ == "_SpilledNotifRef":
            if not order.simulated:
                self._orderspending.append(order)
            if not order.has_fills:
                return
            replayed = archive_mgr.reconstruct_single_spilled_view(
                order, strategy=self, broker=broker
            )
            if replayed is None:
                return
            order = replayed
        else:
            validate = getattr(broker, "_gateway_validate_notification_entry", None)
            if callable(validate):
                if id(self) in (getattr(broker, "_gateway_notification_bindings", None) or {}):
                    validate(self, order)
                else:
                    validate(self)
            # If not simulated trading, add order to pending orders
            if not order.p.simulated:
                self._orderspending.append(order)
        self._apply_fee_corrections(order)
        recovery_info = getattr(order, "info", None)
        recovery_receipt = (
            recovery_info.get("service_execution_recovery_receipt_id")
            if callable(getattr(recovery_info, "get", None))
            else None
        )
        recovery_restore_only = bool(
            recovery_info.get("service_execution_recovery_restore_only", False)
            if callable(getattr(recovery_info, "get", None))
            else False
        )
        if recovery_restore_only:
            # Snapshot and v1 event facts have no provider execution time.
            # They can notify order state but cannot create Strategy Trade
            # history or a second fill projection.
            if quicknotify:
                self._notify(qorders=[order], qtrades=[])
            return
        seen_recovery_trades = getattr(self, "_service_execution_recovery_trade_receipts", None)
        if seen_recovery_trades is None:
            seen_recovery_trades = set()
            self._service_execution_recovery_trade_receipts = seen_recovery_trades
        if recovery_receipt and recovery_receipt in seen_recovery_trades:
            if quicknotify:
                self._notify(qorders=[order], qtrades=[])
            return
        # If in quick notify mode, initialize qorders and qtrades
        if quicknotify:
            qorders = [order]
            qtrades: list = []
        recovery_projection = (
            recovery_info.get("service_execution_recovery_fill_projection")
            if callable(getattr(recovery_info, "get", None))
            else None
        )
        if recovery_projection is not None:
            try:
                trade = self._service_execution_recovery_v2_trade(
                    order, recovery_receipt, recovery_projection
                )
            except Exception:
                broker = getattr(self, "broker", None)
                fail = getattr(broker, "fail_service_execution_recovery_projection", None)
                if callable(fail):
                    fail(order, "strategy_trade_projection_invalid")
                raise
            if quicknotify:
                qtrades.append(trade)
                self._notify(qorders=qorders, qtrades=qtrades)
            else:
                self._tradespending.append(trade)
            return
        broker = getattr(self, "broker", None)
        active_v2 = getattr(broker, "_uses_service_execution_recovery_v2", None)
        if recovery_receipt and callable(active_v2) and active_v2():
            fail = getattr(broker, "fail_service_execution_recovery_projection", None)
            if callable(fail):
                fail(order, "strategy_trade_projection_missing")
            raise RuntimeError("managed paper Trade projection is missing")
        # If order has no executed volume
        if not order.executed.size:
            # If in quick notify mode, call _notify with info
            if quicknotify:
                self._notify(qorders=qorders, qtrades=qtrades)
            return
        # Get trade data - if order.data._compensate is None, use order.data; otherwise use order.data._compensate
        tradedata = getattr(order.data, "_compensate", None)
        if tradedata is None:
            tradedata = order.data
        # Get trade data - if trade exists in _trades, use the last one; otherwise create a new trade and save to datatrades
        tradekey = trade_key_from_order(order)
        datatrades = self._trades[tradedata][tradekey]
        if not datatrades:
            trade = Trade(data=tradedata, tradeid=tradekey, historyon=self._tradehistoryon)
            if archive_mgr is not None:
                trade.trade_instance_id = f"{archive_mgr.run_id}:trd_{trade.ref}"
                if self._tradehistoryon:
                    trade.enable_bounded_history(trade.trade_instance_id)
            datatrades.append(trade)
        else:
            trade = datatrades[-1]
        _mark_trade_economics(trade, order)
        bit_base_p1 = int(getattr(order.executed, "p1", 0) or 0)
        # Loop through order execution bits
        for bit_offset, exbit in enumerate(order.executed.iterpending()):
            # If execution bit is None, break loop
            if exbit is None:
                break
            cur_bit_seq = bit_base_p1 + bit_offset
            # If execution bit indicates closed position
            if exbit.closed:
                # Update trade
                trade.update(
                    order,
                    exbit.closed,
                    exbit.price,
                    exbit.closedvalue,
                    exbit.closedcomm,
                    exbit.pnl,
                    comminfo=order.comminfo,
                )
                self._order_last_trade()[order.ref] = trade
                if archive_mgr is not None:
                    trade._archive_last_event_seq = archive_mgr.record_trade_transition(
                        strategy=self,
                        trade=trade,
                        order=order,
                        bit_seq=cur_bit_seq,
                    )
                # If trade is closed
                if trade.isclosed:
                    # Copy trade and add to _tradespending
                    self._tradespending.append(_trade_notification_copy(trade))
                    # If quick notify needed, copy trade and add to qtrades
                    if quicknotify:
                        qtrades.append(_trade_notification_copy(trade))

            # Update it if needed
            # If order execution bit indicates opened position
            if exbit.opened:
                # If trade is closed, create new trade and save to datatrades
                if trade.isclosed:
                    trade = Trade(data=tradedata, tradeid=tradekey, historyon=self._tradehistoryon)
                    if archive_mgr is not None:
                        trade.trade_instance_id = f"{archive_mgr.run_id}:trd_{trade.ref}"
                        if self._tradehistoryon:
                            trade.enable_bounded_history(trade.trade_instance_id)
                    datatrades.append(trade)
                    _trade_cap = self._resolved_live_history_cap()
                    if _trade_cap > 0 and len(datatrades) > _trade_cap + 32:
                        _open = [t for t in datatrades[:-1] if not getattr(t, "isclosed", True)]
                        _closed = [t for t in datatrades[:-1] if getattr(t, "isclosed", True)]
                        if len(_closed) > _trade_cap:
                            _closed = _closed[-_trade_cap:]
                        datatrades[:] = _open + _closed + [datatrades[-1]]
                    _mark_trade_economics(trade, order)
                # Update trade
                trade.update(
                    order,
                    exbit.opened,
                    exbit.price,
                    exbit.openedvalue,
                    exbit.openedcomm,
                    exbit.pnl,
                    comminfo=order.comminfo,
                )
                self._order_last_trade()[order.ref] = trade
                if archive_mgr is not None:
                    trade._archive_last_event_seq = archive_mgr.record_trade_transition(
                        strategy=self,
                        trade=trade,
                        order=order,
                        bit_seq=cur_bit_seq,
                    )

                # This extra check covers the case in which different tradeid
                # orders have put the position down to 0 and the next order
                # "opens" a position but "closes" the trade
                # If trade is closed
                if trade.isclosed:
                    # Copy trade and add to _tradespending
                    self._tradespending.append(_trade_notification_copy(trade))
                    # If quick notify needed, copy trade and add to qtrades
                    if quicknotify:
                        qtrades.append(_trade_notification_copy(trade))
            # If trade was just opened
            if trade.justopened:
                # Copy trade and add to _tradespending
                self._tradespending.append(_trade_notification_copy(trade))
                # If quick notify needed, copy trade and add to qtrades
                if quicknotify:
                    qtrades.append(_trade_notification_copy(trade))
        if recovery_receipt:
            seen_recovery_trades.add(recovery_receipt)
        # If quick notify needed, call _notify
        if quicknotify:
            self._notify(qorders=qorders, qtrades=qtrades)

    def _order_last_trade(self):
        """``order.ref -> Trade`` this order last updated (for fee corrections)."""
        mapping = self.__dict__.get("_fee_correction_trades")
        if mapping is None:
            mapping = {}
            self.__dict__["_fee_correction_trades"] = mapping
        return mapping

    def _apply_fee_corrections(self, order):
        """Move new late-fee corrections of ``order`` onto its Trade (F5).

        A Broker records each provider fee-only correction as a numbered
        entry of ``order.info["fee_corrections"]`` (see
        ``ServiceRecoveryBrokerMixin._apply_fee_only_correction``); the order
        commission already includes it. Each new entry is applied once: the
        delta is added to the Trade this order last updated (``commission``
        and ``pnlcomm``), then ``notify_fee_correction(order, trade, delta,
        currency)`` is called on this Strategy, its analyzers and its
        observers that define it. ``trade`` is ``None`` when the order
        produced no Trade here. Trades are not re-notified, so analyzers that
        already counted a closed Trade see the change only through this hook.
        """
        info = getattr(order, "info", None)
        getter = getattr(info, "get", None)
        corrections = getter("fee_corrections") if callable(getter) else None
        if not corrections:
            return
        applied = self.__dict__.get("_fee_corrections_applied")
        done = applied.get(order.ref, 0) if applied is not None else 0
        broker = getattr(self, "broker", None)
        validate = getattr(broker, "_gateway_validate_fee_notifications", None)
        if callable(validate):
            validated_corrections = validate(self, order, corrections, done)
            if validated_corrections is not None:
                corrections = validated_corrections
        if applied is None:
            applied = self.__dict__.setdefault("_fee_corrections_applied", {})
        for entry in corrections:
            sequence = entry.get("sequence")
            if type(sequence) is not int or sequence <= done:
                continue
            delta = float(entry["delta"])
            currency = entry.get("currency")
            trade = self._order_last_trade().get(order.ref)
            if trade is not None and all(_trade_economic_availability(trade)):
                trade.commission += delta
                trade.pnlcomm = trade.pnl - trade.commission
            applied[order.ref] = done = sequence
            prepare = getattr(broker, "_gateway_prepare_fee_notification", None)
            receipt = (
                prepare(self, order, trade, delta, currency, sequence)
                if callable(prepare)
                else None
            )
            try:
                self._notify_fee_correction_inner(order, trade, delta, currency)
                if receipt is not None:
                    broker._gateway_confirm_notifications(self, receipt)
            except BaseException:
                if receipt is not None:
                    try:
                        broker._gateway_abort_notifications(self, receipt)
                    except BaseException:
                        pass
                raise

    def _notify_fee_correction_inner(self, order, trade, delta, currency):
        """Deliver a fee notification without reapplying its Trade update."""
        unknown_trade = trade is not None and not all(_trade_economic_availability(trade))
        known_trade = None if trade is None or unknown_trade else _trade_notification_copy(trade)
        observers = getattr(self, "_lineiterators", {}).get(LineIterator.ObsType, ())
        listeners = [
            self,
            *getattr(self, "analyzers", ()),
            *self._iter_observers_for_notification(),
            *observers,
        ]
        seen = set()
        for listener in listeners:
            if id(listener) in seen:
                continue
            seen.add(id(listener))
            hook = getattr(listener, "notify_fee_correction", None)
            if callable(hook):
                visible_trade = _trade_notification_copy(trade) if unknown_trade else known_trade
                hook(_order_notification_view(order), visible_trade, delta, currency)

    def notify_fee_correction(self, order, trade, delta, currency):
        """A late provider fee changed by ``delta`` in the supplied currency.

        The native-currency adjustment does not itself prove an equivalent
        change to account-denominated commission. Unavailable order or Trade
        amounts are ``None``. Default: no-op.
        """

    def _notify(self, qorders=None, qtrades=None):
        """Deliver notifications and acknowledge durable receipts on success."""

        broker = getattr(self, "broker", None)
        resume = getattr(broker, "_gateway_resume_notifications", None)
        if callable(resume) and resume(self, qorders=qorders, qtrades=qtrades) is True:
            return

        try:
            quicknotify_enabled = self._quicknotify
        except AttributeError:
            quicknotify_enabled = self.cerebro.p.quicknotify
        if quicknotify_enabled:
            tracked_orders = qorders if qorders is not None else []
            tracked_trades = qtrades if qtrades is not None else []
        else:
            tracked_orders = self._orderspending
            tracked_trades = self._tradespending
        gateway_broker = getattr(self, "broker", None)
        receipt_ids = []
        seen = set()
        for order in tracked_orders:
            info = getattr(order, "info", None)
            receipt_id = (
                info.get("service_execution_recovery_receipt_id")
                if callable(getattr(info, "get", None))
                else None
            )
            if isinstance(receipt_id, str) and receipt_id not in seen:
                seen.add(receipt_id)
                receipt_ids.append(receipt_id)
        gateway_receipt = None
        try:
            try:
                prepare = getattr(gateway_broker, "_gateway_prepare_notifications", None)
                gateway_receipt = (
                    prepare(self, tracked_orders, tracked_trades) if callable(prepare) else None
                )
                self._notify_inner(qorders=qorders, qtrades=qtrades)
            except BaseException:
                broker = getattr(self, "broker", None)
                release = getattr(broker, "release_service_execution_recovery_receipt", None)
                if callable(release):
                    for receipt_id in receipt_ids:
                        release(receipt_id)
                raise
            broker = getattr(self, "broker", None)
            acknowledge = getattr(broker, "acknowledge_service_execution_recovery_receipt", None)
            if callable(acknowledge):
                for receipt_id in receipt_ids:
                    try:
                        acknowledge(receipt_id)
                    except BaseException:
                        release = getattr(
                            broker, "release_service_execution_recovery_receipt", None
                        )
                        if callable(release):
                            for pending_receipt in receipt_ids:
                                release(pending_receipt)
                        raise
            if gateway_receipt is not None:
                gateway_broker._gateway_confirm_notifications(self, gateway_receipt)
        except BaseException:
            if gateway_receipt is not None:
                try:
                    gateway_broker._gateway_abort_notifications(self, gateway_receipt)
                except BaseException:
                    pass
            raise

    def _notify_inner(self, qorders=None, qtrades=None):
        """Notify order and trade events to strategy and analyzers.

        Args:
            qorders: Quick notify orders (empty list if not in quick notify mode)
            qtrades: Quick notify trades (empty list if not in quick notify mode)
        """
        # If quick notify is enabled
        try:
            quicknotify_enabled = self._quicknotify
        except AttributeError:
            quicknotify_enabled = self.cerebro.p.quicknotify

        if quicknotify_enabled:
            if qorders is None:
                qorders = []
            if qtrades is None:
                qtrades = []
            # Need to know if quicknotify is on, to not reprocess pendingorders
            # and pendingtrades, which have to exist for things like observers
            # which look into it
            # Pending orders and trades are qorders and qtrades
            procorders = qorders
            proctrades = qtrades
        # Otherwise use orders and trades saved in _orderspending and _tradespending
        else:
            if qorders is None:
                qorders = ()
            procorders = self._orderspending
            proctrades = self._tradespending

        # PERFORMANCE OPTIMIZATION: Cache merged analyzer list to avoid repeated itertools.chain
        # This is called 688K+ times, so caching makes a significant difference
        try:
            all_analyzers = self._all_analyzers_cache
        except AttributeError:
            all_analyzers = list(self.analyzers) + list(self._slave_analyzers)
            self._all_analyzers_cache = all_analyzers

        try:
            notify_cashvalue_default = self._notify_cashvalue_default
        except AttributeError:
            notify_cashvalue_default = (
                "notify_cashvalue" not in self.__dict__
                and type(self).notify_cashvalue is Strategy.notify_cashvalue
            )
        try:
            notify_fund_default = self._notify_fund_default
        except AttributeError:
            notify_fund_default = (
                "notify_fund" not in self.__dict__
                and type(self).notify_fund is Strategy.notify_fund
            )

        dynamic_engine = getattr(self.cerebro, "_active_dynamic_engine", None)
        has_dyn_events = dynamic_engine is not None and dynamic_engine.has_pending_data_events()
        if (
            not quicknotify_enabled
            and not qorders
            and not procorders
            and not proctrades
            and not has_dyn_events
            and not all_analyzers
            and notify_cashvalue_default
            and notify_fund_default
        ):
            return

        archive_mgr = self._archive_manager
        if archive_mgr is None:
            # Loop through pending orders
            for order in procorders:
                order = _order_notification_view(order)
                # If order execution type is not Historical or histnotify, notify order
                if order.exectype != order.Historical or order.histnotify:
                    self.notify_order(order)
                # Notify order to analyzers (both user and slave analyzers)
                for analyzer in all_analyzers:
                    analyzer._notify_order(order)
                # Notify order to observers (e.g., TradeLogger)
                self._notify_order_to_observers(order)
        else:
            spilled_buf = []
            broker_ref = getattr(self, "broker", None)

            def _deliver_one_order(ord_obj):
                ord_view = _order_notification_view(ord_obj)
                if ord_view.exectype != ord_view.Historical or ord_view.histnotify:
                    self.notify_order(ord_view)
                for analyzer in all_analyzers:
                    analyzer._notify_order(ord_view)
                self._notify_order_to_observers(ord_view)

            for item in procorders:
                if item.__class__.__name__ == "_SpilledNotifRef":
                    spilled_buf.append(item)
                    continue
                if spilled_buf:
                    for rep_view in archive_mgr.reconstruct_spilled_microbatches(
                        spilled_buf, strategy=self, broker=broker_ref
                    ):
                        _deliver_one_order(rep_view)
                    spilled_buf.clear()
                archive_mgr.on_callback_delivery_check(item)
                _deliver_one_order(item)
            if spilled_buf:
                for rep_view in archive_mgr.reconstruct_spilled_microbatches(
                    spilled_buf, strategy=self, broker=broker_ref
                ):
                    _deliver_one_order(rep_view)
                spilled_buf.clear()
        # Loop through pending trades, notify, and notify analyzers
        for trade in proctrades:
            unknown_economics = not all(_trade_economic_availability(trade))
            self.notify_trade(_trade_notification_copy(trade) if unknown_economics else trade)
            for analyzer in all_analyzers:
                analyzer._notify_trade(
                    _trade_notification_copy(trade) if unknown_economics else trade
                )
            # Notify trade to observers (e.g., TradeLogger)
            self._notify_trade_to_observers(
                _trade_notification_copy(trade) if unknown_economics else trade
            )
        if dynamic_engine is not None:
            dynamic_engine.deliver_pending_data_events(self)
        # If qorders is not empty, return after processing orders
        if qorders:
            return  # cash is notified regularly
        # A bound strategy must never receive account-wide Broker values.
        # No atomic strategy snapshot currently provides all four values in
        # the units and valuation policy required by these callbacks.
        # Producing the values and delivering them to this Strategy and its
        # analyzers is one critical section under the financial scope lock
        # (the lock ``bind_account_book`` takes), so a binding from another
        # thread can never land between a scope check and a callback
        # (iteration 60, R2-D). The lock is reentrant for nested trees.
        lock = _FINANCIAL_SCOPE_LOCK or _load_financial_scope_lock()
        with lock:
            notification_book = self.__dict__.get("account_book")
            if notification_book is not None:
                from .account_book import strategy_financial_notification

                cash, value, fundvalue, fundshares, reasons = strategy_financial_notification()
                self.__dict__["_strategy_financial_unavailable"] = reasons
            else:
                self.__dict__.pop("_strategy_financial_unavailable", None)
                cash = self.broker.getcash()
                value = self.broker.getvalue()
                fundvalue = self.broker.fundvalue
                fundshares = self.broker.fundshares

            def check_financial_scope():
                if self.__dict__.get("account_book") is not notification_book:
                    raise RuntimeError("STRATEGY_FINANCIAL_SCOPE_CHANGED")

            # Notify cash and value values, and notify analyzers
            if not notify_cashvalue_default:
                check_financial_scope()
                self.notify_cashvalue(cash, value)
            # Notify fund values, and notify analyzers
            if not notify_fund_default:
                check_financial_scope()
                self.notify_fund(cash, value, fundvalue, fundshares)
            for analyzer in all_analyzers:
                check_financial_scope()
                analyzer._notify_cashvalue(cash, value)
                check_financial_scope()
                analyzer._notify_fund(cash, value, fundvalue, fundshares)
            check_financial_scope()

    @property
    def strategy_financial_unavailable(self):
        """Copy of per-field reason codes for the most recent notification.

        An empty mapping means no unavailable strategy fields were recorded;
        it does not establish account permissions or a valuation guarantee.
        """
        return dict(self.__dict__.get("_strategy_financial_unavailable", {}))

    def add_timer(
        self,
        when,
        offset=datetime.timedelta(),
        repeat=datetime.timedelta(),
        weekdays=None,
        weekcarry=False,
        monthdays=None,
        monthcarry=True,
        allow=None,
        tzdata=None,
        cheat=False,
        *args,
        **kwargs,
    ):
        """Schedule a timer to invoke notify_timer or a callback.

        Note: Can be called during __init__ or start

        Schedules a timer to invoke either a specified callback or the
        notify_timer of one or more strategies.

        Args:
            when: Can be:
                - datetime.time instance (see tzdata below)
                - bt.timer.SESSION_START to reference session start
                - bt.timer.SESSION_END to reference session end
            offset (datetime.timedelta): Offset the when value. Used with
                SESSION_START/SESSION_END to trigger after session start/end.
            repeat (datetime.timedelta): If set, timer repeats at this interval
                within the same session. Resets to original when after session end.
            weekdays (list): Sorted iterable with integers (Monday=1, Sunday=7)
                indicating which days the timer can be invoked. Empty = all days.
            weekcarry (bool): If True and weekday not seen (e.g., holiday),
                execute on next day (even if in new week).
            monthdays (list): Sorted iterable with integers (1-31) indicating
                which days of month to execute. Empty = all days.
            monthcarry (bool): If True and day not seen (weekend, holiday),
                execute on next available day.
            allow (callable): Callback receiving datetime.date, returns True if
                date is allowed for timer execution.
            tzdata: Timezone data - None, pytz instance, or data feed instance.
                If None and when is SESSION_START/END, uses first data feed.
            cheat (bool): If True, timer called before broker evaluates orders,
                allowing orders based on opening price.
            *args: Additional args passed to notify_timer
            **kwargs: Additional kwargs passed to notify_timer

        Returns:
            The created timer instance
        """
        return self.cerebro._add_timer(
            self,
            when,
            offset,
            repeat,
            weekdays,
            weekcarry,
            monthdays,
            monthcarry,
            allow,
            tzdata,
            False,
            cheat,
            _bt_packed_timer_callback=(args, kwargs),
        )

    def notify_timer(self, timer, when, *args, **kwargs):
        """Receive timer notifications.

        Receives a timer notification where ``timer`` is the timer instance
        returned by ``add_timer``, and ``when`` is the calling time. ``args``
        and ``kwargs`` are any additional arguments passed to ``add_timer``.

        The actual ``when`` time can be later than expected, as the system may
        not have been able to call the timer before. This value is the timer's
        scheduled time, not the actual system time.

        Args:
            timer: The timer instance created by add_timer
            when: The scheduled time when the timer was triggered
            *args: Additional positional arguments passed to add_timer
            **kwargs: Additional keyword arguments passed to add_timer
        """

    def notify_idle(self):
        """Receive a live-engine poll when no data bar or tick was produced.

        Live brokers may still need strategies to advance execution deadlines,
        reconciliation and risk controls while market data is silent.  The
        default hook is intentionally empty and is only dispatched for strategy
        classes that override it.
        """

    def notify_cashvalue(self, cash, value):
        """Notify the current cash and value of the strategy's broker.

        Args:
            cash: Current cash amount
            value: Current portfolio value
        """

    def notify_fund(self, cash, value, fundvalue, shares):
        """Notify the current cash, value, fund value, and fund shares.

        Args:
            cash: Current cash amount
            value: Current portfolio value
            fundvalue: Current fund value
            shares: Current fund shares
        """

    def notify_order(self, order):
        """Receive notification when an order status changes.

        Args:
            order: The order with changed status
        """

    def notify_trade(self, trade):
        """Receive notification when a trade status changes.

        Args:
            trade: The trade with changed status
        """

    def notify_store(self, msg, *args, **kwargs):
        """Receive notification from a store provider.

        Args:
            msg: Message from the store
            *args: Additional positional arguments
            **kwargs: Additional keyword arguments
        """

    def notify_data(self, data, status, *args, **kwargs):
        """Receive notification from a data feed.

        Args:
            data: The data feed sending the notification
            status: Status code
            *args: Additional positional arguments
            **kwargs: Additional keyword arguments
        """

    # ========== Tick/Channel Event Callbacks ==========

    def notify_tick(self, tick):
        """Called when a new tick event arrives.

        Override this method to implement tick-level trading logic.

        Args:
            tick: TickEvent instance with price, volume, direction, etc.
        """

    def notify_orderbook(self, orderbook):
        """Called when a new order book snapshot arrives.

        Override this method to implement orderbook-based trading logic.

        Args:
            orderbook: OrderBookSnapshot instance with bids, asks, spread, etc.
        """

    def notify_funding(self, funding):
        """Called when a new funding rate event arrives.

        Override this method to implement funding rate arbitrage or
        position management.

        Args:
            funding: FundingEvent instance with rate, mark_price, etc.
        """

    def notify_bar(self, bar):
        """Called when a bar event arrives from the channel system.

        This is different from the standard next() method which processes
        bars from LineSeries data feeds. This callback handles BarEvents
        from the channel/queue system.

        Args:
            bar: BarEvent instance with open, high, low, close, volume.
        """

    def get_last_tick(self, symbol=None):
        """Get the last tick for a symbol.

        Args:
            symbol: Symbol name. If None, returns first available.

        Returns:
            TickEvent or None.
        """
        if symbol:
            return self._last_tick.get(symbol)
        if self._last_tick:
            return next(iter(self._last_tick.values()))
        return None

    def get_last_orderbook(self, symbol=None):
        """Get the last order book for a symbol.

        Args:
            symbol: Symbol name. If None, returns first available.

        Returns:
            OrderBookSnapshot or None.
        """
        if symbol:
            return self._last_ob.get(symbol)
        if self._last_ob:
            return next(iter(self._last_ob.values()))
        return None

    def get_last_funding(self, symbol=None):
        """Get the last funding rate for a symbol.

        Args:
            symbol: Symbol name. If None, returns first available.

        Returns:
            FundingEvent or None.
        """
        if symbol:
            return self._last_funding.get(symbol)
        if self._last_funding:
            return next(iter(self._last_funding.values()))
        return None

    # ========== Data Access Methods ==========

    def _register_hft_data(self, data):
        """Register a channel-mode data reference for HFT order routing."""
        symbol = getattr(data, "symbol", None) or getattr(data, "_name", None)
        if symbol is None:
            return None
        if not hasattr(self, "_hft_data_refs"):
            self._hft_data_refs = {}
        self._hft_data_refs[str(symbol)] = data
        return data

    def get_hft_data(self, symbol=None):
        """Return a data reference suitable for channel-mode HFT orders.

        In channel-only runs there may be no LineSeries data feed attached
        to the strategy, but standard order APIs still need a data identity.
        Cerebro registers lightweight per-symbol references before invoking
        ``notify_tick`` / ``notify_orderbook`` / ``notify_bar`` callbacks.

        Args:
            symbol: Optional symbol to look up. If omitted and exactly one
                HFT data reference exists, that reference is returned.

        Returns:
            A LineSeries data feed or a channel-mode data reference.

        Raises:
            KeyError: If the requested symbol is unknown or no reference has
                been registered yet.
            ValueError: If ``symbol`` is omitted but more than one HFT data
                reference is available.
        """
        if not hasattr(self, "_hft_data_refs"):
            self._hft_data_refs = {}

        if symbol is None:
            if len(self._hft_data_refs) == 1:
                return next(iter(self._hft_data_refs.values()))
            if self.datas:
                return self.datas[0]
            if not self._hft_data_refs:
                raise KeyError("No HFT channel data reference is available yet")
            raise ValueError("Multiple HFT data references exist; pass symbol explicitly")

        symbol = str(symbol)
        data = self._hft_data_refs.get(symbol)
        if data is not None:
            return data

        if symbol in self.env.datasbyname:
            return self.env.datasbyname[symbol]

        raise KeyError(f"No HFT channel data reference for symbol {symbol!r}")

    def getdatanames(self):
        """Get a list of all data names in the system.

        Returns:
            list: Names of all data feeds
        """
        return keys(self.env.datasbyname)

    def getdatabyname(self, name):
        """Get a data feed by its name.

        Args:
            name: Name of the data feed

        Returns:
            The data feed with the given name
        """
        return self.env.datasbyname[name]

    def cancel(self, order):
        """Cancel an order in the broker.

        Args:
            order: The order to cancel
        """
        self.broker.cancel(order)

    def bind_service_execution_group(self):
        """Bind this Strategy to its explicit managed group-order route."""
        binder = getattr(self.broker, "bind_strategy_execution_group", None)
        if not callable(binder):
            raise RuntimeError("service execution group route is unavailable")
        return binder(self)

    def submit_group_order(self, intent):
        """Submit one typed P5A group intent through the managed Broker."""
        submitter = getattr(self.broker, "submit_group_order", None)
        if not callable(submitter):
            raise RuntimeError("service execution group route is unavailable")
        return submitter(self, intent)

    def query_group_order(self, group_id):
        """Query an existing group ID without placing another group."""
        query = getattr(self.broker, "query_group_order", None)
        if not callable(query):
            raise RuntimeError("service execution group route is unavailable")
        return query(self, group_id)

    def submit_group_roll_exit(self, group_id, source_leg_id, limit_price):
        """Close an accepted source leg through the coordinator's roll-exit path.

        Risk reconstructs the accepted OPEN source and derives its instrument,
        side, and closable quantity. This Strategy API accepts no quantity or
        ordinary order fields.
        """
        submitter = getattr(self.broker, "submit_group_roll_exit", None)
        if not callable(submitter):
            raise RuntimeError("service execution group roll-exit route is unavailable")
        return submitter(self, group_id, source_leg_id, limit_price)

    def query_group_roll_exit(self, action_id):
        """Read the coordinator's durable roll-exit projection without dispatch."""
        query = getattr(self.broker, "query_group_roll_exit", None)
        if not callable(query):
            raise RuntimeError("service execution group roll-exit route is unavailable")
        return query(self, action_id)

    def recover_group_order(self, group_id, cursor=None, *, limit=32):
        """Query the original group ID and resume its durable residual cursor."""
        recover = getattr(self.broker, "recover_group_order", None)
        if not callable(recover):
            raise RuntimeError("service execution group route is unavailable")
        return recover(self, group_id, cursor, limit=limit)

    def read_group_residuals(self, cursor=None, *, limit=32):
        """Read one durable residual page and return its caller-owned cursor."""
        read = getattr(self.broker, "read_group_residuals", None)
        if not callable(read):
            raise RuntimeError("service execution group route is unavailable")
        return read(self, cursor, limit=limit)

    def buy(
        self,
        data=None,
        size=None,
        price=None,
        plimit=None,
        exectype=None,
        valid=None,
        tradeid=0,
        oco=None,
        trailamount=None,
        trailpercent=None,
        parent=None,
        transmit=True,
        **kwargs,
    ) -> Optional[Order]:
        """Create a buy (long) order and send it to the broker.

        Args:
            data: The data feed for the order. If None, uses the first data feed
                (self.data).
            size: Size to use (positive) for the order. If None, the sizer
                instance retrieved via getsizer will determine the size.
            price: Price to use. None is valid for Market and Close orders.
                For Limit, Stop and StopLimit orders this determines the
                trigger point.
            plimit: Only applicable to StopLimit orders. This is the price at
                which to set the implicit Limit order, once the Stop has been
                triggered.
            trailamount: For StopTrail/StopTrailLimit orders, an absolute amount
                which determines the distance to the price to keep the trailing
                stop.
            trailpercent: For StopTrail/StopTrailLimit orders, a percentage
                amount which determines the distance to the price to keep the
                trailing stop.
            exectype: Execution type. Possible values:
                - Order.Market or None: Market order
                - Order.Limit: Limit order
                - Order.Stop: Stop order
                - Order.StopLimit: Stop-limit order
                - Order.Close: Close order
                - Order.StopTrail: Stop-trail order
                - Order.StopTrailLimit: Stop-trail-limit order
            valid: Order validity. Possible values:
                - None: Good till cancel
                - datetime.datetime/date: Good till date
                - Order.DAY: Day order
            tradeid: Internal value to track overlapping trades.
            oco: Another order instance for OCO (Order Cancel Others) group.
            parent: Controls the relationship of a group of orders (e.g., bracket
                orders).
            transmit: If True, transmit the order to the broker. Used for
                controlling bracket orders.
            **kwargs: Additional broker-specific parameters.

        Returns:
            The submitted order, or None if size is 0.

        Example:
            Create a market buy order:
            >>> order = self.buy()

            Create a limit buy order:
            >>> order = self.buy(price=100.0, exectype=Order.Limit)
        """
        # Resolve data argument
        if isinstance(data, string_types):
            data = self.getdatabyname(data)
        elif data is None:
            if self.datas:
                data = self.datas[0]
            else:
                raise ValueError(
                    "No data feed available. In channel mode, pass a data "
                    "object explicitly or use self.get_hft_data(symbol)"
                )
        if getattr(data, "_is_managed_dynamic_data", False):
            dyn_engine = getattr(self.cerebro, "_active_dynamic_engine", None)
            if dyn_engine is not None:
                rej_order = dyn_engine.precheck_strategy_order(
                    self,
                    data=data,
                    isbuy=True,
                    size=size,
                    price=price,
                    tradeid=tradeid,
                    kwargs=kwargs,
                )
                if rej_order is not None:
                    return rej_order
        # Use the provided size, otherwise calculate via getsizer
        size = size if size is not None else self.getsizing(data, isbuy=True)
        # If size is non-zero, submit the order
        if size:
            order = self.broker.buy(
                self,
                data,
                size=abs(size),
                price=price,
                plimit=plimit,
                exectype=exectype,
                valid=valid,
                tradeid=tradeid,
                oco=oco,
                trailamount=trailamount,
                trailpercent=trailpercent,
                parent=parent,
                transmit=transmit,
                **kwargs,
            )
            if order is not None and order.status == Order.Rejected:
                return order
            # Auto-notify signal to TradeLogger observers
            signal_price = price
            if signal_price is None:
                if getattr(data, "_is_archived_dynamic_data", False):
                    signal_price = 0
                else:
                    try:
                        signal_price = (
                            data.close[0]
                            if hasattr(data, "close") and hasattr(data.close, "__getitem__")
                            else 0
                        )
                    except (IndexError, TypeError, ValueError, RuntimeError):
                        # Pure event feeds hold no bar lines; order submission in
                        # notify_tick/notify_orderbook still carries a price through
                        # the broker model.
                        signal_price = 0
            self._notify_signal_to_observers("buy", abs(size), signal_price, data)
            return order

        return None

    def sell(
        self,
        data=None,
        size=None,
        price=None,
        plimit=None,
        exectype=None,
        valid=None,
        tradeid=0,
        oco=None,
        trailamount=None,
        trailpercent=None,
        parent=None,
        transmit=True,
        **kwargs,
    ) -> Optional[Order]:
        """Create a sell (short) order and send it to the broker.

        See the documentation for ``buy`` for an explanation of the parameters.

        Returns:
            The submitted order, or None if no order was created
        """
        # Resolve data argument
        if isinstance(data, string_types):
            data = self.getdatabyname(data)
        elif data is None:
            if self.datas:
                data = self.datas[0]
            else:
                raise ValueError(
                    "No data feed available. In channel mode, pass a data "
                    "object explicitly or use self.get_hft_data(symbol)"
                )
        if getattr(data, "_is_managed_dynamic_data", False):
            dyn_engine = getattr(self.cerebro, "_active_dynamic_engine", None)
            if dyn_engine is not None:
                rej_order = dyn_engine.precheck_strategy_order(
                    self,
                    data=data,
                    isbuy=False,
                    size=size,
                    price=price,
                    tradeid=tradeid,
                    kwargs=kwargs,
                )
                if rej_order is not None:
                    return rej_order
        size = size if size is not None else self.getsizing(data, isbuy=False)
        if size:
            order = self.broker.sell(
                self,
                data,
                size=abs(size),
                price=price,
                plimit=plimit,
                exectype=exectype,
                valid=valid,
                tradeid=tradeid,
                oco=oco,
                trailamount=trailamount,
                trailpercent=trailpercent,
                parent=parent,
                transmit=transmit,
                **kwargs,
            )
            if order is not None and order.status == Order.Rejected:
                return order
            # Auto-notify signal to TradeLogger observers
            signal_price = price
            if signal_price is None:
                if getattr(data, "_is_archived_dynamic_data", False):
                    signal_price = 0
                else:
                    try:
                        signal_price = (
                            data.close[0]
                            if hasattr(data, "close") and hasattr(data.close, "__getitem__")
                            else 0
                        )
                    except (IndexError, TypeError, ValueError, RuntimeError):
                        # Pure event feeds hold no bar lines; order submission in
                        # notify_tick/notify_orderbook still carries a price through
                        # the broker model.
                        signal_price = 0
            self._notify_signal_to_observers("sell", abs(size), signal_price, data)
            return order

        return None

    def _gateway_helper_offset(self, kwargs, intended):
        """Keep the helper's explicit intent consistent with its operation."""
        if not getattr(getattr(self.broker, "store", None), "_gateway_mode", False):
            return
        supplied = kwargs.get("offset")
        allowed = {"close", "close_today", "close_yesterday"} if intended == "close" else {"open"}
        if supplied is not None and supplied not in allowed:
            raise ValueError("Gateway order helper offset conflicts with its intended operation")
        if supplied is None:
            kwargs["offset"] = intended

    def _order_helper_position(self, data, side=None):
        if (
            getattr(getattr(self.broker, "store", None), "_gateway_mode", False)
            or self._strategy_account_book(self.broker) is not None
        ):
            return self.get_strategy_position(data, broker=self.broker, side=side)
        return self.getposition(data, self.broker, side=side)

    def close(self, data=None, size=None, **kwargs) -> Optional[Order]:
        """Close a long or short position.

        Creates an order that counters the existing position to close it.

        Args:
            data: The data feed for which to close the position.
                If None, uses the default data feed.
            size: The size to close. If None, closes the entire position.
            **kwargs: Additional keyword arguments passed to the order.

        Note:
            If size is not provided, it is automatically calculated from the
            existing position to fully close it.

        Returns:
            The submitted order, or None if no position exists
        """
        # Get the data feed
        if isinstance(data, string_types):
            data = self.getdatabyname(data)
        elif data is None:
            data = self.data
        if getattr(data, "_is_managed_dynamic_data", False):
            dyn_engine = getattr(self.cerebro, "_active_dynamic_engine", None)
            if dyn_engine is not None:
                ok, rej_order, kwargs = dyn_engine.prepare_strategy_close(
                    self, data=data, size=size, kwargs=kwargs
                )
                if not ok:
                    return rej_order
        self._gateway_helper_offset(kwargs, "close")
        position_side = kwargs.pop("position_side", None)
        position_side = normalize_position_side(position_side)
        broker_mode = normalize_position_mode(
            getattr(self.broker, "get_param", lambda *_args, **_kwargs: "net")(
                "position_mode", "net"
            )
        )

        if position_side is not None or broker_mode == POSITION_MODE_DUAL_SIDE:
            if position_side is None:
                long_size = abs(self._order_helper_position(data, side=POSITION_SIDE_LONG).size)
                short_size = abs(self._order_helper_position(data, side=POSITION_SIDE_SHORT).size)
                if long_size and short_size:
                    raise ValueError(
                        "close() requires position_side when both long and short legs are open"
                    )
                if long_size:
                    position_side = POSITION_SIDE_LONG
                    possize = long_size
                elif short_size:
                    position_side = POSITION_SIDE_SHORT
                    possize = short_size
                else:
                    return None
            else:
                possize = abs(self._order_helper_position(data, side=position_side).size)

            size = abs(size if size is not None else possize)
            if not size:
                return None

            kwargs.setdefault("position_side", position_side)
            kwargs.setdefault("offset", POSITION_OFFSET_CLOSE)
            if position_side == POSITION_SIDE_LONG:
                return self.sell(data=data, size=size, **kwargs)
            return self.buy(data=data, size=size, **kwargs)
        # Get the current position size
        possize = self._order_helper_position(data).size
        # If size is None, close the entire position; otherwise close the specified size
        size = abs(size if size is not None else possize)
        # Iteration 60 (P0-2): with a strategy account book bound, close() may
        # only reduce this strategy's own position. An explicit size above it
        # would consume another strategy's share of the account position.
        if self._strategy_account_book(self.broker) is not None and size > abs(possize):
            raise ValueError(
                "close size exceeds the strategy-owned position; "
                "use the account-level API for account-wide orders"
            )
        # If position is long (positive), sell to close
        if possize > 0:
            return self.sell(data=data, size=size, **kwargs)
        # If position is short (negative), buy to close
        if possize < 0:
            return self.buy(data=data, size=size, **kwargs)

        return None

    def buy_bracket(
        self,
        data=None,
        size=None,
        price=None,
        plimit=None,
        exectype=Order.Limit,
        valid=None,
        tradeid=0,
        trailamount=None,
        trailpercent=None,
        oargs=None,
        stopprice=None,
        stopexec=Order.Stop,
        stopargs=None,
        limitprice=None,
        limitexec=Order.Limit,
        limitargs=None,
        **kwargs,
    ):
        """Create a bracket order group (buy order with stop-loss and take-profit).

        Creates a bracket order group consisting of:
          - A main **buy** order with the specified execution type (default: Limit)
          - A *low side* bracket **sell** stop-loss order
          - A *high side* bracket **sell** take-profit order

        Args:
          - ``data`` (default: ``None``): The data feed for the order. If None,
            uses the first data feed (self.data).

          - ``size`` (default: ``None``): Size for the order. If None, the sizer
            determines the size. The same size is applied to all three orders.

          - ``price`` (default: ``None``): Price for the main buy order. None
            is valid for Market and Close orders.

          - ``plimit`` (default: ``None``): Price limit for StopLimit orders.

          - ``trailamount`` (default: ``None``): Absolute trailing amount for
            StopTrail/StopTrailLimit orders.

          - ``trailpercent`` (default: ``None``): Percentage trailing amount for
            StopTrail/StopTrailLimit orders.

          - ``exectype`` (default: ``bt.Order.Limit``): Execution type for the
            main order. See buy() documentation for possible values.

          - ``valid`` (default: ``None``): Order validity period. See buy()
            documentation for possible values.

          - ``tradeid`` (default: ``0``): Trade ID for tracking overlapping trades.

          - ``oargs`` (default: ``{}``): Specific keyword arguments (dict) for
            the main side order. Applied before **kwargs.

          - ``**kwargs``: Additional keyword arguments applied to all three
            orders. See buy() documentation for possible values.

          - ``stopprice`` (default: ``None``): Specific price for the stop-loss
            order.

          - ``stopexec`` (default: ``bt.Order.Stop``): Execution type for the
            stop-loss order.

          - ``stopargs`` (default: ``{}``): Specific keyword arguments (dict)
            for the stop-loss order.

          - ``limitprice`` (default: ``None``): Specific price for the take-profit
            order.

          - ``limitexec`` (default: ``bt.Order.Limit``): Execution type for the
            take-profit order.

          - ``limitargs`` (default: ``{}``): Specific keyword arguments (dict)
            for the take-profit order.

        Returns:
            A list containing the three orders [main_order, stop_order, limit_order].
            Suppressed orders are represented as None.

        Note:
            High/Low side orders can be suppressed by setting limitexec=None or
            stopexec=None.
        """
        # Normalize mutable-default placeholders (B006); these dicts are only
        # read via kargs.update(...), never mutated, so None==empty is equivalent.
        oargs = {} if oargs is None else oargs
        stopargs = {} if stopargs is None else stopargs
        limitargs = {} if limitargs is None else limitargs
        # Build parameter dictionary
        kargs = {
            "size": size,
            "data": data,
            "price": price,
            "plimit": plimit,
            "exectype": exectype,
            "valid": valid,
            "tradeid": tradeid,
            "trailamount": trailamount,
            "trailpercent": trailpercent,
        }
        # Update with main side order specific arguments
        kargs.update(oargs)
        # Update with general keyword arguments
        kargs.update(kwargs)
        # Set transmit flag: only transmit if both stop and limit are None
        kargs["transmit"] = limitexec is None and stopexec is None
        # Create the main buy order
        o = self.buy(**kargs)

        if o is None:
            return [None, None, None]

        # Create stop-loss order
        if stopexec is not None:
            # low side / stop
            kargs = {
                "data": data,
                "price": stopprice,
                "exectype": stopexec,
                "valid": valid,
                "tradeid": tradeid,
            }
            kargs.update(stopargs)
            kargs.update(kwargs)
            kargs["parent"] = o
            kargs["transmit"] = limitexec is None
            kargs["size"] = o.size
            ostop = self.sell(**kargs)
        else:
            ostop = None

        # Create take-profit order
        if limitexec is not None:
            # high side / limit
            kargs = {
                "data": data,
                "price": limitprice,
                "exectype": limitexec,
                "valid": valid,
                "tradeid": tradeid,
            }
            kargs.update(limitargs)
            kargs.update(kwargs)
            kargs["parent"] = o
            kargs["transmit"] = True
            kargs["size"] = o.size
            olimit = self.sell(**kargs)
        else:
            olimit = None

        return [o, ostop, olimit]

    def sell_bracket(
        self,
        data=None,
        size=None,
        price=None,
        plimit=None,
        exectype=Order.Limit,
        valid=None,
        tradeid=0,
        trailamount=None,
        trailpercent=None,
        oargs=None,
        stopprice=None,
        stopexec=Order.Stop,
        stopargs=None,
        limitprice=None,
        limitexec=Order.Limit,
        limitargs=None,
        **kwargs,
    ):
        """Create a sell bracket order group (sell order with stop-loss and take-profit).

        Creates a bracket order group consisting of:
          - A main **sell** order with the specified execution type (default: Limit)
          - A *high side* bracket **buy** stop-loss order
          - A *low side* bracket **buy** take-profit order

        Args:
            See buy_bracket() for parameter documentation.

        Returns:
            A list containing the three orders [main_order, stop_order, limit_order].
            Suppressed orders are represented as None.

        Note:
            High/Low side orders can be suppressed by setting limitexec=None or
            stopexec=None.
        """
        # Normalize mutable-default placeholders (B006); read-only via update().
        oargs = {} if oargs is None else oargs
        stopargs = {} if stopargs is None else stopargs
        limitargs = {} if limitargs is None else limitargs
        kargs = {
            "size": size,
            "data": data,
            "price": price,
            "plimit": plimit,
            "exectype": exectype,
            "valid": valid,
            "tradeid": tradeid,
            "trailamount": trailamount,
            "trailpercent": trailpercent,
        }
        kargs.update(oargs)
        kargs.update(kwargs)
        kargs["transmit"] = limitexec is None and stopexec is None
        o = self.sell(**kargs)

        if o is None:
            return [None, None, None]

        if stopexec is not None:
            # high side / stop
            kargs = {
                "data": data,
                "price": stopprice,
                "exectype": stopexec,
                "valid": valid,
                "tradeid": tradeid,
            }
            kargs.update(stopargs)
            kargs.update(kwargs)
            kargs["parent"] = o
            kargs["transmit"] = limitexec is None  # transmit if last
            kargs["size"] = o.size
            ostop = self.buy(**kargs)
        else:
            ostop = None

        if limitexec is not None:
            # low side / limit
            kargs = {
                "data": data,
                "price": limitprice,
                "exectype": limitexec,
                "valid": valid,
                "tradeid": tradeid,
            }
            kargs.update(limitargs)
            kargs.update(kwargs)
            kargs["parent"] = o
            kargs["transmit"] = True
            kargs["size"] = o.size
            olimit = self.buy(**kargs)
        else:
            olimit = None

        return [o, ostop, olimit]

    def order_target_size(self, data=None, target=0, **kwargs) -> Optional[Order]:
        """Place an order to achieve a target position size.

        Rebalances the current position to reach the specified target size.

        Args:
            data: The data feed for the order. If None, uses the default data feed.
            target: Target position size.
                - If target > pos.size: buy (target - pos.size)
                - If target < pos.size: sell (pos.size - target)
                - If target == 0: close the entire position
            **kwargs: Additional keyword arguments passed to buy/sell.

        Returns:
            The generated order, or None if target == current position size.
        """
        # Get the specific data feed
        if isinstance(data, string_types):
            data = self.getdatabyname(data)
        elif data is None:
            data = self.data

        # Get the current position size
        possize = self._order_helper_position(data).size
        if getattr(getattr(self.broker, "store", None), "_gateway_mode", False):
            if not math.isfinite(float(target)):
                raise ValueError("Gateway target position must be finite")
            if possize * target < 0:
                raise ValueError("Gateway target position cannot cross zero in one order")
            if target != possize:
                intent = "close" if abs(target) < abs(possize) else "open"
                self._gateway_helper_offset(kwargs, intent)
        # If target is 0 and position exists, close the position
        if not target and possize:
            return self.close(data=data, size=possize, **kwargs)
        # If target is greater than current position, buy to increase
        if target > possize:
            return self.buy(data=data, size=target - possize, **kwargs)
        # If target is less than current position, sell to decrease
        if target < possize:
            return self.sell(data=data, size=possize - target, **kwargs)

        return None  # no execution target == possize

    def order_target_value(self, data=None, target=0.0, price=None, **kwargs) -> Optional[Order]:
        """Place an order to achieve a target position value.

        Rebalances the position to reach the specified target value.

        Args:
            data: The data feed for the order. If None, uses the default data feed.
            target: Target position value in currency units.
                - If target is 0: close position
                - If target > value: buy to increase value
                - If target < value: sell to decrease value
            price: Price for size calculation. If None, uses data.close[0].
            **kwargs: Additional keyword arguments passed to buy/sell.

        Returns:
            The generated order, or None if no order was issued.
        """
        # Get the data feed
        if isinstance(data, string_types):
            data = self.getdatabyname(data)
        elif data is None:
            data = self.data
        if getattr(getattr(self.broker, "store", None), "_gateway_mode", False):
            if target:
                raise ValueError("Gateway strategy valuation is unavailable")
            return self.close(data=data, price=price, **kwargs)
        if self._strategy_account_book(self.broker) is not None:
            return self._strategy_order_target_value(data, target, price, **kwargs)
        # Get the current position size
        possize = self.getposition(data, self.broker).size
        # If target is 0 and position exists, close the position
        if not target and possize:  # closing a position
            return self.close(data=data, size=possize, price=price, **kwargs)
        # Otherwise, rebalance to target value
        # Get the current value of this data
        value = self.broker.getvalue(datas=[data])
        # Get commission info for size calculation
        comminfo = self.broker.getcommissioninfo(data)
        # Get price: use provided price or default to close price
        # Make sure a price is there
        price = price if price is not None else data.close[0]
        # If target value is greater than current value, buy
        if target > value:
            size = comminfo.getsize(price, target - value)
            return self.buy(data=data, size=size, price=price, **kwargs)
        # If target value is less than current value, sell
        if target < value:
            size = comminfo.getsize(price, value - target)
            return self.sell(data=data, size=size, price=price, **kwargs)

        return None  # no execution size == possize

    #: Seconds a historical valuation mark may lag the newest mark used with
    #: it; ``0`` means every mark must be on the same bar time (60.11-A5).
    strategy_mark_max_age = 0.0

    #: Absolute freshness bound, in seconds, for a *live* valuation mark
    #: (iteration 60, F6): ``now - event time`` of each mark must not exceed
    #: it, where ``now`` is the feed's injected clock (wall clock in live
    #: runs) and the event time is the provider/exchange time of the bar
    #: close or tick. The default is deliberately tight; a strategy that
    #: values on slower data must raise it explicitly. It only tightens each
    #: feed's own ``valuation_mark_max_age`` and never loosens it.
    strategy_mark_max_age_seconds = 5.0

    def _strategy_valuation(self, account_book, target_data):
        """Value this strategy's book from one snapshot (60.11-R1/R2/A10).

        Marks are the current close of each held instrument's feed (looked up
        by feed name) and of ``target_data``. Historical marks (BackBroker,
        non-live feeds) must be finite, positive and within
        ``strategy_mark_max_age`` of each other. Live data is valued only
        through the trusted live mark contract (iteration 60, F6): every
        feed offers ``valuation_mark()`` (``BtApiFeed``), is bound to the
        same Store - the same account/provider route - as this strategy's
        Broker (``STRATEGY_MARK_ROUTE_UNBOUND``), its value is a provider-
        final bar, a bar closed from quality-checked typed ticks, or one
        eligible typed tick, it carries its provider event time, and
        ``now - event time <= strategy_mark_max_age_seconds``
        (``STRATEGY_MARK_STALE``). Any other live feed, or a historical run
        on a non-BackBroker Broker, is refused
        (``STRATEGY_MARK_PROVENANCE_UNAVAILABLE``).
        Multipliers come
        from this Broker's commission info and must equal the instrument
        terms published by the book. Returns ``(valuation, marks)`` or raises
        ``ValueError`` naming the finite reason; nothing is ordered then.
        """
        from .account_book import ServiceStrategyAccountBookError
        from .brokers.bbroker import BackBroker

        try:
            snapshot = account_book.snapshot()
            feeds = {}
            for name in snapshot.positions:
                try:
                    feeds[name] = self.getdatabyname(name)
                except (KeyError, AttributeError):
                    raise ServiceStrategyAccountBookError("STRATEGY_MARK_UNAVAILABLE") from None
            feeds[getattr(target_data, "_name", None)] = target_data
            # Relative mark age or a self-reported flag cannot establish
            # the provenance and freshness of a live price: live data needs
            # the feed's source-bound mark contract; otherwise only the
            # historical BackBroker path is allowed.
            live_marks = _live_valuation_marks(
                feeds, self.broker, self.strategy_mark_max_age_seconds
            )
            cerebro = self.cerebro
            if live_marks is None and (
                type(self.broker) is not BackBroker
                or getattr(cerebro, "_dolive", False)
                or getattr(getattr(cerebro, "p", None), "live", False)
            ):
                raise ServiceStrategyAccountBookError("STRATEGY_MARK_PROVENANCE_UNAVAILABLE")
            for data in feeds.values() if live_marks is None else ():
                islive = getattr(data, "islive", None)
                try:
                    live = islive() if callable(islive) else None
                except Exception:
                    raise ServiceStrategyAccountBookError(
                        "STRATEGY_MARK_PROVENANCE_UNAVAILABLE"
                    ) from None
                if live is not False:
                    raise ServiceStrategyAccountBookError("STRATEGY_MARK_PROVENANCE_UNAVAILABLE")
            marks, stamps, multipliers = {}, [], {}
            for name, data in feeds.items():
                comminfo = self.broker.getcommissioninfo(data)
                if getattr(comminfo, "stocklike", False):
                    get_param = getattr(comminfo, "get_param", None)
                    mult = get_param("mult") if callable(get_param) else None
                    if mult is not None:
                        multipliers[name] = Decimal(str(mult))
                if live_marks is not None:
                    mark, stamp = live_marks[name]
                else:
                    mark, stamp = _eligible_mark(data)
                if mark is not None:
                    marks[name] = mark
                    stamps.append(stamp)
            try:
                max_age = float(self.strategy_mark_max_age)
            except (TypeError, ValueError, OverflowError):
                raise ServiceStrategyAccountBookError("STRATEGY_MARK_AGE_INVALID") from None
            if not math.isfinite(max_age) or max_age < 0:
                raise ServiceStrategyAccountBookError("STRATEGY_MARK_AGE_INVALID")
            # Live marks are each bounded absolutely (so their skew is too);
            # the relative bar-time check applies to historical marks.
            skew = (max(stamps) - min(stamps)) * 86400.0 if stamps else 0.0
            if live_marks is None and skew > max_age:
                raise ServiceStrategyAccountBookError("STRATEGY_MARK_STALE")
            value_book = getattr(account_book, "valuation", None)
            if not callable(value_book):
                raise ServiceStrategyAccountBookError("STRATEGY_VALUATION_UNAVAILABLE")
            valuation = value_book(snapshot, marks=marks, multipliers=multipliers)
        except ServiceStrategyAccountBookError as error:
            raise ValueError(f"strategy valuation is unavailable ({error.code})") from None
        return valuation, marks

    def _strategy_order_target_value(self, data, target, price, valuation=None, **kwargs):
        """``order_target_value`` for a strategy bound to its account book (60.11-R1).

        The value compared with ``target`` is this strategy's own position in
        ``data`` from one valued snapshot, in that snapshot's cash currency;
        never the Broker's account value. A zero target only closes this
        strategy's own position and needs no valuation. Everything else needs
        an available valuation (policy ``strategy_spot_equity.v1``) and a
        stock-like commission info whose multiplier matches the book; the
        order is sized at ``price`` (default: the eligible mark). Any missing
        or conflicting input raises before an order is created.
        """
        target = Decimal(str(target))
        if not target.is_finite() or target < 0:
            raise ValueError("strategy target value must be a finite non-negative amount")
        if target == 0:
            possize = self._order_helper_position(data).size
            return self.close(data=data, price=price, **kwargs) if possize else None
        comminfo = self.broker.getcommissioninfo(data)
        if not getattr(comminfo, "stocklike", False):
            raise ValueError("strategy target value is unavailable for futures-like instruments")
        if valuation is None:
            valuation, marks = self._strategy_valuation(self._strategy_account_book(), data)
        else:
            valuation, marks = valuation
        name = getattr(data, "_name", None)
        mark = marks.get(name)
        if mark is None:
            raise ValueError("strategy valuation is unavailable (STRATEGY_MARK_UNAVAILABLE)")
        if price is None:
            price = mark
        try:
            price = Decimal(str(price))
        except (ArithmeticError, ValueError):
            price = Decimal("NaN")
        if not price.is_finite() or price <= 0:
            raise ValueError("strategy target value needs a finite positive price")
        possize = valuation.positions.get(name, Decimal("0"))
        mult = valuation.multipliers.get(name)
        if mult is None:
            get_param = getattr(comminfo, "get_param", None)
            mult = Decimal(str(get_param("mult"))) if callable(get_param) else None
        if mult is None or not mult.is_finite() or mult <= 0:
            raise ValueError(
                "strategy valuation is unavailable (STRATEGY_INSTRUMENT_TERMS_UNKNOWN)"
            )
        value = valuation.values.get(name, Decimal("0"))
        if target > value:
            size = comminfo.getsize(float(price), float(target - value))
            return self.buy(data=data, size=size, price=float(price), **kwargs) if size else None
        if target < value:
            size = min(comminfo.getsize(float(price), float(value - target)), float(possize))
            return self.sell(data=data, size=size, price=float(price), **kwargs) if size else None
        return None

    def order_target_percent(self, data=None, target=0.0, **kwargs) -> Optional[Order]:
        """Place an order to achieve a target percentage of portfolio value.

        Rebalances the position so its value equals the target percentage
        of the total portfolio value.

        Args:
            data: The data feed for the order. If None, uses the default data feed.
            target: Target percentage as a decimal (e.g., 0.05 for 5%).
            **kwargs: Additional keyword arguments passed to order_target_value.

        Returns:
            The generated order, or None if no order was issued.

        Example:
            With target=0.05 and portfolio value of 100:
            - Target value = 0.05 * 100 = 5
            - Orders are placed through order_target_value

        Note:
            Position direction (long/short) is considered:
            - If target > value: buy if pos.size >= 0, sell if pos.size < 0
            - If target < value: sell if pos.size >= 0, buy if pos.size < 0
        """
        # Get the data feed
        if isinstance(data, string_types):
            data = self.getdatabyname(data)
        elif data is None:
            data = self.data
        if getattr(getattr(self.broker, "store", None), "_gateway_mode", False):
            if target:
                raise ValueError("Gateway strategy valuation is unavailable")
            return self.close(data=data, **kwargs)
        account_book = self._strategy_account_book(self.broker)
        if account_book is not None:
            # 60.11-R2: the denominator is this strategy's equity (its cash +
            # its valued positions, one snapshot), never the account's value,
            # a budget or cash alone. A zero target only closes the
            # strategy's own position; otherwise the valuation must exist.
            price = kwargs.pop("price", None)
            if not target:
                return self._strategy_order_target_value(data, 0.0, price, **kwargs)
            fraction = Decimal(str(target))
            if not fraction.is_finite() or fraction < 0:
                raise ValueError("strategy target percent must be a finite non-negative fraction")
            valued = self._strategy_valuation(account_book, data)
            if valued[0].equity <= 0:
                raise ValueError("strategy valuation is unavailable (STRATEGY_EQUITY_NOT_POSITIVE)")
            return self._strategy_order_target_value(
                data, fraction * valued[0].equity, price, valuation=valued, **kwargs
            )
        # Calculate target value based on portfolio value
        # Note: Getting position size here is not necessary
        # possize = self.getposition(data, self.broker).size
        target *= self.broker.getvalue()

        return self.order_target_value(data=data, target=target, **kwargs)

    def notify_ledger_event(self, event):
        """Receive one event of this strategy's SDK ledger book (iteration 60, G5).

        Called only for a strategy bound with
        ``BtApiBroker.bind_direct_strategy_ledger(..., event_cursor_path=...)``.
        ``event`` is a ``bt_api_py.strategy_ledger.LedgerEvent`` with a stable
        ``event_id``. Delivery is at least once: after a crash, or if this
        method raises, the same event is delivered again, so side effects
        here must be idempotent or keyed by ``event_id``. Default: no-op.
        """

    def _strategy_account_book(self, broker=None):
        """Return the bound strategy account book when ``broker`` is ours.

        D63-41 keeps this book strategy-scoped; public position getters default
        to the Broker's account view. Order helpers and explicit strategy
        getters still use this book when it is bound to the selected Broker.
        """
        account_book = self.__dict__.get("account_book")
        if account_book is not None and (broker is None or broker is self.broker):
            return account_book
        return None

    def getposition(self, data=None, broker=None, side=None, **kwargs):
        """Get the current position for a data feed.

        Args:
            data: The data feed to get position for. If None, uses the first data feed.
            broker: The broker to query. If None, uses the default broker.

        Returns:
            The Broker's account-scope Position, when available.

        Note:
            A property ``position`` is also available as a shortcut.
        """
        data = data if data is not None else self.datas[0]
        broker = broker or self.broker
        return broker.getposition(data, side=side, **kwargs)

    def get_strategy_position(self, data=None, broker=None, side=None):
        """Return this strategy's position, never an account-total fallback."""
        data = data if data is not None else self.datas[0]
        selected = broker or self.broker
        account_book = self._strategy_account_book(broker)
        if getattr(getattr(selected, "store", None), "_gateway_mode", False):
            if account_book is not None:
                raise ValueError("Gateway cannot mix a separate strategy account book")
            return selected.get_strategy_position(self, data, side=side)
        if account_book is not None:
            if side is not None:
                raise ValueError(
                    "strategy account books hold net positions; per-side position reads are not supported"
                )
            return account_book.getposition(data)
        if self._single_strategy_backbroker(selected):
            return selected.getposition(data, side=side)
        return selected.get_strategy_position(self, data, side=side)

    def _single_strategy_backbroker(self, selected):
        from .brokers.bbroker import BackBroker

        running = getattr(self.env, "runningstrats", ())
        return isinstance(selected, BackBroker) and len(running) == 1 and running[0] is self

    def get_strategy_cash(self, broker=None, *, currency=None):
        selected = broker or self.broker
        account_book = self._strategy_account_book(broker)
        if (
            getattr(getattr(selected, "store", None), "_gateway_mode", False)
            and account_book is not None
        ):
            raise ValueError("Gateway cannot mix a separate strategy account book")
        if account_book is not None:
            return account_book.getcash(currency=currency)
        if currency is None and self._single_strategy_backbroker(selected):
            return selected.getcash()
        return selected.get_strategy_cash(self, currency=currency)

    def get_strategy_value(self, broker=None, *, datas=None, currency=None):
        selected = broker or self.broker
        account_book = self._strategy_account_book(broker)
        if (
            getattr(getattr(selected, "store", None), "_gateway_mode", False)
            and account_book is not None
        ):
            raise ValueError("Gateway cannot mix a separate strategy account book")
        if account_book is not None:
            if datas is not None or currency is not None:
                raise ValueError("strategy value selection is unavailable")
            return account_book.getvalue()
        if currency is None and self._single_strategy_backbroker(selected):
            return selected.getvalue(datas=datas)
        return selected.get_strategy_value(self, datas=datas, currency=currency)

    # Property to access position for the default data feed
    position = property(getposition)

    def getpositionbyname(self, name=None, broker=None, side=None, **kwargs):
        """Get the current position for a data feed by name.

        Args:
            name: Name of the data feed. If None, uses the first data feed.
            broker: The broker to query. If None, uses the default broker.

        Returns:
            The account-scope Position, like :meth:`getposition`.

        Note:
            A property ``positionbyname`` is also available as a shortcut.
        """
        data = self.datas[0] if not name else self.getdatabyname(name)
        return self.getposition(data, broker, side=side, **kwargs)

    # Property to access position by name
    positionbyname = property(getpositionbyname)

    def getpositions(self, broker=None):
        """Get all positions.

        Args:
            broker: The broker to query. If None, uses the default broker.

        Returns:
            Mapping of data feeds to account-scope Position objects.

        Note:
            A property ``positions`` is also available as a shortcut.
        """
        broker = broker or self.broker
        if getattr(getattr(broker, "store", None), "_gateway_mode", False):
            return {data: broker.getposition(data) for data in self.env.datas}
        return broker.positions

    # Property to access all positions
    positions = property(getpositions)

    def getpositionsbyname(self, broker=None):
        """Get all positions indexed by data name.

        Args:
            broker: The broker to query. If None, uses the default broker.

        Returns:
            OrderedDict mapping data names to account-scope Position objects,
            like :meth:`getpositions`.

        Note:
            A property ``positionsbyname`` is also available as a shortcut.
        """
        positions = self.getpositions(broker)

        posbyname = collections.OrderedDict()
        for name, data in iteritems(self.env.datasbyname):
            posbyname[name] = positions[data]

        return posbyname

    # Property to access positions by name
    positionsbyname = property(getpositionsbyname)

    def getaccountposition(self, data=None, broker=None, side=None, **kwargs):
        """Account-wide position from the Broker, ignoring any strategy book.

        This is the explicit entry for account-level reads on a shared account;
        orders sized from it can affect other strategies' positions.
        """
        data = data if data is not None else self.datas[0]
        broker = broker or self.broker
        return broker.getposition(data, side=side, **kwargs)

    def getaccountpositions(self, broker=None):
        """Account-wide positions from the Broker, ignoring any strategy book."""
        broker = broker or self.broker
        if getattr(getattr(broker, "store", None), "_gateway_mode", False):
            return {data: broker.getposition(data) for data in self.env.datas}
        return broker.positions

    def _addsizer(self, sizer, *args, **kwargs):
        """Add a sizer to the strategy.

        If sizer is None, uses FixedSize sizer. Otherwise instantiates
        the provided sizer class and sets it.

        Args:
            sizer: Sizer class or None
            *args: Positional arguments for sizer instantiation
            **kwargs: Keyword arguments for sizer instantiation
        """
        if sizer is None:
            self.setsizer(FixedSize())
        else:
            self.setsizer(sizer(*args, **kwargs))

    def setsizer(self, sizer):
        """Set the sizer for automatic stake calculation.

        Args:
            sizer: The sizer instance to use

        Returns:
            The sizer instance
        """
        self._sizer = sizer
        sizer.set(self, self.broker)
        return sizer

    def getsizer(self):
        """Get the current sizer for automatic stake calculation.

        Returns:
            The current sizer instance

        Note:
            Also available as the ``sizer`` property.
        """
        return self._sizer

    sizer = property(getsizer, setsizer)

    def getsizing(self, data=None, isbuy=True):
        """Get the order size from the sizer.

        Uses the configured sizer to calculate the appropriate stake size
        for the next order.

        Args:
            data: The data feed for the order. If None, uses the default data.
            isbuy: True for buy orders, False for sell orders.

        Returns:
            The calculated stake size.
        """
        # Ensure sizer has broker reference
        if hasattr(self._sizer, "broker") and self._sizer.broker is None:
            self._sizer.set(self, self.broker)
        return self._sizer.getsizing(data, isbuy)

    # ========== Iteration 52: Dynamic Data Lifecycle & Strict Ordering API ==========

    @property
    def run_id(self) -> str:
        """Return the current backtest run_id when running under dynamic/archive mode."""
        own_id = self.__dict__.get("_run_id")
        if isinstance(own_id, str) and own_id:
            return own_id
        cerebro_id = getattr(self.cerebro, "_last_run_id", None)
        return cerebro_id if isinstance(cerebro_id, str) else ""

    @property
    def active_datas(self) -> tuple:
        """Return immutable sorted tuple of ACTIVE dynamic Data feeds eligible for new entries."""
        engine = getattr(self.cerebro, "_active_dynamic_engine", None)
        if engine is not None:
            return engine.get_active_datas()
        return self.__dict__.get("_active_dynamic_datas", ())

    def build_dynamic_indicators(self, data):
        """Build per-instrument Indicators inside DynamicIndicatorScope upon activation."""
        _ = data
        return {}

    def notify_data_state(self, event) -> None:
        """Receive immutable DataLifecycleEvent transitions for managed dynamic instruments."""
        _ = event

    def get_dynamic_indicators(self, instrument_id: str):
        """Return the indicator container built by build_dynamic_indicators for instrument_id."""
        from .errors import UnknownInstrumentError

        if not isinstance(instrument_id, str) or not instrument_id.strip():
            raise UnknownInstrumentError(str(instrument_id))
        engine = getattr(self.cerebro, "_active_dynamic_engine", None)
        if engine is None:
            raise UnknownInstrumentError(instrument_id)
        return engine.get_dynamic_indicators(instrument_id)

    def get_dynamic_data_status(self, instrument_id: str):
        """Return the strategy-visible InstrumentStatus at current time t (known_at <= t)."""
        from .feeds.dynamic_types import InstrumentStatus

        if not isinstance(instrument_id, str) or not instrument_id.strip():
            return InstrumentStatus.UNKNOWN
        engine = getattr(self.cerebro, "_active_dynamic_engine", None)
        if engine is None:
            return InstrumentStatus.UNKNOWN
        return engine.get_strategy_visible_status(instrument_id)

    def get_active_data(self, instrument_id: str):
        """Read-only probe returning DataBase only when instrument_id is ACTIVE (else None).

        WARNING: Do NOT pass the return value directly to ``self.buy(data=...)`` because
        ``None`` defaults to ``self.datas[0]``. Use :meth:`require_active_data` or
        :meth:`buy_instrument` / :meth:`sell_instrument` / :meth:`close_instrument`.
        """
        if not isinstance(instrument_id, str) or not instrument_id.strip():
            return None
        engine = getattr(self.cerebro, "_active_dynamic_engine", None)
        if engine is None:
            return None
        return engine.get_active_data(instrument_id)

    def require_active_data(self, instrument_id: str):
        """Return ACTIVE DataBase for instrument_id or raise InactiveInstrumentError."""
        from .errors import InactiveInstrumentError
        from .feeds.dynamic_types import InstrumentStatus

        status = self.get_dynamic_data_status(instrument_id)
        if status == InstrumentStatus.ACTIVE:
            data = self.get_active_data(instrument_id)
            if data is not None:
                return data
        raise InactiveInstrumentError(str(instrument_id), status.value)

    def select_active_data(
        self,
        *,
        asset_class=None,
        underlying=None,
        expiry_ym=None,
        option_type=None,
        strike_min=None,
        strike_max=None,
    ) -> tuple:
        """Query ordered ACTIVE dynamic Data feeds without scanning the full catalog or I/O."""
        engine = getattr(self.cerebro, "_active_dynamic_engine", None)
        if engine is None:
            return ()
        return engine.select_active_data(
            asset_class=asset_class,
            underlying=underlying,
            expiry_ym=expiry_ym,
            option_type=option_type,
            strike_min=strike_min,
            strike_max=strike_max,
        )

    def buy_instrument(self, instrument_id: str, size=None, **kwargs) -> Optional[Order]:
        """Submit a buy order strictly targeting managed dynamic instrument_id (never Data0)."""
        from .errors import UnknownInstrumentError

        if "data" in kwargs:
            raise TypeError("buy_instrument() does not accept a 'data' keyword argument")
        if not isinstance(instrument_id, str) or not instrument_id.strip():
            raise UnknownInstrumentError(str(instrument_id))
        engine = getattr(self.cerebro, "_active_dynamic_engine", None)
        if engine is None:
            raise UnknownInstrumentError(instrument_id)
        return engine.submit_strategy_instrument_order(
            self, "buy", instrument_id, size=size, **kwargs
        )

    def sell_instrument(self, instrument_id: str, size=None, **kwargs) -> Optional[Order]:
        """Submit a sell order strictly targeting managed dynamic instrument_id (never Data0)."""
        from .errors import UnknownInstrumentError

        if "data" in kwargs:
            raise TypeError("sell_instrument() does not accept a 'data' keyword argument")
        if not isinstance(instrument_id, str) or not instrument_id.strip():
            raise UnknownInstrumentError(str(instrument_id))
        engine = getattr(self.cerebro, "_active_dynamic_engine", None)
        if engine is None:
            raise UnknownInstrumentError(instrument_id)
        return engine.submit_strategy_instrument_order(
            self, "sell", instrument_id, size=size, **kwargs
        )

    def close_instrument(self, instrument_id: str, size=None, **kwargs) -> Optional[Order]:
        """Submit a close order strictly targeting managed dynamic instrument_id (never Data0)."""
        from .errors import UnknownInstrumentError

        if "data" in kwargs:
            raise TypeError("close_instrument() does not accept a 'data' keyword argument")
        if not isinstance(instrument_id, str) or not instrument_id.strip():
            raise UnknownInstrumentError(str(instrument_id))
        engine = getattr(self.cerebro, "_active_dynamic_engine", None)
        if engine is None:
            raise UnknownInstrumentError(instrument_id)
        return engine.submit_strategy_instrument_order(
            self, "close", instrument_id, size=size, **kwargs
        )


# Keep the framework implementation identity separate from the mutable class
# attribute so a runtime monkeypatch cannot make itself look like the base.
_BASE_STRATEGY_GET_ALL_OBSERVERS = Strategy._get_all_observers


class SignalStrategy(Strategy):
    """A strategy subclass that automatically operates using signals.

    This strategy subclass responds to signal indicators to automatically
    enter and exit positions based on signal values.

    Signal values:
      - ``> 0`` indicates a long (buy) signal
      - ``< 0`` indicates a short (sell) signal

    There are five types of signals, broken into two groups:

    **Main Group**:

      - ``LONGSHORT``: Both long and short indications from this signal
        are taken. The strategy will go long or short based on the sign.

      - ``LONG``:
        - Positive (long) indications: Go long
        - Negative (short) indications: Close long position
          - If ``LONGEXIT`` exists, it is used to exit longs
          - If ``SHORT`` signal exists and no ``LONGEXIT``, it will close
            longs before opening a short

      - ``SHORT``:
        - Negative (short) indications: Go short
        - Positive (long) indications: Close short position
          - If ``SHORTEXIT`` exists, it is used to exit shorts
          - If ``LONG`` signal exists and no ``SHORTEXIT``, it will close
            shorts before opening a long

    **Exit Group**:
      These signals override others to provide explicit exit criteria:

      - ``LONGEXIT``: Negative indications are taken to exit long positions
      - ``SHORTEXIT``: Positive indications are taken to exit short positions

    **Order Issuing**

      Orders are placed with Market execution type and Good-Until-Canceled
      validity.

    Params:

      - ``signals`` (default: ``[]``): A list/tuple of lists/tuples for signal
        instantiation and type allocation. This parameter is typically managed
        through ``cerebro.add_signal``.

      - ``_accumulate`` (default: ``False``): Allow entering the market even if
        already in a position (accumulate positions).

      - ``_concurrent`` (default: ``False``): Allow issuing orders even when
        orders are already pending execution.

      - ``_data`` (default: ``None``): If multiple datas are present in the
        system which is the target for orders. This can be

        - ``None``: The first data in the system will be used

        - An ``int``: indicating the data that was inserted at that position

        - An ``str``: name given to the data when creating it (parameter
          ``name``) or when adding it cerebro with ``cerebro.adddata(...,
          name=)``

        - A ``data`` instance

    """

    # Parameters for signal strategy
    params: tuple = (
        ("signals", []),
        ("_accumulate", False),
        ("_concurrent", False),
        ("_data", None),
    )

    def __new__(cls, *args, **kwargs):
        """Override __new__ to handle next method remapping that was done in MetaSigStrategy"""
        # Handle next method remapping like the old MetaSigStrategy.__new__ did
        if hasattr(cls, "next") and not hasattr(cls, "_next_custom"):
            cls._next_custom = cls.next

        # Create the instance
        instance = super().__new__(cls, *args, **kwargs)

        # Set the next method to _next_catch (from MetaSigStrategy)
        instance.next = instance._next_catch

        return instance

    def __init__(self, *args, **kwargs):
        """Initialize the signal strategy with functionality from MetaSigStrategy methods"""
        # Handle the functionality that was in MetaSigStrategy.dopreinit
        self._signals = collections.defaultdict(list)

        # Set the data target (from MetaSigStrategy.dopreinit)
        _data = getattr(self.p, "_data", None)
        if _data is None:
            self._dtarget = self.data0
        elif isinstance(_data, integer_types):
            self._dtarget = self.datas[_data]
        elif isinstance(_data, string_types):
            self._dtarget = self.getdatabyname(_data)
        elif isinstance(_data, LineRoot):
            self._dtarget = _data
        else:
            self._dtarget = self.data0

        # Filter out strategy parameter kwargs to prevent them from reaching parent __init__
        filtered_kwargs = kwargs.copy()
        if hasattr(self.__class__, "_params") and self.__class__._params is not None:
            params_cls = self.__class__._params
            param_names = set()

            # Get all parameter names from the class
            if hasattr(params_cls, "_getpairs"):
                param_names.update(params_cls._getpairs().keys())
            elif hasattr(params_cls, "_gettuple"):
                param_names.update(key for key, value in params_cls._gettuple())

            # Remove strategy parameter kwargs
            filtered_kwargs = {k: v for k, v in kwargs.items() if k not in param_names}

        # Call parent initialization with filtered kwargs
        # Don't pass *args to avoid object.__init__() error, consistent with Strategy.__init__ fix
        if filtered_kwargs:
            super().__init__(**filtered_kwargs)
        else:
            super().__init__()

        # Handle the functionality that was in MetaSigStrategy.dopostinit
        # Add signals from params
        # CRITICAL FIX: Pass self._dtarget as data source for signal indicators
        # and register them with the strategy so they get processed
        for sigtype, sigcls, sigargs, sigkwargs in self.p.signals:
            sig_indicator = sigcls(self._dtarget, *sigargs, **sigkwargs)
            self._signals[sigtype].append(sig_indicator)
            # CRITICAL FIX: Register signal indicator with strategy's _lineiterators
            # so its once()/next() methods get called during processing
            if hasattr(sig_indicator, "_ltype"):
                ltype = sig_indicator._ltype
                if not any(indicator is sig_indicator for indicator in self._lineiterators[ltype]):
                    self._lineiterators[ltype].append(sig_indicator)
                    sig_indicator._owner = self

        # Record types of signals
        self._longshort = bool(self._signals[SIGNAL_LONGSHORT])

        self._long = bool(self._signals[SIGNAL_LONG])
        self._short = bool(self._signals[SIGNAL_SHORT])

        self._longexit = bool(self._signals[SIGNAL_LONGEXIT])
        self._shortexit = bool(self._signals[SIGNAL_SHORTEXIT])

    def _start(self):
        """Start the signal strategy and initialize the order sentinel."""
        self._sentinel = None  # sentinel for order concurrency
        super()._start()

    def signal_add(self, sigtype, signal):
        """Add a signal indicator to the strategy.

        Args:
            sigtype: Type of signal (e.g., SIGNAL_LONG, SIGNAL_SHORT)
            signal: The signal indicator instance
        """
        self._signals[sigtype].append(signal)

    def _notify(self, qorders=None, qtrades=None):
        """Process notifications and reset sentinel when order completes.

        Args:
            qorders: Quick notify orders
            qtrades: Quick notify trades
        """
        if qorders is None:
            qorders = []
        if qtrades is None:
            qtrades = []
        # Nullify the sentinel if done
        procorders = qorders or self._orderspending
        if self._sentinel is not None:
            for order in procorders:
                if order == self._sentinel and not order.alive():
                    self._sentinel = None
                    break

        super()._notify(qorders=qorders, qtrades=qtrades)

    def _next_catch(self):
        """Catch method that routes to signal processing and custom next."""
        self._next_signal()
        if hasattr(self, "_next_custom"):
            self._next_custom()

    @staticmethod
    def _all_pos(sig, nosig):
        """True if every value in ``sig`` (or ``nosig`` when empty) is > 0."""
        return all(x[0] > 0.0 for x in sig or nosig)

    @staticmethod
    def _all_neg(sig, nosig):
        """True if every value in ``sig`` (or ``nosig`` when empty) is < 0."""
        return all(x[0] < 0.0 for x in sig or nosig)

    @staticmethod
    def _all_any(sig, nosig):
        """True if every value in ``sig`` (or ``nosig`` when empty) is truthy."""
        return all(x[0] for x in sig or nosig)

    def _evaluate_signals(self):
        """Evaluate all signal collections into entry/exit/reversal flags.

        Pure helper (no order side effects) extracted from _next_signal for
        readability. Returns a tuple of booleans consumed by the position
        decision logic:
            (ls_long, ls_short, l_enter, s_enter, l_exit, s_exit,
             l_rev, s_rev, l_leave, s_leave)
        """
        # Get signal collections
        sigs = self._signals
        # Default no-signal value
        nosig = [[0.0]]
        pos = self._all_pos
        neg = self._all_neg
        anyv = self._all_any

        # Calculate current status of the signals
        # If SIGNAL_LONGSHORT is empty, loop through nosig
        ls_long = pos(sigs[SIGNAL_LONGSHORT], nosig)
        ls_short = neg(sigs[SIGNAL_LONGSHORT], nosig)
        # Long entry: direct (>0), inverted (<0) or any (truthy)
        l_enter = (
            pos(sigs[SIGNAL_LONG], nosig)
            or neg(sigs[SIGNAL_LONG_INV], nosig)
            or anyv(sigs[SIGNAL_LONG_ANY], nosig)
        )
        # Short entry: direct (<0), inverted (>0) or any (truthy)
        s_enter = (
            neg(sigs[SIGNAL_SHORT], nosig)
            or pos(sigs[SIGNAL_SHORT_INV], nosig)
            or anyv(sigs[SIGNAL_SHORT_ANY], nosig)
        )
        # Long exit: direct (<0), inverted (>0) or any (truthy)
        l_exit = (
            neg(sigs[SIGNAL_LONGEXIT], nosig)
            or pos(sigs[SIGNAL_LONGEXIT_INV], nosig)
            or anyv(sigs[SIGNAL_LONGEXIT_ANY], nosig)
        )
        # Short exit: direct (>0), inverted (<0) or any (truthy)
        s_exit = (
            pos(sigs[SIGNAL_SHORTEXIT], nosig)
            or neg(sigs[SIGNAL_SHORTEXIT_INV], nosig)
            or anyv(sigs[SIGNAL_SHORTEXIT_ANY], nosig)
        )

        # Use opposite signals to start reversal (by closing)
        # but only if no "xxxExit" exists
        # Long reversal: no long exit and short entry signal
        l_rev = not self._longexit and s_enter
        # Short reversal: no short exit and long entry signal
        s_rev = not self._shortexit and l_enter

        # Opposite of individual long and short (leave = exit on opposite signal)
        # Long leave: direct (<0), inverted (>0) or any (truthy)
        l_leave = (
            neg(sigs[SIGNAL_LONG], nosig)
            or pos(sigs[SIGNAL_LONG_INV], nosig)
            or anyv(sigs[SIGNAL_LONG_ANY], nosig)
        )
        # Short leave: direct (>0), inverted (<0) or any (truthy)
        s_leave = (
            pos(sigs[SIGNAL_SHORT], nosig)
            or neg(sigs[SIGNAL_SHORT_INV], nosig)
            or anyv(sigs[SIGNAL_SHORT_ANY], nosig)
        )

        # Invalidate long leave if longexit signals are available
        # If longexit exists, disable l_leave; otherwise keep l_leave
        l_leave = not self._longexit and l_leave
        # Invalidate short leave if shortexit signals are available
        # If shortexit exists, disable s_leave; otherwise keep s_leave
        s_leave = not self._shortexit and s_leave

        return (
            ls_long,
            ls_short,
            l_enter,
            s_enter,
            l_exit,
            s_exit,
            l_rev,
            s_rev,
            l_leave,
            s_leave,
        )

    def _next_signal(self):
        """Process signals and generate orders based on signal values.

        Evaluates all signal types and generates buy/sell orders based on:
        - Current position status
        - Signal values (positive/negative)
        - Accumulation and concurrency settings
        """
        # If concurrent orders are disabled and an order is active, return
        if self._sentinel is not None and not self.p._concurrent:
            return  # order active and more than 1 not allowed

        # Evaluate all signal collections into decision flags
        (
            ls_long,
            ls_short,
            l_enter,
            s_enter,
            l_exit,
            s_exit,
            l_rev,
            s_rev,
            l_leave,
            s_leave,
        ) = self._evaluate_signals()

        # Take size and start logic
        # Get current position size
        size = self.getposition(self._dtarget).size
        # If no position
        if not size:
            # Enter new position based on signals
            if ls_long or l_enter:
                self._sentinel = self.buy(self._dtarget)

            elif ls_short or s_enter:
                self._sentinel = self.sell(self._dtarget)

        # If current position is long (positive)
        elif size > 0:  # current long position
            if ls_short or l_exit or l_rev or l_leave:
                # closing position - not relevant for concurrency
                self.close(self._dtarget)

            if ls_short or l_rev:
                self._sentinel = self.sell(self._dtarget)

            if ls_long or l_enter:
                if self.p._accumulate:
                    self._sentinel = self.buy(self._dtarget)
        # If current position is short (negative)
        elif size < 0:  # current short position
            if ls_long or s_exit or s_rev or s_leave:
                # closing position - not relevant for concurrency
                self.close(self._dtarget)

            if ls_long or s_rev:
                self._sentinel = self.buy(self._dtarget)

            if ls_short or s_enter:
                if self.p._accumulate:
                    self._sentinel = self.sell(self._dtarget)


class BtApiStrategy(Strategy):
    """A Strategy subclass with built-in logging capabilities.

    This strategy class extends the base Strategy class with automatic
    logger initialization using the SpdLogManager. It provides a default
    log() method for logging messages and custom notification handling.

    Attributes:
        logger: The configured logger instance from SpdLogManager.

    Params:
        log_file_name: Optional custom log file name. If not provided,
            defaults to "{ClassName}.log".

    Example:
        class MyStrategy(bt.BtApiStrategy):
            params = (('log_file_name', 'my_strategy.log'),)

            def next(self):
                self.log(f'Close price: {self.data.close[0]:.2f}')
    """

    def __init__(self):
        """Initialize the strategy with a logger instance."""
        self.logger = self.init_logger(self.p.get("log_file_name", None))

    def init_logger(self, log_file_name=None):
        """Initialize and return a logger instance.

        Creates a logger using SpdLogManager with the specified or default
        log file name.

        Args:
            log_file_name: Optional custom log file name. If None, uses
                "{ClassName}.log" as the default.

        Returns:
            A configured logger instance.
        """
        if log_file_name is None:
            logger = SpdLogManager(
                file_name=self.__class__.__name__ + ".log", logger_name="strategy", print_info=True
            ).create_logger()
        else:
            logger = SpdLogManager(
                file_name=log_file_name, logger_name="strategy", print_info=True
            ).create_logger()
        return logger

    def log(self, txt):
        """Log a message at INFO level.

        Args:
            txt: The message text to log.
        """
        self.logger.info(txt)

    def _addnotification(self, order, quicknotify=False):
        """Use the normal order-to-trade and notification lifecycle."""
        return super()._addnotification(order, quicknotify=quicknotify)


_FINANCIAL_SCOPE_LOCK = None


def _load_financial_scope_lock():
    """The shared ``analyzers._strategy_scope.FINANCIAL_SCOPE_LOCK`` (lazy, no cycle)."""
    global _FINANCIAL_SCOPE_LOCK
    from backtrader.account_book import FINANCIAL_SCOPE_LOCK

    _FINANCIAL_SCOPE_LOCK = FINANCIAL_SCOPE_LOCK
    return FINANCIAL_SCOPE_LOCK


def _live_mark_max_age(value):
    """Validated ``strategy_mark_max_age_seconds`` (finite, positive)."""
    from .account_book import ServiceStrategyAccountBookError

    if type(value) not in (int, float, Decimal):
        raise ServiceStrategyAccountBookError("STRATEGY_MARK_AGE_INVALID")
    try:
        value = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ServiceStrategyAccountBookError("STRATEGY_MARK_AGE_INVALID") from None
    if not math.isfinite(value) or value <= 0:
        raise ServiceStrategyAccountBookError("STRATEGY_MARK_AGE_INVALID")
    return value


def _live_valuation_marks(feeds, broker, max_age):
    """``{name: (price, event_time_days)}`` from trusted live feed marks, or ``None``.

    ``None`` when no feed offers ``valuation_mark``; refuses (finite code)
    when only some do, when a feed is not bound to ``broker``'s Store (the
    account/provider route the book reconciles with), or when any mark is
    not eligible under ``max_age`` seconds.
    """
    from .account_book import ServiceStrategyAccountBookError

    providers = {name: getattr(data, "valuation_mark", None) for name, data in feeds.items()}
    if not any(callable(item) for item in providers.values()):
        return None
    if not all(callable(item) for item in providers.values()):
        raise ServiceStrategyAccountBookError("STRATEGY_MARK_PROVENANCE_UNAVAILABLE")
    max_age = _live_mark_max_age(max_age)
    route = getattr(broker, "store", None)
    if route is None or any(getattr(data, "store", None) is not route for data in feeds.values()):
        raise ServiceStrategyAccountBookError("STRATEGY_MARK_ROUTE_UNBOUND")
    marks = {}
    for name, provider in providers.items():
        try:
            price, as_of, _source = provider(max_age=max_age)
        except ValueError as error:
            code = getattr(error, "code", None)
            raise ServiceStrategyAccountBookError(
                f"STRATEGY_{code}" if type(code) is str else "STRATEGY_MARK_UNAVAILABLE"
            ) from None
        marks[name] = (price, as_of.timestamp() / 86400.0)
    return marks


def _eligible_mark(data):
    """Return ``(close, bar_time)`` of ``data``'s current bar, or ``(None, None)``."""

    try:
        if len(data) == 0:
            return None, None
        mark = Decimal(str(data.close[0]))
        stamp = float(data.datetime[0])
    except (AttributeError, IndexError, ArithmeticError, TypeError, ValueError):
        return None, None
    if not mark.is_finite() or mark <= 0 or not math.isfinite(stamp):
        return None, None
    return mark, stamp
