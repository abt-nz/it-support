# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Size limits of a WebSocket connection until it is logged in (PROTOCOL.md "Limits before login").

The relay's server starts every connection with the small message limit, and the limit is only ever raised. Until
``logged_in()`` a connection also has a budget of bytes and frames and a deadline: over any of them it is aborted. The two
WebSocket routes reach a connection's guard through ``scope[SCOPE_KEY]`` and refuse to serve a socket that has none.
``self_check()`` runs the installed uvicorn and websockets through the same code before the relay starts."""
from __future__ import annotations

import asyncio
import json
import logging
import threading
from typing import TYPE_CHECKING, Any, Callable, Coroutine

from uvicorn import __version__ as uvicorn_version
from uvicorn.config import Config
from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol
from uvicorn.server import ServerState
from websockets import __version__ as websockets_version
from websockets.exceptions import PayloadTooBig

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
_SLICE = 4096  # before login the parser is fed at most this much, then the frames are counted

_CHECK_TIMEOUT_S = 10.0
_LOG = logging.getLogger("support")
_refusal_logged = False


class LimitCheckError(RuntimeError):
    """The limits do not work with the installed uvicorn and websockets."""


class WsGuard:
    """The limits of one WebSocket connection until it is logged in. It also ends a close that hangs (``abort_in``), logged in or
    not."""

    label: str | None = None  # "tunnel ip=..." / "viewer ip=...", for log lines; None = nothing is logged

    def __init__(self, proto: "RelayWebSocketProtocol") -> None:
        self._proto = proto
        self._logged_in = False
        self._dropped = False
        self._lost = False
        self._slot: Slot | None = None
        self._timer: asyncio.TimerHandle | None = None
        self._due = 0.0
        self._close_timer: asyncio.TimerHandle | None = None  # of abort_in: apart from the deadline before login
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
        self._close_timer = self._proto.loop.call_later(delay, self._close_overdue)

    def _close_overdue(self) -> None:
        self._close_timer = None
        if self._dropped or self._lost:
            return
        self._dropped = True
        self._disarm()
        self._release()
        if self.label is not None:
            _LOG.info("websocket aborted, its close did not finish in time: %s", self.label)
        self._proto.transport.abort()

    def _disarm_close(self) -> None:
        if self._close_timer is not None:
            self._close_timer.cancel()
            self._close_timer = None

    def _lose(self) -> None:
        self._lost = True
        self._disarm()
        self._disarm_close()
        self._release()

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
    """uvicorn's sans-I/O WebSocket protocol with a ``WsGuard``. After the login it adds nothing to the data path."""

    def __init__(self, config: Config, server_state: ServerState, app_state: dict[str, Any], _loop: asyncio.AbstractEventLoop | None = None) -> None:
        super().__init__(config, server_state, app_state, _loop)
        self.guard = WsGuard(self)

    def connection_made(self, transport: asyncio.BaseTransport) -> None:
        super().connection_made(transport)
        self.guard._arm(PRELOGIN_DEADLINE_S)

    def connection_lost(self, exc: Exception | None) -> None:
        self.guard._lose()
        super().connection_lost(exc)

    def handle_connect(self, event: Any) -> None:
        super().handle_connect(event)
        if self.response.status_code == 101:  # the app's task is created but has not run yet
            self.scope[SCOPE_KEY] = self.guard

    def data_received(self, data: bytes) -> None:
        guard = self.guard
        if not guard.unfinished:
            super().data_received(data)
            return
        if guard._dropped:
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

    def handle_events(self) -> None:
        guard = self.guard
        if guard.unfinished and self.handshake_complete:
            guard.frames_in += len(self.conn.events)
            if guard.frames_in > PRELOGIN_MAX_FRAMES:
                guard.drop("frames")
                return
        super().handle_events()

    def send_receive_event_to_app(self) -> None:
        if self.guard.unfinished and self.curr_msg_data_type == "text" and not self.close_sent:
            data = self.frames[0] if len(self.frames) == 1 else b"".join(self.frames)
            self.frames = [data]
            try:
                data.decode()
            except UnicodeDecodeError:
                self.curr_msg_data_type = "bytes"  # the route refuses it like any binary login message
        super().send_receive_event_to_app()

    def handle_parser_exception(self) -> None:
        guard = self.guard
        if isinstance(self.conn.parser_exc, PayloadTooBig) and guard.label is not None:
            _LOG.info("websocket closed for size (1009): %s limit=%d before_login=%s", guard.label, guard.message_limit, guard.unfinished)
        super().handle_parser_exception()

    async def send(self, message: Any) -> None:
        await super().send(message)
        if message["type"] == "websocket.close" and self.handshake_complete and self.guard.unfinished:
            self.guard._arm(PRELOGIN_CLOSE_S)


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
    return {"ws": RelayWebSocketProtocol, "ws_max_size": PRELOGIN_MAX_MESSAGE, "ws_per_message_deflate": False}


# -- the check before the start: the installed parser, fed by hand through the protocol class that ws_options() names

_UPGRADE = (b"GET /limit-check HTTP/1.1\r\nHost: relay\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
            b"Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\nSec-WebSocket-Version: 13\r\n\r\n")
_CONT, _BINARY, _PING = 0x0, 0x2, 0x9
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

    def write(self, data: bytes) -> None:
        pass

    def pause_reading(self) -> None:
        pass

    def resume_reading(self) -> None:
        pass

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
