"""AUTOSAR DLT (Diagnostic Log and Trace) files: `.dlt` with storage headers.

DLT is the log stream most ECU-level software and middleware writes. This
reader streams a file message by message, reads the verbose-mode arguments it
understands (strings, integers, booleans, raw bytes) and keeps non-verbose
messages with their message id. It resynchronises on the next "DLT\\x01"
marker after a damaged record and counts what it had to skip.

Not covered yet: DLT v2 files, floating-point and array/struct arguments (the
message keeps the arguments read so far and ends with "..."), and non-verbose
message-id lookup through a FIBEX file.
"""

from __future__ import annotations

import struct
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

import pyarrow as pa
import pyarrow.parquet as pq

MAGIC = b"DLT\x01"
LEVELS = {1: "fatal", 2: "error", 3: "warn", 4: "info", 5: "debug", 6: "verbose"}
MESSAGE_TYPES = {0: "log", 1: "app_trace", 2: "network_trace", 3: "control"}

DLT_SCHEMA = pa.schema(
    [
        ("ts", pa.float64()),  # storage time (when the logger wrote it), seconds since epoch
        ("device_ts", pa.float64()),  # ECU time since start-up, seconds (0.1 ms ticks); -1 if absent
        ("ecu", pa.string()),
        ("apid", pa.string()),
        ("ctid", pa.string()),
        ("message_type", pa.string()),
        ("level", pa.int8()),  # 1 fatal .. 6 verbose; 0 if not a log message
        ("verbose", pa.bool_()),
        ("text", pa.string()),
    ]
)


@dataclass
class DltStats:
    messages: int = 0
    skipped_bytes: int = 0
    damaged_records: int = 0
    unsupported_arguments: int = 0


@dataclass
class DltMessage:
    ts: float
    device_ts: float
    ecu: str
    apid: str
    ctid: str
    message_type: str
    level: int
    verbose: bool
    text: str


def _name(raw: bytes) -> str:
    return raw.rstrip(b"\x00").decode("ascii", errors="replace")


def _read_arguments(payload: bytes, big_endian: bool, count: int, stats: DltStats) -> str:
    order = ">" if big_endian else "<"
    position, parts = 0, []
    for _ in range(count):
        if position + 4 > len(payload):
            break
        (type_info,) = struct.unpack_from(f"{order}I", payload, position)
        position += 4
        width = {1: 1, 2: 2, 3: 4, 4: 8}.get(type_info & 0x0F)
        has_name = bool(type_info & 0x800)
        try:
            if type_info & 0x200:  # string
                (length,) = struct.unpack_from(f"{order}H", payload, position)
                position += 2
                if has_name:
                    (name_length,) = struct.unpack_from(f"{order}H", payload, position)
                    position += 2 + name_length
                parts.append(payload[position : position + length].rstrip(b"\x00").decode("utf-8", errors="replace"))
                position += length
            elif type_info & 0x40 and width:  # unsigned integer
                if has_name:
                    (name_length, unit_length) = struct.unpack_from(f"{order}HH", payload, position)
                    position += 4 + name_length + unit_length
                parts.append(str(int.from_bytes(payload[position : position + width], "big" if big_endian else "little")))
                position += width
            elif type_info & 0x20 and width:  # signed integer
                if has_name:
                    (name_length, unit_length) = struct.unpack_from(f"{order}HH", payload, position)
                    position += 4 + name_length + unit_length
                parts.append(str(int.from_bytes(payload[position : position + width], "big" if big_endian else "little", signed=True)))
                position += width
            elif type_info & 0x10:  # bool
                if has_name:
                    (name_length,) = struct.unpack_from(f"{order}H", payload, position)
                    position += 2 + name_length
                parts.append("true" if payload[position] else "false")
                position += 1
            elif type_info & 0x400:  # raw bytes
                (length,) = struct.unpack_from(f"{order}H", payload, position)
                position += 2
                if has_name:
                    (name_length,) = struct.unpack_from(f"{order}H", payload, position)
                    position += 2 + name_length
                parts.append(payload[position : position + length].hex())
                position += length
            else:
                stats.unsupported_arguments += 1
                parts.append("...")
                break
        except (struct.error, IndexError):
            stats.unsupported_arguments += 1
            parts.append("...")
            break
    return " ".join(parts)


def iter_dlt(path: Path | str, stats: DltStats | None = None) -> Iterator[DltMessage]:
    stats = stats if stats is not None else DltStats()
    data = Path(path).read_bytes() if Path(path).stat().st_size < 256 * 1024 * 1024 else None
    if data is None:  # large files: map instead of loading
        import mmap

        with open(path, "rb") as handle, mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
            yield from _walk(mapped, stats)
        return
    yield from _walk(data, stats)


def _walk(buffer, stats: DltStats) -> Iterator[DltMessage]:
    position, size = 0, len(buffer)
    while position + 16 <= size:
        if bytes(buffer[position : position + 4]) != MAGIC:
            next_marker = buffer.find(MAGIC, position + 1)
            end = size if next_marker < 0 else next_marker
            stats.skipped_bytes += end - position
            stats.damaged_records += 1
            position = end
            continue
        seconds, microseconds = struct.unpack_from("<Ii", buffer, position + 4)
        storage_ecu = _name(bytes(buffer[position + 12 : position + 16]))
        header = position + 16
        htyp, _counter, length = struct.unpack_from(">BBH", buffer, header)
        record_end = header + length
        if length < 4 or record_end > size:
            stats.damaged_records += 1
            stats.skipped_bytes += 4
            position += 4
            continue
        has_extended, big_endian = bool(htyp & 0x01), bool(htyp & 0x02)
        cursor = header + 4
        ecu = storage_ecu
        if htyp & 0x04:  # ECU id
            ecu = _name(bytes(buffer[cursor : cursor + 4]))
            cursor += 4
        if htyp & 0x08:  # session id
            cursor += 4
        device_ts = -1.0
        if htyp & 0x10:  # timestamp, 0.1 ms ticks
            (ticks,) = struct.unpack_from(">I", buffer, cursor)
            device_ts = ticks / 10_000.0
            cursor += 4
        apid = ctid = ""
        message_type, level, verbose, argument_count = "log", 0, False, 0
        if has_extended:
            msin, argument_count = struct.unpack_from(">BB", buffer, cursor)
            apid = _name(bytes(buffer[cursor + 2 : cursor + 6]))
            ctid = _name(bytes(buffer[cursor + 6 : cursor + 10]))
            cursor += 10
            verbose = bool(msin & 0x01)
            message_type = MESSAGE_TYPES.get((msin >> 1) & 0x07, "other")
            level = (msin >> 4) & 0x0F if message_type == "log" else 0
        payload = bytes(buffer[cursor:record_end])
        if verbose:
            text = _read_arguments(payload, big_endian, argument_count, stats)
        elif len(payload) >= 4:
            (message_id,) = struct.unpack_from(">I" if big_endian else "<I", payload)
            text = f"message id {message_id}, {len(payload) - 4} data bytes"
        else:
            text = ""
        stats.messages += 1
        yield DltMessage(seconds + microseconds / 1e6, device_ts, ecu, apid, ctid, message_type, level, verbose, text)
        position = record_end



def ingest_dlt(source: Path | str, out_dir: Path | str, batch: int = 100_000) -> dict:
    """Stream a DLT file to Parquet (`<name>.dlt.parquet`). Returns a small report."""
    source, out_dir = Path(source), Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = out_dir / f"{source.stem}.dlt.parquet"
    started = time.perf_counter()
    stats = DltStats()
    rows: list[DltMessage] = []

    def flush(writer) -> None:
        if rows:
            columns = {f.name: [getattr(m, f.name) for m in rows] for f in DLT_SCHEMA}
            writer.write_table(pa.Table.from_pydict(columns, schema=DLT_SCHEMA))
            rows.clear()

    with pq.ParquetWriter(target, DLT_SCHEMA, compression="zstd") as writer:
        for message in iter_dlt(source, stats):
            rows.append(message)
            if len(rows) >= batch:
                flush(writer)
        flush(writer)
    return {
        "source": str(source),
        "output": str(target),
        "messages": stats.messages,
        "skipped_bytes": stats.skipped_bytes,
        "damaged_records": stats.damaged_records,
        "unsupported_arguments": stats.unsupported_arguments,
        "seconds": round(time.perf_counter() - started, 3),
    }


@dataclass
class DltContext:
    """Warnings and errors logged around the failure, grouped by application and context."""

    window: tuple[float, float]
    groups: list[dict] = field(default_factory=list)  # app, context, errors, warnings, first_time, first_text


def dlt_context(parquet: Path | str, t0: float, before: float = 10.0, after: float = 10.0, offset: float = 0.0) -> DltContext:
    """What ECU software reported near the failure. `offset` is added to DLT times to
    bring them onto the CAN log's clock (clock alignment is not estimated yet)."""
    lo, hi = t0 - before, t0 + after
    table = pq.read_table(parquet).to_pandas()
    table["aligned"] = table["ts"] + offset
    near = table[(table["aligned"] >= lo) & (table["aligned"] <= hi) & (table["level"].between(1, 3))]
    context = DltContext((lo, hi))
    for (apid, ctid), group in near.groupby(["apid", "ctid"]):
        group = group.sort_values("aligned")
        context.groups.append(
            {
                "app": apid,
                "context": ctid,
                "errors": int((group["level"] <= 2).sum()),
                "warnings": int((group["level"] == 3).sum()),
                "first_time": float(group["aligned"].iloc[0]),
                "first_text": str(group["text"].iloc[0])[:120],
            }
        )
    context.groups.sort(key=lambda g: (-g["errors"], g["first_time"]))
    return context
