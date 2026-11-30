"""Caller-provided clock evidence and immutable barrier evidence utilities."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from types import MappingProxyType
from typing import Any, Dict

from ._barrier_primitives import (
    _datetime,
    _delta_nanoseconds,
    _number,
    _provenance_text,
    _time_is_explicitly_aware,
)


def _json_safe(value: Any) -> Any:
    if isinstance(value, ClockMapping):
        return value.to_dict()
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, set, frozenset)):
        return [_json_safe(item) for item in value]
    return value


def _freeze(value: Any) -> Any:
    """Recursively detach mutable mappings and sequences in evidence."""

    if isinstance(value, Mapping):
        return MappingProxyType({_freeze(key): _freeze(item) for key, item in value.items()})
    if isinstance(value, list):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, tuple):
        return tuple(_freeze(item) for item in value)
    if isinstance(value, set):
        return frozenset(_freeze(item) for item in value)
    if isinstance(value, frozenset):
        return frozenset(_freeze(item) for item in value)
    if hasattr(value, "__dict__"):
        return MappingProxyType({_freeze(key): _freeze(item) for key, item in vars(value).items()})
    return value


@dataclass(frozen=True)
class ClockMapping:
    """A caller-provided wall/monotonic mapping used for barrier deadlines.

    The mapping is evidence, rather than a convenience conversion.  It must
    carry the sampled anchor, its clock domain and generation, a named source,
    a finite error bound, an expiry, and the rules identity.  Replay fixtures
    set ``synthetic=True`` explicitly; live evidence cannot use a synthetic
    mapping.  No process clock is read here.
    """

    mapping_id: str
    wall_utc_at_anchor: Any
    mono_ns_at_anchor: int
    clock_domain_id: str
    connection_generation: int
    source: str
    error_bound_ns: int
    valid_until_mono_ns: int
    rules_hash: str
    synthetic: bool = False

    def __post_init__(self) -> None:
        _provenance_text(self.mapping_id, "mapping_id")
        anchor = self.wall_utc_at_anchor
        if not _time_is_explicitly_aware(anchor):
            raise ValueError("wall_utc_at_anchor must carry an explicit timezone")
        anchor = _datetime(anchor, "wall_utc_at_anchor")
        if type(self.mono_ns_at_anchor) is not int or self.mono_ns_at_anchor < 0:
            raise ValueError("mono_ns_at_anchor must be a non-negative integer")
        _provenance_text(self.clock_domain_id, "clock_domain_id")
        if type(self.connection_generation) is not int or self.connection_generation <= 0:
            raise ValueError("connection_generation must be a positive integer")
        _provenance_text(self.source, "source")
        if type(self.error_bound_ns) is not int or self.error_bound_ns < 0:
            raise ValueError("error_bound_ns must be a non-negative integer")
        if type(self.valid_until_mono_ns) is not int:
            raise ValueError("valid_until_mono_ns must be an integer")
        if self.valid_until_mono_ns <= self.mono_ns_at_anchor:
            raise ValueError("valid_until_mono_ns must be after the anchor")
        _provenance_text(self.rules_hash, "rules_hash")
        if not isinstance(self.synthetic, bool):
            raise ValueError("synthetic must be a bool")
        object.__setattr__(self, "wall_utc_at_anchor", anchor)

    def map_wall_to_mono_ns(self, wall_time: Any) -> int:
        """Map a wall time while refusing values outside this mapping's scope."""

        wall = _datetime(wall_time, "mapped_wall_time")
        mapped = self.mono_ns_at_anchor + _delta_nanoseconds(wall, self.wall_utc_at_anchor)
        if mapped < 0:
            raise ValueError("mapped monotonic time must be non-negative")
        return mapped

    def validate_pair(self, wall_time: Any, mono_seconds: Any) -> None:
        """Check one observed wall/monotonic pair against the error interval."""

        mono = _number(mono_seconds, "mapped_monotonic", nonnegative=True)
        actual_ns = int(round(mono * 1_000_000_000.0))
        mapped_ns = self.map_wall_to_mono_ns(wall_time)
        if abs(actual_ns - mapped_ns) > self.error_bound_ns:
            raise ValueError("wall/monotonic pair exceeds mapping error bound")
        if mapped_ns + self.error_bound_ns > self.valid_until_mono_ns:
            raise ValueError("clock mapping is expired")
        if actual_ns > self.valid_until_mono_ns:
            raise ValueError("clock mapping is expired")

    def conservative_deadline_seconds(self, wall_deadline: Any) -> float:
        """Return the earliest monotonic deadline allowed by the error bound."""

        mapped_ns = self.map_wall_to_mono_ns(wall_deadline)
        if mapped_ns + self.error_bound_ns > self.valid_until_mono_ns:
            raise ValueError("clock mapping expires before the deadline")
        conservative_ns = max(0, mapped_ns - self.error_bound_ns)
        return conservative_ns / 1_000_000_000.0

    def to_dict(self) -> Dict[str, Any]:
        """Return this clock mapping as a JSON-serialisable dict.

        Returns:
            Dict[str, Any]: Anchor wall/monotonic instants, clock domain,
            connection generation, source, error bound, validity horizon,
            rules hash and the synthetic flag.
        """
        return {
            "mapping_id": self.mapping_id,
            "wall_utc_at_anchor": self.wall_utc_at_anchor.isoformat(),
            "mono_ns_at_anchor": self.mono_ns_at_anchor,
            "clock_domain_id": self.clock_domain_id,
            "connection_generation": self.connection_generation,
            "source": self.source,
            "error_bound_ns": self.error_bound_ns,
            "valid_until_mono_ns": self.valid_until_mono_ns,
            "rules_hash": self.rules_hash,
            "synthetic": self.synthetic,
        }
