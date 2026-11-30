import hashlib,json,shutil,subprocess
from pathlib import Path
root=Path('/Users/yunjinqi/Documents/new_projects/backtrader'); out=Path('/tmp/iteration78-implementation/rmacd-isolation');source=root/'backtrader'
def manifest(p):return {str(f.relative_to(p)):hashlib.sha256(f.read_bytes()).hexdigest() for f in sorted(p.rglob('*')) if f.is_file() and '__pycache__' not in f.parts and f.suffix!='.pyc'}
before=manifest(source);new=out/'new';shutil.copytree(source,new/'backtrader',ignore=shutil.ignore_patterns('__pycache__','*.pyc'));after=manifest(source);copy=manifest(new/'backtrader')
if before!=after or copy!=after:raise SystemExit('source changed during snapshot')
old=out/'old';shutil.copytree(new,old);path='indicators/contrib/trvi_indicator.py'; (old/'backtrader'/path).write_bytes(subprocess.check_output(['git','show','0dbf0f86b:backtrader/'+path],cwd=root));oldmanifest=manifest(old/'backtrader');diffs=[k for k in copy if copy[k]!=oldmanifest[k]]
assert diffs==[path],diffs
info={'reference_commit':'0dbf0f86b','workspace_head':subprocess.check_output(['git','rev-parse','HEAD'],cwd=root,text=True).strip(),'snapshot':copy,'old_target_sha256':oldmanifest[path],'new_target_sha256':copy[path]}
(out/'manifest.json').write_text(json.dumps(info,indent=2));print('snapshot fixed; sole modified file:',path,'new',copy[path],'old',oldmanifest[path])
