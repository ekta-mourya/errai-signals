"""A small architecture model read from a DBC file.

A DBC states, for every message, who sends it, how often, and which ECUs read
each signal. That is enough to answer the questions an architecture review asks
about a failure: who sent it, who depends on it, and what else would go quiet.

Nothing here is inferred. Where the DBC is silent (no sender, no cycle time),
the model says so, and the notes repeat it.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import cantools
import numpy as np

from .windows import parquet_source, time_span


@dataclass
class MessageInfo:
    frame_id: int
    name: str
    sender: str | None
    receivers: list[str]
    cycle_ms: int | None
    signal_names: list[str]
    j1939: bool = False  # declared J1939 in the DBC: matched by PGN, since priority and source address vary


def j1939_pgn(arb_id: int) -> int:
    """Parameter group number of a 29-bit J1939 id (PDU1 drops the destination address)."""
    pdu_format = (arb_id >> 16) & 0xFF
    return (arb_id >> 8) & (0x3FF00 if pdu_format < 240 else 0x3FFFF)


@dataclass
class ArchitectureModel:
    source: str
    messages: dict[int, MessageInfo] = field(default_factory=dict)
    repairs: list[str] = field(default_factory=list)  # edits needed before the file could be read
    database: object = field(default=None, repr=False, compare=False)  # the cantools database, for decoding signals

    def find(self, arb_id: int) -> MessageInfo | None:
        """The DBC message for an id seen on the bus.

        Exact id first. For J1939 messages the DBC's priority and source address
        are placeholders (often 0xFE), so a 29-bit id is matched by PGN: same
        source address first, then a placeholder address, then the only
        candidate. Never by PGN for messages the DBC does not declare J1939."""
        exact = self.messages.get(arb_id)
        if exact is not None or arb_id <= 0x7FF:
            return exact
        pgn = j1939_pgn(arb_id)
        candidates = [m for m in self.messages.values() if m.j1939 and j1939_pgn(m.frame_id) == pgn]
        if not candidates:
            return None
        source = arb_id & 0xFF
        for rule in (lambda m: (m.frame_id & 0xFF) == source, lambda m: (m.frame_id & 0xFF) == 0xFE):
            matched = [m for m in candidates if rule(m)]
            if matched:
                return matched[0]
        return candidates[0] if len(candidates) == 1 else None

    @property
    def nodes(self) -> list[str]:
        names = {m.sender for m in self.messages.values() if m.sender}
        for message in self.messages.values():
            names.update(message.receivers)
        return sorted(names)

    def sent_by(self, node: str) -> list[MessageInfo]:
        return [m for m in self.messages.values() if m.sender == node]

    def received_by(self, node: str) -> list[MessageInfo]:
        return [m for m in self.messages.values() if node in m.receivers]

    def impact_of_silence(self, frame_id: int) -> dict:
        """Which ECUs and how many signals depend on a message."""
        message = self.find(frame_id)
        if message is None:
            return {}
        return {
            "message": message.name,
            "sender": message.sender,
            "consumers": message.receivers,
            "signal_count": len(message.signal_names),
            "cycle_ms": message.cycle_ms,
        }

    def single_senders_with_many_consumers(self, minimum: int = 2) -> list[tuple[str, int]]:
        """ECUs that are the only source of messages read by at least `minimum` other ECUs."""
        reach: dict[str, set[str]] = {}
        for message in self.messages.values():
            if message.sender:
                reach.setdefault(message.sender, set()).update(message.receivers)
        ranked = [(node, len(readers - {node})) for node, readers in reach.items()]
        return sorted([item for item in ranked if item[1] >= minimum], key=lambda item: (-item[1], item[0]))


def _repair(text: str) -> tuple[str, list[str]]:
    """Fix the faults seen in real-world DBC files so they can be read. Every fix is reported."""
    repairs: list[str] = []
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if re.match(r"^VAL_ ", line) and not line.rstrip().endswith(";"):
            lines[index] = line.rstrip() + " ;"
            repairs.append(f"line {index + 1}: value table was missing its closing ';'")
            line = lines[index]
        if re.match(r"^CM_ ", line) and not line.rstrip().endswith(";") and line.count('"') % 2 == 0:
            lines[index] = line.rstrip() + ";"
            repairs.append(f"line {index + 1}: comment was missing its closing ';'")
            line = lines[index]
        reference = re.match(r"^((?:CM_ SG_|VAL_) \d+ )(\d\w*)", line)
        if reference:
            lines[index] = f"{reference.group(1)}_{reference.group(2)}" + line[reference.end():]
            repairs.append(f"line {index + 1}: signal name {reference.group(2)!r} starts with a digit; renamed")
            line = lines[index]
        message = re.match(r"^BO_ (\d+) (\w+)\s*:", line)
        if message:
            frame_id, name = int(message.group(1)), message.group(2)
            if 0x800 <= frame_id < 0x80000000:
                fixed = (frame_id & 0x1FFFFFFF) | 0x80000000
                lines[index] = line.replace(f"BO_ {frame_id} ", f"BO_ {fixed} ", 1)
                note = "read as a 29-bit id" if frame_id <= 0x1FFFFFFF else "longer than 29 bits too; cut to 29 bits"
                repairs.append(f"line {index + 1}: id 0x{frame_id:X} is longer than 11 bits; {note}")
                line = lines[index]
            if name[0].isdigit():
                lines[index] = line.replace(f" {name}:", f" _{name}:", 1)
                repairs.append(f"line {index + 1}: message name {name!r} starts with a digit; renamed _{name}")
        signal = re.match(r"^(\s*SG_ )(\d\w*)", line)
        if signal:
            lines[index] = f"{signal.group(1)}_{signal.group(2)}" + line[signal.end():]
            repairs.append(f"line {index + 1}: signal name {signal.group(2)!r} starts with a digit; renamed")
    return "\n".join(lines) + "\n", repairs


def load_dbc(path: Path | str) -> ArchitectureModel:
    text = Path(path).read_text(errors="replace")
    repairs: list[str] = []
    try:
        database = cantools.database.load_string(text, "dbc", strict=False)
    except Exception:
        text, repairs = _repair(text)
        database = cantools.database.load_string(text, "dbc", strict=False)
    model = ArchitectureModel(source=Path(path).name, repairs=repairs, database=database)
    file_protocol = ""
    try:
        file_protocol = str(database.dbc.attributes["ProtocolType"].value)
    except (AttributeError, KeyError, TypeError):
        pass
    for message in database.messages:
        receivers = sorted({r for signal in message.signals for r in (signal.receivers or [])})
        sender = message.senders[0] if message.senders else None
        model.messages[message.frame_id] = MessageInfo(
            frame_id=message.frame_id,
            name=message.name,
            sender=sender if sender and not sender.startswith("Vector__") else None,
            receivers=[r for r in receivers if not r.startswith("Vector__")],
            cycle_ms=message.cycle_time,
            signal_names=[s.name for s in message.signals],
            # per message (VFrameFormat J1939PG) or for the whole file (ProtocolType "J1939", 29-bit messages only)
            j1939=(message.protocol or "").lower() == "j1939" or (file_protocol.upper() == "J1939" and message.is_extended_frame),
        )
    return model


def observed_rates(parquet: Path | str) -> tuple[dict[int, float], float]:
    """Frames per second for every id in an ingested log, and the log's duration in seconds."""
    first, last = time_span(parquet)
    counts: dict[int, int] = {}
    for chunk in parquet_source(parquet, lanes=False)(first, last + 1e-6):
        ids, n = np.unique(chunk["arb_id"], return_counts=True)
        for arb_id, count in zip(ids.tolist(), n.tolist()):
            counts[arb_id] = counts.get(arb_id, 0) + count
    duration = max(last - first, 1e-9)
    return {arb_id: count / duration for arb_id, count in counts.items()}, duration


MISMATCH_TOLERANCE = 0.2  # declared and observed rates may differ by this share before it is reported


def architecture_notes(
    model: ArchitectureModel, observed_hz: dict[int, float] | None = None, duration: float | None = None
) -> str:
    """Plain-language notes on the architecture, each line backed by the DBC."""
    lines = [f"# Architecture notes from `{model.source}`", ""]
    total = len(model.messages)
    no_sender = sum(1 for m in model.messages.values() if m.sender is None)
    no_cycle = sum(1 for m in model.messages.values() if not m.cycle_ms)
    lines += [
        f"The file defines {total} messages between {len(model.nodes)} named ECUs.",
        f"{no_sender} {'message has' if no_sender == 1 else 'messages have'} no named sender and "
        f"{no_cycle} {'has' if no_cycle == 1 else 'have'} no declared cycle time; "
        "for those, Errai cannot say who sends them or how often they should arrive.",
        "",
    ]
    if model.repairs:
        lines += [
            f"This file needed {len(model.repairs)} repairs before it could be read (first: {model.repairs[0]}). "
            "Treat names and ids on those lines with care.",
            "",
        ]
    lines += ["## ECUs", ""]
    for node in model.nodes:
        sent, received = model.sent_by(node), model.received_by(node)
        fastest = min((m.cycle_ms for m in sent if m.cycle_ms), default=None)
        sources = sorted({m.sender for m in received if m.sender and m.sender != node})
        line = f"- **{node}** sends {len(sent)} messages"
        if fastest:
            line += f" (fastest every {fastest} ms)"
        line += f" and reads {len(received)}"
        if sources:
            line += f", from {', '.join(sources)}"
        lines.append(line + ".")
    lines += ["", "## Which ECUs the most others depend on", ""]
    spread = model.single_senders_with_many_consumers()
    if spread:
        for node, readers in spread[:5]:
            lines.append(f"- {node}: its messages are read by {readers} other ECUs. If {node} goes quiet, each of them loses the signals it takes from {node}.")
    else:
        lines.append("- No ECU is read by two or more others in this file.")
    if observed_hz is not None:
        lines += _log_comparison(model, observed_hz, duration)
    return "\n".join(lines) + "\n"


def _log_comparison(model: ArchitectureModel, observed_hz: dict[int, float], duration: float | None) -> list[str]:
    lines = ["", "## What the log shows against what the DBC declares", ""]
    if duration:
        lines.append(f"The log covers {duration:.0f} s and {len(observed_hz)} distinct message ids.")
    matched: dict[int, list[float]] = {}  # DBC frame id -> rates of the bus ids that are that message
    unknown = []
    for arb_id, hz in observed_hz.items():
        info = model.find(arb_id)
        if info is None:
            unknown.append((hz, arb_id))
        else:
            matched.setdefault(info.frame_id, []).append(hz)
    off = []
    for frame_id, info in sorted(model.messages.items()):
        rates = matched.get(frame_id)
        seen = max(rates) if rates else None  # J1939: several senders of one PGN each keep their own cycle
        if seen and info.cycle_ms:
            declared = 1000.0 / info.cycle_ms
            if abs(seen - declared) / declared > MISMATCH_TOLERANCE:
                off.append((info, declared, seen))
    lines += ["", f"**Rate mismatches ({len(off)}).** Messages whose observed rate differs from the declared cycle time by more than {int(MISMATCH_TOLERANCE * 100)}%.", ""]
    for info, declared, seen in off[:10]:
        lines.append(f"- {info.name} (0x{info.frame_id:X}, from {info.sender or 'unnamed ECU'}): declared {declared:.1f} Hz, observed {seen:.1f} Hz.")
    if len(off) > 10:
        lines.append(f"- ... and {len(off) - 10} more.")
    if not off:
        lines.append("- None.")
    unknown.sort(reverse=True)
    lines += ["", f"**Ids in the log that the DBC does not define ({len(unknown)}).** Wrong DBC version, another bus, or a message the file lacks.", ""]
    for hz, frame_id in unknown[:8]:
        lines.append(f"- 0x{frame_id:X} at {hz:.1f} Hz.")
    if not unknown:
        lines.append("- None.")
    by_sender: dict[str, list[MessageInfo]] = {}
    for info in model.messages.values():
        if info.sender:
            by_sender.setdefault(info.sender, []).append(info)
    silent = []
    for node, messages in by_sender.items():
        absent = [m for m in messages if m.frame_id not in matched]
        if absent:
            silent.append((node, len(absent), len(messages)))
    lines += ["", "**ECUs whose messages never appear in this log.** Off this bus, asleep, or not exercised by this test.", ""]
    for node, absent, total in sorted(silent, key=lambda item: (-(item[1] / item[2]), -item[2])):
        lines.append(f"- {node}: {absent} of {total} messages never seen." + (" ECU entirely absent." if absent == total else ""))
    if not silent:
        lines.append("- None.")
    return lines


def answer_question(model: ArchitectureModel, question: str) -> str:
    """Answer a question about the DBC from its contents only.

    This is a lookup, not language understanding: it finds the ECU or message named in the
    question and reports what the DBC says about it. If it finds nothing it says so and does not guess.
    """
    words = set(re.findall(r"[A-Za-z0-9_]+", question.lower()))
    nodes = [n for n in model.nodes if n.lower() in words]
    messages = [m for m in model.messages.values() if m.name.lower() in words]
    if not nodes and not messages:
        return ("No ECU or message in this DBC is named in the question. "
                f"The DBC ({model.source}) has {len(model.nodes)} ECUs and {len(model.messages)} messages; "
                "use the exact names, for example an ECU such as " + (model.nodes[0] if model.nodes else "?") + ".\n")
    out: list[str] = []
    for node in nodes:
        sent, read = model.sent_by(node), model.received_by(node)
        readers = sorted({r for m in sent for r in m.receivers} - {node})
        out.append(f"**{node}** sends {len(sent)} messages and reads {len(read)}.")
        if readers:
            out.append(f"If {node} stopped transmitting, these ECUs lose input: {', '.join(readers)}.")
        for m in sorted(sent, key=lambda m: -len(m.receivers))[:5]:
            cycle = f"every {m.cycle_ms} ms" if m.cycle_ms else "no cycle time declared"
            out.append(f"- {m.name} (0x{m.frame_id:X}), {cycle}, read by {len(m.receivers)} ECUs.")
    for m in messages:
        cycle = f"every {m.cycle_ms} ms" if m.cycle_ms else "with no cycle time declared"
        out.append(f"**{m.name}** (0x{m.frame_id:X}) is sent by {m.sender or 'an unnamed ECU'} {cycle} and carries {len(m.signal_names)} signals.")
        out.append(f"Read by: {', '.join(m.receivers) if m.receivers else 'no ECU declared in the DBC'}.")
    out.append(f"\nSource: {model.source}. Reader lists reflect only what the DBC declares.")
    return "\n".join(out) + "\n"
