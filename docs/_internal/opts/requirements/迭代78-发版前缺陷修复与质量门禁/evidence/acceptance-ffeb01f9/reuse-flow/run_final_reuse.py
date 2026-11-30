"""Build only BT from a frozen commit; reuse SHA-verified dependency wheels.

All installs are offline and isolated. No account network and no publishing.
This is a local verification runner; it does not establish public availability.
"""
import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import venv

parser=argparse.ArgumentParser(description=__doc__)
parser.add_argument('bt_sha', help='full 40-character frozen BT commit SHA')
parser.add_argument('output', type=Path, help='new empty output path; must not exist')
args=parser.parse_args()
if not re.fullmatch(r'[0-9a-f]{40}',args.bt_sha): parser.error('bt_sha must be a full lowercase commit SHA')
repo=Path('/Users/yunjinqi/Documents/new_projects/backtrader')
prior=Path('/tmp/iteration78-implementation/final-8e4fe0bf')
old_v2=Path('/tmp/iteration78-implementation/final-8e4fe0bf-v2')
execution_dir=Path('/tmp/iteration78-implementation/execution-v2-candidate')
out=args.output.resolve()
out.mkdir(parents=True,exist_ok=False)
for name in ('logs','sources','wheels','wheelhouse','v2'):(out/name).mkdir()
env={k:v for k,v in os.environ.items() if not k.startswith('PIP_') and k not in ('PYTHONPATH','PYTHONHOME','PYTHONOPTIMIZE','VIRTUAL_ENV','BT_I78_EXPECT_SOURCE_ROOT')}
env.update(PIP_CONFIG_FILE=os.devnull,PIP_NO_INDEX='1',PIP_DISABLE_PIP_VERSION_CHECK='1',PYTHONNOUSERSITE='1')

def digest(path):
    h=hashlib.sha256()
    with path.open('rb') as f:
        for data in iter(lambda:f.read(1024*1024),b''):h.update(data)
    return h.hexdigest()

def run(name,command,*,cwd=out,extra=None):
    e=env.copy();e.update(extra or {})
    p=subprocess.run([str(x) for x in command],cwd=cwd,env=e,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
    (out/'logs'/(name+'.log')).write_text(p.stdout+f'\n[exit_code={p.returncode}]\n',encoding='utf-8')
    print(name,'exit',p.returncode,flush=True)
    if p.returncode:raise RuntimeError(f'{name} failed (exit {p.returncode}); see {out}/logs/{name}.log')
    return p.stdout

def unique(directory,pattern):
    files=list(directory.glob(pattern))
    if len(files)!=1:raise RuntimeError(f'{directory}/{pattern}: expected one file, found {len(files)}')
    return files[0]

def check_bytes(paths, expected, label):
    actual={f.name:digest(f) for f in paths}
    if actual!=expected:raise RuntimeError(f'{label} has missing, changed, or extra files')
    return actual

status={'status':'RUNNING','bt_sha':args.bt_sha,'reused_dependencies':True,'previous_verified_candidate':'8e4fe0bf2a225107e8ee4a61c3cb9a078cc506b5','scope':'local packages and synthetic tests; not publication, platform matrix, or account acceptance'}
try:
    previous=json.loads((prior/'artifact-manifest.json').read_text())
    expected_commits={'sdk':'cbc26db33bd8455687e5bbedbff4a286d6a03b04','base':'c350f9f7f0e09e78a0d3b1a1b88d119a4552529e','runtime':'300ac385f942ac3512a4ee9fb1645e4426843416','contracts':'cb147ee98c098352b40bcfa5fdce7ddf66102f57','ctp':'86d3fcdc4b132b52b8d167c0cee01fec025381d8','okx':'6670a600fa4cfcd8e9c49c3e0d955e581160280d','binance':'e34b22e21e3e37502f87240aa203c1685efacdd6'}
    commits=dict(line.split() for line in (prior/'commits.txt').read_text().splitlines())
    for name,sha in expected_commits.items():
        if commits.get(name)!=sha:raise RuntimeError(f'prior {name} commit mismatch')
    expected_manifest_sha='8169d771b75c34fab19e9ba004e64f36219d3929d1ed9735f92e60e11fc9c537'
    if digest(prior/'evidence-manifest.json')!=expected_manifest_sha:raise RuntimeError('prior evidence manifest changed')
    verified=json.loads((prior/'evidence-manifest.json').read_text())
    for path in ('artifact-manifest.json','commits.txt','provider-source-python-identity.json','provider-payload-hashes.json'):
        if digest(prior/path)!=verified[path]:raise RuntimeError(f'prior evidence changed: {path}')
    identities=json.loads((prior/'provider-source-python-identity.json').read_text())
    if set(identities)!={'bt_api_py','bt_api_base','bt_api_runtime','bt_api_run_contracts','bt_api_ctp','bt_api_okx','bt_api_binance'} or any(x['missing'] or x['mismatch'] for x in identities.values()):raise RuntimeError('prior source-to-wheel evidence incomplete')
    check_bytes(sorted((prior/'wheelhouse').glob('*.whl')),previous['staged_wheelhouse_hashes'],'prior wheelhouse')
    expected_dependencies={name:sha for name,sha in previous['built_artifact_hashes'].items() if name.endswith('.whl') and not name.startswith('back_trader_python-')}
    if len(expected_dependencies)!=7:raise RuntimeError('expected seven fixed dependency wheels')
    check_bytes([prior/'wheels'/name for name in expected_dependencies],expected_dependencies,'reused dependency wheels')
    exevidence=json.loads((execution_dir/'build-evidence.json').read_text());execution=execution_dir/'wheels'/exevidence['wheel']
    if exevidence['source_commit']!='acf4911aeaa79e093d74a01514eec44575adc410' or digest(execution)!='86e524681c177a0407ba27954b31070f195cc86e653ae1189433db5361d93c8e' or digest(execution)!=exevidence['sha256']:raise RuntimeError('Execution source/wheel mismatch')
    pytest_dir=execution_dir/'pytest-wheels';pytest_manifest=json.loads((execution_dir/'pytest-wheel-evidence.json').read_text())
    check_bytes(sorted(pytest_dir.glob('*.whl')),pytest_manifest,'pytest dependency wheels')
    for item in sorted((prior/'wheelhouse').glob('*.whl')):
        if not item.name.startswith('back_trader_python-'):shutil.copyfile(item,out/'wheelhouse'/item.name)
    for name in expected_dependencies:shutil.copyfile(prior/'wheels'/name,out/'wheels'/name)
    shutil.copyfile(execution,out/'wheels'/execution.name)
    run('source-sha',['git','-C',repo,'rev-parse','--verify',args.bt_sha+'^{commit}'])
    bt_source=out/'sources/backtrader';bt_source.mkdir()
    tarfile=out/'bt-source.tar'
    with tarfile.open('wb') as f:
        process=subprocess.run(['git','-C',str(repo),'archive','--format=tar',args.bt_sha],stdout=f,stderr=subprocess.PIPE,env=env)
    if process.returncode:raise RuntimeError('git archive failed')
    run('source-extract',['tar','-xf',tarfile,'-C',bt_source])
    run('bt-build',[sys.executable,'-m','build','--no-isolation','--outdir',out/'wheels',bt_source])
    bt_wheel=unique(out/'wheels','back_trader_python-*.whl');bt_sdist=unique(out/'wheels','back_trader_python-*.tar.gz')
    shutil.copyfile(bt_wheel,out/'wheelhouse'/bt_wheel.name)
    candidate_hashes={p.name:digest(p) for p in sorted((out/'wheels').iterdir()) if p.is_file()}
    staged_hashes={p.name:digest(p) for p in sorted((out/'wheelhouse').glob('*.whl'))}
    status.update(bt_archive_sha256=digest(tarfile),source_commits={'backtrader':args.bt_sha,**expected_commits,'execution':exevidence['source_commit']},candidate_artifacts_sha256=candidate_hashes,staged_wheelhouse_sha256=staged_hashes,pytest_wheels_sha256=pytest_manifest,prior_evidence_manifest_sha256=expected_manifest_sha,execution_build_evidence_sha256=digest(execution_dir/'build-evidence.json'))
    (out/'build-inputs.json').write_text(json.dumps(status,indent=2)+'\n')
    version=run('bt-version',[sys.executable,'-c','import runpy,sys;print(runpy.run_path(sys.argv[1])["__version__"])',bt_source/'backtrader/version.py']).strip()
    def wheel(name):return unique(out/'wheels',name+'-*.whl')
    run('consumer',[sys.executable,bt_source/'scripts/ci/verify_release_combination.py','--source-root',bt_source,'--wheelhouse',out/'wheelhouse','--bt-wheel',bt_wheel,'--bt-sdist',bt_sdist,'--sdk-wheel',wheel('bt_api_py'),'--base-wheel',wheel('bt_api_base'),'--runtime-wheel',wheel('bt_api_runtime'),'--contracts-wheel',wheel('bt_api_run_contracts'),'--ctp-wheel',wheel('bt_api_ctp'),'--output-dir',out/'consumer','--version',version])
    live=out/'consumer/live/bin/python';target=out/'provider-target'
    run('provider-install',[live,'-I','-m','pip','install','--no-index','--no-cache-dir','--no-deps','--target',target,wheel('bt_api_okx'),wheel('bt_api_binance')])
    run('provider-pip-check',[live,'-m','pip','check'],extra={'PYTHONPATH':str(target)})
    run('provider-candidate',[live,bt_source/'scripts/ci/verify_release_providers.py','--mode','candidate'],extra={'PYTHONPATH':str(target)})
    spec=importlib.util.spec_from_file_location('wheel_verify',bt_source/'scripts/ci/verify_release_combination.py');m=importlib.util.module_from_spec(spec);spec.loader.exec_module(m)
    provider_payload={w.name:m.verify_installed_payload(w,target) for w in (wheel('bt_api_okx'),wheel('bt_api_binance'))}
    (out/'provider-payload-hashes.json').write_text(json.dumps(provider_payload,indent=2)+'\n')
    test=out/'v2/test_recovery_v2_integration.py'
    with test.open('wb') as f:
        result=subprocess.run(['git','-C',str(repo),'show',args.bt_sha+':tests/iteration78/test_recovery_v2_integration.py'],stdout=f,stderr=subprocess.PIPE,env=env)
    if result.returncode or digest(test)!='9d66687b3bc38658fb35db715892327578af376052ff146b4cf2223b172665e1':raise RuntimeError('V2 regression file changed or is missing')
    venv.EnvBuilder(with_pip=True,system_site_packages=False).create(out/'v2/venv')
    expected_v2_manifest_sha='661ddb8daa071779d670fa770ca21b3901d236c53921dd04f2aff392e029bbd2'
    if digest(old_v2/'evidence-manifest.json')!=expected_v2_manifest_sha:raise RuntimeError('prior V2 evidence manifest changed')
    v2_manifest=json.loads((old_v2/'evidence-manifest.json').read_text())
    template_path=old_v2/'run_v2_installed.py'
    if digest(template_path)!=v2_manifest.get('run_v2_installed.py'):raise RuntimeError('prior V2 runner template changed')
    status['prior_v2_evidence_manifest_sha256']=expected_v2_manifest_sha
    status['prior_v2_runner_template_sha256']=v2_manifest['run_v2_installed.py']
    template=template_path.read_text()
    for old,new in ((str(old_v2),str(out/'v2')),(str(prior),str(out)),('8e4fe0bf2a225107e8ee4a61c3cb9a078cc506b5',args.bt_sha),(str(execution),str(out/'wheels'/execution.name))):
        if old not in template:raise RuntimeError('V2 runner template changed')
        template=template.replace(old,new)
    runner=out/'v2/run_v2_installed.py';runner.write_text(template)
    run('v2-installed',[sys.executable,runner])
    v2=json.loads((out/'v2/result.json').read_text())
    if v2.get('status')!='PASS_LOCAL_V2_INSTALLED':raise RuntimeError('V2 installed result not successful')
    check_bytes(sorted((out/'wheels').glob('*.whl')),{name:sha for name,sha in candidate_hashes.items() if name.endswith('.whl')},'candidate wheels after tests')
    check_bytes(sorted((out/'wheelhouse').glob('*.whl')),staged_hashes,'staged wheelhouse after tests')
    if digest(bt_sdist)!=candidate_hashes[bt_sdist.name]:raise RuntimeError('BT sdist changed during validation')
    status['status']='PASS_LOCAL_REUSED_DEPENDENCIES_ONLY'
except Exception as exc:
    status['status']='FAIL';status['error']=str(exc);raise
finally:
    (out/'result.json').write_text(json.dumps(status,indent=2)+'\n')
    include=[out/'build-inputs.json',out/'result.json',out/'provider-payload-hashes.json']+list((out/'logs').glob('*.log'))
    for sub in ('consumer','v2'):
        include+=list((out/sub).glob('*.json'))+list((out/sub).glob('*.log'))
    hashes={p.relative_to(out).as_posix():digest(p) for p in sorted(include) if p.is_file()}
    manifest=out/'evidence-manifest.json';manifest.write_text(json.dumps(hashes,indent=2)+'\n')
    print('result',status['status'],'evidence_manifest',manifest,'sha256',digest(manifest),flush=True)
