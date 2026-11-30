from pathlib import Path
import hashlib,json,xml.etree.ElementTree as ET
p=Path('/tmp/iteration78-implementation/clean-ci-next');src=p/'checkout';baseline=Path('/tmp/iteration78-implementation/candidate-ffeb01f9/offline-final.xml');raw=(p/'logs/offline-collect.log').read_text();nodes={line.strip() for line in raw.splitlines() if line.startswith('tests/') and '::' in line};old=set();unresolved=[];skipped=set()
for t in ET.parse(baseline).iter('testcase'):
 cls=t.get('classname','').split('.'); filename=None; rem=[]
 for i in range(len(cls),0,-1):
  candidate=Path(*cls[:i]).with_suffix('.py')
  if (src/candidate).is_file():filename=candidate.as_posix();rem=cls[i:];break
 if filename is None:unresolved.append({'classname':t.get('classname'),'name':t.get('name')});continue
 node='::'.join([filename,*rem,t.get('name')]);old.add(node)
 if t.find('skipped') is not None:skipped.add(node)
missing=sorted(old-nodes);new=sorted(nodes-old)
report={'baseline_sha256':hashlib.sha256(baseline.read_bytes()).hexdigest(),'baseline_cases':len(old),'baseline_skipped':len(skipped),'baseline_unresolved':unresolved,'new_collected_nodeids':len(nodes),'missing_from_new':missing,'new_nodes':new,'collection_skip_reasons':[x for x in raw.splitlines() if x.startswith('SKIPPED') or x.startswith('XFAIL')],'scope':'collection comparison only; missing optional skips/fixtures require separate adjudication'}
(p/'selection-comparison.json').write_text(json.dumps(report,ensure_ascii=False,indent=2)+'\n');print('baseline',len(old),'unresolved',len(unresolved),'new',len(nodes),'missing',len(missing),'new_nodes',len(new));print('missing example',missing[:10]);print('collection skip reasons',report['collection_skip_reasons'][:20])
