"""The one table every log format is converted into.

One row is one CAN frame. The payload of a classic CAN frame (up to 8 bytes)
is packed into a single unsigned 64-bit integer, first byte in the highest
bits, so that bit tests over millions of frames are plain numpy operations.
CAN FD payloads (more than 8 bytes) are not supported yet; readers count and
report such frames instead of silently truncating them.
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
        ("bus", pa.uint8()),  # channel number, 0 if the log has none
        ("arb_id", pa.uint32()),  # arbitration id, 11 or 29 bit
        ("is_ext", pa.bool_()),  # True for 29-bit ids
        ("dlc", pa.uint8()),  # data length in bytes, 0..8
        ("data", pa.uint64()),  # payload, byte 0 in the top 8 bits
        ("label", pa.int8()),  # ground truth if the dataset has it, else -1
    ]
)

FRAME_COLUMNS = [f.name for f in FRAME_SCHEMA]


def pack_payload(payload: bytes) -> int:
    """Pack up to 8 bytes into the integer layout used in the `data` column."""
    if len(payload) > 8:
        raise ValueError("CAN FD payloads are not supported")
    return int.from_bytes(payload.ljust(8, b"\x00"), "big")


def unpack_payload(value: int, dlc: int = 8) -> bytes:
    return int(value).to_bytes(8, "big")[:dlc]


def frames_to_table(columns: dict[str, np.ndarray]) -> pa.Table:
    """Build a table in FRAME_SCHEMA from numpy columns; fills in defaults."""
    rows = len(columns["ts"])
    filled = dict(columns)
    filled.setdefault("bus", np.zeros(rows, dtype=np.uint8))
    filled.setdefault("is_ext", np.zeros(rows, dtype=bool))
    filled.setdefault("label", np.full(rows, LABEL_UNKNOWN, dtype=np.int8))
    arrays = [pa.array(filled[f.name], type=f.type) for f in FRAME_SCHEMA]
    return pa.Table.from_arrays(arrays, schema=FRAME_SCHEMA)


def bit_value(data: np.ndarray, bit: int) -> np.ndarray:
    """Value (0/1) of bit `bit` of the payload; bit 0 is the top bit of byte 0."""
    return ((data >> np.uint64(63 - bit)) & np.uint64(1)).astype(np.uint8)
