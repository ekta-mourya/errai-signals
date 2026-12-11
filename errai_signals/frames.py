"""The one table every log format is converted into.

One row is one CAN frame. The first 8 payload bytes are packed into a single
unsigned 64-bit integer, first byte in the highest bits, so that bit tests over
millions of frames are plain numpy operations. A CAN FD frame longer than 8
bytes keeps bytes 8..63 in `data_tail`; nothing is truncated. The analysis
reads the tail as extra 8-byte "lanes" of the same message (see
`expand_fd_lanes`).
"""

from __future__ import annotations

import numpy as np
import pyarrow as pa

LABEL_UNKNOWN = -1
LABEL_NORMAL = 0
LABEL_ATTACK = 1

FRAME_SCHEMA = pa.schema(
    [
        ("ts", pa.float64()),  # seconds, as written by the logger
        ("bus", pa.uint16()),  # channel number as the logger wrote it, 0 if the log has none
        ("arb_id", pa.uint32()),  # arbitration id, 11 or 29 bit
        ("is_ext", pa.bool_()),  # True for 29-bit ids
        ("dlc", pa.uint8()),  # data length in bytes, 0..64 (not the DLC code)
        ("data", pa.uint64()),  # payload bytes 0..7, byte 0 in the top 8 bits
        ("label", pa.int8()),  # ground truth if the dataset has it, else -1
        ("is_fd", pa.bool_()),  # True for CAN FD frames, whatever their length
        ("data_tail", pa.binary()),  # payload bytes 8..63 of a CAN FD frame; empty for classic CAN
    ]
)

LANE_SHIFT = 29  # 29-bit ids leave bits 29..31 of a uint32 free: lane k of an id is id | (k << 29)
ID_MASK = (1 << LANE_SHIFT) - 1
MAX_LANES = 8  # 64 bytes / 8

FRAME_COLUMNS = [f.name for f in FRAME_SCHEMA]


def pack_payload(payload: bytes) -> int:
    """Pack the first 8 bytes into the integer layout used in the `data` column."""
    return int.from_bytes(bytes(payload[:8]).ljust(8, b"\x00"), "big")


def split_key(key: int) -> tuple[int, int]:
    """Analysis key -> (arbitration id, lane). Lane 0 is payload bytes 0..7."""
    return int(key) & ID_MASK, int(key) >> LANE_SHIFT


def lane_bytes(lane: int) -> str:
    return f"payload bytes {8 * lane}-{8 * lane + 7}"


def expand_fd_lanes(chunk: dict) -> dict:
    """Add one row per extra 8 bytes of every CAN FD frame longer than 8 bytes.

    The new rows carry the same time stamp and label, the key ``id | lane << 29``
    and the lane's 8 bytes in `data`. Classic frames are returned unchanged, so
    a log without long FD frames gives exactly the same analysis as before.
    """
    tail = chunk.get("data_tail")
    if tail is None:
        return chunk
    long_rows = np.flatnonzero(np.array([bool(t) for t in tail], dtype=bool)) if len(tail) else np.zeros(0, dtype=np.int64)
    if not len(long_rows):
        return {k: v for k, v in chunk.items() if k != "data_tail"}
    keys, datas, rows = [], [], []
    for row in long_rows:
        payload = bytes(tail[row])
        for lane in range(1, min(MAX_LANES, 1 + (len(payload) + 7) // 8)):
            piece = payload[8 * (lane - 1) : 8 * lane]
            rows.append(row)
            keys.append(int(chunk["arb_id"][row]) | (lane << LANE_SHIFT))
            datas.append(int.from_bytes(piece.ljust(8, b"\x00"), "big"))
    rows = np.asarray(rows, dtype=np.int64)
    out = {}
    for name, column in chunk.items():
        if name == "data_tail":
            continue
        if name == "arb_id":
            extra = np.asarray(keys, dtype=column.dtype)
        elif name == "data":
            extra = np.asarray(datas, dtype=np.uint64)
        else:
            extra = column[rows]
        out[name] = np.concatenate([column, extra])
    return out


def unpack_payload(value: int, dlc: int = 8) -> bytes:
    return int(value).to_bytes(8, "big")[:dlc]


def frames_to_table(columns: dict[str, np.ndarray]) -> pa.Table:
    """Build a table in FRAME_SCHEMA from numpy columns; fills in defaults."""
    rows = len(columns["ts"])
    filled = dict(columns)
    filled.setdefault("bus", np.zeros(rows, dtype=np.uint16))
    filled.setdefault("is_ext", np.zeros(rows, dtype=bool))
    filled.setdefault("label", np.full(rows, LABEL_UNKNOWN, dtype=np.int8))
    filled.setdefault("is_fd", np.zeros(rows, dtype=bool))
    filled.setdefault("data_tail", [b""] * rows)
    arrays = [pa.array(filled[f.name], type=f.type) for f in FRAME_SCHEMA]
    return pa.Table.from_arrays(arrays, schema=FRAME_SCHEMA)


def bit_value(data: np.ndarray, bit: int) -> np.ndarray:
    """Value (0/1) of bit `bit` of the payload; bit 0 is the top bit of byte 0."""
    return ((data >> np.uint64(63 - bit)) & np.uint64(1)).astype(np.uint8)
