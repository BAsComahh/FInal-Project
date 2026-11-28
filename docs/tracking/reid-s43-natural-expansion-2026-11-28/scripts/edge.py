from episodes import *
from types import SimpleNamespace
import sys,time,gc
sys.path[:0]=[str(W/'snapshot'),str(R/'outputs/tracking_dependencies')]
from components.tracking import enable_tracking_dependencies
enable_tracking_dependencies()
from components.tracking.edgetam import EdgeTamTracker
from components.tracking.status import update_tracking
from application.config import TRACKING_DISAPPEARANCE_SECONDS
import torch
ii=[i for i in range(torch.cuda.device_count()) if torch.cuda.get_device_name(i)=='AMD Radeon RX 7900 XT'];assert len(ii)==1
torch.cuda.set_device(ii[0]);dev=f'cuda:{ii[0]}'
print(torch.cuda.get_device_name(),flush=True)
edge=EdgeTamTracker(device=dev,cache_dir=R/'outputs/model_cache');edge.load()
sc=read(W/'screened.json');jobs=read(W/'episodes.json');out=W/'edge';out.mkdir(exist_ok=True)
# Reconstruct only up to the next historical model edit, never silently skip an earlier applied correction.
for arch,targets in [('6652',[1,3]),('467f',[2,4,5]),('d072',[9]),('683b',[108]),('ef0a',[6])]:
 p=next((R/'outputs/sam3_registration').glob('frame_'+arch+'*'));j=read(p/'prompts.json');ii=[i for i in read(p/'instances.json')['instances'] if not i['empty']]; obj=[i['object_id'] for i in ii]; uids={i['object_id']:i['unit_id'] for i in ii}
 sequence={int(sc[n-1]['sid'].split('_')[1]):n for n in targets if n!=108}
 if 108 in targets:sequence[188029]=108
 if all((out/f'{n:03}.json').exists() for n in targets):continue
 db=sqlite3.connect((p/'history.sqlite3').as_uri()+'?mode=ro&immutable=1',uri=True)
 entries=[(seq,json.loads(v)) for seq,v in db.execute('select sequence,payload from observations order by sequence')];db.close()
 frames={}
 for sq,o in entries:
  f=o.get('observation_frame_index')
  if f is not None and j['frame_index']<=f<=max(sequence):frames.setdefault(f,[]).append(o.get('kind'))
 roster0=read(p/'units.json')
 roster=SimpleNamespace(bindings=uids,units=roster0['units'],types=roster0['roster'])
 # Current status only consumes each unit's type attributes and its instance attributes.
 if isinstance(roster.units,list):roster.units={i['unit_id']:i for i in roster.units}
 if not isinstance(roster.types,dict) or not all(i['type_id'] in roster.types for i in roster.units.values()):
  roster.types={i['type_id']:{'attributes':{}} for i in ii}
 cap=cv2.VideoCapture(j['video']);m=np.array(j['homography']['matrix']);size=tuple(j['image_size']);rec={};prev=set();timeline=[];masks=[]
 for item in ii:
  q=p/item['selection'];masks.append(cv2.imread(str(q.parent/read(q)['mask']),0)>0)
 for ix,(f,kinds) in enumerate(sorted(frames.items())):
  b=warp(cap,f,m,size)
  if not ix:pred=edge.initialize(b,obj,np.stack(masks),source_frame=f)
  else:pred=edge.propagate(b,source_frame=f)
  update_tracking(rec,roster,pred,{'timestamp_seconds':f/60,'frame_index':f,'calibration_version':1},TRACKING_DISAPPEARANCE_SECONDS,resume_visible_masks=bool(ix))
  missing={u for u,r in rec.items() if r.active and r.status=='failed'};normal={u for u,r in rec.items() if r.active and r.status=='tracking'};new=missing-prev
  timeline.append(dict(frame=f,missing=sorted(missing),new=sorted(new)))
  if f in sequence:
   n=sequence[f];occ=np.zeros(b.shape[:2],bool)
   for oid,mask in zip(pred['object_ids'],pred['masks']):
    if uids[oid] in normal:occ|=mask
   cv2.imwrite(str(out/f'{n:03}.png'),occ.astype(np.uint8)*255)
   save(out/f'{n:03}.json',dict(frame=f,archive=p.name,source_frame=edge.source_frame,missing=sorted(missing),new=sorted(new),normal=sorted(normal),timeline=timeline,working_sha=hashlib.sha256(b.tobytes()).hexdigest()))
   print(arch,n,f,'new',sorted(new),'failed',len(missing),flush=True)
  prev=missing
  if any(k in {'automatic_recovery','manual_recovery','reviewed_recovery','recalibration'} for k in kinds):
   print(arch,'stop at model edit',f,kinds,flush=True);break
  if ix%32==0:print(arch,ix,'/',len(frames),flush=True)
 cap.release();edge.reset();gc.collect();torch.cuda.empty_cache()
