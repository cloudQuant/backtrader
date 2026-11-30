"""Run N78-04 offline CI collection and representative tests on a detached clone."""
import hashlib,json,os,subprocess,sys
from pathlib import Path
p=Path('/tmp/iteration78-implementation/clean-ci-next');src=p/'checkout';py=p/'venv/bin/python';wh=p/'wheelhouse';candidate='b10c6e514eb124aeb76d80572bdfcab40d3a810b';manifest_path=p/'prepared-manifest.json'
def digest(path):
 h=hashlib.sha256()
 with path.open('rb') as f:
  for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
 return h.hexdigest()
assert digest(manifest_path)=='de5b472c5c98070d0bd42d61046229a8f4d434ec4ed3d511e19d69e2dee201a5'
prepared=json.loads(manifest_path.read_text());expected=prepared['wheelhouse_sha256'];found={f.name:digest(f) for f in wh.glob('*.whl')};assert found==expected
assert not (p/'bt_api_py').exists() and not (src/'D:/bt_api_py').exists()
env={k:v for k,v in os.environ.items() if not k.startswith('PIP_') and k not in ('PYTHONPATH','PYTHONHOME','PYTHONOPTIMIZE','VIRTUAL_ENV','PYTEST_ADDOPTS','PYTEST_DISABLE_PLUGIN_AUTOLOAD','PYTEST_PLUGINS','PYTEST_TIMEOUT','BT_TEST_TIMEOUT')};env.update(PIP_CONFIG_FILE=os.devnull,PIP_NO_INDEX='1',PIP_DISABLE_PIP_VERSION_CHECK='1',PYTHONNOUSERSITE='1',PYTHON_DOTENV_DISABLED='1',BT_SKIP_PYTEST_TMP_CLEANUP='1')
status={'status':'RUNNING','candidate':candidate,'source_checkout':str(src),'wheelhouse_manifest_sha256':digest(manifest_path),'dependency_origin':'LOCAL_SOURCE_EQUIVALENT, not remote URL/PyPI verification','commands':{},'steps':{}}
def run(name,cmd,*,extra=None,timeout=900):
 cmd=[str(x) for x in cmd];args=env.copy();args.update(extra or {});status['commands'][name]=cmd
 try:
  a=subprocess.run(cmd,cwd=src,env=args,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True,timeout=timeout)
  log=a.stdout+'\n[exit_code='+str(a.returncode)+']\n';ret=a.returncode
 except subprocess.TimeoutExpired as e:
  log=(e.stdout.decode(errors='replace') if isinstance(e.stdout,bytes) else (e.stdout or ''))+'\n[TIMEOUT]\n';ret=124
 (p/'logs'/(name+'.log')).write_text(log,encoding='utf-8');status['steps'][name]=ret;print(name,'exit',ret,flush=True);return ret
try:
 commit=run('verify-commit',['git','-C',src,'rev-parse','HEAD']);assert not commit
 assert (p/'logs/verify-commit.log').read_text().splitlines()[0]==candidate
 version_lines=(src/'requirements-ci-sdk.txt').read_text().splitlines()
 required=['bt_api_py==0.16.0.dev65','bt_api_base==0.16.0.dev64','bt_api_ctp==2.1.0.dev64','bt-api-runtime==0.4.0','bt-api-run-contracts==0.3.0','bt-api-execution==0.2.0','spdlog==2.0.6','bt_api_okx @ https://github.com/cloudQuant/bt_api_okx/archive/6670a600fa4cfcd8e9c49c3e0d955e581160280d.tar.gz','bt_api_binance @ https://github.com/cloudQuant/bt_api_binance/archive/e34b22e21e3e37502f87240aa203c1685efacdd6.tar.gz']
 assert all(line in version_lines for line in required),'candidate SDK pins changed'
 tools=[py,'-I','-m','pip','install','--no-index','--no-cache-dir','--only-binary=:all:','--find-links',wh,'setuptools','wheel']
 if run('build-tools',tools):raise RuntimeError('build tools installation failed')
 sdk_paths=[wh/name for name in prepared['sdk_wheels_sha256']]
 install=[py,'-I','-m','pip','install','--no-index','--no-cache-dir','--no-build-isolation','--find-links',wh,'-e',str(src)+'[dev]',*sdk_paths,'spdlog==2.0.6']
 if run('profile-install',install):raise RuntimeError('local equivalent profile installation failed')
 if run('pip-check',[py,'-I','-m','pip','check']):raise RuntimeError('pip check failed')
 run('freeze',[py,'-I','-m','pip','freeze'])
 code='''import importlib,importlib.metadata,json,sys\nfrom pathlib import Path\nroot=Path(sys.prefix).resolve(); result={}\nfor n in ("bt_api_py","bt_api_base","bt_api_runtime","bt_api_run_contracts","bt_api_execution","bt_api_ctp","bt_api_okx","bt_api_binance","spdlog"):\n m=importlib.import_module(n); p=Path(m.__file__).resolve(); assert p.is_relative_to(root),(n,p); result[n]={"path":str(p),"version":importlib.metadata.version(n)}\nprint(json.dumps(result,indent=2))'''
 if run('sdk-imports',[py,'-I','-c',code]):raise RuntimeError('SDK import provenance failed')
 guard=[py,'-I',p/'collect_guard.py'];common=['-q','-o','addopts=','--timeout=300']
 if run('plugin-autoload-collect',guard+['tests/iteration78/test_ci_dependency_profile.py','--collect-only']+common):raise RuntimeError('normal plugin startup/target collect failed')
 selection=['tests','-m','not performance and not trading and not live and not integration and not websocket and not simnow_serial','--ignore=tests/integration','--ignore=tests/unit/core/test_parameter_performance.py','--collect-only','-rs']+common
 if run('offline-collect',guard+selection,timeout=900):raise RuntimeError('offline collection failed')
 selected=['tests/iteration78/test_ci_dependency_profile.py','tests/iteration78/test_pytest_timeout_profile.py','tests/iteration78/test_gateway_regressions.py','tests/iteration78/test_state_repairs.py','tests/iteration78/test_store_integration.py','tests/iteration78/test_tools_regressions.py','tests/unit/test_stock_minute_daily_aggregation.py','tests/iteration78/test_recovery_v2_integration.py']
 if run('representative-tests',guard+selected+common+['--basetemp',p/'representative-temp'],timeout=900):raise RuntimeError('representative tests failed')
 status['status']='PASS_LOCAL_SOURCE_EQUIVALENT_ONLY'
except Exception as e:
 status['status']='FAIL';status['error']=str(e);raise
finally:
 (p/'ci-result.json').write_text(json.dumps(status,indent=2)+'\n')
 files=[p/'ci-result.json',manifest_path,p/'run_clean_ci.py',p/'collect_guard.py']+list((p/'logs').glob('*.log'))
 hashes={f.relative_to(p).as_posix():digest(f) for f in files if f.is_file()};ev=p/'ci-evidence-manifest.json';ev.write_text(json.dumps(hashes,indent=2)+'\n');print('result',status['status'],'evidence SHA',digest(ev),flush=True)
