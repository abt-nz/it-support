# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Daemon tunnel (PROTOCOL.md §A): handshake with proof of possession, registry, request/response, heartbeat and
chunked transfers. One Tunnel per live daemon connection; a newer connection for the same pc_id replaces the older
(old closes with 4409)."""
from __future__ import annotations

import asyncio
import base64
import collections
import hashlib
import json
import secrets
import time
import uuid
from typing import Any, Callable

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

from . import ai_actions, frames, input_failed, input_guard, paste, pcjson, picture_late, screen_errors, targets, update_report, wsguard
from .clientip import rate_key
from .pop import PC_ID_RE, verify_pop
from .state import is_quick
from .pcnames import clean_os, clean_version
from .surrogates import may_hold_surrogate, replace_surrogates

PROTO_VERSION = 1
CLOSE_AUTH, CLOSE_REVOKED, CLOSE_UNKNOWN_PC, CLOSE_REPLACED = 4401, 4403, 4404, 4409
FEATURES = {"exec", "screen", "input", "files", "clipboard"}
MAX_WAITS = 200  # calls that wait for a change of a PC, on the whole relay
MAX_WAITS_PER_CALLER = 8
HELLO_LIMIT = 256 * 1024  # a hello may carry up to 200 win_users (a 256-rune login each)
PROOF_LIMIT = 64 * 1024
PUSH_OFF_ABORT_S = 5.0  # a tunnel the relay ends on its own side (pushed off, revoked, replaced, send failed) is aborted when its close takes longer
BAD_ANSWER = "bad_answer"  # the `error` of a request whose `res` the input step refused (the PC may have acted)
SUPPORT_REQUESTS = "support_requests"  # hello feature (installed service) and welcome feature (PROTOCOL.md "Support requests")


class TunnelClosed(RuntimeError):
    pass


STREAM_MAX = 255


def next_stream(last: int, used: Any) -> int:
    """The next stream number (1..255, round robin, never 0) after `last`, skipping the numbers in `used`. ValueError when all are used.
    A number is not handed out again until 255 allocations later, so a late tile of an ended session never lands in a new one."""
    n = last
    for _ in range(STREAM_MAX):
        n = n % STREAM_MAX + 1
        if n not in used:
            return n
    raise ValueError("all stream numbers are in use")


class TooManyWaits(Exception):
    """MAX_WAITS or MAX_WAITS_PER_CALLER calls wait already."""


class Transfer:
    """Receive side of a chunked transfer (D->R). Chunks must arrive in order; ``done`` resolves on the last one."""

    def __init__(self, transfer_id: str, sink: Callable[[bytes], None], max_bytes: int) -> None:
        self.id = transfer_id
        self._sink, self._max = sink, max_bytes
        self.received = 0
        self.sha = hashlib.sha256()
        self.done: asyncio.Future = asyncio.get_running_loop().create_future()
        self.done.add_done_callback(lambda f: f.cancelled() or f.exception())  # mark retrieved

    def feed(self, chunk: frames.Chunk) -> None:
        if self.done.done():
            return
        try:
            if chunk.offset != self.received:
                raise ValueError(f"chunk offset {chunk.offset} != expected {self.received}")
            if self.received + len(chunk.data) > self._max:
                raise ValueError("transfer exceeds the size limit")
            self._sink(chunk.data)
            self.sha.update(chunk.data)
            self.received += len(chunk.data)
        except Exception as exc:  # noqa: BLE001 — surfaced to the waiter
            self.done.set_exception(exc)
            return
        if chunk.last:
            self.done.set_result((self.received, self.sha.hexdigest()))

    def fail(self, exc: BaseException) -> None:
        if not self.done.done():
            self.done.set_exception(exc)


class Tunnel:
    def __init__(self, ws: WebSocket, pc_id: str, hello: dict[str, Any], ip: str) -> None:
        self.ws, self.pc_id, self.ip = ws, pc_id, ip  # the hello itself is not kept: only what is taken from it below
        self.hostname = str(hello.get("hostname") or "")
        self.version_received = str(hello.get("daemon_version") or "")  # what the update check compares
        self.daemon_version = clean_version(hello.get("daemon_version"))  # what is stored and shown
        self.os = clean_os(hello.get("os"))
        user = hello.get("user")
        self.user_name = str(user.get("name")) if isinstance(user, dict) and user.get("name") else None
        self.monitors: list[dict[str, Any]] = targets.clean_monitors(hello.get("monitors"))
        features = hello.get("features")
        self.features = {f for f in features if isinstance(f, str)} if isinstance(features, list) else set()
        # Windows sessions with a logged-on user (feature target_user): None = the daemon does not report them (old / quick / headless)
        self.win_users: list[dict[str, Any]] | None = targets.parse_win_users(hello.get("win_users")) if targets.FEATURE in self.features else None
        self.elevated = hello.get("elevated") is True  # quick mode only: the user started the EXE "as administrator"
        self.support_requests = False  # agreed on this tunnel: the hello listed it AND the welcome answered it (set by serve_tunnel)
        self.ai_actions = False  # feature ai_actions, agreed the same way: requests may then carry `ai_action`
        self.connected_at = time.time()
        self.last_pong = time.monotonic()
        self.closed = False
        self.dropping = False  # its removal is under way (drop_revoked)
        self._send_lock = asyncio.Lock()
        self.close_done = asyncio.Event()  # clear while close() is writing its close frame
        self.close_done.set()
        self._pending: dict[str, asyncio.Future] = {}
        self.transfers: dict[str, Transfer] = {}
        # Bound sessions (sessions.Session): by session id, and by stream number (tile header byte 3). A legacy tunnel has at most one,
        # registered at stream 0; a multi_session tunnel gets 1..255 from alloc_stream().
        self.sessions: dict[str, Any] = {}
        self.streams: dict[int, Any] = {}
        self._stream_seq = 0
        self.tiles_unrouted = 0  # screen tiles of this connection that reached no session (a bad header, no live session of the stream)
        self.hb_task: asyncio.Task | None = None
        self.held_acks: collections.deque = collections.deque()  # screen_ack held back while a recorder is behind (sessions._ack)
        self.ack_flusher: asyncio.Task | None = None

    @property
    def logon_screen(self) -> bool:
        """The daemon can serve the Windows logon / lock screen and follow the user (PROTOCOL.md "Logon screen"): both features in the hello."""
        return targets.LOGON_SCREEN in self.features and targets.FEATURE in self.features

    @property
    def consent_required(self) -> bool:
        """The PC itself requires its user's consent (PROTOCOL.md "Consent required by the PC"): a hint, the daemon's refusals are the authority."""
        return targets.CONSENT_REQUIRED in self.features

    @property
    def upload_desktop(self) -> bool:
        """The daemon finds the Desktop itself: a ``file_put`` may carry ``name`` instead of ``path``."""
        return targets.UPLOAD_DESKTOP in self.features

    @property
    def paste_text(self) -> bool:
        """The daemon takes ``paste_text``: it can enter a text through its clipboard (PROTOCOL.md "Entering text by paste")."""
        return paste.FEATURE in self.features

    @property
    def indicator_place(self) -> bool:
        """The daemon takes ``indicator_place``: its window can be asked into another corner (a quick PC has it stripped)."""
        return targets.INDICATOR_PLACE in self.features

    @property
    def multi_session(self) -> bool:
        """Parallel support sessions, one per Windows user (PROTOCOL.md "Parallel sessions"): both features in the hello (a quick PC has it stripped)."""
        return targets.MULTI_SESSION in self.features and targets.FEATURE in self.features

    @property
    def screen_errors(self) -> bool:
        """The daemon can say why it sends no picture (PROTOCOL.md section A `screen_error`)."""
        return screen_errors.FEATURE in self.features

    @property
    def picture_late(self) -> bool:
        """The daemon can say that the screen picture waits on the PC (PROTOCOL.md section A `picture_late`)."""
        return picture_late.FEATURE in self.features

    @property
    def input_guard(self) -> bool:
        """The daemon keeps remote input off its own windows: `input` may carry `viewer`, it sends `input_refused` (PROTOCOL.md section A)."""
        return input_guard.FEATURE in self.features

    @property
    def input_failed(self) -> bool:
        """The daemon says what remote input Windows did not take (PROTOCOL.md section A `input_failed`)."""
        return input_failed.FEATURE in self.features

    def alloc_stream(self) -> int:
        """A stream number for a new session of this multi_session tunnel (unique among its live sessions)."""
        self._stream_seq = next_stream(self._stream_seq, self.streams)
        return self._stream_seq

    @property
    def primary_monitor(self) -> int:
        for m in self.monitors:
            if m.get("primary"):
                return int(m.get("i", 0))
        return int(self.monitors[0].get("i", 0)) if self.monitors else 0

    def monitor(self, index: int) -> dict[str, Any] | None:
        for m in self.monitors:
            if int(m.get("i", -1)) == index:
                return m
        return None

    # -- send
    async def send_json(self, obj: dict[str, Any]) -> None:
        if self.closed:
            raise TunnelClosed("PC is offline (tunnel closed)")
        data = json.dumps(obj, ensure_ascii=False)
        data.encode("utf-8")  # a message that cannot be encoded is an error of this call, not of the tunnel
        await self._send(lambda: self.ws.send_text(data))

    async def send_bytes(self, data: bytes) -> None:
        if self.closed:
            raise TunnelClosed("PC is offline (tunnel closed)")
        await self._send(lambda: self.ws.send_bytes(data))

    async def _send(self, write: Callable[[], Any]) -> None:
        async with self._send_lock:
            if self.closed:  # closed while this send waited for its turn
                raise TunnelClosed("PC is offline (tunnel closed)")
            try:
                await write()
            except Exception:  # noqa: BLE001 — peer gone
                self.closed = True  # close() does nothing from here on: the abort below is what ends the connection
                try:
                    wsguard.of(self.ws).abort_in(PUSH_OFF_ABORT_S)
                except KeyError:  # a socket without a guard has no abort to arm
                    pass
                raise TunnelClosed("PC is offline (tunnel closed)") from None

    async def request(self, t: str, timeout: float, pending: Callable[[str, asyncio.Future], None] | None = None,
                      **fields: Any) -> dict[str, Any]:
        """Send ``{t, id, ...}`` and wait for the daemon's ``res``. Returns the res dict (``ok`` may be false). ``pending`` as in
        send_request()."""
        rid = str(uuid.uuid4())
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            if pending is not None:
                pending(rid, fut)
            await self.send_json({"t": t, "id": rid, **fields})
            return await asyncio.wait_for(fut, timeout)
        finally:
            self._pending.pop(rid, None)

    async def send_request(self, t: str, pending: Callable[[str, asyncio.Future], None] | None = None, **fields: Any) -> tuple[str, asyncio.Future]:
        """Like request() but returns (id, future) so the caller can stream chunks before awaiting the res. ``pending`` is given
        both before the send is awaited: the res can arrive while the send is still held back."""
        rid = str(uuid.uuid4())
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        try:
            if pending is not None:
                pending(rid, fut)
            await self.send_json({"t": t, "id": rid, **fields})
        except BaseException:
            self._pending.pop(rid, None)
            raise
        return rid, fut

    def drop_request(self, rid: str) -> None:
        self._pending.pop(rid, None)

    def resolve(self, rid: str, msg: dict[str, Any]) -> None:
        fut = self._pending.get(rid)
        if fut is not None and not fut.done():
            fut.set_result(msg)

    def fail_all(self, reason: str) -> None:
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.set_exception(TunnelClosed(reason))
        self._pending.clear()
        for tr in list(self.transfers.values()):
            tr.fail(TunnelClosed(reason))
        self.transfers.clear()

    def expect_transfer(self, transfer_id: str, sink: Callable[[bytes], None], max_bytes: int) -> Transfer:
        tr = Transfer(transfer_id, sink, max_bytes)
        self.transfers[transfer_id] = tr
        return tr

    async def close(self, code: int = 1000, reason: str = "") -> None:
        if self.closed:
            return
        self.closed = True
        self.close_done.clear()
        try:
            await self.ws.close(code=code, reason=reason[:100])
        except Exception:  # noqa: BLE001
            pass
        finally:
            self.close_done.set()


class Registry:
    def __init__(self) -> None:
        self._by_pc: dict[str, Tunnel] = {}
        self._waits: dict[str, list[Any]] = {}  # pc_id -> [event of the next change, how many wait for it]; only while somebody waits
        self._waiting: collections.Counter[Any] = collections.Counter()  # caller -> its waits under way

    def get(self, pc_id: str) -> Tunnel | None:
        t = self._by_pc.get(pc_id)
        return t if t is not None and not t.closed else None

    def count(self) -> int:
        return len(self._by_pc)

    def holds(self, pc_id: str) -> bool:
        """The PC has a place, also one of a connection that is closed already."""
        return pc_id in self._by_pc

    def put(self, t: Tunnel) -> Tunnel | None:
        old = self._by_pc.get(t.pc_id)
        self._by_pc[t.pc_id] = t
        self._changed(t.pc_id)
        return old

    def drop(self, t: Tunnel) -> bool:
        if self._by_pc.get(t.pc_id) is t:
            del self._by_pc[t.pc_id]
            self._changed(t.pc_id)
            return True
        return False

    def users_changed(self, t: Tunnel) -> None:
        """The win_users of ``t`` differ from what they were; nothing for a tunnel that no longer holds its PC's place."""
        if self._by_pc.get(t.pc_id) is t:
            self._changed(t.pc_id)

    def _changed(self, pc_id: str) -> None:
        entry = self._waits.pop(pc_id, None)
        if entry:
            entry[0].set()

    def pc_state(self, pc_id: str) -> str:
        """targets.seen_state() of the PC now."""
        t = self.get(pc_id)
        return targets.seen_state(t is not None, t.win_users if t is not None else None)

    async def wait_change(self, pc_id: str, seen: str, timeout: float, *, caller: Any = None) -> None:
        """Return when pc_state() differs from ``seen``, or after ``timeout`` seconds. TooManyWaits when there is no place to wait."""
        if timeout <= 0 or self.pc_state(pc_id) != seen:
            return
        if self._waiting.total() >= MAX_WAITS or self._waiting[caller] >= MAX_WAITS_PER_CALLER:
            raise TooManyWaits
        self._waiting[caller] += 1
        try:
            end = time.monotonic() + timeout
            # no await between the comparison and taking the event: a change cannot fall between them
            while self.pc_state(pc_id) == seen and (left := end - time.monotonic()) > 0:
                entry = self._waits.get(pc_id)
                if entry is None:
                    entry = self._waits[pc_id] = [asyncio.Event(), 0]
                entry[1] += 1
                try:
                    await asyncio.wait_for(entry[0].wait(), left)
                except asyncio.TimeoutError:
                    return
                finally:
                    entry[1] -= 1
                    if not entry[1] and self._waits.get(pc_id) is entry:  # a change took it out already, maybe for a newer one
                        del self._waits[pc_id]
        finally:
            self._waiting[caller] -= 1
            if not self._waiting[caller]:
                del self._waiting[caller]

    def all(self) -> list[Tunnel]:
        return list(self._by_pc.values())


async def _reject(ws: WebSocket, reason: str, code: int) -> None:
    try:
        await ws.send_text(json.dumps({"t": "reject", "reason": reason}))
    except Exception:  # noqa: BLE001
        pass
    try:
        await ws.close(code=code, reason=reason)
    except Exception:  # noqa: BLE001
        pass


def _storable(hello: dict[str, Any]) -> bool:
    """The strings the relay takes from a hello can be made and written (a lone surrogate cannot be stored)."""
    user = hello.get("user")
    try:
        for value in (hello.get("pc_id"), hello.get("hostname"), user.get("name") if isinstance(user, dict) else None):
            str(value or "").encode()
    except (UnicodeEncodeError, RecursionError):
        return False
    return True


async def serve_tunnel(relay: Any, ws: WebSocket) -> None:
    s = relay.settings
    guard = wsguard.of(ws)
    ip = relay.client_ip(ws)
    key = rate_key(ip)
    guard.label = f"tunnel ip={ip!r}"
    # the cap first: what it refuses does not count toward handshake_per_min; the limiter is asked before an older login is dropped
    slot = relay.tunnel_slots.admit(key, guard.drop, lambda: relay.handshake_limiter.allow(key))
    if slot is None:
        await ws.accept()
        await _reject(ws, "busy", 1013)
        return
    guard.hold(slot)  # given back by the guard alone: at the login, or when the connection ends
    guard.raise_limit(HELLO_LIMIT)  # before the 101: the PC sends nothing until then
    tunnel: Tunnel | None = None
    try:
        await ws.accept()
        hello = await wsguard.recv_json(ws, s.hello_timeout_s, HELLO_LIMIT, pcjson.read)
        pc_id = str(hello.get("pc_id") or "") if hello and _storable(hello) else ""
        if not hello or hello.get("t") != "hello" or not PC_ID_RE.match(pc_id):
            await _reject(ws, "bad_hello", CLOSE_AUTH)
            return
        if hello.get("proto") != PROTO_VERSION:
            await _reject(ws, "bad_proto", CLOSE_AUTH)
            return
        row = relay.store.pc(pc_id)
        if row is None:
            relay.log.info("tunnel reject unknown_pc %s ip=%s", pc_id, ip)
            await _reject(ws, "unknown_pc", CLOSE_UNKNOWN_PC)
            return
        # With release keys welcome.update is made here, off the loop: it may have to read and hash a new exe, and nothing may be
        # awaited after the proof. A value one round trip old is good enough: the agent checks the release itself.
        checked_update = None
        if relay.dist.release_keys:
            checked_update = await asyncio.to_thread(relay.dist.update_for, str(hello.get("daemon_version") or ""))
        nonce = secrets.token_bytes(32)
        await ws.send_text(json.dumps({"t": "challenge", "nonce": base64.b64encode(nonce).decode()}))
        proof = await wsguard.recv_json(ws, s.proof_timeout_s, PROOF_LIMIT, pcjson.read)
        sig = proof.get("sig") if proof else None
        if not proof or proof.get("t") != "proof" or not verify_pop(row["pubkey"], sig if isinstance(sig, str) else "", nonce, pc_id, s.instance_id):
            relay.log.info("tunnel reject auth %s ip=%s", pc_id, ip)
            await _reject(ws, "auth", CLOSE_AUTH)
            return
        # From the proof to registry.put NOTHING is awaited but on a path that refuses: the row read here, the free place and the PC that is
        # pushed off stay as they were seen.
        current = relay.store.pc(pc_id)  # again: the PC may have been removed, or enrolled anew, while the proof was awaited
        if current is None:
            relay.log.info("tunnel reject unknown_pc %s ip=%s", pc_id, ip)
            await _reject(ws, "unknown_pc", CLOSE_UNKNOWN_PC)
            return
        from . import quick  # lazy: quick.py reaches back into this module (kick_revoked)

        if current["state"] != "active" or quick.run_over(relay, pc_id):  # a quick run that is over counts before it is stored
            await _reject(ws, "revoked", CLOSE_REVOKED)
            return
        if current["pubkey"] != row["pubkey"]:  # the proof was checked against a key that is not the PC's any more
            relay.log.info("tunnel reject auth %s ip=%s", pc_id, ip)
            await _reject(ws, "auth", CLOSE_AUTH)
            return
        row = current
        made = Tunnel(ws, pc_id, replace_surrogates(hello), ip)  # only after _storable has judged the raw names
        if is_quick(row):
            made.features.discard(targets.MULTI_SESSION)  # a quick PC runs one session
            made.features.discard(targets.LOGON_SCREEN)  # and has no service to show the logon screen
            made.features.discard(targets.CONSENT_REQUIRED)  # and never reads the PC's policy: launching the EXE is the consent
            made.features.discard(ai_actions.FEATURE)  # its window does not list the AI's actions
            made.features.discard(targets.INDICATOR_PLACE)  # and stays where it is
        full = relay.registry.count() >= s.max_tunnels and not relay.registry.holds(pc_id)
        out = relay.capacity.choose(row) if full else None  # the tunnel that gives up its place
        if full and out is None:
            relay.capacity.on_full(pc_id, "refused")
            if is_quick(row):
                quick.refused(relay, row, "capacity")
            await _reject(ws, "capacity", 1013)
            return
        if not guard.logged_in():  # dropped meanwhile: nobody is replaced or pushed off for a dead connection
            return
        guard.raise_limit(wsguard.LOGGED_IN_MAX_MESSAGE)  # before the welcome: the PC sends nothing until then
        if out is not None:
            relay.registry.drop(out)
            out.fail_all("tunnel pushed off")
        tunnel = made
        old = relay.registry.put(tunnel)
        if out is not None:
            relay.log.info("tunnel pushed off %s for %s", out.pc_id, pc_id)
            relay.sessions.spawn(_push_off(out))
            relay.capacity.on_full(out.pc_id, "pushed_off")
        if old is not None and old is not tunnel:
            old.fail_all("tunnel replaced")
            # The old connection is retired in the background: ending its session can take ~25 s (daemon stop + recorder
            # finalisation) and the new daemon must get its welcome well inside its own handshake timeout. The session's
            # state/journal/DB part of end() runs before its first await, so one sleep(0) is enough for the new connection
            # to see the PC as free.
            relay.sessions.spawn(_retire_replaced(relay, old))
            await asyncio.sleep(0)
        try:
            relay.store.touch_pc(pc_id, hostname=tunnel.hostname or None, os_info=tunnel.os, version=tunnel.daemon_version,
                                 user_name=tunnel.user_name, ip=ip)
            if not is_quick(row):
                update_report.on_login(relay, row, tunnel.daemon_version)
        except Exception:  # noqa: BLE001 — the PC's stored row is informational: the login goes on
            relay.failure_log.exception(pc_id, "tunnel %s: the PC's stored row was not updated", pc_id)
        agree = SUPPORT_REQUESTS in tunnel.features and not is_quick(row)  # an installed PC that asked for it; never a quick one
        actions = ai_actions.FEATURE in tunnel.features  # a quick PC had it taken away above
        agreed = [name for name, yes in ((SUPPORT_REQUESTS, agree), (ai_actions.FEATURE, actions)) if yes]
        update = checked_update if relay.dist.release_keys else relay.dist.update_for(tunnel.version_received)
        offer = f"{pc_id}:{update['version']}" if update else ""
        if update and relay.update_offer_limiter.blocked(offer):
            update = None  # offered within the last 24 h; the agent's own periodic check goes on
        await tunnel.send_json({
            "t": "welcome", "server_time": time.time(), "heartbeat_s": int(s.heartbeat_s),
            "update": update,
            **({"features": agreed} if agreed else {}),
        })
        if update:
            relay.update_offer_limiter.hit(offer)  # counted only when the welcome is out
        tunnel.support_requests = agree  # only after the welcome is out: no request_* frame can precede it
        tunnel.ai_actions = actions
    except BaseException as exc:
        if tunnel is not None:  # the login failed after registry.put: do not leave a dead tunnel counted and bound
            tunnel.closed = True
            tunnel.fail_all("PC went offline")
            relay.registry.drop(tunnel)
            await relay.sessions.on_tunnel_closed(tunnel, "tunnel_lost")
        if not isinstance(exc, (WebSocketDisconnect, RuntimeError, TunnelClosed)):
            raise
        return
    try:
        tunnel.hb_task = asyncio.create_task(_heartbeat(relay, tunnel))
        if is_quick(row):
            # spawned, not awaited: the open waits for a `res` that only _recv_loop below resolves
            relay.sessions.spawn(quick.quick_start(relay, tunnel, row))
        relay.log.info("tunnel up %s host=%r v=%r", pc_id, str(tunnel.hostname)[:200], tunnel.version_received[:64])
        await _recv_loop(relay, tunnel)
    finally:
        tunnel.closed = True
        tunnel.fail_all("PC went offline")
        relay.registry.drop(tunnel)
        try:
            relay.store.touch_pc(pc_id)
        except Exception:  # noqa: BLE001
            pass
        await relay.sessions.on_tunnel_closed(tunnel, "tunnel_lost")
        relay.log.info("tunnel down %s", pc_id)
        # Returning closes the connection, so a close() still writing its code is waited for; the guard's abort bounds the wait.
        await tunnel.close_done.wait()
        if tunnel.hb_task:  # not earlier: the close being waited for may be the heartbeat's own
            tunnel.hb_task.cancel()


async def kick_revoked(relay: Any, pc_id: str) -> bool:
    """Tell a revoked PC's live tunnel `reject{revoked}` and close it with 4403. True when it was online."""
    tun = relay.registry.get(pc_id)
    if tun is None:
        return False
    await _kick(tun)
    return True


async def _kick(t: Tunnel) -> None:
    wsguard.of(t.ws).abort_in(PUSH_OFF_ABORT_S)
    try:
        await t.send_json({"t": "reject", "reason": "revoked"})
    except Exception:  # noqa: BLE001
        pass
    await t.close(CLOSE_REVOKED, "revoked")


def drop_revoked(relay: Any) -> int:
    """Kick, in the background, every connected PC that is revoked, or is a quick one whose run is over (the watchdog's sweep; it
    never waits for a PC). Returns how many."""
    from . import quick  # lazy, as above

    live = {t.pc_id: t for t in relay.registry.all() if not t.closed and not t.dropping}
    try:
        revoked = set(relay.store.revoked_among(live))
    except Exception as exc:  # noqa: BLE001 — the remembered runs are kicked all the same
        relay.log.warning("revoked PC sweep error: %r", exc)
        revoked = set()
    revoked.update(pc_id for pc_id in live if quick.run_over(relay, pc_id))
    for pc_id in revoked:
        live[pc_id].dropping = True
        relay.sessions.spawn(_kick(live[pc_id]))
    return len(revoked)


async def _push_off(t: Tunnel) -> None:
    """Tell a tunnel that lost its place to another PC, and close it."""
    wsguard.of(t.ws).abort_in(PUSH_OFF_ABORT_S)  # first: a peer that takes nothing must not keep its connection
    try:
        await t.ws.send_text(json.dumps({"t": "reject", "reason": "capacity"}))
    except Exception:  # noqa: BLE001
        pass
    await t.close(1013, "capacity")


async def _retire_replaced(relay: Any, old: Tunnel) -> None:
    try:
        await relay.sessions.on_tunnel_closed(old, "tunnel_replaced")
    except Exception:  # noqa: BLE001
        relay.log.exception("tunnel %s: ending the replaced tunnel's session failed", old.pc_id)
    wsguard.of(old.ws).abort_in(PUSH_OFF_ABORT_S)  # not earlier: ending the session above may take long, and the old PC is told after it
    try:
        await old.ws.send_text(json.dumps({"t": "reject", "reason": "replaced"}))
    except Exception:  # noqa: BLE001
        pass
    await old.close(CLOSE_REPLACED, "replaced")


async def _heartbeat(relay: Any, t: Tunnel) -> None:
    s = relay.settings
    n = 0
    try:
        while not t.closed:
            await asyncio.sleep(s.heartbeat_s)
            if time.monotonic() - t.last_pong > s.dead_after_s:
                relay.log.info("tunnel dead (no pong) %s", t.pc_id)
                await t.close(1011, "no pong")
                return
            await t.send_json({"t": "ping", "ts": time.time()})
            n += 1
            if n % 5 == 0:
                relay.store.touch_pc(t.pc_id)
    except (asyncio.CancelledError, TunnelClosed):
        return


async def _recv_loop(relay: Any, t: Tunnel) -> None:
    while not t.closed:
        try:
            msg = await t.ws.receive()
        except (WebSocketDisconnect, RuntimeError):
            return
        if t.closed or msg.get("type") == "websocket.disconnect":  # nothing received on a closed tunnel is handled
            return
        data = msg.get("bytes")
        if data is not None:
            try:
                await _on_binary(relay, t, data)
            except Exception:  # noqa: BLE001 — a bad frame must not kill the tunnel
                relay.failure_log.exception(t.pc_id, "tunnel %s: binary frame handler failed", t.pc_id)
            continue
        text = msg.get("text")
        if text is None:
            continue
        try:
            # over MAX_MESSAGE a text is read only while an answer is awaited, and then taken only as that `res`
            obj = pcjson.read(text, None if t._pending else pcjson.MAX_MESSAGE)
        except pcjson.Refused as exc:
            _refused(relay, t, len(text), exc)
            continue
        if len(text) > pcjson.MAX_MESSAGE and not (isinstance(obj, dict) and obj.get("t") == "res"):
            _log_drop(relay, t, "too_large", len(text))
            continue
        if isinstance(obj, dict):
            try:
                # request_msg goes on with its surrogates: its own checks refuse such text (requests.py)
                if may_hold_surrogate(text) and obj.get("t") != "request_msg":
                    obj = replace_surrogates(obj)
                await _on_json(relay, t, obj)
            except Exception:  # noqa: BLE001
                relay.failure_log.exception(t.pc_id, "tunnel %s: message handler failed", t.pc_id)


def _log_drop(relay: Any, t: Tunnel, reason: str, size: int) -> None:
    """One WARNING a minute per PC; none of the PC's text."""
    relay.drop_log.warning(t.pc_id, "tunnel %s: message dropped: reason=%s size=%d limit=%d pending=%d",
                           t.pc_id, reason, size, pcjson.MAX_MESSAGE, len(t._pending))


def _refused(relay: Any, t: Tunnel, size: int, exc: pcjson.Refused) -> None:
    """A message the input step refused is dropped. A too deeply nested `res` still fails its request at once."""
    _log_drop(relay, t, exc.reason, size)
    m = exc.message
    if exc.reason == "too_deep" and m is not None and m.get("t") == "res" and isinstance(m.get("id"), str):
        t.resolve(m["id"], {"t": "res", "id": m["id"], "ok": False, "error": BAD_ANSWER})


async def _on_json(relay: Any, t: Tunnel, m: dict[str, Any]) -> None:
    typ = m.get("t")
    if typ == "res":
        rid = m.get("id")
        if isinstance(rid, str):
            t.resolve(rid, m)
    elif typ == "pong":
        t.last_pong = time.monotonic()
    elif typ == "session_ended":
        await relay.sessions.on_daemon_session_ended(t, m)
    elif typ == "job_event":
        await relay.jobs.on_event(t, m)
    elif typ == "cursor":
        await relay.sessions.on_cursor(t, m)
    elif typ == "monitors" and isinstance(m.get("list"), list):
        relay.sessions.on_monitors(t, m)
    elif typ == "win_users":  # a full snapshot that replaces the previous one (PROTOCOL.md "Target user"); ignored without the feature
        if targets.FEATURE in t.features:
            users = targets.parse_win_users(m.get("users"))
            changed, t.win_users = users != t.win_users, users
            if changed:  # a PC that repeats its list wakes nobody
                relay.registry.users_changed(t)
    elif typ == "session_target":  # where the helper really is now (PROTOCOL.md "Logon screen"); ignored without the feature
        if t.logon_screen:
            await relay.sessions.on_daemon_session_target(t, m)
    elif typ == "error":  # D->R `error {session_id, error:"sas_failed", detail}` (PROTOCOL.md "Logon screen"); ignored without the feature
        if t.logon_screen:
            relay.sessions.on_daemon_error(t, m)
    elif typ == "screen_error":  # why there is no picture (PROTOCOL.md section A); ignored without its own feature, logon screen or not
        if t.screen_errors:
            relay.sessions.on_screen_error(t, m)
    elif typ == "picture_late":  # the picture waits on the PC (PROTOCOL.md section A); ignored without its feature
        if t.picture_late:
            relay.sessions.on_picture_late(t, m)
    elif typ == "input_refused":  # remote input the PC dropped on its own windows (PROTOCOL.md section A); ignored without its feature
        if t.input_guard:
            relay.sessions.on_input_refused(t, m)
    elif typ == "input_failed":  # remote input that Windows did not take (PROTOCOL.md section A); ignored without its feature
        if t.input_failed:
            relay.sessions.on_input_failed(t, m)
    elif typ == "hello_update":
        pass
    elif typ in ("request_msg", "request_sync", "request_shown"):
        if t.support_requests:  # without the agreed feature these are ignored (no ack)
            await getattr(relay.requests, "on_" + typ)(t, m)


async def _on_binary(relay: Any, t: Tunnel, raw: bytes) -> None:
    k = frames.kind(raw)
    if k == frames.T_SCREEN_TILE:
        try:
            tile = frames.decode_tile(raw)
        except frames.FrameError:
            t.tiles_unrouted += 1
            return
        await relay.sessions.on_tile(t, tile, raw)
    elif k == frames.T_CHUNK:
        try:
            chunk = frames.decode_chunk(raw)
        except frames.FrameError:
            return
        tr = t.transfers.get(chunk.transfer_uuid)
        if tr is not None:
            tr.feed(chunk)
