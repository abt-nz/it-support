# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The limits of a WebSocket connection, before its login (PROTOCOL.md "Limits before login") and after it.

The relay's server starts every connection with the small message limit, and the limit is only ever raised. Until
``logged_in()`` a connection also has a budget of bytes and frames and a deadline: over any of them it is aborted. After the
login its input is parsed no further than one slice ahead of the application, a message has a limit on its fragments, the
ping answers it does not take are limited, and a close that does not finish in time ends in an abort. The two
WebSocket routes reach a connection's guard through ``scope[SCOPE_KEY]`` and refuse to serve a socket that has none.
``self_check()`` runs the installed uvicorn and websockets through the same code before the relay starts."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Callable, Coroutine

from uvicorn import __version__ as uvicorn_version
from uvicorn.config import Config
from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol
from uvicorn.server import ServerState
from websockets import __version__ as websockets_version
from websockets.exceptions import PayloadTooBig
from websockets.protocol import State

from . import logquery

if TYPE_CHECKING:
    from .loginslots import Slot

SCOPE_KEY = "it_support.ws_guard"

# Read at use time.
PRELOGIN_MAX_MESSAGE = 64 * 1024  # the server's own limit; a route only raises it
LOGGED_IN_MAX_MESSAGE = 16 * 1024 * 1024  # an exec result frame carries stdout+stderr (<=1 MiB each, JSON-escaped)
PRELOGIN_SPARE_BYTES = 16 * 1024  # the byte budget before login: the current message limit plus this (frame headers, pings)
PRELOGIN_MAX_FRAMES = 256  # data, continuation and control frames before login; a 256 KiB hello in 4 KiB fragments takes about 70
PRELOGIN_DEADLINE_S = 30.0  # from the upgrade to the login; the agent's own handshake timeout
PRELOGIN_CLOSE_S = 3.0  # an unfinished connection the relay has closed has this long to answer the close
PRELOGIN_MAX_REQUEST = 64 * 1024  # the upgrade request
LOGGED_IN_CLOSE_S = 5.0  # a logged-in connection that is being closed is aborted when it is not gone by then
MAX_FRAGMENTS = 16 * 1024  # of one message, empty ones included; 16 MiB in 4 KiB fragments is 4096
UNSENT_PONG_BYTES = 16 * 1024  # ping answers written while writing is paused
PING_INTERVAL_S = 20.0
PING_TIMEOUT_S = 20.0
_SLICE = 4096  # the parser is fed at most this much, then the frames are counted (before login) or the queue is looked at (after it)

_CHECK_TIMEOUT_S = 10.0
_LOG = logging.getLogger("support")
_refusal_logged = False


class LimitCheckError(RuntimeError):
    """The limits do not work with the installed uvicorn and websockets."""


class WsGuard:
    """The limits of one WebSocket connection until it is logged in, and its end: a close that hangs is aborted (``closing`` for a
    logged-in connection, ``abort_in`` logged in or not), and ``on_lost`` tells when the connection is gone."""

    label: str | None = None  # "tunnel ip=..." / "viewer ip=...", for log lines; None = nothing is logged
    cut_off: bool = False  # the relay itself ended this logged-in connection: no answer to its ping, or an abort
    closing_at: float | None = None  # time.monotonic() of the first decision to close (whoever started it); None: none was taken

    def __init__(self, proto: "RelayWebSocketProtocol") -> None:
        self._proto = proto
        self._logged_in = False
        self._dropped = False
        self._lost = False
        self._slot: Slot | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._due = 0.0
        self._close_timer: asyncio.TimerHandle | None = None  # of abort_in: apart from the deadline before login
        self._on_lost: list[Callable[[], None]] = []
        self.bytes_in = 0  # counted until login only
        self.frames_in = 0

    @property
    def unfinished(self) -> bool:
        return not self._logged_in

    @property
    def alive(self) -> bool:
        transport = self._proto.transport
        return not (self._dropped or self._lost) and transport is not None and not transport.is_closing()

    @property
    def message_limit(self) -> int:
        return self._proto.conn.max_message_size

    def raise_limit(self, limit: int) -> None:
        """A larger message limit from the next frame on; never lowers it. The byte budget follows."""
        self._proto.conn.max_message_size = max(self.message_limit, limit)

    def hold(self, slot: "Slot") -> None:
        """The login slot of this connection: released at the login or when the connection ends, at once when it already has."""
        if self._logged_in or self._dropped or self._lost:
            slot.release()
        else:
            self._slot = slot

    def logged_in(self) -> bool:
        """The connection leaves the deadline and the budget and gives its slot back; the message limit is raised apart, with
        ``raise_limit``. False (nothing changed) when the connection is gone; True also when it was logged in already."""
        if self._logged_in:
            return True
        if not self.alive:
            return False
        self._logged_in = True
        self._disarm()
        self._release()
        return True

    def drop(self, why: str) -> None:
        """Abort the connection (no close frame) and release its slot. Again, or after the connection is lost: nothing."""
        if self._dropped or self._lost:
            return
        self._dropped = True
        self._disarm()
        self._disarm_close()
        self._release()
        if self.label is not None and why != "close":  # a refused login has its own line already
            _LOG.info("websocket dropped before login: %s %s", why, self.label)
        self._proto.transport.abort()  # also when a close is under way: unlike close(), it does not wait for the write buffer

    def abort_in(self, delay: float) -> None:
        """The connection is being closed: abort it in ``delay`` seconds unless it is gone by then. The first call counts. A close
        waits for the peer to take what was written before it, so ``alive`` is already False while it hangs."""
        if self._dropped or self._lost or self._close_timer is not None:
            return
        self._decided()
        self._close_timer = self._proto.loop.call_later(delay, self._close_overdue)

    def closing(self) -> None:
        """The close of this connection is asked for: when logged in, it is aborted unless it is gone ``LOGGED_IN_CLOSE_S`` from
        now. Before the login nothing: the deadline and ``PRELOGIN_CLOSE_S`` stand. The first timer counts. Call it before a send
        that can block."""
        if self._logged_in:
            self.abort_in(LOGGED_IN_CLOSE_S)

    def on_lost(self, fn: Callable[[], None]) -> None:
        """``fn()`` runs once, when the connection is lost; at once when it is lost already. In the order of registration."""
        if self._lost:
            self._call(fn)
        else:
            self._on_lost.append(fn)

    def _decided(self) -> None:
        if self.closing_at is None:
            self.closing_at = time.monotonic()

    def _timed_out(self) -> None:
        """No answer to the ping of a logged-in connection: uvicorn is about to close it."""
        if not self._logged_in:
            return
        self.cut_off = True
        if self.label is not None:
            _LOG.info("websocket closed, no answer to the ping: %s", self.label)
        self.closing()

    def _abort(self, why: str) -> None:
        """Abort the connection as one the relay had to end (``cut_off``). Again, or after the connection is lost: nothing."""
        if self._dropped or self._lost:
            return
        self._dropped = self.cut_off = True
        self._decided()
        self._disarm()
        self._disarm_close()
        self._release()
        if self.label is not None:
            _LOG.info("websocket aborted, %s: %s", why, self.label)
        self._proto.transport.abort()

    def _close_overdue(self) -> None:
        self._close_timer = None
        self._abort("its close did not finish in time")

    def _disarm_close(self) -> None:
        if self._close_timer is not None:
            self._close_timer.cancel()
            self._close_timer = None

    def _lose(self) -> None:
        self._lost = True
        self._disarm()
        self._disarm_close()
        self._release()
        callbacks, self._on_lost = self._on_lost, []
        for fn in callbacks:
            self._call(fn)

    def _call(self, fn: Callable[[], None]) -> None:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 — the other callbacks and uvicorn's own part still run
            _LOG.warning("a callback of a lost connection failed: error=%s", type(exc).__name__)

    def _release(self) -> None:
        slot, self._slot = self._slot, None
        if slot is not None:
            slot.release()

    def _arm(self, delay: float) -> None:
        """Abort in ``delay`` seconds unless an earlier time is set already."""
        if self._dropped or self._lost:
            return
        due = self._proto.loop.time() + delay
        if self._timer is not None:
            if due >= self._due:
                return
            self._timer.cancel()
        self._due = due
        self._timer = self._proto.loop.call_later(delay, self._expired)

    def _disarm(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _expired(self) -> None:
        self._timer = None
        self.drop("close" if self._proto.close_sent else "deadline")


class RelayWebSocketProtocol(WebSocketsSansIOProtocol):
    """uvicorn's sans-I/O WebSocket protocol with a ``WsGuard``.

    After the login the input is parsed in slices, and the rest of a read is held while the application has a message to take:
    something is held only while reading is paused, so it is never more than one read. A text message that is not UTF-8 is
    not given to uvicorn: before the login it reaches the app as bytes, after it it is refused (``_refuse_text``). Every way
    uvicorn has to close a connection asks the guard to bound it."""

    def __init__(self, config: Config, server_state: ServerState, app_state: dict[str, Any], _loop: asyncio.AbstractEventLoop | None = None) -> None:
        super().__init__(config, server_state, app_state, _loop)
        self.guard = WsGuard(self)
        self._held = b""  # input of a logged-in connection that is not parsed yet
        self._held_at = 0  # the offset of its first unparsed byte: the rest is never copied
        self._undelivered = 0  # messages in the queue that the app has not taken; uvicorn's own events are not counted
        self._unsent_pongs = 0  # bytes of ping answers written since writing was paused
        self._text_refused = False  # a text that is not UTF-8 is logged once for a connection

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        super().connection_made(transport)
        self.guard._arm(PRELOGIN_DEADLINE_S)

    def connection_lost(self, exc: Exception | None) -> None:
        self._held, self._held_at, self.frames = b"", 0, []  # what is queued is still delivered, then the disconnect
        self.guard._lose()
        super().connection_lost(exc)

    def handle_connect(self, event: Any) -> None:
        super().handle_connect(event)
        if self.response.status_code == 101:  # the app's task is created but has not run yet
            self.scope[SCOPE_KEY] = self.guard  # first: the application gets this very scope
            self.app, self.scope = logquery.without_query(self.app, self.scope)  # uvicorn writes its lines from self.scope

    def data_received(self, data: bytes) -> None:
        guard = self.guard
        if guard._dropped:
            return
        if not guard.unfinished:
            # a rest is there only when the transport delivers although reading is paused
            self._held = self._held[self._held_at:] + data if self._held_at < len(self._held) else data
            self._held_at = 0
            self._take_held()
            return
        if not self.handshake_initiated:  # the upgrade request, which the HTTP protocol hands over in one call
            if len(data) <= PRELOGIN_MAX_REQUEST:
                super().data_received(data)
            if not self.handshake_initiated:  # too large, or refused by the parser: uvicorn writes no answer then
                guard.drop("request")
            return
        if not self.handshake_complete:
            guard.drop("early_data")  # nothing may be sent before the 101
            return
        guard.bytes_in += len(data)
        if guard.bytes_in > guard.message_limit + PRELOGIN_SPARE_BYTES:  # judged before parsing
            guard.drop("bytes")
            return
        for start in range(0, len(data), _SLICE):
            super().data_received(data[start:start + _SLICE])
            if guard._dropped or self.transport.is_closing():
                return

    def _parse_held(self) -> None:
        """Parse what is held, a slice at a time, until a message waits for the app. After the relay's close nothing is held (the
        messages are discarded, the peer's close behind them is read); a connection that is closing or lost drops the rest."""
        while self._held_at < len(self._held):
            if self.guard._dropped or self.guard._lost or self.transport.is_closing():
                break  # nobody will read it
            if self._undelivered and not self.close_sent:
                return  # the rest waits until the app has taken what is queued
            start = self._held_at
            self._held_at = start + _SLICE
            super().data_received(self._held[start:start + _SLICE])
        self._held, self._held_at = b"", 0

    def _take_held(self) -> None:
        """``_parse_held`` for a logged-in connection (``data_received``, ``receive``, ``send``): no exception leaves it, one
        ends the connection."""
        try:
            self._parse_held()
        except Exception as exc:  # noqa: BLE001 — whatever it is, the input cannot be parsed further
            self._held, self._held_at = b"", 0
            _LOG.warning("websocket input failed: error=%s", type(exc).__name__)
            self.guard._abort("its input could not be read")

    async def receive(self) -> Any:
        message = await super().receive()
        if message["type"] == "websocket.receive":  # no await from here on: a cancelled receive() loses nothing more
            self._undelivered -= 1
            if not self._undelivered:
                self._take_held()
        return message

    def handle_events(self) -> None:
        guard = self.guard
        if guard.unfinished and self.handshake_complete:
            guard.frames_in += len(self.conn.events)
            if guard.frames_in > PRELOGIN_MAX_FRAMES:
                guard.drop("frames")
                return
        super().handle_events()

    def send_receive_event_to_app(self) -> None:
        if self.curr_msg_data_type == "text" and not self.close_sent:
            data = self.frames[0] if len(self.frames) == 1 else b"".join(self.frames)
            self.frames = [data]
            try:
                data.decode()
            except UnicodeDecodeError:
                if not self.guard.unfinished:
                    self._refuse_text()
                    return
                self.curr_msg_data_type = "bytes"  # the route refuses it like any binary login message
        super().send_receive_event_to_app()
        if not self.close_sent:  # else the message was discarded
            self._undelivered += 1

    def _refuse_text(self) -> None:
        """A text message of a logged-in connection that is not UTF-8: not delivered. An open connection is closed with 1007;
        when the peer's close is read already, its event behind this message ends the connection."""
        self.frames = []
        if self.guard.label is not None and not self._text_refused:  # one line, however many such messages the close follows
            _LOG.info("websocket text is not UTF-8, not delivered: %s", self.guard.label)
        self._text_refused = True
        if self.conn.state is State.OPEN:
            self.conn.send_close(1007)
            self.handle_parser_exception()

    def handle_cont(self, event: Any) -> None:
        if self.close_sent:  # the rest of a message nobody will read
            self.frames = []
            return
        if len(self.frames) >= MAX_FRAGMENTS:  # one entry for each data frame of the message, empty ones too
            self.frames = []
            self._log_size(f"{MAX_FRAGMENTS} fragments")
            self.conn.fail(1009, "too many fragments")
            self.handle_parser_exception()
            return
        super().handle_cont(event)

    def handle_ping(self) -> None:
        if not self.guard.unfinished and not self.writable.is_set():
            self._unsent_pongs += sum(map(len, self.conn.writes))  # what the next line writes
            if self._unsent_pongs > UNSENT_PONG_BYTES:
                self.guard._abort("too many ping answers it does not take")
                return
        super().handle_ping()

    def resume_writing(self) -> None:
        self._unsent_pongs = 0
        super().resume_writing()

    def _log_size(self, limit: object) -> None:
        if self.guard.label is not None:
            _LOG.info("websocket closed for size (1009): %s limit=%s before_login=%s", self.guard.label, limit, self.guard.unfinished)

    # -- the ways a close starts: each one asks the guard to bound it

    def handle_parser_exception(self) -> None:
        self.guard.closing()
        if isinstance(self.conn.parser_exc, PayloadTooBig):
            self._log_size(self.guard.message_limit)
        super().handle_parser_exception()

    def handle_close(self, event: Any) -> None:
        self.guard.closing()
        super().handle_close(event)

    def keepalive_timeout(self) -> None:
        if not (self.close_sent or self.transport.is_closing()):
            self.guard._timed_out()
        super().keepalive_timeout()

    def eof_received(self) -> None:
        self.guard.closing()
        return super().eof_received()  # None: the transport closes itself

    async def run_asgi(self) -> None:
        try:
            await super().run_asgi()
        finally:
            self.guard.closing()

    def shutdown(self) -> None:
        self.guard.closing()
        if not self.transport.is_closing():  # a closing transport has its close frame: the parser refuses uvicorn's second one
            super().shutdown()

    async def send(self, message: Any) -> None:
        closes = message["type"] == "websocket.close"
        if closes:
            self.guard.closing()  # first: the send below waits for a peer that does not read
        await super().send(message)
        if closes and self.handshake_complete:
            if self.guard.unfinished:
                self.guard._arm(PRELOGIN_CLOSE_S)
            elif self.close_sent:
                self._take_held()  # nothing more is held; reading goes on for the peer's close


def of(ws: Any) -> WsGuard:
    """The guard of a WebSocket the relay's server accepted (KeyError on any other)."""
    return ws.scope[SCOPE_KEY]


async def require(ws: Any) -> bool:
    """True when ``ws`` has its limits. Otherwise the relay runs under a server that does not apply them: the socket is
    refused before accept (HTTP 403) and one ERROR line per process says how to start it."""
    global _refusal_logged
    if isinstance(ws.scope.get(SCOPE_KEY), WsGuard):
        return True
    if not _refusal_logged:
        _refusal_logged = True
        _LOG.error("WebSocket connections are refused: this server does not apply the relay's size limits. Start the relay with `it-support serve`")
    await ws.close()
    return False


async def recv_json(ws: Any, timeout: float, limit: int | None = None,
                    parse: Callable[[str], Any] = json.loads) -> dict[str, Any] | None:
    """The next message as a JSON object; None for a timeout, a disconnect, a binary message, a text longer than ``limit``
    or anything that is not a JSON object. ``parse`` reads the text and raises ValueError for what it refuses."""
    try:
        message = await asyncio.wait_for(ws.receive(), timeout)
    except (asyncio.TimeoutError, RuntimeError):
        return None
    text = message.get("text")
    if text is None or (limit is not None and len(text) > limit):
        return None
    try:
        obj = parse(text)
    except (ValueError, RecursionError):
        return None
    return obj if isinstance(obj, dict) else None


def ws_options() -> dict[str, Any]:
    """The WebSocket settings of the relay's ``uvicorn.Config``. Deflate is off: screen tiles are JPEG already."""
    return {"ws": RelayWebSocketProtocol, "ws_max_size": PRELOGIN_MAX_MESSAGE, "ws_per_message_deflate": False,
            "ws_ping_interval": PING_INTERVAL_S, "ws_ping_timeout": PING_TIMEOUT_S}


# -- the check before the start: the installed parser, fed by hand through the protocol class that ws_options() names

_UPGRADE = (b"GET /limit-check HTTP/1.1\r\nHost: relay\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n")
_CONT, _BINARY, _CLOSE, _PING = 0x0, 0x2, 0x8, 0x9
_QUIET = logging.getLogger("it_support.limit_check")
_QUIET.disabled = True


def _frame(opcode: int, payload: bytes = b"", *, fin: bool = True, length: int | None = None) -> bytes:
    """A client frame, masked with a zero key (the payload stays as it is). ``length`` without a payload: the header alone."""
    n = len(payload) if length is None else length
    head = bytes([(0x80 if fin else 0) | opcode])
    if n < 126:
        head += bytes([0x80 | n])
    elif n < 1 << 16:
        head += bytes([0x80 | 126]) + n.to_bytes(2, "big")
    else:
        head += bytes([0x80 | 127]) + n.to_bytes(8, "big")
    return head + bytes(4) + payload


class _ProbeTransport(asyncio.Transport):
    def __init__(self, proto: Any) -> None:
        super().__init__()
        self.proto = proto
        self.closing = False
        self.aborted = False
        self.reading = True

    def write(self, data: bytes) -> None:
        pass

    def pause_reading(self) -> None:
        self.reading = False

    def resume_reading(self) -> None:
        self.reading = True

    def is_closing(self) -> bool:
        return self.closing

    def close(self) -> None:
        if not self.closing:
            self.closing = True
            asyncio.get_running_loop().call_soon(self.proto.connection_lost, None)

    def abort(self) -> None:
        self.aborted = True
        self.close()


def _expect(ok: bool, what: str) -> None:
    if not ok:
        raise LimitCheckError(what)


def _closed_for_size(proto: Any, transport: _ProbeTransport) -> bool:
    return transport.closing and proto.conn.close_sent is not None and proto.conn.close_sent.code == 1009


async def _probe() -> None:
    async def app(scope: Any, receive: Any, send: Any) -> None:
        await receive()
        await send({"type": "websocket.accept"})
        scope["state"]["opened"].set_result(scope.get(SCOPE_KEY))
        while (message := await receive())["type"] == "websocket.receive":
            scope["state"]["inbox"].put_nowait(len(message.get("bytes") or b""))

    config = Config(app, lifespan="off", log_config=None, proxy_headers=False, **ws_options())
    config.load()
    server_state = ServerState()
    transports: list[_ProbeTransport] = []

    async def connect() -> tuple[Any, WsGuard, asyncio.Queue, _ProbeTransport]:
        state = {"opened": asyncio.get_running_loop().create_future(), "inbox": asyncio.Queue()}
        proto = config.ws_protocol_class(config=config, server_state=server_state, app_state=state)
        proto.logger = proto.conn.logger = _QUIET
        proto.conn.debug = False
        transport = _ProbeTransport(proto)
        transports.append(transport)
        proto.connection_made(transport)
        guard = getattr(proto, "guard", None)
        _expect(isinstance(guard, WsGuard), "a connection has no guard")
        _expect(guard._timer is not None, "a new connection has no deadline")
        guard._disarm()
        guard._arm(2 * _CHECK_TIMEOUT_S)  # the check's own timing decides nothing
        proto.data_received(_UPGRADE)
        _expect(await asyncio.wait_for(state["opened"], 2) is guard, "the application is not given the guard")
        return proto, guard, state["inbox"], transport

    async def arrives(inbox: asyncio.Queue, size: int) -> bool:
        return await asyncio.wait_for(inbox.get(), 2) == size

    # the numbers below are the documented ones, written out on purpose
    proto, guard, inbox, transport = await connect()
    proto.data_received(_frame(_BINARY, bytes(65536)))
    _expect(await arrives(inbox, 65536), "a message of 64 KiB does not arrive before login")
    proto.data_received(_frame(_BINARY, length=65537))
    _expect(_closed_for_size(proto, transport), "a message over 64 KiB is not refused before login")

    proto, guard, inbox, transport = await connect()
    guard.raise_limit(262144)
    proto.data_received(_frame(_BINARY, bytes(4096), fin=False) + _frame(_CONT, bytes(4096), fin=False) * 62 + _frame(_CONT, bytes(4096)))
    _expect(await arrives(inbox, 262144), "a raised limit does not admit a fragmented message")
    proto.data_received(_frame(_BINARY, length=262145))
    _expect(_closed_for_size(proto, transport), "a message over a raised limit is not refused")

    proto, guard, inbox, transport = await connect()
    _expect(guard.logged_in(), "a live connection cannot log in")
    guard.raise_limit(LOGGED_IN_MAX_MESSAGE)
    for _ in range(2):
        proto.data_received(_frame(_BINARY, bytes(65537)))
        _expect(await arrives(inbox, 65537), "a large message does not arrive after login")
    proto.data_received(_frame(_PING) * 300)
    _expect(not transport.closing and guard._timer is None, "the limits before login stay after login")

    proto, guard, inbox, transport = await connect()
    guard.logged_in()
    proto.data_received(_frame(_BINARY, length=65537))
    _expect(_closed_for_size(proto, transport), "the login alone raises the message limit")

    proto, guard, inbox, transport = await connect()
    proto.data_received(_frame(_BINARY, fin=False) + _frame(_CONT, fin=False) * 256)
    _expect(transport.aborted, "too many frames before login are not refused")

    proto, guard, inbox, transport = await connect()
    proto.data_received(_frame(_BINARY, bytes(65536)))
    _expect(await arrives(inbox, 65536), "a message of 64 KiB does not arrive before login")
    proto.data_received(_frame(_BINARY, bytes(65536)))
    _expect(transport.aborted, "too many bytes before login are not refused")

    proto, guard, inbox, transport = await connect()
    guard._expired()
    _expect(transport.aborted, "the deadline does not abort")

    async def logged_in() -> tuple[Any, WsGuard, asyncio.Queue, _ProbeTransport]:
        proto, guard, inbox, transport = await connect()
        guard.logged_in()
        return proto, guard, inbox, transport

    proto, guard, inbox, transport = await logged_in()
    proto.data_received(_frame(_BINARY, bytes(4096)) * 4)
    _expect(proto.queue.qsize() == 1 and not transport.reading, "input is not held while a message waits")
    for _ in range(4):
        _expect(await arrives(inbox, 4096), "a held message does not arrive")

    proto, guard, inbox, transport = await logged_in()
    proto.data_received(_frame(_BINARY, fin=False))
    _expect(len(proto.frames) == 1, "the fragments of a message are not kept one by one")
    proto.frames.extend([b""] * 16382)  # parsing them all would take the check too long
    proto.data_received(_frame(_CONT, fin=False))
    _expect(not transport.closing and len(proto.frames) == 16384, "a message of 16384 fragments is refused")
    proto.data_received(_frame(_CONT, fin=False))
    _expect(_closed_for_size(proto, transport), "a message of too many fragments is not refused")

    proto, guard, inbox, transport = await connect()
    loop = asyncio.get_running_loop()
    _expect(config.ws_ping_interval == 20 and config.ws_ping_timeout == 20, "the ping is not set to 20 s and 20 s")
    _expect(proto.ping_timer is not None and proto.ping_timer.when() - loop.time() <= 21, "a connection is not pinged")
    guard.logged_in()
    proto.send_keepalive_ping()
    proto.keepalive_timeout()
    _expect(transport.closing and guard.cut_off and guard._close_timer is not None, "a ping without an answer does not end a connection")

    proto, guard, inbox, transport = await logged_in()
    proto.data_received(_frame(_CLOSE, b"\x03\xe8"))
    _expect(guard._close_timer is not None, "the peer's close has no bounded end")
    proto, guard, inbox, transport = await logged_in()
    proto.eof_received()
    _expect(guard._close_timer is not None, "a half-closed connection has no bounded end")
    proto, guard, inbox, transport = await logged_in()
    proto.shutdown()
    _expect(guard._close_timer is not None, "the close at the server's stop has no bounded end")
    proto, guard, inbox, transport = await logged_in()
    proto.pause_writing()
    closing = asyncio.create_task(proto.send({"type": "websocket.close", "code": 1000}))
    await asyncio.sleep(0)
    _expect(guard._close_timer is not None, "a close that cannot be sent has no bounded end")
    guard._close_overdue()
    _expect(transport.aborted, "an overdue close does not abort")
    await asyncio.gather(closing, return_exceptions=True)

    proto, guard, inbox, transport = await logged_in()
    proto.pause_writing()
    proto.data_received(_frame(_PING, bytes(125)) * 129)  # 16383 bytes of answers
    _expect(not transport.closing, "ping answers under 16 KiB end a connection")
    proto.data_received(_frame(_PING, bytes(125)))
    _expect(transport.aborted, "ping answers that are not taken are not limited")

    for transport in transports:
        transport.abort()
    await asyncio.sleep(0)


def run_check(probe: Callable[[], Coroutine[Any, Any, None]]) -> str:
    """Why ``probe`` fails; "" when it passes. Works with and without a running event loop (the check has its own, on its own
    thread)."""
    result: list[str] = []

    def run() -> None:
        try:
            asyncio.run(probe())
        except LimitCheckError as exc:
            result.append(str(exc))
        except BaseException as exc:  # noqa: BLE001 — any failure means the limits are not known to work
            result.append(f"{type(exc).__name__}: {exc}")
        else:
            result.append("")

    thread = threading.Thread(target=run, name="limit-check", daemon=True)
    thread.start()
    thread.join(_CHECK_TIMEOUT_S)
    return result[0] if result else "the check did not finish"


def self_check() -> None:
    """Run the installed parser through the limits; ``LimitCheckError`` when one does not hold."""
    why = run_check(_probe)
    if why:
        raise LimitCheckError(f"the WebSocket limits do not work with the installed uvicorn {uvicorn_version} / websockets "
                              f"{websockets_version}: {why}; the relay does not start")
