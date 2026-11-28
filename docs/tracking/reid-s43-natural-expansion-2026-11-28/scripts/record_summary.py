from inventory import *
cc=read(W/'comparisons.json');ep=read(W/'episodes.json');gt=read(W/'gt_locked.json');print('jobs',len(ep),'ar',len({s['archive'] for s in ep}),'states',len(cc),'candidates',[sum(x['raw'] for x in cc),sum(x['raw'] for x in cc if x['source']=='historical_eligibility')]);print('deltas')
for x in cc:
 if x['arms']['0.85']['decision']!=x['arms']['0.7']['decision']:print(x['n'],x['uid'],x['frame']/60,x['arms']['0.7'])
print('residue',[(x['n'],x['uid']) for x in cc if x['gt'] and not x['gt_eligible']]);print('natural misses',[x['n'] for x in cc if not x['gt']])
print('hist multi',sum(len(x['missing'])>1 for x in cc if x['source']=='historical_eligibility'))
print('conflicts',[(r['n'],q,a['conflicts']) for r in cc for q,a in r['arms'].items() if a['conflicts']])
