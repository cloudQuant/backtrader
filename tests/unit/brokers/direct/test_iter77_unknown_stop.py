"""UNIT/FAKE: stop summaries preserve unresolved restart evidence."""

import pytest

pytest.importorskip("bt_api_py", reason="direct mode needs the bt_api_py SDK DTOs")

import backtrader as bt

from ._fakes import SYMBOL, YESTERDAY


def test_clean_stop_remains_clean_and_idempotent(env):
    broker = env.start(first_init=True)
    summary = broker.stop()
    assert summary["status"] == "STOPPED"
    assert summary["unresolved_working_orders"] == 0
    assert "unresolved_recovery_markers" not in summary
    assert broker.stop() == summary


def test_unverified_dispatch_survives_repeated_restart_and_stop(env):
    first = env.start(first_init=True)
    env.api.outcomes.append({"sent": None, "error_code": "outcome_unknown"})
    first.buy(env.strategy, env.feed, 1, price=3500.0, exectype=bt.Order.Limit, offset="open")
    marker_id = env.api.place_calls[-1].marker_id
    assert first.stop()["status"] == "STOPPED_WITH_WORKING_ORDERS"
    original = env.api.direct_account_facts

    def without_all_orders(exchange_name, **sections):
        sections.pop("all_orders", None)
        return original(exchange_name, **sections)

    env.api.direct_account_facts = without_all_orders
    for _ in range(2):
        broker = env.start()
        assert marker_id in broker.get_direct_reconcile_report()["unknown_markers"]
        assert broker.direct_writes_blocked()[SYMBOL] == "pending_unverified"
        marker = env.state().pending.get(marker_id)
        assert marker["status"] == "DISPATCHED"
        assert marker["facts"]["send_outcome"] == "unknown"
        summary = broker.stop()
        assert summary["status"] == "UNKNOWN"
        assert summary["unresolved_recovery_markers"] == 1
        assert summary["unresolved_working_orders"] == 0
        assert broker.stop() == summary
        assert len(env.api.place_calls) == 1

    # A later complete same-day order query resolves the marker; the previous
    # unknown report must not turn that clean stop into a false UNKNOWN.
    env.api.direct_account_facts = original
    broker = env.start()
    assert env.state().pending.get(marker_id)["status"] == "TERMINAL"
    assert broker.stop()["status"] == "STOPPED"
    assert len(env.api.place_calls) == 1


def test_older_day_unknown_marker_is_reported_on_stop(env):
    env.init_flat()
    marker_id, _ = env.seed_marker("000000000071", trading_day=YESTERDAY)
    broker = env.start()
    assert env.state().pending.get(marker_id)["status"] == "UNKNOWN"
    assert broker.direct_writes_blocked()[SYMBOL] == "pending_unknown"
    summary = broker.stop()
    assert summary["status"] == "UNKNOWN"
    assert summary["unresolved_recovery_markers"] == 1
    assert summary["unresolved_working_orders"] == 0
    assert broker.stop() == summary
    assert env.state().pending.get(marker_id)["status"] == "UNKNOWN"
    assert not env.api.place_calls


def test_resolved_marker_is_not_counted_from_historical_report(env):
    env.init_flat()
    marker_id, _ = env.seed_marker("000000000072", trading_day=YESTERDAY)
    broker = env.start()
    assert marker_id in broker.get_direct_reconcile_report()["unknown_markers"]
    env.state().pending.resolve_manually(
        marker_id, operator="test", conclusion="terminal_not_sent", evidence="test-evidence"
    )
    summary = broker.stop()
    assert summary["status"] == "STOPPED"
    assert "unresolved_recovery_markers" not in summary
