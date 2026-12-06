"""Read-only observation proxy over ``UnifiedTradingSessionProtocol`` (I16-S08)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from bt_api_base.contracts import (
    AccountSummary,
    BarSnapshot,
    OrderBookSnapshot,
    OrderSnapshot,
    PositionSnapshot,
)


class ServiceReadProxyError(RuntimeError):
    def __init__(self, code: str) -> None:
        if type(code) is not str or not code or not code.isascii():
            raise ValueError("code must be a finite ASCII identifier")
        self.code = code
        super().__init__(code)


class ServiceReadProxy:
    """Read-only market & account observation adapter with zero write surface."""

    service_read_only = True
    read_only = True

    def __init__(self, session: Any, feeds: Mapping[str, Any] | None = None) -> None:
        if session is None:
            raise ServiceReadProxyError("SESSION_REQUIRED")
        self._session = session
        self._feeds = dict(feeds or {})

    def account_summary(self, route: str) -> AccountSummary:
        return self._session.get_account_summary(route)

    def account_positions(self, route: str) -> tuple[PositionSnapshot, ...]:
        return self._session.list_account_positions(route).unwrap_verified()

    def open_orders(
        self, route: str, *, strategy_id: str | None = None
    ) -> tuple[OrderSnapshot, ...]:
        return self._session.list_open_orders(route, strategy_id=strategy_id).unwrap_verified()

    def bars(
        self,
        route: str,
        symbol: str,
        timeframe: str = "1m",
        *,
        limit: int = 200,
        start_utc: datetime | None = None,
        end_utc: datetime | None = None,
    ) -> tuple[BarSnapshot, ...]:
        return self._session.get_bars(
            route, symbol, timeframe, limit=limit, start_utc=start_utc, end_utc=end_utc
        )

    def orderbook(self, route: str, symbol: str, depth: int = 20) -> OrderBookSnapshot:
        return self._session.get_orderbook(route, symbol, depth=depth)


__all__ = ["ServiceReadProxy", "ServiceReadProxyError"]
