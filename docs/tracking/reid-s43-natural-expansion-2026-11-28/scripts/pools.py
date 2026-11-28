from episodes import *
from screen import ids
from time import perf_counter
from threading import Event
import sys,shutil
snap=W/'snapshot'
if not snap.exists():
 for sub in ['components','application']:
  for p in (R/sub).rglob('*.py'):
   dest=snap/p.relative_to(R);dest.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(p,dest)
 save(W/'snapshot.json',{p.relative_to(snap).as_posix():hashlib.sha256(p.read_bytes()).hexdigest() for p in snap.rglob('*.py')})
sys.path[:0]=[str(snap),str(R/'outputs/tracking_dependencies')]
import torch,transformers
from components.tracking.automatic_recovery import AutomaticRecoveryEngine
from components.tracking import enable_tracking_dependencies
enable_tracking_dependencies()
ii=[i for i in range(torch.cuda.device_count()) if torch.cuda.get_device_name(i)=='AMD Radeon RX 7900 XT'];assert len(ii)==1
torch.cuda.set_device(ii[0]);dev=f'cuda:{ii[0]}';print('GPU',torch.cuda.get_device_name(),flush=True)
eng=AutomaticRecoveryEngine(dev);eng.load()
save(W/'model.json',dict(gpu=torch.cuda.get_device_name(),torch=torch.__version__,transformers=transformers.__version__,dino=eng.extractor.metadata(),sam=eng.segmenter.model_id))
jobs=read(W/'episodes.json')
for num,(key,f) in enumerate(ids,1):
 s=next(z for z in jobs if z['sid'].startswith(key+'_'+str(f)) and (f!=162790 or z['uid']=='B7.1'))
 p=R/'outputs/sam3_registration'/s['archive'];j=read(p/'prompts.json');ll=list(map(json.loads,(p/'automatic_recovery.jsonl').read_text('utf-8-sig').splitlines()));m=ll[s['log_index']]['observation']
 path=W/'pools'/f'{num:02}';path.mkdir(parents=True,exist_ok=True)
 if (path/'sealed.json').exists():continue
 cap=cv2.VideoCapture(j['video']);b=warp(cap,f,np.array(m['homography']['matrix']),tuple(m['image_size']));cap.release()
 items=read(p/'instances.json')['instances'];targets=[dict(unit_id=i['unit_id'],object_id=i['object_id']) for i in items if not i['empty'] and i['unit_id'] in set(s['failed']+[s['uid']])]
 tm=perf_counter();pool=eng.search(b,p,targets,np.zeros(b.shape[:2],bool),prompt='miniature',detection_threshold=.3,similarity=.85,margin=.10,cancelled=Event())
 geom=[]
 for n,a in enumerate(pool['masks']):
  a=a.astype(np.uint8);x,y,w,h=cv2.boundingRect(a);geom.append([x,y,w,h]);cv2.imwrite(str(path/f'm{n:03}.png'),a[y:y+h,x:x+w]*255)
 cv2.imwrite(str(path/'working.jpg'),b,[cv2.IMWRITE_JPEG_QUALITY,95])
 save(path/'geometry.json',geom)
 save(path/'sealed.json',dict(sid=s['sid'],time=perf_counter()-tm,working_sha=hashlib.sha256(b.tobytes()).hexdigest(),rows=pool['rows'],raw=pool['raw_candidate_count']))
 print('pool',num,'of',len(ids),len(geom),flush=True)
