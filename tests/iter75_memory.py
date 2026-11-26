"""In-memory finite event sources for iteration-75 tests."""


def memory_source(events):
    """Return a callable producing a fresh iterator over ``events``."""

    def factory():
        for lineno, event in enumerate(events, start=1):
            yield (float(event.timestamp), _kind(event), event, lineno)

    return factory


def _kind(event):
    name = type(event).__name__.lower()
    if "orderbook" in name:
        return "orderbook"
    if "funding" in name:
        return "funding"
    if "bar" in name:
        return "bar"
    return "tick"
