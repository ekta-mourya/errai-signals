"""Signal-level evidence: decoded values, not raw bits.

Message-level flags (windows.py) look at timing and payload bits. They miss a
*masquerade*: a sender replaced by an impostor that keeps the timing and sends
values that look normal one at a time. What gives it away is how decoded signals
relate to each other: a speedometer that leaves the wheel speeds behind, a
reverse light on while the gear is not in reverse.

For every decoded signal and one-second window we keep the last value, the
smallest and largest value and the frame count. A healthy log teaches:

* the range of each signal,
* whether it normally moves,
* *relations*: pairs of continuous signals that track each other (|r| >= 0.95
  over windows), with a straight-line fit and how far healthy windows stray
  from it,
* *state constraints*: pairs of discrete signals (2 to 8 values) where some
  combination of values never occurs although, if the two were unrelated, it
  would have been expected at least 20 times.

Flags per window (kinds as named in the ranking):

* sig_range     a value left the healthy range (by more than 1 % of it)
* sig_frozen    a signal that moves in most healthy windows did not move
* sig_relation  most of a signal's relations broke (residual over 3x the
                healthy 99.9th percentile)
* sig_state     most of a signal's state constraints broke (an unseen combination)

A relation or constraint involves two signals; the signal is flagged only when
more than half of *its* relations broke, so the impostor (all its relations
break) is flagged and a partner with two or more relations (one breaks) is not.
A signal with a single partner ties with it.

Flags are per message id, scored with the same Ochiai formula and
self-reference as the message-level ranker (`rca.rank_flags`).

Input is a table: `ts` (float64), `arb_id` (int), `values` (float32, one
column per signal slot of the message, NaN where a message has fewer signals).
`load_signal_table` reads ROAD-style signal extractions; `decode_frames`
builds the same table from raw frames and a DBC.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from .rca import RcaResult, rank_flags
from .windows import Axis

RANGE_MARGIN = 0.01  # share of the healthy span a value may exceed it by
MOVING_SHARE = 0.5  # a signal "moves" if it changes within at least this share of its active healthy windows
MIN_ACTIVE_FRAMES = 3  # frames a window needs before "did not move" counts
CONTINUOUS_MIN_VALUES = 9  # distinct healthy values for a signal to count as continuous
RELATION_MIN_CORR = 0.95
RELATION_MAX_PARTNERS = 3
RELATION_RESIDUAL_FACTOR = 3.0
RELATION_MIN_VARYING = 0.10  # share of windows in which a continuous signal's last value changes
STATE_MAX_VALUES = 8
STATE_MIN_EXPECTED = 20.0  # expected count of a missing combination, if the two signals were unrelated
STATE_MAX_PARTNERS = 5
HOLD_WINDOWS = 5  # a message's last value is carried forward this many empty windows when pairing signals
KINDS = ("sig_range", "sig_frozen", "sig_relation", "sig_state")

SignalKey = tuple[int, int]  # (arb_id, signal slot)


@dataclass
class SignalTable:
    ts: np.ndarray
    arb_id: np.ndarray
    values: np.ndarray  # (rows, slots) float32, NaN where the message has no such signal
    names: dict[SignalKey, str] = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.ts)


def load_signal_table(path, label: bool = False):
    """ROAD `signal_extractions` layout: Label, Time, ID, Signal_1_of_ID ... (Parquet or CSV)."""
    frame = pd.read_parquet(path) if str(path).endswith(".parquet") else pd.read_csv(path)
    slots = [c for c in frame.columns if c.startswith("Signal_")]
    table = SignalTable(
        frame["Time"].to_numpy(np.float64),
        frame["ID"].to_numpy(np.int64),
        frame[slots].to_numpy(np.float32),
    )
    return (table, frame["Label"].to_numpy()) if label else table


def decode_frames(frames: dict, database, model=None) -> SignalTable:
    """Decode raw frames (`ts`, `arb_id`, `data`, optional `dlc` and `data_tail`) with a cantools database.

    Each distinct payload of a message is decoded once, so long logs stay fast.
    Messages the DBC does not define are left out. With `model` (an
    `architecture.ArchitectureModel` of the same DBC), bus ids are matched the way
    the rest of Errai matches them: exactly, or by PGN for J1939 messages. With
    `data_tail`, CAN FD messages are decoded from their whole payload."""
    by_frame = {m.frame_id: m for m in database.messages}
    unique_ids = np.unique(np.asarray(frames["arb_id"], dtype=np.int64))
    message_of: dict[int, object] = {}
    for arb_id in unique_ids.tolist():
        if model is not None:
            info = model.find(arb_id)
            message = by_frame.get(info.frame_id) if info is not None else None
        else:
            message = by_frame.get(arb_id)
        if message is not None:
            message_of[arb_id] = message
    slots = max((len(m.signals) for m in database.messages), default=0)
    keep = np.isin(frames["arb_id"], list(message_of))
    ts, ids, data = frames["ts"][keep], frames["arb_id"][keep].astype(np.int64), frames["data"][keep]
    tails = frames.get("data_tail")
    tails = [t for t, k in zip(tails, keep) if k] if tails is not None else None
    values = np.full((len(ts), slots), np.nan, dtype=np.float32)
    names: dict[SignalKey, str] = {}
    for arb_id in np.unique(ids):
        message = message_of[int(arb_id)]
        rows = np.flatnonzero(ids == arb_id)
        if tails is not None and message.length > 8:
            whole = [int(data[r]).to_bytes(8, "big") + bytes(tails[r]) for r in rows]
            lookup: dict[bytes, int] = {}
            inverse = np.array([lookup.setdefault(p, len(lookup)) for p in whole], dtype=np.int64)
            unique = list(lookup)
        else:
            unique_int, inverse = np.unique(data[rows], return_inverse=True)
            unique = [int(payload).to_bytes(8, "big") for payload in unique_int]
        table = np.full((len(unique), len(message.signals)), np.nan, dtype=np.float32)
        for i, payload in enumerate(unique):
            try:
                decoded = message.decode(payload[: message.length], decode_choices=False)
            except Exception:  # noqa: BLE001 - a payload the DBC cannot decode stays NaN
                continue
            for j, signal in enumerate(message.signals):
                value = decoded.get(signal.name)
                if isinstance(value, (int, float)):
                    table[i, j] = value
        values[rows, : len(message.signals)] = table[inverse]
        for j, signal in enumerate(message.signals):
            names[(int(arb_id), j)] = f"{message.name}.{signal.name}"
    return SignalTable(ts, ids, values, names)


@dataclass
class SignalWindows:
    """Per (id, slot) and window: last value (held forward), min, max, frame count."""

    axis: Axis
    last: dict[SignalKey, np.ndarray]
    held: dict[SignalKey, np.ndarray]
    low: dict[SignalKey, np.ndarray]
    high: dict[SignalKey, np.ndarray]
    count: dict[SignalKey, np.ndarray]
    occupied: np.ndarray
    parts: list[tuple[int, int]] = field(default_factory=list)  # (first window, windows) of each recording, if joined


def signal_windows(table: SignalTable, axis: Axis) -> SignalWindows:
    window = axis.index(table.ts)
    inside = (window >= 0) & (window < axis.count)
    occupied = np.zeros(axis.count, dtype=bool)
    occupied[np.unique(window[inside])] = True
    last, held, low, high, count = {}, {}, {}, {}, {}
    for arb_id in np.unique(table.arb_id[inside]):
        rows = np.flatnonzero(inside & (table.arb_id == arb_id))
        w = window[rows]
        for slot in range(table.values.shape[1]):
            v = table.values[rows, slot]
            ok = ~np.isnan(v)
            if not ok.any():
                continue
            frame = pd.DataFrame({"w": w[ok], "v": v[ok]})
            grouped = frame.groupby("w")["v"]
            index = grouped.size().index.to_numpy()
            key = (int(arb_id), slot)
            arrays = {name: np.full(axis.count, np.nan, dtype=np.float32) for name in ("last", "low", "high")}
            arrays["last"][index] = grouped.last().to_numpy()
            arrays["low"][index] = grouped.min().to_numpy()
            arrays["high"][index] = grouped.max().to_numpy()
            n = np.zeros(axis.count, dtype=np.int32)
            n[index] = grouped.size().to_numpy()
            last[key], low[key], high[key], count[key] = arrays["last"], arrays["low"], arrays["high"], n
            held[key] = pd.Series(arrays["last"]).ffill(limit=HOLD_WINDOWS).to_numpy(np.float32)
    return SignalWindows(axis, last, held, low, high, count, occupied)


@dataclass
class Relation:
    a: SignalKey
    b: SignalKey
    slope: float
    intercept: float
    limit: float


@dataclass
class Constraint:
    a: SignalKey
    b: SignalKey
    values_a: np.ndarray  # healthy values of a, sorted
    values_b: np.ndarray
    seen: np.ndarray  # (len(values_a), len(values_b)) bool: combination occurred in healthy windows


@dataclass
class SignalBaseline:
    low: dict[SignalKey, float]
    high: dict[SignalKey, float]
    moves: dict[SignalKey, bool]
    relations: list[Relation]
    constraints: list[Constraint]


def learn_signal_baseline(windows: SignalWindows, learn: np.ndarray) -> SignalBaseline:
    """Learn from the windows where `learn` is True."""
    low, high, moves = {}, {}, {}
    continuous, discrete = [], []
    for key, n in windows.count.items():
        mask = learn & (n > 0)
        if not mask.any():
            continue
        low[key] = float(np.nanmin(windows.low[key][mask]))
        high[key] = float(np.nanmax(windows.high[key][mask]))
        active = mask & (n >= MIN_ACTIVE_FRAMES)
        moved = active & (windows.high[key] > windows.low[key])
        moves[key] = bool(active.sum()) and moved.sum() / active.sum() >= MOVING_SHARE
        values = np.unique(windows.last[key][mask])
        held = windows.held[key][learn]
        changes = np.mean(np.diff(held[~np.isnan(held)]) != 0) if (~np.isnan(held)).sum() > 1 else 0.0
        if len(values) >= CONTINUOUS_MIN_VALUES and changes >= RELATION_MIN_VARYING:
            continuous.append(key)
        elif 2 <= len(values) <= STATE_MAX_VALUES:
            discrete.append(key)
    return SignalBaseline(low, high, moves, _learn_relations(windows, learn, continuous), _learn_constraints(windows, learn, discrete))


def _learn_relations(windows: SignalWindows, learn: np.ndarray, keys: list[SignalKey]) -> list[Relation]:
    if len(keys) < 2:
        return []
    matrix = np.stack([windows.held[k][learn] for k in keys])
    frame = pd.DataFrame(matrix.T)
    corr = frame.corr(min_periods=30).to_numpy().copy()
    np.fill_diagonal(corr, 0.0)
    corr = np.nan_to_num(corr)
    chosen: set[tuple[int, int]] = set()
    for i in range(len(keys)):
        best = np.argsort(-np.abs(corr[i]))[:RELATION_MAX_PARTNERS]
        for j in best:
            if abs(corr[i, j]) >= RELATION_MIN_CORR:
                chosen.add((min(i, j), max(i, j)))
    relations = []
    for i, j in sorted(chosen):
        x, y = matrix[i], matrix[j]
        ok = ~np.isnan(x) & ~np.isnan(y)
        if ok.sum() < 30:
            continue
        slope, intercept = np.polyfit(x[ok].astype(np.float64), y[ok].astype(np.float64), 1)
        residual = np.abs(y[ok] - (slope * x[ok] + intercept))
        span = float(np.nanmax(y[ok]) - np.nanmin(y[ok])) or 1.0
        limit = max(RELATION_RESIDUAL_FACTOR * float(np.quantile(residual, 0.999)), 1e-3 * span)
        relations.append(Relation(keys[i], keys[j], float(slope), float(intercept), limit))
    return relations


def _codes(values: np.ndarray, levels: np.ndarray) -> np.ndarray:
    """Index of each value in `levels`; -1 for NaN or a value not in `levels`."""
    codes = np.full(len(values), -1, dtype=np.int64)
    ok = ~np.isnan(values)
    position = np.searchsorted(levels, values[ok])
    position = np.clip(position, 0, len(levels) - 1)
    match = levels[position] == values[ok]
    codes[np.flatnonzero(ok)[match]] = position[match]
    return codes


def _learn_constraints(windows: SignalWindows, learn: np.ndarray, keys: list[SignalKey]) -> list[Constraint]:
    if len(keys) < 2:
        return []
    levels, codes = {}, {}
    for key in keys:
        column = windows.held[key][learn]
        levels[key] = np.unique(column[~np.isnan(column)])
        codes[key] = _codes(column, levels[key])
    width = STATE_MAX_VALUES
    candidates: list[tuple[float, Constraint]] = []
    for index, a in enumerate(keys):
        ca = codes[a]
        for b in keys[index + 1 :]:
            cb = codes[b]
            ok = (ca >= 0) & (cb >= 0)
            n = int(ok.sum())
            if n < 60:
                continue
            table = np.bincount(ca[ok] * width + cb[ok], minlength=width * width).reshape(width, width)
            table = table[: len(levels[a]), : len(levels[b])]
            rows, cols = table.sum(axis=1), table.sum(axis=0)
            if (rows > 0).sum() < 2 or (cols > 0).sum() < 2:
                continue
            missing = table == 0
            if not missing.any():
                continue
            expected = np.outer(rows, cols) / n
            strength = float(expected[missing].min())
            if strength >= STATE_MIN_EXPECTED:
                candidates.append((strength, Constraint(a, b, levels[a], levels[b], table > 0)))
    per_key: dict[SignalKey, int] = {}
    kept = []
    for _, constraint in sorted(candidates, key=lambda item: -item[0]):
        if per_key.get(constraint.a, 0) >= STATE_MAX_PARTNERS or per_key.get(constraint.b, 0) >= STATE_MAX_PARTNERS:
            continue
        per_key[constraint.a] = per_key.get(constraint.a, 0) + 1
        per_key[constraint.b] = per_key.get(constraint.b, 0) + 1
        kept.append(constraint)
    return kept


def flag_signal_windows(windows: SignalWindows, baseline: SignalBaseline) -> dict[tuple[int, str], np.ndarray]:
    """Boolean flags per (id, kind) over the windows of `windows`."""
    n = windows.axis.count
    per_signal: dict[tuple[SignalKey, str], np.ndarray] = {}
    for key, count in windows.count.items():
        if key not in baseline.low:
            continue
        span = (baseline.high[key] - baseline.low[key]) or 1.0
        margin = RANGE_MARGIN * span
        with np.errstate(invalid="ignore"):
            out = (windows.low[key] < baseline.low[key] - margin) | (windows.high[key] > baseline.high[key] + margin)
        per_signal[(key, "sig_range")] = out & (count > 0)
        if baseline.moves[key]:
            per_signal[(key, "sig_frozen")] = (count >= MIN_ACTIVE_FRAMES) & (windows.high[key] == windows.low[key])

    def vote(pairs, broken_of) -> None:
        tally: dict[SignalKey, list[np.ndarray]] = {}
        for pair in pairs:
            if pair.a not in windows.held or pair.b not in windows.held:
                continue
            broken = broken_of(pair)
            tally.setdefault(pair.a, []).append(broken)
            tally.setdefault(pair.b, []).append(broken)
        return tally

    def relation_broken(r: Relation) -> np.ndarray:
        x, y = windows.held[r.a], windows.held[r.b]
        with np.errstate(invalid="ignore"):
            return np.nan_to_num(np.abs(y - (r.slope * x + r.intercept)) > r.limit, nan=False)

    def constraint_broken(c: Constraint) -> np.ndarray:
        x, y = windows.held[c.a], windows.held[c.b]
        present = ~np.isnan(x) & ~np.isnan(y)
        ca, cb = _codes(x, c.values_a), _codes(y, c.values_b)
        known = (ca >= 0) & (cb >= 0)
        out = present & ~known  # a value never seen in healthy windows: the combination is new too
        out[known] = ~c.seen[ca[known], cb[known]]
        return out

    for kind, pairs, broken_of in (
        ("sig_relation", baseline.relations, relation_broken),
        ("sig_state", baseline.constraints, constraint_broken),
    ):
        for key, votes in vote(pairs, broken_of).items():
            stacked = np.stack(votes)
            per_signal[(key, kind)] = stacked.sum(axis=0) > 0.5 * len(votes)  # strict majority of its pairs

    flags: dict[tuple[int, str], np.ndarray] = {}
    for (key, kind), mask in per_signal.items():
        target = flags.setdefault((key[0], kind), np.zeros(n, dtype=bool))
        target |= mask
    return flags


@dataclass
class SignalPassing:
    counts: dict[tuple[int, str], int]
    windows: int

    def hits(self, arb_id: int, kind: str) -> int:
        return self.counts.get((arb_id, kind), 0)


def count_signal_flags(windows: SignalWindows, baseline: SignalBaseline, healthy: np.ndarray) -> SignalPassing:
    """How often each flag fired in the healthy (held-out) windows; windows with no data do not count."""
    mask = healthy & windows.occupied
    flags = flag_signal_windows(windows, baseline)
    return SignalPassing({key: int(f[mask].sum()) for key, f in flags.items()}, int(mask.sum()))


def windows_of(table: SignalTable, window: float = 1.0) -> SignalWindows:
    first, last = float(table.ts.min()), float(table.ts.max())
    return signal_windows(table, Axis(first, window, int(math.ceil((last - first) / window)) + 1))


def join_windows(parts: list[SignalWindows], gap: int = 60) -> SignalWindows:
    """Several healthy recordings one after another, `gap` empty windows between them.

    Windows are summarised per recording first, so memory follows the windows, not the frames."""
    sizes = [p.axis.count for p in parts]
    total = sum(sizes) + gap * (len(parts) - 1)
    offsets = np.cumsum([0] + [s + gap for s in sizes[:-1]])
    keys = sorted({k for p in parts for k in p.count})
    out = {name: {} for name in ("last", "held", "low", "high", "count")}
    for key in keys:
        for name in out:
            dtype = np.int32 if name == "count" else np.float32
            out[name][key] = np.zeros(total, dtype=dtype) if name == "count" else np.full(total, np.nan, dtype=dtype)
        for part, offset in zip(parts, offsets):
            if key in part.count:
                for name in out:
                    out[name][key][offset : offset + part.axis.count] = getattr(part, name)[key]
    occupied = np.zeros(total, dtype=bool)
    for part, offset in zip(parts, offsets):
        occupied[offset : offset + part.axis.count] = part.occupied
    axis = Axis(parts[0].axis.start, parts[0].axis.size, total)
    spans = [(int(o), int(s)) for o, s in zip(offsets, sizes)]
    return SignalWindows(axis, out["last"], out["held"], out["low"], out["high"], out["count"], occupied, spans)


def build_signal_baseline(windows: SignalWindows, learn_share: float = 0.6):
    """Learn from the first `learn_share` of each healthy recording; count healthy flags on the rest of each.

    Splitting each recording, not the joined timeline, keeps the learned and the checked windows
    under the same conditions: a whole recording never ends up only on the checking side."""
    parts = windows.parts or [(0, windows.axis.count)]
    learn = np.zeros(windows.axis.count, dtype=bool)
    check = np.zeros(windows.axis.count, dtype=bool)
    for offset, size in parts:
        split = offset + int(learn_share * size)
        learn[offset:split] = True
        check[split : offset + size] = True
    baseline = learn_signal_baseline(windows, learn & windows.occupied)
    return baseline, count_signal_flags(windows, baseline, check)


def locate_signals(
    table: SignalTable,
    baseline: SignalBaseline,
    passing: SignalPassing,
    axis: Axis,
    t0: float,
    before: float = 5.0,
    after: float = 10.0,
    self_reference: bool = True,
) -> RcaResult:
    """Rank message ids by signal-level evidence for a failure noticed at `t0`."""
    windows = signal_windows(table, axis)
    flags = flag_signal_windows(windows, baseline)
    return rank_flags(flags, windows.occupied, passing, axis, t0, before, after, self_reference=self_reference)
