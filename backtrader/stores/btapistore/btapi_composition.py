"""Orthogonal dual-axis live composition: ``runtime_mode`` x ``session_transport`` (I16-S08)."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from ...errors import LiveCompositionError


class RuntimeMode(StrEnum):
    """Five orthogonal execution semantics independent of transport topology."""

    BACKTEST = "backtest"
    REPLAY = "replay"
    SHADOW = "shadow"
    PAPER = "paper"
    LIVE = "live"


class SessionTransport(StrEnum):
    """Two isomorphic session connection topologies implementing UnifiedTradingSessionProtocol."""

    DIRECT = "direct"
    GATEWAY = "gateway"


class ShadowWriteBlockedError(LiveCompositionError):
    """Raised unconditionally whenever any write operation is attempted in SHADOW mode."""


@dataclass(frozen=True, slots=True)
class GatewayReadinessProof:
    endpoint: str
    gateway_generation: str
    authenticated: bool = True


@dataclass(frozen=True, slots=True)
class LiveRunBinding:
    run_id: str
    account_id: str
    strategy_id: str
    route: str
    runtime_mode: RuntimeMode
    session_transport: SessionTransport | None = None


@dataclass(frozen=True, slots=True)
class LiveSessionConfig:
    """Validated orthogonal configuration for Backtrader store/broker/feed assembly."""

    runtime_mode: RuntimeMode
    session_transport: SessionTransport | None = None
    route: str = ""
    account_id: str = "default_account"
    strategy_id: str = "default_strategy"
    write_enabled: bool = False
    live_arm_confirmed: bool = False
    default_quantity_unit: str = "base"
    state_dir: str | Path | None = None

    def __post_init__(self) -> None:
        validate_live_config(self)

    @property
    def allows_external_writes(self) -> bool:
        if self.runtime_mode in {RuntimeMode.BACKTEST, RuntimeMode.REPLAY, RuntimeMode.SHADOW}:
            return False
        if self.runtime_mode == RuntimeMode.LIVE:
            return bool(self.write_enabled and self.live_arm_confirmed)
        return bool(self.write_enabled)


def validate_live_config(config: LiveSessionConfig | dict[str, Any]) -> LiveSessionConfig:
    if isinstance(config, dict):
        rm = RuntimeMode(str(config.get("runtime_mode", "paper")))
        st_raw = config.get("session_transport")
        st = None if st_raw is None else SessionTransport(str(st_raw))
        config = LiveSessionConfig(
            runtime_mode=rm,
            session_transport=st,
            route=str(config.get("route", "")),
            account_id=str(config.get("account_id", "default_account")),
            strategy_id=str(config.get("strategy_id", "default_strategy")),
            write_enabled=bool(config.get("write_enabled", False)),
            live_arm_confirmed=bool(config.get("live_arm_confirmed", False)),
            default_quantity_unit=str(config.get("default_quantity_unit", "base")),
            state_dir=config.get("state_dir"),
        )
        return config

    if config.runtime_mode in {RuntimeMode.BACKTEST, RuntimeMode.REPLAY}:
        if config.write_enabled:
            raise LiveCompositionError(
                f"{config.runtime_mode.value} mode forbids write_enabled=True"
            )
        if config.session_transport is not None:
            raise LiveCompositionError(
                f"{config.runtime_mode.value} mode must not bind an external session_transport"
            )
        return config

    # shadow / paper / live require an explicit session_transport and route
    if config.session_transport not in {SessionTransport.DIRECT, SessionTransport.GATEWAY}:
        raise LiveCompositionError(
            f"{config.runtime_mode.value} mode requires session_transport in ('direct', 'gateway')"
        )
    if not config.route or not config.route.strip():
        raise LiveCompositionError(f"{config.runtime_mode.value} mode requires non-empty route")
    if not config.account_id.strip() or not config.strategy_id.strip():
        raise LiveCompositionError("account_id and strategy_id must be non-empty")
    if config.runtime_mode == RuntimeMode.LIVE and config.write_enabled and not config.live_arm_confirmed:
        raise LiveCompositionError(
            "live mode with write_enabled=True requires explicit live_arm_confirmed=True"
        )
    return config


class ProcessModeFence:
    """Per-process fence preventing accidental mixing of incompatible live transports."""

    _lock = threading.Lock()
    _bound: dict[tuple[int, str, str], tuple[RuntimeMode, SessionTransport | None]] = {}

    @classmethod
    def bind(cls, config: LiveSessionConfig) -> None:
        key = (os.getpid(), config.account_id, config.strategy_id)
        pair = (config.runtime_mode, config.session_transport)
        with cls._lock:
            existing = cls._bound.get(key)
            if existing is not None and existing != pair:
                raise LiveCompositionError(
                    f"Conflicting mode/transport {pair} vs active {existing} for {key[1]}:{key[2]}"
                )
            cls._bound[key] = pair

    @classmethod
    def release(cls, config: LiveSessionConfig) -> None:
        key = (os.getpid(), config.account_id, config.strategy_id)
        with cls._lock:
            cls._bound.pop(key, None)


def create_direct_store(
    session: Any,
    *,
    route: str,
    runtime_mode: RuntimeMode | str = RuntimeMode.PAPER,
    account_id: str = "default_account",
    strategy_id: str = "default_strategy",
    write_enabled: bool = False,
    live_arm_confirmed: bool = False,
    default_quantity_unit: str = "base",
    state_dir: str | Path | None = None,
):
    from ..direct_btapi_store import DirectBtApiStore

    cfg = LiveSessionConfig(
        runtime_mode=RuntimeMode(runtime_mode),
        session_transport=SessionTransport.DIRECT,
        route=route,
        account_id=account_id,
        strategy_id=strategy_id,
        write_enabled=False if RuntimeMode(runtime_mode) == RuntimeMode.SHADOW else write_enabled,
        live_arm_confirmed=live_arm_confirmed,
        default_quantity_unit=default_quantity_unit,
        state_dir=state_dir,
    )
    return DirectBtApiStore(session=session, config=cfg)


def create_gateway_store(
    session: Any,
    *,
    route: str,
    runtime_mode: RuntimeMode | str = RuntimeMode.PAPER,
    account_id: str = "default_account",
    strategy_id: str = "default_strategy",
    write_enabled: bool = False,
    live_arm_confirmed: bool = False,
    default_quantity_unit: str = "base",
    state_dir: str | Path | None = None,
):
    from ..gateway_btapi_store import GatewayBtApiStore

    cfg = LiveSessionConfig(
        runtime_mode=RuntimeMode(runtime_mode),
        session_transport=SessionTransport.GATEWAY,
        route=route,
        account_id=account_id,
        strategy_id=strategy_id,
        write_enabled=False if RuntimeMode(runtime_mode) == RuntimeMode.SHADOW else write_enabled,
        live_arm_confirmed=live_arm_confirmed,
        default_quantity_unit=default_quantity_unit,
        state_dir=state_dir,
    )
    return GatewayBtApiStore(session=session, config=cfg)


def create_live_store(session: Any, config: LiveSessionConfig | dict[str, Any]):
    validated = validate_live_config(config)
    if validated.session_transport == SessionTransport.GATEWAY:
        from ..gateway_btapi_store import GatewayBtApiStore

        return GatewayBtApiStore(session=session, config=validated)
    from ..direct_btapi_store import DirectBtApiStore

    return DirectBtApiStore(session=session, config=validated)


__all__ = [
    "GatewayReadinessProof",
    "LiveRunBinding",
    "LiveSessionConfig",
    "ProcessModeFence",
    "RuntimeMode",
    "SessionTransport",
    "ShadowWriteBlockedError",
    "create_direct_store",
    "create_gateway_store",
    "create_live_store",
    "validate_live_config",
]
