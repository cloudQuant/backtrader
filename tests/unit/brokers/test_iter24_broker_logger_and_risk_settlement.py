"""Iteration 24 regression tests for BtApiBroker, TradeLogger, and Risk settlement."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import backtrader as bt
from backtrader.brokers import DirectBtApiBroker
from backtrader.feeds import ReplayBtApiFeed
from backtrader.observers.trade_logger import TradeLogger
from backtrader.order import Order
from backtrader.stores.btapistore import RuntimeMode, create_direct_store
from bt_api_base.contracts import (
    AccountSummary,
    BarSnapshot,
    CancelOrderRequest,
    EventPage,
    InstrumentId,
    InstrumentSpec,
    NativeOrderIdentity,
    OrderLifecycleStatus,
    OrderRequest,
    OrderSide,
    OrderSnapshot,
    PositionSnapshot,
    RiskAdmissionDecision,
    SnapshotBatch,
    StreamEventEnvelope,
    WriteOutcome,
    WriteStatus,
)


class _StubRiskPort:
    def __init__(self) -> None:
        self.reserved: list[str] = []
        self.released: list[tuple[str, str]] = []
        self.settled: list[str] = []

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
        del route, account_id, strategy_id, payload_sha256, notional_estimate
        rid = f"rsv-{intent_id}"
        self.reserved.append(rid)
        return RiskAdmissionDecision(allowed=True, reservation_id=rid)

    def release_reservation(self, reservation_id: str, *, status: WriteStatus) -> None:
        self.released.append((reservation_id, status.value))

    def settle_reservation(self, reservation_id: str) -> bool:
        self.settled.append(reservation_id)
        return True


class _StubSession:
    def __init__(self) -> None:
        self.account_summary_calls = 0
        self.strategy_pos_calls = 0
        self._seq = 0
        self.events: list[StreamEventEnvelope] = []
        self.positions: list[PositionSnapshot] = []
        self.immediate_fill = True

    def get_account_summary(self, route: str) -> AccountSummary:
        self.account_summary_calls += 1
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
        )

    def list_strategy_positions(
        self, route: str, strategy_id: str
    ) -> SnapshotBatch[PositionSnapshot]:
        self.strategy_pos_calls += 1
        return SnapshotBatch(
            route=route,
            account_id="acct-1",
            strategy_scope=strategy_id,
            session_generation=1,
            observed_at_utc=datetime.now(UTC),
            items=tuple(self.positions),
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
        coid = request.client_order_id or "c-1"
        st = OrderLifecycleStatus.FILLED if self.immediate_fill else OrderLifecycleStatus.OPEN
        filled = request.quantity if self.immediate_fill else Decimal("0")
        px = request.price or Decimal("2000")
        snap = OrderSnapshot(
            route=route,
            account_id="acct-1",
            symbol=request.symbol,
            order_id=f"oid-{coid}",
            client_order_id=coid,
            side=request.side,
            order_type=request.order_type,
            status=st,
            quantity=request.quantity,
            filled_quantity=filled,
            quantity_unit=request.quantity_unit,
            price=px,
            avg_fill_price=px if self.immediate_fill else None,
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

    def cancel_order(self, route: str, request: CancelOrderRequest) -> WriteOutcome:
        coid = request.client_order_id or "c-1"
        return WriteOutcome(
            status=WriteStatus.SENT,
            intent_id=coid,
            route=route,
            native_identity=NativeOrderIdentity(
                route=route, account_id="acct-1", client_order_id=coid
            ),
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


def test_btapi_broker_emits_exbits_drives_trade_log_caches_rpcs_and_settles_risk(
    tmp_path: Path,
) -> None:
    session = _StubSession()
    risk = _StubRiskPort()
    store = create_direct_store(
        session,
        route="OKX___SWAP",
        runtime_mode=RuntimeMode.PAPER,
        account_id="acct-1",
        strategy_id="strat-24",
        write_enabled=True,
        default_quantity_unit="contracts",
        state_dir=tmp_path / "state",
    )
    broker = DirectBtApiBroker(store=store, risk_port=risk)

    t0 = datetime(2026, 12, 8, 9, 0, tzinfo=UTC)
    bars = tuple(
        BarSnapshot(
            route="OKX___SWAP",
            symbol="ETH-USDT-SWAP",
            timeframe="1m",
            open_time_utc=t0 + timedelta(minutes=i),
            open=Decimal("2000") + Decimal(i * 10),
            high=Decimal("2005") + Decimal(i * 10),
            low=Decimal("1995") + Decimal(i * 10),
            close=Decimal("2000") + Decimal(i * 10),
            volume=Decimal("100"),
        )
        for i in range(4)
    )

    seen_trades: list[tuple[bool, float, float]] = []

    class _RoundTripStrategy(bt.Strategy):
        def next(self) -> None:
            bar_idx = len(self)
            if bar_idx == 1:
                self.buy(size=2, price=2000.0, exectype=Order.Limit, client_order_id="open-1")
                session.positions = [
                    PositionSnapshot(
                        route="OKX___SWAP",
                        account_id="acct-1",
                        symbol="ETH-USDT-SWAP",
                        position_side="LONG",
                        quantity=Decimal("2"),
                        quantity_unit="contracts",
                        avg_entry_price=Decimal("2000.0"),
                        strategy_id="strat-24",
                    )
                ]
            elif bar_idx == 2:
                self.sell(size=2, price=2025.0, exectype=Order.Limit, client_order_id="close-1")
                session.positions = []
            elif bar_idx == 3:
                session.immediate_fill = False
                ord_resting = self.buy(
                    size=1, price=1900.0, exectype=Order.Limit, client_order_id="rest-1"
                )
                self.cancel(ord_resting)

        def notify_trade(self, trade: bt.Trade) -> None:
            seen_trades.append((bool(trade.isclosed), float(trade.size), float(trade.pnl)))

    log_dir = tmp_path / "logs"
    cerebro = bt.Cerebro(stdstats=False)
    cerebro.setbroker(broker)
    cerebro.adddata(
        ReplayBtApiFeed(bars=bars, symbol="ETH-USDT-SWAP", dataname="ETH-USDT-SWAP"),
        name="ETH-USDT-SWAP",
    )
    cerebro.addstrategy(_RoundTripStrategy)
    cerebro.addobserver(TradeLogger, log_dir=str(log_dir))
    cerebro.run()

    # 1. Both open and closed Trade notifications fired and populated trade.log!
    assert any(not closed and size == 2.0 for closed, size, _ in seen_trades)
    assert any(closed and size == 0.0 and pnl == 50.0 for closed, size, pnl in seen_trades)
    trade_lines = (log_dir / "trade.log").read_text(encoding="utf-8").splitlines()
    assert len(trade_lines) >= 2
    closed_rows = [json.loads(line) for line in trade_lines if json.loads(line)["isclosed"]]
    assert len(closed_rows) == 1
    assert closed_rows[0]["pnl"] == 50.0

    # 2. All 3 risk reservations (2 filled + 1 canceled) were settled!
    assert set(risk.settled) == {"rsv-open-1", "rsv-close-1", "rsv-rest-1"}

    # 3. Short-TTL caching prevented 6x per-bar get_account_summary RPC storm
    assert session.account_summary_calls <= 6


def test_trade_logger_gateway_mode_preserves_finite_price_and_catches_timeout_error() -> None:
    data = SimpleNamespace(_name="rb2610")
    calls = 0

    def _get_strat_pos(feed, side=None):
        nonlocal calls
        calls += 1
        if calls > 2:
            raise TimeoutError("RPC_TIMEOUT on session.list_strategy_positions")
        if side == "long":
            return SimpleNamespace(size=3, price=3065.5)
        return SimpleNamespace(size=0, price=0.0)

    owner = SimpleNamespace(
        broker=SimpleNamespace(store=SimpleNamespace(_gateway_mode=True)),
        get_strategy_position=_get_strat_pos,
        datas=[data],
    )
    tl = object.__new__(TradeLogger)
    tl._owner = owner

    # Bar 1: finite price preserved (no NaN)
    data_wrap = type("_D", (), {"_name": "rb2610", "__len__": lambda self: 1})()
    pos1 = tl._position_to_log(data_wrap)
    assert pos1 is not None
    assert pos1.size == 3
    assert math.isfinite(pos1.price) and pos1.price == 3065.5

    # Bar 2: TimeoutError caught cleanly -> returns None without observer_internal_error
    data_wrap2 = type("_D2", (), {"_name": "rb2610", "__len__": lambda self: 2})()
    pos2 = tl._position_to_log(data_wrap2)
    assert pos2 is None
