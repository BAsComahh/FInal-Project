from discover import *
k=groups[2700];p=[]
for fr in range(162580,162608,2):
 s=fr/60;im=sample(k,s);h,w=im.shape[:2];z=cv2.resize(im[round(h*.61):,round(w*.36):round(w*.63)],(210,200));cv2.putText(z,f'{s:.3f}',(0,15),0,.45,(0,0,255),1);p.append(z)
p.extend([np.ones_like(p[0])*235]*((-len(p))%5));cv2.imwrite(str(W/'scan'/'E1fine.jpg'),np.vstack([np.hstack(p[i:i+5]) for i in range(0,len(p),5)]))
