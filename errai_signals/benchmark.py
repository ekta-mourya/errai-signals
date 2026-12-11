"""Measured results. Two tests, both scored against a known answer.

1. Injected faults: take a healthy capture, learn the baseline from its first
   half, then inject one fault into one id in the second half and ask for the
   culprit. Truth is the id we touched.
2. Labelled attacks (AutoCAN): the baseline comes from the same vehicle's
   normal capture; the failing run is an attack file. Truth is the set of ids
   that carry attack-labelled frames. The labels are never shown to the ranker.

Every figure is compared with random guessing over the ids in the failing run.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np

from .inject import FAULTS, inject
from .rca import locate
from .windows import Axis, count_healthy_flags, iter_parquet, learn_baseline, memory_source, time_span

BEFORE, AFTER, DETECTION_DELAY = 5.0, 10.0, 2.0
MIN_RATE_HZ = 5.0


def load_all(path, lanes: bool = True, tail: bool = False) -> dict:
    chunks = list(iter_parquet(path, lanes=lanes, tail=tail))
    return {key: (np.concatenate([c[key] for c in chunks]) if key != "data_tail" else [t for c in chunks for t in c[key]]) for key in chunks[0]}


def _random_hit(population: int, truth: int, k: int) -> float:
    """Chance that k ids picked at random from `population` include at least one of `truth` ids."""
    if population <= 0 or truth <= 0:
        return 0.0
    k = min(k, population)
    return 1.0 - math.comb(population - min(truth, population), k) / math.comb(population, k)


def bench_injected(path, trials_per_fault: int = 50, seed: int = 7) -> dict:
    rng = np.random.default_rng(seed)
    capture = load_all(path)
    first, last = float(capture["ts"].min()), float(capture["ts"].max())
    middle = first + 0.5 * (last - first)
    holdout = {k: v[capture["ts"] >= middle] for k, v in capture.items()}
    source = memory_source(capture)
    baseline = learn_baseline(source, first, middle)
    axis = Axis(middle, 1.0, int(math.ceil(last - middle)))
    passing = count_healthy_flags(source, baseline, middle, last + 1e-6)
    holdout_seconds = last - middle
    ids, counts = np.unique(holdout["arb_id"], return_counts=True)
    active = [int(i) for i, c in zip(ids, counts) if i in baseline.mean and c / holdout_seconds >= MIN_RATE_HZ]
    if len(active) < 3 or holdout_seconds < 60:
        return {"capture": Path(path).name, "skipped": "too short or too few active ids"}
    # A fault is only injected where it changes the data, so a log can show it:
    # a payload that never moves in healthy operation cannot be seen to freeze,
    # and a bit that rarely moves cannot be seen to stick.
    eligible_for = {
        "drop": active,
        "rate_halved": active,
        "freeze": [i for i in active if baseline.varies[i] >= 0.5],
        "stuck_bit": [i for i in active if baseline.moving[i] != 0],
    }

    false_flags = sum(passing.counts.values())
    cells = len(passing.counts) * passing.windows
    rows = []
    for fault in FAULTS:
        if not eligible_for[fault]:
            continue
        for _ in range(trials_per_fault):
            arb_id = int(rng.choice(eligible_for[fault]))
            start = middle + rng.uniform(0.1, 0.6) * holdout_seconds
            bit = None
            if fault == "stuck_bit":
                moving = [b for b in range(64) if baseline.moving[arb_id] >> (63 - b) & 1]
                bit = int(rng.choice(moving))
            failing = inject(holdout, fault, arb_id, start, rng, bit)
            result = locate([failing.chunk], baseline, passing, axis, start + DETECTION_DELAY, BEFORE, AFTER)
            ranks = [i + 1 for i, s in enumerate(result.suspects) if s.arb_id == arb_id]
            rows.append(
                {"fault": fault, "rank": ranks[0] if ranks else None, "confidence": result.confidence,
                 "candidates": len(eligible_for[fault]), "active_ids": len(active)}
            )
    return {
        "capture": Path(path).name,
        "ids_in_baseline": len(baseline.mean),
        "active_ids": len(active),
        "eligible_ids": {fault: len(ids_) for fault, ids_ in eligible_for.items()},
        "capture_seconds": round(last - first),
        "healthy_false_flag_rate": round(false_flags / cells, 5) if cells else None,
        "trials": rows,
    }


def summarise(rows: list[dict]) -> dict:
    """Top-k hit rates, each compared with random choice among the ids active in the run."""
    out = {"n": len(rows)}
    if not rows:
        return out
    for k in (1, 3, 5):
        hits = sum(1 for r in rows if r["rank"] is not None and r["rank"] <= k)
        out[f"top{k}"] = round(hits / len(rows), 4)
        out[f"random_top{k}"] = round(float(np.mean([_random_hit(r["active_ids"], 1, k) for r in rows])), 4)
    return out


def bench_attack(attack_path, normal_path) -> dict:
    normal = normal_path if isinstance(normal_path, dict) else load_all(normal_path)
    attack = load_all(attack_path)
    labelled = attack["label"] == 1
    if not labelled.any():
        return {"attack": Path(attack_path).name, "skipped": "no attack-labelled frames"}
    n_first, n_last = float(normal["ts"].min()), float(normal["ts"].max())
    split = n_first + 0.6 * (n_last - n_first)
    source = memory_source(normal)
    baseline = learn_baseline(source, n_first, split)
    passing = count_healthy_flags(source, baseline, split, n_last + 1e-6)

    a_first, a_last = float(attack["ts"].min()), float(attack["ts"].max())
    axis = Axis(a_first, 1.0, int(math.ceil(a_last - a_first)) + 1)
    attack_start = float(attack["ts"][labelled].min())
    result = locate([attack], baseline, passing, axis, attack_start + DETECTION_DELAY, BEFORE, AFTER)
    culprits = {int(i) for i in np.unique(attack["arb_id"][labelled])}
    ids_in_run = int(len(np.unique(attack["arb_id"])))
    ranks = [i + 1 for i, s in enumerate(result.suspects) if s.arb_id in culprits]
    return {
        "attack": Path(attack_path).name,
        "culprit_ids": len(culprits),
        "ids_in_run": ids_in_run,
        "attack_frames": int(labelled.sum()),
        "rank_of_first_culprit": ranks[0] if ranks else None,
        "top_suspect": f"0x{result.suspects[0].arb_id:X}" if result.suspects else None,
        "confidence": result.confidence,
        "random_top1": round(_random_hit(ids_in_run, len(culprits), 1), 4),
        "random_top3": round(_random_hit(ids_in_run, len(culprits), 3), 4),
    }


def run_all(parquet_root: Path, out_path: Path, trials_per_fault: int = 50) -> dict:
    injected = []
    for normal in sorted(parquet_root.glob("AutoCAN/*/*/Normal.parquet")):
        record = bench_injected(normal, trials_per_fault)
        record["vehicle"] = normal.parent.name
        injected.append(record)
    for log in sorted(parquet_root.glob("can_logs/*/*.parquet")):
        if time_span(log)[1] - time_span(log)[0] >= 240:
            record = bench_injected(log, trials_per_fault)
            record["vehicle"] = log.parent.name
            injected.append(record)
    attacks = []
    for normal in sorted(parquet_root.glob("AutoCAN/*/*/Normal.parquet")):
        for attack in sorted(normal.parent.glob("*.parquet")):
            if attack.name == "Normal.parquet":
                continue
            record = bench_attack(attack, normal)
            record["vehicle"] = f"{normal.parent.parent.name}/{normal.parent.name}"
            attacks.append(record)
    output = {"parameters": {"window_s": 1.0, "before_s": BEFORE, "after_s": AFTER, "detection_delay_s": DETECTION_DELAY,
                             "min_rate_hz": MIN_RATE_HZ, "trials_per_fault": trials_per_fault},
              "injected": injected, "attacks": attacks}
    out_path.write_text(json.dumps(output, indent=1))
    return output
