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
- **Frame logs: classic CAN only.** CAN FD frames are counted and skipped, not truncated.
- **DLT v1 only.** Verbose strings, integers, booleans and raw bytes are read; floats, arrays and structs end a message with "...". Non-verbose messages keep their message id; no FIBEX lookup yet.
- **MDF4: signals are read and summarised (rate, gaps, flat-lines); no root-cause ranking over them yet.**
- **Clock alignment between CAN and DLT is manual** (`--dlt-offset`). Estimating it from shared events is not built.
- **Single large file ingest is one process, 15 to 37 MB/s depending on format.** Many files run in parallel, one per core. Splitting one huge file across cores is not built.
- **Prediction is not built.** What exists is deviation detection against a healthy baseline, which is an early-warning signal. Failure prediction needs labelled failure histories (field returns, endurance runs), which public data does not contain.
- **Not yet run on:** CANdid, DTU, ORNL, ECUPrint files; real BLF/ASC/TRC files; a real MDF4 bench file; DLT v2.
  See [DATASETS.md](DATASETS.md).
- **The Dockerfile has not been run on a cluster.** It builds from `requirements.txt` and starts the CLI; nothing more is claimed.

- **Signal-level `sig_frozen` is noisy on a parked or idling vehicle**: signals that move while driving stop legitimately and outrank a real impostor. **Attacks shorter than the 15 s failure window** are diluted. Both showed on the ROAD reverse-light test.

- **Signal-level ranking reads the whole healthy log into memory** (the failing log only around the failure) and decodes each distinct payload once with cantools. Not yet measured on a multi-GB log.

## Next, in order

1. Run on the customer's three most common log types and five past failures with known root causes. This decides everything below.
2. ORNL Intermittent Fault dataset: the closest public test to real component faults.
3. Signal-level ranking over MDF4 and decoded DBC signals (not only message-level).
4. ARXML and SysML input for the architecture notes.
5. Clock estimation across sources; CAN FD; DLT v2; chunk-parallel ingest of one large file.
6. Failure prediction: per-platform baselines, drift detectors, then survival models once labelled failures exist. Time-ordered splits and lead time against false alarms per 1,000 operating hours as the metrics.
