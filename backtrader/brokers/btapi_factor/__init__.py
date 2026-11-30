"""Backtrader-owned factor execution coordination.

Provider query and execution remain SDK responsibilities. The package exposes
only Backtrader facts, local journal projection and coordinator contracts.
"""

from importlib import import_module as _import_module

_EXPORTS = {
    "ExecutionOrderSnapshot": "coordination",
    "ExecutionPositionSnapshot": "coordination",
    "FactorExecutionCoordinator": "coordination",
    "FactorExecutionDecisionScope": "coordination",
    "FactorExecutionError": "coordination",
    "execution_order_snapshot": "coordination",
    "execution_position_snapshot": "coordination",
    "FactorExecutionFacts": "facts",
    "FactorExecutionFactsError": "facts",
    "FactorExecutionTarget": "facts",
    "FactorLocalOrder": "facts",
    "FactorLocalPosition": "facts",
    "FactorOrderCorrelation": "facts",
    "collect_local_bt_facts": "facts",
}

__all__ = tuple(_EXPORTS)


def __getattr__(name):
    module_name = _EXPORTS.get(name)
    if module_name is None:
        raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))
    module = _import_module("." + module_name, __name__)
    value = getattr(module, name)
    globals()[name] = value
    return value


def __dir__():
    return sorted(set(globals()) | set(__all__))
