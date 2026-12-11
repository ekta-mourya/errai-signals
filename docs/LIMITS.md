# Limits and roadmap

## Known limits, measured or by design

- **Needs a healthy log of the same vehicle or test.** Without one there is no baseline and no ranking.
- **Self-reference works best with at least 40 s of log before the failure** (30 s guard plus 10 windows). With 3 to 39 s, those seconds are used without the guard and the brief says so; a failure that began before them is then discounted. With under 3 s, differences between the two drives may be ranked too high, and the brief says that too.
- **The healthy log must match the test conditions.** On ORNL ROAD, one healthy road drive as the baseline for attacks recorded on a dyno ranked the injected message first in none of 26 captures before self-reference could run (11 of 26 after it, from code 1f02621). Use a healthy run from the same rig and test script.
- **Masquerade attacks** (a message replaced, its timing unchanged, its values within the healthy range) are weak at message level. Signal-level ranking (`errai_signals/signals.py`, needs a DBC) looks at decoded values instead; see RESULTS.md for ROAD. It finds an impostor through the signals it normally tracks: a signal with a single related partner ties with that partner, and a signal with no learned relation or state constraint can only be caught by leaving its healthy range.
- **A failure that starts more than 30 s before it is noticed** is partly treated as normal for this drive. On the different-vehicle test, noticing 60 s late gives 68% first place instead of 87%.
- **Bursty or scripted logs.** On a 309 s Nissan Leaf log the method found 0% of dropped messages: its messages
  arrive in bursts, so a half-capture baseline cannot say when silence is abnormal. Longer healthy captures of the same activity are needed.
- **Faults invisible on the bus.** A payload that never changes cannot be seen to freeze. The benchmark injects only visible faults.
- **Stuck bits** are the weakest case (88% first place on held-out vehicles against 97% overall).
- **CAN FD: payloads are kept in full; analysis is per 8-byte lane.** Bytes 8 to 63 of an FD frame are checked for frozen, stuck and never-seen bits in 8-byte lanes and reported under the message id with the byte range ("payload bytes 8-15"). Timing checks use the message as a whole. Tested on synthetic FD traffic and real FD files from python-can; no long real FD drive log has been benchmarked yet.
- **Error frames are counted, not ranked.** Bursts (5 or more in a second) go to the quality file, and a burst from 60 s before to 10 s after the failure is stated in the brief as something to rule out. Error frames are never a suspect and never change the ranking.
- **ASC time stamps need the recording PC's time zone.** An ASC date line states none, so it is read as UTC unless `--asc-tz` names the zone (e.g. `Asia/Kolkata`); the choice is written in the quality file. Without it, an ASC log is off by the zone offset against DLT logs and other captures. It no longer depends on the zone of the machine running the analysis.
- **DLT v1 only.** Verbose strings, integers, booleans and raw bytes are read; floats, arrays and structs end a message with "...". Non-verbose messages keep their message id; no FIBEX lookup yet.
- **MDF4 bus-logging files (raw CAN frames) go through the full analysis. MDF4 files of decoded signals are read and summarised (rate, gaps, flat-lines); no root-cause ranking over them yet.** One MDF4 file is held in memory while its channel groups are merged in time order; loggers write files of tens of MB, which is what this was tested on. LIN, FlexRay and Ethernet groups are counted and not read.
- **Clock alignment between CAN and DLT is manual** (`--dlt-offset`). Estimating it from shared events is not built.
- **Single large file ingest is one process, 15 to 37 MB/s depending on format.** Many files run in parallel, one per core. Splitting one huge file across cores is not built. Vector and PEAK files are read row by row through python-can: 131 k (ASC) to 232 k (BLF) frames/s, so a 1 GB ASC takes about 2 minutes and a 1 GB BLF about 7.
- **J1939: DBC messages are matched by PGN** when the DBC declares J1939 (same source address first, then a 0xFE placeholder, then the only candidate), in the architecture notes, the brief and signal-level decoding alike. Proprietary 29-bit buses are matched by exact id only.
- **Prediction is not built.** What exists is deviation detection against a healthy baseline, which is an early-warning signal. Failure prediction needs labelled failure histories (field returns, endurance runs), which public data does not contain.
- **Not yet run on:** CANdid, DTU, ORNL, ECUPrint files; a large BLF/ASC/TRC written by Vector or PEAK tools (only small real files and large python-can-written files so far); a real MDF4 test-bench signal file; DLT v2.
  See [DATASETS.md](DATASETS.md).
- **The Dockerfile has not been built yet** (Docker Hub was not reachable from the build environment). The image build now runs the test suite and fails if any test fails. The offline install without Docker *is* tested: see DEPLOYMENT.md.

- **Signal-level `sig_frozen` is noisy on a parked or idling vehicle**: signals that move while driving stop legitimately and outrank a real impostor. **Attacks shorter than the 15 s failure window** are diluted. Both showed on the ROAD reverse-light test.

- **Signal-level ranking reads the whole healthy log into memory** (the failing log only around the failure) and decodes each distinct payload once with cantools. Not yet measured on a multi-GB log.

## Next, in order

1. Run on the customer's three most common log types and five past failures with known root causes. This decides everything below.
2. ORNL Intermittent Fault dataset: the closest public test to real component faults.
3. Signal-level ranking over MDF4 and decoded DBC signals (not only message-level).
4. ARXML and SysML input for the architecture notes.
5. Clock estimation across sources; CAN FD; DLT v2; chunk-parallel ingest of one large file.
6. Failure prediction: per-platform baselines, drift detectors, then survival models once labelled failures exist. Time-ordered splits and lead time against false alarms per 1,000 operating hours as the metrics.
