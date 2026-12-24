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
from typing import Any

from fastapi import WebSocket
from starlette.websockets import WebSocketDisconnect

from . import frames
from . import ops
from . import wsguard
from .clientip import rate_key
from .journal import JournalError, quote_value
from .sessions import LINK_REOPEN_COOLDOWN_S, Participant, Session, SessionError, Viewer, ViewerLink, encode_message, link_key
from .storage import clean_leaf
from .surrogates import may_hold_surrogate, replace_surrogates

_LOG = logging.getLogger("support")
CLOSE_BAD_TICKET, CLOSE_NO_SESSION = 4401, 4404
FIRST_MESSAGE_WAIT_S = 10
LINK_ENDED_WAIT_S = 900.0
MAX_TEXT = 2 * 1024 * 1024
MAX_DOWNLOADS_PER_SESSION = 8
VIEWER_ABORT_S = 5.0  # from a viewer's close to the abort of its connection
READER_LAST_RESORT_S = 35.0  # longer than the timeouts of one action
ERROR_TEXT_MAX = 300  # of an error text sent to a viewer; the journal keeps the whole text


def _err(v: Viewer, reason: str, ref: str | None = None, **extra: Any) -> None:
    msg: dict[str, Any] = {"t": "error", "reason": reason[:ERROR_TEXT_MAX]}
    if ref:
        msg["ref"] = ref
    msg.update(extra)
    v.send_json(msg)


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
    slot = relay.viewer_slots.admit(key, guard.drop)
    if slot is not None and not relay.viewer_limiter.allow(key):
        slot.release()
        slot = None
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
                await _close(ws, {"t": "error", "reason": why, **extra}, CLOSE_BAD_TICKET)
                return
            guard.logged_in()
            await _serve_link(relay, ws, ip, link)
            return
        claimed = mgr.claim_ticket(ticket, ip)  # FIRST OPEN (the ticket ttl is unchanged)
        if claimed is None:
            await _close(ws, {"t": "error", "reason": "bad_ticket"}, CLOSE_BAD_TICKET)
            return
        s, p, link, secret = claimed
        guard.logged_in()
        p = await _own_place(relay, ws, s, p, link)
        if p is None or p.state != "active" or s.state != "active":  # the browser left, or the place was closed meanwhile
            if link is not None:
                mgr.links.pop(link.key, None)
            if p is not None:
                await _close(ws, {"t": "error", "reason": "bad_ticket"}, CLOSE_BAD_TICKET)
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
            guard.logged_in()
            await _serve_attached(relay, ws, ip, found[0], found[1])
            return
    await _close(ws, {"t": "error", "reason": "bad_ticket"}, CLOSE_BAD_TICKET)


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


async def _serve_link(relay: Any, ws: WebSocket, ip: str, link: ViewerLink) -> None:
    mgr = relay.sessions
    link.viewers += 1  # no await since check_link: the window never runs while a socket of the link is connected
    try:
        found = mgr.link_place(link)
        if found is not None:  # the place is still active: same pid, same rights
            place = await _own_place(relay, ws, found[0], found[1], link)
            if place is None:
                return
            if place.state == "active" and found[0].state == "active":
                await _serve_attached(relay, ws, ip, found[0], place, link=link, via="link")
                return
        err = mgr.reopen_precheck(link)
        if err is not None:
            await _close(ws, {"t": "error", "reason": err.code, "ref": "reopen", "message": err.message}, CLOSE_BAD_TICKET)
            return
        found = await _await_reopen(relay, ws, link)
        if found is not None:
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
    if not await _send(ws, {"t": "link_ended", "pc_name": link.pc_name,
                            "reason": old.end_reason if old is not None and old.state == "ended" else "left"}):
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
            if link.revoked:  # the link was taken (a suspended pool, an ended principal): nothing to wait for
                await _close(ws, {"t": "error", "reason": exc.code, "ref": "reopen"}, CLOSE_BAD_TICKET)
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
    guard.raise_limit(wsguard.LOGGED_IN_MAX_MESSAGE)  # before `attached`: only then does the viewer send more
    viewer = Viewer(s, ip, p, on_close=lambda: guard.abort_in(VIEWER_ABORT_S))  # every close has a bounded end
    first_viewer = not s.viewers
    s.viewers.add(viewer)
    p.viewers.add(viewer)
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
    if reader.done() and not reader.cancelled():
        reader.result()  # an unexpected error goes to the server's log


async def _finish(task: asyncio.Task, timeout: float) -> None:
    """Wait for a task of a closed viewer; cancel it, the last resort, when it does not end."""
    await asyncio.wait({task}, timeout=timeout)
    if not task.done():
        _LOG.warning("viewer task cancelled: it did not end in %.0f s", timeout)
        task.cancel()


async def _close(ws: WebSocket, msg: dict[str, Any], code: int) -> None:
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
            msg = await ws.receive()
            if msg.get("type") == "websocket.disconnect":
                return
            if v.closed or not v.participant.live:  # dropped (revoked, left, session over): nothing it sends is forwarded
                return
            data = msg.get("bytes")
            if data is not None:
                await _on_binary(relay, s, v, uploads, data)
                continue
            text = msg.get("text")
            if text is None or len(text) > MAX_TEXT:
                continue
            try:
                m = json.loads(text)
            except (ValueError, RecursionError):
                continue
            if isinstance(m, dict):
                if may_hold_surrogate(text):  # it could not be sent on to the PC
                    m = replace_surrogates(m)
                await _on_message(relay, s, v, uploads, m)
    except (WebSocketDisconnect, RuntimeError):
        return
    finally:
        for up in uploads.values():
            up.abort()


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
        elif t == "clip_send":
            text = m.get("text")
            if not isinstance(text, str) or len(text.encode("utf-8")) > ops.CLIP_MAX_BYTES:
                raise ops.OpError("clipboard text must be a string up to 1 MiB")
            s.log("CLIP_SET", f"length={len(text)}", who=p)
            await ops.clip_set(s, text)
        elif t == "clip_fetch":
            s.log("CLIP_GET", "viewer", who=p)
            text = await ops.clip_get(s)
            s.log("CLIP_GET", f"length={len(text)}", who=p)
            v.send_json({"t": "clip", "text": text})
        elif t == "file_put":
            await _file_put(relay, s, v, uploads, m)
        elif t == "file_get":
            if len(p.downloads) >= MAX_DOWNLOADS_PER_SESSION:
                raise ops.OpError("too many pending downloads: fetch the ready files first")
            path = m.get("path")
            if not isinstance(path, str) or not path.strip() or len(path) > 2048 or "\x00" in path:
                raise ops.OpError("path is required")
            relay.sessions.spawn(_file_get(relay, s, v, path.strip()))
        elif t == "end":  # this participant leaves; the session ends when it was the last one
            ending = relay.sessions.spawn(_end_places(relay, s, p))
            try:
                await asyncio.shield(ending)
            except asyncio.CancelledError:
                ending.add_done_callback(_log_end_failure)  # nobody awaits it any more
                raise
    except ops.OpError as exc:
        _err(v, str(exc), ref=str(t))
    except SessionError as exc:
        _err(v, exc.message, ref=str(t))
    except JournalError as exc:
        _err(v, f"journal_failed: {exc}", ref=str(t))


async def _end_places(relay: Any, s: Session, p: Participant) -> None:
    """``end`` from a viewer. A task of its own, so that it runs to the end whatever becomes of the viewer's connection."""
    ai = next((q for q in s.places_for(p.operator) if q.kind == "ai" and q.state == "active"), None) if p.via_ai_link else None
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
    directory = dest.strip() if isinstance(dest, str) else await ops.resolve_desktop(s)
    path = ops.join_win(directory, name)
    s.log("FILE_PUT", f"path={quote_value(path)} size={size} sha256={sha} via=viewer", who=v.participant)
    up = await ops.Upload.start(s, tid, path, size, sha, overwrite=False)
    uploads[uuid.UUID(tid).bytes] = up
    if size == 0:
        await up.forward(frames.encode_chunk(tid, 0, b"", True), frames.Chunk(frames.FLAG_LAST, uuid.UUID(tid).bytes, 0, b""))
        relay.sessions.spawn(_upload_done(s, v, up))


async def _upload_done(s: Session, v: Viewer, up: ops.Upload) -> None:
    try:
        path = await up.result()
        v.send_json({"t": "file_done", "transfer_id": up.transfer_id, "ok": True, "path": path})
        _safe_log(s, "FILE_PUT", f"path={quote_value(path)} result=ok", v.participant)
    except ops.OpError as exc:
        v.send_json({"t": "file_done", "transfer_id": up.transfer_id, "ok": False, "error": str(exc)[:ERROR_TEXT_MAX]})
        _safe_log(s, "FILE_PUT", f"path={quote_value(up.dest_path)} result=error error={quote_value(exc)}", v.participant)


def _safe_log(s: Session, event: str, detail: str, who: Participant | None = None) -> None:
    try:
        s.log(event, detail, who=who)
    except JournalError:
        pass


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
            relay.sessions.spawn(_upload_done(s, v, up))
    except ops.OpError as exc:
        uploads.pop(chunk.transfer_id, None)
        up.abort()
        v.send_json({"t": "file_done", "transfer_id": up.transfer_id, "ok": False, "error": str(exc)[:ERROR_TEXT_MAX]})


async def _file_get(relay: Any, s: Session, v: Viewer, path: str) -> None:
    tdir = relay.settings.data_dir / "transfers"
    dest = None
    try:
        s.log("FILE_GET", f"path={quote_value(path)} via=viewer", who=v.participant)
        tdir.mkdir(parents=True, exist_ok=True)
        tid = str(uuid.uuid4())
        dest = tdir / f"{tid}.part"
        fh = open(dest, "wb")
        try:
            size, sha = await ops.pull(s, path, fh.write, relay.settings.file_max_bytes)
        finally:
            fh.close()
        final = tdir / f"{tid}.bin"
        os.replace(dest, final)
        dest = final
        if s.state == "ended" or not v.participant.live:
            raise ops.OpError("session ended")
        name = clean_leaf(path, "download.bin")
        v.participant.downloads[tid] = {"path": str(final), "name": name, "size": size}
        _safe_log(s, "FILE_GET", f"path={quote_value(path)} size={size} sha256={sha} result=ok", v.participant)
        v.send_json({"t": "file_ready", "transfer_id": tid, "name": name, "size": size})
        dest = None
    except (ops.OpError, SessionError) as exc:
        _drop_partial(dest)
        dest = None
        _safe_log(s, "FILE_GET", f"path={quote_value(path)} result=error error={quote_value(exc)}", v.participant)
        _err(v, getattr(exc, "message", None) or str(exc), ref="file_get")
    except JournalError as exc:
        _drop_partial(dest)
        dest = None
        _err(v, f"journal_failed: {exc}", ref="file_get")
    except OSError as exc:
        _drop_partial(dest)
        dest = None
        _err(v, f"relay storage error ({exc.__class__.__name__})", ref="file_get")
    finally:
        _drop_partial(dest)


def _drop_partial(dest: Any) -> None:
    """Remove the temp file BEFORE the viewer hears about the failure, so an error is never seen with a leftover file."""
    if dest is not None:
        try:
            os.unlink(dest)
        except OSError:
            pass
