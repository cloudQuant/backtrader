"""Iteration 75 mid-frequency Feed (public import path)."""

from .event_feed import EventFeed

__all__ = ["MixFeed"]


class MixFeed(EventFeed):
    """Mid-frequency event feed for ``MixStore``."""
