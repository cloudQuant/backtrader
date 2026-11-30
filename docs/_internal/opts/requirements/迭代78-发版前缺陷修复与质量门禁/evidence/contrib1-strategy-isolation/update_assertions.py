import ast,json,re
from pathlib import Path
root=Path('/Users/yunjinqi/Documents/new_projects/backtrader')
base=root/'tests/functional/strategies'
cases={
 'ccc':'mean_reversion/test_0125_0399_exp_kwan_ccc.py',
 'brain':'mean_reversion/test_0070_0241_exp_braintrend2_absolutelynolaglwma_x2macandle_mmrec.py',
 'lsma':'mean_reversion/test_0195_0974_lsma_angle.py',
 'brake_exp':'trend_following/test_0308_1253_brake_exp.py',
 'brake_ma':'trend_following/test_0309_1254_brake_ma.py',
 'brakeparb':'trend_following/test_0310_1258_brakeparb.py',
}
summary=json.loads(Path('/tmp/iteration78-implementation/contrib1-isolation/comparison-summary.json').read_text())
for case,rel in cases.items():
 p=base/rel;s=p.read_text(); marker='def test_';idx=s.index(marker); head=s[:idx]; tail=s[idx:]; metrics=summary['pairs'][case]['new_metrics']; changes=[]
 def replace_assert(m):
  key,old=m.group(1),m.group(2)
  if key not in metrics: raise RuntimeError((case,key))
  new=metrics[key]
  if ast.literal_eval(old)==new: return m.group(0)
  changes.append((key,old,new)); return f"    assert metrics.get('{key}') == {new!r}, f\"{key}: expected={new!r}, got={{metrics.get('{key}')!r}}\""
 tail=re.sub(r"^    assert metrics\.get\('([^']+)'\) == ([\d.\-]+), f\"[^\n]+\"$",replace_assert,tail,flags=re.M)
 def replace_close(m):
  key,old=m.group(1),m.group(2)
  if key not in metrics: raise RuntimeError((case,key))
  new=metrics[key]
  if not isinstance(new,(int,float)): raise RuntimeError((case,key,new))
  if ast.literal_eval(old)==new: return m.group(0)
  changes.append((key,old,new));return m.group(0).replace(", "+old+", tol=",", "+repr(float(new))+", tol=",1)
 tail=re.sub(r"^    _close\(metrics\.get\('([^']+)'\), ([\d.eE+\-]+), tol=[^\n]+$",replace_close,tail,flags=re.M)
 assert changes,(case,'no changes')
 first=tail.index("    assert metrics.get('")
 tail=tail[:first]+'    # Iteration 78: isolated indicator comparison and independent formula evidence.\n'+tail[first:]
 p.write_text(head+tail)
 print(case,changes)
