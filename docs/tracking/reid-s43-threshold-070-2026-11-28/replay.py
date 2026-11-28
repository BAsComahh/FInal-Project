"""Replay §4.3 thresholds from locked scores. No model or accelerator required.
Usage: python replay.py --project <checkout> --out <new directory>
"""
import argparse
import csv
import hashlib
import json
from collections import Counter
from pathlib import Path
import shutil

def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))

def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()

def save_csv(path, rows):
    with path.open("x", newline="", encoding="utf-8-sig") as stream:
        writer = csv.DictWriter(stream, fieldnames=rows[0])
        writer.writeheader()
        writer.writerows(rows)

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--project", required=True, type=Path)
parser.add_argument("--out", required=True, type=Path)
args = parser.parse_args()
project = args.project.resolve()
root = project / "docs/tracking"
held = root / "reid-s43-independent-events-2026-11-28"
old = root / "reid-s43-2026-11-28"
scores, truth = read(held/"scores.json"), read(held/"gt_locked.json")
events = read(held/"events_final.json")
baseline = read(held/"rows.json")
assert len(baseline) == 34
old_scores, old_truth = read(old/"scores.json"), read(old/"gt_locked.json")
arms = ["CLS", "CLS-axis"]
sets = [("old_offline", .90, .075), ("new_offline", .70, .075),
        ("live_numbers_only", .85, .10), ("lower_live_similarity_only", .70, .10)]
ledger = []
manifest = {}
for path in [held/n for n in ["scores.json", "gt_locked.json", "events_final.json", "rows.json", "decisions.csv", "policy_locked.json"]]:
    h = digest(path)
    assert h == read(held/"manifest.json")[path.name]
    manifest[str(path.relative_to(project))] = h
for path in [old/"scores.json", old/"gt_locked.json", old/"missing_control.csv",
             project/"application/config.py", project/"application/automatic_recovery.py",
             project/"application/task_worker.py", project/"components/tracking/automatic_recovery.py",
             project/"components/tracking/recovery.py"]:
    manifest[str(path.relative_to(project))] = digest(path)
configs = (project/"application/config.py").read_text(encoding="utf-8")
assert "AUTO_RECOVERY_SIMILARITY = 0.85" in configs and "AUTO_RECOVERY_MARGIN = 0.10" in configs
prior = {(r["sample"], r["mode"], r["arm"]):r for r in baseline}
old_controls = {(r["job"], r["unit"], r["arm"]):r for r in csv.DictReader((old/"missing_control.csv").open(encoding="utf-8-sig"))}
old_agreement = {(r["sample"],r["mode"]):r["agreement"] for r in csv.DictReader((held/"decisions.csv").open(encoding="utf-8-sig"))}

def replay(sample, unit, seconds, group, mode, features, targets, excluded, old_job=None):
    for policy, sim, margin in sets:
        evaluated = []
        for arm in arms:
            if policy in {"live_numbers_only","lower_live_similarity_only"} and arm != "CLS":
                continue
            sc = features[arm]
            order = sorted((i for i in range(len(sc)) if i not in excluded), key=lambda i: -sc[i])
            top, second = order[:2]
            peak, gap = sc[top], sc[top] - sc[second]
            accepted = peak >= sim and gap >= margin
            decision = ("correct" if top in targets else "wrong") if accepted else "review"
            row = dict(group=group, sample=sample, time=seconds, unit=unit, pool=mode,
                       removed_ids=" ".join(map(str,excluded)), gt=" ".join(map(str,targets)),
                       n=len(order), policy=policy, similarity_min=sim, margin_min=margin, arm=arm,
                       top=top, second=second, score=peak, second_score=sc[second], gap=gap,
                       accepted_id=(top if accepted else ""), decision=decision)
            if policy == "old_offline":
                if old_job is None:
                    ref = prior[sample, mode, arm]
                    assert (top,second,decision) == (ref["top"],ref["second"],ref["decision"])
                    assert abs(peak-ref["score"])<1e-7 and abs(gap-ref["gap"])<1e-7
                else:
                    ref = old_controls[old_job,unit,arm]
                    assert (top,second)==(int(ref["top"]),int(ref["second"]))
                    assert abs(peak-float(ref["top_score"]))<1e-7 and abs(gap-float(ref["margin"]))<1e-7
            ledger.append(row)
            evaluated.append(row)
        if len(evaluated)==2:
            a,b=evaluated
            agree=a["accepted_id"]!="" and a["accepted_id"]==b["accepted_id"]
            row=dict(a,arm="agreement",top="",second="",score="",second_score="",gap="",
                     accepted_id=a["top"] if agree else "",decision=a["decision"] if agree else "review")
            if policy=="old_offline" and old_job is None:
                assert old_agreement[sample,mode]==row["decision"]
            ledger.append(row)

for event, (_,uid,obs) in events.items():
    for t,x,y,stage in obs:
        sample=event+"_"+stage
        ids=truth[sample]["accepted"]
        replay(sample,uid,t,stage,"natural",scores[sample],ids,[])
        if stage=="primary":
            replay(sample,uid,t,"removed_primary","removed",scores[sample],[],ids)
for job,uid in [("17940","A1"),("180060","A8.2")]:
    replay("old_"+job+"_"+uid,uid,int(job)/60,"old_removed","removed",
           {a:old_scores[job][a][uid] for a in arms},[],[old_truth[job][uid]["id"]],job)

def key(r):
    return r["sample"],r["pool"],r["arm"]
comparisons = []
for before, after in [("old_offline","new_offline"),("live_numbers_only","lower_live_similarity_only")]:
    base={key(r):r for r in ledger if r["policy"]==before}
    for v in ledger:
        if v["policy"]!=after:continue
        a=base[key(v)]
        if a["decision"]==v["decision"]:continue
        assert a["decision"]=="review"
        comparisons.append(dict(comparison=before+" -> "+after,group=v["group"],sample=v["sample"],
                                unit=v["unit"],seconds=v["time"],arm=v["arm"],new=v["decision"],
                                accepted_id=v["accepted_id"],score=v["score"],gap=v["gap"]))
counts = []
for grp in ["primary","during","later","offboard","removed_primary","old_removed"]:
    for policy, _, _ in sets:
        for arm in [*arms,"agreement"]:
            votes=Counter(r["decision"] for r in ledger if (r["group"],r["policy"],r["arm"])==(grp,policy,arm))
            if votes:
                counts.append(dict(group=grp,policy=policy,arm=arm,n=sum(votes.values()),
                                   correct=votes["correct"],wrong=votes["wrong"],review=votes["review"]))
out=args.out.resolve()
assert len(ledger)==152 and len(counts)==48
out.mkdir(parents=True,exist_ok=False)
for n,v in [("decisions",ledger),("by_group",counts),("new_accepts",comparisons)]:
    save_csv(out/(n+".csv"),v)
(out/"sources.json").write_text(json.dumps(manifest,indent=2),encoding="utf-8")
shutil.copy2(Path(__file__),out/"replay.py")
for r in counts:
    if r["policy"]=="new_offline": print(*r.values())
for r in comparisons:print(*r.values())
