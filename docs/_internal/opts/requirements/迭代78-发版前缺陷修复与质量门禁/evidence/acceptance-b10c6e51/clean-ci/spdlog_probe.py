import os,subprocess
from pathlib import Path
p=Path('/tmp/iteration78-implementation/clean-ci-next');py=p/'venv/bin/python';env={k:v for k,v in os.environ.items() if not k.startswith('PIP_') and k not in ('PYTHONPATH','PYTHONHOME','VIRTUAL_ENV')};env.update(PIP_CONFIG_FILE=os.devnull,PIP_NO_INDEX='1',PIP_DISABLE_PIP_VERSION_CHECK='1',PYTHONNOUSERSITE='1')
for name,cmd in [('install',[str(py),'-I','-m','pip','install','--no-cache-dir','--no-index','--only-binary=:all:','--find-links',str(p/'wheelhouse'),'spdlog==2.0.6']),('import',[str(py),'-I','-c','import spdlog,importlib.metadata;print("version",importlib.metadata.version("spdlog"));print("module",spdlog.__file__)'])]:
 r=subprocess.run(cmd,cwd=p,env=env,text=True,stdout=subprocess.PIPE,stderr=subprocess.STDOUT);(p/'logs'/('spdlog-'+name+'.log')).write_text(r.stdout+'\n[exit_code='+str(r.returncode)+']\n');print(name,'exit',r.returncode);assert not r.returncode
