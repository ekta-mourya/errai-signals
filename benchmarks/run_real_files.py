"""Ingest every file of a real vendor-file corpus and record what was read, per file.

The corpus is assembled from public repositories (nothing from it is committed here except
tests/data/canedge_sample.mf4):

    git clone --depth 1 https://github.com/hardbyte/python-can          src/python-can     # LGPL-3.0
    git clone --depth 1 https://github.com/CSS-Electronics/api-examples src/api-examples   # MIT
    mkdir -p corpus/blf corpus/asc corpus/trc corpus/mf4
    cp src/python-can/test/data/*.blf corpus/blf/; cp src/python-can/test/data/*.asc corpus/asc/
    cp src/python-can/test/data/*.trc corpus/trc/; find src/api-examples -iname '*.mf4' -exec cp --backup=numbered {} corpus/mf4/ \\;
    python benchmarks/run_real_files.py corpus work results/real_files.json

python-can's files: all 6 BLF were written with Vector's BLF library, 10 of 12 ASC carry CANoe/CANalyzer
headers and 5 of 6 TRC were made by PCAN-View or PEAK-Converter. They cover CAN FD (up to 64 bytes),
error frames, remote frames and TRC versions 1.0 to 2.1. The CSS Electronics files are CANedge
logger recordings from real vehicles, mostly J1939 trucks.
"""

import json
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from errai_signals.ingest import ingest_many  # noqa: E402

SUFFIXES = {".blf", ".asc", ".trc", ".mf4", ".mdf", ".log", ".crtd"}


def main(corpus: str, work: str, out: str) -> None:
    files = sorted(p for p in Path(corpus).rglob("*") if p.is_file() and p.suffix.lower() in SUFFIXES)
    started = time.perf_counter()
    reports = ingest_many(files, Path(work), workers=2)
    rows = []
    for path, report in zip(files, reports):
        row = {"file": str(path.relative_to(corpus)), "bytes": path.stat().st_size, "kind": report["kind"], "ok": report["ok"]}
        if report["kind"] == "frames":
            quality = report["quality"]
            row.update(
                format=report["format"],
                frames_read=report["rows_read"],
                frames_kept=report["rows_kept"],
                skipped=report["rows_skipped"],
                can_fd_frames=quality["fd_frames"],
                error_frames=quality["error_frames"],
                time_base=quality["notes"],
                first_ts=quality["first_ts"],
            )
        elif report["kind"] == "signals":
            row.update(samples=report["samples"], skipped=report["skipped"])
        else:
            row["error"] = report["error"]
        rows.append(row)
    summary = {
        "files": len(rows),
        "read": sum(r["ok"] for r in rows),
        "frame_logs": sum(r["kind"] == "frames" for r in rows),
        "signal_files": sum(r["kind"] == "signals" for r in rows),
        "frames_kept": sum(r.get("frames_kept", 0) for r in rows),
        "can_fd_frames": sum(r.get("can_fd_frames", 0) for r in rows),
        "error_frames": sum(r.get("error_frames", 0) for r in rows),
        "by_format": {},
        "wall_seconds": round(time.perf_counter() - started, 1),
        "files_detail": rows,
    }
    for row in rows:
        key = Path(row["file"]).suffix.lower().lstrip(".")
        entry = summary["by_format"].setdefault(key, {"files": 0, "read": 0})
        entry["files"] += 1
        entry["read"] += row["ok"]
    Path(out).parent.mkdir(parents=True, exist_ok=True)
    Path(out).write_text(json.dumps(summary, indent=1))
    print(f"{summary['read']} of {summary['files']} files read ({summary['frame_logs']} frame logs, {summary['signal_files']} signal files); "
          f"{summary['frames_kept']:,} frames, {summary['can_fd_frames']} CAN FD, {summary['error_frames']} error frames")
    for row in rows:
        if not row["ok"]:
            print(f"  NOT READ {row['file']}: {row['error']}")


if __name__ == "__main__":
    main(*sys.argv[1:4])
