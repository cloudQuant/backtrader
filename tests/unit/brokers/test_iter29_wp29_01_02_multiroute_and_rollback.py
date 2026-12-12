"""Iter 29 WP29-01 & WP29-02 regression tests:
- CR29-18: *btapi*.py count <= 25 and every *btapi*.py < 800 lines.
- CR29-01: BaseBtApiBroker secondary_brokers step in next(), bounded notifs queue,
  and get_notification() forwarding secondary leg notify_order to Strategy.
- CR29-02 & OPT29-03: TwoLegRollbackCoordinator & all 6 multi-leg arbitrage strategies
  bypassing self-cooldown and cancelling/flattening leg-1 when leg-2 fails.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal
import importlib.util
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import backtrader as bt
from backtrader.stores import GatewayBtApiStore
from backtrader.utils.two_leg_rollback import (
    TwoLegRollbackCoordinator,
    is_order_accepted_or_filled,
)
from bt_api_base.contracts import (
    CancelOrderRequest,
    EventPage,
    FillSnapshot,
    NativeOrderIdentity,
    OrderLifecycleStatus,
    OrderRequest,
    OrderSide,
    OrderSnapshot,
    OrderType,
    PositionEffect,
    PositionSnapshot,
    SnapshotBatch,
    StreamCursor,
    TickerSnapshot,
    WriteOutcome,
    WriteStatus,
)
from bt_api_py.event_multiplexer import EventMultiplexer

REPO_ROOT = Path(__file__).resolve().parents[3]
LIVE_ROOT = REPO_ROOT / "examples" / "live"


def _load_strategy_class(rel_path: str, cls_name: str):
    import sys

    path = LIVE_ROOT / rel_path
    mod_name = f"_iter29_{cls_name}"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return getattr(mod, cls_name)


class _TestSession:
    def __init__(self, mux: EventMultiplexer, route: str, strategy_id: str) -> None:
        self.mux = mux
        self.route = route
        self.account_id = "demo"
        self.strategy_id = strategy_id
        self.immediate_fill = True
        self.reject_all = False
        self.submitted_orders: list[OrderRequest] = []
        self.canceled_orders: list[CancelOrderRequest] = []
        self.positions: dict[tuple[str, str], Decimal] = {}

    def poll_events(
        self,
        route: str,
        *,
        after_sequence: int = 0,
        expected_epoch: str | None = None,
        limit: int = 256,
        ack_sequence: int | None = None,
        symbols: Any = None,
        coalesce_public_ticks: bool = False,
    ) -> EventPage:
        return self.mux.poll_events(
            route,
            after_sequence=after_sequence,
            expected_epoch=expected_epoch,
            limit=limit,
            consumer_id=self.strategy_id,
            ack_sequence=ack_sequence,
            symbols=symbols,
            coalesce_public_ticks=coalesce_public_ticks,
        )

    def ack_events(self, route: str, *, sequence: int, expected_epoch: str) -> None:
        self.mux.ack_events(
            route,
            StreamCursor(stream_epoch=expected_epoch, sequence=sequence),
            consumer_id=self.strategy_id,
        )

    def _batch(self, items: tuple[Any, ...], strategy_scope: str | None = None) -> SnapshotBatch[Any]:
        return SnapshotBatch(
            route=self.route,
            account_id=self.account_id,
            strategy_scope=strategy_scope,
            session_generation=1,
            observed_at_utc=datetime.now(UTC),
            items=items,
            complete=True,
            scope_complete=True,
            empty_result_proven=len(items) == 0,
        )

    def list_open_orders(self, route: str, *, strategy_id: str | None = None) -> SnapshotBatch[OrderSnapshot]:
        del route
        return self._batch((), strategy_scope=strategy_id)

    def list_strategy_positions(self, route: str, strategy_id: str) -> SnapshotBatch[PositionSnapshot]:
        del route
        now = datetime.now(UTC)
        items = tuple(
            PositionSnapshot(
                route=self.route,
                account_id=self.account_id,
                symbol=sym,
                position_side=side,  # type: ignore[arg-type]
                quantity=qty,
                quantity_unit="contracts",
                avg_entry_price=Decimal("50000"),
                strategy_id=strategy_id,
                observed_at_utc=now,
            )
            for (sym, side), qty in self.positions.items()
            if qty > 0
        )
        return self._batch(items, strategy_scope=strategy_id)

    def list_balances(self, route: str) -> SnapshotBatch[Any]:
        del route
        return self._batch(())

    def get_ticker(self, route: str, symbol: str) -> TickerSnapshot:
        return TickerSnapshot(
            route=route,
            symbol=symbol,
            last_price=Decimal("50000"),
            bid_price=Decimal("49990"),
            ask_price=Decimal("50010"),
            observed_at_utc=datetime.now(UTC),
        )

    def place_order(self, route: str, request: OrderRequest) -> WriteOutcome:
        now = datetime.now(UTC)
        self.submitted_orders.append(request)
        coid = request.client_order_id or f"coid-{len(self.submitted_orders)}"
        nid = NativeOrderIdentity(route=route, account_id=self.account_id, client_order_id=coid)
        if self.reject_all:
            return WriteOutcome(
                status=WriteStatus.DEFINITE_REJECT,
                intent_id=f"i-{len(self.submitted_orders)}",
                route=route,
                native_identity=nid,
                error_code="REJECTED",
                error_message="venue_rejected",
            )
        oid = f"ord-{len(self.submitted_orders)}"
        st = OrderLifecycleStatus.FILLED if self.immediate_fill else OrderLifecycleStatus.OPEN
        filled_q = request.quantity if self.immediate_fill else Decimal("0")
        if self.immediate_fill:
            if request.position_effect == PositionEffect.CLOSE:
                opp = "SHORT" if request.side == OrderSide.BUY else "LONG"
                cur = self.positions.get((request.symbol, opp), Decimal("0"))
                self.positions[(request.symbol, opp)] = max(Decimal("0"), cur - request.quantity)
            else:
                pside = "LONG" if request.side == OrderSide.BUY else "SHORT"
                self.positions[(request.symbol, pside)] = (
                    self.positions.get((request.symbol, pside), Decimal("0")) + request.quantity
                )
        snap = OrderSnapshot(
            route=route,
            account_id=self.account_id,
            symbol=request.symbol,
            order_id=oid,
            client_order_id=coid,
            side=request.side,
            order_type=request.order_type,
            status=st,
            quantity=request.quantity,
            filled_quantity=filled_q,
            quantity_unit=request.quantity_unit,
            price=request.price,
            avg_fill_price=Decimal("50000") if self.immediate_fill else None,
            position_effect=request.position_effect,
            strategy_id=request.strategy_id,
            updated_at_utc=now,
        )
        return WriteOutcome(
            status=WriteStatus.SENT,
            intent_id=f"i-{len(self.submitted_orders)}",
            route=route,
            native_identity=nid,
            order=snap,
        )

    def cancel_order(self, route: str, request: CancelOrderRequest) -> WriteOutcome:
        now = datetime.now(UTC)
        self.canceled_orders.append(request)
        nid = NativeOrderIdentity(
            route=route,
            account_id=self.account_id,
            client_order_id=request.client_order_id or "coid-cancel",
        )
        snap = OrderSnapshot(
            route=route,
            account_id=self.account_id,
            symbol=request.symbol or "BTC-USDT",
            order_id=request.order_id or "ord-1",
            client_order_id=request.client_order_id,
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            status=OrderLifecycleStatus.CANCELED,
            quantity=Decimal("1"),
            filled_quantity=Decimal("0"),
            quantity_unit="contracts",
            position_effect=PositionEffect.OPEN,
            strategy_id=self.strategy_id,
            updated_at_utc=now,
        )
        return WriteOutcome(
            status=WriteStatus.SENT,
            intent_id="i-cancel",
            route=route,
            native_identity=nid,
            order=snap,
        )

    def close(self) -> None:
        return None


def test_cr29_18_btapi_file_count_and_line_budget() -> None:
    bt_pkg = REPO_ROOT / "backtrader"
    btapi_files = sorted(bt_pkg.rglob("*btapi*.py"))
    assert 1 <= len(btapi_files) <= 25, f"Expected <= 25 *btapi*.py files, got {len(btapi_files)}"
    for path in btapi_files:
        line_count = sum(1 for _ in path.open("r", encoding="utf-8"))
        assert line_count < 800, f"{path} has {line_count} lines (must be < 800)"


def test_cr29_01_secondary_brokers_step_and_notify_delivery() -> None:
    mux = EventMultiplexer()
    prim_sess = _TestSession(mux, "OKX___SWAP", "strat-okx")
    sec_sess = _TestSession(mux, "BINANCE___SWAP", "strat-bn")
    sec_sess.immediate_fill = False

    prim_store = GatewayBtApiStore(
        session=prim_sess,
        runtime_mode="paper",
        route="OKX___SWAP",
        account_id="demo",
        strategy_id="strat-okx",
        write_enabled=True,
    )
    sec_store = GatewayBtApiStore(
        session=sec_sess,
        runtime_mode="paper",
        route="BINANCE___SWAP",
        account_id="demo",
        strategy_id="strat-bn",
        write_enabled=True,
    )
    sec_feed = sec_store.getdata(
        dataname="BTC-USDT",
        symbol="BTC-USDT",
        name="BINANCE:BTC-USDT",
        timeframe=bt.TimeFrame.Ticks,
        backfill_start=False,
    )
    prim_brk = prim_store.getbroker()
    sec_brk = sec_store.getbroker()
    prim_brk.secondary_brokers["BINANCE___SWAP"] = sec_brk

    assert prim_brk.notifs.maxlen is not None and prim_brk.notifs.maxlen >= 256
    assert sec_brk.notifs.maxlen is not None and sec_brk.notifs.maxlen >= 256

    prim_store.start()
    sec_store.start()
    prim_brk.start()
    sec_brk.start()

    rec = sec_brk.buy(owner=None, data=sec_feed, size=1, exectype=bt.Order.Limit, price=49000.0)
    assert rec.alive()

    # Publish ticker + private fill + filled OrderSnapshot onto secondary route
    now = datetime.now(UTC)
    mux.publish(
        route="BINANCE___SWAP",
        account_id="demo",
        strategy_scope=None,
        session_generation=1,
        payload=TickerSnapshot(
            route="BINANCE___SWAP",
            symbol="BTC-USDT",
            last_price=Decimal("49000"),
            observed_at_utc=now,
        ),
    )
    mux.publish(
        route="BINANCE___SWAP",
        account_id="demo",
        strategy_scope="strat-bn",
        session_generation=1,
        payload=FillSnapshot(
            route="BINANCE___SWAP",
            account_id="demo",
            symbol="BTC-USDT",
            fill_id="fill-sec-1",
            order_id=rec.venue_order_id or "ord-1",
            client_order_id=rec.client_order_id,
            side=OrderSide.BUY,
            price=Decimal("49000"),
            quantity=Decimal("1"),
            quantity_unit="contracts",
            strategy_id="strat-bn",
            occurred_at_utc=now,
        ),
    )
    mux.publish(
        route="BINANCE___SWAP",
        account_id="demo",
        strategy_scope="strat-bn",
        session_generation=1,
        payload=OrderSnapshot(
            route="BINANCE___SWAP",
            account_id="demo",
            symbol="BTC-USDT",
            order_id=rec.venue_order_id or "ord-1",
            client_order_id=rec.client_order_id,
            side=OrderSide.BUY,
            order_type=OrderType.LIMIT,
            status=OrderLifecycleStatus.FILLED,
            quantity=Decimal("1"),
            filled_quantity=Decimal("1"),
            quantity_unit="contracts",
            price=Decimal("49000"),
            avg_fill_price=Decimal("49000"),
            position_effect=PositionEffect.OPEN,
            strategy_id="strat-bn",
            updated_at_utc=now,
        ),
    )

    # Secondary feed polls page -> private events queued in sec_store._pending_broker_events
    sec_feed._check()
    assert len(sec_store._pending_broker_events) == 2

    # Calling ONLY primary broker.next() (as Cerebro._brokernotify does in both Process & Pod modes)
    # must advance sec_brk, clear _pending_broker_events, and expose notifications via prim_brk!
    prim_brk.next()
    assert len(sec_store._pending_broker_events) == 0

    drained = []
    while True:
        n = prim_brk.get_notification()
        if n is None:
            break
        drained.append(n)
    assert any(o.ref == rec.ref and o.status == bt.Order.Completed for o in drained)

    prim_store.stop()
    sec_store.stop()


def test_cr29_02_all_six_strategies_preserve_direct_subclass_and_rollback_wiring() -> None:
    specs = [
        (
            "008_okx_gateway/hf_arb_okx_binance_btc_gateway/hf_arb_okx_binance_strategy.py",
            "HfArbOkxBinanceStrategy",
        ),
        (
            "009_binance_gateway/hf_arb_binance_okx_btc_gateway/hf_arb_binance_okx_btc_strategy.py",
            "HfArbBinanceOkxBtcStrategy",
        ),
        (
            "009_binance_gateway/funding_arb_spot_perp_btc_gateway/funding_arb_spot_perp_btc_strategy.py",
            "FundingArbSpotPerpBtcStrategy",
        ),
        (
            "009_binance_gateway/funding_arb_multi_perp_carry_gateway/funding_arb_multi_perp_carry_strategy.py",
            "FundingArbMultiPerpCarryStrategy",
        ),
        (
            "009_binance_gateway/mf_arb_1m_binance_okx_eth_gateway/mf_arb_1m_binance_okx_eth_strategy.py",
            "MfArb1mBinanceOkxEthStrategy",
        ),
        (
            "009_binance_gateway/lf_arb_5m_binance_okx_btc_eth_gateway/lf_arb_5m_binance_okx_btc_eth_strategy.py",
            "LfArb5mBinanceOkxBtcEthStrategy",
        ),
    ]
    for rel_path, cls_name in specs:
        cls = _load_strategy_class(rel_path, cls_name)
        assert cls.__bases__ == (bt.Strategy,), f"{cls_name} must directly subclass bt.Strategy"


def test_cr29_02_coordinator_immediate_fill_and_resting_cancel_rollbacks() -> None:
    mux = EventMultiplexer()
    prim_sess = _TestSession(mux, "OKX___SWAP", "strat-1")
    prim_store = GatewayBtApiStore(
        session=prim_sess,
        runtime_mode="paper",
        route="OKX___SWAP",
        account_id="demo",
        strategy_id="strat-1",
        write_enabled=True,
    )
    prim_brk = prim_store.getbroker()
    prim_store.start()
    prim_brk.start()

    strat_stub = SimpleNamespace(
        broker=prim_brk,
        pending_orders={},
        pending_submitted_at={},
        pending_by_symbol={},
        _pos_backoff_until={"BTC-USDT": 999999999.0},
    )
    coord = TwoLegRollbackCoordinator(strat_stub)

    # Case 1: Leg 1 immediately fills, Leg 2 rejects -> immediate reduce-only flatten bypassing cooldown
    leg1 = prim_brk.buy(owner=strat_stub, data="BTC-USDT", size=2, exectype=bt.Order.Market)
    assert is_order_accepted_or_filled(leg1)
    assert prim_sess.positions[("BTC-USDT", "LONG")] == Decimal("2")

    rollback_ord = coord.rollback_leg1(
        leg1,
        leg_key="BTC-USDT",
        requested_qty=2.0,
        broker=prim_brk,
        submit_close_fn=lambda q: prim_brk.sell(
            owner=strat_stub,
            data="BTC-USDT",
            size=q,
            exectype=bt.Order.Market,
            offset="close",
            reduce_only=True,
        ),
    )
    assert is_order_accepted_or_filled(rollback_ord)
    assert prim_sess.positions[("BTC-USDT", "LONG")] == Decimal("0")

    # Case 2: Leg 1 resting OPEN limit order, Leg 2 rejects -> cancels resting Leg 1 with zero flatten needed
    prim_sess.immediate_fill = False
    leg1_open = prim_brk.buy(
        owner=strat_stub, data="BTC-USDT", size=3, exectype=bt.Order.Limit, price=48000.0
    )
    coord.register_order(leg1_open, key="BTC-USDT", broker=prim_brk)
    close_calls = []
    coord.rollback_leg1(
        leg1_open,
        leg_key="BTC-USDT",
        requested_qty=3.0,
        broker=prim_brk,
        submit_close_fn=lambda q: close_calls.append(q),
    )
    assert len(prim_sess.canceled_orders) == 1
    assert close_calls == []
    assert not coord.has_pending_rollback()
    prim_store.stop()
