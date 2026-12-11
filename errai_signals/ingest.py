"""Log file -> compressed Parquet, streamed, with a data-quality report.

Nothing is deleted. Suspect rows are counted and the worst cases are listed so
that later stages, and the engineer, know how far to trust the data.
"""

from __future__ import annotations

import json
import time
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq

from .frames import FRAME_SCHEMA, frames_to_table
from .readers import read_frames

GAP_SECONDS = 1.0  # a silent bus for longer than this is reported as a gap
MAX_GAPS_LISTED = 25
ERROR_BURST_MIN = 5  # this many error frames within one second is reported as a burst
MAX_BURSTS_LISTED = 25


@dataclass
class QualityReport:
    rows: int = 0
    first_ts: float | None = None
    last_ts: float | None = None
    out_of_order: int = 0  # frames whose timestamp is earlier than the previous one
    exact_duplicates: int = 0  # same timestamp, id and payload as the previous frame
    gaps: list[dict] = field(default_factory=list)  # bus silent for > GAP_SECONDS
    fd_frames: int = 0  # CAN FD frames, kept in full (bytes 8..63 in `data_tail`)
    error_frames: int = 0  # error frames seen; not in the frame table
    error_bursts: list[dict] = field(default_factory=list)  # seconds with >= ERROR_BURST_MIN error frames
    notes: list[str] = field(default_factory=list)  # how the reader interpreted the file (time base, ...)
    # ids carried on more than one bus, or both as 11-bit and 29-bit. The features treat each id as ONE message,
    # so these streams are merged; the count is reported so the reader knows.
    ids_on_several_streams: int = 0
    ids_on_several_streams_examples: list[int] = field(default_factory=list)


@dataclass
class IngestReport:
    source: str
    output: str
    format: str
    source_bytes: int
    parquet_bytes: int
    seconds: float
    rows_read: int
    rows_kept: int
    rows_skipped: dict[str, int]
    quality: QualityReport

    @property
    def rows_per_second(self) -> float:
        return self.rows_kept / self.seconds if self.seconds else 0.0

    @property
    def megabytes_per_second(self) -> float:
        return self.source_bytes / 1e6 / self.seconds if self.seconds else 0.0

    def to_dict(self) -> dict:
        data = asdict(self)
        data["rows_per_second"] = round(self.rows_per_second)
        data["megabytes_per_second"] = round(self.megabytes_per_second, 1)
        return data


def _update_quality(quality: QualityReport, chunk: dict, previous: dict | None, streams: set | None = None) -> dict:
    """Fold one chunk into the report. `previous` carries the last frame across chunks."""
    ts, arb_id, data = chunk["ts"], chunk["arb_id"], chunk["data"]
    if len(ts) == 0:
        return previous or {}
    lead_ts = np.concatenate([[previous["ts"]], ts]) if previous else ts
    steps = np.diff(lead_ts)
    quality.out_of_order += int((steps < 0).sum())
    for index in np.flatnonzero(steps > GAP_SECONDS):
        if len(quality.gaps) < MAX_GAPS_LISTED:
            quality.gaps.append({"after_ts": float(lead_ts[index]), "seconds": float(steps[index])})
    lead_id = np.concatenate([[previous["arb_id"]], arb_id]) if previous else arb_id
    lead_data = np.concatenate([[previous["data"]], data]) if previous else data
    same = (steps == 0) & (lead_id[1:] == lead_id[:-1]) & (lead_data[1:] == lead_data[:-1])
    quality.exact_duplicates += int(same.sum())
    if streams is not None and "bus" in chunk:
        pairs = np.unique(np.stack([arb_id.astype(np.int64), chunk["bus"].astype(np.int64), chunk["is_ext"].astype(np.int64)]), axis=1)
        streams.update(map(tuple, pairs.T.tolist()))
    quality.rows += len(ts)
    quality.first_ts = float(ts[0]) if quality.first_ts is None else quality.first_ts
    quality.last_ts = float(ts[-1])
    return {"ts": ts[-1], "arb_id": arb_id[-1], "data": data[-1]}


def error_bursts(timestamps: list[float]) -> list[dict]:
    """Whole seconds with at least ERROR_BURST_MIN error frames, merged into runs."""
    if len(timestamps) < ERROR_BURST_MIN:
        return []
    seconds, counts = np.unique(np.floor(np.asarray(timestamps)).astype(np.int64), return_counts=True)
    busy = seconds[counts >= ERROR_BURST_MIN]
    busy_counts = counts[counts >= ERROR_BURST_MIN]
    bursts: list[dict] = []
    for second, count in zip(busy.tolist(), busy_counts.tolist()):
        if bursts and second == bursts[-1]["end"]:
            bursts[-1]["end"] = second + 1
            bursts[-1]["error_frames"] += count
        else:
            bursts.append({"start": float(second), "end": second + 1, "error_frames": count})
    for burst in bursts:
        burst["end"] = float(burst["end"])
    return bursts[:MAX_BURSTS_LISTED]


def output_names(sources: list[Path]) -> list[str]:
    """A distinct output name for every source of one batch.

    Loggers reuse file names across folders (CANedge writes ``00000001.MF4`` in
    every session folder), and one capture may exist as both .blf and .asc. A
    name shared by several sources gets as many parent folders as it takes to
    tell them apart, then its extension; nothing is overwritten."""
    sources = [Path(s) for s in sources]
    depth = [0] * len(sources)
    use_ext = [False] * len(sources)

    def name_of(i: int) -> str:
        source = sources[i]
        parents = [part for part in source.parent.parts if part not in ("/", "")]
        parts = (parents[len(parents) - depth[i]:] if depth[i] else []) + [source.stem]
        if use_ext[i]:
            parts.append(source.suffix.lstrip(".").lower())
        return "_".join(parts)

    for _round in range(256):
        groups: dict[str, list[int]] = {}
        for i in range(len(sources)):
            groups.setdefault(name_of(i), []).append(i)
        clashes = [members for members in groups.values() if len(members) > 1]
        if not clashes:
            break
        progressed = False
        for members in clashes:
            folders = {sources[i].parent.resolve() for i in members}
            if len(folders) > 1:  # different folders: one more folder level tells them apart
                for i in members:
                    if depth[i] < len(sources[i].parent.parts):
                        depth[i] += 1
                        progressed = True
            else:  # same folder: only the extension differs (or it is the same file twice)
                for i in members:
                    if not use_ext[i]:
                        use_ext[i] = True
                        progressed = True
        if not progressed:
            break
    names = [name_of(i) for i in range(len(sources))]
    seen: dict[str, int] = {}
    for i, name in enumerate(names):  # the same path given twice
        seen[name] = seen.get(name, 0) + 1
        if seen[name] > 1:
            names[i] = f"{name}_{seen[name]}"
    return names


def ingest_file(
    source: Path | str, out_dir: Path | str, chunk_rows: int = 500_000, name: str | None = None, asc_tz: str | None = None
) -> IngestReport:
    """Stream one log into `<out_dir>/<name>.parquet` (default name: the file's stem) and return its report."""
    source, out_dir = Path(source), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{name or source.stem}.parquet"
    temporary = target.with_suffix(".parquet.part")
    started = time.perf_counter()
    chunks, stats = read_frames(source, chunk_rows, asc_tz=asc_tz)
    quality = QualityReport()
    previous: dict | None = None
    streams: set = set()
    with pq.ParquetWriter(temporary, FRAME_SCHEMA, compression="zstd") as writer:
        for chunk in chunks:
            if len(chunk["ts"]) == 0:
                continue
            previous = _update_quality(quality, chunk, previous, streams)
            writer.write_table(frames_to_table(chunk))
    temporary.replace(target)
    per_id: dict[int, int] = {}
    for arb_id, _bus, _ext in streams:
        per_id[arb_id] = per_id.get(arb_id, 0) + 1
    shared = sorted(arb_id for arb_id, count in per_id.items() if count > 1)
    quality.ids_on_several_streams = len(shared)
    quality.ids_on_several_streams_examples = shared[:10]
    quality.fd_frames = stats.fd_frames
    quality.error_frames = stats.error_frames
    quality.error_bursts = error_bursts(stats.error_ts)
    quality.notes = list(dict.fromkeys(stats.notes))
    report = IngestReport(
        source=str(source),
        output=str(target),
        format=stats.format,
        source_bytes=source.stat().st_size,
        parquet_bytes=target.stat().st_size,
        seconds=time.perf_counter() - started,
        rows_read=stats.rows_read,
        rows_kept=stats.rows_kept,
        rows_skipped=stats.rows_skipped,
        quality=quality,
    )
    target.with_suffix(".quality.json").write_text(json.dumps(report.to_dict(), indent=2))
    return report


def _ingest_job(arguments: tuple[str, str, str, str | None]) -> dict:
    """One file. A file that cannot be read is reported, never allowed to stop the batch."""
    source, out_dir, name, asc_tz = arguments
    try:
        path = Path(source)
        if path.suffix.lower() in (".mf4", ".mdf"):
            from .readers import is_mdf_bus_log

            if not is_mdf_bus_log(path):
                from .mdf import ingest_mdf

                result = ingest_mdf(path, out_dir, name=name)
                return {"source": source, "kind": "signals", "ok": True, "rows_kept": 0, **result}
        return {"kind": "frames", "ok": True, **ingest_file(source, out_dir, name=name, asc_tz=asc_tz).to_dict()}
    except Exception as error:  # noqa: BLE001 - reported per file
        return {"source": source, "kind": "failed", "ok": False, "rows_kept": 0, "error": f"{type(error).__name__}: {error}"}


def ingest_many(sources: list[Path], out_dir: Path, workers: int = 2, asc_tz: str | None = None) -> list[dict]:
    """Ingest files in parallel, one file per worker; memory stays bounded by chunk size.

    MDF4 files holding raw CAN frames go into the frame table; MDF4 files holding
    decoded signals go to `mdf.ingest_mdf`. A file that fails is returned with
    ``ok: False`` and its error, and the other files carry on."""
    jobs = [(str(path), str(out_dir), name, asc_tz) for path, name in zip(sources, output_names(sources))]
    if workers <= 1 or len(jobs) == 1:
        return [_ingest_job(job) for job in jobs]
    with ProcessPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(_ingest_job, jobs))
