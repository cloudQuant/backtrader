#!/usr/bin/env python
"""Store integrations, with SDK-backed implementations loaded on first use."""

from importlib import import_module as _import_module

from ..errors import LiveCompositionError as LiveCompositionError

_EXPORT_MODULES = {
    "BaseBtApiStore": ".btapistore.base_btapi_store",
    "GatewayReadinessProof": ".btapistore.btapi_composition",
    "LiveRunBinding": ".btapistore.btapi_composition",
    "ProcessModeFence": ".btapistore.btapi_composition",
    "create_direct_store": ".btapistore.btapi_composition",
    "create_gateway_store": ".btapistore.btapi_composition",
    "create_live_store": ".btapistore.btapi_composition",
    "validate_live_config": ".btapistore.btapi_composition",
    "BtApiMissingDependencyError": ".btapistore.btapistore",
    "BtApiProviderNotImplementedError": ".btapistore.btapistore",
    "BtApiStore": ".btapistore.btapistore",
    "DirectBtApiStore": ".direct_btapi_store",
    "GatewayBtApiStore": ".gateway_btapi_store",
    "ServiceReadOnlyStore": ".btapistore.service_readonly_store",
    "TickStore": ".tickstore",
    "MixStore": ".mixstore",
    "VChartFile": ".vchartfile",
}


def __getattr__(name):
    """Resolve one supported Store without eager-loading the live stack."""
    module_name = _EXPORT_MODULES.get(name)
    if module_name is None:
        raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))
    module = _import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_EXPORT_MODULES))


__all__ = sorted(set(_EXPORT_MODULES) | {"LiveCompositionError"})
