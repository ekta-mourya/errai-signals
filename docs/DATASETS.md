# Datasets: what was read, what was tested

Status as of 10 Dec 2026. "Tested" means the reader ran on the real files and the figures are in `RESULTS.md`.

| Source | Format | Status | Notes |
|---|---|---|---|
| danjulio/can_logs (Nissan Leaf) | OVMS CRTD | **Tested**, all 184 files read (5.2M frames) | CC0. No DBC, so analysis is by message id. Short scripted captures; see the limits in `RESULTS.md` |
| Rrai997/AutoCAN | CSV, three header variants | **Tested**, all 52 files read (18.1M frames, 870 MB) | No licence stated: used internally, nothing redistributed. 1.8% of rows (337,210) have ids damaged by a spreadsheet export (`1E3` stored as `1.00E+03`); these are counted and skipped, not guessed |
| commaai/opendbc | DBC | **Tested**, 58 of 58 files read, 8 of them only after repairs | Faults found in real files: missing `;`, ids too long for 11 or 29 bits, names starting with a digit. Each repair is reported |
| open-vehicle-control-system/dbc | DBC | **Tested** (1 file, iBooster) | |
| COVESA dlt-daemon and dlt-viewer sample files | DLT v1 | **Tested on 2 of 4**: `testfile.dlt` (105 messages) and `testfile_extended.dlt` (111). The DLT v2 file (128 bytes) and the dlt-viewer file (71 bytes, no storage header) are read as 0 messages and reported as skipped bytes | DLT v2 and headerless files are not read yet |
| CANdid (Univ. of Adelaide) | can-utils log + video, GPS, action logs | Reader exists (`candump`); **not yet run on real files** | Hosted outside GitHub; our build environment could not reach it. Needs a download |
| DTU CAN IDS datasets (`can-train-and-test`) | `.log` (SocketCAN) and `.csv` | `.log`: reader exists, **not run on real files**. `.csv` layout: **not read yet** | Hosted on Bitbucket. Four vehicles with several attack-free drives each: kept untouched as the held-out test for self-reference |
| ORNL ROAD (raw logs) | candump `.log` + `capture_metadata.json` | **Tested** (`benchmarks/run_road_ornl.py`, RESULTS.md). First run held out; development data since the short reference | Downloaded by hand. Accelerator and fuzzing captures have no single injected id and are skipped |
| ORNL ROAD (`signal_extractions`) | decoded signals per id, CSV + `anonymized.dbc` | **Tested** (`benchmarks/run_road_signals.py`): 4 development and 9 held-out masquerade captures, split fixed in `docs/MASQUERADE_PROTOCOL.md` | `ambient/` also holds copies of attack captures; only `ambient_*` files are healthy |
| 142-capture attack set of 7 Dec | CSV `timestamp,arbitration_id,data_field,attack` | **Tested** before self-reference (RESULTS.md) | First published as ORNL ROAD by mistake; attack names (DoS, double, triple, force-neutral, standstill...) and `attack-free` files point to another public CAN intrusion set. Source being confirmed |
| ORNL Intermittent Fault, DriverID | CAN/J1939 logs | **Not run** | Hosted on ORNL/data portals. Intermittent Fault is the closest public set to real component faults, so it is the next test |
| ECUPrint | voltage + CAN logs | **Not run** | The GitHub repository holds documents and links; recordings are hosted elsewhere. Research use, cite the paper |
| ASAM MDF4 files | `.mf4` | Reader tested on a generated file; **no real bench file yet** | The customer's own format is the one to test first |
| Vendor logs (BLF, ASC, TRC) | python-can readers | Reader exists; **not run on real files** | |

"Reader exists, not run on real files" means: written, unit-tested on a small hand-made sample, but never run on a file from the real dataset. Do not read it as supported.
