import hashlib,json,os,subprocess,sys
from pathlib import Path
p=Path('/tmp/iteration78-implementation/clean-ci-next');src=p/'checkout';stage=p/'gateway-candidates';py=p/'gateway-venv/bin/python';wh=p/'wheelhouse';gw=stage/'wheels';pub=stage/'public-wheels'
def sha(path):return hashlib.sha256(path.read_bytes()).hexdigest()
prep=json.loads((p/'prepared-manifest.json').read_text());assert sha(p/'prepared-manifest.json')=='de5b472c5c98070d0bd42d61046229a8f4d434ec4ed3d511e19d69e2dee201a5';assert {x.name:sha(x) for x in wh.glob('*.whl')}==prep['wheelhouse_sha256']
build=json.loads((stage/'build-evidence.json').read_text());gateway=gw/build['bt_api_gateway']['wheel'];transport=gw/build['bt_api_transport_zmq']['wheel'];assert sha(gateway)==build['bt_api_gateway']['sha256']=='b819472724328f13364328ef37d56fb6d8af8cc93009af451e850650cb50424d';assert sha(transport)==build['bt_api_transport_zmq']['sha256']=='5bccc77566a486a27defe972575afdfad83b4b0e4212ebdcdb3bf4e0dfa15fd9'
for x in pub.glob('*.whl'):assert sha(x)==build[x.name]['sha256']
env={k:v for k,v in os.environ.items() if not k.startswith('PIP_') and k not in ('PYTHONPATH','PYTHONHOME','PYTHONOPTIMIZE','VIRTUAL_ENV','PYTEST_ADDOPTS','PYTEST_DISABLE_PLUGIN_AUTOLOAD','PYTEST_PLUGINS','PYTEST_TIMEOUT','BT_TEST_TIMEOUT')};env.update(PIP_CONFIG_FILE=os.devnull,PIP_NO_INDEX='1',PIP_DISABLE_PIP_VERSION_CHECK='1',PYTHONNOUSERSITE='1',PYTHON_DOTENV_DISABLED='1',BT_SKIP_PYTEST_TMP_CLEANUP='1')
result={'candidate':'b10c6e514eb124aeb76d80572bdfcab40d3a810b','status':'RUNNING','dependency_origin':'LOCAL_SOURCE_EQUIVALENT, not public installation','gateway_commit':'ac00567b5de62c27fa07f39f91d5f36ebff4bcc6','transport_commit':'eb953cffc1081099f30ad00c8743ac3a6c1153a0','gateway_wheel_sha256':sha(gateway),'transport_wheel_sha256':sha(transport),'steps':{}}
def run(name,cmd,timeout=900):
 a=subprocess.run([str(x) for x in cmd],cwd=src,env=env,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,timeout=timeout);(stage/'logs'/(name+'.log')).write_text(a.stdout+'\n[exit_code='+str(a.returncode)+']\n');result['steps'][name]=a.returncode;print(name,'exit',a.returncode,flush=True);return a.returncode
try:
 if run('build-tools',[py,'-I','-m','pip','install','--no-index','--no-cache-dir','--only-binary=:all:','--find-links',wh,'setuptools','wheel']):raise RuntimeError('build tools')
 sdk=[wh/name for name in prep['sdk_wheels_sha256']]
 if run('install',[py,'-I','-m','pip','install','--no-index','--no-cache-dir','--no-build-isolation','--find-links',wh,'--find-links',pub,'-e',str(src)+'[dev]',*sdk,gateway,transport,'spdlog==2.0.6']):raise RuntimeError('install')
 if run('pip-check',[py,'-I','-m','pip','check']):raise RuntimeError('pip check')
 run('freeze',[py,'-I','-m','pip','freeze'])
 probe='''import importlib,importlib.metadata,json,sys\nfrom pathlib import Path\nroot=Path(sys.prefix).resolve();r={}\nfor n in ("bt_api_py","bt_api_base","bt_api_runtime","bt_api_run_contracts","bt_api_execution","bt_api_ctp","bt_api_okx","bt_api_binance","bt_api_gateway","bt_api_transport_zmq","spdlog","zmq","nacl"):\n m=importlib.import_module(n);path=Path(m.__file__).resolve();assert path.is_relative_to(root),(n,path);r[n]=str(path)\nprint(json.dumps(r,indent=2))'''
 if run('import-provenance',[py,'-I','-c',probe]):raise RuntimeError('imports')
 # Install an opt-in local-only network guard into this disposable venv. This
 # propagates into multiprocessing-spawn children without a PYTHONPATH hook.
 site=p/f'gateway-venv/lib/python{sys.version_info.major}.{sys.version_info.minor}/site-packages';guard=site/'sitecustomize.py'
 guard.write_text('''import socket\n_BaseSocket = socket.socket\nclass LocalOnlySocket(_BaseSocket):\n def connect(self, address):\n  if isinstance(address,tuple) and address[0] not in ("127.0.0.1","::1"): raise OSError("non-loopback blocked")\n  return super().connect(address)\n def connect_ex(self, address):\n  if isinstance(address,tuple) and address[0] not in ("127.0.0.1","::1"): return 101\n  return super().connect_ex(address)\nsocket.socket=LocalOnlySocket\nimport zmq\nfor _name in ("connect","bind"):\n _old=getattr(zmq.Socket,_name)\n def _wrapper(self, address, *args, _old=_old, **kwargs):\n  endpoint=address.decode("ascii") if isinstance(address,bytes) else address\n  if not (endpoint.startswith("tcp://127.0.0.1:") or endpoint.startswith("inproc://") or endpoint.startswith("ipc:///tmp/") or endpoint.startswith("ipc:///private/tmp/")): raise OSError("non-loopback ZMQ endpoint blocked")\n  return _old(self,address,*args,**kwargs)\n setattr(zmq.Socket,_name,_wrapper)\n''')
 result['network_guard_sha256']=sha(guard)
 selected=['tests/unit/live_state/test_gateway_execution_checkpoint_client.py','tests/unit/live_state/test_gateway_pending_client.py','tests/unit/stores/test_gateway_instrument_status_observation.py']
 cmd=[py,'-I','-m','pytest',*selected,'-q','-rs','-o','addopts=','--timeout=300','--basetemp',stage/'pytest-temp']
 if run('gateway-71',cmd):raise RuntimeError('gateway tests failed')
 result['status']='PASS_LOCAL_SYNTHETIC_ONLY'
except Exception as e:
 result['status']='FAIL';result['error']=str(e);raise
finally:
 (stage/'result.json').write_text(json.dumps(result,indent=2)+'\n');files=[stage/'result.json',stage/'build-evidence.json',Path(__file__)]+list((stage/'logs').glob('*.log'));manifest={str(f):sha(f) for f in files if f.is_file()};mf=stage/'evidence-manifest.json';mf.write_text(json.dumps(manifest,indent=2)+'\n');print('result',result['status'],'evidence',sha(mf),flush=True)
