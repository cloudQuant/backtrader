"""Current public feed and store exports share their implementation types."""

import importlib
import pickle

import pytest


@pytest.mark.parametrize(
    ("name", "module"),
    [
        ("BaseBtApiFeed", "backtrader.feeds.btapifeed.base_btapi_feed"),
        ("BtApiFeed", "backtrader.feeds.btapifeed.base_btapi_feed"),
        ("ReplayBtApiFeed", "backtrader.feeds.btapifeed.replay_btapi_feed"),
        ("FeedLineBarQuality", "backtrader.feeds.btapifeed._btapi_feed_flags"),
        ("FeedTradeQualification", "backtrader.feeds.btapifeed._btapi_feed_flags"),
        ("FeedTradingCalendarState", "backtrader.feeds.btapifeed._btapi_feed_calendar"),
        ("FeedGatewayCalendarBinding", "backtrader.feeds.btapifeed._btapi_feed_calendar"),
        ("FeedGatewayCalendarRangePolicy", "backtrader.feeds.btapifeed._btapi_feed_calendar"),
        ("FeedTradingSession", "backtrader.feeds.btapifeed._btapi_feed_calendar"),
        ("FeedTradingWindowGap", "backtrader.feeds.btapifeed._btapi_feed_calendar"),
        ("FeedTradingWindows", "backtrader.feeds.btapifeed._btapi_feed_calendar"),
    ],
)
def test_feed_public_types_have_current_identity(name, module):
    feeds = importlib.import_module("backtrader.feeds")
    package = importlib.import_module("backtrader.feeds.btapifeed")
    cls = getattr(importlib.import_module(module), name)
    if name in {"BaseBtApiFeed", "BtApiFeed", "ReplayBtApiFeed"}:
        assert getattr(feeds, name) is cls
    assert getattr(package, name) is cls
    assert cls.__module__ == module
    assert cls.__qualname__ == name
    for protocol in (0, pickle.HIGHEST_PROTOCOL):
        assert pickle.loads(pickle.dumps(cls, protocol=protocol)) is cls


def test_store_public_type_and_subclasses():
    from backtrader import feeds, stores
    from backtrader.feeds.btapifeed.base_btapi_feed import BaseBtApiFeed, BtApiFeed
    from backtrader.stores.btapistore.btapistore import BtApiStore

    assert stores.BtApiStore is BtApiStore
    assert BtApiStore.__module__ == "backtrader.stores.btapistore.btapistore"
    assert pickle.loads(pickle.dumps(BtApiStore)) is BtApiStore
    for cls in (feeds.DirectBtApiFeed, feeds.GatewayBtApiFeed):
        assert issubclass(cls, BtApiFeed)
        assert issubclass(cls, BaseBtApiFeed)
        assert pickle.loads(pickle.dumps(cls)) is cls
    for cls in (stores.DirectBtApiStore, stores.GatewayBtApiStore):
        assert issubclass(cls, BtApiStore)
        assert pickle.loads(pickle.dumps(cls)) is cls
    assert not issubclass(feeds.ReplayBtApiFeed, BaseBtApiFeed)


def test_current_dataclass_instance_pickle_round_trip():
    from backtrader.feeds.btapifeed import FeedTradingCalendarState

    original = FeedTradingCalendarState()
    restored = pickle.loads(pickle.dumps(original))
    assert type(restored) is FeedTradingCalendarState
    assert restored == original


def test_new_feed_recovery_context_uses_current_class_name():
    from backtrader.brokers.btapibroker._btapi_recovery import _service_recovery_feed_context
    from backtrader.feeds.btapifeed.base_btapi_feed import BtApiFeed

    feed = object.__new__(BtApiFeed)
    feed._timeframe = 4
    feed._compression = 1
    feed._dataname = "test"
    feed._name = "test"
    feed._tz = None
    result = _service_recovery_feed_context(None, feed, "test", "TEST")
    assert result["feed_class"] == "backtrader.feeds.btapifeed.base_btapi_feed.BtApiFeed"
