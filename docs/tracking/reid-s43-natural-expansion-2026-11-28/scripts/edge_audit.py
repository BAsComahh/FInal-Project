from compare import *
rows=[]
for fp in sorted((W/'edge').glob('*.json')):
 n=int(fp.stem);edge=read(fp)
 if n>29:continue
 s,p,g,d,fe,ll=get(n);uid=s['uid'];gt=read(W/'gt_locked.json').get(str(n),{}).get('gt',[])
 oc=cv2.imread(str(fp.with_suffix('.png')),0);eligible=[]
 for i,(x,y,w,h) in enumerate(g):
  mask=cv2.imread(str(p/f'm{i:03}.png'),0);eligible.extend([i] if not np.any(mask & oc[y:y+h,x:x+w]) else [])
 new=sorted(set(edge['new']));match=sorted(s['failed'])==edge['missing'];eq=set(eligible)==set(d.get('candidate_ids') or [])
 assert edge['working_sha']==read(p/'sealed.json')['working_sha']
 ready=uid in new and set(edge['missing'])<=set(fe)
 res={str(t):decision(uid,edge['missing'],eligible,fe,p,g,t,gt) for t in [.85,.7]} if ready else {}
 rows.append(dict(n=n,uid=uid,actual_queue=new,missing=edge['missing'],eligible=eligible,historical_eligible_match=eq,historical_missing_match=match,arms=res,near_queue=[v for v in edge['timeline'] if uid in v['new'] and abs(v['frame']-s['f'])<600]))
 print(n,uid,'f',s['f'],'new',new,'elig eq',eq,'outcomes',[(k,v['decision']) for k,v in res.items()],'near',[(i['frame']-s['f']) for i in rows[-1]['near_queue']])
save(W/'edge_check.json',rows)
