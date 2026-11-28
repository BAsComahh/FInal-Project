from inventory import *
import numpy as np,cv2
from PIL import Image,ImageDraw
from functools import lru_cache
def project(a,mat):
 return cv2.perspectiveTransform(np.asarray(a,np.float32).reshape(-1,1,2),mat).reshape(-1,2)
def warp(cap,frame,m,size):
 cap.set(cv2.CAP_PROP_POS_FRAMES,frame);ok,b=cap.read();assert ok
 return cv2.warpPerspective(b,m,size)
def ROI(b,xy,r=115):
 h,w=b.shape[:2];x,y=xy;x=max(r,min(w-r,x));y=max(r,min(h-r,y));return b[int(y-r):int(y+r),int(x-r):int(x+r)]
def tile(b,w,h,label):
 z=np.full((h+19,w,3),230,np.uint8)
 if b is not None:
  k=min(w/b.shape[1],h/b.shape[0]);b=cv2.resize(b,(max(1,int(b.shape[1]*k)),max(1,int(b.shape[0]*k))));z[19:19+b.shape[0],:b.shape[1]]=b
 cv2.putText(z,label,(1,15),0,.45,(0,0,0),1,cv2.LINE_AA);return z
def parse():
 jobs=[]; scans={}; iv=read(W/'inventory.json')
 for dp,_,_,_,_ in iv['logs']:
  p=R/dp
  if not (p/'instances.json').exists():continue
  j=read(p/'prompts.json'); iset={i['unit_id']:i for i in read(p/'instances.json')['instances'] if not i['empty']}
  db=sqlite3.connect((p/'history.sqlite3').as_uri()+'?mode=ro&immutable=1',uri=True)
  obs=[(seq,jj) for seq,entry in db.execute("select sequence,payload from observations order by sequence") if (jj:=json.loads(entry))]
  ll=list(map(json.loads,(p/'automatic_recovery.jsonl').read_text('utf-8-sig').splitlines()))
  for ix,l in enumerate(ll):
   if l['phase']!='searching':continue
   uid=l['unit_id'];f=l['observation']['frame_index'];sid=f'{p.name[6:10]}_{f}_{uid}';m=np.array(l['observation']['homography']['matrix']);nxt=next((r for r in ll[ix+1:] if r['unit_id']==uid and r['phase'] in ('review','manual','searching',None)),{})
   same=[a for a,b in obs if b.get('observation_frame_index')==f]
   records={}
   if same:
    records={u:json.loads(v) for u,v in db.execute('select unit_id,payload from unit_history where sequence=?',(same[0],))}
   seq=next((a for a,b in reversed(obs) if b.get('observation_frame_index',-1)<=f and b.get('observation_frame_index',-1)>=0),None)
   hist=[]
   if seq:
    for s,v in db.execute('select sequence,payload from unit_history where unit_id=? and sequence<=? order by sequence desc limit 160',(uid,seq)):
     b=json.loads(v);o=next(y for x,y in obs if x==s)
     corners=b.get('corners_source');center=b.get('center_source')
     if center is None or not b.get('visibility') or not corners:continue
     hist.append([o.get('observation_frame_index'),*project([center],m)[0].round().astype(int).tolist(),corners])
   i=iset.get(uid)
   if not i:continue
   q=p/i['selection'];sel=read(q);a=cv2.imread(str(q.parent/sel['mask']),0);ys,xs=np.where(a>0);reg=[int(xs.mean()),int(ys.mean())]
   d=nxt.get('diagnostics') or {}
   jobs.append(dict(sid=sid,archive=p.name,uid=uid,f=f,regframe=j['frame_index'],reg=reg,last=hist[0][:3] if hist else None,trail=[r[:3] for r in hist[:30]],source=str(j['video']),exact_sequences=same,failed=[u for u,d in records.items() if d.get('active') and d.get('tracking_status')=='failed'],normal=[u for u,d in records.items() if d.get('active') and d.get('tracking_status')=='tracking'],normal_n=len(records),roster_n=len(iset),generation=l['generation'],resultphase=nxt.get('phase'),resultframe=(nxt.get('observation') or {}).get('frame_index'),diagnostic_fields=list(d),eligible_n=len(d.get('candidate_ids') or []),log_index=ix,diag_index=next((ii for ii in range(ix+1,len(ll)) if ll[ii] is nxt),None)))
  db.close()
 return jobs
if __name__=='__main__':
 jobs=parse();save(W/'episodes.json',jobs)
 for s in sorted(jobs,key=lambda v:v['f']):
  print(s['sid'],s['last'],s['reg'],len(s['exact_sequences']),s['failed'],s['eligible_n'],s['resultphase'],s['resultframe'])
