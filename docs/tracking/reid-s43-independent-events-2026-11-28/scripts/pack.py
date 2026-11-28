from discover import *
from zipfile import ZipFile,ZIP_DEFLATED
from collections import defaultdict
stage=W/'bundle';stage.mkdir(exist_ok=True)
def sha(p):return hashlib.sha256(p.read_bytes()).hexdigest()
for name,selector in [('inputs.zip',True),('source_snapshot.zip',False)]:
 with ZipFile(stage/name,'w',ZIP_DEFLATED,compresslevel=4) as z:
  if selector:
   for k,key in groups.items():
    results=next((W/'snapshot/outputs'/str(k)).glob('run_*/results.json'));run=results.parent
    r=read(results);print(k,r['complete'],list(r)[-8:],r['video'],flush=True);assert r['complete']
    for p in sorted(run.glob('*')):
     if p.is_file() and p.suffix in ('.json','.npz'):z.write(p,'cli/'+str(k)+'/'+p.name)
    for f in sorted(run.glob('frame_*')):
     paths=[p for p in f.iterdir() if p.name.startswith(('cutout_','mask_')) or p.name in ('source.png','working.png','results.json','candidate_features.npz')]
     for p in paths:z.write(p,'cli/'+str(k)+'/'+f.name+'/'+p.name)
    # Original key, metadata, reference selections and their bitmaps. Omit unrelated registration files.
    p=ar(key);ev=read(W/'events_final.json');uids={u for g,u,o in ev.values() if g==k}
    picks={p/'prompts.json',p/'instances.json'}
    for item in read(p/'instances.json')['instances']:
     if item['unit_id'] not in uids or item['empty']:continue
     q=p/item['selection'];picks.add(q)
     for v in read(q).values():
      if isinstance(v,str) and len(v)<200 and (q.parent/v).is_file() and (q.parent/v).resolve().is_relative_to(p):picks.add(q.parent/v)
    for q in sorted(picks):z.write(q,'references/'+key+'/'+q.relative_to(p).as_posix())
  else:
   for key in read(W/'snapshot.json')['sha256']:z.write(W/'snapshot'/key,key)
   z.write(old/'paired.py','baseline/paired.py')
 print(name,(stage/name).stat().st_size)
for key in ['snapshot.json','events_locked.json','events_final.json','gt_locked.json','policy_locked.json']:
 shutil.copy2(W/key,stage/key)
for folder in ['scan','blind']:shutil.copytree(W/folder,stage/folder,dirs_exist_ok=True)
scripts=stage/'scripts';scripts.mkdir(exist_ok=True)
for p in W.glob('*.py'):shutil.copy2(p,scripts/p.name)
print('prepared')
