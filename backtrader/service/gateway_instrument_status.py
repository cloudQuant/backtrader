"""Compatibility exports for the Store-owned Gateway instrument diagnostics."""

from ..stores.btapistore.gateway_instrument_status import (  # noqa: F401
    detached_instrument,
    detached_result,
    unavailable,
    validate_timeout,
)

__all__ = (
    "detached_instrument",
    "detached_result",
    "unavailable",
    "validate_timeout",
)
