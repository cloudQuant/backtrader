"""Standalone non-live Replay Feed decoupled from live Store/Broker paths (D62S-08a).

Intentionally inherits :class:`LiveFeedBase` directly (NOT :class:`BaseBtApiFeed`
or :class:`BtApiFeed`) so live Broker qualification and live Store composition
never treat a replay feed as a live tradable feed.
"""

from __future__ import annotations

import datetime as _dt
from typing import Any, Optional

from ...dataseries import TimeFrame
from ...errors import LiveCompositionError
from ...utils import date2num
from ..livefeed import LiveFeedBase
from .replay_market_adapter import ReplayMarketTickAdapter

__all__ = ["ReplayBtApiFeed"]


class ReplayBtApiFeed(LiveFeedBase):
    """Replay individual ticks; use Cerebro resampling for higher timeframes.

    Each emitted volume is the SDK's delta volume; replay records with
    cumulative or unknown volume semantics are rejected instead of being
    silently converted into zero or cumulative traded volume.
    """

    read_only = True

    params = (
        ("timeframe", TimeFrame.Ticks),
        ("store", None),
        ("provider", "local_replay"),
        ("replay_market_tick_port", None),
        ("backfill_start", False),
    )

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        if self.p.timeframe != TimeFrame.Ticks or self.p.compression != 1:
            raise ValueError(
                "ReplayBtApiFeed only supports timeframe=Ticks, compression=1; "
                "resample the feed for larger periods"
            )
        if self.p.store is not None:
            raise LiveCompositionError("NON_LIVE_TOOL_CONFLICT", detail="replay_feed_forbids_store")
        if self.p.provider != "local_replay":
            raise LiveCompositionError(
                "NON_LIVE_TOOL_CONFLICT", detail="replay_feed_requires_local_replay_provider"
            )
        if self.p.backfill_start is not False:
            raise ValueError("replay market input requires backfill_start=False")
        if self.p.replay_market_tick_port is None:
            raise ValueError("ReplayBtApiFeed requires replay_market_tick_port")
        self.store = None
        self.provider = "local_replay"
        self._replay_tick_adapter = ReplayMarketTickAdapter(
            self.p.replay_market_tick_port,
            self._dataname,
        )
        self._replay_started = False
        self._last_tick: Optional[Any] = None

    def islive(self) -> bool:
        return False

    @property
    def replay_exhausted(self) -> bool:
        return bool(self._replay_tick_adapter.exhausted)

    def start(self) -> None:
        if self.store is not None or getattr(self, "_store", None) is not None:
            raise LiveCompositionError("NON_LIVE_TOOL_CONFLICT", detail="replay_feed_forbids_store")
        super().start()
        self._replay_tick_adapter.start()
        self._replay_started = True

    def stop(self) -> None:
        try:
            super().stop()
        finally:
            self._replay_started = False
            self._replay_tick_adapter.close()

    def _load(self) -> bool:
        if not self._replay_started:
            return False
        tick = self._replay_tick_adapter.poll()
        if tick is None:
            return False
        if getattr(tick, "volume_complete", None) is not True:
            raise ValueError("ReplayBtApiFeed requires delta-volume replay ticks")
        self._last_tick = tick
        price = float(getattr(tick, "price", getattr(tick, "last_price", 0.0)))
        volume = float(getattr(tick, "volume", 0.0) or 0.0)
        ts = getattr(tick, "event_time_utc", None) or getattr(tick, "timestamp", None)
        if ts is not None:
            if isinstance(ts, (int, float)):
                ts = _dt.datetime.fromtimestamp(float(ts), tz=_dt.timezone.utc)
            self.lines.datetime[0] = date2num(ts)
        self.lines.open[0] = price
        self.lines.high[0] = price
        self.lines.low[0] = price
        self.lines.close[0] = price
        self.lines.volume[0] = volume
        self.lines.openinterest[0] = float(getattr(tick, "open_interest", 0.0) or 0.0)
        return True
