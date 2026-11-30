"""SDK journal position identity is resolved before BT recovery projection."""

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace


def test_real_sdk_journal_binding_and_bt_restore(tmp_path):
    env = dict(os.environ, ITER78_RECOVERY_TEST_DIR=str(tmp_path))
    result = subprocess.run(
        [sys.executable, __file__, "--exercise"], env=env, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stdout + result.stderr


def _exercise():
    from bt_api_py.service_recovery import (
        ServiceRecoveryManifest,
        StrategyPositionRefV1,
        create_service_recovery_facade,
    )
    from backtrader.brokers.btapibroker.service_execution_adapter import ServiceExecutionAdapter
    from backtrader.brokers.btapibroker._service_execution_recovery import (
        ServiceExecutionReadError,
        _local_strategy_position_key_ref,
        _strategy_position_owner_payload,
    )
    from backtrader.brokers.btapibroker._btapi_recovery import (
        _recovery_local_binding,
        _restore_service_execution_order,
        resolve_service_execution_recovery_event_context,
    )
    from backtrader.brokers.btapibroker import _btapi_recovery as recovery
    from decimal import Decimal

    class Attestor:
        def attest_intent_context(self, *args):
            raise AssertionError("unexpected attestation")

        def attest_event_context(self, *args):
            raise AssertionError("unexpected attestation")

    class Client:
        def query_recovery_snapshot(self):
            raise AssertionError("unexpected remote request")

        def query_recovery_events_after(self, *args):
            raise AssertionError("unexpected remote request")

    class Fence(Exception):
        pass

    class Broker:
        def __init__(self, adapter):
            self._service_execution_session = SimpleNamespace(adapter=adapter)
            self.applied = False

        def _order_info_get(self, order, key):
            return order.info.get(key)

        def _position_key(self, data):
            return data.name

        def _fence_service_execution_recovery(self, order, code):
            raise Fence(code)

        def _recovery_number(self, value, *, nonnegative=False):
            return float(value)

        def _bind_live_recovery_order(self, order):
            self.applied = True

        def _set_service_recovery_order_scalars(self, order, row):
            pass

    class Order:
        def __init__(self, tradeid=7, name="feed1"):
            self.info = {"managed_intent_id": "intent1"}
            self.tradeid = tradeid
            self.data = SimpleNamespace(name=name)
            self.size = 2

        def isbuy(self):
            return True

        def addinfo(self, **kwargs):
            self.info.update(kwargs)

    path = Path(os.environ["ITER78_RECOVERY_TEST_DIR"]) / "recovery.sqlite"
    attestor = Attestor()
    facade = create_service_recovery_facade(path, attestor=attestor)
    try:
        flow = facade.create_flow(
            client=Client(),
            event_version=1,
            require_owner_baseline=False,
            read_failure_code=lambda _: "READ_ERROR",
        )
        namespace = facade.create_namespace(
            account_ref="account1", strategy_ref="strategy1", logical_run_id="run1"
        )
        flow.bind(namespace)
        coverage = {
            "account_key": "account-key",
            "owner_kind": "STRATEGY",
            "owner_ref": "strategy1",
            "scope_directory_revision": "revision1",
            "journal_generation": "a" * 32,
            "first_sequence": None,
            "last_sequence": None,
            "high_water_sequence": 0,
            "complete": True,
            "source": "EXECUTION_SQLITE_JOURNAL",
            "freshness": "DURABLE_CUT_NOT_PROVIDER_LIVE",
            "scope_semantics": "DURABLE_STRATEGY_SCOPE_NO_RUN_ISOLATION",
        }
        snapshot = {"view": "RECOVERY_SNAPSHOT", "version": 1, "coverage": coverage, "orders": []}
        baseline = {
            "account_key": "account-key",
            "account_ref": "account1",
            "strategy_ref": "strategy1",
            "scope_directory_revision": "revision1",
            "journal_generation": "a" * 32,
            "baseline_execution_cursor": 0,
            "current_execution_cursor": 0,
            "positions": {},
            "cash_by_currency": {"USD": "100"},
            "position_costs": {},
            "financial_available": True,
            "cost_basis_complete": True,
        }
        facade._journal.install_recovery_baseline(namespace, snapshot, baseline)
        key = _local_strategy_position_key_ref("feed1", 7)
        payload = {
            "intent_id": "intent1",
            "signal_id": "signal1",
            "instrument": "X",
            "side": "BUY",
            "position_effect": "OPEN",
            "order_type": "MARKET",
            "quantity": "2",
            "price": None,
            "time_in_force": "FOK",
            "reduce_only": False,
            "metadata_version": "v1",
            "deadline_ns": None,
            "tags": {},
        }
        binding = {"schema": "bt_api.strategy-position-binding.v1", "local_position_key_ref": key}
        prepared = flow.prepare_submit(
            intent_id="intent1",
            submit_payload=payload,
            recovery_binding=binding,
            strategy_position_owner_payload=_strategy_position_owner_payload("feed1", 7, key),
            intent_context=None,
        )
        issued = dict(prepared.recovery_binding)
        assert issued["strategy_position_ref"].startswith("btsp1_")
        manifest = flow.manifest("intent1")
        assert dict(manifest["recovery_binding"]) == issued
        adapter = ServiceExecutionAdapter.__new__(ServiceExecutionAdapter)
        adapter._recovery_flow = flow
        adapter._recovery_manifest_type = ServiceRecoveryManifest
        adapter._recovery_position_ref_type = StrategyPositionRefV1
        assert _recovery_local_binding(adapter, issued) == {"data_name": "feed1", "tradeid": 7}
        assert _recovery_local_binding(adapter, binding) == {"data_name": "feed1", "tradeid": 7}
        wrong = dict(issued, local_position_key_ref="btlocal1_" + "b" * 64)
        try:
            adapter.recovery_binding_owner(wrong)
        except ServiceExecutionReadError:
            pass
        else:
            raise AssertionError("mismatched owner accepted")
        for bad in (
            {
                "schema": "bt_api.strategy-position-binding.v1",
                "local_position_key_ref": key,
                "extra": 1,
            },
            {"schema": "bt_api.strategy-position-binding.v1", "local_position_key_ref": "bad"},
            {
                "schema": "bt_api.strategy-position-binding.v1",
                "local_position_key_ref": key,
                "strategy_position_ref": "btsp1_" + "f" * 64,
            },
        ):
            try:
                adapter.recovery_binding_owner(bad)
            except ServiceExecutionReadError:
                pass
            else:
                raise AssertionError("invalid binding accepted")
        row = {
            "intent_id": "intent1",
            "submit_fingerprint": manifest["submit_fingerprint"],
            "quantity": "2",
            "review_required": False,
            "latest_source_sequence": 0,
        }
        response = {
            "intent_id": "intent1",
            "submit_fingerprint": manifest["submit_fingerprint"],
            "order_state": row,
        }
        broker = Broker(adapter)
        _restore_service_execution_order(broker, Order(), response)
        assert broker.applied
        for order in (Order(tradeid=8), Order(name="feed2")):
            broker.applied = False
            try:
                _restore_service_execution_order(broker, order, response)
            except Fence as error:
                assert str(error) == "recovery_order_manifest_mismatch"
            else:
                raise AssertionError("wrong order identity accepted")
            assert not broker.applied

        feed = SimpleNamespace(_compensate=None)
        broker.service_execution_recovery_feed = lambda name: feed if name == "feed1" else None
        broker._service_execution_recovery_strategy = object()
        broker._recovery_orders_by_intent = {}
        broker.orders = {}
        broker.getcommissioninfo = lambda data: object()

        class ReplayOrder:
            Market = 0

            def __init__(self, **kwargs):
                self.ref = 123
                self.data = kwargs["data"]
                self.tradeid = kwargs["tradeid"]
                self.size = kwargs["size"]
                self.info = {}

            def addcomminfo(self, comminfo):
                self.comminfo = comminfo

            def addinfo(self, **kwargs):
                self.info.update(kwargs)

        previous = recovery.BuyOrder
        recovery.BuyOrder = ReplayOrder
        try:
            restored = recovery._reconstruct_service_execution_recovery_order(
                broker, "intent1", {"binding": issued}
            )
            assert restored.data is feed and restored.tradeid == 7 and restored.size == 2
            for changed in (wrong, binding):
                # A receipt must carry the same finalized binding as its
                # durable manifest, not just the same derived local key.
                try:
                    recovery._reconstruct_service_execution_recovery_order(
                        broker, "intent1", {"binding": changed}
                    )
                except Fence:
                    pass
                else:
                    raise AssertionError("changed replay binding accepted")
        finally:
            recovery.BuyOrder = previous

        # Exercise the actual V2 context entry point against the real SDK's
        # quote/fill validators.  A changed generation or key must not be
        # repaired by replacing persisted evidence with the current feed.
        feed = SimpleNamespace(comminfo=None)
        broker._service_execution_recovery_feeds = {"feed1": feed}
        broker._uses_service_execution_recovery_v2 = lambda: True
        feed_context = {"data_name": "feed1", "instrument": "X"}
        broker._service_recovery_feed_context = lambda data, name, instrument: feed_context
        broker._service_recovery_comminfo_context = lambda ci: {"rate": "0"}
        broker.getcommissioninfo = lambda data: object()
        broker._service_recovery_decimal = lambda value, **kwargs: Decimal(value)
        adapter.recovery_baseline = lambda: {"cash_by_currency": {"USD": "100"}}
        quote = {
            "source_ref": "quote1",
            "generation": "generation1",
            "cursor": 2,
            "instrument": "X",
            "as_of_ns": 10,
            "data_name": "feed1",
            "bar_index": 1,
            "datetime_hex": "0x1.0p+0",
        }
        context = {
            "feed": feed_context,
            "decision": {"bar_index": 1, "datetime_hex": "0x1.0p+0"},
            "comminfo": {"rate": "0"},
            "quote_binding": quote,
            "position_owner": _strategy_position_owner_payload("feed1", 7, key),
        }
        fill = {
            "commission_model_id": "quote_notional_rate",
            "commission_model_version": "1",
            "instrument": "X",
            "scope_key": "scope1",
            "event_id": "event1",
            "event_sequence": 1,
            "journal_generation": "journal1",
            "intent_id": "intent1",
            "intent_fingerprint": "fingerprint1",
            "account_ref": "account1",
            "strategy_ref": "strategy1",
            "quote_instrument": "X",
            "quote_source_ref": "quote1",
            "quote_generation": "generation1",
            "quote_cursor": 2,
            "quantity": "2",
            "price": "5",
            "commission": "0",
            "commission_currency": "USD",
            "match_time_ns": 11,
        }
        event = {
            "event_type": "provider_observation",
            "state": "FILLED",
            "scope_key": "scope1",
            "event_id": "event1",
            "sequence": 1,
            "journal_generation": "journal1",
            "intent_id": "intent1",
            "intent_fingerprint": "fingerprint1",
            "details": {
                "source": "provider",
                "filled_quantity": "2",
                "average_price": "5",
                "cumulative_commission": "0",
                "paper_fill_v2": fill,
            },
        }
        result = resolve_service_execution_recovery_event_context(
            broker, namespace, event, manifest, context
        )
        assert result["data_name"] == "feed1" and result["quote_generation"] == "generation1"
        changed_quote = dict(quote, generation="generation2")
        assert (
            resolve_service_execution_recovery_event_context(
                broker, namespace, event, manifest, dict(context, quote_binding=changed_quote)
            )
            is None
        )
        changed_manifest = dict(manifest, recovery_binding=wrong)
        assert (
            resolve_service_execution_recovery_event_context(
                broker, namespace, event, changed_manifest, context
            )
            is None
        )
        facade.close()
        facade = create_service_recovery_facade(path, attestor=attestor)
        restarted = facade.create_flow(
            client=Client(),
            event_version=1,
            require_owner_baseline=False,
            read_failure_code=lambda _: "READ_ERROR",
        )
        restarted.bind(namespace)
        adapter._recovery_flow = restarted
        assert dict(restarted.manifest("intent1")["recovery_binding"]) == issued
        assert _recovery_local_binding(adapter, issued) == {"data_name": "feed1", "tradeid": 7}
        other = facade.create_flow(
            client=Client(),
            event_version=1,
            require_owner_baseline=False,
            read_failure_code=lambda _: "READ_ERROR",
        )
        other.bind(
            facade.create_namespace(
                account_ref="account2", strategy_ref="strategy1", logical_run_id="run1"
            )
        )
        adapter._recovery_flow = other
        try:
            adapter.recovery_binding_owner(issued)
        except ServiceExecutionReadError:
            pass
        else:
            raise AssertionError("position binding leaked across accounts")
    finally:
        facade.close()


if __name__ == "__main__" and "--exercise" in sys.argv:
    _exercise()
