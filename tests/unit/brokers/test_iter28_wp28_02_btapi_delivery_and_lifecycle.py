"""Iteration 28 WP28-02 regression tests: CR28-01, CR28-26, CR28-27."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import backtrader as bt
import pytest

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
    RiskAdmissionDecision,
    SnapshotBatch,
    StreamCursor,
    StreamEventEnvelope,
    TickerSnapshot,
    WriteOutcome,
    WriteStatus,
)
from bt_api_py.event_multiplexer import EventMultiplexer

from backtrader.stores import GatewayBtApiStore


class _MuxSessionAdapter:
    """In-memory UnifiedTradingSessionProtocol backed by real EventMultiplexer."""

    def __init__(self, mux: EventMultiplexer, route: str = "OKX___SWAP", account_id: str = "okx-demo") -> None:
        self.mux = mux
        self.route = route
        self.account_id = account_id
        self.ack_calls: list[tuple[str, int, str]] = []
        self.poll_ack_seqs: list[int | None] = []
        self.fail_next_ack = False
        self.place_outcome: WriteOutcome | None = None
        self.place_exc: Exception | None = None
        self.cancel_outcome: WriteOutcome | None = None
        self.open_orders: tuple[OrderSnapshot, ...] = ()
        self.latest_ticker: TickerSnapshot | None = None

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
        self.poll_ack_seqs.append(ack_sequence)
        return self.mux.poll_events(
            route,
            after_sequence=after_sequence,
            expected_epoch=expected_epoch,
            limit=limit,
            consumer_id="strat-1",
            ack_sequence=ack_sequence,
            symbols=symbols,
            coalesce_public_ticks=coalesce_public_ticks,
        )

    def ack_events(self, route: str, *, sequence: int, expected_epoch: str) -> None:
        if self.fail_next_ack:
            self.fail_next_ack = False
            raise TimeoutError("simulated_ack_timeout")
        self.ack_calls.append((route, sequence, expected_epoch))
        self.mux.ack_events(
            route,
            StreamCursor(stream_epoch=expected_epoch, sequence=sequence),
            consumer_id="strat-1",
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
        return self._batch(self.open_orders, strategy_scope=strategy_id)

    def list_strategy_positions(self, route: str, strategy_id: str) -> SnapshotBatch[Any]:
        del route
        return self._batch((), strategy_scope=strategy_id)

    def list_balances(self, route: str) -> SnapshotBatch[Any]:
        del route
        return self._batch(())

    def get_ticker(self, route: str, symbol: str) -> TickerSnapshot:
        del route, symbol
        if self.latest_ticker is None:
            raise RuntimeError("no_ticker")
        return self.latest_ticker

    def place_order(self, route: str, request: OrderRequest) -> WriteOutcome:
        del route
        if self.place_exc is not None:
            raise self.place_exc
        assert self.place_outcome is not None
        return self.place_outcome

    def cancel_order(self, route: str, request: CancelOrderRequest) -> WriteOutcome:
        del route, request
        assert self.cancel_outcome is not None
        return self.cancel_outcome

    def close(self) -> None:
        return None


class _RecordingRiskPort:
    def __init__(self) -> None:
        self.reserved: list[tuple[str, Decimal | None]] = []
        self.released: list[tuple[str, WriteStatus]] = []
        self.settled: list[str] = []
        self._seq = 0

    def reserve_order(
        self,
        *,
        route: str,
        account_id: str,
        strategy_id: str | None,
        intent_id: str,
        payload_sha256: str,
        notional_estimate: Decimal | None = None,
    ) -> RiskAdmissionDecision:
        del route, account_id, strategy_id, payload_sha256
        self._seq += 1
        rid = f"rsv-{self._seq}"
        self.reserved.append((intent_id, notional_estimate))
        return RiskAdmissionDecision(allowed=True, reservation_id=rid)

    def release_reservation(self, reservation_id: str, *, status: WriteStatus) -> bool:
        self.released.append((reservation_id, status))
        return True

    def settle_reservation(self, reservation_id: str) -> bool:
        self.settled.append(reservation_id)
        return True

    def settle_by_intent(self, intent_id: str) -> list[str]:
        self.settled.append(intent_id)
        return [intent_id]


def _make_fill(coid: str = "strat-1-ord-1", fill_id: str = "fill-1") -> FillSnapshot:
    return FillSnapshot(
        route="OKX___SWAP",
        account_id="okx-demo",
        symbol="BTC-USDT",
        fill_id=fill_id,
        order_id="ord-1",
        client_order_id=coid,
        side=OrderSide.BUY,
        quantity=Decimal("1"),
        quantity_unit="contracts",
        price=Decimal("96000"),
        fee=Decimal("0.5"),
        fee_currency="USDT",
        strategy_id="strat-1",
        occurred_at_utc=datetime.now(UTC),
    )


def _make_ticker(px: str = "96000", ts: datetime | None = None) -> TickerSnapshot:
    return TickerSnapshot(
        route="OKX___SWAP",
        symbol="BTC-USDT",
        last_price=Decimal(px),
        bid_price=Decimal(px),
        ask_price=Decimal(px),
        bid_size=Decimal("5"),
        observed_at_utc=ts or datetime.now(UTC),
    )


def test_cr28_01_feed_first_and_broker_first_both_deliver_private_fill_and_respect_ack_cursor(tmp_path: Path) -> None:
    """CR28-01: same page (ticker 1, fill 2) projects FILL_EVENT=1 in BOTH Feed-first and Broker-first orders."""
    for order_mode in ("feed_first", "broker_first"):
        mux = EventMultiplexer()
        sess = _MuxSessionAdapter(mux)
        state_dir = tmp_path / order_mode
        store = GatewayBtApiStore(
            session=sess,
            runtime_mode="paper",
            route="OKX___SWAP",
            account_id="okx-demo",
            strategy_id="strat-1",
            write_enabled=True,
            state_dir=str(state_dir),
        )
        feed = store.getdata(dataname="BTC-USDT", symbol="BTC-USDT", timeframe=bt.TimeFrame.Ticks, backfill_start=False)
        broker = store.getbroker()
        store.start()
        broker.start()

        mux.publish(route="OKX___SWAP", account_id="okx-demo", strategy_scope=None, session_generation=1, payload=_make_ticker())
        mux.publish(route="OKX___SWAP", account_id="okx-demo", strategy_scope="strat-1", session_generation=1, payload=_make_fill())

        if order_mode == "feed_first":
            feed._check()
            # Before Broker runs, Fill(2) must NOT be ACKed or persisted past seq 1!
            assert store._acked_sequence <= 1
            if store._state is not None:
                _, disk_seq = store._state.load_cursor()
                assert disk_seq <= 1
            broker.next()
        else:
            broker.next()
            feed._check()

        fills = [e for e in broker.event_trajectory if e.get("kind") == "FILL_EVENT"]
        assert len(fills) == 1, f"{order_mode}: expected 1 FILL_EVENT, got {fills}"
        assert store._acked_sequence == 2
        assert store._state is not None
        _, disk_seq = store._state.load_cursor()
        assert disk_seq == 2
        store.stop()


def test_cr28_01_crash_before_projection_and_ack_timeout_replay_idempotency(tmp_path: Path) -> None:
    """CR28-01: crash before broker commit replays fill on restart; ACK timeout replay projects exactly once."""
    mux = EventMultiplexer()
    sess = _MuxSessionAdapter(mux)
    state_dir = tmp_path / "crash_recovery"

    mux.publish(route="OKX___SWAP", account_id="okx-demo", strategy_scope=None, session_generation=1, payload=_make_ticker())
    mux.publish(route="OKX___SWAP", account_id="okx-demo", strategy_scope="strat-1", session_generation=1, payload=_make_fill(fill_id="fill-crash-1"))

    # Instance 1: Feed polls page [1, 2], then crashes BEFORE Broker.next() runs
    store1 = GatewayBtApiStore(
        session=sess, runtime_mode="paper", route="OKX___SWAP", account_id="okx-demo",
        strategy_id="strat-1", write_enabled=True, state_dir=str(state_dir),
    )
    feed1 = store1.getdata(dataname="BTC-USDT", symbol="BTC-USDT", timeframe=bt.TimeFrame.Ticks, backfill_start=False)
    store1.start()
    feed1._check()
    # Crash (no broker.next, no commit): stop() must ALSO NOT cross pending seq 2!
    store1.stop()
    assert store1._acked_sequence <= 1

    # Instance 2 restarts from same state_dir with ACK timeout on first commit -> replays cleanly
    sess.fail_next_ack = True
    store2 = GatewayBtApiStore(
        session=sess, runtime_mode="paper", route="OKX___SWAP", account_id="okx-demo",
        strategy_id="strat-1", write_enabled=True, state_dir=str(state_dir),
    )
    broker2 = store2.getbroker()
    store2.start()
    broker2.start()
    broker2.next()
    fills_after_first = [e for e in broker2.event_trajectory if e.get("kind") == "FILL_EVENT"]
    assert len(fills_after_first) == 1

    # Replay the exact same fill_id again -> idempotent (still 1 FILL_EVENT)
    mux.publish(route="OKX___SWAP", account_id="okx-demo", strategy_scope="strat-1", session_generation=1, payload=_make_fill(fill_id="fill-crash-1"))
    broker2.next()
    fills_after_replay = [e for e in broker2.event_trajectory if e.get("kind") == "FILL_EVENT"]
    assert len(fills_after_replay) == 1
    store2.stop()


def test_cr28_26_late_tick_does_not_corrupt_newer_bar_bucket() -> None:
    """CR28-26: an out-of-order tick from the previous minute must never mutate the active newer bar."""
    mux = EventMultiplexer()
    sess = _MuxSessionAdapter(mux)
    store = GatewayBtApiStore(
        session=sess, runtime_mode="paper", route="OKX___SWAP", account_id="okx-demo",
        strategy_id="strat-1", write_enabled=False,
    )
    feed = store.getdata(dataname="BTC-USDT", symbol="BTC-USDT", timeframe=bt.TimeFrame.Minutes, compression=1, backfill_start=False)

    t_cur = datetime(2026, 12, 10, 10, 5, 10, tzinfo=UTC)
    t_old = t_cur - timedelta(minutes=1)
    feed.push_market_payload(_make_ticker("100", ts=t_cur))
    assert feed._active_bucket is not None
    assert feed._active_bucket["low"] == Decimal("100")
    assert feed._active_bucket["close"] == Decimal("100")

    # Late tick from previous minute with price 70 must be dropped
    feed.push_market_payload(_make_ticker("70", ts=t_old))
    assert feed._active_bucket["low"] == Decimal("100")
    assert feed._active_bucket["close"] == Decimal("100")


def test_cr28_27_restored_order_ref_no_collision_submit_exc_release_and_cancel_not_premature() -> None:
    """CR28-27: restored bt_ref never collides with new orders; submit exc settles risk; cancel SENT stays alive."""
    mux = EventMultiplexer()
    sess = _MuxSessionAdapter(mux)
    now = datetime.now(UTC)
    sess.open_orders = (
        OrderSnapshot(
            route="OKX___SWAP", account_id="okx-demo", order_id="v-1", client_order_id="restored-1",
            symbol="BTC-USDT", side=OrderSide.BUY, order_type=OrderType.LIMIT, status=OrderLifecycleStatus.OPEN,
            quantity=Decimal("1"), quantity_unit="contracts", filled_quantity=Decimal("0"),
            price=Decimal("95000"), avg_fill_price=None, position_effect=PositionEffect.OPEN,
            strategy_id="strat-1", updated_at_utc=now,
        ),
        OrderSnapshot(
            route="OKX___SWAP", account_id="okx-demo", order_id="v-2", client_order_id="restored-2",
            symbol="BTC-USDT", side=OrderSide.BUY, order_type=OrderType.LIMIT, status=OrderLifecycleStatus.OPEN,
            quantity=Decimal("1"), quantity_unit="contracts", filled_quantity=Decimal("0"),
            price=Decimal("94000"), avg_fill_price=None, position_effect=PositionEffect.OPEN,
            strategy_id="strat-1", updated_at_utc=now,
        ),
    )
    risk = _RecordingRiskPort()
    store = GatewayBtApiStore(
        session=sess, runtime_mode="paper", route="OKX___SWAP", account_id="okx-demo",
        strategy_id="strat-1", write_enabled=True,
    )
    broker = store.getbroker(risk_port=risk)
    store.start()
    broker.start()

    restored_refs = [r.bt_ref for r in broker._restored_orders]
    assert len(set(restored_refs)) == 2

    # 1) Submit new order -> bt_ref must not collide with restored orders; notional estimated from ticker
    sess.latest_ticker = _make_ticker("96000")
    sess.place_outcome = WriteOutcome(
        status=WriteStatus.SENT,
        intent_id="i-new",
        route="OKX___SWAP",
        native_identity=NativeOrderIdentity(route="OKX___SWAP", account_id="okx-demo", client_order_id="strat-1-ord-3"),
        order=OrderSnapshot(
            route="OKX___SWAP", account_id="okx-demo", order_id="v-3", client_order_id="strat-1-ord-3",
            symbol="BTC-USDT", side=OrderSide.BUY, order_type=OrderType.MARKET, status=OrderLifecycleStatus.OPEN,
            quantity=Decimal("2"), quantity_unit="contracts", filled_quantity=Decimal("0"),
            price=None, avg_fill_price=None, position_effect=PositionEffect.OPEN,
            strategy_id="strat-1", updated_at_utc=now,
        ),
    )
    rec_new = broker.buy(owner=None, data="BTC-USDT", size=2, exectype=bt.Order.Market)
    assert rec_new.bt_ref not in restored_refs
    assert all(r in broker._records_by_ref for r in restored_refs)
    assert broker._records_by_ref[rec_new.bt_ref] is rec_new
    # Market-order notional resolved from ticker (CR28-05)
    assert risk.reserved[-1][1] == Decimal("192000")

    # 2) Cancel returns SENT without terminal OrderSnapshot -> must NOT prematurely mark Canceled or settle risk!
    sess.cancel_outcome = WriteOutcome(
        status=WriteStatus.SENT,
        intent_id="i-cancel",
        route="OKX___SWAP",
        native_identity=NativeOrderIdentity(route="OKX___SWAP", account_id="okx-demo", client_order_id=rec_new.client_order_id),
        order=None,
    )
    broker.cancel(rec_new)
    assert rec_new.alive() is True
    assert rec_new.info.get("cancel_requested") is True
    assert risk.settled == []

    # 3) Authoritative terminal OrderSnapshot(CANCELED) arrives via stream -> now transitions & settles once
    mux.publish(
        route="OKX___SWAP", account_id="okx-demo", strategy_scope="strat-1", session_generation=1,
        payload=OrderSnapshot(
            route="OKX___SWAP", account_id="okx-demo", order_id="v-3", client_order_id=rec_new.client_order_id,
            symbol="BTC-USDT", side=OrderSide.BUY, order_type=OrderType.MARKET, status=OrderLifecycleStatus.CANCELED,
            quantity=Decimal("2"), quantity_unit="contracts", filled_quantity=Decimal("0"),
            price=None, avg_fill_price=None, position_effect=PositionEffect.OPEN,
            strategy_id="strat-1", updated_at_utc=now,
        ),
    )
    broker.next()
    assert rec_new.bt_status == bt.Order.Canceled
    assert len(risk.settled) == 1

    # 4) place_order raising ambiguous runtime error freezes reservation as EXECUTION_UNKNOWN
    sess.place_exc = TimeoutError("rpc_timeout_after_send")
    with pytest.raises(TimeoutError):
        broker.buy(owner=None, data="BTC-USDT", size=1, price=96000, exectype=bt.Order.Limit)
    assert risk.released[-1][1] == WriteStatus.EXECUTION_UNKNOWN

    # 5) place_order raising definite pre-send ValueError releases as DEFINITE_REJECT
    sess.place_exc = ValueError("bad_symbol")
    with pytest.raises(ValueError):
        broker.buy(owner=None, data="BTC-USDT", size=1, price=96000, exectype=bt.Order.Limit)
    assert risk.released[-1][1] == WriteStatus.DEFINITE_REJECT
    store.stop()
