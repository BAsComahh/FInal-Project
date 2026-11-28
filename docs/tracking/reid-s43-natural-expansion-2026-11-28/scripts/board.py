from episodes import *
seen=read(W/'screened.json');ss=read(W/'episodes.json');d=W/'boards';d.mkdir(exist_ok=True)
for it in seen:
 n=it['n'];s=next(x for x in ss if x['sid']==it['sid']);p=R/'outputs/sam3_registration'/s['archive'];j=read(p/'prompts.json');cap=cv2.VideoCapture(j['video']);m=np.array(j['homography']['matrix']);size=tuple(j['image_size']);z=[]
 loc=it['xy'];f=s['f'];start=min(f-12*60,(s['last'] or [f-14*60])[0]);start=max(s['regframe'],f-40*60,start)
 for fr in [start,round((start+f-10*60)/2),f-10*60,f-7*60,f-3*60,f]:
  fr=max(fr,s['regframe']);b=warp(cap,fr,m,size);h,w=b.shape[:2];cv2.circle(b,tuple(loc),26,(255,180,0),2);z.append(tile(b,300,200,str(round(fr/60,2))))
 cap.release()
 cv2.imwrite(str(d/f'{n:02}.jpg'),np.vstack([np.hstack(z[:3]),np.hstack(z[3:])]))
 print(n,flush=True)
