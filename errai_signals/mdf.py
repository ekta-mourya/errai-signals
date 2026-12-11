"""ASAM MDF4 measurement files (`.mf4`, `.mdf`): test-bench and logger recordings.

An MDF4 file holds named, already-decoded signals with their own time stamps.
They are written to a long Parquet table (time, signal, value) and each signal
gets a health summary: rate, gaps and flat-lines. A bus-logging file (raw CAN
frames inside MDF4) is decoded with a DBC through asammdf and handled the same way.

What is not done yet: root-cause ranking over these signals. The summary is
the first step; see docs/ROADMAP.md.
"""

from __future__ import annotations

import time
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

SIGNAL_SCHEMA = pa.schema(
    [("ts", pa.float64()), ("signal", pa.string()), ("value", pa.float64()), ("group", pa.int32())]
)
GAP_FACTOR = 5.0  # a gap is a step longer than this many median periods


def ingest_mdf(source: Path | str, out_dir: Path | str, dbc: Path | str | None = None, name: str | None = None) -> dict:
    from asammdf import MDF

    source, out_dir = Path(source), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{name or source.stem}.mdf.parquet"
    started = time.perf_counter()
    skipped: dict[str, int] = {}
    samples = 0
    with MDF(str(source)) as mdf:
        if dbc:
            mdf = mdf.extract_bus_logging(database_files={"CAN": [(str(dbc), 0)]})
        with pq.ParquetWriter(target, SIGNAL_SCHEMA, compression="zstd") as writer:
            for group_index, signal in enumerate(mdf.iter_channels(skip_master=True)):
                values = np.asarray(signal.samples)
                if values.dtype.kind not in "biuf" or values.ndim != 1:
                    skipped["non-numeric or multi-dimensional signal"] = skipped.get("non-numeric or multi-dimensional signal", 0) + 1
                    continue
                count = len(values)
                writer.write_table(
                    pa.table(
                        {
                            "ts": np.asarray(signal.timestamps, dtype=np.float64),
                            "signal": np.full(count, signal.name, dtype=object),
                            "value": values.astype(np.float64),
                            "group": np.full(count, group_index, dtype=np.int32),
                        },
                        schema=SIGNAL_SCHEMA,
                    )
                )
                samples += count
    return {
        "source": str(source),
        "output": str(target),
        "samples": samples,
        "skipped": skipped,
        "seconds": round(time.perf_counter() - started, 3),
    }


def signal_health(parquet: Path | str) -> list[dict]:
    """Per signal: samples, median rate, long gaps, and the share of steps with no change."""
    table = pq.read_table(parquet).to_pandas()
    report = []
    for name, group in table.groupby("signal", sort=True):
        group = group.sort_values("ts")
        ts, value = group["ts"].to_numpy(), group["value"].to_numpy()
        steps = np.diff(ts)
        period = float(np.median(steps)) if len(steps) else 0.0
        gaps = int((steps > GAP_FACTOR * period).sum()) if period > 0 else 0
        flat = float((np.diff(value) == 0).mean()) if len(value) > 1 else 1.0
        report.append(
            {
                "signal": name,
                "samples": int(len(ts)),
                "rate_hz": round(1.0 / period, 3) if period > 0 else None,
                "gaps": gaps,
                "unchanged_step_share": round(flat, 4),
            }
        )
    return report
