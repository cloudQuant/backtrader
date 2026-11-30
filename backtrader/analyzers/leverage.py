#!/usr/bin/env python
"""Leverage Analyzer Module - Gross leverage calculation.

This module provides the GrossLeverage analyzer for calculating the
gross leverage (ratio of used capital to portfolio value).

Classes:
    GrossLeverage: Analyzer that calculates gross leverage.

Example:
    >>> cerebro = bt.Cerebro()
    >>> cerebro.addanalyzer(bt.analyzers.GrossLeverage, _name='lev')
    >>> results = cerebro.run()
    >>> print(results[0].analyzers.lev.get_analysis())
"""

import math

from ..analyzer import Analyzer
from ..brokers.bbroker import BackBroker
from ..comminfo import ComminfoFuturesInverse
from ..mathsupport import is_finite_real
from ._strategy_scope import (
    clear_result_gap,
    notified_cash,
    notified_value,
    position_value,
    record_result_gap,
    scoped_missing_input,
)


# Ratio of used capital
class GrossLeverage(Analyzer):
    """Absolute marked notional of all positions divided by portfolio NAV.

    Long and short exposures do not cancel. Linear futures use the commission
    contract multiplier. The built-in BackBroker's inverse model uses fixed
    quote-currency face and quote-equivalent cash and PnL. Other brokers with
    inverse contracts lack that currency contract and report NaN. Explicit
    quote-currency metadata must match an explicit account currency; no FX is
    inferred. A bound strategy account book without position
    valuation produces an unavailable (NaN) observation rather than account
    positions. Zero or unavailable NAV also produces NaN.

    Params:

      - ``fund`` (default: ``None``)

        If None, the actual mode of the broker (fundmode - True/False) will
        be autodetected to decide if the returns are based on the total net
        asset value or on the fund value. See ``set_fundmode`` in the broker
        documentation

        Set it to ``True`` or ``False`` for a specific behavior

    Methods:

      - Get_analysis

        Returns a dictionary with returns as values and the datetime points for
        each return as keys
    """

    # Parameters
    params = (("fund", None),)

    # Start
    def __init__(self, *args, **kwargs):
        """Initialize the GrossLeverage analyzer.

        Args:
            *args: Positional arguments.
            **kwargs: Keyword arguments for analyzer parameters.
        """
        # CRITICAL FIX: Call super().__init__() first to initialize self.p
        super().__init__(*args, **kwargs)
        self._value = None
        self._cash = None
        self._fundmode = None

    def start(self):
        """Initialize the analyzer at the start of the backtest.

        Sets the fund mode based on parameters or broker settings.
        """
        if self.p.fund is None:
            self._fundmode = self.strategy.broker.fundmode
        else:
            self._fundmode = self.p.fund

    # Fund notification
    def notify_fund(self, cash, value, fundvalue, shares):
        """Update cash and value from fund notification.

        Args:
            cash: Current cash amount.
            value: Current portfolio value.
            fundvalue: Current fund value.
            shares: Number of fund shares.
        """
        scoped_cash = notified_cash(self.strategy, cash, consumer=self)
        # Exposure is currency notional, so the denominator must be total NAV
        # in the same units, not the fund share price.
        scoped_value = notified_value(self.strategy, value, fundvalue, consumer=self)
        self._cash = scoped_cash
        self._value = scoped_value

    # Run once per bar, get ratio of used capital
    def next(self):
        """Calculate and record the gross leverage for the current bar.

        Long and short marked notionals are summed without netting.
        """
        # Updates the leverage for "dtkey" (see base class) for each cycle
        # 0.0 if 100% in cash, 1.0 if no short selling and fully invested
        strategy = getattr(self, "strategy", None)
        dt = None
        if strategy is not None:
            try:
                dt = strategy.datetime.datetime()
            except IndexError:
                dt = None
        if dt is None:
            return
        if scoped_missing_input(strategy, self._value, self._cash):
            record_result_gap(self)
            self.rets[dt] = float("nan")
            return
        clear_result_gap(self)
        lev = float("nan")
        try:
            if is_finite_real(self._value) and self._value > 0:
                broker = strategy.broker
                exposures = []
                account_currency = vars(broker).get("account_currency")
                for data in self.datas:
                    if vars(strategy).get("account_book") is not None:
                        # This raises for a nonzero book position until a
                        # strategy-scoped valuation contract is available.
                        exposures.append(abs(position_value(strategy, data)))
                        continue
                    dual = getattr(broker, "_is_dual_side_mode", lambda: False)()
                    positions = (
                        [broker.getposition(data, side=side) for side in ("long", "short")]
                        if dual
                        else [broker.getposition(data)]
                    )
                    size = sum(abs(position.size) for position in positions)
                    if size:
                        price = data.close[0]
                        comminfo = broker.getcommissioninfo(data)
                        mult = comminfo.p.mult
                        if not (
                            is_finite_real(price)
                            and price > 0
                            and is_finite_real(mult)
                            and mult > 0
                        ):
                            raise ValueError("position notional unavailable")
                        data_fields = vars(data)
                        quote_currency = data_fields.get("quote_currency") or data_fields.get(
                            "_quote_currency"
                        )
                        if quote_currency is not None and (
                            account_currency is None or quote_currency != account_currency
                        ):
                            raise ValueError("position and account currency are not proven equal")
                        if (
                            isinstance(comminfo, ComminfoFuturesInverse)
                            and type(broker) is not BackBroker
                        ):
                            raise ValueError("inverse settlement currency is unavailable")
                        # Inverse contracts have a fixed quote-currency face
                        # value per contract in BackBroker's quote ledger.
                        notional = (
                            mult if isinstance(comminfo, ComminfoFuturesInverse) else price * mult
                        )
                        exposures.append(size * abs(notional))
                lev = math.fsum(exposures) / self._value
        except Exception:
            # A missing mark or unsupported book is not evidence of no risk.
            record_result_gap(self)
        if not math.isfinite(lev):
            record_result_gap(self)

        self.rets[dt] = lev
