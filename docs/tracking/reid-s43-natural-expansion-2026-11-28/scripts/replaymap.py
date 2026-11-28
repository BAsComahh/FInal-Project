from episodes import *
for key,limit in [('6652',163851),('d072',191632),('683b',188029)]:
 p=next((R/'outputs/sam3_registration').glob('frame_'+key+'*'));db=sqlite3.connect((p/'history.sqlite3').as_uri()+'?mode=ro&immutable=1',uri=True)
 ls=[]
 for seq,bb in db.execute('select sequence,payload from observations order by sequence'):
  row=json.loads(bb);f=row.get('observation_frame_index')
  if f is not None and f<=limit:ls.append((seq,f,row['kind']))
 print(key,len(ls),ls[:7],ls[-6:],collections.Counter(k for sq,fr,k in ls))
 print('roster',list(read(p/'units.json'))[:10],list(read(p/'prompts.json'))[-12:])
