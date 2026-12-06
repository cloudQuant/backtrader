"""Framework-facing ports and lightweight session adapters for L4 ``bt_api_runtime`` (I16-S08)."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any


class _BrokerSessionPort(ABC):
    @abstractmethod
    def poll(self, broker: Any) -> None: ...

    @abstractmethod
    def broker_starting(self, broker: Any) -> None: ...

    @abstractmethod
    def broker_stopping(self, broker: Any) -> None: ...

    @abstractmethod
    def broker_stop_failed(self, broker: Any, error: BaseException) -> None: ...

    @abstractmethod
    def broker_stopped(self, broker: Any, result: Any) -> None: ...


class ServiceExecutionSessionPort(_BrokerSessionPort):
    @abstractmethod
    def _bind_broker(self, broker: Any) -> None: ...


class ManagedRuntimeSessionPort(_BrokerSessionPort):
    @abstractmethod
    def bind_broker(self, broker: Any) -> None: ...

    @abstractmethod
    def broker_binding_failed(self, broker: Any, error: BaseException) -> None: ...


@dataclass
class ServiceExecutionAdapter:
    session: Any

    def poll(self) -> Any:
        return self.session


@dataclass
class ManagedOrderRefreshLoop:
    broker: Any

    def step(self) -> None:
        self.broker.next()


@dataclass
class ServiceStrategyAccountBookView:
    store: Any
    strategy_id: str

    def positions(self) -> Any:
        return self.store.get_verified_strategy_positions(self.strategy_id)


@dataclass
class ServiceExecutionGroupAdapter:
    store: Any


def preflight_service_execution(cerebro: Any, run_kwargs: dict[str, Any], *, error_type: type[Exception]):
    if run_kwargs.get("channel") is not None:
        raise error_type("CHANNEL_MODE_UNSUPPORTED")
    if bool(getattr(cerebro, "_dooptimize", False)):
        raise error_type("OPTIMIZATION_UNSUPPORTED")
    from .btapibroker import BtApiBroker
    from ..cerebro import Cerebro
    from ..stores.btapistore import BtApiStore

    if not isinstance(cerebro, Cerebro):
        raise error_type("INVALID_CEREBRO")
    broker = cerebro.getbroker()
    if not isinstance(broker, BtApiBroker):
        raise error_type("INVALID_BROKER")
    if broker.store is None or not isinstance(broker.store, BtApiStore):
        raise error_type("INVALID_STORE")
    return broker, broker.store


def preflight_managed_runtime(
    cerebro: Any, run_kwargs: dict[str, Any], *, api: Any, error_type: type[Exception]
):
    broker, store = preflight_service_execution(cerebro, run_kwargs, error_type=error_type)
    if getattr(store, "sdk_api", None) is not api:
        raise error_type("MANAGED_RUNTIME_STORE_API_MISMATCH")
    return broker, store


__all__ = [
    "ManagedOrderRefreshLoop",
    "ManagedRuntimeSessionPort",
    "ServiceExecutionAdapter",
    "ServiceExecutionGroupAdapter",
    "ServiceExecutionSessionPort",
    "ServiceStrategyAccountBookView",
    "preflight_managed_runtime",
    "preflight_service_execution",
]
