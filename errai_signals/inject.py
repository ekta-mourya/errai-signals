"""Inject a known fault into a healthy capture, so the right answer is known.

Public logs rarely come with a root cause. Injecting one gives ground truth
without guessing. Each fault touches exactly one arbitration id from a given
time onward; `truth` names it.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

FAULTS = ("drop", "freeze", "stuck_bit", "rate_halved")


@dataclass
class Injected:
    chunk: dict
    fault: str
    arb_id: int
    start: float


def inject(
    chunk: dict, fault: str, arb_id: int, start: float, rng: np.random.Generator, bit: int | None = None
) -> Injected:
    """Return a copy of `chunk` with `fault` applied to `arb_id` from `start`.

    For `stuck_bit`, `bit` (0 = top bit of byte 0) is the bit to hold; if not
    given, one that toggles before `start` is picked."""
    ts, ids, data = chunk["ts"], chunk["arb_id"], chunk["data"].copy()
    hit = (ids == arb_id) & (ts >= start)
    keep = np.ones(len(ts), dtype=bool)

    if fault == "drop":
        keep[hit] = False
    elif fault == "freeze":
        before = np.flatnonzero((ids == arb_id) & (ts < start))
        frozen_value = data[before[-1]] if len(before) else data[np.flatnonzero(hit)[0]]
        data[hit] = frozen_value
    elif fault == "stuck_bit":
        earlier = data[(ids == arb_id) & (ts < start)]
        if bit is None:
            movable = [
                b for b in range(64) if 0 < int(((earlier >> np.uint64(63 - b)) & np.uint64(1)).sum()) < len(earlier)
            ]
            bit = int(rng.choice(movable)) if movable else 63
        mask = np.uint64(1) << np.uint64(63 - bit)
        mostly_zero = int(((earlier & mask) != 0).sum()) < len(earlier) / 2 if len(earlier) else True
        data[hit] = (data[hit] | mask) if mostly_zero else (data[hit] & ~mask)
    elif fault == "rate_halved":
        indices = np.flatnonzero(hit)
        keep[indices[1::2]] = False
    else:
        raise ValueError(f"unknown fault {fault!r}")

    out = {name: (data if name == "data" else column)[keep] for name, column in chunk.items()}
    return Injected(out, fault, arb_id, start)
