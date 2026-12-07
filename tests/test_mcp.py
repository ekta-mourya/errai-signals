import json
import subprocess
import sys
from pathlib import Path

from errai_signals.architecture import ArchitectureModel, MessageInfo
from errai_signals.mcp_server import Tools, find_references, handle, name_variants


def model():
    return ArchitectureModel(source="t.dbc", messages={
        0x7E: MessageInfo(0x7E, "SteeringPinion_Data", "PSCM", ["ABS", "GWM"], 10, ["a", "b"])})


def test_name_variants_cover_common_code_spellings():
    v = name_variants("SteeringPinion_Data")
    assert {"SteeringPinion_Data", "steering_pinion_data", "STEERING_PINION_DATA", "SteeringPinionData"} <= v


def test_references_found_across_languages_with_file_and_line(tmp_path: Path):
    (tmp_path / "a.c").write_text("int x;\nvoid rx_steering_pinion_data(void);\n")
    (tmp_path / "b.swift").write_text("let m = SteeringPinionData()\n")
    (tmp_path / "c.py").write_text("nothing here\n")
    hits = find_references(tmp_path, "SteeringPinion_Data")
    assert {(h["file"], h["line"]) for h in hits} == {("a.c", 2), ("b.swift", 1)}


def test_unknown_message_is_refused_not_guessed(tmp_path: Path):
    tools = Tools(model(), tmp_path)
    assert "do not assume" in tools.call("message_info", {"message": "Brake_Data"})
    assert "ABS, GWM" in tools.call("impact_of_change", {"message": "0x7E"})


def test_protocol_over_stdio(tmp_path: Path):
    dbc = Path(__file__).parent / "data" / "tiny.dbc"
    if not dbc.exists():
        dbc.write_text('VERSION ""\nNS_ :\nBS_:\nBU_: PSCM ABS\nBO_ 126 SteeringPinion_Data: 8 PSCM\n SG_ Angle : 0|16@1+ (1,0) [0|0] "" ABS\nBA_DEF_ BO_ "GenMsgCycleTime" INT 0 65535;\nBA_ "GenMsgCycleTime" BO_ 126 10;\n')
    lines = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
             {"jsonrpc": "2.0", "method": "notifications/initialized"},
             {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
             {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "message_info", "arguments": {"message": "SteeringPinion_Data"}}},
             {"jsonrpc": "2.0", "id": 4, "method": "nope"}]
    out = subprocess.run([sys.executable, "-m", "errai_signals.mcp_server", "--dbc", str(dbc), "--src", str(tmp_path)],
                         input="\n".join(map(json.dumps, lines)) + "\n", capture_output=True, text=True, timeout=30)
    replies = [json.loads(x) for x in out.stdout.splitlines()]
    assert [r["id"] for r in replies] == [1, 2, 3, 4]
    assert len(replies[1]["result"]["tools"]) == 4
    assert "PSCM" in replies[2]["result"]["content"][0]["text"]
    assert replies[3]["error"]["code"] == -32601


def test_search_not_blocked_by_skip_dir_names_above_the_root(tmp_path: Path):
    root = tmp_path / "build" / "proj"  # 'build' is skipped inside a tree, never above its root
    root.mkdir(parents=True)
    (root / "x.py").write_text("EngBrakeData\n")
    assert find_references(root, "EngBrakeData")
