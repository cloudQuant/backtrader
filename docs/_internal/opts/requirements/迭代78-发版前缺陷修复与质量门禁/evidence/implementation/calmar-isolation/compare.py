import datetime
import hashlib
import importlib.util
import json
import math
import subprocess
import sys
import types
from pathlib import Path
import pandas as pd
import backtrader as bt

root=Path('/Users/yunjinqi/Documents/new_projects/backtrader')
path=root/'tests/functional/strategies/misc/test_49_calmar_analyzer.py'
spec=importlib.util.spec_from_file_location('calmar_strategy_49',path)
module=importlib.util.module_from_spec(spec);sys.modules[spec.name]=module;spec.loader.exec_module(module)
datafile=module.resolve_data_path('yhoo-1996-2014.txt')
old_src=subprocess.check_output(['git','show','a1863c2386b23fe08a4972a5ee06a8608ad11b1f:backtrader/analyzers/calmar.py'],cwd=root)
oldmod=types.ModuleType('backtrader.analyzers._calmar_baseline_i78');oldmod.__package__='backtrader.analyzers';sys.modules[oldmod.__name__]=oldmod
exec(compile(old_src,'<calmar-old>','exec'),oldmod.__dict__)
class Equity(bt.Analyzer):
 def start(self): self.observations=[]
 def next(self): self.observations.append((self.strategy.datetime.datetime().isoformat(),self.strategy.broker.getvalue()))
results=[]
for runonce in (True,False):
 c=bt.Cerebro(stdstats=True);c.broker.setcash(100000.0)
 c.adddata(bt.feeds.YahooFinanceCSVData(dataname=str(datafile),fromdate=datetime.datetime(2005,1,1),todate=datetime.datetime(2010,12,31)))
 c.addstrategy(module.CalmarTestStrategy);c.addsizer(bt.sizers.FixedSize,stake=100)
 c.addanalyzer(bt.analyzers.Calmar,_name='new');c.addanalyzer(oldmod.Calmar,_name='old');c.addanalyzer(Equity,_name='equity')
 s=c.run(runonce=runonce)[0]
 observations=s.analyzers.equity.observations
 df=pd.DataFrame(observations,columns=['dt','equity']);df['dt']=pd.to_datetime(df.dt);df['month']=df.dt.dt.to_period('M')
 closes=df.groupby('month',sort=True).last();tail=closes.tail(37);values=tail['equity'].to_numpy()
 # New contract: 36 period returns and rolling max drawdown based on 37 month-end closes.
 peak=float(values[0]); maxdd=0.0;peak_month=trough_month=None;running_peak_month=tail.index[0]
 for month,value in zip(tail.index,values,strict=True):
  value=float(value)
  if value>peak: peak=value;running_peak_month=month
  dd=1-value/peak
  if dd>maxdd: maxdd=dd;peak_month=running_peak_month;trough_month=month
 cagr=(float(values[-1])/float(values[0]))**(12/36)-1
 new=list(s.analyzers.new.get_analysis().values())[-1];old=list(s.analyzers.old.get_analysis().values())[-1]
 results.append(dict(runonce=runonce,bars=s.bar_num,buys=s.buy_count,sells=s.sell_count,final_value=c.broker.getvalue(),monthly_count=len(closes),window_start_month=str(tail.index[0]),window_end_month=str(tail.index[-1]),start_equity=float(values[0]),end_equity=float(values[-1]),maxdrawdown=maxdd,peak_month=str(peak_month),trough_month=str(trough_month),cagr=cagr,independent_calmar=cagr/maxdd,new_calmar=new,old_calmar=old,points=[{'month':str(m),'last_dt':str(row['dt'].date()),'equity':float(row['equity'])} for m,row in tail.iterrows()]))
sha=lambda x:hashlib.sha256(x).hexdigest()
out={'candidate_git_sha':subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip(),'input_data':str(datafile),'input_sha256':sha(datafile.read_bytes()),'strategy_file':str(path),'strategy_sha256':sha(path.read_bytes()),'current_calmar_sha256':sha((root/'backtrader/analyzers/calmar.py').read_bytes()),'old_calmar_git':'a1863c2386b23fe08a4972a5ee06a8608ad11b1f','old_calmar_sha256':sha(old_src),'results':results}
print(json.dumps(out,ensure_ascii=False,indent=2))
