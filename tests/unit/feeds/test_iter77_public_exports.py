"""Public market-factor feed exports remain lazy after their package move."""

import os
from pathlib import Path
import subprocess
import sys
from textwrap import dedent

import pytest

REPO = Path(__file__).resolve().parents[3]


def _run_probe(script, light):
    env = dict(os.environ, PYTHONPATH=str(REPO))
    if light:
        env["BACKTRADER_LIGHT_IMPORT"] = "1"
    else:
        env.pop("BACKTRADER_LIGHT_IMPORT", None)
    result = subprocess.run(
        [sys.executable, "-c", dedent(script)],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.mark.parametrize("light", (False, True), ids=("default", "light"))
def test_market_factor_exports_and_star_import(light):
    _run_probe(
        """
        import importlib
        import sys
        import backtrader.feeds as feeds

        names = {
            'MarketFactorSourceBinding', 'MarketFactorSourceCalendar',
            'MarketFactorSourceError', 'MarketFactorTickProjection',
            'project_market_factor_tick',
        }
        module_name = 'backtrader.feeds.btapifeed.market_factor_source'
        assert module_name not in sys.modules
        assert names <= set(feeds.__all__)
        assert names <= set(dir(feeds))
        assert module_name not in sys.modules

        from backtrader.feeds import (
            MarketFactorSourceBinding, MarketFactorSourceCalendar,
            MarketFactorSourceError, MarketFactorTickProjection,
            project_market_factor_tick,
        )
        module = importlib.import_module(module_name)
        explicit = locals()
        for name in names:
            assert explicit[name] is getattr(module, name)
            assert getattr(feeds, name) is getattr(module, name)
            assert feeds.__dict__[name] is getattr(module, name)

        star = {}
        exec('from backtrader.feeds import *', star)
        for name in names:
            assert star[name] is getattr(module, name)
        """,
        light,
    )


@pytest.mark.parametrize("light", (False, True), ids=("default", "light"))
def test_market_factor_exports_without_sdk(light):
    _run_probe(
        """
        import importlib.abc
        import sys

        class BlockSDK(importlib.abc.MetaPathFinder):
            def find_spec(self, fullname, path=None, target=None):
                if fullname == 'bt_api_py' or fullname.startswith('bt_api_py.'):
                    raise ModuleNotFoundError('blocked optional SDK', name=fullname)
                return None

        sys.meta_path.insert(0, BlockSDK())
        import backtrader.feeds as feeds
        try:
            feeds.MarketFactorSourceBinding
        except ModuleNotFoundError as exc:
            assert exc.name.startswith('bt_api_py')
        else:
            raise AssertionError('missing SDK must remain unavailable')
        """,
        light,
    )


@pytest.mark.parametrize("light", (False, True), ids=("default", "light"))
def test_public_pandas_feed_runs_default_three_bar_backtest(light):
    _run_probe(
        """
        import sys
        import pandas as pd
        import backtrader as bt

        assert 'backtrader.feeds.btapifeed' not in sys.modules
        assert 'backtrader.execution' not in sys.modules
        from backtrader.feeds.pandafeed import PandasData
        from backtrader.observers.broker import Broker
        assert bt.feeds.PandasData is PandasData
        assert bt.observers.Broker is Broker

        class Strategy(bt.Strategy):
            def __init__(self):
                self.closes = []

            def next(self):
                self.closes.append(float(self.data.close[0]))

        prices = [1.0, 2.0, 3.0]
        frame = pd.DataFrame(
            {'open': prices, 'high': prices, 'low': prices,
             'close': prices, 'volume': [1, 1, 1]},
            index=pd.date_range('2025-01-01', periods=3),
        )
        cerebro = bt.Cerebro()
        cerebro.adddata(bt.feeds.PandasData(dataname=frame))
        cerebro.addstrategy(Strategy)
        strategy = cerebro.run()[0]
        assert strategy.closes == prices
        assert any(isinstance(observer, Broker) for observer in strategy.observers)
        """,
        light,
    )


def test_light_and_default_feed_and_observer_public_surfaces_match():
    script = """
        import json
        import types
        import backtrader as bt
        observers = {}
        exec('from backtrader.observers import *', observers)
        public = {}
        for name, value in observers.items():
            if not name.startswith('_'):
                public[name] = (value.__name__ if isinstance(value, types.ModuleType)
                                else getattr(value, '__module__', None))
        print(json.dumps({'feeds': sorted(bt.feeds.__all__),
                          'observers': public}, sort_keys=True))
    """
    assert _run_probe(script, False) == _run_probe(script, True)
