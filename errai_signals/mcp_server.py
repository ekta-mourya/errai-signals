"""A Model Context Protocol server that gives an AI coding assistant grounded architecture facts.

It lets GitHub Copilot in VS Code, or any other MCP client, ask Errai about the vehicle architecture
without Errai writing anything itself. Every answer carries its source (the DBC, or file:line in your
code). When nothing is found the answer says so, so the assistant has nothing to invent from.

Plain JSON-RPC over stdio, standard library only, no network.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

from .architecture import ArchitectureModel, MessageInfo, answer_question, load_dbc

PROTOCOL_VERSION = "2024-11-05"
SOURCE_SUFFIXES = {
    ".c", ".h", ".cpp", ".hpp", ".cc", ".cxx", ".hh", ".py", ".rs", ".java", ".kt", ".kts", ".swift",
    ".m", ".mm", ".cs", ".go", ".js", ".ts", ".arxml", ".a2l", ".xml", ".yaml", ".yml", ".json", ".md",
}
SKIP_DIRS = {".git", "node_modules", "build", "target", "__pycache__", "_data", "_fetch", ".venv", "dist"}
MAX_FILE_BYTES = 2_000_000
MAX_HITS = 25


def name_variants(name: str) -> set[str]:
    """The spellings one DBC name takes in code: SteeringPinion_Data, steering_pinion_data, SteeringPinionData ..."""
    words = [w for w in re.split(r"_+", name) if w]
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", "_".join(words))
    lower = spaced.lower()
    return {name, name.lower(), lower, lower.upper(), "".join(w[:1].upper() + w[1:] for w in lower.split("_")), lower.replace("_", "")} - {""}


def find_references(root: Path, name: str, limit: int = MAX_HITS) -> list[dict]:
    variants = [v.lower() for v in name_variants(name)]
    hits: list[dict] = []
    for path in sorted(root.rglob("*")):
        if len(hits) >= limit:
            break
        if not path.is_file() or path.suffix.lower() not in SOURCE_SUFFIXES or SKIP_DIRS & set(path.relative_to(root).parts):
            continue
        try:
            if path.stat().st_size > MAX_FILE_BYTES:
                continue
            lines = path.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for number, line in enumerate(lines, 1):
            lowered = line.lower()
            if any(v in lowered for v in variants):
                hits.append({"file": str(path.relative_to(root)), "line": number, "text": line.strip()[:160]})
                if len(hits) >= limit:
                    break
    return hits


def _find_message(model: ArchitectureModel, key: str) -> MessageInfo | None:
    key = key.strip()
    squash = lambda text: re.sub(r"_+", "", text).lower()  # SteeringPinion_Data == STEERING_PINION_DATA
    for message in model.messages.values():
        if squash(message.name) == squash(key):
            return message
    try:
        return model.messages.get(int(key, 0))
    except ValueError:
        return None


class Tools:
    def __init__(self, model: ArchitectureModel, source_root: Path | None):
        self.model = model
        self.root = source_root

    def specs(self) -> list[dict]:
        text = {"type": "string"}
        return [
            {"name": "architecture_ask", "description": "Ask what the vehicle DBC says about an ECU or message: who sends it, who reads it, what depends on it. Answers only from the DBC.",
             "inputSchema": {"type": "object", "properties": {"question": text}, "required": ["question"]}},
            {"name": "message_info", "description": "Sender, readers, cycle time and signals of one CAN message, by name or id (e.g. 0x7E).",
             "inputSchema": {"type": "object", "properties": {"message": text}, "required": ["message"]}},
            {"name": "code_references", "description": "Where a DBC message or signal name is used in the source tree (C, C++, Python, Rust, Java, Kotlin, Swift, ARXML and others), as file:line. Searches name spellings such as snake_case and CamelCase.",
             "inputSchema": {"type": "object", "properties": {"name": text}, "required": ["name"]}},
            {"name": "impact_of_change", "description": "Before changing a CAN message: which ECUs read it, how many signals it carries, and where the source tree refers to it.",
             "inputSchema": {"type": "object", "properties": {"message": text}, "required": ["message"]}},
        ]

    def call(self, name: str, args: dict) -> str:
        if name == "architecture_ask":
            return answer_question(self.model, str(args.get("question", "")))
        if name in ("message_info", "impact_of_change"):
            message = _find_message(self.model, str(args.get("message", "")))
            if message is None:
                return f"No message '{args.get('message')}' in {self.model.source}. Nothing is known about it; do not assume."
            cycle = f"every {message.cycle_ms} ms" if message.cycle_ms else "no cycle time declared"
            out = [f"{message.name} (0x{message.frame_id:X}): sent by {message.sender or 'unnamed ECU'}, {cycle}, {len(message.signal_names)} signals ({', '.join(message.signal_names[:8])}{'...' if len(message.signal_names) > 8 else ''}).",
                   f"Read by: {', '.join(message.receivers) if message.receivers else 'no ECU declared in the DBC'}.",
                   f"Source: {self.model.source}."]
            if name == "impact_of_change":
                out.append(self._references(message.name))
            return "\n".join(out)
        if name == "code_references":
            return self._references(str(args.get("name", "")))
        raise ValueError(f"unknown tool {name}")

    def _references(self, name: str) -> str:
        if self.root is None:
            return "No source tree was given to the server (--src), so code references are unavailable."
        hits = find_references(self.root, name)
        if not hits:
            return f"No reference to {name} (or its snake_case / CamelCase spellings) found under {self.root}."
        lines = [f"{len(hits)}{'+' if len(hits) >= MAX_HITS else ''} reference(s) to {name}:"]
        lines += [f"- {h['file']}:{h['line']}  {h['text']}" for h in hits]
        return "\n".join(lines)


def handle(tools: Tools, request: dict) -> dict | None:
    method, ident = request.get("method"), request.get("id")
    if ident is None:  # notification
        return None
    if method == "initialize":
        result = {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {}},
                  "serverInfo": {"name": "errai-signals", "version": "0.1.0"}}
    elif method == "tools/list":
        result = {"tools": tools.specs()}
    elif method == "tools/call":
        params = request.get("params", {})
        try:
            text, error = tools.call(params.get("name", ""), params.get("arguments") or {}), False
        except Exception as exc:  # reported to the client, never swallowed
            text, error = f"Errai could not answer: {exc}", True
        result = {"content": [{"type": "text", "text": text}], "isError": error}
    elif method == "ping":
        result = {}
    else:
        return {"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": f"method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": ident, "result": result}


def serve(tools: Tools, stdin=sys.stdin, stdout=sys.stdout) -> None:
    for raw in stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            response = handle(tools, json.loads(raw))
        except json.JSONDecodeError:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        if response is not None:
            stdout.write(json.dumps(response) + "\n")
            stdout.flush()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="errai-signals-mcp", description=__doc__)
    parser.add_argument("--dbc", type=Path, required=True)
    parser.add_argument("--src", type=Path, help="source tree to search for references")
    args = parser.parse_args(argv)
    serve(Tools(load_dbc(args.dbc), args.src))


if __name__ == "__main__":
    main()
