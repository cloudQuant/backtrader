import os,subprocess
from pathlib import Path
p=Path('/tmp/iteration78-implementation/dev-only-ffeb');env={k:v for k,v in os.environ.items() if k not in ('PYTHONPATH','PYTHONHOME','PYTHONOPTIMIZE','VIRTUAL_ENV','PYTEST_ADDOPTS')};env.update(PYTHONNOUSERSITE='1',PYTHON_DOTENV_DISABLED='1',BT_SKIP_PYTEST_TMP_CLEANUP='1')
cmd=[str(p/'minimal/bin/python'),'-I',str(p/'collect_guard.py'),'tests/iteration78/test_gateway_regressions.py','tests/iteration78/test_state_repairs.py','tests/iteration78/test_store_integration.py','--collect-only','-q','-o','addopts=']
r=subprocess.run(cmd,cwd=p/'source',env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,text=True);(p/'minimal-examples.log').write_text(r.stdout+'\n[exit_code='+str(r.returncode)+']\n');print('collection exit',r.returncode)
