"""Resolve formula inputs and optional derivation dependencies."""

from collections.abc import Mapping
from typing import Any


def active_formula_fields(indicator, bindings):
    """Return declared fields needed for the selected binding recipes.

    A conditional field is only needed when a selected derivation references
    it. This keeps precomputed inputs independent of their possible sources.
    """
    declared = tuple(getattr(indicator, "formula_fields", ()))
    optional = set(getattr(indicator, "_factor_optional_derivation_fields", ()))
    needed = set(declared) - optional
    visited = set()

    def include_dependencies(alias):
        if alias in visited:
            return
        visited.add(alias)
        binding = bindings.get(alias)
        if not isinstance(binding, Mapping):
            return
        sources: tuple[Any, ...]
        if binding.get("derive") == "adv":
            sources = (binding.get("source"),)
        elif binding.get("derive") == "vwap_volume":
            sources = (binding.get("vwap"), binding.get("volume"))
        else:
            return
        for source in sources:
            if isinstance(source, str) and source:
                needed.add(source)
                include_dependencies(source)

    for alias in tuple(needed):
        include_dependencies(alias)
    return tuple(field for field in declared if field in needed)
