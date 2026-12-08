"""Decimal-exact translation between Backtrader orders and L0 session contracts (I16-S08)."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any

from bt_api_base.contracts import (
    CancelOrderRequest,
    ClosePlanRequest,
    OrderLifecycleStatus,
    OrderRequest,
    OrderSide,
    OrderSnapshot,
    OrderType,
    PositionEffect,
    QuantityUnit,
    TimeInForce,
)

from ...order import Order
from ...utils import AutoOrderedDict


def _to_decimal(val: Any) -> Decimal:
    if isinstance(val, Decimal):
        return val
    return Decimal(str(val))


@dataclass(slots=True)
class _LiveOrderParams:
    simulated: bool = False


@dataclass(slots=True)
class _LiveCreatedView:
    size: float = 0.0
    price: float | None = None


@dataclass(slots=True)
class _LiveExecutedView:
    size: float = 0.0
    price: float | None = None
    comm: float = 0.0
    value: float = 0.0
    pnl: float = 0.0
    remsize: float = 0.0
    dt: float = 0.0
    exbits: tuple[Any, ...] = ()

    def iterpending(self):
        return iter(())


_STATUS_NAMES: dict[int, str] = {
    Order.Created: "Created",
    Order.Submitted: "Submitted",
    Order.Accepted: "Accepted",
    Order.Partial: "Partial",
    Order.Completed: "Completed",
    Order.Canceled: "Canceled",
    Order.Expired: "Expired",
    Order.Margin: "Margin",
    Order.Rejected: "Rejected",
}


@dataclass
class LiveOrderRecord:
    """Broker-side tracking record bridging a Backtrader Order interface to L0 order state."""

    Created = Order.Created
    Submitted = Order.Submitted
    Accepted = Order.Accepted
    Partial = Order.Partial
    Completed = Order.Completed
    Canceled = Order.Canceled
    Expired = Order.Expired
    Margin = Order.Margin
    Rejected = Order.Rejected
    Historical = Order.Historical

    bt_ref: int
    symbol: str
    side: OrderSide
    order_type: OrderType
    quantity: Decimal
    quantity_unit: QuantityUnit
    price: Decimal | None
    client_order_id: str
    venue_order_id: str | None = None
    bt_status: int = Order.Submitted
    filled_quantity: Decimal = Decimal("0")
    avg_fill_price: Decimal | None = None
    execution_unknown: bool = False
    bt_order: Any = None
    owner: Any = None
    data: Any = None
    exectype: int = Order.Limit
    tradeid: int = 0
    histnotify: bool = True
    comminfo: Any = None
    p: _LiveOrderParams = field(default_factory=_LiveOrderParams)
    info: AutoOrderedDict = field(default_factory=AutoOrderedDict)

    @property
    def ref(self) -> int:
        return self.bt_ref

    @property
    def status(self) -> int:
        return self.bt_status

    @status.setter
    def status(self, val: int) -> None:
        self.bt_status = val

    @property
    def size(self) -> float:
        q = float(self.quantity)
        return q if self.side == OrderSide.BUY else -q

    @property
    def created(self) -> _LiveCreatedView:
        px = float(self.price) if self.price is not None else None
        return _LiveCreatedView(size=self.size, price=px)

    @property
    def executed(self) -> _LiveExecutedView:
        f_qty = float(self.filled_quantity)
        signed_fill = f_qty if self.side == OrderSide.BUY else -f_qty
        px = (
            float(self.avg_fill_price)
            if self.avg_fill_price is not None
            else (float(self.price) if self.price is not None and f_qty > 0 else None)
        )
        rem = max(0.0, float(self.quantity - self.filled_quantity))
        return _LiveExecutedView(
            size=signed_fill if f_qty > 0 else 0.0,
            price=px,
            comm=0.0,
            value=(f_qty * px) if (px is not None and f_qty > 0) else 0.0,
            remsize=rem,
        )

    def getstatusname(self, status: int | None = None) -> str:
        st = self.bt_status if status is None else status
        return _STATUS_NAMES.get(st, "Unknown")

    def alive(self) -> bool:
        return self.bt_status in {
            Order.Created,
            Order.Submitted,
            Order.Accepted,
            Order.Partial,
        }

    def isbuy(self) -> bool:
        return self.side == OrderSide.BUY

    def issell(self) -> bool:
        return self.side == OrderSide.SELL

    def addinfo(self, **kwargs: Any) -> None:
        for k, v in kwargs.items():
            self.info[k] = v


_OFFSET_MAP: dict[str, PositionEffect] = {
    "open": PositionEffect.OPEN,
    "close": PositionEffect.CLOSE,
    "close_today": PositionEffect.CLOSE_TODAY,
    "close_yesterday": PositionEffect.CLOSE_YESTERDAY,
    "auto": PositionEffect.AUTO,
}

_TIF_MAP: dict[str, TimeInForce] = {
    "GTC": TimeInForce.GTC,
    "IOC": TimeInForce.IOC,
    "FOK": TimeInForce.FOK,
    "DAY": TimeInForce.DAY,
    "GFD": TimeInForce.DAY,
    "GTX": TimeInForce.GTC,
}


def resolve_position_effect(
    position_effect: PositionEffect | str = PositionEffect.AUTO,
    offset: str | None = None,
) -> PositionEffect:
    if offset is not None and position_effect in (PositionEffect.AUTO, "AUTO"):
        norm = str(offset).strip().lower()
        if norm in _OFFSET_MAP:
            return _OFFSET_MAP[norm]
    if isinstance(position_effect, PositionEffect):
        return position_effect
    norm_pe = str(position_effect).strip()
    if norm_pe.lower() in _OFFSET_MAP:
        return _OFFSET_MAP[norm_pe.lower()]
    return PositionEffect(norm_pe.upper())


def resolve_time_in_force(raw_tif: TimeInForce | str | None) -> TimeInForce:
    if isinstance(raw_tif, TimeInForce):
        return raw_tif
    if raw_tif is None:
        return TimeInForce.GTC
    return _TIF_MAP.get(str(raw_tif).strip().upper(), TimeInForce.GTC)


def build_order_request(
    *,
    symbol: str,
    is_buy: bool,
    exectype: int | None,
    size: Decimal | int | str,
    price: Decimal | int | str | None,
    plimit: Decimal | int | str | None = None,
    quantity_unit: QuantityUnit = "base",
    position_effect: PositionEffect | str = PositionEffect.AUTO,
    offset: str | None = None,
    reduce_only: bool = False,
    post_only: bool = False,
    client_order_id: str,
    strategy_id: str,
    time_in_force: TimeInForce | str = TimeInForce.GTC,
    venue_extensions: dict[str, Any] | None = None,
) -> OrderRequest:
    side = OrderSide.BUY if is_buy else OrderSide.SELL
    qty = abs(_to_decimal(size))
    eff = resolve_position_effect(position_effect, offset=offset)
    tif = resolve_time_in_force(time_in_force)

    if exectype in (None, Order.Market):
        otype = OrderType.MARKET
        lim_px = None
        stop_px = None
    elif exectype == Order.Limit:
        otype = OrderType.POST_ONLY if post_only else OrderType.LIMIT
        lim_px = _to_decimal(price) if price is not None else None
        stop_px = None
    elif exectype == Order.Stop:
        otype = OrderType.STOP_MARKET
        lim_px = None
        stop_px = _to_decimal(price) if price is not None else None
    elif exectype == Order.StopLimit:
        otype = OrderType.STOP_LIMIT
        stop_px = _to_decimal(price) if price is not None else None
        lim_px = _to_decimal(plimit if plimit is not None else price)
    else:
        otype = OrderType.LIMIT if price is not None else OrderType.MARKET
        lim_px = _to_decimal(price) if price is not None else None
        stop_px = None

    return OrderRequest(
        symbol=symbol,
        side=side,
        order_type=otype,
        quantity=qty,
        quantity_unit=quantity_unit,
        price=lim_px,
        stop_price=stop_px,
        time_in_force=tif,
        position_effect=eff,
        reduce_only=reduce_only,
        post_only=post_only,
        client_order_id=client_order_id,
        strategy_id=strategy_id,
        venue_extensions=dict(venue_extensions or {}),
    )


def build_close_plan_request(
    *,
    symbol: str,
    is_buy: bool,
    size: Decimal | int | str,
    price: Decimal | int | str | None = None,
    quantity_unit: QuantityUnit = "lots",
    prefer_close_today: bool = True,
    strategy_id: str,
) -> ClosePlanRequest:
    return ClosePlanRequest(
        symbol=symbol,
        side=OrderSide.BUY if is_buy else OrderSide.SELL,
        order_type=OrderType.LIMIT if price is not None else OrderType.MARKET,
        total_quantity=abs(_to_decimal(size)),
        quantity_unit=quantity_unit,
        price=_to_decimal(price) if price is not None else None,
        prefer_close_today=prefer_close_today,
        strategy_id=strategy_id,
    )


def build_cancel_request(record: LiveOrderRecord, *, strategy_id: str) -> CancelOrderRequest:
    return CancelOrderRequest(
        symbol=record.symbol,
        order_id=record.venue_order_id,
        client_order_id=record.client_order_id,
        strategy_id=strategy_id,
    )


def map_snapshot_to_bt_status(snap: OrderSnapshot) -> int:
    mapping = {
        OrderLifecycleStatus.SUBMITTED: Order.Submitted,
        OrderLifecycleStatus.OPEN: Order.Accepted,
        OrderLifecycleStatus.PARTIALLY_FILLED: Order.Partial,
        OrderLifecycleStatus.FILLED: Order.Completed,
        OrderLifecycleStatus.CANCELED: Order.Canceled,
        OrderLifecycleStatus.REJECTED: Order.Rejected,
        OrderLifecycleStatus.EXPIRED: Order.Expired,
        OrderLifecycleStatus.EXECUTION_UNKNOWN: Order.Submitted,
    }
    return mapping.get(snap.status, Order.Submitted)


__all__ = [
    "LiveOrderRecord",
    "build_cancel_request",
    "build_close_plan_request",
    "build_order_request",
    "map_snapshot_to_bt_status",
    "resolve_position_effect",
    "resolve_time_in_force",
]
