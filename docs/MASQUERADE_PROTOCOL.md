# Signal-level ranking on ORNL ROAD masquerade attacks: protocol

Written 10 Dec 2026, 22:50 IST, before any signal-level code was run on these files.

Data: ROAD `signal_extractions/` (decoded signals per message id, `Label` per frame, `anonymized.dbc`).
Healthy logs: files in `signal_extractions/ambient/` whose names start with `ambient_` (the folder also holds
copies of attack captures; those are never used as healthy).

Split, fixed now:
- Development (design and any tuning): `max_speedometer_attack_{1,2,3}_masquerade`,
  `max_engine_coolant_temp_attack_masquerade` (4 captures).
- Held-out test (run once, after the method is frozen): `reverse_light_on_attack_{1,2,3}_masquerade`,
  `reverse_light_off_attack_{1,2,3}_masquerade`, `correlated_signal_attack_{1,2,3}_masquerade` (9 captures).

Truth: the id carrying `Label == 1` frames. Failure noticed 2 s after the first labelled frame; failing windows
5 s before to 10 s after. Same Ochiai scoring and self-reference (short reference) as the message-level ranker.

Baselines, each 60 % learned / 40 % healthy windows, as in `run_road_ornl.py`:
- single: the longest `ambient_*` capture (highway, not dyno; mismatched conditions, as before);
- matched: all `ambient_dyno_*` captures (same rig as the attacks), declared now;
- pooled: all `ambient_*` captures.

Score: rank of the attacked id (miss if not in the first ten). Random: 1 / ids in the capture.
The held-out numbers are published whatever they are.

## Changes made during development (on the 4 development captures only), before the freeze

1. Several healthy recordings are split 60/40 **each**, not 60/40 over the joined timeline, so whole recordings never end
   up only on the checking side (they made normal values look out of range).
2. A deviation **no more frequent during the failure than before it is not ranked** (`rca.rank_flags`). Also applied
   to the message-level ranker; its own benchmarks were rerun (RESULTS.md).
3. A signal counts as breaking its relations only when **more than half** of them break (the first version said
   "at least half", which let a partner with one of two relations broken tie with the impostor).

The method was then frozen (commit `ff689f8`) and the 9 held-out captures were run once. When the series was rebased onto the GitHub history it became commit `9a18000`; the code (`errai_signals/`, `benchmarks/`, `tests/`) is identical, which `git diff ff689f8 9a18000 -- errai_signals benchmarks tests` would show as empty.
