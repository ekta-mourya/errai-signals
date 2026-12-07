"""Generate two CAN logs from a real DBC: one healthy, one with a fault in one message.

This is synthetic traffic. It is NOT a measurement; it exists so the
architecture-aware brief can be shown with real ECU names and signal lists.
The DBC is opendbc's ford_lincoln_base_pt.dbc (MIT).

    python examples/make_demo_traffic.py path/to/ford_lincoln_base_pt.dbc out_dir
"""

import sys
from pathlib import Path

import cantools
import numpy as np

SECONDS = 600
FAULT_AT = 400.0
FAULT_MESSAGE = "ABS_Data"  # replaced below if not in the file


def pick_messages(database, count=14):
    chosen, senders = [], set()
    for message in sorted(database.messages, key=lambda m: m.cycle_time or 10**9):
        if message.cycle_time and message.cycle_time <= 100 and message.senders and len(message.signals) >= 3:
            if message.senders[0] not in senders or len(chosen) >= len(senders) + 4:
                chosen.append(message)
                senders.add(message.senders[0])
        if len(chosen) == count:
            break
    return chosen


def signal_values(message, t, rng, phase):
    values = {}
    for index, signal in enumerate(message.signals):
        low = signal.minimum if signal.minimum is not None else 0
        high = signal.maximum if signal.maximum is not None else low + 1
        wave = 0.5 + 0.45 * np.sin(t / (3 + index) + phase[index])
        values[signal.name] = float(low + (high - low) * wave)
    return values


def write_log(database, messages, path, seed, fault_message=None):
    rng = np.random.default_rng(seed)
    start = 1_700_000_000.0
    lines = []
    for message in messages:
        period = message.cycle_time / 1000.0
        phase = rng.uniform(0, 6.28, len(message.signals))
        for tick in np.arange(0, SECONDS, period):
            if fault_message == message.name and tick >= FAULT_AT:
                continue  # the sender goes quiet
            data = message.encode(signal_values(message, tick, rng, phase), strict=False)
            stamp = start + tick + rng.normal(0, 0.0004)
            lines.append((stamp, f"({stamp:.6f}) can0 {message.frame_id:03X}#{data.hex().upper()}"))
    lines.sort()
    Path(path).write_text("\n".join(text for _, text in lines) + "\n")
    return start


def main(dbc_path, out_dir):
    database = cantools.database.load_file(dbc_path, strict=False)
    messages = pick_messages(database)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    start = write_log(database, messages, out / "demo_healthy.log", seed=1)
    # the fault: the message from the sender with the most readers goes quiet
    victim = max(messages, key=lambda m: len({r for s in m.signals for r in (s.receivers or [])}))
    write_log(database, messages, out / "demo_failing.log", seed=2, fault_message=victim.name)
    print(f"healthy: {out/'demo_healthy.log'}\nfailing: {out/'demo_failing.log'}")
    print(f"fault: {victim.name} (0x{victim.frame_id:X}, sender {victim.senders[0]}) silent from t={FAULT_AT:.0f}s")
    print(f"failure noticed (t0) = {start + FAULT_AT + 2.0:.1f}")


if __name__ == "__main__":
    main(*sys.argv[1:3])
