"""CPU check of the current single-ID Live decision function with archived real vectors and masks.
Usage: python -B verify_live_gate.py <project-root>
"""
import csv
import io
import json
from pathlib import Path
import sys
from zipfile import ZipFile
import cv2
import numpy as np
repo = Path(sys.argv[1]).resolve()
out = Path(__file__).resolve().parent
held = repo/"docs/tracking/reid-s43-independent-events-2026-11-28"
sys.path[:0] = [str(repo),str(repo/"outputs/tracking_dependencies")]
from components.tracking.automatic_recovery import decide_matches
events = json.loads((held/"events_final.json").read_text())
with (out/"decisions.csv").open(encoding="utf-8-sig") as stream:
    rows = list(csv.DictReader(stream))
tested = 0
with ZipFile(held/"inputs.zip") as z:
    for e,(registration,unit,observations) in events.items():
        prefix = f"cli/{registration}/"
        with np.load(io.BytesIO(z.read(prefix+"reference_features.npz"))) as refs:
            vector = refs["features"][[refs["unit_ids"].tolist().index(unit)]]
        for t,_,_,phase in observations:
            folder = prefix+f"frame_{round(t*60):06d}/"
            with np.load(io.BytesIO(z.read(folder+"candidate_features.npz"))) as can:
                features = can["features"]
            masks = np.stack([cv2.imdecode(np.frombuffer(z.read(folder+f"mask_{i:03d}.png"),np.uint8),0)!=0 for i in range(len(features))])
            occupied = np.zeros(masks.shape[1:],bool)
            local = [r for r in rows if r["sample"]==e+"_"+phase and r["arm"]=="CLS"]
            for row in local:
                removed = {int(s) for s in row["removed_ids"].split()}
                idx = [i for i in range(len(features)) if i not in removed]
                decision = decide_matches([unit],vector,features[idx],masks[idx],occupied,
                                      similarity=float(row["similarity_min"]),margin=float(row["margin_min"]))[0]
                assert idx[decision["candidate_id"]]==int(row["top"])
                assert abs(decision["scores"][0]-float(row["score"]))<2e-6
                assert abs(decision["top_two_margin"]-float(row["gap"]))<2e-6
                assert decision["automatic"]==(row["decision"]!="review")
                tested += 1
assert tested==68
print(f"Verified {tested} original-CLS gate calls on CPU with real stored reference features, candidate features and masks, one Missing ID, zero occupied pixels, no writeback.")
