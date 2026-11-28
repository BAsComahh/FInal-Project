"""Frozen §4.3 paired experiment. No business writes; use existing pools from collect.py."""
from pathlib import Path
from time import perf_counter
from copy import deepcopy
from itertools import chain
import csv, json, os, sys
import numpy as np
from PIL import Image
import torch
import torch.nn.functional as F
out=Path(__file__).resolve().parent
repo=Path(os.environ['BENCH_REPO'])
sys.path[:0]=[str(out/'snapshot'),str(repo/'outputs/tracking_dependencies')]
from components.dinov2 import DinoV2Extractor,load_references,rank_candidates
def read(p):return json.loads(p.read_text(encoding='utf-8-sig'))
def dump(p,v):p.write_text(json.dumps(v,indent=2),encoding='utf-8')
gt=read(out/'gt_pre.json')
gt['900']={'A1':{'id':27,'basis':'visible part of green registered tray next to hand, verified in unranked A1_evidence.jpg'}}
dump(out/'gt_locked.json',gt)
ids=[i for i in range(torch.cuda.device_count()) if torch.cuda.get_device_name(i)=='AMD Radeon RX 7900 XT']
assert len(ids)==1
torch.cuda.set_device(ids[0]); device='cuda:'+str(ids[0])
ext=DinoV2Extractor(device=device)
ext.load()
cfg=ext.model.config
assert cfg.model_type=='dinov2' and cfg.patch_size==14 and cfg.num_hidden_layers==12 and cfg.hidden_size==384
def timed(fn):
    torch.cuda.synchronize(); start=perf_counter(); ret=fn();torch.cuda.synchronize()
    return ret,(perf_counter()-start)*1000

def axis(im):
    ys,xs=np.nonzero(np.asarray(im.getchannel('A'))>=128)
    if len(xs)<3:return 0.,True
    w,v=np.linalg.eigh(np.cov(np.stack([xs,ys])))
    return float(np.degrees(np.arctan2(v[1,-1],v[0,-1]))%180),bool(w[-1]/max(w[0],1e-9)<1.25)
def rotate(im,angle):
    z=im.rotate(angle,resample=Image.Resampling.BICUBIC,expand=True)
    return z.crop(z.getchannel('A').getbbox())
def descriptors(images,patch):
    if not patch:return ext.encode(images,batch_size=8)
    feats=[];masks=[];fallback=0
    for start in range(0,len(images),8):
        group=images[start:start+8];prep=[ext.prepare_image(i) for i in group]
        alphas=[]
        for im,p in zip(group,prep):
            a=Image.new('L',p.size,0)
            a.paste(im.getchannel('A'),((p.width-im.width)//2,(p.height-im.height)//2))
            alphas.append(a.convert('RGB'))
        inp=ext.processor(images=prep,return_tensors='pt').to(device)
        alpha=ext.processor(images=alphas,do_rescale=False,do_normalize=False,return_tensors='pt').pixel_values[:,:1].float().to(device)/255
        occupancy=F.avg_pool2d(alpha,14,14).flatten(1)
        fg=occupancy>=0.5
        empty=~fg.any(1)
        fallback+=int(empty.sum())
        fg[empty,occupancy[empty].argmax(1)]=True
        h=ext.model(**inp,output_hidden_states=True).hidden_states[9][:,1:,:]
        assert h.shape[1]==256 and h.shape[1]==fg.shape[1]
        feats.append(F.normalize(h.float(),dim=-1));masks.append(fg)
    return torch.cat(feats),torch.cat(masks),fallback

def symmetric(ref,can):
    rv,rm,_=ref;cv,cm,_=can
    rows=[]
    for query,mask in zip(rv,rm):
        q=query[mask]
        scores=[]
        for i in range(0,len(cv),16):
            target=cv[i:i+16];fg=cm[i:i+16]
            dots=q @ target.transpose(1,2)
            a=dots.masked_fill(~fg[:,None,:],-2).amax(2).mean(1)
            b=(dots.amax(1)*fg).sum(1)/fg.sum(1)
            scores.append((a+b)*0.5)
        rows.append(torch.cat(scores))
    return torch.stack(rows).cpu().numpy()
def ref_pack(images,align,patch):
    if not align:return descriptors(images,patch),[False]*len(images)
    angles=[axis(im) for im in images]
    return descriptors([rotate(im,a) for im,(a,sq) in zip(images,angles)],patch),[sq for a,sq in angles]

def cand_pack(images,align,patch,ref_sq):
    if not align:return descriptors(images,patch),None
    packed=[];groups=[]
    for im in images:
        a,sq=axis(im);base=rotate(im,a)
        group=[]
        for j in range(4 if sq or any(ref_sq) else 2):
            group.append(len(packed))
            packed.append(base if j==0 else base.transpose([None,Image.Transpose.ROTATE_180,Image.Transpose.ROTATE_90,Image.Transpose.ROTATE_270][j]))
        groups.append((group,sq))
    return descriptors(packed,patch),groups
def score(ref,can,patch):
    r,ref_sq=ref;c,groups=can
    raw=symmetric(r,c) if patch else r @ c.T
    if groups is None:return raw
    return np.asarray([[row[kk if square or ref_sq[i] else kk[:2]].max() for kk,square in groups] for i,row in enumerate(raw)])
arms=['CLS','CLS-axis','patch','patch-axis']
jobs=[];references={};ref_cost={};timings=[];results={};summary=[];saved={}
for label,key,uids in [('a1','frame_458b250a48ea',['A1']),('a8','frame_1afbbc55a210',[f'A8.{i}' for i in range(1,6)])]:
    _,ims,samples,_=load_references(repo/'outputs/sam3_registration'/key)
    refs={s['unit_id']:im for s,im in zip(samples,ims)}
    for arm in arms:
        patch=arm.startswith('patch');align=arm.endswith('axis')
        references[label,arm],ref_cost[label+'_'+arm]=timed(lambda:ref_pack([refs[u] for u in uids],align,patch))
    pool=next((out/'snapshot/outputs'/label).glob('run_*'))
    for f in sorted(pool.glob('frame_*')):
        n=int(f.name.split('_')[1]); imgs=[Image.open(p).convert('RGBA') for p in sorted(f.glob('cutout_*.png'))]
        assert len(imgs)==len(read(f/'results.json')['candidates'])
        jobs.append((label,str(n),imgs,uids,n,f))
        if n in (0,180000):
            for deg in ([90,180] if n==0 else [90]):
                imgs2=[im.transpose(Image.Transpose.ROTATE_90 if deg==90 else Image.Transpose.ROTATE_180) for im in imgs]
                jobs.append((label,f'{n}_2D{deg}',imgs2,uids,n,f))
# Warm each branch on separate small subsets before reporting full-pool timings.
for arm in arms:
    p=arm.startswith('patch');a=arm.endswith('axis')
    ref=references['a8',arm]
    score(ref,cand_pack(jobs[-1][2][:8],a,p,ref[1]),p)
for label,j,imgs,uids,n,f in jobs:
    results[j]={}
    for repeat in range(3):
        for k in range(4):
            arm=arms[(k+repeat)%4];p=arm.startswith('patch');a=arm.endswith('axis');ref=references[label,arm]
            can,enc_ms=timed(lambda:cand_pack(imgs,a,p,ref[1]))
            sc,match_ms=timed(lambda:score(ref,can,p))
            timing=dict(job=j,arm=arm,repeat=repeat,encoding_ms=enc_ms,match_ms=match_ms,
                        total_ms=enc_ms+match_ms,inputs=len(imgs) if not a else sum(len(g) for g,s in can[1]),
                        empty_patch_fallback=can[0][2] if p else 0)
            timings.append(timing)
            if repeat==0:
                results[j][arm]={u:row.tolist() for u,row in zip(uids,sc)}
                for u,row in zip(uids,sc):
                    order=np.argsort(-row,kind='stable');g=gt[str(n)][u]['id'];truth=int(np.where(order==g)[0][0])+1
                    summary.append(dict(job=j,unit=u,arm=arm,candidates=len(imgs),gt=g,rank=truth,top=int(order[0]),second=int(order[1]),top_score=float(row[order[0]]),second_score=float(row[order[1]]),margin=float(row[order[0]]-row[order[1]]),gt_score=float(row[g])))
                if arm=='CLS' and '_2D' not in j:
                    cli=read(f/'results.json')['cases'][0]['rankings']
                    for r,row in zip(cli,sc):
                        assert np.array_equal(np.argsort(-row,kind='stable'),r['candidate_ids'])
                        assert np.allclose(row[r['candidate_ids']],r['scores'],atol=2e-6,rtol=0)
            else:
                assert np.allclose(sc,[results[j][arm][u] for u in uids],rtol=0,atol=2e-6)
            del can
    print('complete',j,len(imgs),flush=True)
    dump(out/'scores.json',results);dump(out/'timings.json',timings);dump(out/'rows.json',summary)
    with (out/'paired.csv').open('w',newline='',encoding='utf-8-sig') as stream:
        writer=csv.DictWriter(stream,fieldnames=list(summary[0]));writer.writeheader();writer.writerows(summary)
dump(out/'model.json',dict(device=torch.cuda.get_device_name(),torch=torch.__version__,model=ext.metadata(),reference_first_ms=ref_cost))
