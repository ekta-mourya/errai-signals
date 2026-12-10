import json
import sys
from pathlib import Path

import cantools
import numpy as np
import pyarrow.parquet as pq
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from errai_signals.architecture import architecture_notes, load_dbc
from errai_signals.frames import pack_payload, unpack_payload
from errai_signals.ingest import ingest_file
from errai_signals.inject import inject
from errai_signals.language import Fact, build_facts, render_template, unsupported_claims, write_brief
from errai_signals.rca import locate, ochiai
from errai_signals.readers import detect_format, read_frames
from errai_signals.windows import Axis, count_healthy_flags, learn_baseline, memory_source

DBC = """VERSION ""
NS_ :
BS_:
BU_: ENGINE BRAKE DASH
BO_ 256 EngineData: 8 ENGINE
 SG_ Rpm : 0|16@1+ (0.125,0) [0|8000] "rpm" BRAKE,DASH
 SG_ Temp : 16|8@1+ (1,-40) [-40|215] "C" DASH
BO_ 512 BrakeData: 8 BRAKE
 SG_ Pressure : 0|12@1+ (0.1,0) [0|400] "bar" ENGINE
BA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;
BA_DEF_DEF_ "GenMsgCycleTime" 0;
BA_ "GenMsgCycleTime" BO_ 256 10;
BA_ "GenMsgCycleTime" BO_ 512 20;
"""


def test_payload_round_trip():
    raw = bytes([0x12, 0x34, 0xAB, 0, 0, 0, 0, 0xFF])
    assert unpack_payload(pack_payload(raw)) == raw
    assert unpack_payload(pack_payload(b"\x01\x02"), 2) == b"\x01\x02"


def test_crtd_reader_skips_event_lines(tmp_path):
    log = tmp_path / "car.crtd"
    log.write_text(
        "1754503060.313823 1R11 180 00 00 00 00 00 00 24 00 \n"
        "1754503060.314065 1R29 18DAF110 03 22 F1 90\n"
        "1754503060.500000 CEV Some event text here\n"
    )
    chunks, stats = read_frames(log)
    chunk = next(chunks)
    assert list(chunk["arb_id"]) == [0x180, 0x18DAF110]
    assert list(chunk["is_ext"]) == [False, True]
    assert list(chunk["dlc"]) == [8, 4]
    assert unpack_payload(int(chunk["data"][1]), 4) == bytes([3, 0x22, 0xF1, 0x90])
    assert stats.rows_skipped  # the CEV line was counted, not silently dropped


def test_autocan_reader_counts_ids_damaged_by_spreadsheets(tmp_path):
    log = tmp_path / "Normal.csv"
    log.write_text(
        "Time,ID,D0,D1,D2,D3,D4,D5,D6,D7,Class\n"
        "Z(1708684484.650279),122,0,0,0,2,14,0,0,0,R\n"
        "Z(1708684484.650532),1.00E+03,0F,8D,13,D1,8E,D3,0E,7B,R\n"
        "Z(1708684484.650700),7DF,1,2,3,4,5,6,7,8,T\n"
    )
    assert detect_format(log) == "autocan"
    chunks, stats = read_frames(log)
    chunk = next(chunks)
    assert list(chunk["arb_id"]) == [0x122, 0x7DF]
    assert list(chunk["label"]) == [0, 1]
    assert sum(stats.rows_skipped.values()) == 1


def test_autocan_reader_handles_index_column_variant(tmp_path):
    log = tmp_path / "Normal.csv"
    log.write_text(
        ",Time,ID,D0,D1,D2,D3,D4,D5,D6,D7,Class\n0,Z(1708684484.65),122,0,0,0,2,14,0,0,0,R\n"
    )
    chunk = next(read_frames(log)[0])
    assert list(chunk["arb_id"]) == [0x122]


def test_candump_reader_skips_can_fd(tmp_path):
    log = tmp_path / "trace.log"
    log.write_text(
        "(1436509052.249713) can0 044#2A366C2BBA\n"
        "(1436509052.449847) can0 0F6#7ADFE07BD2\n"
        "(1436509052.650000) can0 123##1AABBCC\n"
    )
    chunks, stats = read_frames(log)
    chunk = next(chunks)
    assert list(chunk["arb_id"]) == [0x044, 0x0F6]
    assert list(chunk["dlc"]) == [5, 5]
    assert stats.rows_skipped["CAN FD frame (not supported yet)"] == 1


def test_ingest_reports_quality(tmp_path):
    log = tmp_path / "drive.log"
    lines = [f"({100.0 + i * 0.01:.6f}) can0 100#{i % 256:02X}00000000000000" for i in range(100)]
    lines.insert(50, "(100.100000) can0 100#0100000000000000")  # out of order
    lines.append("(105.000000) can0 100#FF00000000000000")  # 4 s of silence before it
    log.write_text("\n".join(lines) + "\n")
    report = ingest_file(log, tmp_path / "out")
    assert report.quality.out_of_order >= 1
    assert report.quality.gaps and report.quality.gaps[0]["seconds"] > 3
    assert pq.read_table(report.output).num_rows == len(lines)
    assert json.loads(Path(report.output).with_suffix(".quality.json").read_text())["rows_kept"] == len(lines)


def test_decoded_values_match_cantools(tmp_path):
    """Golden check: payload that Errai stores decodes to what cantools encoded."""
    database = cantools.database.load_string(DBC, "dbc")
    message = database.get_message_by_name("EngineData")
    data = message.encode({"Rpm": 3000.0, "Temp": 90})
    log = tmp_path / "golden.log"
    log.write_text(f"(1.000000) can0 {message.frame_id:03X}#{data.hex().upper()}\n")
    ingest_file(log, tmp_path / "out")
    row = pq.read_table(tmp_path / "out" / "golden.parquet").to_pylist()[0]
    decoded = message.decode(unpack_payload(row["data"], row["dlc"]))
    assert decoded["Rpm"] == 3000.0 and decoded["Temp"] == 90


def traffic(seconds: int = 400, seed: int = 0) -> dict:
    """Four periodic messages with moving payloads, 10 ms to 100 ms."""
    rng = np.random.default_rng(seed)
    ts, ids, data = [], [], []
    for arb_id, period in [(0x100, 0.01), (0x200, 0.02), (0x300, 0.05), (0x400, 0.1)]:
        stamps = np.arange(0, seconds, period) + rng.normal(0, 0.0003, int(seconds / period))
        values = ((np.arange(len(stamps)) * 37 + arb_id) % 65536).astype(np.uint64) << np.uint64(48)
        ts.append(stamps)
        ids.append(np.full(len(stamps), arb_id, dtype=np.uint32))
        data.append(values)
    order = np.argsort(np.concatenate(ts))
    n = len(order)
    return {
        "ts": np.concatenate(ts)[order],
        "arb_id": np.concatenate(ids)[order],
        "data": np.concatenate(data)[order],
        "label": np.full(n, -1, dtype=np.int8),
    }


@pytest.mark.parametrize("fault", ["drop", "freeze", "rate_halved"])
def test_injected_fault_is_ranked_first(fault):
    capture = traffic()
    middle = 200.0
    source = memory_source(capture)
    baseline = learn_baseline(source, 0.0, middle)
    passing = count_healthy_flags(source, baseline, middle, 400.0)
    holdout = {k: v[capture["ts"] >= middle] for k, v in capture.items()}
    start = 300.0
    failing = inject(holdout, fault, 0x200, start, np.random.default_rng(0))
    result = locate([failing.chunk], baseline, passing, Axis(middle, 1.0, 200), start + 2)
    assert result.suspects[0].arb_id == 0x200
    assert result.next_test


def test_healthy_data_raises_no_confident_suspect():
    capture = traffic()
    source = memory_source(capture)
    baseline = learn_baseline(source, 0.0, 200.0)
    passing = count_healthy_flags(source, baseline, 200.0, 400.0)
    holdout = {k: v[capture["ts"] >= 200.0] for k, v in capture.items()}
    result = locate([holdout], baseline, passing, Axis(200.0, 1.0, 200), 300.0)
    assert result.confidence < 0.3


def other_drive(seconds: int = 400) -> dict:
    """The same four messages recorded on another day, plus an id the healthy drive never sent."""
    drive = traffic(seconds, seed=1)
    extra_ts = np.arange(0, seconds, 0.05)
    merged = {
        "ts": np.concatenate([drive["ts"], extra_ts]),
        "arb_id": np.concatenate([drive["arb_id"], np.full(len(extra_ts), 0x500, dtype=np.uint32)]),
        "data": np.concatenate([drive["data"], np.zeros(len(extra_ts), dtype=np.uint64)]),
        "label": np.concatenate([drive["label"], np.full(len(extra_ts), -1, dtype=np.int8)]),
    }
    order = np.argsort(merged["ts"], kind="stable")
    return {k: v[order] for k, v in merged.items()}


def test_difference_present_before_the_failure_is_discounted():
    healthy = traffic()
    source = memory_source(healthy)
    baseline = learn_baseline(source, 0.0, 240.0)
    passing = count_healthy_flags(source, baseline, 240.0, 400.0)
    run = other_drive()
    failing = inject(run, "drop", 0x200, 300.0, np.random.default_rng(0))
    axis = Axis(0.0, 1.0, 400)
    without = locate([failing.chunk], baseline, passing, axis, 302.0, self_reference=False)
    assert without.suspects[0].arb_id == 0x500  # the id the healthy drive never sent ties the culprit and wins
    result = locate([failing.chunk], baseline, passing, axis, 302.0)
    assert result.suspects[0].arb_id == 0x200
    assert result.reference_windows > 0 and 0x500 in result.drive_specific_ids
    assert any("already differed from the healthy log" in f.text for f in build_facts(result))


def test_short_log_before_failure_uses_short_reference_and_says_so():
    healthy = traffic()
    source = memory_source(healthy)
    baseline = learn_baseline(source, 0.0, 240.0)
    passing = count_healthy_flags(source, baseline, 240.0, 400.0)
    run = other_drive()
    failing = inject(run, "drop", 0x200, 20.0, np.random.default_rng(0))
    axis = Axis(0.0, 1.0, 400)
    assert locate([failing.chunk], baseline, passing, axis, 22.0, self_reference=False).suspects[0].arb_id == 0x500
    result = locate([failing.chunk], baseline, passing, axis, 22.0)
    assert result.reference_mode == "short" and result.reference_windows == 17
    assert result.suspects[0].arb_id == 0x200
    assert any("Only 17 seconds of this log come before the failure" in f.text for f in build_facts(result))


def test_no_log_before_failure_falls_back_and_says_so():
    healthy = traffic()
    source = memory_source(healthy)
    baseline = learn_baseline(source, 0.0, 240.0)
    passing = count_healthy_flags(source, baseline, 240.0, 400.0)
    run = other_drive()
    failing = inject(run, "drop", 0x200, 4.0, np.random.default_rng(0))
    result = locate([failing.chunk], baseline, passing, Axis(0.0, 1.0, 400), 6.0)
    assert result.reference_windows == 0 and result.reference_mode == "none"
    assert any("too short to check" in f.text for f in build_facts(result))


def test_ochiai_matches_replay_formula():
    assert ochiai(failing_hit=10, passing_hit=0, failing_total=10) == pytest.approx(1.0)
    assert ochiai(10, 10, 10) == pytest.approx(10 / (10 * 20) ** 0.5)
    assert ochiai(0, 5, 10) == 0.0


def test_architecture_model_and_notes(tmp_path):
    path = tmp_path / "toy.dbc"
    path.write_text(DBC)
    model = load_dbc(path)
    info = model.impact_of_silence(256)
    assert info["sender"] == "ENGINE" and info["consumers"] == ["BRAKE", "DASH"] and info["cycle_ms"] == 10
    notes = architecture_notes(model)
    assert "ENGINE" in notes and "2 messages" in notes


def make_result():
    capture = traffic()
    source = memory_source(capture)
    baseline = learn_baseline(source, 0.0, 200.0)
    passing = count_healthy_flags(source, baseline, 200.0, 400.0)
    holdout = {k: v[capture["ts"] >= 200.0] for k, v in capture.items()}
    failing = inject(holdout, "drop", 0x100, 300.0, np.random.default_rng(0))
    return locate([failing.chunk], baseline, passing, Axis(200.0, 1.0, 200), 302.0)


def test_brief_uses_architecture_when_given(tmp_path):
    path = tmp_path / "toy.dbc"
    path.write_text(DBC)
    facts = build_facts(make_result(), load_dbc(path))
    text = render_template(facts)
    assert "EngineData" in text and "ENGINE" in text and "BRAKE, DASH" in text


def test_unsupported_numbers_are_caught():
    facts = [Fact("F1", "Message 0x100 stopped transmitting; it deviated in 12 of 16 windows.")]
    assert unsupported_claims("Message 0x100 stopped, in 12 of 16 windows [F1].", facts) == []
    assert unsupported_claims("Message 0x100 stopped in 15 of 16 windows [F1].", facts) == ["15"]
    assert unsupported_claims("Message 0x200 stopped [F1].", facts) == ["0x200"]


class StubModel:
    def __init__(self, reply: str):
        self.reply = reply

    def complete(self, system: str, user: str) -> str:
        return self.reply


def test_model_text_is_used_only_if_grounded():
    facts = [Fact("F1", "Message 0x100 stopped transmitting; it deviated in 12 of 16 windows.")]
    good = write_brief(facts, StubModel("Message 0x100 stopped transmitting in 12 of 16 windows [F1]."))
    assert good.written_by == "model"
    invented = write_brief(facts, StubModel("Message 0x100 stopped in 14 of 16 windows because of a short [F1]."))
    assert invented.written_by == "template" and invented.unsupported == ["14"]
    uncited = write_brief(facts, StubModel("Message 0x100 stopped."))
    assert uncited.written_by == "template"


def test_model_failure_falls_back_to_template():
    class Down:
        def complete(self, system, user):
            raise ConnectionError("no server")

    brief = write_brief([Fact("F1", "Message 0x100 stopped.")], Down())
    assert brief.written_by == "template" and "unavailable" in brief.rejected_model_text


# ---- DLT and MDF4 -------------------------------------------------------------

from errai_signals.dlt import DltStats, dlt_context, ingest_dlt, iter_dlt  # noqa: E402
from errai_signals.mdf import ingest_mdf, signal_health  # noqa: E402

COVESA_DLT = Path(__file__).parent / "data" / "covesa_testfile_extended.dlt"  # MPL-2.0, see NOTICE


def test_dlt_reads_real_covesa_file():
    stats = DltStats()
    messages = list(iter_dlt(COVESA_DLT, stats))
    assert len(messages) == 111 and stats.damaged_records == 0
    levels = {m.level for m in messages if m.message_type == "log"}
    assert {1, 2, 3, 4} <= levels
    first = messages[0]
    assert (first.ecu, first.apid, first.ctid) == ("ECU1", "LOG", "TEST") and "log level 1" in first.text


def test_dlt_recovers_after_garbage(tmp_path):
    damaged = tmp_path / "damaged.dlt"
    damaged.write_bytes(b"\x00garbage\xff" * 5 + COVESA_DLT.read_bytes())
    stats = DltStats()
    assert len(list(iter_dlt(damaged, stats))) == 111
    assert stats.skipped_bytes == 45 and stats.damaged_records == 1


def test_dlt_context_finds_errors_near_failure(tmp_path):
    report = ingest_dlt(COVESA_DLT, tmp_path)
    context = dlt_context(report["output"], t0=1605701716.8, before=10, after=10)
    assert context.groups[0]["errors"] == 1 and context.groups[0]["app"] == "LOG"
    quiet = dlt_context(report["output"], t0=1.0, before=10, after=10)
    assert quiet.groups == []


def test_brief_includes_dlt_evidence(tmp_path):
    report = ingest_dlt(COVESA_DLT, tmp_path)
    context = dlt_context(report["output"], t0=1605701716.8, before=10, after=10)
    facts = build_facts(make_result(), None, None, dlt=context)
    assert any("ECU software logged 1 errors" in f.text for f in facts)


def test_mdf_signals_and_health(tmp_path):
    asammdf = pytest.importorskip("asammdf")
    t = np.arange(0, 10, 0.01)
    speed = asammdf.Signal(samples=np.sin(t), timestamps=t, name="speed")
    stuck = asammdf.Signal(samples=np.ones_like(t), timestamps=t, name="stuck")
    with asammdf.MDF(version="4.10") as mdf:
        mdf.append([speed, stuck])
        mdf.save(tmp_path / "bench.mf4", overwrite=True)
    report = ingest_mdf(tmp_path / "bench.mf4", tmp_path)
    assert report["samples"] == 2 * len(t)
    health = {row["signal"]: row for row in signal_health(report["output"])}
    assert health["speed"]["rate_hz"] == pytest.approx(100, rel=0.01) and health["speed"]["unchanged_step_share"] < 0.05
    assert health["stuck"]["unchanged_step_share"] == 1.0


def test_damaged_dbc_is_repaired_and_reported(tmp_path):
    damaged = DBC.replace("BO_ 512 BrakeData", "BO_ 3000 BrakeData") + 'VAL_ 3000 Pressure 0 "off"\nBA_ "GenMsgCycleTime" BO_ 3000 20;\n'
    path = tmp_path / "damaged.dbc"
    path.write_text(damaged)
    model = load_dbc(path)
    assert len(model.repairs) >= 2  # long id read as 29-bit, value table closed
    assert any(m.name == "BrakeData" for m in model.messages.values())
    assert "repairs" in architecture_notes(model)


def test_architecture_notes_compare_declared_with_observed_rates():
    from errai_signals.architecture import ArchitectureModel, MessageInfo, architecture_notes

    model = ArchitectureModel(source="test", messages={
        0x10: MessageInfo(frame_id=0x10, name="Fast", sender="ECU_A", receivers=["ECU_B"], cycle_ms=10, signal_names=[]),
        0x20: MessageInfo(frame_id=0x20, name="Slow", sender="ECU_C", receivers=[], cycle_ms=100, signal_names=[]),
    })
    text = architecture_notes(model, {0x10: 50.0, 0x99: 5.0}, 60.0)
    assert "Rate mismatches (1)" in text and "declared 100.0 Hz, observed 50.0 Hz" in text
    assert "0x99" in text and "ECU_C: 1 of 1 messages never seen" in text


def test_ask_answers_from_dbc_and_refuses_unknown_names():
    from errai_signals.architecture import ArchitectureModel, MessageInfo, answer_question

    model = ArchitectureModel(source="t.dbc", messages={
        0x10: MessageInfo(0x10, "SteerData", "PSCM", ["ABS", "GWM"], 10, ["a", "b"]),
    })
    text = answer_question(model, "What happens if PSCM goes silent?")
    assert "ABS, GWM" in text and "SteerData" in text
    assert "No ECU or message" in answer_question(model, "what about the brakes?")


def test_ids_on_several_buses_are_counted_not_hidden(tmp_path):
    from errai_signals.ingest import ingest_file
    lines = []
    for i in range(10):
        t = 1.0 + i * 0.1
        lines += [f"({t:.6f}) can0 123#0102", f"({t + 0.01:.6f}) can1 123#FFFF", f"({t + 0.02:.6f}) can1 00000123#AA", f"({t + 0.03:.6f}) can0 456#00"]
    log = tmp_path / "two_buses.log"
    log.write_text("\n".join(lines) + "\n")
    report = ingest_file(log, tmp_path / "out")
    assert report.quality.ids_on_several_streams == 1          # only 0x123 is on several streams; 0x456 is not
    assert report.quality.ids_on_several_streams_examples == [0x123]


def signal_drive(seconds: int, seed: int, impostor_from: float | None = None, state_break_from: float | None = None):
    """Four messages: 0x10, 0x18 and 0x20 carry speeds that track each other, 0x30 carries gear and light states.

    With `impostor_from`, 0x20's speed is replaced by a value inside its healthy range that no longer tracks 0x10.
    With `state_break_from`, 0x30 reports the light on while the gear is not reverse."""
    from errai_signals.signals import SignalTable

    rng = np.random.default_rng(seed)
    t = np.arange(0, seconds, 0.05)
    speed = 60 + 40 * np.sin(t / 15 + seed)
    rows_ts, rows_id, rows_val = [], [], []
    for arb_id, value in ((0x10, speed), (0x18, 0.5 * speed - 3), (0x20, 2.0 * speed + 5)):
        v = value + rng.normal(0, 0.2, len(t))
        if arb_id == 0x20 and impostor_from is not None:
            late = t >= impostor_from
            v[late] = 2.0 * 60 + 5  # constant, inside the healthy range
        rows_ts.append(t)
        rows_id.append(np.full(len(t), arb_id))
        rows_val.append(np.stack([v, np.full(len(t), np.nan)], axis=1))
    gear = (np.floor(t / 20) % 2).astype(np.float32)  # 1 = reverse
    light = gear.copy()
    if state_break_from is not None:
        light[(t >= state_break_from) & (gear == 0)] = 1
    rows_ts.append(t)
    rows_id.append(np.full(len(t), 0x30))
    rows_val.append(np.stack([gear, light], axis=1))
    ts = np.concatenate(rows_ts)
    order = np.argsort(ts, kind="stable")
    return SignalTable(ts[order], np.concatenate(rows_id)[order], np.concatenate(rows_val).astype(np.float32)[order])


@pytest.mark.parametrize("which", ["impostor", "state"])
def test_signal_level_finds_a_masquerade(which):
    from errai_signals.signals import build_signal_baseline, locate_signals, windows_of

    healthy = windows_of(signal_drive(600, 0))
    baseline, passing = build_signal_baseline(healthy)
    assert baseline.relations and baseline.constraints
    kwargs = {"impostor_from": 200.0} if which == "impostor" else {"state_break_from": 200.0}
    run = signal_drive(300, 1, **kwargs)
    axis = Axis(0.0, 1.0, 301)
    result = locate_signals(run, baseline, passing, axis, 202.0)
    if which == "impostor":
        assert result.suspects[0].arb_id == 0x20  # the impostor, not 0x10 or 0x18 whose single broken relation is outvoted
        assert {0x10, 0x18}.isdisjoint(result.top_ids(1))
    else:
        assert (result.suspects[0].arb_id, result.suspects[0].kind) == (0x30, "sig_state")


def test_deviation_no_more_frequent_than_before_is_not_ranked():
    healthy = traffic()
    source = memory_source(healthy)
    baseline = learn_baseline(source, 0.0, 240.0)
    passing = count_healthy_flags(source, baseline, 240.0, 400.0)
    failing = inject(other_drive(), "drop", 0x200, 300.0, np.random.default_rng(0))
    result = locate([failing.chunk], baseline, passing, Axis(0.0, 1.0, 400), 302.0)
    assert 0x500 not in result.top_ids(10)  # flagged in every second before and during: never a suspect


def test_brief_reports_signal_level_lead_and_how_it_compares():
    from errai_signals.signals import build_signal_baseline, locate_signals, windows_of

    baseline, passing = build_signal_baseline(windows_of(signal_drive(600, 0)))
    signal_result = locate_signals(signal_drive(300, 1, state_break_from=200.0), baseline, passing, Axis(0.0, 1.0, 301), 202.0)
    capture = traffic()
    source = memory_source(capture)
    message_baseline = learn_baseline(source, 0.0, 200.0)
    message_passing = count_healthy_flags(source, message_baseline, 200.0, 400.0)
    failing = inject({k: v[capture["ts"] >= 200.0] for k, v in capture.items()}, "drop", 0x200, 300.0, np.random.default_rng(0))
    result = locate([failing.chunk], message_baseline, message_passing, Axis(200.0, 1.0, 200), 302.0)
    texts = [f.text for f in build_facts(result, signal_result=signal_result)]
    line = next(t for t in texts if t.startswith("Decoded with the DBC"))
    assert "0x30" in line and "a different message" in line
