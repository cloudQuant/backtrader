"""Read-only Store, real proxy and Feed with synthetic local service leaves."""

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

pytest.importorskip("bt_api_py")

import backtrader as bt
from backtrader.errors import BtApiStoreError, LiveCompositionError
from backtrader.stores.btapistore.service_read_proxy import ServiceReadProxy, ServiceReadProxyError
from backtrader.stores.btapistore.service_readonly_store import ServiceReadOnlyStore
from backtrader.stores.btapistore.btapi_composition import _is_service_read_proxy_instance
from backtrader.stores.service_observation import (
    ServiceObservationSession,
    _KEEPALIVE,
    open_service_read_session,
)
from bt_api_base.account_protocol import (
    AccountKey,
    AccountObservation,
    AccountResourceKey,
    AccountValuation,
)
from bt_api_base.market_history_protocol import MarketBar, MarketHistoryPage
from bt_api_base.market_protocol import (
    MARKET_EVENT_OPERATION,
    MARKET_EVENT_SCHEMA,
    MARKET_EVENT_SCHEMA_VERSION,
    MarketInstrumentKey,
    MarketSubscriptionKey,
)
from bt_api_base.service_protocol import (
    WIRE_PROTOCOL_VERSION,
    WireEnvelope,
    WireHeader,
    WireIdentity,
    WireMessageKind,
    WireRole,
    WireScope,
)
from bt_api_py.service_market_bindings import ServiceFeedBinding


class FakeAccount:
    def __init__(self, resource):
        self.expected_account = AccountKey("fake", "venue", "test", "fixture")
        self.required_coverage = (resource,)
        self.require_open_orders = True
        self.closed = False
        self.error = False
        now = "2026-01-01T10:03:00Z"
        self.observation = AccountObservation(
            self.expected_account,
            "obs",
            (resource,),
            (),
            (),
            AccountValuation("USD", "100", "125", now),
            now,
            now,
            "provider_atomic",
            True,
            True,
            (),
            True,
        )

    def refresh(self):
        if self.error:
            raise RuntimeError("account unavailable")
        return SimpleNamespace(observation=self.observation)

    snapshot = refresh

    def close(self):
        self.closed = True


def bar(open_minute, close_minute, value):
    return MarketBar(
        f"2026-01-01T10:{open_minute:02}:00Z",
        f"2026-01-01T10:{close_minute:02}:00Z",
        str(value),
        str(value),
        str(value),
        str(value),
        "1",
    )


class FakeMarket:
    healthy = True
    recovery_required = False

    def __init__(self, calls):
        self.key = MarketSubscriptionKey(
            "source",
            "entitlement",
            MarketInstrumentKey("fake", "venue", "test", "spot", "X", "X"),
            "bar",
            timeframe="1m",
        )
        self.stream_scope = WireScope("synthetic")
        self.calls = calls
        self.closed = False
        self.pending = [self._event(bar(0, 1, 1), 1), self._event(bar(1, 2, 2), 2)]

    def _event(self, value, sequence):
        header = WireHeader(
            WIRE_PROTOCOL_VERSION,
            WireMessageKind.EVENT,
            f"m{sequence}",
            None,
            WireIdentity(WireRole.SERVICE, "service", "actor"),
            self.stream_scope,
            MARKET_EVENT_OPERATION,
            MARKET_EVENT_SCHEMA,
            MARKET_EVENT_SCHEMA_VERSION,
            "2026-01-01T10:03:00Z",
            stream_id=self.key.stream_id,
            stream_epoch="epoch",
            sequence=sequence,
        )
        return WireEnvelope(header, {"key": self.key.to_dict(), "data": value.to_dict()})

    def start(self):
        self.calls.append("subscribe")
        return SimpleNamespace(
            snapshot=None,
            snapshot_epoch="epoch",
            snapshot_sequence=0,
            stream_id=self.key.stream_id,
            resync_required=False,
            snapshot_kind="latest_event",
            snapshot_complete=False,
            full_baseline_available=False,
        )

    def history(self, request):
        self.calls.append("history")
        assert self.calls[:2] == ["subscribe", "history"]
        return MarketHistoryPage(request, (bar(0, 1, 1),), True, None, "2026-01-01T10:03:00Z")

    def poll(self, *, timeout_ms):
        self.calls.append("poll")
        return self.pending.pop(0) if self.pending else None

    def close(self):
        self.closed = True


def make_proxy():
    calls = []
    resource = AccountResourceKey("spot", "pool")
    account = FakeAccount(resource)
    market = FakeMarket(calls)
    binding = ServiceFeedBinding(
        market,
        resource,
        "unit",
        "1m",
        history_start_utc="2026-01-01T10:00:00Z",
        history_end_utc="2026-01-01T10:02:00Z",
    )
    proxy = ServiceReadProxy(
        account,
        {"X": binding},
        valuation_currency="USD",
        position_mode="net",
        clock=lambda: datetime(2026, 1, 1, 10, 3, tzinfo=timezone.utc),
    )
    return proxy, account, market, calls


def test_proxy_owner_detection_rejects_retired_service_prefix():
    proxy, _, _, _ = make_proxy()
    assert _is_service_read_proxy_instance(proxy)
    for module, expected in (
        ("backtrader.service.retired", False),
        ("backtrader.stores.btapistore.fake", True),
        ("bt_api_py.synthetic", True),
        ("unrelated.synthetic", False),
    ):
        fake = type("ServiceReadProxy", (), {"__module__": module})()
        assert _is_service_read_proxy_instance(fake) is expected


@pytest.mark.parametrize("preserve_raw", (False, True))
def test_direct_store_bar_projection_for_history_and_live(preserve_raw):
    proxy, _, _, _ = make_proxy()
    store = ServiceReadOnlyStore(proxy, preserve_raw_bars=preserve_raw)
    store.start()
    try:
        store.subscribe("X")
        historical = store.fetch_history("X", timeframe=bt.TimeFrame.Minutes)[0]
        assert store.poll_live("X") is None  # historical duplicate
        live = store.poll_live("X")
        for row, minute, value in ((historical, 0, 1), (live, 1, 2)):
            if preserve_raw:
                assert row["timestamp"] == f"2026-01-01T10:{minute:02}:00Z"
                assert row["close"] == str(value)
                assert "close_time_utc" in row and "datetime" not in row
            else:
                assert row["datetime"] == datetime(2026, 1, 1, 10, minute)
                assert row["close"] == float(value)
                assert type(row["close"]) is float
                assert "timestamp" not in row and "close_time_utc" not in row
    finally:
        store.stop()


def test_real_proxy_feed_backfill_before_live_deduplicates_and_cleans_up():
    proxy, account, market, calls = make_proxy()
    store = ServiceReadOnlyStore(proxy)
    feed = store.getdata(
        dataname="X", timeframe=bt.TimeFrame.Minutes, compression=1, backfill_start=True, qcheck=0
    )
    feed.setenvironment(bt.Cerebro())
    feed._start()
    try:
        assert store.is_connected and proxy.is_connected
        assert calls[:2] == ["subscribe", "history"]
        assert store.get_cash() == 100 and store.get_value() == 125
        assert feed.load() is True and feed.close[0] == 1
        assert feed.load() is None  # duplicate of history is not emitted
        assert feed.load() is True and feed.close[0] == 2
        for method in ("getbroker", "make_order", "cancel_order", "place_order", "submit_order"):
            with pytest.raises(LiveCompositionError):
                getattr(store, method)()
    finally:
        feed.stop()
        store.stop()
    assert not store.is_connected and not proxy.is_connected
    assert account.closed and market.closed


def test_history_errors_and_account_errors_do_not_fallback_to_empty_or_zero(monkeypatch):
    proxy, account, _, _ = make_proxy()
    store = ServiceReadOnlyStore(proxy)
    store.start()
    try:
        store.subscribe("X", channels=("bar",), orderbook_depth=None)
        with pytest.raises(ServiceReadProxyError, match="TIMEFRAME_UNSUPPORTED"):
            store.fetch_history("X", timeframe=bt.TimeFrame.Minutes, compression=0)
        with pytest.raises(ServiceReadProxyError, match="TIMEFRAME_MISMATCH"):
            store.fetch_history("X", timeframe=bt.TimeFrame.Minutes, compression=2)
        with pytest.raises(ServiceReadProxyError, match="HISTORY_SINCE_UNSUPPORTED"):
            store.fetch_history(
                "X", timeframe=bt.TimeFrame.Minutes, compression=1, since=datetime(2026, 1, 1)
            )
        with pytest.raises(ServiceReadProxyError, match="HISTORY_LIMIT_INVALID"):
            store.fetch_history("X", timeframe=bt.TimeFrame.Minutes, limit=0)
        monkeypatch.setattr(proxy, "fetch_bars", lambda *args, **kwargs: ())
        with pytest.raises(BtApiStoreError, match="history is incomplete"):
            store.fetch_history("X", timeframe=bt.TimeFrame.Minutes)
        account.error = True
        with pytest.raises(RuntimeError, match="account unavailable"):
            store.get_cash()
        with pytest.raises(RuntimeError, match="account unavailable"):
            store.get_value()
    finally:
        store.stop()


def test_session_store_shutdown_closes_real_proxy_once():
    proxy, account, market, _ = make_proxy()
    store = ServiceReadOnlyStore(proxy)
    store.start()

    class Clients:
        runtime = account_client = metadata = None
        market_clients = {}
        account_view = None

        def assert_owner(self):
            pass

        def close(self, **kwargs):
            assert kwargs == {
                "close_facades": False,
                "facades_confirmed": True,
                "facade_errors": (),
            }
            return {"status": "PASS"}

    session = ServiceObservationSession(
        Clients(), proxy=proxy, store=store, bindings={}, timeout_seconds=1
    )
    assert session.close() == {"status": "PASS"}
    assert account.closed and market.closed and not store.is_connected
    assert session.close() == {"status": "PASS"}


def test_uncertain_proxy_close_retains_the_exact_resources(monkeypatch):
    from bt_api_py.service_observation_assembly import ServiceObservationError

    proxy, account, _, _ = make_proxy()
    store = ServiceReadOnlyStore(proxy)
    store.start()

    def fail_close():
        raise RuntimeError("synthetic close failure")

    monkeypatch.setattr(account, "close", fail_close)

    class Clients:
        runtime = account_client = metadata = None
        market_clients = {}
        account_view = None
        close_report = {"status": "UNCONFIRMED"}

        def assert_owner(self):
            pass

        def close(self, **kwargs):
            assert kwargs["facades_confirmed"] is False
            raise ServiceObservationError("SERVICE_CLEANUP_UNCONFIRMED")

    clients = Clients()
    session = ServiceObservationSession(
        clients, proxy=proxy, store=store, bindings={}, timeout_seconds=1
    )
    with pytest.raises(ServiceObservationError, match="SERVICE_CLEANUP_UNCONFIRMED"):
        session.close()
    assert any(row[0] is clients and row[1] is proxy and row[2] is store for row in _KEEPALIVE)


@pytest.mark.parametrize("connect_fails", (False, True))
def test_open_session_store_connects_and_failure_cleans_up(monkeypatch, connect_fails):
    from bt_api_py.service_observation_assembly import ServiceObservationError
    import bt_api_py.service_observation_clients as sdk

    _, account, market, _ = make_proxy()
    account.error = connect_fails
    resource = account.required_coverage[0]
    instrument = SimpleNamespace(
        subscription_id="X",
        qty_unit="unit",
        quantity_multiplier="1",
        resource=resource,
        market_key=market.key,
    )

    class Clients:
        runtime = metadata = None
        account_client = account
        market_clients = {"X": market}
        resources = {"X": resource}
        market_keys = {"X": market.key}
        account_view = None
        close_report = {"status": "UNCONFIRMED"}

        def assert_owner(self):
            pass

        def close(self, **kwargs):
            assert kwargs["facades_confirmed"] is True
            return {"status": "PASS"}

    clients = Clients()
    monkeypatch.setattr(sdk, "open_service_observation_clients", lambda *a, **kw: clients)
    config = {
        "account": {
            "mount": "account",
            "account_ref": "fixture",
            "key": {},
            "required_coverage": (),
            "valuation_currency": "USD",
            "position_mode": "net",
        }
    }
    if connect_fails:
        with pytest.raises(ServiceObservationError, match="SERVICE_READ_PROXY_CONFIG_INVALID"):
            open_service_read_session(config, instruments=[instrument])
    else:
        session = open_service_read_session(config, instruments=[instrument])
        assert session.store.is_connected and session.proxy.is_connected
        assert session.close() == {"status": "PASS"}
        assert not session.store.is_connected
    assert account.closed and market.closed
