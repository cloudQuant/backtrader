import contextlib, datetime, hashlib, importlib.util, json, math, os, sys
from pathlib import Path
import backtrader as bt

case=sys.argv[1]
root=Path('/Users/yunjinqi/Documents/new_projects/backtrader')
paths={
 'xma':('tests/functional/strategies/mean_reversion/test_0122_0389_exp_2xma_ichimoku_oscillator.py','Exp2XmaIchimokuOscillatorStrategy','osc'),
 'vinin':('tests/functional/strategies/trend_following/test_0146_1272_vinini_trend.py','VininITrendStrategy','indicator'),
 'round':('tests/functional/strategies/trend_following/test_0150_1288_ma_rounding_channel.py','MARoundingChannelStrategy','channel'),
}
filename, class_name, indicator_name=paths[case]
module_name='iteration78_case'
spec=importlib.util.spec_from_file_location(module_name,root/filename)
mod=importlib.util.module_from_spec(spec)
sys.modules[module_name]=mod
spec.loader.exec_module(mod)
strategy=getattr(mod,class_name)
original_next=strategy.next
rows=[]
orders=[]
last_state=None
independent=None

def normalized(value):
    if isinstance(value, float) and not math.isfinite(value): return None
    return value

def next_traced(self):
    global last_state, independent
    obj=getattr(self,indicator_name)
    stamp=self.datas[0].datetime.datetime().isoformat()
    signals=[normalized(float(line[0])) for line in obj.lines]
    if independent is None and case == 'xma':
        data = self.data1
        def xma_expected(period, length):
            midpoints = [(max(float(data.high[-j-k]) for k in range(period)) +
                          min(float(data.low[-j-k]) for k in range(period))) / 2
                         for j in range(length)]
            return sum(midpoints) / length
        p = self.p
        one = xma_expected(p.up_period1, p.x_length1)
        two = xma_expected(p.up_period2, p.x_length2)
        independent = {'time': stamp, 'feed_length':len(data), 'xma1':one, 'xma2':two,
                       'expected_line': (one-two)/p.point, 'observed_line':signals[0],
                       'observed_xma1':float(obj.xma1[0]), 'observed_xma2':float(obj.xma2[0])}
    elif independent is None and case == 'vinin':
        p=self.p
        def raw(j):
            close = float(self.data.close[-j])
            score = 0
            for k in range(p.ma_count):
                period=p.length1+k*p.ma_step
                average=sum(float(self.data.close[-j-i]) for i in range(period))/period
                score += 1 if close > average else -1
            return 100.0*score/p.ma_count
        window=[raw(j) for j in reversed(range(p.length2))]
        weighted=sum(i*v for i,v in enumerate(window,1))/(p.length2*(p.length2+1)/2)
        independent={'time':stamp,'method2':p.ma_method2,'resolver':'weighted moving average fallback',
                     'raw_scores':window,'expected_weighted':weighted,'observed':signals[0]}
    elif independent is None and case == 'round':
        independent={'time':stamp,'ma_round':obj.p.ma_round,'point':obj.p.point if hasattr(obj.p,'point') else None,
                     'feed_compression':self.data._compression,'observed_base':signals[0],
                     'effective_threshold':getattr(obj,'_ma_ro',None)}
    before=(self.buy_count,self.sell_count,getattr(self.position,'size',0))
    original_next(self)
    after=(self.buy_count,self.sell_count,getattr(self.position,'size',0))
    row=[stamp,*signals,*after]
    rows.append(row)
    if after != last_state:
        orders.append([stamp,*before,*after])
        last_state=after
strategy.next=next_traced
metrics=None
orig=mod.extract_metrics
def metric_wrapper(*a,**kw):
    global metrics
    metrics=orig(*a,**kw)
    return metrics
mod.extract_metrics=metric_wrapper
oldrun=bt.Cerebro.run
def run_forced(self,*a,**kw):
    kw['runonce']=True
    return oldrun(self,*a,**kw)
bt.Cerebro.run=run_forced
sys.argv=['case']
with open('strategy.log','w') as log, contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
    try:
        mod._invoke_strategy_main()
    except SystemExit as e:
        if e.code not in (None,0): raise
if not isinstance(metrics,dict): raise RuntimeError('metrics absent')
def digest(path): return hashlib.sha256(Path(path).read_bytes()).hexdigest()
result={'case':case,'package':bt.__file__,'strategy_hash':digest(root/filename),
        'data_hash':digest(root/'tests/datas/XAUUSD_M15.csv'),
        'metrics':{k:normalized(v) for k,v in metrics.items()},'rows':rows,'orders':orders,
        'independent_first':independent}
Path('result.json').write_text(json.dumps(result,ensure_ascii=False,default=str))
print(case,'strategy',len(rows),'bars, order changes',len(orders),'metrics',metrics)
