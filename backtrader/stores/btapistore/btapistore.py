"""Public BtApi Store facade.

The former monolithic implementation has been split into function modules;
``BtApiStore`` remains the common type used by existing composition callers.
"""

from .base_btapi_store import BaseBtApiStore
from ...errors import (
    BtApiMissingDependencyError,
    BtApiProviderNotImplementedError,
    BtApiStoreError,
    LegacyGatewayMigrationRequiredError,
    LiveCompositionError,
)


# The concrete implementation is exposed by the package after Base is loaded.
# This alias is deliberately only a type-level public name, not a second class.
class BtApiStore(BaseBtApiStore):
    """Compatibility type shell; production uses the explicit mode subclasses."""


__all__ = [
    "BaseBtApiStore",
    "BtApiStore",
    "BtApiStoreError",
    "BtApiMissingDependencyError",
    "BtApiProviderNotImplementedError",
    "LegacyGatewayMigrationRequiredError",
    "LiveCompositionError",
]
