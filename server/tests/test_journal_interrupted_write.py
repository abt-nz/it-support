# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""A PC journal that ends in the middle of a line (PROTOCOL.md §I), after a crash or a full disk: the next append closes the fragment with
a mark, so that the new line begins a line of its own.

The clock is patched, so that the exact bytes of the file are known. The failures are patched into `os` as journal.py sees it, so that no
other module is touched."""
from __future__ import annotations

import errno
import os

import pytest

from conftest import read_journal
from it_support import journal as journalmod
from it_support.journal import Journal, JournalError

PC_NAME, PC_ID = "WIN-TEST", "pc_0123456789abcdef"
NOW = "2026-03-05T10:00:00.000Z"
TODAY = NOW[:10]
CLOSE = "…[line interrupted]\n".encode()
NEW_TEXT = f"{NOW} | s | op | EV | new"
NEW = f"{NEW_TEXT}\n".encode()
WHOLE = b"2026-03-04T09:00:00.000Z | s | op | EV | whole\n"
TORN = b"2026-03-04T09:00:01.000Z | s | op | EV | torn"
TORN_UTF8 = "2026-03-04T09:00:01.000Z | s | op | EV | torn ё".encode()[:-1]  # the last character lost its second byte


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(journalmod, "now_iso", lambda: NOW)


class PatchedOs:
    """`os` with some functions replaced."""

    def __init__(self, **replaced) -> None:
        self.__dict__.update(replaced)

    def __getattr__(self, name: str):
        return getattr(os, name)


def put(journal, content: bytes):
    path = journal.abs_path(PC_NAME, PC_ID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def append(journal, detail: str = "new") -> None:
    journal.append(PC_NAME, PC_ID, "s", "op", "EV", detail)


def content_of(journal) -> bytes:
    return journal.abs_path(PC_NAME, PC_ID).read_bytes()


def disk_full_after(monkeypatch, journal, written: int) -> None:
    """One append that writes only ``written`` bytes and then finds the disk full."""
    calls = []

    def write(fd, data):
        calls.append(len(data))
        if len(calls) == 1:
            assert written < len(data)
            return os.write(fd, bytes(data[:written]))
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    with monkeypatch.context() as m:
        m.setattr(journalmod, "os", PatchedOs(write=write))
        with pytest.raises(JournalError) as failed:
            append(journal)
    assert str(failed.value) == "journal not writable (OSError)"


@pytest.mark.parametrize(
    "fragment",
    [TORN, TORN_UTF8, WHOLE[:-1]],
    ids=["cut line", "cut inside a character", "only the newline lost"],
)
def test_a_fragment_is_closed_before_the_new_line(tmp_path, fragment):
    j = Journal(tmp_path)
    put(j, WHOLE + fragment)
    append(j)
    assert content_of(j) == WHOLE + fragment + CLOSE + NEW
    assert read_journal(j, PC_NAME, PC_ID, date=TODAY) == [NEW_TEXT]
    shown = fragment.decode("utf-8", "replace") + "…[line interrupted]"
    assert read_journal(j, PC_NAME, PC_ID) == [WHOLE.decode()[:-1], shown, NEW_TEXT]


def test_a_file_that_is_only_a_fragment_is_closed_too(tmp_path):
    j = Journal(tmp_path)
    put(j, b"2")
    append(j)
    assert content_of(j) == b"2" + CLOSE + NEW


@pytest.mark.parametrize("before", [None, b"", WHOLE, WHOLE + b"\n"], ids=["new file", "empty file", "normal file", "blank last line"])
def test_nothing_extra_without_a_fragment(tmp_path, before):
    j = Journal(tmp_path)
    if before is not None:
        put(j, before)
    append(j)
    assert content_of(j) == (before or b"") + NEW


def test_the_mark_is_written_once(tmp_path):
    j = Journal(tmp_path)
    put(j, TORN)
    append(j)
    append(j, "next")
    assert content_of(j) == TORN + CLOSE + NEW + f"{NOW} | s | op | EV | next\n".encode()


@pytest.mark.parametrize("written", [1, 30, len(NEW) - 1])
def test_a_write_that_fails_half_way_is_closed_by_the_next_one(tmp_path, monkeypatch, capsys, written):
    j = Journal(tmp_path)
    put(j, WHOLE)
    disk_full_after(monkeypatch, j, written)
    assert "support journal write failed: " in capsys.readouterr().err
    assert content_of(j) == WHOLE + NEW[:written]  # nothing is truncated
    append(j)
    assert content_of(j) == WHOLE + NEW[:written] + CLOSE + NEW


@pytest.mark.parametrize(
    "written",
    [1, 2, 8, len(CLOSE) - 1, len(CLOSE), len(CLOSE) + 5],
    ids=["inside the first character", "inside the first character, later", "inside the text", "all but the newline",
         "the whole mark", "inside the new line"],
)
def test_a_write_of_mark_and_line_that_was_cut_is_closed_by_the_next_one(tmp_path, monkeypatch, written):
    j = Journal(tmp_path)
    put(j, TORN)
    disk_full_after(monkeypatch, j, written)  # the mark and the new line go out in one write, so a cut can fall behind the mark
    left = TORN + (CLOSE + NEW)[:written]
    assert content_of(j) == left
    append(j)
    assert content_of(j) == left + (b"" if left.endswith(b"\n") else CLOSE) + NEW
    assert read_journal(j, PC_NAME, PC_ID, date=TODAY) == [NEW_TEXT]


@pytest.mark.parametrize("before", [WHOLE, WHOLE + TORN], ids=["normal file", "fragment"])
def test_an_unreadable_last_byte_fails_the_append(tmp_path, monkeypatch, capsys, before):
    j = Journal(tmp_path)
    put(j, before)

    def unreadable(*args):
        raise OSError(errno.EIO, os.strerror(errno.EIO))

    with monkeypatch.context() as m:
        m.setattr(journalmod, "os", PatchedOs(pread=unreadable, read=unreadable))
        with pytest.raises(JournalError) as failed:
            append(j)
    assert str(failed.value) == "journal not writable (OSError)"
    assert "support journal write failed: " in capsys.readouterr().err
    assert content_of(j) == before
