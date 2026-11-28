from discover import *
from blind import frame
from time import perf_counter
import ast,csv,statistics,itertools
snap=W/'snapshot'
sys.path[:0]=[str(snap),str(R/'outputs/tracking_dependencies')]
import torch,transformers
from components.dinov2 import DinoV2Extractor,load_references
idx=[i for i in range(torch.cuda.device_count()) if torch.cuda.get_device_name(i)=='AMD Radeon RX 7900 XT'];assert len(idx)==1;torch.cuda.set_device(idx[0]);device='cuda:'+str(idx[0])
ext=DinoV2Extractor(device=device);ext.load()
source=(old/'paired.py').read_text(encoding='utf-8-sig')
helpers={'axis','rotate','ref_pack','cand_pack','score','timed'}
module=ast.parse(source);module.body=[x for x in module.body if isinstance(x,ast.FunctionDef) and x.name in helpers];exec(compile(module,'baseline.paired.py','exec'))
def descriptors(images,patch):
 assert not patch
 return ext.encode(images,batch_size=8)
gt=read(W/'gt_locked.json');ev=read(W/'events_final.json');policy=read(W/'policy_locked.json')['criteria']
rows=[];timings=[];scores={};refms={};arms=['CLS','CLS-axis'];cache={};cases=[]
def dump(name,data):(W/name).write_text(json.dumps(data,indent=2))
for e,(k,u,obs) in ev.items():
 _,ims,samples,_=load_references(ar(groups[k]));im=next(im for s,im in zip(samples,ims) if s['unit_id']==u)
 for arm in arms:
  cache[e,arm],refms[e+' '+arm]=timed(lambda:ref_pack([im],arm=='CLS-axis',False))
 for t,x,y,stage in obs:
  f=frame(k,t);name=e+'_'+stage;res=read(f/'results.json');ims=[Image.open(p).convert('RGBA') for p in sorted(f.glob('cutout_*.png'))]; assert len(ims)==len(res['candidates'])
  cases.append((name,e,u,ims,res,t))
for arm in arms:
 ref=cache[cases[0][1],arm];score(ref,cand_pack(cases[0][3][:8],arm=='CLS-axis',False,ref[1]),False)
def stats(sc,remove):
 order=np.array([int(i) for i in np.argsort(-sc,kind='stable') if i not in remove]);i,j=order[:2]
 return list(map(int,order)),float(sc[i]),float(sc[i]-sc[j])
for name,e,u,ims,res,t in cases:
 scores[name]={}
 for rep in range(3):
  for arm in arms[::1 if rep%2==0 else -1]:
   ref=cache[e,arm];sc,ms=timed(lambda:score(ref,cand_pack(ims,arm=='CLS-axis',False,ref[1]),False)[0])
   timings.append(dict(sample=name,arm=arm,repeat=rep,local_ms=ms,cli_sam_s=res['timings_seconds']['sam_search'],decode_s=res['timings_seconds']['decode_and_warp']))
   if rep:
    assert np.allclose(sc,scores[name][arm],atol=2e-6,rtol=0);continue
   scores[name][arm]=sc.tolist()
   if arm=='CLS':
    cli=next(row for row in res['cases'][0]['rankings'] if row['unit_id']==u)
    assert np.allclose(sc[cli['candidate_ids']],cli['scores'],atol=2e-6,rtol=0)
    assert list(np.argsort(-sc,kind='stable'))==cli['candidate_ids']
   for mode in (['natural','removed'] if name.endswith('_primary') else ['natural']):
    g=gt[name];remove=g['accepted'] if mode=='removed' else []
    order,best,gap=stats(sc,remove);correct=[] if remove else g['accepted']
    top=order[0];rule=policy[arm];accepted=best>=rule['score'] and gap>=rule['margin']
    rows.append(dict(sample=name,unit=u,time=t,mode=mode,arm=arm,n=len(order),gt=correct,rank=min((order.index(i)+1 for i in correct),default=None),top=top,second=order[1],score=best,gap=gap,distractor_rank=min((order.index(i)+1 for i in g['distractors']),default=None),fragment_rank=min((order.index(i)+1 for i in g['fragment_only']),default=None),decision=('correct' if top in correct else 'wrong') if accepted else 'review'))
 print(name,len(ims),flush=True)
dump('scores.json',scores);dump('timings.json',timings);dump('rows.json',rows)
dump('model.json',dict(device=torch.cuda.get_device_name(),torch=torch.__version__,transformers=transformers.__version__,dino=ext.metadata(),ref_first_ms=refms))
with (W/'rows.csv').open('w',newline='',encoding='utf-8-sig') as stream:
 writer=csv.DictWriter(stream,fieldnames=rows[0]);writer.writeheader();writer.writerows(rows)
