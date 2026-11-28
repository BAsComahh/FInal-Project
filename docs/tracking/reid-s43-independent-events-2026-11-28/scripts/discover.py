from pathlib import Path
import os,sys,json,cv2,numpy as np,subprocess,hashlib,shutil
from PIL import Image,ImageDraw
R=Path(os.environ['BENCH_REPO']); W=Path(os.environ['BENCH_TMP']);old=R/'docs/tracking/reid-s43-2026-11-28'
def read(f):return json.loads(f.read_text(encoding='utf-8-sig'))
def ar(k):return R/'outputs/sam3_registration'/k
def board(k):
    p=ar(k);j=read(p/'prompts.json');items={}
    for e in read(p/'instances.json')['instances']:
        if e['empty']:continue
        q=p/e['selection']; mask=cv2.imread(str(q.parent/read(q)['mask']),0)>0
        yy,xx=np.where(mask);items[e['unit_id']]=[round(xx.mean()),round(yy.mean()),int(mask.sum())]
    return j,items
def sample(k,second):
    j,_=boards[k];cap=cv2.VideoCapture(j['video']);cap.set(0 if False else cv2.CAP_PROP_POS_FRAMES,round(second*j['fps']));ok,im=cap.read();cap.release();assert ok
    return cv2.warpPerspective(im,np.asarray(j['homography']['matrix']),tuple(j['image_size']))
groups={2700:'frame_5b58dfca4481',3000:'frame_1afbbc55a210',3600:'frame_b4c0967cbde0'}
boards={k:board(k) for k in groups.values()}
if __name__=='__main__':
    (W/'scan').mkdir(exist_ok=True)
    # Freeze only the application modules used, with the archive's existing read-only dependency paths.
    manifest={}
    for sub in ['components','tools']:
        for f in (R/sub).rglob('*.py'):
            key=f.relative_to(R);dst=W/'snapshot'/key;dst.parent.mkdir(parents=True,exist_ok=True);shutil.copyfile(f,dst)
            manifest[key.as_posix()]=hashlib.sha256(dst.read_bytes()).hexdigest()
    (W/'snapshot.json').write_text(json.dumps({'head':subprocess.check_output(['git','rev-parse','HEAD'],cwd=R,text=True).strip(),'sha256':manifest},indent=2))
    for t,k in groups.items():
        j,items=boards[k]
        (W/'scan'/f'{t}_ids.json').write_text(json.dumps(items))
        b=sample(k,t)
        for uid,(x,y,a) in items.items():
            cv2.putText(b,uid,(x-20,y),0,.5,(0,255,255),2)
        cv2.imwrite(str(W/'scan'/f'{t}_ref.jpg'),cv2.resize(b,(945,630)))
        # Real sampled frames, not tracker projections.
        times=list(range(t,t+121,4))
        panels=[]
        for ss in times:
            im=sample(k,ss);p=cv2.resize(im,(300,200))
            cv2.rectangle(p,(0,0),(62,19),(255,255,255),-1);cv2.putText(p,str(ss),(2,15),0,.5,(0,0,0),1)
            panels.append(p)
        panels.extend([np.zeros_like(p)]*((-len(panels))%5))
        cv2.imwrite(str(W/'scan'/f'{t}_scan.jpg'),np.vstack([np.hstack(panels[i:i+5]) for i in range(0,len(panels),5)]))
        print('scan',t,flush=True)
