# Errai Signals

[![tests](https://github.com/ekta-mourya/errai-signals/actions/workflows/tests.yml/badge.svg)](https://github.com/ekta-mourya/errai-signals/actions/workflows/tests.yml)

**From raw vehicle logs to a ranked list of suspects, an architecture-aware brief, and a timeline. Runs on your own machines, offline.**

Errai Signals reads the logs an automotive R&D team already has (CAN traces, DLT logs, MDF4
recordings), cleans them without throwing anything away, and answers one question: *which
message or ECU should we look at first for this failure, and what test would settle it?*
It sits beside [errai-replay](https://github.com/ekta-mourya/errai-replay) (finds the code
behind a failing test) and [errai-trace](https://github.com/ekta-mourya/errai-trace)
(requirements and architecture options). It uses Replay's Ochiai scoring on signals instead of code lines.

<!-- headline:start -->
| Measured on public logs, details in [docs/RESULTS.md](docs/RESULTS.md) | |
|---|---|
| Right message ranked 1st, injected fault, **baseline from a different vehicle of the same platform** (1,200 trials) | **87%** (before self-reference: 25%; random: 9%) |
| Same, in the top 3 | **95%** |
| Same test, fault only 5 to 40 s into the drive (short lead-in, as in ORNL ROAD) | **82%** first, 94% top 3 (before the short reference: 34%) |
| ORNL ROAD, 13 direct injections, one healthy drive recorded under *different* conditions (road vs dyno) | **10 of 13** first, 12 of 13 top 3 (before self-reference: 0) |
| ORNL ROAD, same, all 12 healthy drives as baseline | **12 of 13** first, 13 of 13 top 3 |
| ORNL ROAD, 13 masquerade attacks (message replaced, timing unchanged), message level | **weak**: 1 of 13 first with one drive, 5 of 13 pooled |
| ORNL ROAD masquerade, **signal level** (decoded with the DBC), 9 held-out captures, one mismatched drive | **3 of 9** first, 4 of 9 top 3 (message level: 0 of 9); correlated-signal 2 of 3, reverse light 1 of 6 |
| Right message ranked 1st, injected fault, baseline from the first half of the same drive, 8 vehicles never used for tuning (1,600 trials) | **96%** (random: 9%) |
| Labelled attacks: first suspect is an attack id | DoS **10 of 10**, spoofing **12 of 12**, fuzzy **10 of 10**, replay **9 of 10** |
| One 3.8 GB log, 81.9 million frames, 11.7 hours | ingest 239 s, **537 MB** peak memory; baseline and analysis over the whole log 6 s, 465 MB |
| Public logs read without failing | 236 CAN logs (1.12 GB, 23.3 M frames), 59 of 59 DBC files, 2 of 4 COVESA DLT sample files (the other two, DLT v2 and one with no storage header, are reported as skipped) |
| Real vendor and logger files read without failing | **49 of 49**: 24 CANedge MDF4 recordings (1.32 M frames), 24 Vector BLF/ASC and PEAK TRC files, 21 of them with a Vector or PEAK tool in the file header (CAN FD to 64 bytes, error frames, TRC v1.0 to v2.1), 1 MDF4 signal file. [results/real_files.json](results/real_files.json) |
<!-- headline:end -->

Injected faults are easy cases by design (the answer is known, so it can be scored). They show the
method works and where it breaks. They are not a promise about your ECU. The same-drive figure is the easy
version of the test; the different-vehicle figure is closer to real use, where the healthy log is another drive.
The attack rows are the same drive too: the AutoCAN attack files are the normal capture with attack frames added.
The message-level ORNL ROAD rows are development data (the short reference was designed after ROAD's first run) and come from code
`1f02621` (self-reference with the short reference and the no-increase rule). The signal-level row is a held-out test, run once. Random guessing
on ROAD ranks the right message first in about 0.2 of 26 captures. [docs/RESULTS.md](docs/RESULTS.md) lists the cases where it fails.

**Use a healthy log recorded under the same conditions** (same rig or dyno, same test script) and keep at least
40 s of log before each failure. Both decide the result more than any setting.

## What goes in, what comes out

| | |
|---|---|
| **In** | CAN and CAN FD logs: `candump`/SocketCAN `.log`, OVMS `.crtd`, AutoCAN-style `.csv`, Vector `.asc`/`.blf`, PEAK `.trc`, MDF4 bus logging `.mf4` (CANedge, Vector and other loggers). MDF4 signal files. DLT `.dlt` logs. DBC files, J1939 included. A *healthy* log of the same vehicle, recorded under the same conditions |
| **Out** | `findings.json` (ranked suspects with the evidence behind each; with `--dbc`, a second, signal-level ranking from decoded values), `brief.md` (the language layer), `timeline.svg`, `*.quality.json` (what was wrong with the data) |
| **Runs on** | a laptop or a cluster node, no network, no GPU, no language model required |

Example from the demo (synthetic traffic generated from a real DBC, see
[examples/](examples/)): one ECU's steering message goes quiet.

```
- Message 0x7E stopped transmitting, first seen 400 s into the log. It deviated in 13 of 16
  one-second windows around the failure, and in 0 windows without the failure (score 0.90, confidence 0.82). [F1]
- 2 messages (for example 0x204, 0x23A) already differed from the healthy log in most of the 265 seconds
  checked before the failure, so they were discounted; if this number is large, the healthy log is a poor
  match for this drive. [F2]
- According to ford_lincoln_base_pt.dbc, 0x7E is SteeringPinion_Data, sent by PSCM every 10 ms,
  carrying 6 signals that are read by ABS_ESC, CMR_DSMC, ECM_Diesel, GWM, IPMA_ADAS, PCM,
  PCM_HEV, TCCM, TCM_DSL, VDM. [F4]
- Verify id 0x7E first (silent): power-cycle or isolate the sender and check that it transmits again. [F5]
```

![timeline](examples/demo_output/timeline.svg)

## Try it

```bash
pip install -r requirements.txt
python -m pytest tests -q                                   # 38 tests

# 1. logs -> Parquet plus a data-quality report
python -m errai_signals ingest drive.blf healthy.blf ecu.dlt --out parquet/   # Vector .asc: add --asc-tz Asia/Kolkata (the recording PC's zone)

# 2. which message first? needs a healthy log of the same vehicle and when the failure was noticed
python -m errai_signals rca --failing parquet/drive.parquet --healthy parquet/healthy.parquet \
    --t0 1700000402.0 --dbc vehicle.dbc --dlt parquet/ecu.dlt.parquet --out out/

# 3. architecture notes from any DBC (and `errai_signals.mcp_server` to use these facts from Copilot / VS Code: docs/COPILOT.md)
python -m errai_signals architecture --dbc vehicle.dbc            # add --log <parquet> to compare declared vs observed rates
python -m errai_signals ask --dbc vehicle.dbc "What happens if PSCM goes silent?"   # lookup from the DBC, no model needed

# the published benchmark, and the multi-GB test
python -m errai_signals bench --parquet parquet/ --out results/rca_benchmark.json
python benchmarks/scale_test.py parquet/Normal.parquet work/ 130
```

## How it works

1. **Read** each format as a stream into one table: time, bus, id, length, payload, label. Nothing is
   loaded whole; memory depends on the chunk size, not the file size. Rows it cannot read are counted by reason.
2. **Check the data**: out-of-order timestamps, duplicates, silent stretches, ids damaged by exports. Flag, never delete.
3. **Learn what healthy looks like** for this vehicle from a healthy log: how often each message arrives,
   which payload bits ever change, which move in nearly every window.
4. **Flag deviations** per message per second: stopped, much slower or faster, bits never seen in healthy
   operation, payload frozen, a bit that always moves stuck, message never seen before.
5. **Rank**: Errai Replay's Ochiai score over seconds instead of tests: a deviation that appears in the
   failing seconds and not in healthy seconds ranks first. Healthy seconds come from the healthy log **and from
   the failing drive itself, up to 30 s before the failure** (self-reference): a difference that was already there
   before the failure belongs to this drive, not to the failure. Output: suspects, evidence, the next test.
6. **Say it in words** (the language layer): every sentence comes from a numbered fact; a brief is accepted
   only if every number and message id in it appears in those facts. A local model can be plugged in
   to improve the wording, and it passes through the same check. [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

## What it does not do

It names where to look and what to test. It does not name a root cause with certainty, does not
change code, and does not see faults that leave no trace in the logs it is given.
Limits and roadmap: [docs/LIMITS.md](docs/LIMITS.md). Datasets, and which ones were actually tested:
[docs/DATASETS.md](docs/DATASETS.md). Running on a company cluster: [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md).
How the numbers were produced: [docs/METHODOLOGY.md](docs/METHODOLOGY.md).

## Licence

Apache-2.0. Data sources and their terms: [NOTICE](NOTICE).

## Where it is weak

**A healthy log from different conditions.** Every message that differs between the two recordings looks abnormal.
Self-reference discounts differences already present before the failure, using the failing log itself
(30 s guard when there is at least 40 s of log before the failure, otherwise the seconds that exist, minimum 3).
On ORNL ROAD, with a road drive as the baseline for dyno attacks, this took direct injections from 0 to 10 of 13 first.
It cannot help when the log starts at the failure; the brief then says so.

**Masquerade attacks and stuck bits.** When a message is replaced with values inside its healthy range and its
timing does not change, message-level features barely move (1 to 5 of 13 ROAD masquerade attacks first). Signal-level
ranking (`errai_signals/signals.py`, needs a DBC) catches broken relations between decoded signals: 2 of 3 held-out
correlated-signal attacks first, but only 1 of 6 reverse-light attacks, where the attack is short and other signals
that stop moving on a parked car outrank it. Stuck bits are the weakest injected fault (53 to 63% first).

**The 142-capture set of 7 Dec** (first published here as ORNL ROAD, which it is not) scored at chance with one healthy
drive before self-reference; it has not been rerun. Details: `docs/RESULTS.md`.

**Several buses in one log.** The features treat each arbitration id as one message. If the same id appears on two buses, or as both an 11-bit and a 29-bit id, the streams are merged, and a fault on one of them is diluted by the other. Ingest counts these ids (`ids_on_several_streams` in the quality report, and a data-quality line in the brief) so the merge is visible. Keying every feature by bus and id is not done yet. The 142 captures above have no bus column, so their figures are not affected.
