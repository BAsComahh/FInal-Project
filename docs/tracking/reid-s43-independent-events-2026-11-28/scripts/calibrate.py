from pathlib import Path
import os,json,itertools
W=Path(os.environ['BENCH_TMP']);R=Path(os.environ['BENCH_REPO'])
old=R/'docs/tracking/reid-s43-2026-11-28';sc=json.loads((old/'scores.json').read_text());gt=json.loads((old/'gt_locked.json').read_text())
rows={};pol={}
for a in ['CLS','CLS-axis']:
    v=[]
    # All views of the single old A1 turn have total weight 1. The static A8 controls also have total weight 1.
    for j,us,wt in [(j,['A1'],.25) for j in ['900','1800','12600','17940']]+[('180060',[f'A8.{n}' for n in range(1,6)],.2)]:
        for u in us:
            correct=gt[j][u]['id'];scores=sc[j][a][u];order=sorted(range(len(scores)),key=lambda i:-scores[i])
            v.append([j,u,'present',order[0]==correct,scores[order[0]],scores[order[0]]-scores[order[1]],wt])
    for j,u in [('17940','A1'),('180060','A8.2')]:
        correct=gt[j][u]['id'];scores=sc[j][a][u];order=sorted((i for i in range(len(scores)) if i!=correct),key=lambda i:-scores[i])
        v.append([j,u,'removed',False,scores[order[0]],scores[order[0]]-scores[order[1]],1])
    opts=[]
    for sim,margin in itertools.product([.6,.65,.7,.75,.8,.85,.9,.95],[.025,.05,.075,.1,.125,.15,.175,.2,.225,.25]):
        accepted=[x for x in v if x[4]>=sim and x[5]>=margin]
        if not any(not x[3] for x in accepted):
            opts.append((round(sum(x[-1] for x in accepted),4),sim,margin))
    best=max(opts);pol[a]={'score':best[1],'margin':best[2],'development_weighted_correct':best[0]}
    rows[a]=v
p={'training_source':'docs/tracking/reid-s43-2026-11-28/scores.json','training':rows,'criteria':pol,'tie_break':'zero incorrect on development, max weighted correct, then highest score cutoff, then highest margin','conservative':'both independent gates accept same ID','primary':'one after-clear observation fixed per event; during-hand observation is a separate counterfactual timing. Never combine as two independent events.'}
(W/'policy_locked.json').write_text(json.dumps(p,indent=2))
print(pol)
