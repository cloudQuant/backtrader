#!/usr/bin/env python
"""Back Broker Module - Backtesting broker simulation.

This module provides the BackBroker for simulating broker behavior
during backtesting.

Classes:
    BackBroker: Broker simulator for backtesting (alias: BrokerBack).

Example:
    >>> cerebro = bt.Cerebro()
    >>> # Uses BackBroker by default
"""

import collections
import datetime
import logging
import math

from backtrader.broker import BrokerBase

# from backtrader.comminfo import CommInfoBase
from backtrader.order import BuyOrder, Order, SellOrder
from backtrader.parameters import Float, ParameterDescriptor
from backtrader.position import (
    POSITION_MODE_DUAL_SIDE,
    POSITION_SIDE_LONG,
    POSITION_SIDE_SHORT,
    Position,
    normalize_order_position_meta,
    normalize_position_mode,
    normalize_position_side,
    signed_position_size,
)
from backtrader.utils.log_message import _is_output_enabled_for, get_logger
from backtrader.utils.py3 import integer_types, string_types

logger = get_logger(__name__)

__all__ = ["BackBroker", "BrokerBack"]


class _CashDescriptor(ParameterDescriptor):
    def __get__(self, obj, objtype=None):
        if obj is None:
            return self

        try:
            cash = object.__getattribute__(obj, "_cash")
            if cash is not None:
                return cash
        except AttributeError:
            # _cash not set yet (pre-init); fall back to the descriptor default.
            pass

        return super().__get__(obj, objtype)


class BackBroker(BrokerBase):
    """Broker Simulator

    The simulation supports different order types, checking a submitted order
    cash requirements against current cash, keeping track of cash and value
    for each iteration of ``cerebro`` and keeping the current position on
    different datas.

    ``strategy_dir`` is not a supported parameter. A dynamically added
    ``p.strategy_dir`` field has no broker behavior and does not enable state.

    *cash* is adjusted on each iteration for instruments like ``futures`` for
     which a price change implies in real brokers the addition/subtraction of
     cash.
      # This backtesting simulation class supports different order types, checks if current cash meets the cash requirements for submitted orders,
      # checks cash and value at each bar, and positions on different data feeds

    Supported order types:

      - ``Market``: to be executed with the 1st tick of the next bar (namely
        the ``open`` price)

      - ``Close``: meant for intraday in which the order is executed with the
        closing price of the last bar of the session

      - ``Limit``: executes if the given limit price is seen during the
        session

      - ``Stop``: executes a ``Market`` order if the given stop price is seen

      - ``StopLimit``: sets a ``Limit`` order in motion if the given stop
        price is seen

      # Supported order types include the five basic types above. In fact, there are other order types supported. Refer to previous tutorials
      # https://blog.csdn.net/qq_26948675/article/details/122868368

    Because the broker is instantiated by ``Cerebro`` and there should be
    (mostly) no reason to replace the broker, the params are not controlled
    by the user for the instance.  To change this there are two options:

      1. Manually create an instance of this class with the desired params
         and use ``cerebro.broker = instance`` to set the instance as the
         broker for the ``run`` execution

      2. Use the ``set_xxx`` to set the value using
         ``cerebro.broker.set_xxx`` where ```xxx`` stands for the name of the
         parameter to set

      .. note::

         ``cerebro.broker`` is a *property* supported by the ``getbroker``
         and ``setbroker`` methods of ``Cerebro``

      # Normally there is no need to set broker parameters. If setting is needed, there are usually two methods: first is to create a broker instance, then cerebro.broker = instance
      # The second method is to use cerebro.broker.set_xxx to set different parameters


    Params:
          # The meanings of some parameters are below

      - ``cash`` (default: ``10000``): starting cash
          # cash is the starting capital amount, default is 10000

      - ``commission`` (default: ``CommInfoBase(percabs=True)``)
        base commission scheme which applies to all assets
          # Commission class for how to charge commissions, margin, etc. for asset trading. Default is CommInfoBase(percabs=True)

      - ``checksubmit`` (default: ``True``)
        check margin/cash before accepting an order into the system
        # Whether to check if margin and cash are sufficient when passing an order to the system. Default is to check

      - ``eosbar`` (default: ``False``):
        With intraday bars consider a bar with the same ``time`` as the end
        of session to be the end of the session. This is not usually the
        case, because some bars (final auction) are produced by many
        exchanges for many products for a couple of minutes after the end of
        the session
          # End-of-session bar, default is False. For intraday bars, consider a bar with the same time as the end of session as the end of day's trading.
          # However, this is usually not the case, because many assets' bars are formed through final auctions at many exchanges a few minutes after the end of the day's trading time

      - ``filler`` (default: ``None``)

        A callable with signature: ``callable(order, price, ago)``

          - ``order``: obviously the order in execution. This provides access
            to the *data* (and with it the *ohlc* and *volume* values), the
            *execution type*, remaining size (``order.executed.remsize``) and
            others.

            Please check the ``Order`` documentation and reference for things
            available inside an ``Order`` instance

          - ``price`` the price at which the order is going to be executed in
            the ``ago`` bar

          - ``ago``: index meant to be used with ``order.data`` for the
            extraction of the *ohlc* and *volume* prices. In most cases this
            will be ``0`` but on a corner case for ``Close`` orders, this
            will be ``-1``.

            In order to get the bar volume (for example) do: ``volume =
            order.data.voluume[ago]``

        The callable must return the *executed size* (a value >= 0)

        The callable may of course be an object with ``__call__`` matching
        the aforementioned signature

        With the default ``None`` orders will be completely executed in a
        single shot

        # filler is a callable object, default is None. In this case, all trading volume can be executed; if filler is not None,
        # it will calculate the executable order size based on order, price, ago
        # Reference articles: https://blog.csdn.net/qq_26948675/article/details/124566885?spm=1001.2014.3001.5501
        # https://yunjinqi.blog.csdn.net/article/details/113445040


      - ``slip_perc`` (default: ``0.0``) Percentage in absolute terms (and
        positive) that should be used to slip prices up/down for buy/sell
        orders

        Note:

          - ``0.01`` is ``1%``

          - ``0.001`` is ``0.1%``
          # Percentage slippage form

      - ``slip_fixed`` (default: ``0.0``) Percentage in units (and positive)
        that should be used to slip prices up/down for buy/sell orders

        Note: if ``slip_perc`` is non zero, it takes precedence over this.

          # Fixed slippage form. If percentage slippage is not 0, only percentage slippage is considered

      - ``slip_open`` (default: ``False``) whether to slip prices for order
        execution which would specifically used the *opening* price of the
        next bar. An example would be ``Market`` order which is executed with
        the next available tick, i.e: the opening price of the bar.

        This also applies to some of the other executions, because the logic
        tries to detect if the *opening* price would match the requested
        price/execution type when moving to a new bar.
          # Whether to use the next bar's opening price when calculating slippage

      - ``slip_match`` (default: ``True``)

        If ``True`` the broker will offer a match by capping slippage at
        ``high/low`` prices in case they would be exceeded.

        If ``False`` the broker will not match the order with the current
        prices and will try execution during the next iteration
          # If the price with slippage exceeds the high or low price, and if slip_match is set to True, the execution price will be calculated based on the high or low price
          # If not set to True, it will wait for the next bar to attempt execution

      - ``slip_limit`` (default: ``True``)

        ``Limit`` orders, given the exact match price requested, will be
        matched even if ``slip_match`` is ``False``.

        This option controls that behavior.

        If ``True``, then ``Limit`` orders will be matched by capping prices
        to the ``limit`` / ``high/low`` prices

        If ``False`` and slippage exceeds the cap, then there will be no
        match
          # Limit orders will seek strict matching, even when slip_match is False
          # If slip_limit is set to True, limit orders will be executed if they are between the high and low prices
          # If set to False, limit orders with slippage that exceeds high and low prices will not be executed

      - ``slip_out`` (default: ``False``)

        Provide *slippage* even if the price falls outside the ``high`` -
        ``low`` range.
          # When slip_out is set to True, slippage will be provided even if the price exceeds the high-low range

      - ``coc`` (default: ``False``)

        *Cheat-On-Close* Setting this to ``True`` with ``set_coc`` enables
         matching a ``Market`` order to the closing price of the bar in which
         the order was issued. This is actually *cheating*, because the bar
         is *closed* and any order should first be matched against the prices
         in the next bar
          # When coc is set to True, when placing a market order, it allows execution at the closing price
      - ``coo`` (default: ``False``)

        *Cheat-On-Open* Setting this to ``True`` with ``set_coo`` enables
         matching a ``Market`` order to the opening price, by for example
         using a timer with ``cheat`` set to ``True``, because such a timer
         gets executed before the broker has evaluated
          # When coo is set to True, market orders are allowed to execute at the opening price, similar to tbquant mode

      - ``int2pnl`` (default: ``True``)

        Assign generated interest (if any) to the profit and loss of
        operation that reduces a position (be it long or short). There may be
        cases in which this is undesired, because different strategies are
        competing and the interest would be assigned on a non-deterministic
        basis to any of them.
        ``int2pnl`` defaults to True, meaning generated interest cost is
        transferred to the PnL of the position-reducing operation.

      - ``shortcash`` (default: ``True``)

        If True then cash will be increased when a stocklike asset is shorted
        and the calculated value for the asset will be negative.

        If ``False`` then the cash will be deducted as operation cost and the
        calculated value will be positive to end up with the same amount

        # For stock-like assets, if this parameter is set to True, when short selling, the available cash will increase, but the asset value will be negative
        # If this parameter is set to False, when short selling, the available cash decreases, and the asset value is positive

      - ``fundstartval`` (default: ``100.0``)

        This parameter controls the start value for measuring the performance
        in a fund-like way, i.e.: cash can be added and deducted increasing
        the amount of shares. Performance is not measured using the net
        asset value of the portfolio but using the value of the fund
        # fundstartval will calculate performance in fund mode

      - ``fundmode`` (default: ``False``)

        If this is set to ``True`` analyzers like ``TimeReturn`` can
        automatically calculate returns based on the fund value and not on
        the total net asset value
        # If fundmode is set to True, some analyzers like TimeReturn will use fund value to calculate returns

    """

    # Use the new parameter descriptor system
    cash = _CashDescriptor(default=10000.0, type_=float, doc="Starting cash amount")

    checksubmit = ParameterDescriptor(
        default=True, type_=bool, doc="Check margin/cash before accepting orders"
    )

    eosbar = ParameterDescriptor(
        default=False,
        type_=bool,
        doc="Consider bar with same time as end of session as end of session",
    )

    filler = ParameterDescriptor(default=None, doc="Volume filler callable for order execution")

    slip_perc = ParameterDescriptor(
        default=0.0, type_=float, validator=Float(min_val=0.0), doc="Percentage slippage for orders"
    )

    slip_fixed = ParameterDescriptor(
        default=0.0, type_=float, validator=Float(min_val=0.0), doc="Fixed slippage for orders"
    )

    slip_open = ParameterDescriptor(
        default=False, type_=bool, doc="Apply slippage to opening prices"
    )

    slip_match = ParameterDescriptor(
        default=True, type_=bool, doc="Cap slippage at high/low prices"
    )

    slip_limit = ParameterDescriptor(
        default=True, type_=bool, doc="Allow limit order matching with slippage capping"
    )

    slip_out = ParameterDescriptor(
        default=False, type_=bool, doc="Provide slippage even outside high-low range"
    )

    coc = ParameterDescriptor(
        default=False, type_=bool, doc="Cheat-On-Close: match market orders to closing price"
    )

    coo = ParameterDescriptor(
        default=False, type_=bool, doc="Cheat-On-Open: match market orders to opening price"
    )

    int2pnl = ParameterDescriptor(
        default=True, type_=bool, doc="Assign interest to profit and loss"
    )

    shortcash = ParameterDescriptor(
        default=True, type_=bool, doc="Increase cash when shorting stocklike assets"
    )

    position_mode = ParameterDescriptor(default="net", doc="net | dual_side")

    fundstartval = ParameterDescriptor(
        default=100.0,
        type_=float,
        validator=Float(min_val=0.0),
        doc="Starting value for fund-like performance measurement",
    )

    fundmode = ParameterDescriptor(
        default=False, type_=bool, doc="Enable fund-like performance calculation"
    )

    def __init__(self, **kwargs):
        """Initialize the BackBroker instance.

        Args:
            **kwargs: Keyword arguments for parameter initialization
        """
        if "strategy_dir" in kwargs:
            raise TypeError("BackBroker() got an unexpected keyword argument 'strategy_dir'")
        super().__init__(**kwargs)
        # Used to save order history records
        self._cash_addition: collections.deque = collections.deque()
        self._ocol = collections.defaultdict(list)
        self._fundshares = 0.0
        self._fundval = None
        self._ocos = {}
        self._pchildren = collections.defaultdict(collections.deque)
        self.submitted: collections.deque = collections.deque()
        self.notifs: collections.deque = collections.deque()
        self.d_credit = collections.defaultdict(float)
        self.positions = collections.defaultdict(Position)
        self.last_step_valuation_items = 0
        self._no_open_positions = True
        self._toactivate: collections.deque = collections.deque()
        self.pending: collections.deque = collections.deque()
        self.orders = []
        self._active_orders_by_ref = {}
        self._archive_manager = None
        self._in_match_phase_wrap = False
        self._dynamic_mode_active = False
        self._active_position_datas = set()
        self._reserved_option_margin = {}
        self._unrealized = 0.0
        self._leverage = 1.0
        self._valuemktlever = 0.0
        self._valuelever = 0.0
        self._valuemkt = 0.0
        self._value = 0.0
        # Comment: Do not directly set self.cash = None, this will override the value in the parameter system
        # Instead use _cash as an internal state variable, initialize it in init()
        # NOTE: _cash stays None until init(); get_cash() uses that as the
        # "not yet initialized -> fall back to the cash param" sentinel.
        self._cash = None
        self.startingcash = None
        self._userhist = []
        # Used to save fund history records
        self._fundhist = []
        # share_value, net asset value
        # Used to save fund shares and net asset value
        self._fhistlast = [float("NaN"), float("NaN")]
        self.long_positions = collections.defaultdict(Position)
        self.short_positions = collections.defaultdict(Position)
        self._position_mode_frozen = False
        self._position_mode_frozen_reason = None
        position_mode = normalize_position_mode(self.get_param("position_mode"))
        BrokerBase.set_param(self, "position_mode", position_mode)
        self._dual_side_mode = position_mode == POSITION_MODE_DUAL_SIDE
        self._shortcash = self.get_param("shortcash")
        self._checksubmit = self.get_param("checksubmit")
        self._int2pnl = self.get_param("int2pnl")

    def init(self):
        """Initialize broker state and internal data structures.

        This method sets up the initial cash, positions, orders, and other
        broker-related data structures. Called during cerebro initialization.
        """
        super().init()
        # Initial cash at the start - obtained from parameter system
        cash_param = self.get_param("cash")
        self.startingcash = self._cash = cash_param
        # Unleveraged account value
        self._value = self._cash
        # Unleveraged position value
        self._valuemkt = 0.0  # no open position
        # Leveraged account value
        self._valuelever = 0.0  # no open position
        # Leveraged position market value
        self._valuemktlever = 0.0  # no open position
        # Leverage
        self._leverage = 1.0  # initially nothing is open
        # Unrealized profit
        self._unrealized = 0.0  # no open position
        # Orders
        self.orders = []  # will only be appending
        self._active_orders_by_ref = {}
        # Double-ended queue
        self.pending = collections.deque()  # popleft and append(right)
        self._toactivate = collections.deque()  # to activate in next cycle
        # Position
        self.positions = collections.defaultdict(Position)
        self._active_position_datas = set()
        self._reserved_option_margin = {}
        self.last_step_valuation_items = 0
        self._no_open_positions = True
        self.long_positions = collections.defaultdict(Position)
        self.short_positions = collections.defaultdict(Position)
        # Interest rate
        self.d_credit = collections.defaultdict(float)  # credit per data
        # Double-ended queue for notification info
        self.notifs = collections.deque()
        # Double-ended queue for submissions
        self.submitted = collections.deque()

        # to keep dependent orders if needed
        # If independent orders need to be kept
        self._pchildren = collections.defaultdict(collections.deque)
        # ocos
        self._ocos = {}
        # ocol
        self._ocol = collections.defaultdict(list)
        # fund value
        self._fundval = self.get_param("fundstartval") or 100.0
        # fund shares
        self._fundshares = self.get_param("cash") / self._fundval
        # Cash addition
        self._cash_addition = collections.deque()

    def start(self):
        """Start the broker and lock the ``position_mode`` parameter.

        After the broker has been started the ``position_mode`` parameter
        is frozen (see :meth:`_freeze_position_mode`). This mirrors the
        behaviour of :class:`BtApiBroker` and prevents strategies from
        silently switching between net and dual-side accounting part-way
        through a run.

        Returns:
            None: The return value of the parent
            :meth:`BrokerBase.start` is forwarded unchanged.
        """
        super().start()
        self._freeze_position_mode("start()")

    def set_param(self, name, value, validate=True):
        """Override :meth:`BrokerBase.set_param` to guard ``position_mode`` changes.

        The ``position_mode`` parameter is treated specially: it is
        immutable once :meth:`start` has run (frozen via
        :meth:`_freeze_position_mode`), and its raw value is normalized
        through :func:`normalize_position_mode` so that the broker
        always stores one of the canonical ``"net"`` /
        ``"dual_side"`` strings.

        Args:
            name: Name of the parameter to set.
            value: New value for the parameter. For ``position_mode`` the
                value is normalized before being applied.
            validate: When ``True`` (default), delegate to the base class
                so that the registered validator runs. Set to ``False``
                to bypass validation (used internally when applying
                normalized values).

        Returns:
            The return value of :meth:`BrokerBase.set_param` after the
            value has been applied.

        Raises:
            ValueError: If ``name == "position_mode"`` and the parameter
                has already been frozen by :meth:`start`.
        """
        if name == "strategy_dir":
            raise TypeError("BackBroker does not support the 'strategy_dir' parameter")
        if name == "position_mode":
            self._ensure_position_mode_mutable()
            value = normalize_position_mode(value)
        result = super().set_param(name, value, validate=validate)
        if name == "position_mode":
            self._dual_side_mode = value == POSITION_MODE_DUAL_SIDE
        elif name == "shortcash":
            self._shortcash = value
        elif name == "checksubmit":
            self._checksubmit = value
        elif name == "int2pnl":
            self._int2pnl = value
        return result

    def _freeze_position_mode(self, reason):
        self._position_mode_frozen = True
        self._position_mode_frozen_reason = reason

    def _ensure_position_mode_mutable(self):
        if getattr(self, "_position_mode_frozen", False):
            raise ValueError(
                "position_mode is frozen after "
                f"{self._position_mode_frozen_reason} and cannot be changed at runtime"
            )

    def _is_dual_side_mode(self):
        try:
            return self._dual_side_mode
        except AttributeError:
            position_mode = normalize_position_mode(self.get_param("position_mode"))
            self._dual_side_mode = position_mode == POSITION_MODE_DUAL_SIDE
            return self._dual_side_mode

    def _normalize_order_meta(self, isbuy, kwargs):
        local_kwargs = dict(kwargs)
        position_side = local_kwargs.pop("position_side", None)
        offset = local_kwargs.pop("offset", None)
        position_side, offset = normalize_order_position_meta(
            self.get_param("position_mode"),
            isbuy,
            position_side=position_side,
            offset=offset,
        )
        return position_side, offset, local_kwargs

    @staticmethod
    def _attach_position_meta(order, position_side=None, offset=None, **kwargs):
        if position_side is not None:
            order.addinfo(position_side=position_side)
        if offset is not None:
            order.addinfo(offset=offset)
        if kwargs:
            order.addinfo(**kwargs)
        return order

    @staticmethod
    def _close_commission_role(offset):
        offset_text = str(offset or "").strip().lower()
        if offset_text in {"close_today", "closetoday"}:
            return "close_today"
        if offset_text in {"close_yesterday", "closeyesterday"}:
            return "close_yesterday"
        return "close"

    @staticmethod
    def _getcommission_role(comminfo, size, price, role):
        try:
            return comminfo.getcommission(size, price, role=role)
        except TypeError:
            return comminfo.getcommission(size, price)

    @staticmethod
    def _order_log_output_enabled(level):
        """Return whether an opt-in sink can receive an order lifecycle event."""
        return logger.isEnabledFor(level) and _is_output_enabled_for(level, logger)

    def _log_order_submitted(self, order):
        """Record a submitted order only after its status has transitioned."""
        if not self._order_log_output_enabled(logging.INFO):
            return

        logger.info(
            "order submitted: ref=%s side=%s size=%s price=%s data=%s",
            order.ref,
            "buy" if order.isbuy() else "sell",
            order.size,
            order.price,
            getattr(order.data, "_name", ""),
        )

    def _log_order_canceled(self, order):
        """Record a cancellation only after the order enters its terminal state."""
        if not self._order_log_output_enabled(logging.INFO):
            return

        logger.info(
            "order canceled: ref=%s side=%s size=%s price=%s data=%s",
            order.ref,
            "buy" if order.isbuy() else "sell",
            order.size,
            order.price,
            getattr(order.data, "_name", ""),
        )

    def _log_order_rejected(self, order, reason):
        """Record an order rejection with a static, caller-supplied reason."""
        if not self._order_log_output_enabled(logging.WARNING):
            return

        logger.warning("order rejected: ref=%s reason=%s", order.ref, reason)

    def _log_order_margin(self, order, reason):
        """Record a terminal insufficient-cash or margin outcome."""
        if not self._order_log_output_enabled(logging.WARNING):
            return

        logger.warning("order margin: ref=%s reason=%s", order.ref, reason)

    def _log_order_executed(self, order, *, size, price, commission, cash, data):
        """Record one execution bit rather than an order's remaining size."""
        if not self._order_log_output_enabled(logging.INFO):
            return

        logger.info(
            "order executed: ref=%s side=%s size=%s price=%s commission=%s cash=%s data=%s",
            order.ref,
            "buy" if order.isbuy() else "sell",
            size,
            price,
            commission,
            cash if cash is not None else "n/a",
            getattr(data, "_name", ""),
        )

    @staticmethod
    def _position_storage_key(data):
        return data

    def _get_leg_store(self, position_side):
        position_side = normalize_position_side(position_side)
        if position_side == POSITION_SIDE_LONG:
            return self.long_positions
        if position_side == POSITION_SIDE_SHORT:
            return self.short_positions
        raise ValueError(f"Unsupported position_side {position_side!r}")

    def _get_leg_position(self, data, position_side):
        return self._get_leg_store(position_side)[self._position_storage_key(data)]

    def _make_signed_position(self, position_side, position):
        signed_position = position.clone()
        signed_position.size = signed_position_size(position_side, position.size)
        if not signed_position.size:
            signed_position.price = 0.0
            signed_position.price_orig = 0.0
        return signed_position

    def _apply_signed_position(self, position_side, leg_position, signed_position):
        leg_position.size = abs(float(signed_position.size or 0.0))
        leg_position.price = signed_position.price if leg_position.size else 0.0
        leg_position.price_orig = signed_position.price_orig if leg_position.size else 0.0
        leg_position.adjbase = signed_position.adjbase
        leg_position.datetime = signed_position.datetime
        leg_position.updt = signed_position.updt
        leg_position.upopened = abs(float(signed_position.upopened or 0.0))
        leg_position.upclosed = abs(float(signed_position.upclosed or 0.0))
        return leg_position

    def _sync_net_position(self, data):
        data_key = self._position_storage_key(data)
        if getattr(data, "_is_managed_dynamic_data", False):
            long_existing = self.long_positions.get(data_key)
            short_existing = self.short_positions.get(data_key)
            long_size = long_existing.size if long_existing is not None else 0.0
            short_size = short_existing.size if short_existing is not None else 0.0
            if not long_size and not short_size:
                self.long_positions.pop(data_key, None)
                self.short_positions.pop(data_key, None)
                self.positions.pop(data_key, None)
                return Position()
        long_pos = self.long_positions[data_key]
        short_pos = self.short_positions[data_key]
        net_pos = self.positions[data_key]
        net_size = long_pos.size - short_pos.size
        if net_size > 0:
            net_price = long_pos.price
        elif net_size < 0:
            net_price = short_pos.price
        else:
            net_price = 0.0
        net_pos.fix(net_size, net_price)
        if long_pos.datetime is not None and short_pos.datetime is not None:
            net_pos.datetime = max(long_pos.datetime, short_pos.datetime)
        else:
            net_pos.datetime = long_pos.datetime or short_pos.datetime
        net_pos.adjbase = long_pos.adjbase if long_pos.size else short_pos.adjbase
        return net_pos

    def _update_active_position_index(self, data):
        data_key = self._position_storage_key(data)
        if self._is_dual_side_mode():
            lpos = self.long_positions.get(data_key)
            spos = self.short_positions.get(data_key)
            has_pos = bool((lpos and lpos.size) or (spos and spos.size))
        else:
            pos = self.positions.get(data_key)
            has_pos = bool(pos and pos.size)
        if has_pos:
            self._active_position_datas.add(data_key)
        else:
            self._active_position_datas.discard(data_key)

    def _iter_dual_side_positions(self, datas=None):
        if datas is not None:
            iterable = datas
        elif self._dynamic_mode_active:
            iterable = tuple(self._active_position_datas)
        else:
            iterable = set(self.long_positions) | set(self.short_positions) | set(self.positions)
        for data in iterable:
            data_key = self._position_storage_key(data)
            for position_side, store in (
                (POSITION_SIDE_LONG, self.long_positions),
                (POSITION_SIDE_SHORT, self.short_positions),
            ):
                position = store.get(data_key)
                if position is not None and position.size:
                    yield data_key, position_side, position

    def _preview_position_key(self, order):
        if not self._is_dual_side_mode():
            return self._position_storage_key(order.data)
        return (
            self._position_storage_key(order.data),
            normalize_position_side(getattr(order.info, "position_side", None)),
        )

    def _clone_position_for_order(self, order):
        if not self._is_dual_side_mode():
            return self.positions[self._position_storage_key(order.data)].clone()
        position_side = normalize_position_side(getattr(order.info, "position_side", None))
        return self._make_signed_position(
            position_side,
            self._get_leg_position(order.data, position_side),
        )

    def _credit_key(self, data, position_side=None):
        if not self._is_dual_side_mode():
            return self._position_storage_key(data)
        return (self._position_storage_key(data), normalize_position_side(position_side))

    def _validate_close_quantity(self, order, position):
        if not self._is_dual_side_mode():
            return
        if getattr(order.info, "offset", None) not in {"close", "close_today", "close_yesterday"}:
            return
        if (
            abs(float(order.executed.remsize or order.size or 0.0))
            > abs(float(position.size or 0.0)) + 1e-12
        ):
            raise ValueError(
                "Close order size exceeds the available leg position in dual_side mode"
            )

    def get_notification(self):
        """Get the next notification from the notification queue.

        Returns:
            Order notification if available, None otherwise
        """
        try:
            return self.notifs.popleft()
        except IndexError:
            # An empty queue is the normal per-bar polling result.  Logging it
            # would turn DEBUG split logs into an O(bar) write path.
            return None

    # Set fund mode
    def set_fundmode(self, fundmode, fundstartval=None):
        """Set the actual fundmode (True or False)

        If the argument fundstartval is not ``None``, it will use
        """
        self.set_param("fundmode", fundmode)
        if fundstartval is not None:
            self.set_fundstartval(fundstartval)

    def get_fundmode(self):
        """Get the current fund mode status.

        Returns:
            bool: True if fund mode is enabled, False otherwise
        """
        return self.get_param("fundmode")

    def set_fundstartval(self, fundstartval):
        """Set the starting value for fund-like performance tracking.

        Args:
            fundstartval: The starting value for the fund
        """
        self.set_param("fundstartval", fundstartval)

    def set_int2pnl(self, int2pnl):
        """Configure assignment of interest to profit and loss.

        Args:
            int2pnl: If True, interest is assigned to PnL when positions close
        """
        self.set_param("int2pnl", int2pnl)

    def set_coc(self, coc):
        """Configure Cheat-On-Close behavior.

        When enabled, market orders can execute at the closing price of the
        bar in which they were issued.

        Args:
            coc: If True, enable cheat-on-close
        """
        self.set_param("coc", coc)

    def set_coo(self, coo):
        """Configure Cheat-On-Open behavior.

        When enabled, market orders can execute at the opening price.

        Args:
            coo: If True, enable cheat-on-open
        """
        self.set_param("coo", coo)

    def set_shortcash(self, shortcash):
        """Configure short cash behavior for stock-like assets.

        Args:
            shortcash: If True, increase cash when shorting stock-like assets
        """
        self.set_param("shortcash", shortcash)

    def set_slippage_perc(
        self, perc, slip_open=True, slip_limit=True, slip_match=True, slip_out=False
    ):
        """Configure percentage-based slippage.

        Args:
            perc: Slippage percentage (e.g., 0.01 for 1%)
            slip_open: Apply slippage to opening prices
            slip_limit: Allow limit order matching with slippage capping
            slip_match: Cap slippage at high/low prices
            slip_out: Provide slippage even outside high-low range
        """
        self.set_param("slip_perc", perc)
        self.set_param("slip_fixed", 0.0)
        self.set_param("slip_open", slip_open)
        self.set_param("slip_limit", slip_limit)
        self.set_param("slip_match", slip_match)
        self.set_param("slip_out", slip_out)

    def set_slippage_fixed(
        self, fixed, slip_open=True, slip_limit=True, slip_match=True, slip_out=False
    ):
        """Configure fixed-point slippage.

        Args:
            fixed: Fixed slippage amount in price units
            slip_open: Apply slippage to opening prices
            slip_limit: Allow limit order matching with slippage capping
            slip_match: Cap slippage at high/low prices
            slip_out: Provide slippage even outside high-low range
        """
        self.set_param("slip_perc", 0.0)
        self.set_param("slip_fixed", fixed)
        self.set_param("slip_open", slip_open)
        self.set_param("slip_limit", slip_limit)
        self.set_param("slip_match", slip_match)
        self.set_param("slip_out", slip_out)

    def set_filler(self, filler):
        """Set a volume filler callable for order execution.

        Args:
            filler: Callable with signature (order, price, ago) -> executed_size
        """
        self.set_param("filler", filler)

    def set_checksubmit(self, checksubmit):
        """Set whether to check margin/cash before accepting orders.

        Args:
            checksubmit: If True, validate margin/cash before order submission
        """
        self.set_param("checksubmit", checksubmit)

    def set_eosbar(self, eosbar):
        """Set end-of-session bar behavior.

        Args:
            eosbar: If True, consider bar with same time as end of session as EOS
        """
        self.set_param("eosbar", eosbar)

    seteosbar = set_eosbar

    def get_cash(self):
        """Get the current available cash.

        Returns:
            float: Current cash amount. Returns parameter value if not yet
                initialized, otherwise returns current cash status.
        """
        if hasattr(self, "_cash") and self._cash is not None:
            return self._cash
        return self.get_param("cash")

    getcash = get_cash

    def get_reserved_margin(self):
        """Return total seller option margin currently reserved on open short legs."""
        return float(sum(self._reserved_option_margin.values()))

    getreservedmargin = get_reserved_margin

    def get_available_cash(self):
        """Return cash available after subtracting reserved seller option margin."""
        return float(self.get_cash()) - self.get_reserved_margin()

    getavailablecash = get_available_cash

    __getattribute__ = object.__getattribute__

    def set_cash(self, cash):
        """Set the broker cash amount.

        Args:
            cash: Cash amount to set
        """
        self.startingcash = self._cash = cash
        self.set_param("cash", cash)
        self._value = cash

    setcash = set_cash

    def add_cash(self, cash):
        """Add or remove cash from the system.

        Args:
            cash: Cash amount to add (use negative value to remove)
        """
        self._cash_addition.append(cash)

    def get_fundshares(self):
        """Get the current number of fund shares.

        Returns:
            float: Current number of shares in fund-like mode
        """
        return self._fundshares

    fundshares = property(get_fundshares)

    def get_fundvalue(self):
        """Get the fund share value.

        Returns:
            float: Current fund-like share value
        """
        return self._fundval

    fundvalue = property(get_fundvalue)

    def cancel(self, order, bracket=False):
        """Cancel an order.

        Args:
            order: The order to cancel
            bracket: If True, cancel as part of bracket order

        Returns:
            bool: True if order was cancelled, False if not found
        """
        if order is None or not order.alive():
            return False

        if order.status not in (Order.Submitted, Order.Accepted, Order.Partial):
            return False

        removed = False
        for queue in (self.pending, self.submitted):
            try:
                queue.remove(order)
            except ValueError:
                # An order belongs to exactly one queue. A miss in the other
                # queue is expected cancellation control flow, not a DEBUG
                # diagnostic.
                continue
            removed = True
            break

        if not removed:
            return False

        order.cancel()
        self._log_order_canceled(order)
        self.notify(order)
        self._ococheck(order)
        if not bracket:
            self._bracketize(order, cancel=True)
        return True

    # Get value, if data is not specified, get the value of the entire account
    def get_value(self, datas=None, mkt=False, lever=False):
        """Returns the portfolio value of the given datas (if datas is ``None``, then
        the total portfolio value will be returned (alias: ``getvalue``)
        """
        if datas is None:
            if mkt:
                return self._valuemkt if not lever else self._valuemktlever

            return self._value if not lever else self._valuelever

        return self._get_value(datas=datas, lever=lever)

    getvalue = get_value

    def _get_value_dual_side(self, datas, lever, shortcash, getcommissioninfo):
        """Accumulate portfolio value across long+short legs (dual_side mode).

        Returns a 4-tuple ``(direct, pos_value, unrealized, pos_value_unlever)``
        where ``direct`` is non-None only for a single-data raw-value request
        (caller returns it immediately); otherwise it is None and the three
        accumulators are returned. Extracted verbatim from _get_value.
        """
        pos_value = 0.0
        pos_value_unlever = 0.0
        unrealized = 0.0
        valued_items = 0
        data_iterable = list(datas) if datas is not None else None
        single_data_request = data_iterable is not None and len(data_iterable) == 1
        default_iter = (
            tuple(self._active_position_datas)
            if self._dynamic_mode_active
            else (set(self.long_positions) | set(self.short_positions) | set(self.positions))
        )
        for data in data_iterable if data_iterable is not None else default_iter:
            data_key = self._position_storage_key(data)
            long_position = self.long_positions.get(data_key)
            short_position = self.short_positions.get(data_key)
            long_size = long_position.size if long_position is not None else 0.0
            short_size = short_position.size if short_position is not None else 0.0
            if not long_size and not short_size:
                if single_data_request:
                    return 0.0, pos_value, unrealized, pos_value_unlever
                continue

            valued_items += 1
            comminfo = getcommissioninfo(data)
            close0 = data.close[0]
            leverage = comminfo.get_leverage()
            data_raw_value = 0.0
            data_value = 0.0
            data_value_unlever = 0.0
            data_unrealized = 0.0

            for _position_side, leg_position in (
                (POSITION_SIDE_LONG, long_position),
                (POSITION_SIDE_SHORT, short_position),
            ):
                if leg_position is None or not leg_position.size:
                    continue

                signed_position = self._make_signed_position(_position_side, leg_position)
                if not shortcash:
                    leg_raw_value = comminfo.getvalue(signed_position, close0)
                    leg_value = abs(leg_raw_value)
                else:
                    leg_raw_value = comminfo.getvaluesize(signed_position.size, close0)
                    leg_value = leg_raw_value

                leg_unrealized = comminfo.profitandloss(
                    signed_position.size,
                    signed_position.price,
                    close0,
                )
                data_raw_value += leg_raw_value
                data_value += leg_value
                data_unrealized += leg_unrealized

                if leg_value > 0:
                    leg_value -= leg_unrealized
                    data_value_unlever += leg_value / leverage
                    data_value_unlever += leg_unrealized
                else:
                    data_value_unlever += leg_value

            if single_data_request:
                if lever and data_raw_value > 0:
                    data_raw_value -= data_unrealized
                    return (
                        (data_raw_value / leverage) + data_unrealized,
                        pos_value,
                        unrealized,
                        pos_value_unlever,
                    )
                return data_raw_value, pos_value, unrealized, pos_value_unlever

            pos_value += data_value
            unrealized += data_unrealized
            pos_value_unlever += data_value_unlever
        if datas is None:
            self.last_step_valuation_items = valued_items
        return None, pos_value, unrealized, pos_value_unlever

    def _get_value_net(self, datas, lever, shortcash, positions, getcommissioninfo):
        """Accumulate portfolio value across net positions (net mode).

        Returns a 4-tuple ``(direct, pos_value, unrealized, pos_value_unlever)``
        with the same single-data early-return convention as
        _get_value_dual_side. Extracted verbatim from _get_value.
        """
        pos_value = 0.0
        pos_value_unlever = 0.0
        unrealized = 0.0
        valued_items = 0
        default_net_iter = (
            tuple(self._active_position_datas) if self._dynamic_mode_active else positions
        )
        for data in datas if datas is not None else default_net_iter:
            # Get data position without mutating defaultdict on unheld/archived feeds
            position = positions.get(data)
            if not position:
                if datas and len(datas) == 1:
                    return 0.0, pos_value, unrealized, pos_value_unlever
                continue
            valued_items += 1
            # Get commission related info
            comminfo = getcommissioninfo(data)
            close0 = data.close[0]
            # use valuesize:  returns raw value, rather than negative adj val
            # If shortcash is False, use comminfo.getvalue to get data value
            # If shortcash is True, use comminfo.getvaluesize to get data value
            if not shortcash:
                dvalue = comminfo.getvalue(position, close0)
            else:
                dvalue = comminfo.getvaluesize(position.size, close0)
            # Get unrealized profit of data
            dunrealized = comminfo.profitandloss(position.size, position.price, close0)
            leverage = comminfo.get_leverage()
            # If datas is not None and datas is a list containing one data
            if datas and len(datas) == 1:
                # If lever is True and dvalue is greater than 0, calculate the initial dvalue value, then divide by leverage and add unrealized profit to get data value
                if lever and dvalue > 0:
                    dvalue -= dunrealized
                    return (
                        (dvalue / leverage) + dunrealized,
                        pos_value,
                        unrealized,
                        pos_value_unlever,
                    )
                # If lever is False or dvalue<0 due to shortcash, return dvalue
                return dvalue, pos_value, unrealized, pos_value_unlever
            # If shortcash is False
            if not shortcash:
                dvalue = abs(dvalue)  # short selling adds value in this case
            # Position value equals position value plus data value
            pos_value += dvalue
            # Unrealized profit equals unrealized profit plus data unrealized profit
            unrealized += dunrealized
            # If dvalue is greater than 0, calculate unleveraged position value
            if dvalue > 0:  # long position - unlever
                dvalue -= dunrealized
                pos_value_unlever += dvalue / leverage
                pos_value_unlever += dunrealized
            else:
                pos_value_unlever += dvalue
        if datas is None:
            self.last_step_valuation_items = valued_items
        return None, pos_value, unrealized, pos_value_unlever

    def _get_value(self, datas=None, lever=False):
        """Calculate portfolio value for given data feeds.

        Args:
            datas: Data feeds to calculate value for (None for all)
            lever: If True, return leveraged value

        Returns:
            float: Portfolio value
        """
        shortcash = self._shortcash
        positions = self.positions
        getcommissioninfo = self.getcommissioninfo
        dual_side_mode = self._dual_side_mode

        # If cash is added, add the cash to self._cash
        cash_addition = self._cash_addition
        while cash_addition:
            c = cash_addition.popleft()
            self._fundshares += c / self._fundval if self._fundval else 0.0
            self._cash += c

        if datas is None and not self._fundhist and not dual_side_mode:
            if self._dynamic_mode_active:
                has_position = bool(self._active_position_datas)
            else:
                has_position = False
                for pos in positions.values():
                    if pos:
                        has_position = True
                        break
            if not has_position:
                self.last_step_valuation_items = 0
                self._value = self._cash
                self._fundval = (
                    self._value / self._fundshares
                    if self._fundshares
                    else self.get_param("fundstartval")
                )
                self._valuemkt = 0.0
                self._valuelever = self._cash
                self._valuemktlever = 0.0
                self._leverage = 0.0
                self._unrealized = 0.0
                return self._value if not lever else self._valuelever

        if dual_side_mode:
            direct, pos_value, unrealized, pos_value_unlever = self._get_value_dual_side(
                datas, lever, shortcash, getcommissioninfo
            )
        else:
            direct, pos_value, unrealized, pos_value_unlever = self._get_value_net(
                datas, lever, shortcash, positions, getcommissioninfo
            )
        # Early-return for single-data requests (raw per-data value)
        if direct is not None:
            return direct
        # If not in fundhist mode, calculate _value and fundval
        if not self._fundhist:
            # _cash is a float here (init() ran before any backtest step);
            # None is only the pre-init sentinel used by get_cash().
            self._value = self._cash + pos_value_unlever
            self._fundval = (
                self._value / self._fundshares
                if self._fundshares
                else self.get_param("fundstartval")
            )  # update fundvalue
        # If in fundhist mode
        else:
            # Try to fetch a value
            # Call function _process_fund_history() to get fval and fvalue
            fval, fvalue = self._process_fund_history()
            # _value equals fvalue
            self._value = fvalue
            # cash equals fvalue minus unleveraged position
            self._cash = fvalue - pos_value_unlever
            # _fundval = fval
            self._fundval = fval
            # _fund shares
            self._fundshares = fvalue / fval if fval else 0.0
            # Leverage multiplier
            lev = pos_value / (pos_value_unlever or 1.0)

            # update the calculated values above to the historical values
            # Unleveraged position value
            pos_value_unlever = fvalue
            # Leveraged position value
            pos_value = fvalue * lev
        # Unleveraged position value
        self._valuemkt = pos_value_unlever
        # Leveraged account value
        self._valuelever = self._cash + pos_value
        # Leveraged position value
        self._valuemktlever = pos_value
        # Leverage ratio
        self._leverage = pos_value / (pos_value_unlever or 1.0)
        # Unrealized profit
        self._unrealized = unrealized

        return self._value if not lever else self._valuelever

    def get_leverage(self):
        """Get the current account leverage ratio.

        Returns:
            float: Current leverage ratio
        """
        return self._leverage

    # Get pending orders
    def get_orders_open(self, safe=False):
        """Returns an iterable with the orders which are still open (either not
        executed or partially executed)

        The orders returned must not be touched.

        If order manipulation is needed, set the parameter ``safe`` to True
        """
        if safe:
            os = [x.clone() for x in self.pending]
        else:
            os = list(self.pending)

        return os

    def getposition(self, data, side=None):
        """Get the current position status for a data feed.

        Args:
            data: Data feed to get position for
            side: Optional leg selector in dual_side mode

        Returns:
            Position: Current position instance for the data feed
        """
        is_dynamic = bool(getattr(data, "_is_managed_dynamic_data", False))
        if side is not None:
            if not self._is_dual_side_mode():
                raise ValueError("side-specific getposition() is only available in dual_side mode")
            if is_dynamic:
                existing_leg = self._get_leg_store(side).get(self._position_storage_key(data))
                return existing_leg if existing_leg is not None else Position()
            return self._get_leg_position(data, side)
        if self._is_dual_side_mode():
            return self._sync_net_position(data)
        if is_dynamic:
            existing = self.positions.get(data)
            return existing if existing is not None else Position()
        return self.positions[data]

    def get_cached_report_state(self):
        """Return the broker's already-computed state without recalculation."""
        if self._dynamic_mode_active:
            positions = {
                d: self.positions[d]
                for d in tuple(self._active_position_datas)
                if d in self.positions and self.positions[d].size
            }
        else:
            positions = dict(self.positions)
        position_legs = {}
        if self._is_dual_side_mode():
            dual_datas = (
                tuple(self._active_position_datas)
                if self._dynamic_mode_active
                else (set(self.long_positions) | set(self.short_positions))
            )
            for data in dual_datas:
                positions[data] = self._sync_net_position(data)
                position_legs[data] = {
                    "long": self.long_positions.get(data),
                    "short": self.short_positions.get(data),
                }
        return {
            "cash": self._cash,
            "value": self._value,
            "positions": positions,
            "position_legs": position_legs,
        }

    def orderstatus(self, order):
        """Get the status of an order.

        Args:
            order: Order object or order reference

        Returns:
            Order.Status: The current status of the order
        """
        if self._archive_manager is not None:
            ref = (
                order
                if (isinstance(order, int) and not isinstance(order, bool))
                else getattr(order, "ref", None)
            )
            if ref is not None:
                active_ord = self._active_orders_by_ref.get(int(ref))
                if active_ord is not None:
                    return active_ord.status
                archived_st = self._archive_manager.lookup_order_status(int(ref))
                if archived_st is not None:
                    return archived_st
        try:
            o = self.orders[self.orders.index(order)]
        except ValueError:
            o = order

        return o.status

    def _take_children(self, order):
        """Handle parent-child relationship for bracket orders.

        Args:
            order: Order to process for parent-child relationship

        Returns:
            Parent order reference if successful, None if order rejected
        """
        # Order ID
        oref = order.ref
        # Get parent order ID of order, if not found then it's itself
        pref = getattr(order.parent, "ref", oref)  # parent ref or self
        # If child order ID and parent order ID are not equal
        if oref != pref:
            # If parent order ID is not in _pchildren, the order will be rejected and return None
            if pref not in self._pchildren:
                order.reject()  # parent not there - may have been rejected
                self._log_order_rejected(order, "parent order missing")
                self.notify(order)  # reject child, notify
                return None
        # If they are equal, return parent order ID
        return pref

    def submit(self, order, check=True):
        """Submit an order to the broker.

        Args:
            order: Order object to submit
            check: If True, validate order before submission

        Returns:
            Order: The submitted order or parent order if part of bracket
        """
        self._freeze_position_mode("first order submission")
        # Get parent order ID of order or its own ID, if this ID is None, return order itself
        pref = self._take_children(order)
        if pref is None:  # order has not been taken
            return order
        # pc is a deque that saves parent and children orders
        pc = self._pchildren[pref]
        pc.append(order)  # store in parent/children queue
        # If order is transmit, call transmit function for orders in pc and return the last order
        if order.transmit:  # if single order, sent and queue cleared
            # if parent-child, the parent will be sent, the other kept
            rets = [self.transmit(x, check=check) for x in pc]
            return rets[-1]  # last one is the one triggering transmission

        return order

    def transmit(self, order, check=True):
        """Transmit an order for execution.

        Args:
            order: Order to transmit
            check: If True, check margin/cash before accepting

        Returns:
            Order: The transmitted order
        """
        self._freeze_position_mode("first order submission")
        if self._archive_manager is not None:
            self._archive_manager.on_broker_order_admitted(order, self)
        # If check is True and checksubmit is True
        if check and self._checksubmit:
            # Orderssubmit
            order.submit()
            # Append order to submitted
            self.submitted.append(order)
            if self._archive_manager is None:
                self.orders.append(order)
            # Notify order
            self.notify(order)
        # If either check or checksubmit is False, append order to submit_accept
        else:
            self.submit_accept(order)
        # ``submit`` can hold an untransmitted bracket child or reject an
        # invalid child. Emit INFO only after this method has moved the order
        # through the real Submitted transition.
        self._log_order_submitted(order)
        # Return order
        return order

    def check_submitted(self):
        """Check and validate submitted orders against available cash and margin.

        Processes all orders in the submitted queue and validates them
        against current cash and margin requirements.
        """
        # Currently available cash
        cash = self._cash
        # Position
        positions: dict = {}
        trial_reserved_margin = dict(self._reserved_option_margin)
        dyn_engine = getattr(getattr(self, "cerebro", None), "_active_dynamic_engine", None)
        # When submitted is not empty
        while self.submitted:
            # Remove leftmost order and get it
            order = self.submitted.popleft()
            # If the result of calling _take_children(order) is None, this order will be rejected, continue to next order
            if self._take_children(order) is None:  # children not taken
                continue
            # Get position
            preview_key = self._preview_position_key(order)
            position = positions.setdefault(preview_key, self._clone_position_for_order(order))
            if dyn_engine is not None and getattr(order.data, "_is_managed_dynamic_data", False):
                reject_reason = dyn_engine.validate_submitted_order_in_batch(order, position)
                if reject_reason is not None:
                    order.addinfo(rejection_reason=reject_reason)
                    order.reject()
                    self._log_order_rejected(order, reject_reason)
                    self.notify(order)
                    self._ococheck(order)
                    self._bracketize(order, cancel=True)
                    continue
            try:
                self._validate_close_quantity(order, position)
            except ValueError:
                order.reject()
                self._log_order_rejected(order, "close quantity validation failed")
                self.notify(order)
                self._ococheck(order)
                self._bracketize(order, cancel=True)
                continue
            # pseudo-execute the order to get the remaining cash after exec
            # Cash obtained after assuming order execution
            trial_position = position.clone()
            candidate_margin = dict(trial_reserved_margin)
            trial_cash = self._execute(
                order,
                cash=cash,
                position=trial_position,
                reserved_margin_map=candidate_margin,
            )
            # If remaining cash is greater than 0, call submit_accept to accept order
            if trial_cash >= 0.0:
                cash = trial_cash
                positions[preview_key] = trial_position
                trial_reserved_margin = candidate_margin
                self.submit_accept(order)
                continue
            # If cash is less than 0, insufficient margin, notify order status, call _ococheck and _bracketize
            order.margin()
            self._log_order_margin(order, "insufficient cash or margin during submission check")
            self.notify(order)
            self._ococheck(order)
            self._bracketize(order, cancel=True)

    def submit_accept(self, order):
        """Accept and activate a submitted order.

        Args:
            order: Order to accept
        """
        if self._archive_manager is not None:
            self._archive_manager.on_broker_order_admitted(order, self)
        order.pannotated = None
        # Order submit
        order.submit()
        # Order accept
        order.accept()
        # Add order to pending orders
        self.pending.append(order)
        # Notify order status
        self.notify(order)

    def _bracketize(self, order, cancel=False):
        """Handle bracket order activation or cancellation.

        Args:
            order: Order in a bracket order group
            cancel: If True, cancel remaining orders in bracket
        """
        # Ordersid
        oref = order.ref
        # Parent order ID or own ID
        pref = getattr(order.parent, "ref", oref)
        # If two IDs are equal, parent is True
        parent = oref == pref
        # Get order deque
        pc = self._pchildren[pref]  # defdict - guaranteed
        # If cancel is True or parent is not True,
        if cancel or not parent:  # cancel left or child exec -> cancel other
            # If pc has orders, will keep running, cancel orders
            while pc:
                self.cancel(pc.popleft(), bracket=True)  # idempotent
            # Delete this key, value
            del self._pchildren[pref]  # defdict guaranteed
        # If neither of the above conditions is met, i.e., cancel is False and parent is True
        else:  # not cancel -> parent exec'd
            # Clear parent order, then change child order status to inactive
            pc.popleft()  # remove parent
            for o in pc:  # activate children
                self._toactivate.append(o)
            if not pc:
                del self._pchildren[pref]

    def _ococheck(self, order):
        """Check and handle OCO (One-Cancels-Other) order relationships.

        Args:
            order: Order to check for OCO relationships
        """
        # ocoref = self._ocos[order.ref] or order.ref  # a parent or self
        parentref = self._ocos.get(order.ref)
        ocoref = self._ocos.get(parentref, None) if parentref is not None else None
        ocol = self._ocol.pop(ocoref, None)
        if ocol:
            for queue in (self.pending, self.submitted):
                for i in range(len(queue) - 1, -1, -1):
                    o = queue[i]
                    if o is not None and o.ref in ocol:
                        del queue[i]
                        o.cancel()
                        self._log_order_canceled(o)
                        self.notify(o)
                        self._bracketize(o, cancel=True)

    def _ocoize(self, order, oco):
        """Set up OCO (One-Cancels-Other) relationship for an order.

        Args:
            order: Order to set up OCO relationship for
            oco: OCO order reference (None for new OCO group)
        """
        oref = order.ref
        if oco is None:
            self._ocos[oref] = oref  # current order is parent
            self._ocol[oref].append(oref)  # create ocogroup
        else:
            ocoref = self._ocos[oco.ref]  # ref to group leader
            self._ocos[oref] = ocoref  # ref to group leader
            self._ocol[ocoref].append(oref)  # add to group

    def add_order_history(self, orders, notify=True):
        """Add historical orders to the broker.

        Args:
            orders: Iterable of historical orders to add
            notify: If True, send notifications for these orders
        """
        oiter = iter(orders)
        o = next(oiter, None)
        self._userhist.append([o, oiter, notify])

    def set_fund_history(self, fund):
        """Set fund history for fund-like performance tracking.

        Args:
            fund: Iterable of [datetime, share_value, net_asset_value] items
        """
        # iterable with the following pro item
        # [datetime, share_value, net asset value]
        fiter = iter(fund)
        f = list(next(fiter))  # must not be empty
        self._fundhist = [f, fiter]
        # self._fhistlast = f[1:]

        self.set_cash(float(f[2]))

    def buy(
        self,
        owner,
        data,
        size,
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
        histnotify=False,
        _checksubmit=True,
        **kwargs,
    ):
        """Create and submit a buy order.

        Args:
            owner: Strategy or object creating the order
            data: Data feed for the order
            size: Order size (positive for buy)
            price: Order price (for limit/stop orders)
            plimit: Limit price for stop-limit orders
            exectype: Order execution type
            valid: Order validity
            tradeid: Trade identifier
            oco: OCO (One-Cancels-Other) order reference
            trailamount: Trailing stop amount
            trailpercent: Trailing stop percentage
            parent: Parent order (for bracket orders)
            transmit: If True, transmit order immediately
            histnotify: If True, notify for historical orders
            _checksubmit: If True, validate order before submission
            **kwargs: Additional order parameters

        Returns:
            Order: The submitted buy order
        """
        position_side, offset, order_kwargs = self._normalize_order_meta(True, kwargs)
        dyn_engine = None
        if getattr(data, "_is_managed_dynamic_data", False):
            dyn_engine = getattr(getattr(self, "cerebro", None), "_active_dynamic_engine", None)
            if dyn_engine is not None:
                rej_order = dyn_engine.precheck_broker_order(
                    self,
                    owner=owner,
                    data=data,
                    isbuy=True,
                    size=size,
                    price=price,
                    tradeid=tradeid,
                    position_side=position_side,
                    offset=offset,
                    order_kwargs=order_kwargs,
                )
                if rej_order is not None:
                    return rej_order
        order = BuyOrder(
            owner=owner,
            data=data,
            size=size,
            price=price,
            pricelimit=plimit,
            exectype=exectype,
            valid=valid,
            tradeid=tradeid,
            trailamount=trailamount,
            trailpercent=trailpercent,
            parent=parent,
            transmit=transmit,
            histnotify=histnotify,
        )

        self._attach_position_meta(
            order, position_side=position_side, offset=offset, **order_kwargs
        )
        self._ocoize(order, oco)

        submitted_order = self.submit(order, check=_checksubmit)
        if dyn_engine is not None and submitted_order is not None:
            dyn_engine.register_admitted_order(submitted_order)
        return submitted_order

    def sell(
        self,
        owner,
        data,
        size,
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
        histnotify=False,
        _checksubmit=True,
        **kwargs,
    ):
        """Create and submit a sell order.

        Args:
            owner: Strategy or object creating the order
            data: Data feed for the order
            size: Order size (positive for sell)
            price: Order price (for limit/stop orders)
            plimit: Limit price for stop-limit orders
            exectype: Order execution type
            valid: Order validity
            tradeid: Trade identifier
            oco: OCO (One-Cancels-Other) order reference
            trailamount: Trailing stop amount
            trailpercent: Trailing stop percentage
            parent: Parent order (for bracket orders)
            transmit: If True, transmit order immediately
            histnotify: If True, notify for historical orders
            _checksubmit: If True, validate order before submission
            **kwargs: Additional order parameters

        Returns:
            Order: The submitted sell order
        """
        position_side, offset, order_kwargs = self._normalize_order_meta(False, kwargs)
        dyn_engine = None
        if getattr(data, "_is_managed_dynamic_data", False):
            dyn_engine = getattr(getattr(self, "cerebro", None), "_active_dynamic_engine", None)
            if dyn_engine is not None:
                rej_order = dyn_engine.precheck_broker_order(
                    self,
                    owner=owner,
                    data=data,
                    isbuy=False,
                    size=size,
                    price=price,
                    tradeid=tradeid,
                    position_side=position_side,
                    offset=offset,
                    order_kwargs=order_kwargs,
                )
                if rej_order is not None:
                    return rej_order
        order = SellOrder(
            owner=owner,
            data=data,
            size=size,
            price=price,
            pricelimit=plimit,
            exectype=exectype,
            valid=valid,
            tradeid=tradeid,
            trailamount=trailamount,
            trailpercent=trailpercent,
            parent=parent,
            transmit=transmit,
            histnotify=histnotify,
        )

        self._attach_position_meta(
            order, position_side=position_side, offset=offset, **order_kwargs
        )
        self._ocoize(order, oco)

        submitted_order = self.submit(order, check=_checksubmit)
        if dyn_engine is not None and submitted_order is not None:
            dyn_engine.register_admitted_order(submitted_order)
        return submitted_order

    @staticmethod
    def _cashadjust(comminfo, size, previous, current, basis):
        adjust = getattr(comminfo, "cashadjust_basis", None)
        if callable(adjust):
            return adjust(size, previous, current, basis)
        return comminfo.cashadjust(size, previous, current)

    @staticmethod
    def _cashadjust_rebase(comminfo, oldsize, oldbasis, newsize, newbasis, price):
        rebase = getattr(comminfo, "cashadjust_rebase", None)
        if callable(rebase):
            return rebase(oldsize, oldbasis, newsize, newbasis, price)
        return 0.0

    # Execute order
    def _execute(
        self,
        order,
        ago=None,
        price=None,
        cash=None,
        position=None,
        dtcoc=None,
        reserved_margin_map=None,
    ):
        if self._is_dual_side_mode():
            return self._execute_dual_side(
                order,
                ago=ago,
                price=price,
                cash=cash,
                position=position,
                dtcoc=dtcoc,
                reserved_margin_map=reserved_margin_map,
            )
        # ago = None is used a flag for pseudo execution
        # If ago is not None and price is None, do nothing and return
        if ago is not None and price is None:
            return None  # no psuedo exec no price - no execution

        # Get the order size to execute
        if self.get_param("filler") is None or ago is None:
            # Order gets full size or pseudo-execution
            size = order.executed.remsize
        else:
            # Execution depends on volume filler
            size = self.get_param("filler")(order, price, ago)
            if not order.isbuy():
                size = -size

        # Get comminfo object for the data
        comminfo = self.getcommissioninfo(order.data)
        if bool(getattr(comminfo, "_requires_shortcash", False)) and not self._shortcash:
            from backtrader.errors import DynamicModeConfigurationError

            raise DynamicModeConfigurationError(
                "BacktestOptionCommInfo requires BackBroker(shortcash=True)"
            )

        if order.data._compensate is not None:
            data = order.data._compensate
            cinfocomp = self.getcommissioninfo(data)  # for actual commission
        else:
            data = order.data
            cinfocomp = comminfo

        eff_margin_map = (
            reserved_margin_map if reserved_margin_map is not None else self._reserved_option_margin
        )
        clamped_excess = False

        if ago is not None:
            existing_pos = (
                self.positions.get(data)
                if getattr(data, "_is_managed_dynamic_data", False)
                else self.positions[data]
            )
            cur_signed_size = float(existing_pos.size) if existing_pos is not None else 0.0
            if getattr(data, "_is_managed_dynamic_data", False):
                dyn_engine = getattr(getattr(self, "cerebro", None), "_active_dynamic_engine", None)
                if dyn_engine is not None:
                    action, adj_size, reason = dyn_engine.inspect_order_before_fill(
                        order, raw_size=size, current_signed_pos=cur_signed_size
                    )
                    if action == "reject":
                        order.addinfo(rejection_reason=reason)
                        order.reject()
                        order.executed.dt = dtcoc or data.datetime[ago]
                        self._log_order_rejected(order, reason)
                        self.notify(order)
                        self._ococheck(order)
                        self._bracketize(order, cancel=True)
                        return None
                    if action == "cancel":
                        order.addinfo(cancel_reason=reason)
                        order.cancel()
                        order.executed.dt = dtcoc or data.datetime[ago]
                        self._log_order_canceled(order)
                        self.notify(order)
                        self._ococheck(order)
                        self._bracketize(order, cancel=True)
                        return None
                    if action == "clamp":
                        clamped_excess = True
                        size = adj_size
            position = self.positions[data]
            old_signed_pos_size = float(position.size or 0.0)
            pprice_orig = position.price
            psize, pprice, opened, closed = position.pseudoupdate(size, price)
            pnl = comminfo.profitandloss(-closed, pprice_orig, price)
            cash = self._cash
        else:
            pnl = 0
            old_signed_pos_size = float(position.size or 0.0)
            if not self.get_param("coo"):
                price = pprice_orig = order.created.price
            else:
                if order.exectype == Order.Market:
                    price = pprice_orig = order.data.open[0]
                else:
                    price = pprice_orig = order.created.price
            psize, pprice, opened, closed = position.update(size, price)

        # Premium options require a separately evidenced seller margin and a
        # corresponding reservation ledger. Neither is provided by this broker;
        # never turn the received premium into permission to open a short.
        if opened < 0 and callable(getattr(comminfo, "getpremiumvalue", None)):
            if ago is None:
                return float("-inf")
            order.margin()
            self._log_order_margin(order, "option seller margin reservation unavailable")
            self.notify(order)
            self._ococheck(order)
            self._bracketize(order, cancel=True)
            return None

        margin_leg_key = data
        if closed:
            if self._shortcash:
                closedvalue = comminfo.getvaluesize(-closed, pprice_orig)
            else:
                if callable(getattr(comminfo, "getpremiumvalue", None)):
                    closedvalue = comminfo.getoperationcost(closed, pprice_orig, role="close")
                else:
                    closedvalue = comminfo.getoperationcost(closed, pprice_orig)

            closecash = closedvalue
            if closedvalue > 0:  # long position closed
                closecash /= comminfo.get_leverage()  # inc cash with lever
            cash += closecash + pnl * comminfo.stocklike
            closedcomm = self._getcommission_role(
                comminfo,
                closed,
                price,
                self._close_commission_role(getattr(order.info, "offset", None)),
            )
            cash -= closedcomm
            if closed > 0 and old_signed_pos_size < 0 and margin_leg_key in eff_margin_map:
                old_short_abs = abs(old_signed_pos_size)
                old_leg_m = float(eff_margin_map.get(margin_leg_key, 0.0))
                rel_ratio = (
                    1.0 if old_short_abs <= 1e-12 else min(1.0, abs(float(closed)) / old_short_abs)
                )
                new_leg_m = (
                    0.0 if rel_ratio >= 1.0 - 1e-12 else max(0.0, old_leg_m * (1.0 - rel_ratio))
                )
                if new_leg_m <= 1e-12:
                    eff_margin_map.pop(margin_leg_key, None)
                else:
                    eff_margin_map[margin_leg_key] = new_leg_m
            if ago is not None:
                cash += self._cashadjust(comminfo, -closed, position.adjbase, price, pprice_orig)
                self._cash = cash
        else:
            closedvalue = closedcomm = 0.0

        popened = opened
        if opened:
            if self._shortcash:
                openedvalue = comminfo.getvaluesize(opened, price)
            else:
                openedvalue = comminfo.getoperationcost(opened, price)

            opencash = openedvalue
            if openedvalue > 0:  # long position being opened
                opencash /= comminfo.get_leverage()  # dec cash with level
            cash -= opencash  # original behavior
            openedcomm = self._getcommission_role(cinfocomp, opened, price, "open")
            cash -= openedcomm

            added_seller_margin = 0.0
            uncredited_premium = 0.0
            if opened < 0 and bool(getattr(comminfo, "_is_backtest_option_comminfo", False)):
                added_seller_margin = abs(float(opened)) * float(
                    comminfo.seller_margin_per_contract(price)
                )
                if not bool(comminfo.get_param("credit_premium_toward_margin")):
                    uncredited_premium = abs(float(openedvalue))
            total_reserved_after = float(sum(eff_margin_map.values())) + added_seller_margin
            avail_after = cash - total_reserved_after - uncredited_premium

            if cash < 0.0 or avail_after < -1e-12:
                opened = 0
                openedvalue = openedcomm = 0.0
                if ago is None:
                    return min(-1.0, avail_after)
            else:
                if added_seller_margin > 0.0:
                    eff_margin_map[margin_leg_key] = (
                        float(eff_margin_map.get(margin_leg_key, 0.0)) + added_seller_margin
                    )
                if ago is not None:  # real execution
                    if abs(psize) > abs(opened):
                        adjsize = psize - opened
                        cash += self._cashadjust(
                            comminfo, adjsize, position.adjbase, price, pprice_orig
                        )
                        cash += self._cashadjust_rebase(
                            comminfo, adjsize, pprice_orig, psize, pprice, price
                        )
                    position.adjbase = price
                    self._cash = cash
        else:
            openedvalue = openedcomm = 0.0
            if ago is None and eff_margin_map:
                avail_close = cash - float(sum(eff_margin_map.values()))
                if avail_close < -1e-12:
                    return avail_close

        if ago is None:
            return cash

        execsize = closed + opened
        if execsize:
            comminfo.confirmexec(execsize, price)
            position.update(execsize, price, data.datetime.datetime())
            if not position.size and getattr(data, "_is_managed_dynamic_data", False):
                self.positions.pop(data, None)
            self._update_active_position_index(data)
            if closed and self._int2pnl:  # Assign accumulated interest data
                closedcomm += self.d_credit.pop(data, 0.0)

            order.execute(
                dtcoc or data.datetime[ago],
                execsize,
                price,
                closed,
                closedvalue,
                closedcomm,
                opened,
                openedvalue,
                openedcomm,
                comminfo.margin,
                pnl,
                psize,
                pprice,
            )

            order.addcomminfo(comminfo)

            self._log_order_executed(
                order,
                size=execsize,
                price=price,
                commission=closedcomm + openedcomm,
                cash=cash,
                data=data,
            )

            self.notify(order)
            self._ococheck(order)
            if clamped_excess and order.alive():
                order.addinfo(cancel_reason="reduce_only_clamped_excess")
                order.cancel()
                order.executed.dt = dtcoc or data.datetime[ago]
                self._log_order_canceled(order)
                self.notify(order)
                self._ococheck(order)
                self._bracketize(order, cancel=True)

        if popened and not opened:
            order.margin()
            self._log_order_margin(order, "insufficient cash or margin at execution")
            self.notify(order)
            self._ococheck(order)
            self._bracketize(order, cancel=True)

    def _execute_dual_side(
        self,
        order,
        ago=None,
        price=None,
        cash=None,
        position=None,
        dtcoc=None,
        reserved_margin_map=None,
    ):
        if ago is not None and price is None:
            return None

        if self.get_param("filler") is None or ago is None:
            size = order.executed.remsize
        else:
            size = self.get_param("filler")(order, price, ago)
            if not order.isbuy():
                size = -size

        comminfo = self.getcommissioninfo(order.data)
        if bool(getattr(comminfo, "_requires_shortcash", False)) and not self._shortcash:
            from backtrader.errors import DynamicModeConfigurationError

            raise DynamicModeConfigurationError(
                "BacktestOptionCommInfo requires BackBroker(shortcash=True)"
            )
        if order.data._compensate is not None:
            data = order.data._compensate
            cinfocomp = self.getcommissioninfo(data)
        else:
            data = order.data
            cinfocomp = comminfo

        eff_margin_map = (
            reserved_margin_map if reserved_margin_map is not None else self._reserved_option_margin
        )
        clamped_excess = False
        position_side = normalize_position_side(getattr(order.info, "position_side", None))
        actual_leg_position = None
        if ago is not None:
            if getattr(data, "_is_managed_dynamic_data", False):
                existing_leg = self._get_leg_store(position_side).get(
                    self._position_storage_key(data)
                )
                cur_signed = (
                    float(self._make_signed_position(position_side, existing_leg).size)
                    if existing_leg is not None
                    else 0.0
                )
                dyn_engine = getattr(getattr(self, "cerebro", None), "_active_dynamic_engine", None)
                if dyn_engine is not None:
                    action, adj_size, reason = dyn_engine.inspect_order_before_fill(
                        order, raw_size=size, current_signed_pos=cur_signed
                    )
                    if action == "reject":
                        order.addinfo(rejection_reason=reason)
                        order.reject()
                        order.executed.dt = dtcoc or data.datetime[ago]
                        self._log_order_rejected(order, reason)
                        self.notify(order)
                        self._ococheck(order)
                        self._bracketize(order, cancel=True)
                        return None
                    if action == "cancel":
                        order.addinfo(cancel_reason=reason)
                        order.cancel()
                        order.executed.dt = dtcoc or data.datetime[ago]
                        self._log_order_canceled(order)
                        self.notify(order)
                        self._ococheck(order)
                        self._bracketize(order, cancel=True)
                        return None
                    if action == "clamp":
                        clamped_excess = True
                        size = adj_size
            actual_leg_position = self._get_leg_position(data, position_side)
            signed_position = self._make_signed_position(position_side, actual_leg_position)
        else:
            signed_position = position

        if getattr(order.info, "offset", None) in {"close", "close_today", "close_yesterday"}:
            available = abs(float(signed_position.size or 0.0))
            required = abs(float(size or 0.0))
            if required > available + 1e-12:
                if ago is None:
                    return float("-inf")
                order.reject()
                self._log_order_rejected(order, "close quantity exceeds available position")
                self.notify(order)
                self._ococheck(order)
                self._bracketize(order, cancel=True)
                return None

        old_signed_pos_size = float(signed_position.size or 0.0)
        if ago is not None:
            pprice_orig = signed_position.price
            psize, pprice, opened, closed = signed_position.pseudoupdate(size, price)
            pnl = comminfo.profitandloss(-closed, pprice_orig, price)
            cash = self._cash
        else:
            pnl = 0
            if not self.get_param("coo"):
                price = pprice_orig = order.created.price
            else:
                if order.exectype == Order.Market:
                    price = pprice_orig = order.data.open[0]
                else:
                    price = pprice_orig = order.created.price
            psize, pprice, opened, closed = signed_position.update(size, price)

        if opened < 0 and callable(getattr(comminfo, "getpremiumvalue", None)):
            if ago is None:
                return float("-inf")
            order.margin()
            self._log_order_margin(order, "option seller margin reservation unavailable")
            self.notify(order)
            self._ococheck(order)
            self._bracketize(order, cancel=True)
            return None

        margin_leg_key = (self._position_storage_key(data), POSITION_SIDE_SHORT)
        if closed:
            if self._shortcash:
                closedvalue = comminfo.getvaluesize(-closed, pprice_orig)
            else:
                if callable(getattr(comminfo, "getpremiumvalue", None)):
                    closedvalue = comminfo.getoperationcost(closed, pprice_orig, role="close")
                else:
                    closedvalue = comminfo.getoperationcost(closed, pprice_orig)

            closecash = closedvalue
            if closedvalue > 0:
                closecash /= comminfo.get_leverage()
            cash += closecash + pnl * comminfo.stocklike
            closedcomm = self._getcommission_role(
                comminfo,
                closed,
                price,
                self._close_commission_role(getattr(order.info, "offset", None)),
            )
            cash -= closedcomm
            if closed > 0 and old_signed_pos_size < 0 and margin_leg_key in eff_margin_map:
                old_short_abs = abs(old_signed_pos_size)
                old_leg_m = float(eff_margin_map.get(margin_leg_key, 0.0))
                rel_ratio = (
                    1.0 if old_short_abs <= 1e-12 else min(1.0, abs(float(closed)) / old_short_abs)
                )
                new_leg_m = (
                    0.0 if rel_ratio >= 1.0 - 1e-12 else max(0.0, old_leg_m * (1.0 - rel_ratio))
                )
                if new_leg_m <= 1e-12:
                    eff_margin_map.pop(margin_leg_key, None)
                else:
                    eff_margin_map[margin_leg_key] = new_leg_m
            if ago is not None:
                cash += self._cashadjust(
                    comminfo, -closed, signed_position.adjbase, price, pprice_orig
                )
                self._cash = cash
        else:
            closedvalue = closedcomm = 0.0

        popened = opened
        if opened:
            if self._shortcash:
                openedvalue = comminfo.getvaluesize(opened, price)
            else:
                openedvalue = comminfo.getoperationcost(opened, price)

            opencash = openedvalue
            if openedvalue > 0:
                opencash /= comminfo.get_leverage()
            cash -= opencash
            openedcomm = self._getcommission_role(cinfocomp, opened, price, "open")
            cash -= openedcomm

            added_seller_margin = 0.0
            uncredited_premium = 0.0
            if opened < 0 and bool(getattr(comminfo, "_is_backtest_option_comminfo", False)):
                added_seller_margin = abs(float(opened)) * float(
                    comminfo.seller_margin_per_contract(price)
                )
                if not bool(comminfo.get_param("credit_premium_toward_margin")):
                    uncredited_premium = abs(float(openedvalue))
            total_reserved_after = float(sum(eff_margin_map.values())) + added_seller_margin
            avail_after = cash - total_reserved_after - uncredited_premium

            if cash < 0.0 or avail_after < -1e-12:
                opened = 0
                openedvalue = openedcomm = 0.0
                if ago is None:
                    return min(-1.0, avail_after)
            else:
                if added_seller_margin > 0.0:
                    eff_margin_map[margin_leg_key] = (
                        float(eff_margin_map.get(margin_leg_key, 0.0)) + added_seller_margin
                    )
                if ago is not None:
                    if abs(psize) > abs(opened):
                        adjsize = psize - opened
                        cash += self._cashadjust(
                            comminfo, adjsize, signed_position.adjbase, price, pprice_orig
                        )
                        cash += self._cashadjust_rebase(
                            comminfo, adjsize, pprice_orig, psize, pprice, price
                        )
                    signed_position.adjbase = price
                    self._cash = cash
        else:
            openedvalue = openedcomm = 0.0
            if ago is None and eff_margin_map:
                avail_close = cash - float(sum(eff_margin_map.values()))
                if avail_close < -1e-12:
                    return avail_close

        if ago is None:
            return cash

        execsize = closed + opened
        if execsize:
            comminfo.confirmexec(execsize, price)
            signed_position.update(execsize, price, data.datetime.datetime())
            if closed and self._int2pnl:
                closedcomm += self.d_credit.pop(self._credit_key(data, position_side), 0.0)

            if actual_leg_position is not None:
                self._apply_signed_position(position_side, actual_leg_position, signed_position)
                if not actual_leg_position.size and getattr(
                    data, "_is_managed_dynamic_data", False
                ):
                    self._get_leg_store(position_side).pop(self._position_storage_key(data), None)
                self._sync_net_position(data)
            self._update_active_position_index(data)

            order.execute(
                dtcoc or data.datetime[ago],
                execsize,
                price,
                closed,
                closedvalue,
                closedcomm,
                opened,
                openedvalue,
                openedcomm,
                comminfo.margin,
                pnl,
                psize,
                pprice,
            )

            order.addcomminfo(comminfo)

            self._log_order_executed(
                order,
                size=execsize,
                price=price,
                commission=closedcomm + openedcomm,
                cash=cash,
                data=data,
            )
            self.notify(order)
            self._ococheck(order)
            if clamped_excess and order.alive():
                order.addinfo(cancel_reason="reduce_only_clamped_excess")
                order.cancel()
                order.executed.dt = dtcoc or data.datetime[ago]
                self._log_order_canceled(order)
                self.notify(order)
                self._ococheck(order)
                self._bracketize(order, cancel=True)

        if popened and not opened:
            order.margin()
            self._log_order_margin(order, "insufficient cash or margin at execution")
            self.notify(order)
            self._ococheck(order)
            self._bracketize(order, cancel=True)

    def notify(self, order):
        """Add an order notification to the notification queue.

        Args:
            order: Order to create notification for
        """
        if self._archive_manager is not None:
            self.notifs.append(self._archive_manager.on_broker_notify(order, self))
        else:
            self.notifs.append(order.clone())

    # Try to execute historical
    def _try_exec_historical(self, order):
        self._execute(order, ago=0, price=order.created.price)

    # Try to execute market order
    def _try_exec_market(self, order, popen, phigh, plow, *, triggered_stop=False):
        # If cheat_on_close is True or cheat_on_open in order is True
        if not triggered_stop and self.get_param("coc") and order.info.get("coc", True):
            # Order creation time
            dtcoc = order.created.dt
            # Execution price
            exprice = order.created.pclose
        # If coc is not True
        else:
            # If current is not cheat_on_open, and data time is less than or equal to creation time, return without executing
            if not self.get_param("coo") and order.data.datetime[0] <= order.created.dt:
                return  # can only execute after creation time
            # Set dtcoc to None
            dtcoc = None
            # Execution price equals popen
            exprice = popen
        # For buy and sell orders, get prices after considering slippage respectively
        if order.isbuy():
            p = self._slip_up(phigh, exprice, doslip=self.get_param("slip_open"))
        else:
            p = self._slip_down(plow, exprice, doslip=self.get_param("slip_open"))
        # Execute order
        self._execute(order, ago=0, price=p, dtcoc=dtcoc)

    # Try to execute close order
    def _try_exec_close(self, order, pclose):
        # pannotated allows to keep track of the closing bar if there is no
        # information which lets us know that the current bar is the closing
        # bar (like matching end of session bar)
        # The actual matching will be done one bar afterwards but using the
        # information from the actual closing bar
        # Get current time
        dt0 = order.data.datetime[0]
        # don't use "len" -> in replay the close can be reached with same len
        # If current time is greater than order creation time
        if dt0 > order.created.dt:  # can only execute after creation time
            is_terminal_bar = bool(getattr(order.data, "_is_terminal_trade_bar", False))
            # or (self.get_param('eosbar') and dt0 == order.dteos):
            # If current time is greater than or equal to order's end of day time
            if dt0 >= order.dteos or is_terminal_bar:
                # past the end of session or right at it and eosbar is True
                # If order.pannotated is a price and dt0 is greater than end of day time, set ago to -1, execution price equals previous close price
                if not is_terminal_bar and order.pannotated is not None and dt0 > order.dteos:
                    ago = -1
                    execprice = order.pannotated
                # Otherwise, ago equals 0, execution price equals pclose
                else:
                    ago = 0
                    execprice = pclose
                # Execute order
                self._execute(order, ago=ago, price=execprice)
                return

        # If no execution has taken place ... annotate the closing price
        # If dt0 is less than or equal to order creation time, update order's pannotated to price
        order.pannotated = pclose

    # Try to execute limit order
    def _try_exec_limit(self, order, popen, phigh, plow, plimit):
        # If buy order
        if order.isbuy():
            # If plimit is greater than or equal to popen
            if plimit >= popen:
                # open smaller/equal than requested - buy cheaper
                # Calculate pmax
                pmax = min(phigh, plimit)
                # Calculate price after adding slippage
                p = self._slip_up(
                    pmax, popen, doslip=self.get_param("slip_open"), lim=True, limit=plimit
                )
                # Execute order
                self._execute(order, ago=0, price=p)
            # If plimit is greater than or equal to plow, execute order
            elif plimit >= plow:
                # day low below req price ... match limit price
                self._execute(order, ago=0, price=plimit)
        # Sell order
        else:  # Sell
            # plimit is less than or equal to popen
            if plimit <= popen:
                # open greater/equal than requested - sell more expensive
                # Calculate price after adding slippage
                p = self._slip_down(
                    max(plow, plimit),
                    popen,
                    doslip=self.get_param("slip_open"),
                    lim=True,
                    limit=plimit,
                )
                # Execute order
                self._execute(order, ago=0, price=p)
            # If plimit is less than or equal to high price, execute order
            elif plimit <= phigh:
                # day high above req price ... match limit price
                self._execute(order, ago=0, price=plimit)

    # Try to execute stop price
    def _try_exec_stop(self, order, popen, phigh, plow, pcreated, pclose):
        # Buy order
        if order.isbuy():
            # popen is greater than or equal to pcreated
            if popen >= pcreated:
                order.triggered = True
                # price penetrated with an open gap - use open
                # Calculate price considering slippage
                p = self._slip_up(phigh, popen, doslip=self.get_param("slip_open"))
                # Execute order
                self._execute(order, ago=0, price=p)
            # If phigh is less than or equal to pcreated
            elif phigh >= pcreated:
                order.triggered = True
                # price penetrated during the session - use trigger price
                # Calculate price considering slippage
                p = self._slip_up(phigh, pcreated)
                # Execute order
                self._execute(order, ago=0, price=p)
        # Sell order
        else:  # Sell
            # If popen is less than pcreated
            if popen <= pcreated:
                order.triggered = True
                # price penetrated with an open gap - use open
                # Calculate price considering slippage
                p = self._slip_down(plow, popen, doslip=self.get_param("slip_open"))
                # Execute order
                self._execute(order, ago=0, price=p)
            # If plow is less than or equal to pcreated
            elif plow <= pcreated:
                order.triggered = True
                # price penetrated during the session - use trigger price
                # Calculate price considering slippage
                p = self._slip_down(plow, pcreated)
                # Execute order
                self._execute(order, ago=0, price=p)

        # not (completely) executed and trailing stop
        #  If order is alive and order type is StopTrail, adjust price based on pclose
        if order.alive() and not order.triggered and order.exectype == Order.StopTrail:
            order.trailadjust(pclose)

    # Try to execute stop-limit order
    def _try_exec_stoplimit(self, order, popen, phigh, plow, pclose, pcreated, plimit):
        # Similar to stop orders, except stop orders place market orders when stop is triggered, while this places limit orders
        if order.isbuy():
            if popen >= pcreated:
                order.triggered = True
                self._try_exec_limit(order, popen, phigh, plow, plimit)

            elif phigh >= pcreated:
                # price penetrated upwards during the session
                order.triggered = True
                # can calculate execution for a few cases - datetime is fixed
                if popen > pclose:
                    if plimit >= pcreated:  # limit above stop trigger
                        p = self._slip_up(min(phigh, plimit), pcreated, lim=True, limit=plimit)
                        self._execute(order, ago=0, price=p)
                    elif plimit >= pclose:
                        self._execute(order, ago=0, price=plimit)
                else:  # popen < pclose
                    if plimit >= pcreated:
                        p = self._slip_up(min(phigh, plimit), pcreated, lim=True, limit=plimit)
                        self._execute(order, ago=0, price=p)
        else:  # Sell
            if popen <= pcreated:
                # price penetrated downwards with an open gap
                order.triggered = True
                self._try_exec_limit(order, popen, phigh, plow, plimit)

            elif plow <= pcreated:
                # price penetrated downwards during the session
                order.triggered = True
                # can calculate execution for a few cases - datetime is fixed
                if popen <= pclose:
                    if plimit <= pcreated:
                        p = self._slip_down(max(plow, plimit), pcreated, lim=True, limit=plimit)
                        self._execute(order, ago=0, price=p)
                    elif plimit <= pclose:
                        self._execute(order, ago=0, price=plimit)
                else:
                    # popen > pclose
                    if plimit <= pcreated:
                        p = self._slip_down(max(plow, plimit), pcreated, lim=True, limit=plimit)
                        self._execute(order, ago=0, price=p)

        # not (completely) executed and trailing stop
        if order.alive() and not order.triggered and order.exectype == Order.StopTrailLimit:
            order.trailadjust(pclose)

    # Add upward slippage
    def _slip_up(self, pmax, price, doslip=True, lim=False, limit=None):
        if not doslip:
            return price

        slip_perc = self.get_param("slip_perc")
        slip_fixed = self.get_param("slip_fixed")
        if slip_perc:
            pslip = price * (1 + slip_perc)
        elif slip_fixed:
            pslip = price + slip_fixed
        else:
            return price

        if limit is not None and pslip > limit:
            if not (self.get_param("slip_match") or (lim and self.get_param("slip_limit"))):
                return None
            pslip = limit
        if pslip <= pmax:  # slipping can return price
            return pslip
        if self.get_param("slip_match") or (lim and self.get_param("slip_limit")):
            if not self.get_param("slip_out"):
                return pmax

            return pslip  # non existent price

        return None  # no price can be returned

    # Add downward slippage
    def _slip_down(self, pmin, price, doslip=True, lim=False, limit=None):
        if not doslip:
            return price

        slip_perc = self.get_param("slip_perc")
        slip_fixed = self.get_param("slip_fixed")
        if slip_perc:
            pslip = price * (1 - slip_perc)
        elif slip_fixed:
            pslip = price - slip_fixed
        else:
            return price

        if limit is not None and pslip < limit:
            if not (self.get_param("slip_match") or (lim and self.get_param("slip_limit"))):
                return None
            pslip = limit
        if pslip >= pmin:  # slipping can return price
            return pslip
        if self.get_param("slip_match") or (lim and self.get_param("slip_limit")):
            if not self.get_param("slip_out"):
                return pmin

            return pslip  # non existent price

        return None  # no price can be returned

    # Try to execute order
    def _try_exec(self, order):
        # Data that generated the order
        data = order.data
        if getattr(data, "has_fresh_bar_at_step", True) is False:
            return
        # Get open, high, low, close prices respectively, use tick data if available
        popen = getattr(data, "tick_open", None)
        if popen is None:
            popen = data.open[0]
        phigh = getattr(data, "tick_high", None)
        if phigh is None:
            phigh = data.high[0]
        plow = getattr(data, "tick_low", None)
        if plow is None:
            plow = data.low[0]
        pclose = getattr(data, "tick_close", None)
        if pclose is None:
            pclose = data.close[0]

        pcreated = order.created.price
        plimit = order.created.pricelimit

        # Bar-based matching assumes that OHLC describes an observed price
        # interval. In particular, NaN comparisons can otherwise make limit
        # predicates select a fill, while Market orders can pass NaN into the
        # position and cash accounting. Historical orders carry their own
        # explicit execution price and do not use the current bar.
        if order.exectype != Order.Historical and not all(
            math.isfinite(price) for price in (popen, phigh, plow, pclose)
        ):
            return

        # Execute separately according to different order types
        if order.exectype == Order.Market:
            self._try_exec_market(order, popen, phigh, plow)

        elif order.exectype == Order.Close:
            self._try_exec_close(order, pclose)

        elif order.exectype == Order.Limit:
            self._try_exec_limit(order, popen, phigh, plow, pcreated)

        elif order.triggered and order.exectype in [Order.StopLimit, Order.StopTrailLimit]:
            self._try_exec_limit(order, popen, phigh, plow, plimit)

        elif order.triggered and order.exectype in [Order.Stop, Order.StopTrail]:
            self._try_exec_market(order, popen, phigh, plow, triggered_stop=True)

        elif order.exectype in [Order.Stop, Order.StopTrail]:
            self._try_exec_stop(order, popen, phigh, plow, pcreated, pclose)

        elif order.exectype in [Order.StopLimit, Order.StopTrailLimit]:
            self._try_exec_stoplimit(order, popen, phigh, plow, pclose, pcreated, plimit)

        elif order.exectype == Order.Historical:
            self._try_exec_historical(order)

    # Process fund history
    def _process_fund_history(self):
        fhist = self._fundhist  # [last element, iterator]
        f, funds = fhist
        if not f:
            return self._fhistlast

        dt = f[0]  # date/datetime instance
        if isinstance(dt, string_types):
            dtfmt = "%Y-%m-%d"
            if "T" in dt:
                dtfmt += "T%H:%M:%S"
                if "." in dt:
                    dtfmt += ".%f"
            dt = datetime.datetime.strptime(dt, dtfmt)
            f[0] = dt  # update value

        elif isinstance(dt, datetime.datetime):
            pass
        elif isinstance(dt, datetime.date):
            dt = datetime.datetime(year=dt.year, month=dt.month, day=dt.day)
            f[0] = dt  # Update the value

        # Synchronization with the strategy is not possible because the broker
        # is called before the strategy advances. The 2 lines below would do it
        # if possible
        # st0 = self.cerebro.runningstrats[0]
        # if dt <= st0.datetime.datetime():
        if dt <= self.cerebro._dtmaster:
            self._fhistlast = f[1:]
            fhist[0] = list(next(funds, []))

        return self._fhistlast

    # Process order history
    def _process_order_history(self):
        for uhist in self._userhist:
            uhorder, uhorders, uhnotify = uhist
            while uhorder is not None:
                uhorder = list(uhorder)  # to support assignment (if tuple)
                try:
                    dataidx = uhorder[3]  # 2nd field
                except IndexError:
                    dataidx = None  # Field not present, use default

                if dataidx is None:
                    d = self.cerebro.datas[0]
                elif isinstance(dataidx, integer_types):
                    d = self.cerebro.datas[dataidx]
                else:  # assume string
                    d = self.cerebro.datasbyname[dataidx]

                if not len(d):
                    break  # may start later than other data feeds

                dt = uhorder[0]  # date/datetime instance
                if isinstance(dt, string_types):
                    dtfmt = "%Y-%m-%d"
                    if "T" in dt:
                        dtfmt += "T%H:%M:%S"
                        if "." in dt:
                            dtfmt += ".%f"
                    dt = datetime.datetime.strptime(dt, dtfmt)
                    uhorder[0] = dt
                elif isinstance(dt, datetime.datetime):
                    pass
                elif isinstance(dt, datetime.date):
                    dt = datetime.datetime(year=dt.year, month=dt.month, day=dt.day)
                    uhorder[0] = dt

                if dt > d.datetime.datetime():
                    break  # cannot execute yet 1st in queue, stop processing

                size = uhorder[1]
                price = uhorder[2]
                owner = self.cerebro.runningstrats[0]
                if size > 0:
                    self.buy(
                        owner=owner,
                        data=d,
                        size=size,
                        price=price,
                        exectype=Order.Historical,
                        histnotify=uhnotify,
                        _checksubmit=False,
                    )

                elif size < 0:
                    self.sell(
                        owner=owner,
                        data=d,
                        size=abs(size),
                        price=price,
                        exectype=Order.Historical,
                        histnotify=uhnotify,
                        _checksubmit=False,
                    )

                # update to next potential order
                uhist[0] = uhorder = next(uhorders, None)

    def next(self):
        """Process broker operations for the current time step.

        This method:
        - Activates pending orders
        - Validates submitted orders
        - Calculates interest charges
        - Processes order history
        - Executes pending orders
        - Adjusts cash for mark-to-market
        """
        archive_mgr = self._archive_manager
        if archive_mgr is not None and not self._in_match_phase_wrap:
            prev_phase = archive_mgr.current_phase
            archive_mgr.set_phase("match")
            self._in_match_phase_wrap = True
            try:
                return self.next()
            finally:
                self._in_match_phase_wrap = False
                archive_mgr.set_phase(prev_phase)
        getcommissioninfo = self.getcommissioninfo
        d_credit = self.d_credit
        pending = self.pending
        notify = self.notify
        ococheck = self._ococheck
        bracketize = self._bracketize
        try_exec = self._try_exec
        dual_side_mode = self._dual_side_mode

        toactivate = self._toactivate
        while toactivate:
            toactivate.popleft().activate()

        no_open_positions = False
        if not dual_side_mode and not pending and not self.submitted and not self._userhist:
            try:
                no_open_positions = self._no_open_positions
            except AttributeError:
                no_open_positions = False

        checksubmit = self._checksubmit
        if checksubmit and self.submitted:
            self.check_submitted()

        # Discount any cash for positions hold
        # Interest charges
        credit = 0.0
        has_position = dual_side_mode
        if dual_side_mode:
            for data, position_side, pos in self._iter_dual_side_positions():
                if pos.size:
                    comminfo = getcommissioninfo(data)
                    dt0 = data.datetime.datetime()
                    signed_position = self._make_signed_position(position_side, pos)
                    dcredit = comminfo.get_credit_interest(data, signed_position, dt0)
                    d_credit[self._credit_key(data, position_side)] += dcredit
                    credit += dcredit
                    pos.datetime = dt0
        elif not no_open_positions:
            pos_items = (
                ((d, self.positions.get(d)) for d in tuple(self._active_position_datas))
                if self._dynamic_mode_active
                else self.positions.items()
            )
            for data, pos in pos_items:
                if pos is not None and pos.size:
                    has_position = True
                    comminfo = getcommissioninfo(data)
                    dt0 = data.datetime.datetime()
                    dcredit = comminfo.get_credit_interest(data, pos, dt0)
                    d_credit[data] += dcredit
                    credit += dcredit
                    pos.datetime = dt0  # mark last credit operation

        self._cash -= credit
        # Process order history
        if self._userhist:
            self._process_order_history()

        # Iterate once over all elements of the pending queue
        # Add a None to pending orders
        pending_processed = bool(pending)
        if pending:
            pending.append(None)
            # Loop through pending orders once, break when reaching None
            while True:
                order = pending.popleft()
                if order is None:
                    break

                if order.expire():
                    notify(order)
                    ococheck(order)
                    bracketize(order, cancel=True)

                elif not order.active():
                    pending.append(order)  # cannot yet be processed

                else:
                    try_exec(order)
                    if order.alive():
                        pending.append(order)

                    elif order.status == Order.Completed:
                        # a bracket parent order may have been executed
                        bracketize(order)

        # Operations have been executed ... adjust cash end of bar
        # At the end of bar, adjust cash based on position info
        cash = self._cash
        if dual_side_mode:
            for data, position_side, pos in self._iter_dual_side_positions():
                if pos.size:
                    comminfo = getcommissioninfo(data)
                    close0 = data.close[0]
                    signed_position = self._make_signed_position(position_side, pos)
                    cash += self._cashadjust(
                        comminfo,
                        signed_position.size,
                        signed_position.adjbase,
                        close0,
                        signed_position.price,
                    )
                    pos.adjbase = close0
            sync_datas = (
                tuple(self._active_position_datas)
                if self._dynamic_mode_active
                else (set(self.long_positions) | set(self.short_positions) | set(self.positions))
            )
            for data in sync_datas:
                self._sync_net_position(data)
        else:
            if has_position or pending_processed or self._userhist:
                adj_items = (
                    ((d, self.positions.get(d)) for d in tuple(self._active_position_datas))
                    if self._dynamic_mode_active
                    else self.positions.items()
                )
                for data, pos in adj_items:
                    # futures change cash every bar
                    if pos is not None and pos.size:
                        comminfo = getcommissioninfo(data)
                        close0 = data.close[0]
                        cash += self._cashadjust(comminfo, pos.size, pos.adjbase, close0, pos.price)
                        # record the last adjustment price
                        pos.adjbase = close0

        self._cash = cash

        if not has_position and (pending_processed or self._userhist):
            if self._dynamic_mode_active:
                has_position = bool(self._active_position_datas)
            elif dual_side_mode:
                for _data, _position_side, pos in self._iter_dual_side_positions():
                    if pos.size:
                        has_position = True
                        break
            else:
                for pos in self.positions.values():
                    if pos.size:
                        has_position = True
                        break

        if not dual_side_mode:
            self._no_open_positions = not has_position

        if not has_position and not self._cash_addition and not self._fundhist:
            self.last_step_valuation_items = 0
            self._value = self._cash
            self._fundval = (
                self._value / self._fundshares
                if self._fundshares
                else self.get_param("fundstartval")
            )
            self._valuemkt = 0.0
            self._valuelever = self._cash
            self._valuemktlever = 0.0
            self._leverage = 0.0
            self._unrealized = 0.0
        else:
            self._get_value()  # update value


# Alias
BrokerBack = BackBroker
