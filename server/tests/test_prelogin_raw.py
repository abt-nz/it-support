# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Helpers of the tests of the limits before login (no tests here): client frames written byte by byte, a raw WebSocket
client over a TCP stream, and one relay WebSocket connection driven without a socket."""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import struct

import uvicorn
from uvicorn.server import ServerState

from it_support import wsguard
from it_support.pop import pop_message

CONT, TEXT, BINARY, CLOSE, PING, PONG = 0x0, 0x1, 0x2, 0x8, 0x9, 0xA
_GONE = (asyncio.IncompleteReadError, ConnectionError, OSError)


def header(opcode: int, length: int, fin: bool = True) -> bytes:
    """The header of a client frame that announces `length` payload bytes (masking key zero: the payload is sent as is)."""
    first = (0x80 if fin else 0) | opcode
    if length < 126:
        head = bytes([first, 0x80 | length])
    elif length < 65536:
        head = bytes([first, 0x80 | 126]) + struct.pack("!H", length)
    else:
        head = bytes([first, 0x80 | 127]) + struct.pack("!Q", length)
    return head + b"\0\0\0\0"


def frame(opcode: int, payload: bytes = b"", fin: bool = True) -> bytes:
    return header(opcode, len(payload), fin) + payload


def fragments(payload: bytes, size: int = 4096, opcode: int = TEXT) -> list[bytes]:
    """One message as frames of at most `size` payload bytes."""
    parts = [payload[i:i + size] for i in range(0, len(payload), size)] or [b""]
    return [frame(opcode if i == 0 else CONT, part, fin=i == len(parts) - 1) for i, part in enumerate(parts)]


def padded_json(obj: dict, size: int) -> bytes:
    """`obj` as JSON of exactly `size` bytes, filled up with a field nothing reads."""
    base = len(json.dumps({**obj, "pad": ""}, ensure_ascii=False).encode())
    assert size >= base, (size, base)
    out = json.dumps({**obj, "pad": "x" * (size - base)}, ensure_ascii=False).encode()
    assert len(out) == size
    return out


def server_frames(data: bytes) -> list[tuple[int, bytes]]:
    """The complete (unmasked) frames a server wrote."""
    out, i = [], 0
    while i + 2 <= len(data):
        opcode, length, j = data[i] & 0x0F, data[i + 1] & 0x7F, i + 2
        if length == 126:
            length, j = struct.unpack_from("!H", data, j)[0], j + 2
        elif length == 127:
            length, j = struct.unpack_from("!Q", data, j)[0], j + 8
        if j + length > len(data):
            break
        out.append((opcode, data[j:j + length]))
        i = j + length
    return out


def upgrade_request(path: str = "/x", headers: dict[str, str] | None = None) -> bytes:
    lines = [f"GET {path} HTTP/1.1", "Host: 127.0.0.1", "Upgrade: websocket", "Connection: Upgrade",
             "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==", "Sec-WebSocket-Version: 13"]
    lines += [f"{k}: {v}" for k, v in (headers or {}).items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


async def until(pred, timeout: float = 10.0) -> None:
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        assert asyncio.get_running_loop().time() < end, "condition not reached"
        await asyncio.sleep(0.01)


# ------------------------------------------------------------------ a client over TCP

class RawWs:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.reader, self.writer = reader, writer

    @classmethod
    async def open(cls, port: int, path: str, xff: str | None = None) -> "RawWs":
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(upgrade_request(path, {"X-Forwarded-For": xff} if xff else None))
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        assert head.startswith(b"HTTP/1.1 101"), head[:80]
        return cls(reader, writer)

    async def write(self, data: bytes) -> None:
        """Send bytes; a relay that has already dropped the connection is not an error here."""
        with contextlib.suppress(ConnectionError, OSError):
            self.writer.write(data)
            await asyncio.wait_for(self.writer.drain(), 10)

    async def send_json(self, obj) -> None:
        await self.write(frame(TEXT, json.dumps(obj).encode()))

    async def next_frame(self, timeout: float = 10.0) -> tuple[int, bytes] | None:
        """The next frame from the relay; None when the connection has ended."""
        async def read() -> tuple[int, bytes]:
            first, second = await self.reader.readexactly(2)
            length = second & 0x7F
            if length == 126:
                length = struct.unpack("!H", await self.reader.readexactly(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", await self.reader.readexactly(8))[0]
            return first & 0x0F, await self.reader.readexactly(length)
        try:
            return await asyncio.wait_for(read(), timeout)
        except asyncio.TimeoutError:
            raise AssertionError("no frame from the relay in time") from None
        except _GONE:
            return None

    async def next_json(self, timeout: float = 10.0) -> dict:
        """The next text message; control frames and screen tiles are skipped."""
        while True:
            got = await self.next_frame(timeout)
            assert got is not None, "the connection ended"
            if got[0] in (PING, PONG, BINARY):
                continue
            assert got[0] == TEXT, got
            return json.loads(got[1])

    async def json_of(self, kind: str, timeout: float = 10.0) -> dict:
        """The next message of type `kind`, skipping others."""
        while True:
            msg = await self.next_json(timeout)
            if msg.get("t") == kind:
                return msg

    async def close_code(self, timeout: float = 10.0) -> int | None:
        """The code of the relay's close frame; None when the connection ended without one."""
        while True:
            got = await self.next_frame(timeout)
            if got is None:
                return None
            if got[0] == CLOSE:
                return struct.unpack("!H", got[1][:2])[0]

    async def gone(self, timeout: float = 10.0) -> list[tuple[int, bytes]]:
        """Read to the end of the connection; the frames seen on the way."""
        seen: list[tuple[int, bytes]] = []
        end = asyncio.get_running_loop().time() + timeout
        while True:
            got = await self.next_frame(max(end - asyncio.get_running_loop().time(), 0.01))
            if got is None:
                return seen
            seen.append(got)

    def half_close(self) -> None:
        """End the sending half of the connection; the other one stays open."""
        self.writer.write_eof()

    def close(self) -> None:
        self.writer.close()


def hello_of(d, **extra) -> dict:
    """The hello of a FakeDaemon (fake_daemon.py), for tests that write the frames themselves."""
    return {"t": "hello", "proto": 1, "pc_id": d.pc_id, "daemon_version": d.version, "hostname": d.hostname,
            "os": {"name": "windows", "build": "22631"}, "user": {"name": "alice"}, "monitors": d.monitors,
            "features": d.features, **extra}


async def prove(ws: RawWs, d) -> None:
    """Answer the challenge and read the welcome."""
    msg = await ws.next_json()
    assert msg["t"] == "challenge", msg
    sig = d.sk.sign(pop_message(base64.b64decode(msg["nonce"]), d.pc_id, d.project_num))
    await ws.send_json({"t": "proof", "sig": base64.b64encode(sig).decode()})
    msg = await ws.next_json()
    assert msg["t"] == "welcome", msg


# ------------------------------------------------------------------ one connection without a socket

class Transport(asyncio.Transport):
    """Records what the protocol writes. `stuck`: the peer does not read, so close() alone does not end the connection."""

    def __init__(self) -> None:
        super().__init__()
        self.protocol = None
        self.written = bytearray()
        self.closing = self.lost = self.stuck = False
        self.reading = True
        self.aborts = 0
        self.aborted = asyncio.Event()
        self._losing = False
        self.unsent = 0  # what the test says waits in the write buffer

    def get_write_buffer_size(self) -> int:
        return self.unsent

    def get_extra_info(self, name, default=None):
        return {"peername": ("127.0.0.1", 50000), "sockname": ("127.0.0.1", 8130)}.get(name, default)

    def write(self, data) -> None:
        if not self.closing:
            self.written += data

    def is_closing(self) -> bool:
        return self.closing

    def pause_reading(self) -> None:
        self.reading = False

    def resume_reading(self) -> None:
        self.reading = True

    def close(self) -> None:
        self.closing = True
        if not self.stuck:
            self._lose_soon()

    def abort(self) -> None:
        self.aborts += 1
        self.closing = True
        self.aborted.set()
        self._lose_soon()

    def _lose_soon(self) -> None:
        if not self._losing:
            self._losing = True
            asyncio.get_running_loop().call_soon(self._lose)

    def _lose(self) -> None:
        self.lost = True
        self.protocol.connection_lost(None)


class Link:
    """The relay's protocol class on a recording transport, with an application that accepts and collects messages.
    `sends`: the application sends one message (after `send_now`) before it reads. `reads=False`: the application takes
    nothing until the test sets `reads`."""

    def __init__(self, *, sends: bool = False, reads: bool = True) -> None:
        self.sends = sends
        self.reads = asyncio.Event()
        if reads:
            self.reads.set()
        self.failure: Exception | None = None  # what the application's receive or send raised
        self.transport = Transport()
        self.messages: asyncio.Queue = asyncio.Queue()
        self.accepted, self.send_now, self.ended = asyncio.Event(), asyncio.Event(), asyncio.Event()
        self.scope = self.send = self.protocol = None

    async def _app(self, scope, receive, send) -> None:
        self.scope, self.send = scope, send
        try:
            assert (await receive())["type"] == "websocket.connect"
            await send({"type": "websocket.accept"})
            self.accepted.set()
            if self.sends:
                await self.send_now.wait()
                await send({"type": "websocket.send", "text": "x"})
            while True:
                await self.reads.wait()
                msg = await receive()
                if msg["type"] == "websocket.disconnect":
                    return
                self.messages.put_nowait(msg)
        except Exception as exc:
            self.failure = exc
            raise
        finally:
            self.ended.set()

    def connect(self) -> "Link":
        """The TCP connection is made; nothing has been received yet."""
        config = uvicorn.Config(self._app, interface="asgi3", lifespan="off", log_config=None, proxy_headers=False,
                                **wsguard.ws_options())
        config.load()
        self.protocol = config.ws_protocol_class(config=config, server_state=ServerState(), app_state={})
        self.transport.protocol = self.protocol
        self.protocol.connection_made(self.transport)
        return self

    async def upgrade(self) -> "Link":
        self.protocol.data_received(upgrade_request())
        await asyncio.wait_for(self.accepted.wait(), 10)
        return self

    @property
    def guard(self):
        return self.scope[wsguard.SCOPE_KEY]

    def feed(self, data: bytes) -> None:
        self.protocol.data_received(data)

    async def message(self, timeout: float = 10.0) -> dict:
        return await asyncio.wait_for(self.messages.get(), timeout)

    async def aborted(self, timeout: float = 10.0) -> None:
        await asyncio.wait_for(self.transport.aborted.wait(), timeout)

    def frames(self) -> list[tuple[int, bytes]]:
        raw = bytes(self.transport.written)
        start = raw.find(b"\r\n\r\n")
        return server_frames(raw[start + 4:]) if start >= 0 else []

    def close_code(self) -> int | None:
        return next((struct.unpack("!H", p[:2])[0] for op, p in self.frames() if op == CLOSE), None)

    async def finish(self) -> None:
        self.reads.set()
        if not self.transport.lost:
            self.transport.abort()
        if self.scope is not None:
            await asyncio.wait_for(self.ended.wait(), 10)


@contextlib.asynccontextmanager
async def linked(**kw):
    """An accepted connection."""
    link = Link(**kw).connect()
    await link.upgrade()
    try:
        yield link
    finally:
        await link.finish()
