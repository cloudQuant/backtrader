"""Framework-facing ports and adapters for explicitly managed sessions."""

from abc import ABC, abstractmethod
from importlib import import_module


class _BrokerSessionPort(ABC):
    @abstractmethod
    def poll(self, broker):
        """Perform one owner-thread maintenance step."""

    @abstractmethod
    def broker_starting(self, broker):
        """Observe Broker startup."""

    @abstractmethod
    def broker_stopping(self, broker):
        """Observe Broker shutdown before resource cleanup."""

    @abstractmethod
    def broker_stop_failed(self, broker, error):
        """Observe an unconfirmed Broker shutdown."""

    @abstractmethod
    def broker_stopped(self, broker, result):
        """Observe the Broker shutdown result."""


class ServiceExecutionSessionPort(_BrokerSessionPort):
    """Nominal port for the explicit service-execution session."""

    @abstractmethod
    def _bind_broker(self, broker):
        """Bind the exact Broker for this session."""


class ManagedRuntimeSessionPort(_BrokerSessionPort):
    """Nominal port for the explicitly supplied managed runtime."""

    @abstractmethod
    def bind_broker(self, broker):
        """Bind the exact Broker for this session."""

    @abstractmethod
    def broker_binding_failed(self, broker, error):
        """Record failure after Broker binding."""


def preflight_service_execution(cerebro, run_kwargs, *, error_type):
    """Validate the framework objects for one service-execution session."""
    if "channel" in run_kwargs and run_kwargs["channel"] is not None:
        raise error_type("CHANNEL_MODE_UNSUPPORTED")
    if bool(getattr(cerebro, "_dooptimize", False)):
        raise error_type("OPTIMIZATION_UNSUPPORTED")

    from backtrader.brokers.btapibroker import BtApiBroker
    from backtrader.cerebro import Cerebro
    from backtrader.stores.btapistore import BtApiStore

    if not isinstance(cerebro, Cerebro):
        raise error_type("INVALID_CEREBRO")
    broker = cerebro.getbroker()
    if not isinstance(broker, BtApiBroker):
        raise error_type("INVALID_BROKER")
    if broker.store is None or not isinstance(broker.store, BtApiStore):
        raise error_type("INVALID_STORE")
    store = broker.store
    if getattr(cerebro, "_broker", None) is not broker:
        raise error_type("BROKER_MISMATCH")
    if bool(getattr(store, "_service_read_only", False)):
        raise error_type("READ_ONLY_SERVICE_UNSUPPORTED")
    if broker._is_market_data_only():
        raise error_type("MARKET_DATA_ONLY_UNSUPPORTED")
    if (
        bool(getattr(broker, "_live_started", False))
        or bool(getattr(broker, "_startup_ready", False))
        or bool(getattr(store, "_started", False))
        or bool(store.is_connected)
        or bool(store.managed_execution_active)
        or bool(store.service_execution_group_active)
        or getattr(store, "_cerebro_managed_lifecycle", True) is False
        or getattr(broker, "_service_execution_session", None) is not None
    ):
        raise error_type("BROKER_OR_STORE_ALREADY_ACTIVE")
    if not callable(getattr(broker, "attach_service_execution_session", None)):
        raise error_type("BROKER_SESSION_HOOK_UNAVAILABLE")
    return broker, store


def preflight_managed_runtime(cerebro, run_kwargs, *, api, error_type):
    """Validate the framework objects for one managed-runtime session."""
    if "channel" in run_kwargs and run_kwargs["channel"] is not None:
        raise error_type("MANAGED_RUNTIME_CHANNEL_MODE_UNSUPPORTED")
    if bool(getattr(cerebro, "_dooptimize", False)):
        raise error_type("MANAGED_RUNTIME_OPTIMIZATION_UNSUPPORTED")

    try:
        from backtrader.brokers.btapibroker import BtApiBroker
        from backtrader.cerebro import Cerebro
        from backtrader.stores.btapistore import BtApiStore
    except Exception:
        raise error_type("MANAGED_RUNTIME_BACKTRADER_TYPES_UNAVAILABLE") from None

    if not isinstance(cerebro, Cerebro):
        raise error_type("MANAGED_RUNTIME_CEREBRO_INVALID")
    broker = cerebro.getbroker()
    if not isinstance(broker, BtApiBroker) or getattr(cerebro, "_broker", None) is not broker:
        raise error_type("MANAGED_RUNTIME_BROKER_INVALID")
    store = getattr(broker, "store", None)
    if not isinstance(store, BtApiStore):
        raise error_type("MANAGED_RUNTIME_STORE_INVALID")
    if getattr(cerebro, "signals", None):
        raise error_type("MANAGED_RUNTIME_SIGNALS_UNSUPPORTED")
    if len(getattr(cerebro, "strats", ())) > 1:
        raise error_type("MANAGED_RUNTIME_MULTIPLE_STRATEGY_RUNS_UNSUPPORTED")
    if (
        bool(getattr(broker, "_live_started", False))
        or bool(getattr(broker, "_startup_ready", False))
        or bool(getattr(store, "_started", False))
        or store.is_connected is not False
        or bool(getattr(store, "managed_execution_active", False))
        or getattr(store, "_cerebro_managed_lifecycle", True) is False
        or getattr(broker, "_service_execution_session", None) is not None
        or getattr(broker, "_managed_runtime_session", None) is not None
    ):
        raise error_type("MANAGED_RUNTIME_BROKER_OR_STORE_ALREADY_ACTIVE")
    if getattr(store, "sdk_api", None) is not api:
        raise error_type("MANAGED_RUNTIME_STORE_API_MISMATCH")
    if not callable(getattr(broker, "attach_managed_runtime_session", None)):
        raise error_type("MANAGED_RUNTIME_BROKER_HOOK_UNAVAILABLE")
    return broker, store


_ADAPTERS = {
    "ServiceExecutionAdapter": ".btapibroker.service_execution_adapter",
    "ManagedOrderRefreshLoop": ".btapibroker.service_refresh_loop",
    "ServiceStrategyAccountBookView": ".btapibroker.service_strategy_account_book",
    "ServiceExecutionGroupAdapter": "backtrader.stores.btapistore.service_execution_group",
}


def __getattr__(name):
    module_name = _ADAPTERS.get(name)
    if module_name is None:
        raise AttributeError("module {!r} has no attribute {!r}".format(__name__, name))
    value = getattr(import_module(module_name, __package__), name)
    globals()[name] = value
    return value


__all__ = [
    "ServiceExecutionSessionPort",
    "ManagedRuntimeSessionPort",
    "preflight_service_execution",
    "preflight_managed_runtime",
    *_ADAPTERS,
]
