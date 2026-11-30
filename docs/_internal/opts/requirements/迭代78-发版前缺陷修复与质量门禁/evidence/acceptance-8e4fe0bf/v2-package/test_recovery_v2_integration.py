"""Offline V2 recovery using real BT, SDK, and a synthetic local paper owner."""

import os
import subprocess
import sys


def test_v2_paper_fill_restart_and_notification_replay(tmp_path):
    env = dict(os.environ, I78_V2_DIR=str(tmp_path))
    result = subprocess.run(
        [sys.executable, __file__, "--exercise"],
        env=env,
        capture_output=True,
        text=True,
        timeout=45,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "V2_RESTART_REPLAY_PASS" in result.stdout


def _exercise():
    import time
    from decimal import Decimal
    from pathlib import Path
    from types import SimpleNamespace
    import pandas as pd
    import backtrader as bt
    import bt_api_execution
    import bt_api_py
    from bt_api_base.service_protocol import WireIdentity, WireRole, WireScope
    from bt_api_execution import (
        PAPER_ENVIRONMENT,
        PAPER_MODEL_REF,
        PAPER_PROVIDER,
        AllocationOwnerKind,
        ExecutionAdmissionValidatorRegistry,
        ExecutionBasicAdmissionGate,
        ExecutionOwnerScope,
        ExecutionProviderValidatorV1,
        ExecutionScope,
        ExecutionScopeDirectory,
        OrderType,
        PaperInstrumentV1,
        PaperMatchingPort,
        PaperOwnerDomainV1,
        PaperQuoteV1,
        PositionEffect,
        Side,
        SqliteExecutionStore,
        TimeInForce,
    )
    from bt_api_execution.service_order_entry import SUBMIT_OPERATION, ExecutionOrderEntryService
    from bt_api_py.service_execution_account_books import (
        ACCOUNT_BOOKS_QUERY_OPERATION,
        ExecutionAccountBookReadAdapter,
    )
    from bt_api_py.service_recovery import create_service_recovery_facade
    from bt_api_py.service_runtime import ServiceClientRuntime
    from bt_api_py.service_execution import ServiceExecutionClient
    from backtrader.brokers.btapibroker.base_btapi_broker import BaseBtApiBroker
    from backtrader.brokers.btapibroker.service_execution_adapter import ServiceExecutionAdapter
    from backtrader.brokers.btapibroker.service_recovery_attestation import (
        BacktraderServiceRecoveryAttestor,
        ServiceRecoveryAttestationError,
        recovery_intent_binding_matches,
    )

    expected_source = os.environ.get("BT_I78_EXPECT_SOURCE_ROOT")
    if expected_source:
        assert Path(bt.__file__).resolve().is_relative_to(Path(expected_source).resolve())
    print("BT_IMPORT", bt.__file__)
    print("SDK_IMPORT", bt_api_py.__file__)
    print("EXECUTION_IMPORT", bt_api_execution.__file__)

    account = "fill-recovery-account"
    strategy_ref = "fill-recovery-strategy"
    instrument = "BTC-USDT"
    principal = "fill-recovery-principal"
    domain_ref = "paper:fill-recovery-test"
    wire_scope = WireScope(domain_ref, account_ref=account, strategy_ref=strategy_ref)
    scope = ExecutionScope(PAPER_PROVIDER, PAPER_ENVIRONMENT, account, strategy_ref, "20261016")
    identity = WireIdentity(WireRole.STRATEGY_CLIENT, principal, strategy_ref)
    asof = time.time_ns() - 1_000_000

    class QuoteSource:
        def read_quote(self, symbol):
            return PaperQuoteV1(
                source_ref="synthetic-fill-recovery-quote",
                generation="synthetic-fill-recovery-generation",
                cursor=1,
                instrument=symbol,
                metadata_version="instrument-v1",
                quote_currency="USDT",
                bid=Decimal("9.98"),
                ask=Decimal("10.02"),
                bid_quantity=Decimal("5"),
                ask_quantity=Decimal("5"),
                as_of_ns=asof,
            )

    class ReadSource:
        def __init__(self):
            self.directory = ExecutionScopeDirectory(
                account_key=scope.account_key,
                source="synthetic-test-owner-directory",
                source_ref="synthetic-test-owner-resource",
                revision="fill-recovery-directory-v1",
                covers_from_ns=1,
                as_of_ns=2,
                scopes=(
                    ExecutionOwnerScope(
                        scope, AllocationOwnerKind.STRATEGY, strategy_ref, wire_scope
                    ),
                ),
            )

        def read_scope_directory(self, *, account_key):
            assert account_key == self.directory.account_key
            return self.directory

        def authorize_account_view(self, **kwargs):
            return False

        def authorize_manual_book_view(self, **kwargs):
            return False

        def read_inputs(self, **kwargs):
            raise AssertionError("unexpected provider read")

    class Feed(bt.feeds.PandasData):
        def service_execution_recovery_quote_binding(self):
            return {
                "source_ref": "synthetic-fill-recovery-quote",
                "generation": "synthetic-fill-recovery-generation",
                "cursor": 1,
                "instrument": instrument,
                "as_of_ns": asof,
            }

    class Strategy(bt.Strategy):
        def __init__(self):
            self.observed_orders = []
            self.observed_trades = []

        def notify_order(self, order):
            self.observed_orders.append(order.status)

        def notify_trade(self, trade):
            self.observed_trades.append((trade.size, trade.price, trade.commission))

    class LocalRuntime(ServiceClientRuntime):
        def __init__(self, read_adapter):
            self.read_adapter = read_adapter

        def call(self, mount, operation, arguments, *, scope_ref):
            return self.read_adapter.handle(
                operation,
                principal_ref=principal,
                identity=identity,
                scope=wire_scope,
                arguments=arguments,
            )

    tmp = os.environ["I78_V2_DIR"]
    store = SqliteExecutionStore(Path(tmp) / "execution.sqlite")
    facade = None
    try:
        domain = PaperOwnerDomainV1(
            execution_domain_ref=domain_ref,
            simulation_account_ref=account,
            experiment_ref="fill-recovery-experiment",
            strategy_ref=strategy_ref,
            model_ref=PAPER_MODEL_REF,
            model_version="1",
            quote_source_ref="synthetic-fill-recovery-quote",
            cash_currency="USDT",
            initial_cash=Decimal("100"),
            initial_fees=Decimal("0"),
            fee_rate=Decimal("0.001"),
            fee_quantum=Decimal("0.0001"),
            max_quote_age_ns=30_000_000_000,
            instruments=(
                PaperInstrumentV1(
                    instrument, "instrument-v1", "BTC", "USDT", Decimal("0.25"), Decimal("0.01")
                ),
            ),
            opening_positions=(),
        )
        port = PaperMatchingPort(domain, QuoteSource())
        validator = ExecutionProviderValidatorV1(
            provider_id=PAPER_PROVIDER,
            validator_id="fill-recovery-market-fok",
            version="1",
            dispatch_port=port,
            instrument_map={instrument: instrument},
            quantity_steps={instrument: Decimal("0.25")},
            price_ticks={instrument: Decimal("0.01")},
            supported_order_types=(OrderType.MARKET,),
            supported_time_in_force=(TimeInForce.FOK,),
            supported_actions=((Side.BUY, PositionEffect.OPEN),),
            supports_reduce_only=True,
        )
        gate = ExecutionBasicAdmissionGate(
            store, ExecutionAdmissionValidatorRegistry((validator,)), permit_ttl_ns=60_000_000_000
        )
        service = ExecutionOrderEntryService(
            store,
            {wire_scope: scope},
            port,
            basic_admission_gate=gate,
            paper_owner_domain=domain,
            writer_id="fill-recovery-test-owner",
            lease_ttl_ns=60_000_000_000,
        )
        service.recover_interrupted_dispatches()
        read_adapter = ExecutionAccountBookReadAdapter(store, {wire_scope: scope}, ReadSource())
        frame = pd.DataFrame(
            {
                "open": [10.0, 10.0],
                "high": [10.0, 10.0],
                "low": [10.0, 10.0],
                "close": [10.0, 10.0],
                "volume": [1.0, 1.0],
            },
            index=pd.to_datetime(["2026-01-02", "2026-01-03"]),
        )
        cerebro = bt.Cerebro(stdstats=False)
        cerebro.adddata(Feed(dataname=frame), name="feed1")
        cerebro.addstrategy(Strategy)
        strategy = cerebro.run()[0]
        feed = strategy.data
        broker = BaseBtApiBroker()
        strategy.broker = broker
        runtime = LocalRuntime(read_adapter)
        client = ServiceExecutionClient(
            runtime,
            "broker.orders",
            scope_ref="orders",
            query_mount="broker.order_query",
            query_scope_ref="query",
        )
        attestor = BacktraderServiceRecoveryAttestor()
        facade = create_service_recovery_facade(Path(tmp) / "recovery.sqlite", attestor=attestor)
        flow = facade.create_flow(
            client=client,
            event_version=2,
            require_owner_baseline=True,
            read_failure_code=lambda _: "READ_ERROR",
        )
        ns = facade.create_namespace(
            account_ref=account, strategy_ref=strategy_ref, logical_run_id="run1"
        )
        flow.bind(ns)
        flow.acquire_consumer_lease("owner-token")
        adapter = ServiceExecutionAdapter(
            client, recovery_flow=flow, require_recovery_baseline=True, recovery_event_version=2
        )
        broker._service_execution_session = SimpleNamespace(
            adapter=adapter, recovery_event_version=2, recovery_journal=facade
        )
        broker.configure_service_execution_recovery_feeds([feed])
        broker.bind_service_execution_recovery_strategy(strategy)
        result = read_adapter.handle(
            ACCOUNT_BOOKS_QUERY_OPERATION,
            principal_ref=principal,
            identity=identity,
            scope=wire_scope,
            arguments={"view": "RECOVERY_SNAPSHOT", "version": 1},
        )
        assert result["ok"], result
        coverage = result["result"]["coverage"]
        print("snapshot", coverage, flush=True)
        owner_book = {
            "account_key": coverage["account_key"],
            "account_ref": account,
            "strategy_ref": strategy_ref,
            "scope_directory_revision": coverage["scope_directory_revision"],
            "journal_generation": coverage["journal_generation"],
            "baseline_execution_cursor": 0,
            "current_execution_cursor": 0,
            "positions": {},
            "cash_by_currency": {"USDT": "100"},
            "position_costs": {},
            "financial_available": True,
            "cost_basis_complete": True,
        }
        flow.initialize(owner_book_reader=lambda: owner_book)
        flow.ensure_strategy_genesis(trade_ledger_empty=True)
        flow.configure_event_context_resolver(
            broker.resolve_service_execution_recovery_event_context
        )
        order = bt.BuyOrder(owner=strategy, data=feed, size=1.25, tradeid=7)
        order.addcomminfo(broker.getcommissioninfo(feed))
        order.broker = broker
        order.addinfo(
            managed_intent_id="fill-v2-order",
            managed_instrument=instrument,
            managed_position_effect="OPEN",
        )
        context = broker.recovery_intent_context(order)
        print("context owner", context["position_owner"], flush=True)
        binding, owner, key = adapter._strategy_position_binding_for_order(order, "fill-v2-order")
        payload = {
            "intent_id": "fill-v2-order",
            "signal_id": "signal-fill-v2-order",
            "instrument": instrument,
            "side": "BUY",
            "position_effect": "OPEN",
            "order_type": "MARKET",
            "quantity": "1.25",
            "price": None,
            "time_in_force": "FOK",
            "reduce_only": False,
            "metadata_version": "instrument-v1",
            "deadline_ns": None,
            "tags": {},
        }
        prepared = flow.prepare_submit(
            intent_id="fill-v2-order",
            submit_payload=payload,
            recovery_binding=binding,
            strategy_position_owner_payload=owner,
            intent_context=context,
        )
        print("prepared", prepared, flush=True)
        submitted = service.handle(
            SUBMIT_OPERATION,
            principal_ref=principal,
            identity=identity,
            scope=wire_scope,
            arguments=payload,
        )
        assert submitted["ok"], submitted
        refresh = flow.refresh_events()
        print("refresh", refresh, flush=True)
        history = adapter.recovery_history()
        print(
            "history",
            [(v.get("event_type"), v.get("callback_pending")) for v in history],
            flush=True,
        )
        fills = [
            v
            for v in history
            if v["event"]["event_type"] == "provider_observation"
            and v["event"]["state"] == "FILLED"
        ]
        assert len(fills) == 1, fills
        projection = adapter.recovery_fill_projection(fills[0]["receipt_id"])
        assert projection["status"] == "READY_TO_PROJECT", projection
        manifest = adapter.recovery_manifest("fill-v2-order")
        event_context = projection["event_context"]
        fill = projection["fill"]
        stored_context = projection["intent_context"]
        durable_binding = manifest["recovery_binding"]
        assert attestor.attest_event_context(event_context, manifest, stored_context, fill).facts
        assert recovery_intent_binding_matches(durable_binding, stored_context, "feed1", 7)
        assert not recovery_intent_binding_matches(durable_binding, stored_context, "feed1", True)
        old_context = {
            key: value for key, value in stored_context.items() if key != "position_owner"
        }
        old_manifest = dict(manifest, recovery_binding={"data_name": "feed1", "tradeid": 7})
        assert attestor.attest_event_context(event_context, old_manifest, old_context, fill).facts
        bad_owner = dict(stored_context["position_owner"], tradeid=8)
        cases = (
            (event_context, manifest, dict(stored_context, position_owner=bad_owner)),
            (dict(event_context, quote_generation="wrong"), manifest, stored_context),
            (event_context, manifest, old_context),
            (event_context, old_manifest, stored_context),
        )
        for raw, source_manifest, saved_context in cases:
            try:
                attestor.attest_event_context(raw, source_manifest, saved_context, fill)
            except ServiceRecoveryAttestationError as error:
                assert error.code == "RECOVERY_EVENT_CONTEXT_MISMATCH"
            else:
                raise AssertionError("invalid owner, quote or binding contract accepted")
        conflict_broker = BaseBtApiBroker()
        strategy.broker = conflict_broker
        conflict_broker._service_execution_session = SimpleNamespace(
            adapter=adapter, recovery_event_version=2, recovery_journal=facade
        )
        conflict_broker.configure_service_execution_recovery_feeds([feed])
        conflict_broker.bind_service_execution_recovery_strategy(strategy)
        conflict_broker.orders[order.ref] = order
        conflict_broker._recovery_orders_by_intent["fill-v2-order"] = order
        prior_orders = dict(conflict_broker.orders)
        prior_intents = dict(conflict_broker._recovery_orders_by_intent)
        try:
            conflict_broker._reconstruct_service_execution_recovery_order("fill-v2-order", fills[0])
        except RuntimeError:
            assert conflict_broker._service_execution_recovery_failed
        else:
            raise AssertionError("duplicate recovery intent did not fence")
        assert dict(conflict_broker.orders) == prior_orders
        assert dict(conflict_broker._recovery_orders_by_intent) == prior_intents
        assert conflict_broker.orders[order.ref] is order
        strategy.broker = broker
        flow.release_consumer_lease("owner-token")
        facade.close()
        frame2 = frame.copy()
        cerebro2 = bt.Cerebro(stdstats=False)
        cerebro2.adddata(Feed(dataname=frame2), name="feed1")
        cerebro2.addstrategy(Strategy)
        strategy = cerebro2.run()[0]
        feed = strategy.data
        broker = BaseBtApiBroker()
        strategy.broker = broker
        facade = create_service_recovery_facade(Path(tmp) / "recovery.sqlite", attestor=attestor)
        flow = facade.create_flow(
            client=client,
            event_version=2,
            require_owner_baseline=True,
            read_failure_code=lambda _: "READ_ERROR",
        )
        flow.bind(ns)
        flow.acquire_consumer_lease("owner-token-2")
        adapter = ServiceExecutionAdapter(
            client, recovery_flow=flow, require_recovery_baseline=True, recovery_event_version=2
        )
        broker._service_execution_session = SimpleNamespace(
            adapter=adapter, recovery_event_version=2, recovery_journal=facade
        )
        broker.configure_service_execution_recovery_feeds([feed])
        broker.bind_service_execution_recovery_strategy(strategy)
        updated_book = dict(
            owner_book,
            current_execution_cursor=refresh["event_cursor"],
            positions={instrument: "1.25"},
            cash_by_currency={"USDT": "87.4625"},
        )
        flow.initialize(owner_book_reader=lambda: updated_book)
        broker._process_service_execution_recovery()
        print("notifs", len(broker.notifs), flush=True)
        while broker.notifs:
            delivered = broker.get_notification()
            print("notification", delivered.status, delivered.info, flush=True)
            strategy._addnotification(delivered)
        assert adapter.recovery_fill_projection(fills[0]["receipt_id"])["status"] == "READY"
        flow.release_consumer_lease("owner-token-2")
        facade.close()
        cerebro3 = bt.Cerebro(stdstats=False)
        cerebro3.adddata(Feed(dataname=frame.copy()), name="feed1")
        cerebro3.addstrategy(Strategy)
        strategy = cerebro3.run()[0]
        feed = strategy.data
        broker = BaseBtApiBroker()
        strategy.broker = broker
        facade = create_service_recovery_facade(Path(tmp) / "recovery.sqlite", attestor=attestor)
        flow = facade.create_flow(
            client=client,
            event_version=2,
            require_owner_baseline=True,
            read_failure_code=lambda _: "READ_ERROR",
        )
        flow.bind(ns)
        flow.acquire_consumer_lease("owner-token-3")
        adapter = ServiceExecutionAdapter(
            client, recovery_flow=flow, require_recovery_baseline=True, recovery_event_version=2
        )
        broker._service_execution_session = SimpleNamespace(
            adapter=adapter, recovery_event_version=2, recovery_journal=facade
        )
        broker.configure_service_execution_recovery_feeds([feed])
        broker.bind_service_execution_recovery_strategy(strategy)
        initialization = flow.initialize(owner_book_reader=lambda: updated_book)
        print("restart init", initialization, flush=True)
        strategy._initialize_service_execution_recovery_v2()
        print("restored trades", strategy._trades, flush=True)
        broker._process_service_execution_recovery()
        while broker.notifs:
            strategy._addnotification(broker.get_notification())
        strategy._notify()
        assert strategy.observed_orders == [bt.Order.Completed]
        assert strategy.observed_trades == [(1.25, 10.02, 0.0125)]
        assert not [row for row in adapter.recovery_history() if row.get("callback_pending")]
        broker._process_service_execution_recovery()
        assert not broker.notifs
        print("V2_RESTART_REPLAY_PASS")

    finally:
        if facade is not None:
            facade.close()
        store.close()


if __name__ == "__main__" and "--exercise" in sys.argv:
    _exercise()
