"""Iteration 75 mid-frequency historical Store."""

import os

from .. import errors
from ..brokers.mixbroker import MixBroker
from ..feeds._iter75_source import MergeCursor, SourceCursor, TickBarCursor
from ..feeds.mixfeed import MixFeed
from ..store import Store

_FEED_KINDS = {"tick", "orderbook", "funding", "bar"}


class MixStore(Store):
    """Store for mixed-frequency historical event backtests."""

    BrokerCls = MixBroker
    DataCls = MixFeed

    params = ()

    def __init__(self, sources=None, bar_mode="external", bar_seconds=None, **kwargs):
        super().__init__()
        if bar_mode not in ("external", "from_ticks"):
            raise errors.ConfigError("MixStore.bar_mode must be external or from_ticks")
        self._bar_mode = bar_mode
        self._bar_seconds = int(bar_seconds) if bar_seconds is not None else None
        if bar_mode == "from_ticks" and (
            self._bar_seconds is None or self._bar_seconds <= 0
        ):
            raise errors.ConfigError("MixStore.bar_seconds must be a positive integer")
        self._sources = self._validate_sources(sources, bar_mode)
        self._feeds = {}
        self._broker = None

    @staticmethod
    def _validate_sources(sources, bar_mode):
        if not isinstance(sources, dict) or not sources:
            raise errors.ConfigError("MixStore.sources must be a non-empty mapping")
        out = {}
        for symbol, cfg in sources.items():
            if not isinstance(cfg, dict) or not cfg:
                raise errors.ConfigError("MixStore source for %s must be a mapping" % symbol)
            unknown = set(cfg) - _FEED_KINDS
            if unknown:
                raise errors.ConfigError(
                    "unsupported MixStore source keys for %s: %s" % (symbol, sorted(unknown))
                )
            if bar_mode == "external" and "bar" not in cfg:
                raise errors.ConfigError(
                    "MixStore bar_mode=external requires a bar source for %s" % symbol
                )
            if bar_mode == "from_ticks" and ("tick" not in cfg or "bar" in cfg):
                raise errors.ConfigError(
                    "MixStore bar_mode=from_ticks requires tick only for %s" % symbol
                )
            for kind, path in cfg.items():
                if not callable(path) and (not isinstance(path, str) or not os.path.isfile(path)):
                    raise errors.ConfigError(
                        "MixStore source %s/%s is not callable or a readable file"
                        % (symbol, kind)
                    )
            out[str(symbol)] = dict(cfg)
        return out

    def getdata(self, dataname=None, **kwargs):
        symbol = dataname
        if symbol is None:
            symbol = kwargs.pop("symbol", None)
        if symbol not in self._sources:
            raise errors.ConfigError("MixStore has no source for symbol %r" % symbol)
        if symbol in self._feeds:
            raise errors.ConfigError("MixStore feed already bound for %r" % symbol)

        sources = []
        order = 0
        per_symbol = self._sources[symbol]
        for kind in ("funding", "tick", "orderbook", "bar"):
            if kind not in per_symbol:
                continue
            options = {}
            if kind == "orderbook":
                options["depth"] = int(kwargs.pop("depth", 20))
            cursor = SourceCursor(
                source_id="%s:%s" % (symbol, kind),
                kind=kind,
                path=per_symbol[kind],
                symbol=symbol,
                order=order,
                options=options,
            )
            if kind == "tick" and self._bar_mode == "from_ticks":
                cursor = TickBarCursor(cursor, self._bar_seconds)
            sources.append(cursor)
            order += 1
        cursor = MergeCursor(sources)
        feed = MixFeed(store=self, symbol=symbol, cursor=cursor, **kwargs)
        self._feeds[symbol] = feed
        return feed

    def getbroker(self, *args, **kwargs):
        if self._broker is None:
            self._broker = MixBroker(*args, **kwargs)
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
