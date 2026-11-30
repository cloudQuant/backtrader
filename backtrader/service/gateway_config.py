"""Compatibility function exports; implementation lives in the BtApi Store package."""

# This remains a module alias: existing callers may patch Store Gateway lifecycle
# helpers here while Store methods delegate to the same function objects.
import sys

from ..stores.btapistore import gateway_config as _implementation

sys.modules[__name__] = _implementation
