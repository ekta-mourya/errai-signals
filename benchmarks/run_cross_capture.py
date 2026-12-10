"""Cross-capture injected-fault test. Protocol fixed on 10 Dec 2026 before any code change.

Why: every published Errai Signals win compares a drive with itself (the injected test uses the
first half of the same capture as baseline; AutoCAN attack files are the normal capture with attack
frames overlaid). Real use compares a failing drive with a healthy drive recorded at another time.

Protocol
- Baseline: sibling vehicle X of the same platform (AutoCAN, active-id Jaccard >= 0.7 with Y).
  First 60 % of X's Normal capture is learned, the last 40 % supplies the healthy (passing) windows.
  This is exactly how `bench_attack` uses a baseline.
- Failing run: vehicle Y's whole Normal capture with one injected fault.
- Ordered pairs (failing <- baseline): C<-D, C<-F, D<-C, D<-F, A<-B, B<-A.
  (F is 94 s long, too short to be a failing run.)
- Faults: drop, freeze, stuck_bit, rate_halved; 50 trials per fault per pair; seed 11.
- Eligible ids: active in Y (>= 5 frames/s) and present in X's baseline. freeze needs
  baseline.varies >= 0.5, stuck_bit needs a bit that X's baseline marks as moving AND that toggles in
  Y before the fault (otherwise the fault leaves no trace).
- Fault start: uniform in [40 %, 90 %] of Y's capture. Failure noticed 2 s after the start.
  Variant `--early` (added 10 Dec, written before it was run): fault 5 to 40 s after Y's capture starts, seed 23,
  the short lead-in of the ORNL ROAD attack captures (4 to 42 s).
  Failing windows: 5 s before to 10 s after the noticed time (same as the published test).
- Score: rank of the injected id. Random: 1 / (active ids in Y) for top 1, k / n for top k.
- Run once on the code before self-reference (results/cross_capture_before.json) and once after
  (results/cross_capture.json). No parameter was tuned on this test.

Usage: python benchmarks/run_cross_capture.py <parquet_dir>/AutoCAN results/cross_capture.json [--early]
(the parquet folder written by benchmarks/run_public_datasets.py)
"""

import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import numpy as np  # noqa: E402

from errai_signals.benchmark import load_all  # noqa: E402
from errai_signals.inject import FAULTS, inject  # noqa: E402
from errai_signals.rca import locate  # noqa: E402
from errai_signals.windows import Axis, count_healthy_flags, learn_baseline, memory_source  # noqa: E402

ROOT = Path(sys.argv[1])
PATH = {
    "A": ROOT / "Tata/Vehicle_A", "B": ROOT / "Tata/Vehicle_B",
    "C": ROOT / "Hyundai/Vehicle_C", "D": ROOT / "Hyundai/Vehicle_D", "F": ROOT / "Hyundai/Vehicle_F",
}
PAIRS = [("C", "D"), ("C", "F"), ("D", "C"), ("D", "F"), ("A", "B"), ("B", "A")]
EARLY = "--early" in sys.argv
TRIALS, SEED, DELAY, BEFORE, AFTER = 50, 23 if EARLY else 11, 2.0, 5.0, 10.0


def toggles(data: np.ndarray, bit: int) -> bool:
    values = (data >> np.uint64(63 - bit)) & np.uint64(1)
    return 0 < int(values.sum()) < len(values)


def main(out: Path) -> None:
    rng = np.random.default_rng(SEED)
    rows = []
    for failing_name, base_name in PAIRS:
        normal = load_all(PATH[base_name] / "Normal.parquet")
        n0, n1 = float(normal["ts"].min()), float(normal["ts"].max())
        split = n0 + 0.6 * (n1 - n0)
        source = memory_source(normal)
        baseline = learn_baseline(source, n0, split)
        passing = count_healthy_flags(source, baseline, split, n1 + 1e-6)

        run = load_all(PATH[failing_name] / "Normal.parquet")
        r0, r1 = float(run["ts"].min()), float(run["ts"].max())
        seconds = r1 - r0
        axis = Axis(r0, 1.0, int(math.ceil(seconds)) + 1)
        ids, counts = np.unique(run["arb_id"], return_counts=True)
        active_all = [int(i) for i, c in zip(ids, counts) if c / seconds >= 5.0]
        active = [i for i in active_all if i in baseline.mean]
        eligible = {
            "drop": active,
            "rate_halved": active,
            "freeze": [i for i in active if baseline.varies[i] >= 0.5],
            "stuck_bit": [i for i in active if baseline.moving[i] != 0],
        }
        for fault in FAULTS:
            if not eligible[fault]:
                continue
            done = 0
            while done < TRIALS:
                arb_id = int(rng.choice(eligible[fault]))
                start = r0 + (rng.uniform(5.0, 40.0) if EARLY else rng.uniform(0.4, 0.9) * seconds)
                bit = None
                if fault == "stuck_bit":
                    earlier = run["data"][(run["arb_id"] == arb_id) & (run["ts"] < start)]
                    bits = [b for b in range(64) if baseline.moving[arb_id] >> (63 - b) & 1 and toggles(earlier, b)]
                    if not bits:
                        continue
                    bit = int(rng.choice(bits))
                failing = inject(run, fault, arb_id, start, rng, bit)
                result = locate([failing.chunk], baseline, passing, axis, start + DELAY, BEFORE, AFTER)
                ranks = [i + 1 for i, s in enumerate(result.suspects) if s.arb_id == arb_id]
                rows.append({"pair": f"{failing_name}<-{base_name}", "fault": fault,
                             "rank": ranks[0] if ranks else None, "active_ids": len(active_all),
                             "top": f"0x{result.suspects[0].arb_id:X}" if result.suspects else None})
                done += 1
        print(failing_name, "<-", base_name, "done", flush=True)
    out.write_text(json.dumps(rows))
    report(rows)


def report(rows: list[dict]) -> None:
    def rate(sub, k):
        return sum(1 for r in sub if r["rank"] is not None and r["rank"] <= k) / len(sub)

    def chance(sub, k):
        return float(np.mean([min(1.0, k / r["active_ids"]) for r in sub]))

    print(f"ALL n={len(rows)} top1={rate(rows,1):.3f} top3={rate(rows,3):.3f} random1={chance(rows,1):.3f} random3={chance(rows,3):.3f}")
    for key in ("fault", "pair"):
        for value in sorted({r[key] for r in rows}):
            sub = [r for r in rows if r[key] == value]
            print(f"  {key}={value:<12} n={len(sub):4d} top1={rate(sub,1):.3f} top3={rate(sub,3):.3f}")


if __name__ == "__main__":
    main(Path(sys.argv[2]))
