"""Compatibility exports for the Feed-owned Gateway market adapter."""

from ..feeds.btapifeed.gateway_market_adapter import (  # noqa: F401
    GatewayMarketAdapter,
    _acquire_failed_without_lease,
    _market_lease_acquirer,
    _new_session_proves_cursor_isolation,
    _same_session_lease_release_proves_cursor_isolation,
    _session_generation,
    _session_runtime_terminated_after_failure,
    begin_gateway_market_session_drain,
    end_gateway_market_session_drain,
    resume_gateway_market_session_drain,
)

__all__ = ("GatewayMarketAdapter",)
