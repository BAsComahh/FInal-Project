from inventory import *
p=R/'outputs/sam3_registration/frame_1afbbc55a210'
db=sqlite3.connect((p/'history.sqlite3').as_uri()+'?mode=ro&immutable=1',uri=True)
def shape(v,depth=0):
 if depth>3:return type(v).__name__
 if isinstance(v,dict):return {k:shape(w,depth+1) for k,w in list(v.items())[:40]}
 if isinstance(v,list):return [len(v),shape(v[0],depth+1) if v else '-']
 return v if not isinstance(v,str) or len(v)<80 else v[:30]
for sql in ["select payload from observations where timestamp_seconds>=3312 order by sequence limit 1","select payload from unit_history where unit_id='B7.1' and timestamp_seconds>=3312 order by sequence limit 1","select payload from metadata limit 1"]:
 q=db.execute(sql).fetchone();print('record',shape(json.loads(q[0])))
for name in ['runtime_diagnostics.jsonl','automatic_recovery.jsonl']:
 ll=list(map(json.loads,(p/name).read_text(encoding='utf-8-sig').splitlines()));print(name,len(ll),list(ll[0]),{k:type(v).__name__ for k,v in (ll[2].get('diagnostics') or {}).items()})
 if name.startswith('runtime'):print('runtime',shape(ll[-1]))
print('replay frame files',[x.name for x in list((p/'replay_frames').glob('*'))[:8]])
print('unit record',shape(read(p/'instances.json')['instances'][0]))
