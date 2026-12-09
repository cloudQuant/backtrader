#!/usr/bin/env python
"""Backtrader Broker Module.

This module provides the broker system for order execution and portfolio
management. It handles order creation, position tracking, cash management,
and commission calculation.

Key Classes:
    BrokerBase: Base class for broker implementations.
    BrokerAliasMixin: Mixin providing method aliases.

The broker system supports:
    - Order execution (buy, sell, cancel)
    - Position management
    - Cash and value tracking
    - Commission schemes
    - Order history
"""

from .comminfo import CommInfoBase
from .parameters import ParameterDescriptor, ParameterizedBase
from .utils.log_message import get_logger

logger = get_logger(__name__)

_COMMISSION_LOOKUP_ATTRIBUTES = ("name", "_name", "_dataname", "symbol")
_COMMISSION_LOOKUP_CACHE_MAXSIZE = 128

# from . import fillers as fillers
# from . import fillers as filler


# Create a mixin to handle aliases without using metaclasses
class BrokerAliasMixin:
    """Mixin to provide method aliases without using metaclasses.

    This mixin creates method aliases for compatibility with different
    naming conventions (e.g., get_cash/getcash, get_value/getvalue).
    """

    def __init__(self, *args, **kwargs):
        """Initialize the broker alias mixin.

        Creates method aliases for compatibility:
            - get_cash -> getcash
            - get_value -> getvalue

        Args:
            *args: Positional arguments passed to parent.
            **kwargs: Keyword arguments passed to parent.
        """
        super().__init__(*args, **kwargs)
        # Create aliases if they don't exist
        if not hasattr(self, "get_cash"):
            self.get_cash = self.getcash
        if not hasattr(self, "get_value"):
            self.get_value = self.getvalue


# broker base class - using new parameter system
class BrokerBase(BrokerAliasMixin, ParameterizedBase):
    """Base class for broker implementations.

    The broker handles order execution, position tracking, and cash management.
    It supports commission schemes, margin requirements, and order history.

    Attributes:
        commission: Default commission scheme for all assets.
        comminfo: Dictionary mapping asset names to commission info objects.

    Params:
        commission: Default commission scheme (CommInfoBase instance).
    """

    # Use new parameter descriptor
    commission = ParameterDescriptor(
        default=CommInfoBase(percabs=True), doc="Default commission scheme for all assets"
    )

    # Initialize
    def __init__(self, **kwargs):
        """Initialize the broker instance.

        Args:
            **kwargs: Keyword arguments passed to parent class.
        """
        super().__init__(**kwargs)
        self.comminfo = {}
        self.init()

    # This init uses None as key, commission as value
    def init(self):
        """Initialize the commission info dictionary.

        Sets up the default commission scheme if not already present.
        Called from both __init__ and start methods.
        """
        # called from init and from start
        if None not in self.comminfo:
            self.comminfo = {None: self.get_param("commission")}

    # Start
    def start(self):
        """Start the broker. Re-initializes commission info."""
        self.init()

    # Stop
    def stop(self):
        """Stop the broker.

        Override this method in subclasses for cleanup operations.
        """

    # Add order history
    def add_order_history(self, orders, notify=False):
        """Add order history to the broker.

        Args:
            orders: Orders to add to history.
            notify: Whether to notify about these orders.

        Raises:
            NotImplementedError: Must be implemented by subclasses.
        """
        # Add order history. See cerebro for details
        raise NotImplementedError

    # Set fund history
    def set_fund_history(self, fund):
        """Set fund history for the broker.

        Args:
            fund: Fund history data.

        Raises:
            NotImplementedError: Must be implemented by subclasses.
        """
        # Add fund history. See cerebro for details
        raise NotImplementedError

    @staticmethod
    def _commission_lookup_keys_from_values(values):
        """Build symbol/name candidates from already-read data attributes."""
        keys = []
        seen = set()
        for value in values:
            if value is None:
                continue
            if isinstance(value, str) and value == "":
                continue
            try:
                hash(value)
            except TypeError:
                logger.debug("broker:151 ignored TypeError")
                continue
            text = str(value)
            for key in (value, text, text.upper(), text.lower()):
                try:
                    marker = ("hashable", key)
                    if marker in seen:
                        continue
                    seen.add(marker)
                except TypeError:
                    marker = ("repr", repr(key))
                    if marker in seen:
                        continue
                    seen.add(marker)
                keys.append(key)
        return keys

    @staticmethod
    def _commission_lookup_keys(data):
        """Return stable symbol/name candidates for commission lookup."""
        keys = []
        seen = set()
        for attr in ("name", "_name", "_dataname", "symbol"):
            value = getattr(data, attr, None)
            if value is None:
                continue
            if isinstance(value, str) and value == "":
                continue
            try:
                hash(value)
            except TypeError:
                logger.debug("broker:151 ignored TypeError")
                continue
            text = str(value)
            for key in (value, text, text.upper(), text.lower()):
                try:
                    marker = ("hashable", key)
                    if marker in seen:
                        continue
                    seen.add(marker)
                except TypeError:
                    marker = ("repr", repr(key))
                    if marker in seen:
                        continue
                    seen.add(marker)
                keys.append(key)
        return keys

    def _cached_commission_lookup_keys(self, data):
        """Cache normalized keys for ordinary immutable feed identifiers.

        The cache contains only tuples of exact strings and ``None`` values,
        never the data object or a commission-info result. This means data
        identifier changes are detected on the next call, commission-table
        changes remain immediately visible, and discarded data objects are
        not kept alive by the cache. Unusual hashable or mutable identifier
        values keep using the uncached legacy normalization path.
        """
        values = []
        for index, attr in enumerate(_COMMISSION_LOOKUP_ATTRIBUTES):
            value = getattr(data, attr, None)
            if value is None or type(value) is str:
                values.append(value)
                continue

            # Preserve single-read behavior for custom values: the captured
            # prefix is normalized, then remaining attributes are read and
            # normalized in their original order.
            def remaining_values(
                prefix=tuple(values),
                current=value,
                remaining_attributes=_COMMISSION_LOOKUP_ATTRIBUTES[index + 1 :],
            ):
                yield from prefix
                yield current
                for remaining_attr in remaining_attributes:
                    yield getattr(data, remaining_attr, None)

            return self._commission_lookup_keys_from_values(remaining_values())

        signature = tuple(values)
        cache = self.__dict__.get("_commission_lookup_key_cache")
        if cache is None:
            cache = self.__dict__.setdefault(
                "_commission_lookup_key_cache",
                [None] * _COMMISSION_LOOKUP_CACHE_MAXSIZE,
            )

        slot = hash(signature) % _COMMISSION_LOOKUP_CACHE_MAXSIZE
        entry = cache[slot]
        if entry is not None and entry[0] == signature:
            return entry[1]

        keys = tuple(self._commission_lookup_keys_from_values(values))
        # A single slot replacement is enough. Signature equality is checked
        # on lookup, so concurrent collisions can only evict cached work.
        cache[slot] = (signature, keys)
        return keys

    # Get commission info, if data name is in commission info dict, get corresponding value, otherwise use default self.p.commission
    def getcommissioninfo(self, data):
        """Get the commission info for a given data.

        Args:
            data: Data feed to get commission info for.

        Returns:
            CommInfoBase: The commission info for the data, or the default.
        """
        comminfo = self.comminfo
        if getattr(data, "_is_managed_dynamic_data", False):
            for key in (
                getattr(data, "instrument_id", None),
                getattr(data, "commission_template_key", None),
                getattr(data, "asset_class", None),
            ):
                if key is not None and key != "" and key in comminfo:
                    return comminfo[key]
            return comminfo[None]

        # PERFORMANCE OPTIMIZATION: Use getattr instead of hasattr+access
        # Called 2.1M+ times, avoid double attribute lookup
        lookup_keys = self._commission_lookup_keys
        if lookup_keys is _DEFAULT_COMMISSION_LOOKUP_KEYS:
            lookup_keys = self._cached_commission_lookup_keys(data)
        else:
            # Keep subclass and instance overrides of this private hook
            # authoritative, as they were before the cache was added.
            lookup_keys = lookup_keys(data)

        for name in lookup_keys:
            if name in comminfo:
                return comminfo[name]

        return comminfo[None]

    # Set commission
    def setcommission(
        self,
        commission=0.0,
        maker_commission=None,
        taker_commission=None,
        open_commission=None,
        close_commission=None,
        close_today_commission=None,
        close_yesterday_commission=None,
        margin=None,
        mult=1.0,
        commtype=None,
        percabs=True,
        stocklike=False,
        interest=0.0,
        interest_long=False,
        leverage=1.0,
        automargin=False,
        name=None,
    ):
        """This method sets a `` CommissionInfo`` object for assets managed in
        the broker with the parameters. Consult the reference for
        ``CommInfoBase``

        If name is `None`, this will be the default for assets for which no
        other ``CommissionInfo`` scheme can be found
        """

        comm = CommInfoBase(
            commission=commission,
            maker_commission=maker_commission,
            taker_commission=taker_commission,
            open_commission=open_commission,
            close_commission=close_commission,
            close_today_commission=close_today_commission,
            close_yesterday_commission=close_yesterday_commission,
            margin=margin,
            mult=mult,
            commtype=commtype,
            stocklike=stocklike,
            percabs=percabs,
            interest=interest,
            interest_long=interest_long,
            leverage=leverage,
            automargin=automargin,
        )
        self.comminfo[name] = comm

    # Add commission info
    def addcommissioninfo(self, comminfo, name=None):
        """Add a CommissionInfo object for an asset.

        Args:
            comminfo: The CommissionInfo object to add.
            name: Asset name. If None, sets as default for all assets.
        """
        # Adds a ``CommissionInfo`` object that will be the default for all assets if ``name`` is ``None``
        self.comminfo[name] = comminfo

    # Get cash
    def getcash(self):
        """Get the current available cash.

        Returns:
            float: Current cash amount.

        Raises:
            NotImplementedError: Must be implemented by subclasses.
        """
        raise NotImplementedError

    # Get value
    def getvalue(self, datas=None):
        """Get the current portfolio value.

        Args:
            datas: Data feeds to calculate value for (optional).

        Returns:
            float: Current portfolio value.

        Raises:
            NotImplementedError: Must be implemented by subclasses.
        """
        raise NotImplementedError

    def get_strategy_position(self, strategy, data, side=None):
        """Return an explicitly bound strategy position, when supported."""
        raise RuntimeError("STRATEGY_POSITION_UNAVAILABLE")

    def get_strategy_cash(self, strategy, *, currency=None):
        """Return explicitly bound strategy cash, when supported."""
        raise RuntimeError("STRATEGY_CASH_UNAVAILABLE")

    def get_strategy_value(self, strategy, *, datas=None, currency=None):
        """Return explicitly bound strategy equity, when supported."""
        raise RuntimeError("STRATEGY_VALUE_UNAVAILABLE")

    def get_cached_report_state(self):
        """Return a local-only state view for runtime observers.

        Implementations must not perform network, disk, or provider queries in
        this method.  It is deliberately separate from :meth:`getcash`,
        :meth:`getvalue`, and :meth:`getposition`, because live brokers may
        refresh those values synchronously.  A caller may receive ``None``
        when a broker does not expose a local report cache.

        Returns:
            dict | None: A mapping with optional ``cash``, ``value``, and
            ``positions`` entries, plus an optional ``position_legs`` mapping
            for dual-side brokers, or ``None`` if no read-only cache exists.
        """

    def get_cached_mark_price(self, data):
        """Return a local-only mark for ``data`` when the broker has one.

        Runtime reports may use this optional hook only when the data object
        has no current close line, such as channel-only strategies.  An
        implementation must read an already-held tick/order-book/cache value;
        it must not make a network, disk, or provider request.  ``None``
        means that no cached mark is available.
        """

    # Get fund shares
    def get_fundshares(self):
        """Get the current number of shares in fund-like mode.

        Returns:
            float: Number of shares (1.0 for abstract mode).
        """
        # Returns the current number of shares in the fund-like mode
        return 1.0  # the abstract mode has only 1 share

    fundshares = property(get_fundshares)

    # Get fund value
    def get_fundvalue(self):
        """Get the current fund value.

        Returns:
            float: Current fund value.
        """
        return self.getvalue()

    fundvalue = property(get_fundvalue)

    # Set fund mode
    def set_fundmode(self, fundmode, fundstartval=None):
        """Set the fund mode for the broker.

        Args:
            fundmode: True to enable fund mode, False otherwise.
            fundstartval: Initial fund value (optional).

        Note:
            Not all brokers support fund mode.
        """
        # do nothing, not all brokers can support this

    # Get fund mode
    def get_fundmode(self):
        """Get the current fund mode status.

        Returns:
            bool: True if fund mode is enabled, False otherwise.
        """
        # Returns the actual fundmode (True or False)
        return False

    fundmode = property(get_fundmode, set_fundmode)

    # Get position
    def getposition(self, data, side=None):
        """Get the current position for a data feed.

        Args:
            data: Data feed to get position for.
            side: Optional side selector used by brokers that support
                dual-side position books.

        Returns:
            Position: Current position for the data feed.

        Raises:
            NotImplementedError: Must be implemented by subclasses.
        """
        raise NotImplementedError

    # Submit
    def submit(self, order):
        """Submit an order to the broker.

        Args:
            order: Order object to submit.

        Raises:
            NotImplementedError: Must be implemented by subclasses.
        """
        raise NotImplementedError

    # Cancel
    def cancel(self, order):
        """Cancel a pending order.

        Args:
            order: Order object to cancel.

        Raises:
            NotImplementedError: Must be implemented by subclasses.
        """
        raise NotImplementedError

    # Buy order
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
        **kwargs,
    ):
        """Create a buy order.

        Args:
            owner: Strategy/owner creating the order.
            data: Data feed for the order.
            size: Size of the order (positive for buy).
            price: Limit price (optional).
            plimit: Profit limit price (optional).
            exectype: Execution type (Market, Limit, Stop, etc.).
            valid: Validity period for the order.
            tradeid: Trade identifier.
            oco: One-cancels-other order reference.
            trailamount: Trailing amount for stop orders.
            trailpercent: Trailing percent for stop orders.
            **kwargs: Additional keyword arguments.

        Returns:
            Order: The created order object.

        Raises:
            NotImplementedError: Must be implemented by subclasses.
        """
        raise NotImplementedError

    # Sell order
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
        **kwargs,
    ):
        """Create a sell order.

        Args:
            owner: Strategy/owner creating the order.
            data: Data feed for the order.
            size: Size of the order (positive for sell).
            price: Limit price (optional).
            plimit: Profit limit price (optional).
            exectype: Execution type (Market, Limit, Stop, etc.).
            valid: Validity period for the order.
            tradeid: Trade identifier.
            oco: One-cancels-other order reference.
            trailamount: Trailing amount for stop orders.
            trailpercent: Trailing percent for stop orders.
            **kwargs: Additional keyword arguments.

        Returns:
            Order: The created order object.

        Raises:
            NotImplementedError: Must be implemented by subclasses.
        """
        raise NotImplementedError

    # Next bar
    def next(self):
        """Process the next bar in the backtest.

        Called by the cerebro engine for each iteration.
        Override in subclasses to perform per-bar operations.
        """


# __all__ = ['BrokerBase', 'fillers', 'filler']

_DEFAULT_COMMISSION_LOOKUP_KEYS = BrokerBase._commission_lookup_keys
