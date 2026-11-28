from episodes import *
xy={1:(242,154),2:(284,23),3:(177,75),4:(30,30),5:(169,168),6:(108,168),7:(251,164),8:(175,84),9:(126,80),10:(135,23),11:(117,95),12:(137,95),14:(17,95),15:(11,80),17:(12,146),19:(168,152),20:(179,124),21:(58,145),22:(32,134),23:(10,139),26:(137,121),27:(97,51),28:(235,140)}
screen=read(W/'screened.json');jobs=read(W/'episodes.json')
if __name__=='__main__':
 d=W/'review';d.mkdir(exist_ok=True);cc=[]
 for n,(x,y) in xy.items():
  s=next(q for q in jobs if q['sid']==screen[n-1]['sid']);p=R/'outputs/sam3_registration'/s['archive']
  if not (W/'pools'/f'{n:02}'/'geometry.json').exists():continue
  i=next(i for i in read(p/'instances.json')['instances'] if i['unit_id']==s['uid'])
  q=p/i['selection'];info=read(q);a=cv2.imread(str(q.parent/info['mask']),0);im=cv2.imread(str(p/'frame.png'));im[a==0]=185;x0,y0,ww,hh=cv2.boundingRect(a)
  pref=W/'pools'/f'{n:02}';b=cv2.imread(str(pref/'working.jpg'));h,w=b.shape[:2];pos=np.array([x*w/300,y*h/200]);ge=read(pref/'geometry.json');tiles=[tile(im[y0:y0+hh,x0:x0+ww],98,86,'ref '+s['uid']),tile(ROI(b,pos,100),138,86,'region')]
  for k,(a0,b0,sw,sh) in enumerate(ge):
   if not (a0-20<=pos[0]<=a0+sw+20 and b0-20<=pos[1]<=b0+sh+20):continue
   m=cv2.imread(str(pref/f'm{k:03}.png'),0);z=b[b0:b0+sh,a0:a0+sw].copy();z[m==0]=185
   tiles.append(tile(z,98,86,'#'+str(k)))
  row=np.hstack(tiles);fr=np.full((127,max(row.shape[1],950),3),240,np.uint8);fr[22:,:row.shape[1]]=row
  cv2.putText(fr,f'{n:02} {s["uid"]} target position / unsorted masks',(2,16),0,.5,(0,0,0),1);cv2.imwrite(str(d/f'{n:02}.jpg'),fr)
  cc.append((n,fr))
 for ix in range(0,len(cc),6):
  ls=cc[ix:ix+6];ww=max(z.shape[1] for n,z in ls);cv2.imwrite(str(d/f'g{ix//6}.jpg'),np.vstack([cv2.copyMakeBorder(z,0,0,0,ww-z.shape[1],cv2.BORDER_CONSTANT,value=(240,240,240)) for n,z in ls]))
 print(len(cc))
