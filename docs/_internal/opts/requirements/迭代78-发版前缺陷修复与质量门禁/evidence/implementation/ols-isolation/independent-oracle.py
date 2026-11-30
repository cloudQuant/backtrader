import hashlib
import json
import math
from pathlib import Path
import pandas as pd

paths = [Path('tests/datas/V.csv'), Path('tests/datas/MA.csv')]
v, ma = [pd.read_csv(p, parse_dates=['Date'], index_col='Date') for p in paths]
common = v.index.intersection(ma.index)
y = list(v.loc[common].iloc[:500]['Close'])
x = list(ma.loc[common].iloc[:500]['Close'])

def regression(i, period):
    xs, ys = x[i-period+1:i+1], y[i-period+1:i+1]
    xm, ym = math.fsum(xs)/period, math.fsum(ys)/period
    slope = math.fsum((a-xm)*(b-ym) for a,b in zip(xs,ys,strict=True)) / math.fsum((a-xm)**2 for a in xs)
    intercept = ym - slope*xm
    return slope, intercept, y[i] - slope*x[i] - intercept

def oracle(fit_period, spread_period):
    rows = [regression(i,fit_period) for i in range(len(x)-spread_period,len(x))]
    spreads = [row[2] for row in rows]
    mean = math.fsum(spreads)/len(spreads)
    std = math.sqrt(math.fsum((value-mean)**2 for value in spreads)/len(spreads))
    return {'fit_period':fit_period,'spread_period':spread_period,'slope':rows[-1][0],
            'intercept':rows[-1][1],'spread':rows[-1][2],'mean_spread':mean,'std_spread':std,
            'zscore':(spreads[-1]-mean)/std}

print(json.dumps({'files': {str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in paths},
 'old_fit10_spread20':oracle(10,20),'new_fit20_spread20':oracle(20,20)},indent=2))
