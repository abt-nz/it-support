# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The journal line format (PROTOCOL.md §I): one event is one physical line, non-printable characters are written as visible codes,
and the command lines of AI_EXEC keep the whole command with its length and sha256."""
from __future__ import annotations

import hashlib
import re
import uuid

import pytest

from conftest import OP_ALICE, OP_BOB, new_daemon, read_journal, run
from it_support import frames
from it_support import journal as journalmod
from it_support.journal import MAX_DETAIL, MAX_VALUE, Journal, escape_text, quote_value
from test_jobs import ai_session, job_of, start, until
from test_quick import enroll_quick, issue, journal_has, launch, live_session, qenv, ticket_of as quick_ticket  # noqa: F401 (qenv: a fixture)
from test_requests import SID, msg, ok, rdaemon
from test_tools import _mock_ocr, _tsv, _uia_out, _w, session as tool_session, tmp_slot
from test_viewer import attach, open_session, ticket_of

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
    assert read_journal(j, PC_NAME, PC_ID) == lines
    assert fields(lines[0])[4] == f"first{SEPARATORS[sep]}second"


def test_detail_at_the_limit_is_whole_and_longer_is_cut_with_the_count(tmp_path):
    assert MAX_DETAIL == 8192
    j = Journal(tmp_path)
    j.append(PC_NAME, PC_ID, "s", "o", "EV", "a" * 8192)
    j.append(PC_NAME, PC_ID, "s", "o", "EV", "a" * 8200)
    whole, cut = read_journal(j, PC_NAME, PC_ID)
    assert fields(whole)[4] == "a" * 8192
    assert fields(cut)[4] == "a" * 8192 + "…[+8 chars]"


@pytest.mark.parametrize("char, code", [("\x01", "\\x01"), ("\u2028", "\\u2028"), ("\U000e0001", "\\U000e0001")], ids=ascii)
def test_limit_counts_source_characters_and_never_splits_a_code(tmp_path, char, code):
    j = Journal(tmp_path)
    j.append(PC_NAME, PC_ID, "s", "o", "EV", char * 9000)
    (line,) = read_journal(j, PC_NAME, PC_ID)
    assert fields(line)[4] == code * 8192 + "…[+808 chars]"


def test_crlf_across_the_cut(tmp_path):
    j = Journal(tmp_path)
    j.append(PC_NAME, PC_ID, "s", "o", "EV", "a" * 8191 + "\r\nb")
    (line,) = read_journal(j, PC_NAME, PC_ID)
    assert fields(line)[4] == "a" * 8191 + "\\n…[+2 chars]"


def test_detail_takes_a_limit():
    assert journalmod._detail("\t" * 10, limit=4) == "\\t" * 4 + "…[+6 chars]"
    assert journalmod._detail("a\r\nb\nc\rd", limit=100) == "a\\nb\\nc\\nd"


def test_pool_tag_is_escaped_once(tmp_path):
    j = Journal(tmp_path, agent_of=lambda pc_id: "ag\u2028|\\1")
    j.append(PC_NAME, PC_ID, "s", "o", "EV", "x\ty")
    (line,) = read_journal(j, PC_NAME, PC_ID)
    assert fields(line)[4] == "pool=ag\\u2028¦\\1 x\\ty"


# ------------------------------------------------------------------ Journal.open_page on files already on disk

OLD = ("2026-01-02T00:00:00.000Z | s | op | EV | a\u2028b\x0bc\x0cd\x85e\u2029f\x1cg\rh\n"
       "2026-01-03T00:00:00.000Z | s | op | EV | tail\u20282026-01-04T00:00:00.000Z | more text\n").encode()
OLD_SHOWN = ["2026-01-02T00:00:00.000Z | s | op | EV | a\\u2028b\\x0bc\\x0cd\\x85e\\u2029f\\x1cg\\rh",
             "2026-01-03T00:00:00.000Z | s | op | EV | tail\\u20282026-01-04T00:00:00.000Z | more text"]


def test_old_file_is_shown_escaped_and_not_rewritten(tmp_path):
    j = Journal(tmp_path)
    path = put(j, OLD)
    assert read_journal(j, PC_NAME, PC_ID) == OLD_SHOWN
    assert path.read_bytes() == OLD


def test_date_filter_keeps_the_whole_line(tmp_path):
    j = Journal(tmp_path)
    put(j, OLD)
    assert read_journal(j, PC_NAME, PC_ID, date="2026-01-03") == [OLD_SHOWN[1]]
    assert read_journal(j, PC_NAME, PC_ID, date="2026-01-04") == []


@pytest.mark.parametrize("content, expected", [(b"", []), (b"one", []), (b"one\ntwo", ["one"]), (b"one\n\ntwo\n", ["one", "", "two"])])
def test_end_of_file(tmp_path, content, expected):
    j = Journal(tmp_path)
    put(j, content)
    assert read_journal(j, PC_NAME, PC_ID) == expected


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
        shown = read_journal(env.relay.journal, pc["name"], pc_id)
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


# ------------------------------------------------------------------ quote_value

@pytest.mark.parametrize("value, shown", [
    ("plain", "plain"), ("", ""), (None, "None"), (7, "7"), ("C:\\dir\\", "C:\\dir\\"), ("a\nb", "a\nb"), ("a\u2028b", "a\u2028b"),
    ("a\xa0b\tc", "a\xa0b\tc"), ("two words", '"two words"'), ("a=b", '"a=b"'), ('say"so', '"say""so"'), ("it's", '"it\'s"'),
    ('"start', '"""start"'), ('"', '""""'), ("C:\\my dir\\", '"C:\\my dir\\"'), ('a\\"b', '"a\\""b"'),
], ids=ascii)
def test_quote_value(value, shown):
    assert quote_value(value) == shown


def test_quote_value_cuts_the_source_text_and_then_quotes():
    assert MAX_VALUE == 2048
    assert quote_value("a" * 2048) == "a" * 2048
    assert quote_value("a" * 2049) == '"' + "a" * 2048 + '…[+1 chars]"'  # the mark holds a space
    assert quote_value('"' * 3000) == '"' + '""' * 2048 + '…[+952 chars]"'
    assert quote_value("abcdef", limit=4) == '"abcd…[+2 chars]"'
    assert quote_value("abcd efgh", limit=4) == '"abcd…[+5 chars]"'
    assert quote_value("abcd", limit=4) == "abcd"


@pytest.mark.parametrize("value, shown", [
    ("a\nb c", '"a\\nb c"'), ("a\u2028b c", '"a\\u2028b c"'), ("a\nb", "a\\nb"), ("a\u2028=", '"a\\u2028="'),
], ids=ascii)
def test_a_quoted_value_through_append_is_one_line_with_codes(tmp_path, value, shown):
    j = Journal(tmp_path)
    j.append(PC_NAME, PC_ID, "s", "o", "EV", f"v={quote_value(value)} next=1")
    (line,) = raw_lines(j.abs_path(PC_NAME, PC_ID))
    assert fields(line)[4] == f"v={shown} next=1"


# ------------------------------------------------------------------ values in the lines of each event

def details(env, event):
    return [fields(ln)[4] for ln in env_lines(env, event)]


async def written(env, event, count=1):
    """The details of an event's lines, once there are `count` of them."""
    await until(lambda: len(details(env, event)) >= count)
    out = details(env, event)
    assert len(out) == count, out
    return out


@pytest.mark.parametrize("error, shown", [
    ('no exit_code=0 "x"', '"no exit_code=0 ""x"""'), ("no_user", "no_user"), ("e" * 3000, '"' + "e" * 2048 + '…[+952 chars]"'),
], ids=["quoted", "bare", "cut"])
def test_exec_end_error(env, error, shown):
    async def go():
        d, _, sid = await ai_session(env)
        d.exec_result = {"ok": False, "error": error}
        r = await env.tool("support_exec", {"session_id": sid, "command": "whoami"})
        assert r["isError"]
        assert (await written(env, "AI_EXEC", 2))[1] == f"phase=end error={shown}"
        await d.close()
    run(go())


def test_background_exec_end_error(env):
    async def go():
        d, _, sid = await ai_session(env)

        async def refuse(m):
            await d._res(m, ok=False, error="no room: state=exited")
        d._job_start = refuse
        r = await env.tool("support_exec", {"session_id": sid, "command": "whoami", "background": True})
        assert r["isError"]
        end = (await written(env, "AI_EXEC", 2))[1]
        assert re.fullmatch(r'phase=end job_id=\S+ error="no room: state=exited"', end), end
        await d.close()
    run(go())


@pytest.mark.parametrize("exit_code, duration_ms, shown_exit, shown_duration", [
    (1.5, "7 truncated=True", None, None), ("0 a=b", 7.5, None, None), (True, False, None, None), (None, None, None, None), (3, 12, 3, 12),
], ids=["float_string", "string_float", "bool", "null", "integers"])
def test_exec_integers_of_another_type_are_null(env, exit_code, duration_ms, shown_exit, shown_duration):
    async def go():
        d, _, sid = await ai_session(env)
        d.exec_result = {"exit_code": exit_code, "stdout": "", "stderr": "", "truncated": False, "duration_ms": duration_ms}
        r = await env.tool("support_exec", {"session_id": sid, "command": "whoami"})
        assert not r["isError"], r["text"]
        for key, want in (("exit_code", shown_exit), ("duration_ms", shown_duration)):
            assert r["data"][key] == want and type(r["data"][key]) is type(want), key
        end = (await written(env, "AI_EXEC", 2))[1]
        assert end.startswith(f"phase=end exit_code={shown_exit} duration_ms={shown_duration} truncated=False stdout_sha256="), end
        await d.close()
    run(go())


@pytest.mark.parametrize("exit_code", [1.5, "1 a=b", True, None], ids=["float", "string", "bool", "null"])
def test_ui_failure_with_an_exit_code_of_another_type(env, exit_code):
    async def go():
        d, _, sid = await tool_session(env)
        d.exec_result = {"exit_code": exit_code, "stdout": "", "stderr": "", "truncated": False, "duration_ms": 5}
        r = await env.tool("support_ui_find", {"session_id": sid})
        assert r["isError"] and "uia_failed" in r["text"] and "exit_code=None" in r["text"], r["text"]
        assert (await written(env, "AI_UI", 2))[1] == "phase=end op=find error=uia_failed exit_code=None"
        await d.close()
    run(go())


def test_ui_end_error_of_the_exec(env):
    async def go():
        d, _, sid = await tool_session(env)
        d.exec_result = {"ok": False, "error": "no ok=True"}
        r = await env.tool("support_ui_find", {"session_id": sid})
        assert r["isError"]
        assert (await written(env, "AI_UI", 2))[1] == 'phase=end op=find error="no ok=True"'
        await d.close()
    run(go())


@pytest.mark.parametrize("error, dpi, shown", [
    ("a b=c", 'x "y"', 'error="a b=c" dpi="x ""y"""'), ("", "unaware", "error= dpi=unaware"),
], ids=["quoted", "bare"])
def test_ui_end_error_and_dpi_of_the_script(env, error, dpi, shown):
    async def go():
        d, _, sid = await tool_session(env)
        d.exec_result = _uia_out({"ok": True, "windows": [], "error": error, "dpi": dpi})
        r = await env.tool("support_ui_find", {"session_id": sid})
        assert not r["isError"], r["text"]
        assert (await written(env, "AI_UI", 2))[1] == f"phase=end op=find ok=True {shown} exit_code=0"
        await d.close()
    run(go())


@pytest.mark.parametrize("tool, args, result, end", [
    ("support_ui_find", {"window": "Setup"}, {"ok": True, "elements": [], "page": "woken"}, "phase=end op=find ok=True error= dpi= exit_code=0 page=woken"),
    ("support_ui_act", {"window": "Setup", "name": "Install", "action": "invoke"}, {"ok": False, "error": "element_not_found", "page": "not_visible"},
     "phase=end op=act error=element_not_found exit_code=0 page=not_visible"),
], ids=["ok", "error"])
def test_ui_end_line_says_the_page_word_last(env, tool, args, result, end):
    async def go():
        d, _, sid = await tool_session(env)
        d.exec_result = _uia_out(result)
        await env.tool(tool, {"session_id": sid, **args})
        assert (await written(env, "AI_UI", 2))[1] == end
        await d.close()
    run(go())


@pytest.mark.parametrize("path, shown", [("C:\\data", "C:\\data"), ("C:\\my dir=1\\", '"C:\\my dir=1\\"')], ids=["bare", "quoted"])
def test_file_list_path(env, path, shown):
    async def go():
        d, _, sid = await tool_session(env)
        r = await env.tool("support_file_list", {"session_id": sid, "path": path})
        assert not r["isError"], r["text"]
        assert details(env, "FILE_LIST") == [f"path={shown}"]
        await d.close()
    run(go())


def answer_uploads_with(d, path):
    """The PC names `path` as the file it wrote."""
    original = d._res

    async def res(req, ok=True, **extra):
        if req["t"] == "file_put" and ok:
            extra["path"] = path
        await original(req, ok, **extra)
    d._res = res


def test_file_put_by_the_agent_paths_and_source(env):
    async def go():
        d, _, sid = await tool_session(env)
        (tmp_slot(env) / "my file=1.bin").write_bytes(b"abc")
        answer_uploads_with(d, "C:\\drop\\a b result=error")
        args = {"session_id": sid, "file_path": f"storage/tmp/{OP_ALICE}/my file=1.bin", "dest_path": "C:\\drop\\my dest"}
        r = await env.tool("support_file_push", args)
        assert not r["isError"], r["text"]
        sha = hashlib.sha256(b"abc").hexdigest()
        assert details(env, "FILE_PUT") == [f'path="C:\\drop\\my dest" size=3 sha256={sha} via=agent source="my file=1.bin"',
                                            'path="C:\\drop\\a b result=error" result=ok']
        d.files["C:\\drop\\taken now"] = b"x"
        r = await env.tool("support_file_push", {**args, "dest_path": "C:\\drop\\taken now"})
        assert r["isError"]
        assert details(env, "FILE_PUT")[2:] == [f'path="C:\\drop\\taken now" size=3 sha256={sha} via=agent source="my file=1.bin"',
                                                'path="C:\\drop\\taken now" result=error error="exists: file exists"']
        await d.close()
    run(go())


def test_file_get_by_the_agent_path(env):
    async def go():
        d, _, sid = await tool_session(env)
        d.files["C:\\my dir\\a=b.txt"] = b"abc"
        r = await env.tool("support_file_pull", {"session_id": sid, "path": "C:\\my dir\\a=b.txt"})
        assert not r["isError"], r["text"]
        r = await env.tool("support_file_pull", {"session_id": sid, "path": "C:\\no such"})
        assert r["isError"]
        assert details(env, "FILE_GET") == ['path="C:\\my dir\\a=b.txt" via=agent',
                                            f'path="C:\\my dir\\a=b.txt" size=3 sha256={hashlib.sha256(b"abc").hexdigest()} result=ok',
                                            'path="C:\\no such" via=agent',
                                            'path="C:\\no such" result=error error="not_found: no such file"']
        await d.close()
    run(go())


async def upload(d, v, dest_dir):
    """One viewer upload of b"abc" to `dest_dir`, until the relay reports it done."""
    tid = str(uuid.uuid4())
    await v.send({"t": "file_put", "transfer_id": tid, "name": "a.bin", "size": 3, "sha256": hashlib.sha256(b"abc").hexdigest(),
                  "dest_dir": dest_dir})
    await d.wait_for(lambda: tid in d.uploads)
    await v.ws.send(frames.encode_chunk(tid, 0, b"abc", True))
    await v.wait(lambda: any(m.get("transfer_id") == tid for m in v.of("file_done")))


def test_file_put_by_the_viewer_paths_and_error(env):
    async def go():
        d, _, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        answer_uploads_with(d, "D:\\pc dir\\a.bin")
        await upload(d, v, "D:\\my dir=1")
        sha = hashlib.sha256(b"abc").hexdigest()
        start_line = f'path="D:\\my dir=1\\a.bin" size=3 sha256={sha} via=viewer'
        assert await written(env, "FILE_PUT", 2) == [start_line, 'path="D:\\pc dir\\a.bin" result=ok']
        d.files["D:\\my dir=1\\a.bin"] = b"old"
        await upload(d, v, "D:\\my dir=1")
        assert (await written(env, "FILE_PUT", 4))[2:] == [start_line, 'path="D:\\my dir=1\\a.bin" result=error error="exists: file exists"']
        await v.ws.close()
        await d.close()
    run(go())


def test_file_get_by_the_viewer_path_and_error(env):
    async def go():
        d, _, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        d.files["C:\\my logs\\a=b.txt"] = b"abc"
        await v.send({"t": "file_get", "path": "C:\\my logs\\a=b.txt"})
        await v.wait(lambda: v.of("file_ready"))
        assert await written(env, "FILE_GET", 2) == [
            'path="C:\\my logs\\a=b.txt" via=viewer',
            f'path="C:\\my logs\\a=b.txt" size=3 sha256={hashlib.sha256(b"abc").hexdigest()} result=ok']
        await v.send({"t": "file_get", "path": "C:\\no such"})
        await v.wait(lambda: any(m.get("ref") == "file_get" for m in v.of("error")))
        assert (await written(env, "FILE_GET", 4))[2:] == [
            'path="C:\\no such" via=viewer', 'path="C:\\no such" result=error error="not_found: no such file"']
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("purpose, shown", [("printer", "printer"), ("fix mode=no_prompt 'now'", '"fix mode=no_prompt \'now\'"')],
                         ids=["bare", "quoted"])
def test_purpose_of_open_and_join(env, purpose, shown):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        for user in (OP_ALICE, OP_BOB):
            r = await env.tool("support_session_open", {"pc": pc_id, "purpose": purpose, "kind": "ai"}, user=user)
            assert not r["isError"], r["text"]
        assert details(env, "SESSION_OPEN") == [f"mode=ask kind=ai purpose={shown}"]
        (join,) = details(env, "PARTICIPANT_JOIN")
        assert re.fullmatch(f"pid=p_[0-9a-f]+ mode=ask kind=ai purpose={re.escape(shown)}", join), join
        await d.close()
    run(go())


def test_consent_detail_of_a_refused_open(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        d.start_error = {"error": "helper_failed", "detail": 'a "b" result=granted'}
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "try"})
        assert r["isError"]
        assert details(env, "CONSENT") == ['result=helper_failed detail="a ""b"" result=granted"']
        await d.close()
    run(go())


def test_consent_detail_of_a_refused_join(env):
    async def go():
        d, pc_id, _ = await ai_session(env)
        d.join_error = {"error": "helper_failed", "detail": "x pid=p_0"}
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "try", "kind": "ai"}, user=OP_BOB)
        assert r["isError"]
        refused = details(env, "CONSENT")[-1]
        assert re.fullmatch(r'result=helper_failed pid=p_[0-9a-f]+ detail="x pid=p_0"', refused), refused
        await d.close()
    run(go())


def test_sas_failed_detail(env):
    async def go():
        d, _, sid = await ai_session(env)

        async def report():
            session = env.relay.sessions.get(sid)
            env.relay.sessions.on_daemon_error(session.tunnel, {"session_id": sid, "error": "sas_failed", "detail": 'said "no" a=1'})
        await env.on_relay_loop(report)
        assert details(env, "SAS_FAILED") == ['detail="said ""no"" a=1"']
        await d.close()
    run(go())


@pytest.mark.parametrize("by, reason, said", [
    ("closed code=0", "pc_other", ' pc_reason="closed code=0"'), ("it's", "pc_other", ' pc_reason="it\'s"'), ("client_abort", "client_abort", "")],
    ids=["space", "apostrophe", "bare"])
def test_session_end_and_job_end_reason(env, by, reason, said):
    async def go():
        d, _, sid = await ai_session(env)
        d.job_script = {"hold": True}
        jid = (await start(env, sid))["job_id"]
        await d.end_session(by)
        assert await written(env, "SESSION_END") == [f"by=daemon reason={reason}{said}"]
        assert await written(env, "JOB_END") == [f"job_id={jid} reason=session_ended session_end={reason} state=killed"]
        await d.close()
    run(go())


def test_request_open_values_and_close_reason(env):
    async def go():
        d, _ = await rdaemon(env)
        ack = await msg(d, "hello", login="EXAMPLE\\o p=1", full_name='Ann "A" B', company="Smith's")
        assert ack["ok"] is True, ack
        rid = ack["request_id"]
        assert details(env, "REQUEST_OPEN") == [
            f'request_id={rid} sid={SID} login="EXAMPLE\\o p=1" full_name="Ann ""A"" B" company="Smith\'s"']
        await ok(env, "support_request_close", {"request_id": rid, "reason": "fixed by=idle"})
        assert details(env, "REQUEST_CLOSE") == [f'request_id={rid} by=support reason="fixed by=idle"']
        await d.close()
    run(go())


def test_quick_enroll_hostname(qenv):
    async def go():
        link = await issue(qenv)
        r = await enroll_quick(qenv, quick_ticket(link["download_url"]), hostname='WIN "A" ip=1')
        assert r.status_code == 200, r.text
        (line,) = details(qenv, "QUICK_ENROLL")
        assert line == f'issuer={OP_ALICE} quick_id={link["quick_id"]} ip=127.0.0.1 hostname="WIN ""A"" ip=1"'
    run(go())


def test_quick_launch_user_and_host_and_quick_end_reason(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv, hostname="WIN CLIENT", dkw={"user": "Alice Smith"})
        await live_session(qenv, pc_id)
        assert details(qenv, "QUICK_LAUNCH") == ['elevated=False user="Alice Smith" host="WIN CLIENT"']
        await d.end_session("closed by=relay")
        await journal_has(qenv, pc_id, "QUICK_END")
        assert details(qenv, "QUICK_END") == ["reason=pc_other"]  # the PC's own words stay in pc_reason
        assert await written(qenv, "SESSION_END") == ['by=daemon reason=pc_other pc_reason="closed by=relay"']
        await d.close()
    run(go())


@pytest.mark.parametrize("tool, args, event, tail", [
    ("support_screenshot", {}, "SCREENSHOT", "overlay=grid"), ("support_find_text", {"query": "Save"}, "FIND_TEXT", "query='Save'"),
], ids=["screenshot", "find_text"])
def test_region_is_written_as_four_integers(env, monkeypatch, tool, args, event, tail):
    _mock_ocr(monkeypatch, _tsv(_w("Save", 200, 100)))

    async def go():
        d, _, sid = await tool_session(env)
        region = {"h": 120, "note": "a b=c", "w": 240, "y": 50, "x": 100}
        r = await env.tool(tool, {"session_id": sid, **args, "region": region})
        assert not r["isError"], r["text"]
        r = await env.tool(tool, {"session_id": sid, **args})
        assert not r["isError"], r["text"]
        assert details(env, event) == [f"monitor=0 region=100,50,240,120 {tail}", f"monitor=0 region=None {tail}"]
        await d.close()
    run(go())
