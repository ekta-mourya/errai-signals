"""Held-out test on the ORNL ROAD dataset (raw candump .log files). Protocol fixed on 10 Dec 2026, before any run.

Nothing in Errai Signals was designed or tuned on ORNL ROAD. (The 7 Dec "ROAD" figures came from a different
142-capture set; see docs/RESULTS.md.) This script is run once per code version and its output is published as is.

Usage, from the repository root:

    PYTHONPATH=. python benchmarks/run_road_ornl.py <road_dir> <work_dir> results/road_ornl.json

<road_dir> is the unzipped ROAD folder (it holds ambient/, attacks/ and attacks/capture_metadata.json).
<work_dir> receives the Parquet files; ingest is skipped for files already converted.

Protocol
- Failing runs: every capture in attacks/. Truth is `injection_id` from capture_metadata.json.
  Skipped, and listed in the output: captures whose `injection_id` is null (the accelerator attacks inject no
  message) or is not a hexadecimal id (fuzzing injects random ids), and captures with no `injection_interval`.
- Injection start: first frame of the capture + injection_interval[0] seconds (taken as an absolute time if it
  is larger than 1e6). Failure noticed 2 s after the start. Failing windows 5 s before to 10 s after that.
- Healthy baselines, chosen in advance:
    single: the longest capture in ambient/ (by duration), first 60 % learned, last 40 % healthy windows;
    pooled: every capture in ambient/ placed one after another, same 60/40 split.
- Each baseline is scored with self-reference off (the method of 7 Dec) and on (82d940c).
  The headline is `single` with self-reference on: one healthy log, as a customer would have.
- Score: rank of the injected id among the suspects (miss if not in the first ten).
  Random: 1 / (ids in the capture) for first place, min(1, 3 / ids) for the top 3.
"""

import json
import math
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import numpy as np  # noqa: E402

from errai_signals.benchmark import AFTER, BEFORE, DETECTION_DELAY, load_all  # noqa: E402
from errai_signals.ingest import ingest_many  # noqa: E402
from errai_signals.rca import locate  # noqa: E402
from errai_signals.windows import Axis, count_healthy_flags, learn_baseline, memory_source, time_span  # noqa: E402

LEARN_SHARE = 0.6


def convert(logs: list[Path], out: Path) -> list[Path]:
    todo = [p for p in logs if not (out / f"{p.stem}.parquet").exists()]
    if todo:
        print(f"ingesting {len(todo)} logs into {out} ...", flush=True)
        ingest_many(todo, out, workers=2)
    return [out / f"{p.stem}.parquet" for p in logs]


def parse_id(value) -> int | None:
    if value is None:
        return None
    try:
        return int(str(value), 16)
    except ValueError:
        return None


def prepare(frames: dict) -> tuple:
    first, last = float(frames["ts"].min()), float(frames["ts"].max())
    split = first + LEARN_SHARE * (last - first)
    source = memory_source(frames)
    baseline = learn_baseline(source, first, split)
    passing = count_healthy_flags(source, baseline, split, last + 1e-6)
    return baseline, passing


def main(road_dir: Path, work_dir: Path, out: Path) -> None:
    metadata = json.loads((road_dir / "attacks" / "capture_metadata.json").read_text())
    ambient = convert(sorted((road_dir / "ambient").glob("*.log")), work_dir / "ambient")
    attacks = convert(sorted((road_dir / "attacks").glob("*.log")), work_dir / "attacks")

    durations = {p: time_span(p)[1] - time_span(p)[0] for p in ambient}
    longest = max(durations, key=durations.get)
    parts, cursor = [], 0.0
    for path in ambient:
        frames = load_all(path)
        frames = dict(frames, ts=frames["ts"] + (cursor - float(frames["ts"].min())))
        cursor = float(frames["ts"].max()) + 60.0
        parts.append(frames)
    pooled = {key: np.concatenate([p[key] for p in parts]) for key in parts[0]}
    baselines = {"single": prepare(load_all(longest)), "pooled": prepare(pooled)}
    print(f"baselines: single={longest.stem} ({durations[longest]:.0f} s); pooled={len(ambient)} captures", flush=True)

    rows, skipped = [], []
    for path in attacks:
        meta = metadata.get(path.stem)
        truth = parse_id(meta.get("injection_id")) if meta else None
        interval = (meta or {}).get("injection_interval")
        if meta is None or truth is None or not interval:
            reason = "no metadata" if meta is None else ("no injected id" if truth is None else "no injection interval")
            skipped.append({"capture": path.stem, "reason": reason, "injection_id": (meta or {}).get("injection_id")})
            continue
        frames = load_all(path)
        first, last = float(frames["ts"].min()), float(frames["ts"].max())
        start = float(interval[0])
        start = start if start > 1e6 else first + start
        t0 = start + DETECTION_DELAY
        axis = Axis(first, 1.0, int(math.ceil(last - first)) + 1)
        ids_in_run = int(len(np.unique(frames["arb_id"])))
        row = {"capture": path.stem, "truth": f"0x{truth:X}", "ids_in_run": ids_in_run,
               "seconds_before_injection": round(start - first, 1), "masquerade": "masquerade" in path.stem}
        for name, (baseline, passing) in baselines.items():
            for self_reference in (False, True):
                result = locate([frames], baseline, passing, axis, t0, BEFORE, AFTER, self_reference=self_reference)
                ranks = [i + 1 for i, s in enumerate(result.suspects) if s.arb_id == truth]
                row[f"{name}_{'self' if self_reference else 'plain'}"] = {
                    "rank": ranks[0] if ranks else None,
                    "top": f"0x{result.suspects[0].arb_id:X}" if result.suspects else None,
                    "reference_windows": result.reference_windows,
                    "reference_mode": result.reference_mode,
                }
        rows.append(row)
        print(row["capture"], {k: v["rank"] for k, v in row.items() if isinstance(v, dict)}, flush=True)

    version = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    output = {"code_version": version or "unknown", "baseline_single": longest.stem, "ambient_captures": len(ambient),
              "rows": rows, "skipped": skipped}
    out.write_text(json.dumps(output, indent=1))
    summary(output)


def summary(output: dict) -> None:
    rows = output["rows"]
    if not rows:
        print("no scored captures")
        return
    chance1 = sum(1 / r["ids_in_run"] for r in rows)
    chance3 = sum(min(1.0, 3 / r["ids_in_run"]) for r in rows)
    print(f"\nscored {len(rows)} captures, skipped {len(output['skipped'])}; random: first {chance1:.1f}, top 3 {chance3:.1f}")
    for arm in ("single_plain", "single_self", "pooled_plain", "pooled_self"):
        first = sum(1 for r in rows if r[arm]["rank"] == 1)
        top3 = sum(1 for r in rows if r[arm]["rank"] is not None and r[arm]["rank"] <= 3)
        print(f"  {arm:<13} first {first} of {len(rows)}, top 3 {top3} of {len(rows)}")
    modes = {}
    for r in rows:
        modes[r["single_self"]["reference_mode"]] = modes.get(r["single_self"]["reference_mode"], 0) + 1
    print(f"  self-reference used: {modes}")
    print("done", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]))
