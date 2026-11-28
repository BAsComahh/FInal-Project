from blind import *
from PIL import ImageOps
from zipfile import ZipFile
from statistics import median
from collections import defaultdict
ev=read(W/'events_final.json');rows=read(W/'rows.json');g=read(W/'gt_locked.json');(W/'audits').mkdir(exist_ok=True)
for tag in ['E2_primary','E4_primary','E7_during','E1_offboard']:
 e,stage=tag.split('_');k,u,obs=ev[e];t=next(v[0] for v in obs if v[-1]==stage);f=frame(k,t);mm=maskmeta(f)
 cols=Image.new('RGB',(630,315),(243,243,243));b=Image.open(f/'working.png').convert('RGB');b.thumbnail((420,282));d=ImageDraw.Draw(b);scalex=b.width/300;scaley=b.height/200
 ids=[]
 for r in rows:
  if r['sample']==tag and r['mode']=='natural':
   ids.extend([r['top'],r['second']])
 ids=list(dict.fromkeys(ids+g[tag]['accepted']+g[tag]['fragment_only']))
 for i in ids:
  _,_,(x,y,x0,y0,x1,y1)=mm[i];d.rectangle([x0*scalex,y0*scaley,x1*scalex,y1*scaley],outline='#00e5ff',width=2);d.text((x0*scalex,y0*scaley-10),str(i),fill='red',stroke_width=1,stroke_fill='white')
 cols.paste(b,(0,21));dr=ImageDraw.Draw(cols);dr.text((2,2),f'{u}  {t:.3f}s  {tag}',fill='black')
 for z,i in enumerate(ids):
  tile=Image.open(f/f'cutout_{i:03d}.png').convert('RGBA');tile.thumbnail((87,69));px=422+z%2*102;py=z//2*99;dr.text((px,py),f'#{i}',fill='black');cols.paste(tile,(px,py+17),tile)
 cols.save(W/'audits'/f'{tag}.jpg')
tms=read(W/'timings.json');st={}
for a in ['CLS','CLS-axis','agreement']:
 by={}
 for tag in g:
  ll=[v for v in tms if v['sample']==tag];sam=ll[0]['cli_sam_s'];decode=ll[0]['decode_s']
  loc=median([v['local_ms'] for v in ll if v['arm']==a]) if a!='agreement' else sum(median([v['local_ms'] for v in ll if v['arm']==b]) for b in ['CLS','CLS-axis'])
  by[tag]=[loc,sam,decode,loc/1000+sam+decode]
 st[a]={'median':np.median(list(by.values()),axis=0).tolist(),'per_sample':by}
print('medians',[(a,v['median']) for a,v in st.items()]);(W/'latency.json').write_text(json.dumps(st,indent=2))
with ZipFile(W/'bundle/inputs.zip') as zz:
 for k in groups:
  r=json.loads(zz.read(f'cli/{k}/results.json'));fp=json.loads(zz.read(f'cli/{k}/input_fingerprints.json'))
  print(k,r['input_references_unchanged'],fp['video_sha256'],r['source_url'],len(r['frames']),r['timings_seconds'])
 print('registered inputs', [n for n in zz.namelist() if n.startswith('references/') and 'selection' not in n][:24])
print('samples=',sum(x['n'] for x in rows if x['arm']=='CLS' and x['mode']=='natural'))
