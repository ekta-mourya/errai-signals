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
