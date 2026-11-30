import hashlib,json
from pathlib import Path
b=Path('/tmp/iteration78-implementation/contrib1-isolation'); runs=b/'runs'; manifest=json.loads((b/'manifest.json').read_text());fixed=json.loads((b/'fixed-rdp-manifest.json').read_text())
def manifesthash(m): return hashlib.sha256(json.dumps(m,sort_keys=True,separators=(',',':')).encode()).hexdigest()
summary={'candidate_git_sha':manifest['candidate'],'baseline_git_sha':'0dbf0f86b', 'snapshot_manifest_sha256':manifesthash(manifest['snapshot']),'rdp_fixed_snapshot_manifest_sha256':manifesthash(fixed['snapshot']),'method':'same copied package source and same repository strategy/input per pair; only target module replaced with git baseline; test assertions stripped solely for metrics capture; all production strategy code unmodified. Evidence records are not a test PASS.', 'pairs':{}}
for case in ['rdp','ccc','brain','lsma','brake_exp','brake_ma','brakeparb']:
 o=json.loads((runs/f'old_{case}.json').read_text());n=json.loads((runs/('fixed_rdp.json' if case=='rdp' else f'new_{case}.json')).read_text())
 assert o['data_sha256']==n['data_sha256'] and o['strategy_sha256']==n['strategy_sha256']
 first=next(({'index':i,'old':a,'new':b} for i,(a,b) in enumerate(zip(o['rows'],n['rows'])) if a!=b),None)
 key='brake_exp' if case=='brake_ma' else case
 summary['pairs'][case]={'source':manifest['old'][key], 'strategy_sha256':n['strategy_sha256'],'data_sha256':n['data_sha256'],'old_metrics':o['metrics'],'new_metrics':n['metrics'],'trace_bar_count':len(n['rows']),'first_difference':first,'independent':n.get('independent',[])}
 if case=='rdp':summary['pairs'][case]['source']['new_sha256']=fixed['snapshot']['indicators/contrib/kwan_rdp_indicator.py']
 if case!='rdp':
  assert n['independent']
  for proof in n['independent']:
   for field in ('ccc','double_lwma','color','angle','buy','sell'):
    if 'expected_'+field in proof:
     assert abs(proof['expected_'+field]-proof['observed_'+field])<1e-8,proof
(b/'comparison-summary.json').write_text(json.dumps(summary,ensure_ascii=False,indent=2)+'\n')
print('snapshot:',summary['candidate_git_sha'],summary['snapshot_manifest_sha256'])
for case,s in summary['pairs'].items():
 print(case,'win/loss/trades',*[tuple(s[m].get(k) for k in ['win_count','loss_count','total_trades']) for m in ['old_metrics','new_metrics']], 'first_diff', s['first_difference']['index'] if s['first_difference'] else None, 'proof',s['independent'])
