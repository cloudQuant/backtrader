"""Regression tests for the standalone strategy examples (synthetic only)."""
import datetime as dt
import importlib.util
import itertools
import sys
from collections import defaultdict, deque
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
PAIR_5S = sorted(ROOT.glob('examples/live/007_ctp_*/*5s_pair*/pair_spread_strategy.py')) + sorted(ROOT.glob('examples/backtest/007_ctp/*5s_pair*/pair_spread_strategy.py'))
PAIR_OTHER = sorted(ROOT.glob('examples/backtest/007_ctp/*broker_pair_arbitrage/pair_*_arbitrage_strategy.py'))
SINGLES = [ROOT / p for p in ('examples/live/007_ctp_direct/mixbroker_single_symbol_direct/single_symbol_mix_strategy.py', 'examples/live/007_ctp_gateway/mixbroker_single_symbol_gateway/single_symbol_mix_strategy.py', 'examples/backtest/007_ctp/mixbroker_single_symbol/single_symbol_mix_strategy.py')]


def load(path):
    name = 'i78_example_' + str(abs(hash(str(path))))
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def order(ref, tag, status, filled=1):
    return SimpleNamespace(ref=ref, info={'signal_tag': tag}, status=status, Completed=4,
                           created=SimpleNamespace(size=1), executed=SimpleNamespace(size=filled))


@pytest.mark.parametrize('path', PAIR_5S + PAIR_OTHER, ids=lambda p: str(p.relative_to(ROOT)))
@pytest.mark.parametrize('first_bad,reverse,partial', [(True,False,False), (True,True,False), (False,False,True), (False,True,True), (False,False,False), (False,True,False)])
def test_forced_pairs_require_all_fills_and_real_positions(path, first_bad, reverse, partial):
    m = load(path)
    cls = getattr(m, 'PairSpreadStrategy', None) or getattr(m, 'PairMixArbitrageStrategy', None) or m.PairTickArbitrageStrategy
    tag = 'forced_pair_bar_open_' if cls.__name__ == 'PairSpreadStrategy' else ('forced_mix_pair_open_' if 'Mix' in cls.__name__ else 'forced_pair_open_')
    class Fake:
        _forced_terminals_complete = staticmethod(cls._forced_terminals_complete)
        _forced_pair_target_open = cls._forced_pair_target_open
        def _pair_positions(self): return (-1, 1)
        def pair_bar_progress(self, *args): return 3
        def forced_order_mode_enabled(self): return True
        def log(self, *args): pass
    f=Fake(); f.p=SimpleNamespace(symbol_a='A',symbol_b='B',order_size=1,stop_after_open_position=True)
    f._forced_entry_terminal_refs={};f._forced_exit_terminal_refs={};f._forced_phase='entry_submitted';f._forced_legs=2
    f._observed_open_pair=False;f._pair_open_bar_at=None;f._pair_open_tick_at=None;f._tick_count=3;f.stopped=False
    f.cerebro=SimpleNamespace(runstop=lambda: setattr(f,'stopped',True))
    orders=[order(1,tag+'short_a',8 if first_bad else 4, 0 if first_bad else (0.5 if partial else 1)),order(2,tag+'long_b',4)]
    if reverse: orders.reverse()
    f.pending_refs={orders[1].ref};cls.after_terminal_order(f,orders[0]);f.pending_refs.clear();cls.after_terminal_order(f,orders[1])
    success=not first_bad and not partial
    assert f._forced_phase == ('open' if success else 'unbalanced')
    assert f._observed_open_pair is success
    assert f.stopped is (success and cls.__name__ == 'PairSpreadStrategy')
    assert len(f._forced_entry_terminal_refs)==2


@pytest.mark.parametrize('path', PAIR_5S[:6], ids=lambda p: str(p.relative_to(ROOT)))
@pytest.mark.parametrize('reverse', [False, True])
def test_paired_bars_wait_for_same_period_and_match_history(path, reverse):
    m=load(path); cls=m.PairSpreadStrategy; base=m.FiveSecondBarStrategyBase
    class Fake:
        _bar_key=base._bar_key; _record_completed_bar=base._record_completed_bar
        _paired_history=cls._paired_history; _mean_spread=cls._mean_spread
        def _pair_is_open(self): return False
        def _pair_is_flat(self): return True
        def _handle_forced_signals(self): return False
        def _pair_legs_blocked(self,*args): return None
        def _submit_market(self,**kw): self.calls.append(kw)
        def maybe_stop_after_bar_limit(self): pass
    f=Fake();f.p=SimpleNamespace(symbol_a='A',symbol_b='B',spread_window=2,entry_edge=1,exit_edge=.2,order_size=1,open_offset='open',close_offset='close',max_roundtrips=1)
    f.bar_history=defaultdict(lambda:deque(maxlen=64));f.bar_counts=defaultdict(int);f.latest_bars={};f._last_bar_keys={}
    f._last_paired_bar_key=None;f._decision_bars=None;f._forced_phase='idle';f.pending_refs=set();f.completed_roundtrips=0;f.calls=[]
    def bar(sym,key,value):
        record=f._record_completed_bar(sym,key,value,value,value,value,0)
        cls.on_completed_bar(f,record)
    for key in (1,2):
        for sym in ('B','A') if reverse else ('A','B'): bar(sym,key,100)
    first,second=('B','A') if reverse else ('A','B')
    bar(first,3,110)
    assert f.calls == []
    bar(second,3,110)
    assert f.calls == []
    assert f._mean_spread() == 0
    # Missing one period cannot be paired by list position.
    bar('A',4,120);bar('A',5,130);bar('B',5,130)
    assert f.calls == []
    assert f._mean_spread() == 0


@pytest.mark.parametrize('path', SINGLES, ids=lambda p: str(p.relative_to(ROOT)))
@pytest.mark.parametrize('seconds', [1,45,90])
def test_tick_bucket_continuity_and_order(path,seconds):
    cls=load(path).SingleSymbolMixStrategy
    class Fake:
        _tick_datetime=cls._tick_datetime;_tick_bucket_start=cls._tick_bucket_start
        _ingest_tick_bar=cls._ingest_tick_bar
    f=Fake();f.p=SimpleNamespace(bar_seconds=seconds);f._tick_bar_state=None;f.bar_closes=deque()
    epoch=dt.datetime(1970,1,1)
    for moment in (dt.datetime(2026,1,2,9,0,50),dt.datetime(2026,1,2,9,1,2),dt.datetime(2026,1,2,10,0,2)):
        tick=SimpleNamespace(datetime=moment,price=100)
        bucket=f._tick_bucket_start(tick)
        assert (bucket-epoch).total_seconds() % seconds == 0
        assert dt.timedelta(0) <= moment-bucket < dt.timedelta(seconds=seconds)
        f._ingest_tick_bar(tick)
    with pytest.raises(ValueError):
        f._ingest_tick_bar(SimpleNamespace(datetime=dt.datetime(2026,1,2,9,0,50),price=99))


@pytest.mark.parametrize('view,expected', [(None,[]),({'closable':0},[]),({'closable':0.5},[('close',.5)]),({'closable':1},[('close',1)])])
def test_gateway_reversal_waits_for_full_close(view,expected):
    cls=load(ROOT/'examples/live/007_ctp_gateway/sa_dual_ma_gateway/sa_dual_ma_strategy.py').DualMAStrategy
    class Broker:
        def get_closable(self,*args):
            if view is None: raise RuntimeError('unavailable')
            return view
    class Fake:
        _own_sizes=cls._own_sizes;_close_plan=cls._close_plan
        def get_strategy_position(self,data,side): return SimpleNamespace(size=self.sizes[0 if side=='long' else 1])
        def _submit(self,buy,size,offset,label):
            self.calls.append((offset,size));return SimpleNamespace(ref=len(self.calls))
        def log(self,*args): pass
    f=Fake();f.data=SimpleNamespace(close=[100]);f.fast_ma=[101];f.slow_ma=[100];f.crossover=[1];f.broker=Broker();f.live_data=True
    f.close_orders={};f.open_order=None;f._pending_reversal=None;f.bar_count=0;f.p=SimpleNamespace(order_size=1);f.calls=[];f.sizes=(0,1)
    cls.next(f)
    assert f.calls == expected
    if view and view.get('closable') == 1:
        assert f._pending_reversal is True
        f.close_orders.clear();f.sizes=(0,0);f.crossover=[0];cls.next(f)
        assert f.calls == [('close',1),('open',1)]
    else:
        assert f._pending_reversal is None

@pytest.mark.parametrize('path', PAIR_5S + PAIR_OTHER, ids=lambda p: str(p.relative_to(ROOT)))
@pytest.mark.parametrize('status_a,filled_a,flat', [(4,1,True), (8,0,True), (4,.5,True), (4,1,False)])
def test_forced_exit_requires_both_terminal_fills_and_flat_position(path,status_a,filled_a,flat):
    m=load(path)
    cls = getattr(m, 'PairSpreadStrategy', None) or getattr(m, 'PairMixArbitrageStrategy', None) or m.PairTickArbitrageStrategy
    tag = 'forced_pair_bar_close_' if cls.__name__ == 'PairSpreadStrategy' else ('forced_mix_pair_close_' if 'Mix' in cls.__name__ else 'forced_pair_close_')
    class Fake:
        _forced_terminals_complete=staticmethod(cls._forced_terminals_complete)
        def _pair_is_flat(self): return flat
        def forced_order_mode_enabled(self): return True
        def log(self,*args): pass
        def stop_if_roundtrips_complete(self,*args): pass
    f=Fake();f.p=SimpleNamespace(symbol_a='A',symbol_b='B',order_size=1,max_roundtrips=1,stop_after_open_position=False)
    f._forced_entry_terminal_refs={};f._forced_exit_terminal_refs={};f._forced_phase='exit_submitted';f._forced_legs=2
    f._observed_open_pair=True;f._pair_open_bar_at=3;f._pair_open_tick_at=3;f.completed_roundtrips=0
    f.pending_refs={2}; cls.after_terminal_order(f,order(1,tag+'buy_a',status_a,filled_a))
    f.pending_refs.clear(); cls.after_terminal_order(f,order(2,tag+'sell_b',4,1))
    success=status_a == 4 and filled_a == 1 and flat
    assert f._forced_phase == ('done' if success else 'unbalanced')
    assert f.completed_roundtrips == int(success)
    assert len(f._forced_exit_terminal_refs)==2


def test_gateway_rejected_close_cancels_reversal():
    cls=load(ROOT/'examples/live/007_ctp_gateway/sa_dual_ma_gateway/sa_dual_ma_strategy.py').DualMAStrategy
    class Fake:
        def log(self,*args): pass
    f=Fake();f._pending_reversal=True;f.open_order=None;f.close_orders={5:object()}
    rejected=SimpleNamespace(ref=5, info={}, status=8, Submitted=1, Accepted=2, Partial=3, Completed=4,
                             getstatusname=lambda:'Rejected')
    cls.notify_order(f,rejected)
    assert f._pending_reversal is None
    assert f.close_orders == {}


def test_gateway_partial_close_submission_cannot_arm_reversal():
    cls=load(ROOT/'examples/live/007_ctp_gateway/sa_dual_ma_gateway/sa_dual_ma_strategy.py').DualMAStrategy
    class Fake:
        _close_plan=cls._close_plan
        def _own_sizes(self): return (0,2)
        def _submit(self,buy,size,offset,label):
            self.calls.append((offset,size));return SimpleNamespace(ref=1) if len(self.calls)==1 else None
        def log(self,*args): pass
    f=Fake();f.p=SimpleNamespace(order_size=1);f.data=SimpleNamespace(close=[100]);f.fast_ma=[101];f.slow_ma=[100];f.crossover=[1]
    f.broker=SimpleNamespace(get_closable=lambda *_: {'venue':'SHFE','closable_today':1,'closable_yesterday':1})
    f.live_data=True;f.close_orders={};f.open_order=None;f._pending_reversal=None;f.bar_count=0;f.calls=[]
    cls.next(f)
    assert f.calls==[('close_yesterday',1),('close_today',1)]
    assert f._pending_reversal is None
    assert list(f.close_orders)==[1]

@pytest.mark.parametrize('path', PAIR_5S + PAIR_OTHER, ids=lambda p: str(p.relative_to(ROOT)))
def test_non_integral_close_quantity_is_not_rounded_up(path):
    m=load(path)
    class Fake:
        def log(self,*args): pass
    # The method must return before resolving a feed or touching a broker.
    assert m.ConfigurableFuturesStrategyBase._submit_market(Fake(),'buy','A',0.6,'auto','close_a') is None


def test_multiple_full_close_orders_for_split_offsets_are_allowed():
    cls=load(PAIR_5S[0]).PairSpreadStrategy
    assert cls._forced_terminals_complete({
        1: ('forced_pair_bar_close_buy_a', True, 1, 1),
        2: ('forced_pair_bar_close_buy_a', True, 1, 1),
        3: ('forced_pair_bar_close_sell_b', True, 2, 2),
    })
