"""Rank which CAN id is the most likely origin of a failure.

This is Errai Replay's method moved from code to signals. Replay asks "which
line ran in the failing tests and not in the passing ones". Here the "tests"
are one-second windows of the log, the "line" is an (id, kind of deviation)
pair, and the Ochiai score is the same formula:

    failed_and_ran / sqrt(total_failing * (failed_and_ran + passed_and_ran))

Failing windows come from the failing run around the time the failure was
noticed. Passing windows come from healthy data of the same vehicle. The
output is a ranked list of suspects with the evidence behind each one, and the
test that would tell the top two apart. It does not fix anything.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Iterable

import numpy as np

from .windows import Axis, Baseline, HealthyFlags, WindowFeatures, accumulate, flag_windows


@dataclass
class Suspect:
    arb_id: int
    kind: str
    score: float
    failing_windows: int
    passing_windows: int
    first_flag_time: float
    note: str = ""


@dataclass
class RcaResult:
    t0: float
    failing_window_count: int
    passing_window_count: int
    suspects: list[Suspect] = field(default_factory=list)
    confidence: float = 0.0
    log_start: float = 0.0  # time of the first window, so briefs can say 'seconds into the log'
    next_test: str = ""
    episodes: list[dict] = field(default_factory=list)

    def top_ids(self, k: int) -> list[int]:
        return [s.arb_id for s in self.suspects[:k]]

    def to_dict(self) -> dict:
        return asdict(self)


def ochiai(failing_hit: int, passing_hit: int, failing_total: int) -> float:
    denominator = math.sqrt(failing_total * (failing_hit + passing_hit))
    return failing_hit / denominator if denominator else 0.0


def locate(
    failing_chunks: Iterable[dict],
    baseline: Baseline,
    passing: HealthyFlags,
    axis: Axis,
    t0: float,
    before: float = 5.0,
    after: float = 10.0,
    top: int = 10,
) -> RcaResult:
    """Rank suspects for a failure noticed at `t0`.

    `axis` is the window grid of the failing run; failing windows are those
    within [t0 - before, t0 + after]. `passing` (from `count_healthy_flags`)
    holds how often each flag fired on healthy data; every healthy window is a passing test.
    """
    failing = WindowFeatures(axis)
    accumulate(failing, failing_chunks, learn_masks=False, baseline_masks=(baseline.or_mask, baseline.and_mask))

    first = max(0, int(math.floor((t0 - before - axis.start) / axis.size)))
    last = min(axis.count - 1, int(math.floor((t0 + after - axis.start) / axis.size)))
    failing_flags = flag_windows(failing, baseline)
    failing_total = last - first + 1

    best: dict[int, Suspect] = {}
    for (arb_id, kind), flags in failing_flags.items():
        in_failure = flags[first : last + 1]
        failing_hit = int(in_failure.sum())
        if not failing_hit:
            continue
        passing_hit = passing.hits(arb_id, kind)
        score = ochiai(failing_hit, passing_hit, failing_total)
        onset = first + int(np.argmax(in_failure))
        suspect = Suspect(arb_id, kind, score, failing_hit, passing_hit, axis.time_of(onset))
        current = best.get(arb_id)
        if current is None or (suspect.score, -suspect.first_flag_time) > (current.score, -current.first_flag_time):
            best[arb_id] = suspect

    ranked = sorted(best.values(), key=lambda s: (-s.score, s.first_flag_time, s.arb_id))[:top]
    result = RcaResult(t0, failing_total, passing.windows, ranked, log_start=axis.start)
    if ranked:
        margin = ranked[0].score - (ranked[1].score if len(ranked) > 1 else 0.0)
        result.confidence = round(0.5 * ranked[0].score + 0.5 * margin, 3)
        result.next_test = _next_test(ranked)
    result.episodes = _episodes(failing_flags, ranked, axis)
    return result


def _next_test(ranked: list[Suspect]) -> str:
    top = ranked[0]
    action = {
        "silent": "power-cycle or isolate the sender and check that it transmits again",
        "rate_low": "log the sender's bus load and error counters while repeating the failing step",
        "rate_high": "check for a second transmitter using this id (filter by source, or unplug suspect nodes in turn)",
        "novel_bits": "replay the healthy log, then flip only this id's bits and see if the symptom follows",
        "frozen": "check the sender's input signal and its watchdog; confirm the payload moves when the input moves",
        "stuck_bit": "check the sensor or input behind the stuck bit; confirm it toggles when the physical input changes",
        "new_id": "identify which node sends this id; it did not appear in healthy operation",
    }[top.kind]
    text = f"Verify id 0x{top.arb_id:X} first ({top.kind}): {action}."
    if len(ranked) > 1 and ranked[1].score >= 0.8 * top.score:
        text += f" To separate it from 0x{ranked[1].arb_id:X}, repeat the test with only one of them disturbed."
    return text


def _episodes(flags: dict, ranked: list[Suspect], axis: Axis) -> list[dict]:
    """Consecutive flagged windows of the ranked ids, merged into episodes."""
    wanted = {s.arb_id for s in ranked}
    episodes = []
    for (arb_id, kind), mask in flags.items():
        if arb_id not in wanted or not mask.any():
            continue
        edges = np.diff(np.concatenate([[0], mask.astype(np.int8), [0]]))
        for begin, end in zip(np.flatnonzero(edges == 1), np.flatnonzero(edges == -1)):
            episodes.append(
                {
                    "arb_id": arb_id,
                    "kind": kind,
                    "start": axis.time_of(int(begin)),
                    "end": axis.time_of(int(end)),
                }
            )
    return sorted(episodes, key=lambda e: (e["start"], e["arb_id"]))

