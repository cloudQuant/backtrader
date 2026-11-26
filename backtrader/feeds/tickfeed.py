"""Iteration 75 high-frequency Feed (implemented in stores/tickstore.py).

The Feed is defined next to its Store to keep the binding and source cursor
construction in one place.  This module is the documented import path for the
public class.
"""

from .event_feed import EventFeed

__all__ = ["TickFeed"]


class TickFeed(EventFeed):
    """High-frequency event feed for ``TickStore``."""
