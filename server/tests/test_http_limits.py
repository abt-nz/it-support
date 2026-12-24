# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Request headers have a time limit and a size limit, and so has the rest of a body after an early answer (httpguard.py).

Two kinds of test: raw sockets against the real relay with short limits, and one connection driven without a socket on a
clock the test moves, for the documented numbers themselves."""
from __future__ import annotations

import asyncio
import collections
import contextlib
import json
import logging
from types import SimpleNamespace

import httptools
import pytest
import uvicorn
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


class Conn:
    """The relay's HTTP class on a recording transport. The application answers by path: `/read` after the whole body,
    `/gate...` when `go[path]` is set, `/stream...` starts at once and ends when `go[path]` is set, `/close` with
    Connection: close, `/204` with 204, anything else at once without reading."""

    def __init__(self, *, half_close: bool = True, stuck: bool = False) -> None:
        self.clock = Clock()
        self.calls: list[str] = []
        self.body = bytearray()
        self.go: collections.defaultdict[str, asyncio.Event] = collections.defaultdict(asyncio.Event)
        self.wire = Wire(half_close)
        self.wire.stuck = stuck
        config = uvicorn.Config(self._app, interface="asgi3", lifespan="off", log_config=None, proxy_headers=False,
                                **httpguard.http_options(), **wsguard.ws_options())
        config.load()
        self.protocol = config.http_protocol_class(config=config, server_state=ServerState(), app_state={})
        self.wire.protocol = self.protocol
        self.protocol.connection_made(self.wire)

    async def _app(self, scope, receive, send) -> None:
        path = scope["path"]
        self.calls.append(path)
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
        if path.startswith("/gate"):
            await self.go[path].wait()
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
        conn.feed(request("/close", "POST", "Content-Length: 100\r\n", b"abc"))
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


BROKEN = [_no_deadline, _no_counting, _limit_too_small, _limit_too_large, _no_keep_alive, _no_upgrade_rule]


@pytest.mark.parametrize("breaking", BROKEN, ids=[f.__name__.strip("_") for f in BROKEN])
def test_the_check_fails_when_a_limit_is_not_honoured(breaking, monkeypatch):
    breaking(monkeypatch)
    why = "upgrade that is not taken" if breaking is _no_upgrade_rule else None
    with pytest.raises(wsguard.LimitCheckError, match=why):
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
