"""Per-ID, per-window features, computed in one streaming pass.

A *window* is a fixed slice of time (1 s by default). For every arbitration id
and window we keep a few numbers that are cheap to accumulate over many GB:

* how many frames arrived,
* the smallest and largest payload (equal means the signal did not move),
* how many frames set a payload bit that the healthy baseline never set, or
  cleared one the baseline never cleared.

A *baseline* is learned from a healthy stretch of the same vehicle. Flags are
then raised against it (see `flag_windows`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterable, Iterator

import numpy as np
import pyarrow.parquet as pq

from .frames import LANE_SHIFT, expand_fd_lanes

FULL = np.uint64(0xFFFFFFFFFFFFFFFF)
COLUMNS = ["ts", "arb_id", "data", "label"]


def _columns_of(file: pq.ParquetFile, wanted: list[str], lanes: bool, tail: bool = False) -> list[str]:
    """`wanted`, plus `data_tail` when the file has it (written before CAN FD support, it does not)
    and either lanes or the raw tail are asked for."""
    present = set(file.schema_arrow.names)
    columns = [name for name in wanted if name in present]
    if (lanes or tail) and "data_tail" in present and "data_tail" not in columns and _has_long_fd(file):
        columns.append("data_tail")
    return columns


def _has_long_fd(file: pq.ParquetFile) -> bool:
    """Whether any frame has payload bytes past byte 7, from the row-group statistics alone.

    A classic CAN log then never pays for reading `data_tail` (one Python object per frame)."""
    index = file.schema_arrow.get_field_index("data_tail")
    metadata = file.metadata
    for group in range(metadata.num_row_groups):
        stats = metadata.row_group(group).column(index).statistics
        if stats is None or not stats.has_min_max or stats.max not in (b"", ""):
            return True
    return False


def _to_chunk(batch, columns: list[str], lanes: bool) -> dict:
    chunk = {}
    for name in columns:
        if name == "data_tail":
            chunk[name] = batch.column(name).to_pylist()
        else:
            chunk[name] = batch.column(name).to_numpy(zero_copy_only=False)
    return expand_fd_lanes(chunk) if lanes else chunk


def iter_parquet(path, columns=COLUMNS, batch_rows: int = 500_000, lanes: bool = True, tail: bool = False) -> Iterator[dict]:
    """Stream a parquet file written by `ingest` as numpy chunks.

    With `lanes`, CAN FD payloads longer than 8 bytes add rows keyed ``id | lane << 29``
    (see `frames.expand_fd_lanes`); a log without them is returned unchanged. With
    ``lanes=False, tail=True`` every row keeps its real id and bytes 8..63 come as
    `data_tail` (a list of bytes), for decoding whole FD payloads with a DBC."""
    file = pq.ParquetFile(path)
    names = _columns_of(file, list(columns), lanes, tail)
    for batch in file.iter_batches(batch_size=batch_rows, columns=names):
        yield _to_chunk(batch, names, lanes)


ChunkSource = Callable[[float, float], Iterable[dict]]
"""A function that returns the frames with lo <= ts < hi, as chunks. This lets the
analysis walk a long log one slice of time at a time, so memory stays flat."""

SLICE_WINDOWS = 3600  # windows held in memory at once (one hour at 1 s)


def memory_source(frames: dict) -> ChunkSource:
    if "data_tail" in frames:
        frames = expand_fd_lanes(dict(frames))

    def source(lo: float, hi: float) -> Iterable[dict]:
        keep = (frames["ts"] >= lo) & (frames["ts"] < hi)
        return [{k: v[keep] for k, v in frames.items()}] if keep.any() else []

    return source


def parquet_source(path, batch_rows: int = 500_000, lanes: bool = True, tail: bool = False) -> ChunkSource:
    """Read only the row groups whose time range overlaps the slice.

    With `lanes`, long CAN FD payloads are expanded as in `iter_parquet`. Pass
    ``lanes=False`` where every key must be a real arbitration id (and ``tail=True``
    to get bytes 8..63 as `data_tail`)."""
    file = pq.ParquetFile(path)
    columns = _columns_of(file, COLUMNS, lanes, tail)
    names = [file.metadata.schema.column(i).name for i in range(file.metadata.num_columns)]
    ts_column = names.index("ts")
    groups = []
    for index in range(file.metadata.num_row_groups):
        stats = file.metadata.row_group(index).column(ts_column).statistics
        groups.append((index, stats.min, stats.max))

    def source(lo: float, hi: float) -> Iterator[dict]:
        wanted = [i for i, low, high in groups if high >= lo and low < hi]
        if not wanted:
            return
        for batch in file.iter_batches(batch_size=batch_rows, row_groups=wanted, columns=columns):
            chunk = _to_chunk(batch, columns, lanes)
            keep = (chunk["ts"] >= lo) & (chunk["ts"] < hi)
            if keep.any():
                yield {k: (v[keep] if k != "data_tail" else [t for t, k_ in zip(v, keep) if k_]) for k, v in chunk.items()}

    return source


def time_span(path) -> tuple[float, float]:
    """First and last timestamp, from the row-group statistics (no data read)."""
    meta = pq.ParquetFile(path).metadata
    column = [meta.schema.column(i).name for i in range(meta.num_columns)].index("ts")
    lows, highs = [], []
    for group in range(meta.num_row_groups):
        stats = meta.row_group(group).column(column).statistics
        lows.append(stats.min)
        highs.append(stats.max)
    return float(min(lows)), float(max(highs))


@dataclass
class Axis:
    """A fixed time axis: window k covers [start + k*size, start + (k+1)*size)."""

    start: float
    size: float
    count: int

    def index(self, ts: np.ndarray) -> np.ndarray:
        return np.floor((ts - self.start) / self.size).astype(np.int64)

    def time_of(self, window: int) -> float:
        return self.start + window * self.size


@dataclass
class WindowFeatures:
    axis: Axis
    count: dict[int, np.ndarray] = field(default_factory=dict)
    low: dict[int, np.ndarray] = field(default_factory=dict)
    high: dict[int, np.ndarray] = field(default_factory=dict)
    novel: dict[int, np.ndarray] = field(default_factory=dict)
    changed: dict[int, np.ndarray] = field(default_factory=dict)  # bits that changed between consecutive frames
    or_mask: dict[int, int] = field(default_factory=dict)
    and_mask: dict[int, int] = field(default_factory=dict)

    def _slot(self, arb_id: int) -> None:
        if arb_id not in self.count:
            n = self.axis.count
            self.count[arb_id] = np.zeros(n, dtype=np.int32)
            self.low[arb_id] = np.full(n, FULL, dtype=np.uint64)
            self.high[arb_id] = np.zeros(n, dtype=np.uint64)
            self.novel[arb_id] = np.zeros(n, dtype=np.int32)
            self.changed[arb_id] = np.zeros(n, dtype=np.uint64)
            self.or_mask[arb_id] = 0
            self.and_mask[arb_id] = int(FULL)


def _split_by_id(arb_id: np.ndarray) -> Iterator[tuple[int, np.ndarray]]:
    order = np.argsort(arb_id, kind="stable")
    sorted_ids = arb_id[order]
    cuts = np.flatnonzero(np.diff(sorted_ids)) + 1
    for rows in np.split(order, cuts):
        yield int(arb_id[rows[0]]), rows


def accumulate(
    features: WindowFeatures,
    chunks: Iterable[dict],
    learn_masks: bool,
    baseline_masks: tuple[dict[int, int], dict[int, int]] | None = None,
) -> None:
    """Fold chunks into `features`. With `learn_masks` the bit masks are learned
    (baseline run); otherwise frames are tested against `baseline_masks`."""
    axis = features.axis
    for chunk in chunks:
        window = axis.index(chunk["ts"])
        inside = (window >= 0) & (window < axis.count)
        if not inside.any():
            continue
        window, ids, data = window[inside], chunk["arb_id"][inside], chunk["data"][inside]
        for arb_id, rows in _split_by_id(ids):
            features._slot(arb_id)
            w, d = window[rows], data[rows]
            features.count[arb_id] += np.bincount(w, minlength=axis.count).astype(np.int32)
            runs = np.concatenate([[0], np.flatnonzero(np.diff(w)) + 1])
            run_window = w[runs]
            np.minimum.at(features.low[arb_id], run_window, np.minimum.reduceat(d, runs))
            np.maximum.at(features.high[arb_id], run_window, np.maximum.reduceat(d, runs))
            if len(d) > 1:
                moved = d[1:] ^ d[:-1]  # which bits differ from the previous frame of this id
                wm = w[1:]
                starts = np.concatenate([[0], np.flatnonzero(np.diff(wm)) + 1])
                np.bitwise_or.at(features.changed[arb_id], wm[starts], np.bitwise_or.reduceat(moved, starts))
            if learn_masks:
                features.or_mask[arb_id] |= int(np.bitwise_or.reduce(d))
                features.and_mask[arb_id] &= int(np.bitwise_and.reduce(d))
            elif baseline_masks and arb_id in baseline_masks[0]:
                or_mask, and_mask = np.uint64(baseline_masks[0][arb_id]), np.uint64(baseline_masks[1][arb_id])
                broken = ((d & ~or_mask) != 0) | ((~d & and_mask) != 0)
                features.novel[arb_id] += np.bincount(w[broken], minlength=axis.count).astype(np.int32)


@dataclass
class Baseline:
    """What 'healthy' looks like for one vehicle."""

    window_size: float
    mean: dict[int, float]
    std: dict[int, float]
    or_mask: dict[int, int]
    and_mask: dict[int, int]
    varies: dict[int, float]  # share of active windows in which the payload changed
    moving: dict[int, int]  # bits that change in at least 80% of active windows

    @property
    def ids(self) -> set[int]:
        return set(self.mean)


def _slices(start: float, end: float, window: float) -> Iterator[Axis]:
    total = max(1, int(np.ceil((end - start) / window)))
    for first in range(0, total, SLICE_WINDOWS):
        yield Axis(start + first * window, window, min(SLICE_WINDOWS, total - first))


def learn_baseline(source: ChunkSource, start: float, end: float, window: float = 1.0) -> Baseline:
    """Learn what healthy looks like from [start, end), one slice of time at a time."""
    n_windows: dict[int, int] = {}
    sum_count: dict[int, float] = {}
    sum_count_sq: dict[int, float] = {}
    active: dict[int, int] = {}
    active_moved: dict[int, int] = {}
    busy: dict[int, int] = {}
    bit_changed: dict[int, np.ndarray] = {}
    or_mask: dict[int, int] = {}
    and_mask: dict[int, int] = {}
    total_windows = 0
    for axis in _slices(start, end, window):
        features = WindowFeatures(axis)
        accumulate(features, source(axis.start, axis.start + axis.count * window), learn_masks=True)
        total_windows += axis.count
        for arb_id, counts in features.count.items():
            c = counts.astype(np.float64)
            sum_count[arb_id] = sum_count.get(arb_id, 0.0) + c.sum()
            sum_count_sq[arb_id] = sum_count_sq.get(arb_id, 0.0) + (c * c).sum()
            is_active = counts >= 3
            moved = features.high[arb_id] != features.low[arb_id]
            active[arb_id] = active.get(arb_id, 0) + int(is_active.sum())
            active_moved[arb_id] = active_moved.get(arb_id, 0) + int((is_active & moved).sum())
            changed = features.changed[arb_id][counts >= STUCK_MIN_FRAMES]
            busy[arb_id] = busy.get(arb_id, 0) + len(changed)
            tally = bit_changed.setdefault(arb_id, np.zeros(64, dtype=np.int64))
            for bit in range(64):
                tally[bit] += int(((changed >> np.uint64(63 - bit)) & np.uint64(1)).sum())
            or_mask[arb_id] = or_mask.get(arb_id, 0) | features.or_mask[arb_id]
            and_mask[arb_id] = and_mask.get(arb_id, int(FULL)) & features.and_mask[arb_id]
    mean, std, varies, moving = {}, {}, {}, {}
    for arb_id in sum_count:
        mean[arb_id] = sum_count[arb_id] / total_windows
        std[arb_id] = float(np.sqrt(max(0.0, sum_count_sq[arb_id] / total_windows - mean[arb_id] ** 2)))
        varies[arb_id] = active_moved[arb_id] / active[arb_id] if active[arb_id] else 0.0
        mask = 0
        if busy[arb_id] >= 5:
            for bit in range(64):
                if bit_changed[arb_id][bit] / busy[arb_id] >= 0.8:
                    mask |= 1 << (63 - bit)
        moving[arb_id] = mask
    return Baseline(window, mean, std, or_mask, and_mask, varies, moving)


@dataclass
class HealthyFlags:
    """How often each (id, kind) deviation fires on healthy data of the same vehicle."""

    counts: dict[tuple[int, str], int]
    windows: int

    def hits(self, arb_id: int, kind: str) -> int:
        return self.counts.get((arb_id, kind), 0)


def count_healthy_flags(source: ChunkSource, baseline: Baseline, start: float, end: float) -> HealthyFlags:
    counts: dict[tuple[int, str], int] = {}
    windows = 0
    for axis in _slices(start, end, baseline.window_size):
        features = WindowFeatures(axis)
        accumulate(
            features,
            source(axis.start, axis.start + axis.count * axis.size),
            learn_masks=False,
            baseline_masks=(baseline.or_mask, baseline.and_mask),
        )
        windows += axis.count
        for key, flags in flag_windows(features, baseline).items():
            counts[key] = counts.get(key, 0) + int(flags.sum())
    return HealthyFlags(counts, windows)


STUCK_MIN_FRAMES = 5
KINDS = ("silent", "rate_low", "rate_high", "novel_bits", "frozen", "stuck_bit", "new_id")


def flag_windows(features: WindowFeatures, baseline: Baseline) -> dict[tuple[int, str], np.ndarray]:
    """Boolean flag per (id, kind) over the windows of `features`.

    Rules (all relative to the healthy baseline of the same vehicle):
    * silent      no frame in a window where the baseline expects at least one
    * rate_low    frame count far below baseline, but not zero
    * rate_high   frame count far above baseline
    * novel_bits  at least 2 frames set/clear a bit the baseline never did
    * frozen      payload identical across >= 3 frames, though it normally moves
    * stuck_bit   a bit that moves in nearly every healthy window did not move
    * new_id      the id never appears in the baseline

    Keys of CAN FD lanes (payload bytes 8 and up, ``id | lane << 29``) get the
    payload rules only: their timing is the message's own, already tested on lane 0.
    """
    flags: dict[tuple[int, str], np.ndarray] = {}
    for arb_id, counts in features.count.items():
        is_lane = (arb_id >> LANE_SHIFT) != 0
        if arb_id not in baseline.mean:
            if not is_lane:
                flags[(arb_id, "new_id")] = counts > 0
            continue
        mean = baseline.mean[arb_id]
        sigma = max(baseline.std[arb_id], 0.1 * mean, 0.3)
        z = (counts - mean) / sigma
        silent = (counts == 0) & (mean >= 1.0)
        flags[(arb_id, "silent")] = silent
        flags[(arb_id, "rate_low")] = (z < -3) & (counts > 0) & (counts < 0.75 * mean)
        flags[(arb_id, "rate_high")] = (z > 3) & (counts > 1.25 * mean)
        flags[(arb_id, "novel_bits")] = features.novel[arb_id] >= 2
        frozen = (counts >= 3) & (features.low[arb_id] == features.high[arb_id])
        flags[(arb_id, "frozen")] = frozen & (baseline.varies[arb_id] >= 0.5)
        moving = np.uint64(baseline.moving[arb_id])
        stuck = (counts >= STUCK_MIN_FRAMES) & ((moving & ~features.changed[arb_id]) != 0)
        flags[(arb_id, "stuck_bit")] = stuck & ~flags[(arb_id, "frozen")]
        if is_lane:
            for kind in ("silent", "rate_low", "rate_high"):
                del flags[(arb_id, kind)]
    return flags
