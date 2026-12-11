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

Self-reference. The healthy log is usually a different drive from the failing
one, so some ids look abnormal for reasons that have nothing to do with the
failure: an id the healthy drive never sent, payload values it never reached.
Those flags are on for the whole failing drive, before the failure too. The
windows of the failing run that end well before the failure (`guard` seconds
before the failing windows start) are therefore also counted as passing
windows. A deviation present before the failure is a property of this drive,
not of the failure; one no more frequent during the failure than before it
is not ranked at all. If the failing run has fewer than `MIN_REFERENCE` such
windows, the windows just before the failing windows are used without the
guard (`reference_mode` = "short"), as long as there are `MIN_SHORT_REFERENCE`
of them: a short look is better than none when the healthy log is a poor match,
but a failure that began earlier than it was noticed can then be discounted.
With even fewer, nothing changes and the result says so (`reference_windows` = 0).
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from typing import Iterable

import numpy as np

from .frames import lane_bytes, split_key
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
    payload_bytes: str = ""  # set when the evidence is in a CAN FD payload past byte 7, e.g. "payload bytes 8-15"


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
    reference_windows: int = 0  # windows of the failing run, before the failure, used as passing windows
    reference_mode: str = "none"  # "long" (with the guard), "short" (no guard) or "none"
    drive_specific_ids: list[int] = field(default_factory=list)  # ids abnormal in most reference windows

    def top_ids(self, k: int) -> list[int]:
        return [s.arb_id for s in self.suspects[:k]]

    def to_dict(self) -> dict:
        return asdict(self)


GUARD_S = 30.0  # gap between the reference windows and the failing windows: the failure may begin before it is noticed
MIN_REFERENCE = 10  # fewer reference windows than this with the guard, and the short reference is tried
MIN_SHORT_REFERENCE = 3  # fewer windows than this before the failing windows, and self-reference is not used
DRIVE_SPECIFIC_SHARE = 0.5  # an id flagged in at least this share of reference windows is reported as drive-specific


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
    guard: float = GUARD_S,
    self_reference: bool = True,
) -> RcaResult:
    """Rank suspects for a failure noticed at `t0`.

    `axis` is the window grid of the failing run; failing windows are those
    within [t0 - before, t0 + after]. `passing` (from `count_healthy_flags`)
    holds how often each flag fired on healthy data; every healthy window is a passing test.
    With `self_reference`, windows of the failing run that end `guard` seconds before
    the failing windows are passing tests too (see the module docstring).
    """
    failing = WindowFeatures(axis)
    accumulate(failing, failing_chunks, learn_masks=False, baseline_masks=(baseline.or_mask, baseline.and_mask))
    occupied = np.zeros(axis.count, dtype=bool)
    for counts in failing.count.values():
        occupied |= counts > 0
    return rank_flags(flag_windows(failing, baseline), occupied, passing, axis, t0, before, after, top, guard, self_reference)


def rank_flags(
    failing_flags: dict[tuple[int, str], np.ndarray],
    occupied: np.ndarray,
    passing,
    axis: Axis,
    t0: float,
    before: float = 5.0,
    after: float = 10.0,
    top: int = 10,
    guard: float = GUARD_S,
    self_reference: bool = True,
) -> RcaResult:
    """Score (id, kind) flags of a failing run against passing windows and rank the ids.

    Shared by the message-level ranker (`locate`) and the signal-level one (`signals.py`).
    `occupied` marks the windows of the failing run that hold any data. `passing` needs
    `hits(arb_id, kind)` and `windows`.
    """
    first = max(0, int(math.floor((t0 - before - axis.start) / axis.size)))
    last = min(axis.count - 1, int(math.floor((t0 + after - axis.start) / axis.size)))
    failing_total = last - first + 1

    # Reference windows: inside the log (some frame arrived) and ending `guard` seconds before the failing windows.
    reference = np.zeros(axis.count, dtype=bool)
    mode = "none"
    if self_reference and occupied.any():
        log_first = int(np.argmax(occupied))
        reference_end = first - int(math.ceil(guard / axis.size))
        if reference_end - log_first >= MIN_REFERENCE:
            reference[log_first:reference_end] = True
            mode = "long"
        elif first - log_first >= MIN_SHORT_REFERENCE:
            reference[log_first:first] = True
            mode = "short"
    reference_total = int(reference.sum())

    best: dict[int, Suspect] = {}
    drive_specific: set[int] = set()
    for (key, kind), flags in failing_flags.items():
        arb_id, lane = split_key(key)
        reference_hit = int(flags[reference].sum()) if reference_total else 0
        if reference_total and reference_hit >= DRIVE_SPECIFIC_SHARE * reference_total:
            drive_specific.add(arb_id)
        in_failure = flags[first : last + 1]
        failing_hit = int(in_failure.sum())
        if not failing_hit:
            continue
        if reference_total and failing_hit / failing_total <= reference_hit / reference_total:
            continue  # no more frequent during the failure than before it: it cannot explain the failure
        passing_hit = passing.hits(key, kind) + reference_hit
        score = ochiai(failing_hit, passing_hit, failing_total)
        onset = first + int(np.argmax(in_failure))
        suspect = Suspect(arb_id, kind, score, failing_hit, passing_hit, axis.time_of(onset), payload_bytes=lane_bytes(lane) if lane else "")
        current = best.get(arb_id)
        if current is None or (suspect.score, -suspect.first_flag_time) > (current.score, -current.first_flag_time):
            best[arb_id] = suspect

    ranked = sorted(best.values(), key=lambda s: (-s.score, s.first_flag_time, s.arb_id))[:top]
    result = RcaResult(t0, failing_total, passing.windows + reference_total, ranked, log_start=axis.start)
    result.reference_windows = reference_total
    result.reference_mode = mode
    result.drive_specific_ids = sorted(drive_specific)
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
        "sig_range": "check the sender's input for this signal; its value left the range seen in healthy operation",
        "sig_frozen": "check the sender's input for this signal; it stopped changing although it normally moves",
        "sig_relation": "compare this signal with the signals it normally tracks; check which source disagrees with the others",
        "sig_state": "check the sender of this signal; it took a value that never occurs together with the other signals' states",
    }[top.kind]
    where = f", {top.payload_bytes}" if top.payload_bytes else ""
    text = f"Verify id 0x{top.arb_id:X} first ({top.kind}{where}): {action}."
    if len(ranked) > 1 and ranked[1].score >= 0.8 * top.score:
        text += f" To separate it from 0x{ranked[1].arb_id:X}, repeat the test with only one of them disturbed."
    return text


def _episodes(flags: dict, ranked: list[Suspect], axis: Axis) -> list[dict]:
    """Consecutive flagged windows of the ranked ids, merged into episodes."""
    wanted = {s.arb_id for s in ranked}
    episodes = []
    for (key, kind), mask in flags.items():
        arb_id, _lane = split_key(key)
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

