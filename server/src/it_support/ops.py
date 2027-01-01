# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Operations on a live session shared by the MCP tools and the viewer: exec, screenshot, file transfer, clipboard,
desktop folder, place of the indicator. Every function takes the Session (state/tunnel guarded by ``require_active``) and raises OpError."""
from __future__ import annotations

import asyncio
import hashlib
import re
import unicodedata
import uuid
from typing import Any, Callable, Iterable, NamedTuple

from . import frames, uia
from . import paste
from .pcnames import agent_error
from .sessions import LINE_PC_OFFLINE, Participant, Session, TransferLine
from .tunnel import BAD_ANSWER, Tunnel, TunnelClosed

OP_TIMEOUT_S = 30.0
TRANSFER_TIMEOUT_S = 300.0
CLIP_MAX_BYTES = 1 << 20  # the agent's own limit
SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class OpError(Exception):
    """A failed PC operation. ``str()`` is for people (viewer, journal), ``agent_message`` for agents: what the PC supplied is marked
    (pcnames). ``maybe_sent``: the request left the relay but no usable answer came (timeout, tunnel lost, an answer the relay
    refused), so the PC may have acted."""

    maybe_sent = False
    real_path = ""  # path_redirected: where the folder really is (text from the PC, checked; "" when the PC gave none)

    def __init__(self, message: str, agent_message: str | None = None) -> None:
        super().__init__(message)
        self.agent_message = agent_message or message


def pc_lost(exc: BaseException) -> bool:
    """The PC was lost under a request. A text the PC supplied is marked in ``agent_message``, so it cannot pass as the relay's own."""
    return isinstance(exc, TunnelClosed) or (isinstance(exc, OpError) and exc.agent_message == LINE_PC_OFFLINE)


def _broken(text: str, cause: BaseException) -> OpError:
    """A failed transfer. One cut by the tunnel keeps its text for people and tells agents that the PC was lost."""
    return OpError(text, LINE_PC_OFFLINE if isinstance(cause, TunnelClosed) else None)


def _fail(res: dict[str, Any], default: str) -> OpError:
    error = res.get("error")
    e = OpError(str(error or default), agent_error(error) if error else None)  # without a text of the PC the relay's own stays plain
    e.maybe_sent = error == BAD_ANSWER
    return e


def _unanswered(msg: str) -> OpError:
    e = OpError(msg)
    e.maybe_sent = True
    return e


def _arrived(fut: asyncio.Future) -> dict[str, Any] | None:
    """The PC's res when it is here already, waited for or not."""
    if not fut.done() or fut.cancelled() or fut.exception() is not None:
        return None
    return fut.result()


async def _req(s: Session, t_name: str, timeout: float, pending: Callable[[str, asyncio.Future], None] | None = None,
               **fields: Any) -> dict[str, Any]:
    tun = s.require_active()
    try:
        return await tun.request(t_name, timeout, pending, session_id=s.id, **fields)
    except asyncio.TimeoutError:
        raise _unanswered("timeout: the PC did not answer (asleep, busy or offline)") from None
    except TunnelClosed:
        raise _unanswered("PC went offline") from None


def _ai(action: dict[str, str] | None) -> dict[str, Any]:
    """The optional `ai_action` of a request (ai_actions.py): what the PC shows its user. None = no such key in the message."""
    return {} if action is None else {"ai_action": action}


class Sent(NamedTuple):
    """What goes to the PC for one command, in the order `run_exec` and `job_start` take it. For shell=wsl it is not what the agent
    wrote (wsl.py)."""

    command: str
    shell: str
    run_as: str
    timeout_s: int


async def run_exec(s: Session, command: str, shell: str, run_as: str, timeout_s: int, *, ai_action: dict[str, str] | None = None) -> dict[str, Any]:
    res = await _req(s, "exec", timeout_s + 15, shell=shell, command=command, run_as=run_as, timeout_s=timeout_s, max_output=1048576,
                     **_ai(ai_action))
    if not res.get("ok"):
        raise _fail(res, "exec failed")
    for key in ("exit_code", "duration_ms"):
        if not isinstance(res.get(key), int) or isinstance(res.get(key), bool):
            res[key] = None
    return res


# -- background jobs (PROTOCOL.md §A "Background jobs"); the daemon needs the `jobs` feature
JOB_REQ_TIMEOUT_S = 15.0


async def job_start(s: Session, job_id: str, participant_id: str, command: str, shell: str, run_as: str, timeout_s: int, *,
                    ai_action: dict[str, str] | None = None) -> dict[str, Any]:
    res = await _req(s, "job_start", OP_TIMEOUT_S, job_id=job_id, participant_id=participant_id, shell=shell, command=command, run_as=run_as,
                     timeout_s=timeout_s, max_output=1048576, **_ai(ai_action))
    if not res.get("ok"):
        raise _fail(res, "job_start failed")
    return res


async def job_status(s: Session, job_id: str) -> dict[str, Any]:
    res = await _req(s, "job_status", JOB_REQ_TIMEOUT_S, job_id=job_id)
    if not res.get("ok"):
        raise _fail(res, "job_status failed")
    return res


async def job_output(s: Session, job_id: str, stream: str, offset: int, max_bytes: int) -> dict[str, Any]:
    res = await _req(s, "job_output", JOB_REQ_TIMEOUT_S, job_id=job_id, stream=stream, offset=offset, max_bytes=max_bytes)
    if not res.get("ok"):
        raise _fail(res, "job_output failed")
    return res


async def job_kill(s: Session, job_id: str, reason: str, *, ai_action: dict[str, str] | None = None) -> None:
    res = await _req(s, "job_kill", JOB_REQ_TIMEOUT_S, job_id=job_id, reason=reason, **_ai(ai_action))
    if not res.get("ok"):
        raise _fail(res, "job_kill failed")


async def job_release(s: Session, job_id: str) -> None:
    await _req(s, "job_release", JOB_REQ_TIMEOUT_S, job_id=job_id)


# GetFolderPath is a .NET call that Constrained Language Mode blocks: the catch reads the registry with a cmdlet only (no .NET, no cast);
# Get-ItemProperty expands REG_EXPAND_SZ.
DESKTOP_CMD = ("try { [Environment]::GetFolderPath('Desktop') } catch { (Get-ItemProperty -LiteralPath "
               "'HKCU:\\Software\\Microsoft\\Windows\\CurrentVersion\\Explorer\\User Shell Folders').Desktop }")
WIN_PATH_RE = re.compile(r"(?:[A-Za-z]:\\|\\\\[^\\\r\n]+\\[^\\\r\n]+)[^\r\n]*")  # one line: X:\... or \\server\share...
PC_PATH_MAX = 2048
REAL_PATH_MAX = 1024


def _shown(c: str) -> bool:
    return c.isprintable() or unicodedata.category(c) == "Zs"  # Windows names may hold a non-breaking space


def _pc_path(value: Any, fallback: str) -> str:
    """The path the PC reports for a written file, when it is a plain one-line Windows path of a sane length; else ``fallback``."""
    if isinstance(value, str) and len(value) <= PC_PATH_MAX and all(map(_shown, value)) and WIN_PATH_RE.fullmatch(value):
        return value
    return fallback


def _put_fail(res: dict[str, Any]) -> OpError:
    exc = _fail(res, "file_put failed")
    real = res.get("real_path")
    if isinstance(real, str):
        real = "".join(c if _shown(c) else " " for c in real[:PC_PATH_MAX]).strip()[:REAL_PATH_MAX]
        if WIN_PATH_RE.fullmatch(real):
            exc.real_path = real
    return exc


async def resolve_desktop(s: Session) -> str:
    if s.desktop_dir:
        return s.desktop_dir
    target = s.target
    s.log("EXEC", "internal: resolve the logged-on user's Desktop folder")
    # An older agent prints the whole wrapper script on stderr before the CLM error id: a small max_output would cut the id off.
    res = await _req(s, "exec", 30, shell="powershell", command=DESKTOP_CMD, run_as="user", timeout_s=15, max_output=uia.CLM_SCAN_MAX)
    if not res.get("ok"):
        raise _fail(res, "exec failed")
    if s.target != target:  # the answer may belong to the user who was there before
        raise OpError("desktop_unknown: the user of this session changed; send the file again")
    out = str(res.get("stdout") or "").strip()
    if res.get("exit_code") or len(out) > 1024 or not WIN_PATH_RE.fullmatch(out):
        why = " (PowerShell on the PC is restricted: Constrained Language Mode)" if uia.clm_blocked(res.get("stdout"), res.get("stderr")) else ""
        raise OpError(f"desktop_unknown: the user's Desktop folder could not be found{why}; give a destination folder (dest_dir)")
    s.desktop_dir = out
    return out


def join_win(directory: str, name: str) -> str:
    return directory.rstrip("\\/") + "\\" + name


def _is_count(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _stated_size(res: dict[str, Any]) -> int:
    """The `size` a res states for the CHUNKs that follow. Without a usable one there is nothing to wait for or to check against."""
    size = res.get("size")
    if not _is_count(size):
        raise OpError("bad answer from the PC")
    return size


async def _fetch_png(s: Session, t_name: str, max_bytes: int, what: str, **fields: Any) -> tuple[bytes, int, int]:
    """A request whose answer is a PNG: the res (w, h, size, sha256) and the CHUNKs of ``transfer_id``. Checks size and hash. Used by the
    screenshot and by the pictures of a stall report (job_shot)."""
    tun = s.require_active()
    tid = str(uuid.uuid4())
    buf = bytearray()
    tr = tun.expect_transfer(tid, buf.extend, max_bytes)
    try:
        res = await _req(s, t_name, 30, transfer_id=tid, **fields)
        if not res.get("ok"):
            raise _fail(res, f"{what} failed")
        size = _stated_size(res)
        if size > max_bytes:
            raise OpError(f"{what} is {size} bytes, over the {max_bytes} limit")
        if size and not tr.done.done():
            try:
                await asyncio.wait_for(asyncio.shield(tr.done), OP_TIMEOUT_S)
            except asyncio.TimeoutError:
                raise OpError(f"timeout: the {what} did not arrive") from None
            except (ValueError, TunnelClosed) as exc:
                raise _broken(f"{what} transfer failed: {exc}", exc) from None
        elif tr.done.done() and tr.done.exception():
            raise _broken(f"{what} transfer failed: {tr.done.exception()}", tr.done.exception())
        data = bytes(buf)
        if size and len(data) != size:
            raise OpError(f"{what} size mismatch")
        if res.get("sha256") and hashlib.sha256(data).hexdigest() != str(res["sha256"]).lower():
            raise OpError(f"{what} sha256 mismatch")
        w, h = (v if _is_count(v) else 0 for v in (res.get("w"), res.get("h")))
        return data, w, h
    finally:
        tun.transfers.pop(tid, None)


async def screenshot(s: Session, monitor: int, *, ai_action: dict[str, str] | None = None) -> tuple[bytes, int, int]:
    return await _fetch_png(s, "screenshot", 64 << 20, "screenshot", monitor=monitor, **_ai(ai_action))


STALL_SHOT_MAX_BYTES = 16 << 20


async def job_report(s: Session, job_id: str, stall_seq: int) -> dict[str, Any]:
    """The stall report the PC holds for the job (PROTOCOL.md §A job_report)."""
    res = await _req(s, "job_report", JOB_REQ_TIMEOUT_S, job_id=job_id, stall_seq=stall_seq)
    if not res.get("ok"):
        raise _fail(res, "job_report failed")
    rep = res.get("report")
    if not isinstance(rep, dict):
        raise OpError("bad job_report from the PC")
    return rep


async def job_shot(s: Session, job_id: str, stall_seq: int, index: int, max_bytes: int = STALL_SHOT_MAX_BYTES) -> tuple[bytes, int, int]:
    """One picture of a stall report: the PNG, its width and height. ``max_bytes`` is the transfer limit."""
    return await _fetch_png(s, "job_shot", max_bytes, "stall picture", job_id=job_id, stall_seq=stall_seq, index=index)


async def pull(s: Session, path: str, sink: Callable[[bytes], None], max_bytes: int, line: TransferLine | None = None,
               stated: Callable[[int], None] | None = None, *,
               ai_action: dict[str, str] | None = None) -> tuple[int, str]:
    """file_get: stream the PC file into ``sink``; verifies size and sha256 against the daemon's res. ``line`` learns of a refusal by
    the PC as soon as it is here; a download that the PC accepted settles only when this returns. ``stated`` gets the size the PC
    answered. What ``sink`` or ``stated`` raises ends the transfer and comes out as it is, a ValueError of ``sink`` as OpError."""
    tun = s.require_active()
    tid = str(uuid.uuid4())
    tr = tun.expect_transfer(tid, sink, max_bytes)

    def pending(rid: str, fut: asyncio.Future) -> None:
        def refusal() -> tuple[str, OpError] | None:
            res = _arrived(fut)
            return None if res is None or res.get("ok") else (path, _fail(res, "file_get failed"))
        if line is not None:
            line.answered = refusal
    try:
        res = await _req(s, "file_get", 60, pending, transfer_id=tid, path=path, max_bytes=max_bytes, **_ai(ai_action))
        if not res.get("ok"):
            raise _fail(res, "file_get failed")
        size = _stated_size(res)
        if size > max_bytes:
            raise OpError(f"file is {size} bytes; the transfer limit is {max_bytes}")
        if stated is not None:
            stated(size)
        if size == 0 and not tr.done.done():  # an empty file sends no chunk: check what has arrived, without waiting
            got, sha = tr.received, tr.sha.hexdigest()
        else:
            try:
                got, sha = await asyncio.wait_for(asyncio.shield(tr.done), TRANSFER_TIMEOUT_S)
            except asyncio.TimeoutError:
                raise OpError("timeout: the file did not arrive") from None
            except (ValueError, TunnelClosed) as exc:
                raise _broken(f"transfer failed: {exc}", exc) from None
        if got != size:
            raise OpError("size mismatch")
        if res.get("sha256") and str(res["sha256"]).lower() != sha:
            raise OpError("sha256 mismatch")
        return got, sha
    finally:
        tun.transfers.pop(tid, None)


def _named_path(res: dict[str, Any]) -> str | None:
    path = res.get("path")
    return path if isinstance(path, str) and path else None


async def push(s: Session, dest_path: str, size: int, sha256: str, chunks: Iterable[bytes], overwrite: bool,
               line: TransferLine | None = None, *, ai_action: dict[str, str] | None = None) -> str | None:
    """file_put: send the request, stream CHUNKs (R->D), wait for the res. Returns the path the PC answered, None when it named none.
    ``line`` learns of the PC's answer as soon as it is here."""
    tun = s.require_active()
    tid = str(uuid.uuid4())

    def pending(rid: str, fut: asyncio.Future) -> None:
        def answered() -> tuple[str | None, OpError | None] | None:
            res = _arrived(fut)
            if res is None:
                return None
            return (_named_path(res), None) if res.get("ok") else (dest_path, _put_fail(res))
        if line is not None:
            line.answered = answered
    try:
        rid, fut = await tun.send_request("file_put", pending, session_id=s.id, transfer_id=tid, path=dest_path, size=size, sha256=sha256,
                                          overwrite=overwrite, **_ai(ai_action))
    except TunnelClosed:
        raise OpError("PC went offline") from None
    try:
        offset = 0
        for data in chunks:
            if fut.done():
                break
            offset += len(data)
            await tun.send_bytes(frames.encode_chunk(tid, offset - len(data), data, offset >= size))
            await asyncio.sleep(0)
        if size == 0 and not fut.done():
            await tun.send_bytes(frames.encode_chunk(tid, 0, b"", True))
        try:
            res = await asyncio.wait_for(fut, TRANSFER_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise OpError("timeout: the PC did not confirm the file") from None
        except TunnelClosed:
            raise OpError("PC went offline") from None
    except TunnelClosed:  # a send that was still held: the PC may have answered already, and the journal then has that answer
        res = _arrived(fut)
        if res is None:
            raise OpError("PC went offline") from None
    finally:
        tun.drop_request(rid)
    if not res.get("ok"):
        raise _put_fail(res)
    return _named_path(res)


class Upload:
    """Viewer -> PC upload: the viewer sends CHUNK frames after its ``file_put`` message; the relay forwards them one by
    one (same bytes, validated) and awaits the daemon's res."""

    def __init__(self, s: Session, transfer_id: str, dest_path: str, size: int, rid: str, fut: asyncio.Future) -> None:
        self.s, self.transfer_id, self.dest_path, self.size = s, transfer_id, dest_path, size
        self.rid, self.fut = rid, fut
        self.offset = 0
        self.finished = False
        self.line: TransferLine | None = None  # the journal's result line, of the viewer that wrote the start line

    @classmethod
    async def start(cls, s: Session, transfer_id: str, dest_path: str | None, size: int, sha256: str, overwrite: bool, name: str = "",
                    line: TransferLine | None = None) -> "Upload":
        """Without ``dest_path`` the PC gets ``name`` and picks the Desktop of the session's user itself (feature upload_desktop).
        ``line`` gets the upload as soon as the PC can answer it, which may be before this returns."""
        tun = s.require_active()
        where = {"path": dest_path} if dest_path is not None else {"name": name}
        # without a path of our own this is only the journal's and the viewer's text until the PC names the file
        shown = dest_path if dest_path is not None else join_win("<Desktop>", name)
        made: list[Upload] = []

        def pending(rid: str, fut: asyncio.Future) -> None:
            up = cls(s, transfer_id, shown, size, rid, fut)
            if line is not None:
                up.line, line.answered = line, up.answered
            made.append(up)
        try:
            await tun.send_request("file_put", pending, session_id=s.id, transfer_id=transfer_id, size=size, sha256=sha256, overwrite=overwrite, **where)
        except TunnelClosed:
            raise OpError("PC went offline") from None
        return made[0]

    async def forward(self, raw: bytes, chunk: frames.Chunk) -> bool:
        """Forward one viewer chunk. Returns True when it was the last one."""
        if self.finished or self.fut.done():
            return True
        if chunk.offset != self.offset or self.offset + len(chunk.data) > self.size:
            raise OpError("upload chunk out of order or over the declared size")
        self.offset += len(chunk.data)
        last = chunk.last or self.offset >= self.size
        if last and self.offset != self.size:
            raise OpError("upload ended before the declared size")
        out = raw if (chunk.last == last) else frames.encode_chunk(chunk.transfer_id, chunk.offset, chunk.data, last)
        try:
            await self.s.tunnel.send_bytes(out)
        except TunnelClosed:
            raise OpError("PC went offline") from None
        if last:
            self.finished = True
        return last

    async def result(self) -> str:
        try:
            res = await asyncio.wait_for(self.fut, TRANSFER_TIMEOUT_S)
        except asyncio.TimeoutError:
            raise OpError("timeout: the PC did not confirm the file") from None
        except TunnelClosed:
            raise OpError("PC went offline") from None
        finally:
            self.s.tunnel.drop_request(self.rid)
        if not res.get("ok"):
            raise _put_fail(res)
        return _pc_path(res.get("path"), self.dest_path)

    def answered(self) -> tuple[str, OpError | None] | None:
        """The PC's answer when it is here already, waited for or not: the file's path and the error, if it is one. None without."""
        res = _arrived(self.fut)
        if res is None:
            return None
        if not res.get("ok"):
            return self.dest_path, _put_fail(res)
        return _pc_path(res.get("path"), self.dest_path), None

    def abort(self) -> None:
        self.s.tunnel.drop_request(self.rid)


# The relay's own texts for the words of a clipboard the PC could not use (PROTOCOL.md §A "Clipboard").
_CLIP_NOT_OPENED = "the PC's clipboard could not be opened: the screen is locked or another program holds it"
CLIP_SET_WHY = {
    "clipboard_busy": f"{_CLIP_NOT_OPENED}. Nothing was changed, the old content is still there",
    "clipboard_failed": "Windows refused the new text. It is not on the PC's clipboard, and the old text may be gone",
}
CLIP_GET_WHY = {
    "clipboard_busy": f"{_CLIP_NOT_OPENED}. This does not say that it is empty",
    "clipboard_failed": "Windows refused to give the text of the PC's clipboard. This does not say that it is empty",
}
CLIP_UNCONFIRMED = ("the program on this PC is an older one and does not confirm that the text was replaced: the old text may still be "
                    "on the clipboard. Check with support_clipboard_get: only the new text in its answer proves it")


def _clip_fail(res: dict[str, Any], why: dict[str, str], default: str) -> OpError:
    """A refused clipboard request: the relay's text for a bare word of ``why``, else as ``_fail``."""
    error = res.get("error")
    if isinstance(error, str) and error in why:  # a list or another type from the PC is not looked up
        return OpError(f"{error}: {why[error]}")
    return _fail(res, default)


async def clip_get(s: Session, *, ai_action: dict[str, str] | None = None) -> str:
    res = await _req(s, "clip_get", OP_TIMEOUT_S, **_ai(ai_action))
    if not res.get("ok"):
        raise _clip_fail(res, CLIP_GET_WHY, "clip_get failed")
    text = str(res.get("text") or "")
    if len(text.encode("utf-8", "replace")) > CLIP_MAX_BYTES:
        raise OpError("too_large: clipboard text is over the 1 MiB limit")
    return text


async def clip_set(s: Session, text: str, *, ai_action: dict[str, str] | None = None) -> bool:
    """True: the PC confirmed that Windows took the text. False: an older program, which does not say. ``text`` may be a password:
    it goes into the request only."""
    try:
        res = await _req(s, "clip_set", OP_TIMEOUT_S, text=text, **_ai(ai_action))
    except OpError as exc:
        if pc_lost(exc):
            raise
        raise _unanswered("timeout: the PC did not answer; it is not known whether the text was replaced") from None
    if not res.get("ok"):
        raise _clip_fail(res, CLIP_SET_WHY, "clip_set failed")
    return res.get("confirmed") is True


PASTE_TIMEOUT_S = 15.0  # longer than the PC waits for its own helper (12 s) after the up to 2 s for its clipboard


class PasteRefused(OpError):
    """The PC did not enter the text and said why. ``code``: a word of ``paste.CODES``; ``clipboard``: one of ``paste.CLIPBOARD``,
    "" when the PC had not changed it; ``retry``: one of ``paste.RETRIES``, set when the PC goes on trying to put it back, "" otherwise.
    The message is the relay's own."""

    def __init__(self, code: str, clipboard: str, retry: str = "") -> None:
        why = paste.RETRY_WHY if retry else paste.CLIPBOARD_WHY.get(clipboard, "")
        super().__init__(f"{code}: {paste.WHY[code]}{why}")
        self.code = code
        self.clipboard = clipboard
        self.retry = retry


class Pasted(NamedTuple):
    """A paste the PC reports as done. ``clipboard``: one of ``paste.CLIPBOARD``; ``reader``: one of ``paste.READERS``, set when the text
    was handed over to a program the PC could not tell, "" otherwise; ``retry``: one of ``paste.RETRIES``, set when the clipboard is
    ``not_restored`` and the PC goes on trying, "" otherwise."""

    clipboard: str
    reader: str = ""
    retry: str = ""


async def paste_text(s: Session, text: str, *, ai_action: dict[str, str] | None = None) -> Pasted:
    """Enter ``text`` by paste: what became of the user's clipboard, whether the PC goes on trying to put it back, and who was handed
    the text. An OpError with ``maybe_sent`` means that the outcome is not known. ``text`` may be a password: it goes into the request
    only."""
    res = await _req(s, "paste_text", PASTE_TIMEOUT_S, text=text, **_ai(ai_action))
    word = res.get("clipboard") if res.get("clipboard") in paste.CLIPBOARD else ""
    # compared with the items of a tuple: a list or another type from the PC is dropped, not raised on
    retry = res["clipboard_retry"] if word == "not_restored" and res.get("clipboard_retry") in paste.RETRIES else ""
    if res.get("ok"):
        if word:
            return Pasted(word, res["reader"] if res.get("reader") in paste.READERS else "", retry)
    elif res.get("error") in paste.CODES:
        raise PasteRefused(res["error"], word, retry)
    elif str(res.get("error")).partition(":")[0] in paste.REFUSED_EARLY:
        raise _fail(res, "paste_text failed")
    raise _unanswered(paste.UNKNOWN)  # timeout, helper_lost, session_ended, failed, or a word the relay does not know


PLACE_TIMEOUT_S = 10.0  # the PC answers within about 3 s
PLACE_RESULTS = ("moved", "unchanged", "refused", "busy")
PLACE_REASONS = ("screen_locked", "being_dragged", "person_placed", "prompt_open", "pointer_near", "too_soon")
PLACE_WAIT_MAX_S = 30


async def indicator_place(s: Session, corner: str, *, ai_action: dict[str, str] | None = None) -> tuple[str, str, int]:
    """(result, reason, seconds to wait). Only words of the relay's own lists come out of an
    answer; the error text of a failed request is marked for the agent (``_fail``)."""
    res = await _req(s, "indicator_place", PLACE_TIMEOUT_S, corner=corner, **_ai(ai_action))
    if not res.get("ok"):
        raise _fail(res, "indicator_place failed")
    result, reason, wait = res.get("result"), res.get("reason"), res.get("wait_s")
    if result not in PLACE_RESULTS or (result == "refused" and reason not in PLACE_REASONS):
        raise _unanswered("pc_error: the PC gave an answer to indicator_place that the relay does not know")
    reason = reason if result == "refused" else ""
    if reason != "too_soon":
        return result, reason, 0
    wait = min(max(wait, 1), PLACE_WAIT_MAX_S) if isinstance(wait, int) and not isinstance(wait, bool) else PLACE_WAIT_MAX_S
    return result, reason, wait


async def file_list(s: Session, path: str, *, ai_action: dict[str, str] | None = None) -> list[dict[str, Any]]:
    res = await _req(s, "file_list", OP_TIMEOUT_S, path=path, **_ai(ai_action))
    if not res.get("ok"):
        raise _fail(res, "file_list failed")
    return [e for e in (res.get("entries") or []) if isinstance(e, dict)]


def _input_tunnel(s: Session, events: list[dict[str, Any]]) -> Tunnel:
    """The tunnel these input events would go to; raises what refuses them."""
    tun = s.require_active()
    if any(e.get("k") == "sas" for e in events) and not tun.logon_screen:  # Ctrl+Alt+Del: only a daemon that knows `sas` gets it
        raise OpError("unsupported: Ctrl+Alt+Delete needs a newer program on the PC (feature logon_screen)")
    return tun


async def send_input(s: Session, events: list[dict[str, Any]], *, ai_action: dict[str, str] | None = None, viewer: bool = False) -> None:
    """Forward input events. Journals nothing itself: the agent tools write their own lines, the web viewer's input goes through
    ``send_viewer_input``, which sets ``viewer``: a PC with input_guard lets only such input drag its indicator."""
    tun = _input_tunnel(s, events)
    if any(e.get("k") == "sas" for e in events):
        s.last_error = None  # a fresh attempt: an older sas_failed must not be read as the answer to this one
    try:
        mark = {"viewer": True} if viewer and tun.input_guard else {}
        await tun.send_json({"t": "input", "session_id": s.id, "ev": events, **_ai(ai_action), **mark})
    except TunnelClosed:
        raise OpError("PC went offline") from None


async def send_viewer_input(s: Session, p: Participant, events: list[dict[str, Any]]) -> None:
    """Input of the web viewer: ``send_input`` inside the place's journaled control period (VIEWER_CONTROL start and end lines with
    counts, never keys or text). Pointer moves alone are forwarded without a journal line."""
    if all(e["k"] == "move" for e in events):
        await send_input(s, events, viewer=True)
        return
    _input_tunnel(s, events)  # refused input writes no line
    await s.control_period(p).forward(events, lambda: send_input(s, events, viewer=True))


_KEYS = {"move", "down", "up", "wheel", "key", "text", "sas"}
_BUTTONS = {"left", "right", "middle"}


def sanitize_events(raw: Any) -> list[dict[str, Any]]:
    """Validate viewer input events (PROTOCOL.md §A). Raises OpError on anything malformed."""
    if not isinstance(raw, list) or len(raw) > 256:
        raise OpError("ev must be a list of at most 256 events")
    out: list[dict[str, Any]] = []
    for e in raw:
        if not isinstance(e, dict) or e.get("k") not in _KEYS:
            raise OpError("bad input event")
        k = e["k"]
        if k == "move":
            out.append({"k": k, "x": _int(e.get("x")), "y": _int(e.get("y"))})
        elif k in ("down", "up"):
            if e.get("b") not in _BUTTONS:
                raise OpError("bad mouse button")
            out.append({"k": k, "b": e["b"]})
        elif k == "wheel":
            out.append({"k": k, "dy": _int(e.get("dy"))})
        elif k == "sas":
            out.append({"k": k})
        elif k == "key":
            code = e.get("code")
            if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z0-9]{1,24}", code) or not isinstance(e.get("down"), bool):
                raise OpError("bad key event")
            out.append({"k": k, "code": code, "down": e["down"]})
        else:
            text = e.get("s")
            if not isinstance(text, str) or len(text) > 4096:
                raise OpError("bad text event")
            out.append({"k": k, "s": text})
    return out


def _int(v: Any) -> int:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or abs(v) > 1_000_000:
        raise OpError("bad coordinate")
    return int(v)
