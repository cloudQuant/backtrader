"""Offline integration: real BT orchestration and SDK contracts, synthetic provider."""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pytest

from bt_api_base.reconciliation_protocol import (
    ReconciliationCoverage,
    ReconciliationEvidence,
    ReconciliationLease,
    ReconciliationRequest,
    PositionReconciliationReceipt,
    ReconciledOrder,
    TerminalOrderSnapshot,
)
from bt_api_py.reconciliation import _evidence_digest, _request_digest, _rows_digest
from bt_api_py.reconciliation_routes import ReconciliationRoute, ReconciliationRouteComposer
from backtrader.brokers.btapibroker.base_btapi_broker import BaseBtApiBroker
from backtrader.stores.btapistore import BaseBtApiStore


class SyntheticAuthority:
    issuer_ref = "synthetic-issuer"

    def __init__(self):
        self.queries = 0
        self.valid = True

    def query_reconciliation(self, request, *, deadline):
        self.queries += 1
        now = datetime.now(timezone.utc)
        order_rows = ()
        if request.intent_refs:
            order = TerminalOrderSnapshot(
                "scope",
                "inst",
                "remote",
                "X",
                "buy",
                "open",
                False,
                Decimal("1"),
                Decimal("0"),
                "unit",
            )
            order_rows = (
                ReconciledOrder(
                    "scope",
                    "account",
                    "strategy",
                    "src",
                    "gen",
                    "snap",
                    "lease",
                    "intent",
                    "client",
                    order,
                ),
            )
        rows_digest = _rows_digest(())
        coverage = tuple(
            ReconciliationCoverage(
                family,
                request.scope_ref,
                "src",
                "gen",
                "snap",
                "consistent",
                True,
                True,
                True,
                not (family == "orders" and order_rows),
            )
            for family in ("orders", "fills", "positions")
        )
        receipt = PositionReconciliationReceipt(
            "pos",
            request.scope_ref,
            request.account_ref,
            request.strategy_ref,
            "src",
            "gen",
            "snap",
            "lease",
            _rows_digest(order_rows),
            rows_digest,
            rows_digest,
            (),
            True,
        )
        lease = ReconciliationLease(
            "lease",
            request.scope_ref,
            "src",
            "gen",
            "snap",
            _request_digest(request),
            "placeholder",
            now,
            now + timedelta(minutes=1),
        )
        evidence = ReconciliationEvidence(
            request=request,
            issuer_ref=self.issuer_ref,
            source_ref="src",
            generation="gen",
            snapshot_ref="snap",
            consistency_ref="consistent",
            observed_at=now,
            coverage=coverage,
            orders=order_rows,
            fills=(),
            positions=(),
            unresolved_orders=(),
            unresolved_fills=(),
            unresolved_positions=(),
            lease=lease,
            position_receipt=receipt,
        )
        return replace(evidence, lease=replace(lease, evidence_digest=_evidence_digest(evidence)))

    def verify_reconciliation_evidence(self, evidence, request):
        return self.valid

    def validate_reconciliation_lease(self, evidence, *, now):
        return self.valid

    def verify_position_consistency(self, evidence):
        return self.valid


class Resolver:
    def issue_authorized_account_request(self):
        return ReconciliationRequest("scope", "account", "venue", "strategy")

    def issue_order_request(self, correlation):
        return ReconciliationRequest(
            "scope", "account", "venue", "strategy", ("inst",), ("intent",)
        )


class SyntheticFacade:
    def __init__(self, authority):
        self.composer = ReconciliationRouteComposer(
            {"SYNTH": ReconciliationRoute("venue", authority, Resolver())}
        )

    def list_exchanges(self):
        return ["SYNTH"]

    def reconciliation(self, route):
        return self.composer.reconciliation(route)

    async def async_make_order(self, *a, **kw):
        raise AssertionError("unexpected write")

    async def async_cancel_order(self, *a, **kw):
        raise AssertionError("unexpected write")

    async def async_query_order(self, *a, **kw):
        raise AssertionError("unexpected write")

    def poll_events(self, *a, **kw):
        return []

    def close(self):
        pass


def make_live_store():
    store = BaseBtApiStore(config={"exchange_kwargs": {"SYNTH": {}}})
    authority = SyntheticAuthority()
    store._api = SyntheticFacade(authority)
    store._connected = store._started = True
    store._start_command_worker()
    return store, authority


def test_real_broker_store_sdk_account_roundtrip():
    store, authority = make_live_store()
    broker = BaseBtApiBroker(store=store)
    notifications = []
    try:
        result = broker.request_reconciliation(notifications.append)
        assert result["queued"] is True, result
        assert store._command_runtime.wait_for_commands(3)
        broker._drain_store_updates()
        assert authority.queries == 1
        assert len(notifications) == 1
        assert notifications[0]["complete"] is True, notifications
        assert notifications[0]["safe_to_resume"] is True
        assert notifications[0]["broker_reconciliation_state"]["consecutive_complete_rounds"] == 1
    finally:
        assert store._command_runtime.stop(2)


@dataclass(frozen=True)
class Freshness:
    observed_at: datetime
    stale: bool = False


@dataclass(frozen=True)
class Instrument:
    exchange_name: str
    symbol: str
    freshness: Freshness
    available: bool = True
    contract_value: int = 1
    contract_multiplier: int = 1
    price_tick: float = 0.1
    quantity_step: int = 1
    min_quantity: int = 1
    quantity_unit: str = "unit"
    quote_currency: str = "USD"


@dataclass(frozen=True)
class Funding:
    exchange_name: str
    symbol: str
    freshness: Freshness
    available: bool = True
    rate: float = 0.001
    next_funding_time: str = "later"
    settlement_interval_seconds: int = 60
    source: str = "synthetic"


@pytest.mark.parametrize("shutdown_state", ["PASS", "INCOMPLETE"])
def test_metadata_real_sdk_probe_coordinator_store_callbacks(shutdown_state):
    from backtrader.errors import BtApiStoreError

    store = BaseBtApiStore(config={"exchange_kwargs": {"SYNTH": {}}})
    provider = object()
    calls = []
    market_only = []
    store._update_sdk_execution_config = lambda values: market_only.append(values)

    def start():
        store._api = provider
        store._started = store._connected = True
        calls.append("start")

    def stop(timeout=None):
        calls.append("stop")
        if shutdown_state == "PASS":
            store._started = store._connected = False

    store.start = start
    store.stop = stop
    store.get_command_health = lambda: {
        "shutdown_state": shutdown_state,
        "broker_update_conservation": True,
        "worker_alive": shutdown_state != "PASS",
    }
    store._verify_bounded_metadata_probe_sdk_market_data_only = lambda: None
    store._is_sdk_market_data_only = lambda: market_only == [{"market_data_only": True}]
    store._sdk_exchange = lambda symbol: "SYNTH"
    now = datetime.now(timezone.utc)
    store.get_typed_instrument_spec = lambda symbol: Instrument("SYNTH", symbol, Freshness(now))
    store.get_typed_funding_snapshot = lambda symbol: Funding("SYNTH", symbol, Freshness(now))
    if shutdown_state == "PASS":
        result = store.run_bounded_read_only_metadata_probe(datanames=["X"], timeout_seconds=3)
        assert result["instrument_specs"]["X"].symbol == "X"
        assert result["funding_snapshots"]["X"].symbol == "X"
        assert result["store_health"]["shutdown_state"] == "PASS"
        assert result["order_write_attempts"] == 0
    else:
        with pytest.raises(BtApiStoreError, match="shutdown is incomplete"):
            store.run_bounded_read_only_metadata_probe(datanames=["X"], timeout_seconds=3)
        assert store._api is provider
        assert store._started and store._connected
    assert calls == ["start", "stop"]
    assert not store._command_runtime.snapshot().accepting_openings


def test_real_broker_store_sdk_order_roundtrip():
    from backtrader.order import BuyOrder
    from bt_api_py.facade_protocol import MarketInstrumentKey, OrderCorrelation

    store, authority = make_live_store()
    broker = BaseBtApiBroker(store=store)
    data = SimpleNamespace(_name="X")
    order = BuyOrder(data=data, size=1, price=10, simulated=True)
    broker.orders[order.ref] = order
    correlation = OrderCorrelation("SYNTH", "X", "client", "reservation")
    broker._order_correlations[order.ref] = correlation
    store._sdk_routes["X"] = "SYNTH"
    store.contract_metadata["X"] = {
        "instrument_key": MarketInstrumentKey("synthetic", "venue", "test", "spot", "inst", "X")
    }
    handle, _ = store._sdk_execution_bindings.begin_preparation(
        reference=order.ref,
        order=order,
        exchange_name="SYNTH",
        symbol="X",
        api=store._api,
        execution_facade=object(),
        supplied_client_order_id=None,
    )
    store._sdk_execution_bindings.complete_preparation(
        handle, correlation=correlation, correlation_type=OrderCorrelation, account_id="account"
    )
    order.addinfo(execution_unknown=True, client_order_id="client")
    try:
        broker._request_order_reconcile(order)
        assert order.info.reconcile_requested is True
        assert store._command_runtime.wait_for_commands(3)
        broker._drain_store_updates()
        assert authority.queries == 1
        assert order.info.reconcile_requested is False
        assert order.status == order.Accepted, dict(order.info)
        assert broker.get_execution_reconciliation_state()["required"] is True
    finally:
        assert store._command_runtime.stop(2)


def test_account_roundtrip_lease_revoked_before_broker_consumption():
    store, authority = make_live_store()
    broker = BaseBtApiBroker(store=store)
    notifications = []
    try:
        assert broker.request_reconciliation(notifications.append)["queued"] is True
        assert store._command_runtime.wait_for_commands(3)
        authority.valid = False
        broker._drain_store_updates()
        assert notifications[0]["complete"] is False
        assert notifications[0]["error_code"] == "reconciliation_snapshot_unverified"
        assert broker.get_execution_reconciliation_state()["consecutive_complete_rounds"] == 0
    finally:
        assert store._command_runtime.stop(2)


def test_metadata_actual_store_stop_wait_failure_preserves_owner():
    from backtrader.errors import BtApiStoreError

    store = BaseBtApiStore(config={"exchange_kwargs": {"SYNTH": {}}})
    provider = object()
    store._update_sdk_execution_config = lambda values: None

    def start():
        store._api = provider
        store._started = store._connected = True

    store.start = start
    store._stop_funding_refresh_worker = lambda timeout: False
    store._verify_bounded_metadata_probe_sdk_market_data_only = lambda: None
    store._is_sdk_market_data_only = lambda: True
    store._sdk_exchange = lambda symbol: "SYNTH"
    now = datetime.now(timezone.utc)
    store.get_typed_instrument_spec = lambda symbol: Instrument("SYNTH", symbol, Freshness(now))
    store.get_typed_funding_snapshot = lambda symbol: Funding("SYNTH", symbol, Freshness(now))
    with pytest.raises(BtApiStoreError, match="shutdown is incomplete"):
        store.run_bounded_read_only_metadata_probe(datanames=["X"], timeout_seconds=3)
    assert store._shutdown_state == "INCOMPLETE"
    assert store._api is provider
    assert not store._command_runtime.snapshot().accepting_openings
