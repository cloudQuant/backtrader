"""Broker run projections preserve UNKNOWN and never require live services."""

import threading
from types import SimpleNamespace

import pytest

from backtrader.brokers.btapibroker import (
    direct_run_facts,
    gateway_run_facts,
    get_run_data_state,
    get_run_facts,
    get_run_stop_parameters,
)


def _direct():
    return SimpleNamespace(
        _direct_lock=threading.Lock(),
        _direct_active=lambda: True,
        direct_writes_blocked=lambda: {"a": "venue_wait", "b": "api_key_exposed"},
        orders={1: SimpleNamespace(alive=lambda: True)},
        _direct_meta={1: {"unknown": True}},
        _direct_fill_gaps={"gap": {"state": "unknown"}},
        _direct_settlement={"status": "manual_required"},
    )


def test_direct_observation_is_read_only_and_lock_contention_is_unknown():
    broker = _direct()
    facts = get_run_facts(broker)
    assert dict(facts) == {
        "write_block_reasons": ("unclassified", "venue_wait"),
        "unknown_unresolved_count": 3,
        "active_order_count": 1,
        "last_error_code": None,
    }
    with pytest.raises(TypeError):
        facts["active_order_count"] = 0
    broker._direct_lock.acquire()
    try:
        assert all(value is None for value in direct_run_facts(broker).values())
    finally:
        broker._direct_lock.release()
    del broker._direct_meta
    assert all(value is None for value in get_run_facts(broker).values())


def test_gateway_observation_preserves_counts_and_missing_state_is_unknown():
    store = SimpleNamespace(
        _gateway_mode=True,
        _gateway_start_attempted=True,
        _gateway_closed=False,
        is_connected=True,
        gateway_strategy_config=None,
        gateway_api=None,
    )
    order = SimpleNamespace(alive=lambda: True, info={"execution_unknown": True})
    broker = SimpleNamespace(
        store=store,
        orders={1: order},
        _direct_active=lambda: False,
        _gateway_stream_binding=SimpleNamespace(state="ACTIVE", reserve_unknown={"one": True}),
    )
    facts = gateway_run_facts(broker)
    assert facts["write_block_reasons"] == ()
    assert facts["active_order_count"] == 1
    assert facts["unknown_unresolved_count"] == 2
    assert get_run_facts(broker) == facts
    broker.orders = None
    assert all(value is None for value in get_run_facts(broker).values())
    store._gateway_start_attempted = False
    assert all(value is None for value in gateway_run_facts(broker).values())


def test_budget_parameters_are_pure_and_invalid_values_are_unknown():
    params = SimpleNamespace(
        stop_cancel_timeout=3.0,
        direct_stop_write_timeout=float("nan"),
        direct_startup_facts_attempts=2,
        direct_facts_timeout=True,
        direct_startup_facts_retry_delay=0.5,
    )
    result = get_run_stop_parameters(SimpleNamespace(p=params))
    assert dict(result) == {
        "stop_cancel_timeout": 3.0,
        "direct_stop_write_timeout": None,
        "startup_facts_attempts": 2,
        "direct_facts_timeout": None,
        "startup_facts_retry_delay": 0.5,
    }
    with pytest.raises(TypeError):
        result["startup_facts_attempts"] = 0


def test_feed_projection_and_explicit_overrides():
    live = SimpleNamespace(trade_qualification=lambda: SimpleNamespace(ok=True))
    warmup = SimpleNamespace(trade_qualification=lambda: SimpleNamespace(ok=False))
    unknown = SimpleNamespace(trade_qualification=lambda: (_ for _ in ()).throw(RuntimeError()))
    assert get_run_data_state([live, warmup, unknown], {1: "STOPPED", 4: "WARMUP"}) == [
        {"index": 0, "state": "LIVE"},
        {"index": 1, "state": "STOPPED"},
        {"index": 2, "state": "UNKNOWN"},
        {"index": 4, "state": "WARMUP"},
    ]
