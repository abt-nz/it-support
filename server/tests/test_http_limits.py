# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Request headers have a time limit and a size limit, and so has the rest of a body after an early answer; a connection that
closes ahead of the rest of a body leaves the client time to read the answer; an answer has a time for data its client has not
acknowledged, and a request sent ahead waits unread (httpguard.py).

Kinds of test: raw sockets against the real relay with short limits, one connection driven without a socket on a clock the test
moves, for the documented numbers themselves, and the protocol class on a server of its own on both event loops, for what only a
real socket shows."""
from __future__ import annotations

import asyncio
import collections
import contextlib
import ipaddress
import json
import logging
import socket
import struct
from types import SimpleNamespace

import httptools
import pytest
import uvicorn
import uvloop
from uvicorn.protocols.http.flow_control import FlowControl
from uvicorn.protocols.http.httptools_impl import HttpToolsProtocol
from uvicorn.server import ServerState

from conftest import run
from it_support import cli, httpguard, wsguard
from test_mcp_push import initialize, sse_headers
from test_prelogin_bodies import chunk, chunked, head, response
from test_prelogin_guard import _request_of
from test_prelogin_raw import PING, PONG, RawWs, Transport, frame, padded_json, until, upgrade_request

KIB = 1024
LIMIT = 64 * KIB
HEALTH = b"GET /healthz HTTP/1.1\r\nHost: relay\r\n\r\n"
UNFINISHED = b"GET /healthz HTTP/1.1\r\nHost: relay\r\nX-Slow: "
OWES_BODY = b"GET /healthz HTTP/1.1\r\nHost: relay\r\nContent-Length: 100\r\n\r\n"  # answered without the body being read


def sized(size: int, line: str = "GET /healthz HTTP/1.1") -> bytes:
    """A request without a body of exactly `size` bytes, the empty line included, with one long header."""
    start = f"{line}\r\nHost: relay\r\nX-Pad: ".encode()
    out = start + b"a" * (size - len(start) - 4) + b"\r\n\r\n"
    assert len(out) == size
    return out


def many_lines(size: int) -> bytes:
    """The same with many short header lines."""
    out = bytearray(b"GET /healthz HTTP/1.1\r\nHost: relay\r\n")
    n = 0
    while size - len(out) > 300:
        out += f"X-{n:05d}: {'a' * 89}\r\n".encode()
        n += 1
    out += b"X-Last: " + b"a" * (size - len(out) - len(b"X-Last: ") - 4) + b"\r\n\r\n"
    assert len(out) == size
    return bytes(out)


def assert_refused(raw: bytes) -> None:
    """`raw` is the whole of one 431 answer and nothing else."""
    top, _, body = raw.partition(b"\r\n\r\n")
    lines = top.split(b"\r\n")
    assert lines[0].startswith(b"HTTP/1.1 431"), raw[:200]
    headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(b":") for line in lines[1:])}
    assert headers[b"connection"].lower() == b"close", headers
    assert int(headers[b"content-length"]) == len(body), raw[:300]
    assert json.loads(body) == {"error": "headers_too_large"}


@pytest.fixture()
def logged():
    """The records the server and the relay write (uvicorn's loggers do not propagate, so caplog misses them). Ask for it
    after `env`, which configures logging."""
    records: list[logging.LogRecord] = []
    handler = logging.Handler(logging.DEBUG)
    handler.emit = records.append
    errors = logging.Handler(logging.ERROR)  # asyncio: only a callback that raised; a client's own write warnings do not count
    errors.emit = records.append
    loggers = [logging.getLogger(n) for n in ("uvicorn.error", "uvicorn.access", "support", "it_support")]
    levels = [log.level for log in loggers]
    for log in loggers:
        log.addHandler(handler)
        log.setLevel(logging.DEBUG)
    logging.getLogger("asyncio").addHandler(errors)
    try:
        yield records
    finally:
        for log, level in zip(loggers, levels):
            log.removeHandler(handler)
            log.setLevel(level)
        logging.getLogger("asyncio").removeHandler(errors)


def said(records: list[logging.LogRecord]) -> list[str]:
    return [f"{r.name}: {r.getMessage()}" for r in records]


@pytest.fixture(autouse=True)
def no_abort_logged_yet(monkeypatch):
    """The once-a-minute state is the process's: each test starts without a line written."""
    monkeypatch.setattr(httpguard, "_abort_logged_at", None)
    monkeypatch.setattr(httpguard, "_aborts_omitted", 0)
    monkeypatch.setattr(httpguard, "_cut_logged_at", None)
    monkeypatch.setattr(httpguard, "_cuts_omitted", 0)


def abort_line(omitted: int) -> str:
    """The line about a connection ended without the 431, from a client on `Wire`."""
    return (f"support: http: headers or trailers over the limit of {LIMIT} bytes, connection ended without a 431: "
            f"peer=127.0.0.1, {omitted} more not logged since the last line")


# ------------------------------------------------------------------ a client over TCP

@contextlib.asynccontextmanager
async def tcp(env):
    reader, writer = await asyncio.open_connection("127.0.0.1", env.port)
    try:
        yield reader, writer
    finally:
        writer.close()


async def send_bytes(writer: asyncio.StreamWriter, data: bytes) -> None:
    """A relay that has already ended the connection is not an error here."""
    with contextlib.suppress(ConnectionError):
        writer.write(data)
        await asyncio.wait_for(writer.drain(), 10)


async def to_the_end(reader: asyncio.StreamReader) -> bytes:
    """Everything the relay sends until the connection ends (by a reset or an end of stream)."""
    got = bytearray()
    with contextlib.suppress(ConnectionError):
        while part := await asyncio.wait_for(reader.read(65536), 10):
            got += part
    return bytes(got)


async def sending_until_the_end(reader, writer, piece: bytes, every: float = 0.1) -> bytes:
    """Send `piece` again and again until the relay ends the connection; what it sent meanwhile."""
    got = asyncio.create_task(to_the_end(reader))
    for _ in range(int(8 / every)):
        if got.done():
            break
        await send_bytes(writer, piece)
        await asyncio.wait([got], timeout=every)
    assert got.done(), "the connection is still open"
    return got.result()


async def answered(reader, status: int = 200) -> dict[str, str]:
    got = await asyncio.wait_for(response(reader), 10)
    assert got[0] == status, got
    assert got[1].get("connection") != "close", got
    return got[1]


def now() -> float:
    return asyncio.get_running_loop().time()


def lasted(since: float, at_least: float) -> None:
    assert now() - since >= at_least - 0.05, f"ended after {now() - since:.2f} s, not before {at_least} s"


def headers_deadline(monkeypatch, seconds: float) -> None:
    monkeypatch.setattr(httpguard, "HEADERS_DEADLINE_S", seconds)


def rest_deadline(monkeypatch, seconds: float) -> None:
    monkeypatch.setattr(httpguard, "REST_DEADLINE_S", seconds)


# ------------------------------------------------------------------ values and configuration

def test_limit_values():
    assert httpguard.HEADERS_DEADLINE_S == 30.0 and httpguard.REST_DEADLINE_S == 30.0
    assert httpguard.MAX_HEADERS == LIMIT and httpguard.REFUSAL_LINGER_S == 2.0
    assert httpguard.ANSWER_CREDIT_S == 600.0 and httpguard.ANSWER_RATE == 2 * KIB and httpguard.ANSWER_LOOK_S == 5.0
    assert httpguard.LINGER_LOOK_S == 0.25 and httpguard.LINGER_QUICK_S == 5.0
    assert httpguard.http_options() == {"http": httpguard.RelayHttpProtocol}
    assert issubclass(httpguard.RelayHttpProtocol, HttpToolsProtocol)


def test_the_configuration_uses_the_class_and_keeps_the_idle_time(env):
    async def go():
        c = cli.server_config("it_support.app:app")
        assert c.http is httpguard.RelayHttpProtocol and c.ws is wsguard.RelayWebSocketProtocol
        assert c.timeout_keep_alive == 5
    run(go())
    assert env.server.config.http_protocol_class is httpguard.RelayHttpProtocol
    assert env.server.config.timeout_keep_alive == 5


# ------------------------------------------------------------------ time for the headers, over TCP

def test_a_silent_connection_is_ended_without_an_answer_or_a_log_line(env, logged, monkeypatch):
    headers_deadline(monkeypatch, 0.6)

    async def go():
        start = now()
        async with tcp(env) as (reader, _writer):
            assert await to_the_end(reader) == b""
        lasted(start, 0.6)
    run(go())
    assert said(logged) == []


@pytest.mark.parametrize("first, piece", [(b"GET /heal", b"t"), (UNFINISHED, b"a"), (HEALTH[:-2], b"X-More: 1\r\n")],
                         ids=["request_line", "one_header_line", "many_header_lines"])
def test_headers_that_keep_trickling_are_cut_at_the_total_time(env, logged, monkeypatch, first, piece):
    headers_deadline(monkeypatch, 0.8)

    async def go():
        start = now()
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, first)
            assert await sending_until_the_end(reader, writer, piece) == b""
        lasted(start, 0.8)
    run(go())
    assert said(logged) == []


def test_headers_that_complete_in_time_are_answered(env, monkeypatch):
    headers_deadline(monkeypatch, 20.0)

    async def go():
        async with tcp(env) as (reader, writer):
            for part in (HEALTH[:7], HEALTH[7:20], HEALTH[20:-1], HEALTH[-1:]):
                await send_bytes(writer, part)
                await asyncio.sleep(0.05)
            await answered(reader)
    run(go())


def test_a_reused_connection_idles_past_the_headers_time_and_then_has_it_again(env, logged, monkeypatch):
    headers_deadline(monkeypatch, 0.6)

    async def go():
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, HEALTH)
            await answered(reader)
            await asyncio.sleep(0.9)  # idle between requests: only the 5 s of keep-alive count
            await send_bytes(writer, HEALTH)
            await answered(reader)
            logged.clear()
            start = now()
            await send_bytes(writer, UNFINISHED)
            assert await sending_until_the_end(reader, writer, b"a") == b""
            lasted(start, 0.6)
    run(go())
    assert said(logged) == []


@pytest.mark.parametrize("piece", [b"\r\n", b"\n"], ids=["crlf", "lf"])
@pytest.mark.parametrize("again", [False, True], ids=["once", "repeated"])
def test_bare_line_ends_between_requests_do_not_leave_the_connection_open(env, logged, monkeypatch, piece, again):
    headers_deadline(monkeypatch, 0.8)

    async def go():
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, HEALTH)
            await answered(reader)
            logged.clear()
            start = now()
            await send_bytes(writer, piece)
            got = await (sending_until_the_end(reader, writer, piece) if again else to_the_end(reader))
            assert got == b""
            lasted(start, 0.8)
    run(go())
    assert said(logged) == []


def test_an_idle_connection_is_closed_by_the_keep_alive_time(env):
    env.server.config.timeout_keep_alive = 0.4  # read by each new connection

    async def go():
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, HEALTH)
            await answered(reader)
            assert await to_the_end(reader) == b""  # long before the 30 s for headers
    run(go())


# ------------------------------------------------------------------ the rest of a body after the answer, over TCP

def early_401(length: int) -> bytes:
    return head("POST", "/mcp", {"Authorization": "Bearer its_" + "x" * 43, "Content-Length": str(length)})


@pytest.mark.parametrize("request_bytes, status", [(OWES_BODY, 200), (early_401(100), 401)], ids=["healthz", "mcp_401"])
def test_a_rest_that_keeps_trickling_is_cut_after_the_client_read_the_answer(env, logged, monkeypatch, request_bytes, status):
    rest_deadline(monkeypatch, 0.8)

    async def go():
        start = now()
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, request_bytes)
            await answered(reader, status)
            logged.clear()
            assert await sending_until_the_end(reader, writer, b"a") == b""
        lasted(start, 0.8)
    run(go())
    assert said(logged) == []


def test_a_rest_that_never_comes_has_its_full_time_and_not_the_keep_alive_time(env, logged, monkeypatch):
    rest_deadline(monkeypatch, 1.2)
    env.server.config.timeout_keep_alive = 0.3

    async def go():
        start = now()
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, OWES_BODY)
            await answered(reader)
            logged.clear()
            assert await to_the_end(reader) == b""
        lasted(start, 1.2)
    run(go())
    assert said(logged) == []


@pytest.mark.parametrize("framing", ["declared", "chunked"])
def test_a_rest_that_arrives_in_time_leaves_the_connection_usable(env, monkeypatch, framing):
    rest_deadline(monkeypatch, 1.2)
    extra, start_of_body, rest = (({"Content-Length": "10"}, b"abc", b"defghij") if framing == "declared" else
                                  ({"Transfer-Encoding": "chunked"}, chunk(b"abc"), chunk(b"def") + b"0\r\n\r\n"))

    async def go():
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, head("GET", "/healthz", extra) + start_of_body)
            await answered(reader)
            await send_bytes(writer, rest)
            await asyncio.sleep(1.5)  # past the time for the rest, within keep-alive
            await send_bytes(writer, HEALTH)
            await answered(reader)
    run(go())


def test_the_keep_alive_time_runs_again_once_the_rest_has_arrived(env):
    env.server.config.timeout_keep_alive = 0.5

    async def go():
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, OWES_BODY)
            await answered(reader)
            start = now()
            await send_bytes(writer, b"a" * 100)
            assert await to_the_end(reader) == b""
            lasted(start, 0.5)
    run(go())


# ------------------------------------------------------------------ size of the headers, over TCP

@pytest.mark.parametrize("shape", [sized, many_lines], ids=["one_line", "many_lines"])
def test_headers_of_the_limit_pass_also_one_after_another(env, shape):
    async def go():
        async with tcp(env) as (reader, writer):
            for _ in range(2):  # the count starts anew for each request
                await send_bytes(writer, shape(LIMIT))
                await answered(reader)
    run(go())


@pytest.mark.parametrize("shape", [sized, many_lines], ids=["one_line", "many_lines"])
def test_headers_over_the_limit_are_answered_431(env, logged, shape):
    async def go():
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, shape(LIMIT + 3))  # over it with or without the empty line
            assert_refused(await to_the_end(reader))
    run(go())
    assert said(logged) == []


@pytest.mark.parametrize("start, piece", [(UNFINISHED, b"a" * 16 * KIB), (HEALTH[:-2], (b"X-P: " + b"a" * 93 + b"\r\n") * 160)],
                         ids=["one_endless_line", "endless_lines"])
def test_a_client_that_is_still_sending_reads_the_431(env, logged, start, piece):
    async def go():
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, start)
            assert_refused(await sending_until_the_end(reader, writer, piece, every=0.01))
    run(go())
    assert said(logged) == []


def test_headers_over_the_limit_on_a_reused_connection_are_answered_431(env):
    async def go():
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, HEALTH)
            await answered(reader)
            await send_bytes(writer, sized(LIMIT + 3))
            assert_refused(await to_the_end(reader))
    run(go())


def test_the_size_limit_is_read_at_use_time(env, monkeypatch):
    monkeypatch.setattr(httpguard, "MAX_HEADERS", KIB)

    async def go():
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, sized(2 * KIB))
            assert_refused(await to_the_end(reader))
    run(go())


def test_small_headers_and_a_large_body_in_one_send_pass(env):
    body = padded_json({"jsonrpc": "2.0", "id": 1, "method": "ping"}, 200 * KIB)
    request = head("POST", "/mcp", {"Authorization": env.headers()["Authorization"], "Content-Length": str(len(body))}) + body

    async def go():
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, request)
            await answered(reader)
            await send_bytes(writer, request + HEALTH)  # with the next request behind the body in the same send
            await answered(reader)
            await answered(reader)
    run(go())


def test_two_requests_in_one_send_are_each_counted_alone(env):
    async def go():
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, sized(40 * KIB) + sized(40 * KIB))
            await answered(reader)
            await answered(reader)
    run(go())


# ------------------------------------------------------------------ long answers and WebSockets, over TCP

def test_the_event_stream_outlives_the_deadlines_also_with_a_request_behind_it(env_factory, monkeypatch):
    env = env_factory(settings={"mcp_sse_ping_s": 0.2})

    async def go():
        sid = await initialize(env)
        headers_deadline(monkeypatch, 0.4)
        rest_deadline(monkeypatch, 0.4)
        request = "".join(f"{k}: {v}\r\n" for k, v in sse_headers(env, sid).items())
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, f"GET /mcp HTTP/1.1\r\nHost: relay\r\n{request}\r\n".encode())
            top = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            assert top.startswith(b"HTTP/1.1 200") and b"text/event-stream" in top, top

            async def still_streaming(seconds: float) -> None:
                end = now() + seconds
                while now() < end:
                    assert await asyncio.wait_for(reader.read(65536), 10), "the stream was cut"

            await still_streaming(0.9)
            await send_bytes(writer, UNFINISHED)  # the next request has no deadline until the stream is over
            await still_streaming(0.9)
    run(go())


def test_a_websocket_outlives_the_headers_time(env, monkeypatch):
    headers_deadline(monkeypatch, 0.4)

    async def go():
        ws = await RawWs.open(env.port, "/tunnel")
        try:
            await asyncio.sleep(0.9)
            await ws.write(frame(PING, b"still"))
            assert await ws.next_frame() == (PONG, b"still")
        finally:
            ws.close()
    run(go())


def test_upgrade_headers_over_the_limit_are_answered_431(env, logged):
    request = upgrade_request("/tunnel", {f"X-Pad-{i:02d}": "a" * 4000 for i in range(17)})
    assert len(request) > LIMIT + 3

    async def go():
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, request)
            assert_refused(await to_the_end(reader))
    run(go())
    assert said(logged) == []


# ------------------------------------------------------------------ one connection without a socket, on a clock of its own

class Clock:
    """The running loop's time, moved forward by hand: the documented seconds pass without being waited for."""

    def __init__(self) -> None:
        loop = asyncio.get_running_loop()
        real, self.skew = loop.time, 0.0
        loop.time = lambda: real() + self.skew

    async def advance(self, seconds: float) -> None:
        self.skew += seconds
        await settle()


async def settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


class Wire(Transport):
    def __init__(self, half_close: bool) -> None:
        super().__init__()
        self.half_close, self.eof = half_close, False
        self.paused = False
        self.sock = None  # a `FakeSock` when the relay is to ask the kernel

    def get_extra_info(self, name, default=None):
        return self.sock if name == "socket" else super().get_extra_info(name, default)

    def can_write_eof(self) -> bool:
        return self.half_close

    def write_eof(self) -> None:
        assert self.half_close
        self.eof = True

    def set_protocol(self, protocol) -> None:
        self.protocol = protocol

    def pause_reading(self) -> None:
        self.paused = True

    def resume_reading(self) -> None:
        self.paused = False


class FakeSock:
    """The socket of a `Wire`, where the test stands in for the kernel. `getsockopt` here is what a failing or a short answer
    of the real one looks like."""

    def __init__(self) -> None:
        self.answer: bytes | Exception = OSError("no such option")

    def getpeername(self):
        return ("127.0.0.1", 50000)

    def getsockname(self):
        return ("127.0.0.1", 8130)

    def fileno(self) -> int:
        return -1

    def getsockopt(self, level, option, size=0):
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


class Conn:
    """The relay's HTTP class on a recording transport. The application answers by path: `/read` after the whole body,
    `/gate...` when `go[path]` is set, `/stream...` starts at once and ends when `go[path]` is set, `/listen...` starts at
    once and, when `go[path]` is set, waits to be told of the disconnect (`told`), `/fail` starts and raises, `/close` with
    Connection: close, `/late...` answers at once, notes what `receive` says (`told`) and raises when `go[path]` is set
    (`/late_close` with Connection: close), `/204` with 204, anything else at once without reading."""

    def __init__(self, *, half_close: bool = True, stuck: bool = False, app_state: dict | None = None,
                 sock: FakeSock | None = None) -> None:
        self.clock = Clock()
        self.calls: list[str] = []
        self.told: list[str] = []
        self.queued: list[int] = []  # how many requests waited, at each call of the application
        self.body = bytearray()
        self.go: collections.defaultdict[str, asyncio.Event] = collections.defaultdict(asyncio.Event)
        self.wire = Wire(half_close)
        self.wire.stuck = stuck
        self.wire.sock = sock
        config = uvicorn.Config(self._app, interface="asgi3", lifespan="off", log_config=None, proxy_headers=False,
                                **httpguard.http_options(), **wsguard.ws_options())
        config.load()
        self.protocol = config.http_protocol_class(config=config, server_state=ServerState(), app_state=dict(app_state or {}))
        self.wire.protocol = self.protocol
        self.protocol.connection_made(self.wire)

    async def _app(self, scope, receive, send) -> None:
        path = scope["path"]
        self.calls.append(path)
        self.queued.append(len(self.protocol.pipeline))
        if scope["type"] == "websocket":
            await receive()
            await send({"type": "websocket.accept"})
            while (await receive())["type"] != "websocket.disconnect":
                pass
            return
        if path == "/read":
            while True:
                message = await receive()
                self.body += message.get("body", b"")
                if message["type"] == "http.disconnect":
                    return
                if not message["more_body"]:
                    break
        if path.startswith("/late"):
            closing = [(b"connection", b"close")] if path == "/late_close" else []
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2"), *closing]})
            await send({"type": "http.response.body", "body": b"ok"})
            self.told.append((await receive())["type"])
            await self.go[path].wait()
            raise RuntimeError("an application that fails after its answer")
        if path.startswith("/gate"):
            await self.go[path].wait()
        if path.startswith(("/listen", "/fail")):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"x", "more_body": True})
            if path.startswith("/fail"):
                raise RuntimeError("an application that fails in mid-answer")
            await self.go[path].wait()
            while (await receive())["type"] != "http.disconnect":
                pass
            self.told.append(path)
            return
        if path.startswith("/stream"):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"x", "more_body": True})
            await self.go[path].wait()
            await send({"type": "http.response.body", "body": b""})
            return
        status = 204 if path == "/204" else 200
        headers = [] if status == 204 else [(b"content-length", b"2")]
        if path == "/close":
            headers.append((b"connection", b"close"))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": b"" if status == 204 else b"ok"})

    def feed(self, data: bytes) -> None:
        if not self.wire.closing:  # a real transport delivers nothing more then
            self.wire.protocol.data_received(data)

    @property
    def open(self) -> bool:
        return not self.wire.closing and not self.wire.aborts

    async def has_written(self, needle: bytes, times: int = 1) -> None:
        await until(lambda: self.wire.written.count(needle) >= times)
        await settle()

    async def answered(self, times: int = 1) -> None:
        await self.has_written(b"HTTP/1.1 200", times)

    async def cut_after(self, seconds: float) -> None:
        """Still open two seconds before the time is up, aborted just after it."""
        await self.clock.advance(seconds - 2)
        assert self.open, "ended too early"
        await self.clock.advance(3)
        assert self.wire.aborts == 1, "not aborted in time"

    async def finish(self) -> None:
        for event in self.go.values():
            event.set()
        if not self.wire.lost:
            self.wire.abort()
        await settle()


def drive(scenario, **kw) -> None:
    async def go():
        conn = Conn(**kw)
        try:
            await scenario(conn)
        finally:
            await conn.finish()
    run(go())


def request(path: str, method: str = "GET", extra: str = "", body: bytes = b"") -> bytes:
    return f"{method} {path} HTTP/1.1\r\nHost: relay\r\n{extra}\r\n".encode() + body


OWES = request("/early", "POST", "Content-Length: 100\r\n", b"abc")
CHUNKED = "Transfer-Encoding: chunked\r\n"


@pytest.mark.parametrize("stuck", [False, True], ids=["reading_peer", "peer_that_does_not_read"])
def test_a_new_connection_is_aborted_after_30_seconds(stuck, logged):
    async def scenario(conn):
        await conn.cut_after(30)
        assert conn.wire.written == b""

    drive(scenario, stuck=stuck)
    assert said(logged) == []


def test_bytes_do_not_extend_the_time_and_it_counts_from_the_connection():
    async def scenario(conn):
        await conn.clock.advance(20)
        conn.feed(b"GET / HT")  # the first byte comes late: the time of the first request runs since the connection
        await conn.clock.advance(5)
        conn.feed(b"TP/1.1\r\nX-A: ")
        await conn.clock.advance(3)
        conn.feed(b"a")
        assert conn.open
        await conn.clock.advance(3)
        assert conn.wire.aborts == 1 and conn.wire.written == b""

    drive(scenario)


def test_between_requests_the_idle_time_is_5_seconds():
    async def scenario(conn):
        conn.feed(request("/a"))
        await conn.answered()
        await conn.clock.advance(4)
        assert conn.open
        await conn.clock.advance(2)
        assert conn.wire.closing and conn.wire.aborts == 0

    drive(scenario)


@pytest.mark.parametrize("first", [b"G", b"\r\n", b"\n", b"\r"], ids=["a_letter", "crlf", "lf", "cr"])
def test_the_next_request_has_30_seconds_from_its_first_byte(first):
    async def scenario(conn):
        conn.feed(request("/a"))
        await conn.answered()
        await conn.clock.advance(4)
        conn.feed(first)
        await conn.clock.advance(20)
        assert conn.open
        conn.feed(first if first != b"G" else b"E")  # no extension
        await conn.cut_after(10)

    drive(scenario)


@pytest.mark.parametrize("pieces", [0, 3], ids=["nothing_more", "trickling"])
def test_the_rest_has_30_seconds_from_the_answer(pieces, logged):
    async def scenario(conn):
        conn.feed(OWES)
        await conn.answered()
        sent = len(conn.wire.written)
        for _ in range(pieces):
            await conn.clock.advance(9)
            conn.feed(b"a")
            assert conn.open
        await conn.cut_after(30 - 9 * pieces)
        assert len(conn.wire.written) == sent
        logged[:] = [r for r in logged if r.name != "uvicorn.access"]

    drive(scenario)
    assert said(logged) == []


def test_the_rest_time_starts_at_the_answer_not_at_the_request():
    async def scenario(conn):
        conn.feed(request("/gate", "POST", "Content-Length: 100\r\n", b"abc"))
        await conn.clock.advance(100)  # being served: none of these limits applies
        assert conn.open
        conn.go["/gate"].set()
        await conn.answered()
        await conn.cut_after(30)

    drive(scenario)


def test_the_rest_is_aborted_also_when_the_peer_does_not_read():
    async def scenario(conn):
        conn.feed(OWES)
        await conn.answered()
        await conn.cut_after(30)

    drive(scenario, stuck=True)


@pytest.mark.parametrize("framing", ["declared", "chunked"])
def test_a_rest_in_time_ends_the_deadline_and_keep_alive_takes_over(framing):
    extra, first, rest = (("Content-Length: 6\r\n", b"abc", b"def") if framing == "declared" else
                          (CHUNKED, chunk(b"abc"), b"0\r\n\r\n"))

    async def scenario(conn):
        conn.feed(request("/early", "POST", extra, first))
        await conn.answered()
        await conn.clock.advance(20)
        conn.feed(rest)
        await conn.clock.advance(4)
        assert conn.open
        conn.feed(request("/a"))
        await conn.answered(2)
        conn.feed(request("/early", "POST", extra, first))
        await conn.answered(3)
        conn.feed(rest)
        await conn.clock.advance(6)
        assert conn.wire.closing and conn.wire.aborts == 0

    drive(scenario)


def test_a_next_request_behind_the_rest_gets_its_own_headers_time():
    async def scenario(conn):
        conn.feed(request("/early", "POST", "Content-Length: 6\r\n", b"abc"))
        await conn.answered()
        await conn.clock.advance(20)
        conn.feed(b"def" + b"GET /a HT")
        await conn.clock.advance(4)
        conn.feed(b"T")
        await conn.cut_after(26)

    drive(scenario)


def test_an_answer_that_closes_the_connection_is_not_followed_by_an_abort():
    async def scenario(conn):
        conn.feed(request("/close", "POST", "Content-Length: 3\r\n", b"abc"))
        await conn.answered()
        assert conn.wire.closing
        await conn.clock.advance(100)
        assert conn.wire.aborts == 0

    drive(scenario)


# ------------------------------------------------------------------ pipelining

def test_the_next_request_waits_for_a_long_answer_before_its_time_starts():
    async def scenario(conn):
        conn.feed(request("/stream"))
        await conn.has_written(b"\r\nx\r\n")
        await conn.clock.advance(100)
        assert conn.open
        conn.feed(b"GET /a HT")
        await conn.clock.advance(3600)
        assert conn.open, "a long answer was cut"
        conn.go["/stream"].set()
        await conn.has_written(b"0\r\n\r\n")
        await conn.clock.advance(4)
        conn.feed(b"T")
        await conn.cut_after(26)

    drive(scenario)


def test_a_queued_request_is_not_cut_by_the_one_behind_it():
    async def scenario(conn):
        conn.feed(request("/stream1"))
        await conn.has_written(b"\r\nx\r\n")
        conn.feed(request("/stream2") + b"GET /a HT")
        conn.go["/stream1"].set()
        await conn.has_written(b"\r\nx\r\n", 2)
        await conn.clock.advance(3600)
        assert conn.open, "a long answer was cut"
        conn.go["/stream2"].set()
        await conn.has_written(b"0\r\n\r\n", 2)
        await conn.clock.advance(4)
        conn.feed(b"T")
        await conn.cut_after(26)

    drive(scenario)


@pytest.mark.parametrize("path", ["/stream", "/gate"], ids=["answer_under_way", "not_answered_yet"])
def test_headers_over_the_limit_behind_another_answer_end_the_connection_without_431(path, logged):
    async def scenario(conn):
        conn.feed(request(path))
        await settle()
        conn.feed(sized(LIMIT + 3))
        await conn.clock.advance(3)
        assert conn.wire.closing and b" 431 " not in conn.wire.written
        assert conn.calls == [path]

    drive(scenario)
    records = [r for r in logged if r.name != "uvicorn.access"]
    assert said(records) == [abort_line(0)] and records[0].levelno == logging.WARNING


def test_many_connections_ended_without_431_give_one_line_a_minute_and_the_next_counts_the_others(logged, monkeypatch):
    now = [0.0]
    monkeypatch.setattr(httpguard, "time", SimpleNamespace(monotonic=lambda: now[0]))

    async def scenario(conn):
        conn.feed(request("/stream"))
        await settle()
        conn.feed(sized(LIMIT + 3))
        assert conn.wire.aborts == 1

    for at in (1000.0, 1001.0, 1030.0, 1059.0, 1060.0, 1120.0):
        now[0] = at
        drive(scenario)
    assert said([r for r in logged if r.name == "support"]) == [abort_line(0), abort_line(3), abort_line(0)]


# ------------------------------------------------------------------ the 431 and what follows it

@pytest.mark.parametrize("half_close", [True, False], ids=["half_close", "no_half_close"])
def test_after_the_431_input_is_discarded_and_the_connection_aborted_2_seconds_later(half_close, logged):
    async def scenario(conn):
        conn.feed(sized(LIMIT + 3))
        await settle()
        assert_refused(bytes(conn.wire.written))
        assert conn.wire.eof is half_close and conn.open, "the peer gets time to read"
        for data in (b"a" * LIMIT, request("/a"), b"\x00\x01"):
            conn.feed(data)
        await settle()
        assert_refused(bytes(conn.wire.written))
        assert conn.calls == []
        await conn.clock.advance(1)
        assert conn.open
        await conn.clock.advance(2)
        assert conn.wire.aborts == 1

    drive(scenario, half_close=half_close)
    assert said(logged) == []


def test_a_peer_that_closes_after_the_431_is_not_aborted():
    async def scenario(conn):
        conn.feed(sized(LIMIT + 3))
        conn.wire.close()
        await conn.clock.advance(100)
        assert conn.wire.lost and conn.wire.aborts == 0

    drive(scenario)


@pytest.mark.parametrize("piece", [1000, 4096, 10 ** 6], ids=["small_pieces", "pieces", "one_piece"])
def test_an_unfinished_header_line_is_refused_however_it_arrives(piece):
    data = UNFINISHED + b"a" * (LIMIT + 16 * KIB)

    async def scenario(conn):
        for i in range(0, len(data), piece):
            conn.feed(data[i:i + piece])
        await settle()
        assert_refused(bytes(conn.wire.written))
        assert conn.calls == []

    drive(scenario)


def test_an_unfinished_header_line_under_the_limit_is_not_refused():
    async def scenario(conn):
        conn.feed(UNFINISHED + b"a" * (LIMIT - len(UNFINISHED) - 4))
        await settle()
        assert conn.wire.written == b"" and conn.open
        conn.feed(b"\r\n\r\n")
        await conn.answered()

    drive(scenario)


def test_a_large_body_is_not_counted_as_headers():
    body = b"b" * (200 * KIB)

    async def scenario(conn):
        conn.feed(request("/read", "POST", f"Content-Length: {len(body)}\r\n", body))
        await conn.answered()
        assert bytes(conn.body) == body
        conn.feed(request("/a"))
        await conn.answered(2)

    drive(scenario)


# ------------------------------------------------------------------ trailer fields

def test_small_trailers_after_a_large_body_pass():
    body = b"b" * (200 * KIB)

    async def scenario(conn):
        conn.feed(request("/read", "POST", CHUNKED, chunked(body) + b"0\r\nX-Sum: 1\r\n\r\n"))
        await conn.answered()
        assert bytes(conn.body) == body and conn.open
        conn.feed(request("/a"))
        await conn.answered(2)

    drive(scenario)


TRAILERS = {"lines": b"".join(b"X-T%05d: %s\r\n" % (n, b"a" * 89) for n in range(1000)) + b"\r\n",
            "endless_line": b"X-T: " + b"a" * (100 * KIB)}


@pytest.mark.parametrize("piece", [4096, 10 ** 6], ids=["pieces", "one_piece"])
@pytest.mark.parametrize("shape", TRAILERS)
def test_trailers_over_the_limit_end_the_connection(shape, piece):
    data = b"0\r\n" + TRAILERS[shape]

    async def scenario(conn):
        conn.feed(request("/read", "POST", CHUNKED, chunk(b"abc")))
        await settle()
        for i in range(0, len(data), piece):
            conn.feed(data[i:i + piece])
        await conn.clock.advance(3)
        assert conn.wire.closing
        if conn.wire.written:  # an answer only if none had started, and then this one
            assert conn.wire.written.startswith(b"HTTP/1.1 431") and conn.wire.written.count(b"HTTP/1.1 ") == 1

    drive(scenario)


@pytest.mark.parametrize("shape", TRAILERS)
def test_trailers_over_the_limit_after_the_answer_end_the_connection_without_a_second_one(shape):
    data = b"0\r\n" + TRAILERS[shape]

    async def scenario(conn):
        conn.feed(request("/early", "POST", CHUNKED, chunk(b"abc")))
        await conn.answered()
        for i in range(0, len(data), 4096):
            conn.feed(data[i:i + 4096])
        await conn.clock.advance(3)  # at once, not at the end of the time for the rest
        assert conn.wire.closing and conn.wire.written.count(b"HTTP/1.1 ") == 1

    drive(scenario)


# ------------------------------------------------------------------ requests behind a chunked body

LAST_CHUNK = b"0\r\n\r\n"
SLICE = 4096  # of a chunked body, what the parser is fed at once


def open_chunked() -> bytes:
    return request("/read", "POST", CHUNKED, chunk(b"abc"))


def cut_in_blank_line(short: int) -> bytes:
    """The end of a chunked body and a request behind it, of which the first slice lacks the last `short` bytes."""
    return LAST_CHUNK + sized(SLICE - len(LAST_CHUNK) + short, "GET /a HTTP/1.1")


@pytest.mark.parametrize("reads", [1, 2], ids=["one_read", "two_reads"])
@pytest.mark.parametrize("short", [1, 2, 3])
def test_a_blank_line_cut_behind_a_chunked_body_is_found(short, reads):
    data = cut_in_blank_line(short) + sized(LIMIT, "GET /b HTTP/1.1")  # passes only if it is counted from its first byte

    async def scenario(conn):
        conn.feed(open_chunked())
        for piece in [data] if reads == 1 else [data[:SLICE], data[SLICE:]]:
            conn.feed(piece)
        await conn.answered(3)
        assert conn.calls == ["/read", "/a", "/b"] and conn.open

    drive(scenario)


@pytest.mark.parametrize("short", [1, 2, 3])
def test_headers_over_the_limit_after_a_cut_blank_line_end_the_connection(short):
    data = cut_in_blank_line(short) + UNFINISHED + b"a" * (LIMIT + 16 * KIB)

    async def scenario(conn):
        conn.feed(open_chunked())
        conn.feed(data[:SLICE])
        await conn.answered()
        conn.feed(data[SLICE:])
        await settle()
        assert conn.wire.aborts == 1 and b"HTTP/1.1 431" not in conn.wire.written

    drive(scenario)


@pytest.mark.parametrize("size", [LIMIT + 1, LIMIT + 16 * KIB], ids=["one_byte_over", "well_over"])
@pytest.mark.parametrize("first", [100, SLICE - len(LAST_CHUNK)], ids=["a_little_with_the_body", "a_slice_with_the_body"])
def test_headers_over_the_limit_behind_a_chunked_body_are_answered_431(first, size):
    over = sized(size, "GET /b HTTP/1.1")

    async def scenario(conn):
        conn.feed(open_chunked())
        conn.feed(LAST_CHUNK + over[:first])
        await conn.answered()
        conn.feed(over[first:])
        await settle()
        written = bytes(conn.wire.written)
        assert_refused(written[written.index(b"HTTP/1.1 431"):])
        assert conn.calls == ["/read"]

    drive(scenario)


@pytest.mark.parametrize("piece", [SLICE, 10 ** 6], ids=["pieces", "one_piece"])
def test_headers_4_kib_under_the_limit_pass_behind_a_chunked_body(piece):
    data = b"0\r\nX-T: " + b"a" * 4000 + b"\r\n\r\n" + sized(LIMIT - 4 * KIB, "GET /a HTTP/1.1")

    async def scenario(conn):
        conn.feed(open_chunked())
        for i in range(0, len(data), piece):
            conn.feed(data[i:i + piece])
        await conn.answered(2)
        assert conn.calls == ["/read", "/a"] and conn.open

    drive(scenario)


@pytest.mark.parametrize("size, passes", [(LIMIT, True), (LIMIT + 1, False)], ids=["of_the_limit", "over_the_limit"])
def test_a_declared_body_that_began_behind_a_chunked_one_ends_where_it_says(size, passes):
    second = request("/early", "POST", "Content-Length: 4000\r\n", b"x" * 3000)

    async def scenario(conn):
        conn.feed(open_chunked())
        conn.feed(LAST_CHUNK + second)
        await conn.answered(2)
        conn.feed(b"x" * 1000 + sized(size, "GET /b HTTP/1.1"))
        if passes:
            await conn.answered(3)
            assert conn.open
        else:
            await settle()
            written = bytes(conn.wire.written)
            assert_refused(written[written.index(b"HTTP/1.1 431"):])

    drive(scenario)


# ------------------------------------------------------------------ upgrades

@pytest.mark.parametrize("reused", [False, True], ids=["new_connection", "reused_connection"])
def test_no_timer_of_the_http_side_outlives_a_websocket_hand_over(reused, monkeypatch):
    monkeypatch.setattr(wsguard, "PRELOGIN_DEADLINE_S", 100_000.0)

    async def scenario(conn):
        if reused:
            conn.feed(request("/a"))
            await conn.answered()
        conn.feed(upgrade_request())
        await conn.has_written(b"HTTP/1.1 101")
        await conn.clock.advance(3600)
        assert conn.open

    drive(scenario)


def test_an_upgrade_request_of_the_limit_is_handed_over():
    async def scenario(conn):
        conn.feed(_request_of(LIMIT))
        await conn.has_written(b"HTTP/1.1 101")
        assert conn.open and b" 431 " not in conn.wire.written

    drive(scenario)


def test_bytes_behind_an_upgrade_request_in_the_same_piece_are_ignored():
    async def scenario(conn):
        conn.feed(upgrade_request() + b"z" * (100 * KIB))
        await conn.has_written(b"HTTP/1.1 101")
        assert conn.open and conn.wire.written.count(b"HTTP/1.1 ") == 1

    drive(scenario)


def test_an_upgrade_request_over_the_limit_is_answered_431():
    async def scenario(conn):
        conn.feed(upgrade_request(headers={f"X-Pad-{i:02d}": "a" * 4000 for i in range(17)}))
        await settle()
        assert_refused(bytes(conn.wire.written))
        assert conn.calls == []

    drive(scenario)


def test_after_another_upgrade_the_connection_is_closed_with_the_answer():
    async def scenario(conn):
        conn.feed(request("/a", extra="Connection: Upgrade\r\nUpgrade: h2c\r\n"))
        await conn.answered()
        assert conn.wire.closing
        conn.feed(b"\r\n")
        await conn.clock.advance(40)
        assert conn.wire.aborts == 0 and conn.calls == ["/a"]

    drive(scenario)


# ------------------------------------------------------------------ as before

@pytest.mark.parametrize("first", [request("/a", "HEAD"), request("/204")], ids=["head", "no_content"])
def test_the_connection_then_idles_by_the_keep_alive_time(first):
    async def scenario(conn):
        conn.feed(first)
        await conn.has_written(b"HTTP/1.1 20")
        await conn.clock.advance(4)
        assert conn.open
        await conn.clock.advance(2)
        assert conn.wire.closing and conn.wire.aborts == 0

    drive(scenario)


def test_expect_100_continue_waits_for_the_body_without_these_limits():
    async def scenario(conn):
        conn.feed(request("/read", "POST", "Content-Length: 3\r\nExpect: 100-continue\r\n"))
        await conn.has_written(b"HTTP/1.1 100 Continue")
        await conn.clock.advance(100)
        assert conn.open
        conn.feed(b"abc")
        await conn.answered()
        await conn.clock.advance(6)
        assert conn.wire.closing and conn.wire.aborts == 0

    drive(scenario)


def _parse_error(conn: Conn) -> None:
    conn.feed(b"\x00\x01 not a request\r\n\r\n")
    assert conn.wire.written.startswith(b"HTTP/1.1 400")


def _shutdown(conn: Conn) -> None:
    conn.feed(UNFINISHED)
    conn.protocol.shutdown()
    assert conn.wire.closing


def _lost(conn: Conn) -> None:
    conn.feed(UNFINISHED)
    conn.wire.close()


@pytest.mark.parametrize("end", [_parse_error, _shutdown, _lost], ids=["parse_error", "shutdown", "lost"])
def test_nothing_fires_after_the_connection_is_gone(end, logged):
    async def scenario(conn):
        end(conn)
        await settle()
        logged.clear()
        await conn.clock.advance(100)
        assert conn.wire.lost and conn.wire.aborts == 0

    drive(scenario)
    assert said(logged) == []


def test_nothing_fires_after_a_connection_is_lost_while_the_rest_is_due():
    async def scenario(conn):
        conn.feed(OWES)
        await conn.answered()
        conn.wire.close()
        await conn.clock.advance(100)
        assert conn.wire.lost and conn.wire.aborts == 0

    drive(scenario)


# ------------------------------------------------------------------ the check at start

def test_the_check_passes_and_logs_nothing(logged, monkeypatch):
    # as at start, where the check comes before uvicorn.Config: that configures logging, which enables the check's quiet
    # logger again, and another test of this process may have done so
    monkeypatch.setattr(wsguard._QUIET, "disabled", True)
    httpguard.self_check()
    # websockets writes one DEBUG line from its constructor, before the check can swap the logger
    assert said([r for r in logged if r.levelno >= logging.INFO]) == []


def test_the_check_passes_inside_a_running_loop():
    async def go():
        httpguard.self_check()
    run(go())


def _no_deadline(monkeypatch):
    monkeypatch.setattr(httpguard.RelayHttpProtocol, "connection_made", HttpToolsProtocol.connection_made)


def _no_counting(monkeypatch):
    monkeypatch.setattr(httpguard.RelayHttpProtocol, "data_received", HttpToolsProtocol.data_received)


def _limit_too_small(monkeypatch):
    monkeypatch.setattr(httpguard, "MAX_HEADERS", KIB)


def _limit_too_large(monkeypatch):
    monkeypatch.setattr(httpguard, "MAX_HEADERS", 16 * 1024 * KIB)


def _no_keep_alive(monkeypatch):
    """A uvicorn that no longer arms the idle timer after an answer."""
    def on_response_complete(self):
        self.server_state.total_requests += 1
        if not self.transport.is_closing():
            self.flow.resume_reading()

    monkeypatch.setattr(HttpToolsProtocol, "on_response_complete", on_response_complete)


def _no_upgrade_rule(monkeypatch):
    """The relay hears of no upgrade but the one that is taken, and so reads on after any other one, as uvicorn does."""
    class OnlyTaken(httptools.HttpRequestParser):
        def __init__(self, protocol):
            super().__init__(protocol)
            self.protocol = protocol

        def should_upgrade(self):
            return super().should_upgrade() and self.protocol._should_upgrade()

    monkeypatch.setattr(httptools, "HttpRequestParser", OnlyTaken)


def _no_look(monkeypatch):
    monkeypatch.setattr(httpguard.RelayHttpProtocol, "_look", lambda self: None)


def _wrong_credit(monkeypatch):
    monkeypatch.setattr(httpguard, "ANSWER_CREDIT_S", 6000.0)


def _no_pause(monkeypatch):
    monkeypatch.setattr(httpguard._Flow, "resume_reading", FlowControl.resume_reading)


def _takes_any_upgrade(monkeypatch):
    monkeypatch.setattr(httpguard.RelayHttpProtocol, "_should_upgrade", HttpToolsProtocol._should_upgrade)


def _no_linger(monkeypatch):
    monkeypatch.setattr(httpguard.RelayHttpProtocol, "_body_is_due", lambda self: False)


BROKEN = [_no_deadline, _no_counting, _limit_too_small, _limit_too_large, _no_keep_alive, _no_upgrade_rule,
          _no_look, _wrong_credit, _no_pause, _takes_any_upgrade, _no_linger]
WHY = {_no_upgrade_rule: "upgrade that is not taken", _no_look: "a peer that does not read uses up no time",
       _wrong_credit: "a peer that does not read uses up no time", _no_pause: "requests sent ahead are read on",
       _takes_any_upgrade: "an upgrade behind an unfinished answer is handed over",
       _no_linger: "closed at once with the answer"}


@pytest.mark.parametrize("breaking", BROKEN, ids=[f.__name__.strip("_") for f in BROKEN])
def test_the_check_fails_when_a_limit_is_not_honoured(breaking, monkeypatch):
    breaking(monkeypatch)
    with pytest.raises(wsguard.LimitCheckError, match=WHY.get(breaking)):
        httpguard.self_check()


def test_the_check_says_what_does_not_hold(monkeypatch):
    said_by = []
    for breaking in (_no_deadline, _limit_too_large):
        with monkeypatch.context() as patched:
            breaking(patched)
            with pytest.raises(wsguard.LimitCheckError) as failed:
                httpguard.self_check()
            said_by.append(str(failed.value))
    assert said_by[0] and said_by[1] and said_by[0] != said_by[1], said_by


def test_no_configuration_and_no_start_when_the_check_fails(monkeypatch, capsys):
    _no_deadline(monkeypatch)
    started = []
    monkeypatch.setattr(uvicorn.Server, "run", lambda self, *a, **kw: started.append(1))
    with pytest.raises(wsguard.LimitCheckError):
        cli.server_config("it_support.app:app")
    with pytest.raises(SystemExit) as ex:
        cli.main(["serve"])
    assert ex.value.code == 1 and not started
    assert "error:" in capsys.readouterr().err


# ------------------------------------------------------------------ upgrade requests with a body

WEBSOCKET = ("Upgrade: websocket\r\nConnection: Upgrade\r\n"
             "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n")
H2C = "Connection: Upgrade, HTTP2-Settings\r\nUpgrade: h2c\r\nHTTP2-Settings: AAMAAABk\r\n"


@pytest.mark.parametrize("extra, start_of_body", [("Content-Length: 100\r\n", b""), ("Content-Length: 100\r\n", b"abc"),
                                                  (CHUNKED, b""), (CHUNKED, chunk(b"abc"))],
                         ids=["declared", "declared_begun", "chunked", "chunked_begun"])
@pytest.mark.parametrize("reused", [False, True], ids=["new", "reused"])
def test_a_websocket_upgrade_that_announces_a_body_is_closed_at_once(reused, extra, start_of_body):
    async def scenario(conn):
        if reused:
            conn.feed(request("/a"))
            await conn.answered()
        written = bytes(conn.wire.written)
        conn.feed(request("/tunnel", extra=WEBSOCKET + extra, body=start_of_body))
        assert conn.wire.aborts == 1 and conn.wire.written == written
        await conn.clock.advance(60)  # no timer is left behind
        assert conn.wire.aborts == 1
        assert conn.calls == (["/a"] if reused else [])

    drive(scenario)


def test_a_websocket_upgrade_that_also_says_keep_alive_is_handed_over():
    extra = WEBSOCKET.replace("Connection: Upgrade", "Connection: keep-alive, Upgrade")

    async def scenario(conn):
        conn.feed(request("/tunnel", extra=extra))
        await conn.has_written(b"HTTP/1.1 101")
        conn.feed(frame(PING, b"still"))  # what follows still reaches the WebSocket side
        await conn.has_written(b"still")
        assert conn.open and conn.wire.written.count(b"HTTP/1.1 ") == 1

    drive(scenario)


@pytest.mark.parametrize("extra", ["", "Connection: keep-alive\r\n", "Upgrade: h2c\r\n", "Connection: Upgrade\r\n"],
                         ids=["plain", "keep_alive", "upgrade_header_alone", "connection_upgrade_alone"])
def test_a_request_that_asks_for_no_upgrade_keeps_the_connection_and_its_body(extra):
    async def scenario(conn):
        conn.feed(request("/read", "POST", extra + "Content-Length: 3\r\n"))
        conn.feed(b"abc")
        conn.feed(request("/a"))  # pipelined
        await conn.answered(2)
        assert bytes(conn.body) == b"abc" and conn.open
        conn.feed(request("/b"))
        await conn.answered(3)
        assert conn.open and conn.calls == ["/read", "/a", "/b"]

    drive(scenario)


# ------------------------------------------------------------------ upgrade requests the relay does not take

INNER = request("/inner")
TWICE = "Upgrade: websocket\r\nConnection: Upgrade\r\nConnection: keep-alive\r\n"  # the last header says no upgrade
MORE_THAN_WEBSOCKET = "Connection: Upgrade\r\nUpgrade: websocket, x\r\n"
LATER = {"request": [INNER], "json_body": [b'{"jsonrpc":"2.0","id":1,"method":"ping"}'],
         "not_http": [b"\x00\x01 not a request\r\n\r\n"], "small_pieces": [bytes([byte]) for byte in INNER * 3],
         "over_the_header_limit": [b"a" * (LIMIT + 16 * KIB)]}
AHEAD = [("/gate", b"\r\n\r\nok"), ("/stream", b"\r\n0\r\n\r\n")]  # a path and how its answer ends
AHEAD_IDS = ["unfinished_answer", "streaming_answer"]


def declared_body(framing: str) -> tuple[str, bytes]:
    """The header that announces a body, and the body: a whole request."""
    if framing == "declared":
        return f"Content-Length: {len(INNER)}\r\n", INNER
    return CHUNKED, chunk(INNER) + LAST_CHUNK


def assert_closing_400(raw: bytes, *, head: bool = False) -> None:
    """`raw` is the relay's own 400 answer, which says the connection closes, and nothing else. `head`: the request was HEAD."""
    assert raw.startswith(b"HTTP/1.1 400 "), raw[:300]
    assert raw.count(b"HTTP/1.1 ") == 1, raw[:600]
    top, _, body = raw.partition(b"\r\n\r\n")
    lines = top.lower().split(b"\r\n")
    assert b"connection: close" in lines and b"content-type: application/json" in lines, lines
    assert body == (b"" if head else b'{"error":"upgrade_with_body"}'), raw[:600]


async def under_way(conn: Conn, path: str) -> None:
    """The application has the request; a `/stream...` answer has begun."""
    if path.startswith("/stream"):
        await conn.has_written(b"\r\nx\r\n")
    else:
        await settle()


@pytest.mark.parametrize("when", ["same_read", "later_read"])
@pytest.mark.parametrize("framing", ["declared", "chunked"])
@pytest.mark.parametrize("reused", [False, True], ids=["new", "reused"])
def test_an_upgrade_that_is_not_taken_with_a_declared_body_is_answered_400(reused, framing, when):
    extra, body = declared_body(framing)
    head = request("/read", "POST", H2C + extra)

    async def scenario(conn):
        if reused:
            conn.feed(request("/a"))
            await conn.answered()
        before = len(conn.wire.written)
        for data in [head + body] if when == "same_read" else [head, body]:
            conn.feed(data)  # nothing is awaited in between: the answer is still pending
        await conn.has_written(b"HTTP/1.1 ", 2 if reused else 1)
        assert_closing_400(bytes(conn.wire.written[before:]))
        assert conn.wire.closing and conn.wire.aborts == 0
        assert conn.calls == (["/a"] if reused else [])

    drive(scenario)


@pytest.mark.parametrize("when", ["same_read", "later_read"])
@pytest.mark.parametrize("framing", ["declared", "chunked"])
@pytest.mark.parametrize("first, end", AHEAD, ids=AHEAD_IDS)
def test_the_400_comes_after_the_whole_answer_ahead_of_it(first, end, framing, when):
    extra, body = declared_body(framing)
    head = request("/read", "POST", H2C + extra)

    async def scenario(conn):
        conn.feed(request(first))
        await under_way(conn, first)
        for data in [head + body] if when == "same_read" else [head, body]:
            conn.feed(data)
        conn.feed(INNER)
        await settle()
        assert conn.open and b"HTTP/1.1 400" not in conn.wire.written
        assert len(conn.protocol.pipeline) == 1
        conn.go[first].set()
        await conn.has_written(b"HTTP/1.1 ", 2)
        written = bytes(conn.wire.written)
        at = written.index(b"HTTP/1.1 ", 1)
        assert written.startswith(b"HTTP/1.1 200") and written[:at].endswith(end), written
        assert_closing_400(written[at:])
        assert conn.wire.closing and conn.calls == [first]

    drive(scenario)


@pytest.mark.parametrize("method, extra, framing", [
    ("CONNECT", "", "declared"), ("CONNECT", "", "chunked"), ("POST", TWICE, "declared"), ("POST", TWICE, "chunked"),
    ("POST", MORE_THAN_WEBSOCKET, "declared"), ("POST", MORE_THAN_WEBSOCKET, "chunked"), ("POST", H2C, "gzip")],
    ids=["connect_declared", "connect_chunked", "connection_twice_declared", "connection_twice_chunked",
         "websocket_and_more_declared", "websocket_and_more_chunked", "transfer_encoding_not_chunked"])
def test_other_forms_with_a_declared_body_are_answered_400(method, extra, framing):
    length, body = ("Transfer-Encoding: gzip\r\n", INNER) if framing == "gzip" else declared_body(framing)

    async def scenario(conn):
        conn.feed(request("/read", method, extra + length))
        conn.feed(body)
        await conn.has_written(b"HTTP/1.1 ")
        assert_closing_400(bytes(conn.wire.written))
        assert conn.wire.closing and conn.calls == []

    drive(scenario)


def test_no_100_continue_comes_ahead_of_the_400():
    async def scenario(conn):
        conn.feed(request("/read", "POST", H2C + "Content-Length: 3\r\nExpect: 100-continue\r\n"))
        await conn.has_written(b"HTTP/1.1 ")
        assert_closing_400(bytes(conn.wire.written))
        assert conn.wire.closing and conn.calls == []

    drive(scenario)


@pytest.mark.parametrize("later", LATER)
@pytest.mark.parametrize("path, end", AHEAD, ids=["not_answered_yet", "answer_under_way"])
@pytest.mark.parametrize("reused", [False, True], ids=["new", "reused"])
def test_after_an_upgrade_that_is_not_taken_nothing_more_is_read(reused, path, end, later):
    async def scenario(conn):
        if reused:
            conn.feed(request("/a"))
            await conn.answered()
        before = len(conn.wire.written)
        conn.feed(request(path, extra=H2C))
        await under_way(conn, path)
        for piece in LATER[later]:
            conn.feed(piece)
        await conn.clock.advance(3600)  # a long answer runs to its end
        assert conn.open and not conn.protocol.pipeline
        conn.go[path].set()
        await settle()
        answer = bytes(conn.wire.written[before:])
        assert answer.startswith(b"HTTP/1.1 200") and answer.count(b"HTTP/1.1 ") == 1 and answer.endswith(end), answer
        assert conn.wire.closing and conn.wire.aborts == 0
        assert conn.calls == (["/a"] if reused else []) + [path]

    drive(scenario)


@pytest.mark.parametrize("later", LATER)
@pytest.mark.parametrize("first, end", AHEAD, ids=AHEAD_IDS)
def test_behind_another_answer_nothing_after_that_request_is_read(first, end, later):
    async def scenario(conn):
        conn.feed(request(first))
        await under_way(conn, first)
        conn.feed(request("/a", extra=H2C))
        for piece in LATER[later]:
            conn.feed(piece)
        await settle()
        assert conn.open and len(conn.protocol.pipeline) == 1
        assert not conn.wire.paused, "what comes in would not be read while the answer ahead is unfinished"
        conn.go[first].set()
        await conn.has_written(b"HTTP/1.1 ", 2)
        written = bytes(conn.wire.written)
        at = written.index(b"HTTP/1.1 ", 1)
        assert written[:at].endswith(end) and written.count(b"HTTP/1.1 200") == written.count(b"HTTP/1.1 ") == 2, written
        assert written.endswith(b"\r\n\r\nok")
        assert conn.wire.closing and conn.calls == [first, "/a"]

    drive(scenario)


@pytest.mark.parametrize("method, extra", [
    ("GET", TWICE), ("GET", MORE_THAN_WEBSOCKET), ("POST", H2C + "Content-Length: 0\r\n"), ("CONNECT", "")],
    ids=["connection_twice", "websocket_and_more", "content_length_0", "connect"])
def test_other_forms_without_a_body_get_one_answer_and_the_connection_closes(method, extra):
    async def scenario(conn):
        conn.feed(request("/gate", method, extra))
        await settle()
        conn.feed(INNER)
        await settle()
        assert not conn.protocol.pipeline
        conn.go["/gate"].set()
        await conn.has_written(b"HTTP/1.1 ")
        assert conn.wire.written.count(b"HTTP/1.1 ") == 1 and conn.wire.closing
        assert conn.wire.written.startswith(b"HTTP/1.1 200") and conn.calls == ["/gate"]

    drive(scenario)


def test_an_ordinary_pipelined_request_pauses_reading_behind_an_unfinished_answer():
    async def scenario(conn):
        conn.feed(request("/gate"))
        await settle()
        conn.feed(request("/a"))
        assert conn.wire.paused

    drive(scenario)


@pytest.mark.parametrize("declared", [False, True], ids=["no_body", "declared_body"])
@pytest.mark.parametrize("method, version", [("POST", "1.0"), ("HEAD", "1.1")], ids=["http_1_0", "head"])
def test_an_upgrade_that_is_not_taken_in_http_1_0_and_with_head(method, version, declared):
    extra = H2C + (f"Content-Length: {len(INNER)}\r\n" if declared else "")
    data = request("/a", method, extra).replace(b"HTTP/1.1\r\n", f"HTTP/{version}\r\n".encode(), 1)

    async def scenario(conn):
        conn.feed(data + (INNER if declared else b""))
        conn.feed(INNER)
        await conn.has_written(b"HTTP/1.1 ")
        written = bytes(conn.wire.written)
        if declared:
            assert_closing_400(written, head=method == "HEAD")
        else:
            top, _, body = written.partition(b"\r\n\r\n")
            assert top.startswith(b"HTTP/1.1 200") and b"connection: close" in top.lower().split(b"\r\n"), top
            assert body == (b"" if method == "HEAD" else b"ok"), written
        assert conn.wire.closing and conn.calls == ([] if declared else ["/a"])

    drive(scenario)


@pytest.mark.parametrize("pad", ["", f"X-Pad: {'a' * 5000}\r\n"], ids=["within_the_slice", "past_the_slice"])
@pytest.mark.parametrize("declared", [False, True], ids=["no_body", "declared_body"])
def test_an_upgrade_that_is_not_taken_and_begins_where_a_chunked_body_ends(declared, pad):
    sent = b"x" * 5000  # more than one slice: the body ends in a later one, and the next request begins there
    extra = H2C + pad + (f"Content-Length: {len(INNER)}\r\n" if declared else "")
    data = (request("/read", "POST", CHUNKED) + chunk(sent) + LAST_CHUNK + request("/a", extra=extra)
            + (INNER if declared else b"") + INNER)

    async def scenario(conn):
        conn.feed(data)
        await conn.has_written(b"HTTP/1.1 ", 2)
        written = bytes(conn.wire.written)
        at = written.index(b"HTTP/1.1 ", 1)
        assert written.startswith(b"HTTP/1.1 200") and bytes(conn.body) == sent
        if declared:
            assert_closing_400(written[at:])
        else:
            assert written[at:].startswith(b"HTTP/1.1 200") and written.count(b"HTTP/1.1 ") == 2, written
        assert conn.wire.closing and conn.wire.aborts == 0
        assert conn.calls == (["/read"] if declared else ["/read", "/a"])

    drive(scenario)


@pytest.mark.parametrize("extra, status", [(H2C, 200), (H2C + f"Content-Length: {len(HEALTH)}\r\n", 400)],
                         ids=["no_body", "declared_body"])
def test_over_tcp_nothing_is_read_after_an_upgrade_that_is_not_taken(env, extra, status):
    async def go():
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, request("/healthz", extra=extra))
            top = (await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)).lower()
            assert top.startswith(b"http/1.1 %d " % status), top
            if status == 400:
                assert b"\r\nconnection: close\r\n" in top, top
            await send_bytes(writer, HEALTH)  # in a read of its own
            start = now()
            assert b"HTTP/1.1 " not in await to_the_end(reader)
            assert now() - start < 4, "closed by the idle time, not with the answer"
    run(go())


# ------------------------------------------------------------------ the check at start: the kernel's numbers

def test_the_check_finds_the_kernel_numbers(monkeypatch):
    monkeypatch.setattr(httpguard, "_kernel_ok", False)
    httpguard.self_check()
    assert httpguard._kernel_ok is True


def _no_tcp_info(monkeypatch):
    monkeypatch.setattr(httpguard, "_TCP_INFO", None)


def _short_tcp_info(monkeypatch):
    monkeypatch.setattr(httpguard, "_TCP_INFO", socket.TCP_NODELAY)  # an option whose answer has 4 bytes


def _zero_tcp_info(monkeypatch):
    monkeypatch.setattr(httpguard, "_kernel_count", lambda sock: (0, 0))


@pytest.mark.parametrize("without", [_no_tcp_info, _short_tcp_info, _zero_tcp_info], ids=["none", "short", "zero_filled"])
def test_the_check_passes_without_tcp_info(without, monkeypatch):
    monkeypatch.setattr(httpguard, "_kernel_ok", True)  # and puts it back after the test
    without(monkeypatch)
    httpguard.self_check()
    assert httpguard._kernel_ok is False


# ------------------------------------------------------------------ the time for data not acknowledged, on the moved clock

MIB = 1024 * KIB
SOURCES = ["kernel", "write_buffer"]


class Peer:
    """The client's side as the test says it: how much of what was written it has acknowledged and how much waits for it. The
    relay hears it from the kernel (`_kernel_count`, replaced here) or from the transport's write buffer."""

    def __init__(self, monkeypatch, source: str = "write_buffer") -> None:
        self.kernel = source == "kernel"
        self.acked = self.unacked = self.looks = 0
        self.fault = None  # in place of the numbers
        self.sock = FakeSock() if self.kernel else None
        self.wire: Wire | None = None
        if self.kernel:
            monkeypatch.setattr(httpguard, "_kernel_ok", True)
            monkeypatch.setattr(httpguard, "_kernel_count", self._count)

    def _count(self, sock):
        self.looks += 1
        return (self.acked, self.unacked) if self.fault is None else self.fault(sock)

    def hold(self, size: int) -> None:
        """`size` bytes wait for the client."""
        if self.kernel:
            self.unacked = size
        else:
            self.wire.unsent = size

    def send(self, size: int) -> None:
        self.hold((self.unacked if self.kernel else self.wire.unsent) + size)

    def take(self, size: int) -> None:
        """The client acknowledges `size` of the bytes that wait."""
        if self.kernel:
            self.acked += size
            self.unacked -= size
        else:
            self.wire.unsent -= size

    def drive(self, scenario, **kw) -> None:
        async def wired(conn):
            self.wire = conn.wire
            await scenario(conn)
        drive(wired, sock=self.sock, **kw)


def credit(conn: Conn) -> float:
    return conn.protocol._credit


def about(seconds: float):
    """The moved clock also runs on by itself: what a slow runner adds."""
    return pytest.approx(seconds, abs=8)


async def streaming(conn: Conn, peer: Peer, waiting: int) -> None:
    """A long answer is under way with `waiting` bytes not acknowledged, and the relay has looked once."""
    peer.hold(waiting)
    conn.feed(request("/stream"))
    await conn.has_written(b"\r\nx\r\n")
    await conn.clock.advance(5)


async def runs_out_in(conn: Conn, seconds: float) -> None:
    await conn.clock.advance(seconds - 8)
    assert conn.wire.aborts == 0, "ended too early"
    await conn.clock.advance(10)
    assert conn.wire.aborts == 1, "not aborted in time"


@pytest.mark.parametrize("source", SOURCES)
def test_an_answer_nobody_reads_is_aborted_after_600_seconds(source, monkeypatch):
    peer = Peer(monkeypatch, source)

    async def scenario(conn):
        await streaming(conn, peer, MIB)
        await conn.clock.advance(590)
        assert conn.wire.aborts == 0, "ended too early"
        await conn.clock.advance(11)
        assert conn.wire.aborts == 1, "not aborted in time"

    peer.drive(scenario)


@pytest.mark.parametrize("source", SOURCES)
def test_reading_buys_time_at_2_kib_a_second(source, monkeypatch):
    peer = Peer(monkeypatch, source)

    async def scenario(conn):
        await streaming(conn, peer, 10 * MIB)
        await conn.clock.advance(400)
        assert credit(conn) == about(200)
        peer.take(200 * KIB)
        await conn.clock.advance(5)
        assert credit(conn) == about(295)  # 100 s bought and 5 s gone: more still waits
        await runs_out_in(conn, 295)

    peer.drive(scenario)


@pytest.mark.parametrize("source", SOURCES)
def test_the_time_never_exceeds_600_seconds(source, monkeypatch):
    peer = Peer(monkeypatch, source)

    async def scenario(conn):
        await streaming(conn, peer, 200 * MIB)
        peer.take(100 * MIB)
        await conn.clock.advance(5)
        assert credit(conn) == 600
        await runs_out_in(conn, 600)

    peer.drive(scenario)


def test_an_idle_stream_keeps_its_time(monkeypatch):
    peer = Peer(monkeypatch, "kernel")

    async def scenario(conn):
        await streaming(conn, peer, 20)
        for _ in range(24 * 3600 // 5):  # at every look a ping is on its way, and the one before it has arrived
            peer.take(20)
            peer.send(20)
            await conn.clock.advance(5)
        assert conn.open and credit(conn) == 600
        assert peer.looks > 24 * 3600 // 10, "the stream was not looked at"

    peer.drive(scenario)


@pytest.mark.parametrize("source", SOURCES)
def test_time_lost_in_a_stall_comes_back_while_nothing_waits(source, monkeypatch):
    peer = Peer(monkeypatch, source)

    async def scenario(conn):
        await streaming(conn, peer, 20 * KIB)
        await conn.clock.advance(400)
        assert credit(conn) == about(200)
        peer.take(20 * KIB)  # the stall is over: the client has all that was sent
        await conn.clock.advance(5)
        assert credit(conn) == about(215)  # 10 s bought, and these 5 s back
        await conn.clock.advance(100)
        assert credit(conn) == about(315)

    peer.drive(scenario)


@pytest.mark.parametrize("source", SOURCES)
def test_idle_time_between_requests_gives_time_back(source, monkeypatch):
    peer = Peer(monkeypatch, source)

    async def scenario(conn):
        conn.protocol.timeout_keep_alive = 100_000  # the idle connection stays
        peer.hold(20 * KIB)
        conn.feed(request("/gate"))
        await settle()
        assert conn.protocol._look_timer is not None, "an answer is not watched"
        await conn.clock.advance(5)
        await conn.clock.advance(400)
        assert credit(conn) == about(200)
        peer.take(20 * KIB)
        conn.go["/gate"].set()
        await conn.answered()
        await conn.clock.advance(5)
        assert credit(conn) == about(215)
        assert conn.protocol._look_timer is None and conn.open, "an idle connection is still looked at"
        await conn.clock.advance(100)
        conn.feed(request("/gate2"))
        await settle()
        await conn.clock.advance(5)
        assert credit(conn) == about(320)

    peer.drive(scenario)


async def _closed_by_the_answer(conn: Conn) -> None:
    conn.feed(request("/close"))
    await conn.answered()


async def _closed_by_the_keep_alive_time(conn: Conn) -> None:
    conn.feed(request("/a"))
    await conn.answered()
    await conn.clock.advance(6)


async def _closed_by_a_400(conn: Conn) -> None:
    conn.feed(request("/a"))
    await conn.answered()
    conn.feed(b"\x00\x01 not a request\r\n\r\n")
    assert b"HTTP/1.1 400" in conn.wire.written


async def _closed_by_an_error_of_the_application(conn: Conn) -> None:
    conn.feed(request("/fail"))
    await conn.has_written(b"\r\nx\r\n")


async def _closed_by_shutdown(conn: Conn) -> None:
    conn.feed(request("/a"))
    await conn.answered()
    conn.protocol.shutdown()


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("close", [_closed_by_the_answer, _closed_by_the_keep_alive_time, _closed_by_a_400,
                                   _closed_by_an_error_of_the_application, _closed_by_shutdown],
                         ids=["connection_close", "keep_alive_time", "400", "application_error", "shutdown"])
def test_the_rule_goes_on_while_the_connection_closes(close, source, monkeypatch):
    peer = Peer(monkeypatch, source)

    async def scenario(conn):
        peer.hold(MIB)
        await close(conn)
        await settle()
        assert conn.wire.closing and not conn.wire.lost and conn.wire.aborts == 0
        await conn.clock.advance(6)  # the first look at the latest
        await conn.clock.advance(580)
        assert conn.wire.aborts == 0, "ended too early"
        await conn.clock.advance(30)
        assert conn.wire.aborts == 1 and conn.wire.lost, "not aborted in time"

    peer.drive(scenario, stuck=True)


def test_a_400_written_after_the_looks_stopped_is_timed_too(monkeypatch):
    """Without the kernel's numbers: the answer has left the write buffer and the looks have stopped; the 400 stays in it."""
    peer = Peer(monkeypatch)

    async def scenario(conn):
        conn.protocol.timeout_keep_alive = 100_000  # the idle connection stays
        conn.feed(request("/a"))
        await conn.answered()
        await conn.clock.advance(5)
        assert conn.protocol._look_timer is None, "an idle connection is still looked at"
        peer.hold(100)  # what stays of the 400
        conn.feed(b"\x00\x01 not a request\r\n\r\n")
        assert b"HTTP/1.1 400" in conn.wire.written
        assert conn.wire.closing and not conn.wire.lost and conn.wire.aborts == 0
        await conn.clock.advance(5)  # the first look
        await runs_out_in(conn, 600)

    peer.drive(scenario, stuck=True)


async def _lost_in_mid_answer(conn: Conn) -> None:
    conn.feed(request("/stream"))
    await conn.has_written(b"\r\nx\r\n")
    assert conn.protocol._look_timer is not None
    conn.wire.close()
    await settle()


async def _handed_to_websocket(conn: Conn) -> None:
    conn.feed(request("/a"))
    await conn.answered()
    assert conn.protocol._look_timer is not None
    conn.feed(upgrade_request())
    await conn.has_written(b"HTTP/1.1 101")


async def _refused_for_its_headers(conn: Conn) -> None:
    conn.feed(request("/a"))
    await conn.answered()
    assert conn.protocol._look_timer is not None
    conn.feed(sized(LIMIT + 3))
    await settle()
    assert b"HTTP/1.1 431" in conn.wire.written


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("end", [_lost_in_mid_answer, _handed_to_websocket, _refused_for_its_headers],
                         ids=["lost", "websocket", "431"])
def test_no_look_after_the_end(end, source, monkeypatch):
    monkeypatch.setattr(wsguard, "PRELOGIN_DEADLINE_S", 100_000.0)
    peer = Peer(monkeypatch, source)

    async def scenario(conn):
        peer.hold(MIB)
        await end(conn)
        assert conn.protocol._look_timer is None
        if end is _refused_for_its_headers:  # its 2 s stay
            await conn.clock.advance(1)
            assert conn.wire.aborts == 0
            await conn.clock.advance(2)
            assert conn.wire.aborts == 1
        aborts = conn.wire.aborts
        await conn.clock.advance(3600)
        assert conn.wire.aborts == aborts

    peer.drive(scenario)


def _raising(error: Exception):
    def fault(sock):
        raise error
    return fault


@pytest.mark.parametrize("failure", ["os_error", "struct_error", "short_answer"])
def test_a_failing_kernel_count_switches_to_the_write_buffer(failure, logged, monkeypatch):
    real = httpguard._kernel_count
    peer = Peer(monkeypatch, "kernel")

    async def scenario(conn):
        peer.acked = 5_000_000  # a connection long in use: the counter is far from zero
        conn.wire.unsent = 64 * KIB
        await streaming(conn, peer, MIB)
        await conn.clock.advance(300)
        assert credit(conn) == about(300)
        if failure == "short_answer":
            peer.sock.answer = bytes(64)  # the real function on a kernel that knows less
            peer.fault = real
        else:
            peer.fault = _raising(OSError("gone") if failure == "os_error" else struct.error("short"))
        await conn.clock.advance(5)
        assert conn.protocol._sock is None
        assert conn.wire.aborts == 0 and credit(conn) == about(295), "the time jumped"
        await runs_out_in(conn, 295)

    peer.drive(scenario)
    assert said([r for r in logged if r.levelno >= logging.ERROR]) == []


def test_without_the_kernel_a_buffer_that_empties_and_fills_counts_as_progress(monkeypatch):
    peer = Peer(monkeypatch)

    async def scenario(conn):
        await streaming(conn, peer, 16 * KIB)
        for _ in range(10):  # the buffer has the same size at every look, and has been filled and emptied in between
            conn.wire.unsent = MIB
            conn.protocol.pause_writing()
            conn.wire.unsent = 16 * KIB
            conn.protocol.resume_writing()
            await conn.clock.advance(100)
        assert conn.wire.aborts == 0 and credit(conn) == 600

    peer.drive(scenario)


# ------------------------------------------------------------------ a close while the rest of a body is still to come

DUE = request("/close", "POST", "Content-Length: 100\r\n", b"abc")  # answered at once with close, 97 bytes to come
NO_CYCLE = b"POST http://[ HTTP/1.1\r\nHost: relay\r\nContent-Length: 100\r\n\r\n"  # a 400 before any request is served
EARLY = {"declared": DUE,
         "chunked": request("/close", "POST", CHUNKED, chunk(b"abc")),
         "expect_100_no_body": request("/close", "POST", "Content-Length: 100\r\nExpect: 100-continue\r\n"),
         "http_1_0": b"POST /a HTTP/1.0\r\nHost: relay\r\nContent-Length: 100\r\n\r\nabc"}
# each of these closes with nothing to wait for
PLAIN = {"answer_that_breaks_off": request("/fail", "POST", "Content-Length: 100\r\n", b"abc"),
         "whole_declared_body": request("/close", "POST", "Content-Length: 3\r\n", b"abc"),
         "whole_chunked_body": request("/close", "POST", CHUNKED, chunk(b"abc") + b"0\r\n\r\n"),
         "length_0": request("/close", "POST", "Content-Length: 0\r\n"),
         "request_queued_behind": request("/close") + request("/read", "POST", "Content-Length: 100\r\n", b"abc"),
         "upgrade_with_body": request("/read", "POST", "Connection: Upgrade\r\nUpgrade: h2c\r\nContent-Length: 100\r\n")}


async def ended_2_seconds_later(conn: Conn) -> None:
    """The connection has just begun to wait: open after one second, aborted after three."""
    assert conn.open, "closed at once with the answer"
    await conn.clock.advance(1)
    assert conn.open, "ended too early"
    await conn.clock.advance(2)
    assert conn.wire.aborts == 1, "not aborted in time"


@pytest.mark.parametrize("half_close", [True, False], ids=["half_close", "no_half_close"])
@pytest.mark.parametrize("case", EARLY)
def test_an_early_answer_with_close_leaves_the_client_2_seconds(case, half_close, logged):
    async def scenario(conn):
        conn.feed(EARLY[case])
        await conn.answered()
        assert conn.wire.written.count(b"HTTP/1.1 ") == 1 and b"connection: close" in conn.wire.written.lower()
        assert conn.wire.eof is half_close
        assert conn.protocol in conn.protocol.connections
        await ended_2_seconds_later(conn)
        await until(lambda: conn.wire.lost)
        assert conn.protocol not in conn.protocol.connections

    drive(scenario, half_close=half_close)
    assert said([r for r in logged if r.name == "support" or r.levelno >= logging.ERROR]) == []


def test_bytes_that_arrive_do_not_extend_the_2_seconds():
    async def scenario(conn):
        conn.feed(request("/close", "POST", "Content-Length: 100000\r\n", b"abc"))
        await conn.answered()
        for _ in range(3):
            await conn.clock.advance(0.4)
            conn.feed(b"x" * 1000)
        assert conn.open and conn.protocol in conn.protocol.connections
        await conn.clock.advance(1.3)
        assert conn.wire.aborts == 1, "not aborted in time"

    drive(scenario)


@pytest.mark.parametrize("framing", ["declared", "chunked"])
def test_after_an_early_answer_nothing_more_is_parsed_or_served(framing):
    data, rest = ((DUE, b"d" * 97) if framing == "declared" else
                  (request("/close", "POST", CHUNKED, chunk(b"abc")), b"0\r\n\r\n"))

    async def scenario(conn):
        conn.feed(data)
        await conn.answered()
        written = bytes(conn.wire.written)
        # the rest of the body with a request behind it, more requests, an upgrade, no HTTP at all
        for later in (rest + request("/a"), request("/b"), upgrade_request(), b"\x00\x01 not a request\r\n\r\n"):
            conn.feed(later)
            await settle()
        assert conn.calls == ["/close"] and bytes(conn.wire.written) == written
        await conn.cut_after(2)

    drive(scenario)


def test_what_still_comes_in_is_read_also_when_reading_was_paused():
    async def scenario(conn):
        conn.feed(request("/gate", "POST", f"Content-Length: {200 * KIB}\r\n", b"x" * (100 * KIB)))
        await settle()
        assert conn.wire.paused
        conn.protocol.shutdown()  # the answer to come closes the connection
        conn.go["/gate"].set()
        await conn.answered()
        assert not conn.wire.paused, "what still comes in is not read"

    drive(scenario)


@pytest.mark.parametrize("how", ["closes", "resets"])
def test_a_client_that_goes_first_ends_the_wait(how):
    async def scenario(conn):
        conn.feed(DUE)
        await conn.answered()
        assert conn.open
        await (_peer_closes if how == "closes" else _peer_resets)(conn)
        await conn.clock.advance(100)
        assert conn.wire.lost and conn.wire.aborts == 0
        assert conn.protocol not in conn.protocol.connections

    drive(scenario)


@pytest.mark.parametrize("source", SOURCES)
def test_the_2_seconds_count_from_when_the_client_has_taken_the_answer(source, monkeypatch):
    peer = Peer(monkeypatch, source)

    async def scenario(conn):
        peer.hold(MIB)
        conn.feed(DUE)
        await conn.answered()
        assert conn.wire.eof and conn.open
        await conn.clock.advance(100)
        assert conn.open, "a slow reader was cut"
        peer.take(MIB // 2)
        await conn.clock.advance(10)
        assert conn.open, "cut before the whole answer was taken"
        peer.take(MIB // 2)
        await conn.clock.advance(httpguard.ANSWER_LOOK_S)  # the next look sees it
        await ended_2_seconds_later(conn)

    peer.drive(scenario)


def test_the_looks_are_close_together_only_in_the_first_5_seconds(monkeypatch):
    peer = Peer(monkeypatch, "kernel")  # it counts the looks

    async def scenario(conn):
        peer.hold(MIB)
        conn.feed(DUE)
        await conn.answered()
        for _ in range(4):
            before = peer.looks
            await conn.clock.advance(0.5)
            assert peer.looks > before, "no look within half a second"
        await conn.clock.advance(10)
        before = peer.looks
        await conn.clock.advance(1)
        assert peer.looks == before, "still looked at every quarter of a second"
        await conn.clock.advance(httpguard.ANSWER_LOOK_S)
        assert peer.looks == before + 1 and conn.open

    peer.drive(scenario)


@pytest.mark.parametrize("source", SOURCES)
@pytest.mark.parametrize("data, status", [(DUE, b"200"), (NO_CYCLE, b"400")], ids=["early_answer", "400_for_a_bad_target"])
def test_an_early_answer_that_is_never_taken_is_ended_by_the_time_credit(data, status, source, logged, monkeypatch):
    peer = Peer(monkeypatch, source)

    async def scenario(conn):
        peer.hold(MIB)
        conn.feed(data)
        await conn.has_written(b"HTTP/1.1 " + status)
        assert conn.wire.eof and conn.open
        await conn.clock.advance(590)
        assert conn.wire.aborts == 0, "ended too early"
        await conn.clock.advance(11)
        assert conn.wire.aborts == 1, "not aborted in time"

    peer.drive(scenario)
    lines = [line for line in said(logged) if line.startswith("support: ")]
    assert len(lines) == 1 and lines[0].startswith("support: http: an answer was not read in time"), lines
    assert said([r for r in logged if r.levelno >= logging.ERROR]) == []


@pytest.mark.parametrize("when", ["during_the_wait", "with_the_rest_due", "before_the_answer", "after_a_431"])
def test_shutdown_leaves_the_client_its_2_seconds(when):
    async def scenario(conn):
        if when == "during_the_wait":
            conn.feed(DUE)
            await conn.answered()
            conn.protocol.shutdown()
        elif when == "with_the_rest_due":  # a kept connection: its 30 seconds for the rest give way to the 2
            conn.feed(OWES)
            await conn.answered()
            assert not conn.wire.eof
            conn.protocol.shutdown()
        elif when == "before_the_answer":
            conn.feed(request("/gate", "POST", "Content-Length: 100\r\n", b"abc"))
            await settle()
            conn.protocol.shutdown()
            conn.go["/gate"].set()
            await conn.answered()
        else:
            conn.feed(sized(LIMIT + 3))
            await settle()
            conn.protocol.shutdown()
        assert conn.wire.eof
        await ended_2_seconds_later(conn)

    drive(scenario)


def test_an_application_that_runs_on_after_its_answer_does_not_change_the_wait():
    async def scenario(conn):
        conn.feed(request("/late_close", "POST", "Content-Length: 100\r\n", b"abc"))
        await conn.answered()
        await until(lambda: conn.told == ["http.disconnect"])
        await conn.clock.advance(1)
        assert conn.open
        conn.go["/late_close"].set()  # it raises, and uvicorn closes once more
        await until(lambda: not conn.protocol.tasks)
        assert conn.open
        await conn.clock.advance(1.5)
        assert conn.wire.aborts == 1, "not aborted in time"

    drive(scenario)


def test_an_error_of_the_application_after_its_answer_closes_the_same_way():
    async def scenario(conn):
        conn.feed(request("/late", "POST", "Content-Length: 100\r\n", b"abc"))
        await conn.answered()
        await until(lambda: conn.told == ["http.disconnect"])
        assert conn.open and not conn.wire.eof  # the connection is kept, for the rest of the body
        conn.go["/late"].set()
        await until(lambda: not conn.protocol.tasks)
        assert conn.wire.eof
        await ended_2_seconds_later(conn)

    drive(scenario)


@pytest.mark.parametrize("case", PLAIN)
def test_a_close_with_nothing_to_wait_for_is_at_once(case):
    async def scenario(conn):
        conn.feed(PLAIN[case])
        await until(lambda: conn.wire.closing)
        assert not conn.wire.eof and conn.wire.aborts == 0
        await conn.clock.advance(100)
        assert conn.wire.lost and conn.wire.aborts == 0 and len(conn.calls) <= 1

    drive(scenario)


def test_a_client_gone_before_the_sending_side_is_closed_is_no_error(logged):
    def gone() -> None:
        raise OSError("not connected")

    async def scenario(conn):
        conn.wire.write_eof = gone
        conn.feed(DUE)
        await conn.answered()
        await until(lambda: conn.wire.lost and not conn.protocol.tasks)
        assert conn.wire.aborts == 1

    drive(scenario)
    assert said([r for r in logged if r.levelno >= logging.ERROR]) == []


# ------------------------------------------------------------------ the same over real sockets, on both event loops

LOOPS = ["asyncio", "uvloop"]
SERVED = [("asyncio", True), ("uvloop", True), ("uvloop", False)]
SERVED_IDS = ["asyncio", "uvloop", "uvloop_write_buffer"]
DOWNLOAD = b"GET /download HTTP/1.1\r\nHost: relay\r\n\r\n"


def on_loop(kind: str, coro):
    with asyncio.Runner(loop_factory=uvloop.new_event_loop if kind == "uvloop" else None) as runner:
        return runner.run(coro)


@contextlib.asynccontextmanager
async def listening(factory):
    """A server of the running loop on a port of its own, its connections with a send buffer of a fixed size."""
    sock = socket.socket()
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * KIB)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = await asyncio.get_running_loop().create_server(factory, sock=sock)
    try:
        yield port
    finally:
        server.close()


@contextlib.asynccontextmanager
async def served(app):
    """`app` behind the relay's HTTP class: the port and uvicorn's state (connections and tasks)."""
    config = uvicorn.Config(app, interface="asgi3", lifespan="off", log_config=None, proxy_headers=False,
                            **httpguard.http_options(), **wsguard.ws_options())
    config.load()
    state = ServerState()
    async with listening(lambda: config.http_protocol_class(config=config, server_state=state, app_state={})) as port:
        try:
            yield port, state
        finally:
            for connection in list(state.connections):
                connection.transport.abort()
            if state.tasks:
                await asyncio.wait(list(state.tasks), timeout=5)


@contextlib.asynccontextmanager
async def client(port: int, rcvbuf: int):
    """A socket that takes nothing from the kernel until the test reads."""
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, rcvbuf)
        sock.setblocking(False)
        await asyncio.get_running_loop().sock_connect(sock, ("127.0.0.1", port))
        yield sock


async def read_head(sock: socket.socket) -> tuple[bytes, int]:
    """The head of an answer, and how much of its body came with it."""
    got = b""
    while b"\r\n\r\n" not in got:
        part = await asyncio.wait_for(asyncio.get_running_loop().sock_recv(sock, 4096), 10)
        assert part, got
        got += part
    top, _, rest = got.partition(b"\r\n\r\n")
    return top, len(rest)


async def read_bytes(sock: socket.socket, size: int) -> int:
    """Read up to `size` bytes; how many there were before the connection ended."""
    got = 0
    with contextlib.suppress(ConnectionError):
        while got < size:
            part = await asyncio.wait_for(asyncio.get_running_loop().sock_recv(sock, min(size - got, 64 * KIB)), 30)
            if not part:
                break
            got += len(part)
    return got


def downloading(size: int, ended: list[str]):
    """An application that answers with `size` bytes and then notes what it is told."""
    async def app(scope, receive, send):
        piece = bytes(64 * KIB)
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"%d" % size)]})
        for left in range(size, 0, -len(piece)):
            await send({"type": "http.response.body", "body": piece[:left], "more_body": True})
        await send({"type": "http.response.body", "body": b""})
        ended.append((await receive())["type"])
    return app


def watched(monkeypatch, kernel: bool) -> list[tuple[float, bool]]:
    """What each look leaves behind: the time, and whether the kernel was asked."""
    monkeypatch.setattr(httpguard, "_kernel_ok", kernel)
    looks: list[tuple[float, bool]] = []
    look = httpguard.RelayHttpProtocol._look

    def noting(self):
        look(self)
        looks.append((self._credit, self._sock is not None))

    monkeypatch.setattr(httpguard.RelayHttpProtocol, "_look", noting)
    return looks


@pytest.mark.parametrize("kind, kernel", SERVED, ids=SERVED_IDS)
def test_a_client_that_reads_nothing_is_ended(kind, kernel, monkeypatch):
    monkeypatch.setattr(httpguard, "ANSWER_CREDIT_S", 1.0)
    monkeypatch.setattr(httpguard, "ANSWER_LOOK_S", 0.1)
    looks = watched(monkeypatch, kernel)
    size, ended = 16 * MIB, []

    async def go():
        async with served(downloading(size, ended)) as (port, state), client(port, 4096) as sock:
            start = now()
            await asyncio.get_running_loop().sock_sendall(sock, DOWNLOAD)
            await until(lambda: ended and not state.connections, 30)
            lasted(start, 0.9)
            assert ended == ["http.disconnect"]
            assert await read_bytes(sock, size) < size

    on_loop(kind, go())
    assert looks and looks[-1][0] <= 0, looks[-5:]
    assert all(asked is kernel for _, asked in looks), "not the source of the numbers this test is about"


@pytest.mark.parametrize("kind, kernel", SERVED, ids=SERVED_IDS)
def test_a_slow_client_gets_the_whole_answer(kind, kernel, monkeypatch):
    """Bursts of 2 MiB, half a second apart: the whole download takes three times the time a connection has."""
    monkeypatch.setattr(httpguard, "ANSWER_CREDIT_S", 2.0)
    monkeypatch.setattr(httpguard, "ANSWER_RATE", MIB)
    monkeypatch.setattr(httpguard, "ANSWER_LOOK_S", 0.05)
    looks = watched(monkeypatch, kernel)
    size = 24 * MIB

    async def go():
        async with served(downloading(size, [])) as (port, _state), client(port, 64 * KIB) as sock:
            await asyncio.get_running_loop().sock_sendall(sock, DOWNLOAD)
            top, got = await read_head(sock)
            assert top.startswith(b"HTTP/1.1 200"), top
            while got < size:
                burst = min(2 * MIB, size - got)
                read = await read_bytes(sock, burst)
                got += read
                assert read == burst, f"cut after {got} of {size} bytes; lowest time {min(looks, default=None)}"
                await asyncio.sleep(0.5)

    on_loop(kind, go())
    assert min(left for left, _ in looks) < 1.8, "no data waited: the run shows nothing"
    assert all(asked is kernel for _, asked in looks), "not the source of the numbers this test is about"


@pytest.mark.parametrize("kind", LOOPS)
def test_the_kernel_count_is_right(kind):
    first, more = 10_000, 8 * MIB

    async def go():
        made: asyncio.Queue = asyncio.Queue()

        class Side(asyncio.Protocol):
            def connection_made(self, transport):
                made.put_nowait(transport)

        async with listening(Side) as port, client(port, 4096) as peer:
            transport = await asyncio.wait_for(made.get(), 10)
            sock = transport.get_extra_info("socket")
            before, unacked = httpguard._kernel_count(sock)
            assert unacked == 0
            transport.write(b"x" * first)
            assert await read_bytes(peer, first) == first
            await until(lambda: httpguard._kernel_count(sock) == (before + first, 0))
            transport.write(bytes(more))  # not taken

            def all_accounted_for() -> bool:
                acked, unacked = httpguard._kernel_count(sock)
                return unacked > 0 and acked + unacked + transport.get_write_buffer_size() == before + first + more

            await until(all_accounted_for)
            transport.abort()

    on_loop(kind, go())


def closing_early(status: int, size: int, go: asyncio.Event):
    """An application that asks for no body and, when `go` is set, answers `size` bytes with Connection: close."""
    async def app(scope, receive, send):
        await go.wait()
        headers = [(b"content-length", b"%d" % size), (b"connection", b"close")]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": bytes(size)})
    return app


UPLOAD = b"PUT /upload HTTP/1.1\r\nHost: relay\r\nContent-Length: %d\r\n\r\n" % (64 * MIB)


async def keep_sending(sock: socket.socket, piece: bytes, every: float) -> None:
    """`piece` again and again, as far as the socket takes it, until the connection is gone."""
    while True:
        try:
            sock.send(piece)
        except BlockingIOError:
            pass
        except OSError:
            return
        await asyncio.sleep(every)


async def all_of_it(sock: socket.socket) -> bytes:
    """Everything that can still be read. A connection that was reset ends here too."""
    got = bytearray()
    with contextlib.suppress(ConnectionError):
        while part := await asyncio.wait_for(asyncio.get_running_loop().sock_recv(sock, 64 * KIB), 30):
            got += part
    return bytes(got)


@pytest.mark.parametrize("rule", [True, False], ids=["with_the_rule", "closed_at_once"])
@pytest.mark.parametrize("kind", LOOPS)
def test_a_client_that_is_still_sending_reads_the_whole_early_answer(kind, rule, monkeypatch):
    """`closed_at_once` is the control: without the rule the same client loses part of the answer to a reset. The answer is
    larger than the client's receive buffer and smaller than the relay's send buffer."""
    monkeypatch.setattr(httpguard, "_kernel_ok", True)
    if not rule:
        monkeypatch.setattr(httpguard.RelayHttpProtocol, "_body_is_due", lambda self: False)
    size, piece = 128 * KIB, bytes(64 * KIB)

    async def go():
        answer_now = asyncio.Event()
        async with served(closing_early(413, size, answer_now)) as (port, state), client(port, 4096) as sock:
            await asyncio.get_running_loop().sock_sendall(sock, UPLOAD)

            def reading_stopped() -> bool:
                with contextlib.suppress(BlockingIOError):
                    sock.send(piece)
                return any(c.flow.read_paused for c in state.connections)

            await until(reading_stopped)  # nothing asks for the body
            with contextlib.suppress(BlockingIOError):
                while True:  # until the kernel takes no more: bytes wait unread at the relay
                    sock.send(piece)
            answer_now.set()
            sender = asyncio.create_task(keep_sending(sock, piece, 0.01))
            try:
                top, _, body = (await all_of_it(sock)).partition(b"\r\n\r\n")
            finally:
                sender.cancel()
            if rule:
                assert top.startswith(b"HTTP/1.1 413 ") and len(body) == size, (top, len(body))
            else:
                assert len(body) < size, "the control shows nothing: the whole answer survived a close with unread bytes"

    on_loop(kind, go())


@pytest.mark.parametrize("kind", LOOPS)
def test_a_client_that_goes_on_sending_is_ended_after_2_seconds(kind):
    async def go():
        answer_now = asyncio.Event()
        answer_now.set()
        async with served(closing_early(200, 2, answer_now)) as (port, state), client(port, 64 * KIB) as sock:
            start = now()
            await asyncio.get_running_loop().sock_sendall(sock, UPLOAD)
            top, got = await read_head(sock)
            assert top.startswith(b"HTTP/1.1 200 "), top
            assert got + await read_bytes(sock, 3 - got) == 2  # the answer, then the end of the stream
            sender = asyncio.create_task(keep_sending(sock, b"x", 0.1))
            try:
                await asyncio.sleep(1)
                assert len(state.connections) == 1, "ended too early, or no longer in the server's list"
                await until(lambda: not state.connections)  # the bytes that keep arriving extend nothing
                lasted(start, 2.0)
            finally:
                sender.cancel()

    on_loop(kind, go())


@pytest.mark.parametrize("kind", LOOPS)
def test_a_slow_client_gets_the_whole_early_answer(kind, monkeypatch):
    """Reading takes three times the time the client has once it has taken the answer, and it goes on sending meanwhile."""
    monkeypatch.setattr(httpguard, "_kernel_ok", True)
    monkeypatch.setattr(httpguard, "REFUSAL_LINGER_S", 0.5)
    size = 128 * KIB

    async def go():
        answer_now = asyncio.Event()
        answer_now.set()
        async with served(closing_early(413, size, answer_now)) as (port, state), client(port, 4096) as sock:
            await asyncio.get_running_loop().sock_sendall(sock, UPLOAD)
            top, got = await read_head(sock)
            assert top.startswith(b"HTTP/1.1 413 "), top
            sender = asyncio.create_task(keep_sending(sock, b"x", 0.05))
            try:
                while got < size:
                    await asyncio.sleep(0.2)  # ahead of each burst: nothing is waited for once the last byte is here
                    burst = min(16 * KIB, size - got)
                    read = await read_bytes(sock, burst)
                    got += read
                    assert read == burst, f"cut after {got} of {size} bytes"
                await until(lambda: not state.connections)
            finally:
                sender.cancel()

    on_loop(kind, go())


@pytest.mark.parametrize("how", ["shutdown", "client_closes", "client_half_closes"])
@pytest.mark.parametrize("kind", LOOPS)
def test_a_waiting_connection_ends_at_shutdown_or_when_the_client_goes(kind, how, monkeypatch):
    if how != "shutdown":
        monkeypatch.setattr(httpguard, "REFUSAL_LINGER_S", 60.0)  # only the client can end it in time

    async def go():
        answer_now = asyncio.Event()
        answer_now.set()
        async with served(closing_early(200, 2, answer_now)) as (port, state), client(port, 64 * KIB) as sock:
            await asyncio.get_running_loop().sock_sendall(sock, UPLOAD)
            top, got = await read_head(sock)
            assert top.startswith(b"HTTP/1.1 200 "), top
            assert got + await read_bytes(sock, 3 - got) == 2
            assert len(state.connections) == 1
            if how == "shutdown":
                for connection in list(state.connections):
                    connection.shutdown()
            elif how == "client_closes":
                sock.close()
            else:
                sock.shutdown(socket.SHUT_WR)
            await until(lambda: not state.connections)

    on_loop(kind, go())


# ------------------------------------------------------------------ a request sent ahead waits unread

INVALID = b"Invalid HTTP request received."


def small(n: int) -> bytes:
    """About the smallest request there is."""
    return b"GET /%d HTTP/1.1\r\n\r\n" % n


def test_only_one_request_is_queued():
    async def scenario(conn):
        conn.feed(request("/gate"))
        await settle()
        conn.feed(b"".join(map(small, range(1000))))
        assert len(conn.protocol.pipeline) == 1 and conn.wire.paused and conn.protocol._held
        await settle()
        assert conn.calls == ["/gate"]
        conn.go["/gate"].set()
        await conn.has_written(b"HTTP/1.1 ", 1001)
        written = conn.wire.written  # one of the small requests is `GET /204`: answered with 204, all others with 200
        assert written.count(b"HTTP/1.1 ") == 1001 and written.count(b"HTTP/1.1 200") == 1000
        assert conn.calls == ["/gate", *(f"/{n}" for n in range(1000))]
        assert max(conn.queued) <= 1 and conn.open and not conn.wire.paused and not conn.protocol._held

    drive(scenario)


def test_requests_behind_a_chunked_body_queue_at_most_one_slice():
    async def scenario(conn):
        conn.feed(open_chunked())
        await settle()
        conn.feed(LAST_CHUNK + b"".join(map(small, range(1000))))
        assert 1 <= len(conn.protocol.pipeline) <= SLICE // 18 and conn.wire.paused and conn.protocol._held
        await conn.has_written(b"HTTP/1.1 ", 1001)
        written = conn.wire.written  # one of the small requests is `GET /204`: answered with 204, all others with 200
        assert written.count(b"HTTP/1.1 ") == 1001 and written.count(b"HTTP/1.1 200") == 1000
        assert conn.calls == ["/read", *(f"/{n}" for n in range(1000))]
        assert max(conn.queued) <= SLICE // 18 and conn.open and not conn.wire.paused

    drive(scenario)


def test_an_application_that_waits_does_not_resume_reading():
    async def scenario(conn):
        conn.feed(request("/listen"))
        await conn.has_written(b"\r\nx\r\n")
        conn.feed(request("/a"))
        assert conn.wire.paused
        conn.go["/listen"].set()  # now it asks for what the client sends, up to the disconnect
        await settle()
        assert conn.wire.paused, "the application's wait resumed reading"
        conn.protocol.flow.resume_reading()
        assert conn.wire.paused and conn.told == []

    drive(scenario)


@pytest.mark.parametrize("expect", [False, True], ids=["plain", "expect_continue"])
@pytest.mark.parametrize("when", ["same_read", "after_its_turn"])
@pytest.mark.parametrize("framing", ["declared", "chunked"])
def test_a_queued_request_reads_its_body_in_its_turn(framing, when, expect):
    length, body = (("Content-Length: 3\r\n", b"abc") if framing == "declared" else
                    (CHUNKED, chunk(b"abc") + LAST_CHUNK))
    second = request("/read", "POST", length + ("Expect: 100-continue\r\n" if expect else ""))

    async def scenario(conn):
        conn.feed(request("/gate"))
        await settle()
        conn.feed(second + (body if when == "same_read" else b""))
        await settle()
        queued = conn.protocol.pipeline[0][0]
        assert conn.wire.paused and not queued.body and queued.more_body, "its body was read ahead of its turn"
        assert b" 100 " not in conn.wire.written
        conn.go["/gate"].set()
        await conn.answered()
        if when == "after_its_turn":
            if expect:
                await conn.has_written(b"HTTP/1.1 100 Continue")
            await settle()
            assert not conn.wire.paused, "the body would not be read"
            conn.feed(body)
        await conn.answered(2)
        assert bytes(conn.body) == b"abc" and conn.calls == ["/gate", "/read"] and conn.open
        written = bytes(conn.wire.written)
        assert written.count(b"HTTP/1.1 100 Continue") == int(expect)
        if expect:
            assert written.index(b"HTTP/1.1 100") > written.index(b"\r\n\r\nok")

    drive(scenario)


def test_a_read_that_arrives_after_the_pause_is_kept():
    second, third = request("/b"), request("/c")

    async def scenario(conn):
        conn.feed(request("/gate"))
        await settle()
        conn.feed(request("/a"))
        assert conn.wire.paused
        for piece in (second[:10], second[10:] + third[:3], third[3:]):
            conn.feed(piece)  # already on its way when reading was paused
        assert len(conn.protocol.pipeline) == 1 and conn.protocol._held == second + third
        conn.go["/gate"].set()
        await conn.answered(4)
        assert conn.calls == ["/gate", "/a", "/b", "/c"] and conn.open and not conn.wire.paused

    drive(scenario)


def test_half_a_held_request_has_30_seconds_after_the_answer():
    async def scenario(conn):
        conn.feed(request("/gate"))
        await settle()
        conn.feed(request("/a") + b"GET /b HT")
        assert conn.protocol._held == b"GET /b HT"
        await conn.clock.advance(3600)
        assert conn.open
        conn.go["/gate"].set()
        await conn.answered(2)
        await conn.cut_after(30)

    drive(scenario)


def test_held_requests_have_no_deadline_while_answers_are_due():
    async def scenario(conn):
        conn.feed(request("/gate"))
        await settle()
        conn.feed(request("/stream") + request("/a") + b"GET /b HT")
        assert conn.protocol._held
        await conn.clock.advance(3600)
        assert conn.open
        conn.go["/gate"].set()
        await conn.has_written(b"\r\nx\r\n")
        assert conn.protocol._held
        await conn.clock.advance(3600)
        assert conn.open
        conn.go["/stream"].set()
        await conn.answered(3)
        await conn.cut_after(30)

    drive(scenario)


NOT_PARSED = {"not_http": b"\x00\x01 not a request\r\n\r\n",
              "bad_target": b"GET http://[ HTTP/1.1\r\nHost: relay\r\n\r\n"}  # fails only when its headers are complete


@pytest.mark.parametrize("kind", NOT_PARSED)
@pytest.mark.parametrize("held", [False, True], ids=["direct", "held"])
@pytest.mark.parametrize("first, end", AHEAD, ids=AHEAD_IDS)
def test_a_broken_request_behind_an_answer_lets_it_end(first, end, held, kind):
    async def scenario(conn):
        conn.feed(request(first))
        await under_way(conn, first)
        conn.feed((request("/a") if held else b"") + NOT_PARSED[kind])
        await settle()
        assert conn.open and b" 400 " not in conn.wire.written
        conn.go[first].set()
        await until(lambda: conn.wire.closing)
        await settle()
        written = bytes(conn.wire.written)
        answers = 2 if held else 1
        assert written.count(b"HTTP/1.1 ") == written.count(b"HTTP/1.1 200") == answers, written
        assert end in written and written.endswith(b"\r\n\r\nok" if held else end), written
        assert conn.wire.aborts == 0 and conn.calls == [first] + (["/a"] if held else [])

    drive(scenario)


def test_a_broken_body_of_a_queued_request_is_answered_400_in_its_turn():
    async def scenario(conn):
        conn.feed(request("/gate", "POST", CHUNKED, chunk(b"abc")))
        await settle()
        conn.feed(LAST_CHUNK + request("/queued", "POST", CHUNKED, b"zz\r\n"))  # all in one slice of a chunked body
        await settle()
        assert conn.open and b" 400 " not in conn.wire.written and len(conn.protocol.pipeline) == 1
        conn.go["/gate"].set()
        await conn.has_written(INVALID)
        written = bytes(conn.wire.written)
        at = written.index(b"HTTP/1.1 ", 1)
        assert written.startswith(b"HTTP/1.1 200") and written[:at].endswith(b"\r\n\r\nok"), written
        top, _, body = written[at:].partition(b"\r\n\r\n")
        lines = top.lower().split(b"\r\n")
        assert lines[0].startswith(b"http/1.1 400 ") and b"connection: close" in lines, lines
        assert b"content-type: text/plain; charset=utf-8" in lines and body == INVALID, written
        assert conn.calls == ["/gate"] and conn.wire.eof  # the body of that request is not all here
        await ended_2_seconds_later(conn)

    drive(scenario)


def test_a_broken_body_after_the_answer_began_closes_without_400():
    async def scenario(conn):
        conn.feed(request("/stream", "POST", CHUNKED, chunk(b"abc")))
        await conn.has_written(b"\r\nx\r\n")
        conn.feed(b"zz\r\n")
        await settle()
        assert conn.wire.closing and conn.wire.aborts == 0
        assert conn.wire.written.count(b"HTTP/1.1 ") == 1 and b" 400 " not in conn.wire.written
        conn.go["/stream"].set()
        await until(lambda: not conn.protocol.tasks)

    drive(scenario, stuck=True)


def test_a_broken_body_before_the_answer_is_answered_400_and_the_application_is_told():
    async def scenario(conn):
        conn.feed(request("/read", "POST", CHUNKED, chunk(b"abc")))
        await settle()
        conn.feed(b"zz\r\n")
        await until(lambda: not conn.protocol.tasks)  # at once, not when the connection is gone
        written = bytes(conn.wire.written)
        assert written.startswith(b"HTTP/1.1 400 ") and written.count(b"HTTP/1.1 ") == 1, written
        assert written.endswith(INVALID) and conn.wire.eof
        await ended_2_seconds_later(conn)

    drive(scenario, stuck=True)


@pytest.mark.parametrize("reads", [1, 2], ids=["one_read", "two_reads"])
@pytest.mark.parametrize("first, end", AHEAD, ids=AHEAD_IDS)
def test_held_headers_over_the_limit_let_the_answer_end(first, end, reads, logged):
    pieces = [request("/a"), sized(LIMIT + 3)]

    async def scenario(conn):
        conn.feed(request(first))
        await under_way(conn, first)
        for piece in [b"".join(pieces)] if reads == 1 else pieces:
            conn.feed(piece)
        await settle()
        assert conn.open and b" 431 " not in conn.wire.written
        conn.go[first].set()
        await until(lambda: conn.wire.closing)
        await settle()
        written = bytes(conn.wire.written)
        at = written.index(b"HTTP/1.1 ", 1)
        assert written[:at].endswith(end) and written.count(b"HTTP/1.1 200") == written.count(b"HTTP/1.1 ") == 2, written
        assert b"connection: close" in written[at:].lower() and written.endswith(b"\r\n\r\nok")
        assert conn.wire.aborts == 0 and conn.calls == [first, "/a"]

    drive(scenario)
    records = [r for r in logged if r.name == "support"]
    assert said(records) == [abort_line(0)] and records[0].levelno == logging.WARNING


def test_headers_begun_in_held_bytes_and_over_the_limit_in_a_later_read_end_at_once(logged):
    async def scenario(conn):
        conn.feed(request("/stream1"))
        await conn.has_written(b"\r\nx\r\n")
        conn.feed(request("/stream2") + UNFINISHED)
        assert conn.protocol._held == UNFINISHED
        conn.go["/stream1"].set()
        await conn.has_written(b"\r\nx\r\n", 2)
        assert conn.open
        conn.feed(b"a" * LIMIT)
        await settle()
        assert conn.wire.aborts == 1 and b" 431 " not in conn.wire.written

    drive(scenario)
    assert said([r for r in logged if r.name == "support"]) == [abort_line(0)]


def test_shutdown_answers_the_queued_request_and_closes():
    async def scenario(conn):
        conn.feed(request("/gate"))
        await settle()
        conn.feed(request("/a") + request("/b"))
        conn.protocol.shutdown()
        assert conn.open
        conn.go["/gate"].set()
        await until(lambda: conn.wire.closing)
        await settle()
        written = bytes(conn.wire.written)
        assert written.count(b"HTTP/1.1 200") == written.count(b"HTTP/1.1 ") == 2, written
        assert b"connection: close" in written[written.index(b"HTTP/1.1 ", 1):].lower()
        assert conn.calls == ["/gate", "/a"] and conn.wire.aborts == 0

    drive(scenario)


# ------------------------------------------------------------------ an upgrade behind an unfinished answer

@pytest.mark.parametrize("declared", [False, True], ids=["no_body", "declared_body"])
@pytest.mark.parametrize("queued", [False, True], ids=["behind_the_answer", "behind_a_queued_request"])
@pytest.mark.parametrize("first, end", AHEAD, ids=AHEAD_IDS)
def test_an_upgrade_behind_an_unfinished_answer_is_not_taken(first, end, queued, declared):
    upgrade = (request("/tunnel", extra=WEBSOCKET + f"Content-Length: {len(INNER)}\r\n", body=INNER) if declared else
               upgrade_request("/tunnel"))

    async def scenario(conn):
        conn.feed(request(first))
        await under_way(conn, first)
        if queued:
            conn.feed(request("/q"))
        conn.feed(upgrade)
        conn.feed(INNER)
        await settle()
        assert conn.open and b"HTTP/1.1 101" not in conn.wire.written
        conn.go[first].set()
        await until(lambda: conn.wire.closing)
        await settle()
        answers = [b"HTTP/1.1 " + part for part in bytes(conn.wire.written).split(b"HTTP/1.1 ")[1:]]
        assert len(answers) == 2 + queued, answers
        assert answers[0].startswith(b"HTTP/1.1 200") and answers[0].endswith(end), answers
        if queued:
            assert answers[1].startswith(b"HTTP/1.1 200") and b"connection: close" not in answers[1].lower(), answers
        if declared:
            assert_closing_400(answers[-1])
        else:
            assert answers[-1].startswith(b"HTTP/1.1 200") and answers[-1].endswith(b"\r\n\r\nok"), answers
            assert b"connection: close" in answers[-1].lower().split(b"\r\n"), answers
        assert conn.calls == [first] + (["/q"] if queued else []) + ([] if declared else ["/tunnel"])
        assert conn.wire.aborts == 0

    drive(scenario)


# ------------------------------------------------------------------ the end of a connection

async def _peer_closes(conn: Conn) -> None:
    conn.wire.close()


async def _peer_resets(conn: Conn) -> None:
    conn.wire.closing = conn.wire.lost = True
    conn.protocol.connection_lost(ConnectionResetError())


async def _over_the_header_limit(conn: Conn) -> None:
    conn.feed(sized(LIMIT + 3))


async def _out_of_time(conn: Conn) -> None:
    await conn.clock.advance(5)
    await conn.clock.advance(700)


async def _aborted_at_shutdown(conn: Conn) -> None:
    conn.protocol.shutdown()
    conn.wire.abort()


@pytest.mark.parametrize("end", [_peer_closes, _peer_resets, _over_the_header_limit, _out_of_time, _aborted_at_shutdown],
                         ids=["closed", "reset", "header_limit", "out_of_time", "shutdown"])
def test_the_answer_under_way_is_told_when_the_connection_ends(end, logged, monkeypatch):
    peer = Peer(monkeypatch)
    queued = end is not _over_the_header_limit  # behind a queued request no further headers are read

    async def scenario(conn):
        peer.hold(MIB)
        conn.feed(request("/listen"))
        await conn.has_written(b"\r\nx\r\n")
        if queued:
            conn.feed(request("/a"))
            assert len(conn.protocol.pipeline) == 1
        conn.go["/listen"].set()
        await settle()
        assert conn.told == []
        await end(conn)
        await until(lambda: conn.told and not conn.protocol.tasks)
        await settle()
        assert conn.calls == ["/listen"] and not conn.protocol.pipeline and not conn.protocol._held

    peer.drive(scenario)
    assert said([r for r in logged if r.levelno >= logging.ERROR]) == []


# ------------------------------------------------------------------ the line about an answer that was not read

def cut_line(omitted: int, client: str = "127.0.0.1", path: str = "/stream") -> str:
    """The line about a connection from a `Wire` whose time ran out."""
    return (f"support: http: an answer was not read in time, connection ended: peer=127.0.0.1, client={client!r}, "
            f"path={path!r}, {omitted} more not logged since the last line")


async def never_read(conn: Conn, peer: Peer, data: bytes) -> None:
    peer.hold(MIB)
    conn.feed(data)
    await conn.has_written(b"\r\nx\r\n")
    await conn.clock.advance(5)
    await conn.clock.advance(700)
    assert conn.wire.aborts == 1


def test_a_cut_is_logged_once_a_minute_with_its_own_counter(logged, monkeypatch):
    at = [0.0]
    monkeypatch.setattr(httpguard, "time", SimpleNamespace(monotonic=lambda: at[0]))
    peer = Peer(monkeypatch)

    async def cut(conn):
        await never_read(conn, peer, request("/stream"))

    async def too_large(conn):
        conn.feed(request("/stream"))
        await settle()
        conn.feed(sized(LIMIT + 3))
        assert conn.wire.aborts == 1

    for moment, scenario in [(1000.0, cut), (1001.0, too_large), (1001.0, cut), (1030.0, cut), (1059.0, cut),
                             (1060.0, cut), (1120.0, cut)]:
        at[0] = moment
        peer.drive(scenario)
    records = [r for r in logged if r.name == "support"]
    assert said(records) == [cut_line(0), abort_line(0), cut_line(3), cut_line(0)]
    assert all(r.levelno == logging.WARNING for r in records)


TRUSTED = {"trusted_proxies": (ipaddress.ip_network("127.0.0.0/8"),)}
FORWARDED = "X-Forwarded-For: 198.51.100.7\r\n"
ODD_HOP = "a'\"\\\tb " + "c" * 300


@pytest.mark.parametrize("app_state, data, client_address, path", [
    (TRUSTED, request("/stream", extra=FORWARDED), "198.51.100.7", "/stream"),
    ({}, request("/stream", extra=FORWARDED), "127.0.0.1", "/stream"),
    (TRUSTED, request("/stream?k=not-for-the-log", extra=FORWARDED), "198.51.100.7", "/stream"),
    (TRUSTED, request("/stream" + "a" * 300, extra=FORWARDED), "198.51.100.7", ("/stream" + "a" * 300)[:100]),
    (TRUSTED, request("/stream'%0A", extra=f"X-Forwarded-For: {ODD_HOP}\r\n"), ODD_HOP[:64], "/stream'%0A"),
    (TRUSTED, request("/stream", extra=FORWARDED) + request("/other"), "198.51.100.7", "/stream"),
], ids=["behind_a_trusted_proxy", "no_trusted_proxy", "no_query", "long_path", "escaped", "the_request_being_answered"])
def test_the_line_names_the_client_behind_a_trusted_proxy(app_state, data, client_address, path, logged, monkeypatch):
    peer = Peer(monkeypatch)

    async def scenario(conn):
        await never_read(conn, peer, data)

    peer.drive(scenario, app_state=app_state)
    lines = [line for line in said(logged) if line.startswith("support: http: an answer")]
    assert lines == [cut_line(0, client_address, path)]
    assert "\n" not in lines[0] and "\t" not in lines[0] and "not-for-the-log" not in lines[0]


def test_the_relay_hands_its_trusted_proxies_to_the_connection(env_factory):
    env = env_factory(settings={"trusted_proxies": TRUSTED["trusted_proxies"]})
    assert env.settings.trusted_proxies

    async def go():
        async with tcp(env) as (reader, writer):
            await send_bytes(writer, HEALTH)
            await answered(reader)

            async def handed():
                return [c.app_state.get("trusted_proxies") for c in env.server.server_state.connections]

            assert await env.on_relay_loop(handed) == [env.settings.trusted_proxies]
    run(go())
