"""Durable local state of one live strategy instance (iteration 62 direct mode).

One strategy instance is one strategy directory::

    state/identity.json        strategy UUID4, host, resolved path, account binding (hash only)
    state/sequence.json        strategy-local order sequence + process Order.ref high-water
    state/pending.json         pre-dispatch pending command markers
    state/waiting_orders.json  orders waiting for the next trading session
    state/audit.log            append-only JSON-lines audit
    state/run.lock             held while a live run is active
    logs/current_position.yaml versioned position snapshot

All writes are atomic (temp file, fsync, ``os.replace``, directory fsync);
inter-process locks guard every read-modify-write.  The package stores only
local framework facts; it never contacts an account or provider and proves
nothing about venue state.  Operator CLI: ``python -m backtrader.brokers.btapi_state``.
"""

# Runtime compatibility must be checked before importing its state symbols.
# ruff: noqa: E402

from importlib import import_module as _import_module


class StrategyStateRuntimeUnavailable(ImportError):
    """The explicitly selected live state runtime is missing or incompatible."""

    def __init__(self, code):
        self.code = code
        super().__init__(
            f"{code}: live strategy state requires bt-api-runtime>=0.4 " "with STATE_API_VERSION=1"
        )


_REQUIRED_STATE_SYMBOLS = {
    "_common": (
        "StatePaths",
        "current_hostname",
        "ensure_no_secret_keys",
        "get_logger",
        "is_finite_number",
        "is_sha256_hex",
        "is_strict_int",
        "is_text",
        "is_trading_day",
        "is_uuid4",
        "json_safe_copy",
        "new_uuid4",
        "parse_aware_iso",
        "same_directory",
        "scalar_mapping",
        "strict_equal",
        "utc_compact",
        "utc_now_iso",
    ),
    "atomic": (
        "ERROR_CODES",
        "FileLock",
        "LiveStateCorrupt",
        "LiveStateError",
        "LiveStateIdentityMismatch",
        "LiveStateLocked",
        "LiveStateModeMismatch",
        "LiveStateNotInitialized",
        "atomic_write_bytes",
        "atomic_write_json",
        "atomic_write_text",
        "dumps_json",
        "fsync_directory",
        "read_json",
        "read_json_bytes",
    ),
    "audit": ("AuditLog", "append_audit", "read_audit"),
    "companions": (
        "LEGACY_WAITING_VERSIONS",
        "PENDING_VERSION",
        "WAITING_VERSION",
        "initial_pending_state",
        "initial_waiting_state",
        "is_pristine_pending",
        "is_pristine_waiting",
    ),
    "coordination": ("CoordinatedFileLock", "coordinated"),
    "identity": (
        "IDENTITY_MODES",
        "IDENTITY_MODE_VERSION",
        "IDENTITY_VERSION",
        "REBIND_MODES",
        "StrategyIdentity",
        "_audit_best_effort",
        "_check_pending_mode_compatibility",
        "_create_state_dir",
        "_initialize_locked",
        "hash_account_id",
        "initialize_identity",
        "load_identity",
        "normalize_account_binding",
    ),
    "identity_port": ("read_strategy_identity", "RuntimeIdentityReader"),
    "sequence": ("SequenceAllocator",),
    "windows": (
        "Win32SecurityUnavailable",
        "_mkdir_owner_only_windows",
        "_owner_only_security_attributes",
    ),
}


def _require_runtime_state():
    """Check the exact local-state contract before a live state side effect."""
    try:
        runtime = _import_module("bt_api_runtime.strategy_state")
    except Exception:
        raise StrategyStateRuntimeUnavailable("strategy_state_runtime_unavailable") from None
    version = getattr(runtime, "STATE_API_VERSION", None)
    if type(version) is not int or version != 1:
        raise StrategyStateRuntimeUnavailable("strategy_state_runtime_api_mismatch")
    try:
        modules = {
            name: _import_module("bt_api_runtime.strategy_state." + name)
            for name in _REQUIRED_STATE_SYMBOLS
        }
        for name, symbols in _REQUIRED_STATE_SYMBOLS.items():
            if any(not hasattr(modules[name], symbol) for symbol in symbols):
                raise AttributeError(name)
        allocator = modules["sequence"].SequenceAllocator
        atomic = modules["atomic"]
        if (
            not isinstance(allocator, type)
            or not callable(getattr(allocator, "read", None))
            or not callable(getattr(allocator, "allocate", None))
            or not callable(getattr(allocator, "observe_ref", None))
            or not isinstance(getattr(allocator, "ref_high_water", None), property)
            or runtime.SequenceAllocator is not allocator
            or runtime.LiveStateError is not atomic.LiveStateError
            or not {"ref_basis_shadowed", "invalid_ref_high_water"} <= atomic.ERROR_CODES
        ):
            raise AttributeError("state_contract")
        from backtrader.order import OrderRefError, restore_order_ref_basis

        if not isinstance(OrderRefError, type) or not callable(restore_order_ref_basis):
            raise AttributeError("order_ref_contract")
    except Exception:
        raise StrategyStateRuntimeUnavailable("strategy_state_runtime_api_mismatch") from None
    return runtime


_require_runtime_state()

from bt_api_runtime.strategy_state.atomic import (
    ERROR_CODES,
    FileLock,
    LiveStateCorrupt,
    LiveStateError,
    LiveStateIdentityMismatch,
    LiveStateLocked,
    LiveStateModeMismatch,
    LiveStateNotInitialized,
    atomic_write_bytes,
    atomic_write_json,
    atomic_write_text,
    read_json,
)
from bt_api_runtime.strategy_state.audit import AuditLog, append_audit, read_audit
from bt_api_runtime.strategy_state.sequence import SequenceAllocator

from .identity import (
    IDENTITY_MODE_VERSION,
    IDENTITY_MODES,
    StrategyIdentity,
    bind_account,
    hash_account_id,
    initialize_identity,
    load_identity,
    rebind_identity,
    stamp_identity_mode,
)
from .legacy_export import (
    APPROVAL_AUTHORITY,
    GATEWAY_EXECUTION_ROUTING_DB_FILENAME,
    LEGACY_EXECUTION_ROUTING_DB_FILENAME,
    export_legacy_execution_routing,
    verify_mode_migration_preconditions,
)
from .pending import (
    ACTIVE_STATUSES,
    MANUAL_CONCLUSIONS,
    STATUS_ACCEPTED,
    STATUS_DISPATCHED,
    STATUS_PREPARED,
    STATUS_TERMINAL,
    STATUS_UNKNOWN,
    BoundPreDispatchPort,
    PendingCommandStore,
)
from .snapshot import LegacyPositions, PositionSnapshotStore
from .state_dir import RunLock, StrategyStateDir
from .waiting import CALENDAR_DISPOSITIONS, WAITING_STATUSES, WaitingOrderStore

__all__ = (
    "ACTIVE_STATUSES",
    "APPROVAL_AUTHORITY",
    "AuditLog",
    "CALENDAR_DISPOSITIONS",
    "BoundPreDispatchPort",
    "ERROR_CODES",
    "FileLock",
    "GATEWAY_EXECUTION_ROUTING_DB_FILENAME",
    "IDENTITY_MODES",
    "IDENTITY_MODE_VERSION",
    "LEGACY_EXECUTION_ROUTING_DB_FILENAME",
    "LegacyPositions",
    "LiveStateCorrupt",
    "LiveStateError",
    "LiveStateIdentityMismatch",
    "LiveStateLocked",
    "LiveStateModeMismatch",
    "LiveStateNotInitialized",
    "MANUAL_CONCLUSIONS",
    "PendingCommandStore",
    "PositionSnapshotStore",
    "RunLock",
    "STATUS_ACCEPTED",
    "STATUS_DISPATCHED",
    "STATUS_PREPARED",
    "STATUS_TERMINAL",
    "STATUS_UNKNOWN",
    "SequenceAllocator",
    "StrategyIdentity",
    "StrategyStateRuntimeUnavailable",
    "StrategyStateDir",
    "WAITING_STATUSES",
    "WaitingOrderStore",
    "append_audit",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "bind_account",
    "export_legacy_execution_routing",
    "hash_account_id",
    "initialize_identity",
    "load_identity",
    "read_audit",
    "read_json",
    "rebind_identity",
    "stamp_identity_mode",
    "verify_mode_migration_preconditions",
)
