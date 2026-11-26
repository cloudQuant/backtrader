"""Iteration 75 mid-frequency Feed (public import path)."""

from ._iter75_feed import Iter75EventFeed

__all__ = ["MixFeed"]


class MixFeed(Iter75EventFeed):
    """Mid-frequency event feed for ``MixStore``."""
