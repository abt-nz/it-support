# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Forced journal (PROTOCOL.md §I): storage/support/journal/<PCNAME>_<pcid8>.log, one fsynced line per event.

Line: ``<UTC ISO8601> | <session_id> | <operator> | <EVENT> | <detail>``. In session/operator/event ``|`` becomes ``¦``, newlines
become spaces and outer spaces are dropped; the detail is the LAST field (split with maxsplit=4), so it may contain `` | ``, and
its newlines are written as ``\\n``. Every character that is not printable (``str.isprintable``) is written as a visible code
(see ``escape_text``), when a line is written and when it is read.
A value in a detail that may hold free text is built with ``quote_value``.
A write failure raises JournalError: the caller fails closed (refuse the action / end the session)."""
from __future__ import annotations

import datetime as dt
import os
import sys
from pathlib import Path
from typing import Callable

from ._vendor import safe_fs

from .state import pcid8, safe_name

MAX_DETAIL = 8192  # source characters of a detail
MAX_COMMAND_DETAIL = MAX_DETAIL + 8000  # for a line that holds a whole command (up to 8000 characters)
MAX_VALUE = 2048  # source characters of one value of a detail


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
                    os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                    0o640, dir_fd=dfd,
                )
                try:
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

    def read_lines(self, pc_name: str, pc_id: str, *, date: str | None = None) -> list[str]:
        try:
            raw = safe_fs.read_bytes_beneath(self.root, *self.sub, file_stem(pc_name, pc_id) + ".log", max_bytes=64 << 20)
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise JournalError(f"journal not readable ({exc.__class__.__name__})") from None
        lines = raw.decode("utf-8", "replace").split("\n")
        if not lines[-1]:
            lines.pop()
        if date:
            lines = [ln for ln in lines if ln.startswith(date)]
        return [escape_text(ln) for ln in lines]
