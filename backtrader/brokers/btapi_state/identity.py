"""Live identity operations built on the shared local identity implementation."""

from __future__ import annotations

import dataclasses
import os
from typing import Any, Mapping

from bt_api_runtime.strategy_state.identity import (
    IDENTITY_MODES,
    IDENTITY_MODE_VERSION,
    IDENTITY_VERSION,
    REBIND_MODES,
    StrategyIdentity,
    hash_account_id,
    initialize_identity,
    load_identity,
    normalize_account_binding,
    _audit_best_effort,
    _check_pending_mode_compatibility,
    _create_state_dir,
    _initialize_locked,
)
from bt_api_runtime.strategy_state._common import (
    StatePaths,
    current_hostname,
    is_text,
    same_directory,
    utc_compact,
)
from bt_api_runtime.strategy_state.atomic import (
    FileLock,
    LiveStateError,
    LiveStateIdentityMismatch,
    LiveStateLocked,
    LiveStateModeMismatch,
    LiveStateNotInitialized,
    atomic_write_json,
    fsync_directory,
)
from bt_api_runtime.strategy_state.audit import append_audit

__all__ = (
    "IDENTITY_MODES",
    "IDENTITY_MODE_VERSION",
    "IDENTITY_VERSION",
    "REBIND_MODES",
    "StrategyIdentity",
    "bind_account",
    "hash_account_id",
    "initialize_identity",
    "load_identity",
    "normalize_account_binding",
    "rebind_identity",
    "stamp_identity_mode",
)


def stamp_identity_mode(
    strategy_dir: Any,
    *,
    mode: str,
    operator: str,
    reason: str,
) -> StrategyIdentity:
    """Explicit, audited one-way upgrade stamping immutable ``mode`` on a v1 identity."""
    if type(mode) is not str or mode not in IDENTITY_MODES:
        raise LiveStateError("mode_invalid", str(mode))
    if not is_text(operator, max_len=200):
        raise LiveStateError("operator_required")
    if not is_text(reason, max_len=2000):
        raise LiveStateError("reason_required")
    paths = StatePaths(strategy_dir)
    from bt_api_runtime.strategy_state.coordination import coordinated

    with coordinated(paths):
        run_lock = FileLock(paths.run_lock, timeout=0)
        if not run_lock.try_acquire():
            raise LiveStateLocked(paths.run_lock, "live_run_active")
        try:
            with FileLock(paths.identity_lock):
                identity = load_identity(paths.strategy_dir, check_host_path=True)
                if identity.mode == mode:
                    return identity
                if identity.mode is not None:
                    raise LiveStateModeMismatch(
                        "mode_mismatch",
                        f"immutable_mode={identity.mode},requested={mode}",
                    )
                try:
                    _check_pending_mode_compatibility(paths, mode)
                except LiveStateModeMismatch as exc:
                    raise LiveStateError("mode_upgrade_blocked_active_state", exc.detail) from None
                updated = dataclasses.replace(
                    identity,
                    version=IDENTITY_MODE_VERSION,
                    mode=mode,
                )
                append_audit(
                    paths.strategy_dir,
                    {
                        "event": "identity_mode_stamped",
                        "strategy_uuid": identity.strategy_uuid,
                        "mode": mode,
                        "operator": operator,
                        "reason": reason,
                    },
                )
                atomic_write_json(paths.identity, updated.to_dict())
                return updated
        finally:
            run_lock.release()


def bind_account(strategy_dir: Any, account_binding: Mapping[str, str]) -> StrategyIdentity:
    """Bind the identity to an account once.

    No binding yet: store it (audited) and return the new identity.  Same
    binding: return the identity unchanged.  Different binding: raise
    ``LiveStateIdentityMismatch("account_binding_mismatch")``.  The host/path
    check of :func:`load_identity` applies.
    """
    binding = normalize_account_binding(account_binding)
    if binding is None:
        raise LiveStateError("account_binding_invalid", "none")
    paths = StatePaths(strategy_dir)
    from bt_api_runtime.strategy_state.coordination import coordinated

    with coordinated(paths), FileLock(paths.identity_lock):
        identity = load_identity(paths.strategy_dir, check_host_path=True)
        if identity.account_binding is not None:
            if identity.account_binding == binding:
                return identity
            raise LiveStateIdentityMismatch("account_binding_mismatch")
        updated = dataclasses.replace(identity, account_binding=binding)
        append_audit(
            paths.strategy_dir,
            {
                "event": "account_bound",
                "strategy_uuid": identity.strategy_uuid,
                "exchange": binding["exchange"],
                "account_hash_prefix": binding["account_hash"][:12],
            },
        )
        atomic_write_json(paths.identity, updated.to_dict())
        return updated


def _ensure_no_active_state(paths: StatePaths, strategy_uuid: str) -> None:
    from .pending import PendingCommandStore
    from .waiting import WaitingOrderStore

    pending = PendingCommandStore(paths.strategy_dir, strategy_uuid)
    if pending.active():
        raise LiveStateError("rebind_blocked_active_state", "pending_markers")
    pending_state = pending._load()
    if pending_state["version"] in (2, 3, 4, 5, 6, 7, 8):
        from .gateway_pending import (
            has_unresolved_gateway_intents,
            has_unresolved_gateway_cancels,
        )

        if has_unresolved_gateway_intents(pending_state) or has_unresolved_gateway_cancels(
            pending_state
        ):
            raise LiveStateError("rebind_blocked_active_state", "gateway_intents")
        if pending_state["version"] in (6, 7, 8) and any(
            row["status"] == "pending"
            for row in pending_state["gateway"]["local_notifications"].values()
        ):
            raise LiveStateError("rebind_blocked_active_state", "gateway_notifications")
        if pending_state["version"] in (4, 5, 6, 7, 8):
            from .gateway_execution_state import has_unresolved_gateway_execution

            if has_unresolved_gateway_execution(pending_state):
                raise LiveStateError("rebind_blocked_active_state", "gateway_execution")
    if WaitingOrderStore(paths.strategy_dir, strategy_uuid).active():
        raise LiveStateError("rebind_blocked_active_state", "waiting_orders")


def rebind_identity(
    strategy_dir: Any, *, mode: str, operator: str, reason: str
) -> StrategyIdentity:
    """Explicit, audited answer to a host/path mismatch.

    ``mode="move"`` keeps the UUID and records the current host and path
    (``rebind_not_required`` if they already match).  ``mode="new_instance"``
    renames ``state/`` to ``state.archived-<utc>`` and initializes a fresh,
    unbound identity; it is refused (``rebind_blocked_active_state``) while
    the old state still has active pending markers or waiting orders, because
    archiving would silently drop UNKNOWN markers.  Corrupt old state also
    blocks it.  Both modes need the run lock (``LiveStateLocked`` if a live
    run holds it) and append an audit record before changing anything.
    """
    if mode not in REBIND_MODES:
        raise LiveStateError("rebind_invalid_mode")
    if not is_text(operator, max_len=200):
        raise LiveStateError("operator_required")
    if not is_text(reason, max_len=2000):
        raise LiveStateError("reason_required")
    paths = StatePaths(strategy_dir)
    root = paths.strategy_dir
    if not os.path.isdir(paths.state_dir):
        raise LiveStateNotInitialized(paths.state_dir, "state_dir_missing")
    from bt_api_runtime.strategy_state.coordination import coordinated

    # E020: the whole check-archive-reinitialize sequence holds the strategy-
    # root coordination lock, so no cooperating writer can commit between the
    # active-state check and the rename (it then fails its strategy_uuid check).
    with coordinated(paths):
        return _rebind_coordinated(paths, root, mode, operator, reason)


def _rebind_coordinated(paths, root, mode, operator, reason):
    run_lock = FileLock(paths.run_lock, timeout=0)
    if not run_lock.try_acquire():
        raise LiveStateLocked(paths.run_lock, "live_run_active")
    identity_lock = FileLock(paths.identity_lock)
    try:
        identity_lock.acquire()
        old = load_identity(root, check_host_path=False)
        host = current_hostname()
        base_record = {
            "event": "identity_rebind",
            "mode": mode,
            "operator": operator,
            "reason": reason,
            "strategy_uuid": old.strategy_uuid,
            "old_hostname": old.hostname,
            "new_hostname": host,
            "old_strategy_dir": old.strategy_dir,
            "new_strategy_dir": root,
        }
        if mode == "move":
            if old.hostname == host and same_directory(old.strategy_dir, root):
                raise LiveStateError("rebind_not_required")
            updated = dataclasses.replace(old, hostname=host, strategy_dir=root)
            append_audit(root, base_record)
            try:
                atomic_write_json(paths.identity, updated.to_dict())
            except BaseException:
                _audit_best_effort(root, {"event": "identity_rebind_failed", "mode": mode})
                raise
            return updated

        _ensure_no_active_state(paths, old.strategy_uuid)
        archive_name = f"{os.path.basename(paths.state_dir)}.archived-{utc_compact()}"
        archive_path = os.path.join(root, archive_name)
        append_audit(root, dict(base_record, archived_state_dir=archive_name))
        if os.name == "nt":  # pragma: no cover - open handles block a rename
            identity_lock.release()
            run_lock.release()
        os.rename(paths.state_dir, archive_path)
        fsync_directory(root)
        _create_state_dir(paths.state_dir, exist_ok=False)
        with FileLock(paths.identity_lock):
            fresh = _initialize_locked(paths, None)
        _audit_best_effort(
            root,
            {
                "event": "identity_initialized",
                "via": "rebind_new_instance",
                "strategy_uuid": fresh.strategy_uuid,
                "previous_strategy_uuid": old.strategy_uuid,
                "archived_state_dir": archive_name,
                "operator": operator,
                "reason": reason,
                "account_bound": False,
            },
        )
        return fresh
    finally:
        identity_lock.release()
        run_lock.release()
