"""Deterministic event-clock ``ReplayBtApiFeed`` with zero external network/write surface (I16-S08)."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from bt_api_base.contracts import BarSnapshot

from .base_btapi_feed import BaseBtApiFeed


class ReplayBtApiFeed(BaseBtApiFeed):
    """Replays recorded ``BarSnapshot`` sequences strictly in event-timestamp order."""

    params = (("historical_only", True),)

    def __init__(self, bars: Iterable[BarSnapshot] = (), **kwargs: Any) -> None:
        kwargs.setdefault("historical_only", True)
        super().__init__(store=None, **kwargs)
        for bar in bars:
            if not isinstance(bar, BarSnapshot):
                raise TypeError("ReplayBtApiFeed requires BarSnapshot items")
            if (
                self._last_open_time_utc is not None
                and bar.open_time_utc <= self._last_open_time_utc
            ):
                raise ValueError("ReplayBtApiFeed requires strictly increasing open_time_utc")
            self._last_open_time_utc = bar.open_time_utc
            self._queue.append(bar)

    def islive(self) -> bool:
        return False


__all__ = ["ReplayBtApiFeed"]
