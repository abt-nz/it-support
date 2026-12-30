# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""One-time file links (PROTOCOL.md §C): ``support_file_link`` -> ``PUT /dist/upload?k=`` or ``GET /dist/download?k=``.

A link moves one file between a machine and the caller's support tmp slot. It rests on its secret ticket (the store keeps only its hash),
starts one transfer within ``LINK_TTL_S`` and is spent by one conditional update after the access check and before the first body byte; a
refusal before that does not spend it. The files that came in by a link are deleted by age (``storage.sweep_uploads``). Until then they count
against the ceiling of their caller, in files and in bytes, together with the uploads under way (``FileLinks._held``).

A cancelled ``await asyncio.to_thread(...)`` returns while its thread still works, so ``_Upload`` and ``_Source`` own their descriptor and a
lock: every use takes the lock, and after ``drop`` / ``close`` a late call touches nothing. Closing is started in a thread and not awaited."""
from __future__ import annotations

import asyncio
import errno
import functools
import hashlib
import math
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from starlette.requests import ClientDisconnect, Request
from starlette.responses import JSONResponse, Response, StreamingResponse

from . import bodies
from . import storage
from ._vendor import safe_fs
from .auth import Operator
from .auth.store import Credential
from .clientip import rate_key
from .recorder import reserve_mb
from .state import quick_id

UPLOAD, DOWNLOAD = "upload", "download"

# Read at use time.
LINK_TTL_S = 600.0  # a transfer must start within this
MAX_OPEN = 5  # links of one caller: unused unexpired ones and running transfers
MAX_KEPT_FILES = 100  # uploaded files of one caller: those kept and the uploads under way
MAX_KEPT_SIZES = 10  # ... and their bytes: this many times file_max_bytes
BAD_LINKS_PER_10MIN = 10  # unknown tickets from one address (clientip.rate_key)
UPLOAD_GRACE_S = 60.0  # the total time of an upload: this, and the largest file at UPLOAD_MIN_RATE
UPLOAD_MIN_RATE = 64 * 1024  # bytes per second
UPLOAD_KEEP_S = 23 * 3600.0  # an uploaded file older than this is deleted ...
SWEEP_EVERY_S = 600.0  # ... by a pass this often: within 24 h while the relay runs
SPACE_EVERY = 16 << 20  # bytes between two looks at the free space while a body streams in
PIECE = 256 << 10  # bytes collected before one write, and one read of a download

_NO_FILE = (errno.ENOENT, errno.ELOOP, errno.ENOTDIR, errno.EINVAL, errno.EISDIR, errno.ENXIO, errno.ENAMETOOLONG)  # no such regular file
_NOTE = ("On Windows use curl.exe: in PowerShell curl is another command. The first attempt spends the link; give it to the command, "
         "not to a chat.")
# The name of a downloaded file is the PC side's choice: it must not pick the file that the command writes on the agent's machine.
_DOWNLOAD_NOTE = _NOTE + ' "name" comes from the PC, so the command saves under a neutral name: choose the final name yourself.'


class LinkRefused(Exception):
    """No link is made: ``code`` and ``message`` of the tool error."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code, self.message = code, message


class _Failed(Exception):
    """An upload that ends with an error after its link was spent."""

    def __init__(self, status: int, code: str) -> None:
        super().__init__(code)
        self.status, self.code = status, code


def upload_time_s(limit: int) -> float:
    """The time one upload has in all, for a largest file of ``limit`` bytes."""
    return UPLOAD_GRACE_S + limit / UPLOAD_MIN_RATE


def _error(status: int, code: str, headers: dict[str, str] | None = None) -> JSONResponse:
    retry = {"Retry-After": "60"} if status == 429 or code == "unavailable" else {}
    return JSONResponse({"error": code}, status_code=status, headers={"Cache-Control": "no-store", **retry, **(headers or {})})


def _utc(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def _frees_at(oldest: float) -> float:
    """By when the sweep has deleted the file that was written at ``oldest``."""
    return oldest + UPLOAD_KEEP_S + SWEEP_EVERY_S


def _ceiling_reached(oldest: float | None) -> JSONResponse:
    """The refusal of an upload over the caller's ceiling; ``oldest``: the mtime of the oldest kept file, None when none is kept."""
    frees = None if oldest is None else _frees_at(oldest)
    wait = 60 if frees is None else max(1, math.ceil(frees - time.time()))
    return JSONResponse({"error": "upload_limit", "frees_at": None if frees is None else _utc(frees)}, status_code=429,
                        headers={"Cache-Control": "no-store", "Retry-After": str(wait)})


def _off_loop(fn: Callable[[], None]) -> None:
    """Run a closing call in a worker thread without waiting for it: it may have to wait for a read or write that is under way."""
    try:
        asyncio.get_running_loop().run_in_executor(None, fn)
    except RuntimeError:  # the executor is shut down
        fn()


def _probe(storage_dir: Path, parts: tuple[str, ...]) -> int:
    """The size of the regular file at the logical ``parts``, reached through no symlink."""
    fd = safe_fs.open_file_beneath(storage_dir, *storage.beneath_storage(parts))
    try:
        return os.fstat(fd).st_size
    finally:
        os.close(fd)


class _Upload:
    """The writer, the hash and the lock of one upload. Every method that touches the descriptor runs in a thread."""

    def __init__(self, storage_dir: Path, user_id: str, agent_id: str, name: str) -> None:
        self.storage_dir, self.user_id, self.agent_id, self.name = Path(storage_dir), user_id, agent_id, name
        self.folder = storage.new_upload_dir()
        self.received = 0  # bytes of the body, counted on the loop
        self.saved = False
        self._hash = hashlib.sha256()
        self._writer: storage.TmpWriter | None = None
        self._closed = False
        self._lock = threading.Lock()

    def open(self, declared: int, reserve: int) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                self.storage_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise storage.StorageError(f"cannot write the tmp slot ({exc.__class__.__name__})") from None
            storage.check_reserve(self.storage_dir, declared, reserve)
            self._writer = storage.TmpWriter(self.storage_dir, self.user_id, self.folder, self.name, self.agent_id)

    def look(self, rest: int, reserve: int) -> None:
        """``rest``: the bytes of the declared length that are still to come; SPACE_EVERY for a body without one."""
        storage.check_reserve(self.storage_dir, rest, reserve)

    def write(self, data: bytes) -> None:
        with self._lock:
            if self._closed or self._writer is None:
                raise storage.StorageError("the upload is closed")
            self._writer.write(data)
            self._hash.update(data)

    def hexdigest(self) -> str:
        return self._hash.hexdigest()

    def commit(self) -> str:
        """fsync and rename; returns the logical path."""
        with self._lock:
            if self._closed or self._writer is None:
                raise storage.StorageError("the upload is closed")
            path = self._writer.commit()
            self.saved = True
            return path

    def drop(self) -> None:
        """Remove what is not saved: the part file and the directory. Never raises."""
        with self._lock:
            if self.saved or self._closed:
                return
            self._closed = True
            if self._writer is not None:
                self._writer.abort()
            storage.remove_upload_dir(self.storage_dir, self.user_id, self.folder, self.agent_id)


class _Source:
    """The one descriptor of a download, its hash and its lock; an iterator over at most the bytes that the file had when it was opened."""

    def __init__(self, storage_dir: Path, parts: tuple[str, ...]) -> None:
        self.storage_dir, self.parts = Path(storage_dir), parts
        self.size = self.sent = 0
        self.ended = False  # every byte of ``size`` was read and asked for more
        self._fd = -1
        self._left = 0
        self._closed = False
        self._hash = hashlib.sha256()
        self._lock = threading.Lock()

    def open(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._fd = safe_fs.open_file_beneath(self.storage_dir, *storage.beneath_storage(self.parts))
            self.size = self._left = os.fstat(self._fd).st_size

    def __iter__(self) -> "_Source":
        return self

    def __next__(self) -> bytes:
        with self._lock:
            if self._fd < 0:
                raise StopIteration
            data = os.read(self._fd, min(PIECE, self._left)) if self._left else b""
            if not data:  # the end, or a file that got shorter
                self.ended = not self._left
                raise StopIteration
            self._left -= len(data)
            self._hash.update(data)
            self.sent += len(data)
            return data

    def hexdigest(self) -> str:
        return self._hash.hexdigest()

    def close(self) -> None:
        with self._lock:
            self._closed = True
            fd, self._fd = self._fd, -1
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass


class _Attachment(StreamingResponse):
    """The bytes of a ``_Source`` as a download. ``done`` runs however it ends: sent, client gone, cancelled at shutdown."""

    def __init__(self, source: _Source, name: str, done: Callable[[], None]) -> None:
        super().__init__(source, media_type="application/octet-stream", headers={
            "Content-Length": str(source.size), "Content-Disposition": f'attachment; filename="{storage.clean_leaf(name)}"',
            "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "Accept-Ranges": "none"})
        self._done = done

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:  # not `background`: that does not run when the task is cancelled
            self._done()


class FileLinks:
    def __init__(self, relay: Any) -> None:
        self.relay = relay
        self.running: dict[str, tuple[str, str]] = {}  # ticket_hash -> (user, agent) of the transfers under way; in memory only
        self.opening: set[str] = set()  # ticket_hash of the requests between the look-up of their link and its spending
        self.reserved: dict[str, tuple[tuple[str, str], int]] = {}  # directory of an upload under way -> ((user, agent), its bytes)
        self._task: asyncio.Task[None] | None = None

    # -- deletion of uploaded files
    def start(self) -> None:
        self._task = asyncio.get_running_loop().create_task(self._sweep_loop())

    def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            self._task = None

    async def _sweep_loop(self) -> None:
        while True:
            try:
                await self.sweep()
            except Exception as exc:  # noqa: BLE001 — the loop must survive
                self.relay.log.warning("deleting old uploaded files failed: %r", exc)
            await asyncio.sleep(SWEEP_EVERY_S)

    async def sweep(self) -> None:
        """One pass. It runs with the links switched off too, so that files uploaded before are deleted."""
        removed, errors = await asyncio.to_thread(storage.sweep_uploads, self.relay.settings.storage_dir, time.time() - UPLOAD_KEEP_S)
        if removed:
            self.relay.log.info("removed %d uploaded files older than %g hours", removed, UPLOAD_KEEP_S / 3600)
        if errors:
            self.relay.log.warning("old uploaded files: %d files or directories could not be read or removed", errors)

    # -- the ceiling of one caller
    async def _held(self, user_id: str, agent_id: str, begin: tuple[str, int] | None = None) -> tuple[int, int, float | None]:
        """(files, bytes, oldest mtime of a kept file or None): the uploaded files of the caller and its uploads under way; StorageError.

        ``begin`` (directory, bytes) reserves for an upload that starts here, and it is not counted. The reservation and the look at the
        others have no await between them, so parallel uploads see each other; the scan passes by the directories of the others, so one that
        finishes meanwhile is counted once. The caller of this method removes the reservation."""
        who = (user_id, agent_id)
        others = {folder: size for folder, (owner, size) in self.reserved.items() if owner == who}
        if begin is not None:
            self.reserved[begin[0]] = who, begin[1]
        files, size, oldest = await asyncio.to_thread(storage.upload_usage, self.relay.settings.storage_dir, user_id, agent_id, set(others))
        return files + len(others), size + sum(others.values()), oldest

    # -- issue
    async def issue(self, op: Operator, direction: str, *, name: str = "", executor_path: str = "", sha256: str = "",
                    check: Callable[[], None] | None = None) -> dict[str, Any]:
        """A new link of ``op``, as the answer of ``support_file_link``; LinkRefused. ``check`` runs after the look at the disk (the
        file of a download, the uploaded files before an upload), which waits, and before the link is made."""
        settings = self.relay.settings
        path: str | None = None
        size = 0
        if direction == UPLOAD:
            leaf = storage.clean_leaf(name, "").rstrip(".")  # the cut to 100 characters may leave a dot, which the writer would strip
            if not leaf:
                raise LinkRefused("invalid_arguments", "name has no usable character (letters, digits, '.', '_', '-')")
            try:
                files, held, oldest = await self._held(op.user_id, op.agent_id)
            except storage.StorageError as exc:
                raise LinkRefused("storage_failed", str(exc)) from None
            ceiling = MAX_KEPT_SIZES * settings.file_max_bytes
            if files >= MAX_KEPT_FILES or held >= ceiling:
                when = ("wait for your running uploads to end" if oldest is None
                        else f"the oldest of them is deleted by {_utc(_frees_at(oldest))}")
                raise LinkRefused("upload_limit", f"your uploaded files, running uploads included, are at the ceiling of {MAX_KEPT_FILES} "
                                  f"files or {ceiling} bytes; nothing is deleted to make room: {when}")
            if check is not None:
                check()
        else:
            try:
                source = storage.saved_file(settings.storage_dir, op.user_id, executor_path, op.agent_id)
            except storage.StorageError:
                raise LinkRefused("path_not_allowed", "only a file that a support tool saved in your own tmp slot can be downloaded: pass "
                                  "its executor_path unchanged") from None
            try:
                size = await asyncio.to_thread(_probe, settings.storage_dir, source.parts)
            except OSError as exc:
                if exc.errno in _NO_FILE:
                    raise LinkRefused("not_found", "no such regular file: pass the executor_path another tool returned, unchanged") from None
                raise LinkRefused("storage_failed", f"cannot read the file ({exc.__class__.__name__})") from None
            if size > settings.file_max_bytes:
                raise LinkRefused("too_large", f"the file exceeds the {settings.file_max_bytes} byte transfer limit")
            if check is not None:
                check()
            leaf, path = storage.clean_leaf(source.name), storage.rel(*source.parts)
        who = (op.user_id, op.agent_id)
        running = sum(1 for other in self.running.values() if other == who)  # no await from here to the insert
        issued = self.relay.store.file_link_issue(direction=direction, user_id=op.user_id, agent_id=op.agent_id, credential=op.credential,
                                                  name=leaf, path=path, sha256=sha256.lower() or None, ttl_s=LINK_TTL_S,
                                                  max_open=MAX_OPEN, running=running)
        if issued is None:
            raise LinkRefused("link_limit", f"you already have {MAX_OPEN} unused or running file links; wait for them to expire or to finish")
        ticket, link_id = issued
        extra = {"path": path, "size": size} if direction == DOWNLOAD else ({"sha256": sha256.lower()} if sha256 else {})
        self.relay.audit("file_link_issued", user=op.user_id, link_id=link_id, direction=direction, name=leaf, **extra,
                         **({"agent_id": op.agent_id} if op.agent_id else {}))
        url = f"{settings.public_url}/dist/{direction}?k={ticket}"
        answer = {"link_id": link_id, "direction": direction, "url": url,
                  "expires_at": _utc(time.time() + LINK_TTL_S), "name": leaf}
        if direction == UPLOAD:
            return {**answer, "max_bytes": settings.file_max_bytes, "command": f'curl -g -sS -T "FILE" "{url}"', "note": _NOTE}
        return {**answer, "size": size, "command": f'curl -g -fsS -o "support-download-{link_id}.bin" "{url}"',
                "note": _DOWNLOAD_NOTE, "file_note": storage.FILE_NOTE}

    # -- use
    def _access(self, row: dict[str, Any]) -> tuple[int, str] | None:
        """Whether the owner of the link still has access: None, else (status, code). Only the row counts, no header of the request."""
        user_id, agent_id = row["user_id"], row["agent_id"]
        try:
            if agent_id:
                if not self.relay.store.pool_is_active(agent_id):
                    return 403, "access_ended"
                reason = self.relay.store.principal_end_refusal(user_id, agent_id, row["created_at"])
                if reason:
                    return (503, "unavailable") if reason == "store_unavailable" else (403, "access_ended")
                return None
            ids = row["token_id"], row["grant_id"], row["source_token_id"]
            credential = Credential(token_id=ids[0], grant_id=ids[1], source_token_id=ids[2]) if ids[0] or ids[1] else None
            return None if self.relay.auth.credential_live(user_id, credential) else (403, "access_ended")
        except Exception:  # noqa: BLE001 — whatever failed, the link is refused
            self.relay.log.exception("file link: cannot check the access of its owner")
            return 503, "unavailable"

    def _known(self, request: Request, ticket: str, direction: str) -> dict[str, Any] | Response:
        """The row of a link that can still be used, or the refusal. No await.

        The limiter is for unknown tickets only: a known link is answered whatever else its address has sent."""
        if not self.relay.settings.file_links:
            return _error(404, "not_found")
        try:
            row = self.relay.store.file_link(ticket, direction)
        except Exception:  # noqa: BLE001
            self.relay.log.exception("file link: cannot read the store")
            return _error(503, "unavailable")
        if row is None:
            key = rate_key(self.relay.client_ip(request))
            if self.relay.bad_link_limiter.blocked(key):
                return _error(429, "rate_limited")
            self.relay.bad_link_limiter.hit(key)
            return _error(403, "bad_ticket")
        if row["used_at"] is not None or row["expires_at"] <= time.time():
            return _error(410, "link_spent")
        denied = self._access(row)
        if denied:
            return _error(*denied)
        if row["ticket_hash"] in self.opening:  # one open per link: the caller of this look-up adds the hash before it awaits
            return _error(409, "link_busy")
        return row

    def _take(self, request: Request, row: dict[str, Any]) -> Response | None:
        """Spend the link and count its transfer: None, else the refusal. No await, so nothing comes between the look and the update."""
        denied = self._access(row)
        if denied:
            return _error(*denied)
        try:
            spent = self.relay.store.file_link_spend(row["ticket_hash"])
        except Exception:  # noqa: BLE001
            self.relay.log.exception("file link: cannot write the store")
            return _error(503, "unavailable")
        if not spent:
            return _error(410, "link_spent")
        self.running[row["ticket_hash"]] = (row["user_id"], row["agent_id"])
        self._audit("file_link_used", row, ip=self.relay.client_ip(request))
        return None

    def _audit(self, event: str, row: dict[str, Any], **fields: Any) -> None:
        self.relay.audit(event, user=row["user_id"], link_id=quick_id(row["ticket_hash"]), direction=row["direction"], **fields,
                         **({"agent_id": row["agent_id"]} if row["agent_id"] else {}))

    async def upload(self, request: Request, ticket: str) -> Response:
        row = self._known(request, ticket, UPLOAD)
        if isinstance(row, Response):
            return row
        settings = self.relay.settings
        limit = settings.file_max_bytes
        try:
            declared = bodies.declared_length(request, limit)
        except bodies.BodyTooLarge:
            return _error(413, "too_large", bodies.CLOSE)
        except bodies.BadContentLength:
            return _error(400, "bad_request")
        if not request.headers.get("content-length"):
            declared = None
        ip, began = self.relay.client_ip(request), time.monotonic()
        reserve = reserve_mb(settings.min_free_mb) << 20
        upload = _Upload(settings.storage_dir, row["user_id"], row["agent_id"], row["name"])
        taken, result, saved = False, "cancelled", {}
        self.opening.add(row["ticket_hash"])
        try:
            size = limit if declared is None else declared  # what it may take of the caller's ceiling
            try:
                files, held, oldest = await self._held(row["user_id"], row["agent_id"], (upload.folder, size))
                if files + 1 > MAX_KEPT_FILES or held + size > MAX_KEPT_SIZES * limit:
                    return _ceiling_reached(oldest)
                await asyncio.to_thread(upload.open, SPACE_EVERY if declared is None else declared, reserve)
            except storage.LowDisk:
                return _error(507, "low_disk")
            except (OSError, storage.StorageError) as exc:
                self.relay.log.warning("file link upload refused: %s", exc.__class__.__name__ if isinstance(exc, OSError) else exc)
                return _error(503, "storage_failed")
            refusal = self._take(request, row)
            if refusal is not None:
                return refusal
            taken = True
            try:
                await self._receive(request, upload, declared, limit, reserve)
                digest = upload.hexdigest()
                if row["sha256"] and digest != row["sha256"]:
                    raise _Failed(422, "sha256_mismatch")
                denied = self._access(row)  # again: the body may have taken long
                if denied:
                    raise _Failed(*denied)
                try:
                    path = await asyncio.to_thread(upload.commit)
                except storage.StorageError as exc:
                    self.relay.log.warning("file link upload failed: %s", exc)
                    raise _Failed(503, "storage_failed") from None
            except _Failed as exc:
                result = exc.code
                return _error(exc.status, exc.code, bodies.CLOSE)
            except Exception:
                result = "internal_error"
                raise
            result, saved = "ok", {"sha256": digest, "path": path}
            return JSONResponse({"executor_path": path, "size": upload.received, "sha256": digest, "name": path.rsplit("/", 1)[-1],
                                 "link_id": quick_id(row["ticket_hash"])}, headers={"Cache-Control": "no-store"})
        finally:
            self.opening.discard(row["ticket_hash"])
            self.reserved.pop(upload.folder, None)
            if not upload.saved:
                _off_loop(upload.drop)
            if taken:
                self.running.pop(row["ticket_hash"], None)
                self._audit("file_link_done", row, result=result, size=upload.received, **saved, ip=ip,
                            ms=int((time.monotonic() - began) * 1000))

    async def _receive(self, request: Request, upload: _Upload, declared: int | None, limit: int, reserve: int) -> None:
        """The body into the part file, under the size limit, the reserve and the total time; _Failed."""
        buffer = bytearray()
        look_at = SPACE_EVERY
        deadline = asyncio.timeout(upload_time_s(limit))
        try:
            async with deadline:
                async for chunk in request.stream():
                    upload.received += len(chunk)
                    if upload.received > limit:
                        raise _Failed(413, "too_large")
                    buffer += chunk
                    if len(buffer) >= PIECE:
                        piece, buffer = bytes(buffer), bytearray()
                        await asyncio.to_thread(upload.write, piece)
                    if upload.received >= look_at:
                        look_at = upload.received + SPACE_EVERY
                        rest = SPACE_EVERY if declared is None else max(0, declared - upload.received)
                        await asyncio.to_thread(upload.look, rest, reserve)
                if buffer:
                    await asyncio.to_thread(upload.write, bytes(buffer))
        except TimeoutError:
            if not deadline.expired():  # somebody else's timeout
                raise
            raise _Failed(408, "request_timeout") from None
        except ClientDisconnect:
            raise _Failed(400, "incomplete_body") from None
        except storage.LowDisk:
            raise _Failed(507, "low_disk") from None
        except storage.StorageError as exc:
            self.relay.log.warning("file link upload failed: %s", exc)
            raise _Failed(503, "storage_failed") from None

    async def download(self, request: Request, ticket: str) -> Response:
        row = self._known(request, ticket, DOWNLOAD)
        if isinstance(row, Response):
            return row
        settings = self.relay.settings
        ip, began = self.relay.client_ip(request), time.monotonic()
        source = _Source(settings.storage_dir, tuple(row["path"].split("/")))
        handed_over = False
        self.opening.add(row["ticket_hash"])
        try:
            try:
                await asyncio.to_thread(source.open)  # the only open: the bytes come from this descriptor
            except OSError as exc:
                if exc.errno in _NO_FILE:
                    return _error(404, "not_found")
                self.relay.log.warning("file link download refused: %s", exc.__class__.__name__)
                return _error(503, "storage_failed")
            if source.size > settings.file_max_bytes:
                return _error(409, "too_large")
            refusal = self._take(request, row)
            if refusal is not None:
                return refusal
            response = _Attachment(source, row["name"], functools.partial(self._sent, row, source, ip, began))
            handed_over = True
            return response
        finally:
            self.opening.discard(row["ticket_hash"])
            if not handed_over:
                _off_loop(source.close)

    def _sent(self, row: dict[str, Any], source: _Source, ip: str, began: float) -> None:
        """The end of a download, however it came."""
        self.running.pop(row["ticket_hash"], None)
        _off_loop(source.close)
        result = {"result": "ok", "sha256": source.hexdigest()} if source.ended else {"result": "broken"}
        self._audit("file_link_done", row, **result, size=source.sent, path=row["path"], ip=ip, ms=int((time.monotonic() - began) * 1000))
