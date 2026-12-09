"""Bounded long-table position analyzer for Dynamic Data mode (Iteration 52, AC52-17)."""

from __future__ import annotations

import collections
import json
import os
from typing import Any, Deque, Dict, IO, List, Optional, Set, Tuple

from ..analyzer import Analyzer
from ..position import POSITION_SIDE_LONG, POSITION_SIDE_SHORT
from ..utils import AutoOrderedDict
from ..utils.date import num2date

__all__ = ["DynamicPositionsAnalyzer", "DynamicPositionsLongAnalyzer"]


class DynamicPositionsAnalyzer(Analyzer):  # pylint: disable=too-many-instance-attributes
    """Collect active non-zero positions in long-table format without fixed-datas wide scans.

    Iterates exclusively over ``broker._active_position_datas`` (``O(active non-zero positions)``),
    never scanning ``strategy.datas`` or archived feeds, optionally streaming every row to a
    JSONL file (``stream_path``) while keeping only a bounded ring of recent rows in RAM.
    """

    params = (
        ("max_in_memory_rows", 4096),
        ("stream_path", None),
    )

    def __init__(self) -> None:
        super().__init__()
        max_rows = max(1, int(getattr(self.p, "max_in_memory_rows", 4096) or 4096))
        self._tail_rows: Deque[Dict[str, Any]] = collections.deque(maxlen=max_rows)
        self._stream_handle: Optional[IO[str]] = None
        self._total_rows: int = 0
        self._step_count: int = 0
        self._peak_concurrent_positions: int = 0
        self._unique_instruments: Set[str] = set()

    def start(self) -> None:
        """Open optional JSONL streaming output file if configured."""
        super().start()
        stream_path = getattr(self.p, "stream_path", None)
        if isinstance(stream_path, str) and stream_path.strip():
            parent = os.path.dirname(os.path.abspath(stream_path))
            if parent:
                os.makedirs(parent, exist_ok=True)
            self._stream_handle = open(  # pylint: disable=consider-using-with
                stream_path, "w", encoding="utf-8"
            )

    def _extract_id(self, data: Any) -> str:
        inst_id = getattr(data, "instrument_id", None)
        if inst_id:
            return str(inst_id)
        name = getattr(data, "_name", None)
        if name:
            return str(name)
        return f"data_{getattr(data, '_id', 0)}"

    def _record_step(self) -> None:
        broker = self.strategy.broker
        dt_num = float(self.strategy.lines.datetime[0]) if len(self.strategy) else 0.0
        dt_iso = num2date(dt_num).isoformat() if dt_num >= 1.0 else ""
        self._step_count += 1

        active_datas = getattr(broker, "_active_position_datas", None)
        if active_datas is not None and getattr(broker, "_dynamic_mode_active", False):
            candidates: Tuple[Any, ...] = tuple(active_datas)
        elif broker._is_dual_side_mode():  # pylint: disable=protected-access
            candidates = tuple(
                set(broker.long_positions) | set(broker.short_positions) | set(broker.positions)
            )
        else:
            candidates = tuple(broker.positions)

        step_active = 0
        dual_side = bool(broker._is_dual_side_mode())  # pylint: disable=protected-access
        for data in candidates:
            if getattr(data, "_is_archived_dynamic_data", False):
                continue
            inst_id = self._extract_id(data)
            comminfo = broker.getcommissioninfo(data)
            mark_px = float(data.close[0]) if len(data) else 0.0
            if dual_side:
                legs: List[Tuple[str, float, float]] = []
                lpos = broker.long_positions.get(data)
                if lpos is not None and lpos.size:
                    legs.append((POSITION_SIDE_LONG, float(lpos.size), float(lpos.price)))
                spos = broker.short_positions.get(data)
                if spos is not None and spos.size:
                    legs.append((POSITION_SIDE_SHORT, -abs(float(spos.size)), float(spos.price)))
            else:
                pos = broker.positions.get(data)
                legs = (
                    [("net", float(pos.size), float(pos.price))]
                    if (pos is not None and pos.size)
                    else []
                )
            if not legs:
                continue
            step_active += 1
            self._unique_instruments.add(inst_id)
            for side_label, signed_sz, avg_px in legs:
                mkt_val = float(comminfo.getvaluesize(signed_sz, mark_px))
                row = {
                    "dt_num": dt_num,
                    "dt_iso": dt_iso,
                    "instrument_id": inst_id,
                    "position_side": side_label,
                    "size": signed_sz,
                    "price": avg_px,
                    "mark_price": mark_px,
                    "market_value": mkt_val,
                }
                self._total_rows += 1
                self._tail_rows.append(row)
                if self._stream_handle is not None:
                    self._stream_handle.write(json.dumps(row, ensure_ascii=True) + "\n")

        self._peak_concurrent_positions = max(self._peak_concurrent_positions, step_active)

    def prenext(self) -> None:
        """Record active dynamic positions even before master clock indicators finish warmup."""
        self._record_step()

    def nextstart(self) -> None:
        """Record active dynamic positions at master clock nextstart."""
        self._record_step()

    def next(self) -> None:
        """Record active dynamic positions at regular decision step."""
        self._record_step()

    def stop(self) -> None:
        """Flush and close optional streaming file handle."""
        if self._stream_handle is not None:
            try:
                self._stream_handle.flush()
            finally:
                self._stream_handle.close()
                self._stream_handle = None
        super().stop()

    def get_analysis(self) -> AutoOrderedDict:
        """Return bounded long-table summary and recent tail rows."""
        res = AutoOrderedDict()
        res.step_count = self._step_count
        res.total_rows = self._total_rows
        res.retained_rows = len(self._tail_rows)
        res.peak_concurrent_positions = self._peak_concurrent_positions
        res.unique_instruments_held = len(self._unique_instruments)
        res.tail_rows = list(self._tail_rows)
        return res


DynamicPositionsLongAnalyzer = DynamicPositionsAnalyzer
