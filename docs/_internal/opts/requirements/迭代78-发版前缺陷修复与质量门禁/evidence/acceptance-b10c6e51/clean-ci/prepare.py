import hashlib,json,shutil,sys
from pathlib import Path
p=Path('/tmp/iteration78-implementation/clean-ci-next');old=Path('/tmp/iteration78-implementation/final-ffeb01f9'); dev=Path('/tmp/iteration78-implementation/dev-only-ffeb');
def sha(path):
 h=hashlib.sha256()
 with path.open('rb') as f:
  for chunk in iter(lambda:f.read(1024*1024),b''):h.update(chunk)
 return h.hexdigest()
assert sha(old/'evidence-manifest.json')=='c97d48fa57caf82087ea57b8b8b74db65ace0d2c9c3aae9028edfcb03b54f26e'
assert sha(dev/'evidence-manifest.json')=='cdd1a15137c2159a5c5fc43fda883830b17d02b9feafc6410f92ecb07e06350b'
old_ev=json.loads((old/'evidence-manifest.json').read_text());dev_ev=json.loads((dev/'evidence-manifest.json').read_text())
assert sha(old/'result.json')==old_ev['result.json'];assert sha(dev/'dev-result.json')==dev_ev['dev-result.json']
r=json.loads((old/'result.json').read_text());d=json.loads((dev/'dev-result.json').read_text())
def check(directory,expected):
 files={x.name:x for x in directory.glob('*.whl')};assert set(files)==set(expected),(len(files),len(expected),set(files)^set(expected))
 for name,expected_hash in expected.items():assert sha(files[name])==expected_hash,name
 return files
old_wh=check(old/'wheelhouse',r['staged_wheelhouse_sha256']);dev_wh=check(dev/'public-wheels',d['wheelhouse_sha256'])
expected={k:v for k,v in r['candidate_artifacts_sha256'].items() if k.endswith('.whl') and not k.startswith('back_trader_python-')};assert len(expected)==8
for name,h in expected.items(): assert sha(old/'wheels'/name)==h,name
wh=p/'wheelhouse';wh.mkdir();origins={}
def add(path,origin):
 target=wh/path.name
 if target.exists(): assert sha(target)==sha(path),path.name
 else:shutil.copyfile(path,target)
 origins.setdefault(path.name,[]).append(origin)
for name,path in old_wh.items():
 if not name.startswith(('back_trader_python-','bt_api_')):add(path,'ffeb_verified_public_wheelhouse')
for name,path in dev_wh.items():
 assert not name.startswith(('back_trader_python-','bt_api_'))
 add(path,'clean_dev_public_pypi')
for name in expected:add(old/'wheels'/name,'LOCAL_SOURCE_EQUIVALENT_ffeb_manifest')
for x in sorted((p/'deps/networkx').glob('*.whl')):add(x,'public_pypi_networkx')
for x in sorted((p/'deps/spdlog').glob('*.whl')):add(x,'local_build_from_pypi_verified_spdlog_sdist')
assert any(n.startswith('networkx-') for n in origins) and any(n.startswith('pyarrow-') for n in origins) and any(n.startswith('spdlog-2.0.6-') for n in origins)
manifest={'status':'PREPARED_NOT_INSTALLED','origin_warning':'SDK/provider wheels are locally built from committed source and not evidence of remote URL or PyPI availability.','sdk_wheels_sha256':expected,'wheelhouse_sha256':{f.name:sha(f) for f in sorted(wh.glob('*.whl'))},'origins':origins,'spdlog_sdist_sha256':'9791cf17f1fd23168c0a0803170b3cbf863d7e819adeeb25e224f242e3f9ecef','prior_ffeb_evidence_manifest_sha256':sha(old/'evidence-manifest.json'),'prior_dev_evidence_manifest_sha256':sha(dev/'evidence-manifest.json')}
(p/'prepared-manifest.json').write_text(json.dumps(manifest,indent=2)+'\n');print('wheel count',len(manifest['wheelhouse_sha256']),'sdk candidates',len(expected));print('prepared manifest SHA',sha(p/'prepared-manifest.json'))
