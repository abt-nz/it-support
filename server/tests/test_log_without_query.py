# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The container log leaves out the part of an address after "?" (logquery.py): a request line keeps the client address, the
method, the path and the status, and `?***` stands for the rest.

The tests read the text that the real handlers write: the relay, or a small application, on a server built by
`cli.server_config`, and two relay processes of their own, where the root logger has no handler."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import logging
import os
import queue
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import httpx
import pytest
import websockets
import websockets.exceptions
from uvicorn.server import ServerState

import it_support
from conftest import run
from it_support import wsguard
from it_support.cli import relay_server, server_config
from it_support.msi import MsiError
from test_http_limits import Wire
from test_prelogin_raw import until
from test_quick import EXE, add_notify_route, issue, publish, ticket_of

LOGGERS = ("uvicorn", "uvicorn.error", "uvicorn.access", "support", "support.audit", "asyncio", "it_support")
CLIENT = r"127\.0\.0\.1:\d+"


# ------------------------------------------------------------------ what the log says

class Output(io.StringIO):
    """Stands for stdout and stderr. `tty` makes uvicorn write its coloured text; `broken` makes every write fail."""

    def __init__(self, tty: bool = False) -> None:
        super().__init__()
        self.tty, self.broken = tty, False

    def isatty(self) -> bool:
        return self.tty

    def write(self, text: str) -> int:
        if self.broken:
            raise OSError("the stream cannot be written")
        return super().write(text)


@pytest.fixture()
def capture(monkeypatch):
    """`with capture() as out:` - one buffer stands for stdout and stderr. Enter it in the test body, before the server's
    configuration is built: that is when uvicorn takes the streams, and pytest puts its own back between a test's phases."""

    @contextlib.contextmanager
    def enter(tty: bool = False):
        out = Output(tty)
        levels = {name: logging.getLogger(name).level for name in LOGGERS}
        with monkeypatch.context() as patch:
            patch.setattr(sys, "stdout", out)
            patch.setattr(sys, "stderr", out)
            try:
                yield out
            finally:
                for name, level in levels.items():
                    logging.getLogger(name).setLevel(level)

    return enter


def info_lines_on() -> None:
    """The test harness runs uvicorn at `warning`; `it-support serve` writes the request lines too."""
    for name in ("uvicorn.error", "uvicorn.access"):
        logging.getLogger(name).setLevel(logging.INFO)


def value() -> str:
    """A query value made at run time: no source line that a traceback shows can hold it."""
    return "v4lu3" + secrets.token_hex(12)


def wait_for(out: Output, pattern: str, count: int = 1) -> str:
    """The log once it holds `count` matches: a line is written on the server's thread."""
    end = time.monotonic() + 10
    while len(re.findall(pattern, out.getvalue())) < count:
        assert time.monotonic() < end, f"not in the log ({count}x): {pattern}\n{out.getvalue()[-3000:]}"
        time.sleep(0.01)
    return out.getvalue()


def request_line(method: str, path: str, status: int, client: str = CLIENT) -> str:
    return rf'{client} - "{method} {re.escape(path)}\?\*\*\* HTTP/1\.1" {status}\b'


def socket_line(path: str, outcome: str) -> str:
    return rf'{CLIENT} - "WebSocket {re.escape(path)}\?\*\*\*" {outcome}'


def assert_absent(text: str, *values: str) -> None:
    for one in values:
        assert one not in text, [line for line in text.splitlines() if one in line]


# ------------------------------------------------------------------ a server with an application of the test

def address_of(scope) -> str:
    return f"http://h{scope['path']}?{scope['query_string'].decode()}"


class App:
    """Records what it is given. `/boom` raises with the whole address in the exception's text, `/odd` returns it where
    nothing may be returned, `/tea` answers a WebSocket handshake with 418."""

    def __init__(self) -> None:
        self.seen: list[tuple[str, str, bytes, bool]] = []

    async def __call__(self, scope, receive, send):
        if scope["type"] == "lifespan":
            while (await receive())["type"] != "lifespan.shutdown":
                await send({"type": "lifespan.startup.complete"})
            await send({"type": "lifespan.shutdown.complete"})
            return None
        self.seen.append((scope["type"], scope["path"], scope["query_string"], wsguard.SCOPE_KEY in scope))
        if scope["type"] == "websocket":
            await receive()  # websocket.connect
            if scope["path"] == "/boom":
                raise RuntimeError(f"cannot fetch {address_of(scope)}")
            if scope["path"] == "/tea":
                await send({"type": "websocket.http.response.start", "status": 418, "headers": []})
                await send({"type": "websocket.http.response.body", "body": b"tea"})
                return None
            await send({"type": "websocket.accept"})
            while (await receive())["type"] != "websocket.disconnect":
                pass
            return None
        if scope["path"] == "/boom":
            raise RuntimeError(f"cannot fetch {address_of(scope)}")
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"2")]})
        await send({"type": "http.response.body", "body": b"ok"})
        if scope["path"] == "/odd":
            return address_of(scope)
        return None


@contextlib.contextmanager
def served(app):
    """`app` on a local port, on the relay's own server configuration at the level `serve` leaves uvicorn at."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = relay_server(server_config(app, log_level="info"))
    thread = threading.Thread(target=lambda: asyncio.run(server.serve(sockets=[sock])), daemon=True)
    thread.start()
    try:
        end = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < end, "server did not start"
            time.sleep(0.01)
        yield sock.getsockname()[1]
    finally:
        server.should_exit = True
        thread.join(10)
        sock.close()


async def raw_get(port: int, target: bytes) -> int:
    """The status of the answer to a GET whose target goes on the wire byte for byte."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(b"GET " + target + b" HTTP/1.1\r\nHost: relay\r\nConnection: close\r\n\r\n")
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        return int(head.split()[1])
    finally:
        writer.close()


# ------------------------------------------------------------------ the download tickets, through the real relay

def test_a_quick_ticket_is_in_no_log_line(capture, env_factory, monkeypatch):
    with capture() as out:
        env = env_factory(settings={"idle_s": 1200.0, "quick_max_downloads": 1})
        info_lines_on()
        publish(env)
        add_notify_route(env)

        async def go():
            url = (await issue(env))["download_url"]
            async with httpx.AsyncClient() as c:
                with monkeypatch.context() as patch:  # the release is gone after the link was issued
                    patch.setattr(env.relay.dist, "artifact", lambda *a, **k: None)
                    codes = [(await c.get(url)).status_code]
                codes += [(await c.get(url)).status_code for _ in range(2)]  # the one download, then none left
            return ticket_of(url), codes

        ticket, codes = run(go())
        assert codes == [503, 200, 403]
        for status in codes:
            wait_for(out, request_line("GET", "/dist/quick", status))
        assert_absent(out.getvalue(), ticket)


def test_an_installer_ticket_is_in_no_log_line(capture, env_factory, monkeypatch, tmp_path):
    msi = tmp_path / "fake.msi"
    msi.write_bytes(b"MSI-BYTES")
    failing: list[str] = []  # while it holds the ticket, the build fails and its error quotes the address

    with capture() as out:
        env = env_factory()
        info_lines_on()

        async def build(install_key, key_version, url, **kw):
            if failing:
                raise MsiError(f"cannot build for {url}/dist/installer?k={failing[0]}")
            return msi

        monkeypatch.setattr(env.relay.msi, "available", lambda: None)
        monkeypatch.setattr(env.relay.msi, "build", build)

        async def go():
            r = await env.tool("support_installer_link", {})
            assert not r["isError"], r["text"]
            url = r["data"]["msi_url"]
            ticket = url.partition("?k=")[2]
            assert ticket, url
            async with httpx.AsyncClient() as c:
                failing.append(ticket)
                codes = [(await c.get(url)).status_code]  # a failed build does not spend the ticket
                failing.clear()
                codes += [(await c.get(url)).status_code for _ in range(2)]
            return ticket, codes

        ticket, codes = run(go())
        assert codes == [503, 200, 403]
        for status in codes:
            wait_for(out, request_line("GET", "/dist/installer", status))
        # the relay's own warning line
        wait_for(out, re.escape(f"msi build failed: cannot build for {env.base}/dist/installer?***"))
        assert_absent(out.getvalue(), ticket)


def test_a_file_link_ticket_is_in_no_log_line(capture, env_factory):
    with capture() as out:
        env = env_factory()
        info_lines_on()

        async def go():
            r = await env.tool("support_file_link", {"direction": "upload", "name": "a.txt"})
            assert not r["isError"], r["text"]
            up = r["data"]["url"]
            async with httpx.AsyncClient() as c:
                first = await c.put(up, content=b"abc")
                codes = [first.status_code, (await c.put(up, content=b"abc")).status_code]
                r = await env.tool("support_file_link", {"direction": "download", "executor_path": first.json()["executor_path"]})
                assert not r["isError"], r["text"]
                down = r["data"]["url"]
                codes.append((await c.get(down)).status_code)
            return [url.partition("?k=")[2] for url in (up, down)], codes

        tickets, codes = run(go())
        assert codes == [200, 410, 200]
        wait_for(out, request_line("PUT", "/dist/upload", 200))
        wait_for(out, request_line("PUT", "/dist/upload", 410))
        wait_for(out, request_line("GET", "/dist/download", 200))
        assert all(tickets)
        assert_absent(out.getvalue(), *tickets)


def test_every_path_is_treated_the_same_and_the_relay_still_reads_the_query(capture, env_factory):
    with capture() as out:
        env = env_factory()
        info_lines_on()
        name = publish(env)
        values = [value() for _ in range(6)]
        health, unknown, spaced, file, view, enroll = values

        async def go():
            async with httpx.AsyncClient() as c:
                assert (await c.get(f"{env.base}/healthz")).status_code == 200
                answers = [
                    ("GET", "/healthz", await c.get(f"{env.base}/healthz?x={health}")),
                    ("GET", "/no/such/place", await c.get(f"{env.base}/no/such/place?x={unknown}")),
                    ("GET", "/my%20file", await c.get(f"{env.base}/my%20file?token={spaced}")),
                    ("GET", "/dist/file", await c.get(f"{env.base}/dist/file?name={name}&v={hashlib.sha256(EXE).hexdigest()}&x={file}")),
                    ("GET", "/view/", await c.get(f"{env.base}/view/?x={view}")),
                    ("POST", "/enroll", await c.post(f"{env.base}/enroll?x={enroll}", json={})),
                ]
            return answers

        answers = run(go())
        by_path = {path: r for _, path, r in answers}
        assert by_path["/healthz"].status_code == 200
        assert by_path["/no/such/place"].status_code == by_path["/my%20file"].status_code == 404
        # the application reads the query as it was sent
        assert by_path["/dist/file"].status_code == 200 and by_path["/dist/file"].content == EXE
        assert by_path["/view/"].headers["location"] == f"../view?x={view}"
        for method, path, r in answers:
            wait_for(out, request_line(method, path, r.status_code))
        text = out.getvalue()
        # a request without a query: no mark
        assert re.search(rf'{CLIENT} - "GET /healthz HTTP/1\.1" 200\b', text), text[-3000:]
        assert_absent(text, *values)


def test_an_exception_of_a_route_that_quotes_the_address(capture, env_factory, monkeypatch):
    ticket = value()
    with capture() as out:
        env = env_factory()
        info_lines_on()

        def fail(k, *a, **kw):
            raise RuntimeError(f"lookup failed for {env.base}/dist/installer?k={k}")

        monkeypatch.setattr(env.relay.store, "ticket_info", fail)

        async def go():
            async with httpx.AsyncClient() as c:
                return (await c.get(f"{env.base}/dist/installer?k={ticket}")).status_code

        assert run(go()) == 500
        wait_for(out, request_line("GET", "/dist/installer", 500))
        text = wait_for(out, re.escape(f"RuntimeError: lookup failed for {env.base}/dist/installer?***"))
        assert "Exception in ASGI application" in text and "Traceback (most recent call last)" in text
        assert_absent(text, ticket)


@pytest.mark.parametrize("before", [b'a="', b"a='", b"a=1?k=", b"k=\xff"],
                         ids=["double-quote", "single-quote", "second-question-mark", "byte-over-0x7f"])
def test_an_unusual_query_is_left_out_as_well(capture, env_factory, before):
    one = value()
    with capture() as out:
        env = env_factory()
        info_lines_on()
        status = run(raw_get(env.port, b"/healthz?" + before + one.encode()))
        line = request_line("GET", "/healthz", status)
        if status == 400:  # a target the parser refuses has no request line
            line += "|Invalid HTTP request received"
        wait_for(out, line)
        assert_absent(out.getvalue(), one)


def test_websocket_lines_of_the_relay(capture, env_factory):
    accepted, refused = value(), value()
    with capture() as out:
        env = env_factory()
        info_lines_on()

        async def go():
            async with websockets.connect(f"{env.ws_base}/tunnel?key={accepted}"):
                pass
            with pytest.raises(websockets.exceptions.InvalidStatus) as answer:
                async with websockets.connect(f"{env.ws_base}/no/such/socket?key={refused}"):
                    pass
            assert answer.value.response.status_code == 403

        run(go())
        wait_for(out, socket_line("/tunnel", r"\[accepted\]"))
        wait_for(out, socket_line("/no/such/socket", "403"))
        assert_absent(out.getvalue(), accepted, refused)


# ------------------------------------------------------------------ the server's lines, with an application of the test

def test_the_application_gets_the_whole_query_and_the_line_does_not(capture):
    page, chat, tea = value(), value(), value()
    app = App()
    with capture() as out, served(app) as port:

        async def go():
            async with httpx.AsyncClient() as c:
                assert (await c.get(f"http://127.0.0.1:{port}/page?k={page}&x=%20")).status_code == 200
            async with websockets.connect(f"ws://127.0.0.1:{port}/chat?k={chat}"):
                pass
            with pytest.raises(websockets.exceptions.InvalidStatus) as answer:
                async with websockets.connect(f"ws://127.0.0.1:{port}/tea?k={tea}"):
                    pass
            assert answer.value.response.status_code == 418

        run(go())
        wait_for(out, request_line("GET", "/page", 200))
        wait_for(out, socket_line("/chat", r"\[accepted\]"))
        wait_for(out, socket_line("/tea", "418"))
    assert app.seen == [
        ("http", "/page", f"k={page}&x=%20".encode(), False),
        ("websocket", "/chat", f"k={chat}".encode(), True),  # with the connection's guard in the same scope
        ("websocket", "/tea", f"k={tea}".encode(), True),
    ]
    assert_absent(out.getvalue(), page, chat, tea)


def test_requests_sent_ahead_each_get_a_marked_line(capture):
    first, second = value(), value()
    app = App()
    with capture() as out, served(app) as port:

        async def go():
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(f"GET /first?k={first} HTTP/1.1\r\nHost: a\r\n\r\n"
                         f"GET /second?k={second} HTTP/1.1\r\nHost: a\r\nConnection: close\r\n\r\n".encode())
            answers = await asyncio.wait_for(reader.read(), 10)
            writer.close()
            return answers

        assert run(go()).count(b"HTTP/1.1 200") == 2
        wait_for(out, request_line("GET", "/first", 200))
        wait_for(out, request_line("GET", "/second", 200))
    assert [query for _, _, query, _ in app.seen] == [f"k={first}".encode(), f"k={second}".encode()]
    assert_absent(out.getvalue(), first, second)


class PeerV6(Wire):
    """A connection from an IPv6 client, without a socket: the runner needs no IPv6."""

    def get_extra_info(self, name, default=None):
        return ("2001:db8::7", 50123) if name == "peername" else super().get_extra_info(name, default)


def test_an_ipv6_client_is_named_and_a_request_without_a_query_has_no_mark(capture):
    one = value()
    with capture() as out:
        config = server_config(App(), log_level="info")
        config.load()

        async def go():
            wire = PeerV6(half_close=True)
            protocol = config.http_protocol_class(config=config, server_state=ServerState(), app_state={})
            wire.protocol = protocol
            protocol.connection_made(wire)
            try:
                protocol.data_received(b"GET /plain HTTP/1.1\r\nHost: a\r\n\r\n")
                await until(lambda: wire.written.count(b"HTTP/1.1 200") == 1 and wire.written.endswith(b"ok"))
                protocol.data_received(f"GET /asked?k={one} HTTP/1.1\r\nHost: a\r\n\r\n".encode())
                await until(lambda: wire.written.count(b"HTTP/1.1 200") == 2 and wire.written.endswith(b"ok"))
            finally:
                protocol.connection_lost(None)

        run(go())
        text = out.getvalue()
    client = r"2001:db8::7\]?:50123"
    assert re.search(request_line("GET", "/asked", 200, client), text), text
    assert re.search(rf'{client} - "GET /plain HTTP/1\.1" 200\b', text), text
    assert_absent(text, one)


def test_tracebacks_and_error_lines_of_the_server(capture):
    http, ws, returned = value(), value(), value()
    app = App()
    with capture() as out, served(app) as port:

        async def go():
            async with httpx.AsyncClient() as c:
                assert (await c.get(f"http://127.0.0.1:{port}/boom?k={http}")).status_code == 500  # uvicorn's own 500
            with pytest.raises((websockets.exceptions.WebSocketException, OSError)):
                async with websockets.connect(f"ws://127.0.0.1:{port}/boom?k={ws}"):
                    pass
            async with httpx.AsyncClient() as c:
                assert (await c.get(f"http://127.0.0.1:{port}/odd?k={returned}")).status_code == 200

        run(go())
        wait_for(out, request_line("GET", "/boom", 500))
        wait_for(out, request_line("GET", "/odd", 200))
        wait_for(out, r"RuntimeError: cannot fetch http://h/boom\?\*\*\*", count=2)  # HTTP and WebSocket
        text = wait_for(out, r"ASGI callable should return None, but returned 'http://h/odd\?\*\*\*'\.")
    assert text.count("Exception in ASGI application") == 2
    assert_absent(text, http, ws, returned)


# ------------------------------------------------------------------ text that is already finished

@pytest.mark.parametrize("line, kept", [
    ('GET "/dist/quick?k={v}" failed', ['GET "/dist/quick?***" failed']),
    ("invalid url b'GET /p?k={v}'", ["invalid url b'GET /p?***'"]),
    ("request to URL('http://h/p?k={v}') ended", ["request to URL('http://h/p?***') ended"]),
    ("no file /my file?k={v} here", ["no file /my file?*** here"]),
    ("GET /p?a=1\tk={v} HTTP/1.1", ["GET /p?*** HTTP/1.1"]),
    ('GET /p?a="x"&k={v} HTTP/1.1', ["GET /p?*** HTTP/1.1"]),
    ("GET /p?a=1?k={v} HTTP/1.1", ["GET /p?*** HTTP/1.1"]),
    ("from /a?k={v} to /b?k={v} done", ["from /a?*** to /b?*** done"]),
    ("first /a?k={v}\nsecond line", ["first /a?***\nsecond line"]),
    ("Started scope={{'path': '/p', 'query_string': b'k={v}'}}", ["'path': '/p'", "'query_string': b'***'"]),
    ('{{"query_string": "k={v}", "path": "/p"}}', ['"query_string": "***"', '"path": "/p"']),
    ("{{'query_string': b'k={v}', 'headers': [(b'host', b'h')]}}", ["'query_string': b'***', 'headers': [(b'host', b'h')]}"]),
    ("query_string='k={v} and more", ["query_string='*** and more"]),
    ("query_string='k={v}\\ and more", ["and more"]),
], ids=["quoted", "bytes-repr", "url-repr", "path-with-space", "tab", "quote-inside", "two-question-marks", "two-addresses",
        "two-lines", "scope-repr", "scope-json", "scope-repr-with-more-fields", "value-ends-at-space", "backslash-before-space"])
def test_a_line_of_the_server_or_a_library_is_cleaned(line, kept):
    from it_support import logquery

    one = value()
    cleaned = logquery.clean(line.format(v=one))
    assert_absent(cleaned, one)
    for part in kept:
        assert part in cleaned
    assert logquery.clean(cleaned) == cleaned


@pytest.mark.parametrize("message, args, kept", [
    ("peer=%s, path=%r, %d more not logged since the last line", ("203.0.113.7", '/query_string="x', 3),
     """path='/query_string="*** 3 more not logged since the last line"""),
    ("admin API %r refused: client %r is outside admin_allowed_networks", ('/query_string="x', "203.0.113.7"),
     "refused: client '203.0.113.7' is outside admin_allowed_networks"),
    ("tunnel up %s host=%r v=%r", ("pc1", 'query_string="x', "1.2.3"), """host='query_string="*** v='1.2.3'"""),
], ids=["count", "address", "version"])
def test_quoted_text_in_a_relay_line_keeps_the_fields_after_it(message, args, kept):
    from it_support import logquery

    assert kept in logquery.clean(message % args, addresses_only=True)
    # the same text as values of an audit line
    told = {"first": args[0], "second": args[1], "last": "203.0.113.7"}
    assert json.loads(logquery.clean(json.dumps(told), addresses_only=True))["last"] == told["last"]


def test_ordinary_relay_text_with_a_question_mark_is_kept_and_an_address_is_not(capture):
    ordinary = 'why now?(yes) a?b ??? session=? error=none why?" see you?'
    one, two = value(), value()
    with capture() as out:
        server_config(App(), log_level="info")
        logging.getLogger("support").warning("%s | http://h/a?k=%s", ordinary, one)
        # a relay logger without a handler of its own: what writes it in a relay process is logging.lastResort
        logging.lastResort.handle(logging.LogRecord("it_support.msi", logging.WARNING, __file__, 1, "%s | /b?k=%s", (ordinary, two), None))
        text = out.getvalue()
    assert f"{ordinary} | http://h/a?***" in text
    assert f"{ordinary} | /b?***" in text
    assert_absent(text, one, two)


def test_an_audit_line_stays_valid_json(capture, env_factory):
    url, quoted = value(), value()
    ordinary = "why now?(yes) a?b ???"
    with capture() as out:
        env = env_factory()
        env.relay.audit("probe", text=ordinary, ending="q?", url=f"http://h/a?k={url}", quoted=f'say "/b?k={quoted}" twice')
        text = out.getvalue()
    lines = [line[line.index("{"):] for line in text.splitlines() if '"event": "probe"' in line]
    assert len(lines) == 2, text  # support.audit's own handler, and `support` by propagation
    for line in lines:
        told = json.loads(line)
        assert (told["text"], told["ending"]) == (ordinary, "q?")
        assert told["url"] == "http://h/a?***" and told["quoted"] == 'say "/b?***" twice'
    assert_absent(text, url, quoted)


@pytest.mark.parametrize("message, args, kept", [
    ('%s - "%s %s HTTP/%s" %d %s', ("127.0.0.1:1", "GET", "/p?k={v}", "1.1", 200, "more"), "/p?***"),
    ("%s %s %d", ("127.0.0.1:1", "/p?k={v}", 200), "/p?***"),
    ("%s", ("/p?k={v}", "more"), "uvicorn.access"),  # the arguments do not even fit the message
], ids=["more-arguments", "fewer-arguments", "arguments-that-do-not-fit"])
def test_an_access_line_of_an_unknown_form_is_cleaned_not_let_through(capture, message, args, kept):
    one = value()
    with capture() as out:
        server_config(App(), log_level="info")
        logging.getLogger("uvicorn.access").info(message, *[a.format(v=one) if isinstance(a, str) else a for a in args])
        text = out.getvalue()
    assert_absent(text, one)
    assert kept in text  # the line is written, not lost
    assert "Arguments:" not in text and "Logging error" not in text, text


def test_the_coloured_text_the_traceback_and_the_stack_are_cleaned(capture):
    coloured, inner, outer = value(), value(), value()
    with capture(tty=True) as out:
        server_config(App(), log_level="info")
        log = logging.getLogger("uvicorn.error")
        log.info("plain %s", f"/p?k={coloured}", extra={"color_message": "coloured %s"})
        try:
            try:
                raise ValueError(f"inner http://h/a?k={inner}")
            except ValueError as exc:
                raise RuntimeError(f"outer http://h/b?k={outer}") from exc
        except RuntimeError:
            log.error("failed", exc_info=True)
        log.warning("with a stack", stack_info=True)  # http://h/stack?k=written-in-this-source-line
        text = out.getvalue()
    assert "coloured /p?***" in text
    assert "ValueError: inner http://h/a?***" in text and "RuntimeError: outer http://h/b?***" in text
    assert "Stack (most recent call last):" in text and "http://h/stack?***" in text
    assert_absent(text, coloured, inner, outer, "written-in-this-source-line")


def test_a_line_that_cannot_be_written_is_reported_without_the_query(capture, monkeypatch):
    one = value()
    with capture() as out:
        server_config(App(), log_level="info")
        with monkeypatch.context() as patch:
            other = Output()
            patch.setattr(sys, "stderr", other)  # the handler keeps the stream it was made with
            out.broken = True
            logging.getLogger("uvicorn.error").warning("GET %s", f"/p?k={one}")
            out.broken = False
    text = other.getvalue()
    assert "/p?***" in text, text
    assert_absent(text, one)


def test_building_the_configuration_again_gives_one_marked_line_each(capture):
    asked, warned = value(), value()
    app = App()
    with capture() as out:
        server_config(app, log_level="info")
        server_config(app, log_level="info")
        with served(app) as port:
            assert httpx.get(f"http://127.0.0.1:{port}/page?k={asked}", trust_env=False).status_code == 200
            wait_for(out, request_line("GET", "/page", 200))
            logging.getLogger("support").warning("about /w?k=%s", warned)
        text = out.getvalue()
    assert text.count("GET /page") == 1 and text.count("about /w?***") == 1, text
    assert "?***?***" not in text
    assert_absent(text, asked, warned)


# ------------------------------------------------------------------ a relay process

def process_environment(tmp_path: Path) -> dict[str, str]:
    """No setting of the runner's, the relay's directories below `tmp_path`, and the same package as the tests import."""
    environ = {k: v for k, v in os.environ.items() if not k.startswith("IT_SUPPORT_")}
    for name in ("data", "storage", "dist"):
        (tmp_path / name).mkdir()
        environ[f"IT_SUPPORT_{name.upper()}_DIR"] = str(tmp_path / name)
    environ["PYTHONPATH"] = str(Path(it_support.__file__).resolve().parents[1])
    environ["PYTHONUNBUFFERED"] = "1"
    return environ


def test_the_log_of_it_support_serve(tmp_path):
    """The real order of `serve`: the configuration is built first, the application and its handlers are imported when the
    server loads, and uvicorn writes at its own level."""
    health, ticket, tunnel = value(), value(), value()
    code = "import sys; from it_support.cli import main; main(sys.argv[1:])"
    process = subprocess.Popen([sys.executable, "-c", code, "serve", "--host", "127.0.0.1", "--port", "0"], cwd=tmp_path,
                               env=process_environment(tmp_path), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               text=True, errors="replace")
    lines: queue.Queue[str | None] = queue.Queue()

    def read() -> None:
        for line in process.stdout:
            lines.put(line)
        lines.put(None)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    log: list[str] = []
    try:
        port = None
        while port is None:
            line = lines.get(timeout=60)
            assert line is not None, "the relay ended:\n" + "".join(log)[-3000:]
            log.append(line)
            started = re.search(r"Uvicorn running on http://127\.0\.0\.1:(\d+)", line)
            port = int(started.group(1)) if started else None

        async def go():
            async with httpx.AsyncClient(trust_env=False) as c:
                assert (await c.get(f"http://127.0.0.1:{port}/healthz?x={health}")).status_code == 200
                assert (await c.get(f"http://127.0.0.1:{port}/dist/quick?k={ticket}")).status_code == 403
            async with websockets.connect(f"ws://127.0.0.1:{port}/tunnel?k={tunnel}"):
                pass

        run(go())
        process.terminate()
        process.wait(30)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(10)
    reader.join(10)
    while not lines.empty():
        log.append(lines.get() or "")
    text = "".join(log)
    assert re.search(request_line("GET", "/healthz", 200), text), text[-3000:]
    assert re.search(request_line("GET", "/dist/quick", 403), text), text[-3000:]
    assert re.search(socket_line("/tunnel", r"\[accepted\]"), text), text[-3000:]
    assert_absent(text, health, ticket, tunnel)


# The address comes as an argument: no source line of a traceback holds it.
NO_HANDLER_PROBE = """
import asyncio, logging, sys

import uvloop

from it_support.cli import server_config


async def app(scope, receive, send):
    pass


server_config(app)
address = "http://h/p?k=" + sys.argv[1]
logging.getLogger("it_support.probe").warning("warning about %s", address)


async def main():
    failure = RuntimeError("cannot fetch " + address)
    asyncio.get_running_loop().call_exception_handler({"message": "callback failed", "exception": failure})


uvloop.run(main())
"""


def test_lines_that_no_handler_takes(tmp_path):
    """In a relay process the root logger has no handler: asyncio's errors and the relay's loggers without one are written
    by logging.lastResort (under pytest the root logger has handlers, so this needs a process of its own)."""
    one = value()
    done = subprocess.run([sys.executable, "-c", NO_HANDLER_PROBE, one], cwd=tmp_path, env=process_environment(tmp_path),
                          capture_output=True, text=True, errors="replace", timeout=60)
    text = done.stdout + done.stderr
    assert done.returncode == 0, text[-3000:]
    assert "warning about http://h/p?***" in text, text[-3000:]
    assert "callback failed" in text and "RuntimeError: cannot fetch http://h/p?***" in text, text[-3000:]
    assert_absent(text, one)
