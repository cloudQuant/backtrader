import json,os,subprocess,sys
from pathlib import Path
p=Path('/tmp/iteration78-implementation/dev-only-ffeb');src=p/'source';py=p/'minimal/bin/python';wh=Path('/tmp/iteration78-implementation/final-ffeb01f9/wheelhouse');pt=Path('/tmp/iteration78-implementation/execution-v2-candidate/pytest-wheels');wheel=next(Path('/tmp/iteration78-implementation/final-ffeb01f9/wheels').glob('back_trader_python-*.whl'))
env={k:v for k,v in os.environ.items() if not k.startswith('PIP_') and k not in ('PYTHONPATH','PYTHONHOME','PYTHONOPTIMIZE','VIRTUAL_ENV','PYTEST_ADDOPTS')};env.update(PIP_CONFIG_FILE=os.devnull,PIP_NO_INDEX='1',PIP_DISABLE_PIP_VERSION_CHECK='1',PYTHONNOUSERSITE='1',PYTHON_DOTENV_DISABLED='1',BT_SKIP_PYTEST_TMP_CLEANUP='1')
def run(name,cmd):
 a=subprocess.run([str(x) for x in cmd],cwd=src,env=env,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT);(p/(name+'.log')).write_text(a.stdout+'\n[exit_code='+str(a.returncode)+']\n');print(name,a.returncode,flush=True);return a.returncode
status={};status['install']=run('minimal-install',[py,'-I','-m','pip','install','--no-index','--no-cache-dir','--only-binary=:all:','--find-links',wh,'--find-links',pt,wheel,'pytest==8.4.2'])
if status['install']:raise SystemExit(status['install'])
status['freeze']=run('minimal-freeze',[py,'-I','-m','pip','freeze']);status['pip_check']=run('minimal-pip-check',[py,'-I','-m','pip','check'])
code='import importlib.util,json;print(json.dumps({n:importlib.util.find_spec(n) is not None for n in ["bt_api_py","bt_api_base","bt_api_runtime","bt_api_execution","bt_api_run_contracts"]}))'
status['availability']=run('minimal-availability',[py,'-I','-c',code]);status['collection']=run('minimal-collect',[py,'-I',p/'collect_guard.py','tests/iteration78/test_recovery_v2_integration.py','--collect-only','-q','-o','addopts=']);(p/'minimal-result.json').write_text(json.dumps(status,indent=2)+'\n')
