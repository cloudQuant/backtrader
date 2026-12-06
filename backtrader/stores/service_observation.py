"""Provider-neutral read-only service observation bridge for Backtrader."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .btapistore.service_read_proxy import ServiceReadProxy, ServiceReadProxyError


class ServiceObservationError(ServiceReadProxyError):
    """Error raised when a read-only observation binding fails validation."""


@dataclass(frozen=True, slots=True)
class ServiceFeedBinding:
    route: str
    symbol: str
    timeframe: str = "1m"


@dataclass(frozen=True, slots=True)
class ServiceOrderBookBinding:
    route: str
    symbol: str
    depth: int = 20


def open_service_observation_proxy(
    session: Any,
    feeds: Mapping[str, ServiceFeedBinding | ServiceOrderBookBinding],
) -> ServiceReadProxy:
    if session is None:
        raise ServiceObservationError("OBSERVATION_SESSION_REQUIRED")
    return ServiceReadProxy(session, feeds)


__all__ = [
    "ServiceFeedBinding",
    "ServiceObservationError",
    "ServiceOrderBookBinding",
    "open_service_observation_proxy",
]
