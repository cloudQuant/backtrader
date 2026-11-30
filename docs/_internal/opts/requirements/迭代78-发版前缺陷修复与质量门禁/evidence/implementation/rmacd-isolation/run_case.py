import contextlib, hashlib, importlib.util, json, math, sys
from pathlib import Path
import backtrader as bt
root=Path('/Users/yunjinqi/Documents/new_projects/backtrader')
script=root/'tests/functional/strategies/trend_following/test_0320_1290_rmacd.py'
spec=importlib.util.spec_from_file_location('rmacd_isolated_test',script);mod=importlib.util.module_from_spec(spec);sys.modules[spec.name]=mod;spec.loader.exec_module(mod)
strategy=mod.RMACDStrategy;original_next=strategy.next;rows=[];events=[];evidence=[];last=None

def calculate(data,period,offset=0):
    weights=(1.,8.,8.,1.)
    def raw(ago):
        numer=sum(weights[k]*float(data.volume[-ago-k])*(float(data.close[-ago-k])-float(data.open[-ago-k])) for k in range(4))
        denom=sum(weights[k]*float(data.volume[-ago-k])*(float(data.high[-ago-k])-float(data.low[-ago-k])) for k in range(4))
        return numer,denom
    samples=[raw(offset+j) for j in range(period)]
    num=sum((period-j)*n for j,(n,d) in enumerate(samples))
    den=sum((period-j)*d for j,(n,d) in enumerate(samples))
    return (num/den if den else 0.0),samples[0],num,den

def trace(self):
    global last
    obj=self.indicator;data=self.data
    t=data.datetime.datetime().isoformat()
    values=[float(obj.rmacd[0]),float(obj.signal[0]),float(obj.trvi.trvi[0]),float(obj.trvi.signal[0]),float(obj.rvi[0])]
    before=[self.buy_count,self.sell_count,self.position.size]
    if len(rows) in (0,30,500,3000) and len(data)>self.p.slow_trvi+31:
        computations=[calculate(data,self.p.slow_trvi,i) for i in range(4)]
        expected_signal=sum(w*x[0] for w,x in zip((4.,3.,2.,1.),computations))/10
        evidence.append({'time':t,'feed_length':len(data),'period':self.p.slow_trvi,'volume_type':self.p.volume_type,'current_raw_numerator_and_denominator':computations[0][1], 'weighted_numerator':computations[0][2], 'weighted_denominator':computations[0][3], 'independent_trvi':computations[0][0], 'observed_trvi':values[2], 'independent_trvi_signal':expected_signal, 'observed_trvi_signal':values[3], 'independent_rmacd':values[4]-expected_signal, 'observed_rmacd':values[0]})
    original_next(self)
    after=[self.buy_count,self.sell_count,self.position.size]
    rows.append([t,*values,*after])
    if after!=last:events.append([t,*before,*after]);last=after
strategy.next=trace
orig=mod.extract_metrics;metrics=None
def capture(*a,**kw):
    global metrics
    metrics=orig(*a,**kw);return metrics
mod.extract_metrics=capture
run=bt.Cerebro.run
def force(self,*a,**kw):kw['runonce']=True;return run(self,*a,**kw)
bt.Cerebro.run=force
sys.argv=['isolated']
with open('strategy.log','w') as log,contextlib.redirect_stdout(log),contextlib.redirect_stderr(log):
    mod.run()
if not isinstance(metrics,dict):raise RuntimeError('no metrics')
def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()
result={'package':bt.__file__,'target_sha256':sha(Path(bt.__file__).parent/'indicators/contrib/trvi_indicator.py'),'strategy_sha256':sha(script),'input_sha256':sha(root/'tests/datas/XAUUSD_M15.csv'),'metrics':metrics,'rows':rows,'events':events,'independent_samples':evidence}
Path('result.json').write_text(json.dumps(result,ensure_ascii=False,default=str))
print('rows',len(rows),'event changes',len(events),'samples',len(evidence),'metrics',metrics)
