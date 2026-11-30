import ast, contextlib, hashlib, importlib.util, json, math, sys
from pathlib import Path
import backtrader as bt

case, out = sys.argv[1:]
root = Path('/Users/yunjinqi/Documents/new_projects/backtrader')
cases={
 'rdp':('mean_reversion/test_0124_0398_exp_kwan_rdp.py','ExpKwanRdpStrategy',['kwan']),
 'ccc':('mean_reversion/test_0125_0399_exp_kwan_ccc.py','ExpKwanCccStrategy',['kwan']),
 'brain':('mean_reversion/test_0070_0241_exp_braintrend2_absolutelynolaglwma_x2macandle_mmrec.py','ExpBrainTrend2AbsolutelyNoLagLwmaX2MACandleMMRecStrategy',['a_indicator','b_indicator','c_indicator']),
 'lsma':('mean_reversion/test_0195_0974_lsma_angle.py','LsmaAngleStrategy',['indicator']),
 'brake_exp':('trend_following/test_0308_1253_brake_exp.py','BrakeExpStrategy',['indicator']),
 'brake_ma':('trend_following/test_0309_1254_brake_ma.py','BrakeMAStrategy',['indicator']),
 'brakeparb':('trend_following/test_0310_1258_brakeparb.py','BrakeParbStrategy',['indicator']),
}
rel,cls_name,attrs=cases[case]
file=root/'tests/functional/strategies'/rel
source=file.read_bytes(); data=root/'tests/datas/XAUUSD_M15.csv'
def digest(p):return hashlib.sha256(p.read_bytes()).hexdigest()
module_name='iteration78_case'
spec=importlib.util.spec_from_file_location(module_name,file); mod=importlib.util.module_from_spec(spec);sys.modules[module_name]=mod;spec.loader.exec_module(mod)
strategy=getattr(mod,cls_name); original_next=strategy.next
rows=[]
order_trace=[]
trade_trace=[]
independent=[]
original_order=strategy.notify_order
original_trade=strategy.notify_trade
def traced_order(self,order):
 if order.status == order.Completed:
  order_trace.append({'time':self.data.datetime.datetime().isoformat(),'buy':order.isbuy(),'size':order.executed.size,'price':order.executed.price,'cash':self.broker.getcash(),'value':self.broker.getvalue(),'position_size':self.position.size,'position_price':self.position.price})
 original_order(self,order)
def traced_trade(self,trade):
 if trade.isclosed:
  trade_trace.append({'time':self.data.datetime.datetime().isoformat(),'pnl':trade.pnl,'pnlcomm':trade.pnlcomm,'cash':self.broker.getcash(),'value':self.broker.getvalue(),'position_size':self.position.size})
 original_trade(self,trade)
strategy.notify_order=traced_order
strategy.notify_trade=traced_trade
def norm(x):
 if isinstance(x,float) and not math.isfinite(x): return None
 return x
def traced_next(self):
 indicators=[]
 for attr in attrs:
  ind=getattr(self,attr)
  indicators.extend(norm(float(line[0])) for line in ind.lines)
 if not independent or (case == 'brain' and not any('expected_double_lwma' in proof for proof in independent)):
  if case == 'lsma':
   d=self.signal_feed; p=self.p; n=int(p.lsma_period)
   def endpoint(shift):
    samples=[float(d.close[-(shift+i)]) for i in range(n)]
    xm=(n-1)/2; mean=sum(samples)/n
    slope=sum((i-xm)*(v-mean) for i,v in enumerate(samples))/sum((i-xm)**2 for i in range(n))
    return mean-slope*xm
   end=endpoint(int(p.end_shift)); start=endpoint(int(p.start_shift))
   factor=(1000 if 10 <= abs(float(d.close[0])) < 1000 else 100000)/(int(p.start_shift)-int(p.end_shift))
   independent.append({'time':d.datetime.datetime().isoformat(),'expected_angle':factor*(end-start)/2,'observed_angle':indicators[0], 'end_fit':end,'start_fit':start})
  elif case == 'brain' and math.isfinite(float(self.b_indicator.line_value[0])):
   d=self.signal_data; n=int(self.p.b_length); den=n*(n+1)/2
   def weighted(offset): return sum((n-i)*float(d.close[-(offset+i)]) for i in range(n))/den
   expected=sum((n-j)*weighted(j) for j in range(n))/den
   independent.append({'time':d.datetime.datetime().isoformat(),'expected_double_lwma':expected,'observed_double_lwma':float(self.b_indicator.line_value[0])})
  elif case in ('brake_exp','brake_ma','brakeparb'):
   obj=self.indicator
   if case=='brakeparb': buy,sell,up,down=indicators; prevup=float(obj.up[-1]);prevdown=float(obj.down[-1])
   else: up,down,buy,sell=indicators; prevup=float(obj.up_trend[-1]);prevdown=float(obj.down_trend[-1])
   if (prevdown>0 and up>0) or (prevup>0 and down>0):
    independent.append({'time':self.data.datetime.datetime().isoformat(),'previous_up':norm(prevup),'previous_down':norm(prevdown),'current_up':up,'current_down':down,'expected_buy':up if prevdown>0 and up>0 else 0,'expected_sell':down if prevup>0 and down>0 else 0,'observed_buy':buy,'observed_sell':sell})
  elif case=='ccc':
   d=self.data1; p=self.p; n=len(d); a=[]; raw=[]; smooth=None
   def val(line,i): return float(line[-(n-1-i)])
   def ma(seq,m):
    w=list(range(1,m+1)); return sum(x*y for x,y in zip(seq[-m:],w))/sum(w)
   alpha=max(.01,min(.99,2/(int(p.x_length)+1)*(1+.35*max(-100,min(100,int(p.x_phase)))/100)))
   for j in range(n):
    h=val(d.high,j); lo=val(d.low,j); close=val(d.close,j); vol=val(d.volume,j)
    volume=vol if math.isfinite(vol) else 0
    flow=(((close-lo)-(h-close))/(h-lo) if h!=lo else 0)*volume
    a.append((a[-1] if a else 0)+flow)
    if j+1 < max(int(p.fast_ma_period),int(p.slow_ma_period),int(p.cci_period),int(p.momentum_period)+1): continue
    chaikin=ma(a,int(p.fast_ma_period))-ma(a,int(p.slow_ma_period))
    samples=[(val(d.high,k)+val(d.low,k))/2 for k in range(j-int(p.cci_period)+1,j+1)]
    mean=sum(samples)/len(samples); deviation=sum(abs(x-mean) for x in samples)/len(samples)
    cci=(samples[-1]-mean)/(.015*deviation) if deviation else 0
    previous=val(d.close,j-int(p.momentum_period))
    if previous==0: continue
    momentum=100*close/previous
    r=chaikin*cci/momentum if momentum and math.isfinite(momentum) else 100
    smooth=r if smooth is None else smooth+alpha*(r-smooth)
   independent.append({'time':d.datetime.datetime().isoformat(),'expected_ccc':smooth,'observed_ccc':indicators[0], 'sample_count':n})
 if case == 'brain' and not any('expected_color' in proof for proof in independent) and math.isfinite(float(self.a_indicator.color_state[0])):
  d=self.signal_data; n=len(d); period=int(self.p.a_atr_period); trs=[]; river=None; emax=None
  def v(line,i): return float(line[-(n-1-i)])
  for j in range(n):
   h=v(d.high,j); lo=v(d.low,j); op=v(d.open,j); close=v(d.close,j)
   previous=v(d.close,j-1) if j else close
   spread=v(d.spread,j)*float(self.p.point_size) if hasattr(d,'spread') else 0
   tr=max(spread+h-lo,abs(spread+h-previous),abs(lo-previous));trs.append(tr)
   if len(trs)<period: continue
   window=trs[-period:]; atr=sum((i+1)*x for i,x in enumerate(window))*2/(period*(period+1)); width=.7*atr
   if river is None:
    river=(v(d.close,j-2) if j>1 else previous)>previous; emax=previous
   if river and lo < emax-width: river=False;emax=spread+h
   if not river and spread+h > emax+width: river=True;emax=lo
   if river and lo>emax: emax=lo
   if not river and spread+h<emax: emax=spread+h
   color=(0 if op<=close else 1) if river else (4 if op>=close else 3)
  independent.append({'time':d.datetime.datetime().isoformat(),'expected_color':color,'observed_color':float(self.a_indicator.color_state[0]),'sample_count':n})
 before=(getattr(self,'buy_count',None),getattr(self,'sell_count',None),float(self.position.size))
 original_next(self)
 after=(getattr(self,'buy_count',None),getattr(self,'sell_count',None),float(self.position.size))
 rows.append([self.data.datetime.datetime().isoformat(),*indicators,*before,*after])
strategy.next=traced_next
# Extract original test function, removing assertions only; strategy and production source are identical.
tree=ast.parse(source,filename=str(file)); funcs=[x for x in tree.body if isinstance(x,ast.FunctionDef) and x.name.startswith('test_')]; assert len(funcs)==1, (file,funcs)
class StripTestChecks(ast.NodeTransformer):
 def visit_Assert(self,node): return ast.copy_location(ast.Pass(),node)
 def visit_Expr(self,node):
  if isinstance(node.value,ast.Call) and isinstance(node.value.func,ast.Name) and node.value.func.id=='_close': return ast.copy_location(ast.Pass(),node)
  return self.generic_visit(node)
test=StripTestChecks().visit(funcs[0]);test.body.append(ast.Return(value=ast.Name(id='metrics',ctx=ast.Load())))
testmod=ast.fix_missing_locations(ast.Module(body=[test],type_ignores=[]))
exec(compile(testmod,str(file),'exec'),mod.__dict__)
sys.argv=['case']
with open(Path(out).with_suffix('.log'),'w') as log, contextlib.redirect_stdout(log),contextlib.redirect_stderr(log):
 metrics=getattr(mod,test.name)()
if not isinstance(metrics,dict) or not rows: raise RuntimeError('Missing metrics or trace')
result={'case':case,'package':bt.__file__,'strategy_sha256':hashlib.sha256(source).hexdigest(), 'data_sha256':digest(data),'metrics':{k:norm(v) for k,v in metrics.items()},'independent':independent,'orders':order_trace,'trades':trade_trace,'rows':rows}
Path(out).write_text(json.dumps(result,ensure_ascii=False,default=str))
print(case,'bars',len(rows),'metrics',metrics,flush=True)
