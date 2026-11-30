"""Core account-book failures keep their scope without importing live code."""

import math
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from backtrader.account_book import ServiceStrategyAccountBookError
from backtrader.analyzers._strategy_scope import cash_value
from backtrader.observers._strategy_scope import observe
from backtrader.sizer import Sizer, _strategy_cash


class _CashSizer(Sizer):
    def _getsizing(self, comminfo, cash, data, isbuy):
        return cash


class _Broker:
    def getcommissioninfo(self, data):
        return SimpleNamespace(stocklike=True)

    def getcash(self):
        return 123


def test_error_is_the_same_object_exported_by_the_live_view():
    from backtrader.brokers.btapibroker.service_strategy_account_book import ServiceStrategyAccountBookError as exported

    assert exported is ServiceStrategyAccountBookError


def test_missing_bound_sizer_port_fails_before_reading_broker_cash():
    class Broker(_Broker):
        def getcash(self):
            raise AssertionError("account-wide cash must not be read")

    sizer = _CashSizer()
    sizer.set(SimpleNamespace(account_book=object()), Broker())
    with pytest.raises(ValueError, match="STRATEGY_ACCOUNT_BOOK_UNAVAILABLE"):
        sizer.getsizing(None, True)


def test_unbound_sizer_and_analyzer_use_broker():
    broker = _Broker()
    strategy = SimpleNamespace(broker=broker)
    sizer = _CashSizer()
    sizer.set(strategy, broker)
    assert sizer.getsizing(None, True) == 123
    assert cash_value(strategy) == 123


def test_scoped_errors_keep_codes_and_observer_nan():
    book = SimpleNamespace(
        snapshot=lambda: SimpleNamespace(
            financial_available=False, financial_error_code="STRATEGY_CASH_UNAVAILABLE"
        )
    )
    with pytest.raises(ValueError, match="STRATEGY_CASH_UNAVAILABLE"):
        _strategy_cash(book, SimpleNamespace(stocklike=True), "Sizer")
    strategy = SimpleNamespace(account_book=book)
    observer = SimpleNamespace(_owner=strategy)

    def unavailable():
        raise ServiceStrategyAccountBookError("STRATEGY_VALUE_UNAVAILABLE")

    assert math.isnan(observe(observer, "value", unavailable))
    assert observer._strategy_financial_unavailable == {"value": "STRATEGY_VALUE_UNAVAILABLE"}


def test_unbound_account_consumers_run_with_sdk_imports_blocked():
    probe = Path(__file__).resolve().parents[1] / "iter77" / "tools" / "i77_import_probe.py"
    script = """
import importlib.abc, runpy, sys
class BlockSdk(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname.startswith("bt_api_"):
            raise ModuleNotFoundError("SDK blocked by test")
sys.meta_path.insert(0, BlockSdk())
sys.argv = [sys.argv[1], "--scenario", "account_consumers"]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(probe)], capture_output=True, text=True, check=True
    )
    report = json.loads(result.stdout)
    assert report["error"] is None
    assert report["hits"] == []
