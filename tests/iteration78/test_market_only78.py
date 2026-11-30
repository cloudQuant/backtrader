"""Market-only mode rejects bar callbacks it cannot currently provide."""
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
BASE = ROOT / 'examples/live/007_ctp_gateway'


def load(name):
    spec = importlib.util.spec_from_file_location('_i78_market_' + name, BASE / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


runner = load('market_only_runner')
cli = load('market_only_cli')
UNSUPPORTED = ('mixbroker_single_symbol_gateway', 'mixbroker_pair_arbitrage_gateway')


@pytest.mark.parametrize('name', UNSUPPORTED)
def test_api_refuses_before_identity_session_or_reader(name, tmp_path, monkeypatch):
    def unreachable(*args, **kwargs):
        raise AssertionError('must not allocate identity or construct session')
    monkeypatch.setattr(runner, 'create_market_only_run_identity', unreachable)
    monkeypatch.setattr(runner, 'CtpGatewayMarketOnlySession', unreachable)
    with pytest.raises(runner.MarketOnlyError, match='MARKET_ONLY_BAR_SOURCE_UNSUPPORTED'):
        runner.run_market_only(name, connection=object(), run_root=tmp_path, run_seconds=1)
    with pytest.raises(runner.MarketOnlyError, match='MARKET_ONLY_BAR_SOURCE_UNSUPPORTED'):
        runner._create_cerebro(name, unreachable)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize('name', UNSUPPORTED)
def test_cli_refuses_before_lease_or_resource_reads(name, tmp_path):
    def unreachable(*args, **kwargs):
        raise AssertionError('must not acquire lease or read resources')
    with pytest.raises(SystemExit) as exc:
        cli.main(['--strategy',name,'--duration-seconds','1','--resource-root',str(tmp_path)],
                 lease_factory=unreachable, resource_loader=unreachable,runner=unreachable)
    assert exc.value.code == 2
    assert list(tmp_path.iterdir()) == []


class FiniteReader:
    def __init__(self, ticks):
        self.ticks = list(ticks)
        self.finished = False
    def start(self): pass
    def poll(self, timeout_ms=20):
        if self.ticks: return self.ticks.pop(0)
        self.finished = True
        return None


@pytest.mark.parametrize('name', ['tickbroker_single_symbol_gateway','bbroker_5s_single_symbol_gateway'])
def test_supported_tick_and_five_second_paths_receive_observations(name):
    start=datetime(2026,1,2,2,tzinfo=timezone.utc)
    ticks=[runner.MarketOnlyTick('rb2701',100+i,start+timedelta(seconds=5*i)) for i in range(5)]
    readers=[]
    def create(symbol,venue):
        reader=FiniteReader(ticks)
        readers.append(reader)
        return reader
    cerebro=runner._create_cerebro(name,create)
    strategy=cerebro.run(runonce=False,preload=False,exactbars=1)[0]
    assert strategy.market_only_tick_count == len(ticks)
    assert strategy.datas[0]._observed_ticks == len(ticks)
    assert all(reader.finished for reader in readers)
    assert not strategy.broker.orders
    if '5s' in name:
        assert strategy.bar_counts['rb2701'] > 0
