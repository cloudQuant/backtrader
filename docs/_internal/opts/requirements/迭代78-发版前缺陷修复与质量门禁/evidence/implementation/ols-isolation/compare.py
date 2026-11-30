import importlib.util
import json
import math
import sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
import pandas as pd
import backtrader as bt
import backtrader.indicators as ind
from tests.functional.strategies.mean_reversion.test_63_pairs_trading_strategy import PairsTradingStrategy

mode = sys.argv[1]
if mode == 'old':
 import ast
 import backtrader.indicators.ols as current_ols
 source = (Path(__file__).parent / 'ols-pre78.py').open(encoding='utf-8').read()
 tree = ast.parse(source)
 old_class = next(node for node in tree.body
                  if isinstance(node, ast.ClassDef) and node.name == 'OLS_TransformationN')
 isolated = ast.Module(body=[old_class], type_ignores=[])
 namespace = vars(current_ols).copy()
 exec(compile(isolated, 'ols-pre78.py', 'exec'), namespace)
 ind.OLS_TransformationN = namespace['OLS_TransformationN']

v=pd.read_csv('tests/datas/V.csv',parse_dates=['Date'],index_col='Date')
ma=pd.read_csv('tests/datas/MA.csv',parse_dates=['Date'],index_col='Date')
common=v.index.intersection(ma.index); v=v.loc[common].iloc[:500]; ma=ma.loc[common].iloc[:500]
for frame in (v,ma):
 frame.columns=[name.lower() for name in frame.columns]

def independent_slope(n):
 x=list(ma.close.iloc[-n:]);y=list(v.close.iloc[-n:]);xm=math.fsum(x)/n;ym=math.fsum(y)/n
 return math.fsum((a-xm)*(b-ym) for a,b in zip(x,y,strict=True))/math.fsum((a-xm)**2 for a in x)

rows=[]
for runonce in (False,True):
 c=bt.Cerebro()
 c.adddata(bt.feeds.PandasData(dataname=v,name='V'))
 c.adddata(bt.feeds.PandasData(dataname=ma,name='MA'))
 c.addstrategy(PairsTradingStrategy)
 c.broker.setcash(100000);c.broker.setcommission(commission=.001)
 c.addanalyzer(bt.analyzers.SharpeRatio,_name='sharpe',riskfreerate=0.0)
 c.addanalyzer(bt.analyzers.Returns,_name='returns')
 c.addanalyzer(bt.analyzers.DrawDown,_name='drawdown')
 c.addanalyzer(bt.analyzers.TradeAnalyzer,_name='trades')
 strategy=c.run(runonce=runonce)[0]
 result={'mode':mode,'runonce':runonce,'bar_num':strategy.bar_num,'buy_count':strategy.buy_count,'sell_count':strategy.sell_count,
         'final_value':c.broker.getvalue(),'sharpe':strategy.analyzers.sharpe.get_analysis().get('sharperatio'),
         'annual_return':strategy.analyzers.returns.get_analysis().get('rnorm'),
         'max_drawdown':strategy.analyzers.drawdown.get_analysis().get('max',{}).get('drawdown'),
         'fit_period':strategy.transform.slint.p.period,'last_slope':strategy.transform.slint.slope[0],
         'last_intercept':strategy.transform.slint.intercept[0], 'last_spread':strategy.transform.spread[0],
         'last_zscore':strategy.transform.zscore[0], 'oracle_slope_10':independent_slope(10), 'oracle_slope_20':independent_slope(20)}
 rows.append(result)
print(json.dumps(rows,ensure_ascii=False,indent=2))
