"""Isomorphic Backtrader live broker preserving account vs strategy position semantics (I16-S08)."""

from __future__ import annotations

import hashlib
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
from bt_api_base.persistence.canonical_json import canonical_json

from ...broker import BrokerBase
from ...order import BuyOrder, Order, SellOrder
from ...position import Position
from ...stores.btapistore.base_btapi_store import BaseBtApiStore
from .order_translator import (
    LiveOrderRecord,
    build_cancel_request,
    build_close_plan_request,
    build_order_request,
    map_snapshot_to_bt_status,
)


def _symbol_for_data(data: Any) -> str:
    if isinstance(data, str):
        return data
    for attr in ("_dataname", "p_dataname", "_name", "symbol"):
        val = getattr(data, attr, None)
        if isinstance(val, str) and val:
            return val
    params = getattr(data, "p", None)
    if params is not None and isinstance(getattr(params, "dataname", None), str):
        return str(params.dataname)
    raise ValueError("Unable to resolve instrument symbol from data feed")


def _position_from_snapshots(
    snapshots: tuple[PositionSnapshot, ...],
    symbol: str,
    *,
    side: str | None = None,
) -> Position:
    norm_side = str(side).strip().lower() if side is not None else None
    if norm_side in {"long", "short"}:
        target = "LONG" if norm_side == "long" else "SHORT"
        leg_qty = Decimal("0")
        leg_notional = Decimal("0")
        for snap in snapshots:
            if snap.symbol != symbol or snap.position_side != target:
                continue
            leg_qty += abs(snap.quantity)
            if snap.avg_entry_price is not None and snap.quantity > 0:
                leg_notional += abs(snap.quantity) * snap.avg_entry_price
        avg_px = float(leg_notional / leg_qty) if leg_qty > 0 else 0.0
        size_val: int | float = (
            int(leg_qty) if leg_qty == leg_qty.to_integral_value() else float(leg_qty)
        )
        return Position(size=size_val, price=avg_px)

    net_qty = Decimal("0")
    weighted_notional = Decimal("0")
    gross_abs = Decimal("0")
    for snap in snapshots:
        if snap.symbol != symbol:
            continue
        signed = -snap.quantity if snap.position_side == "SHORT" else snap.quantity
        net_qty += signed
        if snap.avg_entry_price is not None and snap.quantity > 0:
            weighted_notional += abs(snap.quantity) * snap.avg_entry_price
            gross_abs += abs(snap.quantity)
    avg_px = float(weighted_notional / gross_abs) if gross_abs > 0 else 0.0
    size_val = int(net_qty) if net_qty == net_qty.to_integral_value() else float(net_qty)
    return Position(size=size_val, price=avg_px)


def normalize_shutdown_summary(summary: Any, *, mode: str = "gateway") -> dict[str, Any]:
    if not isinstance(summary, dict):
        return {
            "status": "UNKNOWN",
            "mode": mode,
            "working_orders_unresolved": True,
            "write_in_flight_unresolved": False,
            "unknown_unresolved": True,
            "startup_rejected": False,
            "rejection_code": None,
        }
    return {
        "status": str(summary.get("status", "STOPPED")),
        "mode": mode,
        "working_orders_unresolved": bool(summary.get("working_orders_unresolved", False)),
        "write_in_flight_unresolved": bool(summary.get("write_in_flight_unresolved", False)),
        "unknown_unresolved": bool(summary.get("unknown_unresolved", False)),
        "startup_rejected": bool(summary.get("startup_rejected", False)),
        "rejection_code": summary.get("rejection_code"),
    }


class BaseBtApiBroker(BrokerBase):
    """Unified broker driving either ``DirectBtApiStore`` or ``GatewayBtApiStore`` identically."""

    next_without_bar = True

    def __init__(
        self,
        store: BaseBtApiStore,
        *,
        risk_port: RiskAdmissionPort | None = None,
        position_mode: str = "net",
        **kwargs: Any,
    ) -> None:
        # Filter non-BrokerBase kwargs gracefully
        known = {"commission"}
        super().__init__(**{k: v for k, v in kwargs.items() if k in known})
        self.store = store
        self._risk_port = risk_port
        self._position_mode = position_mode
        self._live_started = False
        self._startup_ready = False
        self._service_execution_session: Any = None
        self._managed_runtime_session: Any = None
        self._seq = 0
        self._records_by_coid: dict[str, LiveOrderRecord] = {}
        self._records_by_ref: dict[int, LiveOrderRecord] = {}
        self._restored_orders: list[LiveOrderRecord] = []
        self.notifs: deque[Any] = deque()
        self.event_trajectory: list[dict[str, Any]] = []
        self.startingcash: float = 0.0
        self._cash = 0.0
        self._value = 0.0
        self._last_error_code: str | None = None

    def _is_market_data_only(self) -> bool:
        return not self.store.config.allows_external_writes

    def attach_service_execution_session(self, session: Any) -> None:
        self._service_execution_session = session

    def attach_managed_runtime_session(self, session: Any) -> None:
        self._managed_runtime_session = session

    def attach_risk_port(self, risk_port: RiskAdmissionPort | None) -> None:
        self._risk_port = risk_port

    def start(self) -> None:
        super().start()
        self.store.start(broker=self)
        self._live_started = True
        self._startup_ready = True
        try:
            self.startingcash = self.getcash()
        except Exception:
            pass
        try:
            open_snaps = self.store.get_verified_open_orders()
        except Exception:
            open_snaps = ()
        for snap in open_snaps:
            coid = snap.client_order_id or snap.order_id
            if coid in self._records_by_coid:
                continue
            self._seq += 1
            rec = LiveOrderRecord(
                bt_ref=self._seq,
                symbol=snap.symbol,
                side=snap.side,
                order_type=snap.order_type,
                quantity=snap.quantity,
                quantity_unit=snap.quantity_unit,
                price=snap.price,
                client_order_id=coid,
                venue_order_id=snap.order_id,
                bt_status=map_snapshot_to_bt_status(snap),
                filled_quantity=snap.filled_quantity,
                avg_fill_price=snap.avg_fill_price,
            )
            rec.addinfo(
                restored=True,
                offset=snap.position_effect.value.lower(),
            )
            self._records_by_coid[coid] = rec
            self._records_by_ref[rec.bt_ref] = rec
            self._restored_orders.append(rec)

    def stop(self) -> None:
        self._live_started = False
        self.store.stop()
        super().stop()

    def take_over_restored_orders(self, strategy: Any = None) -> list[LiveOrderRecord]:
        taken = list(self._restored_orders)
        self._restored_orders.clear()
        for rec in taken:
            if strategy is not None:
                rec.owner = strategy
        return taken

    def getcash(self) -> float:
        try:
            summary = self.store.session.get_account_summary(self.store.route)
            self._cash = float(summary.available_margin)
        except Exception:
            if not self._live_started:
                raise
        return self._cash

    def getvalue(self, datas: Any = None) -> float:
        del datas
        try:
            summary = self.store.session.get_account_summary(self.store.route)
            self._value = float(summary.equity)
        except Exception:
            if not self._live_started:
                raise
        return self._value

    def getposition(self, data: Any = None, side: str | None = None, clone: bool = True) -> Position:
        """Return **account-wide** total position (including unassigned / other-strategy fills)."""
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
        """Return **strategy-attributed** position strictly isolated to ``strategy_id``."""
        target_data = strategy_or_data if data is None else data
        symbol = _symbol_for_data(target_data)
        snaps = self.store.get_verified_strategy_positions(strategy_id=strategy_id)
        return _position_from_snapshots(snaps, symbol, side=side)

    def get_closable(self, data: Any, side: str) -> dict[str, Any]:
        """Return explicit today/yesterday closable view from verified strategy positions."""
        symbol = _symbol_for_data(data)
        norm_side = str(side).strip().lower()
        target_pos_side = "LONG" if norm_side == "long" else "SHORT"
        try:
            snaps = self.store.get_verified_strategy_positions()
        except Exception as exc:
            raise RuntimeError(f"STRATEGY_CLOSABLE_UNAVAILABLE: {exc}") from exc

        meta = getattr(self.store, "contract_metadata", {}).get(symbol, {})
        venue = str(meta.get("exchange") or "")
        today_total = Decimal("0")
        yesterday_total = Decimal("0")
        for snap in snaps:
            if snap.symbol != symbol or snap.position_side != target_pos_side:
                continue
            ext = snap.venue_extensions
            if not venue and ext.get("exchange"):
                venue = str(ext["exchange"])
            td_qty = Decimal(str(ext.get("today_qty", snap.quantity)))
            yd_qty = Decimal(str(ext.get("yesterday_qty", max(Decimal("0"), snap.quantity - td_qty))))
            today_total += max(Decimal("0"), td_qty)
            yesterday_total += max(Decimal("0"), yd_qty)

        td_val: int | float = (
            int(today_total.to_integral_value())
            if today_total == today_total.to_integral_value()
            else float(today_total)
        )
        yd_val: int | float = (
            int(yesterday_total.to_integral_value())
            if yesterday_total == yesterday_total.to_integral_value()
            else float(yesterday_total)
        )
        total_dec = today_total + yesterday_total
        tot_val: int | float = (
            int(total_dec.to_integral_value())
            if total_dec == total_dec.to_integral_value()
            else float(total_dec)
        )
        return {
            "venue": venue,
            "closable_today": td_val,
            "closable_yesterday": yd_val,
            "closable": tot_val,
        }

    def get_cached_report_state(self) -> dict[str, Any]:
        return {"cash": self._cash or None, "value": self._value or None, "positions": {}}

    def active_order_count(self) -> int:
        return sum(1 for rec in self._records_by_ref.values() if rec.alive())

    def unknown_order_count(self) -> int:
        return sum(1 for rec in self._records_by_ref.values() if rec.execution_unknown)

    def get_shutdown_summary(self) -> dict[str, Any]:
        working = self.active_order_count() > 0
        unknown = self.unknown_order_count() > 0
        return {
            "status": "STOPPED",
            "working_orders_unresolved": working,
            "write_in_flight_unresolved": False,
            "unknown_unresolved": unknown,
            "startup_rejected": not self._startup_ready,
            "rejection_code": self._last_error_code if not self._startup_ready else None,
        }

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
        self._seq += 1
        symbol = _symbol_for_data(data)
        coid = client_order_id or f"{self.store.strategy_id}-ord-{self._seq}"
        meta = getattr(self.store, "contract_metadata", {}).get(symbol, {})
        q_unit: QuantityUnit = (
            quantity_unit
            or meta.get("quantity_unit")
            or self.store.config.default_quantity_unit
        )  # type: ignore[assignment]
        tif_val = kwargs.pop("time_in_force", meta.get("time_in_force", "GTC"))
        venue_ext: dict[str, Any] = {}
        if meta.get("exchange"):
            venue_ext["exchange"] = str(meta["exchange"])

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
            digest = hashlib.sha256(
                canonical_json(
                    {
                        "symbol": req.symbol,
                        "side": req.side.value,
                        "qty": str(req.quantity),
                        "price": None if req.price is None else str(req.price),
                        "coid": coid,
                    }
                ).encode("ascii")
            ).hexdigest()
            notional = (req.quantity * req.price) if req.price is not None else None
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

        outcome = self.store.place_order(req)
        if (
            risk_reservation_id is not None
            and self._risk_port is not None
            and outcome.status == WriteStatus.DEFINITE_REJECT
        ):
            self._risk_port.release_reservation(
                risk_reservation_id, status=WriteStatus.DEFINITE_REJECT
            )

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
            bt_ref = self._seq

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
            exectype=Order.Limit if exectype is None and req.price is not None else (exectype or Order.Market),
        )
        record.addinfo(
            offset=offset or req.position_effect.value.lower(),
            signal_tag=signal_tag or "",
            external_order_id=outcome.order.order_id if outcome.order is not None else coid,
        )
        for extra_k, extra_v in kwargs.items():
            record.info[extra_k] = extra_v

        if outcome.status == WriteStatus.EXECUTION_UNKNOWN or outcome.execution_unknown:
            record.execution_unknown = True
            record.bt_status = Order.Submitted
            self.event_trajectory.append(
                {"kind": "WRITE_UNKNOWN", "client_order_id": coid, "symbol": symbol}
            )
        elif outcome.status == WriteStatus.DEFINITE_REJECT:
            record.bt_status = Order.Rejected
            record.addinfo(
                error_code=outcome.error_code or "REJECTED",
                error_msg=outcome.error_message or "",
            )
            self.event_trajectory.append(
                {
                    "kind": "WRITE_REJECTED",
                    "client_order_id": coid,
                    "symbol": symbol,
                    "error_code": outcome.error_code,
                }
            )
        else:
            if outcome.order is not None:
                record.venue_order_id = outcome.order.order_id
                record.filled_quantity = outcome.order.filled_quantity
                record.avg_fill_price = outcome.order.avg_fill_price
                record.bt_status = map_snapshot_to_bt_status(outcome.order)
            else:
                record.bt_status = Order.Accepted
            self.event_trajectory.append(
                {
                    "kind": "WRITE_SENT",
                    "client_order_id": coid,
                    "symbol": symbol,
                    "bt_status": record.bt_status,
                }
            )

        self._records_by_coid[coid] = record
        self._records_by_ref[bt_ref] = record
        self.notifs.append(record)
        return record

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
            order
            if isinstance(order, LiveOrderRecord)
            else self._records_by_ref.get(int(getattr(order, "ref", -1)))
        )
        if record is None:
            raise KeyError("Order is not tracked by BtApiBroker")
        req = build_cancel_request(record, strategy_id=self.store.strategy_id)
        outcome = self.store.cancel_order(req)
        if outcome.status == WriteStatus.SENT:
            record.bt_status = Order.Canceled
        elif outcome.execution_unknown:
            record.execution_unknown = True
        self.event_trajectory.append(
            {
                "kind": "CANCEL",
                "client_order_id": record.client_order_id,
                "status": outcome.status.value,
            }
        )
        self.notifs.append(record)
        return outcome

    def next(self) -> None:
        """Process one deterministic poll->notify->commit->ACK cycle."""
        envelopes = self.store.drain_events()
        for env in envelopes:
            payload = env.payload
            if isinstance(payload, OrderSnapshot):
                rec = (
                    self._records_by_coid.get(payload.client_order_id)
                    if payload.client_order_id
                    else None
                )
                bt_st = map_snapshot_to_bt_status(payload)
                if rec is not None:
                    rec.venue_order_id = payload.order_id
                    rec.filled_quantity = payload.filled_quantity
                    rec.avg_fill_price = payload.avg_fill_price
                    rec.bt_status = bt_st
                    rec.execution_unknown = False
                    self.notifs.append(rec)
                self.event_trajectory.append(
                    {
                        "kind": "ORDER_EVENT",
                        "symbol": payload.symbol,
                        "client_order_id": payload.client_order_id,
                        "status": payload.status.value,
                        "filled_quantity": str(payload.filled_quantity),
                    }
                )
            elif isinstance(payload, FillSnapshot):
                rec = (
                    self._records_by_coid.get(payload.client_order_id)
                    if payload.client_order_id
                    else None
                )
                if rec is not None and rec.avg_fill_price is None:
                    rec.avg_fill_price = payload.price
                self.event_trajectory.append(
                    {
                        "kind": "FILL_EVENT",
                        "symbol": payload.symbol,
                        "client_order_id": payload.client_order_id,
                        "quantity": str(payload.quantity),
                        "price": str(payload.price),
                    }
                )

    def get_notification(self) -> Any:
        return self.notifs.popleft() if self.notifs else None


class BtApiBroker(BaseBtApiBroker):
    """Primary public live broker class."""


__all__ = ["BaseBtApiBroker", "BtApiBroker", "normalize_shutdown_summary"]
