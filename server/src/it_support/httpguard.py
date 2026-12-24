# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Time and size limits of an HTTP request's headers, and of what is left of a request that is answered already; and the end of
a connection after an upgrade the relay does not take (PROTOCOL.md "Request headers").

uvicorn's httptools protocol has neither: whenever no request is being served, one of the timers here (or uvicorn's keep-alive
timer) must be running. A refusal for size that cannot be answered with the 431 ends the connection, which would leave no trace:
it is logged, at most one line in ``ABORT_LOG_EVERY_S`` for the whole process. ``self_check()`` runs the installed uvicorn and
httptools through the same code before the relay starts."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Any

from uvicorn import __version__ as uvicorn_version
from uvicorn.config import Config
from uvicorn.protocols.http.httptools_impl import STATUS_LINE, HttpToolsProtocol
from uvicorn.server import ServerState

from . import wsguard

# Read at use time.
HEADERS_DEADLINE_S = 30.0  # for all headers of a request: from the connection, later from the request's first byte
REST_DEADLINE_S = 30.0  # from an answer to the end of a request that was not all there
MAX_HEADERS = 64 * 1024  # request line and header lines as sent; also the trailer fields of a chunked body
REFUSAL_LINGER_S = 2.0  # a refused client has this long to read the answer and close
ABORT_LOG_EVERY_S = 60.0  # between two lines about connections ended without the 431
_SLICE = 4096  # of a chunked body, the parser is fed at most this much, then the bytes that are no body are counted

_TEXT = re.compile(rb"[^\r\n]")
_TOO_LARGE = b'{"error":"headers_too_large"}'
_BODY_REFUSED = b'{"error":"upgrade_with_body"}'
_LOG = logging.getLogger("support")
_abort_logged_at: float | None = None  # of the last such line
_aborts_omitted = 0  # since that line


def _log_abort(peer: tuple[str, int] | None) -> None:
    """Warn that a connection was ended without the 431, or only count it for the next line. Nothing the client sent is logged."""
    global _abort_logged_at, _aborts_omitted
    now = time.monotonic()
    if _abort_logged_at is not None and now - _abort_logged_at < ABORT_LOG_EVERY_S:
        _aborts_omitted += 1
        return
    _LOG.warning("http: headers or trailers over the limit of %d bytes, connection ended without a 431: peer=%s, "
                 "%d more not logged since the last line", MAX_HEADERS, peer[0] if peer else "unknown", _aborts_omitted)
    _abort_logged_at, _aborts_omitted = now, 0


async def _refuse_body(scope: Any, receive: Any, send: Any) -> None:
    """In place of the relay's application for an upgrade that is not taken and announces a body. The body is not asked for."""
    await send({"type": "http.response.start", "status": 400,
                "headers": [(b"content-type", b"application/json"), (b"content-length", b"%d" % len(_BODY_REFUSED))]})
    await send({"type": "http.response.body", "body": _BODY_REFUSED})


class RelayHttpProtocol(HttpToolsProtocol):
    """uvicorn's httptools protocol with the limits. The parser does not say how far into the data it has got, so it is fed in
    slices that end where headers or a body of a declared length end, and the raw bytes are counted. Where a chunked body ends is
    not known ahead: a request that begins in such a slice has all of the slice but the body counted as its headers, so behind a
    chunked body up to ``_SLICE`` bytes more than its own may count."""

    def __init__(self, config: Config, server_state: ServerState, app_state: dict[str, Any], _loop: asyncio.AbstractEventLoop | None = None) -> None:
        super().__init__(config, server_state, app_state, _loop)
        self._timer: asyncio.TimerHandle | None = None  # a deadline, or the linger after a refusal
        self._begun = False  # a request has begun and is not complete
        self._reading_body = False  # its headers are complete
        self._body_left: int | None = None  # of a declared length, what the parser has not passed on yet; None: chunked
        self._head_size = 0  # raw bytes of headers that are not complete yet
        self._tail = b""  # the last three of them: the blank line may be cut between two reads
        self._framing = 0  # raw bytes of a chunked body since its last data: the trailer fields are among them
        self._head_done = False  # these two are about the slice being parsed
        self._body_seen = 0
        self._ignoring = False  # after an upgrade that is not taken: what still comes in is thrown away
        self._handed_over = False
        self._refused = False

    def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
        super().connection_made(transport)
        self._arm(HEADERS_DEADLINE_S)

    def connection_lost(self, exc: Exception | None) -> None:
        self._disarm()
        super().connection_lost(exc)
        self._unset_keepalive_if_required()  # uvicorn leaves it when the connection ends with an error

    def data_received(self, data: bytes) -> None:
        if self._refused or self._ignoring:
            return
        start = 0
        while start < len(data):
            in_body = self._reading_body
            chunked = in_body and self._body_left is None
            if not in_body:
                room = MAX_HEADERS - self._head_size
                if room <= 0:
                    self._refuse(may_answer=self.cycle is None or self.cycle.response_complete)
                    return
                end = min(self._blank_line_end(data, start), start + room)
            elif self._body_left:
                end = min(start + self._body_left, len(data))
            else:
                end = min(start + _SLICE, len(data))
            piece, start = data[start:end], end
            self._head_done, self._body_seen = False, 0
            super().data_received(piece)
            if self._handed_over or self.transport.is_closing():
                return
            if not in_body and not self._head_done:
                self._head_size += len(piece)
                self._tail = (self._tail + piece[-3:])[-3:]
            elif self._begun and not self._reading_body:  # the next request's headers began in this slice: count them,
                self._head_size = len(piece) - self._body_seen  # and their blank line may be cut at its end
                self._tail = piece[-3:]
            if chunked:
                if self._body_seen:
                    self._framing = 0
                self._framing += len(piece) - self._body_seen
                if self._framing > MAX_HEADERS:
                    self._refuse(may_answer=not self.pipeline and not self.cycle.response_started)
                    return
            if self._ignoring:  # what follows the headers in this read is not for the parser either
                break
        self._watch()

    def _blank_line_end(self, data: bytes, start: int) -> int:
        """The position after the next blank line, which may have begun in an earlier read; the end of ``data`` if there is none."""
        if self._begun:
            at = (self._tail + data[start:start + 3]).find(b"\r\n\r\n")
            if at >= 0:
                return start + at + 4 - len(self._tail)
        else:  # empty lines ahead of a request line end no headers: no slice for each of them
            text = _TEXT.search(data, start)
            if text is None:
                return len(data)
            start = text.start()
        at = data.find(b"\r\n\r\n", start)
        return len(data) if at < 0 else at + 4

    def _watch(self) -> None:
        """After a read: when no request is being served, something must be counting down."""
        if self._reading_body or (self.cycle is not None and not self.cycle.response_complete):
            return
        if self._begun or self._head_size:
            if self._timer is None:  # later bytes do not extend it
                self._arm(HEADERS_DEADLINE_S)
        elif self.timeout_keep_alive_task is None:  # the rest of an answered request came, and nothing after it
            self.timeout_keep_alive_task = self.loop.call_later(self.timeout_keep_alive, self.timeout_keep_alive_handler)

    # parser callbacks
    def on_message_begin(self) -> None:
        self._begun = True
        super().on_message_begin()

    def on_headers_complete(self) -> None:
        self._disarm()
        self._reading_body = self._head_done = True
        self._framing = 0
        self._ignoring = self.parser.should_upgrade() and not self._should_upgrade()
        self._body_left = next((int(value) for name, value in self.headers if name == b"content-length"), None)
        if not self._ignoring:
            super().on_headers_complete()
            return
        # The parser ends such a request at its headers and cannot take a body: no further request is read from this connection.
        app = self.app
        if any(name == b"transfer-encoding" or (name == b"content-length" and int(value) != 0) for name, value in self.headers):
            self.app = _refuse_body
        try:
            super().on_headers_complete()  # uvicorn's own 503 still comes before either application
        finally:
            self.app = app
        self.cycle.keep_alive = False
        self.flow.resume_reading()  # uvicorn pauses it behind an unfinished answer: what comes in is to be read and dropped

    def on_body(self, body: bytes) -> None:
        self._body_seen += len(body)
        if self._body_left is not None:
            self._body_left -= len(body)
        super().on_body(body)

    def on_message_complete(self) -> None:
        # tracked here: uvicorn ignores the end of a request it has answered
        self._begun = self._reading_body = False
        self._head_size, self._tail = 0, b""
        self._disarm()
        super().on_message_complete()

    def on_response_complete(self) -> None:
        queued = bool(self.pipeline)  # then the answered request is complete, and the next one is served now
        super().on_response_complete()
        if queued or self.transport.is_closing():
            return
        if self._reading_body:  # answered before the request is all here
            delay = REST_DEADLINE_S
        elif self._begun or self._head_size:  # the next request arrived in part during the answer
            delay = HEADERS_DEADLINE_S
        else:
            return
        self._unset_keepalive_if_required()
        self._arm(delay)

    def handle_websocket_upgrade(self) -> None:
        self._handed_over = True
        self._disarm()  # the WebSocket protocol has a deadline of its own
        super().handle_websocket_upgrade()

    def _refuse(self, *, may_answer: bool) -> None:
        """Headers over the limit. The answer is written and the sending side closed, and what still comes in is thrown away for a
        moment: closing at once, with data unread, would reset the connection and the client would lose the answer."""
        self._refused = True
        self._unset_keepalive_if_required()
        if not may_answer:  # an answer is under way or given: nothing may be written into or after it
            _log_abort(self.client)
            self.transport.abort()
            return
        if self.cycle is not None:  # an application that waits for a body gets a disconnect and writes nothing
            self.cycle.disconnected = True
            self.cycle.waiting_for_100_continue = False
            self.cycle.message_event.set()
        head = [STATUS_LINE[431], *(name + b": " + value + b"\r\n" for name, value in self.server_state.default_headers),
                b"content-type: application/json\r\ncontent-length: %d\r\nconnection: close\r\n\r\n" % len(_TOO_LARGE)]
        self.transport.write(b"".join(head) + _TOO_LARGE)
        if self.transport.can_write_eof():
            self.transport.write_eof()
        self.flow.resume_reading()
        self._arm(REFUSAL_LINGER_S)

    def _arm(self, delay: float) -> None:
        self._disarm()
        self._timer = self.loop.call_later(delay, self._expired)

    def _disarm(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _expired(self) -> None:
        self._timer = None
        self.transport.abort()  # unlike close(), it does not wait for a peer that does not read


def http_options() -> dict[str, Any]:
    """The HTTP settings of the relay's ``uvicorn.Config``."""
    return {"http": RelayHttpProtocol}


# -- the check before the start: the installed parser, fed by hand through the protocol class that http_options() names

class _ProbeTransport(wsguard._ProbeTransport):
    """wsguard's, which here also keeps what is written, can be half-closed and can be handed to another protocol."""

    def __init__(self, proto: Any) -> None:
        super().__init__(proto)
        self.written = bytearray()
        self.eof = False

    def write(self, data: bytes) -> None:
        self.written += data

    def can_write_eof(self) -> bool:
        return True

    def write_eof(self) -> None:
        self.eof = True

    def set_protocol(self, protocol: Any) -> None:
        self.proto = protocol


class _ProbeWebSocket(wsguard.RelayWebSocketProtocol):
    """Quiet from the start: the upgrade request is parsed as soon as the protocol is built, and websockets would log it."""

    def __init__(self, config: Config, server_state: ServerState, app_state: dict[str, Any], _loop: asyncio.AbstractEventLoop | None = None) -> None:
        super().__init__(config, server_state, app_state, _loop)
        self.logger = self.conn.logger = wsguard._QUIET
        self.conn.debug = False


async def _probe() -> None:
    expect = wsguard._expect

    async def app(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "websocket":
            while (await receive())["type"] != "websocket.disconnect":
                pass
            return
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"0")]})
        await send({"type": "http.response.body"})
        scope["state"]["answered"].put_nowait(None)

    # no access_log=False here: uvicorn would take the handlers off its access logger for the whole process
    config = Config(app, lifespan="off", log_config=None, proxy_headers=False, **http_options(),
                    **{**wsguard.ws_options(), "ws": _ProbeWebSocket})
    config.load()
    server_state = ServerState()
    transports: list[_ProbeTransport] = []

    def connect() -> tuple[Any, _ProbeTransport, asyncio.Queue]:
        state = {"answered": asyncio.Queue()}
        proto = config.http_protocol_class(config=config, server_state=server_state, app_state=state)
        expect(isinstance(proto, RelayHttpProtocol), "the server does not use the relay's HTTP protocol")
        proto.logger, proto.access_log = wsguard._QUIET, False
        transport = _ProbeTransport(proto)
        transports.append(transport)
        proto.connection_made(transport)
        return proto, transport, state["answered"]

    def due(proto: Any, seconds: float) -> bool:
        return proto._timer is not None and proto._timer.when() - proto.loop.time() < seconds + 1

    async def answered_200(transport: _ProbeTransport, answered: asyncio.Queue) -> bool:
        try:
            await asyncio.wait_for(answered.get(), 2)
        except asyncio.TimeoutError:  # the caller's message says which request got no answer
            return False
        return transport.written.startswith(b"HTTP/1.1 200 ")

    # the numbers below are the documented ones, written out on purpose
    start = b"GET /limit-check HTTP/1.1\r\nHost: relay\r\n"

    proto, transport, answered = connect()
    expect(due(proto, 30), "a new connection has no deadline")
    timer = proto._timer
    proto.data_received(b"\r\n")
    proto.data_received(start)
    expect(proto._timer is timer, "bytes extend the deadline for the headers")
    proto._expired()
    expect(transport.aborted, "the deadline does not abort")

    proto, transport, answered = connect()
    proto.data_received(start + b"\r\n")
    expect(await answered_200(transport, answered), "a request is not answered")
    expect(proto._timer is None and proto.timeout_keep_alive_task is not None, "an answered connection is not kept alive")
    proto.data_received(b"G")
    expect(due(proto, 30) and proto.timeout_keep_alive_task is None, "the next request of a connection has no deadline")

    proto, transport, answered = connect()
    proto.data_received(b"POST /limit-check HTTP/1.1\r\nHost: relay\r\nContent-Length: 4\r\n\r\n")
    expect(await answered_200(transport, answered), "a request is not answered before its body")
    expect(due(proto, 30) and proto.timeout_keep_alive_task is None, "the rest of an answered request has no deadline")
    timer = proto._timer
    proto.data_received(b"ab")
    expect(proto._timer is timer, "bytes extend the deadline for the rest of a request")
    proto.data_received(b"cd")
    expect(proto._timer is None and proto.timeout_keep_alive_task is not None, "the rest of a request does not end its deadline")

    pad = start + b"X-Pad: "
    proto, transport, answered = connect()
    proto.data_received(pad + b"a" * (65536 - len(pad) - 4) + b"\r\n\r\n")
    expect(await answered_200(transport, answered), "headers of 64 KiB do not pass")

    proto, transport, answered = connect()
    proto.data_received(pad + b"a" * (65537 - len(pad)))
    expect(transport.written.startswith(b"HTTP/1.1 431 ") and transport.eof and due(proto, 2), "headers over 64 KiB are not refused with 431")
    proto._expired()
    expect(transport.aborted, "a refused connection is not ended")

    other = start + b"Connection: Upgrade\r\nUpgrade: h2c\r\n"
    proto, transport, answered = connect()
    proto.data_received(other + b"\r\n")
    proto.data_received(start + b"\r\n")
    expect(not proto.pipeline, "bytes after an upgrade that is not taken start a request")
    expect(await answered_200(transport, answered) and transport.closing, "an upgrade that is not taken does not end its connection")

    proto, transport, answered = connect()
    proto.data_received(other + b"Content-Length: 4\r\n\r\n")
    await asyncio.wait(server_state.tasks, timeout=2)
    expect(transport.written.startswith(b"HTTP/1.1 400 ") and transport.written.endswith(b'{"error":"upgrade_with_body"}')
           and transport.closing and answered.empty(), "an upgrade with a body is not refused with 400")

    proto, transport, answered = connect()
    proto.data_received(wsguard._UPGRADE)
    upgraded = transport.proto
    expect(isinstance(upgraded, wsguard.RelayWebSocketProtocol), "a WebSocket upgrade is not handed over")
    expect(proto._timer is None and proto.timeout_keep_alive_task is None, "an HTTP timer stays after a WebSocket upgrade")

    for transport in transports:
        transport.abort()
    await asyncio.sleep(0)


def self_check() -> None:
    """Run the installed parser through the limits; ``wsguard.LimitCheckError`` when one does not hold."""
    why = wsguard.run_check(_probe)
    if why:
        raise wsguard.LimitCheckError(f"the limits on HTTP headers do not work with the installed uvicorn {uvicorn_version}: {why}; "
                                      f"the relay does not start")
