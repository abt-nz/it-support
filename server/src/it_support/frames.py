# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Binary frames (PROTOCOL.md §B, big-endian): SCREEN_TILE (20-byte header) and CHUNK (28-byte header)."""
from __future__ import annotations

import struct
import uuid
from dataclasses import dataclass

T_SCREEN_TILE = 0x01
T_CHUNK = 0x02
TILE_FMT = ">BBBBIHHHHHH"  # type flags monitor stream seq x y w h screen_w screen_h (stream: 0, or the session's number, feature multi_session)
CHUNK_FMT = ">BBH16sQ"  # type flags 0 transfer_id offset
TILE_HDR_LEN = struct.calcsize(TILE_FMT)
CHUNK_HDR_LEN = struct.calcsize(CHUNK_FMT)
assert TILE_HDR_LEN == 20 and CHUNK_HDR_LEN == 28
CHUNK_MAX = 262144
FLAG_KEYFRAME = 0x01
FLAG_EOF = 0x02  # SCREEN_TILE: end-of-frame
FLAG_LAST = 0x01  # CHUNK: last


class FrameError(ValueError):
    pass


@dataclass
class Tile:
    flags: int
    monitor: int
    seq: int
    x: int
    y: int
    w: int
    h: int
    screen_w: int
    screen_h: int
    jpeg: bytes
    stream: int = 0  # header byte 3: the session's stream number on a multi_session tunnel, else 0

    @property
    def keyframe(self) -> bool:
        return bool(self.flags & FLAG_KEYFRAME)

    @property
    def eof(self) -> bool:
        return bool(self.flags & FLAG_EOF)


@dataclass
class Chunk:
    flags: int
    transfer_id: bytes
    offset: int
    data: bytes

    @property
    def last(self) -> bool:
        return bool(self.flags & FLAG_LAST)

    @property
    def transfer_uuid(self) -> str:
        return str(uuid.UUID(bytes=self.transfer_id))


def kind(raw: bytes) -> int:
    return raw[0] if raw else -1


def is_jpeg(data: bytes) -> bool:
    """A tile payload must be a JPEG: the same prefix test as Pillow's JPEG plugin."""
    return data[:3] == b"\xff\xd8\xff"


def encode_tile(t: Tile) -> bytes:
    return struct.pack(TILE_FMT, T_SCREEN_TILE, t.flags, t.monitor, t.stream, t.seq, t.x, t.y, t.w, t.h, t.screen_w, t.screen_h) + t.jpeg


def decode_tile(raw: bytes) -> Tile:
    if len(raw) < TILE_HDR_LEN or raw[0] != T_SCREEN_TILE:
        raise FrameError("not a SCREEN_TILE")
    _, flags, mon, stream, seq, x, y, w, h, sw, sh = struct.unpack_from(TILE_FMT, raw)
    return Tile(flags, mon, seq, x, y, w, h, sw, sh, raw[TILE_HDR_LEN:], stream)


def encode_chunk(transfer_id: str | bytes, offset: int, data: bytes, last: bool) -> bytes:
    tid = transfer_id if isinstance(transfer_id, bytes) else uuid.UUID(transfer_id).bytes
    if len(data) > CHUNK_MAX:
        raise FrameError("chunk too large")
    return struct.pack(CHUNK_FMT, T_CHUNK, FLAG_LAST if last else 0, 0, tid, offset) + data


def decode_chunk(raw: bytes) -> Chunk:
    if len(raw) < CHUNK_HDR_LEN or raw[0] != T_CHUNK:
        raise FrameError("not a CHUNK")
    _, flags, _z, tid, off = struct.unpack_from(CHUNK_FMT, raw)
    data = raw[CHUNK_HDR_LEN:]
    if len(data) > CHUNK_MAX:
        raise FrameError("chunk too large")
    return Chunk(flags, tid, off, data)
