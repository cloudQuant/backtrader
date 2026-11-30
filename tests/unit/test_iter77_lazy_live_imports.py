"""Iteration 77 I77-24: default and LIGHT_IMPORT package probes."""

import os
from pathlib import Path
import subprocess
import sys

REPO = Path(__file__).resolve().parents[2]


def _probe(light):
    env = dict(os.environ, PYTHONPATH=str(REPO))
    if light:
        env["BACKTRADER_LIGHT_IMPORT"] = "1"
    else:
        env.pop("BACKTRADER_LIGHT_IMPORT", None)
    script = """
import json
import sys
before = set(sys.modules)
import backtrader as bt
live_prefixes = ('backtrader.execution', 'backtrader.service', 'backtrader.live_state', 'backtrader.live_trading', 'backtrader.factor_execution')
btapi_markers = ('btapi', '_btapi', 'direct_btapi', 'gateway_btapi', 'replay_btapi', 'base_btapi', 'service_readonly')
hits = sorted(
    name for name in set(sys.modules) - before
    if name != 'backtrader._cerebro.execution'
    and (any(name == prefix or name.startswith(prefix + '.') for prefix in live_prefixes)
         or any(marker in name.rsplit('.', 1)[-1] for marker in btapi_markers))
)
assert 'DirectBtApiStore' in bt.stores.__all__
assert 'GatewayBtApiBroker' in bt.brokers.__all__
assert 'VChartFile' in bt.stores.__all__
assert 'TickBroker' in bt.brokers.__all__
print(json.dumps({'hits': hits, 'store_all': sorted(bt.stores.__all__), 'broker_all': sorted(bt.brokers.__all__)}))
store = bt.stores.BtApiStore
broker = bt.brokers.BtApiBroker
assert store.__module__ == 'backtrader.stores.btapistore.btapistore'
assert broker.__module__ == 'backtrader.brokers.btapibroker.base_btapi_broker'
"""
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return __import__("json").loads(result.stdout.strip().splitlines()[-1])


def test_default_import_does_not_load_live_modules_until_attribute_access():
    result = _probe(light=False)
    assert result["hits"] == []
    assert result["store_all"] == sorted(set(result["store_all"]))
    assert result["broker_all"] == sorted(set(result["broker_all"]))


def test_light_import_has_the_same_public_store_and_broker_surface():
    result = _probe(light=True)
    assert result["hits"] == []
    assert result["store_all"] == sorted(set(result["store_all"]))
    assert result["broker_all"] == sorted(set(result["broker_all"]))
