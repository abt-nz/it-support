# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The journal line format (PROTOCOL.md §I): one event is one physical line, non-printable characters are written as visible codes,
and the command lines of AI_EXEC keep the whole command with its length and sha256."""
from __future__ import annotations

import hashlib
import re

import pytest

from conftest import new_daemon, run
from it_support import journal as journalmod
from it_support.journal import MAX_DETAIL, Journal, escape_text
from test_jobs import ai_session, job_of, start, until
from test_requests import msg, rdaemon

PC_NAME, PC_ID = "WIN-TEST", "pc_0123456789abcdef"

# every separator str.splitlines() knows -> how it is written inside a detail
SEPARATORS = {
    "\n": "\\n", "\r": "\\n", "\r\n": "\\n", "\x0b": "\\x0b", "\x0c": "\\x0c", "\x1c": "\\x1c", "\x1d": "\\x1d",
    "\x1e": "\\x1e", "\x85": "\\x85", "\u2028": "\\u2028", "\u2029": "\\u2029",
}


def raw_lines(path):
    """The physical lines of a journal file: split on LF only, without the empty piece after the final LF."""
    parts = path.read_bytes().decode("utf-8").split("\n")
    return parts[:-1] if parts[-1] == "" else parts


def env_lines(env, event=None):
    lines = [ln for p in sorted((env.root / "storage" / "support" / "journal").glob("*.log")) for ln in raw_lines(p)]
    return lines if event is None else [ln for ln in lines if f" | {event} | " in ln]


def fields(line):
    return line.split(" | ", 4)


def put(journal, content: bytes):
    path = journal.abs_path(PC_NAME, PC_ID)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


# ------------------------------------------------------------------ escape_text

@pytest.mark.parametrize("raw, shown", [
    ("\t", "\\t"), ("\n", "\\n"), ("\r", "\\r"), ("\x00", "\\x00"), ("\x1b", "\\x1b"), ("\x7f", "\\x7f"), ("\x85", "\\x85"), ("\xa0", "\\xa0"),
    ("\u2028", "\\u2028"), ("\u2029", "\\u2029"), ("\u202e", "\\u202e"), ("\u200d", "\\u200d"), ("\ud800", "\\ud800"), ("\U000e0001", "\\U000e0001"),
])
def test_escape_text_writes_a_visible_code(raw, shown):
    assert escape_text(f"a{raw}b") == f"a{shown}b"


@pytest.mark.parametrize("text", ["", "plain text | with pipe", "Привет, мир ё", "ok \U0001f600", "C:\\temp\\new \\n \\x41 \\"])
def test_escape_text_returns_printable_input_as_is(text):
    assert escape_text(text) is text


def test_escape_text_is_idempotent_and_leaves_the_backslash():
    once = escape_text("C:\\dir\t\u2028\U000e0001 Ж \\")
    assert once == "C:\\dir\\t\\u2028\\U000e0001 Ж \\"
    assert escape_text(once) == once


# ------------------------------------------------------------------ Journal.append

def test_fields_replace_pipe_and_newlines_and_keep_other_characters_visible(tmp_path):
    j = Journal(tmp_path)
    j.append(PC_NAME, PC_ID, "\u2028s|1", "  Op\r\nName  ", "\tEV\u202e ", "d")
    (line,) = raw_lines(j.abs_path(PC_NAME, PC_ID))
    assert fields(line)[1:] == ["\\u2028s¦1", "Op  Name", "\\tEV\\u202e", "d"]


def test_blank_fields_are_a_dash(tmp_path):
    j = Journal(tmp_path)
    j.append(PC_NAME, PC_ID, "   ", "", "EV")
    (line,) = raw_lines(j.abs_path(PC_NAME, PC_ID))
    assert fields(line)[1:] == ["-", "-", "EV", ""]


@pytest.mark.parametrize("sep", list(SEPARATORS), ids=ascii)
def test_one_append_is_one_line_and_one_entry(tmp_path, sep):
    j = Journal(tmp_path)
    j.append(PC_NAME, PC_ID, f"s{sep}1", f"op{sep}1", f"EV{sep}1", f"first{sep}second")
    j.append(PC_NAME, PC_ID, "s2", "op2", "NEXT", "x")
    path = j.abs_path(PC_NAME, PC_ID)
    lines = raw_lines(path)
    assert len(lines) == 2 and path.read_bytes().decode().splitlines() == lines
    assert j.read_lines(PC_NAME, PC_ID) == lines
    assert fields(lines[0])[4] == f"first{SEPARATORS[sep]}second"


def test_detail_at_the_limit_is_whole_and_longer_is_cut_with_the_count(tmp_path):
    assert MAX_DETAIL == 8192
    j = Journal(tmp_path)
    j.append(PC_NAME, PC_ID, "s", "o", "EV", "a" * 8192)
    j.append(PC_NAME, PC_ID, "s", "o", "EV", "a" * 8200)
    whole, cut = j.read_lines(PC_NAME, PC_ID)
    assert fields(whole)[4] == "a" * 8192
    assert fields(cut)[4] == "a" * 8192 + "…[+8 chars]"


@pytest.mark.parametrize("char, code", [("\x01", "\\x01"), ("\u2028", "\\u2028"), ("\U000e0001", "\\U000e0001")], ids=ascii)
def test_limit_counts_source_characters_and_never_splits_a_code(tmp_path, char, code):
    j = Journal(tmp_path)
    j.append(PC_NAME, PC_ID, "s", "o", "EV", char * 9000)
    (line,) = j.read_lines(PC_NAME, PC_ID)
    assert fields(line)[4] == code * 8192 + "…[+808 chars]"


def test_crlf_across_the_cut(tmp_path):
    j = Journal(tmp_path)
    j.append(PC_NAME, PC_ID, "s", "o", "EV", "a" * 8191 + "\r\nb")
    (line,) = j.read_lines(PC_NAME, PC_ID)
    assert fields(line)[4] == "a" * 8191 + "\\n…[+2 chars]"


def test_detail_takes_a_limit():
    assert journalmod._detail("\t" * 10, limit=4) == "\\t" * 4 + "…[+6 chars]"
    assert journalmod._detail("a\r\nb\nc\rd", limit=100) == "a\\nb\\nc\\nd"


def test_pool_tag_is_escaped_once(tmp_path):
    j = Journal(tmp_path, agent_of=lambda pc_id: "ag\u2028|\\1")
    j.append(PC_NAME, PC_ID, "s", "o", "EV", "x\ty")
    (line,) = j.read_lines(PC_NAME, PC_ID)
    assert fields(line)[4] == "pool=ag\\u2028¦\\1 x\\ty"


# ------------------------------------------------------------------ Journal.read_lines on files already on disk

OLD = ("2026-01-02T00:00:00.000Z | s | op | EV | a\u2028b\x0bc\x0cd\x85e\u2029f\x1cg\rh\n"
       "2026-01-03T00:00:00.000Z | s | op | EV | tail\u20282026-01-04T00:00:00.000Z | more text\n").encode()
OLD_SHOWN = ["2026-01-02T00:00:00.000Z | s | op | EV | a\\u2028b\\x0bc\\x0cd\\x85e\\u2029f\\x1cg\\rh",
             "2026-01-03T00:00:00.000Z | s | op | EV | tail\\u20282026-01-04T00:00:00.000Z | more text"]


def test_old_file_is_shown_escaped_and_not_rewritten(tmp_path):
    j = Journal(tmp_path)
    path = put(j, OLD)
    assert j.read_lines(PC_NAME, PC_ID) == OLD_SHOWN
    assert path.read_bytes() == OLD


def test_date_filter_keeps_the_whole_line(tmp_path):
    j = Journal(tmp_path)
    put(j, OLD)
    assert j.read_lines(PC_NAME, PC_ID, date="2026-01-03") == [OLD_SHOWN[1]]
    assert j.read_lines(PC_NAME, PC_ID, date="2026-01-04") == []


@pytest.mark.parametrize("content, expected", [(b"", []), (b"one\ntwo", ["one", "two"]), (b"one\n\ntwo\n", ["one", "", "two"])])
def test_end_of_file(tmp_path, content, expected):
    j = Journal(tmp_path)
    put(j, content)
    assert j.read_lines(PC_NAME, PC_ID) == expected


# ------------------------------------------------------------------ MCP tools

def test_journal_read_and_export_count_one_entry_per_line(env):
    async def go():
        _, pc_id = await new_daemon(env)
        pc = env.relay.store.pc(pc_id)
        path = env.relay.journal.abs_path(pc["name"], pc_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("ab") as f:
            f.write(OLD)
        env.relay.journal.append(pc["name"], pc_id, "s", "op", "NEW", "x\u2028y\x85z")
        stored = path.read_bytes()
        total = len(raw_lines(path))
        shown = env.relay.journal.read_lines(pc["name"], pc_id)
        assert len(shown) == total and shown[-3:-1] == OLD_SHOWN and shown[-1].endswith(" | NEW | x\\u2028y\\x85z")

        r = await env.tool("support_journal_read", {"pc": pc_id, "tail": 2})
        assert not r["isError"], r["text"]
        assert r["data"]["total"] == total and r["data"]["returned"] == 2
        body = r["data"]["journal"]
        assert "\n".join(shown[-2:]) in body and shown[-3] not in body
        assert "\u2028" not in body and "\x85" not in body

        ex = await env.tool("support_journal_export", {"pc": pc_id})
        assert not ex["isError"], ex["text"]
        assert ex["data"]["lines"] == total
        assert (env.root / ex["data"]["executor_path"]).read_bytes() == ("\n".join(shown) + "\n").encode()
        assert path.read_bytes() == stored
    run(go())


def test_request_with_a_line_separator_in_the_name_is_one_line(env):
    async def go():
        d, _ = await rdaemon(env)
        ack = await msg(d, "hello", full_name="Анна\u2028Петрова")
        assert ack["ok"] is True, ack
        (line,) = env_lines(env, "REQUEST_OPEN")
        assert "full_name=Анна\\u2028Петрова company=" in line
        assert all(re.match(r"\d{4}-\d\d-\d\dT", ln) and ln.isprintable() for ln in env_lines(env))
        await d.close()
    run(go())


# ------------------------------------------------------------------ AI_EXEC phase=start

COMMANDS = {
    "short": ("Get-Date", "Get-Date"),
    "unicode_and_crlf": ("echo 'Привет \U0001f600'\r\necho\t2", "echo 'Привет \U0001f600'\\necho\\t2"),
    "long": ("a" * 8000, "a" * 8000),
    "newlines": ("x" + "\n" * 7999, "x" + "\\n" * 7999),
    "non_printable": ("x" + "\x01" * 7999, "x" + "\\x01" * 7999),
    "astral_non_printable": ("x" + "\U000e0001" * 7999, "x" + "\\U000e0001" * 7999),
}


def check_start(line, keys, command, shown):
    detail = fields(line)[4]
    head, sep, recorded = detail.partition(" command=")
    assert sep and recorded == shown
    sha = hashlib.sha256(command.encode("utf-8")).hexdigest()
    assert re.fullmatch(f"{keys} command_length={len(command)} command_sha256={sha}", head), head


@pytest.mark.parametrize("name", list(COMMANDS))
def test_foreground_start_line_holds_the_whole_command(env, name):
    command, shown = COMMANDS[name]

    async def go():
        d, _, sid = await ai_session(env)
        r = await env.tool("support_exec", {"session_id": sid, "command": command, "timeout_s": 9})
        assert not r["isError"], r["text"]
        (line,) = [ln for ln in env_lines(env, "AI_EXEC") if "phase=start" in ln]
        check_start(line, "phase=start shell=powershell run_as=system timeout_s=9", command, shown)
        await d.close()
    run(go())


@pytest.mark.parametrize("name", list(COMMANDS))
def test_background_start_line_holds_the_whole_command(env, name):
    command, shown = COMMANDS[name]

    async def go():
        d, _, sid = await ai_session(env)
        d.job_script = {"hold": True}
        jid = (await start(env, sid, command=command, timeout_s=9))["job_id"]
        (line,) = [ln for ln in env_lines(env, "AI_EXEC") if "phase=start" in ln]
        check_start(line, f"phase=start background=true job_id={jid} shell=powershell run_as=system timeout_s=9", command, shown)
        await d.close()
    run(go())


def test_other_events_keep_the_usual_limit_in_a_session(env):
    async def go():
        d, _, sid = await ai_session(env)
        session = env.relay.sessions.get(sid)

        async def write():
            session.log("OTHER", "b" * 9000)
        await env.on_relay_loop(write)
        (line,) = env_lines(env, "OTHER")
        assert fields(line)[4] == "b" * 8192 + "…[+808 chars]"
        await d.close()
    run(go())


# ------------------------------------------------------------------ AI_EXEC phase=end of a background job

def test_output_incomplete_is_written_before_stdout_head(env):
    async def go():
        d, _, sid = await ai_session(env)
        d.job_script = {"hold": True, "stdout": "abc"}
        jid = (await start(env, sid))["job_id"]

        async def broken(m):
            await d._res(m, ok=False, error="not_found: no such job")
        d._job_output = broken
        await d._job_end(d.jobs[jid], "exited", exit_code=1)

        def ends():
            return [ln for ln in env_lines(env, "AI_EXEC") if "phase=end" in ln and jid in ln]
        await until(lambda: not job_of(env, jid).running and ends())
        (line,) = ends()
        detail = fields(line)[4]
        assert detail.index(" stderr_sha256=") < detail.index(" output_incomplete=") < detail.index(" stdout_head=")
        await d.close()
    run(go())
