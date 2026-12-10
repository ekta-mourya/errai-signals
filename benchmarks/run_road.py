"""Score Errai on the ORNL ROAD attack captures. Nothing in the method was tuned on these files.

Usage: python benchmarks/run_road.py <parquet_dir> <out.json>

Protocol A: baseline from ONE healthy capture (the first attack-free file). The first 60 % is learned, the rest counts healthy windows.
Protocol B: baseline from ALL healthy captures placed one after another (different drives); the first 60 % is learned, the later
            drives count healthy windows. B was designed after seeing A's result, on the same attack files, so it is not a held-out test.
"""
import json
import re
import sys
from pathlib import Path

import numpy as np

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from errai_signals.benchmark import bench_attack, load_all  # noqa: E402

root, out = Path(sys.argv[1]), Path(sys.argv[2])
healthy_files = sorted(p for p in root.glob("*.parquet") if "attack-free" in p.name)
attack_files = sorted(p for p in root.glob("*.parquet") if "attack-free" not in p.name)

single = load_all(healthy_files[0])
parts, cursor = [], 0.0
for path in healthy_files:
    frames = load_all(path)
    shift = cursor - float(frames["ts"].min())
    frames = dict(frames, ts=frames["ts"] + shift)
    cursor = float(frames["ts"].max()) + 60.0
    parts.append(frames)
combined = {key: np.concatenate([p[key] for p in parts]) for key in parts[0]}
print(f"healthy: single={healthy_files[0].name}; combined={len(healthy_files)} captures, {len(combined['ts'])} frames", flush=True)

records = []
for path in attack_files:
    row = {"file": path.stem, "family": re.sub(r"-\d+$", "", re.sub(r"__[0-9a-f]{6}$", "", path.stem))}
    for name, baseline in (("A", single), ("B", combined)):
        result = bench_attack(path, baseline)
        row[name] = {k: result.get(k) for k in ("culprit_ids", "attack_frames", "rank_of_first_culprit", "top_suspect", "confidence", "random_top1", "random_top3", "skipped")}
    records.append(row)
    print(row["file"], row["A"].get("rank_of_first_culprit"), row["B"].get("rank_of_first_culprit"), flush=True)
    out.write_text(json.dumps(records, indent=1))  # written after every file so a stopped run keeps its results
print("done", len(records), flush=True)
