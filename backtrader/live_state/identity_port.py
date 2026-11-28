"""Sanctioned read-only identity port for external supervisors.

Iteration 77 D1/G1: the framework owns this result and the supervisor adapts
it to its own neutral DTO. ``state`` uses the stable five-value vocabulary so
neither side has to import the other's type definitions. ``PRESENT`` proves
only that a well-formed local identity file was read, never account authority.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

from .atomic import (
    LiveStateCorrupt,
    LiveStateIdentityMismatch,
    LiveStateNotInitialized,
)
from .identity import load_identity


@dataclass(frozen=True)
class StrategyIdentitySnapshot:
    strategy_uuid: str
    hostname: str
    strategy_dir: str
    account_hash: Optional[str] = None


@dataclass(frozen=True)
class StrategyIdentityRead:
    state: str
    code: str = "identity_unavailable"
    identity: Optional[StrategyIdentitySnapshot] = None


def read_strategy_identity(strategy_dir: str) -> StrategyIdentityRead:
    """Read one strategy's local identity into a framework-owned result."""
    try:
        identity = load_identity(strategy_dir)
    except LiveStateNotInitialized:
        return StrategyIdentityRead("not_initialized", "identity_not_initialized")
    except LiveStateIdentityMismatch:
        return StrategyIdentityRead("mismatch", "identity_mismatch")
    except LiveStateCorrupt:
        return StrategyIdentityRead("corrupt", "identity_corrupt")
    except (ValueError, OSError):
        return StrategyIdentityRead("unknown", "identity_unavailable")
    binding = identity.account_binding or {}
    account_hash = binding.get("account_hash") if isinstance(binding, dict) else None
    return StrategyIdentityRead(
        "present",
        "identity_present",
        StrategyIdentitySnapshot(
            strategy_uuid=identity.strategy_uuid,
            hostname=identity.hostname,
            strategy_dir=identity.strategy_dir,
            account_hash=account_hash,
        ),
    )
