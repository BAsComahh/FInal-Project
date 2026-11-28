"""Read-only gate check. Emits evidence on stdout; no file output from this script."""
from compare import *
import sys
sys.path[:0]=[str(W/'snapshot'),str(R/'outputs/tracking_dependencies')]
from components.tracking.automatic_recovery import decide_matches
from components.dinov2 import DinoV2Extractor,load_references
from components.registration.references import extract_references
import torch
idx=[i for i in range(torch.cuda.device_count()) if torch.cuda.get_device_name(i)=='AMD Radeon RX 7900 XT'];assert len(idx)==1
torch.cuda.set_device(idx[0]);dev='cuda:'+str(idx[0]);print(torch.cuda.get_device_name(),flush=True);model=DinoV2Extractor(device=dev);model.load();checks=[];cache={}
for row in read(W/'comparisons.json'):
 n=row['n'];s,_,g,_,fe,ll=get(n);folder=W/'pools'/f'{n:02}';registration=R/'outputs/sam3_registration'/s['archive'];meta=ll[s['log_index']]['observation'];cap=cv2.VideoCapture(meta['video']);b=warp(cap,s['f'],np.array(meta['homography']['matrix']),tuple(meta['image_size']));cap.release()
 assert hashlib.sha256(b.tobytes()).hexdigest()==read(folder/'sealed.json')['working_sha']
 h,w=b.shape[:2];masks=np.zeros((len(g),h,w),bool)
 for i,(x,y,ww,hh) in enumerate(g):masks[i,y:y+hh,x:x+ww]=cv2.imread(str(folder/f'm{i:03}.png'),0)>0
 obs=extract_references(b,dict(object_ids=list(range(len(g))),masks=masks))
 cf=model.encode([Image.fromarray(cv2.cvtColor(o['cutout'],cv2.COLOR_BGRA2RGBA)) for o in obs]);uids=list(fe)
 if registration not in cache:
  _,rr,items,_=load_references(registration);cache[registration]={it['unit_id']:im for it,im in zip(items,rr)}
 rf=model.encode([cache[registration][u] for u in uids])
 elig=row['eligible'];units=row['missing'];uid=s['uid'];truth=row['gt'];zero=np.zeros((h,w),bool)
 for t in [.85,.7]:
  rr=decide_matches(units,rf[[uids.index(u) for u in units]],cf[elig],masks[elig],zero,similarity=t,margin=.10)
  v=next(q for q in rr if q['unit_id']==uid);top=elig[v['candidate_id']] if v['candidate_id'] is not None else None;prior=row['arms'][str(t)]
  assert top==prior['top'] and v['automatic']==(prior['decision']!='review') and abs(v['scores'][0]-prior['score'])<2e-5
 result=[];ep=W/'edge'/f'{n:03}.json'
 if ep.exists():
  ez=read(ep);miss=ez['missing']
  if uid in ez['new'] and set(miss)<=set(uids):
   assert ez['source_frame']==s['f'] and ez['working_sha']==hashlib.sha256(b.tobytes()).hexdigest()
   oc=cv2.imread(str(ep.with_suffix('.png')),0)>0
   for t in [.85,.7]:
    rr=decide_matches(miss,rf[[uids.index(u) for u in miss]],cf,masks,oc,similarity=t,margin=.10)
    v=next(q for q in rr if q['unit_id']==uid);top=v['candidate_id']
    if v['automatic']:assert not np.any(masks[top]&oc)
    result.append([top,v['reason'],('correct' if top in truth else 'wrong') if v['automatic'] else 'review'])
 checks.append([n,result]);print(n,'PASS',result,flush=True)
print('ALL VERIFIED',len(checks))
