"""Isomorphic Backtrader store wrapping ``UnifiedTradingSessionProtocol`` (I16-S08)."""

from __future__ import annotations

import os
import queue
import time
from collections import deque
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
        self._projected_sequence: int = 0
        self._acked_sequence: int = 0
        self._pending_broker_events: deque[StreamEventEnvelope] = deque()
        self._buffered_broker_keys: set[tuple[str, int]] = set()
        self._market_subscribers: list[Any] = []
        self._subscribed_symbols: set[str] = set()
        self._cursor_dirty: bool = False
        self._last_cursor_flush_at: float = 0.0
        self._cursor_flush_interval_s: float = max(
            0.0, float(os.environ.get("BT_CURSOR_FLUSH_INTERVAL_S", "10.0") or "10.0")
        )
        self._supports_extended_poll: bool | None = None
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
            self._projected_sequence = self._after_sequence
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

    def _committable_sequence(self) -> int:
        """Highest continuous sequence that does not cross any unprojected private event (CR28-01)."""
        if not self._pending_broker_events:
            return self._after_sequence
        first_pending = int(self._pending_broker_events[0].sequence)
        return max(self._projected_sequence, min(self._after_sequence, first_pending - 1))

    def _flush_cursor_if_dirty(self) -> None:
        safe_seq = self._committable_sequence()
        if self._cursor_dirty and self._state is not None and self._stream_epoch and safe_seq >= 0:
            try:
                self._state.advance_cursor(self._stream_epoch, safe_seq)
                self._projected_sequence = max(self._projected_sequence, safe_seq)
                self._cursor_dirty = bool(self._pending_broker_events)
                self._last_cursor_flush_at = time.monotonic()
            except Exception:
                pass

    def stop(self) -> None:
        if self._started:
            self._flush_cursor_if_dirty()
            safe_seq = self._committable_sequence()
            if (
                self._session is not None
                and self._stream_epoch
                and safe_seq > self._acked_sequence
            ):
                try:
                    self._session.ack_events(
                        self.route,
                        sequence=safe_seq,
                        expected_epoch=self._stream_epoch,
                    )
                    self._acked_sequence = safe_seq
                except Exception:
                    pass
            ProcessModeFence.release(self.config)
            self._started = False
            self.is_connected = False
            if self._session is not None:
                self._session.close()

    def _is_bar_only_subscribers(self) -> bool:
        return bool(self._market_subscribers) and all(
            int(getattr(f, "_timeframe", 0) or 0) >= 4
            and not bool(getattr(getattr(f, "_extra_options", None), "get", lambda *_: False)("intrabar_tick_wakeup", False))
            for f in self._market_subscribers
        )

    def register_feed(self, feed: Any) -> None:
        if feed not in self._market_subscribers:
            self._market_subscribers.append(feed)
        sym = getattr(feed, "_symbol", None) or getattr(feed, "_dataname", None)
        if isinstance(sym, str) and sym:
            self._subscribed_symbols.add(sym)
            reg_fn = getattr(self._session, "register_subscription_symbols", None)
            if callable(reg_fn):
                bar_only = self._is_bar_only_subscribers()
                try:
                    reg_fn(self.route, self._subscribed_symbols, bar_only=bar_only)
                except TypeError:
                    try:
                        reg_fn(self.route, self._subscribed_symbols)
                    except Exception:
                        pass
                except Exception:
                    pass

    def wait_for_event(self, timeout_s: float) -> bool:
        """Wait for an asynchronous push wakeup if the underlying session supports it."""
        waiter = getattr(self._session, "wait_for_push_event", None)
        if callable(waiter):
            try:
                return bool(waiter(self.route, timeout_s=timeout_s))
            except Exception:
                return False
        return False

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

    def _poll_session_page(self, *, after_sequence: int, expected_epoch: str | None, limit: int) -> tuple[EventPage, bool]:
        """Poll session with piggybacked ACK (strictly <= projected watermark) and symbol filter."""
        safe_ack = self._committable_sequence()
        piggy_ack = (
            safe_ack
            if (
                expected_epoch is not None
                and self._stream_epoch == expected_epoch
                and safe_ack > self._acked_sequence
            )
            else None
        )
        if self._supports_extended_poll is not False:
            try:
                syms = tuple(sorted(self._subscribed_symbols)) if self._subscribed_symbols else None
                bar_only = self._is_bar_only_subscribers()
                page = self.session.poll_events(
                    self.route,
                    after_sequence=after_sequence,
                    expected_epoch=expected_epoch,
                    limit=limit,
                    ack_sequence=piggy_ack,
                    symbols=syms,
                    coalesce_public_ticks=bar_only,
                )
                self._supports_extended_poll = True
                if piggy_ack is not None and page.stream_epoch == expected_epoch:
                    self._acked_sequence = max(self._acked_sequence, piggy_ack)
                return page, True
            except TypeError:
                self._supports_extended_poll = False
        page = self.session.poll_events(
            self.route,
            after_sequence=after_sequence,
            expected_epoch=expected_epoch,
            limit=limit,
        )
        return page, False

    def _ack_and_persist_watermark(
        self,
        *,
        safe_seq: int,
        force_persist: bool,
        force_ack: bool,
        piggy_supported: bool,
    ) -> None:
        from bt_api_base.contracts.errors import StreamEpochMismatchError

        now_m = time.monotonic()
        if safe_seq > self._projected_sequence:
            self._projected_sequence = safe_seq
            self._cursor_dirty = True
        must_persist = (
            self._state is not None
            and self._stream_epoch is not None
            and (self._cursor_dirty or force_persist)
            and (
                force_persist
                or self._cursor_flush_interval_s <= 0.0
                or (now_m - self._last_cursor_flush_at) >= self._cursor_flush_interval_s
            )
        )
        if must_persist and self._state is not None and self._stream_epoch is not None:
            self._state.advance_cursor(self._stream_epoch, self._projected_sequence)
            self._cursor_dirty = bool(self._pending_broker_events)
            self._last_cursor_flush_at = now_m

        need_explicit_ack = (
            self._stream_epoch is not None
            and self._projected_sequence > self._acked_sequence
            and (not piggy_supported or force_ack)
        )
        if need_explicit_ack and self._stream_epoch is not None:
            try:
                self.session.ack_events(
                    self.route,
                    sequence=self._projected_sequence,
                    expected_epoch=self._stream_epoch,
                )
                self._acked_sequence = self._projected_sequence
            except ShadowWriteBlockedError:
                raise
            except StreamEpochMismatchError:
                self.order_entry_frozen = True
                self.freeze_reason = "stream_epoch_mismatch"
                self._stream_epoch = None
                self._after_sequence = 0
                self._projected_sequence = 0
                self._acked_sequence = 0
                self._pending_broker_events.clear()
                self._buffered_broker_keys.clear()
            except Exception:
                # Transient RPC timeout on cumulative ACK watermark: retry on next poll/commit
                pass

    def poll_market_events(self, *, max_items: int = 100) -> tuple[StreamEventEnvelope, ...]:
        """Feed-side poll: fans out market payloads and buffers private events without ACKing them."""
        return self.drain_events(max_items=max_items, consume_broker_events=False)

    def drain_broker_events(self, *, max_items: int = 100) -> tuple[StreamEventEnvelope, ...]:
        """Broker-side poll: pulls fresh events and returns buffered private envelopes pending commit."""
        self.drain_events(max_items=max_items, consume_broker_events=False)
        return tuple(self._pending_broker_events)

    def commit_broker_events(
        self,
        envelopes: tuple[StreamEventEnvelope, ...] | list[StreamEventEnvelope],
    ) -> None:
        """Advance projected/persisted/ACKed watermarks only after Broker finishes projecting."""
        if not envelopes:
            return
        committed_keys = {(str(e.stream_epoch), int(e.sequence)) for e in envelopes}
        while self._pending_broker_events:
            head = self._pending_broker_events[0]
            hkey = (str(head.stream_epoch), int(head.sequence))
            if hkey in committed_keys:
                self._pending_broker_events.popleft()
                self._buffered_broker_keys.discard(hkey)
            else:
                break
        safe_seq = self._committable_sequence()
        self._ack_and_persist_watermark(
            safe_seq=safe_seq,
            force_persist=True,
            force_ack=True,
            piggy_supported=bool(self._supports_extended_poll),
        )

    def drain_events(
        self,
        *,
        max_items: int = 100,
        consume_broker_events: bool = True,
    ) -> tuple[StreamEventEnvelope, ...]:
        """Poll reliable events, fan out market updates, and enforce 3-cursor durability (CR28-01)."""
        from bt_api_base.contracts.errors import StreamEpochMismatchError

        epoch_mismatch_recovered = False
        try:
            page, piggy_supported = self._poll_session_page(
                after_sequence=self._after_sequence,
                expected_epoch=self._stream_epoch,
                limit=max_items,
            )
        except StreamEpochMismatchError:
            epoch_mismatch_recovered = True
            self.order_entry_frozen = True
            self.freeze_reason = "stream_epoch_mismatch"
            self._stream_epoch = None
            self._after_sequence = 0
            self._projected_sequence = 0
            self._acked_sequence = 0
            self._cursor_dirty = False
            self._pending_broker_events.clear()
            self._buffered_broker_keys.clear()
            try:
                self.reconcile_after_gap()
                page, piggy_supported = self._poll_session_page(
                    after_sequence=0,
                    expected_epoch=None,
                    limit=max_items,
                )
                if self._state is not None and page.stream_epoch:
                    self._state.advance_cursor(page.stream_epoch, 0)
                    self._last_cursor_flush_at = time.monotonic()
            except Exception:
                return ()
        except Exception:
            return ()

        epoch_changed = self._stream_epoch is not None and page.stream_epoch != self._stream_epoch
        if epoch_changed:
            self.order_entry_frozen = True
            self.freeze_reason = f"stream_epoch_changed:{self._stream_epoch}->{page.stream_epoch}"
            self._projected_sequence = 0
            self._acked_sequence = 0
            self._pending_broker_events.clear()
            self._buffered_broker_keys.clear()
        self._stream_epoch = page.stream_epoch
        if page.recovery_required:
            self.order_entry_frozen = True
            self.freeze_reason = "event_page_recovery_required"

        gap_seen = False
        has_private_event = False
        market_envelopes: list[StreamEventEnvelope] = []
        for env in page.events:
            payload = env.payload
            if isinstance(payload, StreamGapNotice):
                gap_seen = True
                has_private_event = True
                self.order_entry_frozen = True
                self.freeze_reason = payload.reason
            elif isinstance(payload, (BarSnapshot, TickerSnapshot)):
                market_envelopes.append(env)
                for feed in self._market_subscribers:
                    feed.push_market_payload(payload)
            elif isinstance(payload, OrderBookSnapshot):
                market_envelopes.append(env)
            else:
                has_private_event = True
                bkey = (str(env.stream_epoch), int(env.sequence))
                if bkey not in self._buffered_broker_keys:
                    self._buffered_broker_keys.add(bkey)
                    self._pending_broker_events.append(env)

        if page.events:
            last_seq = max(int(page.events[-1].sequence), int(page.next_after_sequence))
            self._after_sequence = max(self._after_sequence, last_seq)
            self._cursor_dirty = True
        elif piggy_supported and not epoch_mismatch_recovered and page.next_after_sequence > self._after_sequence:
            self._after_sequence = int(page.next_after_sequence)
            self._cursor_dirty = True

        if not consume_broker_events:
            safe_seq = self._committable_sequence()
            self._ack_and_persist_watermark(
                safe_seq=safe_seq,
                force_persist=bool(epoch_changed or (gap_seen and not self._pending_broker_events)),
                force_ack=bool((gap_seen or page.recovery_required) and not self._pending_broker_events),
                piggy_supported=piggy_supported,
            )
            if self.order_entry_frozen and not gap_seen and not page.has_more and not self._pending_broker_events:
                try:
                    self.reconcile_after_gap()
                except Exception:
                    pass
            return tuple(market_envelopes)

        # Direct caller consuming all events (backward-compatible drain_events() contract).
        pending_broker = list(self._pending_broker_events)
        self._pending_broker_events.clear()
        self._buffered_broker_keys.clear()
        combined: list[StreamEventEnvelope] = list(pending_broker)
        seen_keys = {(str(e.stream_epoch), int(e.sequence)) for e in combined}
        for env in page.events:
            ekey = (str(env.stream_epoch), int(env.sequence))
            if ekey not in seen_keys:
                seen_keys.add(ekey)
                combined.append(env)
        combined.sort(key=lambda e: int(e.sequence))

        had_private = bool(pending_broker) or has_private_event
        self._ack_and_persist_watermark(
            safe_seq=self._after_sequence,
            force_persist=bool(had_private or epoch_changed or page.recovery_required),
            force_ack=bool(had_private or page.recovery_required),
            piggy_supported=piggy_supported,
        )
        if self.order_entry_frozen and not gap_seen and not page.has_more:
            try:
                self.reconcile_after_gap()
            except Exception:
                pass
        return tuple(combined)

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
