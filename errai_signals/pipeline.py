"""Failing log + healthy log of the same vehicle -> findings, brief and timeline.

Both logs are read as streams of time slices, so the size of a log does not
change the memory needed.
"""

from __future__ import annotations

import json
from pathlib import Path

import numpy as np

from .architecture import load_dbc
from .dlt import dlt_context
from .benchmark import AFTER, BEFORE, DETECTION_DELAY
from .language import LanguageModel, build_facts, write_brief
from .rca import locate
from .signals import build_signal_baseline, decode_frames, locate_signals, windows_of
from .timeline import render_timeline
from .windows import Axis, count_healthy_flags, learn_baseline, parquet_source, time_span

HEALTHY_LEARN_SHARE = 0.6  # first 60% of the healthy log is the baseline, the rest is held out
CONTEXT_S = 30.0  # seconds shown either side of the failure in the timeline
REFERENCE_S = 300.0  # seconds of the failing log read before the failure, for self-reference (see rca.py)


def first_attack_time(path: Path | str) -> float | None:
    """Earliest frame labelled as an attack (labelled datasets only), found by streaming."""
    first, last = time_span(path)
    source = parquet_source(path)
    earliest = None
    for chunk in source(first, last + 1e-6):
        hit = chunk["label"] == 1
        if hit.any():
            earliest = float(chunk["ts"][hit].min()) if earliest is None else min(earliest, float(chunk["ts"][hit].min()))
    return earliest


def analyse(
    failing_path: Path | str,
    healthy_path: Path | str,
    t0: float | None = None,
    use_labels: bool = False,
    dbc_path: Path | str | None = None,
    model: LanguageModel | None = None,
    out_dir: Path | str | None = None,
    dlt_path: Path | str | None = None,
    dlt_offset: float = 0.0,
) -> dict:
    """Run the whole chain. `t0` is when the failure was noticed (seconds, log clock).

    `use_labels` sets t0 from the first attack-labelled frame; it exists only for
    datasets that carry labels (AutoCAN) and is never used to rank suspects.
    """
    h_first, h_last = time_span(healthy_path)
    split = h_first + HEALTHY_LEARN_SHARE * (h_last - h_first)
    healthy = parquet_source(healthy_path)
    baseline = learn_baseline(healthy, h_first, split)
    passing = count_healthy_flags(healthy, baseline, split, h_last + 1e-6)

    if t0 is None:
        attack_start = first_attack_time(failing_path) if use_labels else None
        if attack_start is None:
            raise ValueError("give t0 (when the failure was noticed), or use_labels on a labelled dataset")
        t0 = attack_start + DETECTION_DELAY
    axis = Axis(t0 - REFERENCE_S, 1.0, int(REFERENCE_S + CONTEXT_S))
    failing = parquet_source(failing_path)(axis.start, axis.start + axis.count)
    result = locate(failing, baseline, passing, axis, t0, BEFORE, AFTER)
    result.log_start = time_span(failing_path)[0]
    shown_from = t0 - CONTEXT_S  # the timeline stays on the failure; earlier windows were only a reference
    result.episodes = [dict(e, start=max(e["start"], shown_from)) for e in result.episodes if e["end"] > shown_from]

    quality = _load_quality(failing_path)
    architecture = load_dbc(dbc_path) if dbc_path else None
    signal_result = _signal_level(failing_path, healthy_path, architecture, axis, t0) if architecture else None
    context = dlt_context(dlt_path, t0, BEFORE, AFTER, dlt_offset) if dlt_path else None
    facts = build_facts(result, architecture, quality, dlt=context, signal_result=signal_result)
    brief = write_brief(facts, model)
    findings = {
        "failing": str(failing_path),
        "healthy": str(healthy_path),
        "t0": t0,
        "parameters": {"window_s": 1.0, "before_s": BEFORE, "after_s": AFTER, "baseline_share": HEALTHY_LEARN_SHARE},
        "result": result.to_dict(),
        "signal_result": signal_result.to_dict() if signal_result else None,
        "facts": [{"id": f.id, "text": f.text} for f in facts],
        "brief_written_by": brief.written_by,
        "brief_model_rejected": brief.rejected_model_text is not None,
        "unsupported_in_model_text": brief.unsupported,
    }
    if out_dir:
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        (out / "findings.json").write_text(json.dumps(findings, indent=2, default=_plain))
        (out / "brief.md").write_text(brief.text + "\n")
        (out / "timeline.svg").write_text(render_timeline(result, title=f"{Path(failing_path).stem}: suspects over time"))
    findings["brief"] = brief.text
    return findings


def _signal_level(failing_path, healthy_path, architecture, axis: Axis, t0: float):
    """Rank by decoded signal values (see signals.py). The healthy log is read whole, the failing log
    only around the failure. Returns None when the DBC decodes no signal of these logs."""
    from .benchmark import load_all

    healthy = decode_frames(load_all(healthy_path, lanes=False, tail=True), architecture.database, architecture)
    failing_chunks = list(parquet_source(failing_path, lanes=False, tail=True)(axis.start, axis.start + axis.count))
    if not len(healthy) or not failing_chunks:
        return None
    joined = {k: (np.concatenate([c[k] for c in failing_chunks]) if k != "data_tail" else [t for c in failing_chunks for t in c[k]]) for k in failing_chunks[0]}
    failing = decode_frames(joined, architecture.database, architecture)
    if not len(failing):
        return None
    baseline, passing = build_signal_baseline(windows_of(healthy), HEALTHY_LEARN_SHARE)
    return locate_signals(failing, baseline, passing, axis, t0, BEFORE, AFTER)


def _load_quality(parquet_path: Path | str) -> dict | None:
    sidecar = Path(parquet_path).with_suffix(".quality.json")
    if not sidecar.exists():
        return None
    report = json.loads(sidecar.read_text())
    return {**report["quality"], "rows_skipped": report["rows_skipped"]}


def _plain(value):
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.floating):
        return float(value)
    raise TypeError(type(value))
