# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Viewer side (PROTOCOL.md §D): `WS /viewer/ws` plus the HTTP download of files pulled from the PC.

Attach with a ticket (first open; afterwards the link is reusable by the same browser and IP, see PROTOCOL.md "Reusable viewer
links"), or resume with the resume_token; both name ONE participant of the session: a joiner never
acts or downloads as the opener, then tiles are forwarded byte for byte. Extensions
beyond §D, ignored by a viewer that does not know them: ``{t:"error",reason,ref?}`` and ``{t:"file_done",transfer_id,ok,
path?,error?}``."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Coroutine

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

from . import frames
from . import localpath
from . import ops
from . import private_files
from . import sessions
from . import wsguard
from .clientip import rate_key
from .journal import JournalError, quote_value
from .sessions import (LINE_PC_OFFLINE, LINE_SESSION_ENDED, LINK_REOPEN_COOLDOWN_S, Participant, Session, SessionError, TransferLine,
                       Viewer, ViewerLink, ViewerSeat, encode_message, link_key)
from .storage import clean_leaf
from .surrogates import may_hold_surrogate, replace_surrogates
from .tunnel import TunnelClosed

_LOG = logging.getLogger("support")
CLOSE_BAD_TICKET, CLOSE_NO_SESSION = 4401, 4404
FIRST_MESSAGE_WAIT_S = 10
LINK_ENDED_WAIT_S = 900.0
MAX_TEXT = 2 * 1024 * 1024
MAX_MESSAGE = 8 * 1024 * 1024  # of a viewer's message once it is attached
CUT_OFF_ATTACH_S = 90.0  # an attachment shorter than this that the relay had to end counts toward MAX_CUT_OFFS
MAX_CUT_OFFS = 5  # such attachments of a place in a row, after which an automatic reconnect is refused
MAX_DOWNLOADS_PER_SESSION = 8  # of one place: under way and ready together
MAX_OPEN_UPLOADS = 8  # of one connection: uploads whose data has not all arrived
MAX_WAITING_UPLOADS = 256  # of one place: uploads not confirmed by the PC yet, the open ones included
MAX_WAITING_CLIPS = 4  # of one connection: clipboard actions under way or waiting for their turn
VIEWER_ABORT_S = 5.0  # from a viewer's close to the abort of its connection
READER_LAST_RESORT_S = 35.0  # longer than the timeouts of one action
ERROR_TEXT_MAX = 300  # of an error text sent to a viewer; the journal keeps the whole text
# of the journal's result line of an upload, besides the texts of sessions.py and ops.py
PUT_VIEWER_CLOSED = "viewer connection closed"
PUT_NOT_ACTIVE = "session not active"
PUT_UNCONFIRMED = "the relay could not confirm the file"


def _err(v: Viewer, reason: str, ref: str | None = None, **extra: Any) -> None:
    msg: dict[str, Any] = {"t": "error", "reason": reason[:ERROR_TEXT_MAX]}
    if ref:
        msg["ref"] = ref
    msg.update(extra)
    v.send_json(msg)


def _refused(v: Viewer, exc: ops.OpError | SessionError | JournalError, ref: str) -> None:
    """An action of a viewer that was refused or failed, told to that viewer."""
    if isinstance(exc, SessionError):
        _err(v, exc.message, ref=ref)
    elif isinstance(exc, JournalError):
        _err(v, f"journal_failed: {exc}", ref=ref)
    else:
        _err(v, str(exc), ref=ref)


def _age_cap(reason: str) -> dict[str, int]:
    """What a ``link_expired`` caused by the link's total age says besides: that cap."""
    return {"max_age_s": int(sessions.LINK_MAX_AGE_S)} if reason == "link_expired" else {}


def _sas_reachable(s: Any) -> bool:
    """Can Ctrl+Alt+Del reach this session: the PC has the feature and the session sits on the console. Nobody pinned, or the screen is the
    logon screen (nobody signed in: always the console's), counts as the console; a pinned Windows session must be the console one in
    the relay's current `win_users`. SendSAS reaches the console session only."""
    if not s.tunnel.logon_screen:
        return False
    if s.target is None or s.screen == "logon":
        return True
    return any(u["win_session"] == s.target["win_session"] and u["console"] for u in (s.tunnel.win_users or []))


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


async def serve_viewer(relay: Any, ws: WebSocket) -> None:
    guard = wsguard.of(ws)
    ip = relay.client_ip(ws)
    key = rate_key(ip)
    guard.label = f"viewer ip={ip!r}"
    slot = relay.viewer_slots.admit(key, guard.drop, lambda: relay.viewer_limiter.allow(key))
    if slot is None:
        await ws.accept()
        await _close(ws, {"t": "error", "reason": "rate_limited"}, 1013)
        return
    guard.hold(slot)  # given back by the guard alone: at the login, or when the connection ends
    await ws.accept()
    first = await wsguard.recv_json(ws, FIRST_MESSAGE_WAIT_S)
    if first is None:
        await _close(ws, {"t": "error", "reason": "bad_attach"}, CLOSE_BAD_TICKET)
        return
    if not guard.alive:  # dropped meanwhile: no ticket is spent
        return
    mgr = relay.sessions
    t = first.get("t")
    again = first.get("reconnect") is True  # the page reconnects by itself
    seat = ViewerSeat()  # what this connection counts toward
    # guard.logged_in() the moment a credential is accepted: a viewer that waits (consent, a parked link) is logged in, with the
    # small message limit until it is attached
    if t == "attach":
        ticket = _text(first.get("ticket"))[:256]
        link = mgr.links.get(link_key(ticket)) if ticket else None
        if link is not None:  # REOPEN of a link opened before (the secret and the ticket are never logged)
            window = relay.settings.link_reuse_window_s
            why = mgr.check_link(link, first.get("link_secret"), ip)
            if why:
                relay.audit("viewer_link_refused", reason=why, link=link.key[:12], ip=ip)
                extra = {"window_s": int(window)} if why == "link_expired" else {}
                if link.too_old(time.monotonic()):
                    extra.update(_age_cap(why))
                await _close(ws, {"t": "error", "reason": why, **extra}, CLOSE_BAD_TICKET)
                return
            if not seat.take_link(link):
                await _refuse(ws, "rate_limited")
                return
            guard.on_lost(seat.release)
            guard.logged_in()
            await _serve_link(relay, ws, ip, link, seat, again)
            return
        found = mgr.ticket_place(ticket)
        if found is not None:  # judged before the ticket is spent; no await until it is claimed
            why = _refusal(mgr.viewer_place(*found), again)
            if why:
                await _refuse(ws, why)
                return
        claimed = mgr.claim_ticket(ticket, ip)  # FIRST OPEN (the ticket ttl is unchanged)
        if claimed is None:
            await _close(ws, {"t": "error", "reason": "bad_ticket"}, CLOSE_BAD_TICKET)
            return
        s, p, link, secret = claimed
        asked = p
        seat.take_place(mgr.viewer_place(s, p))
        if link is not None:
            seat.take_link(link)
        guard.on_lost(seat.release)
        guard.logged_in()
        p = await _own_place(relay, ws, s, p, link)
        if p is None or p.state != "active" or s.state != "active":  # the browser left, or the place was closed meanwhile
            if link is not None:
                mgr.links.pop(link.key, None)
            if p is not None:
                await _close(ws, {"t": "error", "reason": "bad_ticket"}, CLOSE_BAD_TICKET)
            return
        if not await _seated(relay, ws, s, asked, p, seat, again):
            if link is not None:
                mgr.links.pop(link.key, None)
            return
        if link is None:
            await _serve_attached(relay, ws, ip, s, p)
            return
        relay.audit("viewer_link_opened", link=link.key[:12], session=s.id, pid=p.pid, ip=ip)
        link.viewers += 1
        try:
            await _serve_attached(relay, ws, ip, s, p, link=link, link_secret=secret,
                                  on_fail=lambda: mgr.links.pop(link.key, None))
        finally:
            _link_released(link)
        return
    if t == "resume":
        found = mgr.by_resume(_text(first.get("resume_token")))
        if found is not None:
            s, p = found
            why = _refusal(p, again)
            if why:
                await _refuse(ws, why)
                return
            seat.take_place(p)
            guard.on_lost(seat.release)
            guard.logged_in()
            if await _seated(relay, ws, s, p, p, seat, again):
                await _serve_attached(relay, ws, ip, s, p)
            return
    await _close(ws, {"t": "error", "reason": "bad_ticket"}, CLOSE_BAD_TICKET)


async def _refuse(ws: WebSocket, why: str) -> None:
    """``why``: "rate_limited" (VIEWERS_PER_PLACE) or "unstable" (MAX_CUT_OFFS)."""
    _LOG.info("viewer refused, %s: %s", why, wsguard.of(ws).label)
    await _close(ws, {"t": "error", "reason": why}, 1013)


def _refusal(p: Participant, again: bool) -> str:
    """Why one more viewer of ``p`` is refused, "" when it is not. Asked before anything is spent or asked for."""
    if p.full:
        return "rate_limited"
    if again and p.cut_offs >= MAX_CUT_OFFS:
        return "unstable"
    return ""


async def _seated(relay: Any, ws: WebSocket, s: Session, asked: Participant, place: Participant, seat: ViewerSeat, again: bool) -> bool:
    """Just before the attach: count the connection at the place really attached to (``asked`` is the one it came for). False: it
    was refused and closed. A first message without `reconnect` starts the count of cut-off attachments anew."""
    why = "" if seat.take_place(place) else "rate_limited"
    if not why and again and place.cut_offs >= MAX_CUT_OFFS:
        why = "unstable"
    if not why:
        if not again:
            place.cut_offs = 0
        return True
    if place is not asked and not place.watched:  # an own place made for viewers that none has reached
        relay.sessions.spawn(relay.sessions._release_unwatched(s, place, (s.id, *asked.operator.principal_key)))
    await _refuse(ws, why)
    return False


async def _own_place(relay: Any, ws: WebSocket, s: Session, p: Participant, link: ViewerLink | None) -> Participant | None:
    """``own_place_for_viewer`` while watching the socket: None when the browser leaves meanwhile (the place being made is then
    left again unless another browser waits for it)."""
    if p.kind != "ai":
        return p
    me = asyncio.current_task()
    waiting = True

    async def watch() -> None:
        while True:
            m = await ws.receive()
            if m.get("type") == "websocket.disconnect":
                return

    gone = asyncio.create_task(watch())
    gone.add_done_callback(lambda _t: waiting and me.cancel())
    try:
        place = await relay.sessions.own_place_for_viewer(s, p, link)
    except SessionError as exc:  # denied / timeout: the PC user refused the viewer's own place; the viewer must not get the AI place
        await _close(ws, {"t": "error", "reason": exc.code, "message": exc.message}, CLOSE_BAD_TICKET)
        return None
    except asyncio.CancelledError:
        if not gone.done():
            raise
        me.uncancel()
        return None
    finally:
        waiting = False
        was_gone = gone.done() and not gone.cancelled()
        gone.cancel()
    if was_gone:
        relay.sessions.spawn(relay.sessions._release_unwatched(s, place, (s.id, *p.operator.principal_key)))
        return None
    return place


def _link_released(link: ViewerLink) -> None:
    link.viewers -= 1
    if link.viewers <= 0:
        link.viewers = 0
        link.idle_since = time.monotonic()  # the window slides from the LAST disconnect


async def _serve_link(relay: Any, ws: WebSocket, ip: str, link: ViewerLink, seat: ViewerSeat, again: bool) -> None:
    mgr = relay.sessions
    link.viewers += 1  # no await since check_link: the window never runs while a socket of the link is connected
    try:
        found = mgr.link_place(link)
        if found is not None:  # the place is still active: same pid, same rights
            s, asked = found
            waits_at = mgr.viewer_place(s, asked)
            why = _refusal(waits_at, again)
            if why:
                await _refuse(ws, why)
                return
            seat.take_place(waits_at)
            place = await _own_place(relay, ws, s, asked, link)
            if place is None:
                return
            if place.state == "active" and s.state == "active":
                if await _seated(relay, ws, s, asked, place, seat, again):
                    await _serve_attached(relay, ws, ip, s, place, link=link, via="link")
                return
        seat.leave_place()  # a parked connection counts toward its link only
        err = mgr.reopen_precheck(link)
        if err is not None:
            await _close(ws, {"t": "error", "reason": err.code, "ref": "reopen", "message": err.message, **_age_cap(err.code)}, CLOSE_BAD_TICKET)
            return
        found = await _await_reopen(relay, ws, link)
        if found is not None and await _seated(relay, ws, found[0], found[1], found[1], seat, again):
            await _serve_attached(relay, ws, ip, found[0], found[1], link=link, via="link")
    finally:
        _link_released(link)


async def _send(ws: WebSocket, msg: dict[str, Any]) -> bool:
    try:
        await ws.send_text(encode_message(msg).decode())
        return True
    except Exception:  # noqa: BLE001
        return False


async def _await_reopen(relay: Any, ws: WebSocket, link: ViewerLink) -> tuple[Session, Participant] | None:
    """The place is gone: tell the viewer and wait for its `reopen`. Nothing is asked of the PC user before that."""
    mgr = relay.sessions
    old = mgr.get(link.session_id)
    message = {"t": "link_ended", "pc_name": link.pc_name, "reason": old.end_reason if old is not None and old.state == "ended" else ""}
    if old is not None and old.state == "ended":
        message.update(old.end_view())  # the page may have been opened after the end
    # Whoever gets here has shown the link's own secret (check_link): the browser of that very place, the only one to be told.
    place = old.participants.get(link.pid) if old is not None else None
    if place is not None and place.state == "left" and old.goes_on_without(place):
        message["session_continues"] = True
    if not await _send(ws, message):
        return None
    deadline = time.monotonic() + LINK_ENDED_WAIT_S
    while True:
        remaining = deadline - time.monotonic()
        try:
            msg = await asyncio.wait_for(ws.receive(), max(remaining, 0.001))
        except asyncio.TimeoutError:
            await _close(ws, {"t": "error", "reason": "link_idle"}, CLOSE_BAD_TICKET)
            return None
        except (WebSocketDisconnect, RuntimeError):
            return None
        if msg.get("type") == "websocket.disconnect":
            return None
        try:
            m = json.loads(msg.get("text") or "")
        except (ValueError, RecursionError):
            continue
        if not isinstance(m, dict) or m.get("t") != "reopen":
            continue
        try:
            task = mgr.start_reopen(link)
        except SessionError as exc:
            if exc.code != "rate_limited":  # the link is gone (closed, too old, a suspended pool, an ended principal): nothing to wait for
                await _close(ws, {"t": "error", "reason": exc.code, "ref": "reopen", **_age_cap(exc.code)}, CLOSE_BAD_TICKET)
                return None
            await _send(ws, {"t": "error", "reason": exc.code, "ref": "reopen", "message": exc.message,
                             "retry_after_s": int(LINK_REOPEN_COOLDOWN_S)})
            continue
        await _send(ws, {"t": "reopening", "pc_name": link.pc_name})
        link.reopen_waiters += 1
        try:
            res = await _wait_task_or_gone(ws, task)
        finally:
            link.reopen_waiters -= 1
            if link.reopen_waiters == 0 and not task.done():
                task.cancel()  # the last waiting tab closed: the pending consent request is withdrawn
        if link.revoked == "link_closed":  # closed while the PC user was being asked
            await _close(ws, {"t": "error", "reason": "link_closed", "ref": "reopen"}, CLOSE_BAD_TICKET)
            return None
        if res is _GONE:
            return None
        if isinstance(res, SessionError):
            await _send(ws, {"t": "error", "reason": res.code, "ref": "reopen", "message": res.message})
            if res.code in ("operator_revoked", "pc_gone") or link.revoked:
                await _close(ws, {"t": "error", "reason": res.code, "ref": "reopen"}, CLOSE_BAD_TICKET)
                return None
            continue
        return res


_GONE = object()


async def _wait_task_or_gone(ws: WebSocket, task: "asyncio.Task") -> Any:
    """The task's result, the SessionError it raised, or _GONE when the socket closed (or the task was cancelled)."""
    recv = asyncio.ensure_future(ws.receive())
    try:
        while True:
            await asyncio.wait({task, recv}, return_when=asyncio.FIRST_COMPLETED)  # never cancels `task`
            if task.done():
                break
            try:
                msg = recv.result()
            except (WebSocketDisconnect, RuntimeError):
                return _GONE
            if msg.get("type") == "websocket.disconnect":
                return _GONE
            recv = asyncio.ensure_future(ws.receive())  # nothing is expected from the viewer yet: ignore it
    finally:
        if not recv.done():
            recv.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await recv
    if task.cancelled():
        return _GONE
    exc = task.exception()
    if exc is None:
        return task.result()
    if isinstance(exc, SessionError):
        return exc
    _LOG.warning("viewer link reopen failed: %r", exc)
    return SessionError("helper_failed", "the new session could not be requested")


async def _serve_attached(relay: Any, ws: WebSocket, ip: str, s: Session, p: Participant, *, link: ViewerLink | None = None,
                          link_secret: str | None = None, via: str | None = None, on_fail: Any = None) -> None:
    mgr = relay.sessions
    try:
        s.log("VIEWER_ATTACH", f"ip={ip}" + (f" via={via}" if via else ""), who=p)
    except JournalError:
        if on_fail is not None:
            on_fail()
        await _close(ws, {"t": "error", "reason": "journal_failed"}, 1011)
        return
    guard = wsguard.of(ws)
    guard.raise_limit(MAX_MESSAGE)  # before `attached`: only then does the viewer send more
    viewer = Viewer(s, ip, p, on_close=lambda: guard.abort_in(VIEWER_ABORT_S))  # every close has a bounded end
    first_viewer = not s.viewers
    s.viewers.add(viewer)
    p.viewers.add(viewer)
    p.watched = True

    def ended() -> None:  # the connection is gone
        lasted = (guard.closing_at or time.monotonic()) - viewer.attached_at
        p.cut_offs = p.cut_offs + 1 if guard.cut_off and lasted < CUT_OFF_ATTACH_S else 0

    guard.on_lost(ended)
    writer = asyncio.create_task(_writer(ws, viewer))  # it runs from the first await below: `attached` is queued by then
    reader: asyncio.Task | None = None
    code = 1011  # stays when anything below fails
    try:
        mgr.resume[p.resume_token] = (s.id, p.pid)
        attached: dict[str, Any] = {
            "t": "attached", "session_id": s.id, "pc_name": s.pc_name, "operator": p.name, "mode": p.mode, "kind": p.kind,
            "state": s.state, "monitors": s.monitors, "resume_token": p.resume_token,
            "participant_id": p.pid, "participants": s.participant_list(),
            "screen": s.screen, "login": (s.target or {}).get("login"),
            "features": ["sas"] if _sas_reachable(s) else [],  # what the viewer may offer: the Ctrl+Alt+Del button
        }
        if link is not None:
            attached["link_reuse_s"] = int(relay.settings.link_reuse_window_s)
            if link_secret:
                attached["link_secret"] = link_secret  # only on the first open
        viewer.send_json(attached)
        viewer.send_json({"t": "state", "state": s.state, "reason": None})
        # Every viewer, the first included, gets the recorder's canvas snapshot at once: it paints while the (re)started stream
        # is still warming up. The recorder canvas lags its queue and the deltas that arrived meanwhile were skipped for this
        # viewer, so the snapshot may be older than the stream: a fresh keyframe is always requested behind it (the first viewer
        # restarts the stream, a later one asks the daemon; rate-limited).
        await _snapshot(s, viewer)
        if s.screen_error:  # after the snapshot: it is an old picture, and a picture clears the page's banner
            viewer.send_json({"t": "screen_error", **s.screen_report()})
        s.tell_late(viewer)
        if s.prompt_open and s.tunnel.input_guard:
            viewer.send_json({"t": "pc_prompt", "open": True})
        if first_viewer:
            await s.push_screen_config(keyframe=True)
        else:
            s.request_keyframe()
        s.touch(p)
        reader = asyncio.create_task(_reader(relay, ws, s, viewer))
        await asyncio.wait({reader, writer}, return_when=asyncio.FIRST_COMPLETED)
        if not reader.done() or reader.cancelled() or reader.exception() is None:
            code = 1000
    except asyncio.CancelledError:
        if reader is not None:
            reader.cancel()
        raise
    finally:
        viewer.close(code)  # nothing when it is closed already
        s.viewers.discard(viewer)
        p.viewers.discard(viewer)
        _LOG.info("viewer detached: session=%s stats=%s", s.id, viewer.stats())
        if not s.viewers and s.state == "active":
            mgr.spawn(s.push_screen_config())
        # An action under way (End among them) is not cancelled: the closed connection ends the reader after it.
        if reader is not None:
            await _finish(reader, READER_LAST_RESORT_S)
        await _finish(writer, VIEWER_ABORT_S + 1)


async def _finish(task: asyncio.Task, timeout: float) -> None:
    """Wait for a task of a closed viewer; cancel it, the last resort, when it does not end."""
    await asyncio.wait({task}, timeout=timeout)
    if not task.done():
        _LOG.warning("viewer task cancelled: it did not end in %.0f s", timeout)
        task.cancel()


async def _close(ws: WebSocket, msg: dict[str, Any], code: int) -> None:
    wsguard.of(ws).closing()  # first: the send below waits for a peer that does not read
    try:
        await ws.send_text(encode_message(msg).decode())
        await ws.close(code=code)
    except Exception:  # noqa: BLE001
        pass


async def _snapshot(s: Session, v: Viewer) -> bool:
    """Offer the recorder's current canvas to the viewer as a keyframe tile. False when there is none yet, or the viewer already
    got a keyframe from the live stream while the snapshot was being taken (an older canvas must not be queued after it)."""
    snap = None
    if s.recorder is not None and hasattr(s.recorder, "snapshot"):
        try:
            snap = await asyncio.to_thread(s.recorder.snapshot)
        except Exception:  # noqa: BLE001
            snap = None
    if not snap or not v.need_key:
        return False
    jpeg, w, h = snap
    v.offer_tile(frames.encode_tile(frames.Tile(frames.FLAG_KEYFRAME | frames.FLAG_EOF, s.monitor, 0, 0, 0, w, h, w, h, jpeg)), True)
    return True


async def _writer(ws: WebSocket, v: Viewer) -> None:
    """Sends what is queued for the viewer. However it ends, the viewer is closed: with 1011 when sending failed."""
    try:
        while True:
            item = v.take()
            if item is not None:
                kind, data = item
                await (ws.send_text(data.decode()) if kind == "j" else ws.send_bytes(data))
                continue
            if v.closed:
                break
            v.wake.clear()  # no await since take(): nothing can have been queued in between
            await v.wake.wait()
    except WebSocketDisconnect:
        pass
    except Exception as exc:  # noqa: BLE001 — the type only: the text could hold a value from the PC
        _LOG.warning("viewer sender failed: session=%s error=%s", getattr(v.session, "id", "?"), type(exc).__name__)
    finally:
        v.close(1011)  # nothing when it is closed already
        v.out.clear()  # nobody is left to send a final message that did not go out
    with contextlib.suppress(Exception):
        await ws.close(code=v.close_code)  # may hang on a peer that does not read: the abort timer ends it


async def _reader(relay: Any, ws: WebSocket, s: Session, v: Viewer) -> None:
    uploads: dict[bytes, ops.Upload] = {}
    try:
        # Not cancelled while an action runs (see `_serve_attached`): after a close it ends here by itself.
        while not v.closed:
            try:
                msg = await ws.receive()
            except (WebSocketDisconnect, RuntimeError):  # of the socket alone: a RuntimeError of an action is its failure
                return
            if msg.get("type") == "websocket.disconnect":
                return
            if v.closed or not v.participant.live:  # dropped (revoked, left, session over): nothing it sends is forwarded
                return
            try:
                await _on_incoming(relay, s, v, uploads, msg)
            except TunnelClosed:  # the PC went offline: an ordinary end (a RuntimeError)
                return
            except Exception as exc:  # noqa: BLE001
                _action_failed(s, v, exc)
                return
    finally:
        for up in uploads.values():
            up.abort()
            v.participant.uploads -= 1
            up.line.cut(LINE_PC_OFFLINE if s.tunnel.closed else PUT_VIEWER_CLOSED)


async def _on_incoming(relay: Any, s: Session, v: Viewer, uploads: dict[bytes, ops.Upload], msg: Any) -> None:
    data = msg.get("bytes")
    if data is not None:
        await _on_binary(relay, s, v, uploads, data)
        return
    text = msg.get("text")
    if text is None or len(text) > MAX_TEXT:
        return
    try:
        m = json.loads(text)
    except (ValueError, RecursionError):
        return
    if isinstance(m, dict):
        if may_hold_surrogate(text):  # it could not be sent on to the PC
            m = replace_surrogates(m)
        await _on_message(relay, s, v, uploads, m)


def _action_failed(s: Session, v: Viewer, exc: Exception) -> None:
    """An unexpected error of a viewer's action closes that viewer. The type only: the text could hold a value from the PC."""
    _LOG.warning("viewer action failed: session=%s error=%s", s.id, type(exc).__name__)
    v.close(1011)


def _spawn_action(relay: Any, s: Session, v: Viewer, action: Coroutine[Any, Any, None]) -> None:
    """An action that runs beside the reader, with the same two ends."""
    async def run() -> None:
        try:
            await action
        except TunnelClosed:  # the PC went offline
            pass
        except Exception as exc:  # noqa: BLE001
            _action_failed(s, v, exc)

    relay.sessions.spawn(run())


async def _on_message(relay: Any, s: Session, v: Viewer, uploads: dict[bytes, ops.Upload], m: dict[str, Any]) -> None:
    t = m.get("t")
    p = v.participant
    if s.state == "ended" or not p.live or v.closed:
        return
    s.touch(p)
    try:
        if t == "input":
            await ops.send_viewer_input(s, p, ops.sanitize_events(m.get("ev")))
        elif t == "screen_config":
            mon = m.get("monitor", s.monitor)
            if isinstance(mon, bool) or not isinstance(mon, int) or s.monitor_info(mon) is None:
                raise ops.OpError("unknown monitor")
            why = s.monitor_refusal(mon)
            if why:  # nothing changes and nothing goes to the PC
                _err(v, why, ref="screen_config", monitor=s.monitor)
                return
            q = m.get("quality", s.quality)
            s.quality = min(100, max(10, int(q))) if isinstance(q, (int, float)) and not isinstance(q, bool) else s.quality
            s.set_monitor(mon)
            await s.push_screen_config(keyframe=True)
        elif t in ("clip_send", "clip_fetch"):  # beside the reader: input and End go on while the PC's answer is awaited
            text = None
            if t == "clip_send":
                text = m.get("text")
                if not isinstance(text, str) or len(text.encode("utf-8")) > ops.CLIP_MAX_BYTES:
                    raise ops.OpError("clipboard text must be a string up to 1 MiB")
            if v.clips >= MAX_WAITING_CLIPS:
                raise ops.OpError("too many clipboard actions at once: wait for the PC's answer")
            v.clips += 1  # no await since the check; _clip gives it back
            _spawn_action(relay, s, v, _clip(s, v, t, text))
        elif t == "file_put":
            await _file_put(relay, s, v, uploads, m)
        elif t == "file_get":
            path = m.get("path")
            if not isinstance(path, str) or not path.strip() or len(path) > 2048 or "\x00" in path:
                raise ops.OpError("path is required")
            if len(p.downloads) + p.pulling >= MAX_DOWNLOADS_PER_SESSION:
                raise ops.OpError("too many pending downloads: fetch the ready files first")
            p.pulling += 1  # the slot is taken here, with no await since the check; _file_get gives it back
            _spawn_action(relay, s, v, _file_get(relay, s, v, path.strip()))
        elif t == "end":  # this participant leaves; the session ends when it was the last one
            ending = relay.sessions.spawn(_end_places(relay, s, p))
            try:
                await asyncio.shield(ending)
            except asyncio.CancelledError:
                ending.add_done_callback(_log_end_failure)  # nobody awaits it any more
                raise
    except (ops.OpError, SessionError, JournalError) as exc:
        _refused(v, exc, str(t))


async def _clip(s: Session, v: Viewer, ref: str, text: str | None) -> None:
    """``clip_send`` (``text``) or ``clip_fetch`` (None). Those of one viewer run in the order sent: the PC serves requests side by
    side, and a fetch after a send must get the new text."""
    p = v.participant
    try:
        async with v.clip_turn:
            if s.state == "ended" or not p.live or v.closed:  # gone while it waited for its turn: nothing is journaled or sent
                return
            try:
                if text is not None:
                    s.log("CLIP_SET", f"length={len(text)}", who=p)
                    await ops.clip_set(s, text)
                    return
                s.log("CLIP_GET", "viewer", who=p)
                got = await ops.clip_get(s)
                if s.state == "ended" or not p.live:
                    return
                s.log("CLIP_GET", f"length={len(got)}", who=p)
                v.send_json({"t": "clip", "text": got})
            except (ops.OpError, SessionError, JournalError) as exc:
                _refused(v, exc, ref)
    finally:
        v.clips -= 1


async def _end_places(relay: Any, s: Session, p: Participant) -> None:
    """``end`` from a viewer. A task of its own, so that it runs to the end whatever becomes of the viewer's connection."""
    ai = next((q for q in s.places_for(p.operator) if q.kind == "ai" and q.state == "active"), None) if p.via_ai_link else None
    if ai is not None:
        ai.leaving = True  # it goes right after: the viewer of ``p`` is not told that the session goes on because of it
    await relay.sessions.leave(s, p, "operator", "operator_close")
    if ai is not None and s.state == "active":  # End in the viewer of an AI link also stops that AI (as before the own place)
        await relay.sessions.leave(s, ai, "operator", "operator_close")


def _log_end_failure(task: asyncio.Task) -> None:
    if not task.cancelled() and (exc := task.exception()) is not None:
        _LOG.warning("viewer end failed: error=%s", type(exc).__name__)


async def _file_put(relay: Any, s: Session, v: Viewer, uploads: dict[bytes, ops.Upload], m: dict[str, Any]) -> None:
    try:
        tid = str(uuid.UUID(str(m.get("transfer_id"))))
    except ValueError:
        raise ops.OpError("transfer_id must be a uuid") from None
    size, sha, name = m.get("size"), str(m.get("sha256") or "").lower(), clean_leaf(str(m.get("name") or ""), "upload.bin")
    if isinstance(size, bool) or not isinstance(size, int) or not 0 <= size <= relay.settings.file_max_bytes:
        raise ops.OpError(f"size must be 0..{relay.settings.file_max_bytes}")
    if not ops.SHA_RE.match(sha):
        raise ops.OpError("sha256 must be 64 hex chars")
    dest = m.get("dest_dir")
    if dest is not None and (not isinstance(dest, str) or not dest.strip() or len(dest) > 1024 or "\x00" in dest):
        raise ops.OpError("dest_dir is invalid")
    for done in [key for key, up in uploads.items() if up.fut.done()]:  # the PC answered before the data was complete
        _spawn_action(relay, s, v, _confirm(s, v, uploads.pop(done)))
    key = uuid.UUID(tid).bytes
    if key in uploads:
        raise ops.OpError("transfer_id is in use")
    if len(uploads) >= MAX_OPEN_UPLOADS:
        raise ops.OpError("too many uploads at once: wait until a file has been sent")
    p = v.participant
    if p.uploads >= MAX_WAITING_UPLOADS:
        raise ops.OpError("too many files wait for the PC's confirmation: try again later")
    p.uploads += 1  # no await since the check. Given back once: by _confirm, by whoever aborts the upload, or here
    try:
        by_pc = dest is None and s.tunnel.upload_desktop  # the PC finds the user's Desktop itself
        path = ops.join_win("<Desktop>" if by_pc else dest.strip() if isinstance(dest, str) else await ops.resolve_desktop(s), name)
        if s.state == "ended" or not p.live:  # gone while the Desktop was looked up: no start line after the place's last line
            raise ops.OpError(LINE_SESSION_ENDED)
        s.log("FILE_PUT", f"path={quote_value(path)} size={size} sha256={sha} via=viewer", who=p)
        line = TransferLine(s, p, "FILE_PUT", path)  # no await since the start line: from here on every end finds it
        try:
            up = await ops.Upload.start(s, tid, None if by_pc else path, size, sha, overwrite=False, name=name, line=line)
            if size:
                uploads[key] = up
                return
            try:  # an empty file is complete at once and is never open: the tab's own empty chunk finds nothing
                await up.forward(frames.encode_chunk(tid, 0, b"", True), frames.Chunk(frames.FLAG_LAST, key, 0, b""))
            except BaseException:
                up.abort()
                raise
            _spawn_action(relay, s, v, _confirm(s, v, up))
        except (ops.OpError, SessionError) as exc:  # the PC is offline or the session is not active
            _err(v, getattr(exc, "message", None) or str(exc), ref="file_put")  # first: a line that fails ends the session
            if isinstance(exc, ops.OpError):
                line.cut(str(exc))
            else:
                line.cut({"pc_offline": LINE_PC_OFFLINE, "session_ended": LINE_SESSION_ENDED}.get(exc.code, PUT_NOT_ACTIVE))
            p.uploads -= 1
        except BaseException:
            line.cut(LINE_PC_OFFLINE if s.tunnel.closed else PUT_VIEWER_CLOSED)
            raise
    except BaseException:
        p.uploads -= 1
        raise


async def _confirm(s: Session, v: Viewer, up: ops.Upload) -> None:
    """Wait for the PC's word on an upload, then give its place in the count back."""
    try:
        await _upload_done(s, v, up, up.line)
    finally:
        v.participant.uploads -= 1
        up.line.cut(PUT_UNCONFIRMED)  # nothing is left to do unless an unexpected error ended the wait


async def _upload_done(s: Session, v: Viewer, up: ops.Upload, line: TransferLine | None = None) -> None:
    try:
        path = await up.result()
        v.send_json({"t": "file_done", "transfer_id": up.transfer_id, "ok": True, "path": path})
        if line is not None:
            line.ok(path)
    except ops.OpError as exc:
        real = f" ({exc.real_path})" if exc.real_path else ""  # one checked line of bounded length
        v.send_json({"t": "file_done", "transfer_id": up.transfer_id, "ok": False, "error": str(exc)[:ERROR_TEXT_MAX] + real})
        if line is not None:
            line.failed(str(exc), exc.real_path)


async def _on_binary(relay: Any, s: Session, v: Viewer, uploads: dict[bytes, ops.Upload], raw: bytes) -> None:
    if frames.kind(raw) != frames.T_CHUNK or s.state != "active":
        return
    try:
        chunk = frames.decode_chunk(raw)
    except frames.FrameError:
        return
    up = uploads.get(chunk.transfer_id)
    if up is None:
        return
    s.touch(v.participant)
    try:
        if await up.forward(raw, chunk):
            uploads.pop(chunk.transfer_id, None)
            _spawn_action(relay, s, v, _confirm(s, v, up))
    except ops.OpError as exc:
        uploads.pop(chunk.transfer_id, None)
        up.abort()
        v.participant.uploads -= 1
        v.send_json({"t": "file_done", "transfer_id": up.transfer_id, "ok": False, "error": str(exc)[:ERROR_TEXT_MAX]})
        up.line.cut(str(exc))  # after file_done: a line that fails ends the session, which drops what is queued later


async def _file_get(relay: Any, s: Session, v: Viewer, path: str) -> None:
    tdir = relay.settings.data_dir / "transfers"
    dest = line = None
    try:
        if s.state == "ended" or not v.participant.live:  # gone before this task began: no start line after the place's last line
            raise ops.OpError(LINE_SESSION_ENDED)
        s.log("FILE_GET", f"path={quote_value(path)} via=viewer", who=v.participant)
        line = TransferLine(s, v.participant, "FILE_GET", path)  # no await since the start line: from here on every end finds it
        s.require_active()  # a session that is not active answers so, whatever the path
        if not localpath.is_local(path):  # before the temp file and the PC; the slot is given back below
            line.failed(localpath.REFUSAL)
            _err(v, localpath.REASON, ref="file_get")
            return
        private_files.make_private_dirs(tdir)
        tid = str(uuid.uuid4())
        dest = tdir / f"{tid}.part"
        fh = os.fdopen(os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_EXCL, private_files.FILE_MODE), "wb")
        try:
            size, sha = await ops.pull(s, path, fh.write, relay.settings.file_max_bytes, line=line)
        finally:
            fh.close()
        final = tdir / f"{tid}.bin"
        os.replace(dest, final)
        dest = final
        if s.state == "ended" or not v.participant.live:
            raise ops.OpError("session ended")
        name = clean_leaf(path, "download.bin")
        v.participant.downloads[tid] = {"path": str(final), "name": name, "size": size}
        v.send_json({"t": "file_ready", "transfer_id": tid, "name": name, "size": size})  # first: a line that fails ends the session
        line.ok(path, before=f" size={size} sha256={sha}")
        dest = None
    except (ops.OpError, SessionError) as exc:
        _drop_partial(dest)
        dest = None
        _err(v, getattr(exc, "message", None) or str(exc), ref="file_get")  # first: a line that fails ends the session
        if line is not None:
            line.failed(str(exc))
    except JournalError as exc:
        _drop_partial(dest)
        dest = None
        _err(v, f"journal_failed: {exc}", ref="file_get")
    except OSError as exc:
        _drop_partial(dest)
        dest = None
        error = f"relay storage error ({exc.__class__.__name__})"
        _err(v, error, ref="file_get")
        if line is not None:
            line.failed(error)
    except BaseException as exc:
        if line is not None:
            line.broken(exc)
        raise
    finally:
        _drop_partial(dest)
        v.participant.pulling -= 1  # a file that is ready is in `downloads` by now, with no await in between


def prepare_transfers(data_dir: Path) -> None:
    """At relay start: the folder of pulled files is its owner's alone and empty. What a client may fetch is known in memory only,
    so nothing from before a restart can be fetched. A folder that is a symbolic link is left as it is."""
    tdir = data_dir / "transfers"
    if tdir.is_symlink():  # what it points to may hold more than the relay's own files
        _LOG.warning("cannot prepare %s (a symbolic link)", tdir)
        return
    failed: OSError | None = None  # the first failure; what can still be done is done
    try:
        private_files.make_private_dirs(tdir)
        try:
            os.chmod(tdir, private_files.DIR_MODE)  # also one that was there before
        except OSError as exc:
            failed = exc
        with os.scandir(tdir) as entries:
            for entry in entries:
                try:
                    if not entry.is_dir(follow_symlinks=False):  # the relay makes files only; a link is removed, not followed
                        os.unlink(entry.path)
                except OSError as exc:
                    failed = failed or exc
    except OSError as exc:
        failed = failed or exc
    if failed is not None:
        _LOG.warning("cannot prepare %s (%s)", tdir, failed.__class__.__name__)


def _drop_partial(dest: Any) -> None:
    """Remove the temp file BEFORE the viewer hears about the failure, so an error is never seen with a leftover file."""
    if dest is not None:
        try:
            os.unlink(dest)
        except OSError:
            pass
