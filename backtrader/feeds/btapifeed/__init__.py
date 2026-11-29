"""BtApi live-feed package (iteration 77 G3a/I77-20).

The whole ``BtApiFeed`` stack lives here: the mode-neutral implementation in
``base_btapi_feed.py`` (an internal intermediate; production code uses the
concrete ``DirectBtApiFeed`` / ``GatewayBtApiFeed`` subclasses), the
supporting flag/calendar/time modules, market adapters, ports and the bar
barrier contract.  Ordinary backtest feeds stay outside this package.

Package initialization stays light: importing :mod:`backtrader.feeds.btapifeed`
alone must not load the feed stack (PEP 562 lazy exports, mirroring
``backtrader.feeds``).  Names resolve on explicit attribute access.
"""

from __future__ import annotations

import importlib as _importlib

_EXPORT_MODULES = {
    "BaseBtApiFeed": ".base_btapi_feed",
    "BtApiFeed": ".base_btapi_feed",
    "DirectBtApiFeed": "..direct_btapi_feed",
    "GatewayBtApiFeed": "..gateway_btapi_feed",
    "ReplayBtApiFeed": ".replay_btapi_feed",
    "FeedGatewayCalendarBinding": ".base_btapi_feed",
    "FeedGatewayCalendarRangePolicy": ".base_btapi_feed",
    "FeedLineBarQuality": ".base_btapi_feed",
    "FeedTradeQualification": ".base_btapi_feed",
    "FeedTradingCalendarState": ".base_btapi_feed",
    "FeedTradingSession": ".base_btapi_feed",
    "FeedTradingWindowGap": ".base_btapi_feed",
    "FeedTradingWindows": ".base_btapi_feed",
}
_EXPORTS = frozenset(_EXPORT_MODULES)


def __getattr__(name):
    if name in _EXPORT_MODULES:
        module = _importlib.import_module(_EXPORT_MODULES[name], __name__)
        value = getattr(module, name)
        globals()[name] = value
        return value
    raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))


def __dir__():
    return sorted(set(globals()) | _EXPORTS)


__all__ = sorted(_EXPORTS)
