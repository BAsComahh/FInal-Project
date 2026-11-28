from inventory import *
for key in ['467f','88ae','6b59','ef0a','1afb','3531','683b','d072']:
 p=next((R/'outputs/sam3_registration').glob('frame_'+key+'*'));db=sqlite3.connect((p/'history.sqlite3').as_uri()+'?mode=ro&immutable=1',uri=True)
 rr=[json.loads(v) for (v,) in db.execute('select payload from observations order by sequence')]
 print(key,len({j.get('observation_frame_index') for j in rr}),[(r.get('observation_frame_index'),r['kind']) for r in rr if r['kind'] not in ['tracking_gap','registration','observation']][:9])
