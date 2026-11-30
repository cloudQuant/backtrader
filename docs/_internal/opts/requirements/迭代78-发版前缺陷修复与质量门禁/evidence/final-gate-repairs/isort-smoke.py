import ast
from collections import defaultdict
import importlib
import json
import logging
import os
from pathlib import Path
import sys

source_root=Path(os.environ['ISORT_SOURCE_ROOT']).resolve()
import backtrader as bt
package_origin=Path(bt.__file__).resolve()
if not package_origin.is_relative_to(source_root):
    raise RuntimeError(f'unexpected backtrader import location: {package_origin}')

import pandas as pd

packages=['backtrader.brokers.btapi_state','backtrader.feeds','backtrader.futures',
          'backtrader.research','backtrader.utils']
def description(value):
    if isinstance(value, logging.Logger):
        return {'type':'logger','name':value.name}
    if isinstance(value,type(sys)):
        return {'type':'module','name':value.__name__}
    mod=getattr(value,'__module__',None)
    name=getattr(value,'__qualname__',None)
    if mod and name:return {'type':'object','module':mod,'name':name}
    if value is None or isinstance(value,(str,int,float,bool)):
        return {'type':'value','value':value}
    return {'type':'instance','class':type(value).__module__+'.'+type(value).__qualname__}

exports={}
for name in packages:
    module=importlib.import_module(name)
    origin=Path(module.__file__).resolve()
    if not origin.is_relative_to(source_root):raise RuntimeError(f'wrong import location: {name} {origin}')
    exports[name]={key:description(value) for key,value in sorted(vars(module).items()) if not key.startswith('_')}

feeds=importlib.import_module('backtrader.feeds')
init_path=source_root/'backtrader/feeds/__init__.py'
tree=ast.parse(init_path.read_text(encoding='utf-8'))
origins=defaultdict(list)
wildcards=[]
for node in tree.body:
    if not isinstance(node,ast.ImportFrom):continue
    absolute=importlib.util.resolve_name('.'*node.level+(node.module or ''),'backtrader.feeds') if node.level else node.module
    mod=importlib.import_module(absolute)
    for alias in node.names:
        if alias.name=='*':
            names=getattr(mod,'__all__',None)
            if names is None:names=[name for name in vars(mod) if not name.startswith('_')]
            wildcards.append({'module':absolute,'exports':sorted(names)})
            for name in names:origins[name].append(absolute)
        else:origins[alias.asname or alias.name].append(absolute)
collisions={name:items for name,items in sorted(origins.items()) if len(set(items))>1}
feed_resolved={name:description(getattr(feeds,name)) for name in collisions if hasattr(feeds,name)}
feed_identity_origins={name:[origin for origin in items if getattr(importlib.import_module(origin),name,None) is getattr(feeds,name)] for name,items in collisions.items() if hasattr(feeds,name)}

aliases={name:description(getattr(bt.indicators,name)) for name in ('SMA','EMA','TRIX','Trix','TrixSignal','MACD')}
assert bt.indicators.TRIX is bt.indicators.Trix
assert bt.indicators.TRIX is not bt.indicators.TrixSignal
values=[float(i) for i in range(1,11)]
frame=pd.DataFrame(dict.fromkeys(('open','high','low','close','volume'),values),
                   index=pd.date_range('2020-01-01',periods=len(values)))
class Strategy(bt.Strategy):
    def __init__(self):self.sma=bt.indicators.SMA(self.data.close,period=3)
    def next(self):
        if not self.position and not hasattr(self,'sent'):
            self.sent=True
            self.buy(size=1)
results=[]
for once in (False,True):
    cerebro=bt.Cerebro(stdstats=False,runonce=once)
    cerebro.adddata(bt.feeds.PandasData(dataname=frame));cerebro.addstrategy(Strategy)
    result=cerebro.run()[0]
    row={'runonce':once,'sma':result.sma[0],'position':result.position.size,'value':cerebro.broker.getvalue()}
    assert row['sma']==9.0 and row['position']==1 and row['value']==10006.0,row
    results.append(row)
print(json.dumps({'source_root':str(source_root),'backtrader_origin':str(package_origin),
                  'package_exports':exports,'aliases':aliases,'cerebro':results,
                  'star_imports':wildcards,'star_or_explicit_name_collisions':collisions,
                  'resolved_feed_collision_bindings':feed_resolved,'resolved_feed_identity_origins':feed_identity_origins},ensure_ascii=False,indent=2))
