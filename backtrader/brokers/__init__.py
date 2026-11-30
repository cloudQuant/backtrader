#!/usr/bin/env python
"""Broker implementations, with SDK-backed live Brokers loaded on first use."""

from importlib import import_module as _import_module

from .bbroker import BackBroker as BackBroker
from .bbroker import BrokerBack as BrokerBack

_EXPORT_MODULES = {
    "BtApiBroker": ".btapibroker",
    "BaseBtApiBroker": ".btapibroker",
    "DirectBtApiBroker": ".direct_btapi_broker",
    "GatewayBtApiBroker": ".gateway_btapi_broker",
    "MixBroker": ".mixbroker",
    "TickBroker": ".tickbroker",
}


def __getattr__(name):
    """Resolve one supported Broker without loading an optional SDK."""
    module_name = _EXPORT_MODULES.get(name)
    if module_name is None:
        raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))
    module = _import_module(module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_EXPORT_MODULES))


__all__ = sorted(set(_EXPORT_MODULES) | {name for name in globals() if not name.startswith("_")})
