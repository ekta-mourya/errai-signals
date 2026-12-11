"""The language layer: turn findings into briefs an engineer can act on.

Design rule: every sentence in a brief comes from a numbered *fact*, and a
brief is only accepted if every number and message id in it appears in the
facts. That check runs on the built-in writer and on any language model you
plug in, so a model can improve the wording but cannot add a claim.

The built-in writer uses fixed templates and needs no model, no network and no
GPU. A local model (any server with an OpenAI-compatible chat endpoint, such as
llama.cpp, vLLM or Ollama) can be plugged in; nothing leaves the machine unless
you point it somewhere else.
"""

from __future__ import annotations

import json
import re
import urllib.request
from dataclasses import dataclass, field
from typing import Protocol

from .architecture import ArchitectureModel, j1939_pgn
from .dlt import DltContext
from .rca import RcaResult

def _where(suspect) -> str:
    """" (payload bytes 8-15)" when the evidence is past byte 7 of a CAN FD payload."""
    return f" ({suspect.payload_bytes})" if getattr(suspect, "payload_bytes", "") else ""


ERROR_LOOKBACK_S = 60.0  # error-frame bursts this long before the failure are reported with it
ERROR_LOOKAHEAD_S = 10.0


KIND_PHRASE = {
    "silent": "stopped transmitting",
    "rate_low": "transmitted much less often than normal",
    "rate_high": "transmitted much more often than normal",
    "novel_bits": "carried payload bit values never seen in healthy operation",
    "frozen": "kept sending an unchanging payload although it normally changes",
    "stuck_bit": "held a bit still that normally changes in every window",
    "new_id": "appeared although it never appears in healthy operation",
    "sig_range": "carried a decoded signal value outside the range seen in healthy operation",
    "sig_frozen": "carried a decoded signal that stopped changing although it normally moves",
    "sig_relation": "carried a decoded signal that no longer tracked the signals it normally follows",
    "sig_state": "carried a decoded signal state that never occurs together with the other signals' states",
}


@dataclass
class Fact:
    id: str
    text: str


@dataclass
class Brief:
    text: str
    written_by: str  # "template" or "model"
    rejected_model_text: str | None = None
    unsupported: list[str] = field(default_factory=list)


def build_facts(
    result: RcaResult,
    model: ArchitectureModel | None = None,
    quality: dict | None = None,
    failure_label: str = "the failure",
    dlt: DltContext | None = None,
    signal_result: RcaResult | None = None,
) -> list[Fact]:
    """Atomic statements, each carrying every number it will ever be quoted with."""
    facts: list[Fact] = []

    def add(text: str) -> str:
        facts.append(Fact(f"F{len(facts) + 1}", text))
        return facts[-1].id

    if not result.suspects:
        add(f"No message deviated from its healthy baseline around {failure_label}, so no suspect can be named.")
        return facts

    top = result.suspects[0]
    add(
        f"Message 0x{top.arb_id:X}{_where(top)} {KIND_PHRASE[top.kind]}, first seen {top.first_flag_time - result.log_start:.0f} s into the log. "
        f"It deviated in {top.failing_windows} of {result.failing_window_count} one-second windows around {failure_label}, "
        f"and in {top.passing_windows} windows without the failure (score {top.score:.2f}, confidence {result.confidence:.2f})."
    )
    if result.reference_mode == "short":
        add(
            f"Only {result.reference_windows} seconds of this log come before the failure, so they were all used as the "
            "comparison; if the failure began earlier than it was noticed, its real source may have been discounted."
        )
    if result.reference_windows:
        if result.drive_specific_ids:
            examples = ", ".join(f"0x{i:X}" for i in result.drive_specific_ids[:3])
            add(
                f"{len(result.drive_specific_ids)} messages (for example {examples}) already differed from the healthy log "
                f"in most of the {result.reference_windows} seconds checked before the failure, so they were discounted; "
                "if this number is large, the healthy log is a poor match for this drive."
            )
    else:
        add(
            "The log before the failure was too short to check which differences belong to this drive, "
            "so messages that simply differ from the healthy log may be ranked too high."
        )
    if len(result.suspects) > 1:
        second = result.suspects[1]
        add(
            f"The next suspect is message 0x{second.arb_id:X}{_where(second)}, which {KIND_PHRASE[second.kind]} "
            f"(score {second.score:.2f})."
        )
    found = model.find(top.arb_id) if model is not None else None
    if found is not None:
        info = model.impact_of_silence(top.arb_id)
        sender = info["sender"] or "an unnamed ECU"
        cycle = f"every {info['cycle_ms']} ms" if info["cycle_ms"] else "at a cycle time the DBC does not state"
        readers = ", ".join(info["consumers"]) if info["consumers"] else "no named ECU"
        via = f" (J1939 PGN 0x{j1939_pgn(top.arb_id):X}, defined there as 0x{found.frame_id:X})" if found.frame_id != top.arb_id else ""
        add(
            f"According to {model.source}, 0x{top.arb_id:X}{via} is {info['message']}, sent by {sender} {cycle}, "
            f"carrying {info['signal_count']} signals that are read by {readers}."
        )
    elif model is not None:
        add(f"Message 0x{top.arb_id:X} is not defined in {model.source}, so its sender and readers are unknown.")
    else:
        add("No DBC was supplied, so the sender and readers of this message are unknown.")
    add(result.next_test)
    if signal_result is not None:
        if signal_result.suspects:
            lead = signal_result.suspects[0]
            name = model.messages[lead.arb_id].name if model is not None and lead.arb_id in model.messages else f"0x{lead.arb_id:X}"
            if lead.arb_id == top.arb_id:
                verdict = "the same message as above, found independently"
            elif lead.score < top.score:
                verdict = "a different message, on weaker evidence than the suspect above"
            else:
                verdict = "a different message, on stronger evidence than the suspect above: check it too"
            add(
                f"Decoded with the DBC, message 0x{lead.arb_id:X} ({name}) {KIND_PHRASE[lead.kind]} "
                f"(score {lead.score:.2f}); {verdict}."
            )
        else:
            add("Decoded with the DBC, no signal deviated from its healthy behaviour around the failure more than before it.")
    if dlt is not None:
        if dlt.groups:
            top_group = dlt.groups[0]
            add(
                f"ECU software logged {top_group['errors']} errors and {top_group['warnings']} warnings in application "
                f"{top_group['app'] or '(none)'}, context {top_group['context'] or '(none)'}, within {dlt.window[1] - dlt.window[0]:.0f} s "
                f"of the failure; the first said: \"{top_group['first_text']}\"."
            )
            if len(dlt.groups) > 1:
                add(f"{len(dlt.groups) - 1} other application contexts also logged warnings or errors in that period.")
        else:
            add("The DLT log shows no warnings or errors near the failure.")
    if quality and quality.get("error_bursts"):
        near = [b for b in quality["error_bursts"] if b["end"] > result.t0 - ERROR_LOOKBACK_S and b["start"] < result.t0 + ERROR_LOOKAHEAD_S]
        if near:
            count = sum(b["error_frames"] for b in near)
            first, last = near[0]["start"], near[-1]["end"]
            lead = result.t0 - first
            when = f"from {lead:.0f} s before {failure_label}" if lead > 0 else f"from {-lead:.0f} s after {failure_label}"
            add(
                f"The failing log has {count} CAN error frames in bursts between {first - result.log_start:.0f} s and "
                f"{last - result.log_start:.0f} s into the log, {when}. Bus-level errors (wiring, termination, a node "
                "leaving the bus) are worth ruling out alongside the suspects."
            )
    if quality:
        notes = []
        if quality.get("error_frames"):
            notes.append(f"{quality['error_frames']} CAN error frames in the whole log")
        if quality.get("gaps"):
            notes.append(f"{len(quality['gaps'])} stretches where the bus was silent for over 1 s")
        if quality.get("out_of_order"):
            notes.append(f"{quality['out_of_order']} frames with a timestamp earlier than the one before")
        if quality.get("ids_on_several_streams"):
            notes.append(f"{quality['ids_on_several_streams']} ids appear on more than one bus (or as both 11-bit and 29-bit) and were analysed as one message each")
        skipped = quality.get("rows_skipped") or {}
        unread = sum(n for why, n in skipped.items() if not why.startswith(("error frame", "remote frame")))
        if unread:  # error and remote frames were read; they are just not message data
            notes.append(f"{unread} rows that could not be read")
        if notes:
            add("Data quality: " + "; ".join(notes) + ".")
    return facts


def render_template(facts: list[Fact]) -> str:
    """Deterministic brief: headline, evidence, architecture, next step, data notes."""
    lines = ["## Brief", ""]
    for fact in facts:
        lines.append(f"- {fact.text} [{fact.id}]")
    lines += [
        "",
        "Errai suggests where to look and what to test next. It does not change code, "
        "and a suspect is a ranked hypothesis to verify, not a confirmed cause.",
    ]
    return "\n".join(lines)


_NUMBER = re.compile(r"(?<![\w.])0x[0-9A-Fa-f]+|\d+(?:\.\d+)?")


def unsupported_claims(text: str, facts: list[Fact]) -> list[str]:
    """Numbers and message ids that appear in `text` but in no fact."""
    allowed = set()
    for fact in facts:
        allowed.update(token.lower() for token in _NUMBER.findall(fact.text))
        allowed.update(re.findall(r"F\d+", fact.id))
    body = re.sub(r"\[F\d+(?:,\s*F\d+)*\]", "", text)  # citation tags are not claims
    body = re.sub(r"^#+\s.*$", "", body, flags=re.M)
    return sorted({t for t in _NUMBER.findall(body) if t.lower() not in allowed})


class LanguageModel(Protocol):
    def complete(self, system: str, user: str) -> str: ...


SYSTEM_PROMPT = (
    "You write short engineering briefs for automotive test engineers. Use only the numbered facts "
    "you are given. Cite the fact ids in square brackets after each sentence, like [F1]. Do not add "
    "numbers, message ids, causes or advice that are not in the facts. Never suggest code changes. "
    "Say 'suspect' or 'hypothesis', never 'cause is'. Keep it under 150 words."
)


class OpenAICompatibleClient:
    """Talks to a local server such as llama.cpp, vLLM or Ollama (`/v1/chat/completions`)."""

    def __init__(self, base_url: str, model: str, timeout: float = 120.0):
        self.base_url, self.model, self.timeout = base_url.rstrip("/"), model, timeout

    def complete(self, system: str, user: str) -> str:
        payload = json.dumps(
            {
                "model": self.model,
                "temperature": 0,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            }
        ).encode()
        request = urllib.request.Request(
            f"{self.base_url}/v1/chat/completions", payload, {"Content-Type": "application/json"}
        )
        with urllib.request.urlopen(request, timeout=self.timeout) as response:  # noqa: S310 (local server by design)
            return json.load(response)["choices"][0]["message"]["content"].strip()


def write_brief(facts: list[Fact], model: LanguageModel | None = None) -> Brief:
    """Brief from a model if given and if it passes the check, otherwise from templates."""
    template = render_template(facts)
    if model is None:
        return Brief(template, "template")
    prompt = "\n".join(f"[{fact.id}] {fact.text}" for fact in facts)
    try:
        draft = model.complete(SYSTEM_PROMPT, prompt)
    except Exception as error:  # server down, timeout, bad reply: fall back, say so
        return Brief(template, "template", rejected_model_text=f"model unavailable: {error}")
    problems = unsupported_claims(draft, facts)
    if problems or not re.search(r"\[F\d+", draft):
        reason = problems if problems else ["no fact citations"]
        return Brief(template, "template", rejected_model_text=draft, unsupported=reason)
    return Brief("## Brief\n\n" + draft, "model")
