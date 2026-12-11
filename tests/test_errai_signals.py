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


def test_candump_reader_keeps_can_fd_and_separates_error_frames(tmp_path):
    log = tmp_path / "trace.log"
    fd_payload = bytes(range(16))
    log.write_text(
        "(1436509052.249713) can0 044#2A366C2BBA\n"
        "(1436509052.449847) can0 0F6#7ADFE07BD2\n"
        f"(1436509052.650000) can1 123##1{fd_payload.hex().upper()}\n"
        "(1436509052.700000) can0 20000004#0000000000000000\n"  # SocketCAN error frame (CAN_ERR_FLAG)
        "(1436509052.800000) can0 100#R\n"
    )
    chunks, stats = read_frames(log)
    chunk = next(chunks)
    assert list(chunk["arb_id"]) == [0x044, 0x0F6, 0x123]
    assert list(chunk["dlc"]) == [5, 5, 16]
    assert list(chunk["is_fd"]) == [False, False, True]
    assert pack_payload(fd_payload) == int(chunk["data"][2]) and chunk["data_tail"][2] == fd_payload[8:]
    assert list(chunk["bus"]) == [0, 0, 1]
    assert stats.fd_frames == 1 and stats.error_frames == 1 and stats.error_ts == [1436509052.7]
    assert stats.rows_skipped["remote frame"] == 1


def test_vendor_files_keep_fd_wide_channels_and_absolute_asc_time(tmp_path, monkeypatch):
    """BLF and ASC written by python-can: FD payload in full, a channel above 255, ASC time from its date line."""
    import time

    import can

    monkeypatch.setenv("TZ", "UTC")  # python-can's ASCWriter writes the date line in the machine's zone
    time.tzset()

    start = 1700000000.25
    messages = [
        can.Message(timestamp=start, arbitration_id=0x100, data=bytes(range(8)), channel=1),
        can.Message(timestamp=start + 0.01, arbitration_id=0x18FEF100, is_extended_id=True, is_fd=True,
                    data=bytes(range(64)), channel=1),
        can.Message(timestamp=start + 0.02, arbitration_id=0x200, data=b"\x01\x02", channel=300),
        can.Message(timestamp=start + 0.03, is_error_frame=True, channel=1),
    ]
    blf, asc = tmp_path / "drive.blf", tmp_path / "drive.asc"
    for path, writer in ((blf, can.BLFWriter), (asc, can.ASCWriter)):
        with writer(str(path)) as out:
            for message in messages:
                out.on_message_received(message)
    for path in (blf, asc):
        report = ingest_file(path, tmp_path / "out")
        rows = pq.read_table(report.output).to_pylist()
        assert [r["arb_id"] for r in rows] == [0x100, 0x18FEF100, 0x200], path.name
        assert rows[1]["is_fd"] and rows[1]["dlc"] == 64 and rows[1]["data_tail"] == bytes(range(8, 64))
        assert report.quality.fd_frames == 1 and report.quality.error_frames == 1
        assert abs(rows[0]["ts"] - start) < 1e-3, (path.name, rows[0]["ts"])
    assert {r["bus"] for r in pq.read_table(tmp_path / "out" / "drive.parquet").to_pylist()} >= {1}


def test_mdf4_bus_log_from_a_real_logger(tmp_path):
    """tests/data/canedge_sample.mf4: a real CANedge recording (CSS Electronics, MIT)."""
    report = ingest_file(Path(__file__).parent / "data" / "canedge_sample.mf4", tmp_path / "out")
    assert report.format == "mf4" and report.rows_kept == report.rows_read == 1815
    table = pq.read_table(report.output)
    ts = table.column("ts").to_numpy()
    assert np.all(np.diff(ts) >= 0)  # groups merged in time order
    assert 1622547830 < ts[0] < 1622547831  # absolute: the file's start time is 2021-06-01 13:43:49+02:00
    assert table.column("is_ext").to_numpy().all()  # a J1939 truck: every id is 29-bit


def test_error_frame_bursts_are_reported(tmp_path):
    log = tmp_path / "bus.log"
    lines = [f"({100.0 + i * 0.01:.6f}) can0 100#{i % 256:02X}" for i in range(300)]
    lines += [f"({101.2 + i * 0.05:.6f}) can0 20000004#0000000000000000" for i in range(10)]
    log.write_text("\n".join(sorted(lines, key=lambda line: float(line[1:].split(")")[0]))) + "\n")
    report = ingest_file(log, tmp_path / "out")
    assert report.quality.error_frames == 10
    assert report.quality.error_bursts and report.quality.error_bursts[0]["start"] == 101.0
    assert pq.read_table(report.output).num_rows == 300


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


def fd_traffic(seconds: int = 400) -> dict:
    """`traffic()` plus one 16-byte CAN FD message whose second 8 bytes carry a counter."""
    base = traffic(seconds)
    stamps = np.arange(0, seconds, 0.02)
    counter = np.arange(len(stamps))
    tails = [int(c % 65536).to_bytes(2, "big") + bytes(6) for c in counter]
    n = len(base["ts"])
    merged = {
        "ts": np.concatenate([base["ts"], stamps]),
        "arb_id": np.concatenate([base["arb_id"], np.full(len(stamps), 0x600, dtype=np.uint32)]),
        "data": np.concatenate([base["data"], np.full(len(stamps), 0x1122334455667788, dtype=np.uint64)]),
        "label": np.concatenate([base["label"], np.full(len(stamps), -1, dtype=np.int8)]),
    }
    tail_all = [b""] * n + tails
    order = np.argsort(merged["ts"], kind="stable")
    out = {k: v[order] for k, v in merged.items()}
    out["data_tail"] = [tail_all[i] for i in order]
    return out


def test_fault_in_can_fd_payload_past_byte_7_is_found_and_named_by_its_id():
    capture = fd_traffic()
    source = memory_source(capture)
    baseline = learn_baseline(source, 0.0, 200.0)
    passing = count_healthy_flags(source, baseline, 200.0, 400.0)
    failing = {k: (v[capture["ts"] >= 200.0] if k != "data_tail" else [t for t, keep in zip(v, capture["ts"] >= 200.0) if keep]) for k, v in capture.items()}
    # freeze only bytes 8..15 of 0x600 from 300 s; bytes 0..7 never moved, so lane 0 cannot show it
    frozen = None
    for i, (stamp, arb_id) in enumerate(zip(failing["ts"], failing["arb_id"])):
        if arb_id == 0x600 and stamp >= 300.0:
            frozen = frozen or failing["data_tail"][i]
            failing["data_tail"][i] = frozen
    from errai_signals.frames import expand_fd_lanes

    result = locate([expand_fd_lanes(failing)], baseline, passing, Axis(200.0, 1.0, 200), 302.0)
    top = result.suspects[0]
    assert (top.arb_id, top.kind, top.payload_bytes) == (0x600, "frozen", "payload bytes 8-15")
    assert len({s.arb_id for s in result.suspects}) == len(result.suspects)  # one entry per message, lanes merged
    assert "payload bytes 8-15" in result.next_test
    assert any("0x600 (payload bytes 8-15)" in f.text for f in build_facts(result))


def test_classic_logs_give_identical_results_with_lane_support():
    """No long FD frame -> expand_fd_lanes changes nothing, so earlier results stand."""
    from errai_signals.frames import expand_fd_lanes

    capture = traffic()
    with_tail = dict(capture, data_tail=[b""] * len(capture["ts"]))
    expanded = expand_fd_lanes(with_tail)
    assert set(expanded) == set(capture)
    for key in capture:
        assert np.array_equal(expanded[key], capture[key])


def test_batch_ingest_never_overwrites_files_with_the_same_name(tmp_path):
    """Loggers reuse names across folders, and one capture may exist in two formats."""
    from errai_signals.ingest import ingest_many, output_names

    sources = []
    for folder in ("00000001", "00000002"):
        (tmp_path / folder).mkdir()
        log = tmp_path / folder / "trace.log"
        log.write_text(f"(1.0) can0 {folder[-3:]}#01\n")
        sources.append(log)
    sources.append(tmp_path / "broken.log")
    sources[-1].write_text("not a log\n")
    assert output_names([Path("a/x/d.blf"), Path("a/y/d.blf"), Path("a/y/d.asc")]) == ["x_d", "y_d_blf", "y_d_asc"]
    reports = ingest_many(sources, tmp_path / "out", workers=1)
    assert [r["ok"] for r in reports] == [True, True, False]  # the broken file is reported, the others still read
    outputs = sorted(p.name for p in (tmp_path / "out").glob("*.parquet"))
    assert outputs == ["00000001_trace.parquet", "00000002_trace.parquet"]


J1939_DBC = """VERSION ""
NS_ :
BS_:
BU_: EMS DASH
BO_ 2364540158 EEC1: 8 EMS
 SG_ EngineSpeed : 24|16@1+ (0.125,0) [0|8031.875] "rpm" DASH
BO_ 2147484160 Proprietary29: 8 EMS
 SG_ Value : 0|8@1+ (1,0) [0|255] "" DASH
BA_DEF_ "ProtocolType" STRING ;
BA_DEF_DEF_ "ProtocolType" "";
BA_ "ProtocolType" "J1939";
"""


def test_j1939_ids_on_the_bus_match_dbc_messages_by_pgn(tmp_path):
    """DBC: EEC1 as 0x0CF004FE (placeholder source 0xFE). Bus: priority 3, source 0x00 -> 0x0CF00400."""
    dbc = tmp_path / "truck.dbc"
    dbc.write_text(J1939_DBC)
    model = load_dbc(dbc)
    assert model.find(0x0CF00400).name == "EEC1"
    assert model.find(0x18F00417).name == "EEC1"  # other priority and source: same PGN 0xF004
    assert model.find(0x0CF00500) is None  # another PGN
    assert model.find(0x123) is None  # ids up to 0x7FF are only ever matched exactly
    assert model.find(0x18FF0000 | 0x200) is None  # a PGN the DBC lacks
    notes = architecture_notes(model, {0x0CF00400: 100.0, 0x0CF00500: 10.0}, 60.0)
    assert "0xCF00400" not in notes.split("does not define")[1].split("**ECUs")[0]
    assert "0xCF00500" in notes


def test_signal_decoding_matches_j1939_ids_and_reads_whole_can_fd_payloads(tmp_path):
    from errai_signals.signals import decode_frames

    dbc = tmp_path / "truck.dbc"
    dbc.write_text(J1939_DBC.replace(
        'BA_DEF_ "ProtocolType"',
        'BO_ 1792 FdStatus: 16 EMS\n SG_ Late : 96|16@1+ (1,0) [0|65535] "" DASH\nBA_DEF_ "ProtocolType"',
    ))
    model = load_dbc(dbc)
    rpm = (1500 * 8).to_bytes(2, "little")
    frames = {
        "ts": np.array([1.0, 2.0, 3.0]),
        "arb_id": np.array([0x0CF00400, 0x700, 0x700], dtype=np.uint32),  # bus id differs from the DBC's 0x0CF004FE
        "data": np.array([pack_payload(bytes(3) + rpm + bytes(3)), 0, 0], dtype=np.uint64),
        "data_tail": [b"", bytes(4) + (1234).to_bytes(2, "little") + bytes(2), bytes(4) + (77).to_bytes(2, "little") + bytes(2)],
    }
    exact_only = decode_frames(frames, model.database)
    assert 0x0CF00400 not in set(exact_only.arb_id.tolist())  # without the model the truck id is not found
    table = decode_frames(frames, model.database, model)
    by_name = {name: key for key, name in table.names.items()}
    assert table.values[0, by_name["EEC1.EngineSpeed"][1]] == 1500.0
    assert table.values[1:, by_name["FdStatus.Late"][1]].tolist() == [1234.0, 77.0]  # bytes 12-13 of a 16-byte FD frame


def test_asc_time_does_not_depend_on_the_machine_time_zone(tmp_path, monkeypatch):
    """An ASC date line has no zone. The same file must give the same time stamps on any machine."""
    import time

    asc = tmp_path / "bench.asc"
    asc.write_text(
        "date Sam Sep 30 15:06:13.191 2017\nbase hex  timestamps absolute\ninternal events logged\n"
        "Begin Triggerblock Sam Sep 30 15:06:13.191 2017\n   0.000000 Start der Messung\n"
        "   1.015991 1  123             Rx   d 2 AA BB\nEnd TriggerBlock\n"
    )
    seen = []
    for machine in ("UTC", "Asia/Kolkata", "America/Detroit"):
        monkeypatch.setenv("TZ", machine)
        time.tzset()
        default = next(read_frames(asc)[0])["ts"][0]
        berlin = next(read_frames(asc, asc_tz="Europe/Berlin")[0])["ts"][0]
        seen.append((default, berlin))
    monkeypatch.delenv("TZ")
    time.tzset()
    assert len(set(seen)) == 1
    from datetime import datetime, timezone

    assert seen[0][0] == pytest.approx(datetime(2017, 9, 30, 15, 6, 14, 206991, tzinfo=timezone.utc).timestamp(), abs=1e-6)
    assert seen[0][0] - seen[0][1] == pytest.approx(2 * 3600)  # 15:06 in Berlin (summer time) is 13:06 UTC


def test_error_frame_bursts_near_the_failure_reach_the_brief():
    capture = traffic()
    source = memory_source(capture)
    baseline = learn_baseline(source, 0.0, 200.0)
    passing = count_healthy_flags(source, baseline, 200.0, 400.0)
    failing = inject({k: v[capture["ts"] >= 200.0] for k, v in capture.items()}, "drop", 0x200, 300.0, np.random.default_rng(0))
    result = locate([failing.chunk], baseline, passing, Axis(200.0, 1.0, 200), 302.0)
    quality = {
        "error_frames": 41,
        "error_bursts": [{"start": 297.0, "end": 299.0, "error_frames": 37}, {"start": 50.0, "end": 51.0, "error_frames": 4}],
        "rows_skipped": {"error frame (kept in the quality report)": 41, "remote frame": 3},
    }
    texts = [f.text for f in build_facts(result, quality=quality)]
    bursts = [t for t in texts if "CAN error frames in bursts" in t]
    assert len(bursts) == 1 and "37 CAN error frames" in bursts[0] and "from 5 s before" in bursts[0]
    assert not any("could not be read" in t for t in texts)  # error and remote frames were read
    assert any("41 CAN error frames in the whole log" in t for t in texts)
