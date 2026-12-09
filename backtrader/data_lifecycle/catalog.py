"""Compact columnar InstrumentCatalog, dual-view visibility, calendars, and active index."""

from __future__ import annotations

import array
import bisect
import datetime
import math
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple, Union

from ..utils import date2num, num2date
from .errors import DynamicDataLifecycleError, UnknownInstrumentError
from .types import (
    AssetClass,
    InstrumentMetadata,
    OptionType,
    SourceLayout,
    SourceLocator,
    TermsAmendment,
    TimestampInput,
    coerce_timestamp_num,
)

EVENT_KIND_ACTIVATE: int = 1
EVENT_KIND_AMEND_EFFECTIVE: int = 2
EVENT_KIND_ORDER_CUTOFF: int = 3
EVENT_KIND_LAST_TRADE: int = 4

_ASSET_TO_CODE: Dict[AssetClass, int] = {
    AssetClass.STOCK: 1,
    AssetClass.FUTURES: 2,
    AssetClass.OPTION: 3,
    AssetClass.INDEX: 4,
    AssetClass.OTHER: 5,
}
_CODE_TO_ASSET: Dict[int, AssetClass] = {v: k for k, v in _ASSET_TO_CODE.items()}

_OPT_TO_CODE: Dict[Optional[OptionType], int] = {
    None: 0,
    OptionType.CALL: 1,
    OptionType.PUT: 2,
}
_CODE_TO_OPT: Dict[int, Optional[OptionType]] = {v: k for k, v in _OPT_TO_CODE.items()}

_LAYOUT_TO_CODE: Dict[Optional[SourceLayout], int] = {
    None: 0,
    SourceLayout.SINGLE_FILE: 1,
    SourceLayout.SHARD_BYTE_RANGE: 2,
    SourceLayout.CUSTOM: 3,
}
_CODE_TO_LAYOUT: Dict[int, Optional[SourceLayout]] = {v: k for k, v in _LAYOUT_TO_CODE.items()}


def _num_or_nan(val: Optional[float]) -> float:
    return float("nan") if val is None else float(val)


def _opt_from_nan(val: float) -> Optional[float]:
    return None if math.isnan(val) else float(val)


@dataclass(frozen=True, slots=True)
class CatalogLifecycleEvent:
    """Internal engine-scheduled lifecycle event popped from pre-sorted arrays."""

    at: float
    kind: int
    instrument_id: str
    row_index: int
    amendment_index: int = -1


class SessionTradingDayResolver:
    """Resolves exchange timestamps (including cross-midnight night sessions) to trading_day.

    When backed by ``ExchangeSessionCalendar`` (duck-typed on ``product_days`` and
    ``trading_days`` so optional ``bt_api_calendar`` is not required unless loaded),
    night-session bars (e.g., Friday 21:00+08:00 or Saturday 01:00+08:00) map strictly
    through explicit ``SessionWindow`` intervals to their authoritative ``trading_day``
    rather than natural calendar dates.
    """

    def __init__(self, calendar: Any = None, *, default_utc_offset_hours: int = 0) -> None:
        self._calendar = calendar
        self._default_tz = datetime.timezone(datetime.timedelta(hours=default_utc_offset_hours))
        self._windows_by_product: Dict[str, Tuple[Tuple[float, float, datetime.date], ...]] = {}
        self._all_windows: Tuple[Tuple[float, float, datetime.date], ...] = ()
        self._has_exchange_session_cal = False
        self._evidence_mode = getattr(calendar, "evidence_mode", "regular_calendar")
        if calendar is not None and hasattr(calendar, "product_days"):
            self._index_exchange_session_calendar(calendar)

    @property
    def evidence_mode(self) -> str:
        """Return the underlying calendar evidence mode."""
        return str(self._evidence_mode)

    def _index_exchange_session_calendar(self, calendar: Any) -> None:
        by_prod: Dict[str, List[Tuple[float, float, datetime.date]]] = {}
        all_win: List[Tuple[float, float, datetime.date]] = []
        for row in getattr(calendar, "product_days", ()):
            product = getattr(row, "product", None)
            prod_id = str(getattr(product, "product_id", ""))
            t_day: datetime.date = row.trading_day
            for win in getattr(row, "windows", ()):
                start_utc = win.start.astimezone(datetime.timezone.utc).replace(tzinfo=None)
                end_utc = win.end.astimezone(datetime.timezone.utc).replace(tzinfo=None)
                s_num = float(date2num(start_utc))
                e_num = float(date2num(end_utc))
                entry = (s_num, e_num, t_day)
                by_prod.setdefault(prod_id, []).append(entry)
                all_win.append(entry)
        for prod_id, items in by_prod.items():
            items.sort(key=lambda x: (x[0], x[1]))
            self._windows_by_product[prod_id] = tuple(items)
        all_win.sort(key=lambda x: (x[0], x[1]))
        self._all_windows = tuple(all_win)
        self._has_exchange_session_cal = True

    def resolve_trading_day(
        self,
        ts: TimestampInput,
        *,
        product_id: str = "",
        strict: bool = True,
    ) -> datetime.date:
        """Resolve an aware/naive timestamp or float ordinal to trading_day."""
        dt_num = coerce_timestamp_num(ts, "timestamp")
        if self._has_exchange_session_cal:
            candidates = (
                self._windows_by_product.get(product_id, ()) if product_id else self._all_windows
            )
            eps = 1e-9
            # Binary search by window end or scan near bisect point
            idx = bisect.bisect_left(candidates, (dt_num + eps, float("inf"), datetime.date.max))
            for pos in range(max(0, idx - 4), min(len(candidates), idx + 2)):
                s_num, e_num, t_day = candidates[pos]
                if (s_num - eps) <= dt_num <= (e_num + eps):
                    return t_day
            if strict:
                raise DynamicDataLifecycleError(
                    f"Timestamp ordinal {dt_num:.8f} (product={product_id!r}) falls outside "
                    "declared ExchangeSessionCalendar windows"
                )
        dt_naive: datetime.datetime = num2date(dt_num)
        dt_utc = dt_naive.replace(tzinfo=datetime.timezone.utc)
        return dt_utc.astimezone(self._default_tz).date()


class InstrumentCatalog:  # pylint: disable=too-many-instance-attributes
    """Memory-compact columnar catalog for up to 100,000+ dynamic instruments.

    Stores validated metadata in typed ``array`` columns and an interned string
    pool (keeping 100k contracts + static event arrays under ~35 MiB, well within
    the 128 MiB budget), while enforcing ``known_at <= t`` and ``effective_at <= t``
    dual-view isolation and permutation-invariant canonical sorting.
    """

    def __init__(  # pylint: disable=too-many-locals,too-many-branches,too-many-statements
        self,
        instruments: Iterable[InstrumentMetadata],
        *,
        amendments: Iterable[TermsAmendment] = (),
        calendars: Optional[Mapping[str, Any]] = None,
    ) -> None:
        self.full_scan_count: int = 0
        self._str_pool: List[str] = [""]
        self._str_to_idx: Dict[str, int] = {"": 0}

        unsorted_ids: List[str] = []
        u_symbol = array.array("I")
        u_venue = array.array("I")
        u_underlying = array.array("I")
        u_expiry_ym = array.array("I")
        u_settlement_rule = array.array("I")
        u_tz = array.array("I")
        u_cal = array.array("I")
        u_comm_key = array.array("I")
        u_input_sha = array.array("I")
        u_src_path = array.array("I")
        u_src_sha = array.array("I")

        u_asset = array.array("B")
        u_opt = array.array("B")
        u_src_layout = array.array("B")
        u_src_header = array.array("B")

        u_known_at = array.array("d")
        u_effective_at = array.array("d")
        u_activation_at = array.array("d")
        u_order_cutoff_at = array.array("d")
        u_last_trade_at = array.array("d")
        u_expiry_at = array.array("d")
        u_warmup_start_at = array.array("d")
        u_strike = array.array("d")
        u_multiplier = array.array("d")
        u_src_byte_start = array.array("q")
        u_src_byte_end = array.array("q")

        is_sorted = True
        prev_id = ""
        for meta in instruments:
            if not isinstance(meta, InstrumentMetadata):
                raise TypeError(
                    f"InstrumentCatalog requires InstrumentMetadata, got {type(meta).__name__}"
                )
            inst_id = meta.instrument_id
            if unsorted_ids and inst_id <= prev_id:
                is_sorted = False
            prev_id = inst_id
            unsorted_ids.append(inst_id)

            # Store 0 when symbol == instrument_id to avoid duplicating 100k unique strings
            u_symbol.append(0 if meta.symbol == inst_id else self._intern(meta.symbol))
            u_venue.append(self._intern(meta.venue))
            u_underlying.append(self._intern(meta.underlying_id))
            u_expiry_ym.append(self._intern(meta.expiry_ym))
            u_settlement_rule.append(self._intern(meta.settlement_rule))
            u_tz.append(self._intern(meta.timezone))
            u_cal.append(self._intern(meta.calendar_id))
            u_comm_key.append(self._intern(meta.commission_template_key))
            u_input_sha.append(self._intern(meta.input_version_sha256))

            asset_cls = AssetClass(meta.asset_class)
            opt_type = None if meta.option_type is None else OptionType(meta.option_type)
            u_asset.append(_ASSET_TO_CODE[asset_cls])
            u_opt.append(_OPT_TO_CODE[opt_type])

            u_known_at.append(coerce_timestamp_num(meta.known_at, "known_at"))
            u_effective_at.append(coerce_timestamp_num(meta.effective_at, "effective_at"))
            u_activation_at.append(coerce_timestamp_num(meta.activation_at, "activation_at"))
            u_order_cutoff_at.append(
                _num_or_nan(
                    None
                    if meta.order_cutoff_at is None
                    else coerce_timestamp_num(meta.order_cutoff_at, "order_cutoff_at")
                )
            )
            u_last_trade_at.append(
                _num_or_nan(
                    None
                    if meta.last_trade_at is None
                    else coerce_timestamp_num(meta.last_trade_at, "last_trade_at")
                )
            )
            u_expiry_at.append(
                _num_or_nan(
                    None
                    if meta.expiry_at is None
                    else coerce_timestamp_num(meta.expiry_at, "expiry_at")
                )
            )
            u_warmup_start_at.append(
                _num_or_nan(
                    None
                    if meta.warmup_start_at is None
                    else coerce_timestamp_num(meta.warmup_start_at, "warmup_start_at")
                )
            )
            u_strike.append(float(meta.strike))
            u_multiplier.append(float(meta.multiplier))

            if meta.source is not None:
                u_src_layout.append(_LAYOUT_TO_CODE[meta.source.layout])
                u_src_header.append(1 if meta.source.has_header else 0)
                u_src_path.append(self._intern(meta.source.path))
                u_src_sha.append(self._intern(meta.source.version_sha256))
                u_src_byte_start.append(int(meta.source.byte_start))
                u_src_byte_end.append(int(meta.source.byte_end))
            else:
                u_src_layout.append(0)
                u_src_header.append(0)
                u_src_path.append(0)
                u_src_sha.append(0)
                u_src_byte_start.append(0)
                u_src_byte_end.append(-1)

        # Release temporary string-intern lookup table once columnar ingestion finishes
        self._str_to_idx.clear()

        n = len(unsorted_ids)
        self._size: int = n
        if is_sorted:
            self._instrument_ids = unsorted_ids
            self._symbol_idx = u_symbol
            self._venue_idx = u_venue
            self._underlying_idx = u_underlying
            self._expiry_ym_idx = u_expiry_ym
            self._settlement_rule_idx = u_settlement_rule
            self._tz_idx = u_tz
            self._cal_idx = u_cal
            self._comm_key_idx = u_comm_key
            self._input_sha_idx = u_input_sha
            self._src_path_idx = u_src_path
            self._src_sha_idx = u_src_sha
            self._asset_code = u_asset
            self._opt_code = u_opt
            self._src_layout_code = u_src_layout
            self._src_header_flag = u_src_header
            self._known_at = u_known_at
            self._effective_at = u_effective_at
            self._activation_at = u_activation_at
            self._order_cutoff_at = u_order_cutoff_at
            self._last_trade_at = u_last_trade_at
            self._expiry_at = u_expiry_at
            self._warmup_start_at = u_warmup_start_at
            self._strike = u_strike
            self._multiplier = u_multiplier
            self._src_byte_start = u_src_byte_start
            self._src_byte_end = u_src_byte_end
        else:
            order = sorted(range(n), key=unsorted_ids.__getitem__)
            for pos in range(1, n):
                if unsorted_ids[order[pos]] == unsorted_ids[order[pos - 1]]:
                    raise ValueError(
                        f"Duplicate instrument_id in catalog: {unsorted_ids[order[pos]]!r}"
                    )
            self._instrument_ids = [unsorted_ids[i] for i in order]
            self._symbol_idx = array.array("I", (u_symbol[i] for i in order))
            self._venue_idx = array.array("I", (u_venue[i] for i in order))
            self._underlying_idx = array.array("I", (u_underlying[i] for i in order))
            self._expiry_ym_idx = array.array("I", (u_expiry_ym[i] for i in order))
            self._settlement_rule_idx = array.array("I", (u_settlement_rule[i] for i in order))
            self._tz_idx = array.array("I", (u_tz[i] for i in order))
            self._cal_idx = array.array("I", (u_cal[i] for i in order))
            self._comm_key_idx = array.array("I", (u_comm_key[i] for i in order))
            self._input_sha_idx = array.array("I", (u_input_sha[i] for i in order))
            self._src_path_idx = array.array("I", (u_src_path[i] for i in order))
            self._src_sha_idx = array.array("I", (u_src_sha[i] for i in order))
            self._asset_code = array.array("B", (u_asset[i] for i in order))
            self._opt_code = array.array("B", (u_opt[i] for i in order))
            self._src_layout_code = array.array("B", (u_src_layout[i] for i in order))
            self._src_header_flag = array.array("B", (u_src_header[i] for i in order))
            self._known_at = array.array("d", (u_known_at[i] for i in order))
            self._effective_at = array.array("d", (u_effective_at[i] for i in order))
            self._activation_at = array.array("d", (u_activation_at[i] for i in order))
            self._order_cutoff_at = array.array("d", (u_order_cutoff_at[i] for i in order))
            self._last_trade_at = array.array("d", (u_last_trade_at[i] for i in order))
            self._expiry_at = array.array("d", (u_expiry_at[i] for i in order))
            self._warmup_start_at = array.array("d", (u_warmup_start_at[i] for i in order))
            self._strike = array.array("d", (u_strike[i] for i in order))
            self._multiplier = array.array("d", (u_multiplier[i] for i in order))
            self._src_byte_start = array.array("q", (u_src_byte_start[i] for i in order))
            self._src_byte_end = array.array("q", (u_src_byte_end[i] for i in order))

        self._id_to_row: Dict[str, int] = {
            inst_id: idx for idx, inst_id in enumerate(self._instrument_ids)
        }

        self._amendments_by_row: Dict[int, Tuple[TermsAmendment, ...]] = {}
        self._all_amendments: List[Tuple[int, TermsAmendment]] = []
        grouped_amends: Dict[int, List[TermsAmendment]] = {}
        for amend in amendments:
            if not isinstance(amend, TermsAmendment):
                raise TypeError("amendments must contain TermsAmendment instances")
            row_idx = self._id_to_row.get(amend.instrument_id)
            if row_idx is None:
                raise UnknownInstrumentError(amend.instrument_id)
            grouped_amends.setdefault(row_idx, []).append(amend)
        for row_idx in sorted(grouped_amends):
            items = grouped_amends[row_idx]
            items.sort(
                key=lambda a: (
                    coerce_timestamp_num(a.effective_at, "effective_at"),
                    coerce_timestamp_num(a.known_at, "known_at"),
                )
            )
            self._amendments_by_row[row_idx] = tuple(items)
            for item in items:
                self._all_amendments.append((row_idx, item))

        self._calendars: Dict[str, SessionTradingDayResolver] = {}
        for cal_id, cal_obj in (calendars or {}).items():
            if isinstance(cal_obj, SessionTradingDayResolver):
                self._calendars[cal_id] = cal_obj
            else:
                self._calendars[cal_id] = SessionTradingDayResolver(cal_obj)

        # Build static pre-sorted columnar event index without allocating 300k Python tuples
        self._event_at = array.array("d")
        self._event_kind = array.array("B")
        self._event_row = array.array("I")
        self._event_amend_idx = array.array("i")
        self._build_static_event_index()

    def _intern(self, text: str) -> int:
        existing = self._str_to_idx.get(text)
        if existing is not None:
            return existing
        idx = len(self._str_pool)
        self._str_pool.append(text)
        self._str_to_idx[text] = idx
        return idx

    def _build_static_event_index(self) -> None:  # pylint: disable=too-many-branches
        # Emit raw events in strictly non-decreasing (kind, row_idx, amend_idx) order so
        # Python's stable Timsort on key=raw_at.__getitem__ yields canonical
        # (at, kind, row_idx, amend_idx) ordering with zero Python tuple allocations.
        raw_at = array.array("d")
        raw_kind = array.array("B")
        raw_row = array.array("I")
        raw_amend = array.array("i")

        amend_global_by_row: Dict[int, List[Tuple[int, TermsAmendment]]] = {}
        for amend_idx, (row_idx, amend) in enumerate(self._all_amendments):
            amend_global_by_row.setdefault(row_idx, []).append((amend_idx, amend))

        # Kind 1: EVENT_KIND_ACTIVATE
        for row_idx in range(self._size):
            raw_at.append(self._activation_at[row_idx])
            raw_kind.append(EVENT_KIND_ACTIVATE)
            raw_row.append(row_idx)
            raw_amend.append(-1)

        # Kind 2: EVENT_KIND_AMEND_EFFECTIVE (already ordered by row_idx, then amend_idx)
        for amend_idx, (row_idx, amend) in enumerate(self._all_amendments):
            raw_at.append(coerce_timestamp_num(amend.effective_at, "effective_at"))
            raw_kind.append(EVENT_KIND_AMEND_EFFECTIVE)
            raw_row.append(row_idx)
            raw_amend.append(amend_idx)

        # Kind 3: EVENT_KIND_ORDER_CUTOFF
        for row_idx in range(self._size):
            cutoff = self._order_cutoff_at[row_idx]
            if not math.isnan(cutoff):
                raw_at.append(cutoff)
                raw_kind.append(EVENT_KIND_ORDER_CUTOFF)
                raw_row.append(row_idx)
                raw_amend.append(-1)
            row_amends = amend_global_by_row.get(row_idx)
            if row_amends:
                for amend_idx, amend in row_amends:
                    if amend.order_cutoff_at is not None:
                        raw_at.append(
                            coerce_timestamp_num(amend.order_cutoff_at, "order_cutoff_at")
                        )
                        raw_kind.append(EVENT_KIND_ORDER_CUTOFF)
                        raw_row.append(row_idx)
                        raw_amend.append(amend_idx)

        # Kind 4: EVENT_KIND_LAST_TRADE
        for row_idx in range(self._size):
            last_trade = self._last_trade_at[row_idx]
            if not math.isnan(last_trade):
                raw_at.append(last_trade)
                raw_kind.append(EVENT_KIND_LAST_TRADE)
                raw_row.append(row_idx)
                raw_amend.append(-1)
            row_amends = amend_global_by_row.get(row_idx)
            if row_amends:
                for amend_idx, amend in row_amends:
                    if amend.last_trade_at is not None:
                        raw_at.append(coerce_timestamp_num(amend.last_trade_at, "last_trade_at"))
                        raw_kind.append(EVENT_KIND_LAST_TRADE)
                        raw_row.append(row_idx)
                        raw_amend.append(amend_idx)

        perm = list(range(len(raw_at)))
        perm.sort(key=raw_at.__getitem__)
        self._event_at = array.array("d", (raw_at[i] for i in perm))
        self._event_kind = array.array("B", (raw_kind[i] for i in perm))
        self._event_row = array.array("I", (raw_row[i] for i in perm))
        self._event_amend_idx = array.array("i", (raw_amend[i] for i in perm))

    def __len__(self) -> int:
        return self._size

    @property
    def event_count(self) -> int:
        """Total number of pre-sorted static lifecycle events."""
        return len(self._event_at)

    def new_event_cursor(self) -> "CatalogEventCursor":
        """Create a fresh per-run cursor over the static pre-sorted event arrays."""
        return CatalogEventCursor(self)

    def resolve_trading_day(
        self,
        instrument_id: str,
        ts: TimestampInput,
        *,
        strict: bool = True,
    ) -> datetime.date:
        """Resolve a timestamp's exchange trading_day using the instrument's calendar."""
        row_idx = self._id_to_row.get(instrument_id)
        if row_idx is None:
            raise UnknownInstrumentError(instrument_id)
        cal_id = self._str_pool[self._cal_idx[row_idx]]
        resolver = self._calendars.get(cal_id)
        if resolver is None:
            dt_num = coerce_timestamp_num(ts, "timestamp")
            dt_obj: datetime.datetime = num2date(dt_num)
            return dt_obj.date()
        sym_idx = self._symbol_idx[row_idx]
        sym_str = self._instrument_ids[row_idx] if sym_idx == 0 else self._str_pool[sym_idx]
        product_id = self._str_pool[self._underlying_idx[row_idx]] or sym_str
        return resolver.resolve_trading_day(ts, product_id=product_id, strict=strict)

    def is_known_at(self, instrument_id: str, at: TimestampInput) -> bool:
        """Strategy-view visibility check: True iff instrument exists and known_at <= at."""
        if not isinstance(instrument_id, str) or not instrument_id:
            return False
        row_idx = self._id_to_row.get(instrument_id)
        if row_idx is None:
            return False
        at_num = coerce_timestamp_num(at, "at")
        return self._known_at[row_idx] <= at_num + 1e-12

    def get_visible_metadata(
        self, instrument_id: str, at: TimestampInput
    ) -> Optional[InstrumentMetadata]:
        """Return strategy-visible InstrumentMetadata at time t, or None if unknown/unannounced.

        Applies only TermsAmendments satisfying both ``known_at <= t`` and ``effective_at <= t``.
        """
        at_num = coerce_timestamp_num(at, "at")
        row_idx = self._id_to_row.get(instrument_id)
        if row_idx is None or self._known_at[row_idx] > at_num + 1e-12:
            return None
        return self._materialize_row(row_idx, at_num=at_num)

    def _materialize_for_engine(
        self, row_idx: int, *, at_num: Optional[float] = None
    ) -> InstrumentMetadata:
        """Engine-internal O(1) row materialization for an activating or settling instrument."""
        return self._materialize_row(row_idx, at_num=at_num)

    def _materialize_row(
        self, row_idx: int, *, at_num: Optional[float] = None
    ) -> InstrumentMetadata:
        sp = self._str_pool
        layout = _CODE_TO_LAYOUT[self._src_layout_code[row_idx]]
        source: Optional[SourceLocator] = None
        if layout is not None:
            source = SourceLocator(
                layout=layout,
                path=sp[self._src_path_idx[row_idx]],
                byte_start=int(self._src_byte_start[row_idx]),
                byte_end=int(self._src_byte_end[row_idx]),
                has_header=bool(self._src_header_flag[row_idx]),
                version_sha256=sp[self._src_sha_idx[row_idx]],
            )

        multiplier = float(self._multiplier[row_idx])
        strike = float(self._strike[row_idx])
        cutoff = _opt_from_nan(self._order_cutoff_at[row_idx])
        last_trade = _opt_from_nan(self._last_trade_at[row_idx])
        settlement_rule = sp[self._settlement_rule_idx[row_idx]]

        amends = self._amendments_by_row.get(row_idx)
        if amends and at_num is not None:
            eps = 1e-12
            for amend in amends:
                k_at = coerce_timestamp_num(amend.known_at, "known_at")
                e_at = coerce_timestamp_num(amend.effective_at, "effective_at")
                if k_at <= at_num + eps and e_at <= at_num + eps:
                    if amend.multiplier is not None:
                        multiplier = float(amend.multiplier)
                    if amend.strike is not None:
                        strike = float(amend.strike)
                    if amend.order_cutoff_at is not None:
                        cutoff = coerce_timestamp_num(amend.order_cutoff_at, "order_cutoff_at")
                    if amend.last_trade_at is not None:
                        last_trade = coerce_timestamp_num(amend.last_trade_at, "last_trade_at")
                    if amend.settlement_rule is not None:
                        settlement_rule = amend.settlement_rule

        sym_idx = self._symbol_idx[row_idx]
        return InstrumentMetadata(
            instrument_id=self._instrument_ids[row_idx],
            symbol=self._instrument_ids[row_idx] if sym_idx == 0 else sp[sym_idx],
            venue=sp[self._venue_idx[row_idx]],
            asset_class=_CODE_TO_ASSET[self._asset_code[row_idx]],
            known_at=float(self._known_at[row_idx]),
            effective_at=float(self._effective_at[row_idx]),
            activation_at=float(self._activation_at[row_idx]),
            order_cutoff_at=cutoff,
            last_trade_at=last_trade,
            expiry_at=_opt_from_nan(self._expiry_at[row_idx]),
            underlying_id=sp[self._underlying_idx[row_idx]],
            expiry_ym=sp[self._expiry_ym_idx[row_idx]],
            option_type=_CODE_TO_OPT[self._opt_code[row_idx]],
            strike=strike,
            multiplier=multiplier,
            settlement_rule=settlement_rule,
            timezone=sp[self._tz_idx[row_idx]],
            calendar_id=sp[self._cal_idx[row_idx]],
            warmup_start_at=_opt_from_nan(self._warmup_start_at[row_idx]),
            commission_template_key=sp[self._comm_key_idx[row_idx]],
            source=source,
            input_version_sha256=sp[self._input_sha_idx[row_idx]],
        )


class CatalogEventCursor:
    """Per-run O(1) amortized cursor over InstrumentCatalog's static pre-sorted event arrays."""

    __slots__ = ("_catalog", "_pos", "_total")

    def __init__(self, catalog: InstrumentCatalog) -> None:
        self._catalog = catalog
        self._pos = 0
        self._total = catalog.event_count

    def peek_next_dt(self) -> Optional[float]:
        """Return timestamp of the next unconsumed catalog event, or None if exhausted."""
        if self._pos >= self._total:
            return None
        return float(self._catalog._event_at[self._pos])  # pylint: disable=protected-access

    def pop_due_events(self, at_dt: float) -> List[CatalogLifecycleEvent]:
        """Pop all lifecycle events with event_at <= at_dt in canonical deterministic order."""
        cat = self._catalog
        eps = 1e-12
        out: List[CatalogLifecycleEvent] = []
        # pylint: disable=protected-access
        while self._pos < self._total and cat._event_at[self._pos] <= at_dt + eps:
            idx = self._pos
            self._pos += 1
            row_idx = int(cat._event_row[idx])
            out.append(
                CatalogLifecycleEvent(
                    at=float(cat._event_at[idx]),
                    kind=int(cat._event_kind[idx]),
                    instrument_id=cat._instrument_ids[row_idx],
                    row_index=row_idx,
                    amendment_index=int(cat._event_amend_idx[idx]),
                )
            )
        return out


class ActiveInstrumentIndex:
    """Maintains ACTIVE dynamic Data feeds and sorted option-chain buckets with zero I/O."""

    def __init__(self) -> None:
        self._active_by_id: Dict[str, Tuple[InstrumentMetadata, Any]] = {}
        self._sorted_ids: List[str] = []
        self._cached_tuple: Optional[Tuple[Any, ...]] = ()
        self._by_asset: Dict[AssetClass, List[str]] = {}
        self._option_buckets: Dict[Tuple[str, str, OptionType], List[Tuple[float, str, Any]]] = {}

    def __len__(self) -> int:
        return len(self._active_by_id)

    def add_active(self, meta: InstrumentMetadata, data: Any) -> None:
        """Insert or update an ACTIVE dynamic Data feed in O(log A_bucket) time."""
        inst_id = meta.instrument_id
        if inst_id in self._active_by_id:
            self.remove_active(inst_id)
        self._active_by_id[inst_id] = (meta, data)
        bisect.insort(self._sorted_ids, inst_id)
        self._cached_tuple = None

        asset_cls = AssetClass(meta.asset_class)
        asset_list = self._by_asset.setdefault(asset_cls, [])
        bisect.insort(asset_list, inst_id)

        if asset_cls == AssetClass.OPTION and meta.option_type is not None:
            opt_type = OptionType(meta.option_type)
            bkey = (meta.underlying_id, meta.expiry_ym, opt_type)
            bucket = self._option_buckets.setdefault(bkey, [])
            entry = (float(meta.strike), inst_id, data)
            # Compare only (strike, inst_id) so DataBase never participates in tuple comparison
            keys_view = [(item[0], item[1]) for item in bucket]
            ins_pos = bisect.bisect_left(keys_view, (entry[0], entry[1]))
            bucket.insert(ins_pos, entry)

    def remove_active(self, instrument_id: str) -> None:
        """Remove an instrument exiting ACTIVE status."""
        existing = self._active_by_id.pop(instrument_id, None)
        if existing is None:
            return
        meta, _data = existing
        self._cached_tuple = None

        pos = bisect.bisect_left(self._sorted_ids, instrument_id)
        if pos < len(self._sorted_ids) and self._sorted_ids[pos] == instrument_id:
            self._sorted_ids.pop(pos)

        asset_cls = AssetClass(meta.asset_class)
        asset_list = self._by_asset.get(asset_cls)
        if asset_list:
            apos = bisect.bisect_left(asset_list, instrument_id)
            if apos < len(asset_list) and asset_list[apos] == instrument_id:
                asset_list.pop(apos)
            if not asset_list:
                self._by_asset.pop(asset_cls, None)

        if asset_cls == AssetClass.OPTION and meta.option_type is not None:
            opt_type = OptionType(meta.option_type)
            bkey = (meta.underlying_id, meta.expiry_ym, opt_type)
            bucket = self._option_buckets.get(bkey)
            if bucket:
                target = (float(meta.strike), instrument_id)
                keys_view = [(item[0], item[1]) for item in bucket]
                bpos = bisect.bisect_left(keys_view, target)
                if bpos < len(bucket) and (bucket[bpos][0], bucket[bpos][1]) == target:
                    bucket.pop(bpos)
                if not bucket:
                    self._option_buckets.pop(bkey, None)

    def get_active_data(self, instrument_id: str) -> Optional[Any]:
        """O(1) active Data lookup without I/O or lazy activation."""
        entry = self._active_by_id.get(instrument_id)
        return None if entry is None else entry[1]

    def get_active_datas_tuple(self) -> Tuple[Any, ...]:
        """Return immutable tuple of ACTIVE Data feeds sorted by instrument_id."""
        if self._cached_tuple is None:
            self._cached_tuple = tuple(
                self._active_by_id[inst_id][1] for inst_id in self._sorted_ids
            )
        return self._cached_tuple

    def select_active_data(  # pylint: disable=too-many-branches
        self,
        *,
        asset_class: Optional[Union[AssetClass, str]] = None,
        underlying: Optional[str] = None,
        expiry_ym: Optional[str] = None,
        option_type: Optional[Union[OptionType, str]] = None,
        strike_min: Optional[float] = None,
        strike_max: Optional[float] = None,
    ) -> Tuple[Any, ...]:
        """Query active instruments or ordered option-chain buckets with zero catalog scans."""
        asset_filter = None if asset_class is None else AssetClass(asset_class)
        opt_filter = None if option_type is None else OptionType(option_type)

        # Fast path 1: exact or partial option-chain bucket lookup
        has_chain_dim = any(
            v is not None for v in (underlying, expiry_ym, opt_filter, strike_min, strike_max)
        )
        is_option_query = asset_filter == AssetClass.OPTION or any(
            v is not None for v in (opt_filter, strike_min, strike_max)
        )
        if asset_filter in (None, AssetClass.OPTION) and has_chain_dim and is_option_query:
            matched: List[Tuple[float, str, Any]] = []
            for (u_id, exp_ym, o_type), bucket in sorted(self._option_buckets.items()):
                if underlying is not None and u_id != underlying:
                    continue
                if expiry_ym is not None and exp_ym != expiry_ym:
                    continue
                if opt_filter is not None and o_type != opt_filter:
                    continue
                lo = 0
                hi = len(bucket)
                if strike_min is not None:
                    s_min = float(strike_min)
                    lo = bisect.bisect_left([item[0] for item in bucket], s_min)
                if strike_max is not None:
                    s_max = float(strike_max)
                    hi = bisect.bisect_right([item[0] for item in bucket], s_max)
                matched.extend(bucket[lo:hi])
            if underlying is not None and expiry_ym is not None and opt_filter is not None:
                return tuple(item[2] for item in matched)
            matched.sort(key=lambda item: (item[0], item[1]))
            return tuple(item[2] for item in matched)

        # Fast path 2: filter over active subset only (never full catalog)
        candidate_ids: Sequence[str] = (
            self._by_asset.get(asset_filter, ()) if asset_filter is not None else self._sorted_ids
        )
        out: List[Any] = []
        for inst_id in candidate_ids:
            meta, data = self._active_by_id[inst_id]
            if underlying is not None and meta.underlying_id != underlying:
                continue
            if expiry_ym is not None and meta.expiry_ym != expiry_ym:
                continue
            if opt_filter is not None and meta.option_type != opt_filter:
                continue
            if strike_min is not None and meta.strike < float(strike_min):
                continue
            if strike_max is not None and meta.strike > float(strike_max):
                continue
            out.append(data)
        return tuple(out)
