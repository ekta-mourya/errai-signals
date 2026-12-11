"""Reproduce every number in docs/RESULTS.md (except the multi-GB test) from the public repositories.

    git clone --depth 1 https://github.com/danjulio/can_logs   datasets/can_logs
    git clone --depth 1 https://github.com/Rrai997/AutoCAN     datasets/AutoCAN
    python benchmarks/run_public_datasets.py datasets work
    python benchmarks/make_results_md.py

Takes about a minute on two cores for the 1.1 GB of logs.
"""

import json
import resource
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from errai_signals.benchmark import run_all  # noqa: E402
from errai_signals.ingest import ingest_many  # noqa: E402


def main(datasets: str, work: str, trials_per_fault: int = 50) -> None:
    root, parquet = Path(datasets), Path(work) / "parquet"
    files = sorted(root.glob("AutoCAN/**/*.csv")) + sorted(root.glob("can_logs/**/*.crtd"))
    by_folder: dict[Path, list[Path]] = {}
    for path in files:
        by_folder.setdefault(parquet / path.relative_to(root).parent, []).append(path)
    started, reports = time.perf_counter(), []
    for folder, group in by_folder.items():
        reports += ingest_many(group, folder, workers=2)
    seconds = time.perf_counter() - started
    failed = [r for r in reports if not r["ok"]]
    if failed:  # a published figure must cover every file it claims to
        raise SystemExit("not read: " + "; ".join(f"{r['source']}: {r['error']}" for r in failed))
    total = lambda key: sum(r[key] for r in reports)  # noqa: E731
    summary = {
        "files": len(reports),
        "source_bytes": total("source_bytes"),
        "parquet_bytes": total("parquet_bytes"),
        "rows_kept": total("rows_kept"),
        "wall_seconds": round(seconds, 1),
        "rows_per_second": round(total("rows_kept") / seconds),
        "megabytes_per_second": round(total("source_bytes") / 1e6 / seconds, 1),
        "peak_rss_mb_per_worker": round(resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss / 1024),
        "workers": 2,
        "reports": reports,
    }
    results = REPO / "results"
    results.mkdir(exist_ok=True)
    (results / "ingest_benchmark.json").write_text(json.dumps(summary, indent=1))
    run_all(parquet, results / "rca_benchmark.json", trials_per_fault)
    print(f"ingested {summary['files']} files, {summary['rows_kept']:,} frames in {summary['wall_seconds']} s; benchmark written")


if __name__ == "__main__":
    main(*sys.argv[1:3])
