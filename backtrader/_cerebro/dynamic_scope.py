"""DynamicIndicatorScope (LineIterator) and _ScopedFixedLineView (Iteration 52 §6.1)."""

from __future__ import annotations

import array
import collections
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Set, Tuple

from .. import lineroot as _lineroot
from ..errors import CrossDynamicDependencyError, FixedWindowBudgetExceededError
from ..feed import AbstractDataBase
from ..linebuffer import LineActions, LineBuffer
from ..lineiterator import LineIterator
from ..lineroot import LineMultiple, LineRoot, LineSingle
from ..lineseries import Lines, LineSeries
from ..metabase import OwnerContext


def _resolve_target_minperiod(line_obj: Any) -> int:
    mp = int(getattr(line_obj, "_minperiod", 1) or 1)
    owner = getattr(line_obj, "_owner", None)
    if owner is not None:
        ref = getattr(owner, "_owner_ref", None)
        if ref is not None:
            mp = max(mp, int(getattr(ref, "_minperiod", 1) or 1))
        else:
            mp = max(mp, int(getattr(owner, "_minperiod", 1) or 1))
    return max(1, mp)


def _resolve_owning_feed_or_scope(  # pylint: disable=too-many-return-statements,too-many-branches
    obj: Any, _seen: Optional[Set[int]] = None
) -> Optional[Any]:
    """Walk line/indicator ownership graph to find owning DataBase or DynamicIndicatorScope."""
    if obj is None:
        return None
    if _seen is None:
        _seen = set()
    oid = id(obj)
    if oid in _seen:
        return None
    _seen.add(oid)

    if isinstance(obj, (AbstractDataBase, DynamicIndicatorScope)):
        return obj
    if isinstance(obj, (_ScopedFixedLineView, _ScopedFixedDataView)):
        return obj._scope  # pylint: disable=protected-access
    owning_feed = getattr(obj, "_owning_feed", None)
    if owning_feed is not None:
        return owning_feed

    for attr in ("_clock", "_owner", "_owner_ref"):
        nxt = getattr(obj, attr, None)
        if nxt is not None and nxt is not obj:
            found = _resolve_owning_feed_or_scope(nxt, _seen)
            if found is not None:
                return found

    datas = getattr(obj, "datas", None)
    if isinstance(datas, (list, tuple)):
        for d in datas:
            found = _resolve_owning_feed_or_scope(d, _seen)
            if found is not None:
                return found

    for op_attr in ("a", "b", "cond", "_parent_a", "_parent_b"):
        op_val = getattr(obj, op_attr, None)
        if op_val is not None:
            found = _resolve_owning_feed_or_scope(op_val, _seen)
            if found is not None:
                return found

    return None


class _ScopedFixedLineView(LineSingle):  # pylint: disable=too-many-instance-attributes
    """Read-only view over a shared fixed LineBuffer/LineActions inside DynamicIndicatorScope."""

    def __init__(
        self,
        target_line: Any,
        *,
        fixed_dt_line: Any,
        scope: "DynamicIndicatorScope",
    ) -> None:
        super().__init__()
        self._target_line = target_line
        self._fixed_dt_line = fixed_dt_line
        self._scope = scope
        self._clock = scope.dynamic_data
        self._owner = scope
        self._ltype = LineRoot.IndType
        self._opstage = 1
        self._target_minperiod = _resolve_target_minperiod(target_line)
        self._minperiod = 1
        self.lines = [self]
        self.bindings: List[Any] = []
        self._requested_lookback: int = 1
        self._is_indicator = True

    @property
    def requested_lookback(self) -> int:
        """Maximum lookback requested on this fixed view by downstream dynamic indicators."""
        return self._requested_lookback

    def is_fixed_source_ready(self) -> bool:
        """True iff underlying fixed source reached its minperiod at active offset."""
        offset = self._effective_offset()
        return (len(self._target_line) + offset) >= self._target_minperiod

    def _effective_offset(self) -> int:
        if not self._scope.warmup_active:
            return 0
        return self._scope.resolve_fixed_offset(self._fixed_dt_line)

    def __len__(self) -> int:
        offset = self._effective_offset()
        return max(0, len(self._target_line) + offset)

    def buflen(self) -> int:
        """Available buffer elements on the underlying fixed line."""
        return int(self._target_line.buflen())

    def minbuffer(self, size: int) -> None:
        """Record requested lookback locally without mutating or resetting the shared fixed line."""
        if size is not None:
            self._requested_lookback = max(self._requested_lookback, int(size))

    def qbuffer(self, savemem: int = 0) -> None:
        """No-op on shared fixed line."""
        _ = savemem

    def addbinding(self, binding: Any) -> None:
        """Track any binding attached through this view for exact identity removal on archive."""
        self.bindings.append(binding)
        self._scope.register_shared_binding(self._target_line, binding)
        binding.updateminperiod(self._minperiod)

    def _check_window_bounds(self, earliest_offset: int) -> Tuple[int, int]:
        tline = self._target_line
        cur_idx = int(tline._idx)  # pylint: disable=protected-access
        lencount = int(tline.lencount)
        if 0 < lencount <= cur_idx:
            cur_idx = lencount - 1
        if (lencount + earliest_offset) > 0 > (cur_idx + earliest_offset):
            retained = len(tline.array)
            raise FixedWindowBudgetExceededError(
                f"Instrument {self._scope.instrument_id!r} requested fixed lookback offset "
                f"{earliest_offset} beyond retained QBuffer window (retained={retained}, "
                f"lencount={lencount}, fixed_window_budget={self._scope.fixed_window_budget})"
            )
        return cur_idx, lencount

    def __getitem__(self, ago: int) -> float:
        ago_int = int(ago)
        if ago_int <= 0:
            self._requested_lookback = max(self._requested_lookback, abs(ago_int) + 1)
        eff_ago = self._effective_offset() + ago_int
        if eff_ago > 0:
            raise IndexError("Future positive offset access is forbidden on _ScopedFixedLineView")
        cur_idx, lencount = self._check_window_bounds(eff_ago)
        if cur_idx + eff_ago < 0 or (lencount + eff_ago) < self._target_minperiod:
            return float("nan")
        return float(self._target_line[eff_ago])

    def get(self, ago: int = 0, size: int = 1) -> Any:
        """Return historical slice aligned to current or Path-A warmup timestamp."""
        ago_int = int(ago)
        size_int = int(size)
        if size_int <= 0:
            return array.array("d")
        self._requested_lookback = max(self._requested_lookback, abs(ago_int) + size_int)
        eff_ago = self._effective_offset() + ago_int
        if eff_ago > 0:
            raise IndexError("Future positive offset slice is forbidden on _ScopedFixedLineView")
        earliest = eff_ago - size_int + 1
        cur_idx, lencount = self._check_window_bounds(earliest)
        if (
            cur_idx + earliest < 0
            or cur_idx + eff_ago < 0
            or (lencount + earliest) < self._target_minperiod
        ):
            return array.array("d")
        return self._target_line.get(ago=eff_ago, size=size_int)

    @property
    def array(self) -> Any:
        """Expose underlying buffer for read-only compatibility probes."""
        return self._target_line.array

    def __call__(self, ago: Optional[int] = None) -> Any:
        """Return current value when ago is None, or a delayed LineActions lookback."""
        if ago is None:
            return self[0]
        from ..linebuffer import LineDelay

        if int(ago) <= 0:
            self.minbuffer(abs(int(ago)) + 1)
        return LineDelay(self, int(ago))


class _ScopedFixedDataView(LineSeries):
    """Multi-line read-only view wrapping a fixed DataBase or multi-line fixed Indicator."""

    def __init__(
        self,
        target_series: Any,
        *,
        fixed_dt_line: Any,
        scope: "DynamicIndicatorScope",
    ) -> None:
        super().__init__()
        self._target_series = target_series
        self._fixed_dt_line = fixed_dt_line
        self._scope = scope
        self._clock = scope.dynamic_data
        self._owner = scope
        self._opstage = 1
        self._minperiod = 1
        self._name = getattr(target_series, "_name", "fixed_view")

        aliases: Tuple[str, ...] = ()
        if hasattr(target_series, "getlinealiases"):
            aliases = tuple(target_series.getlinealiases())
        elif hasattr(target_series.lines, "getlinealiases"):
            aliases = tuple(target_series.lines.getlinealiases())

        wrapped_lines: List[_ScopedFixedLineView] = []
        for idx, raw_line in enumerate(target_series.lines):
            view = scope.get_or_create_fixed_line_view(raw_line, fixed_dt_line=fixed_dt_line)
            wrapped_lines.append(view)
            if idx < len(aliases) and aliases[idx]:
                object.__setattr__(self, aliases[idx], view)

        lines_container = Lines()
        lines_container.lines = wrapped_lines
        object.__setattr__(lines_container, "_owner_ref", self)
        for idx, alias in enumerate(aliases):
            if alias and idx < len(wrapped_lines):
                object.__setattr__(lines_container, alias, wrapped_lines[idx])
        self.lines = lines_container

    def __len__(self) -> int:
        if self.lines.lines:
            return len(self.lines.lines[0])
        return 0

    def minbuffer(self, size: int) -> None:
        """Record requested lookback on wrapped line views without resetting fixed lines."""
        for view in self.lines.lines:
            view.minbuffer(size)

    def qbuffer(self, savemem: int = 0) -> None:
        """No-op on shared fixed lines."""
        _ = savemem


class DynamicIndicatorScope(LineIterator):  # pylint: disable=too-many-instance-attributes
    """Per-instrument isolated LineIterator subgraph scope (Iteration 52 §6.1)."""

    _ltype = None

    def __new__(cls, *args: Any, **kwargs: Any) -> "DynamicIndicatorScope":
        _ = (args, kwargs)
        instance = object.__new__(cls)
        instance._lineiterators = collections.defaultdict(list)
        instance._lineaction_datas = ()
        lines_obj = Lines()
        clock_line = LineBuffer()
        lines_obj.lines = [clock_line]
        object.__setattr__(lines_obj, "_owner_ref", instance)
        instance.lines = lines_obj
        return instance

    def __init__(  # pylint: disable=super-init-not-called
        self,
        *,
        strategy: Any,
        dynamic_data: Any,
        instrument_id: str,
        fixed_window_budget: int = 64,
    ) -> None:
        self.strategy = strategy
        self.dynamic_data = dynamic_data
        self.instrument_id = instrument_id
        self.fixed_window_budget = int(fixed_window_budget)
        self._owner = None
        self._ltype = None
        self._opstage = 1
        self._minperiod = 1
        self._idx = -1
        self._next_errors: List[Any] = []

        self.datas = [dynamic_data]
        self.ddatas = {dynamic_data: None}
        self.data = dynamic_data
        self.data0 = dynamic_data
        self._clock = dynamic_data
        self.dnames = {getattr(dynamic_data, "_name", instrument_id): dynamic_data}
        for dyn_ln in getattr(dynamic_data, "lines", ()):
            dyn_ln._owning_feed = dynamic_data  # pylint: disable=protected-access

        self.indicators_container: Any = {}
        self._top_lineactions: List[LineActions] = []
        self._fixed_line_views: Dict[int, _ScopedFixedLineView] = {}
        self._fixed_data_views: Dict[int, _ScopedFixedDataView] = {}
        self._shared_bindings: List[Tuple[Any, Any]] = []
        self._fixed_feed_ids: Set[int] = {id(d) for d in getattr(strategy, "datas", ())}
        self._fixed_line_to_dt: Dict[int, Any] = {}
        for fixed_d in getattr(strategy, "datas", ()):
            dt_ln = fixed_d.lines.datetime
            self._fixed_line_to_dt[id(fixed_d)] = dt_ln
            for ln in fixed_d.lines:
                self._fixed_line_to_dt[id(ln)] = dt_ln

        self.consumed_bars: int = 0
        self.warmup_active: bool = False
        self._warmup_dt_num: float = 0.0
        self._warmup_offset_cache: Dict[int, int] = {}

    def setminperiod(self, minperiod: int) -> None:
        self._minperiod = max(1, int(minperiod))

    def updateminperiod(self, minperiod: int) -> None:
        self._minperiod = max(self._minperiod, int(minperiod))

    def addminperiod(self, minperiod: int) -> None:
        self._minperiod += max(1, int(minperiod)) - 1

    def incminperiod(self, minperiod: int) -> None:
        self._minperiod = max(1, self._minperiod + int(minperiod))

    def __len__(self) -> int:
        return len(self.dynamic_data)

    def register_shared_binding(self, shared_line: Any, binding: Any) -> None:
        """Register a binding onto a shared line so archival teardown removes it by identity."""
        shared_line.bindings.append(binding)
        self._shared_bindings.append((shared_line, binding))

    def detach_shared_bindings(self) -> int:
        """Remove all bindings registered by this scope from shared lines using `is` identity."""
        removed = 0
        for shared_line, target_binding in self._shared_bindings:
            bindings = getattr(shared_line, "bindings", None)
            if isinstance(bindings, list) and bindings:
                before = len(bindings)
                bindings[:] = [b for b in bindings if b is not target_binding]
                removed += before - len(bindings)
        self._shared_bindings.clear()
        return removed

    def _resolve_fixed_dt_line(self, obj: Any) -> Optional[Any]:
        direct = self._fixed_line_to_dt.get(id(obj))
        if direct is not None:
            return direct
        owner = _resolve_owning_feed_or_scope(obj)
        if owner is not None and id(owner) in self._fixed_feed_ids:
            return owner.lines.datetime
        if getattr(self.strategy, "datas", None):
            return self.strategy.datas[0].lines.datetime
        return None

    def get_or_create_fixed_line_view(
        self, target_line: Any, *, fixed_dt_line: Optional[Any] = None
    ) -> _ScopedFixedLineView:
        """Return cached _ScopedFixedLineView for target_line within this scope."""
        lid = id(target_line)
        existing = self._fixed_line_views.get(lid)
        if existing is not None:
            return existing
        dt_line = fixed_dt_line or self._resolve_fixed_dt_line(target_line)
        view = _ScopedFixedLineView(target_line, fixed_dt_line=dt_line, scope=self)
        self._fixed_line_views[lid] = view
        return view

    def wrap_operand(self, obj: Any) -> Any:  # pylint: disable=too-many-return-statements
        """Validate operand ownership and wrap any shared fixed source in a read-only view."""
        if obj is None or isinstance(obj, (int, float, str, bytes, bool)):
            return obj
        if isinstance(obj, (_ScopedFixedLineView, _ScopedFixedDataView)):
            if obj._scope is not self:  # pylint: disable=protected-access
                raise CrossDynamicDependencyError(
                    f"Cross-dynamic indicator dependency between {self.instrument_id!r} "
                    f"and {obj._scope.instrument_id!r} is not supported"  # pylint: disable=protected-access
                )
            return obj

        if not isinstance(obj, LineRoot):
            return obj

        owner_root = _resolve_owning_feed_or_scope(obj)
        if owner_root is self or owner_root is self.dynamic_data:
            return obj

        if isinstance(owner_root, DynamicIndicatorScope) and owner_root is not self:
            raise CrossDynamicDependencyError(
                f"Cross-dynamic indicator dependency between {self.instrument_id!r} "
                f"and {owner_root.instrument_id!r} is not supported"
            )
        if getattr(owner_root, "_is_managed_dynamic_data", False) and (
            owner_root is not self.dynamic_data
        ):
            other_id = getattr(owner_root, "instrument_id", getattr(owner_root, "_name", "unknown"))
            raise CrossDynamicDependencyError(
                f"Cross-dynamic indicator dependency between {self.instrument_id!r} "
                f"and {other_id!r} is not supported"
            )

        dt_line = self._resolve_fixed_dt_line(obj)
        if isinstance(obj, LineSingle):
            return self.get_or_create_fixed_line_view(obj, fixed_dt_line=dt_line)
        if isinstance(obj, LineMultiple):
            did = id(obj)
            cached = self._fixed_data_views.get(did)
            if cached is None:
                cached = _ScopedFixedDataView(obj, fixed_dt_line=dt_line, scope=self)
                self._fixed_data_views[did] = cached
            return cached
        return obj

    @contextmanager
    def build_context(self) -> Iterator["DynamicIndicatorScope"]:
        """Activate isolated LineIterator OwnerContext and zero-overhead stage-1 build switch."""
        strat = self.strategy
        strat_dict = getattr(strat, "__dict__", None)
        had_strat_owner = isinstance(strat_dict, dict) and ("_owner" in strat_dict)
        prev_strat_owner = strat_dict.get("_owner") if isinstance(strat_dict, dict) else None
        strat_mp_before = (
            strat._minperiod,  # pylint: disable=protected-access
            getattr(strat, "_user_minperiod", None),
            list(getattr(strat, "_minperiods", ())),
        )
        strat_ind_count_before = len(
            strat._lineiterators.get(LineIterator.IndType, ())  # pylint: disable=protected-access
        )
        prev_active = _lineroot._DYNAMIC_BUILD_ACTIVE  # pylint: disable=protected-access
        prev_wrapper = _lineroot._DYNAMIC_OPERAND_WRAPPER  # pylint: disable=protected-access
        _lineroot._DYNAMIC_BUILD_ACTIVE = True  # pylint: disable=protected-access
        _lineroot._DYNAMIC_OPERAND_WRAPPER = self.wrap_operand  # pylint: disable=protected-access
        try:
            with OwnerContext.set_owner(self):
                yield self
        finally:
            _lineroot._DYNAMIC_BUILD_ACTIVE = prev_active  # pylint: disable=protected-access
            _lineroot._DYNAMIC_OPERAND_WRAPPER = prev_wrapper  # pylint: disable=protected-access
            if isinstance(strat_dict, dict):
                if had_strat_owner:
                    strat_dict["_owner"] = prev_strat_owner
                elif strat_dict.get("_owner") is self:
                    strat_dict.pop("_owner", None)

        strat_mp_after = (
            strat._minperiod,  # pylint: disable=protected-access
            getattr(strat, "_user_minperiod", None),
            list(getattr(strat, "_minperiods", ())),
        )
        strat_ind_count_after = len(
            strat._lineiterators.get(LineIterator.IndType, ())  # pylint: disable=protected-access
        )
        if strat_mp_after != strat_mp_before or strat_ind_count_after != strat_ind_count_before:
            raise AssertionError(
                f"DynamicIndicatorScope({self.instrument_id!r}) mutated Strategy period or "
                f"_lineiterators state: before=({strat_mp_before}, {strat_ind_count_before}), "
                f"after=({strat_mp_after}, {strat_ind_count_after})"
            )

    def _collect_top_lineactions(self, container: Any) -> Tuple[List[LineActions], Dict[int, int]]:
        from ..lineseries import LineSeriesStub

        registered_iters: Set[int] = set()
        all_registered_inds: List[Any] = []

        mark_stack: List[Any] = [self]
        while mark_stack:
            it = mark_stack.pop()
            iid = id(it)
            if iid in registered_iters:
                continue
            registered_iters.add(iid)
            if it is not self:
                all_registered_inds.append(it)
            for children in getattr(it, "_lineiterators", {}).values():
                mark_stack.extend(children)

        visited: Set[int] = set()
        ordered: List[LineActions] = []
        required_minbuffer: Dict[int, int] = {}

        def _is_constant_delay(la: LineActions) -> bool:
            return (
                la.__class__.__name__ == "_LineDelay"
                and getattr(la, "a", None).__class__.__name__ == "PseudoArray"
            )

        def _record_req(target: Any, req_size: int) -> None:
            if req_size <= 1 or target is None:
                return
            if isinstance(target, (_ScopedFixedLineView, _ScopedFixedDataView)):
                target.minbuffer(req_size)
            elif isinstance(target, LineActions) and not _is_constant_delay(target):
                tid = id(target)
                prev = required_minbuffer.get(tid, 1)
                if req_size > prev:
                    required_minbuffer[tid] = req_size

        def _visit(  # pylint: disable=too-many-return-statements,too-many-branches
            node: Any, consumer_req: int = 1
        ) -> None:
            if node is None:
                return
            if isinstance(node, LineSeriesStub):
                inner_lines = getattr(getattr(node, "lines", None), "lines", ())
                for inner in inner_lines:
                    _visit(inner, consumer_req)
                return
            if isinstance(node, (_ScopedFixedLineView, _ScopedFixedDataView)):
                if consumer_req > 1:
                    node.minbuffer(consumer_req)
                return

            nid = id(node)
            if isinstance(node, LineActions):
                if _is_constant_delay(node):
                    return
                _record_req(node, consumer_req)

            if nid in visited:
                if isinstance(node, LineActions):
                    own_req = max(
                        consumer_req,
                        required_minbuffer.get(nid, 1),
                        int(getattr(node, "_minperiod", 1) or 1),
                    )
                    delay_ago = getattr(node, "ago", None)
                    if isinstance(delay_ago, int) and delay_ago < 0:
                        _record_req(getattr(node, "a", None), own_req + abs(delay_ago))
                    else:
                        for attr in ("_parent_a", "_parent_b", "a", "b", "cond"):
                            _record_req(getattr(node, attr, None), own_req)
                return
            visited.add(nid)

            if isinstance(node, dict):
                for val in node.values():
                    _visit(val, consumer_req)
                return
            if isinstance(node, (list, tuple, set)):
                for item in node:
                    _visit(item, consumer_req)
                return
            if isinstance(node, LineActions):
                own_req = max(
                    consumer_req,
                    required_minbuffer.get(nid, 1),
                    int(getattr(node, "_minperiod", 1) or 1),
                )
                delay_ago = getattr(node, "ago", None)
                child_req = (
                    own_req + abs(delay_ago)
                    if (isinstance(delay_ago, int) and delay_ago < 0)
                    else own_req
                )
                for attr in ("_parent_a", "_parent_b", "a", "b", "cond"):
                    dep = getattr(node, attr, None)
                    if dep is not None:
                        _visit(dep, child_req)
                for dep in getattr(node, "args", ()):
                    _visit(dep, child_req)
                node._clock = self.dynamic_data  # pylint: disable=protected-access
                if nid not in registered_iters:
                    ordered.append(node)

        try:
            _visit(container, 1)
            for ind in all_registered_inds:
                ind_mp = max(1, int(getattr(ind, "_minperiod", 1) or 1))
                for d in getattr(ind, "datas", ()) or ():
                    _visit(d, ind_mp)
        finally:

            def _noop_visit(node: Any = None, consumer_req: int = 1) -> None:
                _ = (node, consumer_req)

            _visit = _noop_visit

        return ordered, required_minbuffer

    def finalize_build(self, indicators_container: Any, *, extra_warmup_bars: int = 0) -> None:
        """Deterministically stage, size QBuffers (extrasize=0), and verify fixed window budget."""
        self.indicators_container = indicators_container
        self._top_lineactions, la_req_map = self._collect_top_lineactions(indicators_container)

        self._periodrecalc()
        for la in self._top_lineactions:
            self.updateminperiod(int(getattr(la, "_minperiod", 1) or 1))

        self._pin_dynamic_clocks()
        self._stage2_local()

        dyn_lookback = max(2, int(self._minperiod))
        for line in self.dynamic_data.lines:
            line.qbuffer(savemem=1, extrasize=0)
            line.minbuffer(dyn_lookback)

        for ind in self._lineiterators[LineIterator.IndType]:
            ind.qbuffer(savemem=1)
        for la in self._top_lineactions:
            la.qbuffer(savemem=1)
            req_mb = max(
                2,
                int(getattr(la, "_minperiod", 1) or 1),
                la_req_map.get(id(la), 1),
            )
            la.minbuffer(req_mb)

        for line in self.dynamic_data.lines:
            if line.extrasize != 0:
                line.extrasize = 0
                line.lenmark = line.maxlen - 1
                line.reset()

        self.validate_fixed_window_budget(extra_warmup_bars=extra_warmup_bars)

    def _pin_dynamic_clocks(self) -> None:
        seen: Set[int] = set()
        pin_stack: List[Any] = list(self._lineiterators[LineIterator.IndType])
        while pin_stack:
            it = pin_stack.pop()
            iid = id(it)
            if iid in seen:
                continue
            seen.add(iid)
            it._clock = self.dynamic_data  # pylint: disable=protected-access
            pin_stack.extend(getattr(it, "_lineiterators", {}).get(LineIterator.IndType, ()))

    def _stage2_local(self) -> None:
        saved_guard = getattr(LineIterator, "_stage2_guard", None)
        guard: Set[int] = set(self._fixed_feed_ids)
        for ind in self.strategy._lineiterators.get(  # pylint: disable=protected-access
            LineIterator.IndType, ()
        ):
            guard.add(id(ind))
        LineIterator._stage2_guard = guard  # pylint: disable=protected-access
        try:
            self.dynamic_data._stage2()  # pylint: disable=protected-access
            for view in self._fixed_line_views.values():
                view._stage2()  # pylint: disable=protected-access
            for dview in self._fixed_data_views.values():
                dview._stage2()  # pylint: disable=protected-access
            for ind in self._lineiterators[LineIterator.IndType]:
                ind._stage2()  # pylint: disable=protected-access
            for la in self._top_lineactions:
                la._stage2()  # pylint: disable=protected-access
            self._opstage = 2
        finally:
            if saved_guard is None:
                LineIterator._stage2_guard = set()  # pylint: disable=protected-access
            else:
                LineIterator._stage2_guard = saved_guard  # pylint: disable=protected-access

    def validate_fixed_window_budget(self, *, extra_warmup_bars: int = 0) -> None:
        """Verify max cross-source lookback + warmup span fits fixed_window_budget."""
        if not self._fixed_line_views:
            return
        max_view_lookback = max(
            (
                max(v.requested_lookback, int(self._minperiod))
                for v in self._fixed_line_views.values()
            ),
            default=1,
        )
        required_span = max_view_lookback + max(0, int(extra_warmup_bars))
        if required_span > self.fixed_window_budget:
            raise FixedWindowBudgetExceededError(
                f"Instrument {self.instrument_id!r} requires fixed window span {required_span} "
                f"(indicator lookback={max_view_lookback} + warmup={extra_warmup_bars}) > "
                f"configured fixed_window_budget={self.fixed_window_budget}"
            )
        for view in self._fixed_line_views.values():
            tline = view._target_line  # pylint: disable=protected-access
            if getattr(tline, "mode", 0) == LineBuffer.QBuffer and tline.maxlen < required_span:
                raise FixedWindowBudgetExceededError(
                    f"Instrument {self.instrument_id!r} requires {required_span} slots on shared "
                    f"fixed line, but retained maxlen is {tline.maxlen}"
                )

    def set_warmup_timestamp(self, dt_num: float) -> None:
        """Align all _ScopedFixedLineView reads to historical Path-A timestamp dt_num."""
        self.warmup_active = True
        self._warmup_dt_num = float(dt_num)
        self._warmup_offset_cache.clear()
        seen_dt_ids: Set[int] = set()
        for view in self._fixed_line_views.values():
            dt_ln = view._fixed_dt_line  # pylint: disable=protected-access
            if dt_ln is not None and id(dt_ln) not in seen_dt_ids:
                seen_dt_ids.add(id(dt_ln))
                self.resolve_fixed_offset(dt_ln)

    def clear_warmup_timestamp(self) -> None:
        """Return all _ScopedFixedLineView instances to O(1) zero-offset live reads."""
        self.warmup_active = False
        self._warmup_dt_num = 0.0
        self._warmup_offset_cache.clear()

    def resolve_fixed_offset(self, fixed_dt_line: Any) -> int:
        """Locate latest historical slot offset <= 0 in fixed_dt_line with dt <= _warmup_dt_num."""
        if fixed_dt_line is None:
            return 0
        lid = id(fixed_dt_line)
        cached = self._warmup_offset_cache.get(lid)
        if cached is not None:
            return cached

        retained = len(fixed_dt_line.array)
        lencount = int(fixed_dt_line.lencount)
        if retained == 0 or lencount == 0:
            raise FixedWindowBudgetExceededError(
                f"Fixed master clock has 0 bars for Path-A warmup of {self.instrument_id!r}"
            )
        cur_idx = int(fixed_dt_line._idx)  # pylint: disable=protected-access
        if cur_idx >= retained:
            cur_idx = retained - 1
        min_ago = -cur_idx
        target_dt = self._warmup_dt_num + 1e-12

        found_ago: Optional[int] = None
        for ago in range(0, min_ago - 1, -1):
            val = float(fixed_dt_line[ago])
            if val <= target_dt:
                found_ago = ago
                break

        if found_ago is None:
            oldest_dt = float(fixed_dt_line[min_ago])
            raise FixedWindowBudgetExceededError(
                f"Path-A warmup timestamp {self._warmup_dt_num:.8f} for {self.instrument_id!r} "
                f"precedes oldest retained fixed bar {oldest_dt:.8f} "
                f"(retained={retained}, fixed_window_budget={self.fixed_window_budget})"
            )
        self._warmup_offset_cache[lid] = found_ago
        return found_ago

    def advance_one_bar(self) -> None:
        """Advance indicators and top-level LineActions in this scope on a new dynamic bar."""
        self.consumed_bars += 1
        self.lines.lines[0].forward(value=float(self.consumed_bars))
        dyn_len = len(self.dynamic_data)

        for la in self._top_lineactions:
            if len(la) < dyn_len:
                if hasattr(la, "_next"):
                    la._next()  # pylint: disable=protected-access
                else:
                    la._next_old()  # pylint: disable=protected-access

        for ind in self._lineiterators[LineIterator.IndType]:
            if len(ind) < dyn_len:
                ind._next()  # pylint: disable=protected-access

    def is_ready(self) -> bool:
        """True iff scope has consumed >= _minperiod dynamic bars and all fixed views are ready."""
        if self.consumed_bars < self._minperiod:
            return False
        return all(view.is_fixed_source_ready() for view in self._fixed_line_views.values())

    def clear_all(self) -> None:
        """Detach shared bindings and break internal reference cycles upon archival."""
        self.detach_shared_bindings()

        seen_iters: Set[int] = set()

        strat_ref = self.strategy
        fixed_ids = self._fixed_feed_ids

        break_stack: List[Any] = list(self._lineiterators.get(LineIterator.IndType, ()))
        break_stack.append(self)
        while break_stack:
            it_obj = break_stack.pop()
            if it_obj is None or it_obj is strat_ref or id(it_obj) in fixed_ids:
                continue
            if isinstance(it_obj, AbstractDataBase):
                continue
            oid = id(it_obj)
            if oid in seen_iters:
                continue
            seen_iters.add(oid)
            sub_iters = getattr(it_obj, "_lineiterators", None)
            if isinstance(sub_iters, dict):
                for children in list(sub_iters.values()):
                    break_stack.extend(children)
                sub_iters.clear()
            lines_container = getattr(it_obj, "lines", None)
            if lines_container is not None:
                raw_lines = getattr(lines_container, "lines", None)
                if isinstance(raw_lines, (list, tuple)):
                    for ln in raw_lines:
                        ln_dict = getattr(ln, "__dict__", None)
                        if isinstance(ln_dict, dict):
                            ln_dict["_owner"] = None
                            ln_dict["_clock"] = None
                            ln_dict.pop("_owning_feed", None)
                            b_list = ln_dict.get("bindings")
                            if isinstance(b_list, list):
                                b_list.clear()
                            ln_dict.pop("lines", None)
                lc_dict = getattr(lines_container, "__dict__", None)
                if isinstance(lc_dict, dict):
                    lc_dict.pop("_owner_ref", None)
            it_dict = getattr(it_obj, "__dict__", None)
            if isinstance(it_dict, dict):
                it_dict.pop("_owner_ref", None)
                for p_key in ("p", "params", "_params_instance"):
                    p_obj = it_dict.pop(p_key, None)
                    p_dict = getattr(p_obj, "__dict__", None)
                    if isinstance(p_dict, dict):
                        p_dict.pop("params", None)
                        p_dict.pop("_param_manager", None)
                it_dict.pop("_param_manager", None)
                if it_obj is not self:
                    for drop_k in (
                        "datas",
                        "ddatas",
                        "dnames",
                        "data",
                        "data0",
                        "data1",
                        "_clock",
                        "_owner",
                        "_lineaction_datas",
                    ):
                        it_dict.pop(drop_k, None)

        for la in self._top_lineactions:
            la_dict = getattr(la, "__dict__", None)
            if isinstance(la_dict, dict):
                for drop_k in (
                    "_owner_ref",
                    "_owner",
                    "_clock",
                    "a",
                    "b",
                    "cond",
                    "_parent_a",
                    "_parent_b",
                ):
                    la_dict.pop(drop_k, None)
                for p_key in ("p", "params", "_params_instance"):
                    p_obj = la_dict.pop(p_key, None)
                    p_dict = getattr(p_obj, "__dict__", None)
                    if isinstance(p_dict, dict):
                        p_dict.pop("params", None)
                        p_dict.pop("_param_manager", None)
                la_dict.pop("_param_manager", None)
                b_list = la_dict.get("bindings")
                if isinstance(b_list, list):
                    b_list.clear()
                la_dict.pop("lines", None)

        for view in self._fixed_line_views.values():
            v_dict = getattr(view, "__dict__", None)
            if isinstance(v_dict, dict):
                v_dict.pop("_owner_ref", None)
                for p_key in ("p", "params", "_params_instance"):
                    p_obj = v_dict.pop(p_key, None)
                    p_dict = getattr(p_obj, "__dict__", None)
                    if isinstance(p_dict, dict):
                        p_dict.pop("params", None)
                        p_dict.pop("_param_manager", None)
                v_dict.pop("_param_manager", None)
            view.bindings.clear()
            view._target_line = None  # pylint: disable=protected-access
            view._fixed_dt_line = None  # pylint: disable=protected-access
            object.__setattr__(view, "_scope", None)
            view._owner = None  # pylint: disable=protected-access
            view._clock = None  # pylint: disable=protected-access
            view.lines.clear()

        for dview in self._fixed_data_views.values():
            dv_dict = getattr(dview, "__dict__", None)
            if isinstance(dv_dict, dict):
                for p_key in ("p", "params", "_params_instance"):
                    p_obj = dv_dict.get(p_key)
                    p_dict = getattr(p_obj, "__dict__", None)
                    if isinstance(p_dict, dict):
                        p_dict.pop("params", None)
                        p_dict.pop("_param_manager", None)
                dv_dict.clear()

        self._top_lineactions.clear()
        self._lineiterators.clear()
        self._fixed_line_views.clear()
        self._fixed_data_views.clear()
        self._fixed_line_to_dt.clear()
        self.indicators_container = {}
        self.datas = []
        self.ddatas.clear()
        self.dnames.clear()
        self.data = None
        self.data0 = None
        self._clock = None
        self.dynamic_data = None
        self.strategy = None
