"""Signal-level ranking on ORNL ROAD masquerade attacks. Protocol written 10 Dec 2026 before any run.

Usage, from the repository root:

    PYTHONPATH=. python benchmarks/run_road_signals.py <road>/signal_extractions dev  results/road_signals_dev.json
    PYTHONPATH=. python benchmarks/run_road_signals.py <road>/signal_extractions test results/road_signals_test.json

Data: ROAD `signal_extractions/` (CSV, or Parquet with the same columns). Healthy logs are the files in ambient/
whose names start with `ambient_` (that folder also holds copies of attack captures; they are never healthy).

Split, fixed before the method was built:
- dev  (design and tuning): max_speedometer_attack_{1,2,3}_masquerade, max_engine_coolant_temp_attack_masquerade
- test (run once, after the method is frozen): reverse_light_on/off_attack_{1,2,3}_masquerade,
  correlated_signal_attack_{1,2,3}_masquerade

Truth: the id of the `Label == 1` frames. Failure noticed 2 s after the first labelled frame; failing windows 5 s
before to 10 s after. Baselines (60 % learned, 40 % healthy windows):
- single:  the longest ambient_* capture (a highway drive; the attacks were recorded on a dyno: mismatched)
- matched: all ambient_dyno_* captures (same rig as the attacks)
- pooled:  all ambient_* captures
Each with self-reference on and off. Score: rank of the attacked id; random: 1 / ids in the capture.
"""

import json
import math
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

import numpy as np  # noqa: E402

from errai_signals.benchmark import AFTER, BEFORE, DETECTION_DELAY  # noqa: E402
from errai_signals.signals import build_signal_baseline, join_windows, load_signal_table, locate_signals, windows_of  # noqa: E402
from errai_signals.windows import Axis  # noqa: E402

SPLIT = {
    "dev": ["max_speedometer_attack_1_masquerade", "max_speedometer_attack_2_masquerade",
            "max_speedometer_attack_3_masquerade", "max_engine_coolant_temp_attack_masquerade"],
    "test": [f"reverse_light_{state}_attack_{i}_masquerade" for state in ("on", "off") for i in (1, 2, 3)]
    + [f"correlated_signal_attack_{i}_masquerade" for i in (1, 2, 3)],
}


def find(folder: Path, stem: str) -> Path:
    for suffix in (".parquet", ".csv"):
        if (folder / f"{stem}{suffix}").exists():
            return folder / f"{stem}{suffix}"
    raise FileNotFoundError(folder / stem)


def main(root: Path, split: str, out: Path) -> None:
    healthy_files = sorted({p.stem for p in (root / "ambient").glob("ambient_*.*") if p.suffix in (".csv", ".parquet")})
    print(f"healthy captures: {len(healthy_files)}", flush=True)
    windows, spans = {}, {}
    for stem in healthy_files:
        table = load_signal_table(find(root / "ambient", stem))
        spans[stem] = float(table.ts.max() - table.ts.min())
        windows[stem] = windows_of(table)
        print(f"  {stem}: {spans[stem]:.0f} s", flush=True)
    longest = max(spans, key=spans.get)
    groups = {
        "single": [longest],
        "matched": [s for s in healthy_files if s.startswith("ambient_dyno_")],
        "pooled": healthy_files,
    }
    baselines = {}
    for name, stems in groups.items():
        joined = windows[stems[0]] if len(stems) == 1 else join_windows([windows[s] for s in stems])
        baselines[name] = build_signal_baseline(joined)
        b = baselines[name][0]
        print(f"baseline {name}: {len(stems)} captures, {len(b.relations)} relations, {len(b.constraints)} state constraints", flush=True)

    rows = []
    for stem in SPLIT[split]:
        table, label = load_signal_table(find(root / "attacks", stem), label=True)
        attacked = label == 1
        truth = int(np.unique(table.arb_id[attacked])[0])
        first, last = float(table.ts.min()), float(table.ts.max())
        start = float(table.ts[attacked].min())
        axis = Axis(first, 1.0, int(math.ceil(last - first)) + 1)
        row = {"capture": stem, "truth": f"0x{truth:X}", "ids_in_run": int(len(np.unique(table.arb_id))),
               "seconds_before_injection": round(start - first, 1)}
        for name, (baseline, passing) in baselines.items():
            for self_reference in (False, True):
                result = locate_signals(table, baseline, passing, axis, start + DETECTION_DELAY, BEFORE, AFTER, self_reference)
                ranks = [i + 1 for i, s in enumerate(result.suspects) if s.arb_id == truth]
                row[f"{name}_{'self' if self_reference else 'plain'}"] = {
                    "rank": ranks[0] if ranks else None,
                    "top": f"0x{result.suspects[0].arb_id:X}" if result.suspects else None,
                    "top_kind": result.suspects[0].kind if result.suspects else None,
                    "truth_kind": next((s.kind for s in result.suspects if s.arb_id == truth), None),
                    "reference_mode": result.reference_mode,
                }
        rows.append(row)
        print(stem, {k: v["rank"] for k, v in row.items() if isinstance(v, dict)}, flush=True)

    version = subprocess.run(["git", "-C", str(REPO), "rev-parse", "--short", "HEAD"], capture_output=True, text=True).stdout.strip()
    output = {"split": split, "code_version": version or "unknown", "baseline_single": longest,
              "baseline_matched": len(groups["matched"]), "baseline_pooled": len(groups["pooled"]), "rows": rows}
    out.write_text(json.dumps(output, indent=1))
    chance = sum(1 / r["ids_in_run"] for r in rows)
    print(f"\n{split}: {len(rows)} captures; random first {chance:.2f}")
    for arm in ("single_plain", "single_self", "matched_plain", "matched_self", "pooled_plain", "pooled_self"):
        first_ = sum(1 for r in rows if r[arm]["rank"] == 1)
        top3 = sum(1 for r in rows if r[arm]["rank"] is not None and r[arm]["rank"] <= 3)
        print(f"  {arm:<14} first {first_} of {len(rows)}, top 3 {top3} of {len(rows)}")
    print("done", flush=True)


if __name__ == "__main__":
    main(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]))
