"""Iteration 25 regression tests for BUG-25-02 (warmup -> LIVE gate) and BUG-25-05 (Trade notional value)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

import backtrader as bt
from backtrader.brokers import DirectBtApiBroker
from backtrader.feeds.btapifeed import BtApiFeed
from backtrader.feeds import ReplayBtApiFeed
from backtrader.observers.trade_logger import TradeLogger
from backtrader.order import Order
from backtrader.stores.btapistore import RuntimeMode, create_direct_store
from bt_api_base.contracts import (
    AccountSummary,
    BarSnapshot,
    EventPage,
    InstrumentId,
    InstrumentSpec,
    NativeOrderIdentity,
    OrderLifecycleStatus,
    OrderRequest,
    OrderSnapshot,
    PositionSnapshot,
    SnapshotBatch,
    StreamEventEnvelope,
    TickerSnapshot,
    WriteOutcome,
    WriteStatus,
)


class _Iter25StubSession:
    def __init__(self, warmup_bars: tuple[BarSnapshot, ...] = ()) -> None:
        self.warmup_bars = warmup_bars
        self.last_get_bars_tf: str | None = None
        self.placed_orders: list[OrderRequest] = []
        self.events: list[StreamEventEnvelope] = []

    def get_account_summary(self, route: str) -> AccountSummary:
        return AccountSummary(
            route=route,
            account_id="acct-1",
            valuation_currency="USDT",
            equity=Decimal("100000"),
            available_margin=Decimal("90000"),
            used_margin=Decimal("10000"),
        )

    def get_instrument_spec(self, route: str, symbol: str) -> InstrumentSpec:
        del route
        return InstrumentSpec(
            instrument_id=InstrumentId(
                venue="okx",
                market_type="swap",
                canonical_symbol=symbol,
                native_symbol=symbol,
            ),
            native_quantity_unit="contracts",
            tick_size=Decimal("0.1"),
            lot_size=Decimal("1"),
            min_qty=Decimal("1"),
            contract_multiplier=Decimal("0.01"),
        )

    def get_bars(
        self, route: str, symbol: str, timeframe: str, *, limit: int = 100
    ) -> tuple[BarSnapshot, ...]:
        del route, symbol, limit
        self.last_get_bars_tf = timeframe
        return self.warmup_bars

    def get_ticker(self, route: str, symbol: str) -> TickerSnapshot:
        return TickerSnapshot(
            route=route,
            symbol=symbol,
            last_price=Decimal("96602.9"),
            bid_price=Decimal("96602.8"),
            ask_price=Decimal("96603.0"),
            observed_at_utc=datetime.now(UTC),
        )

    def list_strategy_positions(
        self, route: str, strategy_id: str
    ) -> SnapshotBatch[PositionSnapshot]:
        return SnapshotBatch(
            route=route,
            account_id="acct-1",
            strategy_scope=strategy_id,
            session_generation=1,
            observed_at_utc=datetime.now(UTC),
            items=(),
            complete=True,
            scope_complete=True,
            empty_result_proven=True,
        )

    def list_open_orders(
        self, route: str, *, strategy_id: str | None = None
    ) -> SnapshotBatch[OrderSnapshot]:
        return SnapshotBatch(
            route=route,
            account_id="acct-1",
            strategy_scope=strategy_id,
            session_generation=1,
            observed_at_utc=datetime.now(UTC),
            items=(),
            complete=True,
            scope_complete=True,
            empty_result_proven=True,
        )

    def place_order(self, route: str, request: OrderRequest) -> WriteOutcome:
        self.placed_orders.append(request)
        coid = request.client_order_id or "c-1"
        px = request.price or Decimal("96602.9")
        snap = OrderSnapshot(
            route=route,
            account_id="acct-1",
            symbol=request.symbol,
            order_id=f"oid-{coid}",
            client_order_id=coid,
            side=request.side,
            order_type=request.order_type,
            status=OrderLifecycleStatus.FILLED,
            quantity=request.quantity,
            filled_quantity=request.quantity,
            quantity_unit=request.quantity_unit,
            price=px,
            avg_fill_price=px,
            strategy_id=request.strategy_id,
        )
        return WriteOutcome(
            status=WriteStatus.SENT,
            intent_id=coid,
            route=route,
            native_identity=NativeOrderIdentity(
                route=route, account_id="acct-1", client_order_id=coid
            ),
            order=snap,
        )

    def poll_events(
        self,
        route: str,
        *,
        after_sequence: int = 0,
        expected_epoch: str | None = None,
        limit: int = 256,
    ) -> EventPage:
        del route, expected_epoch, limit
        items = tuple(e for e in self.events if e.sequence > after_sequence)
        next_seq = items[-1].sequence if items else after_sequence
        return EventPage(stream_epoch="ep-1", events=items, next_after_sequence=next_seq)

    def ack_events(self, route: str, *, sequence: int, expected_epoch: str) -> None:
        del route, sequence, expected_epoch

    def close(self) -> None:
        return None


def test_bug25_02_warmup_bars_suppress_live_status_and_block_warmup_orders(
    tmp_path: Path,
) -> None:
    t0 = datetime(2026, 12, 9, 1, 0, 0, tzinfo=UTC)
    warmup_bars = tuple(
        BarSnapshot(
            route="CTP___FUTURE",
            symbol="rb2505",
            timeframe="5s",
            open_time_utc=t0 + timedelta(seconds=5 * i),
            open=Decimal("3350") + Decimal(i),
            high=Decimal("3352") + Decimal(i),
            low=Decimal("3349") + Decimal(i),
            close=Decimal("3351") + Decimal(i),
            volume=Decimal("10"),
        )
        for i in range(3)
    )
    session = _Iter25StubSession(warmup_bars=warmup_bars)
    store = create_direct_store(
        session,
        route="CTP___FUTURE",
        runtime_mode=RuntimeMode.PAPER,
        account_id="acct-1",
        strategy_id="strat-warmup",
        write_enabled=True,
        default_quantity_unit="lots",
        state_dir=tmp_path / "state",
    )
    broker = DirectBtApiBroker(store=store)
    feed = BtApiFeed(
        store=store,
        symbol="rb2505",
        dataname="rb2505",
        timeframe=bt.TimeFrame.Seconds,
        compression=5,
        backfill_start=True,
        backfill_limit=30,
        prime_live_ticker=True,
    )
    feed._start()
    broker.start()

    # Auto-derived "5s" timeframe_label from TimeFrame.Seconds + compression=5
    assert session.last_get_bars_tf == "5s"
    assert feed._in_warmup is True
    assert feed._live_notified is False

    # Load all 3 warmup bars: _in_warmup stays True and LIVE is NOT notified yet
    for idx in range(3):
        assert feed.load() is True
        assert feed._in_warmup is True
        assert feed._live_notified is False
        if idx == 0:
            with pytest.raises(RuntimeError, match="WARMUP_ORDER_BLOCKED"):
                broker.buy(owner=None, data=feed, size=1, price=3351.0)
    assert len(session.placed_orders) == 0

    # Once the warmup queue drains on the next _load() poll, _in_warmup clears and LIVE fires!
    assert feed.load() is None
    assert feed._in_warmup is False
    assert feed._live_notified is True
    notifs = [status for status, _, _ in feed.get_notifications()]
    assert BtApiFeed.LIVE in notifs

    # Live order submission succeeds immediately after warmup finishes
    rec = broker.buy(owner=None, data=feed, size=1, price=3355.0)
    assert rec.bt_status == Order.Completed
    assert len(session.placed_orders) == 1


def test_bug25_05_trade_notional_value_honors_contract_multiplier_with_unit_margin(
    tmp_path: Path,
) -> None:
    session = _Iter25StubSession()
    store = create_direct_store(
        session,
        route="OKX___SWAP",
        runtime_mode=RuntimeMode.PAPER,
        account_id="acct-1",
        strategy_id="strat-val",
        write_enabled=True,
        default_quantity_unit="contracts",
        state_dir=tmp_path / "state",
    )
    broker = DirectBtApiBroker(store=store)
    broker.setcommission(commission=0.0005, margin=1.0, mult=0.01, name="BTC-USDT")

    t0 = datetime(2026, 12, 9, 2, 0, tzinfo=UTC)
    bars = (
        BarSnapshot(
            route="OKX___SWAP",
            symbol="BTC-USDT",
            timeframe="1m",
            open_time_utc=t0,
            open=Decimal("96602.9"),
            high=Decimal("96610.0"),
            low=Decimal("96590.0"),
            close=Decimal("96602.9"),
            volume=Decimal("50"),
        ),
        BarSnapshot(
            route="OKX___SWAP",
            symbol="BTC-USDT",
            timeframe="1m",
            open_time_utc=t0 + timedelta(minutes=1),
            open=Decimal("96702.9"),
            high=Decimal("96710.0"),
            low=Decimal("96690.0"),
            close=Decimal("96702.9"),
            volume=Decimal("50"),
        ),
    )

    trade_values: list[float] = []

    class _NotionalStrategy(bt.Strategy):
        def next(self) -> None:
            if len(self) == 1:
                self.buy(size=1, price=96602.9, exectype=Order.Limit, client_order_id="btc-1")

        def notify_trade(self, trade: bt.Trade) -> None:
            trade_values.append(float(trade.value))

    log_dir = tmp_path / "logs"
    cerebro = bt.Cerebro(stdstats=False)
    cerebro.setbroker(broker)
    cerebro.adddata(
        ReplayBtApiFeed(bars=bars, symbol="BTC-USDT", dataname="BTC-USDT"),
        name="BTC-USDT",
    )
    cerebro.addstrategy(_NotionalStrategy)
    cerebro.addobserver(TradeLogger, log_dir=str(log_dir))
    cerebro.run()

    # True notional = 1 contract * 96602.9 * 0.01 = 966.029 USDT (NOT 0.01 margin placeholder!)
    assert trade_values
    assert abs(trade_values[0] - 966.029) < 1e-6
    trade_rows = [
        json.loads(line)
        for line in (log_dir / "trade.log").read_text(encoding="utf-8").splitlines()
    ]
    assert trade_rows
    assert abs(float(trade_rows[0]["value"]) - 966.029) < 1e-6
