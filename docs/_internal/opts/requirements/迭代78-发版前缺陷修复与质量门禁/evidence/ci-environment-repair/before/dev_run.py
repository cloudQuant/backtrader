import hashlib,json,os,subprocess
from pathlib import Path
p=Path('/tmp/iteration78-implementation/dev-only-ffeb');src=p/'source';py=p/'dev/bin/python';wh=p/'public-wheels'
env={k:v for k,v in os.environ.items() if not k.startswith('PIP_') and k not in ('PYTHONPATH','PYTHONHOME','PYTHONOPTIMIZE','VIRTUAL_ENV','PYTEST_ADDOPTS','PYTEST_DISABLE_PLUGIN_AUTOLOAD')};env.update(PIP_CONFIG_FILE=os.devnull,PIP_NO_INDEX='1',PIP_DISABLE_PIP_VERSION_CHECK='1',PYTHONNOUSERSITE='1',PYTHON_DOTENV_DISABLED='1',BT_SKIP_PYTEST_TMP_CLEANUP='1')
status={'input_commit':'ffeb01f9d57ebd48652a64227fdbfe5f2e233d57','source_archive':str(src),'wheelhouse_sha256':{f.name:hashlib.sha256(f.read_bytes()).hexdigest() for f in sorted(wh.glob('*.whl'))}}
def run(name,cmd):
 a=subprocess.run([str(x) for x in cmd],cwd=src,env=env,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT);(p/(name+'.log')).write_text(a.stdout+'\n[exit_code='+str(a.returncode)+']\n');status[name]=a.returncode;print(name,a.returncode,flush=True);return a.returncode
try:
 if run('dev-build-tools',[py,'-I','-m','pip','install','--no-index','--no-cache-dir','--only-binary=:all:','--find-links',wh,'setuptools','wheel']):raise RuntimeError('offline build tools failed')
 if run('dev-install',[py,'-I','-m','pip','install','--no-index','--no-cache-dir','--no-build-isolation','--find-links',wh,'-e',str(src)+'[dev]']):raise RuntimeError('offline dev install failed')
 run('dev-freeze',[py,'-I','-m','pip','freeze']);run('dev-pip-check',[py,'-I','-m','pip','check'])
 code='import importlib.util,json;print(json.dumps({n:importlib.util.find_spec(n) is not None for n in ["bt_api_py","bt_api_base","bt_api_runtime","bt_api_execution","bt_api_run_contracts"]}))'
 run('dev-availability',[py,'-I','-c',code])
 target=['tests/iteration78/test_gateway_regressions.py','tests/iteration78/test_state_repairs.py','tests/iteration78/test_store_integration.py']
 guard=[py,'-I',p/'collect_guard.py']
 run('dev-plugin-normal',guard+target+['--collect-only','-q','-o','addopts='])
 run('dev-plugin-no-timeout',guard+['-p','no:timeout']+target+['--collect-only','-q','-o','addopts='])
 selector=['tests','-m','not performance and not trading and not live and not integration and not websocket and not simnow_serial','--ignore=tests/integration','--ignore=tests/unit/core/test_parameter_performance.py','--collect-only','-q','-o','addopts=']
 run('dev-offline-collect',guard+['-p','no:timeout']+selector)
finally:
 (p/'dev-result.json').write_text(json.dumps(status,indent=2)+'\n')
