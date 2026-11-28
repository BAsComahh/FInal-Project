"""Check corpus, digests, locked labels, eligible-set scores and final tallies with stdlib."""
from collections import Counter
from pathlib import Path
import hashlib,json,struct,sys,zipfile
B=Path(sys.argv[1]) if len(sys.argv)>1 else Path(__file__).resolve().parents[1]
def read(p):return json.loads(p.read_text(encoding='utf-8-sig'))
def dj(z,p):return json.loads(z.read(p).decode('utf-8-sig'))
if (B/'manifest.json').exists():
 for name,h in read(B/'manifest.json').items():
  path=B/name
  content=path.read_bytes()
  # Manifest text hashes use LF so a Windows checkout gives the same result.
  if path.suffix in ('.py','.md','.json','.csv'):content=content.replace(b'\r\n',b'\n')
  assert hashlib.sha256(content).hexdigest()==h,name
rows=read(B/'comparisons.json');truth=read(B/'gt_locked.json');states={x['n']:x for x in read(B/'provenance.json')};ec=read(B/'edge_check.json')
counts={};covered=0;total=0
with zipfile.ZipFile(B/'pools.zip') as z:
 assert z.testzip() is None
 for r in rows:
  n=r['n'];key=f'pools/{n:02}/';sealed=dj(z,key+'sealed.json');geo=dj(z,key+'geometry.json')
  assert len(geo)==r['raw'] and truth[str(n)]['gt']==r['gt']
  assert r['gt_eligible']==[i for i in r['gt'] if i in r['eligible']]
  for i,(_,_,w,h) in enumerate(geo):
   raw=z.read(key+f'm{i:03}.png');assert struct.unpack('>II',raw[16:24])==(w,h)
  feats={a['unit_id']:dict(zip(a['candidate_ids'],a['scores'])) for a in sealed['rows']}
  if r['source']=='historical_eligibility':
   covered+=1;total+=len(geo)
   st=states[n];assert st['search']['observation']['frame_index']==r['frame']==st['result']['observation']['frame_index']
   assert st['state'][0]['kind']=='observation' and st['result']['phase']=='review'
   assert sorted(u for u,s in st['state'][0]['status'].items() if s=='failed')==sorted(r['missing'])
   out=st['result']['diagnostics'];assert set(out['candidate_ids'])==set(r['eligible'])
   assert max(abs(feats[r['uid']][i]-v) for i,v in zip(out['candidate_ids'],out['scores']))<2e-5
  for q,a in r['arms'].items():
   sc=feats[r['uid']];order=sorted(r['eligible'],key=lambda i:-sc[i]);i,j=order[:2]
   assert i==a['top'] and abs(sc[i]-a['score'])<1e-7 and abs(sc[i]-sc[j]-a['gap'])<1e-7
   ok=a['score']>=float(q) and a['gap']>=.10 and not a['conflicts'];out=('correct' if i in r['gt'] else 'wrong') if ok else 'review';assert out==a['decision']
   counts.setdefault((r['source'],q),Counter())[out]+=1
assert covered==20 and total==1231 and len(rows)==21
assert counts['historical_eligibility','0.7']==Counter(correct=5,review=15)
assert counts['historical_eligibility','0.85']==Counter(review=20)
assert counts['full_pool_substitute','0.7']==counts['full_pool_substitute','0.85']==Counter(correct=1)
assert [r['n'] for r in ec if r['arms']]==[2,4,5]
assert all(a['decision']=='review' for r in ec for a in r['arms'].values())
assert sum(not r['gt'] for r in rows if r['source']=='historical_eligibility')==3
assert sum(bool(r['gt']) and not r['gt_eligible'] for r in rows if r['source']=='historical_eligibility')==6
with zipfile.ZipFile(B/'frozen_source.zip') as z:
 for file,d in read(B/'snapshot.json').items():assert hashlib.sha256(z.read(file)).hexdigest()==d
print('Verified 21 event decisions for both arms, 20 historical eligible pools, 3 matching fresh triggers, 1,231 historical raw masks, and frozen source digests.')
