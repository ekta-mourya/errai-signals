"""Command line: ingest, rca, architecture, bench."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from .architecture import architecture_notes, answer_question, load_dbc, observed_rates
from .dlt import ingest_dlt
from .ingest import ingest_many
from .language import OpenAICompatibleClient
from .pipeline import analyse


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="errai-signals", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    ingest = commands.add_parser("ingest", help="logs -> Parquet plus a data-quality report")
    ingest.add_argument("files", nargs="+", type=Path)
    ingest.add_argument("--out", type=Path, required=True)
    ingest.add_argument("--workers", type=int, default=2)
    ingest.add_argument(
        "--asc-tz",
        help="time zone of the PC that recorded Vector .asc files, e.g. Asia/Kolkata (default UTC); "
        "an ASC date line states none, and this is how its time stamps line up with other logs",
    )

    rca = commands.add_parser("rca", help="rank suspects for a failing log, given a healthy log of the same vehicle")
    rca.add_argument("--failing", type=Path, required=True, help="Parquet from `ingest`")
    rca.add_argument("--healthy", type=Path, required=True, help="Parquet from `ingest`")
    when = rca.add_mutually_exclusive_group(required=True)
    when.add_argument("--t0", type=float, help="when the failure was noticed, in log time (seconds)")
    when.add_argument("--t0-from-labels", action="store_true", help="labelled datasets only (AutoCAN)")
    rca.add_argument("--dbc", type=Path, help="DBC file: adds ECU names and readers to the brief")
    rca.add_argument("--dlt", type=Path, help="Parquet from `ingest` of a .dlt file: adds what ECU software logged near the failure")
    rca.add_argument("--dlt-offset", type=float, default=0.0, help="seconds to add to DLT times to match the CAN log's clock")
    rca.add_argument("--llm-url", help="local OpenAI-compatible server, e.g. http://localhost:8080")
    rca.add_argument("--llm-model", default="local")
    rca.add_argument("--out", type=Path, required=True)

    architecture = commands.add_parser("architecture", help="notes on the architecture from a DBC file")
    architecture.add_argument("--dbc", type=Path, required=True)
    architecture.add_argument("--log", type=Path, help="Parquet from `ingest`: compare declared with observed rates")
    architecture.add_argument("--out", type=Path)
    ask = commands.add_parser("ask", help="ask what the DBC says about an ECU or message")
    ask.add_argument("--dbc", type=Path, required=True)
    ask.add_argument("question")

    bench = commands.add_parser("bench", help="run the published benchmark over ingested datasets")
    bench.add_argument("--parquet", type=Path, required=True)
    bench.add_argument("--out", type=Path, required=True)
    bench.add_argument("--trials", type=int, default=50)

    args = parser.parse_args(argv)
    if args.command == "ingest":
        dlt_files = [f for f in args.files if f.suffix.lower() == ".dlt"]
        frame_files = [f for f in args.files if f.suffix.lower() != ".dlt"]
        if args.asc_tz:
            from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

            try:
                ZoneInfo(args.asc_tz)
            except (ZoneInfoNotFoundError, ValueError):
                raise SystemExit(f"--asc-tz: unknown time zone {args.asc_tz!r} (use a name such as Asia/Kolkata or Europe/Berlin)")
        reports = ingest_many(frame_files, args.out, args.workers, asc_tz=args.asc_tz) if frame_files else []
        logs = [ingest_dlt(f, args.out) for f in dlt_files]
        frames = [r for r in reports if r["kind"] == "frames"]
        signals = [r for r in reports if r["kind"] == "signals"]
        failed = [r for r in reports if not r["ok"]]
        rows = sum(r["rows_kept"] for r in frames)
        print(
            f"{len(frames)} frame logs, {rows:,} frames; {len(signals)} MDF4 signal files; "
            f"{len(logs)} DLT logs, {sum(l['messages'] for l in logs):,} messages -> {args.out}"
        )
        for report in frames:
            quality = report["quality"]
            extra = [f"{quality['fd_frames']:,} CAN FD"] if quality.get("fd_frames") else []
            if quality.get("error_frames"):
                extra.append(f"{quality['error_frames']:,} error frames ({len(quality['error_bursts'])} bursts)")
            if report["rows_skipped"]:
                extra.append("skipped " + ", ".join(f"{n:,} {why}" for why, n in report["rows_skipped"].items()))
            if extra:
                print(f"  {Path(report['source']).name}: " + "; ".join(extra))
        for report in failed:
            print(f"  NOT READ {Path(report['source']).name}: {report['error']}")
        if failed:
            raise SystemExit(1)
    elif args.command == "rca":
        model = OpenAICompatibleClient(args.llm_url, args.llm_model) if args.llm_url else None
        findings = analyse(args.failing, args.healthy, args.t0, args.t0_from_labels, args.dbc, model, args.out, args.dlt, args.dlt_offset)
        print(findings["brief"])
    elif args.command == "ask":
        print(answer_question(load_dbc(args.dbc), args.question))
    elif args.command == "architecture":
        rates, duration = observed_rates(args.log) if args.log else (None, None)
        notes = architecture_notes(load_dbc(args.dbc), rates, duration)
        if args.out:
            args.out.write_text(notes)
        print(notes)
    elif args.command == "bench":
        from .benchmark import run_all

        output = run_all(args.parquet, args.out, args.trials)
        print(json.dumps({k: len(v) for k, v in output.items() if isinstance(v, list)}))


if __name__ == "__main__":
    main()
