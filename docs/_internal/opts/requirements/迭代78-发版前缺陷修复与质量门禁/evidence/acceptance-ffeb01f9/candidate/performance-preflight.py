import datetime,importlib.metadata,json,os,platform,subprocess,sys
from pathlib import Path
raw=subprocess.check_output(['ps','-Ao','pid=,ppid=,stat=,command='],text=True)
loads=[]
for line in raw.splitlines():
 parts=line.strip().split(None,3)
 if len(parts)<4:continue
 pid,ppid,stat,cmd=parts;words=cmd.split()
 if not words:continue
 exe=Path(words[0]).name
 if (exe.startswith('python') and len(words)>2 and words[1]=='-m' and (words[2] in ('pytest','build') or (words[2]=='pip' and len(words)>3 and words[3] in ('wheel','install')))) or exe in ('pytest','py.test'):
  if int(pid)!=os.getpid():loads.append({'pid':int(pid),'ppid':int(ppid),'state':stat,'kind':words[2] if len(words)>2 and words[1]=='-m' else exe})
vers={}
for name in ['pytest','pytest-xdist','pytest-asyncio','pytest-mock']:
 try:vers[name]=importlib.metadata.version(name)
 except importlib.metadata.PackageNotFoundError:vers[name]='NOT_INSTALLED'
result={'utc':datetime.datetime.now(datetime.timezone.utc).isoformat(),'head':subprocess.check_output(['git','rev-parse','HEAD'],text=True).strip(),'python':sys.version,'python_executable':sys.executable,'platform':platform.platform(),'machine':platform.machine(),'cpu_count':os.cpu_count(),'pytest_plugins':vers,'other_pytest_or_build_processes':loads,'note':'ps snapshot is a point-in-time process-name inspection, not a load benchmark; excludes legacy hosts with other command signatures'}
Path('/tmp/iteration78-implementation/candidate-ffeb01f9/performance-preflight.json').write_text(json.dumps(result,indent=2)+'\n');print('candidate',result['head'],'other pytest/build process count',len(loads));print(loads)
