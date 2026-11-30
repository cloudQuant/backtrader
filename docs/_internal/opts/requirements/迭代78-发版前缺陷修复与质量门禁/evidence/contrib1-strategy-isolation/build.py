import hashlib,json,shutil,subprocess,os
from pathlib import Path
root=Path('/Users/yunjinqi/Documents/new_projects/backtrader')
out=Path('/tmp/iteration78-implementation/contrib1-isolation')
def manifest(base):
 return {str(p.relative_to(base)):hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(base.rglob('*')) if p.is_file() and '__pycache__' not in p.parts and p.suffix!='.pyc'}
src=root/'backtrader'; before=manifest(src); dst=out/'new'/'backtrader'
shutil.copytree(src,dst,ignore=shutil.ignore_patterns('__pycache__','*.pyc'))
after=manifest(src); snap=manifest(dst)
if before!=after or after!=snap: raise RuntimeError('Concurrent source changed; discard snapshot')
targets={'rdp':'kwan_rdp_indicator.py','ccc':'kwan_ccc_indicator.py','brain':'brain_trend2_indicator.py','lsma':'lsma_angle_indicator.py','brake_exp':'shared_strategy_indicators.py','brakeparb':'brake_parb_indicator.py'}
old={}
for case,name in targets.items():
 dest=out/('old_'+case)/'backtrader'
 shutil.copytree(dst,dest,copy_function=os.link)
 path=dest/'indicators'/'contrib'/name
 path.unlink()
 path.write_bytes(subprocess.check_output(['git','show','0dbf0f86b:backtrader/indicators/contrib/'+name],cwd=root))
 curr=manifest(dest); diffs=[x for x in curr if curr[x]!=snap.get(x)]
 if diffs != ['indicators/contrib/'+name]: raise RuntimeError((case,diffs))
 old[case]={'file':diffs[0],'old_sha256':curr[diffs[0]],'new_sha256':snap[diffs[0]]}
(out/'manifest.json').write_text(json.dumps({'candidate':subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip(),'snapshot':snap,'old':old},ensure_ascii=False,indent=2))
print(json.dumps(old,indent=2))
