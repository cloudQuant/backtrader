"""Multi-source union event clock and 6-stage causal loop for Dynamic Data (Iteration 52)."""

from __future__ import annotations

import bisect
import collections
import itertools
import math
import weakref
from dataclasses import dataclass
from typing import Any, Deque, Dict, List, Optional, Set, Tuple, Union, cast

from ..commissions.backtest_option import BacktestOptionCommInfo
from ..errors import (
    DynamicModeConfigurationError,
    MasterClockCoverageError,
    PendingDrainLimitExceededError,
    SettlementError,
    UnknownInstrumentError,
)
from ..feeds.catalog import (
    EVENT_KIND_ACTIVATE,
    EVENT_KIND_AMEND_EFFECTIVE,
    EVENT_KIND_LAST_TRADE,
    EVENT_KIND_ORDER_CUTOFF,
    ActiveInstrumentIndex,
    CatalogEventCursor,
    InstrumentCatalog,
)
from ..feeds.dynamic_types import (
    AssetClass,
    DataLifecycleEvent,
    InstrumentMetadata,
    InstrumentStatus,
    OptionType,
    SettlementEvent,
    SettlementOutcome,
    coerce_timestamp_num,
)
from ..lineiterator import LineIterator, _line_like_source_clock
from ..order import BuyOrder, Order, OrderData, SellOrder
from ..position import (
    POSITION_SIDE_LONG,
    POSITION_SIDE_SHORT,
    normalize_position_offset,
    normalize_position_side,
    signed_position_size,
)
from ..trade import Trade, TradeHistory
from ..utils.trade_economics import (
    availability,
    notification_copy,
    order_notification_view,
)
from .dynamic_preflight import DynamicUniverseConfig
from .dynamic_scope import DynamicIndicatorScope

_EPS = 1e-12
_ASSET_CLASS_VALUES = frozenset(a.value for a in AssetClass)


class _FeedLookaheadCursor:
    """1-bar timestamp lookahead cursor delegating to polymorphic AbstractDataBase.peek_next_dt."""

    __slots__ = ("feed", "_cached_dt", "_eof")

    def __init__(self, feed: Any) -> None:
        self.feed = feed
        self._cached_dt: Optional[float] = None
        self._eof: bool = False

    @property
    def is_eof(self) -> bool:
        """True once underlying feed has reached terminal EOF."""
        return self._eof

    def peek_next_dt(self) -> Optional[float]:
        """Return ordinal timestamp of the next unconsumed bar without advancing line cursors."""
        if self._cached_dt is not None:
            return self._cached_dt
        if self._eof:
            return None

        feed = self.feed
        fromdate = float(getattr(feed, "fromdate", float("-inf")))
        todate = float(getattr(feed, "todate", float("inf")))
        dt_val = feed.peek_next_dt()
        while dt_val is not None and float(dt_val) < fromdate - _EPS:
            feed.load()
            dt_val = feed.peek_next_dt()
        if dt_val is None:
            self._eof = True
            return None
        dt_f = float(dt_val)
        if dt_f > todate + _EPS:
            self._eof = True
            return None
        self._cached_dt = dt_f
        return dt_f

    def consume_if_due(self, target_dt: float) -> bool:
        """Advance feed by 1 bar iff its next timestamp equals target_dt within _EPS."""
        nxt = self.peek_next_dt()
        if nxt is None or abs(nxt - target_dt) > _EPS:
            self.feed.has_fresh_bar_at_step = False
            return False
        self._cached_dt = None
        advanced = bool(self.feed.next(ticks=True))
        if advanced:
            self.feed._tick_fill(force=True)  # pylint: disable=protected-access
            self.feed.has_fresh_bar_at_step = True
            return True
        self.feed.has_fresh_bar_at_step = False
        self._eof = True
        return False


@dataclass
class ManagedInstrumentRecord:  # pylint: disable=too-many-instance-attributes
    """Runtime lifecycle record for one activated/draining/archived dynamic instrument."""

    instrument_id: str
    row_index: int
    meta: InstrumentMetadata
    status: InstrumentStatus
    data: Any
    cursor: _FeedLookaheadCursor
    scope: DynamicIndicatorScope
    never_activated: bool = False
    order_entry_closed: bool = False
    at_or_past_last_trade: bool = False
    last_trade_due_at_step: bool = False
    settled: bool = False
    source_closed: bool = False
    archived_at: Optional[float] = None
    archived_reason: str = ""


class _SettlementCursor:
    """Pre-sorted per-run cursor over configured SettlementEvents."""

    __slots__ = ("_events", "_pos", "_total")

    def __init__(self, events: Tuple[SettlementEvent, ...]) -> None:
        ordered = sorted(
            events,
            key=lambda ev: (coerce_timestamp_num(ev.at, "at"), ev.instrument_id),
        )
        self._events = tuple(ordered)
        self._pos = 0
        self._total = len(self._events)

    def peek_next_dt(self) -> Optional[float]:
        """Return next unconsumed settlement timestamp or None."""
        if self._pos >= self._total:
            return None
        return coerce_timestamp_num(self._events[self._pos].at, "at")

    def pop_due(self, at_dt: float) -> List[SettlementEvent]:
        """Pop all SettlementEvents with at <= at_dt + _EPS."""
        out: List[SettlementEvent] = []
        while self._pos < self._total:
            ev = self._events[self._pos]
            ev_dt = coerce_timestamp_num(ev.at, "at")
            if ev_dt > at_dt + _EPS:
                break
            self._pos += 1
            out.append(ev)
        return out

    def has_pending_for(self, instrument_id: str, *, after_dt: float) -> bool:
        """True if an unconsumed SettlementEvent exists for instrument_id after after_dt."""
        for idx in range(self._pos, self._total):
            ev = self._events[idx]
            if (
                ev.instrument_id == instrument_id
                and coerce_timestamp_num(ev.at, "at") > after_dt + _EPS
            ):
                return True
        return False

    def remaining_events(self) -> Tuple[SettlementEvent, ...]:
        """Return remaining unconsumed settlement events."""
        return self._events[self._pos :]


def _advance_strategy_datetime_line(strat: Any, dt_num: float) -> None:
    """Advance Strategy.lines.datetime by 1 market decision step to dt_num."""
    dt_line = strat.lines.datetime
    val = dt_num if dt_num >= 1.0 else 1.0
    if dt_line.mode == dt_line.QBuffer:
        dt_line.idx = dt_line._idx + 1  # pylint: disable=protected-access
    else:
        dt_line._idx += 1  # pylint: disable=protected-access
    dt_line.lencount += 1
    dt_line.array.append(val)
    if dt_line.bindings:
        for binding in dt_line.bindings:
            binding[0] = val
    strat._last_valid_datetime = val  # pylint: disable=protected-access
    strat._dlens = [len(d) for d in strat.datas]  # pylint: disable=protected-access


def _emit_safe_rejected_order(  # pylint: disable=too-many-arguments
    *,
    broker: Any,
    strat: Any,
    data: Any,
    isbuy: bool,
    size: Optional[float],
    price: Optional[float],
    engine_dt_num: float,
    reason: str,
    tradeid: int = 0,
    position_side: Optional[str] = None,
    offset: Optional[str] = None,
) -> Order:
    """Create a terminal Rejected Order using engine_dt_num without reading data.lines."""
    order_cls = BuyOrder if isbuy else SellOrder
    safe_px = float(price) if (price is not None and not math.isnan(float(price))) else 0.0
    eff_size = abs(float(size)) if (size is not None and float(size) != 0.0) else 1.0

    # Always construct rejections via line-free OrderData initialization so neither
    # archived feeds, 0-bar WARMING feeds, nor unaligned feeds touch data.lines.
    order = order_cls.__new__(order_cls)
    params_cls = getattr(order_cls, "_params", None)
    order.p = params_cls() if params_cls is not None else type("P", (), {})()
    order.p.owner = strat
    order.p.data = data
    order.p.size = eff_size if isbuy else -eff_size
    order.p.price = safe_px
    order.p.pricelimit = None
    order.p.exectype = Order.Market
    order.p.valid = None
    order.p.tradeid = int(tradeid or 0)
    order.p.oco = None
    order.p.trailamount = None
    order.p.trailpercent = None
    order.p.parent = None
    order.p.transmit = True
    order.p.simulated = False
    order.p.histnotify = False
    order.ref = next(Order.refbasis)
    order.broker = broker
    order.info = collections.OrderedDict()
    order.comminfo = None
    order.triggered = False
    order.pannotated = None
    order.dteos = 0.0
    order.created = OrderData(
        dt=float(engine_dt_num),
        size=eff_size if isbuy else -eff_size,
        price=safe_px,
        pricelimit=None,
        pclose=safe_px,
    )
    order.executed = OrderData(remsize=eff_size if isbuy else -eff_size)
    order.position = 0
    order.status = Order.Created

    if position_side is not None:
        order.addinfo(position_side=position_side)
    if offset is not None:
        order.addinfo(offset=offset)
    order.addinfo(rejection_reason=reason)
    order.broker = broker
    order.status = Order.Rejected
    order.executed.dt = float(engine_dt_num)
    broker.notify(order)
    return order


class DynamicUniverseEngine:  # pylint: disable=too-many-instance-attributes,too-many-public-methods
    """Runtime coordinator for dynamic Data lifecycle, union event clock, and 6-stage loop."""

    def __init__(  # pylint: disable=protected-access
        self, cerebro: Any, strat: Any, config: DynamicUniverseConfig
    ) -> None:
        self.cerebro = cerebro
        self.strat = strat
        self.broker = cerebro._broker  # pylint: disable=protected-access
        self.config = config
        catalog = (
            config.catalog
            if isinstance(config.catalog, InstrumentCatalog)
            else InstrumentCatalog(config.catalog)
        )
        self.catalog: InstrumentCatalog = catalog
        self.feed_factory = config.feed_factory
        self.retirement_policy = config.retirement_policy
        self.fixed_window_budget = int(config.fixed_window_budget)
        self.run_id: str = str(getattr(cerebro, "_last_run_id", "") or "run")

        self._prev_dynamic_mode_active = bool(getattr(self.broker, "_dynamic_mode_active", False))
        self.broker._dynamic_mode_active = True  # pylint: disable=protected-access
        self._catalog_cursor: CatalogEventCursor = self.catalog.new_event_cursor()
        self._settlement_cursor = _SettlementCursor(config.settlement_events)
        self._active_index = ActiveInstrumentIndex()
        self._frozen_active_datas: Tuple[Any, ...] = ()

        self._fixed_datas: Tuple[Any, ...] = tuple(
            sorted(
                cerebro.datas, key=lambda d: (d._timeframe, d._compression)
            )  # pylint: disable=protected-access
        )
        self._fixed_cursors: List[_FeedLookaheadCursor] = [
            _FeedLookaheadCursor(d) for d in self._fixed_datas
        ]

        self._managed_by_id: Dict[str, ManagedInstrumentRecord] = {}
        self._managed_by_data_id: Dict[int, ManagedInstrumentRecord] = {}
        self._archived_ids: Set[str] = set()
        self._scheduled_ids: List[str] = []
        self._draining_ids: Set[str] = set()
        self._leg_locked_tradeid: Dict[Union[str, Tuple[str, str]], int] = {}
        self._live_leg_orders: Dict[Union[str, Tuple[str, str]], Dict[int, Any]] = (
            collections.defaultdict(dict)
        )
        self._archived_shell_weakrefs: Dict[str, Any] = {}

        max_fixed_id = max((int(getattr(d, "_id", 0) or 0) for d in self._fixed_datas), default=0)
        self._feed_id_seq = itertools.count(max_fixed_id + 1000)
        self._event_seq = itertools.count(1)
        self._pending_data_events: Deque[DataLifecycleEvent] = collections.deque()

        self.current_dt_num: float = 0.0
        self.last_fixed_dt_num: Optional[float] = None
        self._nextstart_delivered: bool = False
        self._closed: bool = False
        self._settled_history: Dict[str, SettlementEvent] = {}

    @property
    def archived_shell_count(self) -> int:
        """Number of sealed ARCHIVED Data shells still alive in Python memory."""
        alive = 0
        for inst_id, wref in list(self._archived_shell_weakrefs.items()):
            if wref() is None:
                self._archived_shell_weakrefs.pop(inst_id, None)
            else:
                alive += 1
        return alive

    def get_active_datas(self) -> Tuple[Any, ...]:
        """Return frozen sorted tuple of ACTIVE dynamic Data feeds for the current step."""
        return self._frozen_active_datas

    def get_active_data(self, instrument_id: str) -> Optional[Any]:
        """O(1) active Data lookup respecting known_at <= current_dt_num."""
        if not self.catalog.is_known_at(instrument_id, self.current_dt_num):
            return None
        return self._active_index.get_active_data(instrument_id)

    def get_strategy_visible_status(self, instrument_id: str) -> InstrumentStatus:
        """Return InstrumentStatus visible to Strategy at current_dt_num (known_at <= t)."""
        if not self.catalog.is_known_at(instrument_id, self.current_dt_num):
            return InstrumentStatus.UNKNOWN
        if instrument_id in self._archived_ids:
            return InstrumentStatus.ARCHIVED
        rec = self._managed_by_id.get(instrument_id)
        if rec is None:
            return InstrumentStatus.REGISTERED
        return rec.status

    def get_dynamic_indicators(self, instrument_id: str) -> Any:
        """Return the indicator container built for an activated instrument."""
        if not self.catalog.is_known_at(instrument_id, self.current_dt_num):
            raise UnknownInstrumentError(instrument_id)
        if instrument_id in self._archived_ids:
            raise UnknownInstrumentError(
                f"Instrument {instrument_id!r} is ARCHIVED (indicator scope released)"
            )
        rec = self._managed_by_id.get(instrument_id)
        if rec is None:
            raise UnknownInstrumentError(
                f"Instrument {instrument_id!r} is REGISTERED (not yet activated at current time)"
            )
        if rec.scope is None:
            raise UnknownInstrumentError(
                f"Instrument {instrument_id!r} is ARCHIVED (indicator scope released)"
            )
        return rec.scope.indicators_container

    def select_active_data(
        self,
        *,
        asset_class: Optional[Union[AssetClass, str]] = None,
        underlying: Optional[str] = None,
        expiry_ym: Optional[str] = None,
        option_type: Optional[Union[OptionType, str]] = None,
        strike_min: Optional[float] = None,
        strike_max: Optional[float] = None,
    ) -> Tuple[Any, ...]:
        """Query ordered active dynamic feeds / option chains without catalog scans or I/O."""
        return self._active_index.select_active_data(
            asset_class=asset_class,
            underlying=underlying,
            expiry_ym=expiry_ym,
            option_type=option_type,
            strike_min=strike_min,
            strike_max=strike_max,
        )

    def _resolve_leg_and_side(
        self, inst_id: str, raw_position_side: Any
    ) -> Tuple[Union[str, Tuple[str, str]], Optional[str], Optional[str]]:
        if self.broker._is_dual_side_mode():  # pylint: disable=protected-access
            try:
                side = normalize_position_side(raw_position_side)
            except ValueError:
                return inst_id, None, "invalid_dual_side_position_side"
            if side is None:
                return inst_id, None, "missing_dual_side_position_side"
            return (inst_id, side), side, None
        return inst_id, None, None

    def _current_leg_signed_pos(self, data: Any, side: Optional[str]) -> float:
        if data is None:
            return 0.0
        if self.broker._is_dual_side_mode():  # pylint: disable=protected-access
            if side is None:
                return 0.0
            leg_store = self.broker._get_leg_store(side)  # pylint: disable=protected-access
            pos = leg_store.get(data)
            return float(signed_position_size(side, pos.size)) if (pos and pos.size) else 0.0
        pos = self.broker.positions.get(data)
        return float(pos.size) if (pos and pos.size) else 0.0

    def _open_trade_tid_for_leg(self, data: Any, side: Optional[str]) -> Optional[int]:
        if data is None:
            return None
        by_key = self.strat._trades.get(data)  # pylint: disable=protected-access
        if not by_key:
            return None
        dual_side = self.broker._is_dual_side_mode()  # pylint: disable=protected-access
        for tkey, tr_list in by_key.items():
            if dual_side:
                key_side = tkey[1] if isinstance(tkey, tuple) and len(tkey) >= 2 else None
                if key_side != side:
                    continue
            for tr in tr_list:
                if tr.status == Trade.Open and tr.size != 0:
                    raw_tid = tkey[0] if isinstance(tkey, tuple) else tkey
                    return int(raw_tid)
        return None

    def _refresh_leg_lock(
        self,
        rec: ManagedInstrumentRecord,
        leg_key: Union[str, Tuple[str, str]],
        side: Optional[str],
    ) -> Optional[int]:
        live_map = self._live_leg_orders.get(leg_key)
        if live_map:
            for oref, ord_obj in list(live_map.items()):
                if not ord_obj.alive():
                    del live_map[oref]
            if not live_map:
                self._live_leg_orders.pop(leg_key, None)

        open_tid = self._open_trade_tid_for_leg(rec.data, side)
        if open_tid is not None:
            self._leg_locked_tradeid[leg_key] = open_tid
            return open_tid

        cur_pos = self._current_leg_signed_pos(rec.data, side)
        if abs(cur_pos) > _EPS or bool(self._live_leg_orders.get(leg_key)):
            return self._leg_locked_tradeid.get(leg_key)

        self._leg_locked_tradeid.pop(leg_key, None)
        return None

    def _evaluate_order_admission(  # pylint: disable=too-many-arguments,too-many-return-statements,too-many-branches
        self,
        *,
        data: Any,
        isbuy: bool,
        size: Optional[float],
        tradeid: int,
        raw_position_side: Any,
        raw_offset: Any,
        extra_kwargs: Dict[str, Any],
        require_explicit_size: bool,
    ) -> Optional[str]:
        if getattr(data, "_is_archived_dynamic_data", False) or (
            callable(getattr(data, "is_archived", None)) and data.is_archived()
        ):
            return "instrument_archived"

        rec = self._managed_by_data_id.get(id(data))
        if rec is None:
            return "unregistered_dynamic_data"

        if rec.status in (
            InstrumentStatus.REGISTERED,
            InstrumentStatus.WARMING,
            InstrumentStatus.ARCHIVED,
        ):
            return f"instrument_not_active:{rec.status.value}"

        if rec.order_entry_closed:
            return "instrument_order_entry_closed"

        if (
            rec.meta.last_trade_at is not None
            and self.current_dt_num
            > coerce_timestamp_num(rec.meta.last_trade_at, "last_trade_at") + _EPS
        ):
            return "past_last_trade_at"

        if len(data) == 0:
            return "dynamic_feed_has_no_loaded_bar"

        dual_side = self.broker._is_dual_side_mode()  # pylint: disable=protected-access
        leg_key, side, side_err = self._resolve_leg_and_side(rec.instrument_id, raw_position_side)
        if side_err is not None:
            if rec.status == InstrumentStatus.DRAINING:
                return "draining_reduce_only_violation"
            return None

        locked_tid = self._refresh_leg_lock(rec, leg_key, side)
        req_tid = int(tradeid or 0)
        if locked_tid is not None and req_tid != int(locked_tid):
            return "cross_tradeid_conflict"

        is_reduce_only = bool(extra_kwargs.get("reduce_only", False))
        if rec.status == InstrumentStatus.DRAINING:
            if not self.retirement_policy.allow_reduce_only_in_draining:
                return "draining_order_entry_closed"
            cur_pos = self._current_leg_signed_pos(data, side)
            if abs(cur_pos) <= _EPS:
                return "draining_no_position_to_reduce"
            if dual_side:
                try:
                    norm_off = normalize_position_offset(raw_offset)
                except ValueError:
                    norm_off = None
                if norm_off not in {"close", "close_today", "close_yesterday"}:
                    return "draining_reduce_only_violation"
                if (side == POSITION_SIDE_LONG and isbuy) or (
                    side == POSITION_SIDE_SHORT and not isbuy
                ):
                    return "draining_reduce_only_violation"
            else:
                if not is_reduce_only:
                    return "draining_reduce_only_required"
                if (cur_pos > 0 and isbuy) or (cur_pos < 0 and not isbuy):
                    return "draining_reduce_only_wrong_direction"

            if size is None:
                if require_explicit_size:
                    return "draining_reduce_only_explicit_size_required"
                return "draining_reduce_only_explicit_size_required"
            req_abs = abs(float(size))
            if req_abs <= _EPS or req_abs > abs(cur_pos) + _EPS:
                return "draining_reduce_only_exceeds_position"
        elif is_reduce_only:
            cur_pos = self._current_leg_signed_pos(data, side)
            if abs(cur_pos) <= _EPS or (cur_pos > 0 and isbuy) or (cur_pos < 0 and not isbuy):
                return "reduce_only_violation"
            if size is not None and abs(float(size)) > abs(cur_pos) + _EPS:
                return "reduce_only_exceeds_position"

        return None

    def precheck_strategy_order(  # pylint: disable=too-many-arguments
        self,
        strat: Any,
        *,
        data: Any,
        isbuy: bool,
        size: Optional[float],
        price: Optional[float],
        tradeid: int,
        kwargs: Dict[str, Any],
    ) -> Optional[Order]:
        """Pre-sizing gate invoked by Strategy.buy/sell before getsizing or OrderBase.__init__."""
        raw_side = kwargs.get("position_side")
        raw_off = kwargs.get("offset")
        reason = self._evaluate_order_admission(
            data=data,
            isbuy=isbuy,
            size=size,
            tradeid=tradeid,
            raw_position_side=raw_side,
            raw_offset=raw_off,
            extra_kwargs=kwargs,
            require_explicit_size=False,
        )
        if reason is None:
            return None
        norm_side: Optional[str] = None
        try:
            norm_side = normalize_position_side(raw_side)
        except ValueError:
            norm_side = None
        return _emit_safe_rejected_order(
            broker=self.broker,
            strat=strat,
            data=data,
            isbuy=isbuy,
            size=size,
            price=price,
            engine_dt_num=self.current_dt_num,
            reason=reason,
            tradeid=tradeid,
            position_side=norm_side,
        )

    def precheck_broker_order(  # pylint: disable=too-many-arguments
        self,
        broker: Any,
        *,
        owner: Any,
        data: Any,
        isbuy: bool,
        size: Optional[float],
        price: Optional[float],
        tradeid: int,
        position_side: Optional[str],
        offset: Optional[str],
        order_kwargs: Dict[str, Any],
    ) -> Optional[Order]:
        """Pre-_ocoize gate invoked at the top of BackBroker.buy/sell."""
        reason = self._evaluate_order_admission(
            data=data,
            isbuy=isbuy,
            size=size,
            tradeid=tradeid,
            raw_position_side=position_side,
            raw_offset=offset,
            extra_kwargs=order_kwargs,
            require_explicit_size=True,
        )
        if reason is None:
            return None
        return _emit_safe_rejected_order(
            broker=broker,
            strat=owner if owner is not None else self.strat,
            data=data,
            isbuy=isbuy,
            size=size,
            price=price,
            engine_dt_num=self.current_dt_num,
            reason=reason,
            tradeid=tradeid,
            position_side=position_side,
            offset=offset,
        )

    def prepare_strategy_close(  # pylint: disable=too-many-return-statements
        self,
        strat: Any,
        *,
        data: Any,
        size: Optional[float],
        kwargs: Dict[str, Any],
    ) -> Tuple[bool, Optional[Order], Dict[str, Any]]:
        """Pre-check Strategy.close on a managed dynamic feed before reading positions/lines."""
        local_kw = dict(kwargs)
        req_tid = int(local_kw.get("tradeid", 0) or 0)
        price = local_kw.get("price")

        if getattr(data, "_is_archived_dynamic_data", False) or (
            callable(getattr(data, "is_archived", None)) and data.is_archived()
        ):
            rej = _emit_safe_rejected_order(
                broker=self.broker,
                strat=strat,
                data=data,
                isbuy=False,
                size=size,
                price=price,
                engine_dt_num=self.current_dt_num,
                reason="instrument_archived",
                tradeid=req_tid,
            )
            return False, rej, local_kw

        rec = self._managed_by_data_id.get(id(data))
        if rec is None:
            rej = _emit_safe_rejected_order(
                broker=self.broker,
                strat=strat,
                data=data,
                isbuy=False,
                size=size,
                price=price,
                engine_dt_num=self.current_dt_num,
                reason="unregistered_dynamic_data",
                tradeid=req_tid,
            )
            return False, rej, local_kw

        if rec.status in (
            InstrumentStatus.REGISTERED,
            InstrumentStatus.WARMING,
            InstrumentStatus.ARCHIVED,
        ):
            rej = _emit_safe_rejected_order(
                broker=self.broker,
                strat=strat,
                data=data,
                isbuy=False,
                size=size,
                price=price,
                engine_dt_num=self.current_dt_num,
                reason=f"instrument_not_active:{rec.status.value}",
                tradeid=req_tid,
            )
            return False, rej, local_kw

        if rec.order_entry_closed or (
            rec.meta.last_trade_at is not None
            and self.current_dt_num
            > coerce_timestamp_num(rec.meta.last_trade_at, "last_trade_at") + _EPS
        ):
            rej = _emit_safe_rejected_order(
                broker=self.broker,
                strat=strat,
                data=data,
                isbuy=False,
                size=size,
                price=price,
                engine_dt_num=self.current_dt_num,
                reason="instrument_order_entry_closed",
                tradeid=req_tid,
            )
            return False, rej, local_kw

        if (
            rec.status == InstrumentStatus.DRAINING
            and not self.retirement_policy.allow_reduce_only_in_draining
        ):
            rej = _emit_safe_rejected_order(
                broker=self.broker,
                strat=strat,
                data=data,
                isbuy=False,
                size=size,
                price=price,
                engine_dt_num=self.current_dt_num,
                reason="draining_order_entry_closed",
                tradeid=req_tid,
            )
            return False, rej, local_kw

        raw_side = local_kw.get("position_side")
        leg_key, side, side_err = self._resolve_leg_and_side(rec.instrument_id, raw_side)
        if side_err is None:
            locked_tid = self._refresh_leg_lock(rec, leg_key, side)
            if locked_tid is not None and req_tid != int(locked_tid):
                cur_pos = self._current_leg_signed_pos(data, side)
                rej = _emit_safe_rejected_order(
                    broker=self.broker,
                    strat=strat,
                    data=data,
                    isbuy=cur_pos < 0,
                    size=size if size is not None else abs(cur_pos),
                    price=price,
                    engine_dt_num=self.current_dt_num,
                    reason="cross_tradeid_conflict",
                    tradeid=req_tid,
                    position_side=side,
                )
                return False, rej, local_kw
            cur_pos = self._current_leg_signed_pos(data, side)
            if rec.status == InstrumentStatus.DRAINING:
                if abs(cur_pos) <= _EPS:
                    rej = _emit_safe_rejected_order(
                        broker=self.broker,
                        strat=strat,
                        data=data,
                        isbuy=False,
                        size=size,
                        price=price,
                        engine_dt_num=self.current_dt_num,
                        reason="draining_no_position_to_reduce",
                        tradeid=req_tid,
                        position_side=side,
                    )
                    return False, rej, local_kw
                if size is not None and abs(float(size)) > abs(cur_pos) + _EPS:
                    rej = _emit_safe_rejected_order(
                        broker=self.broker,
                        strat=strat,
                        data=data,
                        isbuy=cur_pos < 0,
                        size=size,
                        price=price,
                        engine_dt_num=self.current_dt_num,
                        reason="draining_reduce_only_exceeds_position",
                        tradeid=req_tid,
                        position_side=side,
                    )
                    return False, rej, local_kw
                if not self.broker._is_dual_side_mode():  # pylint: disable=protected-access
                    local_kw.setdefault("reduce_only", True)

        return True, None, local_kw

    def register_admitted_order(self, order: Order) -> None:
        """Record an admitted order against its leg-level active tradeid lock."""
        if order is None or not order.alive():
            return
        rec = self._managed_by_data_id.get(id(order.data))
        if rec is None:
            return
        raw_side = getattr(order.info, "position_side", None)
        leg_key, _side, side_err = self._resolve_leg_and_side(rec.instrument_id, raw_side)
        if side_err is not None:
            return
        req_tid = int(getattr(order, "tradeid", 0) or 0)
        self._leg_locked_tradeid.setdefault(leg_key, req_tid)
        self._live_leg_orders[leg_key][int(order.ref)] = order
        if rec.status == InstrumentStatus.DRAINING:
            order.addinfo(reduce_only=True)

    def validate_submitted_order_in_batch(  # pylint: disable=too-many-return-statements
        self, order: Order, trial_position: Any
    ) -> Optional[str]:
        """Second-layer check inside BackBroker.check_submitted against running trial_position."""
        rec = self._managed_by_data_id.get(id(order.data))
        if rec is None:
            return "unregistered_dynamic_data"
        if rec.status == InstrumentStatus.ARCHIVED or rec.order_entry_closed:
            return "instrument_order_entry_closed"

        raw_side = getattr(order.info, "position_side", None)
        leg_key, side, side_err = self._resolve_leg_and_side(rec.instrument_id, raw_side)
        if side_err is None:
            locked_tid = self._refresh_leg_lock(rec, leg_key, side)
            req_tid = int(getattr(order, "tradeid", 0) or 0)
            if locked_tid is not None and req_tid != int(locked_tid):
                return "cross_tradeid_conflict"

        is_reduce_only = bool(getattr(order.info, "reduce_only", False))
        if is_reduce_only:
            rem = float(order.executed.remsize or order.size or 0.0)
            t_pos = float(trial_position.size or 0.0)
            if abs(t_pos) <= _EPS:
                return "reduce_only_position_already_flat"
            if (t_pos > 0 and rem > 0) or (t_pos < 0 and rem < 0):
                return "reduce_only_wrong_direction"
            if abs(rem) > abs(t_pos) + _EPS:
                clamped = -t_pos
                order.executed.remsize = clamped
                order.created.size = clamped
                order.size = clamped
                order.p.size = clamped
                order.addinfo(reduce_only_clamped_at_submit=True)

        return None

    def inspect_order_before_fill(  # pylint: disable=too-many-return-statements
        self, order: Order, *, raw_size: float, current_signed_pos: float
    ) -> Tuple[str, float, str]:
        """Third-layer check inside BackBroker._execute immediately before each fill."""
        rec = self._managed_by_data_id.get(id(order.data))
        if rec is None:
            return "reject", 0.0, "unregistered_dynamic_data"
        if rec.status == InstrumentStatus.ARCHIVED or rec.order_entry_closed:
            return "cancel", 0.0, "instrument_order_entry_closed"

        raw_side = getattr(order.info, "position_side", None)
        leg_key, side, side_err = self._resolve_leg_and_side(rec.instrument_id, raw_side)
        if side_err is None:
            open_tid = self._open_trade_tid_for_leg(rec.data, side)
            locked_tid = open_tid if open_tid is not None else self._leg_locked_tradeid.get(leg_key)
            req_tid = int(getattr(order, "tradeid", 0) or 0)
            if locked_tid is not None and req_tid != int(locked_tid):
                return "reject", 0.0, "cross_tradeid_conflict"

        # Orders placed while ACTIVE can still fill during [order_cutoff_at, last_trade_at]
        # until Stage 4b sweeps remaining open orders; orders tagged reduce_only never reverse.
        is_reduce_only = bool(getattr(order.info, "reduce_only", False))
        if is_reduce_only:
            if abs(current_signed_pos) <= _EPS:
                return "cancel", 0.0, "reduce_only_position_already_flat"
            if (current_signed_pos > 0 and raw_size > 0) or (
                current_signed_pos < 0 and raw_size < 0
            ):
                return "cancel", 0.0, "reduce_only_wrong_direction"
            if abs(raw_size) > abs(current_signed_pos) + _EPS:
                return "clamp", -current_signed_pos, "reduce_only_clamped_excess"

        return "ok", raw_size, ""

    def submit_strategy_instrument_order(
        self,
        strat: Any,
        action: str,
        instrument_id: str,
        *,
        size: Optional[float] = None,
        **kwargs: Any,
    ) -> Optional[Order]:
        """Strict by-ID order entry (never falls back to fixed Data0)."""
        if not self.catalog.is_known_at(instrument_id, self.current_dt_num):
            raise UnknownInstrumentError(instrument_id)

        rec = self._managed_by_id.get(instrument_id)
        price = kwargs.get("price")
        tradeid = int(kwargs.get("tradeid", 0) or 0)
        isbuy = action != "sell"

        if rec is None or rec.data is None:
            reason = (
                "instrument_archived"
                if (
                    instrument_id in self._archived_ids
                    or (rec is not None and rec.status == InstrumentStatus.ARCHIVED)
                )
                else "instrument_registered_not_active"
            )
            return _emit_safe_rejected_order(
                broker=self.broker,
                strat=strat,
                data=None,
                isbuy=isbuy,
                size=size,
                price=price,
                engine_dt_num=self.current_dt_num,
                reason=reason,
                tradeid=tradeid,
            )

        if rec.status in (InstrumentStatus.ACTIVE, InstrumentStatus.DRAINING):
            if action == "buy":
                return strat.buy(data=rec.data, size=size, **kwargs)
            if action == "sell":
                return strat.sell(data=rec.data, size=size, **kwargs)
            if action == "close":
                return strat.close(data=rec.data, size=size, **kwargs)
            raise ValueError(f"Unsupported action {action!r}")

        return _emit_safe_rejected_order(
            broker=self.broker,
            strat=strat,
            data=rec.data,
            isbuy=isbuy,
            size=size,
            price=price,
            engine_dt_num=self.current_dt_num,
            reason=f"instrument_not_tradable:{rec.status.value}",
            tradeid=tradeid,
        )

    def has_pending_data_events(self) -> bool:
        """True if DataLifecycleEvent callbacks are queued for Stage 5b delivery."""
        return bool(self._pending_data_events)

    def deliver_pending_data_events(self, strat: Any) -> None:
        """Deliver queued DataLifecycleEvents in causal FIFO order during Stage 5b."""
        while self._pending_data_events:
            ev = self._pending_data_events.popleft()
            strat.notify_data_state(ev)

    def _enqueue_lifecycle_event(
        self,
        *,
        instrument_id: str,
        from_state: InstrumentStatus,
        to_state: InstrumentStatus,
        at: float,
        reason: str,
        settlement: Optional[SettlementOutcome] = None,
        never_activated: bool = False,
    ) -> DataLifecycleEvent:
        archive_mgr = getattr(self.cerebro, "_active_history_writer", None)
        ev = DataLifecycleEvent(
            run_id=self.run_id,
            event_seq=next(self._event_seq),
            instrument_id=instrument_id,
            from_state=from_state,
            to_state=to_state,
            at=float(at),
            reason=reason,
            settlement=settlement,
            never_activated=never_activated,
        )
        if archive_mgr is not None:
            settle_id = f"{self.run_id}:settle:{instrument_id}" if settlement is not None else ""
            archive_mgr.record_data_lifecycle_event(ev, settlement_id=settle_id)
        self._pending_data_events.append(ev)
        return ev

    def prepare_fixed_window_buffers(self) -> None:
        """Reserve fixed_window_budget slots once at startup before any bar loads."""
        budget = max(2, self.fixed_window_budget)
        for fixed_d in self._fixed_datas:
            for line in fixed_d.lines:
                if line.mode == line.QBuffer:
                    line.extrasize = max(1, int(line.extrasize))
                    line.minbuffer(max(int(line.maxlen), budget))

        def _reserve_ind_tree(ind_list: List[Any]) -> None:
            for ind in ind_list:
                for line in getattr(ind, "lines", ()):
                    if getattr(line, "mode", 0) == line.QBuffer:
                        line.minbuffer(max(int(line.maxlen), budget))
                children = getattr(ind, "_lineiterators", {}).get(LineIterator.IndType, ())
                if children:
                    _reserve_ind_tree(children)

        strat_inds = self.strat._lineiterators.get(  # pylint: disable=protected-access
            LineIterator.IndType, []
        )
        _reserve_ind_tree(strat_inds)

    def close_all(self, *, failed: bool = False) -> None:  # pylint: disable=too-many-branches
        """Deterministically close all opened dynamic feeds, shard pools, and scopes."""
        if self._closed:
            return
        self._closed = True
        first_err: Optional[BaseException] = None

        try:
            self.broker._dynamic_mode_active = (  # pylint: disable=protected-access
                self._prev_dynamic_mode_active
            )
            if failed:
                self.broker._active_position_datas.clear()  # pylint: disable=protected-access
        except BaseException as exc:  # pylint: disable=broad-exception-caught
            if first_err is None:
                first_err = exc

        for rec in list(self._managed_by_id.values()):
            if rec.scope is not None:
                try:
                    rec.scope.clear_all()
                except BaseException as exc:  # pylint: disable=broad-exception-caught
                    if first_err is None:
                        first_err = exc
            if not rec.source_closed and rec.data is not None:
                try:
                    release_fn = getattr(self.feed_factory, "release_feed", None)
                    if callable(release_fn):
                        release_fn(rec.data)
                    else:
                        rec.data.stop()
                    rec.source_closed = True
                except BaseException as exc:  # pylint: disable=broad-exception-caught
                    if first_err is None:
                        first_err = exc

        close_factory = getattr(self.feed_factory, "close_all", None)
        if callable(close_factory):
            try:
                close_factory()
            except BaseException as exc:  # pylint: disable=broad-exception-caught
                if first_err is None:
                    first_err = exc

        self._live_leg_orders.clear()
        self._leg_locked_tradeid.clear()

        if first_err is not None:
            raise first_err

    def run_loop(self, runstrats: List[Any]) -> None:
        """Execute the 6-stage causal event loop until fixed master clock & due events complete."""
        self.prepare_fixed_window_buffers()
        self.cerebro._active_dynamic_engine = self  # pylint: disable=protected-access

        if self.cerebro.stores:
            self.cerebro._storenotify()  # pylint: disable=protected-access
            if self.cerebro._event_stop:  # pylint: disable=protected-access
                return
        self.cerebro._datanotify()  # pylint: disable=protected-access
        if self.cerebro._event_stop:  # pylint: disable=protected-access
            return

        while not self.cerebro._event_stop:  # pylint: disable=protected-access
            next_dt = self._select_next_step_timestamp()
            if next_dt is None:
                break
            self._execute_six_stage_step(next_dt, runstrats)

        self.cerebro._datanotify()  # pylint: disable=protected-access
        if self.cerebro.stores and not self.cerebro._event_stop:  # pylint: disable=protected-access
            self.cerebro._storenotify()  # pylint: disable=protected-access

    def _peek_next_fixed_dt(self) -> Optional[float]:
        best: Optional[float] = None
        for cur in self._fixed_cursors:
            dt = cur.peek_next_dt()
            if dt is not None and (best is None or dt < best):
                best = dt
        return best

    def _peek_next_scheduled_dynamic_dt(self) -> Optional[float]:
        best: Optional[float] = None
        for inst_id in self._scheduled_ids:
            rec = self._managed_by_id[inst_id]
            if rec.source_closed:
                continue
            dt = rec.cursor.peek_next_dt()
            if dt is not None and (best is None or dt < best):
                best = dt
        return best

    def _select_next_step_timestamp(  # pylint: disable=too-many-branches
        self,
    ) -> Optional[float]:
        next_fixed = self._peek_next_fixed_dt()
        next_dyn = self._peek_next_scheduled_dynamic_dt()
        next_cat = self._catalog_cursor.peek_next_dt()
        next_settle = self._settlement_cursor.peek_next_dt()

        if next_fixed is not None:
            candidates = [next_fixed]
            if next_dyn is not None:
                candidates.append(next_dyn)
            if next_cat is not None and next_cat <= next_fixed + _EPS:
                candidates.append(next_cat)
            if next_settle is not None and next_settle <= next_fixed + _EPS:
                candidates.append(next_settle)
            return min(candidates)

        if self.last_fixed_dt_num is None:
            return None
        t_end = self.last_fixed_dt_num

        same_end_candidates: List[float] = []
        if next_cat is not None and next_cat <= t_end + _EPS:
            same_end_candidates.append(next_cat)
        if next_settle is not None and next_settle <= t_end + _EPS:
            same_end_candidates.append(next_settle)
        if next_dyn is not None and next_dyn <= t_end + _EPS:
            same_end_candidates.append(next_dyn)
        if same_end_candidates:
            return min(same_end_candidates)

        if next_dyn is not None and next_dyn > t_end + _EPS:
            raise MasterClockCoverageError(
                f"Scheduled dynamic feed still has bar at {next_dyn:.8f} after fixed master clock "
                f"exhausted at {t_end:.8f}"
            )

        for rem_sev in self._settlement_cursor.remaining_events():
            rem_rec = self._managed_by_id.get(rem_sev.instrument_id)
            if rem_rec is None and not self.catalog.has_instrument(rem_sev.instrument_id):
                raise SettlementError(
                    f"SettlementEvent references unknown instrument {rem_sev.instrument_id!r}"
                )

        for inst_id, rec in self._managed_by_id.items():
            if rec.status == InstrumentStatus.ARCHIVED:
                continue
            has_pos = self._has_nonzero_broker_position(rec.data)
            if has_pos and self._settlement_cursor.has_pending_for(inst_id, after_dt=t_end):
                raise MasterClockCoverageError(
                    f"Instrument {inst_id!r} still holds open position awaiting future "
                    f"SettlementEvent after fixed master clock exhausted at {t_end:.8f}"
                )
            if (
                has_pos
                and rec.meta.last_trade_at is not None
                and float(rec.meta.last_trade_at) > t_end + _EPS
            ):
                raise MasterClockCoverageError(
                    f"Instrument {inst_id!r} holds open position with last_trade_at "
                    f"{float(rec.meta.last_trade_at):.8f} > master clock end {t_end:.8f}"
                )
            if rec.status == InstrumentStatus.DRAINING:
                raise MasterClockCoverageError(
                    f"Instrument {inst_id!r} remained unarchived in DRAINING after master clock "
                    f"exhausted at {t_end:.8f}"
                )

        return None

    def _execute_six_stage_step(self, t: float, runstrats: List[Any]) -> None:
        self.current_dt_num = t
        for rec in self._managed_by_id.values():
            rec.last_trade_due_at_step = False

        self._stage1_before_bar_load(t)
        any_fixed, any_dynamic = self._stage2_load_and_align_bars(t)
        has_any_market_bar = any_fixed or any_dynamic

        if has_any_market_bar:
            self._stage3_broker_match(t)

        self._stage4_project_retire_and_settle(t)
        if self.cerebro._event_stop:  # pylint: disable=protected-access
            return

        minperstatus = self._stage5_advance_notify_and_decide(
            t, has_any_market_bar, any_fixed, runstrats
        )
        if self.cerebro._event_stop:  # pylint: disable=protected-access
            return

        self._stage6_post_step_commit_and_reclaim(t, has_any_market_bar, minperstatus)

    def _stage1_before_bar_load(self, t: float) -> None:
        due_events = self._catalog_cursor.pop_due_events(t)
        for ev in due_events:
            if ev.kind == EVENT_KIND_ACTIVATE:
                self._activate_instrument(ev.row_index, t)
            elif ev.kind == EVENT_KIND_AMEND_EFFECTIVE:
                rec = self._managed_by_id.get(ev.instrument_id)
                if rec is not None and rec.status != InstrumentStatus.ARCHIVED:
                    rec.meta = (
                        self.catalog._materialize_for_engine(  # pylint: disable=protected-access
                            ev.row_index, at_num=t
                        )
                    )
                    if rec.data is not None:
                        rec.data.commission_template_key = rec.meta.commission_template_key
            elif ev.kind == EVENT_KIND_ORDER_CUTOFF:
                rec = self._managed_by_id.get(ev.instrument_id)
                if rec is None or rec.status in (
                    InstrumentStatus.DRAINING,
                    InstrumentStatus.ARCHIVED,
                ):
                    continue
                if (
                    rec.meta.order_cutoff_at is None
                    or abs(float(rec.meta.order_cutoff_at) - ev.at) > _EPS
                ):
                    continue
                self._enter_draining(rec, at=t, reason="order_cutoff_at")
            elif ev.kind == EVENT_KIND_LAST_TRADE:
                rec = self._managed_by_id.get(ev.instrument_id)
                if rec is None or rec.status == InstrumentStatus.ARCHIVED:
                    continue
                if (
                    rec.meta.last_trade_at is None
                    or abs(float(rec.meta.last_trade_at) - ev.at) > _EPS
                ):
                    continue
                if rec.status in (InstrumentStatus.WARMING, InstrumentStatus.ACTIVE):
                    self._enter_draining(rec, at=t, reason="last_trade_at")
                rec.at_or_past_last_trade = True
                rec.last_trade_due_at_step = abs(ev.at - t) <= _EPS

        self._frozen_active_datas = self._active_index.get_active_datas_tuple()

    def _estimate_extra_warmup_bars(self, meta: InstrumentMetadata, t: float) -> int:
        if meta.warmup_start_at is None:
            return 0
        w_start = coerce_timestamp_num(meta.warmup_start_at, "warmup_start_at")
        if w_start >= t - _EPS or not self._fixed_datas:
            return 0
        dt_line = self._fixed_datas[0].lines.datetime
        retained = len(dt_line.array)
        lencount = int(dt_line.lencount)
        if retained == 0 or lencount == 0:
            return 0
        cur_idx = int(dt_line._idx)  # pylint: disable=protected-access
        if cur_idx >= retained:
            cur_idx = retained - 1
        oldest_dt = float(dt_line[-cur_idx])
        if lencount > retained and w_start < oldest_dt - _EPS:
            return self.fixed_window_budget + 1
        lag = 0
        for ago in range(0, -cur_idx - 1, -1):
            if float(dt_line[ago]) > w_start - _EPS:
                lag += 1
            else:
                break
        return max(0, lag)

    def _activate_instrument(self, row_index: int, t: float) -> None:
        meta = self.catalog._materialize_for_engine(  # pylint: disable=protected-access
            row_index, at_num=t
        )
        inst_id = meta.instrument_id
        if inst_id in self._managed_by_id or inst_id in self._archived_ids:
            return

        feed = self.feed_factory(meta)
        if bool(getattr(feed, "resampling", 0)) or bool(getattr(feed, "replaying", 0)):
            raise DynamicModeConfigurationError(
                f"Dynamic feed {inst_id!r} cannot enable resampling or replaying"
            )
        if getattr(feed, "_filters", None):
            raise DynamicModeConfigurationError(
                f"Dynamic feed {inst_id!r} cannot attach stateful feed filters"
            )

        feed.instrument_id = inst_id
        feed.symbol = meta.symbol
        feed.commission_template_key = meta.commission_template_key
        feed.asset_class = AssetClass(meta.asset_class).value
        feed._name = inst_id  # pylint: disable=protected-access
        feed._is_managed_dynamic_data = True  # pylint: disable=protected-access
        feed.has_fresh_bar_at_step = False
        feed.setenvironment(self.cerebro)
        feed._id = next(self._feed_id_seq)  # pylint: disable=protected-access
        feed.reset()

        scope = DynamicIndicatorScope(
            strategy=self.strat,
            dynamic_data=feed,
            instrument_id=inst_id,
            fixed_window_budget=self.fixed_window_budget,
        )
        with scope.build_context():
            built_indicators = self.strat.build_dynamic_indicators(feed)

        extra_warmup = self._estimate_extra_warmup_bars(meta, t)
        try:
            scope.finalize_build(built_indicators, extra_warmup_bars=extra_warmup)
        except BaseException:
            scope.clear_all()
            release_fn = getattr(self.feed_factory, "release_feed", None)
            if callable(release_fn):
                release_fn(feed)
            raise

        feed._start()  # pylint: disable=protected-access
        cursor = _FeedLookaheadCursor(feed)
        rec = ManagedInstrumentRecord(
            instrument_id=inst_id,
            row_index=row_index,
            meta=meta,
            status=InstrumentStatus.WARMING,
            data=feed,
            cursor=cursor,
            scope=scope,
        )
        self._managed_by_id[inst_id] = rec
        self._managed_by_data_id[id(feed)] = rec
        bisect.insort(self._scheduled_ids, inst_id)

        self._enqueue_lifecycle_event(
            instrument_id=inst_id,
            from_state=InstrumentStatus.REGISTERED,
            to_state=InstrumentStatus.WARMING,
            at=t,
            reason="activation_at",
        )

        self._run_path_a_historical_warmup(rec, t)

        if (
            meta.order_cutoff_at is not None
            and t >= coerce_timestamp_num(meta.order_cutoff_at, "order_cutoff_at") - _EPS
        ):
            self._enter_draining(rec, at=t, reason="order_cutoff_at")

    def _run_path_a_historical_warmup(self, rec: ManagedInstrumentRecord, t: float) -> None:
        w_start_raw = rec.meta.warmup_start_at
        while True:
            nxt_dt = rec.cursor.peek_next_dt()
            if nxt_dt is None or nxt_dt >= t - _EPS:
                break
            if w_start_raw is None:
                rec.cursor.consume_if_due(nxt_dt)
                rec.data.has_fresh_bar_at_step = False
                continue
            w_start = coerce_timestamp_num(w_start_raw, "warmup_start_at")
            if nxt_dt < w_start - _EPS:
                rec.cursor.consume_if_due(nxt_dt)
                rec.data.has_fresh_bar_at_step = False
                continue
            rec.cursor.consume_if_due(nxt_dt)
            rec.scope.set_warmup_timestamp(nxt_dt)
            try:
                rec.scope.advance_one_bar()
            finally:
                rec.scope.clear_warmup_timestamp()
            rec.data.has_fresh_bar_at_step = False

    def _enter_draining(self, rec: ManagedInstrumentRecord, *, at: float, reason: str) -> None:
        if rec.status in (InstrumentStatus.DRAINING, InstrumentStatus.ARCHIVED):
            return
        prev_status = rec.status
        if prev_status == InstrumentStatus.WARMING:
            rec.never_activated = True
        elif prev_status == InstrumentStatus.ACTIVE:
            self._active_index.remove_active(rec.instrument_id)
        rec.status = InstrumentStatus.DRAINING
        self._draining_ids.add(rec.instrument_id)
        if len(self._draining_ids) > self.retirement_policy.max_pending_drain:
            raise PendingDrainLimitExceededError(
                f"Concurrent DRAINING instruments ({len(self._draining_ids)}) exceeded "
                f"max_pending_drain={self.retirement_policy.max_pending_drain}"
            )
        self._enqueue_lifecycle_event(
            instrument_id=rec.instrument_id,
            from_state=prev_status,
            to_state=InstrumentStatus.DRAINING,
            at=at,
            reason=reason,
            never_activated=rec.never_activated,
        )

    def _stage2_load_and_align_bars(self, t: float) -> Tuple[bool, bool]:
        any_fixed = False
        for cur in self._fixed_cursors:
            if cur.consume_if_due(t):
                any_fixed = True
        if any_fixed:
            self.last_fixed_dt_num = t

        any_dynamic = False
        for inst_id in list(self._scheduled_ids):
            rec = self._managed_by_id[inst_id]
            if rec.source_closed:
                rec.data.has_fresh_bar_at_step = False
                continue
            if rec.cursor.consume_if_due(t):
                any_dynamic = True

        self.cerebro._datanotify()  # pylint: disable=protected-access
        return any_fixed, any_dynamic

    def _stage3_broker_match(self, t: float) -> None:
        self.broker._engine_dt_num = t  # pylint: disable=protected-access
        for inst_id in self._draining_ids:
            rec = self._managed_by_id[inst_id]
            if rec.last_trade_due_at_step and rec.data.has_fresh_bar_at_step:
                rec.data._is_terminal_trade_bar = True  # pylint: disable=protected-access
            else:
                rec.data._is_terminal_trade_bar = False  # pylint: disable=protected-access

        self.broker.next()

    def _stage4_project_retire_and_settle(self, t: float) -> None:
        self._drain_broker_notifications_to_strategy()

        for inst_id in sorted(self._draining_ids):
            rec = self._managed_by_id[inst_id]
            if (
                rec.meta.last_trade_at is not None
                and t >= coerce_timestamp_num(rec.meta.last_trade_at, "last_trade_at") - _EPS
            ):
                if not rec.order_entry_closed:
                    rec.order_entry_closed = True
                self._expire_open_orders_for_data(rec.data, t)
        self._drain_broker_notifications_to_strategy()

        due_settlements = self._settlement_cursor.pop_due(t)
        for sev in due_settlements:
            self._execute_settlement_event(sev, t)

    def _drain_broker_notifications_to_strategy(self) -> None:
        notifs = self.broker.notifs
        while notifs:
            order = notifs.popleft()
            owner = getattr(order, "owner", None) or self.strat
            owner._addnotification(order, quicknotify=False)  # pylint: disable=protected-access

    def _expire_open_orders_for_data(self, target_data: Any, t: float) -> None:
        for queue in (
            self.broker._toactivate,  # pylint: disable=protected-access
            self.broker.submitted,
            self.broker.pending,
        ):
            while queue:
                matched_idx: Optional[int] = None
                matched_ord: Any = None
                for idx, ord_item in enumerate(queue):
                    if ord_item is not None and ord_item.data is target_data:
                        matched_idx = idx
                        matched_ord = ord_item
                        break
                if matched_idx is None:
                    break
                del queue[matched_idx]
                self._terminate_cutoff_order(matched_ord, t)

    def _terminate_cutoff_order(self, order: Any, t: float) -> None:
        if self.retirement_policy.cutoff_open_order_terminal_status == "Expired":
            order.status = Order.Expired
        else:
            order.cancel()
        order.executed.dt = float(t)
        self.broker.notify(order)
        self.broker._ococheck(order)  # pylint: disable=protected-access
        self.broker._bracketize(order, cancel=True)  # pylint: disable=protected-access

    def _broker_long_short_sizes(self, data: Any) -> Tuple[float, float]:
        if data is None:
            return 0.0, 0.0
        if self.broker._is_dual_side_mode():  # pylint: disable=protected-access
            lpos = self.broker.long_positions.get(data)
            spos = self.broker.short_positions.get(data)
            b_long = abs(float(lpos.size)) if (lpos is not None and lpos.size) else 0.0
            b_short = abs(float(spos.size)) if (spos is not None and spos.size) else 0.0
            return b_long, b_short
        pos = self.broker.positions.get(data)
        sz = float(pos.size) if (pos is not None and pos.size) else 0.0
        return (sz if sz > 0 else 0.0), (abs(sz) if sz < 0 else 0.0)

    def _open_trade_long_short_sizes(self, data: Any) -> Tuple[float, float]:
        if data is None:
            return 0.0, 0.0
        by_key = self.strat._trades.get(data)  # pylint: disable=protected-access
        if not by_key:
            return 0.0, 0.0
        t_long = 0.0
        t_short = 0.0
        for tr_list in by_key.values():
            for tr in tr_list:
                if tr.status == Trade.Open and tr.size != 0:
                    sz = float(tr.size)
                    if sz > 0:
                        t_long += sz
                    else:
                        t_short += abs(sz)
        return t_long, t_short

    def _assert_independent_long_short_leg_parity(
        self, rec: ManagedInstrumentRecord, *, stage: str
    ) -> Tuple[float, float]:
        b_long, b_short = self._broker_long_short_sizes(rec.data)
        t_long, t_short = self._open_trade_long_short_sizes(rec.data)
        if abs(b_long - t_long) > 1e-9 or abs(b_short - t_short) > 1e-9:
            raise SettlementError(
                f"Independent leg parity mismatch on {rec.instrument_id!r} at {stage}: "
                f"broker=(long={b_long}, short={b_short}) vs "
                f"open_trades=(long={t_long}, short={t_short})"
            )
        return b_long, b_short

    def _execute_settlement_event(  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
        self, sev: SettlementEvent, t: float
    ) -> None:
        inst_id = sev.instrument_id
        s_px = float(sev.underlying_settlement_price)
        if not math.isfinite(s_px):
            raise SettlementError(
                f"Non-finite underlying_settlement_price={s_px!r} for {inst_id!r}"
            )
        prev = self._settled_history.get(inst_id)
        if prev is not None:
            if prev == sev:
                return
            raise SettlementError(
                f"Conflicting duplicate SettlementEvent for {inst_id!r}: {sev!r} vs {prev!r}"
            )
        self._settled_history[inst_id] = sev

        if inst_id in self._archived_ids:
            return
        rec = self._managed_by_id.get(inst_id)
        if rec is None:
            if not self.catalog.has_instrument(inst_id):
                raise SettlementError(f"SettlementEvent references unknown instrument {inst_id!r}")
            return
        if rec.status == InstrumentStatus.ARCHIVED or rec.data is None:
            return
        if rec.status in (InstrumentStatus.WARMING, InstrumentStatus.ACTIVE):
            self._enter_draining(rec, at=t, reason="settlement_due")
        rec.order_entry_closed = True
        self._expire_open_orders_for_data(rec.data, t)
        self._drain_broker_notifications_to_strategy()

        opt_type = rec.meta.option_type
        strike = float(rec.meta.strike)
        mult = float(rec.meta.multiplier)
        if rec.meta.asset_class == AssetClass.OPTION:
            if opt_type not in (OptionType.CALL, OptionType.PUT):
                raise SettlementError(
                    f"Option {inst_id!r} missing valid option_type for settlement"
                )
            if not math.isfinite(strike) or mult <= 0.0:
                raise SettlementError(
                    f"Option {inst_id!r} has invalid strike={strike!r} or multiplier={mult!r}"
                )

        if opt_type == OptionType.CALL:
            payoff_unit = max(0.0, s_px - strike)
        elif opt_type == OptionType.PUT:
            payoff_unit = max(0.0, strike - s_px)
        else:
            payoff_unit = max(0.0, s_px)

        settled_long, settled_short = self._assert_independent_long_short_leg_parity(
            rec, stage="pre_settlement"
        )
        comminfo = self.broker.getcommissioninfo(rec.data)

        def _calc_leg_comm(leg_abs_size: float) -> float:
            if leg_abs_size <= _EPS:
                return 0.0
            if sev.settle_commission_per_contract > 0.0:
                return leg_abs_size * float(sev.settle_commission_per_contract)
            if isinstance(comminfo, BacktestOptionCommInfo):
                return float(comminfo.getcommission(leg_abs_size, payoff_unit, role="settle"))
            return 0.0

        long_gross = settled_long * payoff_unit * mult
        short_gross = -settled_short * payoff_unit * mult
        long_comm = _calc_leg_comm(settled_long)
        short_comm = _calc_leg_comm(settled_short)
        gross_delta = long_gross + short_gross
        settle_comm = long_comm + short_comm
        net_delta = gross_delta - settle_comm

        res_map = self.broker._reserved_option_margin  # pylint: disable=protected-access
        released_margin = float(res_map.pop(rec.data, 0.0)) + float(
            res_map.pop((rec.data, POSITION_SIDE_SHORT), 0.0)
        )

        closed_refs: Tuple[int, ...] = ()
        if settled_long > _EPS or settled_short > _EPS or released_margin > _EPS:
            self.broker._cash += net_delta  # pylint: disable=protected-access
            self.broker.positions.pop(rec.data, None)
            self.broker.long_positions.pop(rec.data, None)
            self.broker.short_positions.pop(rec.data, None)
            self.broker._update_active_position_index(rec.data)  # pylint: disable=protected-access
            self.broker._get_value()  # pylint: disable=protected-access

            closed_refs = self._close_settled_strategy_trades(
                rec=rec,
                at_dt=t,
                payoff_unit=payoff_unit,
                multiplier=mult,
                settled_long=settled_long,
                settled_short=settled_short,
                long_comm=long_comm,
                short_comm=short_comm,
            )

        self._assert_independent_long_short_leg_parity(rec, stage="post_settlement")
        self._leg_locked_tradeid.pop(inst_id, None)
        self._leg_locked_tradeid.pop((inst_id, POSITION_SIDE_LONG), None)
        self._leg_locked_tradeid.pop((inst_id, POSITION_SIDE_SHORT), None)

        outcome = SettlementOutcome(
            instrument_id=inst_id,
            at=float(t),
            settled_long_size=settled_long,
            settled_short_size=settled_short,
            payoff_per_unit=payoff_unit,
            gross_cash_delta=gross_delta,
            settle_commission=settle_comm,
            net_cash_delta=net_delta,
            released_margin=released_margin,
            closed_trade_refs=closed_refs,
        )
        archive_mgr = getattr(self.cerebro, "_active_history_writer", None)
        if archive_mgr is not None:
            opt_str = rec.meta.option_type.value if rec.meta.option_type is not None else ""
            archive_mgr.record_settlement(
                settlement_id=f"{self.run_id}:settle:{inst_id}",
                instrument_id=inst_id,
                at=float(t),
                underlying_price=s_px,
                strike=strike,
                option_type=opt_str,
                multiplier=mult,
                outcome=outcome,
            )
        rec.settled = True
        self._enqueue_lifecycle_event(
            instrument_id=inst_id,
            from_state=rec.status,
            to_state=rec.status,
            at=t,
            reason="cash_settlement_completed",
            settlement=outcome,
        )

    def _close_settled_strategy_trades(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        *,
        rec: ManagedInstrumentRecord,
        at_dt: float,
        payoff_unit: float,
        multiplier: float,
        settled_long: float,
        settled_short: float,
        long_comm: float,
        short_comm: float,
    ) -> Tuple[int, ...]:
        by_key = self.strat._trades.get(rec.data)  # pylint: disable=protected-access
        if not by_key:
            return ()
        closed_refs: List[int] = []
        archive_mgr = getattr(self.cerebro, "_active_history_writer", None)
        for _tkey, trade_list in by_key.items():
            for tr in trade_list:
                if tr.status == Trade.Open and tr.size != 0:
                    old_size = float(tr.size)
                    tr_abs = abs(old_size)
                    if old_size > 0 and settled_long > _EPS:
                        tr_comm = long_comm * (tr_abs / settled_long)
                    elif old_size < 0 and settled_short > _EPS:
                        tr_comm = short_comm * (tr_abs / settled_short)
                    else:
                        tr_comm = 0.0
                    pnl = old_size * (payoff_unit - float(tr.price)) * multiplier
                    tr.size = 0.0
                    tr.value = 0.0
                    tr.pnl += pnl
                    tr.commission += tr_comm
                    tr.pnlcomm = tr.pnl - tr.commission
                    tr.isopen = False
                    tr.justopened = False
                    tr.isclosed = True
                    tr.status = Trade.Closed
                    tr.dtclose = float(at_dt)
                    tr.barclose = len(self.strat)
                    tr.barlen = max(0, tr.barclose - tr.baropen)
                    if tr.historyon:
                        histentry = TradeHistory(
                            tr.status,
                            float(at_dt),
                            tr.barlen,
                            tr.size,
                            tr.price,
                            tr.value,
                            tr.pnl,
                            tr.pnlcomm,
                            getattr(rec.data, "_tz", None),
                        )
                        histentry.doupdate(None, -old_size, payoff_unit, tr_comm)
                        tr.history.append(histentry)
                    if archive_mgr is not None:
                        tr._archive_last_event_seq = (  # pylint: disable=protected-access
                            archive_mgr.record_trade_transition(
                                strategy=self.strat,
                                trade=tr,
                                order=None,
                                bit_seq=None,
                                closed_via_settlement=True,
                            )
                        )
                    closed_refs.append(int(tr.ref))
                    self.strat._tradespending.append(  # pylint: disable=protected-access
                        notification_copy(tr)
                    )
        return tuple(closed_refs)

    def _stage5_advance_notify_and_decide(  # pylint: disable=too-many-branches,protected-access
        self, t: float, has_any_market_bar: bool, any_fixed_bar: bool, runstrats: List[Any]
    ) -> int:
        strat = self.strat
        minperstatus = 1

        if has_any_market_bar:
            _advance_strategy_datetime_line(strat, t)

            if any_fixed_bar:
                for la_data in getattr(strat, "_lineaction_datas", ()) or ():
                    la_clk = _line_like_source_clock(la_data) or getattr(la_data, "_clock", None)
                    if la_clk is None or len(la_clk) > len(la_data):
                        la_data._next()  # pylint: disable=protected-access

                for ind in strat._lineiterators[
                    LineIterator.IndType
                ]:  # pylint: disable=protected-access
                    sec_clk = getattr(ind, "_resolved_secondary_clock", None)
                    raw_clk = sec_clk if sec_clk is not None else getattr(ind, "_clock", None)
                    resolved_clk = _line_like_source_clock(raw_clk) or raw_clk
                    if resolved_clk is None or len(resolved_clk) > len(ind):
                        ind._next()  # pylint: disable=protected-access

                for (
                    la,
                    clk,
                ) in strat._get_strategy_next_lineactions():  # pylint: disable=protected-access
                    resolved_clk = _line_like_source_clock(la) or clk
                    if resolved_clk is None or len(resolved_clk) > len(la):
                        la._next()  # pylint: disable=protected-access

            for inst_id in self._scheduled_ids:
                rec = self._managed_by_id[inst_id]
                if rec.data.has_fresh_bar_at_step:
                    rec.scope.advance_one_bar()

        for inst_id in list(self._scheduled_ids):
            rec = self._managed_by_id[inst_id]
            if rec.status != InstrumentStatus.WARMING:
                continue
            cutoff = rec.meta.order_cutoff_at
            if cutoff is not None and t >= coerce_timestamp_num(cutoff, "order_cutoff_at") - _EPS:
                self._enter_draining(rec, at=t, reason="order_cutoff_at")
            elif rec.scope.is_ready():
                rec.status = InstrumentStatus.ACTIVE
                self._active_index.add_active(rec.meta, rec.data)
                self._enqueue_lifecycle_event(
                    instrument_id=inst_id,
                    from_state=InstrumentStatus.WARMING,
                    to_state=InstrumentStatus.ACTIVE,
                    at=t,
                    reason="minperiod_ready",
                )

        self._frozen_active_datas = self._active_index.get_active_datas_tuple()

        if has_any_market_bar:
            strat._notify()  # pylint: disable=protected-access
        else:
            if (
                strat._orderspending  # pylint: disable=protected-access
                or strat._tradespending  # pylint: disable=protected-access
                or self._pending_data_events
            ):
                self._deliver_pure_event_notifications(strat)

        if self.cerebro._event_stop:  # pylint: disable=protected-access
            return minperstatus

        if has_any_market_bar:
            if self.cerebro._timers:  # pylint: disable=protected-access
                self.cerebro._check_timers(
                    runstrats, t, cheat=False
                )  # pylint: disable=protected-access
            minperstatus = strat._getminperstatus()  # pylint: disable=protected-access
            if minperstatus < 0:
                strat._factor_run_callback(strat.next, "next")  # pylint: disable=protected-access
            elif minperstatus == 0:
                if not self._nextstart_delivered:
                    self._nextstart_delivered = True
                    strat._factor_run_callback(
                        strat.nextstart, "next"
                    )  # pylint: disable=protected-access
                else:
                    minperstatus = -1
                    object.__setattr__(strat, "_minperstatus", -1)
                    strat._factor_run_callback(
                        strat.next, "next"
                    )  # pylint: disable=protected-access
            else:
                strat._factor_run_callback(
                    strat.prenext, "next"
                )  # pylint: disable=protected-access

        return minperstatus

    def _deliver_pure_event_notifications(self, strat: Any) -> None:
        archive_mgr = getattr(self.cerebro, "_active_history_writer", None)
        all_analyzers = list(strat.analyzers) + list(
            strat._slave_analyzers  # pylint: disable=protected-access
        )

        def _deliver_ord(raw_ord: Any) -> None:
            ord_view = order_notification_view(raw_ord)
            if ord_view.exectype != ord_view.Historical or ord_view.histnotify:
                strat.notify_order(ord_view)
            for analyzer in all_analyzers:
                analyzer._notify_order(ord_view)  # pylint: disable=protected-access
            strat._notify_order_to_observers(ord_view)  # pylint: disable=protected-access

        spilled_buf: List[Any] = []
        for item in strat._orderspending:  # pylint: disable=protected-access
            if archive_mgr is not None and item.__class__.__name__ == "_SpilledNotifRef":
                spilled_buf.append(item)
                continue
            if spilled_buf and archive_mgr is not None:
                for rep in archive_mgr.reconstruct_spilled_microbatches(
                    spilled_buf, strategy=strat, broker=self.broker
                ):
                    _deliver_ord(rep)
                spilled_buf.clear()
            if archive_mgr is not None:
                archive_mgr.on_callback_delivery_check(item)
            _deliver_ord(item)
        if spilled_buf and archive_mgr is not None:
            for rep in archive_mgr.reconstruct_spilled_microbatches(
                spilled_buf, strategy=strat, broker=self.broker
            ):
                _deliver_ord(rep)
            spilled_buf.clear()

        for trade in strat._tradespending:  # pylint: disable=protected-access
            unknown_econ = not all(availability(trade))
            t_view = notification_copy(trade) if unknown_econ else trade
            strat.notify_trade(t_view)
            for analyzer in all_analyzers:
                analyzer._notify_trade(t_view)  # pylint: disable=protected-access
            strat._notify_trade_to_observers(t_view)  # pylint: disable=protected-access

        self.deliver_pending_data_events(strat)

    def _stage6_post_step_commit_and_reclaim(
        self, t: float, has_any_market_bar: bool, minperstatus: int
    ) -> None:
        strat = self.strat
        if has_any_market_bar:
            if strat.analyzers:
                strat._next_analyzers(minperstatus)  # pylint: disable=protected-access
            if strat.stats.items:
                strat._next_observers(minperstatus)  # pylint: disable=protected-access

        if strat._orderspending or strat._tradespending:  # pylint: disable=protected-access
            strat.clear()

        for inst_id in sorted(self._draining_ids):
            rec = self._managed_by_id[inst_id]
            self._try_archive_draining_record(rec, t)

        if self._pending_data_events:
            self.deliver_pending_data_events(strat)

    def _has_open_orders_for_data(self, data: Any) -> bool:
        for queue in (
            self.broker.submitted,
            self.broker.pending,
            self.broker._toactivate,  # pylint: disable=protected-access
        ):
            for order in queue:
                if order is not None and order.data is data and order.alive():
                    return True
        return False

    def _has_nonzero_broker_position(self, data: Any) -> bool:
        b_long, b_short = self._broker_long_short_sizes(data)
        return (b_long > _EPS) or (b_short > _EPS)

    def _has_open_strategy_trades(self, data: Any) -> bool:
        t_long, t_short = self._open_trade_long_short_sizes(data)
        return (t_long > _EPS) or (t_short > _EPS)

    def _try_archive_draining_record(  # pylint: disable=too-many-branches,too-many-statements
        self, rec: ManagedInstrumentRecord, t: float
    ) -> None:
        inst_id = rec.instrument_id
        data = rec.data

        if (
            not rec.never_activated
            and rec.meta.last_trade_at is not None
            and t < coerce_timestamp_num(rec.meta.last_trade_at, "last_trade_at") - _EPS
        ):
            return

        if self._has_open_orders_for_data(data):
            return

        if self._settlement_cursor.has_pending_for(inst_id, after_dt=t):
            return

        self._assert_independent_long_short_leg_parity(rec, stage="archive_checkpoint")
        has_pos = self._has_nonzero_broker_position(data)
        has_open_trade = self._has_open_strategy_trades(data)
        if has_pos or has_open_trade:
            if self.retirement_policy.require_zero_position_without_settlement:
                raise SettlementError(
                    f"Instrument {inst_id!r} reached terminal retirement at {t:.8f} with "
                    f"unsettled position (broker_pos={has_pos}, open_trade={has_open_trade})"
                )
            return

        archive_mgr = getattr(self.cerebro, "_active_history_writer", None)
        if archive_mgr is not None and archive_mgr.pending_flush_rows > 0:
            archive_mgr.flush_pending_batch()

        sh_map = self._archived_shell_weakrefs
        sh_map[inst_id] = weakref.ref(data, lambda _w, k=inst_id, m=sh_map: m.pop(k, None))
        rec.scope.clear_all()
        release_fn = getattr(self.feed_factory, "release_feed", None)
        if callable(release_fn):
            release_fn(data)
        else:
            data.stop()
        rec.source_closed = True

        reason = "never_activated_cutoff" if rec.never_activated else "retired_and_archived"
        data._seal_archived(archived_at=t, reason=reason)  # pylint: disable=protected-access

        for leg_k in (
            inst_id,
            (inst_id, POSITION_SIDE_LONG),
            (inst_id, POSITION_SIDE_SHORT),
        ):
            self._leg_locked_tradeid.pop(leg_k, None)
            self._live_leg_orders.pop(leg_k, None)

        if archive_mgr is not None:
            archive_mgr.reclaim_committed(strategy=self.strat, broker=self.broker)
            if not self._has_open_strategy_trades(data):
                self.strat._trades.pop(data, None)  # pylint: disable=protected-access

        self.broker.positions.pop(data, None)
        self.broker.long_positions.pop(data, None)
        self.broker.short_positions.pop(data, None)
        self.broker._active_position_datas.discard(data)  # pylint: disable=protected-access
        self.broker._reserved_option_margin.pop(data, None)  # pylint: disable=protected-access
        self.broker._reserved_option_margin.pop(  # pylint: disable=protected-access
            (data, POSITION_SIDE_SHORT), None
        )
        self.broker.d_credit.pop(data, None)
        self.broker.d_credit.pop((data, POSITION_SIDE_LONG), None)
        self.broker.d_credit.pop((data, POSITION_SIDE_SHORT), None)

        if (
            inst_id in self.broker.comminfo
            and inst_id != rec.meta.commission_template_key
            and inst_id not in _ASSET_CLASS_VALUES
        ):
            self.broker.comminfo.pop(inst_id, None)

        rec.status = InstrumentStatus.ARCHIVED
        rec.archived_at = t
        rec.archived_reason = reason
        self._draining_ids.discard(inst_id)
        pos = bisect.bisect_left(self._scheduled_ids, inst_id)
        if pos < len(self._scheduled_ids) and self._scheduled_ids[pos] == inst_id:
            self._scheduled_ids.pop(pos)

        self._managed_by_data_id.pop(id(data), None)
        self._managed_by_id.pop(inst_id, None)
        self._archived_ids.add(inst_id)
        rec.data = None
        rec.meta = cast(Any, None)
        rec.cursor = cast(Any, None)
        rec.scope = cast(Any, None)

        self._enqueue_lifecycle_event(
            instrument_id=inst_id,
            from_state=InstrumentStatus.DRAINING,
            to_state=InstrumentStatus.ARCHIVED,
            at=t,
            reason=reason,
        )


def run_dynamic_universe_loop(cerebro: Any, runstrats: List[Any]) -> None:
    """Entry point invoked from RunNextMixin._runnext when _dynamic_universe_config is active."""
    if len(runstrats) != 1:
        raise DynamicModeConfigurationError(
            f"Dynamic Data mode requires exactly 1 Strategy, got {len(runstrats)}"
        )
    cfg = getattr(cerebro, "_dynamic_universe_config", None)
    if not isinstance(cfg, DynamicUniverseConfig):
        raise DynamicModeConfigurationError("Missing DynamicUniverseConfig on Cerebro")
    engine = DynamicUniverseEngine(cerebro, runstrats[0], cfg)
    engine.run_loop(runstrats)
