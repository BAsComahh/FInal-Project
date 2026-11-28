from inventory import *
iv=read(W/'inventory.json'); jobs=[]
for dp,length,ph,_,_ in iv['logs']:
 p=R/dp
 if not (p/'instances.json').exists():continue
 j=read(p/'prompts.json'); rows=list(map(json.loads,(p/'automatic_recovery.jsonl').read_text('utf-8-sig').splitlines()))
 queues=[r for r in rows if r['phase']=='searching']
 def info(r):
  meta=r.get('observation') or {}; return (r['unit_id'],meta.get('frame_index'),round(meta.get('timestamp_seconds',-1),2))
 print(p.name,j['frame_index'],[(u,f) for u,f,t in map(info,queues)])
 for r in queues:jobs.append({'archive':p.name,'reg':j['frame_index'],'uid':info(r)[0],'frame':info(r)[1]})
 if p.name=='frame_1afbbc55a210':
  print('meta',queues[0].get('observation'),'files',sorted(f.name for f in p.iterdir() if not f.name.startswith('object')))
  for r in rows[:7]:print('log structure',r['phase'],list((r.get('diagnostics') or {}).keys()))
  db=sqlite3.connect((p/'history.sqlite3').as_uri()+'?mode=ro&immutable=1',uri=True)
  for n,sql in db.execute("select name,sql from sqlite_master where type='table'"):print('schema',n,sql[:1100])
  db.close()
save(W/'searches.json',jobs)
