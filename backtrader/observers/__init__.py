#!/usr/bin/env python
"""Observers Module - Strategy monitoring observers.

This module provides observers for monitoring and recording strategy
execution. Observers track metrics like cash, value, drawdown, trades,
and benchmark data during backtesting.

Available Observers:
    - Benchmark: Benchmark data (price) for comparison
    - Broker: Cash and value tracking
    - BuySell: Buy/sell signal visualization
    - DrawDown: Drawdown tracking and visualization
    - LogReturns: Log returns tracking
    - TimeReturn: Returns by time period
    - Trades: Trade tracking
    - TradeLogger: Comprehensive logging (orders, trades, positions, indicators, signals)

Example:
    Adding observers to a strategy:
    >>> cerebro.addobserver(bt.observers.DrawDown)
    >>> cerebro.addobserver(bt.observers.Trades)
    >>> cerebro.addobserver(bt.observers.TradeLogger, log_dir='./logs')
"""

import importlib as _importlib
import os as _os

if _os.environ.get("BACKTRADER_LIGHT_IMPORT", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}:
    from .trade_logger import TradeLogger as TradeLogger

    _EXPORT_MODULES = {
        **dict.fromkeys(("TimeReturnAnalyzer", "Benchmark"), ".benchmark"),
        **dict.fromkeys(
            (
                "Observer",
                "cash_value",
                "fund_shares",
                "observe",
                "portfolio_value",
                "Cash",
                "Value",
                "Broker",
                "FundValue",
                "FundShares",
            ),
            ".broker",
        ),
        **dict.fromkeys(("math", "BuySell"), ".buysell"),
        **dict.fromkeys(
            ("DrawDownAnalyzer", "DrawDown", "DrawDownLength", "DrawDownOld"), ".drawdown"
        ),
        **dict.fromkeys(("LogReturns", "LogReturns2"), ".logreturns"),
        **dict.fromkeys(("TimeFrame", "TimeReturn"), ".timereturn"),
        **dict.fromkeys(("Lines", "Trades", "DataTrades"), ".trades"),
    }
    _MODULES = frozenset(
        (
            "benchmark",
            "broker",
            "buysell",
            "drawdown",
            "logreturns",
            "timereturn",
            "trade_logger",
            "trades",
        )
    )
    __all__ = sorted(set(_EXPORT_MODULES) | _MODULES | {"TradeLogger"})

    def __getattr__(name):
        if name in _MODULES:
            value = _importlib.import_module("." + name, __name__)
        elif name in _EXPORT_MODULES:
            value = getattr(_importlib.import_module(_EXPORT_MODULES[name], __name__), name)
        else:
            raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))
        globals()[name] = value
        return value

    def __dir__():
        return sorted(set(globals()) | set(__all__))

else:
    from .benchmark import *
    from .broker import *
    from .buysell import *
    from .drawdown import *
    from .logreturns import *
    from .timereturn import *
    from .trade_logger import TradeLogger as TradeLogger
    from .trades import *
