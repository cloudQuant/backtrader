"""I77-03/24: reusable import classification and isolated process probes."""

import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

REPO = Path(__file__).resolve().parents[2]
PROBE = REPO / "tests/iter77/tools/i77_import_probe.py"
spec = importlib.util.spec_from_file_location("i77_import_probe", PROBE)
probe = importlib.util.module_from_spec(spec)
spec.loader.exec_module(probe)


def _probe(*args):
    result = subprocess.run(
        [sys.executable, str(PROBE), *args],
        cwd=REPO,
        env=dict(os.environ, PYTHONPATH=str(REPO)),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.stdout, result.stderr
    report = json.loads(result.stdout.strip().splitlines()[-1])
    assert result.returncode == 0, report.get("error") or result.stderr
    return report


@pytest.mark.parametrize("light", [False, True], ids=["default", "light"])
def test_bare_import_does_not_load_live_modules(light):
    report = _probe(*(["--light"] if light else []))
    assert report["hits"] == []
    assert Path(report["interpreter"]).resolve() == Path(sys.executable).resolve()
    assert Path(report["source"]).resolve() == REPO / "backtrader/__init__.py"


@pytest.mark.parametrize(
    "kind,expected",
    [
        ("bt", "backtrader.brokers.btapi_state.i77_injected"),
        ("sdk", "bt_api_runtime.i77_injected"),
    ],
)
def test_injected_live_imports_are_detected(kind, expected):
    assert expected in _probe("--inject", kind)["hits"]


@pytest.mark.parametrize("kind", ["bt", "sdk"])
def test_clean_gate_rejects_injected_live_modules(kind):
    result = subprocess.run(
        [sys.executable, str(PROBE), "--inject", kind, "--require-clean"],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert json.loads(result.stdout)["hits"]


def test_startup_preload_is_reported_and_rejected(tmp_path):
    (tmp_path / "sitecustomize.py").write_text(
        "import sys, types\n"
        "sys.modules['bt_api_i77_preloaded'] = types.ModuleType('bt_api_i77_preloaded')\n",
        encoding="utf-8",
    )
    result = subprocess.run(
        [sys.executable, str(PROBE), "--require-clean"],
        cwd=REPO,
        env=dict(os.environ, PYTHONPATH=str(tmp_path)),
        capture_output=True,
        text=True,
        timeout=60,
    )
    report = json.loads(result.stdout)
    assert result.returncode != 0
    assert "bt_api_i77_preloaded" in report["baseline_hits"]
    assert "bt_api_i77_preloaded" in report["hits"]
    assert "bt_api_i77_preloaded" not in report["new_hits"]


@pytest.mark.parametrize("module", ['backtrader.brokers.btapi_state.identity', "bt_api_py"])
def test_real_live_import_is_detected(module):
    if module == "bt_api_py" and importlib.util.find_spec(module) is None:
        pytest.skip("bt_api_py is not installed in this environment")
    result = subprocess.run(
        [sys.executable, str(PROBE), "--import-module", module, "--require-clean"],
        cwd=REPO,
        env=dict(os.environ, PYTHONPATH=str(REPO)),
        capture_output=True,
        text=True,
        timeout=60,
    )
    report = json.loads(result.stdout)
    assert report["error"] is None
    assert result.returncode != 0
    assert module in report["hits"]


def test_core_execution_and_l0_are_not_classified_as_live():
    assert probe.live_modules(
        [
            "backtrader._cerebro.execution",
            "backtrader.brokers.bbroker",
            "backtrader.brokers.matching",
            "backtrader.execution_extra",
            "bt_api",
            "bt_api_runtime_extraordinary_other",
        ]
    ) == ["bt_api_runtime_extraordinary_other"]


@pytest.mark.parametrize(
    "module",
    [
        "backtrader.execution",
        "backtrader.service.x",
        'backtrader.brokers.btapi_state',
        'backtrader.brokers.btapi_factor.x',
        'backtrader.brokers.btapi_sessions',
        "backtrader.stores.btapistore",
        "backtrader.brokers.btapibroker.x",
        "backtrader.feeds.btapifeed",
        "backtrader.feeds.direct_btapi_feed",
        "backtrader.stores.base_btapi_store",
        "backtrader.brokers.base_btapi_broker",
        "backtrader.feeds.base_btapi_feed",
        "backtrader.feeds.replay_btapi_feed",
        "backtrader.stores.service_readonly_store",
        "backtrader.research.live_cohort",
        "bt_api_py",
        "bt_api_runtime.child",
    ],
)
def test_registered_modules_are_classified(module):
    assert probe.is_live_module(module)


def test_explicit_runtime_run_control_is_reported_separately():
    assert probe.is_live_module("bt_api_runtime.run_control.run_status")
    assert probe.runtime_control_modules(["bt_api_runtime.run_control.run_status"]) == [
        "bt_api_runtime.run_control.run_status"
    ]


def test_runtime_is_optional_for_backtrader_and_direct_broker():
    script = """
import importlib.abc, sys
class MissingRuntime(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'bt_api_runtime' or fullname.startswith('bt_api_runtime.'):
            raise ModuleNotFoundError('runtime deliberately unavailable', name=fullname)
sys.meta_path.insert(0, MissingRuntime())
import backtrader
from backtrader.brokers.direct_btapi_broker import DirectBtApiBroker
assert DirectBtApiBroker() is not None
assert not any(name == 'bt_api_runtime' or name.startswith('bt_api_runtime.') for name in sys.modules)
try:
    import bt_api_runtime.run_control
except ModuleNotFoundError as exc:
    assert exc.name == 'bt_api_runtime'
else:
    raise AssertionError('explicit optional Runtime unexpectedly available')
"""
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=REPO,
        env=dict(os.environ, PYTHONPATH=str(REPO)), capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("autostart", [False, True])
@pytest.mark.parametrize("market_data_only", [False, True])
def test_direct_store_missing_runtime_fails_before_provider_or_thread_start(
    tmp_path, autostart, market_data_only
):
    script = """
import importlib.abc, sys, threading
class MissingRuntime(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'bt_api_runtime' or fullname.startswith('bt_api_runtime.'):
            raise ModuleNotFoundError('runtime deliberately unavailable', name=fullname)
sys.meta_path.insert(0, MissingRuntime())
from backtrader.stores.direct_btapi_store import DirectBtApiStore
calls = []
def provider(*args, **kwargs):
    calls.append('provider')
    raise AssertionError('provider called')
def start_thread(self):
    calls.append('thread')
    raise AssertionError('thread started')
threading.Thread.start = start_thread
autostart, market_only = (value == '1' for value in sys.argv[1:])
try:
    store = DirectBtApiStore(api_cls=provider, autostart=autostart,
                             config={'market_data_only': market_only,
                                     'exchange_kwargs': {'CTP___FUTURE': {}}})
    if not autostart:
        assert calls == []
        store.start()
except ImportError as exc:
    assert getattr(exc, 'code', None) == 'strategy_state_runtime_unavailable'
else:
    raise AssertionError('Direct start succeeded without Runtime')
assert calls == []
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(int(autostart)), str(int(market_data_only))],
        cwd=tmp_path, env=dict(os.environ, PYTHONPATH=str(REPO)),
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert list(tmp_path.iterdir()) == []


def test_service_readonly_store_operates_without_runtime():
    pytest.importorskip("bt_api_py")
    script = """
import importlib.abc, sys
class MissingRuntime(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if fullname == 'bt_api_runtime' or fullname.startswith('bt_api_runtime.'):
            raise ModuleNotFoundError('runtime deliberately unavailable', name=fullname)
sys.meta_path.insert(0, MissingRuntime())
from tests.unit.feeds.test_service_readonly_observation import make_proxy
from backtrader.stores.btapistore.service_readonly_store import ServiceReadOnlyStore
proxy, account, market, calls = make_proxy()
store = ServiceReadOnlyStore(proxy)
store.start()
assert store.is_connected
assert store.get_cash() == 100.0
store.stop()
assert not store.is_connected and account.closed and market.closed
assert not any(name == 'bt_api_runtime' or name.startswith('bt_api_runtime.') for name in sys.modules)
"""
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=REPO,
        env=dict(os.environ, PYTHONPATH=str(REPO)), capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_retired_backtrader_run_control_is_not_importable():
    assert not (REPO / "backtrader/run_control").exists()
    script = """
import importlib.util
assert importlib.util.find_spec('backtrader.run_control') is None
try:
    import backtrader.run_control
except ModuleNotFoundError as exc:
    assert exc.name == 'backtrader.run_control'
else:
    raise AssertionError('retired run_control unexpectedly importable')
"""
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=REPO,
        env=dict(os.environ, PYTHONPATH=str(REPO)), capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr


def test_retired_backtrader_strategy_state_is_not_importable():
    assert not (REPO / "backtrader/_strategy_state").exists()
    script = """
import importlib.util
import backtrader
assert importlib.util.find_spec('backtrader._strategy_state') is None
assert not hasattr(backtrader, 'read_strategy_identity')
try:
    import backtrader._strategy_state
except ModuleNotFoundError as exc:
    assert exc.name == 'backtrader._strategy_state'
else:
    raise AssertionError('retired strategy state unexpectedly importable')
"""
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=REPO,
        env=dict(os.environ, PYTHONPATH=str(REPO)), capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("scenario", probe.SCENARIOS)
@pytest.mark.parametrize("light", [False, True], ids=["default", "light"])
def test_scenario_can_be_run_independently(scenario, light):
    report = _probe("--scenario", scenario, *(["--light"] if light else []))
    assert report["scenario"] == scenario
    assert report["hits"] == sorted(set(report["hits"]))


@pytest.mark.parametrize("light", [False, True], ids=["default", "light"])
def test_lazy_store_and_broker_public_surface(light):
    script = """
import backtrader as bt
for exports in (bt.stores.__all__, bt.brokers.__all__):
    assert len(exports) == len(set(exports))
assert 'DirectBtApiStore' in bt.stores.__all__
assert 'GatewayBtApiBroker' in bt.brokers.__all__
assert 'VChartFile' in bt.stores.__all__
assert 'TickBroker' in bt.brokers.__all__
assert bt.stores.BtApiStore.__module__ == 'backtrader.stores.btapistore.btapistore'
assert bt.brokers.BtApiBroker.__module__ == 'backtrader.brokers.btapibroker.base_btapi_broker'
"""
    env = dict(os.environ, PYTHONPATH=str(REPO))
    if light:
        env["BACKTRADER_LIGHT_IMPORT"] = "1"
    else:
        env.pop("BACKTRADER_LIGHT_IMPORT", None)
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
