"""Stateless projection, recovery, and risk-digest helpers for BaseBtApiBroker (Iter 29 CR29-18)."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Mapping
from decimal import Decimal
from typing import Any

from bt_api_base.contracts import OrderRequest, OrderSnapshot, PositionSnapshot
from bt_api_base.persistence.canonical_json import canonical_json

from ...position import Position
from .order_translator import (
    LiveOrderRecord,
    allocate_bt_order_ref,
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


def compute_closable_summary(
    snaps: tuple[PositionSnapshot, ...],
    symbol: str,
    side: str,
    contract_metadata: Mapping[str, Any],
) -> dict[str, Any]:
    target_pos_side = "LONG" if str(side).strip().lower() == "long" else "SHORT"
    meta = contract_metadata.get(symbol, {}) if isinstance(contract_metadata, Mapping) else {}
    venue = str(meta.get("exchange") or "") if isinstance(meta, Mapping) else ""
    today_total = Decimal("0")
    yesterday_total = Decimal("0")
    for snap in snaps:
        if snap.symbol != symbol or snap.position_side != target_pos_side:
            continue
        ext = snap.venue_extensions
        if not venue and ext.get("exchange"):
            venue = str(ext["exchange"])
        td_qty = Decimal(str(ext.get("today_qty", snap.quantity)))
        yd_qty = Decimal(
            str(ext.get("yesterday_qty", max(Decimal("0"), snap.quantity - td_qty)))
        )
        today_total += max(Decimal("0"), td_qty)
        yesterday_total += max(Decimal("0"), yd_qty)

    def _num(val: Decimal) -> int | float:
        return int(val.to_integral_value()) if val == val.to_integral_value() else float(val)

    return {
        "venue": venue,
        "closable_today": _num(today_total),
        "closable_yesterday": _num(yesterday_total),
        "closable": _num(today_total + yesterday_total),
    }


def build_restored_order_records(
    open_snaps: tuple[OrderSnapshot, ...],
    existing_coids: Mapping[str, LiveOrderRecord],
    get_comminfo: Callable[[str], Any],
) -> list[LiveOrderRecord]:
    restored: list[LiveOrderRecord] = []
    seen = set(existing_coids.keys())
    for snap in open_snaps:
        coid = snap.client_order_id or snap.order_id
        if coid in seen:
            continue
        seen.add(coid)
        rec = LiveOrderRecord(
            bt_ref=allocate_bt_order_ref(),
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
            comminfo=get_comminfo(snap.symbol),
            _accounted_filled_qty=snap.filled_quantity,
            _accounted_notional=(
                snap.filled_quantity * snap.avg_fill_price
                if snap.avg_fill_price is not None
                else Decimal("0")
            ),
        )
        rec.addinfo(restored=True, offset=snap.position_effect.value.lower())
        restored.append(rec)
    return restored


def build_order_risk_digest(req: OrderRequest, coid: str) -> str:
    return hashlib.sha256(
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




def apply_submission_outcome(
    record: LiveOrderRecord,
    outcome: Any,
    *,
    coid: str,
    symbol: str,
    risk_reservation_id: str | None,
    risk_port: Any,
    record_fill_cb: Callable[[LiveOrderRecord], None],
    trajectory: Any,
) -> None:
    from bt_api_base.contracts import WriteStatus
    from ...order import Order

    if outcome.status == WriteStatus.EXECUTION_UNKNOWN or outcome.execution_unknown:
        record.execution_unknown = True
        record.bt_status = Order.Submitted
        if risk_reservation_id is not None and risk_port is not None:
            try:
                risk_port.release_reservation(
                    risk_reservation_id, status=WriteStatus.EXECUTION_UNKNOWN
                )
            except Exception:
                pass
        trajectory.append(
            {"kind": "WRITE_UNKNOWN", "client_order_id": coid, "symbol": symbol}
        )
    elif outcome.status == WriteStatus.DEFINITE_REJECT:
        record.bt_status = Order.Rejected
        record.addinfo(
            error_code=outcome.error_code or "REJECTED",
            error_msg=outcome.error_message or "",
        )
        trajectory.append(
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
            record_fill_cb(record)
        else:
            record.bt_status = Order.Accepted
        trajectory.append(
            {
                "kind": "WRITE_SENT",
                "client_order_id": coid,
                "symbol": symbol,
                "bt_status": record.bt_status,
            }
        )


def project_broker_envelopes(
    envelopes: Any,
    *,
    records_by_coid: Mapping[str, LiveOrderRecord],
    seen_fill_ids: set[str],
    seen_fill_order: Any,
    record_fill_cb: Callable[[LiveOrderRecord], None],
    maybe_settle_risk_cb: Callable[[LiveOrderRecord], None],
    notifs: Any,
    trajectory: Any,
) -> bool:
    from bt_api_base.contracts import FillSnapshot

    saw_order_or_fill = False
    for env in envelopes:
        payload = env.payload
        if isinstance(payload, OrderSnapshot):
            saw_order_or_fill = True
            rec = records_by_coid.get(payload.client_order_id) if payload.client_order_id else None
            bt_st = map_snapshot_to_bt_status(payload)
            if rec is not None:
                prev_st, prev_qty, prev_unk = (
                    rec.bt_status,
                    rec.filled_quantity,
                    rec.execution_unknown,
                )
                rec.venue_order_id = payload.order_id
                if payload.filled_quantity > rec.filled_quantity:
                    rec.filled_quantity = payload.filled_quantity
                if payload.avg_fill_price is not None:
                    rec.avg_fill_price = payload.avg_fill_price
                rec.bt_status = bt_st
                rec.execution_unknown = False
                reject_reason = getattr(payload, "reject_reason", None)
                if reject_reason:
                    rec.addinfo(error_msg=str(reject_reason))
                record_fill_cb(rec)
                maybe_settle_risk_cb(rec)
                if (
                    bt_st != prev_st
                    or rec.filled_quantity != prev_qty
                    or prev_unk
                    or rec._pending_exbits
                ):
                    notifs.append(rec.clone_for_notification())
            trajectory.append(
                {
                    "kind": "ORDER_EVENT",
                    "symbol": payload.symbol,
                    "client_order_id": payload.client_order_id,
                    "status": payload.status.value,
                    "filled_quantity": str(payload.filled_quantity),
                }
            )
        elif isinstance(payload, FillSnapshot):
            fid = (
                str(getattr(payload, "fill_id", "") or "")
                or f"{env.stream_epoch}:{env.sequence}"
            )
            if fid in seen_fill_ids:
                continue
            seen_fill_ids.add(fid)
            seen_fill_order.append(fid)
            if len(seen_fill_order) > 2048:
                seen_fill_ids.discard(seen_fill_order.popleft())
            saw_order_or_fill = True
            rec = records_by_coid.get(payload.client_order_id) if payload.client_order_id else None
            if rec is not None:
                rec._last_fill_price = payload.price
                if rec.avg_fill_price is None:
                    rec.avg_fill_price = payload.price
            trajectory.append(
                {
                    "kind": "FILL_EVENT",
                    "symbol": payload.symbol,
                    "client_order_id": payload.client_order_id,
                    "quantity": str(payload.quantity),
                    "price": str(payload.price),
                }
            )
        elif isinstance(payload, PositionSnapshot):
            saw_order_or_fill = True
    return saw_order_or_fill


__all__ = [
    "project_broker_envelopes",
    "apply_submission_outcome",
    "_position_from_snapshots",
    "_symbol_for_data",
    "build_order_risk_digest",
    "build_restored_order_records",
    "compute_closable_summary",
    "normalize_shutdown_summary",
]
