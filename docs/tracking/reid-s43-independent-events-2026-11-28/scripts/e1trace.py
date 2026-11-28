from discover import *
k=groups[2700];tt=[2709,2709.25,2709.5,2709.75,2710,2710.25,2712,2716,2720,2720.25,2720.5,2720.75,2721,2721.25,2722,2725]
p=[]
for s in tt:
 img=cv2.resize(sample(k,s),(325,217));cv2.putText(img,str(s),(1,16),0,.5,(0,0,255),2);p.append(img)
cv2.imwrite(str(W/'scan'/'E1trace.jpg'),np.vstack([np.hstack(p[i:i+4]) for i in range(0,len(p),4)]))
