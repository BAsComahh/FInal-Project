from inventory import *
for k in ['6652','ef0a','467f','d072']:
 p=next((R/'outputs/sam3_registration').glob('frame_'+k+'*'));j=read(p/'prompts.json')
 print(k,[(n,j.get(n)) for n in ['tracking_backend','tracker_model','model','restored_from']])
for v in read(W/'provenance.json'):
 if len(v['state'])>1:print(v['n'],[(r['kind'],r['seq'],[(u,t) for u,t in r['status'].items() if t=='failed']) for r in v['state']])
