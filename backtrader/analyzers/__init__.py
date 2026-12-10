#!/usr/bin/env python
"""Performance Analyzers Module.

This module provides a collection of analyzers for evaluating strategy
performance. Analyzers calculate metrics like returns, drawdowns, Sharpe
ratio, trade statistics, and more.

Available Analyzers:
    - AnnualReturn: Annual return breakdown
    - Calmar: Calmar ratio (return / max drawdown)
    - DrawDown: Drawdown analysis
    - Leverage: Leverage tracking
    - LogReturnsRolling: Rolling log returns
    - PeriodStats: Statistics by period
    - Positions: Position analysis
    - PyFolio: PyFolio integration
    - Returns: Return analysis
    - Sharpe: Sharpe ratio
    - SQN: System Quality Number
    - TimeReturn: Time-weighted returns
    - TotalValue: Total value tracking
    - TradeAnalyzer: Detailed trade statistics
    - Transactions: Transaction log
    - VWR: Variance-Weighted Return

Example:
    Adding analyzers to a strategy:
    >>> cerebro.addanalyzer(bt.analyzers.Sharpe, _name='sharpe')
    >>> cerebro.addanalyzer(bt.analyzers.DrawDown, _name='drawdown')
"""

# The modules below should/must define __all__ with the objects wishes
# or prepend an "_" (underscore) to private classes/variables

import os as _os

if _os.environ.get("BACKTRADER_LIGHT_IMPORT", "").strip().lower() in {
    "1",
    "true",
    "yes",
    "on",
}:
    def __getattr__(name: str):
        from importlib import import_module as _imp

        for sub in (
            ".annualreturn",
            ".calmar",
            ".drawdown",
            ".dynamic_positions",
            ".leverage",
            ".logreturnsrolling",
            ".periodstats",
            ".positions",
            ".pyfolio",
            ".returns",
            ".sharpe",
            ".sqn",
            ".timereturn",
            ".total_value",
            ".tradeanalyzer",
            ".transactions",
            ".vwr",
        ):
            mod = _imp(sub, __name__)
            if hasattr(mod, name):
                val = getattr(mod, name)
                globals()[name] = val
                return val
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
else:
    from .annualreturn import *
    from .calmar import *
    from .drawdown import *
    from .dynamic_positions import *
    from .leverage import *
    from .logreturnsrolling import *
    from .periodstats import *
    from .positions import *
    from .pyfolio import *
    from .returns import *
    from .sharpe import *
    from .sqn import *
    from .timereturn import *
    from .total_value import *
    from .tradeanalyzer import *
    from .transactions import *
    from .vwr import *
