import os,subprocess
from pathlib import Path
p=Path('/tmp/iteration78-implementation/dev-only-ffeb');w=p/'public-wheels';w.mkdir()
env={k:v for k,v in os.environ.items() if not k.startswith('PIP_') and k not in ('PYTHONPATH','PYTHONHOME','PYTHONOPTIMIZE','VIRTUAL_ENV')};env.update(PIP_CONFIG_FILE=os.devnull,PIP_DISABLE_PIP_VERSION_CHECK='1',PYTHONNOUSERSITE='1')
cmd=['/Users/yunjinqi/opt/anaconda3/bin/python','-m','pip','download','--disable-pip-version-check','--index-url','https://pypi.org/simple','--only-binary=:all:','--no-build-isolation','--dest',str(w),str(p/'source')+'[dev]','setuptools','wheel']
r=subprocess.run(cmd,cwd=p,env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True);(p/'download-dev.log').write_text(r.stdout+'\n[exit_code='+str(r.returncode)+']\n');print('download exit',r.returncode,flush=True);raise SystemExit(r.returncode)
