"""Run only from explicit locally built candidates and offline dependency wheels."""
import base64
import hashlib
import importlib.metadata as im
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import zipfile

base = Path('/tmp/iteration78-implementation/final-8e4fe0bf')
out = Path('/tmp/iteration78-implementation/final-8e4fe0bf-v2')
execution = Path('/tmp/iteration78-implementation/execution-v2-candidate/wheels/bt_api_execution-0.2.0-py3-none-any.whl')
pytest_wheelhouse = Path('/tmp/iteration78-implementation/execution-v2-candidate/pytest-wheels')
python = out/'venv/bin/python'
site = out/f'venv/lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages'
patterns = ('back_trader_python-*.whl','bt_api_py-*.whl','bt_api_base-*.whl','bt_api_run_contracts-*.whl','bt_api_runtime-*.whl')
wheels = []
for pattern in patterns:
    found=list((base/'wheels').glob(pattern)); assert len(found)==1,pattern
    wheels.append(found[0])
wheels.append(execution)
assert hashlib.sha256(execution.read_bytes()).hexdigest() == '86e524681c177a0407ba27954b31070f195cc86e653ae1189433db5361d93c8e'
test=out/'test_recovery_v2_integration.py';assert hashlib.sha256(test.read_bytes()).hexdigest()=='9d66687b3bc38658fb35db715892327578af376052ff146b4cf2223b172665e1'
env={k:v for k,v in os.environ.items() if not k.startswith('PIP_') and k not in ('PYTHONPATH','PYTHONHOME','PYTHONOPTIMIZE','VIRTUAL_ENV','BT_I78_EXPECT_SOURCE_ROOT')}
env.update(PIP_CONFIG_FILE=os.devnull,PIP_NO_INDEX='1',PIP_DISABLE_PIP_VERSION_CHECK='1',PYTHONNOUSERSITE='1',PYTEST_DISABLE_PLUGIN_AUTOLOAD='1',BT_I78_EXPECT_SOURCE_ROOT=str(site))
def run(name,cmd,extra=None):
    vars=env.copy();vars.update(extra or {})
    p=subprocess.run(cmd,cwd=out,env=vars,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
    (out/(name+'.log')).write_text(p.stdout+f'\n[exit_code={p.returncode}]\n',encoding='utf-8')
    print(name,'exit',p.returncode,flush=True)
    if p.returncode: raise RuntimeError(f'{name} failed: {out/name}.log')
    return p.stdout

status={'status':'RUNNING','bt_sha':'8e4fe0bf2a225107e8ee4a61c3cb9a078cc506b5','execution_sha':'acf4911aeaa79e093d74a01514eec44575adc410','wheels':{str(p):hashlib.sha256(p.read_bytes()).hexdigest() for p in wheels},'test_sha':hashlib.sha256(test.read_bytes()).hexdigest()}
try:
 run('install',[str(python),'-I','-m','pip','install','--no-index','--no-cache-dir','--only-binary=:all:','--find-links',str(base/'wheelhouse'),'--find-links',str(pytest_wheelhouse),*[str(w) for w in wheels],'pytest==8.4.2'])
 run('pip-check',[str(python),'-I','-m','pip','check'])
 run('freeze',[str(python),'-I','-m','pip','freeze'])
 module_check=r'''import importlib,importlib.metadata,json,sys
from pathlib import Path
site=Path(sys.argv[1]).resolve(); rows={}
for n,d in (("backtrader","back-trader-python"),("bt_api_py","bt-api-py"),("bt_api_base","bt-api-base"),("bt_api_execution","bt-api-execution"),("bt_api_runtime","bt-api-runtime"),("bt_api_run_contracts","bt-api-run-contracts")):
 m=importlib.import_module(n); p=Path(m.__file__).resolve(); assert p.is_relative_to(site), (n,str(p)); rows[n]={"path":str(p),"version":importlib.metadata.version(d)}
print(json.dumps(rows,indent=2))'''
 provenance=run('import-provenance',[str(python),'-I','-c',module_check,str(site)])
 status['module_provenance']=json.loads(provenance)
 # Compare every installed wheel payload to the supplied artifact.
 spec=importlib.util.spec_from_file_location('wheel_verify',base/'sources/backtrader/scripts/ci/verify_release_combination.py');m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
 payload={w.name:m.verify_installed_payload(w,site) for w in wheels}
 (out/'installed-payload-hashes.json').write_text(json.dumps(payload,indent=2)+'\n',encoding='utf-8')
 # Verify installed RECORD rows from the new venv, including the installer's rewritten metadata.
 record_check=r'''import base64,hashlib,importlib.metadata,json,sys
from pathlib import Path
site=Path(sys.argv[1]).resolve(); results={}
for n in ("back-trader-python","bt-api-py","bt-api-base","bt-api-execution","bt-api-runtime","bt-api-run-contracts"):
 d=importlib.metadata.distribution(n);total=0;empty=0
 for f in d.files:
  p=Path(d.locate_file(f)).resolve();assert p.is_relative_to(site.parent.parent.parent)
  if f.hash is None:empty+=1;continue
  assert f.hash.mode=="sha256" and p.is_file(),(n,str(f))
  content=p.read_bytes();value=base64.urlsafe_b64encode(hashlib.sha256(content).digest()).decode().rstrip("=")
  assert value==f.hash.value and len(content)==f.size,(n,str(f));total+=1
 results[n]={"hashed_records":total,"unhashed_records":empty}
print(json.dumps(results,indent=2))'''
 records=run('installed-record-check',[str(python),'-I','-c',record_check,str(site)])
 status['installed_record_counts']=json.loads(records)
 run('pytest',[str(python),'-I','-m','pytest','-q','-s','--basetemp',str(out/'pytest-temp'),str(test)])
 exercise_dir=out/'exercise';exercise_dir.mkdir()
 raw=run('exercise',[str(python),'-I',str(test),'--exercise'],{'I78_V2_DIR':str(exercise_dir)})
 assert 'V2_RESTART_REPLAY_PASS' in raw
 imports={}
 for line in raw.splitlines():
  for marker in ('BT_IMPORT ','SDK_IMPORT ','EXECUTION_IMPORT '):
   if line.startswith(marker):
    p=Path(line[len(marker):]).resolve();assert p.is_relative_to(site.resolve()),(marker,p);imports[marker.strip()]=str(p)
 assert len(imports)==3
 status['child_imports']=imports
 status['status']='PASS_LOCAL_V2_INSTALLED'
except Exception as exc:
 status['status']='FAIL';status['error']=str(exc);raise
finally:
 (out/'result.json').write_text(json.dumps(status,indent=2)+'\n',encoding='utf-8')
