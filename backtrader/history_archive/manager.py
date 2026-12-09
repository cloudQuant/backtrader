"""Runtime coordinator for bounded order/fill/trade archiving and spill replay (Iteration 52)."""

from __future__ import annotations

import collections
import dataclasses
import itertools
import json
from typing import Any, Deque, Dict, Iterator, List, Optional, Sequence, Set, Tuple

from ..order import OrderBase, OrderData, OrderExecutionBit, _BoundedExBitRing
from ..trade import Trade, _BoundedTradeHistoryView
from ..utils.date import num2date
from .errors import HistoryArchiveError
from .schema import decode_order_info_json, encode_order_info_json
from .types import (
    SCHEMA_VERSION,
    DataEventRecord,
    FillRecord,
    HistoryPolicy,
    OrderEventRecord,
    RunArchiveStatus,
    SettlementRecord,
    TradeHistoryRecord,
    TradeRecord,
)
from .writer import DeliveryDeltaTuple, HistoryArchiveWriter

_TERMINAL_ORDER_STATUSES = frozenset(
    (
        OrderBase.Completed,
        OrderBase.Canceled,
        OrderBase.Expired,
        OrderBase.Margin,
        OrderBase.Rejected,
    )
)


class _SpilledNotifRef:
    """Lightweight spill token replacing Order clones once live_notif_clones hits 4,096."""

    __slots__ = ("event_seq", "order_ref", "has_fills", "simulated")
    owner = None

    def __init__(
        self,
        event_seq: int,
        order_ref: int,
        *,
        has_fills: bool = False,
        simulated: bool = False,
    ) -> None:
        self.event_seq = int(event_seq)
        self.order_ref = int(order_ref)
        self.has_fills = bool(has_fills)
        self.simulated = bool(simulated)


class _ReplayedOrderView:  # pylint: disable=too-many-instance-attributes
    """Read-only Order notification view reconstructed from SQLite during <=512 spill replay."""

    Market, Close, Limit, Stop, StopLimit, StopTrail, StopTrailLimit, Historical = range(8)
    Buy, Sell = range(2)
    (
        Created,
        Submitted,
        Accepted,
        Partial,
        Completed,
        Canceled,
        Expired,
        Margin,
        Rejected,
    ) = range(9)
    Cancelled = Canceled

    def __init__(
        self,
        ev_row: Any,
        fill_rows: Sequence[Any],
        *,
        data: Any,
        owner: Any,
        broker: Any,
        comminfo: Any,
    ) -> None:
        self.ref = int(ev_row["order_ref"])
        self.ordtype = int(ev_row["ordtype"])
        self.exectype = int(ev_row["exectype"])
        self.status = int(ev_row["status"])
        self.tradeid = int(ev_row["tradeid"])
        self.valid = ev_row["valid_dt"]
        self.transmit = bool(ev_row["transmit_flag"])
        self.simulated = bool(ev_row["simulated_flag"])
        self.histnotify = bool(ev_row["histnotify_flag"])
        self.data = data
        self.owner = owner
        self.broker = broker
        self.comminfo = comminfo
        self.size = float(ev_row["created_size"])
        raw_info = (
            ev_row["delivered_info_json"]
            if ev_row["delivered_info_json"] is not None
            else ev_row["emitted_info_json"]
        )
        self.info = decode_order_info_json(str(raw_info or "{}"))
        c_px = (
            ev_row["delivered_created_price"]
            if ev_row["delivered_created_price"] is not None
            else ev_row["emitted_created_price"]
        )
        c_plim = (
            ev_row["delivered_pricelimit"]
            if ev_row["delivered_pricelimit"] is not None
            else ev_row["emitted_pricelimit"]
        )
        self.price = c_px
        self.pricelimit = c_plim
        self.trailamount = ev_row["emitted_trailamount"]
        self.trailpercent = ev_row["emitted_trailpercent"]

        self.created = OrderData(
            dt=float(ev_row["created_dt"]),
            size=float(ev_row["created_size"]),
            price=float(c_px) if c_px is not None else 0.0,
            pricelimit=float(c_plim) if c_plim is not None else 0.0,
            pclose=float(c_px) if c_px is not None else 0.0,
            trailamount=float(self.trailamount or 0.0),
            trailpercent=float(self.trailpercent or 0.0),
        )
        exec_od = OrderData(
            dt=float(ev_row["executed_dt"]),
            size=float(ev_row["executed_size"]),
            price=float(ev_row["executed_price"]),
            remsize=float(ev_row["executed_remsize"]),
        )
        exec_od.dt = float(ev_row["executed_dt"])
        exec_od.size = float(ev_row["executed_size"])
        exec_od.remsize = float(ev_row["executed_remsize"])
        exec_od.price = float(ev_row["executed_price"])
        exec_od.value = float(ev_row["executed_value"])
        exec_od.comm = float(ev_row["executed_comm"])
        exec_od.pnl = float(ev_row["executed_pnl"])
        exec_od.margin = ev_row["executed_margin"]
        exec_od.psize = float(ev_row["executed_psize"])
        exec_od.pprice = float(ev_row["executed_pprice"])
        bits = [
            OrderExecutionBit(
                dt=float(fr["dt"]),
                size=float(fr["size"]),
                price=float(fr["price"]),
                closed=float(fr["closed"]),
                closedvalue=float(fr["closedvalue"]),
                closedcomm=float(fr["closedcomm"]),
                opened=float(fr["opened"]),
                openedvalue=float(fr["openedvalue"]),
                openedcomm=float(fr["openedcomm"]),
                pnl=float(fr["pnl"]),
                psize=float(fr["psize"]),
                pprice=float(fr["pprice"]),
            )
            for fr in fill_rows
        ]
        exec_od.exbits = collections.deque(bits)
        exec_od.p1 = 0
        exec_od.p2 = len(bits)
        self.executed = exec_od
        self.p = type(
            "_ReplayedParams",
            (),
            {
                "owner": owner,
                "data": data,
                "size": self.size,
                "price": self.price,
                "pricelimit": self.pricelimit,
                "exectype": self.exectype,
                "valid": self.valid,
                "tradeid": self.tradeid,
                "simulated": self.simulated,
                "histnotify": self.histnotify,
            },
        )()

    def isbuy(self) -> bool:
        """True if Buy order."""
        return self.ordtype == OrderBase.Buy

    def issell(self) -> bool:
        """True if Sell order."""
        return self.ordtype == OrderBase.Sell

    def alive(self) -> bool:
        """True if status is non-terminal."""
        return self.status not in _TERMINAL_ORDER_STATUSES

    def getstatusname(self, status: Optional[int] = None) -> str:
        """Return status name string."""
        idx = self.status if status is None else int(status)
        return OrderBase.Status[idx]

    def getordername(self, exectype: Optional[int] = None) -> str:
        """Return execution type name string."""
        idx = self.exectype if exectype is None else int(exectype)
        return OrderBase.ExecTypes[idx]

    def ordtypename(self, ordtype: Optional[int] = None) -> str:
        """Return Buy/Sell name string."""
        idx = self.ordtype if ordtype is None else int(ordtype)
        return OrderBase.OrdTypes[idx]

    @property
    def position_side(self) -> Any:
        """Read-only position_side from info."""
        return self.info.get("position_side")

    @property
    def offset(self) -> Any:
        """Read-only offset from info."""
        return self.info.get("offset")


def _extract_instrument_id(data: Any) -> str:
    if data is None:
        return ""
    inst_id = getattr(data, "instrument_id", None)
    if inst_id:
        return str(inst_id)
    name = getattr(data, "_name", None)
    if name:
        return str(name)
    return f"data_{getattr(data, '_id', 0)}"


def _format_trading_day(dt_num: float) -> str:
    if dt_num is None or dt_num < 1.0:
        return ""
    try:
        return str(num2date(float(dt_num)).strftime("%Y-%m-%d"))
    except (ValueError, OverflowError):
        return ""


def _safe_event_dt(order: Any, broker: Any) -> float:
    ex_dt = getattr(order.executed, "dt", None)
    if isinstance(ex_dt, (int, float)) and float(ex_dt) >= 1.0:
        return float(ex_dt)
    eng_dt = getattr(broker, "_engine_dt_num", None)
    if isinstance(eng_dt, (int, float)) and float(eng_dt) >= 1.0:
        return float(eng_dt)
    data = getattr(order, "data", None)
    if data is not None and not getattr(data, "_is_archived_dynamic_data", False):
        try:
            if len(data) > 0:
                return float(data.datetime[0])
        except Exception:  # pylint: disable=broad-exception-caught
            pass
    cr_dt = getattr(order.created, "dt", None)
    if isinstance(cr_dt, (int, float)) and float(cr_dt) >= 1.0:
        return float(cr_dt)
    return 0.0


class HistoryArchiveManager:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """Runtime manager coordinating PENDING_FLUSH, spill replay, and post-COMMIT reclaim."""

    def __init__(self, *, policy: HistoryPolicy, run_id: str) -> None:
        self.policy = policy
        self.run_id = run_id
        self.writer = HistoryArchiveWriter(policy=policy, run_id=run_id)
        self._seq_gen = itertools.count(1)
        self._max_generated_seq: int = 0

        # Bounded PENDING_FLUSH buffers
        self._pending_order_events: List[OrderEventRecord] = []
        self._pending_order_event_idx_by_seq: Dict[int, int] = {}
        self._pending_delivery_deltas: List[DeliveryDeltaTuple] = []
        self._pending_fills: List[FillRecord] = []
        self._pending_trades: List[TradeRecord] = []
        self._pending_trade_history: List[TradeHistoryRecord] = []
        self._pending_data_events: List[DataEventRecord] = []
        self._pending_settlements: List[SettlementRecord] = []
        self._pending_rows: int = 0
        self._pending_bytes: int = 0
        self._pending_latest_status_by_ref: Dict[int, int] = {}

        # Per-order fill/bit tracking & group tracking
        self._emitted_bits_by_order: Dict[int, int] = {}
        self._flushed_bits_in_pending: List[Tuple[int, int]] = []
        self._committed_bits_by_order: Dict[int, int] = {}
        self._fill_event_seq_map: "collections.OrderedDict[Tuple[int, int], int]" = (
            collections.OrderedDict()
        )
        self._oco_members_by_leader: Dict[int, Set[int]] = collections.defaultdict(set)
        self._bracket_members_by_leader: Dict[int, Set[int]] = collections.defaultdict(set)

        # Post-clear awaiting-COMMIT retention (never released before SQLite COMMIT!)
        self._uncommitted_notif_clones: Deque[Tuple[int, Any]] = collections.deque()
        self._cleared_terminal_orders: Dict[int, int] = {}  # order_ref -> terminal_event_seq
        self._terminal_order_seqs: Dict[int, int] = {}  # order_ref -> terminal_event_seq
        self._cleared_closed_trades: Deque[Tuple[int, Any, Any, Any]] = collections.deque()
        self._queued_closed_trade_ids: Set[int] = set()
        self._pending_th_steps: List[Tuple[Any, int]] = []  # (Trade, exclusive_step)
        self._committed_th_steps: Dict[int, Tuple[Any, int]] = {}
        self._last_reclaimed_seq: int = 0

        # Live notification clone & phase watermarks (for AC52-31 & B4..B6)
        self.current_phase: str = "init"
        self.live_notif_clone_count: int = 0
        self.peak_live_notif_clones: int = 0
        self.peak_submit_notif_clones: int = 0
        self.peak_match_notif_clones: int = 0
        self.peak_pending_flush_rows: int = 0
        self.peak_pending_flush_bytes: int = 0
        self.spilled_notif_count: int = 0
        self.replayed_notif_count: int = 0

    @property
    def closed(self) -> bool:
        """True once underlying SQLite writer is closed."""
        return self.writer.closed

    @property
    def status(self) -> RunArchiveStatus:
        """Current durable or terminal RunArchiveStatus."""
        return self.writer.status

    @property
    def last_committed_seq(self) -> int:
        """Latest event_seq durably committed to SQLite run_meta."""
        return self.writer.last_committed_seq

    @property
    def pending_flush_rows(self) -> int:
        """Current row count buffered in PENDING_FLUSH."""
        return self._pending_rows

    @property
    def pending_flush_bytes(self) -> int:
        """Current estimated byte count buffered in PENDING_FLUSH."""
        return self._pending_bytes

    def start_transaction_zero(self) -> None:
        """Execute mandatory Transaction-0 INCOMPLETE before any data feed opens."""
        self.writer.begin_transaction_zero()

    def next_seq(self) -> int:
        """Allocate next global monotonic event_seq."""
        seq = next(self._seq_gen)
        self._max_generated_seq = seq
        return seq

    def set_phase(self, phase: str) -> None:
        """Tag current execution phase ('submit' | 'match' | 'notify' | 'clear') for telemetry."""
        self.current_phase = phase

    def _bump_pending(self, rows: int, est_bytes: int) -> None:
        self._pending_rows += rows
        self._pending_bytes += est_bytes
        self.peak_pending_flush_rows = max(self.peak_pending_flush_rows, self._pending_rows)
        self.peak_pending_flush_bytes = max(self.peak_pending_flush_bytes, self._pending_bytes)

    def _maybe_segmented_flush(self) -> bool:
        if (
            self._pending_rows >= self.policy.batch_max_rows
            or self._pending_bytes >= self.policy.batch_max_bytes
        ):
            self.flush_pending_batch()
            return True
        return False

    def flush_for_inproc_reader(self) -> int:
        """Flush all pending events (including non-terminal orders) before opening a cursor."""
        return self.flush_pending_batch()

    def flush_pending_batch(self, *, final_status: Optional[RunArchiveStatus] = None) -> int:
        """Commit all buffered records atomically with run_meta.last_committed_seq."""
        committed_seq = self.writer.commit_batch(
            order_events=self._pending_order_events,
            delivery_deltas=self._pending_delivery_deltas,
            fills=self._pending_fills,
            trades=self._pending_trades,
            trade_history=self._pending_trade_history,
            data_events=self._pending_data_events,
            settlements=self._pending_settlements,
            batch_max_seq=self._max_generated_seq,
            final_status=final_status,
        )
        for oref, bit_end in self._flushed_bits_in_pending:
            prev = self._committed_bits_by_order.get(oref, 0)
            if bit_end > prev:
                self._committed_bits_by_order[oref] = bit_end
        for trade_obj, step_excl in self._pending_th_steps:
            tid = id(trade_obj)
            prev_pair = self._committed_th_steps.get(tid)
            if prev_pair is None or step_excl > prev_pair[1]:
                self._committed_th_steps[tid] = (trade_obj, step_excl)

        self._pending_order_events.clear()
        self._pending_order_event_idx_by_seq.clear()
        self._pending_delivery_deltas.clear()
        self._pending_fills.clear()
        self._pending_trades.clear()
        self._pending_trade_history.clear()
        self._pending_data_events.clear()
        self._pending_settlements.clear()
        self._flushed_bits_in_pending.clear()
        self._pending_th_steps.clear()
        self._pending_latest_status_by_ref.clear()
        self._pending_rows = 0
        self._pending_bytes = 0
        return committed_seq

    def register_order_groups(
        self, order: Any, *, oco_leader_ref: Optional[int], bracket_leader_ref: Optional[int]
    ) -> None:
        """Track OCO and bracket group membership so groups reclaim atomically at terminal end."""
        oref = int(order.ref)
        if oco_leader_ref is not None:
            self._oco_members_by_leader[int(oco_leader_ref)].add(oref)
        if bracket_leader_ref is not None:
            self._bracket_members_by_leader[int(bracket_leader_ref)].add(oref)

    def on_broker_order_admitted(self, order: Any, broker: Any) -> None:
        """Enforce max_active_orders, install _BoundedExBitRing, and register active order."""
        oref = int(order.ref)
        active_map = broker._active_orders_by_ref  # pylint: disable=protected-access
        if oref not in active_map and len(active_map) >= self.policy.max_active_orders:
            raise HistoryArchiveError(
                f"Concurrent active unarchived orders ({len(active_map)}) reached "
                f"max_active_orders={self.policy.max_active_orders}"
            )
        order.executed.enable_bounded_ring(max_items=self.policy.active_detail_max_items)
        active_map[oref] = order

    def on_broker_notify(  # pylint: disable=too-many-locals,too-many-branches
        self, order: Any, broker: Any
    ) -> Any:
        """Freeze immutable OrderEventRecord + FillRecords at emission time; spill if > 4,096."""
        oref = int(order.ref)
        order.executed.enable_bounded_ring(max_items=self.policy.active_detail_max_items)
        active_map = broker._active_orders_by_ref  # pylint: disable=protected-access
        if oref not in active_map:
            if len(active_map) >= self.policy.max_active_orders:
                raise HistoryArchiveError(
                    f"Concurrent active unarchived orders reached "
                    f"max_active_orders={self.policy.max_active_orders}"
                )
            broker._active_orders_by_ref[oref] = order  # pylint: disable=protected-access

        ev_seq = self.next_seq()
        owner = getattr(order, "owner", None)
        strategy_id = int(getattr(owner, "_id", 0) or 0)
        inst_id = _extract_instrument_id(getattr(order, "data", None))
        status_int = int(order.status)
        is_term = status_int in _TERMINAL_ORDER_STATUSES
        if is_term:
            self._terminal_order_seqs[oref] = ev_seq

        info_obj = getattr(order, "info", None)
        emitted_info_json = encode_order_info_json(
            info_obj, max_bytes=self.policy.order_info_max_bytes
        )
        pos_side = str(getattr(info_obj, "get", lambda _k, _d="": _d)("position_side", "") or "")
        offset_role = str(getattr(info_obj, "get", lambda _k, _d="": _d)("offset", "") or "")
        reason = str(getattr(info_obj, "get", lambda _k, _d="": _d)("rejection_reason", "") or "")

        parent_obj = getattr(order, "parent", None)
        parent_ref = int(parent_obj.ref) if parent_obj is not None else None
        oco_leader_ref = broker._ocos.get(oref)  # pylint: disable=protected-access
        if oco_leader_ref is not None:
            self._oco_members_by_leader[int(oco_leader_ref)].add(oref)
        b_leader = parent_ref if parent_ref is not None else oref
        self._bracket_members_by_leader[b_leader].add(oref)

        ev_dt = _safe_event_dt(order, broker)
        t_day = _format_trading_day(ev_dt)
        c_price = order.created.price
        c_plimit = order.created.pricelimit
        emitted_px = float(c_price) if c_price is not None else None
        emitted_plim = float(c_plimit) if c_plimit is not None else None
        emitted_tamt = (
            float(order.created.trailamount) if order.created.trailamount is not None else None
        )
        emitted_tpct = (
            float(order.created.trailpercent) if order.created.trailpercent is not None else None
        )
        valid_val = getattr(order, "valid", None)
        valid_dt = float(valid_val) if isinstance(valid_val, (int, float)) else None
        exec_margin = float(order.executed.margin) if order.executed.margin is not None else None

        ev_rec = OrderEventRecord(
            schema_version=SCHEMA_VERSION,
            run_id=self.run_id,
            event_seq=ev_seq,
            strategy_id=strategy_id,
            instrument_id=inst_id,
            order_ref=oref,
            ordtype=int(order.ordtype or 0),
            ordtype_name=order.ordtypename(),
            exectype=int(order.exectype or 0),
            exectype_name=order.getordername(),
            status=status_int,
            status_name=order.getstatusname(),
            is_terminal=is_term,
            tradeid=int(getattr(order, "tradeid", 0) or 0),
            position_side=pos_side,
            offset=offset_role,
            valid=valid_dt,
            parent_ref=parent_ref,
            oco_leader_ref=int(oco_leader_ref) if oco_leader_ref is not None else None,
            transmit=bool(getattr(order, "transmit", True)),
            simulated=bool(getattr(order.p, "simulated", False)),
            histnotify=bool(getattr(order.p, "histnotify", False)),
            created_dt=float(order.created.dt or 0.0),
            created_size=float(order.created.size or 0.0),
            emitted_created_price=emitted_px,
            emitted_pricelimit=emitted_plim,
            emitted_trailamount=emitted_tamt,
            emitted_trailpercent=emitted_tpct,
            emitted_info_json=emitted_info_json,
            delivered_created_price=None,
            delivered_pricelimit=None,
            delivered_info_json=None,
            executed_dt=float(order.executed.dt or 0.0),
            executed_size=float(order.executed.size or 0.0),
            executed_remsize=float(order.executed.remsize or 0.0),
            executed_price=float(order.executed.price or 0.0),
            executed_value=float(order.executed.value or 0.0),
            executed_comm=float(order.executed.comm or 0.0),
            executed_pnl=float(order.executed.pnl or 0.0),
            executed_margin=exec_margin,
            executed_psize=float(order.executed.psize or 0.0),
            executed_pprice=float(order.executed.pprice or 0.0),
            event_dt=ev_dt,
            trading_day=t_day,
            reason=reason,
        )

        idx_in_pending = len(self._pending_order_events)
        self._pending_order_events.append(ev_rec)
        self._pending_order_event_idx_by_seq[ev_seq] = idx_in_pending
        self._pending_latest_status_by_ref[oref] = status_int
        self._bump_pending(1, 512 + len(emitted_info_json))

        # Extract newly appended execution bits right now at emission time
        ring: _BoundedExBitRing = order.executed.exbits
        prev_emitted = self._emitted_bits_by_order.get(oref, 0)
        cur_total_bits = ring.total_appended
        has_new_fills = cur_total_bits > prev_emitted
        if has_new_fills:
            for bit_seq in range(prev_emitted, cur_total_bits):
                bit = ring.get_bit_at_abs(bit_seq)
                bit_dt = float(bit.dt or ev_dt)
                fill_rec = FillRecord(
                    schema_version=SCHEMA_VERSION,
                    run_id=self.run_id,
                    event_seq=ev_seq,
                    order_ref=oref,
                    bit_seq=bit_seq,
                    strategy_id=strategy_id,
                    instrument_id=inst_id,
                    tradeid=int(getattr(order, "tradeid", 0) or 0),
                    position_side=pos_side,
                    offset=offset_role,
                    dt=bit_dt,
                    trading_day=_format_trading_day(bit_dt),
                    size=float(bit.size),
                    price=float(bit.price),
                    closed=float(bit.closed),
                    closedvalue=float(bit.closedvalue),
                    closedcomm=float(bit.closedcomm),
                    opened=float(bit.opened),
                    openedvalue=float(bit.openedvalue),
                    openedcomm=float(bit.openedcomm),
                    value=float(bit.value),
                    comm=float(bit.comm),
                    pnl=float(bit.pnl),
                    psize=float(bit.psize),
                    pprice=float(bit.pprice),
                )
                self._pending_fills.append(fill_rec)
                self._fill_event_seq_map[(oref, bit_seq)] = ev_seq
                if len(self._fill_event_seq_map) > 8192:
                    self._fill_event_seq_map.popitem(last=False)
                self._bump_pending(1, 320)
            self._emitted_bits_by_order[oref] = cur_total_bits
            self._flushed_bits_in_pending.append((oref, cur_total_bits))

        # Immediate segmented batch commit if threshold reached
        self._maybe_segmented_flush()

        # Check live notification clone budget (<= 4,096)
        if self.live_notif_clone_count >= self.policy.max_live_notif_clones:
            if (
                self.current_phase == "submit"
                and self.live_notif_clone_count > self.peak_submit_notif_clones
            ):
                self.peak_submit_notif_clones = self.live_notif_clone_count
            if (
                self.current_phase == "match"
                and self.live_notif_clone_count > self.peak_match_notif_clones
            ):
                self.peak_match_notif_clones = self.live_notif_clone_count
            if self._pending_rows > 0:
                self.flush_pending_batch()
            order.executed.markpending()
            self.spilled_notif_count += 1
            return _SpilledNotifRef(
                ev_seq,
                oref,
                has_fills=has_new_fills,
                simulated=bool(getattr(order.p, "simulated", False)),
            )

        notif_clone = order.clone()
        notif_clone._archive_event_seq = ev_seq  # pylint: disable=protected-access
        notif_clone._archive_emitted_sig = (  # pylint: disable=protected-access
            emitted_px,
            emitted_plim,
            emitted_info_json,
        )
        self.live_notif_clone_count += 1
        self.peak_live_notif_clones = max(self.peak_live_notif_clones, self.live_notif_clone_count)
        if (
            self.current_phase == "submit"
            and self.live_notif_clone_count > self.peak_submit_notif_clones
        ):
            self.peak_submit_notif_clones = self.live_notif_clone_count
        if (
            self.current_phase == "match"
            and self.live_notif_clone_count > self.peak_match_notif_clones
        ):
            self.peak_match_notif_clones = self.live_notif_clone_count
        return notif_clone

    def on_callback_delivery_check(self, order_clone: Any) -> None:
        """Record delivered_created_price / delivered_info_json if mutated while queued."""
        ev_seq = getattr(order_clone, "_archive_event_seq", None)
        emitted_sig = getattr(order_clone, "_archive_emitted_sig", None)
        if ev_seq is None or emitted_sig is None:
            return
        em_px, em_plim, em_info = emitted_sig
        cur_px_raw = getattr(order_clone.created, "price", None)
        cur_plim_raw = getattr(order_clone.created, "pricelimit", None)
        cur_px = float(cur_px_raw) if cur_px_raw is not None else None
        cur_plim = float(cur_plim_raw) if cur_plim_raw is not None else None
        cur_info = encode_order_info_json(
            getattr(order_clone, "info", None),
            max_bytes=self.policy.order_info_max_bytes,
        )

        if cur_px == em_px and cur_plim == em_plim and cur_info == em_info:
            return

        delta_px = cur_px if cur_px != em_px else None
        delta_plim = cur_plim if cur_plim != em_plim else None
        delta_info = cur_info if cur_info != em_info else None

        pending_idx = self._pending_order_event_idx_by_seq.get(int(ev_seq))
        if pending_idx is not None and pending_idx < len(self._pending_order_events):
            existing = self._pending_order_events[pending_idx]
            self._pending_order_events[pending_idx] = dataclasses.replace(
                existing,
                delivered_created_price=delta_px,
                delivered_pricelimit=delta_plim,
                delivered_info_json=delta_info,
            )
            return

        self._pending_delivery_deltas.append((int(ev_seq), delta_px, delta_plim, delta_info))
        self._bump_pending(1, 128 + len(cur_info))
        self._maybe_segmented_flush()

    def reconstruct_spilled_microbatches(
        self,
        spilled_refs: Sequence[_SpilledNotifRef],
        *,
        strategy: Any,
        broker: Any,
    ) -> Iterator[_ReplayedOrderView]:
        """Stream-reconstruct spilled notifications in <=512 micro-batches in exact FIFO order."""
        if not spilled_refs:
            return
        if self._pending_rows > 0:
            self.flush_pending_batch()
        batch_sz = self.policy.spill_replay_microbatch
        active_orders = broker._active_orders_by_ref  # pylint: disable=protected-access
        fixed_by_name = {_extract_instrument_id(d): d for d in getattr(strategy, "datas", ())}

        for start in range(0, len(spilled_refs), batch_sz):
            chunk = spilled_refs[start : start + batch_sz]
            seqs = [sp.event_seq for sp in chunk]
            fetched = self.writer.fetch_spilled_events_microbatch(seqs)
            for ev_row, fill_rows in fetched:
                oref = int(ev_row["order_ref"])
                live_ord = active_orders.get(oref)
                if live_ord is not None:
                    data_obj = live_ord.data
                    comminfo = live_ord.comminfo
                else:
                    inst_name = str(ev_row["instrument_id"])
                    data_obj = fixed_by_name.get(inst_name)
                    comminfo = broker.getcommissioninfo(data_obj) if data_obj is not None else None
                view = _ReplayedOrderView(
                    ev_row,
                    fill_rows,
                    data=data_obj,
                    owner=strategy,
                    broker=broker,
                    comminfo=comminfo,
                )
                self.replayed_notif_count += 1
                yield view

    def reconstruct_single_spilled_view(
        self,
        spilled_ref: _SpilledNotifRef,
        *,
        strategy: Any,
        broker: Any,
    ) -> Optional[_ReplayedOrderView]:
        """Reconstruct one temporary _ReplayedOrderView for Trade projection on spilled fill."""
        for view in self.reconstruct_spilled_microbatches(
            [spilled_ref], strategy=strategy, broker=broker
        ):
            self.replayed_notif_count -= 1
            return view
        return None

    def record_trade_transition(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        *,
        strategy: Any,
        trade: Trade,
        order: Optional[Any] = None,
        bit_seq: Optional[int] = None,
        closed_via_settlement: bool = False,
    ) -> int:
        """Record immutable TradeRecord (and TradeHistoryRecord if historyon) into PENDING_FLUSH."""
        ev_seq = self.next_seq()
        strategy_id = int(getattr(strategy, "_id", 0) or 0)
        inst_id = _extract_instrument_id(trade.data)
        oref = int(order.ref) if order is not None else None
        fill_ev_seq = (
            self._fill_event_seq_map.get((oref, int(bit_seq)))
            if (oref is not None and bit_seq is not None)
            else None
        )
        pos_side = ""
        if isinstance(trade.tradeid, tuple) and len(trade.tradeid) >= 2:
            pos_side = str(trade.tradeid[1])
        elif order is not None:
            info_obj = getattr(order, "info", None)
            getter = getattr(info_obj, "get", None)
            if callable(getter):
                pos_side = str(getter("position_side", "") or "")

        t_inst_id = getattr(trade, "trade_instance_id", f"{self.run_id}:trd_{trade.ref}")
        status_int = int(trade.status)
        status_name = (
            Trade.status_names[status_int]
            if 0 <= status_int < len(Trade.status_names)
            else f"Unknown({status_int})"
        )

        tr_rec = TradeRecord(
            schema_version=SCHEMA_VERSION,
            run_id=self.run_id,
            event_seq=ev_seq,
            trade_instance_id=str(t_inst_id),
            trade_ref=int(trade.ref),
            strategy_id=strategy_id,
            instrument_id=inst_id,
            tradeid=str(trade.tradeid),
            position_side=pos_side,
            status=status_int,
            status_name=status_name,
            is_long=bool(trade.long),
            justopened=bool(trade.justopened),
            isopen=bool(trade.isopen),
            isclosed=bool(trade.isclosed),
            size=float(trade.size),
            price=float(trade.price),
            value=float(trade.value),
            commission=float(trade.commission),
            pnl=float(trade.pnl),
            pnlcomm=float(trade.pnlcomm),
            baropen=int(trade.baropen),
            dtopen=float(trade.dtopen),
            barclose=int(trade.barclose),
            dtclose=float(trade.dtclose),
            barlen=int(trade.barlen),
            historyon=bool(trade.historyon),
            last_order_ref=oref,
            last_bit_seq=int(bit_seq) if bit_seq is not None else None,
            last_fill_event_seq=fill_ev_seq,
            closed_via_settlement=bool(closed_via_settlement),
        )
        self._pending_trades.append(tr_rec)
        self._bump_pending(1, 384)

        if trade.historyon:
            hist_obj = trade.history
            latest_entry = None
            if isinstance(hist_obj, _BoundedTradeHistoryView):
                latest_entry = hist_obj.peek_latest()
            elif isinstance(hist_obj, list) and hist_obj:
                latest_entry = hist_obj[-1]
            if latest_entry is not None:
                step_seq = int(getattr(trade, "_history_step_seq", 0))
                trade._history_step_seq = step_seq + 1  # pylint: disable=protected-access
                st_sub = latest_entry.status
                ev_sub = latest_entry.event
                th_seq = self.next_seq()
                th_rec = TradeHistoryRecord(
                    schema_version=SCHEMA_VERSION,
                    run_id=self.run_id,
                    event_seq=th_seq,
                    trade_instance_id=str(t_inst_id),
                    trade_ref=int(trade.ref),
                    step_seq=step_seq,
                    instrument_id=inst_id,
                    status=int(st_sub.status),
                    dt=float(st_sub.dt or 0.0),
                    barlen=int(st_sub.barlen or 0),
                    size=float(st_sub.size or 0.0),
                    price=float(st_sub.price or 0.0),
                    value=float(st_sub.value or 0.0),
                    pnl=float(st_sub.pnl or 0.0),
                    pnlcomm=float(st_sub.pnlcomm or 0.0),
                    tz=str(st_sub.tz or ""),
                    order_ref=oref,
                    event_size=float(getattr(ev_sub, "size", 0.0) or 0.0),
                    event_price=float(getattr(ev_sub, "price", 0.0) or 0.0),
                    event_commission=float(getattr(ev_sub, "commission", 0.0) or 0.0),
                    fill_event_seq=fill_ev_seq,
                )
                self._pending_trade_history.append(th_rec)
                self._pending_th_steps.append((trade, step_seq + 1))
                self._bump_pending(1, 320)
                ev_seq = th_seq

        self._maybe_segmented_flush()
        return ev_seq

    def record_data_lifecycle_event(self, event: Any, *, settlement_id: str = "") -> int:
        """Buffer a DataLifecycleEvent into PENDING_FLUSH."""
        ev_seq = self.next_seq()
        rec = DataEventRecord(
            schema_version=SCHEMA_VERSION,
            run_id=self.run_id,
            event_seq=ev_seq,
            instrument_id=str(event.instrument_id),
            from_state=str(event.from_state.value),
            to_state=str(event.to_state.value),
            at=float(event.at),
            reason=str(event.reason),
            never_activated=bool(getattr(event, "never_activated", False)),
            settlement_id=settlement_id,
        )
        self._pending_data_events.append(rec)
        self._bump_pending(1, 224)
        self._maybe_segmented_flush()
        return ev_seq

    def record_settlement(  # pylint: disable=too-many-arguments
        self,
        *,
        settlement_id: str,
        instrument_id: str,
        at: float,
        underlying_price: float,
        strike: float,
        option_type: str,
        multiplier: float,
        outcome: Any,
    ) -> int:
        """Buffer a Stage-4c cash settlement row into PENDING_FLUSH."""
        ev_seq = self.next_seq()
        rec = SettlementRecord(
            schema_version=SCHEMA_VERSION,
            run_id=self.run_id,
            event_seq=ev_seq,
            settlement_id=settlement_id,
            instrument_id=instrument_id,
            at=float(at),
            trading_day=_format_trading_day(float(at)),
            underlying_price=float(underlying_price),
            strike=float(strike),
            option_type=str(option_type),
            multiplier=float(multiplier),
            settled_long_size=float(outcome.settled_long_size),
            settled_short_size=float(outcome.settled_short_size),
            payoff_per_unit=float(outcome.payoff_per_unit),
            gross_cash_delta=float(outcome.gross_cash_delta),
            settle_commission=float(outcome.settle_commission),
            net_cash_delta=float(outcome.net_cash_delta),
            released_margin=float(outcome.released_margin),
            closed_trade_refs_json=json.dumps(list(outcome.closed_trade_refs)),
        )
        self._pending_settlements.append(rec)
        self._bump_pending(1, 320)
        self._maybe_segmented_flush()
        return ev_seq

    def lookup_order_status(self, order_ref: int) -> Optional[int]:
        """Return latest order status from PENDING_FLUSH or committed SQLite archive."""
        ref = int(order_ref)
        pending_st = self._pending_latest_status_by_ref.get(ref)
        if pending_st is not None:
            return pending_st
        return self.writer.query_latest_order_status(ref)

    def on_strategy_clear(self, strategy: Any) -> None:  # pylint: disable=too-many-branches
        """Archive-aware Strategy.clear() hook: hold uncommitted items, reclaim committed ones."""
        broker = getattr(strategy, "broker", None)
        committed_seq = self.writer.last_committed_seq
        has_immediately_reclaimable = False

        item = None
        for item in strategy._orderspending:  # pylint: disable=protected-access
            if isinstance(item, _SpilledNotifRef):
                if item.order_ref in self._terminal_order_seqs:
                    t_seq = self._terminal_order_seqs[item.order_ref]
                    self._cleared_terminal_orders[item.order_ref] = t_seq
                    if t_seq <= committed_seq:
                        has_immediately_reclaimable = True
                continue

            if hasattr(item, "_archive_event_seq"):
                self.live_notif_clone_count = max(0, self.live_notif_clone_count - 1)
                ev_seq = int(item._archive_event_seq)  # pylint: disable=protected-access
                if ev_seq > committed_seq:
                    self._uncommitted_notif_clones.append((ev_seq, item))
                else:
                    has_immediately_reclaimable = True

            oref = int(item.ref)
            if int(item.status) in _TERMINAL_ORDER_STATUSES or oref in self._terminal_order_seqs:
                t_seq = self._terminal_order_seqs.get(
                    oref, int(getattr(item, "_archive_event_seq", self._max_generated_seq))
                )
                self._cleared_terminal_orders[oref] = t_seq
                if t_seq <= committed_seq:
                    has_immediately_reclaimable = True
        item = None  # Drop local reference so already-committed clone leases GC immediately

        strategy._orderspending = []  # pylint: disable=protected-access
        strategy._tradespending = []  # pylint: disable=protected-access

        # Inspect tail of each Strategy._trades bucket for newly closed trades in O(1) amortized
        queued_ids = self._queued_closed_trade_ids
        for data_key, by_tkey in strategy._trades.items():  # pylint: disable=protected-access
            for tkey, tr_list in by_tkey.items():
                if not tr_list:
                    continue
                newly_closed: List[Tuple[int, Any, Any, Any]] = []
                for tr in reversed(tr_list):
                    tr_id = id(tr)
                    if tr_id in queued_ids:
                        break
                    if tr.status == Trade.Closed:
                        close_seq = int(
                            getattr(tr, "_archive_last_event_seq", self._max_generated_seq)
                        )
                        queued_ids.add(tr_id)
                        newly_closed.append((close_seq, tr, data_key, tkey))
                        if close_seq <= committed_seq:
                            has_immediately_reclaimable = True
                for entry in reversed(newly_closed):
                    self._cleared_closed_trades.append(entry)

        flushed = self._maybe_segmented_flush()
        now_committed = self.writer.last_committed_seq
        if broker is not None and (
            flushed or has_immediately_reclaimable or now_committed > self._last_reclaimed_seq
        ):
            self.reclaim_committed(strategy=strategy, broker=broker)

    def _has_pending_fee_correction(self, strategy: Any, order: Any) -> bool:
        info = getattr(order, "info", None)
        getter = getattr(info, "get", None)
        corrections = getter("fee_corrections") if callable(getter) else None
        if not corrections:
            return False
        applied = strategy.__dict__.get("_fee_corrections_applied") or {}
        done_seq = int(applied.get(int(order.ref), 0) or 0)
        for entry in corrections:
            seq = entry.get("sequence")
            if isinstance(seq, int) and seq > done_seq:
                return True
        return False

    def _is_order_group_ready_to_reclaim(  # pylint: disable=too-many-return-statements,too-many-branches
        self, oref: int, *, committed_seq: int, broker: Any, strategy: Any
    ) -> bool:
        t_seq = self._cleared_terminal_orders.get(oref)
        if t_seq is None or t_seq > committed_seq:
            return False

        active_map = broker._active_orders_by_ref  # pylint: disable=protected-access
        ord_obj = active_map.get(oref)
        if ord_obj is not None:
            if ord_obj.alive():
                return False
            if self._has_pending_fee_correction(strategy, ord_obj):
                return False

        # Check OCO group completeness
        oco_leader = broker._ocos.get(oref)  # pylint: disable=protected-access
        if oco_leader is not None:
            if oco_leader in broker._ocol:  # pylint: disable=protected-access
                return False
            for member_ref in self._oco_members_by_leader.get(int(oco_leader), ()):
                m_seq = self._cleared_terminal_orders.get(member_ref)
                if m_seq is None or m_seq > committed_seq:
                    return False
                m_obj = active_map.get(member_ref)
                if m_obj is not None and m_obj.alive():
                    return False

        # Check bracket group completeness
        parent_obj = getattr(ord_obj, "parent", None) if ord_obj is not None else None
        b_leader = int(parent_obj.ref) if parent_obj is not None else oref
        pchildren_q = broker._pchildren.get(b_leader)  # pylint: disable=protected-access
        if pchildren_q:
            return False
        for member_ref in self._bracket_members_by_leader.get(b_leader, ()):
            m_seq = self._cleared_terminal_orders.get(member_ref)
            if m_seq is None or m_seq > committed_seq:
                return False
            m_obj = active_map.get(member_ref)
            if m_obj is not None and m_obj.alive():
                return False

        return True

    def reclaim_committed(  # pylint: disable=too-many-locals,too-many-branches
        self, *, strategy: Any, broker: Any
    ) -> None:
        """Release all committed notification clones, execution bits, orders, and closed trades."""
        committed_seq = self.writer.last_committed_seq
        if committed_seq <= 0:
            return

        # 1. Release committed notification clones (fires id(OrderData) weakref callbacks if unheld)
        while (
            self._uncommitted_notif_clones and self._uncommitted_notif_clones[0][0] <= committed_seq
        ):
            self._uncommitted_notif_clones.popleft()

        # 2. Trim committed OrderExecutionBits on live orders
        active_map = broker._active_orders_by_ref  # pylint: disable=protected-access
        for oref, bit_end in list(self._committed_bits_by_order.items()):
            live_ord = active_map.get(oref)
            if live_ord is not None and isinstance(live_ord.executed.exbits, _BoundedExBitRing):
                live_ord.executed.exbits.mark_committed(bit_end)

        # 3. Trim committed TradeHistory entries on open/active trades
        for tid, (trade_obj, step_excl) in list(self._committed_th_steps.items()):
            hist_obj = getattr(trade_obj, "history", None)
            if isinstance(hist_obj, _BoundedTradeHistoryView):
                hist_obj.trim_committed(step_excl)
            if trade_obj.status == Trade.Closed:
                self._committed_th_steps.pop(tid, None)

        # 4. Reclaim terminal committed orders & OCO/bracket/fee_correction maps
        fee_trades = strategy.__dict__.get("_fee_correction_trades")
        fee_applied = strategy.__dict__.get("_fee_corrections_applied")
        reclaimed_refs: List[int] = []
        for oref in list(self._cleared_terminal_orders):
            if self._is_order_group_ready_to_reclaim(
                oref, committed_seq=committed_seq, broker=broker, strategy=strategy
            ):
                reclaimed_refs.append(oref)

        for oref in reclaimed_refs:
            ord_obj = active_map.pop(oref, None)
            self._cleared_terminal_orders.pop(oref, None)
            self._terminal_order_seqs.pop(oref, None)
            self._emitted_bits_by_order.pop(oref, None)
            self._committed_bits_by_order.pop(oref, None)

            oco_leader = broker._ocos.pop(oref, None)  # pylint: disable=protected-access
            if oco_leader is not None:
                broker._ocol.pop(oco_leader, None)  # pylint: disable=protected-access
                members = self._oco_members_by_leader.get(int(oco_leader))
                if members is not None:
                    members.discard(oref)
                    if not members:
                        self._oco_members_by_leader.pop(int(oco_leader), None)

            parent_obj = getattr(ord_obj, "parent", None) if ord_obj is not None else None
            b_leader = int(parent_obj.ref) if parent_obj is not None else oref
            pc = broker._pchildren.get(b_leader)  # pylint: disable=protected-access
            if pc is not None and not pc:
                broker._pchildren.pop(b_leader, None)  # pylint: disable=protected-access
            b_members = self._bracket_members_by_leader.get(b_leader)
            if b_members is not None:
                b_members.discard(oref)
                if not b_members:
                    self._bracket_members_by_leader.pop(b_leader, None)

            if fee_trades is not None:
                fee_trades.pop(oref, None)
            if fee_applied is not None:
                fee_applied.pop(oref, None)

        # 5. Reclaim closed committed Trades & evict TradeAnalyzer buckets in O(batch)
        referenced_fee_trade_ids = {id(tr) for tr in fee_trades.values()} if fee_trades else set()
        kept_closed: Deque[Tuple[int, Any, Any, Any]] = collections.deque()
        evicted_trade_refs: List[int] = []
        evicted_ids_by_bucket: Dict[Tuple[int, Any], Tuple[Any, Any, Set[int]]] = {}
        while self._cleared_closed_trades:
            c_seq, tr_obj, data_key, tkey = self._cleared_closed_trades.popleft()
            tr_id = id(tr_obj)
            if c_seq > committed_seq or tr_id in referenced_fee_trade_ids:
                kept_closed.append((c_seq, tr_obj, data_key, tkey))
                continue
            self._queued_closed_trade_ids.discard(tr_id)
            b_key = (id(data_key), tkey)
            bucket_entry = evicted_ids_by_bucket.get(b_key)
            if bucket_entry is None:
                evicted_ids_by_bucket[b_key] = (data_key, tkey, {tr_id})
            else:
                bucket_entry[2].add(tr_id)
            evicted_trade_refs.append(int(tr_obj.ref))
        self._cleared_closed_trades = kept_closed

        for _b_key, (data_key, tkey, ev_id_set) in evicted_ids_by_bucket.items():
            by_tkey = strategy._trades.get(data_key)  # pylint: disable=protected-access
            if by_tkey is not None:
                tr_list = by_tkey.get(tkey)
                if tr_list is not None:
                    by_tkey[tkey] = [t for t in tr_list if id(t) not in ev_id_set]
                    if not by_tkey[tkey]:
                        by_tkey.pop(tkey, None)
                if not by_tkey and getattr(data_key, "_is_archived_dynamic_data", False):
                    strategy._trades.pop(data_key, None)  # pylint: disable=protected-access

        self._last_reclaimed_seq = committed_seq

        if evicted_trade_refs:
            all_analyzers = list(getattr(strategy, "analyzers", ())) + list(
                getattr(strategy, "_slave_analyzers", ())
            )
            for analyzer in all_analyzers:
                evict_fn = getattr(analyzer, "evict_archived_trade_refs", None)
                if callable(evict_fn):
                    evict_fn(evicted_trade_refs)

    def finalize_run(
        self,
        *,
        strategy: Optional[Any],
        broker: Optional[Any],
        final_status: RunArchiveStatus,
    ) -> None:
        """Flush final pending records, mark COMPLETED/STOPPED, reclaim all, and close WAL."""
        if strategy is not None and (
            strategy._orderspending or strategy._tradespending  # pylint: disable=protected-access
        ):
            self.on_strategy_clear(strategy)
        self.flush_pending_batch(final_status=final_status)
        if strategy is not None and broker is not None:
            self.on_strategy_clear(strategy)
            self.reclaim_committed(strategy=strategy, broker=broker)
        self._fill_event_seq_map.clear()
        self.writer.checkpoint_and_close()

    def abort_on_failure(self, exc: BaseException) -> None:
        """Leave uncommitted runtime objects intact and preserve durable INCOMPLETE watermark."""
        self.writer.abort_and_close(exc)
