"""Pristine companion files used by local identity initialization."""

from ._common import is_uuid4

PENDING_VERSION = 1
WAITING_VERSION = 2
LEGACY_WAITING_VERSIONS = frozenset({1})


def initial_pending_state(strategy_uuid):
    return {
        "version": PENDING_VERSION,
        "strategy_uuid": strategy_uuid,
        "active": {},
        "history": [],
    }


def is_pristine_pending(raw, path):
    return (
        isinstance(raw, dict)
        and set(raw) == {"version", "strategy_uuid", "active", "history"}
        and type(raw["version"]) is int
        and raw["version"] == PENDING_VERSION
        and is_uuid4(raw["strategy_uuid"])
        and isinstance(raw["active"], dict)
        and isinstance(raw["history"], list)
        and not raw["active"]
        and not raw["history"]
    )


def initial_waiting_state(strategy_uuid):
    return {
        "version": WAITING_VERSION,
        "strategy_uuid": strategy_uuid,
        "orders": {},
        "history": [],
    }


def is_pristine_waiting(raw, path):
    return (
        isinstance(raw, dict)
        and set(raw) == {"version", "strategy_uuid", "orders", "history"}
        and type(raw["version"]) is int
        and raw["version"] in (LEGACY_WAITING_VERSIONS | {WAITING_VERSION})
        and is_uuid4(raw["strategy_uuid"])
        and isinstance(raw["orders"], dict)
        and isinstance(raw["history"], list)
        and not raw["orders"]
        and not raw["history"]
    )
