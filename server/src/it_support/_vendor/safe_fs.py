# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""No-follow filesystem helpers for ROOT code that touches a tree an unprivileged uid can rewrite.

Why this exists: the per-run runner (``operations_runner.py``) runs as a dedicated uid with rwx on
``storage/{tmp,outbox,files}`` and ``logs/reasoning``; agent code can therefore rename a directory and put a symlink
(or hard link) in its place at any moment. A root process that does ``Path.resolve()`` + ``is_relative_to`` and then
re-opens the PATH, ``mkdir`` / ``chmod`` / ``unlink`` / ``rmtree`` by path, follows that link: the check proved
nothing, because the path was walked a second time. ``O_NOFOLLOW`` on the final name alone does not help either (a
link in a PARENT is followed).

The one rule of this module: PARSE the path into literal components lexically (no filesystem access, no
``resolve``), then walk the components from a trusted root, one ``openat`` per component, every one with
``O_NOFOLLOW | O_DIRECTORY``, and work on the resulting fd (``dir_fd=`` for ``unlink`` / ``rename`` / ``mkdir``).
A link in any component raises ``OSError(ELOOP)`` (``ENOTDIR`` when the kernel reports it so). Nothing is ever
followed, so there is no check-then-use window.

Stdlib only.

*root* is TRUSTED (a fixed mount point such as ``/storage``): it is opened normally and may itself be reached
through links. Everything below it is not.
"""
from __future__ import annotations

import errno
import itertools
import os
import secrets
import stat
from typing import Iterable, Iterator

_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
_O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
DIR_FLAGS = os.O_RDONLY | _O_DIRECTORY | _O_NOFOLLOW | _O_CLOEXEC

# Walks over a tree the runner uid can shape keep ONE open fd per directory level, so the depth is capped: a chain of
# thousands of levels (fd walking has no PATH_MAX limit) must not exhaust the fd table. Real trees (outbox
# ``<user>/<task>/<file>``) are two or three levels deep.
MAX_WALK_DEPTH = 128
_RMTREE_BATCH = 128

__all__ = [
    "DIR_FLAGS",
    "MAX_WALK_DEPTH",
    "check_parts",
    "split_beneath",
    "open_root",
    "open_dir_at",
    "open_dir_beneath",
    "open_file_beneath",
    "read_fd",
    "read_bytes_beneath",
    "write_atomic_beneath",
    "unlink_beneath",
    "rmtree_beneath",
    "rmtree_at",
    "latest_mtime_fd",
    "entries_fd",
]


# --- path parsing (lexical, no filesystem access) ----------------------------------------------------------------
def check_parts(parts: Iterable[str]) -> tuple[str, ...]:
    """Validate literal components: non-empty ``str``, no ``/``, no NUL, not ``.`` / ``..``. Raises ``ValueError``."""
    out: list[str] = []
    for part in parts:
        if not isinstance(part, str) or not part or part in (".", "..") or "/" in part or "\0" in part:
            raise ValueError(f"unsafe path component {part!r}")
        out.append(part)
    return tuple(out)


def split_beneath(root: str | os.PathLike[str], path: str | os.PathLike[str]) -> tuple[str, ...]:
    """Parse *path* into literal components BENEATH *root*, lexically: no ``resolve``, no ``realpath``, no stat.

    *path* is absolute (must start with *root*, compared as written, redundant ``//`` and ``/./`` tolerated) or relative
    to *root*. Empty and ``.`` components are dropped. ``..`` collapses LEXICALLY (``a/b/../c`` -> ``a/c``) and may never
    climb above *root*: the collapse is only ever applied to the returned components, which are then opened literally
    (``O_NOFOLLOW`` per component), so the scope check and the open agree on the same components whatever links
    exist. Raises ``ValueError`` when the path is not under *root*, climbs above it, or names *root* itself."""
    root_s = os.path.normpath(os.fspath(root))
    raw = os.fspath(path)
    if "\0" in raw or "\0" in root_s:
        raise ValueError("NUL in path")
    if os.path.isabs(raw):
        root_comps = [c for c in root_s.split("/") if c]
        raw_comps = [c for c in raw.split("/") if c not in ("", ".")]
        if raw_comps[: len(root_comps)] != root_comps:
            raise ValueError(f"path {raw!r} is not under {root_s!r}")
        rel_comps = raw_comps[len(root_comps):]
    else:
        rel_comps = [c for c in raw.split("/") if c not in ("", ".")]
    comps: list[str] = []
    for c in rel_comps:
        if c == "..":
            if not comps:
                raise ValueError(f"path {raw!r} climbs above {root_s!r}")
            comps.pop()
        else:
            comps.append(c)
    if not comps:
        raise ValueError(f"path {raw!r} names the root itself")
    return check_parts(comps)


# --- directory fds ----------------------------------------------------------------------------------------------
def open_root(root: str | os.PathLike[str]) -> int:
    """Open the TRUSTED *root* directory (links in *root* itself are fine)."""
    return os.open(root, os.O_RDONLY | _O_DIRECTORY | _O_CLOEXEC)


def open_dir_at(dir_fd: int, name: str, *, create: bool = False, mode: int = 0o777) -> int:
    """Open the directory *name* inside *dir_fd* with ``O_NOFOLLOW`` (``mkdir`` it first when *create*)."""
    check_parts((name,))
    if create:
        try:
            os.mkdir(name, mode, dir_fd=dir_fd)
        except FileExistsError:
            pass
    return os.open(name, DIR_FLAGS, dir_fd=dir_fd)


def open_dir_beneath(
    root: str | os.PathLike[str], *parts: str, create: bool = False, mode: int = 0o777,
) -> int:
    """Directory fd of ``root/p1/p2/...``. Every component below *root* is opened ``O_NOFOLLOW``; with *create* a
    missing one is made by ``mkdir`` on the parent fd (default mode 0777: the umask / default ACL decide, exactly as
    ``Path.mkdir`` did). The caller closes the fd. No *parts* returns *root* itself."""
    check_parts(parts)
    fd = open_root(root)
    try:
        for part in parts:
            child = open_dir_at(fd, part, create=create, mode=mode)
            parent, fd = fd, child
            # A failed close already released the number: the parent must not be closed again below.
            os.close(parent)
        return fd
    except BaseException:
        os.close(fd)
        raise


def open_file_beneath(
    root: str | os.PathLike[str], *parts: str, flags: int = os.O_RDONLY, mode: int = 0o644,
) -> int:
    """File fd of ``root/p1/.../name`` (last part = the file). Parents are walked ``O_NOFOLLOW``; the final name is
    opened ``O_NOFOLLOW`` too. A read-only open must find a REGULAR file (``fstat`` on the fd: a FIFO or device
    raises ``OSError(EINVAL)``; ``O_NONBLOCK`` during the open keeps a planted FIFO from hanging the caller). The
    caller closes the fd and may pass it to ``os.fdopen`` / ``FileResponse``-style streamers."""
    if not parts:
        raise ValueError("a file path needs at least one component")
    check_parts(parts)
    read_only = (flags & os.O_ACCMODE) == os.O_RDONLY
    dir_fd = open_dir_beneath(root, *parts[:-1])
    try:
        fd = os.open(
            parts[-1], flags | _O_NOFOLLOW | _O_CLOEXEC | (_O_NONBLOCK if read_only else 0), mode, dir_fd=dir_fd,
        )
    except BaseException:
        os.close(dir_fd)
        raise
    try:
        # A failed close already released the number: the directory is not closed again, the file is.
        os.close(dir_fd)
    except BaseException:
        os.close(fd)
        raise
    if read_only:
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise OSError(errno.EINVAL, "not a regular file")
            if _O_NONBLOCK:
                os.set_blocking(fd, True)
        except BaseException:
            os.close(fd)
            raise
    return fd


def read_fd(fd: int, *, max_bytes: int | None = None) -> bytes:
    """Read the whole of *fd* (not closed here). *max_bytes*: more than that raises ``OSError(EFBIG)``."""
    chunks: list[bytes] = []
    total = 0
    while True:
        want = 1 << 20 if max_bytes is None else min(1 << 20, max_bytes + 1 - total)
        if want <= 0:
            raise OSError(errno.EFBIG, f"file larger than {max_bytes} bytes")
        chunk = os.read(fd, want)
        if not chunk:
            return b"".join(chunks)
        total += len(chunk)
        if max_bytes is not None and total > max_bytes:
            raise OSError(errno.EFBIG, f"file larger than {max_bytes} bytes")
        chunks.append(chunk)


def read_bytes_beneath(root: str | os.PathLike[str], *parts: str, max_bytes: int | None = None) -> bytes:
    """The bytes of ``root/p1/.../name``, read through the fd :func:`open_file_beneath` opened."""
    fd = open_file_beneath(root, *parts)
    try:
        return read_fd(fd, max_bytes=max_bytes)
    finally:
        os.close(fd)


# --- writes -----------------------------------------------------------------------------------------------------
def write_atomic_beneath(
    root: str | os.PathLike[str], *parts: str, data: bytes, mode: int = 0o666, mkdirs: bool = True,
    fchmod: bool = False,
) -> None:
    """Write *data* to ``root/p1/.../name`` atomically: a unique ``.<hex>.part`` (no part of the final name in it, so
    its length never depends on the name) is created ``O_EXCL | O_NOFOLLOW`` in the (no-follow walked, ``mkdir``-ed
    when *mkdirs*) parent, fsynced, then renamed over the final name by ``dir_fd``. A link already sitting at the
    final name is REPLACED, never written through.

    *mode* is the ``open`` creation mode and, like a by-path ``Path.write_bytes`` (0666), is cut by the umask and
    widened/narrowed by the directory's default ACL: the runner uid then gets the same rights on the file that a
    by-path write gave it (rw under the runner default ACL). *fchmod* pins the mode afterwards, ignoring umask and ACL
    mask: only for a caller that wants an exact mode."""
    if not parts:
        raise ValueError("a file path needs at least one component")
    check_parts(parts)
    name = parts[-1]
    dir_fd = open_dir_beneath(root, *parts[:-1], create=mkdirs)
    tmp = f".{secrets.token_hex(8)}.part"
    created = False
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW | _O_CLOEXEC, mode, dir_fd=dir_fd)
        created = True
        try:
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view):]
            if fchmod:
                os.fchmod(fd, mode)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        created = False
    finally:
        if created:
            try:
                os.unlink(tmp, dir_fd=dir_fd)
            except OSError:
                pass
        os.close(dir_fd)


def unlink_beneath(root: str | os.PathLike[str], *parts: str) -> None:
    """``unlink`` the file ``root/p1/.../name`` through its parent's fd (a link at the final name is removed itself)."""
    if not parts:
        raise ValueError("a file path needs at least one component")
    check_parts(parts)
    dir_fd = open_dir_beneath(root, *parts[:-1])
    try:
        os.unlink(parts[-1], dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


def rmtree_at(dir_fd: int, name: str) -> None:
    """Remove *name* (a directory tree, file or link) inside *dir_fd*. Never follows a link: a link at *name* or
    anywhere below it is unlinked itself. Each directory is opened ``O_NOFOLLOW`` and emptied through its own fd, so
    a parent swapped for a link mid-walk cannot redirect an unlink (a swap makes the open fail with ``ELOOP``, and
    the link is then removed as a link).

    Iterative, with bounded memory and fds whatever the tree looks like: no recursion, no path longer than one
    component, at most :data:`MAX_WALK_DEPTH` fds, and each directory is read ``_RMTREE_BATCH`` names at a time (it
    is re-read after the batch is gone, so unlinking never happens under a live directory iterator). A chain deeper
    than :data:`MAX_WALK_DEPTH` is not an obstacle: the subdirectory at the cap is ``rename``-d by fd up into the
    top directory, which shortens the chain by the cap, and the loop goes on until the tree is empty."""
    check_parts((name,))
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode):
        os.unlink(name, dir_fd=dir_fd)
        return
    try:
        top_fd = os.open(name, DIR_FLAGS, dir_fd=dir_fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOTDIR):
            os.unlink(name, dir_fd=dir_fd)  # swapped for a link / file since the stat: remove the link itself
            return
        raise
    try:
        _empty_dir_fd(top_fd)
    finally:
        os.close(top_fd)
    os.rmdir(name, dir_fd=dir_fd)


def _empty_dir_fd(top_fd: int) -> None:
    """Remove everything inside the directory *top_fd* (which stays); see :func:`rmtree_at`."""
    # frame: [fd, name in the parent, subdirectory names read but not yet entered]; frame 0 is *top_fd* (not owned)
    stack: list[list] = [[top_fd, "", []]]
    try:
        while stack:
            frame = stack[-1]
            fd, _name, pending = frame
            if not pending:
                seen = 0
                with os.scandir(fd) as it:  # a fresh read: whatever the last batch removed is gone
                    for entry in itertools.islice(it, _RMTREE_BATCH):
                        seen += 1
                        try:
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            is_dir = False
                        if is_dir:
                            pending.append(entry.name)
                            continue
                        try:
                            os.unlink(entry.name, dir_fd=fd)
                        except FileNotFoundError:
                            pass
                        except OSError as exc:
                            if exc.errno not in (errno.EISDIR, errno.EPERM):
                                raise
                            pending.append(entry.name)  # swapped for a directory since the read
                if not seen:  # nothing left in this directory
                    if len(stack) == 1:
                        return
                    stack.pop()
                    os.close(fd)
                    os.rmdir(frame[1], dir_fd=stack[-1][0])
                    continue
                if not pending:
                    continue  # a batch of files is gone: read the next one
            child = pending.pop()
            if len(stack) > MAX_WALK_DEPTH:
                # Too deep to hold another fd: lift the subdirectory to the top, where the next read finds it.
                lifted = f".gc-{secrets.token_hex(8)}"
                try:
                    os.rename(child, lifted, src_dir_fd=fd, dst_dir_fd=top_fd)
                except FileNotFoundError:
                    pass
                continue
            try:
                child_fd = os.open(child, DIR_FLAGS, dir_fd=fd)
            except FileNotFoundError:
                continue
            except OSError as exc:
                if exc.errno not in (errno.ELOOP, errno.ENOTDIR):
                    raise
                try:
                    os.unlink(child, dir_fd=fd)  # swapped for a link / file since the read: remove it as such
                except FileNotFoundError:
                    pass
                continue
            stack.append([child_fd, child, []])
    finally:
        for fd, _name, _pending in stack[1:]:
            os.close(fd)


def rmtree_beneath(root: str | os.PathLike[str], *parts: str) -> None:
    """Remove the tree ``root/p1/.../name`` (last part = the tree). Parents are walked ``O_NOFOLLOW``; see
    :func:`rmtree_at`. A missing parent or tree is not an error."""
    if not parts:
        raise ValueError("refusing to remove the root itself")
    check_parts(parts)
    try:
        parent = open_dir_beneath(root, *parts[:-1])
    except FileNotFoundError:
        return
    try:
        rmtree_at(parent, parts[-1])
    finally:
        os.close(parent)


# --- reads over an fd -------------------------------------------------------------------------------------------
def _walk_stat_fd(dir_fd: int, *, max_depth: int, strict: bool) -> Iterator[tuple[list[str], os.stat_result]]:
    """Yield ``(names, lstat)`` for EVERY entry below *dir_fd* (directories included), walked by fd and never
    following a link: a linked directory is not entered, its link is one entry. *names* is the SHARED list of
    component names from *dir_fd* down to the entry (copy it to keep it; it is rewritten on the next step), so the
    walk itself holds no path string and its memory is one name per level plus one open fd and one directory
    iterator per level, whatever the tree looks like. Directories are read lazily (no per-directory list).

    A directory deeper than *max_depth* levels is not entered: *strict* raises ``OSError(ENAMETOOLONG)`` for it,
    otherwise it is yielded (it is an entry) and left alone. FAIL-LOUD on everything else: any ``OSError`` (a
    directory swapped for a link raises ``ELOOP``) propagates."""
    names: list[str] = []
    stack: list[tuple[int, Iterator[os.DirEntry[str]], bool]] = [(dir_fd, os.scandir(dir_fd), False)]
    try:
        while stack:
            fd, it, owned = stack[-1]
            entry = next(it, None)
            if entry is None:
                stack.pop()
                try:
                    it.close()  # type: ignore[attr-defined]
                finally:
                    if owned:
                        os.close(fd)
                if names:
                    names.pop()
                continue
            st = entry.stat(follow_symlinks=False)
            names.append(entry.name)
            yield names, st
            if not stat.S_ISDIR(st.st_mode):
                names.pop()
                continue
            if len(stack) > max_depth:
                names.pop()
                if strict:
                    raise OSError(errno.ENAMETOOLONG, f"directory tree deeper than {max_depth} levels")
                continue
            child = os.open(entry.name, DIR_FLAGS, dir_fd=fd)
            try:
                child_it = os.scandir(child)
            except BaseException:
                os.close(child)
                raise
            stack.append((child, child_it, True))  # *names* keeps this directory's name until its iterator ends
    finally:
        for fd, it, owned in stack:  # an error or an early stop left directories opened but not finished
            try:
                it.close()  # type: ignore[attr-defined]
            finally:
                if owned:
                    os.close(fd)


def entries_fd(dir_fd: int, *, max_depth: int = MAX_WALK_DEPTH) -> list[tuple[str, os.stat_result]]:
    """``(relative path, lstat)`` of EVERY entry below *dir_fd* (directories included), walked by fd and never
    following a link: a linked directory is not entered, its link is one entry. FAIL-LOUD: any ``OSError`` (a
    directory swapped for a link raises ``ELOOP``, a tree deeper than *max_depth* levels ``ENAMETOOLONG``)
    propagates, so a destructive caller that treats it as "keep" never deletes on a failed read. The result holds one
    entry per file, so it is for trees the caller trusts to be small; a size-only question (the newest mtime) is
    :func:`latest_mtime_fd`."""
    return [("/".join(names), st) for names, st in _walk_stat_fd(dir_fd, max_depth=max_depth, strict=True)]


def latest_mtime_fd(dir_fd: int, *, max_depth: int = MAX_WALK_DEPTH) -> float:
    """Newest ``st_mtime`` of the directory itself and every entry below it (directories included), measured on fds
    without following links (a link contributes its own mtime, its target is never read). A running maximum: no
    entry list, no relative path, so memory does not grow with the tree. A directory deeper than *max_depth* levels
    is not entered: its own mtime counts, what lies below it does not (a tree that deep is not a delivery, and a
    caller that keeps whatever it cannot measure would hold such a tree forever). Raises on any error."""
    newest = os.fstat(dir_fd).st_mtime
    for _names, st in _walk_stat_fd(dir_fd, max_depth=max_depth, strict=False):
        if st.st_mtime > newest:
            newest = st.st_mtime
    return newest
