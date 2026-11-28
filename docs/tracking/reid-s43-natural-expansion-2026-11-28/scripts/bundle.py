from compare import *
import csv,shutil,sys
from zipfile import ZipFile,ZIP_DEFLATED
B=W/'bundle';B.mkdir(exist_ok=True)
def copy(p):
 shutil.copyfile(W/p,B/p)
for name in ['protocol.json','inventory.json','searches.json','episodes.json','screened.json','gt_locked.json','excluded.json','comparisons.json','provenance.json','model.json','snapshot.json','edge_check.json']:copy(name)
scripts=B/'scripts';scripts.mkdir(exist_ok=True)
for p in W.glob('*.py'):shutil.copyfile(p,scripts/p.name)
for sub in ['review','screen','boards','edge']:
 shutil.copytree(W/sub,B/sub,dirs_exist_ok=True)
with ZipFile(B/'pools.zip','w',ZIP_DEFLATED,compresslevel=4) as z:
 for p in sorted((W/'pools').rglob('*')):
  if p.is_file():z.write(p,p.relative_to(W).as_posix())
with ZipFile(B/'frozen_source.zip','w',ZIP_DEFLATED) as z:
 for p in sorted((W/'snapshot').rglob('*.py')):z.write(p,p.relative_to(W/'snapshot').as_posix())
pv=read(W/'provenance.json');seen=set()
with ZipFile(B/'source_records.zip','w',ZIP_DEFLATED) as z:
 for row in pv:
  ap=R/'outputs/sam3_registration'/row['archive']
  paths=[ap/n for n in ['instances.json','prompts.json','units.json','automatic_recovery.jsonl']]
  for uid,oid,sel,h in row['ref']:
   p=ap/sel;paths.append(p);paths.extend(p.parent/n for n in ['mask.png','target.png','crop.png'] if (p.parent/n).exists())
  for p in paths:
   key=p.relative_to(R/'outputs/sam3_registration').as_posix()
   if key not in seen:z.write(p,key);seen.add(key)
video=R/'inputs/Ja5-2RIOBXU_full.mp4'
with video.open('rb') as fd:
 hv=hashlib.file_digest(fd,'sha256').hexdigest()
assert hv=='96729a55fd84aea359d9c45e0c5ea4c87bb6b196794b5491789b196329471dd0'
save(B/'source.json',dict(video=video.name,video_sha256=hv,origin=read(video.with_suffix('.source.json')),head=subprocess.check_output(['git','rev-parse','HEAD'],cwd=R,text=True).strip(),default_tracker='EdgeTAM',live_gate=[.85,.10],shadow_gate=[.70,.10]))
rows=read(W/'comparisons.json');edge={r['n']:r for r in read(W/'edge_check.json')}
fields=['n','archive','unit','frame','seconds','source','raw_masks','eligible_masks','missing_ids','gt','eligible_gt','raw_target_status','threshold','decision','top','score','gap','conflicts','score_check_max_error']
with (B/'events.csv').open('w',newline='',encoding='utf-8-sig') as f:
 writer=csv.DictWriter(f,fieldnames=fields);writer.writeheader()
 for r in rows:
  for q,a in r['arms'].items():
   writer.writerow(dict(n=r['n'],archive=next(p['archive'] for p in pv if p['n']==r['n']),unit=r['uid'],frame=r['frame'],seconds=r['frame']/60,source=r['source'],raw_masks=r['raw'],eligible_masks=len(r['eligible']),missing_ids=' '.join(r['missing']),gt=' '.join(map(str,r['gt'])),eligible_gt=' '.join(map(str,r['gt_eligible'])),raw_target_status='no_usable_proposal' if not r['gt'] else 'occupied' if not r['gt_eligible'] else 'eligible',threshold=q,decision=a['decision'],top=a['top'],score=a['score'],gap=a['gap'],conflicts=' '.join(a['conflicts']),score_check_max_error=r['historical_score_error']))
screen={x['sid']:x['n'] for x in read(W/'screened.json')};ex=read(W/'excluded.json')
with (B/'screening.csv').open('w',newline='',encoding='utf-8-sig') as f:
 wr=csv.writer(f);wr.writerow(['historical_request','frame','archive','unit','visual_screen','disposition'])
 for v in sorted(read(W/'episodes.json'),key=lambda x:x['f']):
  n=screen.get(v['sid']);reason='outside selected 29 request review; not claimed independent'
  if n is not None:reason=ex.get(str(n),'included ordinary incident, one observation')
  elif v['uid']=='A10.1' and 163210<v['f']<163300:reason='same physical carry-out/re-entry as old E1; omitted'
  wr.writerow([v['sid'],v['f'],v['archive'],v['uid'],n,reason])
print('bundled',sum(p.stat().st_size for p in B.rglob('*') if p.is_file()),'bytes')
