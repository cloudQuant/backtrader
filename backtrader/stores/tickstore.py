"""Iteration 75 high-frequency historical Store.

``TickStore`` assembles tick and orderbook sources per symbol and hands each
symbol a ``TickFeed``.  Sources are configured at construction and opened only
when a run starts, so repeated runs receive fresh cursors.
"""

import os

from .. import errors
from ..brokers.tickbroker import TickBroker
from ..feeds._iter75_source import MergeCursor, SourceCursor
from ..feeds.tickfeed import TickFeed
from ..store import Store

_FEED_KINDS = {"tick", "orderbook", "funding"}


class TickStore(Store):
    """Store for tick/orderbook historical event backtests."""

    BrokerCls = TickBroker
    DataCls = TickFeed

    params = ()

    def __init__(self, sources=None, **kwargs):
        super().__init__()
        self._sources = self._validate_sources(sources)
        self._feeds = {}
        self._broker = None

    @staticmethod
    def _validate_sources(sources):
        if not isinstance(sources, dict) or not sources:
            raise errors.ConfigError("TickStore.sources must be a non-empty mapping")
        out = {}
        for symbol, cfg in sources.items():
            if not isinstance(cfg, dict) or not cfg:
                raise errors.ConfigError("TickStore source for %s must be a mapping" % symbol)
            unknown = set(cfg) - _FEED_KINDS
            if unknown:
                raise errors.ConfigError(
                    "unsupported TickStore source keys for %s: %s" % (symbol, sorted(unknown))
                )
            for kind, path in cfg.items():
                if not callable(path) and (not isinstance(path, str) or not os.path.isfile(path)):
                    raise errors.ConfigError(
                        "TickStore source %s/%s is not callable or a readable file"
                        % (symbol, kind)
                    )
            out[str(symbol)] = dict(cfg)
        return out

    def getdata(self, dataname=None, **kwargs):
        symbol = dataname
        if symbol is None:
            symbol = kwargs.pop("symbol", None)
        if symbol not in self._sources:
            raise errors.ConfigError("TickStore has no source for symbol %r" % symbol)
        if symbol in self._feeds:
            raise errors.ConfigError("TickStore feed already bound for %r" % symbol)

        sources = []
        order = 0
        per_symbol = self._sources[symbol]
        for kind in ("funding", "tick", "orderbook"):
            if kind not in per_symbol:
                continue
            value = per_symbol[kind]
            sources.append(
                SourceCursor(
                    source_id="%s:%s" % (symbol, kind),
                    kind=kind,
                    path=value,
                    symbol=symbol,
                    order=order,
                    options={"depth": int(kwargs.pop("depth", 20))} if kind == "orderbook" else {},
                )
            )
            order += 1
        cursor = MergeCursor(sources)
        feed = TickFeed(store=self, symbol=symbol, cursor=cursor, **kwargs)
        self._feeds[symbol] = feed
        return feed

    def getbroker(self, *args, **kwargs):
        if self._broker is None:
            self._broker = TickBroker(*args, **kwargs)
            self._broker._store = self
        return self._broker

    def start(self, data=None, broker=None):
        super().start(data=data, broker=broker)

    def stop(self):
        for feed in self._feeds.values():
            cursor = getattr(feed, "_iter75_cursor", None)
            if cursor is not None:
                cursor.close()
        super().stop()
