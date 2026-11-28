from episodes import *
from screen import ids
ss=read(W/'episodes.json')
for n,frs in {4:[2740,2741,2742,2743,2743.5,2744,2744.5,2745,2746,2747],7:[2855.5,2856,2856.5,2857,2857.5,2858],20:[4155,4156,4157,4158,4159,4160,4162,4164,4166,4168],23:[4318,4319,4320,4321,4322,4323,4324,4325,4326,4327]}.items():
 key,f=ids[n-1];s=next(q for q in ss if q['sid'].startswith(key+'_'+str(f)));p=R/'outputs/sam3_registration'/s['archive'];j=read(p/'prompts.json');cap=cv2.VideoCapture(j['video']);m=np.asarray(j['homography']['matrix']);size=tuple(j['image_size']);tt=[]
 for t in frs:
  b=warp(cap,round(t*60),m,size);h,w=b.shape[:2]
  if n==4:b=b[:round(.5*h),:round(w*.68)]
  if n==23:b=b[round(.24*h):round(.84*h),:round(.3*w)]
  if n==20:b=b[round(.32*h):round(.81*h),round(.30*w):round(.66*w)]
  tt.append(tile(b,184,149,str(t)))
 tt.extend([np.zeros_like(tt[0])]*((-len(tt))%5));cv2.imwrite(str(W/'review'/f'trace{n}.jpg'),np.vstack([np.hstack(tt[i:i+5]) for i in range(0,len(tt),5)]))
 cap.release()
for n,x,y in [(4,31,30),(23,10,139)]:
 pref=W/'pools'/f'{n:02}';b=cv2.imread(str(pref/'working.jpg'));h,w=b.shape[:2];xy=[x*w/300,y*h/200];tt=[tile(ROI(b,xy,85),150,145,'real frame')]
 for k,(a,c,ww,hh) in enumerate(read(pref/'geometry.json')):
  if not a-35<=xy[0]<=a+ww+35 or not c-35<=xy[1]<=c+hh+35:continue
  m=cv2.imread(str(pref/f'm{k:03}.png'),0);cnt,_=cv2.findContours(m,cv2.RETR_EXTERNAL,cv2.CHAIN_APPROX_SIMPLE,offset=(a,c));z=b.copy();cv2.drawContours(z,cnt,-1,(0,255,0),2);tt.append(tile(ROI(z,xy,85),150,145,f'#{k}'))
 cv2.imwrite(str(W/'review'/f'contours{n}.jpg'),np.hstack(tt))
