"""Explicit Direct and Gateway Broker implementations, resolved on demand."""

from importlib import import_module as _import_module

from .base_btapi_broker import BaseBtApiBroker

# Public compatibility name only; unlike the retired monolith it owns no
# implementation and both concrete modes are instances of BaseBtApiBroker.
BtApiBroker = BaseBtApiBroker

_MODE_EXPORTS = {
    "DirectBtApiBroker": "..direct_btapi_broker",
    "GatewayBtApiBroker": "..gateway_btapi_broker",
}
_OBSERVATION_EXPORTS = frozenset(
    {
        "direct_run_facts",
        "gateway_run_facts",
        "get_run_facts",
        "get_run_stop_parameters",
        "get_run_data_state",
    }
)


def __getattr__(name):
    """Avoid a concrete-mode/package cycle during an independent module import."""
    module_name = _MODE_EXPORTS.get(name)
    if name in _OBSERVATION_EXPORTS:
        module_name = ".run_status"
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(_import_module(module_name, __name__), name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(_MODE_EXPORTS) | _OBSERVATION_EXPORTS)


__all__ = ["BaseBtApiBroker", "BtApiBroker", *_MODE_EXPORTS, *sorted(_OBSERVATION_EXPORTS)]
