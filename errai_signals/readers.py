"""Streaming readers. Each yields numpy column chunks, never a whole file.

Formats read natively (fast, vectorised with pandas' C parser):

* ``crtd``     OVMS CRTD text logs      (danjulio/can_logs)
* ``autocan``  AutoCAN CSV              (Rrai997/AutoCAN, has R/T labels)
* ``candump``  can-utils ``candump -L`` and python-can ``.log``, CAN FD included
               (CANdid, the DTU datasets, SocketCAN captures)

Formats read through other libraries (same output):

* ``asc``, ``blf``, ``trc``   Vector and PEAK logs, through python-can, row by row
* ``mf4``                     ASAM MDF4 bus-logging files (raw ``CAN_DataFrame``
                              groups, as written by CANedge, Vector and other
                              loggers), through asammdf, one channel group at a time

CAN FD frames are kept in full. Error frames are not data, so they do not enter
the frame table; their time stamps are kept for the quality report, because a
burst of error frames is evidence in itself. Remote frames carry no payload and
are counted and skipped. An MDF4 file that holds decoded signals rather than
frames is not a frame log: see `mdf.ingest_mdf`. AUTOSAR DLT: see `dlt`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterator

import numpy as np
import pandas as pd

from .frames import LABEL_ATTACK, LABEL_NORMAL, LABEL_UNKNOWN

CAN_ERR_FLAG = 0x20000000  # SocketCAN: an id with this bit set is an error frame, not a message
CAN_EFF_MASK = 0x1FFFFFFF
MAX_ERROR_TIMESTAMPS = 1_000_000  # kept for burst detection; more than this is counted only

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
    fd_frames: int = 0
    error_frames: int = 0
    error_ts: list[float] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def skip(self, reason: str, count: int) -> None:
        if count:
            self.rows_skipped[reason] = self.rows_skipped.get(reason, 0) + int(count)

    def error_frames_at(self, ts) -> None:
        ts = np.atleast_1d(np.asarray(ts, dtype=np.float64))
        self.error_frames += len(ts)
        room = MAX_ERROR_TIMESTAMPS - len(self.error_ts)
        if room > 0:
            self.error_ts.extend(ts[:room].tolist())


def channel_number(channel) -> int:
    """Bus number from whatever the logger wrote: 1, "can0", "CAN 2", None -> 0.

    The number is kept as written (BLF and MDF4 count from 1, SocketCAN from 0);
    it only has to tell the buses of one log apart."""
    if channel is None:
        return 0
    if isinstance(channel, (int, np.integer)):
        return int(channel) & 0xFFFF
    digits = "".join(ch if ch.isdigit() else " " for ch in str(channel)).split()
    return int(digits[-1]) & 0xFFFF if digits else 0


def detect_format(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".crtd":
        return "crtd"
    if suffix in (".mf4", ".mdf"):
        return "mf4"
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
            pd.to_numeric(chunk["Can"], errors="coerce").fillna(0).to_numpy(dtype=np.uint16)
            if "Can" in chunk.columns
            else np.zeros(len(chunk), dtype=np.uint16)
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
            "ts": ts, "bus": np.zeros(len(ts), dtype=np.uint16), "arb_id": arb_id, "is_ext": arb_id > 0x7FF,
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
            "bus": kind.str.extract(r"^(\d+)")[0].astype(np.uint16).to_numpy(),
            "arb_id": arb_id,
            "is_ext": kind.str.endswith("29").to_numpy(),
            "dlc": length,
            "data": payload,
        }


def read_candump(path: Path, stats: ReadStats, chunk_rows: int = CHUNK_ROWS) -> Iterator[dict]:
    """``(1436509052.249713) can0 044#2A366C2BBA``.

    CAN FD lines (``123##<flags><up to 64 bytes>``) are kept in full. Error frames
    (SocketCAN sets bit 29 of the id) go to the error-frame list, never into the
    frame table. Remote frames (``#R``) are counted and skipped.
    """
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
        is_remote = frame.str.contains("#R", regex=False).to_numpy()
        stats.skip("remote frame", is_remote.sum())
        chunk, frame = chunk[~is_remote], frame[~is_remote]
        parts = frame.str.split("#", n=1, expand=True)
        if parts.shape[1] < 2:
            parts[1] = ""
        id_text, data_text = parts[0], parts[1].fillna("")
        is_fd = data_text.str.startswith("#").to_numpy()
        # FD: "#<flags nibble><data>"; classic: "<data>"
        data_text = data_text.where(~is_fd, data_text.str.slice(2))
        arb_id, id_ok = _hex_ids(id_text)
        data_ok = (data_text.str.fullmatch(r"[0-9A-Fa-f]{0,128}") & (data_text.str.len() % 2 == 0)).to_numpy()
        stats.skip("unparseable id or payload", (~(id_ok & data_ok)).sum())
        ok = id_ok & data_ok
        chunk, id_text, data_text, arb_id, is_fd = chunk[ok], id_text[ok], data_text[ok], arb_id[ok], is_fd[ok]
        ts = pd.to_numeric(chunk["ts"].str.strip("()"), errors="coerce").to_numpy(dtype=np.float64)
        is_error = (arb_id & CAN_ERR_FLAG) != 0
        if is_error.any():
            stats.error_frames_at(ts[is_error])
            stats.skip("error frame (kept in the quality report)", is_error.sum())
            keep = ~is_error
            chunk, id_text, data_text, arb_id, is_fd, ts = chunk[keep], id_text[keep], data_text[keep], arb_id[keep], is_fd[keep], ts[keep]
        head = data_text.str.slice(0, 16).str.pad(16, side="right", fillchar="0")
        payload = np.frombuffer(bytes.fromhex("".join(head)), dtype=">u8").astype(np.uint64)
        tail_text = data_text.str.slice(16)
        tail = [bytes.fromhex(t) if t else b"" for t in tail_text]
        stats.fd_frames += int(is_fd.sum())
        stats.rows_kept += len(chunk)
        yield {
            "ts": ts,
            "bus": chunk["channel"].str.extract(r"(\d+)$")[0].fillna("0").astype(np.uint16).to_numpy(),
            "arb_id": (arb_id & CAN_EFF_MASK).astype(np.uint32),
            "is_ext": (id_text.str.len() > 3).to_numpy(),
            "dlc": (data_text.str.len() // 2).to_numpy(dtype=np.uint8),
            "data": payload,
            "is_fd": is_fd,
            "data_tail": tail,
        }


def _zoned_asc_reader(can, zone_name: str):
    """python-can's ASCReader, reading the date line in `zone_name` instead of the machine's own zone.

    An ASC date line has no time zone: it is the recording PC's wall clock. python-can
    reads it as the local time of whatever machine runs the analysis, so the same file
    gave different time stamps on different machines. Here the zone is always stated."""
    from datetime import datetime
    from zoneinfo import ZoneInfo

    zone = ZoneInfo(zone_name)

    class ZonedASCReader(can.ASCReader):
        @staticmethod
        def _datetime_to_timestamp(datetime_string: str) -> float:
            return parse_asc_date(datetime_string).replace(tzinfo=zone).timestamp()

    return ZonedASCReader


_ASC_MONTHS = {
    "Jan": 1, "Feb": 2, "Mar": 3, "Apr": 4, "May": 5, "Jun": 6, "Jul": 7, "Aug": 8, "Sep": 9, "Oct": 10, "Nov": 11, "Dec": 12,
    "Mär": 3, "Mai": 5, "Okt": 10, "Dez": 12,  # German locale, as CANoe writes it there
}


def parse_asc_date(text: str):
    """Wall-clock time of an ASC date line (python-can's formats), with no time zone attached.

    python-can hands this function the line without its weekday name, e.g.
    "Sep 30 15:06:13.191 2017" or "Nov 2 03:04:05.678 PM 2023"."""
    from datetime import datetime

    for name, number in _ASC_MONTHS.items():
        text = text.replace(name, f"{number:02d}")
    for layout in ("%m %d %I:%M:%S.%f %p %Y", "%m %d %I:%M:%S %p %Y", "%m %d %H:%M:%S.%f %Y", "%m %d %H:%M:%S %Y"):
        try:
            return datetime.strptime(text, layout)
        except ValueError:
            continue
    raise ValueError(f"unrecognised ASC date: {text!r}")


def _open_python_can(path: Path, stats: ReadStats, asc_tz: str | None = None):
    import can  # imported here so the fast paths do not need it

    if path.suffix.lower() == ".asc":
        # Absolute time from the file's "date" line, so the log lines up with DLT logs, other
        # captures and a wall-clock --t0. python-can's default is seconds from the start of the file.
        with open(path, "r", errors="replace") as handle:
            head = handle.read(4096)
        if "\ndate " in "\n" + head or head.startswith("date "):
            zone = asc_tz or "UTC"
            try:
                reader = _zoned_asc_reader(can, zone)(str(path), relative_timestamp=False)
                stats.notes.append(
                    f"time stamps are absolute, from the file's date line read as {zone} time"
                    + ("" if asc_tz else " (the file states no zone; pass --asc-tz with the recording PC's zone, e.g. Asia/Kolkata)")
                )
                return reader
            except Exception:  # noqa: BLE001 - an unreadable date line falls back to relative time
                pass
        stats.notes.append("no usable date line: time stamps are seconds from the start of the file")
        return can.ASCReader(str(path))
    return can.LogReader(str(path))


def read_with_python_can(path: Path, stats: ReadStats, chunk_rows: int = 200_000, asc_tz: str | None = None) -> Iterator[dict]:
    """ASC / BLF / TRC through python-can's own readers. CAN FD kept in full."""
    names = ("ts", "bus", "arb_id", "is_ext", "dlc", "data", "is_fd", "data_tail")
    columns: dict[str, list] = {key: [] for key in names}
    with _open_python_can(path, stats, asc_tz) as reader:
        for message in reader:
            stats.rows_read += 1
            if message.is_error_frame:
                stats.error_frames_at([message.timestamp])
                stats.skip("error frame (kept in the quality report)", 1)
                continue
            if message.is_remote_frame:
                stats.skip("remote frame", 1)
                continue
            payload = bytes(message.data)
            columns["ts"].append(message.timestamp)
            columns["bus"].append(channel_number(message.channel))
            columns["arb_id"].append(message.arbitration_id & CAN_EFF_MASK)
            columns["is_ext"].append(message.is_extended_id)
            columns["dlc"].append(len(payload))
            columns["data"].append(int.from_bytes(payload[:8].ljust(8, b"\x00"), "big"))
            columns["is_fd"].append(bool(message.is_fd))
            columns["data_tail"].append(payload[8:])
            stats.fd_frames += bool(message.is_fd)
            stats.rows_kept += 1
            if len(columns["ts"]) >= chunk_rows:
                yield _python_can_chunk(columns)
                columns = {key: [] for key in names}
    if columns["ts"]:
        yield _python_can_chunk(columns)


def _python_can_chunk(columns: dict[str, list]) -> dict:
    return {
        "ts": np.array(columns["ts"], dtype=np.float64),
        "bus": np.array(columns["bus"], dtype=np.uint16),
        "arb_id": np.array(columns["arb_id"], dtype=np.uint32),
        "is_ext": np.array(columns["is_ext"], dtype=bool),
        "dlc": np.array(columns["dlc"], dtype=np.uint8),
        "data": np.array(columns["data"], dtype=np.uint64),
        "is_fd": np.array(columns["is_fd"], dtype=bool),
        "data_tail": columns["data_tail"],
    }


MDF_FRAME = "CAN_DataFrame"
FD_DLC_BYTES = np.array([0, 1, 2, 3, 4, 5, 6, 7, 8, 12, 16, 20, 24, 32, 48, 64], dtype=np.int64)


def mdf_frame_groups(mdf) -> list[int]:
    """Channel groups of an MDF4 file that hold raw CAN frames (ASAM bus-logging layout)."""
    groups = []
    for index, group in enumerate(mdf.groups):
        names = {channel.name for channel in group.channels}
        if f"{MDF_FRAME}.ID" in names and f"{MDF_FRAME}.DataBytes" in names:
            groups.append(index)
    return groups


def is_mdf_bus_log(path: Path) -> bool:
    from asammdf import MDF

    with MDF(str(path)) as mdf:
        return bool(mdf_frame_groups(mdf))


def read_mdf_frames(path: Path, stats: ReadStats, chunk_rows: int = CHUNK_ROWS) -> Iterator[dict]:
    """ASAM MDF4 bus logging: every ``CAN_DataFrame`` channel group, merged in time order.

    Loggers split frames over many groups (by bus, direction, 11/29-bit, FD and
    length), so the groups of one file are merged and sorted before writing.
    Memory is therefore proportional to one file; loggers split their output
    into files of tens of MB, which is what this is built for. Time stamps are
    made absolute with the file's start time. Error and remote frame groups are
    counted; LIN and other bus types are reported as not read.
    """
    from asammdf import MDF

    with MDF(str(path)) as mdf:
        start = mdf.header.start_time.timestamp()
        frame_groups = mdf_frame_groups(mdf)
        if not frame_groups:
            raise ValueError(f"{path.name}: MDF4 file without CAN_DataFrame groups (decoded signals): use `mdf.ingest_mdf`")
        parts: dict[str, list] = {key: [] for key in ("ts", "bus", "arb_id", "is_ext", "dlc", "data", "is_fd", "data_tail")}
        for index, group in enumerate(mdf.groups):
            names = {channel.name for channel in group.channels}
            rows = int(group.channel_group.cycles_nr)
            if index not in frame_groups:
                if rows and any(name.startswith("CAN_ErrorFrame") for name in names):
                    timestamps = mdf.get_master(index)
                    stats.rows_read += len(timestamps)
                    stats.error_frames_at(np.asarray(timestamps, dtype=np.float64) + start)
                    stats.skip("error frame (kept in the quality report)", len(timestamps))
                elif rows and any(name.startswith("CAN_RemoteFrame") for name in names):
                    stats.rows_read += rows
                    stats.skip("remote frame", rows)
                elif rows and any(name.startswith(("LIN_", "FLX_", "ETH_")) for name in names):
                    stats.rows_read += rows
                    stats.skip("LIN, FlexRay or Ethernet frame (not read yet)", rows)
                continue
            if not rows:
                continue

            def column(name: str):
                return mdf.get(f"{MDF_FRAME}.{name}", group=index, raw=True) if f"{MDF_FRAME}.{name}" in names else None

            ident = column("ID")
            data_bytes = column("DataBytes")
            stats.rows_read += len(ident.samples)
            ts = np.asarray(ident.timestamps, dtype=np.float64) + start
            ids = np.asarray(ident.samples, dtype=np.uint64)
            ide = column("IDE")
            is_ext = np.asarray(ide.samples, dtype=bool) if ide is not None else ids > 0x7FF
            raw = data_bytes.samples
            if raw.dtype.kind == "O":  # variable length stored as objects
                payloads = [bytes(v) for v in raw]
            else:
                matrix = np.asarray(raw, dtype=np.uint8).reshape(len(ids), -1)
                payloads = None
            length_column = column("DataLength")
            dlc_column = column("DLC")
            if length_column is not None:
                length = np.asarray(length_column.samples, dtype=np.int64)
            elif dlc_column is not None:  # DLC code: 9..15 mean 12..64 bytes on CAN FD
                length = FD_DLC_BYTES[np.clip(np.asarray(dlc_column.samples, dtype=np.int64), 0, 15)]
            else:
                length = np.array([len(p) for p in payloads]) if payloads is not None else np.full(len(ids), matrix.shape[1])
            width = matrix.shape[1] if payloads is None else 64
            length = np.clip(length, 0, min(64, width))
            edl = column("EDL")
            is_fd = np.asarray(edl.samples, dtype=bool) if edl is not None else length > 8
            if payloads is None:
                head = np.zeros((len(ids), 8), dtype=np.uint8)
                head[:, : min(8, width)] = matrix[:, :8]
                head[np.arange(8)[None, :] >= length[:, None]] = 0
                data = head.view(">u8").ravel().astype(np.uint64)
                tail = [matrix[i, 8 : length[i]].tobytes() if length[i] > 8 else b"" for i in range(len(ids))] if width > 8 else [b""] * len(ids)
            else:
                data = np.array([int.from_bytes(p[:8].ljust(8, b"\x00"), "big") for p in payloads], dtype=np.uint64)
                tail = [p[8 : length[i]] for i, p in enumerate(payloads)]
            bus_column = column("BusChannel")
            bus = np.asarray(bus_column.samples, dtype=np.uint16) if bus_column is not None else np.zeros(len(ids), dtype=np.uint16)
            parts["ts"].append(ts)
            parts["bus"].append(bus)
            parts["arb_id"].append((ids & CAN_EFF_MASK).astype(np.uint32))
            parts["is_ext"].append(is_ext)
            parts["dlc"].append(length.astype(np.uint8))
            parts["data"].append(data)
            parts["is_fd"].append(is_fd)
            parts["data_tail"].append(tail)
    if not parts["ts"]:
        return
    merged = {key: (np.concatenate(value) if key != "data_tail" else [b for part in value for b in part]) for key, value in parts.items()}
    order = np.argsort(merged["ts"], kind="stable")
    total = len(order)
    stats.fd_frames += int(merged["is_fd"].sum())
    stats.rows_kept += total
    for begin in range(0, total, chunk_rows):
        rows = order[begin : begin + chunk_rows]
        chunk = {key: (value[rows] if key != "data_tail" else [value[i] for i in rows]) for key, value in merged.items()}
        yield chunk


def read_frames(path: Path | str, chunk_rows: int = CHUNK_ROWS, asc_tz: str | None = None) -> tuple[Iterator[dict], ReadStats]:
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
    if fmt == "mf4":
        return read_mdf_frames(path, stats, chunk_rows), stats
    return read_with_python_can(path, stats, asc_tz=asc_tz), stats
