import datetime,hashlib,json,subprocess,sys
from pathlib import Path
out=Path('/tmp/iteration78-implementation/candidate-8e4fe0bf'); version=sys.argv[1]
raw=subprocess.check_output(['git','ls-files','-z','--','backtrader','tests','conftest.py','pytest.ini','pyproject.toml'])
names=[s.decode() for s in raw.split(b'\0') if s]; files={}; excluded=[]
for name in names:
 f=Path(name)
 # Track product source, test code, public tracked test fixtures and config.
 # Never open private-style config or credentials, even if accidentally tracked.
 if name.startswith('backtrader/') and f.suffix!='.py': continue
 lower=f.name.lower()
 if lower in {'config.yaml','config.yml','.env'} or lower.endswith(('.pem','.key','.p12','.pfx')):
  excluded.append(name);continue
 if f.is_symlink(): excluded.append(name);continue
 if not f.is_file(): excluded.append(name);continue
 files[name]=hashlib.sha256(f.read_bytes()).hexdigest()
result={'utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'git_head':subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),'git_status':subprocess.check_output(['git','status','--short'],text=True).splitlines(),'files':files,'excluded_sensitive_or_nonregular_count':len(excluded),'excluded_sensitive_or_nonregular':excluded}
(out/f'integration-local-{version}-hashes.json').write_text(json.dumps(result,ensure_ascii=False,indent=2)+'\n')
print(version,'HEAD',result['git_head'],'tracked files',len(files),'excluded',len(excluded))
