"""Primary ``BtApiStore`` entry point and typed exceptions (I16-S08)."""

from __future__ import annotations

from ...errors import (
    BtApiMissingDependencyError,
    BtApiProviderNotImplementedError,
    BtApiStoreError,
)
from .base_btapi_store import BaseBtApiStore


class BtApiStore(BaseBtApiStore):
    """Unified isomorphic store supporting both Direct (`BtApi`) and Gateway (`GatewayTradingSession`)."""


__all__ = [
    "BtApiMissingDependencyError",
    "BtApiProviderNotImplementedError",
    "BtApiStore",
    "BtApiStoreError",
]
