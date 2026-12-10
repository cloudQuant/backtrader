"""Local, explicitly initialized Gateway resources for the 009_binance_gateway examples (Iteration 21)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from bt_api_base.persistence.strategy_state._common import StatePaths
from bt_api_base.persistence.strategy_state.identity import (
    initialize_identity,
    load_identity,
)


class ResourceSetupRequired(RuntimeError):
    """A finite result requiring the operator to finish an explicit setup step."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True, slots=True)
class LocalStrategyResource:
    strategy_dir: Path
    strategy_uuid: str


def ensure_local_strategy_identity(
    strategy_dir: Path,
    *,
    strategy_uuid: str | None = None,
) -> str:
    """Ensure ``<strategy_dir>/state/identity.json`` and companion files exist."""
    strategy_dir = Path(strategy_dir).resolve()
    paths = StatePaths(strategy_dir)
    os.makedirs(paths.logs_dir, mode=0o700, exist_ok=True)
    if os.path.exists(paths.identity):
        ident = load_identity(strategy_dir, expected_mode="gateway")
        return str(ident.strategy_uuid)
    ident = initialize_identity(strategy_dir, mode="gateway", strategy_uuid=strategy_uuid)
    return str(ident.strategy_uuid)


def validate_security_file_config(
    parsed_config: Any,
    raw: Any,
    strategy_dir: Path,
) -> dict[str, list[Path]]:
    """Validate optional CURVE key file declarations without reading secret contents."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise RuntimeError("SECURITY_PROFILES_INVALID")
    expected_profiles = set(getattr(parsed_config, "security_profile_refs", ()))
    if expected_profiles and set(raw) != expected_profiles:
        raise RuntimeError("SECURITY_PROFILES_INVALID")
    result: dict[str, list[Path]] = {}
    for name, item in raw.items():
        expected = {"server_public_key_file", "client_public_key_file", "client_secret_key_file"}
        if not isinstance(item, dict) or set(item) != expected:
            raise RuntimeError("SECURITY_PROFILES_INVALID")
        paths: list[Path] = []
        for field in ("server_public_key_file", "client_public_key_file", "client_secret_key_file"):
            value = item[field]
            if not isinstance(value, str) or not value or value != value.strip():
                raise RuntimeError("KEY_PATH_INVALID")
            key_path = Path(value).expanduser()
            if ".." in key_path.parts:
                raise RuntimeError("KEY_PATH_INVALID")
            if not key_path.is_absolute():
                key_path = Path(strategy_dir) / key_path
            paths.append(key_path)
        result[str(name)] = paths
    return result


def load_local_resources(
    config: Any,
    *,
    strategy_dir: Path,
    first_init: bool = False,
    upgrade_state: bool = False,
    security_files: Any = None,
    auto_init: bool = False,
) -> tuple[LocalStrategyResource, dict[str, Any]]:
    del security_files
    strategy_dir = Path(strategy_dir).resolve()
    if first_init:
        if upgrade_state:
            raise RuntimeError("SETUP_OPTIONS_CONFLICT")
        ensure_local_strategy_identity(strategy_dir)
        raise ResourceSetupRequired("LOCAL_STATE_INITIALIZED_CONFIGURE_IDENTITY")

    if upgrade_state:
        ensure_local_strategy_identity(strategy_dir)
        raise ResourceSetupRequired("LOCAL_STATE_UPGRADED")

    paths = StatePaths(strategy_dir)
    if not os.path.exists(paths.identity):
        if auto_init or os.environ.get("BT_AUTO_INIT_STRATEGY_STATE") == "1":
            sid = ensure_local_strategy_identity(strategy_dir)
            return LocalStrategyResource(strategy_dir=strategy_dir, strategy_uuid=sid), {}
        raise ResourceSetupRequired("LOCAL_STATE_UNINITIALIZED")

    ident = load_identity(strategy_dir, expected_mode="gateway")
    sid = str(ident.strategy_uuid)
    configured_scope = getattr(config, "strategy_scope", "")
    if (
        configured_scope
        and not str(configured_scope).startswith("replace-with-")
        and not auto_init
        and os.environ.get("BT_AUTO_INIT_STRATEGY_STATE") != "1"
        and configured_scope != sid
    ):
        raise RuntimeError("STRATEGY_IDENTITY_MISMATCH")
    return LocalStrategyResource(strategy_dir=strategy_dir, strategy_uuid=sid), {}
