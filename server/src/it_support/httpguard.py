# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The limits of an HTTP connection (PROTOCOL.md "Request headers" and "Answers and requests sent ahead"): time and size limits of
a request's headers, and of what is left of a request that is answered already; a time credit for an answer the client does not
take; no reading while a request waits for its turn; the end of a connection after an upgrade the relay does not take; and the
end of one that is to close while the body of its request still comes in.

uvicorn's httptools protocol has none of these. Whenever no request is being served, one of the timers here (or uvicorn's
keep-alive timer) must be running; while an answer is under way or data waits for the client, the looks at the credit go on.
A connection ended for an answer that was not read, or for a size that cannot be answered with the 431, would leave no trace:
each kind is logged, at most one line in ``ABORT_LOG_EVERY_S`` for the whole process. ``self_check()`` runs the installed uvicorn
and httptools through the same code before the relay starts."""
from __future__ import annotations

import asyncio
import logging
import re
import socket
import struct
import time
from typing import Any, Callable

from starlette.requests import HTTPConnection
from uvicorn import __version__ as uvicorn_version
from uvicorn.config import Config
from uvicorn.protocols.http.flow_control import FlowControl
from uvicorn.protocols.http.httptools_impl import STATUS_LINE, HttpToolsProtocol
from uvicorn.server import ServerState

from . import clientip, logquery, wsguard

try:
    import fcntl
    import termios
except ImportError:  # no POSIX: the transport's buffer is the measure
    fcntl = termios = None

# Read at use time.
HEADERS_DEADLINE_S = 30.0  # for all headers of a request: from the connection, later from the request's first byte
REST_DEADLINE_S = 30.0  # from an answer to the end of a request that was not all there
MAX_HEADERS = 64 * 1024  # request line and header lines as sent; also the trailer fields of a chunked body
REFUSAL_LINGER_S = 2.0  # to read the last answer and close, for a client whose request is not all read
ABORT_LOG_EVERY_S = 60.0  # between two lines of one kind about connections the relay ended
ANSWER_CREDIT_S = 600.0  # a connection's time for data the client has not acknowledged
ANSWER_RATE = 2048  # bytes acknowledged that buy one second back
ANSWER_LOOK_S = 5.0  # between two looks at a connection that has an answer under way
LINGER_LOOK_S = 0.25  # the same while a connection that is to end waits for its last answer to be taken, but only
LINGER_QUICK_S = 5.0  # for this long after its sending side is closed; then ANSWER_LOOK_S again
_SLICE = 4096  # of a chunked body, the parser is fed at most this much, then the bytes that are no body are counted

_TEXT = re.compile(rb"[^\r\n]")
_TOO_LARGE = b'{"error":"headers_too_large"}'
_BODY_REFUSED = b'{"error":"upgrade_with_body"}'
_TCP_INFO = getattr(socket, "TCP_INFO", None)
_ACKED = struct.Struct("=120xQ")  # tcpi_bytes_acked of Linux' struct tcp_info; 128 bytes
_kernel_ok = True  # whether the kernel's numbers are used; self_check() finds out
_LOG = logging.getLogger("support")
_abort_logged_at: float | None = None  # of the last such line
_aborts_omitted = 0  # since that line
_cut_logged_at: float | None = None  # the same two for the line about an answer that was not read
_cuts_omitted = 0


def _kernel_count(sock: Any) -> tuple[int, int]:
    """Bytes the peer has acknowledged, and bytes in the socket that it has not."""
    # in this order: an acknowledgement between the two then counts in the client's favour
    (acked,) = _ACKED.unpack(sock.getsockopt(socket.IPPROTO_TCP, _TCP_INFO, _ACKED.size))  # a shorter answer does not unpack
    (unacked,) = struct.unpack("=i", fcntl.ioctl(sock.fileno(), termios.TIOCOUTQ, bytes(4)))  # sent and not sent alike
    return acked, unacked


def _kernel_counts_work() -> bool:
    """Whether the operating system's numbers are right, tried on a TCP connection over the loopback. They are missing, short or
    not filled in on some systems and sandboxes."""
    try:
        with socket.create_server(("127.0.0.1", 0)) as server:
            server.settimeout(2)
            with socket.create_connection(server.getsockname(), timeout=2):
                near, _ = server.accept()
                with near:
                    near.settimeout(2)
                    before, _ = _kernel_count(near)
                    near.sendall(bytes(1000))
                    for _ in range(400):  # 2 s
                        if _kernel_count(near) == (before + 1000, 0):
                            return True
                        time.sleep(0.005)
    except (OSError, TypeError, AttributeError, struct.error):
        pass
    return False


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


def _refusal(body: bytes, content_type: bytes) -> Callable[..., Any]:
    """An application that answers 400 in place of the relay's. The request's body is not asked for."""
    async def app(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 400,
                    "headers": [(b"content-type", content_type), (b"content-length", b"%d" % len(body))]})
        await send({"type": "http.response.body", "body": body})

    return app


_refuse_body = _refusal(_BODY_REFUSED, b"application/json")  # an upgrade that is not taken and announces a body
_refuse_broken = _refusal(b"Invalid HTTP request received.", b"text/plain; charset=utf-8")  # a waiting request with a broken body


class _Flow(FlowControl):
    """While a request waits for its turn reading stays paused, whoever asks to resume it."""

    def __init__(self, transport: asyncio.Transport, held: Callable[[], bool]) -> None:
        super().__init__(transport)
        self._held = held

    def resume_reading(self) -> None:
        if not self._held():
            super().resume_reading()


class _Transport:
    """The transport as uvicorn sees it. uvicorn closes a connection from the middle of its own code, so ``close()`` asks the
    protocol first, and a connection that only waits for its end counts as closing."""

    def __init__(self, real: asyncio.Transport, proto: RelayHttpProtocol) -> None:
        self.real, self._proto = real, proto

    def __getattr__(self, name: str) -> Any:
        return getattr(self.real, name)

    def is_closing(self) -> bool:
        return self._proto._ending or self.real.is_closing()

    def close(self) -> None:
        self._proto._close(self.real)


class RelayHttpProtocol(HttpToolsProtocol):
    """uvicorn's httptools protocol with the limits. The parser does not say how far into the data it has got, so it is fed in
    slices that end where headers or a body of a declared length end, and the raw bytes are counted. Where a chunked body ends is
    not known ahead: a request that begins in such a slice has all of the slice but the body counted as its headers, so behind a
    chunked body up to ``_SLICE`` bytes more than its own may count.

    A request that waits behind an answer pauses the reading, and what is read already is parsed when its turn comes. While an
    answer is under way or data waits for the client, a timer looks at what the client has acknowledged."""

    def __init__(self, config: Config, server_state: ServerState, app_state: dict[str, Any], _loop: asyncio.AbstractEventLoop | None = None) -> None:
        super().__init__(config, server_state, app_state, _loop)
        self._timer: asyncio.TimerHandle | None = None  # a deadline, or the linger after the last answer
        self._begun = False  # a request has begun and is not complete
        self._reading_body = False  # its headers are complete
        self._body_left: int | None = None  # of a declared length, what the parser has not passed on yet (0: no body); None: chunked
        self._head_size = 0  # raw bytes of headers that are not complete yet
        self._tail = b""  # the last three of them: the blank line may be cut between two reads
        self._framing = 0  # raw bytes of a chunked body since its last data: the trailer fields are among them
        self._head_done = False  # these two are about the slice being parsed
        self._body_seen = 0
        self._ignoring = False  # no further request is taken from this connection: what still comes in is thrown away
        self._handed_over = False
        self._ending = False  # the last answer is written: what still comes in is thrown away until the connection ends
        self._quick_until = 0.0  # in the loop's time: up to then an ending connection is looked at every LINGER_LOOK_S
        self._look_timer: asyncio.TimerHandle | None = None  # the next look at the time credit
        self._sock: Any = None  # to ask the kernel; None: the transport's buffer is the measure
        self._credit = ANSWER_CREDIT_S
        self._looked_at = self.loop.time()
        self._acked = 0  # at the last look
        self._mark = 0  # then: acknowledged and waiting together
        self._passed = self._level = 0  # without the kernel's numbers: bytes that left the write buffer, and its last known size
        self._serving: Any = None  # the cycle that is being answered, or was last; self.cycle is the last one read
        self._held = b""  # read, and not parsed before the queue is empty

    def connection_made(self, transport: asyncio.Transport) -> None:  # type: ignore[override]
        super().connection_made(_Transport(transport, self))  # type: ignore[arg-type]
        self.flow = _Flow(transport, lambda: bool(self.pipeline) and not self._ignoring)
        self._sock = transport.get_extra_info("socket") if _kernel_ok else None
        self._arm(HEADERS_DEADLINE_S)

    def connection_lost(self, exc: Exception | None) -> None:
        self._disarm()
        self._stop_looking()  # the socket may be closed already: nothing asks it from here on
        self._sock, self._held = None, b""
        self.pipeline.clear()  # those were never started
        # uvicorn tells the last request read; the one being answered may be another. Told before a waiting send is woken.
        if self._serving is not None and not self._serving.response_complete:
            self._disconnect(self._serving)
        super().connection_lost(exc)
        self._unset_keepalive_if_required()  # uvicorn leaves it when the connection ends with an error

    def data_received(self, data: bytes) -> None:
        if self._ending or self._ignoring:
            return
        if self.pipeline:  # a read that was on its way when reading was paused
            self._held += data
            return
        self._feed(data)

    def _feed(self, data: bytes, held: bool = False) -> None:
        """Parse ``data`` until a request has to wait for its turn; the rest is held. ``held``: it was held until now."""
        start = 0
        while start < len(data):
            in_body = self._reading_body
            chunked = in_body and self._body_left is None
            if not in_body:
                room = MAX_HEADERS - self._head_size
                if room <= 0:
                    if held:  # the answer under way ends first, then the connection, without the 431
                        _log_abort(self.client)
                        self._end_after_answers()
                        return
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
            if self._ignoring:  # what follows in this read is not for the parser
                break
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
            if self.pipeline:  # one request waits: the rest until its turn
                self._held = data[start:]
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

    def send_400_response(self, msg: str) -> None:
        """For data the parser cannot take: between requests or in headers, or in the body of the last request read. A 400 never
        goes ahead of an answer that is due, or into one."""
        cycle = self.cycle
        if cycle is None or cycle.response_complete:
            self._send_400(msg)
        elif not cycle.more_body:  # behind an answer that is due
            self._end_after_answers()
        elif self.pipeline:  # in the body of a request that waits: it is refused in its turn
            self.pipeline[0] = (cycle, _refuse_broken)
            self._end_after_answers()
        else:  # in the body of the request being answered
            self._disconnect(cycle)
            if cycle.response_started:
                self.transport.close()
            else:
                cycle.response_complete = True  # by this 400; the application, disconnected, writes nothing
                self._send_400(msg)

    def _send_400(self, msg: str) -> None:
        """uvicorn's 400. It is no application's answer, so no look may be due: what stays of it in the write buffer is watched
        as that of an answer is."""
        super().send_400_response(msg)
        self._start_looking()

    def _end_after_answers(self) -> None:
        """What still comes in is thrown away, and the connection closes with the last answer that is due."""
        self._ignoring = True
        self.cycle.keep_alive = False
        self.flow.resume_reading()

    @staticmethod
    def _disconnect(cycle: Any) -> None:
        """Its application is told that the client is gone, and writes nothing more."""
        cycle.disconnected = True
        cycle.waiting_for_100_continue = False
        cycle.message_event.set()

    def _should_upgrade(self) -> bool:
        # behind an unfinished answer it is not taken: the hand-over is for a connection that owes no answer
        return super()._should_upgrade() and (self.cycle is None or self.cycle.response_complete)

    # parser callbacks
    def on_message_begin(self) -> None:
        self._begun = True
        super().on_message_begin()

    def on_headers_complete(self) -> None:
        self._disarm()
        self._reading_body = self._head_done = True
        self._framing = 0
        self._ignoring = self.parser.should_upgrade() and not self._should_upgrade()
        chunked = any(name == b"transfer-encoding" for name, _ in self.headers)
        self._body_left = next((int(value) for name, value in self.headers if name == b"content-length"), None if chunked else 0)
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
        self._end_after_answers()  # uvicorn pauses reading behind an unfinished answer: what comes in is to be read and dropped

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

    def _start_asgi_task(self, cycle: Any, app: Any) -> None:  # every answer starts here, those of waiting requests too
        app, cycle.scope = logquery.without_query(app, cycle.scope)  # uvicorn writes its lines from cycle.scope
        self._serving = cycle
        super()._start_asgi_task(cycle, app)
        self._start_looking()

    def on_response_complete(self) -> None:
        queued = bool(self.pipeline)  # then the answered request is complete, and the next one is served now
        super().on_response_complete()
        if self.transport.is_closing():
            return
        if queued:
            if not self.pipeline:  # no request waits any more
                held, self._held = self._held, b""
                self.flow.resume_reading()  # first: feeding may pause it again (a queue, or a body over the high-water mark)
                if held:
                    self._feed(held, held=True)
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
        self._stop_looking()  # and limits of its own on what is not read
        self.transport = self.transport.real  # type: ignore[attr-defined]  # it closes its connection itself
        super().handle_websocket_upgrade()

    def _refuse(self, *, may_answer: bool) -> None:
        """Headers over the limit. The answer is written and the sending side closed, and what still comes in is thrown away for a
        moment: closing at once, with data unread, would reset the connection and the client would lose the answer."""
        self._ending = True
        self._unset_keepalive_if_required()
        self._stop_looking()  # the time to read the 431 is shorter than any credit
        if not may_answer:  # an answer is under way or given: nothing may be written into or after it
            _log_abort(self.client)
            self.transport.abort()
            return
        if self.cycle is not None:  # an application that waits for a body gets a disconnect and writes nothing
            self._disconnect(self.cycle)
        head = [STATUS_LINE[431], *(name + b": " + value + b"\r\n" for name, value in self.server_state.default_headers),
                b"content-type: application/json\r\ncontent-length: %d\r\nconnection: close\r\n\r\n" % len(_TOO_LARGE)]
        self.transport.write(b"".join(head) + _TOO_LARGE)
        self._half_close()
        self._arm(REFUSAL_LINGER_S)

    def _body_is_due(self) -> bool:
        """The last request read has its whole answer, and its body is not all here."""
        return self._reading_body and self._body_left != 0 and (self.cycle is None or self.cycle.response_complete)

    def _close(self, transport: asyncio.Transport) -> None:
        """``close()`` as uvicorn calls it. With a body still to come behind the answer, closing at once would reset the
        connection and the client could lose the answer. So the sending side is closed, what comes in is thrown away, and from
        when a look finds that the client has taken the answer (up to ``ANSWER_LOOK_S`` late for a slow client) the connection
        lasts ``REFUSAL_LINGER_S`` more."""
        if self._ending:
            return
        if transport.is_closing() or not self._body_is_due():
            transport.close()
            return
        self._disarm()  # the time for the rest of a request, when a kept connection is closed
        self._half_close()
        self._look()  # when nothing waits for the client, the last timer starts here

    def _half_close(self) -> None:
        """The last answer is written: close the sending side, and read on to throw away what comes in."""
        self._ending = True
        self._quick_until = self.loop.time() + LINGER_QUICK_S
        self._unset_keepalive_if_required()
        if self.transport.can_write_eof():
            try:
                self.transport.write_eof()
            except OSError:  # the client has reset the connection just now
                self.transport.abort()
                return
        self.flow.resume_reading()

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

    # the time credit of an answer: the looks go on while close() waits for the write buffer to drain
    def _look(self) -> None:
        """The credit runs down while something that waited for the client at the last look still waits, comes back while
        nothing that old does, and grows with what the client has acknowledged since. At zero the connection is aborted. (What
        waits only since the last look costs nothing: a quiet event stream has its latest ping on the way at any moment.)"""
        self._stop_looking()
        now = self.loop.time()
        elapsed, self._looked_at = now - self._looked_at, now
        acked, waiting = self._progress()
        self._credit += (elapsed if acked >= self._mark else -elapsed) + (acked - self._acked) / ANSWER_RATE
        self._credit = min(ANSWER_CREDIT_S, self._credit)
        self._acked, self._mark = acked, acked + waiting
        if self._credit <= 0:
            try:
                self._log_cut()
            finally:  # no timer is left: without the abort the connection would stay
                self.transport.abort()
        elif self._ending and not waiting:  # the client has taken the last answer
            if self._timer is None:  # neither later looks nor later bytes extend it
                self._arm(REFUSAL_LINGER_S)
        elif waiting or (self.cycle is not None and not self.cycle.response_complete):
            delay = LINGER_LOOK_S if self._ending and now < self._quick_until else ANSWER_LOOK_S
            self._look_timer = self.loop.call_later(min(delay, self._credit), self._look)

    def _progress(self) -> tuple[int, int]:
        """Bytes the client has taken so far (without the kernel's numbers: bytes that left the write buffer), and bytes waiting."""
        if self._sock is not None:
            try:
                acked, unacked = _kernel_count(self._sock)
                return acked, unacked + self.transport.get_write_buffer_size()
            except (OSError, TypeError, AttributeError, struct.error):
                self._sock, self._passed, self._level = None, self._acked, 0  # the count goes on from where it is
        self._note_level()
        return self._passed, self._level

    def _note_level(self) -> None:
        level = self.transport.get_write_buffer_size()
        self._passed += max(0, self._level - level)
        self._level = level

    # without the kernel's numbers a buffer that empties and fills again between two looks is seen here
    def pause_writing(self) -> None:
        if self._sock is None:
            self._note_level()
        super().pause_writing()

    def resume_writing(self) -> None:
        if self._sock is None:
            self._note_level()
        super().resume_writing()

    def _start_looking(self) -> None:
        if self._look_timer is None:
            self._look_timer = self.loop.call_later(ANSWER_LOOK_S, self._look)

    def _stop_looking(self) -> None:
        if self._look_timer is not None:
            self._look_timer.cancel()
            self._look_timer = None

    def _log_cut(self) -> None:
        """Warn that a connection was ended for an answer that was not read, or only count it for the next line. Of what the client
        sent, its address behind a trusted proxy and the path without the query are logged, shortened and escaped."""
        global _cut_logged_at, _cuts_omitted
        now = time.monotonic()
        if _cut_logged_at is not None and now - _cut_logged_at < ABORT_LOG_EVERY_S:
            _cuts_omitted += 1
            return
        scope = self._serving.scope if self._serving is not None else self.scope  # a 400 to a first request has no cycle
        client = clientip.client_ip(HTTPConnection(scope), self.app_state.get("trusted_proxies", ()))
        _LOG.warning("http: an answer was not read in time, connection ended: peer=%s, client=%r, path=%r, "
                     "%d more not logged since the last line", self.client[0] if self.client else "unknown", client[:64],
                     scope.get("raw_path", b"").decode("latin-1")[:100], _cuts_omitted)
        _cut_logged_at, _cuts_omitted = now, 0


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

    def get_write_buffer_size(self) -> int:
        return 0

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
        if scope["path"] == "/limit-check-long":  # for a peer that does not read: more than the system's buffers take
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-length", b"%d" % (2 << 20))]})
            await send({"type": "http.response.body", "body": bytes(2 << 20)})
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

    proto, transport, answered = connect()
    proto.data_received((start + b"\r\n") * 3)  # nothing is awaited: the first answer is not under way yet
    expect(len(proto.pipeline) == 1 and not transport.reading, "requests sent ahead are read on")
    proto.flow.resume_reading()
    expect(not transport.reading, "requests sent ahead are read on")
    for _ in range(3):
        await asyncio.wait_for(answered.get(), 2)
    expect(transport.reading, "requests sent ahead are read on")

    proto, transport, answered = connect()
    proto.data_received(start + b"\r\n")
    proto.data_received(wsguard._UPGRADE)
    expect(transport.proto is proto, "an upgrade behind an unfinished answer is handed over")
    for _ in range(2):
        await asyncio.wait_for(answered.get(), 2)
    expect(transport.closing, "an upgrade behind an unfinished answer does not end its connection")

    for transport in transports:
        transport.abort()
    await asyncio.sleep(0)

    await _probe_credit(config, server_state)

    proto, transport, answered = connect()
    proto.data_received(b"POST /limit-check HTTP/1.1\r\nHost: relay\r\nContent-Length: 4\r\nConnection: close\r\n\r\n")
    expect(await answered_200(transport, answered) and transport.eof and not transport.closing and due(proto, 2),
           "a connection with a body still to come is closed at once with the answer")
    timer = proto._timer
    proto.data_received(b"abcd" + start + b"\r\n")
    expect(proto._timer is timer and answered.empty() and proto in server_state.connections,
           "bytes after the last answer are not thrown away")
    proto.shutdown()
    expect(not transport.closing, "a shutdown closes a connection that waits for its end at once")
    proto._expired()
    expect(transport.aborted, "a connection that waits for its end is not ended")
    await asyncio.sleep(0)


async def _probe_credit(config: Config, server_state: ServerState) -> None:
    """The time credit of an answer, on a TCP connection over the loopback with small buffers. The time is moved by hand."""
    expect = wsguard._expect
    loop = asyncio.get_running_loop()
    with socket.create_server(("127.0.0.1", 0)) as server, socket.socket() as peer:
        server.settimeout(2)
        peer.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)  # before connect: it sets the window
        peer.settimeout(2)
        peer.connect(server.getsockname())
        near, _ = server.accept()
        relay = None
        try:
            near.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            relay, proto = await loop.connect_accepted_socket(
                lambda: config.http_protocol_class(config=config, server_state=server_state, app_state={}), near)
            proto.logger, proto.access_log = wsguard._QUIET, False
            proto._log_cut = lambda: None  # no line, and the minute is not used up
            peer.sendall(b"GET /limit-check-long HTTP/1.1\r\nHost: relay\r\n\r\n")
            peer.setblocking(False)
            for _ in range(400):  # 2 s
                if relay.get_write_buffer_size():
                    break
                await asyncio.sleep(0.005)
            expect(relay.get_write_buffer_size() > 0 and proto._look_timer is not None, "an answer is not watched")
            proto._look()
            proto._looked_at -= 400
            proto._look()
            expect(proto._credit < 300, "a peer that does not read uses up no time")
            before = proto._credit

            async def take() -> None:
                left = 1 << 20
                while left > 0 and (chunk := await loop.sock_recv(peer, 65536)):
                    left -= len(chunk)

            try:
                await asyncio.wait_for(take(), 2)
            except asyncio.TimeoutError:  # the numbers below say whether it was enough
                pass
            proto._look()
            expect(before + 200 < proto._credit <= 600, "reading gives no time back")
            proto._looked_at -= 660  # 600 s at most are left; the rest is for what is acknowledged between the two looks
            proto._look()
            expect(relay.is_closing(), "a peer that does not read is not ended")
        finally:
            if relay is None:
                near.close()
            else:
                relay.abort()
                await asyncio.sleep(0)  # connection_lost runs, and the transport closes its socket


def self_check() -> None:
    """Run the installed parser through the limits; ``wsguard.LimitCheckError`` when one does not hold. Also finds out whether
    the operating system reports acknowledged bytes; the start does not depend on that."""
    global _kernel_ok
    _kernel_ok = _kernel_counts_work()
    why = wsguard.run_check(_probe)
    if why:
        raise wsguard.LimitCheckError(f"the limits on HTTP headers and answers do not work with the installed "
                                      f"uvicorn {uvicorn_version}: {why}; the relay does not start")
