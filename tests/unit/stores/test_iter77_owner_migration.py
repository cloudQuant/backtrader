"""Iteration 77: owner imports, retired paths and remaining patch seams."""

from importlib import import_module
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize(
    ("legacy", "canonical", "symbol"),
    [
        (
            "backtrader.execution.managed_execution",
            "backtrader.stores.btapistore.managed_execution",
            "ManagedExecutionAdapterError",
        ),
        (
            "backtrader.execution.sdk_command_runtime",
            "backtrader.stores.btapistore.sdk_command_runtime",
            "SdkCommandRuntime",
        ),
        (
            "backtrader.execution.store_order_projection",
            "backtrader.stores.btapistore.store_order_projection",
            "extract_dataname",
        ),
        (
            "backtrader.service.sdk_reconciliation_adapter",
            "backtrader.stores.btapistore.sdk_reconciliation_adapter",
            "SdkReconciliationAdapter",
        ),
        (
            "backtrader.service.service_execution_group",
            "backtrader.stores.btapistore.service_execution_group",
            "ServiceExecutionGroupAdapter",
        ),
        (
            "backtrader.service.gateway_market_adapter",
            "backtrader.feeds.btapifeed.gateway_market_adapter",
            "GatewayMarketAdapter",
        ),
        (
            "backtrader.service.service_execution_adapter",
            "backtrader.brokers.btapibroker.service_execution_adapter",
            "ServiceExecutionAdapter",
        ),
        (
            "backtrader.service.service_strategy_account_book",
            "backtrader.brokers.btapibroker.service_strategy_account_book",
            "ServiceStrategyAccountBookError",
        ),
        (
            "backtrader.service.service_refresh_loop",
            "backtrader.brokers.btapibroker.service_refresh_loop",
            "ManagedOrderRefreshLoop",
        ),
        (
            "backtrader.service.service_recovery_attestation",
            "backtrader.brokers.btapibroker.service_recovery_attestation",
            "SERVICE_RECOVERY_ATTESTOR",
        ),
        (
            "backtrader.service.service_read_proxy",
            "backtrader.stores.btapistore.service_read_proxy",
            "ServiceReadProxy",
        ),
    ],
)
def test_owner_path_exists_and_legacy_path_is_retired(legacy, canonical, symbol):
    assert getattr(import_module(canonical), symbol) is not None
    with pytest.raises(ModuleNotFoundError) as exc:
        import_module(legacy)
    assert exc.value.name in {legacy, "backtrader.execution", "backtrader.service"}


@pytest.mark.parametrize(
    ("package", "name"),
    [
        ("backtrader.feeds.btapifeed", "DirectBtApiFeed"),
        ("backtrader.feeds.btapifeed", "GatewayBtApiFeed"),
        ("backtrader.stores.btapistore", "DirectBtApiStore"),
        ("backtrader.stores.btapistore", "GatewayBtApiStore"),
        ("backtrader.brokers.btapibroker", "DirectBtApiBroker"),
        ("backtrader.brokers.btapibroker", "GatewayBtApiBroker"),
    ],
)
def test_mode_specific_legacy_modules_preserve_class_identity(package, name):
    import re

    module_name = re.sub(r"(?<!^)(?=[A-Z])", "_", name).lower().replace("_bt_api_", "_btapi_")
    parent = import_module(package)
    module = import_module(f"{package}.{module_name}")
    assert getattr(module, name) is getattr(parent, name)


def test_gateway_config_uses_owner_and_retires_legacy_path():
    assert import_module("backtrader.stores.btapistore.gateway_config") is not None
    with pytest.raises(ModuleNotFoundError) as exc:
        import_module("backtrader.service.gateway_config")
    assert exc.value.name in {"backtrader.service", "backtrader.service.gateway_config"}


def test_gateway_reconnect_reads_legacy_module_patch(monkeypatch):
    from backtrader.stores.btapistore import _store_execution as workflow
    from backtrader.stores.btapistore import gateway_config

    store = SimpleNamespace(_gateway_mode=True)
    expected = object()
    monkeypatch.setattr(
        gateway_config, "reconnect_gateway_store", lambda *_args, **_kwargs: expected
    )
    assert workflow.gateway_reconnect(store, timeout=1.0) is expected
