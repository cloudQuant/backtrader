"""Decimal-exact translation between Backtrader orders and L0 session contracts (I16-S08)."""

from __future__ import annotations

import copy
import math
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

from ...order import _ORDER_REF_LOCK, Order, OrderBase, OrderExecutionBit
from ...position import Position, trade_key_from_order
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
    _pending_holder: list[Any] | None = None

    def iterpending(self):
        if self._pending_holder:
            items = tuple(self._pending_holder)
            self._pending_holder.clear()
            return iter(items)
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


@dataclass(eq=False)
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
    risk_reservation_id: str | None = None
    risk_settled: bool = False
    _accounted_filled_qty: Decimal = Decimal("0")
    _accounted_notional: Decimal = Decimal("0")
    _last_fill_price: Decimal | None = None
    _total_commission: float = 0.0
    _executed_dt: float = 0.0
    _all_exbits: list[Any] = field(default_factory=list)
    _pending_exbits: list[Any] = field(default_factory=list)

    def __eq__(self, other: object) -> bool:
        return other is not None and getattr(other, "ref", None) == self.bt_ref

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    def __hash__(self) -> int:
        return hash(self.bt_ref)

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
            else (
                float(self._last_fill_price)
                if self._last_fill_price is not None and f_qty > 0
                else (float(self.price) if self.price is not None and f_qty > 0 else None)
            )
        )
        rem = max(0.0, float(self.quantity - self.filled_quantity))
        pnl_total = sum(float(getattr(b, "pnl", 0.0) or 0.0) for b in self._all_exbits)
        mult = float(getattr(self.comminfo, "_mult", 1.0) or 1.0) if self.comminfo is not None else 1.0
        return _LiveExecutedView(
            size=signed_fill if f_qty > 0 else 0.0,
            price=px,
            comm=self._total_commission,
            value=(f_qty * px * mult) if (px is not None and f_qty > 0) else 0.0,
            pnl=pnl_total,
            remsize=rem,
            dt=self._executed_dt,
            exbits=tuple(self._all_exbits),
            _pending_holder=self._pending_exbits,
        )

    def clone_for_notification(self) -> LiveOrderRecord:
        """Create a point-in-time notification snapshot carrying newly pending execution bits."""
        snap = copy.copy(self)
        snap.info = copy.copy(self.info)
        snap._all_exbits = list(self._all_exbits)
        snap._pending_exbits = list(self._pending_exbits)
        self._pending_exbits.clear()
        return snap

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


def record_fill_progress_on_order(
    record: LiveOrderRecord,
    trade_positions: dict[tuple[str, Any], Position],
    comminfo: Any,
) -> None:
    """Append an incremental ``OrderExecutionBit`` whenever ``filled_quantity`` advances."""
    delta_qty = record.filled_quantity - record._accounted_filled_qty
    if delta_qty <= 0:
        return
    if record.avg_fill_price is not None:
        total_notional = record.filled_quantity * record.avg_fill_price
        inc_notional = total_notional - record._accounted_notional
        exec_px_dec = (
            (inc_notional / delta_qty)
            if record._accounted_filled_qty > 0 and inc_notional > 0
            else record.avg_fill_price
        )
    elif record._last_fill_price is not None:
        exec_px_dec = record._last_fill_price
    elif record.price is not None:
        exec_px_dec = record.price
    else:
        fallback_px = 0.0
        if record.data is not None and hasattr(record.data, "close"):
            try:
                if len(record.data) > 0:
                    fallback_px = float(record.data.close[0])
            except Exception:
                fallback_px = 0.0
        exec_px_dec = Decimal(str(fallback_px if math.isfinite(fallback_px) else 0.0))

    record._accounted_filled_qty = record.filled_quantity
    record._accounted_notional += delta_qty * exec_px_dec
    record.comminfo = comminfo
    exec_px = float(exec_px_dec)
    signed_delta = float(delta_qty) if record.side == OrderSide.BUY else -float(delta_qty)

    tkey = (record.symbol, trade_key_from_order(record))
    pos = trade_positions.get(tkey)
    if pos is None:
        pos = Position()
        trade_positions[tkey] = pos
    prev_price = pos.price
    psize, pprice, opened, closed = pos.update(signed_delta, exec_px)
    mult = float(getattr(comminfo, "_mult", 1.0) or 1.0) if comminfo is not None else 1.0
    is_unit_margin_placeholder = (
        comminfo is not None
        and not bool(getattr(comminfo, "_stocklike", True))
        and not bool(getattr(comminfo, "_automargin", False))
        and getattr(comminfo, "_margin", None) == 1.0
    )
    if is_unit_margin_placeholder:
        openedvalue = abs(opened) * exec_px * mult if opened else 0.0
        closedvalue = abs(closed) * exec_px * mult if closed else 0.0
    else:
        openedvalue = comminfo.getvaluesize(opened, exec_px) if opened else 0.0
        closedvalue = comminfo.getvaluesize(closed, exec_px) if closed else 0.0
    pnl = comminfo.profitandloss(-closed, prev_price, exec_px) if closed else 0.0

    dt_val = 0.0
    if record.data is not None and hasattr(record.data, "datetime"):
        try:
            if len(record.data) > 0:
                dt_val = float(record.data.datetime[0])
        except Exception:
            dt_val = 0.0
    record._executed_dt = dt_val
    exbit = OrderExecutionBit(
        dt=dt_val,
        size=signed_delta,
        price=exec_px,
        closed=closed,
        closedvalue=closedvalue,
        closedcomm=0.0,
        opened=opened,
        openedvalue=openedvalue,
        openedcomm=0.0,
        pnl=pnl,
        psize=psize,
        pprice=pprice,
    )
    record._all_exbits.append(exbit)
    record._pending_exbits.append(exbit)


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


def allocate_bt_order_ref() -> int:
    """Allocate a globally unique Backtrader order ref from ``OrderBase.refbasis`` (CR28-27)."""
    with _ORDER_REF_LOCK:
        return int(next(OrderBase.refbasis))


def estimate_order_notional(
    req: OrderRequest,
    data: Any,
    store: Any,
    meta: dict[str, Any] | None = None,
) -> Decimal | None:
    """Estimate order notional in account quote/contract units for Risk admission (CR28-05)."""
    ref_px = req.price
    if ref_px is None or ref_px <= 0:
        tk = getattr(data, "latest_ticker", None) if not isinstance(data, str) else None
        if tk is not None:
            cand = (
                getattr(tk, "ask_price", None)
                if req.side == OrderSide.BUY
                else getattr(tk, "bid_price", None)
            ) or getattr(tk, "last_price", None)
            if cand is not None and _to_decimal(cand) > 0:
                ref_px = _to_decimal(cand)
        if (ref_px is None or ref_px <= 0) and not isinstance(data, str) and hasattr(data, "close"):
            try:
                if len(data) > 0:
                    c0 = float(data.close[0])
                    if math.isfinite(c0) and c0 > 0:
                        ref_px = Decimal(str(c0))
            except Exception:
                pass
        if (ref_px is None or ref_px <= 0) and store is not None:
            try:
                tk2 = store.session.get_ticker(store.route, req.symbol)
                cand2 = (
                    getattr(tk2, "ask_price", None)
                    if req.side == OrderSide.BUY
                    else getattr(tk2, "bid_price", None)
                ) or getattr(tk2, "last_price", None)
                if cand2 is not None and _to_decimal(cand2) > 0:
                    ref_px = _to_decimal(cand2)
            except Exception:
                pass
    if ref_px is None or ref_px <= 0:
        return None
    mult = Decimal("1")
    if meta and req.quantity_unit in ("contracts", "lots"):
        raw_m = meta.get("multiplier")
        if raw_m is not None:
            try:
                m_dec = _to_decimal(raw_m)
                if m_dec > 0:
                    mult = m_dec
            except Exception:
                pass
    return abs(req.quantity) * ref_px * mult


def is_definite_pre_send_error(exc: BaseException) -> bool:
    """Return True only when exception proves order never reached the transport/venue (CR28-27)."""
    name = type(exc).__name__
    return isinstance(exc, (ValueError, TypeError)) or name in {
        "LiveCompositionError",
        "ShadowWriteBlockedError",
        "WriteAdmissionDeniedError",
        "ExplicitCloseOffsetRequiredError",
        "CapabilityNotSupportedError",
        "BtApiConfigurationError",
    }


def apply_cancel_outcome(
    record: LiveOrderRecord,
    outcome: Any,
    trade_positions: dict[tuple[str, Any], Position],
    comminfo: Any,
    settle_cb: Any,
) -> None:
    """Update order state on cancel response without confusing SENT ack with terminal Canceled (CR28-27)."""
    from bt_api_base.contracts import WriteStatus

    if outcome.execution_unknown or outcome.status == WriteStatus.EXECUTION_UNKNOWN:
        record.execution_unknown = True
        return
    if outcome.status == WriteStatus.SENT:
        snap = getattr(outcome, "order", None)
        if snap is not None:
            record.venue_order_id = snap.order_id or record.venue_order_id
            if snap.filled_quantity > record.filled_quantity:
                record.filled_quantity = snap.filled_quantity
                if snap.avg_fill_price is not None:
                    record.avg_fill_price = snap.avg_fill_price
                record_fill_progress_on_order(record, trade_positions, comminfo)
            if snap.status in {
                OrderLifecycleStatus.CANCELED,
                OrderLifecycleStatus.EXPIRED,
                OrderLifecycleStatus.FILLED,
                OrderLifecycleStatus.REJECTED,
            }:
                record.bt_status = map_snapshot_to_bt_status(snap)
                settle_cb(record)
                return
        record.addinfo(cancel_requested=True)


__all__ = [
    "LiveOrderRecord",
    "allocate_bt_order_ref",
    "apply_cancel_outcome",
    "build_cancel_request",
    "build_close_plan_request",
    "build_order_request",
    "estimate_order_notional",
    "is_definite_pre_send_error",
    "map_snapshot_to_bt_status",
    "record_fill_progress_on_order",
    "resolve_position_effect",
    "resolve_time_in_force",
]
