# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Forced journal (PROTOCOL.md §I): storage/support/journal/<PCNAME>_<pcid8>.log, one fsynced line per event.

Line: ``<UTC ISO8601> | <session_id> | <operator> | <EVENT> | <detail>``. In session/operator/event ``|`` becomes ``¦``, newlines
become spaces and outer spaces are dropped; the detail is the LAST field (split with maxsplit=4), so it may contain `` | ``, and
its newlines are written as ``\\n``. Every character that is not printable (``str.isprintable``) is written as a visible code
(see ``escape_text``), when a line is written and when it is read.
A value in a detail that may hold free text is built with ``quote_value``.
A write failure raises JournalError: the caller fails closed (refuse the action / end the session). It can leave a fragment
without a newline at the end of the file; the next append ends that line with ``INTERRUPTED_MARK`` and leaves the fragment as it is.
A file has no size limit and is read in blocks (``Journal.open_page``)."""
from __future__ import annotations

import contextlib
import datetime as dt
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator

from ._vendor import safe_fs

from .state import pcid8, safe_name

MAX_DETAIL = 8192  # source characters of a detail
MAX_COMMAND_DETAIL = MAX_DETAIL + 8000  # for a line that holds a whole command (up to 8000 characters)
MAX_VALUE = 2048  # source characters of one value of a detail
INTERRUPTED_MARK = "…[line interrupted]"  # ends a fragment that a failed write left without its newline
READ_BLOCK = 1 << 20  # bytes read from a journal file at once
MAX_LINE_BYTES = 1 << 20  # a longer line, its newline counted (only a damaged file has one), is shown cut
CUT_LINE_BYTES = 64 << 10  # the bytes shown of such a line
BAD_BEFORE = "bad_before: not a position of this journal; pass next_before of an earlier answer unchanged, or leave before out"


class JournalError(RuntimeError):
    pass


def escape_text(text: str) -> str:
    """Every non-printable character as its Python repr code (``\\t``, ``\\xNN``, ``\\uNNNN``, ``\\UNNNNNNNN``). The backslash stays
    as it is, so a second pass changes nothing."""
    if text.isprintable():
        return text
    return "".join(ch if ch.isprintable() else repr(ch)[1:-1] for ch in text)


def _field(value: str) -> str:
    return escape_text(str(value).replace("|", "¦").replace("\r", " ").replace("\n", " ").strip(" "))


def quote_value(value: object, limit: int = MAX_VALUE) -> str:
    """One value of a ``key=value`` detail. ``str(value)`` is cut to ``limit`` source characters with the mark ``…[+N chars]``; a result
    that holds a space, ``=``, ``"`` or ``'`` is written as ``"..."`` with every inner ``"`` doubled, any other one bare. The backslash
    stays as it is; newlines and non-printable characters are written as codes later, over the whole line."""
    s = str(value)
    if len(s) > limit:
        s = f"{s[:limit]}…[+{len(s) - limit} chars]"
    if not any(ch in s for ch in " =\"'"):
        return s
    return '"' + s.replace('"', '""') + '"'


def _detail(value: str, limit: int = MAX_DETAIL) -> str:
    s = str(value)
    cut = f"…[+{len(s) - limit} chars]" if len(s) > limit else ""
    s = s[:limit].replace("\r\n", "\\n").replace("\n", "\\n").replace("\r", "\\n")
    return escape_text(s) + cut


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def file_stem(pc_name: str, pc_id: str) -> str:
    return f"{safe_name(pc_name)}_{pcid8(pc_id)}"


@dataclass(frozen=True)
class JournalPage:
    """The newest matching lines of a journal that fit one answer (``Journal.open_page``)."""

    total: int  # matching lines in the whole file, whatever ``before`` says
    returned: int  # lines of this page
    omitted: int  # older matching lines, not in this page
    next_before: int | None  # pass as ``before`` for the lines older than this page; None when omitted == 0
    limited_by: str | None  # "tail" | "bytes": what left older lines out; None when omitted == 0
    lines: Iterator[str]  # the lines, oldest first, decoded and escaped; one use, only while the page is open


class _File:
    """An open journal file, read in blocks. A reader sees the bytes below the size it had at the start."""

    def __init__(self, fd: int, stop: Any = None) -> None:
        self.fd, self.stop = fd, stop

    def read(self, lo: int, hi: int) -> bytes:
        """The bytes [lo, hi)."""
        if self.stop is not None and self.stop.is_set():
            raise JournalError("journal read stopped")
        parts = []
        while lo < hi:
            try:
                data = os.pread(self.fd, hi - lo, lo)
            except OSError as exc:
                raise JournalError(f"journal not readable ({exc.__class__.__name__})") from None
            if not data:
                raise JournalError("journal not readable (the file became shorter)")
            parts.append(data)
            lo += len(data)
        return b"".join(parts)

    def end_of_lines(self, size: int) -> int:
        """The position behind the last newline (0: there is none)."""
        while size > 0:
            lo = max(0, size - READ_BLOCK)
            at = self.read(lo, size).rfind(b"\n")
            if at >= 0:
                return lo + at + 1
            size = lo
        return 0

    def next_newline(self, lo: int, end: int) -> int:
        """The first newline at or after ``lo``; the byte before ``end`` is one."""
        while lo < end:
            hi = min(lo + READ_BLOCK, end)
            at = self.read(lo, hi).find(b"\n")
            if at >= 0:
                return lo + at
            lo = hi
        return end - 1

    def count(self, mark: bytes, lo: int, hi: int) -> tuple[int, int]:
        """How often ``mark`` stands in [lo, hi), and a position that no found mark reaches over (0: none found). Whole blocks are
        counted, never line by line. ``mark`` holds one newline, its first byte, so two marks never overlap."""
        found, top, carry = 0, 0, b""
        while lo < hi:
            block = self.read(lo, min(lo + READ_BLOCK, hi))
            lo += len(block)
            buf = carry + block
            n = buf.count(mark)
            if n:
                found, top = found + n, lo
            carry = buf[len(buf) - min(len(buf), len(mark) - 1):]  # a mark may cross the border; a whole one never fits in here
        return found, top

    def lines_back(self, mark: bytes, top: int, end: int, head: bool) -> Iterator[tuple[int, int]]:
        """(start, position of its newline) of the matching lines below ``end``, newest first. ``top``: from ``count``; the byte before
        ``end`` is a newline; ``head``: the first line of the file matches."""
        newline = self.next_newline(top, end)  # always the first newline at or above ``hi``: it ends the line that crosses the border
        hi = top
        while hi > 0:
            lo = max(0, hi - READ_BLOCK)
            buf = self.read(lo, min(hi + len(mark) - 1, end - 1))
            i = hi - lo  # the marks that begin in [lo, hi)
            while True:
                at = buf.rfind(mark, 0, i + len(mark) - 1)
                if at < 0:
                    break
                nl = buf.find(b"\n", at + 1)
                yield lo + at + 1, lo + nl if nl >= 0 else newline
                i = at
            nl = buf.find(b"\n")
            if nl >= 0:
                newline = lo + nl
            hi = lo
        if head:
            yield 0, newline

    def lines(self, lo: int, end: int, prefix: bytes, limit: int, keep: int) -> Iterator[str]:
        """The matching lines of [lo, end), both line borders, as text. A line of ``limit`` bytes or more without its newline is
        cut to ``keep``."""
        held, length = b"", 0  # of the line that crosses blocks: its first bytes, and its length so far
        room = max(limit, len(prefix))  # the bytes held of a line: enough to compare the prefix and to show it
        while lo < end:
            block = self.read(lo, min(lo + READ_BLOCK, end))
            lo += len(block)
            at = 0
            while True:
                nl = block.find(b"\n", at)
                stop = nl if nl >= 0 else len(block)
                length += stop - at
                if len(held) < room:
                    held += block[at:min(stop, at + room - len(held))]
                if nl < 0:
                    break
                if held.startswith(prefix):
                    yield _shown(held, length, keep if length >= limit else None)
                held, length, at = b"", 0, nl + 1


def _shown(held: bytes, length: int, keep: int | None) -> str:
    """One line as text. ``keep``: a cut line shows its first ``keep`` bytes, less a character that would be split, and how many are
    left out."""
    if keep is None:
        return escape_text(held.decode("utf-8", "replace"))
    cut = keep
    while cut > max(0, keep - 3) and held[cut] & 0xC0 == 0x80:
        cut -= 1
    return escape_text(held[:cut].decode("utf-8", "replace")) + f"…[+{length - cut} bytes]"


def _page(f: _File, size: int, max_bytes: int, date: str | None, tail: int | None, before: int | None) -> JournalPage:
    """``Journal.open_page`` on the open file: count the matching lines, find where the page starts."""
    end = f.end_of_lines(size)
    if before is not None and not (0 < before <= end and f.read(before - 1, before) == b"\n"):
        raise JournalError(BAD_BEFORE)
    if not end:
        return JournalPage(0, 0, 0, None, None, iter(()))
    sel = end if before is None else before  # the page is made of lines below this position
    prefix = (date or "").encode()
    mark = b"\n" + prefix  # where a matching line begins, other than the first one of the file
    head = f.read(0, min(len(prefix), end)) == prefix
    older, top = f.count(mark, 0, sel - 1)  # the newline at sel - 1 begins the first line that is NOT below sel
    older += int(head)
    newer, _ = f.count(mark, sel - 1, end - 1)
    limit = min(MAX_LINE_BYTES, max_bytes)
    keep = min(CUT_LINE_BYTES, limit - 1)
    first = last = sel  # the lines of the page stand in [first, last)
    returned, used, limited_by = 0, 0, None
    if older:
        for start, newline in f.lines_back(mark, top, sel, head):
            length = newline + 1 - start
            cost = length if length <= limit else keep
            if used + cost > max_bytes:
                limited_by = "bytes"
                break
            if not returned:
                last = newline + 1
            first, returned, used = start, returned + 1, used + cost
            if returned == older:
                break
            if returned == tail:
                limited_by = "tail"
                break
    omitted = older - returned
    return JournalPage(older + newer, returned, omitted, first if omitted else None, limited_by, f.lines(first, last, prefix, limit, keep))


class Journal:
    SUBDIR = ("support", "journal")  # below storage_dir

    def __init__(self, storage_dir: Path, journal_dir: Path | str | None = None, agent_of: Callable[[str], str | None] | None = None) -> None:
        """``journal_dir`` (setting journal_dir): the journal lives there instead of under ``storage_dir``. ``agent_of(pc_id)``: the agent id of the PC's
        pool NOW; a line of a PC in a pool is tagged ``pool=<agent_id>`` (first in the detail), a PC without a pool or an orphan has no tag."""
        self.custom = bool(journal_dir)
        self.root = Path(journal_dir) if journal_dir else Path(storage_dir)
        self.sub: tuple[str, ...] = () if journal_dir else self.SUBDIR
        self.agent_of = agent_of

    def rel_path(self, pc_name: str, pc_id: str) -> str:
        """The logical path shown to MCP clients (storage/support/journal/<file>; ``journal/<file>`` when the journal is kept outside storage)."""
        return "/".join((("journal",) if self.custom else ("storage", *self.SUBDIR)) + (file_stem(pc_name, pc_id) + ".log",))

    def abs_path(self, pc_name: str, pc_id: str) -> Path:
        return self.root.joinpath(*self.sub, file_stem(pc_name, pc_id) + ".log")

    def exists(self, pc_name: str, pc_id: str) -> bool:
        """Whether the PC has a journal file."""
        return self.abs_path(pc_name, pc_id).is_file()

    def _tagged(self, pc_id: str, detail: str) -> str:
        agent = None
        if self.agent_of is not None:
            try:
                agent = self.agent_of(pc_id)
            except Exception:  # noqa: BLE001 — a lookup failure must not cost the journal line
                agent = None
        return f"pool={_field(agent)} {detail}" if agent else detail

    def append(self, pc_name: str, pc_id: str, session_id: str, operator: str, event: str, detail: str = "", *,
               detail_limit: int = MAX_DETAIL) -> None:
        line = f"{now_iso()} | {_field(session_id) or '-'} | {_field(operator) or '-'} | {_field(event)} | {_detail(self._tagged(pc_id, str(detail)), detail_limit)}\n"
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            dfd = safe_fs.open_dir_beneath(self.root, *self.sub, create=True)
            try:
                fd = os.open(
                    file_stem(pc_name, pc_id) + ".log",
                    os.O_RDWR | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                    0o640, dir_fd=dfd,
                )
                try:
                    size = os.fstat(fd).st_size
                    if size and os.pread(fd, 1, size - 1) != b"\n":  # in one write with the new line
                        line = f"{INTERRUPTED_MARK}\n{line}"
                    data = memoryview(line.encode("utf-8", errors="backslashreplace"))
                    while data:
                        data = data[os.write(fd, data):]
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                os.close(dfd)
        except OSError as exc:
            print(f"support journal write failed: {exc!r}", file=sys.stderr, flush=True)
            raise JournalError(f"journal not writable ({exc.__class__.__name__})") from None

    def check_writable(self, pc_name: str, pc_id: str) -> None:
        """Fail-closed probe before a session starts: the directory exists and the file can be opened for append."""
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            dfd = safe_fs.open_dir_beneath(self.root, *self.sub, create=True)
            try:
                fd = os.open(file_stem(pc_name, pc_id) + ".log", os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), 0o640, dir_fd=dfd)
                os.close(fd)
            finally:
                os.close(dfd)
        except OSError as exc:
            raise JournalError(f"journal not writable ({exc.__class__.__name__})") from None

    @contextlib.contextmanager
    def open_page(self, pc_name: str, pc_id: str, *, max_bytes: int, date: str | None = None, tail: int | None = None,
                  before: int | None = None, stop: Any = None) -> Iterator[JournalPage]:
        """The newest lines of a PC's journal that fit, of a file of any size: counted and located in blocks, then read one after the
        other while the page is open. ``max_bytes``: the most line bytes of the file in the page; ``tail``: the most lines. ``date``:
        only lines that begin with it. ``before``: only lines older than that position (``next_before`` of an earlier page). Bytes
        behind the last newline are not a line yet. ``stop`` (a ``threading.Event``): once set, the read ends with JournalError."""
        try:
            fd = safe_fs.open_file_beneath(self.root, *self.sub, file_stem(pc_name, pc_id) + ".log")
        except FileNotFoundError:
            if before is not None:
                raise JournalError(BAD_BEFORE) from None
            fd = None
        except OSError as exc:
            raise JournalError(f"journal not readable ({exc.__class__.__name__})") from None
        if fd is None:
            yield JournalPage(0, 0, 0, None, None, iter(()))
            return
        try:
            yield _page(_File(fd, stop), os.fstat(fd).st_size, max_bytes, date, tail, before)
        finally:
            os.close(fd)
