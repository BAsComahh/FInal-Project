from episodes import *
from itertools import combinations
def get(n):
 it=read(W/'screened.json')[n-1];s=next(i for i in read(W/'episodes.json') if i['sid']==it['sid']);p=R/'outputs/sam3_registration'/s['archive'];pool=W/'pools'/f'{n:02}'
 sealed=read(pool/'sealed.json'); geom=read(pool/'geometry.json')
 ll=list(map(json.loads,(p/'automatic_recovery.jsonl').read_text(encoding='utf-8-sig').splitlines()))
 d=(ll[s['diag_index']].get('diagnostics') or {}) if s['diag_index'] is not None else {}
 fresh={r['unit_id']:{i:v for i,v in zip(r['candidate_ids'],r['scores'])} for r in sealed['rows']}
 return s,pool,geom,d,fresh,ll
def overlap(pool,g,i,j):
 x,y,w,h=g[i];a,b,c,d=g[j];l,t,r,k=max(x,a),max(y,b),min(x+w,a+c),min(y+h,b+d)
 if l>=r or t>=k:return False
 v=cv2.imread(str(pool/f'm{i:03}.png'),0)[t-y:k-y,l-x:r-x];u=cv2.imread(str(pool/f'm{j:03}.png'),0)[t-b:k-b,l-a:r-a]
 return bool(np.any(v&u))
def decision(uid,failed,eligible,features,pool,g,threshold,gt):
 ranking={}
 for u in failed:
  order=sorted(eligible,key=lambda i:-features[u][i])
  ranking[u]=dict(top=order[0] if order else None,score=features[u][order[0]] if order else None,
   gap=features[u][order[0]]-features[u][order[1]] if len(order)>1 else None)
 r=ranking[uid];plaus=[u for u in failed if ranking[u]['score'] is not None and ranking[u]['score']>=threshold]
 conflicts=[u for u in plaus if uid in plaus and u!=uid and overlap(pool,g,r['top'],ranking[u]['top'])]
 accept=r['score'] is not None and r['score']>=threshold and r['gap'] is not None and r['gap']>=.1 and not conflicts
 return dict(**r,conflicts=conflicts,decision=('correct' if r['top'] in gt else 'wrong') if accept else 'review')
if __name__=='__main__':
 rows=[]
 for ns,tr in read(W/'gt_locked.json').items():
  n=int(ns);s,pool,g,d,fe,ll=get(n);uid=s['uid'];elig=d.get('candidate_ids') or [];scores=d.get('scores') or []
  stateok=uid in s['failed'] and set(s['failed'])==set(fe) and s['normal_n']==s['roster_n']
  if set(elig)<=set(fe[uid]) and len(elig)==len(scores) and elig:
   diffs=[abs(fe[uid][i]-score) for i,score in zip(elig,scores)];err=max(diffs);med=float(np.median(diffs))
  else:err=med=None
  gate=(stateok and err is not None and err<2e-5 and s['f']==s['resultframe'] and s['resultphase']=='review' and len(set(elig))==len(elig))
  basis='historical_eligibility' if gate else 'full_pool_substitute'
  cand=elig if gate else list(range(len(g)));failed=s['failed'] if gate else [uid]
  x=dict(n=n,sid=s['sid'],uid=uid,frame=s['f'],source=basis,gt=tr['gt'],gt_eligible=[i for i in tr['gt'] if i in cand],eligible=cand,missing=failed,normal=s['normal'],exact_sequences=s['exact_sequences'],historical_score_error=err,median_score_error=med,historical_eligible=elig,diagnostic_reason=d.get('reason'),historical_result=s['resultphase'],stateok=stateok,raw=len(g),arms={str(q):decision(uid,failed,cand,fe,pool,g,q,tr['gt']) for q in [.85,.70]})
  rows.append(x);print(n,uid,gate,err,med,len(elig),tr['gt'],x['gt_eligible'],[(a['top'],a['decision'],round(a['score'] or 0,3),round(a['gap'] or 0,3)) for a in x['arms'].values()])
 save(W/'comparisons.json',rows)
