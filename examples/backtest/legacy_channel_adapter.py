"""Migration adapter for legacy in-memory channel examples.

Converts the event lists held by ``MemoryChannel`` / ``MixedChannel`` /
``StreamingEventQueue`` objects into iteration-75 Store source factories.
The adapter is finite and deterministic: each run gets fresh iterators.
"""

from backtrader.events import BarEvent, FundingEvent, OrderBookSnapshot, TickEvent


def _kind(event):
    if isinstance(event, OrderBookSnapshot):
        return "orderbook"
    if isinstance(event, FundingEvent):
        return "funding"
    if isinstance(event, BarEvent):
        return "bar"
    if isinstance(event, TickEvent):
        return "tick"
    name = type(event).__name__.lower()
    if "orderbook" in name:
        return "orderbook"
    if "funding" in name:
        return "funding"
    if "bar" in name:
        return "bar"
    return "tick"


def _source(events):
    rows = list(events)

    def factory():
        for lineno, event in enumerate(rows, start=1):
            yield (float(event.timestamp), _kind(event), event, lineno)

    return factory


def sources_from_legacy_channel(channel):
    """Return ``{symbol: {kind: factory}}`` for a legacy channel/queue."""
    grouped = {}
    candidates = []
    channels = getattr(channel, "_channels", None)
    if channels is None:
        channels = getattr(channel, "channels", None)
    if channels is not None:
        candidates.extend(channels)
    tick_channels = getattr(channel, "tick_channels", None)
    if tick_channels is not None:
        candidates.extend(tick_channels)
    ob_channels = getattr(channel, "orderbook_channels", None)
    if ob_channels is not None:
        candidates.extend(ob_channels)
    funding_channels = getattr(channel, "funding_channels", None)
    if funding_channels is not None:
        candidates.extend(funding_channels)
    for ch in candidates:
        events = getattr(ch, "_events", None)
        if events is None:
            continue
        symbol = getattr(ch, "symbol", None)
        if symbol is None:
            continue
        kind = getattr(ch, "channel_type", None) or _kind(events[0] if events else TickEvent(0))
        grouped.setdefault(symbol, {}).setdefault(kind, []).extend(events)
    bars = getattr(channel, "_bars", None)
    if bars is None:
        bars = getattr(channel, "bars", None)
    if bars:
        for group in bars:
            group = list(group)
            if not group:
                continue
            symbol = getattr(group[0], "symbol", None)
            if symbol:
                grouped.setdefault(symbol, {}).setdefault("bar", []).extend(group)
    return {symbol: {kind: _source(events) for kind, events in cfg.items()}
            for symbol, cfg in grouped.items()}
