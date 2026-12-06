"""Isomorphic Backtrader live broker preserving account vs strategy position semantics (I16-S08)."""

from __future__ import annotations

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
    WriteStatus,
)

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
    for attr in ("_dataname", "p_dataname", "_name"):
        val = getattr(data, attr, None)
        if isinstance(val, str) and val:
            return val
    params = getattr(data, "p", None)
    if params is not None and isinstance(getattr(params, "dataname", None), str):
        return str(params.dataname)
    raise ValueError("Unable to resolve instrument symbol from data feed")


def _signed_position_from_snapshots(
    snapshots: tuple[PositionSnapshot, ...], symbol: str
) -> Position:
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
    size_val: int | float = (
        int(net_qty) if net_qty == net_qty.to_integral_value() else float(net_qty)
    )
    return Position(size=size_val, price=avg_px)


class BaseBtApiBroker(BrokerBase):
    """Unified broker driving either ``DirectBtApiStore`` or ``GatewayBtApiStore`` identically."""

    def __init__(self, store: BaseBtApiStore, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.store = store
        self._live_started = False
        self._startup_ready = False
        self._service_execution_session: Any = None
        self._managed_runtime_session: Any = None
        self._seq = 0
        self._records_by_coid: dict[str, LiveOrderRecord] = {}
        self._records_by_ref: dict[int, LiveOrderRecord] = {}
        self.notifs: deque[Any] = deque()
        self.event_trajectory: list[dict[str, Any]] = []
        self._cash = 0.0
        self._value = 0.0

    def _is_market_data_only(self) -> bool:
        return not self.store.config.allows_external_writes

    def attach_service_execution_session(self, session: Any) -> None:
        self._service_execution_session = session

    def attach_managed_runtime_session(self, session: Any) -> None:
        self._managed_runtime_session = session

    def start(self) -> None:
        super().start()
        self.store.start(broker=self)
        self._live_started = True
        self._startup_ready = True

    def stop(self) -> None:
        self._live_started = False
        self.store.stop()
        super().stop()

    def getcash(self) -> float:
        summary = self.store.session.get_account_summary(self.store.route)
        self._cash = float(summary.available_margin)
        return self._cash

    def getvalue(self, datas: Any = None) -> float:
        del datas
        summary = self.store.session.get_account_summary(self.store.route)
        self._value = float(summary.equity)
        return self._value

    def getposition(self, data: Any = None, clone: bool = True) -> Position:
        """Return **account-wide** total position (including unassigned / other-strategy fills)."""
        del clone
        if data is None:
            return Position(size=0, price=0.0)
        symbol = _symbol_for_data(data)
        snaps = self.store.get_verified_account_positions()
        return _signed_position_from_snapshots(snaps, symbol)

    def get_strategy_position(
        self, data: Any, *, strategy_id: str | None = None
    ) -> Position:
        """Return **strategy-attributed** position strictly isolated to ``strategy_id``."""
        symbol = _symbol_for_data(data)
        snaps = self.store.get_verified_strategy_positions(strategy_id=strategy_id)
        return _signed_position_from_snapshots(snaps, symbol)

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
        reduce_only: bool = False,
        post_only: bool = False,
        client_order_id: str | None = None,
        **kwargs: Any,
    ) -> LiveOrderRecord:
        del owner, kwargs
        self._seq += 1
        symbol = _symbol_for_data(data)
        coid = client_order_id or f"{self.store.strategy_id}-ord-{self._seq}"
        q_unit: QuantityUnit = quantity_unit or self.store.config.default_quantity_unit  # type: ignore[assignment]

        req = build_order_request(
            symbol=symbol,
            is_buy=is_buy,
            exectype=exectype,
            size=size,
            price=price,
            plimit=plimit,
            quantity_unit=q_unit,
            position_effect=position_effect,
            reduce_only=reduce_only,
            post_only=post_only,
            client_order_id=coid,
            strategy_id=self.store.strategy_id,
        )
        outcome = self.store.place_order(req)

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
        )
        if outcome.status == WriteStatus.EXECUTION_UNKNOWN or outcome.execution_unknown:
            record.execution_unknown = True
            record.bt_status = Order.Submitted
            self.event_trajectory.append(
                {"kind": "WRITE_UNKNOWN", "client_order_id": coid, "symbol": symbol}
            )
        elif outcome.status == WriteStatus.DEFINITE_REJECT:
            record.bt_status = Order.Rejected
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


__all__ = ["BaseBtApiBroker", "BtApiBroker"]
