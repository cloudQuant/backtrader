"""Compatibility alias for the standalone Store-owned read-only adapter."""

# Preserve the existing module-level patch and private-projection surface. Public
# imports keep working, while the implementation is owned by the Store package.
import sys

from ..stores.btapistore import service_read_proxy as _implementation

sys.modules[__name__] = _implementation
