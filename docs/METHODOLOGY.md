# Methodology

## 1. Data and what was held out

| Use | Data |
|---|---|
| Tuning | AutoCAN **Vehicle_I** (Maruti Suzuki), normal capture. The window size, flag thresholds and the stuck-bit rule were adjusted while looking only at this vehicle |
| Held out | AutoCAN vehicles A, B, C, D, E, G, H, J (F is too sparse to test): never looked at while tuning, scored once after the method was fixed |
| Attack test | All AutoCAN attack files (42), each against its own vehicle's normal capture |
| Not used for accuracy | Nissan Leaf logs (one capture was long enough; reported as a failure case), the repeated 3.8 GB log (speed and memory only) |

## 2. Test A: injected faults

For every AutoCAN normal capture with at least three messages sending 5 or more frames per second and at least 60 s of held-out data (Vehicle_F has too few and is skipped), and every Leaf log longer than four minutes (one):

1. The first half is the healthy baseline. The second half is held out.
2. A fault is applied to one message from a random time in the second half: it **stops**, its rate **halves**,
   its payload **freezes** at the last value, or **one bit sticks**.
3. Failure is assumed noticed **2 s** after the fault starts. The ranker sees the failing run, the baseline
   and the held-out healthy half. It does not see which message was touched.
4. Failing windows are 5 s before to 10 s after the noticed time. Every held-out healthy window is a passing window.
5. Score: rank of the touched message. 50 trials per fault per capture.

**A fault is only injected where a log can show it.** A message whose payload never moves in healthy operation
cannot be seen to freeze; a bit that moves in under 80% of windows cannot be seen to stick. This is a property
of the data, not a tuning choice, and it removes cases no method could score. The count of qualifying messages
is reported per capture. A real fault of that kind needs evidence other than the bus log.

## 3. Test B: labelled attacks

AutoCAN files carry a label per frame (`R` normal, `T` injected). The label sets **only** the moment the
failure is noticed (first `T` frame + 2 s). The truth is the set of ids that carry `T` frames. A hit means
the first suspect is in that set. Attacks are a proxy for failures: real anomalies with known culprits, not ECU defects.

## 4. Metrics and baselines

| Metric | Meaning |
|---|---|
| top k | share of trials where the right message is in the first k suspects |
| random | exact probability that k messages chosen at random from those active in the run include a right one |
| healthy false-flag rate | share of (message, deviation type, second) cells flagged on the held-out healthy half, which has no fault |

Ties are ranked by the earlier first deviation. A right message that is not in the first ten counts as a miss.

## 5. The ranking

Per message and one-second window the method keeps five numbers: frame count, smallest and largest payload,
bits that differ from the previous frame, and frames that set or clear a payload bit never set or cleared in the baseline.
Deviation rules compare these with the baseline of the same vehicle (see `errai_signals/windows.py`, `flag_windows`).
A (message, deviation type) pair is scored with Errai Replay's formula:

    score = failing_windows_with_flag / sqrt(total_failing_windows * (failing_with_flag + healthy_with_flag))

A message's score is the best of its deviation types. Confidence is half the top score plus half its margin over the second.

## 6. What could mislead

- **Baseline and failure from one capture** (Test A). The held-out half is the same drive as the baseline; real use compares a failing drive with a healthy drive on another day. Test B does that, with attacks.
- **Simple faults.** Real intermittent faults are subtler. The ORNL Intermittent Fault dataset is the next test.
- **Parameters** (window 1 s, +2 s notice delay, 5 s and 10 s margins) were set once and are not tuned per vehicle.
- **Attack files with many attack ids** (fuzzy, replay) are easy by chance; the random column shows how easy.
- **The scored half-capture baseline fails on bursty, event-driven logs** (see the Leaf result in RESULTS.md).
