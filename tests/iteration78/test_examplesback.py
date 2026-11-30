"""Focused, synthetic regression checks for iteration 78 example callers."""
import importlib.util
import math
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

ROOT = Path(__file__).resolve().parents[2]


def load_file(name, relpath):
    path = ROOT / relpath
    sys.path.insert(0, str(path.parent))
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.pop(0)


def test_bond_uses_current_time_and_lowest_score_runonce_modes():
    import backtrader as bt
    m = load_file('i78_bonds', 'examples/backtest/001_multi_extend_data/strategy_multi_extend_data.py')
    index = pd.to_datetime(['2024-01-30', '2024-01-31', '2024-02-01', '2024-02-02'])
    cols = ['open', 'high', 'low', 'close', 'volume', 'pure_bond_value',
            'convert_value', 'pure_bond_premium_rate', 'convert_premium_rate']
    def frame(price, rate, count):
        return pd.DataFrame([[price, price, price, price, 100, 100, 100, rate, rate]] * count,
                            index=index[:count], columns=cols)
    outcomes = []
    for runonce, count in [(True, 4), (False, 4), (True, 2)]:
        rankings = []
        class Capture(m.BondConvertTwoFactor):
            def get_target_symbol(self):
                result = super().get_target_symbol()
                rankings.append((self.datas[0].datetime.date(0), result))
                return result
            def log(self, *args, **kwargs):
                pass
        c = bt.Cerebro(stdstats=False)
        c.adddata(m.ExtendPandasFeed(dataname=frame(100, 1, count)), name='index')
        c.adddata(m.ExtendPandasFeed(dataname=frame(90, 1, count)), name='a')
        c.adddata(m.ExtendPandasFeed(dataname=frame(90, 1, count)), name='b')
        c.adddata(m.ExtendPandasFeed(dataname=frame(150, 30, count)), name='z')
        c.addstrategy(Capture, hold_percent=1)
        c.run(runonce=runonce)
        assert [item[0] for item in rankings[0][1]] == ['a', 'b', 'z']
        outcomes.append(rankings[0])
    assert outcomes[0] == outcomes[1] == outcomes[2]


def test_completed_buckets_and_configurable_date():
    m = load_file('i78_prepare', 'examples/backtest/003_hft_notebook_examples/prepare_data.py')
    common = load_file('i78_common', 'examples/backtest/003_hft_notebook_examples/common.py')
    ts, values = m._resample_last([(1_000_000_001, 100), (1_090_000_000, 200)])
    assert ts.tolist() == [1_100_000_000] and values.tolist() == [200]
    from backtrader.brokers.matching.examples import BasisAlphaQuoteBuilder, APTQuoteBuilder
    basis = BasisAlphaQuoteBuilder(precompute_data=np.array([[float(ts[0]), 200., 1.]]))
    basis._advance(1_010_000_000)
    assert math.isnan(basis.last_spot)
    basis._advance(1_100_000_000)
    assert basis.last_spot == 200
    apt = APTQuoteBuilder(precompute_data=np.array([[float(ts[0]), .2, 1., .3, 2.]]))
    apt._advance(1_010_000_000)
    assert math.isnan(apt.spot_return)
    assert m._build_parser().parse_args([]).btc_date == common.DEFAULT_BTC_DATE
    for name in ('basis_alpha_market_making', 'apt_alpha_market_making'):
        paths = common.default_paths(name, Path('/synthetic'), '2024-09-01')
        assert paths['market_data'].name == 'BTCUSDT_20240901.npz'
        assert paths['root'].name == 'btcusdt_20240901'


def test_atr_uses_each_previous_close():
    m = load_file('i78_fnn_strategy', 'examples/backtest/017_fnn_embedding/fnn_embedding_strategy.py')
    class Line:
        def __init__(self, values): self.values = values
        def __getitem__(self, i): return self.values[-1 + i]
    class Data:
        def __init__(self, values):
            self.high = self.low = self.close = Line(values)
            self.values = values
        def __len__(self): return len(self.values)
    for last in (110., 90.):
        s = SimpleNamespace(data=Data([100.] * 14 + [last]))
        m.FnnEmbeddingStrategy._update_atr_fast(s)
        assert s._atr_fast == pytest.approx(10 / 14)
    s = SimpleNamespace(data=Data([100.] * 14))
    m.FnnEmbeddingStrategy._update_atr_fast(s)
    assert s._atr_fast == 0


def test_fnn_cache_identity_and_content_refresh(tmp_path, monkeypatch):
    m = load_file('i78_fnn_runner', 'examples/backtest/017_fnn_embedding/run.py')
    file = tmp_path / 'prices.csv'
    file.write_text('first')
    reads = []
    def load(path, first, last):
        reads.append(Path(path).read_text())
        return pd.DataFrame({'close': [float(len(reads))]}, index=pd.to_datetime(['2024-01-01']))
    monkeypatch.setattr(m, 'load_mt5_csv', load)
    one = m.get_frame(str(file), None, None)
    assert m.get_frame(str(file), None, None) is one and reads == ['first']
    cfg = {'data': {'file': str(file)}, 'training': {'stride': 1}}
    k1 = m._cache_key(cfg, None, None, 10, 5, one)
    assert k1 == m._cache_key(cfg, None, None, 10, 5, one)
    assert k1 != m._cache_key(cfg, None, None, 10, 6, one)
    file.write_text('other')
    two = m.get_frame(str(file), None, None)
    assert two is not one and reads == ['first', 'other']
    assert k1 != m._cache_key(cfg, None, None, 10, 5, two)


def test_atr_result_is_used_by_bracket_source():
    p = ROOT / 'examples/backtest/017_fnn_embedding/fnn_embedding_strategy.py'
    source = p.read_text()
    assert 'atr_fast=self._atr_fast' in source or 'self._atr_fast,' in source


def test_all_bond_feeds_get_configured_commission():
    import backtrader as bt
    m = load_file('i78_bond_runner', 'examples/backtest/001_multi_extend_data/run.py')
    frame = pd.DataFrame([[100.] * 9] * 31, index=pd.date_range('2024-01-01', periods=31))
    data = {f'bond{i}': frame for i in range(12)}
    for max_bonds, rate, expected in [(None, .001, 12), (12, .002, 12), (3, .003, 3)]:
        c = bt.Cerebro(stdstats=False)
        assert m.add_bond_feeds(c, data, max_bonds, rate) == expected
        assert len(c.datas) == expected
        for feed in c.datas:
            assert c.broker.getcommissioninfo(feed).getcommission(10, 100) == pytest.approx(10 * 100 * rate)


def test_bar_events_only_available_at_close():
    m = load_file('i78_5s_runner', 'examples/backtest/007_ctp/mixbroker_5s_pair_arbitrage/run.py')
    points = [{'offset': 0, 'open': 100, 'high': 102, 'low': 99, 'close': 101, 'volume': 1}]
    bar = m._build_bar_events('X', points, 1000, 5)[0]
    tick = m._build_ticks_from_bars('X', points, 1000, 5, extra_tick=False)[0]
    assert tick.timestamp < bar.timestamp == 1005


def test_order_notifications_count_only_fills():
    import backtrader as bt
    for index, relpath, classname in [
        (1, 'examples/backtest/011_hft_backtest/tick_backtest.py', 'SimpleTickStrategy'),
        (2, 'examples/backtest/011_hft_backtest/orderbook_backtest.py', 'OBSpreadStrategy'),
        (3, 'examples/backtest/023_mixed_mode_backtest/run.py', 'MixedStrategy'),
    ]:
        m = load_file(f'i78_event_{index}', relpath)
        strategy_type = getattr(m, classname)
        fake = SimpleNamespace(pending_order=SimpleNamespace(ref=1), _counted_fills=set(), trades=0)
        order = SimpleNamespace(ref=1, executed=SimpleNamespace(size=0), alive=lambda: False)
        strategy_type.notify_order(fake, order)
        assert fake.trades == 0 and fake.pending_order is None
        fake.pending_order = SimpleNamespace(ref=2)
        order = SimpleNamespace(ref=2, executed=SimpleNamespace(size=.05), alive=lambda: True)
        strategy_type.notify_order(fake, order)
        strategy_type.notify_order(fake, order)
        assert fake.trades == 1 and fake.pending_order.ref == 2
        order.alive = lambda: False
        strategy_type.notify_order(fake, order)
        assert fake.trades == 1 and fake.pending_order is None


def test_optimizer_end_date_includes_full_day(tmp_path):
    import zipfile
    m = load_file('i78_opt20', 'examples/backtest/020_bollinger_binance_optimizer/optimize_bollinger_strategy.py')
    idx = pd.to_datetime(['2023-12-31 00:00', '2023-12-31 23:45', '2024-01-01 00:00'])
    frame = pd.DataFrame({'open_time': [int(x.timestamp() * 1000) for x in idx],
                          'open': 1., 'high': 1., 'low': 1., 'close': 1., 'volume': 1.})
    with zipfile.ZipFile(tmp_path / 'sample.zip', 'w') as archive:
        archive.writestr('sample.csv', frame.to_csv(index=False))
    result = m.load_binance_data(str(tmp_path), start_date='2023-12-31', end_date='2023-12-31')
    assert list(result.index) == list(idx[:2])
    result = m.load_binance_data(str(tmp_path), end_date='2023-12-31 12:00:00')
    assert list(result.index) == [idx[0]]


def test_plot_uses_separate_doge_axis(monkeypatch):
    import plotly.graph_objects as go
    import backtrader.utils.paths as paths
    monkeypatch.setattr(paths, '_running_script', lambda: ROOT)
    m = load_file('i78_boll_test', 'examples/backtest/019_bollinger_band_doge/bollinger_band_strategy_test.py')
    monkeypatch.setattr(go.Figure, 'show', lambda self: None)
    t = pd.Timestamp('2025-01-01')
    strat = SimpleNamespace(dates=[t], equity_curve=[1_000_000], position_history=[0])
    frame = pd.DataFrame({'open': [1.], 'high': [1.], 'low': [1.], 'close': [1.], 'volume': [1.]},
                         index=pd.DatetimeIndex([t], name='Date'))
    fig = m.plot_equity_curve(strat, frame)
    assert fig.data[0].yaxis == 'y' and fig.data[1].yaxis == 'y2'
    assert fig.data[1].name == 'DOGE Price'
    assert fig.layout.yaxis2.title.text == 'DOGE Price ($)'


def test_sharpe_selection_and_2025_range(monkeypatch, tmp_path):
    import backtrader.utils.paths as paths
    monkeypatch.setattr(paths, '_running_script', lambda: ROOT)
    test = load_file('i78_boll_test_range', 'examples/backtest/019_bollinger_band_doge/bollinger_band_strategy_test.py')
    train = load_file('i78_boll_train', 'examples/backtest/019_bollinger_band_doge/bollinger_band_strategy_train.py')
    dates = pd.to_datetime(['2024-12-31 23:45', '2025-01-01 00:00', '2025-12-31 23:45', '2026-01-01 00:00'])
    frame = pd.DataFrame({'close': [1., 2., 3., 4.]}, index=dates)
    assert list(test.select_2025(frame).index) == list(dates[1:3])
    candidates = [{'sharpe_ratio': 0., 'total_return': .5, 'total_trades': 3},
                  {'sharpe_ratio': 1., 'total_return': -.1, 'total_trades': 3},
                  {'sharpe_ratio': float('nan'), 'total_return': 4, 'total_trades': 3}]
    assert train.select_best_sharpe(candidates) == candidates[1]
    with pytest.raises(ValueError, match='finite Sharpe'):
        train.select_best_sharpe([candidates[-1]])
    price = 100 + 10 * np.sin(np.arange(100) / 2)
    frame = pd.DataFrame({'open': price, 'high': price + 1, 'low': price - 1, 'close': price,
                          'volume': 1}, index=pd.date_range('2025-01-01', periods=100, freq='15min'))
    result = train.run_backtest(frame, period=5, devfactor=.5, save_equity=True,
                                equity_file=tmp_path / 'equity.csv')
    assert result['total_trades'] > 0 and math.isfinite(result['sharpe_ratio'])
    equity = pd.read_csv(tmp_path / 'equity.csv').portfolio_value.to_numpy()
    all_equity = np.r_[np.full(len(frame) - len(equity), 1_000_000.), equity]
    returns = np.diff(np.r_[1_000_000., all_equity]) / np.r_[1_000_000., all_equity[:-1]]
    expected = returns.mean() / returns.std(ddof=0) * math.sqrt(365 * 24 * 4)
    assert result['sharpe_ratio'] == pytest.approx(expected)


def test_tick_strategy_pending_rejection_and_partial_position():
    m = load_file('i78_tick_flow', 'examples/backtest/011_hft_backtest/tick_backtest.py')
    class Fake:
        p = SimpleNamespace(symbol='X', window=2)
        def __init__(self):
            self.prices = [100.]
            self.pending_order = None
            self._counted_fills = set()
            self.trades = 0
            self.size = 0
            self.orders = []
        def get_hft_data(self, symbol): return symbol
        def getposition(self, data): return SimpleNamespace(size=self.size)
        def buy(self, **kwargs):
            self.orders.append(('buy', kwargs['size']))
            return SimpleNamespace(ref=len(self.orders))
        def sell(self, **kwargs):
            self.orders.append(('sell', kwargs['size']))
            return SimpleNamespace(ref=len(self.orders))
    s = Fake()
    m.SimpleTickStrategy.notify_tick(s, SimpleNamespace(symbol='X', price=98.))
    assert s.orders == [('buy', .1)] and s.trades == 0
    m.SimpleTickStrategy.notify_tick(s, SimpleNamespace(symbol='X', price=97.))
    assert len(s.orders) == 1
    m.SimpleTickStrategy.notify_order(s, SimpleNamespace(ref=1, executed=SimpleNamespace(size=0), alive=lambda: False))
    m.SimpleTickStrategy.notify_tick(s, SimpleNamespace(symbol='X', price=95.))
    assert len(s.orders) == 2 and s.trades == 0
    s.size = .04
    m.SimpleTickStrategy.notify_order(s, SimpleNamespace(ref=2, executed=SimpleNamespace(size=.04), alive=lambda: False))
    m.SimpleTickStrategy.notify_tick(s, SimpleNamespace(symbol='X', price=105.))
    assert s.trades == 1 and s.orders[-1] == ('sell', .04)


def test_trainer_cache_checks_training_features(tmp_path, monkeypatch):
    m = load_file('i78_autoencoder', 'examples/backtest/017_fnn_embedding/fnn_autoencoder.py')
    monkeypatch.setattr(m, 'MIN_TRAIN_SAMPLES', 1)
    monkeypatch.setattr(m, '_neighbourhood_retention', lambda *args: 1.)
    monkeypatch.setattr(m, '_procustes_drift', lambda *args: 0.)
    monkeypatch.setattr(m.EncoderBundle, 'encode_matrix', lambda self, x: np.zeros((len(x), 2)))
    trained = []
    def train(features, embed_dim, **kwargs):
        trained.append(features.copy())
        return m.Autoencoder(embed_dim=embed_dim).state_dict(), {'epochs_run': 0, 'final_loss': 0.}
    monkeypatch.setattr(m, 'train_autoencoder', train)
    def execute(value):
        library = SimpleNamespace(label_ready_ns=np.array([0], dtype=np.int64),
                                  features=np.full((1, 60), value, dtype=np.float32))
        trainer = m.RollingTrainer(library, {'embed_dim': 2}, tmp_path / 'models', tmp_path / 'reports', 'same')
        trainer.advance_to(pd.Timestamp('2024-01-01'))
        return trainer.train_reports[-1]['from_cache']
    assert execute(1.) is False
    assert execute(1.) is True
    assert execute(2.) is False
    assert len(trained) == 2


def test_self_similarity_reports_open_position_as_marked_value(monkeypatch):
    import backtrader.utils.paths as paths
    monkeypatch.setattr(paths, '_running_script', lambda: ROOT)
    m = load_file('i78_selfsimilar', 'examples/backtest/016_self_similarity/run.py')
    frame = pd.DataFrame({'close': [100, 102]}, index=pd.date_range('2024-01-01', periods=2, freq='D'))
    strat = SimpleNamespace(equity_curve=[1000, 1020], closed_trades=[],
        broker=SimpleNamespace(getvalue=lambda: 1020), position=SimpleNamespace(size=1),
        signal_log=[])
    result = m.build_result_payload(strat, frame, 1000, {}, 'synthetic', None, None)
    assert result['forced_liquidation_count'] == 0
    assert result['open_position_count'] == 1
    assert result['final_value_basis'] == 'mark_to_market'


def test_bond_known_maturity_closes_without_future_sample():
    import backtrader as bt
    m = load_file('i78_bond_maturity', 'examples/backtest/001_multi_extend_data/strategy_multi_extend_data.py')
    dates = pd.to_datetime(['2024-01-30', '2024-01-31', '2024-02-01', '2024-02-02'])
    cols = ['open', 'high', 'low', 'close', 'volume', 'pure_bond_value',
            'convert_value', 'pure_bond_premium_rate', 'convert_premium_rate']
    def frame(price):
        return pd.DataFrame([[price] * 4 + [100, 100, 100, 1, 1]] * 4, index=dates, columns=cols)
    c = bt.Cerebro(stdstats=False)
    c.broker.setcash(10_000)
    c.adddata(m.ExtendPandasFeed(dataname=frame(100)), name='index')
    bond = c.adddata(m.ExtendPandasFeed(dataname=frame(90)), name='bond')
    c.addstrategy(m.BondConvertTwoFactor, hold_percent=1, maturity_dates={'bond': '2024-02-01'})
    strat = c.run()[0]
    assert strat.getposition(bond).size == 0
