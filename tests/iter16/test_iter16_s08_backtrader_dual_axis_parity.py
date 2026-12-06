"""Iteration 16 I16-S08 & I16-G05 acceptance suite for ``backtrader`` (``back-trader-python``).

Verifies:
1. Bridge module count <= 25, total LOC <= 15,000, single file < 800 LOC,
   0 ``bt_api_runtime`` imports, and 0 ``bt_api_py`` private submodule imports.
2. Orthogonal ``runtime_mode`` (``backtest | replay | shadow | paper | live``) x
   ``session_transport`` (``direct | gateway``), including unconditional write
   refusal in ``shadow`` mode and ``live_arm_confirmed`` enforcement in ``live`` mode.
3. Dual position semantics: ``getposition`` (account-wide total) vs
   ``get_strategy_position`` (strategy-scoped attributed position).
4. Full-trajectory Direct (``BtApi``) vs Gateway (``GatewayTradingSession`` over
   ``GatewayServiceHost``) Parity across **Binance + OKX + CTP** (including SHFE
   ``submit_close_plan`` split legs, ``EXECUTION_UNKNOWN`` single-attempt freeze,
   and ``StreamGapNotice`` order-entry freeze + ``reconcile_after_gap``).
"""

from __future__ import annotations

import ast
import threading
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import backtrader as bt
import pytest
from backtrader.brokers import DirectBtApiBroker, GatewayBtApiBroker
from backtrader.errors import LiveCompositionError
from backtrader.feeds import DirectBtApiFeed, GatewayBtApiFeed, ReplayBtApiFeed
from backtrader.order import Order
from backtrader.stores import DirectBtApiStore, GatewayBtApiStore
from backtrader.stores.btapistore import (
    LiveSessionConfig,
    RuntimeMode,
    SessionTransport,
    ShadowWriteBlockedError,
    create_direct_store,
    create_gateway_store,
)
from bt_api_base.contracts.plugins import CapabilityMatrix
from bt_api_base.contracts import (
    AccountSummary,
    BalanceSnapshot,
    BarSnapshot,
    CancelOrderRequest,
    CapabilityNotSupportedError,
    ClosePlanLegOutcome,
    ClosePlanRequest,
    CompositeOrderOutcome,
    EventPage,
    FillSnapshot,
    InstrumentId,
    InstrumentSpec,
    NativeOrderIdentity,
    OrderBookSnapshot,
    OrderLifecycleStatus,
    OrderRequest,
    OrderSide,
    OrderSnapshot,
    PositionEffect,
    PositionSnapshot,
    
    SnapshotBatch,
    
    StreamEventEnvelope,
    StreamGapNotice,
    TickerSnapshot,
    WriteOutcome,
    WriteStatus,
)
from bt_api_gateway import GatewaySessionHost, GatewayTradingSession


class _DeterministicVenueBackend:
    """In-memory venue backend driving both Direct session and GatewayServiceHost identically."""

    def __init__(self, *, venue: str, market_type: str, route: str, unit: str) -> None:
        self.venue = venue
        self.market_type = market_type
        self.route = route
        self.unit = unit
        self.account_id = f"{venue}-acct-01"
        self.native_send_count = 0
        self.acked_cursors: list[tuple[str, int]] = []
        self.events: list[StreamEventEnvelope] = []
        self.orders: dict[str, OrderSnapshot] = {}
        self.account_positions: list[PositionSnapshot] = []
        self.strategy_positions: dict[str, list[PositionSnapshot]] = {}
        self.force_unknown_next = False
        self._seq = 0
        self._epoch = f"epoch-{venue}-1"

    def seed_external_unassigned_position(self, symbol: str, qty: Decimal, px: Decimal) -> None:
        self.account_positions.append(
            PositionSnapshot(
                route=self.route,
                account_id=self.account_id,
                symbol=symbol,
                position_side="LONG",
                quantity=qty,
                quantity_unit=self.unit,  # type: ignore[arg-type]
                avg_entry_price=px,
                strategy_id=None,
            )
        )

    def inject_gap_notice(self) -> None:
        self._seq += 1
        self.events.append(
            StreamEventEnvelope(
                route=self.route,
                account_id=self.account_id,
                strategy_scope=None,
                session_generation=1,
                stream_epoch=self._epoch,
                sequence=self._seq,
                dedup_key=f"gap-{self._seq}",
                payload=StreamGapNotice(
                    route=self.route,
                    stream_epoch=self._epoch,
                    expected_sequence=self._seq,
                    observed_sequence=self._seq + 2,
                ),
            )
        )

    def capabilities(self, route: str) -> CapabilityMatrix:
        return CapabilityMatrix(
            venue=self.venue,
            market_type=self.market_type,
            place_order=True,
            cancel_order=True,
            amend_atomic=self.venue != "ctp",
            close_plan=self.venue == "ctp",
        )

    def get_instrument_spec(self, route: str, symbol: str) -> InstrumentSpec:
        del route
        return InstrumentSpec(
            instrument_id=InstrumentId(
                venue=self.venue,
                market_type=self.market_type,
                canonical_symbol=symbol,
                native_symbol=symbol,
            ),
            native_quantity_unit=self.unit,  # type: ignore[arg-type]
            tick_size=Decimal("0.1"),
            lot_size=Decimal("1"),
            min_qty=Decimal("1"),
            requires_explicit_close_offset=self.venue == "ctp",
        )

    def get_ticker(self, route: str, symbol: str) -> TickerSnapshot:
        return TickerSnapshot(route=route, symbol=symbol, last_price=Decimal("100"))

    def get_orderbook(self, route: str, symbol: str, *, depth: int = 20) -> OrderBookSnapshot:
        del depth
        return OrderBookSnapshot(
            route=route,
            symbol=symbol,
            bids=((Decimal("99.9"), Decimal("10")),),
            asks=((Decimal("100.1"), Decimal("10")),),
        )

    def get_bars(
        self,
        route: str,
        symbol: str,
        timeframe: str,
        *,
        limit: int = 100,
    ) -> tuple[BarSnapshot, ...]:
        del limit
        t0 = datetime(2026, 12, 6, 9, 0, tzinfo=UTC)
        return (
            BarSnapshot(
                route=route,
                symbol=symbol,
                timeframe=timeframe,
                open_time_utc=t0,
                open=Decimal("100"),
                high=Decimal("102"),
                low=Decimal("99"),
                close=Decimal("101"),
                volume=Decimal("50"),
            ),
            BarSnapshot(
                route=route,
                symbol=symbol,
                timeframe=timeframe,
                open_time_utc=t0 + timedelta(minutes=1),
                open=Decimal("101"),
                high=Decimal("104"),
                low=Decimal("100.5"),
                close=Decimal("103"),
                volume=Decimal("60"),
            ),
        )

    def get_account_summary(self, route: str) -> AccountSummary:
        return AccountSummary(
            route=route,
            account_id=self.account_id,
            valuation_currency="USDT" if self.venue != "ctp" else "CNY",
            equity=Decimal("100000"),
            available_margin=Decimal("80000"),
            used_margin=Decimal("20000"),
        )

    def list_balances(self, route: str) -> SnapshotBatch[BalanceSnapshot]:
        return SnapshotBatch(
            route=route,
            account_id=self.account_id,
            strategy_scope=None,
            session_generation=1,
            observed_at_utc=datetime.now(UTC),
            items=(
                BalanceSnapshot(
                    route=route,
                    account_id=self.account_id,
                    currency="USDT" if self.venue != "ctp" else "CNY",
                    total=Decimal("100000"),
                    available=Decimal("80000"),
                    locked=Decimal("20000"),
                ),
            ),
            complete=True,
            scope_complete=True,
            empty_result_proven=True,
        )

    def list_account_positions(self, route: str) -> SnapshotBatch[PositionSnapshot]:
        return SnapshotBatch(
            route=route,
            account_id=self.account_id,
            strategy_scope=None,
            session_generation=1,
            observed_at_utc=datetime.now(UTC),
            items=tuple(self.account_positions),
            complete=True,
            scope_complete=True,
            empty_result_proven=True,
        )

    def list_strategy_positions(
        self, route: str, strategy_id: str
    ) -> SnapshotBatch[PositionSnapshot]:
        items = tuple(self.strategy_positions.get(strategy_id, ()))
        return SnapshotBatch(
            route=route,
            account_id=self.account_id,
            strategy_scope=strategy_id,
            session_generation=1,
            observed_at_utc=datetime.now(UTC),
            items=items,
            complete=True,
            scope_complete=True,
            empty_result_proven=True,
        )

    def list_open_orders(
        self, route: str, *, strategy_id: str | None = None
    ) -> SnapshotBatch[OrderSnapshot]:
        items = tuple(
            o
            for o in self.orders.values()
            if o.status in {OrderLifecycleStatus.OPEN, OrderLifecycleStatus.PARTIALLY_FILLED}
            and (strategy_id is None or o.strategy_id == strategy_id)
        )
        return SnapshotBatch(
            route=route,
            account_id=self.account_id,
            strategy_scope=strategy_id,
            session_generation=1,
            observed_at_utc=datetime.now(UTC),
            items=items,
            complete=True,
            scope_complete=True,
            empty_result_proven=True,
        )

    def list_fills(
        self, route: str, *, strategy_id: str | None = None, cursor: str | None = None
    ) -> SnapshotBatch[FillSnapshot]:
        del cursor
        return SnapshotBatch(
            route=route,
            account_id=self.account_id,
            strategy_scope=strategy_id,
            session_generation=1,
            observed_at_utc=datetime.now(UTC),
            items=(),
            complete=True,
            scope_complete=True,
            empty_result_proven=True,
        )

    def get_order(
        self,
        route: str,
        symbol: str,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> OrderSnapshot | None:
        del route, symbol, order_id
        return self.orders.get(client_order_id or "")

    def place_order(self, route: str, request: OrderRequest) -> WriteOutcome:
        self.native_send_count += 1
        coid = request.client_order_id or f"coid-{self.native_send_count}"
        nid = NativeOrderIdentity(route=route, account_id=self.account_id, client_order_id=coid)
        if self.force_unknown_next:
            self.force_unknown_next = False
            return WriteOutcome(
                status=WriteStatus.EXECUTION_UNKNOWN,
                intent_id=coid,
                route=route,
                native_identity=nid,
                error_code="NETWORK_RESET_AFTER_SEND",
            )

        px = request.price or Decimal("100")
        snap = OrderSnapshot(
            route=route,
            account_id=self.account_id,
            symbol=request.symbol,
            order_id=f"{self.venue}-oid-{self.native_send_count}",
            client_order_id=coid,
            side=request.side,
            order_type=request.order_type,
            status=OrderLifecycleStatus.FILLED,
            quantity=request.quantity,
            filled_quantity=request.quantity,
            quantity_unit=request.quantity_unit,
            price=px,
            avg_fill_price=px,
            position_effect=request.position_effect,
            strategy_id=request.strategy_id,
        )
        self.orders[coid] = snap
        pos = PositionSnapshot(
            route=route,
            account_id=self.account_id,
            symbol=request.symbol,
            position_side="LONG" if request.side == OrderSide.BUY else "SHORT",
            quantity=request.quantity,
            quantity_unit=request.quantity_unit,
            avg_entry_price=px,
            strategy_id=request.strategy_id,
        )
        self.account_positions.append(pos)
        if request.strategy_id:
            self.strategy_positions.setdefault(request.strategy_id, []).append(pos)

        self._seq += 1
        self.events.append(
            StreamEventEnvelope(
                route=route,
                account_id=self.account_id,
                strategy_scope=request.strategy_id,
                session_generation=1,
                stream_epoch=self._epoch,
                sequence=self._seq,
                dedup_key=f"ord-{coid}",
                payload=snap,
            )
        )
        self._seq += 1
        self.events.append(
            StreamEventEnvelope(
                route=route,
                account_id=self.account_id,
                strategy_scope=request.strategy_id,
                session_generation=1,
                stream_epoch=self._epoch,
                sequence=self._seq,
                dedup_key=f"fill-{coid}",
                payload=FillSnapshot(
                    route=route,
                    account_id=self.account_id,
                    symbol=request.symbol,
                    fill_id=f"f-{self.native_send_count}",
                    order_id=snap.order_id,
                    client_order_id=coid,
                    side=request.side,
                    price=px,
                    quantity=request.quantity,
                    quantity_unit=request.quantity_unit,
                    strategy_id=request.strategy_id,
                ),
            )
        )
        return WriteOutcome(
            status=WriteStatus.SENT,
            intent_id=coid,
            route=route,
            native_identity=nid,
            order=snap,
        )

    def cancel_order(self, route: str, request: CancelOrderRequest) -> WriteOutcome:
        coid = request.client_order_id or "cancel-1"
        return WriteOutcome(
            status=WriteStatus.SENT,
            intent_id=coid,
            route=route,
            native_identity=NativeOrderIdentity(
                route=route, account_id=self.account_id, client_order_id=coid
            ),
        )

    def amend_order(self, route: str, request: object) -> WriteOutcome:
        del request
        return WriteOutcome(status=WriteStatus.SENT, intent_id="amend-1", route=route)

    def cancel_all_orders(
        self,
        route: str,
        *,
        symbol: str | None = None,
        strategy_id: str | None = None,
        scope: str = "strategy_only",
    ) -> tuple[WriteOutcome, ...]:
        del route, symbol, strategy_id, scope
        return ()

    def submit_close_plan(self, route: str, plan: ClosePlanRequest) -> CompositeOrderOutcome:
        # SHFE 2-leg split: CLOSE_TODAY (half) + CLOSE_YESTERDAY (remainder)
        half = (plan.total_quantity // Decimal("2")) or Decimal("1")
        rem = plan.total_quantity - half
        legs: list[ClosePlanLegOutcome] = []
        for idx, (eff, q) in enumerate(
            ((PositionEffect.CLOSE_TODAY, half), (PositionEffect.CLOSE_YESTERDAY, rem))
        ):
            if q <= 0:
                continue
            out = self.place_order(
                route,
                OrderRequest(
                    symbol=plan.symbol,
                    side=plan.side,
                    order_type=plan.order_type,
                    quantity=q,
                    quantity_unit=plan.quantity_unit,
                    price=plan.price,
                    position_effect=eff,
                    reduce_only=True,
                    client_order_id=f"{plan.strategy_id}-close-leg-{idx}",
                    strategy_id=plan.strategy_id,
                ),
            )
            legs.append(
                ClosePlanLegOutcome(
                    leg_index=idx,
                    position_effect=eff.value,
                    quantity=q,
                    outcome=out,
                )
            )
        return CompositeOrderOutcome(
            plan_id=f"plan-{plan.symbol}", route=route, legs=tuple(legs)
        )

    def poll_events(
        self,
        route: str,
        *,
        after_sequence: int = 0,
        expected_epoch: str | None = None,
        limit: int = 256,
    ) -> EventPage:
        del route, expected_epoch
        items = tuple(e for e in self.events if e.sequence > after_sequence)[:limit]
        next_seq = items[-1].sequence if items else after_sequence
        return EventPage(
            stream_epoch=self._epoch, events=items, next_after_sequence=next_seq
        )

    def ack_events(self, route: str, *, sequence: int, expected_epoch: str) -> None:
        del route
        self.acked_cursors.append((expected_epoch, sequence))

    def raw(self, route: str) -> dict[str, object]:
        return {"route": route}

    def close(self) -> None:
        return None


def test_bridge_module_budget_and_zero_forbidden_imports() -> None:
    bt_pkg = Path(bt.__file__).resolve().parent
    btapi_files = sorted(
        p for p in bt_pkg.rglob("*.py") if "btapi" in str(p.relative_to(bt_pkg)).lower()
    )
    assert len(btapi_files) <= 25
    total_loc = 0
    for p in btapi_files:
        lines = len(p.read_text(encoding="utf-8").splitlines())
        assert lines < 800, f"{p} exceeds 800 lines ({lines})"
        total_loc += lines
    assert total_loc <= 15_000

    # Whole package must have 0 bt_api_runtime imports and 0 private bt_api_py.* submodule imports
    forbidden_hits: list[str] = []
    for p in sorted(bt_pkg.rglob("*.py")):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    if a.name.startswith("bt_api_runtime") or a.name.startswith("bt_api_py."):
                        forbidden_hits.append(f"{p.name}:{node.lineno} import {a.name}")
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                if node.module.startswith("bt_api_runtime") or node.module.startswith(
                    "bt_api_py."
                ):
                    forbidden_hits.append(f"{p.name}:{node.lineno} from {node.module}")
    assert forbidden_hits == []


def test_orthogonal_dual_axis_modes_shadow_block_and_replay_cerebro() -> None:
    # 1. Backtest & Replay forbid write_enabled=True or external session_transport
    assert LiveSessionConfig(runtime_mode=RuntimeMode.BACKTEST).allows_external_writes is False
    assert LiveSessionConfig(runtime_mode=RuntimeMode.REPLAY).allows_external_writes is False
    with pytest.raises(LiveCompositionError):
        LiveSessionConfig(runtime_mode=RuntimeMode.BACKTEST, write_enabled=True)
    with pytest.raises(LiveCompositionError):
        LiveSessionConfig(
            runtime_mode=RuntimeMode.REPLAY, session_transport=SessionTransport.DIRECT
        )

    # 2. Live requires live_arm_confirmed=True when write_enabled=True
    with pytest.raises(LiveCompositionError):
        LiveSessionConfig(
            runtime_mode=RuntimeMode.LIVE,
            session_transport=SessionTransport.DIRECT,
            route="binance_spot",
            write_enabled=True,
            live_arm_confirmed=False,
        )

    # 3. Shadow hard-blocks ALL writes on both Direct and Gateway even if write_enabled=True passed
    backend = _DeterministicVenueBackend(
        venue="binance", market_type="spot", route="binance_spot", unit="base"
    )
    for transport_cls in (DirectBtApiStore, GatewayBtApiStore):
        st = (
            SessionTransport.DIRECT
            if transport_cls is DirectBtApiStore
            else SessionTransport.GATEWAY
        )
        store = transport_cls(
            session=backend,
            config=LiveSessionConfig(
                runtime_mode=RuntimeMode.SHADOW,
                session_transport=st,
                route="binance_spot",
                write_enabled=True,
            ),
        )
        broker = store.getbroker()
        with pytest.raises(ShadowWriteBlockedError):
            broker.buy(data="BTC-USDT", size=Decimal("1"), price=Decimal("60000"))
        assert backend.native_send_count == 0

    # 4. ReplayBtApiFeed runs deterministically inside Cerebro with 0 external session
    bars = backend.get_bars("binance_spot", "BTC-USDT", "1m")
    seen_closes: list[float] = []

    class _CaptureStrategy(bt.Strategy):
        def next(self) -> None:
            seen_closes.append(float(self.data.close[0]))

    cerebro = bt.Cerebro()
    cerebro.adddata(ReplayBtApiFeed(bars=bars, symbol="BTC-USDT", dataname="BTC-USDT"))
    cerebro.addstrategy(_CaptureStrategy)
    cerebro.run()
    assert seen_closes == [101.0, 103.0]


@pytest.mark.parametrize(
    ("venue", "market_type", "route", "symbol", "unit"),
    [
        ("binance", "spot", "binance_spot", "BTC-USDT", "base"),
        ("okx", "swap", "okx_swap", "ETH-USDT-SWAP", "contracts"),
        ("ctp", "futures", "ctp_sim", "rb2610", "lots"),
    ],
)
def test_full_trajectory_direct_vs_gateway_parity_across_binance_okx_and_ctp(
    tmp_path: Path,
    venue: str,
    market_type: str,
    route: str,
    symbol: str,
    unit: str,
) -> None:
    def _run_scenario(mode: str) -> tuple[list[dict[str, object]], float, float, int]:
        backend = _DeterministicVenueBackend(
            venue=venue, market_type=market_type, route=route, unit=unit
        )
        # Seed 5 units of external/manual position NOT owned by strategy "strat-alpha"
        backend.seed_external_unassigned_position(symbol, Decimal("5"), Decimal("98"))

        host: GatewaySessionHost | None = None
        stop_evt = threading.Event()
        worker: threading.Thread | None = None
        if mode == "direct":
            store = create_direct_store(
                backend,
                route=route,
                runtime_mode=RuntimeMode.PAPER,
                account_id=backend.account_id,
                strategy_id="strat-alpha",
                write_enabled=True,
                default_quantity_unit=unit,
                state_dir=tmp_path / f"state-direct-{venue}",
            )
            broker = DirectBtApiBroker(store=store)
            feed = DirectBtApiFeed(store=store, symbol=symbol, dataname=symbol)
        else:
            endpoint = f"inproc://bt-parity-{venue}"
            host = GatewaySessionHost.from_endpoint(
                endpoint,
                backend,  # type: ignore[arg-type]
                ledger_path=tmp_path / f"gw-{venue}.sqlite3",
            )

            def _serve() -> None:
                while not stop_evt.is_set():
                    host.serve_once(timeout_ms=20)

            worker = threading.Thread(target=_serve, daemon=True)
            worker.start()
            gw_session = GatewayTradingSession.connect(
                endpoint,
                strategy_id="strat-alpha",
            )
            store = create_gateway_store(
                gw_session,
                route=route,
                runtime_mode=RuntimeMode.PAPER,
                account_id=backend.account_id,
                strategy_id="strat-alpha",
                write_enabled=True,
                default_quantity_unit=unit,
                state_dir=tmp_path / f"state-gateway-{venue}",
            )
            broker = GatewayBtApiBroker(store=store)
            feed = GatewayBtApiFeed(store=store, symbol=symbol, dataname=symbol)
            with pytest.raises(CapabilityNotSupportedError):
                store.raw()

        try:
            broker.start()
            feed.start()
            # 1. Place open BUY order for 4 units
            rec = broker.buy(
                data=feed,
                size=Decimal("4"),
                price=Decimal("102"),
                exectype=Order.Limit,
                position_effect=PositionEffect.OPEN,
                client_order_id=f"coid-open-{venue}",
            )
            assert rec.bt_status == Order.Completed
            broker.next()

            # 2. For CTP SHFE futures, also verify multi-bucket submit_close_plan
            if venue == "ctp":
                close_res = broker.submit_close_plan(
                    feed,
                    is_buy=False,
                    size=Decimal("4"),
                    price=Decimal("103"),
                    quantity_unit="lots",
                )
                assert close_res.all_sent is True
                assert len(close_res.legs) == 2
                broker.next()

            # 3. Verify dual position semantics: account total includes external 5, strategy excludes it!
            acct_pos = broker.getposition(feed).size
            strat_pos = broker.get_strategy_position(feed).size

            # 4. Verify EXECUTION_UNKNOWN single-attempt safety (never auto-retries!)
            sends_before = backend.native_send_count
            backend.force_unknown_next = True
            unk_rec = broker.buy(
                data=feed,
                size=Decimal("2"),
                price=Decimal("101"),
                exectype=Order.Limit,
                position_effect=PositionEffect.OPEN,
                client_order_id=f"coid-unk-{venue}",
            )
            assert unk_rec.execution_unknown is True
            assert backend.native_send_count == sends_before + 1

            # 5. Verify StreamGapNotice freezes order entry until reconcile_after_gap()
            backend.inject_gap_notice()
            broker.next()
            assert store.order_entry_frozen is True
            with pytest.raises(LiveCompositionError):
                broker.buy(data=feed, size=Decimal("1"), price=Decimal("100"))
            store.reconcile_after_gap()
            assert store.order_entry_frozen is False

            return list(broker.event_trajectory), float(acct_pos), float(strat_pos), backend.native_send_count
        finally:
            broker.stop()
            stop_evt.set()
            if worker is not None:
                worker.join(timeout=2.0)
            if host is not None:
                host.close()

    direct_traj, direct_acct, direct_strat, direct_sends = _run_scenario("direct")
    gw_traj, gw_acct, gw_strat, gw_sends = _run_scenario("gateway")

    assert direct_traj == gw_traj
    assert direct_acct == gw_acct
    assert direct_strat == gw_strat
    assert direct_sends == gw_sends
    # Account total position has +5 unassigned vs strategy-scoped position
    assert abs(direct_acct - direct_strat - 5.0) < 1e-9
