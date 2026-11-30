"""BT StrategyNotificationJournal recovery, local SQLite and fake ledger only."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from decimal import Decimal
from types import SimpleNamespace

import pytest

from backtrader.brokers.direct_btapi_broker import DirectBtApiBroker
from backtrader.brokers.gateway_btapi_broker import GatewayBtApiBroker
from backtrader.brokers.btapibroker.strategy_notification_journal import JournalIndexUpdate, NotificationOutboxError, NotificationScope, StrategyNotificationJournal

SCOPE = NotificationScope("account", "direct", "strategy", "deployment", "generation")


def encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def order_record():
    return {
        "v": 2,
        "identity": "order-1",
        "ref": 1,
        "status": 4,
        "status_name": "Completed",
        "side": "buy",
        "size": 1.0,
        "price": 100.0,
        "exectype": 0,
        "data_name": "fake",
        "executed": {"size": 1.0, "price": 100.0, "value": 100.0, "comm": 1.0},
        "fee_corrections": 0,
        "strategy_ledger_intent_id": "intent-1",
        "client_order_id": "client-1",
        "external_order_id": "provider-1",
    }


def index_update(fee="1"):
    order = {"v": 1, "order": order_record(), "fee_totals": {"USD": fee}}
    fill = {"fee": fee, "currency": "USD", "quantity": "1", "price": "100"}
    trade = {"v": 2, "commission": float(fee), "pnl": 10.0, "pnlcomm": 10.0 - float(fee)}
    return JournalIndexUpdate(
        orders=(("order-1", encode(order)),),
        fills=(("fill-1", "order-1", encode(fill)),),
        links=(("order-1", "trade-1"),),
        trades=(("trade-1", encode(trade)),),
    )


def test_append_many_index_failure_rolls_back_entire_transaction(tmp_path):
    path = tmp_path / "journal.sqlite"
    journal = StrategyNotificationJournal(path, SCOPE)
    journal.append("before", "order", b'{"v":1}', index=index_update())
    before_order = journal.indexed_order("order-1")
    before_fill = journal.indexed_fill("fill-1")
    before_stats = journal.stats()
    # SQLite authorizer refuses the fill insert, after both notifications,
    # metadata and order index have already been executed in the transaction.
    hits = []

    def deny_fill(action, table, _field, _db, _trigger):
        if action == sqlite3.SQLITE_INSERT and table == "journal_fill":
            hits.append(table)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    journal._db.set_authorizer(deny_fill)
    with pytest.raises(NotificationOutboxError, match="STORE_UNAVAILABLE"):
        journal.append_many(
            (("fee-2", "fee_correction", b'{"fee":2}'), ("order-2", "order", b'{"fee":2}')),
            index=index_update("2"),
        )
    journal._db.set_authorizer(None)
    assert hits == ["journal_fill"]
    assert journal.stats() == before_stats
    assert [entry.event_id for entry in journal.pending()] == ["before"]
    assert journal.indexed_order("order-1") == before_order
    assert journal.indexed_fill("fill-1") == before_fill
    journal.close()
    journal = StrategyNotificationJournal(path, SCOPE)
    assert journal.stats() == before_stats
    assert journal.indexed_order("order-1") == before_order
    assert journal.indexed_fill("fill-1") == before_fill
    result = journal.append_many(
        (("fee-2", "fee_correction", b'{"fee":2}'), ("order-2", "order", b'{"fee":2}')),
        index=index_update("2"),
    )
    assert all(created for _, created in result)
    journal.close()
    journal = StrategyNotificationJournal(path, SCOPE)
    assert json.loads(journal.indexed_fill("fill-1")[1])["fee"] == "2"
    assert json.loads(journal.indexed_order("order-1")[0])["fee_totals"] == {"USD": "2"}
    assert not any(
        created
        for _, created in journal.append_many(
            (("fee-2", "fee_correction", b'{"fee":2}'), ("order-2", "order", b'{"fee":2}')),
            index=index_update("2"),
        )
    )
    journal.close()


def test_unknown_journal_schema_refused_without_overwrite(tmp_path):
    path = tmp_path / "journal.sqlite"
    journal = StrategyNotificationJournal(path, SCOPE)
    journal.append("o-1", "order", b'{"v":1}', index=index_update())
    journal.close()
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version=999")
    before = path.read_bytes()
    with pytest.raises(NotificationOutboxError, match="STORE_SCHEMA_INVALID"):
        StrategyNotificationJournal(path, SCOPE)
    assert path.read_bytes() == before
    with sqlite3.connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (999,)
        assert db.execute("SELECT event_id FROM journal_notification").fetchall() == [("o-1",)]


class Strategy:
    p = SimpleNamespace(strategy_ref="strategy", account_ref="account")

    def __init__(self):
        self.orders, self.fees = [], []

    def notify_order(self, order):
        self.orders.append(order.notification_id)

    def notify_trade(self, trade):
        pass

    def notify_fee_correction(self, order, trade, delta, currency):
        self.fees.append((order.notification_id, delta, currency))

    def _addnotification(self, order, *args, **kwargs):
        pass


class FakeLedger:
    account_ref = "account"

    def __init__(self, fee):
        self.fee = Decimal(fee)
        self.applied = []

    def read_events(self, strategy_ref, limit):
        assert strategy_ref == "strategy" and limit == 1
        return SimpleNamespace(generation="generation")

    def execution_totals(self, intent_id):
        assert intent_id == "intent-1"
        return Decimal("1"), {"USD": self.fee}

    def apply_execution(self, intent_id, *, cumulative_quantity, fee, fee_currency):
        assert intent_id == "intent-1" and cumulative_quantity == 1 and fee_currency == "USD"
        self.fee = fee
        self.applied.append(fee)


def direct_broker(ledger):
    broker = DirectBtApiBroker()
    broker._direct_strategy_ledger = ledger
    broker._bound_strategy_ref = lambda strategy: "strategy"
    return broker


@pytest.mark.parametrize("ledger_at_crash,expected_apply", [("1", [Decimal("3")]), ("3", [])])
def test_bind_recovers_ledger_fee_intent_then_late_fill_is_idempotent(
    tmp_path, ledger_at_crash, expected_apply
):
    ledger = FakeLedger("1")
    broker, strategy = direct_broker(ledger), Strategy()
    assert (
        broker.bind_strategy_notification_recovery(strategy, tmp_path, deployment_ref="deployment")
        == 0
    )
    recovery = broker._strategy_notification_recovery[id(strategy)]
    recovery.journal.append("old-order", "order", encode(order_record()), index=index_update())
    recovery.journal.acknowledge("old-order")
    assert recovery.write_ledger_fee_intent("order-1", {"USD": Decimal("3")})
    broker.close_strategy_notification_recovery()
    ledger.fee = Decimal(ledger_at_crash)  # fake crash point before/after ledger write
    broker, strategy = direct_broker(ledger), Strategy()
    assert (
        broker.bind_strategy_notification_recovery(strategy, tmp_path, deployment_ref="deployment")
        == 0
    )
    recovery = broker._strategy_notification_recovery[id(strategy)]
    assert ledger.applied == expected_apply and ledger.fee == Decimal("3")
    assert len(broker.notifs) == 1
    strategy._addnotification(broker.notifs.popleft())
    assert len(strategy.fees) == 1 and strategy.fees[0][1:] == (2.0, "USD")
    assert len(strategy.orders) == 1 and not recovery.journal.pending()
    state = json.loads(recovery.journal.indexed_order("order-1")[0])
    assert state["fee_totals"] == {"USD": "3"}
    assert state["unattributed_fees"] == {"USD": "2"}
    _, trade_key, trade = recovery.journal.indexed_order("order-1")
    assert trade_key == "trade-1"
    assert json.loads(trade)["commission"] == 3.0
    assert json.loads(trade)["pnlcomm"] == 7.0
    order_key, fill = recovery.durable_fill("fill-1")
    delivery = recovery.book_durable_correction(
        "fill-1", order_key, fill, Decimal("3"), "USD", ledger
    )
    assert delivery.entries == () and not recovery.journal.pending()
    assert recovery.durable_fill("fill-1")[1]["fee"] == "3"
    assert ledger.applied == expected_apply
    broker.close_strategy_notification_recovery()
    broker2, strategy2 = direct_broker(ledger), Strategy()
    assert (
        broker2.bind_strategy_notification_recovery(
            strategy2, tmp_path, deployment_ref="deployment"
        )
        == 0
    )
    assert not broker2.notifs and not strategy2.fees
    broker2.close_strategy_notification_recovery()


def test_ledger_fee_divergence_fences_without_inventing_correction(tmp_path):
    ledger = FakeLedger("1")
    broker, strategy = direct_broker(ledger), Strategy()
    broker.bind_strategy_notification_recovery(strategy, tmp_path, deployment_ref="deployment")
    recovery = broker._strategy_notification_recovery[id(strategy)]
    recovery.journal.update_index(index_update())
    recovery.write_ledger_fee_intent("order-1", {"USD": Decimal("3")})
    broker.close_strategy_notification_recovery()
    ledger.fee = Decimal("4")
    broker, strategy = direct_broker(ledger), Strategy()
    broker.bind_strategy_notification_recovery(strategy, tmp_path, deployment_ref="deployment")
    recovery = broker._strategy_notification_recovery[id(strategy)]
    assert broker.__dict__["_durable_fee_correction_fence"] == "ledger_fee_diverged"
    assert broker._trading_enabled is False
    assert not recovery.journal.pending() and not broker.notifs and not ledger.applied
    assert json.loads(recovery.journal.indexed_order("order-1")[0])["fee_totals"] == {"USD": "1"}
    broker.close_strategy_notification_recovery()


@pytest.mark.parametrize(
    "broker_class", [DirectBtApiBroker, GatewayBtApiBroker], ids=["direct", "gateway"]
)
def test_broker_bind_unknown_schema_refuses_without_rebuild(tmp_path, broker_class):
    from backtrader.brokers.btapibroker._btapi_strategy_events import (
        StrategyNotificationRecoveryError,
    )

    broker, strategy = broker_class(), Strategy()
    broker.bind_strategy_notification_recovery(
        strategy, tmp_path, deployment_ref="deployment", generation="generation"
    )
    path = next(tmp_path.glob("*.notifications.sqlite3"))
    broker.close_strategy_notification_recovery()
    with sqlite3.connect(path) as db:
        db.execute("PRAGMA user_version=999")
    original = path.read_bytes()
    broker, strategy = broker_class(), Strategy()
    with pytest.raises(StrategyNotificationRecoveryError, match="STORE_SCHEMA_INVALID"):
        broker.bind_strategy_notification_recovery(
            strategy, tmp_path, deployment_ref="deployment", generation="generation"
        )
    assert broker.strategy_notification_recovery_state(strategy) == "FAILED"
    assert path.read_bytes() == original


@pytest.mark.parametrize("broker_mode", ["direct", "gateway"])
def test_real_broker_redelivers_after_crash_before_ack_not_after_ack_without_execution(
    tmp_path, broker_mode
):
    """Common journal binding only; no Gateway stream or full execution path."""
    script = tmp_path / "journal_child.py"
    script.write_text(
        """
import builtins, importlib.abc, json, os, sys
original_import = builtins.__import__
def blocked(name, *args, **kwargs):
    if name == "bt_api_execution" or name.startswith("bt_api_execution."):
        raise ImportError("blocked optional execution")
    return original_import(name, *args, **kwargs)
builtins.__import__ = blocked
class BlockExecution(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name == "bt_api_execution" or name.startswith("bt_api_execution."):
            raise ImportError("blocked optional execution")
sys.meta_path.insert(0, BlockExecution())
from backtrader.brokers.direct_btapi_broker import DirectBtApiBroker
from backtrader.brokers.gateway_btapi_broker import GatewayBtApiBroker
from types import SimpleNamespace
mode, directory, broker_mode = sys.argv[1:]
class Strategy:
    p = SimpleNamespace(strategy_ref="strategy", account_ref="account")
    def notify_order(self, order):
        assert order.recovered and order.replayed and order.notification_id == "event-1"
        with open(os.path.join(directory, "callbacks.txt"), "a") as out:
            out.write(order.notification_id + "\\n")
            out.flush()
            os.fsync(out.fileno())
        if mode == "before_ack": os._exit(72)
    def notify_trade(self, trade): pass
    def _addnotification(self, *args, **kwargs): pass
broker = {"direct": DirectBtApiBroker, "gateway": GatewayBtApiBroker}[broker_mode]()
strategy = Strategy()
delivered = broker.bind_strategy_notification_recovery(
    strategy, directory, deployment_ref="deployment", generation="generation")
if mode == "bootstrap":
    assert delivered == 0
    record = json.loads(os.environ["TEST_ORDER_RECORD"])
    payload = json.dumps(record, sort_keys=True, separators=(",", ":")).encode()
    broker._strategy_notification_recovery[id(strategy)].journal.append("event-1", "order", payload)
    os._exit(71)
if mode == "after_ack":
    assert delivered == 1
    os._exit(73)
assert mode == "reopen" and delivered == 0
assert not any(k == "bt_api_execution" or k.startswith("bt_api_execution.") for k in sys.modules)
broker.close_strategy_notification_recovery()
""",
        encoding="utf-8",
    )
    env = dict(os.environ)
    root = str(Path(__file__).resolve().parents[3])
    env["PYTHONPATH"] = os.pathsep.join(filter(None, (root, env.get("PYTHONPATH", ""))))
    env["TEST_ORDER_RECORD"] = json.dumps(order_record())
    for mode, expected in (("bootstrap", 71), ("before_ack", 72), ("after_ack", 73), ("reopen", 0)):
        child = subprocess.run(
            [sys.executable, str(script), mode, str(tmp_path), broker_mode],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )
        assert child.returncode == expected, child.stderr
    assert (tmp_path / "callbacks.txt").read_text().splitlines() == ["event-1", "event-1"]
