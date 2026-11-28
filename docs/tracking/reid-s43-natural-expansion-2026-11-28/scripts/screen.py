from episodes import *
ids=[('6652',162687),('467f',162790),('6652',163851),('467f',165188),('467f',168922),('ef0a',171576),('ef0a',172084),('467f',188067),('d072',191632),('d072',192124),('683b',192593),('467f',192816),('3531',196687),('d072',198649),('d072',198956),('d072',200397),('683b',210236),('3531',212036),('683b',215851),('88ae',251433),('6b59',258610),('88ae',259279),('88ae',259927),('6b59',266659),('6b59',268599),('88ae',276677),('1afb',281971),('1afb',295352),('88ae',296249)]
if __name__=='__main__':
 out=W/'screen';out.mkdir(exist_ok=True);jobs=read(W/'episodes.json');record=[]
 for eid,(key,f) in enumerate(ids,1):
  s=next(z for z in jobs if z['sid'].startswith(key+'_'+str(f)) and (f!=162790 or z['uid']=='B7.1'));p=R/'outputs/sam3_registration'/s['archive'];j=read(p/'prompts.json')
  i=next(i for i in read(p/'instances.json')['instances'] if i['unit_id']==s['uid']);q=p/i['selection'];sel=read(q);crop=cv2.imread(str(q.parent/sel['mask']),0);im=cv2.imread(str(p/'frame.png'));reg=s['reg'];last=(s['last'] or [s['regframe'],*reg]);x,y=last[1:]
  cap=cv2.VideoCapture(j['video']);m=np.array(j['homography']['matrix']);size=tuple(j['image_size']);tiles=[tile(ROI(im,reg,95),132,116,'Registered')]
  frames=[max(s['regframe'],min(last[0],f-11*60)),f-10*60,f-6*60,f-3*60,f,f+4*60]
  for fr in frames:
   b=warp(cap,fr,m,size);tiles.append(tile(ROI(b,(x,y),165),142,116,str(round(fr/60,1))))
  z=warp(cap,f,m,size);cv2.rectangle(z,(max(x-165,0),max(y-165,0)),(x+165,y+165),(20,230,250),4);tiles.append(tile(z,182,116,'working / ROI'));cap.release()
  band=np.hstack(tiles);hdr=np.full((22,band.shape[1],3),245,np.uint8);cv2.putText(hdr,f'{eid:02d} {s["sid"]}  last XY {x,y}  reg XY {reg}',(3,16),0,.47,(30,30,30),1,cv2.LINE_AA)
  cv2.imwrite(str(out/f'{eid:02}.jpg'),np.vstack([hdr,band]));record.append(dict(n=eid,sid=s['sid'],xy=[x,y],times=frames))
 save(W/'screened.json',record)
 for i in range(0,len(record),5):
  im=np.vstack([cv2.imread(str(out/f"{r['n']:02}.jpg")) for r in record[i:i+5]])
  cv2.imwrite(str(out/f'group{i//5}.jpg'),im)
 print('screen',len(record))
