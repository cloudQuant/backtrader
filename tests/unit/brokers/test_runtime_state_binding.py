"""Explicit live state binding is versioned and fails before Store startup."""

import os
import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest

ROOT = Path(__file__).resolve().parents[3]


def _python(script):
    result = subprocess.run(
        [sys.executable, "-c", dedent(script)],
        cwd=ROOT,
        env=os.environ.copy(),
        text=True,
        capture_output=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_missing_runtime_refuses_direct_start_before_store_lifecycle():
    _python("""
        import importlib.abc
        import sys
        class DenyRuntime(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname == 'bt_api_runtime' or fullname.startswith('bt_api_runtime.'):
                    raise ModuleNotFoundError(fullname)
        sys.meta_path.insert(0, DenyRuntime())
        import backtrader
        from backtrader.stores.direct_btapi_store import DirectBtApiStore
        from backtrader.stores.btapistore import _store_lifecycle
        store = DirectBtApiStore(config={'exchange_kwargs': {'CTP___FUTURE': {}}})
        calls = []
        _store_lifecycle.start = lambda *a, **kw: calls.append('store-start')
        try:
            store.start()
        except ImportError as exc:
            assert exc.code == 'strategy_state_runtime_unavailable'
            assert 'bt-api-runtime>=0.4' in str(exc)
        else:
            raise AssertionError('missing runtime must be refused')
        assert calls == []
        assert 'bt_api_runtime' not in sys.modules
        from backtrader.stores.btapistore import _store_bootstrap
        _store_bootstrap.__init__ = lambda *a, **kw: calls.append('store-construct')
        try:
            DirectBtApiStore(config={'exchange_kwargs': {'CTP___FUTURE': {}}}, autostart=True)
        except ImportError as exc:
            assert exc.code == 'strategy_state_runtime_unavailable'
        else:
            raise AssertionError('autostart without runtime must be refused')
        assert calls == []
        """)


@pytest.mark.parametrize("version", [True, 0, 2, "1"])
def test_wrong_runtime_api_version_is_refused_before_live_state_import(version):
    _python(f"""
        import bt_api_runtime.strategy_state as state
        state.STATE_API_VERSION = {version!r}
        try:
            import backtrader.brokers.btapi_state
        except ImportError as exc:
            assert exc.code == 'strategy_state_runtime_api_mismatch'
        else:
            raise AssertionError('wrong runtime API must be refused')
        """)


def test_gateway_start_checks_version_before_reading_store_or_acquiring_lock():
    _python("""
        import bt_api_runtime.strategy_state as state
        from backtrader.stores.btapistore.gateway_config import start_gateway_store
        state.STATE_API_VERSION = True
        class UntouchableStore:
            def __getattribute__(self, name):
                raise AssertionError('store touched before runtime preflight: ' + name)
        try:
            start_gateway_store(UntouchableStore(), data=None, broker=None, error_type=RuntimeError)
        except ImportError as exc:
            assert exc.code == 'strategy_state_runtime_api_mismatch'
        else:
            raise AssertionError('wrong runtime API must be refused')
        """)


def test_runtime_with_missing_sequence_contract_is_refused():
    _python("""
        import bt_api_runtime.strategy_state as state
        state.SequenceAllocator = object
        try:
            import backtrader.brokers.btapi_state
        except ImportError as exc:
            assert exc.code == 'strategy_state_runtime_api_mismatch'
        else:
            raise AssertionError('incompatible runtime port must be refused')
        """)


def test_runtime_allocator_identity_and_order_error_mapping(tmp_path, monkeypatch):
    from backtrader.brokers.btapi_state import LiveStateError, StrategyStateDir
    from backtrader.brokers.btapi_state import order_ref
    from backtrader.order import OrderRefError
    from bt_api_runtime.strategy_state.sequence import SequenceAllocator

    state = StrategyStateDir.initialize(tmp_path, mode="direct")
    allocator = state.sequence
    assert type(allocator) is SequenceAllocator
    allocator.observe_ref(73)
    before = allocator.read()
    assert order_ref.restore_sequence_ref_basis(allocator) >= 74
    assert allocator.read() == before
    with pytest.raises(TypeError):
        order_ref.restore_sequence_ref_basis(object())

    def reject(_high_water):
        raise OrderRefError("ref_basis_shadowed", "ExampleOrder")

    monkeypatch.setattr(order_ref, "restore_order_ref_basis", reject)
    with pytest.raises(LiveStateError) as caught:
        order_ref.restore_sequence_ref_basis(allocator)
    assert (caught.value.code, caught.value.detail) == ("ref_basis_shadowed", "ExampleOrder")

    def reject_high_water(_high_water):
        raise OrderRefError("invalid_ref_high_water")

    monkeypatch.setattr(order_ref, "restore_order_ref_basis", reject_high_water)
    with pytest.raises(LiveStateError) as caught:
        order_ref.restore_sequence_ref_basis(allocator)
    assert caught.value.code == "invalid_ref_high_water"
