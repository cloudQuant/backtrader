"""Strategy instance identity stored at ``state/identity.json`` (D62-04c).

One strategy directory is one strategy instance with a random UUID4 created by
an explicit first initialization and kept across restarts, code and parameter
changes.  The identity also records the host name and the resolved directory
path so that a copied or moved directory is detected
(:class:`LiveStateIdentityMismatch`) instead of silently sharing an id.  An
optional account binding stores only ``exchange``, ``account_hash`` (SHA-256
hex of the account id, never the raw id) and an optional ``route``.

Initialization writes pristine ``sequence.json``, ``pending.json`` and
``waiting_orders.json`` first and ``identity.json`` last with exclusive
creation (``O_CREAT | O_EXCL``), all under ``state/identity.lock``.  A crash in
between leaves pristine companion files that a re-run may overwrite; any
non-pristine leftover state makes initialization fail
(``state_dir_not_empty``) because it may belong to a lost identity.
"""

from __future__ import annotations

import dataclasses
import hashlib
import os
from typing import Any, Dict, Mapping, Optional

from ._common import (
    StatePaths,
    current_hostname,
    get_logger,
    is_sha256_hex,
    is_strict_int,
    is_text,
    is_uuid4,
    new_uuid4,
    resolve_strategy_dir,
    same_directory,
    utc_now_iso,
)
from .atomic import (
    FileLock,
    LiveStateCorrupt,
    LiveStateError,
    LiveStateIdentityMismatch,
    LiveStateModeMismatch,
    LiveStateNotInitialized,
    atomic_write_json,
    dumps_json,
    fsync_directory,
    read_json,
)
from .audit import append_audit

__all__ = (
    "IDENTITY_MODES",
    "IDENTITY_MODE_VERSION",
    "IDENTITY_VERSION",
    "REBIND_MODES",
    "StrategyIdentity",
    "hash_account_id",
    "initialize_identity",
    "load_identity",
    "normalize_account_binding",
)

_log = get_logger(__name__)

IDENTITY_VERSION = 1
IDENTITY_MODE_VERSION = 2
IDENTITY_MODES = frozenset({"direct", "gateway"})
REBIND_MODES = frozenset({"move", "new_instance"})
_BINDING_KEYS = frozenset({"exchange", "account_hash", "route"})
_BINDING_REQUIRED = frozenset({"exchange", "account_hash"})
_IDENTITY_KEYS_V1 = frozenset(
    {
        "version",
        "strategy_uuid",
        "created_at_utc",
        "hostname",
        "strategy_dir",
        "account_binding",
    }
)
_IDENTITY_KEYS_V2 = _IDENTITY_KEYS_V1 | frozenset({"mode"})
_IDENTITY_KEYS = _IDENTITY_KEYS_V1


def hash_account_id(account_id: str) -> str:
    """SHA-256 hex digest of the UTF-8 account id (the only stored account form).

    The digest hides the raw value from files and logs; it is not secret
    against enumeration of short numeric ids.
    """
    if type(account_id) is not str or not account_id.strip():
        raise LiveStateError("account_binding_invalid", "account_id")
    return hashlib.sha256(account_id.encode("utf-8")).hexdigest()


def normalize_account_binding(binding: Any) -> Optional[Dict[str, str]]:
    """Validate an account binding; ``None`` stays ``None``.

    Allowed keys: ``exchange`` and ``account_hash`` (required) and ``route``.
    Any other key (for example a raw account id) is rejected with
    ``LiveStateError("account_binding_invalid")``.
    """
    if binding is None:
        return None
    if not isinstance(binding, Mapping):
        raise LiveStateError("account_binding_invalid", "not_mapping")
    keys = set(binding)
    if not keys <= _BINDING_KEYS:
        raise LiveStateError("account_binding_invalid", "unexpected_key")
    if not keys >= _BINDING_REQUIRED:
        raise LiveStateError("account_binding_invalid", "missing_key")
    out = {}
    for key in sorted(keys):
        value = binding[key]
        if not is_text(value, max_len=200):
            raise LiveStateError("account_binding_invalid", key)
        out[key] = value
    if not is_sha256_hex(out["account_hash"]):
        raise LiveStateError("account_binding_invalid", "account_hash")
    return out


@dataclasses.dataclass(frozen=True)
class StrategyIdentity:
    """Persistent identity of one strategy instance (one strategy directory)."""

    strategy_uuid: str
    created_at_utc: str
    hostname: str
    strategy_dir: str
    account_binding: Optional[Dict[str, str]] = None
    version: int = IDENTITY_VERSION
    mode: Optional[str] = None

    def __post_init__(self) -> None:
        if not is_uuid4(self.strategy_uuid):
            raise ValueError("strategy_uuid")
        if not is_text(self.created_at_utc, max_len=64):
            raise ValueError("created_at_utc")
        if not is_text(self.hostname, max_len=255):
            raise ValueError("hostname")
        if not is_text(self.strategy_dir, max_len=4096) or not os.path.isabs(self.strategy_dir):
            raise ValueError("strategy_dir")
        if not is_strict_int(self.version) or self.version not in (
            IDENTITY_VERSION,
            IDENTITY_MODE_VERSION,
        ):
            raise ValueError("version")
        if self.version == IDENTITY_VERSION:
            if self.mode is not None:
                raise ValueError("mode")
        else:
            if type(self.mode) is not str or self.mode not in IDENTITY_MODES:
                raise ValueError("mode")
        try:
            binding = normalize_account_binding(self.account_binding)
        except LiveStateError:
            raise ValueError("account_binding") from None
        object.__setattr__(self, "account_binding", binding)

    def to_dict(self) -> dict:
        out = {
            "version": self.version,
            "strategy_uuid": self.strategy_uuid,
            "created_at_utc": self.created_at_utc,
            "hostname": self.hostname,
            "strategy_dir": self.strategy_dir,
            "account_binding": (
                None if self.account_binding is None else dict(self.account_binding)
            ),
        }
        if self.version == IDENTITY_MODE_VERSION:
            out["mode"] = self.mode
        return out

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> "StrategyIdentity":
        if not isinstance(raw, Mapping):
            raise ValueError("keys")
        version = raw.get("version")
        if type(version) is int and version == IDENTITY_VERSION:
            if set(raw) != _IDENTITY_KEYS_V1:
                raise ValueError("keys")
            return cls(
                strategy_uuid=raw["strategy_uuid"],
                created_at_utc=raw["created_at_utc"],
                hostname=raw["hostname"],
                strategy_dir=raw["strategy_dir"],
                account_binding=raw["account_binding"],
                version=version,
                mode=None,
            )
        if type(version) is int and version == IDENTITY_MODE_VERSION:
            if set(raw) != _IDENTITY_KEYS_V2:
                raise ValueError("keys")
            return cls(
                strategy_uuid=raw["strategy_uuid"],
                created_at_utc=raw["created_at_utc"],
                hostname=raw["hostname"],
                strategy_dir=raw["strategy_dir"],
                account_binding=raw["account_binding"],
                version=version,
                mode=raw["mode"],
            )
        raise ValueError("version")


def _identity_from_file(path: str) -> StrategyIdentity:
    try:
        raw = read_json(path)
    except FileNotFoundError:
        raise LiveStateNotInitialized(path) from None
    if not isinstance(raw, dict):
        raise LiveStateCorrupt(path, "not_a_mapping")
    if type(raw.get("version")) is not int or raw.get("version") not in (
        IDENTITY_VERSION,
        IDENTITY_MODE_VERSION,
    ):
        raise LiveStateCorrupt(path, "version_unsupported")
    try:
        return StrategyIdentity.from_dict(raw)
    except ValueError as exc:
        raise LiveStateCorrupt(path, f"invalid_field:{exc}") from None


def _check_host_path(identity: StrategyIdentity, root: str) -> None:
    if identity.hostname != current_hostname():
        raise LiveStateIdentityMismatch("hostname_mismatch")
    if not same_directory(identity.strategy_dir, root):
        raise LiveStateIdentityMismatch("strategy_dir_mismatch")


def _check_pending_mode_compatibility(paths: StatePaths, expected_mode: str) -> None:
    if expected_mode != "direct" or not os.path.lexists(paths.pending):
        return
    try:
        raw_pending = read_json(paths.pending)
    except Exception:
        return
    if isinstance(raw_pending, dict):
        ver = raw_pending.get("version")
        if type(ver) is int and ver in (2, 3, 4, 5, 6, 7, 8):
            raise LiveStateModeMismatch("mode_mismatch", "gateway_pending_in_direct_mode")


def load_identity(
    strategy_dir: Any,
    *,
    check_host_path: bool = True,
    expected_mode: Optional[str] = None,
    require_mode_stamp: bool = False,
) -> StrategyIdentity:
    """Load ``state/identity.json``.

    Raises :class:`LiveStateNotInitialized` if missing, :class:`LiveStateCorrupt`
    if invalid, :class:`LiveStateIdentityMismatch` for host/path mismatch, and
    :class:`LiveStateModeMismatch` if ``expected_mode`` conflicts with the
    stored immutable ``mode`` stamp or pending journal version.
    """
    if expected_mode is not None and (
        type(expected_mode) is not str or expected_mode not in IDENTITY_MODES
    ):
        raise LiveStateError("mode_invalid", str(expected_mode))
    paths = StatePaths(strategy_dir)
    identity = _identity_from_file(paths.identity)
    if check_host_path:
        _check_host_path(identity, paths.strategy_dir)
    if expected_mode is not None:
        if identity.mode is not None and identity.mode != expected_mode:
            raise LiveStateModeMismatch(
                "mode_mismatch", f"stored={identity.mode},expected={expected_mode}"
            )
        if identity.mode is None and require_mode_stamp:
            raise LiveStateModeMismatch("mode_mismatch", "legacy_unmodeled_requires_upgrade")
        _check_pending_mode_compatibility(paths, expected_mode)
    return identity


def _companions(paths: StatePaths):
    from .companions import (
        initial_pending_state,
        is_pristine_pending,
        initial_waiting_state,
        is_pristine_waiting,
    )
    from .sequence import initial_sequence_state, is_pristine_sequence

    return (
        (paths.sequence, initial_sequence_state, is_pristine_sequence),
        (paths.pending, initial_pending_state, is_pristine_pending),
        (paths.waiting, initial_waiting_state, is_pristine_waiting),
    )


def _create_exclusive(path: str, text: str) -> None:
    data = text.encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        raise LiveStateError("identity_already_initialized") from None
    try:
        view = memoryview(data)
        while view:
            view = view[os.write(fd, view) :]
        os.fsync(fd)
    finally:
        os.close(fd)


def _initialize_locked(
    paths: StatePaths,
    binding: Optional[Dict[str, str]],
    *,
    mode: Optional[str] = None,
) -> StrategyIdentity:
    """Create a fresh identity; caller holds ``identity.lock`` of ``paths``."""
    if os.path.lexists(paths.identity):
        raise LiveStateError("identity_already_initialized")
    companions = _companions(paths)
    for path, _initial, is_pristine in companions:
        if not os.path.lexists(path):
            continue
        try:
            raw = read_json(path)
        except (OSError, LiveStateError):
            raise LiveStateError("state_dir_not_empty", os.path.basename(path)) from None
        if not is_pristine(raw, path):
            raise LiveStateError("state_dir_not_empty", os.path.basename(path))
    if os.path.lexists(paths.audit) and os.path.getsize(paths.audit) > 0:
        raise LiveStateError("state_dir_not_empty", os.path.basename(paths.audit))
    version = IDENTITY_MODE_VERSION if mode is not None else IDENTITY_VERSION
    identity = StrategyIdentity(
        strategy_uuid=new_uuid4(),
        created_at_utc=utc_now_iso(),
        hostname=current_hostname(),
        strategy_dir=paths.strategy_dir,
        account_binding=binding,
        version=version,
        mode=mode,
    )
    for path, initial, _is_pristine in companions:
        atomic_write_json(path, initial(identity.strategy_uuid))
    _create_exclusive(paths.identity, dumps_json(identity.to_dict()))
    fsync_directory(paths.state_dir)
    return identity


def _audit_best_effort(root: str, record: Mapping[str, Any]) -> None:
    try:
        append_audit(root, record)
    except Exception as exc:
        _log.warning(
            "live_state audit append failed: %s",
            getattr(exc, "code", type(exc).__name__),
        )


def _create_state_dir(path: str, *, exist_ok: bool) -> bool:
    """Create ``state/`` with an owner-only protected DACL on Windows when available."""
    if os.path.isdir(path):
        if not exist_ok:
            raise FileExistsError(path)
        return False
    if os.name == "nt":
        try:
            from .windows import _mkdir_owner_only_windows

            _mkdir_owner_only_windows(path)
            return True
        except FileExistsError:
            if not exist_ok:
                raise
            return False
        except (ImportError, RuntimeError):
            pass
    os.makedirs(path, exist_ok=exist_ok)
    return True


def initialize_identity(
    strategy_dir: Any,
    *,
    account_binding: Any = None,
    mode: Optional[str] = None,
) -> StrategyIdentity:
    """Explicit first initialization of a strategy directory.

    ``strategy_dir`` must already exist.  Creates ``state/`` and the initial
    state files; raises ``LiveStateError("identity_already_initialized")`` if
    an identity exists and ``("state_dir_not_empty")`` if non-pristine state
    without an identity is present.  When ``mode`` (``"direct"`` or
    ``"gateway"``) is supplied, writes immutable identity version 2.
    """
    if mode is not None and (type(mode) is not str or mode not in IDENTITY_MODES):
        raise LiveStateError("mode_invalid", str(mode))
    root = resolve_strategy_dir(strategy_dir)
    if not os.path.isdir(root):
        raise LiveStateError("strategy_dir_missing")
    binding = normalize_account_binding(account_binding)
    paths = StatePaths(root)
    created_state_dir = _create_state_dir(paths.state_dir, exist_ok=True)
    if created_state_dir:
        fsync_directory(root)
    from .coordination import coordinated

    with coordinated(paths), FileLock(paths.identity_lock):
        identity = _initialize_locked(paths, binding, mode=mode)
    audit_payload: Dict[str, Any] = {
        "event": "identity_initialized",
        "strategy_uuid": identity.strategy_uuid,
        "account_bound": binding is not None,
    }
    if mode is not None:
        audit_payload["mode"] = mode
    _audit_best_effort(root, audit_payload)
    return identity
