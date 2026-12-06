"""Read-only Backtrader store bound to ``RuntimeMode.SHADOW`` (I16-S08)."""

from __future__ import annotations

from typing import Any

from .base_btapi_store import BaseBtApiStore
from .btapi_composition import RuntimeMode, SessionTransport


class ServiceReadOnlyStore(BaseBtApiStore):
    """Observation-only store guaranteeing zero external order writes."""

    def __init__(
        self,
        session: Any,
        *,
        route: str = "default",
        session_transport: SessionTransport | str = SessionTransport.GATEWAY,
        account_id: str = "default_account",
        strategy_id: str = "readonly_observer",
    ) -> None:
        super().__init__(
            session=session,
            runtime_mode=RuntimeMode.SHADOW,
            session_transport=SessionTransport(session_transport),
            route=route,
            account_id=account_id,
            strategy_id=strategy_id,
            write_enabled=False,
        )


__all__ = ["ServiceReadOnlyStore"]
