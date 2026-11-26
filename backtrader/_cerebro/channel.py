"""Cerebro channel event dispatch surface (iteration 75 P4).

The old ``run(channel=...)`` / external ``close_channel()`` entry was retired
in requirement 7.  ``dispatch_channel_event`` remains as the internal surface
used by live BtApi feeds and their fake hosts; it is not a public run entry.
"""

from datetime import timezone
from typing import Dict

from ..channel import ChannelDataRef
from ..utils.log_message import get_logger

UTC = timezone.utc
logger = get_logger("backtrader.cerebro")


class ChannelMixin:
    """Event dispatch half of Cerebro, shared by live BtApi feeds."""

    def dispatch_channel_event(self, event):
        """Dispatch one tick/orderbook/funding/bar event to strategies."""
        data = event.data
        channel_type = event.channel_type
        data_ref = getattr(event, "_source_feed", None)
        if data_ref is not None:
            processor = getattr(self._broker, "process_" + channel_type, None)
            if processor is not None and channel_type in {"tick", "orderbook"}:
                processor(data, data=data_ref)
        else:
            data_ref = self._get_channel_data_ref(event)

        for strat in self.runningstrats:
            strat._event_count += 1
            if data_ref is not None and hasattr(strat, "_register_hft_data"):
                strat._register_hft_data(data_ref)
            if channel_type == "tick":
                strat._tick_count += 1
                strat._last_tick[getattr(data, "symbol", "")] = data
                strat.notify_tick(data)
                strat._notify_tick_to_observers(data)
            elif channel_type == "orderbook":
                strat._last_ob[getattr(data, "symbol", "")] = data
                strat.notify_orderbook(data)
            elif channel_type == "funding":
                strat._last_funding[getattr(data, "symbol", "")] = data
                strat.notify_funding(data)
            elif channel_type == "bar":
                strat.notify_bar(data)
                strat._notify_bar_to_observers(data)

    def _get_channel_data_ref(self, event):
        """Return a stable lightweight data reference for an event."""
        event_data = getattr(event, "data", None)
        symbol = getattr(event_data, "symbol", None) or getattr(event, "channel_name", None)
        if symbol is None:
            return None
        symbol = str(symbol)
        if not hasattr(self, "_channel_data_refs"):
            self._channel_data_refs: Dict[str, ChannelDataRef] = {}
        data_ref = self._channel_data_refs.get(symbol)
        if data_ref is None:
            data_ref = ChannelDataRef(
                symbol=symbol, channel_name=getattr(event, "channel_name", None)
            )
            self._channel_data_refs[symbol] = data_ref
        return data_ref
