"""Isomorphic Backtrader live broker preserving account vs strategy position semantics (I16-S08)."""

from __future__ import annotations

import os
import time
from collections import deque
from decimal import Decimal
from typing import Any

from bt_api_base.contracts import (
    CompositeOrderOutcome,
    FillSnapshot,
    OrderSnapshot,
    PositionEffect,
    PositionSnapshot,
    QuantityUnit,
    RiskAdmissionPort,
    WriteStatus,
)

from ...broker import BrokerBase
from ...order import BuyOrder, Order, SellOrder
from ...position import Position
from ...stores.btapistore.base_btapi_store import BaseBtApiStore
from .btapi_broker_helpers import (
    _position_from_snapshots,
    _symbol_for_data,
    apply_submission_outcome,
    build_order_risk_digest,
    build_restored_order_records,
    compute_closable_summary,
    normalize_shutdown_summary,
    project_broker_envelopes,
)
from .order_translator import (
    LiveOrderRecord,
    allocate_bt_order_ref,
    apply_cancel_outcome,
    build_cancel_request,
    build_close_plan_request,
    build_order_request,
    estimate_order_notional,
    is_definite_pre_send_error,
    map_snapshot_to_bt_status,
    record_fill_progress_on_order,
)

_TERMINAL_BT_STATUSES = frozenset(
    {Order.Completed, Order.Canceled, Order.Rejected, Order.Expired}
)


class BaseBtApiBroker(BrokerBase):
    """Unified broker driving either ``DirectBtApiStore`` or ``GatewayBtApiStore`` identically."""

    next_without_bar = True

    def __init__(
        self,
        store: BaseBtApiStore,
        *,
        risk_port: RiskAdmissionPort | None = None,
        position_mode: str = "net",
        account_cache_ttl: float = 1.0,
        strategy_position_cache_ttl: float = 0.5,
        **kwargs: Any,
    ) -> None:
        super().__init__(**{k: v for k, v in kwargs.items() if k == "commission"})
        self.store = store
        self._risk_port = risk_port
        self._position_mode = position_mode
        self._account_cache_ttl = max(0.0, float(account_cache_ttl))
        self._strategy_pos_cache_ttl = max(0.0, float(strategy_position_cache_ttl))
        self._account_cached_at = 0.0
        self._strategy_pos_cache: dict[str, tuple[float, tuple[PositionSnapshot, ...]]] = {}
        self._trade_positions: dict[tuple[str, Any], Position] = {}
        self._live_started = False
        self._startup_ready = False
        self._service_execution_session: Any = None
        self._managed_runtime_session: Any = None
        self._seq = 0
        self._records_by_coid: dict[str, LiveOrderRecord] = {}
        self._records_by_ref: dict[int, LiveOrderRecord] = {}
        _cap_raw = os.environ.get("BT_LIVE_ORDER_HISTORY_CAP", "").strip()
        self._max_terminal_records = (
            max(128, int(_cap_raw)) if _cap_raw.isdigit() and int(_cap_raw) > 0 else 1024
        )
        _notif_raw = os.environ.get("BT_LIVE_NOTIF_QUEUE_CAP", "").strip()
        _notif_cap = (
            max(256, int(_notif_raw)) if _notif_raw.isdigit() and int(_notif_raw) > 0 else 4096
        )
        self._restored_orders: list[LiveOrderRecord] = []
        self.secondary_brokers: dict[str, BaseBtApiBroker] = {}
        self.notifs: deque[Any] = deque(maxlen=_notif_cap)
        self.event_trajectory: deque[dict[str, Any]] = deque(maxlen=512)
        self._seen_fill_ids: set[str] = set()
        self._seen_fill_order: deque[str] = deque()
        self.startingcash: float = 0.0
        self._cash = 0.0
        self._value = 0.0
        self._last_error_code: str | None = None

    def _iter_secondary_brokers(self) -> tuple[BaseBtApiBroker, ...]:
        sec_map = getattr(self, "secondary_brokers", None)
        if not isinstance(sec_map, dict) or not sec_map:
            return ()
        return tuple(sb for sb in sec_map.values() if sb is not None and sb is not self)

    def _is_market_data_only(self) -> bool:
        return not self.store.config.allows_external_writes

    def _invalidate_caches(self) -> None:
        self._account_cached_at = 0.0
        self._strategy_pos_cache.clear()

    def attach_service_execution_session(self, session: Any) -> None:
        self._service_execution_session = session

    def attach_managed_runtime_session(self, session: Any) -> None:
        self._managed_runtime_session = session

    def attach_risk_port(self, risk_port: RiskAdmissionPort | None) -> None:
        self._risk_port = risk_port

    def setcommission(
        self,
        commission: float = 0.0,
        margin: float | None = None,
        mult: float = 1.0,
        commtype: Any = None,
        percabs: bool = True,
        stocklike: bool = False,
        interest: float = 0.0,
        interest_long: bool = False,
        leverage: float = 1.0,
        automargin: bool | float = False,
        name: str | None = None,
    ) -> None:
        if margin == 1.0 and not automargin and not stocklike:
            automargin = -1.0
        super().setcommission(
            commission=commission,
            margin=margin,
            mult=mult,
            commtype=commtype,
            percabs=percabs,
            stocklike=stocklike,
            interest=interest,
            interest_long=interest_long,
            leverage=leverage,
            automargin=automargin,
            name=name,
        )

    def start(self) -> None:
        super().start()
        self.store.start(broker=self)
        self._live_started = True
        self._startup_ready = True
        self._invalidate_caches()
        try:
            self.startingcash = self.getcash()
        except Exception:
            pass
        try:
            init_pos = self.store.get_verified_strategy_positions()
            self._strategy_pos_cache[self.store.strategy_id] = (time.monotonic(), init_pos)
            for sym in {s.symbol for s in init_pos}:
                pos = _position_from_snapshots(init_pos, sym)
                if pos.size:
                    self._trade_positions[(sym, 0)] = pos
        except Exception:
            pass
        try:
            open_snaps = self.store.get_verified_open_orders()
        except Exception:
            open_snaps = ()
        for rec in build_restored_order_records(
            open_snaps, self._records_by_coid, self.getcommissioninfo
        ):
            self._seq += 1
            self._records_by_coid[rec.client_order_id] = rec
            self._records_by_ref[rec.bt_ref] = rec
            self._restored_orders.append(rec)

    def stop(self) -> None:
        self._live_started = False
        self._invalidate_caches()
        self.store.stop()
        super().stop()

    def take_over_restored_orders(self, strategy: Any = None) -> list[LiveOrderRecord]:
        taken = list(self._restored_orders)
        self._restored_orders.clear()
        datas = tuple(getattr(strategy, "datas", ()) or ()) if strategy is not None else ()
        for rec in taken:
            if strategy is not None:
                rec.owner = strategy
                if rec.data is None and datas:
                    rec.data = next(
                        (
                            d
                            for d in datas
                            if getattr(d, "symbol_code", None) == rec.symbol
                            or getattr(d, "_name", None) == rec.symbol
                        ),
                        datas[0],
                    )
        for sec_broker in self._iter_secondary_brokers():
            take_sec = getattr(sec_broker, "take_over_restored_orders", None)
            if callable(take_sec):
                taken.extend(take_sec(strategy))
        return taken

    def _refresh_account_summary_cached(self) -> None:
        now = time.monotonic()
        if (
            self._live_started
            and self._account_cached_at > 0.0
            and (now - self._account_cached_at) < self._account_cache_ttl
        ):
            return
        summary = self.store.session.get_account_summary(self.store.route)
        self._cash = float(summary.available_margin)
        self._value = float(summary.equity)
        self._account_cached_at = time.monotonic()

    def getcash(self) -> float:
        try:
            self._refresh_account_summary_cached()
        except Exception:
            if not self._live_started:
                raise
        return self._cash

    def getvalue(self, datas: Any = None) -> float:
        del datas
        try:
            self._refresh_account_summary_cached()
        except Exception:
            if not self._live_started:
                raise
        return self._value

    def _get_strategy_snapshots_cached(
        self, strategy_id: str | None = None
    ) -> tuple[PositionSnapshot, ...]:
        sid = strategy_id or self.store.strategy_id
        now = time.monotonic()
        cached = self._strategy_pos_cache.get(sid)
        if cached is not None and (now - cached[0]) < self._strategy_pos_cache_ttl:
            return cached[1]
        snaps = self.store.get_verified_strategy_positions(strategy_id=sid)
        self._strategy_pos_cache[sid] = (time.monotonic(), snaps)
        return snaps

    def getposition(self, data: Any = None, side: str | None = None, clone: bool = True) -> Position:
        del clone
        if data is None:
            return Position(size=0, price=0.0)
        symbol = _symbol_for_data(data)
        snaps = self.store.get_verified_account_positions()
        return _position_from_snapshots(snaps, symbol, side=side)

    def get_strategy_position(
        self,
        strategy_or_data: Any,
        data: Any = None,
        *,
        side: str | None = None,
        strategy_id: str | None = None,
    ) -> Position:
        target_data = strategy_or_data if data is None else data
        symbol = _symbol_for_data(target_data)
        snaps = self._get_strategy_snapshots_cached(strategy_id=strategy_id)
        return _position_from_snapshots(snaps, symbol, side=side)

    def get_closable(self, data: Any, side: str) -> dict[str, Any]:
        symbol = _symbol_for_data(data)
        try:
            snaps = self._get_strategy_snapshots_cached()
        except Exception as exc:
            raise RuntimeError(f"STRATEGY_CLOSABLE_UNAVAILABLE: {exc}") from exc
        return compute_closable_summary(
            snaps, symbol, side, getattr(self.store, "contract_metadata", {})
        )

    def get_cached_report_state(self) -> dict[str, Any]:
        positions: dict[str, Position] = {}
        cached = self._strategy_pos_cache.get(self.store.strategy_id)
        if cached is not None:
            for sym in sorted({s.symbol for s in cached[1]}):
                positions[sym] = _position_from_snapshots(cached[1], sym)
        return {"cash": self._cash or None, "value": self._value or None, "positions": positions}

    def active_order_count(self) -> int:
        return sum(1 for rec in self._records_by_ref.values() if rec.alive())

    def unknown_order_count(self) -> int:
        return sum(1 for rec in self._records_by_ref.values() if rec.execution_unknown)

    def get_shutdown_summary(self) -> dict[str, Any]:
        all_brokers = (self, *self._iter_secondary_brokers())
        return {
            "status": "STOPPED",
            "working_orders_unresolved": any(b.active_order_count() > 0 for b in all_brokers),
            "write_in_flight_unresolved": False,
            "unknown_unresolved": any(b.unknown_order_count() > 0 for b in all_brokers),
            "startup_rejected": not self._startup_ready,
            "rejection_code": self._last_error_code if not self._startup_ready else None,
        }

    def _record_fill(self, record: LiveOrderRecord) -> None:
        comminfo = record.comminfo or self.getcommissioninfo(record.data or record.symbol)
        record_fill_progress_on_order(record, self._trade_positions, comminfo)

    def _maybe_settle_risk(self, record: LiveOrderRecord) -> None:
        if (
            record.risk_settled
            or self._risk_port is None
            or record.bt_status not in _TERMINAL_BT_STATUSES
        ):
            return
        record.risk_settled = True
        try:
            settle_rsv = getattr(self._risk_port, "settle_reservation", None)
            if record.risk_reservation_id and callable(settle_rsv):
                settle_rsv(record.risk_reservation_id)
                return
            settle_intent = getattr(self._risk_port, "settle_by_intent", None)
            if record.client_order_id and callable(settle_intent):
                settle_intent(record.client_order_id)
        except Exception:
            pass

    def _submit_common(
        self,
        owner: Any,
        data: Any,
        size: Decimal | int | str,
        price: Decimal | int | str | None,
        plimit: Decimal | int | str | None,
        exectype: int | None,
        *,
        is_buy: bool,
        quantity_unit: QuantityUnit | None = None,
        position_effect: PositionEffect | str = PositionEffect.AUTO,
        offset: str | None = None,
        signal_tag: str | None = None,
        reduce_only: bool = False,
        post_only: bool = False,
        client_order_id: str | None = None,
        **kwargs: Any,
    ) -> LiveOrderRecord:
        if not isinstance(data, str) and bool(getattr(data, "_in_warmup", False)):
            raise RuntimeError("WARMUP_ORDER_BLOCKED: live order submission refused during warmup")
        self._seq += 1
        symbol = _symbol_for_data(data)
        coid = client_order_id or f"{self.store.strategy_id}-ord-{self._seq}"
        meta = getattr(self.store, "contract_metadata", {}).get(symbol, {})
        q_unit: QuantityUnit = (
            quantity_unit or meta.get("quantity_unit") or self.store.config.default_quantity_unit
        )  # type: ignore[assignment]
        tif_val = kwargs.pop("time_in_force", meta.get("time_in_force", "GTC"))
        venue_ext = {"exchange": str(meta["exchange"])} if meta.get("exchange") else {}

        req = build_order_request(
            symbol=symbol,
            is_buy=is_buy,
            exectype=exectype,
            size=size,
            price=price,
            plimit=plimit,
            quantity_unit=q_unit,
            position_effect=position_effect,
            offset=offset,
            reduce_only=reduce_only,
            post_only=post_only,
            client_order_id=coid,
            strategy_id=self.store.strategy_id,
            time_in_force=tif_val,
            venue_extensions=venue_ext,
        )

        risk_reservation_id: str | None = None
        if self._risk_port is not None:
            digest = build_order_risk_digest(req, coid)
            notional = estimate_order_notional(req, data, self.store, meta)
            decision = self._risk_port.reserve_order(
                route=self.store.route,
                account_id=self.store.account_id,
                strategy_id=self.store.strategy_id,
                intent_id=coid,
                payload_sha256=digest,
                notional_estimate=notional,
            )
            if not decision.allowed:
                self._last_error_code = "risk_admission_denied"
                raise RuntimeError(f"RISK_ADMISSION_DENIED: {decision.reason or 'denied'}")
            risk_reservation_id = decision.reservation_id

        try:
            outcome = self.store.place_order(req)
        except Exception as exc:
            if risk_reservation_id is not None and self._risk_port is not None:
                st = (
                    WriteStatus.DEFINITE_REJECT
                    if is_definite_pre_send_error(exc)
                    else WriteStatus.EXECUTION_UNKNOWN
                )
                try:
                    self._risk_port.release_reservation(risk_reservation_id, status=st)
                except Exception:
                    pass
            raise
        self._invalidate_caches()
        risk_already_released = False
        if (
            risk_reservation_id is not None
            and self._risk_port is not None
            and outcome.status == WriteStatus.DEFINITE_REJECT
        ):
            self._risk_port.release_reservation(
                risk_reservation_id, status=WriteStatus.DEFINITE_REJECT
            )
            risk_already_released = True

        bt_cls = BuyOrder if is_buy else SellOrder
        try:
            bt_order = bt_cls(
                data=data if not isinstance(data, str) else None,
                size=float(req.quantity),
                price=float(req.price) if req.price is not None else None,
                exectype=exectype,
                simulated=True,
            )
            bt_ref = int(getattr(bt_order, "ref", self._seq))
        except Exception:
            bt_order = None
            bt_ref = allocate_bt_order_ref()

        record = LiveOrderRecord(
            bt_ref=bt_ref,
            symbol=symbol,
            side=req.side,
            order_type=req.order_type,
            quantity=req.quantity,
            quantity_unit=req.quantity_unit,
            price=req.price,
            client_order_id=coid,
            bt_order=bt_order,
            owner=owner,
            data=data if not isinstance(data, str) else None,
            exectype=(
                Order.Limit
                if exectype is None and req.price is not None
                else (exectype or Order.Market)
            ),
            comminfo=self.getcommissioninfo(data if not isinstance(data, str) else symbol),
            risk_reservation_id=risk_reservation_id,
            risk_settled=risk_already_released,
        )
        record.addinfo(
            offset=offset or req.position_effect.value.lower(),
            signal_tag=signal_tag or "",
            external_order_id=outcome.order.order_id if outcome.order is not None else coid,
        )
        for extra_k, extra_v in kwargs.items():
            record.info[extra_k] = extra_v

        apply_submission_outcome(
            record,
            outcome,
            coid=coid,
            symbol=symbol,
            risk_reservation_id=risk_reservation_id,
            risk_port=self._risk_port,
            record_fill_cb=self._record_fill,
            trajectory=self.event_trajectory,
        )

        self._maybe_settle_risk(record)
        self._records_by_coid[coid] = record
        self._records_by_ref[bt_ref] = record
        if len(self._records_by_coid) > self._max_terminal_records + 128:
            self._prune_terminal_records(max_terminal=self._max_terminal_records)
        self.notifs.append(record.clone_for_notification())
        return record

    def _prune_terminal_records(self, max_terminal: int = 1024) -> None:
        term = [
            (k, r)
            for k, r in self._records_by_coid.items()
            if r.bt_status in _TERMINAL_BT_STATUSES and not r.execution_unknown
        ]
        for k, r in term[: max(0, len(term) - max_terminal)]:
            self._records_by_coid.pop(k, None)
            self._records_by_ref.pop(r.bt_ref, None)

    def buy(
        self,
        owner: Any = None,
        data: Any = None,
        size: Any = None,
        price: Any = None,
        plimit: Any = None,
        exectype: Any = None,
        valid: Any = None,
        tradeid: int = 0,
        oco: Any = None,
        trailamount: Any = None,
        trailpercent: Any = None,
        parent: Any = None,
        transmit: bool = True,
        **kwargs: Any,
    ) -> LiveOrderRecord:
        del valid, tradeid, oco, trailamount, trailpercent, parent, transmit
        return self._submit_common(
            owner, data, size, price, plimit, exectype, is_buy=True, **kwargs
        )

    def sell(
        self,
        owner: Any = None,
        data: Any = None,
        size: Any = None,
        price: Any = None,
        plimit: Any = None,
        exectype: Any = None,
        valid: Any = None,
        tradeid: int = 0,
        oco: Any = None,
        trailamount: Any = None,
        trailpercent: Any = None,
        parent: Any = None,
        transmit: bool = True,
        **kwargs: Any,
    ) -> LiveOrderRecord:
        del valid, tradeid, oco, trailamount, trailpercent, parent, transmit
        return self._submit_common(
            owner, data, size, price, plimit, exectype, is_buy=False, **kwargs
        )

    def submit_close_plan(
        self,
        data: Any,
        *,
        is_buy: bool,
        size: Decimal | int | str,
        price: Decimal | int | str | None = None,
        quantity_unit: QuantityUnit = "lots",
        prefer_close_today: bool = True,
    ) -> CompositeOrderOutcome:
        symbol = _symbol_for_data(data)
        plan = build_close_plan_request(
            symbol=symbol,
            is_buy=is_buy,
            size=size,
            price=price,
            quantity_unit=quantity_unit,
            prefer_close_today=prefer_close_today,
            strategy_id=self.store.strategy_id,
        )
        res = self.store.submit_close_plan(plan)
        self._invalidate_caches()
        self.event_trajectory.append(
            {
                "kind": "CLOSE_PLAN",
                "symbol": symbol,
                "legs": len(res.legs),
                "all_sent": res.all_sent,
                "has_unknown": res.has_unknown,
            }
        )
        return res

    def cancel(self, order: LiveOrderRecord | Any) -> Any:
        record = (
            self._records_by_ref.get(order.bt_ref, order)
            if isinstance(order, LiveOrderRecord)
            else self._records_by_ref.get(int(getattr(order, "ref", -1)))
        )
        if record is None:
            raise KeyError("Order is not tracked by BtApiBroker")
        req = build_cancel_request(record, strategy_id=self.store.strategy_id)
        outcome = self.store.cancel_order(req)
        self._invalidate_caches()
        apply_cancel_outcome(
            record,
            outcome,
            self._trade_positions,
            record.comminfo or self.getcommissioninfo(record.data or record.symbol),
            self._maybe_settle_risk,
        )
        self.event_trajectory.append(
            {
                "kind": "CANCEL",
                "client_order_id": record.client_order_id,
                "status": outcome.status.value,
            }
        )
        self.notifs.append(record.clone_for_notification())
        return outcome

    def next(self) -> None:
        drain_fn = getattr(self.store, "drain_broker_events", None)
        envelopes = drain_fn() if callable(drain_fn) else self.store.drain_events()
        saw_order_or_fill = project_broker_envelopes(
            envelopes,
            records_by_coid=self._records_by_coid,
            seen_fill_ids=self._seen_fill_ids,
            seen_fill_order=self._seen_fill_order,
            record_fill_cb=self._record_fill,
            maybe_settle_risk_cb=self._maybe_settle_risk,
            notifs=self.notifs,
            trajectory=self.event_trajectory,
        )
        if saw_order_or_fill:
            self._invalidate_caches()
        commit_fn = getattr(self.store, "commit_broker_events", None)
        if envelopes and callable(commit_fn):
            commit_fn(envelopes)
        # CR29-01: Deterministically advance attached secondary route brokers in both Process and Pod hosts.
        for sec_broker in self._iter_secondary_brokers():
            sec_next = getattr(sec_broker, "next", None)
            if callable(sec_next):
                sec_next()

    def get_notification(self) -> Any:
        if self.notifs:
            return self.notifs.popleft()
        # CR29-01: Forward secondary broker notifications so Cerebro dispatches notify_order for all legs.
        for sec_broker in self._iter_secondary_brokers():
            sec_get = getattr(sec_broker, "get_notification", None)
            if callable(sec_get):
                notif = sec_get()
                if notif is not None:
                    return notif
        return None


class BtApiBroker(BaseBtApiBroker):
    """Primary public live broker class."""


__all__ = ["BaseBtApiBroker", "BtApiBroker", "normalize_shutdown_summary"]
