import math
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest
from scipy.stats import norm
from backtrader.fillers import FixedSize

import backtrader as bt
from backtrader.analyzers.sharpe_ratio_stats import (
    estimated_sharpe_ratio_stdev, probabilistic_sharpe_ratio, min_track_record_length,
)


def feed(dates, prices, name='x', **kwargs):
    frame = pd.DataFrame(dict(open=prices, high=prices, low=prices, close=prices,
                              volume=[100] * len(prices)), index=pd.to_datetime(dates))
    return bt.feeds.PandasData(dataname=frame, name=name, **kwargs)


@pytest.mark.parametrize('runonce', [False, True])
def test_multi_feed_portfolio_clock_and_gross_exposure(runonce):
    class S(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.buy(data=self.datas[1], size=10)
    c = bt.Cerebro(stdstats=False)
    c.adddata(feed(['2023-12-29', '2023-12-30'], [100, 100], 'early'))
    c.adddata(feed(['2023-12-29', '2023-12-30', '2024-01-02', '2025-01-02'],
                   [100, 100, 110, 120], 'late'))
    c.addstrategy(S)
    for cls, name in [(bt.analyzers.AnnualReturn, 'annual'), (bt.analyzers.TotalValue, 'total'),
                      (bt.analyzers.GrossLeverage, 'lev')]:
        c.addanalyzer(cls, _name=name)
    s = c.run(runonce=runonce)[0]
    assert list(s.analyzers.annual.get_analysis()) == [2023, 2024, 2025]
    assert list(s.analyzers.annual.get_analysis().values()) == pytest.approx([0, .01, 10200/10100-1])
    assert list(s.analyzers.total.get_analysis().values()) == [10000, 10000, 10100, 10200]
    assert list(s.analyzers.lev.get_analysis().values())[-1] == pytest.approx(1200/10200)


def test_gross_not_net_and_contract_multiplier():
    class S(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.buy(data=self.datas[0], size=5)
                self.sell(data=self.datas[1], size=5)
    c = bt.Cerebro(stdstats=False)
    for name in ['long', 'short']:
        c.adddata(feed(['2024-01-01','2024-01-02','2024-01-03'], [100]*3, name))
        c.broker.setcommission(commission=0, mult=10, name=name)
    c.addstrategy(S)
    c.addanalyzer(bt.analyzers.GrossLeverage, _name='lev')
    s = c.run()[0]
    assert list(s.analyzers.lev.get_analysis().values())[-1] == pytest.approx(1)


@pytest.mark.parametrize('runonce', [False, True])
def test_transactions_full_fills_and_legacy_net(runonce):
    class S(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.buy(size=1, exectype=bt.Order.Limit, price=95)
                self.sell(size=1, exectype=bt.Order.Limit, price=105)
    data = pd.DataFrame(dict(open=[100,100,100], high=[100,110,100], low=[100,90,100],
                             close=[100,100,100], volume=[100]*3),
                        index=pd.to_datetime(['2024-01-01','2024-01-02','2024-01-03']))
    c = bt.Cerebro(stdstats=False); c.adddata(bt.feeds.PandasData(dataname=data, name='x'))
    c.addstrategy(S)
    c.addanalyzer(bt.analyzers.Transactions, _name='net')
    c.addanalyzer(bt.analyzers.Transactions, _name='fills', mode='fills')
    c.addanalyzer(bt.analyzers.PyFolio, _name='pf')
    s = c.run(runonce=runonce)[0]
    assert s.analyzers.net.get_analysis() == {}
    rows = next(iter(s.analyzers.fills.get_analysis().values()))
    assert [(r[0], r[1], r[4]) for r in rows] == [(1,95,-95),(-1,105,105)]
    tx = s.analyzers.pf.get_pf_items()[2]
    assert list(tx['amount']) == [1,-1]
    assert list(tx['price']) == [95,105]
    assert s.broker.getvalue() == pytest.approx(10010)


def test_sharpe_vector_and_minimum_probability():
    sr = pd.Series([.1,.7], index=['below','above'])
    stdev = estimated_sharpe_ratio_stdev(n=100, skew=np.array([0.,0.]),
                                        kurtosis=np.array([3.,3.]), sr=sr)
    assert isinstance(stdev, pd.Series)
    assert stdev.to_numpy() == pytest.approx(np.sqrt((1 + .5 * sr.to_numpy()**2)/99))
    psr = probabilistic_sharpe_ratio(sr=sr, sr_std=.1, sr_benchmark=.5)
    assert isinstance(psr, pd.Series)
    assert psr.to_numpy() == pytest.approx(norm.cdf((sr.to_numpy()-.5)/.1))
    n = min_track_record_length(n=100, sr=sr, sr_std=.1, sr_benchmark=.5)
    assert math.isinf(n['below'])
    assert norm.cdf((.7-.5)/(.1*math.sqrt(99/(n['above']-1)))) == pytest.approx(.95)
    assert min_track_record_length(n=100,sr=.1,sr_std=.1,sr_benchmark=.5,prob=.3) == 2
    assert math.isinf(min_track_record_length(n=100,sr=.1,sr_std=.1,sr_benchmark=.5,prob=.4))
    assert math.isinf(min_track_record_length(n=100,sr=.5,sr_std=.1,sr_benchmark=.5,prob=.95))
    with pytest.raises(ValueError, match="finite return samples"):
        estimated_sharpe_ratio_stdev(returns=pd.DataFrame({'a': [0.1, float('nan')], 'b': [.2, .3]}))
    labeled_std = pd.Series([.1, .2], index=['a', 'b'])
    assert list(probabilistic_sharpe_ratio(sr=.2, sr_std=labeled_std).index) == ['a', 'b']
    assert list(min_track_record_length(n=100, sr=.2, sr_std=labeled_std).index) == ['a', 'b']


@pytest.mark.parametrize('broker_fund,requested', [(False, True),(True, False)])
@pytest.mark.parametrize('cls', [bt.analyzers.VWR, bt.analyzers.Calmar])
def test_child_fund_is_parent_fund(cls, broker_fund, requested):
    c=bt.Cerebro(stdstats=False); c.broker.set_fundmode(broker_fund)
    c.adddata(feed(['2024-01-01','2024-02-01','2024-03-01'],[100,110,90]))
    c.addanalyzer(cls, _name='a', fund=requested)
    a=c.run()[0].analyzers.a
    child = a._returns if cls is bt.analyzers.VWR else a._maxdd
    assert a._fundmode is requested and child._fundmode is requested


def test_calmar_rolling_compound_and_drawdown():
    import collections
    a = object.__new__(bt.analyzers.Calmar)
    a.p = SimpleNamespace(period=3)
    a._values = collections.deque([100.,120.,90.], maxlen=4)
    a._annual_periods = 12.
    a._current_key = 1
    a._current_value = 110.
    a.strategy = SimpleNamespace()
    a.rets = {}
    a._finish_period()
    assert a.calmar == pytest.approx(((110/100)**4-1) / .25)
    a._current_key = 2; a._current_value = 105.
    a._finish_period()
    assert a.calmar == pytest.approx(((105/120)**4-1) / .25)


def test_ticks_and_observer_replay():
    c=bt.Cerebro(stdstats=False)
    c.adddata(feed(['2024-01-01 12:00:01','2024-01-01 12:00:02'],[1,2], timeframe=bt.TimeFrame.Ticks))
    c.addanalyzer(bt.analyzers.TimeReturn, _name='r')
    assert len(c.run()[0].analyzers.r.get_analysis()) == 2
    d=SimpleNamespace(datetime=[1],low=[90],high=[110])
    o=object.__new__(bt.observers.BuySell); o.data=d
    o.lines=SimpleNamespace(buy=[float('nan')],sell=[float('nan')]); o.p=SimpleNamespace(barplot=False,bardist=.015)
    o.curbuylen=o.curselllen=0
    for price in [100,110,120]:
        order=SimpleNamespace(data=d,executed=SimpleNamespace(size=1,price=price),isbuy=lambda:True)
        o._owner=SimpleNamespace(_orderspending=[order]); o.next()
    assert o.lines.buy[0] == 110


@pytest.mark.parametrize('runonce', [False, True])
def test_calmar_real_period_transitions_and_rolling_window(runonce):
    class Buy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.buy(size=100)
    c = bt.Cerebro(stdstats=False)
    c.adddata(feed(['2024-01-02','2024-02-02','2024-03-02','2024-04-02'], [100,100,120,90]))
    c.addstrategy(Buy)
    c.addanalyzer(bt.analyzers.Calmar, _name='cal', period=3)
    result = c.run(runonce=runonce)[0].analyzers.cal.get_analysis()
    assert len(result) == 4
    assert math.isnan(list(result.values())[1])
    # 10000 initial, 10000/10000/12000/9000 month-end marks.
    assert list(result.values())[-1] == pytest.approx(((9000/10000)**4-1) / .25)


def test_tick_compression_rejected_before_run_and_duplicate_timestamp_combined():
    c = bt.Cerebro(stdstats=False)
    c.adddata(feed(['2024-01-01 12:00:01','2024-01-01 12:00:01'], [1,2], timeframe=bt.TimeFrame.Ticks))
    c.addanalyzer(bt.analyzers.TimeReturn, _name='r')
    assert len(c.run()[0].analyzers.r.get_analysis()) == 1
    c = bt.Cerebro(stdstats=False)
    c.adddata(feed(['2024-01-01 12:00:01','2024-01-01 12:00:02'], [1,2], timeframe=bt.TimeFrame.Ticks))
    c.addanalyzer(bt.analyzers.TimeReturn, timeframe=bt.TimeFrame.Ticks, compression=2)
    with pytest.raises(ValueError, match='compression must be 1'):
        c.run()


@pytest.mark.parametrize('runonce', [False, True])
def test_transactions_partial_fills_and_reversal(runonce):
    class S(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.buy(size=2)
            elif len(self) == 3:
                self.sell(size=3)
    c = bt.Cerebro(stdstats=False)
    c.broker.set_filler(FixedSize(size=1))
    dates = pd.date_range('2024-01-01', periods=7)
    c.adddata(feed(dates, [100,100,100,110,110,110,110]))
    c.addstrategy(S)
    c.addanalyzer(bt.analyzers.Transactions, _name='fills', mode='fills')
    c.addanalyzer(bt.analyzers.TradeAnalyzer, _name='trades')
    s = c.run(runonce=runonce)[0]
    rows = [row for values in s.analyzers.fills.get_analysis().values() for row in values]
    assert [(row[0], row[1]) for row in rows] == [(1,100), (1,100), (-1,110), (-1,110), (-1,110)]
    assert sum(row[0] for row in rows) == -1
    assert s.position.size == -1
    assert s.analyzers.trades.get_analysis().pnl.gross.total == 20


def test_gross_inverse_contract_uses_fixed_quote_face():
    from backtrader.comminfo import ComminfoFuturesInverse
    info = ComminfoFuturesInverse(mult=100)
    # BackBroker's inverse cash and PnL are explicitly quote-equivalent.
    broker = bt.brokers.BackBroker()
    broker.getposition = lambda data: SimpleNamespace(size=2)
    broker.getcommissioninfo = lambda data: info
    a = object.__new__(bt.analyzers.GrossLeverage)
    a._value, a._cash = 1000., 1000.
    a.strategy = SimpleNamespace(broker=broker, datetime=SimpleNamespace(datetime=lambda: 1))
    a.datas, a.rets = [SimpleNamespace(close=[20000.])], {}
    a.next()
    assert a.rets[1] == pytest.approx(.2)


def test_gross_inverse_unknown_settlement_and_currency_mismatch_are_unavailable():
    from backtrader.comminfo import ComminfoFuturesInverse
    info = ComminfoFuturesInverse(mult=100)
    a = object.__new__(bt.analyzers.GrossLeverage)
    a._value, a._cash = 1000., 1000.
    a.strategy = SimpleNamespace(broker=SimpleNamespace(
        getposition=lambda data: SimpleNamespace(size=2),
        getcommissioninfo=lambda data: info), datetime=SimpleNamespace(datetime=lambda: 1))
    a.datas, a.rets = [SimpleNamespace(close=[20000.])], {}
    a.next()
    assert math.isnan(a.rets[1])
    broker = bt.brokers.BackBroker()
    broker.account_currency = 'USD'
    broker.getposition = lambda data: SimpleNamespace(size=2)
    broker.getcommissioninfo = lambda data: info
    a.strategy.broker = broker
    a.datas = [SimpleNamespace(close=[20000.], quote_currency='EUR')]
    a.next()
    assert math.isnan(a.rets[1])
    a.datas[0].quote_currency = 'USD'
    a.next()
    assert a.rets[1] == pytest.approx(.2)
    a.datas.append(SimpleNamespace(close=[100.], quote_currency='EUR'))
    a.next()
    assert math.isnan(a.rets[1])
    a.datas.pop()
    a.datas[0].close[0] = -1
    a.next()
    assert math.isnan(a.rets[1])


@pytest.mark.parametrize('runonce', [False, True])
@pytest.mark.parametrize('tann,yearly', [(None, 6), (12, 12)])
def test_calmar_two_month_compression_and_explicit_annualization(runonce, tann, yearly):
    class Buy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.buy(size=100)
    c = bt.Cerebro(stdstats=False)
    dates = pd.date_range('2024-01-02', periods=6, freq='MS') + pd.Timedelta(days=1)
    # Start in January rather than the next month after date_range alignment.
    dates = pd.to_datetime([f'2024-{month:02}-02' for month in range(1, 7)])
    c.adddata(feed(dates, [100, 100, 120, 90, 110, 110]))
    c.addstrategy(Buy)
    c.addanalyzer(bt.analyzers.Calmar, _name='cal', period=2, compression=2, tann=tann)
    analysis = c.run(runonce=runonce)[0].analyzers.cal.get_analysis()
    assert [d.month for d in analysis] == [2, 4, 6]
    assert math.isnan(list(analysis.values())[0])
    assert list(analysis.values())[1] == pytest.approx(((.9 ** (yearly / 2)) - 1) / .1)
    assert list(analysis.values())[2] == pytest.approx(((1.1 ** (yearly / 2)) - 1) / .1)


def test_inverse_real_broker_uses_quote_equivalent_book():
    from backtrader.comminfo import ComminfoFuturesInverse
    class Buy(bt.Strategy):
        def next(self):
            if len(self) == 1:
                self.buy(size=2)
    c=bt.Cerebro(stdstats=False)
    c.broker.setcash(1000.)
    c.broker.addcommissioninfo(ComminfoFuturesInverse(mult=100, margin=.1), name='x')
    c.adddata(feed(['2024-01-01','2024-01-02','2024-01-03'], [100,100,110]))
    c.addstrategy(Buy)
    c.addanalyzer(bt.analyzers.GrossLeverage, _name='g')
    strategy=c.run()[0]
    assert strategy.broker.getvalue() == pytest.approx(1020.)
    assert list(strategy.analyzers.g.get_analysis().values())[-1] == pytest.approx(200/1020)


@pytest.mark.parametrize('tf,start,same,next_group', [
    (bt.TimeFrame.Days, '2024-01-02','2024-01-03','2024-01-04'),
    (bt.TimeFrame.Weeks, '2024-01-08','2024-01-15','2024-01-22'),
    (bt.TimeFrame.Years, '2023-01-01','2024-12-31','2025-01-01'),
])
def test_calmar_compressed_calendar_group_boundaries(tf, start, same, next_group):
    a=object.__new__(bt.analyzers.Calmar)
    a.timeframe, a.compression = tf, 2
    first = a._get_dt_cmpkey(pd.Timestamp(start).to_pydatetime())[0]
    assert a._get_dt_cmpkey(pd.Timestamp(same).to_pydatetime())[0] == first
    assert a._get_dt_cmpkey(pd.Timestamp(next_group).to_pydatetime())[0] == first + 1


def test_observer_sell_batches_and_new_bar_reset():
    d=SimpleNamespace(datetime=[1],low=[90],high=[110])
    o=object.__new__(bt.observers.BuySell); o.data=d
    o.lines=SimpleNamespace(buy=[float('nan')],sell=[float('nan')]); o.p=SimpleNamespace(barplot=False,bardist=.015)
    o.curbuylen=o.curselllen=0
    for prices in ([90, 100], [110], [120, 130]):
        orders=[SimpleNamespace(data=d,executed=SimpleNamespace(size=-1,price=p),isbuy=lambda:False) for p in prices]
        o._owner=SimpleNamespace(_orderspending=orders); o.next()
    assert o.lines.sell[0] == 110
    o._owner._orderspending = []; o.next()
    assert o.lines.sell[0] == 110
    d.datetime[0] = 2; o.next()
    assert math.isnan(o.lines.sell[0])


def test_sharpe_two_columns_have_independent_expected_statistics():
    from scipy.stats import skew, kurtosis
    returns = pd.DataFrame({'x': [.01, .02, -.01, .03, .015],
                            'y': [-.03, .01, .05, -.02, .02]})
    actual = estimated_sharpe_ratio_stdev(returns)
    assert list(actual.index) == ['x', 'y']
    for column in returns:
        samples = returns[column].to_numpy()
        sr = samples.mean() / samples.std(ddof=1)
        expected = math.sqrt((1 + .5*sr**2-skew(samples)*sr +
                              (kurtosis(samples, fisher=False)-3)*sr**2/4) / 4)
        assert actual[column] == pytest.approx(expected)
    array = estimated_sharpe_ratio_stdev(n=100, skew=np.array([0., 1.]),
                                         kurtosis=np.array([3., 4.]), sr=np.array([.1, .2]))
    assert isinstance(array, np.ndarray) and array.shape == (2,)
