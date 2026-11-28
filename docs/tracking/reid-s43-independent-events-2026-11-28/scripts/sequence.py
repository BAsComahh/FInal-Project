from discover import *
# ROIs specified on 300 x 200 overview canvas, timestamps seconds from full-video start.
plan={'E1':(2700,(36,116,174,190),[2706,2708,2709,2710,2711,2712,2714,2716,2718,2720,2721,2722,2723,2724,2725,2726,2728]),
'E2':(3000,(258,16,300,114),[3000,3002,3004,3005,3006,3007,3008,3009,3010,3011,3012,3013,3014,3015,3016]),
'E3':(3600,(90,115,164,166),[3615,3616,3617,3618,3619,3620,3621,3622,3623,3624,3625,3626,3627,3628,3630,3632,3648]),
'E4':(3600,(209,132,294,183),[3694,3696,3698,3700,3702,3703,3704,3706,3708,3710,3712,3713,3714,3715,3716,3718,3720]),
'E5':(3600,(17,132,74,185),[3654,3656,3658,3660,3661,3662,3663,3664,3665,3666,3667,3668,3670]),
'E6':(2700,(159,144,214,183),[2750,2752,2754,2755,2756,2757,2758,2759,2760,2761,2762,2763,2764,2765,2766,2768])}
if __name__=='__main__':
 for name,(t,roi,times) in plan.items():
    k=groups[t];tiles=[]
    for s in times:
        b=sample(k,s);h,w=b.shape[:2];x,y,x1,y1=roi
        crop=b[round(y*h/200):round(y1*h/200),round(x*w/300):round(x1*w/300)]
        scale=min(248/crop.shape[1],150/crop.shape[0]);z=cv2.resize(crop,None,fx=scale,fy=scale)
        card=np.full((172,250,3),245,np.uint8);card[20:20+z.shape[0],:z.shape[1]]=z
        cv2.putText(card,str(s),(2,16),0,.48,(0,0,0),1);tiles.append(card)
    tiles.extend([np.zeros_like(card)]*((-len(tiles))%5))
    cv2.imwrite(str(W/'scan'/f'{name}_sequence.jpg'),np.vstack([np.hstack(tiles[i:i+5]) for i in range(0,len(tiles),5)]))
    print(name)
