from compare import *
from collections import Counter
out=[]
for r in read(W/'comparisons.json'):
 n=r['n'];s,p,g,d,fe,ll=get(n);j=ll[s['log_index']]
 ap=R/'outputs/sam3_registration'/s['archive'];runfile=ap/'runtime_diagnostics.jsonl'
 runtime=list(map(json.loads,runfile.read_text(encoding='utf-8-sig').splitlines())) if runfile.exists() else []
 ss=set(k.get('backend') for k in runtime if k.get('backend'));gps=set((k.get('diagnostics',{}).get('gpu') or {}).get('gpu_name') for k in runtime);gps.discard(None)
 db=sqlite3.connect((ap/'history.sqlite3').as_uri()+'?mode=ro&immutable=1',uri=True)
 states=[]
 for seq in s['exact_sequences']:
  rows={u:json.loads(v) for u,v in db.execute('select unit_id,payload from unit_history where sequence=?',(seq,))}
  a=json.loads(db.execute('select payload from observations where sequence=?',(seq,)).fetchone()[0])
  states.append(dict(seq=seq,kind=a['kind'],observation=a.get('observation_frame_index'),recovery=a.get('recovery'),status={u:zz['tracking_status'] for u,zz in rows.items() if zz.get('active')}))
 db.close()
 result=ll[s['diag_index']] if s['diag_index'] is not None else None
 selections=[a for a in read(ap/'instances.json')['instances'] if a['unit_id'] in set(fe)]
 hashes={};ref=[]
 for f in ['prompts.json','instances.json','units.json','automatic_recovery.jsonl','history.sqlite3','runtime_diagnostics.jsonl']:
  if (ap/f).exists():hashes[f]=hashlib.sha256((ap/f).read_bytes()).hexdigest()
 for a in selections:
  f=ap/a['selection'];i=read(f);q=f.parent/i['mask'];ref.append([a['unit_id'],a['object_id'],a['selection'],hashlib.sha256(q.read_bytes()).hexdigest()])
 out.append(dict(n=n,archive=s['archive'],backend=sorted(ss),gpu=sorted(gps),search=j,result=result,state=states,hashes=hashes,ref=ref,all_normal_equivalent=len({str(sorted(t['status'].items())) for t in states})==1))
 print(n,s['archive'],'backends',ss,'states',len(states),out[-1]['all_normal_equivalent'])
save(W/'provenance.json',out)
