"""Shared-gateway ``GatewayTradingSession`` store specialization (I16-S08)."""

from __future__ import annotations

from typing import Any

from .btapistore.btapi_composition import LiveSessionConfig, RuntimeMode, SessionTransport
from .btapistore.btapistore import BtApiStore


class GatewayBtApiStore(BtApiStore):
    """Store bound explicitly to ``session_transport='gateway'`` (`GatewayTradingSession`)."""

    _gateway_mode = True

    def __init__(
        self,
        session: Any = None,
        *,
        config: LiveSessionConfig | None = None,
        runtime_mode: RuntimeMode | str = RuntimeMode.PAPER,
        route: str = "default",
        account_id: str = "default_account",
        strategy_id: str = "default_strategy",
        write_enabled: bool = False,
        live_arm_confirmed: bool = False,
        default_quantity_unit: str = "base",
        state_dir: str | None = None,
        contract_metadata: dict[str, dict[str, Any]] | None = None,
    ) -> None:
        if config is not None and config.session_transport != SessionTransport.GATEWAY:
            raise ValueError("GatewayBtApiStore requires session_transport='gateway'")
        super().__init__(
            session=session,
            config=config,
            runtime_mode=runtime_mode,
            session_transport=SessionTransport.GATEWAY,
            route=route,
            account_id=account_id,
            strategy_id=strategy_id,
            write_enabled=write_enabled,
            live_arm_confirmed=live_arm_confirmed,
            default_quantity_unit=default_quantity_unit,
            state_dir=state_dir,
            contract_metadata=contract_metadata,
        )


__all__ = ["GatewayBtApiStore"]
