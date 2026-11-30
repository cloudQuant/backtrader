"""BtApi Store implementations and explicit live composition root."""

from importlib import import_module as _import_module

from .base_btapi_store import BaseBtApiStore
from .btapi_composition import (
    GatewayReadinessProof,
    LiveRunBinding,
    ProcessModeFence,
    create_direct_store,
    create_gateway_store,
    create_live_store,
    validate_live_config,
)
from .btapistore import BtApiStore
from .service_readonly_store import ServiceReadOnlyStore

_MODE_EXPORTS = {
    "DirectBtApiStore": "..direct_btapi_store",
    "GatewayBtApiStore": "..gateway_btapi_store",
}


def __getattr__(name):
    module = _MODE_EXPORTS.get(name)
    if module is None:
        raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))
    value = getattr(_import_module(module, __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_MODE_EXPORTS))


__all__ = [
    "BaseBtApiStore",
    "BtApiStore",
    "DirectBtApiStore",
    "GatewayBtApiStore",
    "ServiceReadOnlyStore",
    "GatewayReadinessProof",
    "LiveRunBinding",
    "ProcessModeFence",
    "create_direct_store",
    "create_gateway_store",
    "create_live_store",
    "validate_live_config",
]
