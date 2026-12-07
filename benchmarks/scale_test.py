"""Scale test: does Errai handle several GB without growing memory?

Takes one real vehicle capture (AutoCAN Vehicle_I, normal driving) and repeats
it end to end in time, so the result is one long contiguous log. This measures
throughput and memory only. Accuracy is measured elsewhere, on unrepeated data.

    python benchmarks/scale_test.py ingested/Normal.parquet work_dir 130
"""

import json
import resource
import subprocess
import sys
import time
from pathlib import Path

import pyarrow.parquet as pq

REPO = Path(__file__).resolve().parent.parent


def write_long_candump(parquet: Path, target: Path, tiles: int) -> dict:
    table = pq.read_table(parquet).to_pydict()
    ts = table["ts"]
    span = ts[-1] - ts[0] + 0.01
    rest = [f"can0 {i:03X}#{d:016X}" for i, d in zip(table["arb_id"], table["data"])]
    with open(target, "w") as handle:
        for tile in range(tiles):
            offset = tile * span
            handle.write("".join(f"({t + offset:.6f}) {r}\n" for t, r in zip(ts, rest)))
    return {"tiles": tiles, "rows": tiles * len(ts), "hours": round(tiles * span / 3600, 2), "bytes": target.stat().st_size}


def run_phase(label: str, code: str) -> dict:
    started = time.perf_counter()
    script = f"import resource,sys;sys.path.insert(0,{str(REPO)!r});{code};print(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)"
    done = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=True)
    return {"phase": label, "seconds": round(time.perf_counter() - started, 1), "peak_rss_mb": round(int(done.stdout.split()[-1]) / 1024)}


def main(parquet: str, work: str, tiles: str) -> None:
    work_dir = Path(work)
    work_dir.mkdir(parents=True, exist_ok=True)
    big = work_dir / "long_capture.log"
    out = {"input": write_long_candump(Path(parquet), big, int(tiles))}
    out["ingest"] = run_phase("ingest", f"from errai_signals.ingest import ingest_file;ingest_file({str(big)!r},{str(work_dir / 'pq')!r})")
    big_parquet = work_dir / "pq" / "long_capture.parquet"
    out["ingest"]["parquet_bytes"] = big_parquet.stat().st_size
    out["analysis"] = run_phase(
        "baseline + healthy flags over the whole log",
        "from errai_signals.windows import *;"
        f"p={str(big_parquet)!r};a,b=time_span(p);s=parquet_source(p);m=a+0.6*(b-a);"
        "base=learn_baseline(s,a,m);h=count_healthy_flags(s,base,m,b+1e-6);print(h.windows)",
    )
    out["rows_per_second_ingest"] = round(out["input"]["rows"] / out["ingest"]["seconds"])
    out["megabytes_per_second_ingest"] = round(out["input"]["bytes"] / 1e6 / out["ingest"]["seconds"], 1)
    (REPO / "results" / "scale_test.json").write_text(json.dumps(out, indent=1))
    print(json.dumps(out, indent=1))


if __name__ == "__main__":
    main(*sys.argv[1:4])
