from discover import *
ev=read(W/'events_locked.json')
# Points and bounds are in 300x200 overview units. Distractors are localized without looking at any rank.
others={'E2':('B7.1',16,26),'E3':('A8.5',251,166),'E4':('A8.4',144,137),'E5':('A10.1',244,154),'E7':('B9.2',12,41)}
def frame(k,t):
 return next((W/'snapshot'/'outputs'/str(k)).glob(f'run_*/frame_{round(t*60):06}'))
def maskmeta(f):
 out=[]
 for i,p in enumerate(sorted(f.glob('mask_*.png'))):
  a=cv2.imread(str(p),0);h,w=a.shape;x,y,b,d=cv2.boundingRect(a);out.append((i,a,((x+b/2)*300/w,(y+d/2)*200/h,x*300/w,y*200/h,(x+b)*300/w,(y+d)*200/h)))
 return out
def inspect(f,x,y,r):
 b=cv2.imread(str(f/'working.png'));h,w=b.shape[:2];items=maskmeta(f);sub=[]
 for i,a,(cx,cy,x0,y0,x1,y1) in items:
  if x0 <=x+r and x1>=x-r and y0<=y+r and y1>=y-r: sub.append((i,a,(cx,cy,x0,y0,x1,y1)))
 xa,xb=round(max(0,x-29)*w/300),round(min(300,x+29)*w/300);ya,yb=round(max(0,y-21)*h/200),round(min(200,y+21)*h/200)
 cols=[]
 for i,a,box in [(-1,None,None)]+sub:
  z=b.copy()
  if a is not None:
   cnt,_=cv2.findContours(a,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE);cv2.drawContours(z,cnt,-1,(80,255,40),2)
  crop=z[ya:yb,xa:xb];z=cv2.resize(crop,(185,135));card=np.full((158,185,3),245,np.uint8);card[22:157]=z;cv2.putText(card,'frame' if i<0 else '#'+str(i),(2,16),0,.5,(0,0,0),1);cols.append(card)
 return cols,[[i,*[round(v,2) for v in box]] for i,a,box in sub]
if __name__=='__main__':
 (W/'blind').mkdir(exist_ok=True);manifest={}
 for e,(k,u,obs) in ev.items():
  for t,x,y,stage in obs:
   try:f=frame(k,t)
   except StopIteration:continue
   if not (f/'results.json').exists(): continue
   tag=f'{e}_{stage}';v={};rr=[]
   for kind,ox,oy in [('target',x,y),('distractor',*others[e][1:])]:
    cols,meta=inspect(f,ox,oy,7 if kind=='target' else 3)
    v[kind]=meta
    for p in range(0,len(cols),6):
     vcols=cols[p:p+6];vcols.extend([np.full_like(cols[0],244)]*(6-len(vcols)));rr.append(np.hstack(vcols))
   cv2.imwrite(str(W/'blind'/f'{tag}.jpg'),np.vstack(rr))
   manifest[tag]=v
 (W/'blind'/'geometry.json').write_text(json.dumps(manifest,indent=1))
 print(list(manifest))
