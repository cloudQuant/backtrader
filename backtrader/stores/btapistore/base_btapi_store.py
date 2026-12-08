"""Isomorphic Backtrader store wrapping ``UnifiedTradingSessionProtocol`` (I16-S08)."""

from __future__ import annotations

import queue
from typing import Any

from bt_api_base.contracts import (
    AccountSummary,
    AmendOrderRequest,
    BalanceSnapshot,
    BarSnapshot,
    CancelOrderRequest,
    ClosePlanRequest,
    CompositeOrderOutcome,
    EventPage,
    FillSnapshot,
    InstrumentSpec,
    OrderBookSnapshot,
    OrderRequest,
    OrderSnapshot,
    PositionSnapshot,
    SnapshotBatch,
    StreamEventEnvelope,
    StreamGapNotice,
    TickerSnapshot,
    UnifiedTradingSessionProtocol,
    WriteOutcome,
)

from ...brokers.btapi_state import BtApiStrategyState
from ...errors import LiveCompositionError
from .btapi_composition import (
    LiveSessionConfig,
    ProcessModeFence,
    RuntimeMode,
    SessionTransport,
    ShadowWriteBlockedError,
    validate_live_config,
)


class ShadowReadOnlySessionProxy:
    """Hard-blocks every write operation on a session when ``runtime_mode == 'shadow'``."""

    def __init__(self, inner: UnifiedTradingSessionProtocol) -> None:
        self._inner = inner

    def capabilities(self, route: str):
        return self._inner.capabilities(route)

    def get_instrument_spec(self, route: str, symbol: str) -> InstrumentSpec:
        return self._inner.get_instrument_spec(route, symbol)

    def get_ticker(self, route: str, symbol: str) -> TickerSnapshot:
        return self._inner.get_ticker(route, symbol)

    def get_orderbook(self, route: str, symbol: str, *, depth: int = 20) -> OrderBookSnapshot:
        return self._inner.get_orderbook(route, symbol, depth=depth)

    def get_bars(
        self,
        route: str,
        symbol: str,
        timeframe: str,
        *,
        limit: int = 100,
    ) -> tuple[BarSnapshot, ...]:
        return self._inner.get_bars(route, symbol, timeframe, limit=limit)

    def get_account_summary(self, route: str) -> AccountSummary:
        return self._inner.get_account_summary(route)

    def list_balances(self, route: str) -> SnapshotBatch[BalanceSnapshot]:
        return self._inner.list_balances(route)

    def list_account_positions(self, route: str) -> SnapshotBatch[PositionSnapshot]:
        return self._inner.list_account_positions(route)

    def list_strategy_positions(
        self, route: str, strategy_id: str
    ) -> SnapshotBatch[PositionSnapshot]:
        return self._inner.list_strategy_positions(route, strategy_id)

    def list_open_orders(
        self, route: str, *, strategy_id: str | None = None
    ) -> SnapshotBatch[OrderSnapshot]:
        return self._inner.list_open_orders(route, strategy_id=strategy_id)

    def list_fills(
        self, route: str, *, strategy_id: str | None = None, cursor: str | None = None
    ) -> SnapshotBatch[FillSnapshot]:
        return self._inner.list_fills(route, strategy_id=strategy_id, cursor=cursor)

    def get_order(
        self,
        route: str,
        symbol: str,
        *,
        order_id: str | None = None,
        client_order_id: str | None = None,
    ) -> OrderSnapshot | None:
        return self._inner.get_order(
            route, symbol, order_id=order_id, client_order_id=client_order_id
        )

    def poll_events(
        self,
        route: str,
        *,
        after_sequence: int = 0,
        expected_epoch: str | None = None,
        limit: int = 256,
    ) -> EventPage:
        return self._inner.poll_events(
            route,
            after_sequence=after_sequence,
            expected_epoch=expected_epoch,
            limit=limit,
        )

    def ack_events(self, route: str, *, sequence: int, expected_epoch: str) -> None:
        self._inner.ack_events(route, sequence=sequence, expected_epoch=expected_epoch)

    def place_order(self, route: str, request: OrderRequest) -> WriteOutcome:
        del route, request
        raise ShadowWriteBlockedError("SHADOW_MODE_WRITE_FORBIDDEN: place_order blocked")

    def cancel_order(self, route: str, request: CancelOrderRequest) -> WriteOutcome:
        del route, request
        raise ShadowWriteBlockedError("SHADOW_MODE_WRITE_FORBIDDEN: cancel_order blocked")

    def amend_order(self, route: str, request: AmendOrderRequest) -> WriteOutcome:
        del route, request
        raise ShadowWriteBlockedError("SHADOW_MODE_WRITE_FORBIDDEN: amend_order blocked")

    def cancel_all_orders(
        self, route: str, *, symbol: str | None = None, strategy_id: str | None = None
    ) -> tuple[WriteOutcome, ...]:
        del route, symbol, strategy_id
        raise ShadowWriteBlockedError("SHADOW_MODE_WRITE_FORBIDDEN: cancel_all_orders blocked")

    def submit_close_plan(self, route: str, plan: ClosePlanRequest) -> CompositeOrderOutcome:
        del route, plan
        raise ShadowWriteBlockedError("SHADOW_MODE_WRITE_FORBIDDEN: submit_close_plan blocked")

    def raw(self, route: str) -> Any:
        return self._inner.raw(route)

    def close(self) -> None:
        self._inner.close()


class BaseBtApiStore:
    """Isomorphic session holder shared by ``DirectBtApiStore`` and ``GatewayBtApiStore``."""

    def __init__(
        self,
        session: UnifiedTradingSessionProtocol | None = None,
        *,
        config: LiveSessionConfig | dict[str, Any] | None = None,
        runtime_mode: RuntimeMode | str = RuntimeMode.PAPER,
        session_transport: SessionTransport | str | None = SessionTransport.DIRECT,
        route: str = "default",
        account_id: str = "default_account",
        strategy_id: str = "default_strategy",
        write_enabled: bool = False,
        live_arm_confirmed: bool = False,
        default_quantity_unit: str = "base",
        state_dir: str | None = None,
        contract_metadata: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        if config is None:
            st = None if session_transport is None else SessionTransport(session_transport)
            config = LiveSessionConfig(
                runtime_mode=RuntimeMode(runtime_mode),
                session_transport=st,
                route=route,
                account_id=account_id,
                strategy_id=strategy_id,
                write_enabled=write_enabled,
                live_arm_confirmed=live_arm_confirmed,
                default_quantity_unit=default_quantity_unit,
                state_dir=state_dir,
            )
        else:
            config = validate_live_config(config)

        self.config = config
        self.contract_metadata: dict[str, dict[str, Any]] = dict(contract_metadata or {})
        self._raw_session = session
        if session is not None and config.runtime_mode == RuntimeMode.SHADOW:
            self._session: UnifiedTradingSessionProtocol | None = ShadowReadOnlySessionProxy(
                session
            )
        else:
            self._session = session

        self._started = False
        self.is_connected = False
        self.managed_execution_active = False
        self.service_execution_group_active = False
        self._service_read_only = config.runtime_mode == RuntimeMode.SHADOW
        self._cerebro_managed_lifecycle = True
        self.order_entry_frozen = False
        self.freeze_reason: str | None = None
        self._stream_epoch: str | None = None
        self._after_sequence: int = 0
        self._acked_sequence: int = 0
        self._market_subscribers: list[Any] = []
        self.notifs: queue.Queue[Any] = queue.Queue()
        self._state: BtApiStrategyState | None = (
            BtApiStrategyState(
                config.state_dir,
                account_id=config.account_id,
                strategy_id=config.strategy_id,
            )
            if config.state_dir is not None
            else None
        )
        if self._state is not None:
            self._stream_epoch, self._after_sequence = self._state.load_cursor()
            self._acked_sequence = self._after_sequence

    @property
    def sdk_api(self) -> UnifiedTradingSessionProtocol | None:
        return self._session

    @property
    def session(self) -> UnifiedTradingSessionProtocol:
        if self._session is None:
            raise LiveCompositionError("Trading session is not bound to BtApiStore")
        return self._session

    @property
    def route(self) -> str:
        return self.config.route

    @property
    def account_id(self) -> str:
        return self.config.account_id

    @property
    def strategy_id(self) -> str:
        return self.config.strategy_id

    def get_contract_metadata(self, symbol: str) -> dict[str, Any]:
        return dict(self.contract_metadata.get(symbol, {}))

    def put_notification(self, msg: Any, *args: Any, **kwargs: Any) -> None:
        self.notifs.put((msg, args, kwargs))

    def get_notifications(self) -> list[Any]:
        items: list[Any] = []
        while True:
            try:
                items.append(self.notifs.get_nowait())
            except queue.Empty:
                break
        return items

    def start(self, data: Any = None, broker: Any = None) -> None:
        del data, broker
        if not self._started:
            ProcessModeFence.bind(self.config)
            self._started = True
            self.is_connected = self._session is not None

    def stop(self) -> None:
        if self._started:
            ProcessModeFence.release(self.config)
            self._started = False
            self.is_connected = False
            if self._session is not None:
                self._session.close()

    def register_feed(self, feed: Any) -> None:
        if feed not in self._market_subscribers:
            self._market_subscribers.append(feed)

    def _require_writable(self) -> None:
        if self.config.runtime_mode == RuntimeMode.SHADOW:
            raise ShadowWriteBlockedError("SHADOW_MODE_WRITE_FORBIDDEN")
        if not self.config.allows_external_writes:
            raise LiveCompositionError(
                f"Order writes disabled for runtime_mode={self.config.runtime_mode.value}"
            )
        if self.order_entry_frozen:
            raise LiveCompositionError(
                f"Order entry frozen pending reconciliation ({self.freeze_reason})"
            )

    def place_order(self, request: OrderRequest) -> WriteOutcome:
        if self.config.runtime_mode == RuntimeMode.SHADOW and self._session is not None:
            return self.session.place_order(self.route, request)
        self._require_writable()
        outcome = self.session.place_order(self.route, request)
        if outcome.execution_unknown and self._state is not None and request.client_order_id:
            self._state.record_unknown_order(request.client_order_id, request.symbol, self.route)
        return outcome

    def cancel_order(self, request: CancelOrderRequest) -> WriteOutcome:
        if self.config.runtime_mode == RuntimeMode.SHADOW and self._session is not None:
            return self.session.cancel_order(self.route, request)
        self._require_writable()
        return self.session.cancel_order(self.route, request)

    def submit_close_plan(self, plan: ClosePlanRequest) -> CompositeOrderOutcome:
        if self.config.runtime_mode == RuntimeMode.SHADOW and self._session is not None:
            return self.session.submit_close_plan(self.route, plan)
        self._require_writable()
        return self.session.submit_close_plan(self.route, plan)

    def cancel_strategy_orders(self, *, symbol: str | None = None) -> tuple[WriteOutcome, ...]:
        if self.config.runtime_mode == RuntimeMode.SHADOW and self._session is not None:
            return self.session.cancel_all_orders(
                self.route, symbol=symbol, strategy_id=self.strategy_id
            )
        self._require_writable()
        return self.session.cancel_all_orders(
            self.route, symbol=symbol, strategy_id=self.strategy_id
        )

    def get_verified_account_positions(self) -> tuple[PositionSnapshot, ...]:
        return self.session.list_account_positions(self.route).unwrap_verified()

    def get_verified_strategy_positions(
        self, strategy_id: str | None = None
    ) -> tuple[PositionSnapshot, ...]:
        sid = strategy_id or self.strategy_id
        return self.session.list_strategy_positions(self.route, sid).unwrap_verified()

    def get_verified_balances(self) -> tuple[BalanceSnapshot, ...]:
        return self.session.list_balances(self.route).unwrap_verified()

    def get_verified_open_orders(self) -> tuple[OrderSnapshot, ...]:
        return self.session.list_open_orders(
            self.route, strategy_id=self.strategy_id
        ).unwrap_verified()

    def drain_events(self, *, max_items: int = 100) -> tuple[StreamEventEnvelope, ...]:
        """Poll reliable events, fan out market updates, and ACK only after durable commit."""
        from bt_api_base.contracts.errors import StreamEpochMismatchError

        try:
            page = self.session.poll_events(
                self.route,
                after_sequence=self._after_sequence,
                expected_epoch=self._stream_epoch,
                limit=max_items,
            )
        except StreamEpochMismatchError:
            self.order_entry_frozen = True
            self.freeze_reason = "stream_epoch_mismatch"
            self._stream_epoch = None
            self._after_sequence = 0
            self._acked_sequence = 0
            try:
                self.reconcile_after_gap()
                page = self.session.poll_events(
                    self.route,
                    after_sequence=0,
                    expected_epoch=None,
                    limit=max_items,
                )
                if self._state is not None and page.stream_epoch:
                    self._state.advance_cursor(page.stream_epoch, 0)
            except Exception:
                return ()
        except Exception:
            return ()

        epoch_changed = self._stream_epoch is not None and page.stream_epoch != self._stream_epoch
        if epoch_changed:
            self.order_entry_frozen = True
            self.freeze_reason = f"stream_epoch_changed:{self._stream_epoch}->{page.stream_epoch}"
            self._acked_sequence = 0
        self._stream_epoch = page.stream_epoch
        if page.recovery_required:
            self.order_entry_frozen = True
            self.freeze_reason = "event_page_recovery_required"

        gap_seen = False
        for env in page.events:
            payload = env.payload
            if isinstance(payload, StreamGapNotice):
                gap_seen = True
                self.order_entry_frozen = True
                self.freeze_reason = payload.reason
            elif isinstance(payload, (BarSnapshot, TickerSnapshot)):
                for feed in self._market_subscribers:
                    feed.push_market_payload(payload)

        if page.events:
            last_seq = page.events[-1].sequence
            if self._state is not None:
                self._state.advance_cursor(page.stream_epoch, last_seq)
            self._after_sequence = last_seq

        if self._stream_epoch and self._after_sequence > self._acked_sequence:
            try:
                self.session.ack_events(
                    self.route,
                    sequence=self._after_sequence,
                    expected_epoch=self._stream_epoch,
                )
                self._acked_sequence = self._after_sequence
            except ShadowWriteBlockedError:
                raise
            except StreamEpochMismatchError:
                self.order_entry_frozen = True
                self.freeze_reason = "stream_epoch_mismatch"
                self._stream_epoch = None
                self._after_sequence = 0
                self._acked_sequence = 0
            except Exception:
                # Transient RPC timeout on cumulative ACK watermark: retry on next drain_events()
                pass

        if self.order_entry_frozen and not gap_seen and not page.has_more:
            try:
                self.reconcile_after_gap()
            except Exception:
                pass
        return page.events

    def reconcile_after_gap(self) -> tuple[tuple[OrderSnapshot, ...], tuple[PositionSnapshot, ...]]:
        """Verify complete open-order & strategy-position snapshots before unfreezing writes."""
        orders = self.get_verified_open_orders()
        positions = self.get_verified_strategy_positions(self.strategy_id)
        if self._state is not None:
            open_coids = {o.client_order_id for o in orders if o.client_order_id}
            for coid in list(self._state.unknown_orders()):
                if coid not in open_coids:
                    self._state.clear_unknown_order(coid)
        self.order_entry_frozen = False
        self.freeze_reason = None
        return orders, positions

    def raw(self, *, allow_raw_write: bool = False) -> Any:
        if allow_raw_write:
            self._require_writable()
        return self.session.raw(self.route)

    def getdata(self, *args: Any, **kwargs: Any) -> Any:
        from ...feeds.btapifeed.base_btapi_feed import BtApiFeed

        return BtApiFeed(store=self, *args, **kwargs)

    def getbroker(self, *args: Any, **kwargs: Any) -> Any:
        from ...brokers.btapibroker.btapi_broker import BtApiBroker

        return BtApiBroker(store=self, *args, **kwargs)


__all__ = ["BaseBtApiStore", "ShadowReadOnlySessionProxy"]
