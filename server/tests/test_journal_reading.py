# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Reading a PC journal of any size (PROTOCOL.md §I): the file is read in blocks, one answer holds the newest lines that fit, `before` goes on
with the older ones, and the relay reads at most two journals at once, both tools together.

The reader tests write the journal file by hand and compare `Journal.open_page` with a plain split of the whole file. The sizes of the
limits are patched small, so that no test but one needs a large file."""
from __future__ import annotations

import asyncio
import contextlib
import os
import threading
from types import SimpleNamespace

import pytest

from conftest import OP_ALICE, new_daemon, read_journal, run
from it_support import journal as journalmod
from it_support import mcp_tools, storage
from it_support.journal import MAX_COMMAND_DETAIL, Journal, JournalError, escape_text, file_stem
from test_jobs import until

PC_NAME, PC_ID = "WIN-TEST", "pc_0123456789abcdef"
BLOCKS = [1, 2, 7, 11, 12, 64]
BIG = 64 << 20  # a max_bytes that no file of these tests but the largest one reaches

# blank lines, non-ASCII text, a clock that steps back (the lines of one date are not all together) and a last line without its newline
MIXED = "".join(f"{line}\n" for line in [
    "2026-01-01T00:00:00.000Z | s | op | EV | first",
    "2026-01-02T00:00:00.000Z | s | op | EV | a",
    "2026-01-02T00:00:01.000Z | s | op | EV | Привет, мир ё 😀",
    "",
    "2026-01-03T00:00:00.000Z | s | op | EV | b",
    "2026-01-02T00:00:02.000Z | s | op | EV | the clock stepped back",
    "2026-01-03T00:00:01.000Z | s | op | EV | c",
    "",
    "",
    "2026-01-04T00:00:00.000Z | s | op | EV | d",
    "2026-01-04T00:00:01.000Z | s | op | EV | e",
]).encode()
TORN = b"2026-01-04T00:00:02.000Z | s | op | EV | torn"


def put(journal, content: bytes):
    path = journal.abs_path(PC_NAME, PC_ID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def journal_with(tmp_path, content: bytes) -> Journal:
    j = Journal(tmp_path)
    put(j, content)
    return j


def page_of(journal, *, max_bytes=BIG, **kw):
    """(the page, its lines)."""
    with journal.open_page(PC_NAME, PC_ID, max_bytes=max_bytes, **kw) as page:
        return page, list(page.lines)


def numbers(page):
    return page.total, page.returned, page.omitted, page.next_before, page.limited_by


def naive(content: bytes, date=None, tail=None):
    """(lines, total, returned, omitted, next_before) of a file, by splitting it whole."""
    pos, found = 0, []
    for raw in content.split(b"\n")[:-1]:  # the piece behind the last newline is not a line
        if raw.startswith((date or "").encode()):
            found.append((pos, escape_text(raw.decode("utf-8", "replace"))))
        pos += len(raw) + 1
    got = found[-tail:] if tail else found
    omitted = len(found) - len(got)
    return [text for _, text in got], len(found), len(got), omitted, got[0][0] if omitted else None


def refused(journal, before, **kw):
    with pytest.raises(JournalError) as info:
        page_of(journal, before=before, **kw)
    assert str(info.value) == journalmod.BAD_BEFORE and str(info.value).startswith("bad_before:"), (before, str(info.value))


def test_the_limits_have_their_values():
    assert journalmod.READ_BLOCK == 1 << 20 and journalmod.MAX_LINE_BYTES == 1 << 20 and journalmod.CUT_LINE_BYTES == 64 << 10
    assert mcp_tools.JOURNAL_READ_MAX == 256 << 10 and mcp_tools.JOURNAL_EXPORT_MAX == 64 << 20 and mcp_tools.JOURNAL_WAIT_S == 10.0


# ------------------------------------------------------------------ the reader: which lines, and how many

@pytest.mark.parametrize("tail", [None, 1, 3, 1000])
@pytest.mark.parametrize("date", [None, "2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04", "2026-02-02"])
@pytest.mark.parametrize("block", BLOCKS)
def test_a_page_equals_a_plain_split_of_the_file(tmp_path, monkeypatch, block, date, tail):
    monkeypatch.setattr(journalmod, "READ_BLOCK", block)
    j = journal_with(tmp_path, MIXED + TORN)
    lines, total, returned, omitted, next_before = naive(MIXED + TORN, date, tail)
    page, got = page_of(j, date=date, tail=tail)
    assert got == lines
    assert numbers(page) == (total, returned, omitted, next_before, "tail" if omitted else None)


@pytest.mark.parametrize("content", [
    b"2026-01-01 a\n2026-01-02 b\n2026-01-02 c\n",  # the first line is the only match
    b"2026-01-01 a\n",  # the only line
    b"2026-01-01 a\n2026-01-02 b\n2026-01-01 c\n",
], ids=["only_match", "only_line", "first_and_later"])
@pytest.mark.parametrize("block", BLOCKS)
def test_the_first_line_of_the_file_matches_a_date(tmp_path, monkeypatch, block, content):
    monkeypatch.setattr(journalmod, "READ_BLOCK", block)
    j = journal_with(tmp_path, content)
    for tail in (None, 1):
        lines, total, returned, omitted, next_before = naive(content, "2026-01-01", tail)
        page, got = page_of(j, date="2026-01-01", tail=tail)
        assert got == lines and got
        assert numbers(page)[:4] == (total, returned, omitted, next_before)
        if omitted:  # and the line at the start of the file is reached by going on
            older, rest = page_of(j, date="2026-01-01", before=page.next_before)
            assert rest == ["2026-01-01 a"] and older.omitted == 0 and older.next_before is None


@pytest.mark.parametrize("block", BLOCKS)
def test_a_date_elsewhere_in_a_line_or_in_an_unfinished_line_is_no_match(tmp_path, monkeypatch, block):
    monkeypatch.setattr(journalmod, "READ_BLOCK", block)
    content = ("2026-01-02 see 2026-01-03 later\n"
               "2026-01-02 x\u20282026-01-03 behind a line separator\n"
               "2026-01-02 x\x0c2026-01-03 behind a form feed\n"
               "2026-01-03 torn").encode()
    j = journal_with(tmp_path, content)
    page, got = page_of(j, date="2026-01-03")
    assert got == [] and numbers(page) == (0, 0, 0, None, None)
    page, got = page_of(j, date="2026-01-02")
    assert len(got) == page.total == 3 and "\\u20282026-01-03" in got[1]


@pytest.mark.parametrize("content", [None, b"", b"no newline at all", b"2026-01-01 torn"], ids=["missing", "empty", "no_newline", "dated_torn"])
@pytest.mark.parametrize("date", [None, "2026-01-01"])
def test_a_journal_without_a_line(tmp_path, content, date):
    j = Journal(tmp_path)
    if content is not None:
        put(j, content)
    page, got = page_of(j, date=date)
    assert got == [] and numbers(page) == (0, 0, 0, None, None)
    for before in (1, len(content or b"") or 5):
        refused(j, before, date=date)


@pytest.mark.parametrize("block", BLOCKS)
def test_a_single_newline_is_one_blank_line(tmp_path, monkeypatch, block):
    monkeypatch.setattr(journalmod, "READ_BLOCK", block)
    j = journal_with(tmp_path, b"\n")
    page, got = page_of(j)
    assert got == [""] and numbers(page) == (1, 1, 0, None, None)
    page, got = page_of(j, date="2026-01-01")
    assert got == [] and page.total == 0


# ------------------------------------------------------------------ the two limits of a page

TEN = b"".join(b"line-%04d\n" % i for i in range(10))  # ten lines of ten bytes each, the newline counted


@pytest.mark.parametrize("max_bytes, tail, returned, limited_by", [
    (50, None, 5, "bytes"), (49, None, 4, "bytes"), (51, None, 5, "bytes"), (10, None, 1, "bytes"),
    (100, None, 10, None), (1000, 10, 10, None), (1000, 11, 10, None),
    (1000, 3, 3, "tail"), (50, 3, 3, "tail"), (30, 7, 3, "bytes"),
])
@pytest.mark.parametrize("block", [7, 1 << 20])
def test_the_limits_of_bytes_and_of_lines(tmp_path, monkeypatch, block, max_bytes, tail, returned, limited_by):
    monkeypatch.setattr(journalmod, "READ_BLOCK", block)
    j = journal_with(tmp_path, TEN)
    page, got = page_of(j, max_bytes=max_bytes, tail=tail)
    assert got == [f"line-{i:04d}" for i in range(10 - returned, 10)]  # the newest ones, never a part of a line
    omitted = 10 - returned
    assert numbers(page) == (10, returned, omitted, omitted * 10 if omitted else None, limited_by)


def test_the_bytes_of_the_file_count_not_the_characters(tmp_path):
    j = journal_with(tmp_path, "ёё\n".encode() * 4)  # five bytes a line
    page, got = page_of(j, max_bytes=14)
    assert got == ["ёё"] * 2 and page.limited_by == "bytes"


# ------------------------------------------------------------------ going on with `before`

@pytest.mark.parametrize("limit", [{"tail": 2}, {"max_bytes": 150}], ids=["tail", "bytes"])
@pytest.mark.parametrize("date", [None, "2026-01-02"])
@pytest.mark.parametrize("block", [1, 11, 64])
def test_paging_gives_every_line_once_while_the_file_grows(tmp_path, monkeypatch, block, date, limit):
    monkeypatch.setattr(journalmod, "READ_BLOCK", block)
    j = Journal(tmp_path)
    path = put(j, MIXED)
    expected = naive(MIXED, date)[0]
    got, before, appended = [], None, 0
    for _ in range(len(expected) + 1):
        page, lines = page_of(j, date=date, before=before, **limit)
        assert page.total == len(expected) + appended == naive(path.read_bytes(), date)[1]  # the whole file, whatever `before` says
        assert page.returned == len(lines) >= 1
        assert page.omitted == len(expected) - len(got) - page.returned  # only lines older than the page
        assert page.total - page.returned - page.omitted == len(got) + appended  # the rest are newer
        got = lines + got
        before = page.next_before
        if before is None:
            assert page.omitted == 0 and page.limited_by is None
            break
        assert page.limited_by == ("tail" if "tail" in limit else "bytes")
        with path.open("ab") as f:
            f.write(b"2026-01-02T09:00:00.000Z | s | op | EV | new\n")
        appended += 1
    assert got == expected


def test_before_the_end_of_the_lines_is_the_same_as_no_before(tmp_path):
    j = journal_with(tmp_path, b"aaaa\nbb\n\ncccc\ntorn")
    page, got = page_of(j, before=14)
    assert (numbers(page), got) == (numbers(page_of(j)[0]), page_of(j)[1]) == ((4, 4, 0, None, None), ["aaaa", "bb", "", "cccc"])
    page, got = page_of(j, before=14, tail=1)
    assert got == ["cccc"] and numbers(page) == (4, 1, 3, 9, "tail")
    page, got = page_of(j, before=9)
    assert got == ["aaaa", "bb", ""] and numbers(page) == (4, 3, 0, None, None)
    page, got = page_of(j, before=5)
    assert got == ["aaaa"] and numbers(page) == (4, 1, 0, None, None)


@pytest.mark.parametrize("before", [0, -1, 1, 4, 6, 13, 15, 18, 19, 1000])
@pytest.mark.parametrize("block", [1, 7, 1 << 20])
def test_before_that_is_no_position_of_the_journal_is_refused(tmp_path, monkeypatch, block, before):
    monkeypatch.setattr(journalmod, "READ_BLOCK", block)
    j = journal_with(tmp_path, b"aaaa\nbb\n\ncccc\ntorn")  # lines begin at 0, 5, 8 and 9; the lines end at 14
    refused(j, before)


def test_before_stays_valid_while_the_file_grows(tmp_path):
    j = Journal(tmp_path)
    path = put(j, TEN)
    first, _ = page_of(j, tail=3)
    with path.open("ab") as f:
        f.write(b"later\n" * 5)
    page, got = page_of(j, tail=3, before=first.next_before)
    assert got == ["line-0004", "line-0005", "line-0006"] and numbers(page) == (15, 3, 4, 40, "tail")


# ------------------------------------------------------------------ lines over the limit, and bytes that are no text

@pytest.fixture()
def small_lines(monkeypatch):
    monkeypatch.setattr(journalmod, "MAX_LINE_BYTES", 40)
    monkeypatch.setattr(journalmod, "CUT_LINE_BYTES", 16)


@pytest.mark.parametrize("block", [1, 7, 16, 17, 64, 1 << 20])
def test_a_line_over_the_limit_is_cut_and_counted_once(tmp_path, monkeypatch, small_lines, block):
    monkeypatch.setattr(journalmod, "READ_BLOCK", block)
    content = b"before\n" + b"2026-01-01 " + b"a" * 100 + b"\nafter\n"
    j = journal_with(tmp_path, content)
    cut = "2026-01-01 aaaaa…[+95 bytes]"
    page, got = page_of(j)
    assert got == ["before", cut, "after"] and numbers(page) == (3, 3, 0, None, None)
    page, got = page_of(j, date="2026-01-01")
    assert got == [cut] and page.total == 1
    page, got = page_of(j, tail=2)
    assert got == [cut, "after"] and numbers(page) == (3, 2, 1, 7, "tail")
    assert page_of(j, before=page.next_before)[1] == ["before"]


@pytest.mark.parametrize("block", [1, 7, 1 << 20])
def test_a_line_of_exactly_the_limit_is_whole(tmp_path, monkeypatch, small_lines, block):
    monkeypatch.setattr(journalmod, "READ_BLOCK", block)
    j = journal_with(tmp_path, b"b" * 39 + b"\n" + b"c" * 40 + b"\n")  # 40 and 41 bytes with their newlines
    assert page_of(j)[1] == ["b" * 39, "c" * 16 + "…[+24 bytes]"]


@pytest.mark.parametrize("line, shown", [
    ("ab" + "€" * 30, "ab" + "€" * 4 + "…[+78 bytes]"),  # three bytes each
    ("a" + "😀" * 20, "a" + "😀" * 3 + "…[+68 bytes]"),  # four
    ("a" + "é" * 30, "a" + "é" * 7 + "…[+46 bytes]"),  # two
], ids=["three_bytes", "four_bytes", "two_bytes"])
@pytest.mark.parametrize("block", [1, 3, 16, 1 << 20])
def test_the_cut_does_not_split_a_character(tmp_path, monkeypatch, small_lines, block, line, shown):
    monkeypatch.setattr(journalmod, "READ_BLOCK", block)
    j = journal_with(tmp_path, f"{line}\n".encode())
    assert page_of(j)[1] == [shown]


@pytest.mark.parametrize("max_bytes, returned", [(41, 2), (42, 3)])
def test_a_cut_line_costs_what_is_shown_of_it(tmp_path, small_lines, max_bytes, returned):
    long = b"x" * 100 + b"\n"
    j = journal_with(tmp_path, b"s" * 9 + b"\n" + long + long)  # 16 + 16 bytes of the cut lines, 10 of the short one
    page, got = page_of(j, max_bytes=max_bytes)
    assert (page.total, page.returned, len(got)) == (3, returned, returned)
    assert page.limited_by == ("bytes" if returned < 3 else None)


@pytest.mark.parametrize("block", [1, 7, 1 << 20])
def test_a_page_holds_a_line_even_when_max_bytes_is_below_it(tmp_path, monkeypatch, block):
    monkeypatch.setattr(journalmod, "READ_BLOCK", block)
    j = journal_with(tmp_path, b"x" * 9 + b"\n" + b"y" * 9 + b"\n")
    page, got = page_of(j, max_bytes=5)
    assert got == ["yyyy…[+5 bytes]"] and numbers(page) == (2, 1, 1, 10, "bytes")
    page, got = page_of(j, max_bytes=5, before=10)
    assert got == ["xxxx…[+5 bytes]"] and numbers(page) == (2, 1, 0, None, None)


def test_a_line_over_one_mib_is_shown_with_its_first_64_kib(tmp_path):
    j = journal_with(tmp_path, b"z" * (1 << 20) + b"\nnext\n")  # one byte over, with the newline
    page, got = page_of(j)
    assert got == ["z" * 65536 + f"…[+{(1 << 20) - 65536} bytes]", "next"] and page.total == 2


@pytest.mark.parametrize("block", [1, 2, 3, 5, 1 << 20])
def test_bytes_that_are_no_utf8_and_characters_over_block_borders(tmp_path, monkeypatch, block):
    monkeypatch.setattr(journalmod, "READ_BLOCK", block)
    content = b"ok \xff\xfe end\n" + "Привет 😀 ё \x1b \u2028\n".encode() + b"cut a\xe2\x82\n\x80\x80\n"
    j = journal_with(tmp_path, content)
    assert page_of(j)[1] == naive(content)[0]
    assert page_of(j)[1][:2] == ["ok \ufffd\ufffd end", "Привет 😀 ё \\x1b \\u2028"]


def test_the_longest_line_the_relay_writes_is_read_whole(tmp_path):
    j = Journal(tmp_path, agent_of=lambda pc_id: "a" * 64)
    j.append(PC_NAME, PC_ID, "s_" + "0" * 20, "\U000e0001" * 80, "AI_EXEC", "\U000e0001" * (MAX_COMMAND_DETAIL + 100),
             detail_limit=MAX_COMMAND_DETAIL)
    raw = j.abs_path(PC_NAME, PC_ID).read_bytes()
    assert 160_000 < len(raw) < mcp_tools.JOURNAL_READ_MAX < journalmod.MAX_LINE_BYTES
    (line,) = read_journal(j, PC_NAME, PC_ID, max_bytes=mcp_tools.JOURNAL_READ_MAX)
    assert line.encode() + b"\n" == raw and line.endswith(" chars]")


# ------------------------------------------------------------------ a large file, a changing file, a stopped read

def test_a_file_over_64_mib_is_read_in_blocks(tmp_path, monkeypatch):
    chunk = b"".join(b"%07d " % i + b"x" * 55 + b"\n" for i in range(16384))
    assert len(chunk) == 1 << 20
    j = Journal(tmp_path)
    path = put(j, b"")
    with path.open("wb") as f:
        for _ in range(65):
            f.write(chunk)
        f.write(b"".join(b"newest %d\n" % i for i in range(5)))
    assert path.stat().st_size > 64 << 20
    asked = []
    real = os.pread

    def pread(fd, size, offset):
        asked.append(size)
        return real(fd, size, offset)
    monkeypatch.setattr(journalmod.os, "pread", pread)
    page, got = page_of(j, tail=5)
    assert got == [f"newest {i}" for i in range(5)]
    assert (page.total, page.returned, page.omitted, page.limited_by) == (65 * 16384 + 5, 5, 65 * 16384, "tail")
    assert asked and max(asked) <= journalmod.READ_BLOCK + 10


def test_lines_appended_while_a_page_is_open_are_not_in_it(tmp_path):
    j = Journal(tmp_path)
    path = put(j, b"one\ntwo\n")
    with j.open_page(PC_NAME, PC_ID, max_bytes=BIG) as page:
        with path.open("ab") as f:
            f.write(b"three\n")
        assert list(page.lines) == ["one", "two"] and page.total == 2
    assert page_of(j)[1] == ["one", "two", "three"]


def test_a_file_that_became_shorter_is_an_error(tmp_path):
    j = Journal(tmp_path)
    path = put(j, TEN)
    with j.open_page(PC_NAME, PC_ID, max_bytes=BIG) as page:
        os.truncate(path, 0)
        with pytest.raises(JournalError, match="the file became shorter"):
            list(page.lines)


def opened_files(monkeypatch) -> list[int]:
    """The descriptors the reader opens."""
    fds = []
    real = journalmod.safe_fs.open_file_beneath

    def open_file(*args, **kwargs):
        fds.append(real(*args, **kwargs))
        return fds[-1]
    monkeypatch.setattr(journalmod.safe_fs, "open_file_beneath", open_file)
    return fds


def assert_closed(fds):
    assert len(fds) == 1
    with pytest.raises(OSError):
        os.fstat(fds[0])


class StopAfter:
    """A stop flag that is set from the check number ``checks`` + 1 on."""

    def __init__(self, checks: int) -> None:
        self.checks, self.asked = checks, 0

    def is_set(self) -> bool:
        self.asked += 1
        return self.asked > self.checks


@pytest.mark.parametrize("checks", [0, 1, 3])
def test_a_stop_flag_ends_the_read_before_the_next_block(tmp_path, monkeypatch, checks):
    monkeypatch.setattr(journalmod, "READ_BLOCK", 8)
    j = journal_with(tmp_path, TEN * 2)
    fds = opened_files(monkeypatch)
    stop = StopAfter(checks)
    with pytest.raises(JournalError, match="journal read stopped"):
        page_of(j, stop=stop)
    assert stop.asked == checks + 1
    assert_closed(fds)


@pytest.mark.parametrize("block", [8, 1 << 20])
def test_a_stop_flag_set_while_the_page_is_open_ends_it(tmp_path, monkeypatch, block):
    monkeypatch.setattr(journalmod, "READ_BLOCK", block)
    j = journal_with(tmp_path, TEN)
    fds = opened_files(monkeypatch)
    stop = threading.Event()
    with pytest.raises(JournalError, match="journal read stopped"):
        with j.open_page(PC_NAME, PC_ID, max_bytes=BIG, stop=stop) as page:
            stop.set()
            list(page.lines)
    assert_closed(fds)


@pytest.mark.parametrize("error", [FileNotFoundError, OSError, KeyError])
def test_an_error_of_the_caller_passes_the_page_unchanged_and_the_file_is_closed(tmp_path, monkeypatch, error):
    j = journal_with(tmp_path, TEN)
    fds = opened_files(monkeypatch)
    mine = error("the caller's own")
    with pytest.raises(error) as info:
        with j.open_page(PC_NAME, PC_ID, max_bytes=BIG):
            raise mine
    assert info.value is mine
    assert_closed(fds)


def test_a_date_with_a_newline_is_refused():
    assert mcp_tools._date({"date": "2026-12-25"}) == "2026-12-25"
    for bad in ("2026-12-25\n", "2026-12-25\r\n", "\n2026-12-25"):
        with pytest.raises(mcp_tools.ToolError):
            mcp_tools._date({"date": bad})


# ------------------------------------------------------------------ the two tools

LINES = [f"2026-01-0{1 + i // 10}T00:00:{i:02d}.000Z | s | op | EV | line {i:02d}" for i in range(30)]
CONTENT = "".join(f"{line}\n" for line in LINES).encode()
WIDTH = len(LINES[0]) + 1  # the bytes of each line with its newline


async def pc_with(env, content: bytes | None = CONTENT):
    """An enrolled PC whose journal file holds `content` (None: no file)."""
    _, pc_id = await new_daemon(env)
    pc = env.relay.store.pc(pc_id)
    path = env.relay.journal.abs_path(pc["name"], pc_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    if content is not None:
        path.write_bytes(content)
    return pc, pc_id


async def ok(env, tool, args):
    r = await env.tool(tool, args)
    assert not r["isError"], r["text"]
    return r["data"]


def shown(data) -> list[str]:
    """The journal lines of an answer, without the marks around the PC's text."""
    text = data["journal"]
    if not text:
        return []
    assert text.startswith("<untrusted:support ") and "</untrusted:support " in text, text[:80]
    return text.split("\n")[1:-1]


def export_dir(env):
    return env.root / "storage" / "tmp" / OP_ALICE / "support" / "export"


def exported(env) -> list[str]:
    """The names of the files in the export slot, `.part` files included."""
    return sorted(p.name for p in export_dir(env).iterdir()) if export_dir(env).is_dir() else []


READ_KEYS = {"path", "total", "returned", "omitted", "next_before", "limited_by", "journal", "file_note"}


def test_journal_read_with_nothing_left_out(env):
    async def go():
        _, pc_id = await pc_with(env)
        data = await ok(env, "support_journal_read", {"pc": pc_id})
        assert set(data) == READ_KEYS
        assert (data["total"], data["returned"], data["omitted"], data["next_before"], data["limited_by"]) == (30, 30, 0, None, None)
        assert shown(data) == LINES
        same = await ok(env, "support_journal_read", {"pc": pc_id, "before": None, "date": None, "tail": 30})
        assert same["omitted"] == 0 and same["limited_by"] is None and "note" not in same and shown(same) == LINES
    run(go())


@pytest.mark.parametrize("content", [None, b""], ids=["missing", "empty"])
def test_journal_read_of_an_empty_journal(env, content):
    async def go():
        _, pc_id = await pc_with(env, content)
        data = await ok(env, "support_journal_read", {"pc": pc_id})
        assert set(data) == READ_KEYS and data["journal"] == ""
        assert (data["total"], data["returned"], data["omitted"], data["next_before"], data["limited_by"]) == (0, 0, 0, None, None)
    run(go())


def check_note(data, limit):
    assert set(data) == READ_KEYS | {"note"}
    note = data["note"]
    assert f"before={data['next_before']}" in note and note.startswith(f"{data['omitted']} older matching lines")
    assert limit in note and "support_journal_export" in note
    assert " | " not in note and "EV" not in note and "line 2" not in note  # nothing of the PC's journal


def test_journal_read_limited_by_tail(env):
    async def go():
        _, pc_id = await pc_with(env)
        data = await ok(env, "support_journal_read", {"pc": pc_id, "tail": 3})
        assert (data["total"], data["returned"], data["omitted"], data["next_before"], data["limited_by"]) == (30, 3, 27, 27 * WIDTH, "tail")
        assert shown(data) == LINES[-3:]
        check_note(data, "tail=3")
    run(go())


def test_journal_read_limited_by_bytes(env, monkeypatch):
    monkeypatch.setattr(mcp_tools, "JOURNAL_READ_MAX", 1024)

    async def go():
        _, pc_id = await pc_with(env)
        fit = 1024 // WIDTH
        data = await ok(env, "support_journal_read", {"pc": pc_id})
        assert (data["total"], data["returned"], data["omitted"], data["next_before"], data["limited_by"]) \
            == (30, fit, 30 - fit, (30 - fit) * WIDTH, "bytes")
        assert shown(data) == LINES[-fit:]
        check_note(data, "1 KiB of lines per call")
    run(go())


@pytest.mark.parametrize("date", [None, "2026-01-02"])
def test_journal_read_goes_on_with_before(env, date):
    async def go():
        _, pc_id = await pc_with(env)
        expected = [ln for ln in LINES if ln.startswith(date or "")]
        got, before = [], None
        for _ in range(10):
            data = await ok(env, "support_journal_read", {"pc": pc_id, "tail": 7, "date": date, "before": before})
            assert data["total"] == len(expected)
            got = shown(data) + got
            before = data["next_before"]
            if before is None:
                break
        assert got == expected
        whole = await ok(env, "support_journal_read", {"pc": pc_id, "tail": 7})
        as_float = await ok(env, "support_journal_read", {"pc": pc_id, "tail": 7, "before": float(whole["next_before"])})
        assert shown(as_float) == LINES[-14:-7]
    run(go())


@pytest.mark.parametrize("tool", ["support_journal_read", "support_journal_export"])
def test_bad_before_of_the_tools(env, tool):
    async def go():
        _, pc_id = await pc_with(env)
        for bad in (0, -1, "x", True, 1.5):
            r = await env.tool(tool, {"pc": pc_id, "before": bad})
            assert r["isError"] and "invalid_arguments: before:" in r["text"], (bad, r["text"])
        for bad in (3, len(CONTENT) + 1, 10 ** 12):
            r = await env.tool(tool, {"pc": pc_id, "before": bad})
            assert r["isError"] and journalmod.BAD_BEFORE in r["text"], (bad, r["text"])
        _, other = await pc_with(env, None)
        r = await env.tool(tool, {"pc": other, "before": WIDTH})
        assert r["isError"] and journalmod.BAD_BEFORE in r["text"], r["text"]
        r = await env.tool(tool, {"pc": pc_id, "date": "2026-01-01\n"})
        assert r["isError"] and "date" in r["text"], r["text"]
        assert exported(env) == []
    run(go())


def test_a_long_line_is_cut_by_the_read_and_whole_in_the_export(env, monkeypatch):
    monkeypatch.setattr(mcp_tools, "JOURNAL_READ_MAX", 1024)

    async def go():
        _, pc_id = await pc_with(env, b"short\n" + b"y" * 2000 + b"\n")
        data = await ok(env, "support_journal_read", {"pc": pc_id})
        assert shown(data) == ["y" * 1023 + "…[+977 bytes]"] and (data["total"], data["omitted"], data["limited_by"]) == (2, 1, "bytes")
        ex = await ok(env, "support_journal_export", {"pc": pc_id})
        assert (env.root / ex["executor_path"]).read_bytes() == b"short\n" + b"y" * 2000 + b"\n"
    run(go())


def test_journal_export_holds_the_lines(env):
    async def go():
        pc, pc_id = await pc_with(env, CONTENT + b"torn")
        stem = file_stem(pc["name"], pc_id)
        data = await ok(env, "support_journal_export", {"pc": pc_id})
        assert data == {"executor_path": f"storage/tmp/{OP_ALICE}/support/export/{stem}.log", "lines": 30, "omitted": 0, "next_before": None,
                        "file_note": mcp_tools.FILE_NOTE}
        assert (env.root / data["executor_path"]).read_bytes() == CONTENT
        dated = await ok(env, "support_journal_export", {"pc": pc_id, "date": "2026-01-02"})
        assert dated["executor_path"].endswith(f"/export/{stem}_2026-01-02.log") and dated["lines"] == 10
        assert (env.root / dated["executor_path"]).read_bytes() == CONTENT[10 * WIDTH:20 * WIDTH]
        assert exported(env) == [f"{stem}.log", f"{stem}_2026-01-02.log"]
    run(go())


def test_journal_export_of_the_older_part_is_a_file_of_its_own(env, monkeypatch):
    monkeypatch.setattr(mcp_tools, "JOURNAL_EXPORT_MAX", 12 * WIDTH)

    async def go():
        pc, pc_id = await pc_with(env)
        stem = file_stem(pc["name"], pc_id)
        parts, before, names = [], None, []
        for omitted in (18, 6, 0):
            data = await ok(env, "support_journal_export", {"pc": pc_id, "before": before})
            assert set(data) == {"executor_path", "lines", "omitted", "next_before", "file_note"}
            assert data["omitted"] == omitted and data["next_before"] == (omitted * WIDTH if omitted else None)
            names.append(f"{stem}_before_{before}.log" if before else f"{stem}.log")
            assert data["executor_path"].endswith(f"/export/{names[-1]}")
            body = (env.root / data["executor_path"]).read_bytes()
            assert data["lines"] == body.count(b"\n")
            parts.insert(0, data["executor_path"])
            before = data["next_before"]
        assert b"".join((env.root / p).read_bytes() for p in parts) == CONTENT  # no part replaced an earlier one
        assert exported(env) == sorted(names)
        dated = await ok(env, "support_journal_export", {"pc": pc_id, "date": "2026-01-02", "before": 18 * WIDTH})
        assert dated["executor_path"].endswith(f"/export/{stem}_2026-01-02_before_{18 * WIDTH}.log") and dated["lines"] == 8
    run(go())


def test_journal_export_with_no_line_is_an_error(env):
    async def go():
        _, empty = await pc_with(env, None)
        r = await env.tool("support_journal_export", {"pc": empty})
        assert r["isError"] and "the journal is empty for this PC/date" in r["text"], r["text"]
        _, pc_id = await pc_with(env)
        r = await env.tool("support_journal_export", {"pc": pc_id, "date": "1999-01-01"})
        assert r["isError"] and "the journal is empty for this PC/date" in r["text"], r["text"]
        r = await env.tool("support_journal_export", {"pc": pc_id, "date": "2026-01-02", "before": 10 * WIDTH})  # its first line begins there
        assert r["isError"] and "the journal has no older lines for this PC/date" in r["text"], r["text"]
        assert exported(env) == []
    run(go())


def spy_writes(monkeypatch, then=None) -> list[int]:
    """The sizes of the pieces written into the tmp slot; ``then(number)`` runs before each write."""
    pieces = []
    real = storage.TmpWriter.write

    def write(writer, data):
        pieces.append(len(data))
        if then is not None:
            then(len(pieces))
        real(writer, data)
    monkeypatch.setattr(storage.TmpWriter, "write", write)
    return pieces


def test_journal_export_is_written_in_pieces(env, monkeypatch):
    monkeypatch.setattr(mcp_tools, "JOURNAL_PIECE", 200)
    pieces = spy_writes(monkeypatch)

    async def go():
        _, pc_id = await pc_with(env)
        data = await ok(env, "support_journal_export", {"pc": pc_id})
        assert (env.root / data["executor_path"]).read_bytes() == CONTENT and data["lines"] == 30
        assert len(pieces) > 3 and sum(pieces) == len(CONTENT) and max(pieces) < 200 + WIDTH
    run(go())


def test_an_export_that_fails_in_the_middle_leaves_no_file(env, monkeypatch):
    monkeypatch.setattr(mcp_tools, "JOURNAL_PIECE", 200)

    def full(number):
        if number == 2:
            raise storage.StorageError("cannot write the tmp slot (OSError)")
    pieces = spy_writes(monkeypatch, full)

    async def go():
        _, pc_id = await pc_with(env)
        r = await env.tool("support_journal_export", {"pc": pc_id})
        assert r["isError"] and "cannot write the tmp slot" in r["text"], r["text"]
        assert len(pieces) == 2 and exported(env) == []
    run(go())


@pytest.mark.parametrize("at_piece", [1, 2, 6], ids=["first_piece", "second_piece", "last_piece"])  # six pieces of five lines
def test_a_stopped_export_leaves_no_file(env, monkeypatch, at_piece):
    monkeypatch.setattr(mcp_tools, "JOURNAL_PIECE", 200)
    stop = threading.Event()

    def stopper(number):
        if number == at_piece:
            stop.set()
    pieces = spy_writes(monkeypatch, stopper)

    async def go():
        pc, _ = await pc_with(env)
        c = SimpleNamespace(relay=env.relay, op=SimpleNamespace(user_id=OP_ALICE), agent="")
        with pytest.raises(JournalError, match="journal read stopped"):
            await asyncio.to_thread(mcp_tools._journal_file, c, pc, None, None, stop)
        assert len(pieces) >= at_piece and exported(env) == []
    run(go())


def test_an_export_stopped_during_the_fsync_leaves_no_file(env, monkeypatch):
    stop = threading.Event()
    real = storage.TmpWriter.sync

    def sync(writer):
        real(writer)
        stop.set()
    monkeypatch.setattr(storage.TmpWriter, "sync", sync)

    async def go():
        pc, _ = await pc_with(env)
        c = SimpleNamespace(relay=env.relay, op=SimpleNamespace(user_id=OP_ALICE), agent="")
        with pytest.raises(JournalError, match="journal read stopped"):
            await asyncio.to_thread(mcp_tools._journal_file, c, pc, None, None, stop)
        assert exported(env) == []
    run(go())


# ------------------------------------------------------------------ two reads at once

def stand_in(slots, check=lambda: None):
    """What `_journal_worker` needs of a call."""
    return SimpleNamespace(relay=SimpleNamespace(journal_slots=slots), check_not_ended=check)


def test_the_slot_is_held_until_the_thread_ends_and_a_gone_caller_stops_it():
    async def go():
        slots = asyncio.Semaphore(1)
        c = stand_in(slots)
        started, release, stops = threading.Event(), threading.Event(), []

        def work(word, stop):
            stops.append(stop)
            started.set()
            release.wait(30)
            return word
        task = asyncio.ensure_future(mcp_tools._journal_worker(c, work, "done"))
        await until(started.is_set)
        assert slots.locked() and not stops[0].is_set()
        task.cancel()  # the caller goes away; the thread goes on until it sees the flag
        with pytest.raises(asyncio.CancelledError):
            await task
        assert stops[0].is_set() and slots.locked()
        release.set()
        await until(lambda: not slots.locked())
        assert await mcp_tools._journal_worker(c, work, "again") == "again"
        await until(lambda: not slots.locked())
    run(go())


def test_a_failing_read_gives_its_slot_back():
    async def go():
        slots = asyncio.Semaphore(1)

        def work(stop):
            raise JournalError("journal not readable (OSError)")
        with pytest.raises(JournalError):
            await mcp_tools._journal_worker(stand_in(slots), work)
        await until(lambda: not slots.locked())
    run(go())


def test_a_call_that_was_ended_while_it_waited_reads_nothing_and_gives_the_slot_back():
    async def go():
        slots = asyncio.Semaphore(1)
        ran = []

        def ended():
            raise mcp_tools.ToolError("principal_ended: your access was ended while this call was waiting")
        with pytest.raises(mcp_tools.ToolError, match="principal_ended"):
            await mcp_tools._journal_worker(stand_in(slots, ended), lambda stop: ran.append(1))
        assert not ran and not slots.locked()
    run(go())


def test_no_free_slot_in_time_is_busy(monkeypatch):
    monkeypatch.setattr(mcp_tools, "JOURNAL_WAIT_S", 0.05)

    async def go():
        slots = asyncio.Semaphore(1)
        await slots.acquire()
        ran = []
        with pytest.raises(mcp_tools.ToolError) as info:
            await mcp_tools._journal_worker(stand_in(slots), lambda stop: ran.append(1))
        assert str(info.value) == mcp_tools.JOURNAL_BUSY and str(info.value).startswith("busy:") and not ran
        slots.release()
        assert await mcp_tools._journal_worker(stand_in(slots), lambda stop: 3) == 3
    run(go())


async def take_slots(env, count):
    async def go():
        for _ in range(count):
            await asyncio.wait_for(env.relay.journal_slots.acquire(), 5)
    await env.on_relay_loop(go)


async def give_slots(env, count):
    async def go():
        for _ in range(count):
            env.relay.journal_slots.release()
    await env.on_relay_loop(go)


def held_reads(env, monkeypatch) -> tuple[list, threading.Event]:
    """Every read of the relay's journal hangs in its thread until the returned event is set; the list counts the reads that started."""
    started, release = [], threading.Event()
    real = env.relay.journal.open_page

    @contextlib.contextmanager
    def open_page(*args, **kwargs):
        started.append(args)
        release.wait(30)
        with real(*args, **kwargs) as page:
            yield page
    monkeypatch.setattr(env.relay.journal, "open_page", open_page)
    return started, release


def after_read(monkeypatch, env, action) -> list:
    """``action`` runs in the thread of each journal read, after its lines were read (and, for an export, written) and before the call has
    the result; the returned list grows once per read."""
    done: list = []
    real = env.relay.journal.open_page

    @contextlib.contextmanager
    def open_page(*args, **kwargs):
        with real(*args, **kwargs) as page:
            yield page
        action()
        done.append(True)
    monkeypatch.setattr(env.relay.journal, "open_page", open_page)
    return done


def tmp_files(env) -> dict[str, bytes]:
    """Every file of the tmp slots of all callers, `.part` files included, with its bytes."""
    root = env.root / "storage" / "tmp"
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def open_under_tmp(env) -> list[str]:
    """What this process (the relay is one of its threads) still has open in the tmp slots."""
    root = os.path.realpath(env.root / "storage" / "tmp")
    found = []
    for fd in os.listdir("/proc/self/fd"):
        with contextlib.suppress(OSError):  # the descriptor of the listing itself is gone already
            target = os.readlink(f"/proc/self/fd/{fd}")
            if target.startswith(root):
                found.append(target)
    return found


@pytest.mark.parametrize("when", ["during_the_thread", "after_the_thread"])
def test_a_cancelled_export_leaves_no_part_file_and_frees_the_slot(env, monkeypatch, when):
    async def go():
        pc, pc_id = await pc_with(env)
        await ok(env, "support_journal_export", {"pc": pc_id})  # an earlier export of the same name
        env.relay.journal.abs_path(pc["name"], pc_id).write_bytes(CONTENT + b"newer\n")
        before = tmp_files(env)
        started, release = threading.Event(), threading.Event()

        def hold() -> None:
            started.set()
            release.wait(30)
        after_read(monkeypatch, env, hold)
        slots = asyncio.Semaphore(1)
        # the tool as a task of this test, so that it can be cancelled
        c = SimpleNamespace(relay=SimpleNamespace(journal_slots=slots, journal=env.relay.journal, settings=env.relay.settings),
                            op=SimpleNamespace(user_id=OP_ALICE), agent="", pc=lambda *a, **kw: pc, check_not_ended=lambda: None)
        loop = asyncio.get_running_loop()
        task = asyncio.ensure_future(mcp_tools.t_support_journal_export(c, {"pc": pc_id}))

        def cancel_when_the_thread_has_ended() -> None:
            # once per turn of the loop: the slot is free as soon as the thread's result is in, a turn before the call goes on with it
            if slots.locked():
                loop.call_soon(cancel_when_the_thread_has_ended)
            else:
                task.cancel()
        try:
            await until(started.is_set)
            assert any(name.endswith(".part") for name in exported(env))  # written, not yet under its name
            if when == "during_the_thread":
                task.cancel()
            else:
                release.set()
                loop.call_soon(cancel_when_the_thread_has_ended)
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        await until(lambda: not slots.locked() and tmp_files(env) == before)
        assert open_under_tmp(env) == []
        data = await mcp_tools.t_support_journal_export(c, {"pc": pc_id})  # the slot is free again
        assert data["lines"] == 31
    run(go())


def test_an_export_whose_rename_fails_is_an_error_and_keeps_the_earlier_file(env, monkeypatch):
    async def go():
        pc, pc_id = await pc_with(env)
        await ok(env, "support_journal_export", {"pc": pc_id})
        env.relay.journal.abs_path(pc["name"], pc_id).write_bytes(CONTENT + b"newer\n")
        before = tmp_files(env)
        real = os.replace

        def replace(src, dst, **kwargs):
            if str(dst).endswith(".log"):
                raise OSError("no rename")
            real(src, dst, **kwargs)
        with monkeypatch.context() as broken:
            broken.setattr(storage.os, "replace", replace)
            r = await env.tool("support_journal_export", {"pc": pc_id})
        assert r["isError"] and "cannot write the tmp slot" in r["text"], r["text"]
        assert tmp_files(env) == before and open_under_tmp(env) == []
    run(go())


def test_two_reads_hang_while_other_tools_answer_and_a_third_read_is_busy(env, monkeypatch):
    async def go():
        _, pc_id = await pc_with(env)
        started, release = held_reads(env, monkeypatch)
        read = asyncio.ensure_future(env.tool("support_journal_read", {"pc": pc_id}))
        export = asyncio.ensure_future(env.tool("support_journal_export", {"pc": pc_id}))
        try:
            await until(lambda: len(started) == 2)
            assert not (await env.tool("support_list_pcs", {}, timeout=15))["isError"]  # the relay's loop is free
            monkeypatch.setattr(mcp_tools, "JOURNAL_WAIT_S", 0.1)
            for tool in ("support_journal_read", "support_journal_export"):
                r = await env.tool(tool, {"pc": pc_id})
                assert r["isError"] and mcp_tools.JOURNAL_BUSY in r["text"], r["text"]
            assert len(started) == 2 and not read.done() and not export.done()
        finally:
            release.set()
        for r in await asyncio.gather(read, export):
            assert not r["isError"], r["text"]
        assert len(shown(await ok(env, "support_journal_read", {"pc": pc_id}))) == 30
    run(go())


def test_both_tools_share_two_slots(env, monkeypatch):
    monkeypatch.setattr(mcp_tools, "JOURNAL_WAIT_S", 0.1)

    async def go():
        _, pc_id = await pc_with(env)
        await take_slots(env, 1)
        await ok(env, "support_journal_read", {"pc": pc_id})  # one slot is left
        await take_slots(env, 1)
        for tool in ("support_journal_read", "support_journal_export"):
            r = await env.tool(tool, {"pc": pc_id})
            assert r["isError"] and "busy:" in r["text"], r["text"]
        assert exported(env) == []
        await give_slots(env, 2)
        for tool in ("support_journal_read", "support_journal_export"):
            await ok(env, tool, {"pc": pc_id})
    run(go())


def test_each_relay_has_its_own_slots(env_factory, monkeypatch):
    first, second = env_factory(), env_factory()
    monkeypatch.setattr(mcp_tools, "JOURNAL_WAIT_S", 0.1)

    async def go():
        assert first.relay.journal_slots is not second.relay.journal_slots
        _, a = await pc_with(first)
        _, b = await pc_with(second)
        await take_slots(first, 2)
        r = await first.tool("support_journal_read", {"pc": a})
        assert r["isError"] and "busy:" in r["text"], r["text"]
        await ok(second, "support_journal_read", {"pc": b})
        await give_slots(first, 2)
    run(go())
