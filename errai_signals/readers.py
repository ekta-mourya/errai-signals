"""Streaming readers. Each yields numpy column chunks, never a whole file.

Formats read natively (fast, vectorised with pandas' C parser):

* ``crtd``     OVMS CRTD text logs      (danjulio/can_logs)
* ``autocan``  AutoCAN CSV              (Rrai997/AutoCAN, has R/T labels)
* ``candump``  can-utils ``candump -L`` and python-can ``.log``
               (CANdid, the DTU datasets, SocketCAN captures)

Formats read through python-can, row by row (slower, same output):

* ``asc``, ``blf``, ``trc`` (Vector, PEAK)

Formats not read here: MDF4 measurement files and AUTOSAR DLT logs. They are
not frame logs; see docs/ROADMAP.md.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

import numpy as np
import pandas as pd

from .frames import LABEL_ATTACK, LABEL_NORMAL, LABEL_UNKNOWN

CHUNK_ROWS = 500_000
_HEX_BYTE = {f"{value:02X}": value for value in range(256)}
_HEX_BYTE.update({f"{value:x}": value for value in range(256)})
_HEX_BYTE.update({f"{value:X}": value for value in range(256)})
_HEX_BYTE.update({f"{value:02x}": value for value in range(256)})


@dataclass
class ReadStats:
    """What a reader saw and could not use. Filled in while chunks stream."""

    format: str
    rows_read: int = 0
    rows_kept: int = 0
    rows_skipped: dict[str, int] = field(default_factory=dict)

    def skip(self, reason: str, count: int) -> None:
        if count:
            self.rows_skipped[reason] = self.rows_skipped.get(reason, 0) + int(count)


def detect_format(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".crtd":
        return "crtd"
    if suffix in (".asc", ".blf", ".trc"):
        return suffix[1:]
    if suffix == ".csv":
        with open(path, "r", errors="replace") as handle:
            header = handle.readline()
        if "Time" in header and "D0" in header and "Class" in header:
            return "autocan"
        if header.strip().lower().replace(" ", "") == "timestamp,arbitration_id,data_field,attack":
            return "road"
        raise ValueError(f"{path.name}: CSV layout not recognised (header: {header.strip()[:80]})")
    if suffix in (".log", ".txt", ".candump"):
        with open(path, "r", errors="replace") as handle:
            first = handle.readline().strip()
        if first.startswith("(") and "#" in first:
            return "candump"
    raise ValueError(f"{path.name}: format not recognised")


def _hex_bytes_to_u64(byte_columns: list[pd.Series]) -> tuple[np.ndarray, np.ndarray]:
    """D0..D7 hex strings (NaN where missing) -> packed payload and length."""
    rows = len(byte_columns[0])
    payload = np.zeros(rows, dtype=np.uint64)
    length = np.zeros(rows, dtype=np.uint8)
    for index, column in enumerate(byte_columns):
        present = column.notna().to_numpy()
        values = column.map(_HEX_BYTE).fillna(0).to_numpy(dtype=np.uint64)
        payload |= values << np.uint64(8 * (7 - index))
        length += present.astype(np.uint8)
    return payload, length


def _hex_ids(column: pd.Series) -> tuple[np.ndarray, np.ndarray]:
    """Hex id strings -> (ids, ok). `ok` is False where the text is not hex.

    Spreadsheet exports damage some ids: hex ``1E3`` is stored as the number
    ``1.00E+03``. The original cannot be recovered reliably, so those rows are
    counted and skipped, never guessed.
    """
    table: dict[str, int] = {}
    for value in column.dropna().unique():
        try:
            table[value] = int(value, 16)
        except ValueError:
            continue
    ids = column.map(table)
    ok = ids.notna().to_numpy()
    return ids.fillna(0).to_numpy(dtype=np.uint32), ok


def read_autocan(path: Path, stats: ReadStats, chunk_rows: int = CHUNK_ROWS) -> Iterator[dict]:
    """AutoCAN CSV. Columns are found by name: some files have a leading index
    column, one has a ``Can`` (bus) column, most have neither."""
    for chunk in pd.read_csv(path, dtype=str, chunksize=chunk_rows):
        stats.rows_read += len(chunk)
        stamp = chunk["Time"].str.slice(2, -1)  # "Z(1708684484.650279)"
        ts = pd.to_numeric(stamp, errors="coerce").to_numpy(dtype=np.float64)
        arb_id, id_ok = _hex_ids(chunk["ID"])
        valid = ~np.isnan(ts) & id_ok
        stats.skip("id damaged by spreadsheet export or unparseable timestamp", (~valid).sum())
        chunk, arb_id = chunk[valid], arb_id[valid]
        payload, length = _hex_bytes_to_u64([chunk[f"D{i}"] for i in range(8)])
        label = chunk["Class"].map({"R": LABEL_NORMAL, "T": LABEL_ATTACK}).fillna(LABEL_UNKNOWN)
        bus = (
            pd.to_numeric(chunk["Can"], errors="coerce").fillna(0).to_numpy(dtype=np.uint8)
            if "Can" in chunk.columns
            else np.zeros(len(chunk), dtype=np.uint8)
        )
        stats.rows_kept += len(chunk)
        yield {
            "ts": ts[valid],
            "bus": bus,
            "arb_id": arb_id,
            "is_ext": arb_id > 0x7FF,
            "dlc": length,
            "data": payload,
            "label": label.to_numpy(dtype=np.int8),
        }


def read_road(path: Path, stats: ReadStats, chunk_rows: int = CHUNK_ROWS) -> Iterator[dict]:
    """ORNL ROAD CSV: ``timestamp,arbitration_id,data_field,attack``. Payload is a hex string of 0 to 8 bytes."""
    for chunk in pd.read_csv(path, dtype=str, chunksize=chunk_rows):
        stats.rows_read += len(chunk)
        ts = pd.to_numeric(chunk["timestamp"], errors="coerce").to_numpy(dtype=np.float64)
        arb_id, id_ok = _hex_ids(chunk["arbitration_id"])
        data = chunk["data_field"].fillna("").str.strip()
        data_ok = (data.str.fullmatch(r"[0-9A-Fa-f]{0,16}") & (data.str.len() % 2 == 0)).to_numpy()
        valid = ~np.isnan(ts) & id_ok & data_ok
        stats.skip("unparseable timestamp, id or payload", (~valid).sum())
        data, arb_id, ts = data[valid], arb_id[valid], ts[valid]
        length = (data.str.len() // 2).to_numpy(dtype=np.uint8)
        packed = np.frombuffer(bytes.fromhex("".join(data.str.ljust(16, "0"))), dtype=">u8").astype(np.uint64)
        label = pd.to_numeric(chunk["attack"][valid], errors="coerce").map({0: LABEL_NORMAL, 1: LABEL_ATTACK}).fillna(LABEL_UNKNOWN)
        stats.rows_kept += len(ts)
        yield {
            "ts": ts, "bus": np.zeros(len(ts), dtype=np.uint8), "arb_id": arb_id, "is_ext": arb_id > 0x7FF,
            "dlc": length, "data": packed, "label": label.to_numpy(dtype=np.int8),
        }


def read_crtd(path: Path, stats: ReadStats, chunk_rows: int = CHUNK_ROWS) -> Iterator[dict]:
    """OVMS CRTD: ``<ts> <bus><R|T><11|29> <id> <byte> <byte> ...``.

    Lines that are not frames (``CEV`` events, comments) are skipped and counted.
    """
    names = ["ts", "kind", "id"] + [f"D{i}" for i in range(8)]
    chunks = pd.read_csv(
        path,
        sep=r"\s+",
        header=None,
        names=names,
        usecols=range(len(names)),
        dtype=str,
        chunksize=chunk_rows,
        on_bad_lines="skip",
        engine="c",
    )
    for chunk in chunks:
        stats.rows_read += len(chunk)
        kind = chunk["kind"].fillna("")
        is_frame = kind.str.match(r"^\d+[RT](11|29)$").to_numpy()
        stats.skip("not a data frame line (events, comments)", (~is_frame).sum())
        chunk = chunk[is_frame]
        kind = kind[is_frame]
        arb_id, id_ok = _hex_ids(chunk["id"])
        stats.skip("unparseable id", (~id_ok).sum())
        chunk, kind, arb_id = chunk[id_ok], kind[id_ok], arb_id[id_ok]
        ts = pd.to_numeric(chunk["ts"], errors="coerce").to_numpy(dtype=np.float64)
        payload, length = _hex_bytes_to_u64([chunk[f"D{i}"] for i in range(8)])
        stats.rows_kept += len(chunk)
        yield {
            "ts": ts,
            "bus": kind.str.extract(r"^(\d+)")[0].astype(np.uint8).to_numpy(),
            "arb_id": arb_id,
            "is_ext": kind.str.endswith("29").to_numpy(),
            "dlc": length,
            "data": payload,
        }


def read_candump(path: Path, stats: ReadStats, chunk_rows: int = CHUNK_ROWS) -> Iterator[dict]:
    """``(1436509052.249713) can0 044#2A366C2BBA``; CAN FD (``##``) is skipped and counted."""
    chunks = pd.read_csv(
        path,
        sep=r"\s+",
        header=None,
        names=["ts", "channel", "frame"],
        usecols=range(3),
        dtype=str,
        chunksize=chunk_rows,
        on_bad_lines="skip",
        engine="c",
    )
    for chunk in chunks:
        stats.rows_read += len(chunk)
        chunk = chunk.dropna()
        frame = chunk["frame"]
        is_fd = frame.str.contains("##", regex=False).to_numpy()
        is_remote = frame.str.contains("#R", regex=False).to_numpy()
        stats.skip("CAN FD frame (not supported yet)", is_fd.sum())
        stats.skip("remote frame", is_remote.sum())
        keep = ~is_fd & ~is_remote
        chunk, frame = chunk[keep], frame[keep]
        parts = frame.str.split("#", n=1, expand=True)
        id_text, data_text = parts[0], parts[1].fillna("")
        arb_id, id_ok = _hex_ids(id_text)
        stats.skip("unparseable id", (~id_ok).sum())
        chunk, id_text, data_text, arb_id = chunk[id_ok], id_text[id_ok], data_text[id_ok], arb_id[id_ok]
        padded = data_text.str.slice(0, 16).str.pad(16, side="right", fillchar="0")
        payload = np.frombuffer(bytes.fromhex("".join(padded)), dtype=">u8").astype(np.uint64)
        stats.rows_kept += len(chunk)
        yield {
            "ts": pd.to_numeric(chunk["ts"].str.strip("()"), errors="coerce").to_numpy(dtype=np.float64),
            "bus": chunk["channel"].str.extract(r"(\d+)$")[0].fillna("0").astype(np.uint8).to_numpy(),
            "arb_id": arb_id,
            "is_ext": (id_text.str.len() > 3).to_numpy(),
            "dlc": (data_text.str.len() // 2).clip(upper=8).to_numpy(dtype=np.uint8),
            "data": payload,
        }


def read_with_python_can(path: Path, stats: ReadStats, chunk_rows: int = 200_000) -> Iterator[dict]:
    """ASC / BLF / TRC through python-can's own readers."""
    import can  # imported here so the fast paths do not need it

    columns: dict[str, list] = {key: [] for key in ("ts", "bus", "arb_id", "is_ext", "dlc", "data")}
    with can.LogReader(str(path)) as reader:
        for message in reader:
            stats.rows_read += 1
            if message.is_error_frame or message.is_remote_frame:
                stats.skip("error or remote frame", 1)
                continue
            if message.is_fd or len(message.data) > 8:
                stats.skip("CAN FD frame (not supported yet)", 1)
                continue
            columns["ts"].append(message.timestamp)
            columns["bus"].append((message.channel or 0) if isinstance(message.channel, int) else 0)
            columns["arb_id"].append(message.arbitration_id)
            columns["is_ext"].append(message.is_extended_id)
            columns["dlc"].append(len(message.data))
            columns["data"].append(int.from_bytes(bytes(message.data).ljust(8, b"\x00"), "big"))
            stats.rows_kept += 1
            if len(columns["ts"]) >= chunk_rows:
                yield _python_can_chunk(columns)
                columns = {key: [] for key in columns}
    if columns["ts"]:
        yield _python_can_chunk(columns)


def _python_can_chunk(columns: dict[str, list]) -> dict:
    return {
        "ts": np.array(columns["ts"], dtype=np.float64),
        "bus": np.array(columns["bus"], dtype=np.uint8),
        "arb_id": np.array(columns["arb_id"], dtype=np.uint32),
        "is_ext": np.array(columns["is_ext"], dtype=bool),
        "dlc": np.array(columns["dlc"], dtype=np.uint8),
        "data": np.array(columns["data"], dtype=np.uint64),
    }


def read_frames(path: Path | str, chunk_rows: int = CHUNK_ROWS) -> tuple[Iterator[dict], ReadStats]:
    """Open any supported frame log. Returns (chunk iterator, stats filled in as it streams)."""
    path = Path(path)
    fmt = detect_format(path)
    stats = ReadStats(format=fmt)
    if fmt == "autocan":
        return read_autocan(path, stats, chunk_rows), stats
    if fmt == "road":
        return read_road(path, stats, chunk_rows), stats
    if fmt == "crtd":
        return read_crtd(path, stats, chunk_rows), stats
    if fmt == "candump":
        return read_candump(path, stats, chunk_rows), stats
    return read_with_python_can(path, stats), stats
