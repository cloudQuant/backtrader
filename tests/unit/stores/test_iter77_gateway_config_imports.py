"""Exercise relocated Gateway lifecycle imports with local state and a fake API."""

import os
import threading
from types import SimpleNamespace

import pytest
from bt_api_base.gateway_direct_protocol import GatewayCommandBinding

from backtrader.feeds import DirectBtApiFeed, GatewayBtApiFeed
from backtrader.brokers.btapi_state.gateway_pending import GatewayPendingHost
from backtrader.brokers.btapi_state.state_dir import StrategyStateDir
from backtrader.errors import BtApiStoreError
from backtrader.stores import GatewayBtApiStore
from backtrader.stores.btapistore import gateway_config


def _store_with_local_state(tmp_path):
    state = StrategyStateDir.initialize(tmp_path, mode="gateway")
    binding = GatewayCommandBinding("journal-1", "account-1", "strategy-1", "principal-1")
    args = (state.strategy_dir, state.strategy_uuid, binding)
    GatewayPendingHost.upgrade_for_gateway(*args)
    GatewayPendingHost.upgrade_for_cancellation(*args)
    GatewayPendingHost.upgrade_for_execution(*args, consumer_ref="gexec:" + "a" * 64)
    host = GatewayPendingHost.upgrade_for_order_state(
        *args, max_order_snapshot_bytes=1024 * 1024, lock_timeout=5.0
    )
    store = object.__new__(GatewayBtApiStore)
    fields = dict(
        _gateway_pid=os.getpid(), _gateway_closed=False, _broker=None, _data_feeds=[],
        _started=False, _gateway_start_attempted=False, _gateway_run_lock=None,
        _gateway_owns_run_lock=False, _gateway_state=state, _gateway_host=host,
        _gateway_strategy_config=SimpleNamespace(execution_selection=object()),
        _command_shutdown_timeout=1.0, _gateway_mode=True, _sdk_mode=False,
        _service_read_only=False, _stream_generation=0, _calendar_status_lock=threading.RLock(),
        _calendar_status_generation=0, _calendar_status_transitions=0,
        _calendar_status_stopping=False,
    )
    for name, value in fields.items():
        setattr(store, name, value)
    return store


def _feed(cls):
    feed = object.__new__(cls)
    feed._env = None
    feed._gateway_market_enabled_for_store = lambda store: True
    return feed


def test_start_gateway_store_uses_local_feed_and_state(tmp_path, monkeypatch):
    store = _store_with_local_state(tmp_path)
    feed = _feed(GatewayBtApiFeed)
    api = SimpleNamespace(start=lambda **kwargs: SimpleNamespace(
        state="running", healthy=True, thread_alive=True
    ))
    monkeypatch.setattr(gateway_config, "_create_gateway_api", lambda owner: api)
    try:
        store.start(data=feed)
        assert store._started is True
        assert store._connected is True
        assert store._api is api
        assert store._data_feeds == [feed]
    finally:
        if store._gateway_run_lock is not None:
            store._gateway_run_lock.release()


def test_start_gateway_store_rejects_direct_feed(tmp_path):
    store = _store_with_local_state(tmp_path)
    with pytest.raises(BtApiStoreError, match="GATEWAY_MARKET_FEED_UNAVAILABLE"):
        store.start(data=_feed(DirectBtApiFeed))
    assert store._gateway_run_lock is None
