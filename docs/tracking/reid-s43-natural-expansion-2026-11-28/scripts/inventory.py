from pathlib import Path
import os,json,sqlite3,collections,subprocess,hashlib
R=Path(os.environ['BENCH_REPO']);W=Path(os.environ['BENCH_TMP'])
def read(p):return json.loads(p.read_text(encoding='utf-8-sig'))
def save(p,o):p.write_text(json.dumps(o,ensure_ascii=False,indent=2),encoding='utf-8')
def walk():
 for base in ['inputs','outputs','docs']:
  for d,dirs,fs in os.walk(R/base):
   dirs[:]=[i for i in dirs if i not in {'tracking_dependencies','model_cache','ui_preview','ui_design_checks','__pycache__','.git'}]
   yield Path(d),fs
if __name__=='__main__':
 save(W/'protocol.json',{'arms':[{'model':'unrotated project CLS','similarity':v,'margin':.10} for v in [.85,.70]],
 'unit':'One independent handling or occlusion episode of one registered miniature tray. Group repeated movements during the same manipulation. Old study windows/identities of the same old events excluded. Do not count adjacent frames as events.',
 'normal':'Retain ordinary turns, handling, brief occlusion, same-looking pieces and natural SAM misses. Exclude deliberate injection, candidate deletion, synthetic images, disappearance outside board or clearly prolonged complete hidden interval (over 20 seconds), unexplained identity breaks, pre-existing unrecoverable identification uncertainty. No outcome-based exclusions.',
 'primary':'First natural queued automatic search observation per independent incident with real EdgeTAM current missing and occupied masks. Shadow both thresholds against the identical unedited live candidate set, before writes. Require identity via registration/continuous visual evidence independent of score, also audit target absent and occupancy. Heldout scenes from same match allowed; report separately if only surrogate.',
 'substitute':'For independently verified on-board handling without a demonstrated natural live request, use first audited clear frame in sampled time grid following the manipulation (or first audited instant after brief occlusion). Do not turn this into a primary outcome or imply a naturally missing ID. Use full SAM pool and label absent status explicitly.',
 'scope':'Inventory existing archives first. Reconstruct real tracking from saved registrations on local real footage as practical. Arm assignment and results opened only after event/identity/GT locked.'})
 data={'register':[],'logs':[],'db':[],'videos':[]}
 for p,fs in walk():
  if 'prompts.json' in fs and 'instances.json' in fs:
   j=read(p/'prompts.json');items=read(p/'instances.json').get('instances',[])
   data['register'].append([str(p.relative_to(R)),Path(j.get('video','')).name,j.get('frame_index'),j.get('fps'),len(items),len([i for i in items if not i.get('empty')]),'history.sqlite3' in fs,'automatic_recovery.jsonl' in fs])
  if 'automatic_recovery.jsonl' in fs:
   ll=[json.loads(x) for x in (p/'automatic_recovery.jsonl').read_text(encoding='utf-8-sig').splitlines() if x.strip()]
   data['logs'].append([str(p.relative_to(R)),len(ll),dict(collections.Counter(l.get('phase') for l in ll)),[l.get('unit_id') for l in ll[:4]],list(ll[0]) if ll else []])
  for f in fs:
   if f.endswith(('.sqlite3','.sqlite')):data['db'].append([str((p/f).relative_to(R)),(p/f).stat().st_size])
   if f.lower().endswith(('.mp4','.mkv','.mov','.avi','.webm')):data['videos'].append(str((p/f).relative_to(R)))
 save(W/'inventory.json',data)
 print('counts',[(k,len(v)) for k,v in data.items()])
 print('registration frames',collections.Counter((v[1],v[2]) for v in data['register']).most_common(45))
 print('logs outside harness',[(l[0],l[1],l[2]) for l in data['logs'] if 'check' not in l[0]][:80])
 print('other input videos',[n for n in data['videos'] if not n.startswith('outputs')])
 print('important db', sorted(data['db'],key=lambda x:-x[1])[:12])
