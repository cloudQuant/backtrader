import datetime as dt
from types import SimpleNamespace

import pandas as pd
import pytest

import backtrader as bt
from backtrader.channel import DataChannel, StreamingEventQueue
from backtrader.events import BarEvent, FundingEvent, OrderBookSnapshot, TickEvent
from backtrader.stores.mixstore import MixStore


def frame(dates):
    count = len(dates)
    return pd.DataFrame({name: [1.0] * count for name in ('open', 'high', 'low', 'close', 'volume')}, index=pd.to_datetime(dates))


class TimerStrategy(bt.Strategy):
    params = (("mode", "month"), ("carry", False))

    def __init__(self):
        self.seen = []

    def start(self):
        kwargs = ({"monthdays": [1, 15], "monthcarry": self.p.carry} if self.p.mode == "month" else {"weekdays": [1, 5], "weekcarry": self.p.carry})
        self.add_timer(when=dt.time(0), **kwargs)

    def notify_timer(self, timer, when, *args, **kwargs):
        self.seen.append(when.date())


@pytest.mark.parametrize('mode,dates,expected', [
    ('month', ['2020-01-10', '2020-01-15'], dt.date(2020, 1, 15)),
    ('week', ['2020-01-08', '2020-01-10'], dt.date(2020, 1, 10)),
])
@pytest.mark.parametrize('runonce', [True, False])
def test_timer_does_not_consume_future_date(mode, dates, expected, runonce):
    c = bt.Cerebro(stdstats=False, runonce=runonce)
    c.adddata(bt.feeds.PandasData(dataname=frame(dates)))
    c.addstrategy(TimerStrategy, mode=mode)
    assert c.run()[0].seen == [expected]


def test_streaming_merge_refills_each_source_before_other_source_advances():
    bars = [[SimpleNamespace(timestamp=t, symbol=s) for t in times] for s, times in [('A', [1, 2, 3, 4]), ('B', [10, 11, 12, 13])]]
    assert [e.timestamp for e in StreamingEventQueue(bars=bars, batch_size=2)] == [1, 2, 3, 4, 10, 11, 12, 13]
    with pytest.raises(ValueError, match='nondecreasing'):
        list(StreamingEventQueue(bars=[[SimpleNamespace(timestamp=x) for x in [2, 1]]], batch_size=1))


@pytest.mark.parametrize('value', [float('nan'), float('inf'), float('-inf'), 'bad'])
@pytest.mark.parametrize('kind', ['tick', 'bar', 'book', 'funding'])
def test_invalid_event_numbers_rejected_by_channel(kind, value):
    common = {'timestamp': 100, 'symbol': 'X'}
    events = {
        'tick': lambda: TickEvent(**common, price=value, volume=1),
        'bar': lambda: BarEvent(**common, open=value, high=2, low=1, close=1, volume=1),
        'book': lambda: OrderBookSnapshot(**common, bids=[(value, 1)], asks=[(2, 1)]),
        'funding': lambda: FundingEvent(**common, rate=value, mark_price=1),
    }
    event = events[kind]()
    assert not event.validate()
    assert not DataChannel('X', validate=True).push(event)


class Trace(bt.Strategy):
    def __init__(self):
        self.trace = []
    def start(self):
        self.add_timer(when=dt.time(0), cheat=True)
        self.add_timer(when=dt.time(0), cheat=False)
    def notify_timer(self, timer, when, *args, **kwargs):
        self.trace.append('cheat' if timer.p.cheat else 'timer')
    def notify_bar(self, bar):
        self.trace.append('bar')
    def next(self):
        self.trace.append('next')


def run_mix(tmp_path, rows):
    p = tmp_path / 'bars.csv'
    p.write_text('timestamp,symbol,open,high,low,close,volume\n' + ''.join(f'{t},X,{v},{v},{v},{v},1\n' for t, v in rows))
    store = MixStore(sources={'X': {'bar': str(p)}})
    c = bt.Cerebro(stdstats=False)
    c.setbroker(store.getbroker())
    c.adddata(store.getdata(dataname='X'))
    c.addstrategy(Trace)
    return c.run()[0].trace


def test_event_timer_and_identical_bars(tmp_path):
    t = 1577836800
    trace = run_mix(tmp_path, [(t, 100), (t, 100), (t + 60, 101)])
    assert trace == ['cheat', 'timer', 'bar', 'next', 'bar', 'next']


def test_event_conflicting_bars_fail_before_strategy(tmp_path):
    with pytest.raises(ValueError, match='conflicting duplicate'):
        run_mix(tmp_path, [(1577836800, 100), (1577836800, 101)])


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('runonce', [False, True])
def test_mixed_feeds_rejected(reverse, runonce, tmp_path):
    path = tmp_path / 'unused.csv'
    path.write_text('timestamp,symbol,open,high,low,close,volume\n')
    store = MixStore(sources={'X': {'bar': str(path)}})
    feeds = [bt.feeds.PandasData(dataname=frame(['2020-01-01'])), store.getdata(dataname='X')]
    if reverse:
        feeds.reverse()
    c = bt.Cerebro(stdstats=False, runonce=runonce)
    for data in feeds:
        c.adddata(data)
    c.addstrategy(bt.Strategy)
    with pytest.raises(ValueError, match='mixing event feeds'):
        c.run()


def test_bracket_zero_and_btapi_order_lifecycle():
    class S(bt.BtApiStrategy):
        def __init__(self):
            self.statuses = []
        def next(self):
            if len(self) == 1:
                assert self.buy_bracket(size=0) == [None, None, None]
                assert self.sell_bracket(size=0) == [None, None, None]
                self.buy(size=1)
        def notify_order(self, order):
            self.statuses.append(order.status)
    c = bt.Cerebro(stdstats=False)
    c.adddata(bt.feeds.PandasData(dataname=frame(['2020-01-01','2020-01-02'])))
    c.addstrategy(S)
    assert bt.Order.Completed in c.run()[0].statuses


def test_fee_correction_reaches_registered_observer_once():
    class Observer(bt.Observer):
        lines = ('testline',)
        def __init__(self):
            self.seen = []
        def notify_fee_correction(self, order, trade, delta, currency):
            self.seen.append(delta)
        def next(self):
            pass
    class S(bt.Strategy):
        def next(self):
            self._notify_fee_correction_inner(None, None, 1.25, 'USD')
    c = bt.Cerebro(stdstats=False)
    c.adddata(bt.feeds.PandasData(dataname=frame(['2020-01-01'])))
    c.addobserver(Observer)
    c.addstrategy(S)
    s = c.run()[0]
    assert s.stats[0].seen == [1.25]


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('runonce', [False, True])
@pytest.mark.parametrize('hours,expected', [(50, [24, 48]), (72, [24, 48, 72])])
def test_resampled_independent_feed_continues_after_normal_eof(reverse, runonce, hours, expected):
    class S(bt.Strategy):
        def __init__(self):
            self.samples = []
            self.seen = 0
        def prenext(self): self.next()
        def next(self):
            data = self.datas[0] if reverse else self.datas[1]
            if len(data) > self.seen:
                self.seen = len(data)
                self.samples.append(data.close[0])
    dates = pd.date_range('2020-01-01', periods=hours, freq='h')
    long = frame(dates)
    long['close'] = list(range(1, hours + 1))
    long['high'] = long['close']
    normal = bt.feeds.PandasData(dataname=frame(['2020-01-01']))
    resampled = bt.feeds.PandasData(dataname=long, timeframe=bt.TimeFrame.Minutes, compression=60)
    c = bt.Cerebro(stdstats=False, runonce=runonce)
    if reverse:
        c.resampledata(resampled, timeframe=bt.TimeFrame.Days)
        c.adddata(normal)
    else:
        c.adddata(normal)
        c.resampledata(resampled, timeframe=bt.TimeFrame.Days)
    c.addstrategy(S)
    assert c.run()[0].samples == expected


class TrackedData(bt.feeds.PandasData):
    params = (('fail_preload', False), ('fail_stop', False))
    def start(self):
        self.started_count = getattr(self, 'started_count', 0) + 1
        return super().start()
    def preload(self):
        if self.p.fail_preload:
            raise ValueError('preload failed')
        return super().preload()
    def stop(self):
        self.stopped_count = getattr(self, 'stopped_count', 0) + 1
        if self.p.fail_stop:
            raise RuntimeError('stop failed')
        return super().stop()


class OptStrategy(bt.Strategy):
    params = (('n', 0),)


@pytest.mark.parametrize('failure', ['preload', 'pool', 'callback', 'worker'])
def test_optimization_failure_releases_parent_feeds(monkeypatch, failure):
    class Pool:
        def __init__(self, *args):
            if failure == 'pool':
                raise ValueError('pool failed')
        def imap(self, *args):
            if failure == 'worker':
                raise ValueError('worker failed')
            return iter([object()])
        def close(self): pass
        def terminate(self): pass
        def join(self): pass
    monkeypatch.setattr('backtrader.cerebro.multiprocessing.Pool', Pool)
    c = bt.Cerebro(stdstats=False, maxcpus=2)
    first = TrackedData(dataname=frame(['2020-01-01']), fail_stop=True)
    second = TrackedData(dataname=frame(['2020-01-01']), fail_preload=failure == 'preload')
    c.adddata(first)
    c.adddata(second)
    c.optstrategy(OptStrategy, n=[1, 2])
    if failure == 'callback':
        def fail(_): raise ValueError('callback failed')
        c.optcallback(fail)
    with pytest.raises(ValueError, match=failure + ' failed'):
        c.run()
    assert first.started_count == first.stopped_count == 1
    assert second.started_count == second.stopped_count == 1


class Cursor:
    def __init__(self, rows):
        self.rows = list(rows)
        self.index = 0
        self.opened = False
    def open(self):
        self.opened = True
        self.index = 0
    def peek(self):
        if self.index == len(self.rows):
            return None
        available, kind, event = self.rows[self.index]
        return (available, 40 if kind == 'bar' else 20, 0, self.index), self, (available, kind, event, self.index)
    def pop(self):
        head = self.peek()
        self.index += 1
        return head
    def close(self):
        self.opened = False


def event_bar(symbol, t=1577836800):
    return BarEvent(timestamp=t, symbol=symbol, open=1, high=1, low=1, close=1, volume=1)


@pytest.mark.parametrize('reverse', [False, True])
def test_event_feeds_batch_shared_completion_once(reverse):
    from backtrader.feeds.event_feed import EventFeed
    class S(bt.Strategy):
        def __init__(self): self.steps, self.bars = [], []
        def notify_bar(self, bar): self.bars.append(bar.symbol)
        def prenext(self): self.next()
        def next(self): self.steps.append(tuple(len(data) for data in self.datas))
    feeds = [EventFeed(symbol=s, cursor=Cursor([(1577836800, 'bar', event_bar(s))])) for s in ['A', 'B']]
    if reverse: feeds.reverse()
    c = bt.Cerebro(stdstats=False)
    for feed in feeds: c.adddata(feed)
    c.addstrategy(S)
    s = c.run()[0]
    assert s.steps == [(1, 1)]
    assert sorted(s.bars) == ['A', 'B']


def test_event_feeds_do_not_peek_future_availability():
    from backtrader.feeds.event_feed import EventFeed
    seen = []
    class S(bt.Strategy):
        def notify_bar(self, bar): seen.append(bar.symbol)
    c = bt.Cerebro(stdstats=False)
    for symbol, available in [('A', 1577836800), ('B', 1577836860)]:
        c.adddata(EventFeed(symbol=symbol, cursor=Cursor([(available, 'bar', event_bar(symbol))])))
    c.addstrategy(S)
    with pytest.raises(ValueError, match='late bar'):
        c.run()
    assert seen == ['A']


def test_tick_only_does_not_trigger_bar_timer():
    from backtrader.feeds.event_feed import EventFeed
    tick = TickEvent(timestamp=1577836800, symbol='A', price=1, volume=1)
    class S(bt.Strategy):
        def __init__(self): self.trace = []
        def start(self): self.add_timer(when=dt.time(0))
        def notify_timer(self, *args, **kwargs): self.trace.append('timer')
        def notify_tick(self, tick): self.trace.append('tick')
    c = bt.Cerebro(stdstats=False)
    c.adddata(EventFeed(symbol='A', cursor=Cursor([(tick.timestamp, 'tick', tick)])))
    c.addstrategy(S)
    assert c.run()[0].trace == ['tick']


@pytest.mark.parametrize('mode,dates,expected', [
    ('month', ['2020-01-10', '2020-01-15'], [dt.date(2020, 1, 10), dt.date(2020, 1, 15)]),
    ('week', ['2020-01-08', '2020-01-10'], [dt.date(2020, 1, 8), dt.date(2020, 1, 10)]),
])
def test_timer_carry_does_not_remove_later_date(mode, dates, expected):
    c = bt.Cerebro(stdstats=False)
    c.adddata(bt.feeds.PandasData(dataname=frame(dates)))
    c.addstrategy(TimerStrategy, mode=mode, carry=True)
    assert c.run()[0].seen == expected


@pytest.mark.parametrize('event,field', [
    (TickEvent(timestamp=1, symbol='X', price=1, volume=0), 'timestamp'),
    (TickEvent(timestamp=1, symbol='X', price=1, volume=0), 'bid_price'),
    (TickEvent(timestamp=1, symbol='X', price=1, volume=0), 'ask_volume'),
    (BarEvent(timestamp=1, symbol='X', open=1, high=1, low=1, close=1), 'openinterest'),
    (FundingEvent(timestamp=1, symbol='X', mark_price=1), 'next_funding_time'),
    (FundingEvent(timestamp=1, symbol='X', mark_price=1), 'predicted_rate'),
])
def test_optional_event_numbers_are_validated(event, field):
    assert event.validate()
    setattr(event, field, float('nan'))
    assert not event.validate()


def test_event_cheat_timer_stop_prevents_broker_and_bar_callbacks():
    from backtrader.feeds.event_feed import EventFeed
    seen = []
    class S(bt.Strategy):
        def start(self): self.add_timer(when=dt.time(0), cheat=True)
        def notify_timer(self, *args, **kwargs):
            seen.append('timer')
            self.env.runstop()
        def notify_bar(self, bar): seen.append('bar')
        def next(self): seen.append('next')
    c = bt.Cerebro(stdstats=False)
    c.adddata(EventFeed(symbol='A', cursor=Cursor([(1577836800, 'bar', event_bar('A'))])))
    c.addstrategy(S)
    c.run()
    assert seen == ['timer']


@pytest.mark.parametrize('reverse', [False, True])
@pytest.mark.parametrize('runonce', [False, True])
def test_normal_feed_continues_after_independent_resampled_feed_ends(reverse, runonce):
    class S(bt.Strategy):
        def __init__(self):
            self.samples = []
            self.steps = 0
            self.seen = 0
        def prenext(self): self.next()
        def next(self):
            self.steps += 1
            data = self.datas[0] if reverse else self.datas[1]
            if len(data) > self.seen:
                self.seen = len(data)
                self.samples.append(data.close[0])
    normal_frame = frame(pd.date_range('2020-01-01', periods=50, freq='h'))
    shorter = frame(pd.date_range('2020-01-01', periods=24, freq='h'))
    shorter['close'] = list(range(1, 25))
    shorter['high'] = shorter['close']
    normal = bt.feeds.PandasData(dataname=normal_frame, timeframe=bt.TimeFrame.Minutes, compression=60)
    resampled = bt.feeds.PandasData(dataname=shorter, timeframe=bt.TimeFrame.Minutes, compression=60)
    c = bt.Cerebro(stdstats=False, runonce=runonce)
    if reverse:
        c.resampledata(resampled, timeframe=bt.TimeFrame.Days)
        c.adddata(normal)
    else:
        c.adddata(normal)
        c.resampledata(resampled, timeframe=bt.TimeFrame.Days)
    c.addstrategy(S)
    s = c.run()[0]
    assert s.samples == [24]
    # Daily close is a distinct clock point from the 23:00 source bar.
    assert s.steps == 51
