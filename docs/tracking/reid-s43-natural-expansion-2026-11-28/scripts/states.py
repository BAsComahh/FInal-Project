from episodes import *
for key,f,uid in [('d072',191632,'B5.1'),('683b',188029,'A4.5'),('6652',162687,'A5.1')]:
 p=next((R/'outputs/sam3_registration').glob('frame_'+key+'*'));db=sqlite3.connect((p/'history.sqlite3').as_uri()+'?mode=ro&immutable=1',uri=True)
 for seq,v in db.execute('select sequence,payload from observations order by sequence'):
  j=json.loads(v);ff=j.get('observation_frame_index') or -1
  if f-270<=ff<=f+1:
   us={u:json.loads(x) for u,x in db.execute('select unit_id,payload from unit_history where sequence=?',(seq,))}
   print(key,seq,ff,j['kind'],j.get('unit_id'),[(k,v) for k,v in j.items() if 'recov' in k],{k:us.get(uid,{}).get(k) for k in ['tracking_status','recovery_phase','visibility','disappeared_time']})
 db.close()
