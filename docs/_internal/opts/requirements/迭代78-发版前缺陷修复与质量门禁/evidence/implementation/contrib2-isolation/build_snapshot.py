import hashlib, json, shutil, subprocess
from pathlib import Path
root = Path('/Users/yunjinqi/Documents/new_projects/backtrader')
out = Path('/tmp/iteration78-implementation/contrib2-isolation')
source = root / 'backtrader'
def manifest(p):
    return {str(f.relative_to(p)): hashlib.sha256(f.read_bytes()).hexdigest()
            for f in sorted(p.rglob('*')) if f.is_file() and '__pycache__' not in f.parts and f.suffix != '.pyc'}
before = manifest(source)
base = out / 'new'
shutil.copytree(source, base / 'backtrader', ignore=shutil.ignore_patterns('__pycache__', '*.pyc'))
after = manifest(source)
copied = manifest(base / 'backtrader')
print('snapshot source changed during copy:', before != after, 'copy differs from after:', copied != after)
if before != after or copied != after:
    raise SystemExit('Code changed during snapshot; discard and repeat')
targets = {'xma':'xma_ichimoku.py','vinin':'vinin_i_trend_indicator.py','round':'ma_rounding_channel_indicator.py'}
for case,name in targets.items():
    target = out / ('old_' + case)
    shutil.copytree(base, target)
    old = subprocess.check_output(['git','show','0dbf0f86b:backtrader/indicators/contrib/'+name],cwd=root)
    (target / 'backtrader/indicators/contrib' / name).write_bytes(old)
    curr = manifest(target / 'backtrader')
    diffs = [x for x in curr if curr[x] != copied.get(x)]
    if diffs != ['indicators/contrib/'+name]: raise SystemExit(f'unexpected differences {case}: {diffs}')
    print(case, 'new', copied[diffs[0]], 'old', curr[diffs[0]])
(out/'manifest.json').write_text(json.dumps({'snapshot':copied,'baseline':'0dbf0f86b','targets':targets},indent=2))
