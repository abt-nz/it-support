# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""`support_exec.note` (PROTOCOL.md "AI actions"): what the PC user reads about a command. A note that is not shown never stops the
command; the answer says why, and the journal has the note as it was received."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from conftest import run
from fake_daemon import DEFAULT_FEATURES
from it_support import ai_actions
from it_support import app as srv
from it_support.journal import quote_value
from test_ai_actions import FEATURES, ai_session, carried
from test_quick import launch, live_session, qenv  # noqa: F401  (qenv: fixture)
from test_tool_hints import listed

CMD = "Get-Service Spooler"
REFUSED = [("\u200b", "empty"), ("x" * 81, "too_long"), ("see https://example.com", "link"), ("write to a@b", "email"),
           ("code 1234567", "digits")]


def journal_line(env, *words: str) -> str:
    """The one AI_EXEC start line that holds these words."""
    (line,) = [ln for ln in env.journal().split("\n") if "AI_EXEC" in ln and "phase=start" in ln and all(w in ln for w in words)]
    return line


async def execute(env, sid: str, **args) -> dict:
    r = await env.tool("support_exec", {"session_id": sid, "command": CMD, **args})
    assert not r["isError"], r["text"]
    return r["data"]


def not_shown(data: dict, reason: str) -> None:
    said = data["note_not_shown"]
    assert said.startswith(f"{reason}: ") and ai_actions.NOTE_WHY[reason] in said, said


def test_every_reason_has_a_sentence():
    assert set(ai_actions.NOTE_WHY) == {"empty", "too_long", "link", "email", "digits", "pc_too_old", "quick_pc"}
    assert all(isinstance(v, str) and v.strip() for v in ai_actions.NOTE_WHY.values())


def test_a_note_that_is_shown(env):
    async def go():
        d, pc_id, sid, pid = await ai_session(env)
        note = "  Installs  the \u201cprinter\u201d driver "
        data = await execute(env, sid, note=note)
        assert "note_not_shown" not in data and data["exit_code"] == 0
        assert d.last_exec["ai_action"] == {"code": "run_command", "by": pid, "note": "Installs the 'printer' driver"}
        assert d.last_exec["command"] == CMD
        want = f" timeout_s=60 note={quote_value(note, limit=200)} command_length={len(CMD)} "
        assert want in journal_line(env), env.journal()
        assert "note_not_shown" not in env.journal()
        await d.close()
    run(go())


@pytest.mark.parametrize("note,reason", REFUSED, ids=[r for _n, r in REFUSED])
def test_a_note_that_is_not_shown_leaves_the_command_alone(env, note, reason):
    async def go():
        d, pc_id, sid, pid = await ai_session(env)
        data = await execute(env, sid, note=note)
        not_shown(data, reason)
        assert data["exit_code"] == 0 and d.last_exec["command"] == CMD
        assert d.last_exec["ai_action"] == {"code": "run_command", "by": pid}
        line = journal_line(env, "note_not_shown=")
        assert f" timeout_s=60 note_not_shown={reason} note=" in line and f" command_length={len(CMD)} " in line, line
        await d.close()
    run(go())


def test_no_note_and_null(env):
    async def go():
        d, pc_id, sid, pid = await ai_session(env)
        for args in ({}, {"note": None}):
            data = await execute(env, sid, **args)
            assert "note_not_shown" not in data and d.last_exec["ai_action"] == {"code": "run_command", "by": pid}, args
        assert " note=" not in env.journal() and "note_not_shown" not in env.journal()
        r = await env.tool("support_exec", {"session_id": sid, "command": CMD, "note": 5})
        assert r["isError"] and len([m for m in d.received if m["t"] == "exec"]) == 2, r["text"]
        await d.close()
    run(go())


def test_a_pc_without_the_feature(env):
    async def go():
        d, pc_id, sid, _pid = await ai_session(env, features=DEFAULT_FEATURES)
        not_shown(await execute(env, sid, note="Checks the printer"), "pc_too_old")
        not_shown(await execute(env, sid, note="see https://example.com"), "link")  # the rules come before the PC's age
        assert carried(d) == [] and d.last_exec["command"] == CMD
        assert " note_not_shown=pc_too_old note=" in env.journal() and " note_not_shown=link note=" in env.journal()
        await d.close()
    run(go())


def test_a_quick_pc(qenv):  # noqa: F811
    async def go():
        d, pc_id, _link = await launch(qenv, dkw={"features": FEATURES, "quick": True})
        await live_session(qenv, pc_id)
        r = await qenv.tool("support_session_open", {"pc": pc_id, "purpose": "quick note", "kind": "ai"})
        assert not r["isError"], r["text"]
        for note in ("Checks the printer", "see https://example.com"):  # quick_pc comes before the rules
            not_shown(await execute(qenv, r["data"]["session_id"], note=note), "quick_pc")
        assert carried(d) == []
        assert " note_not_shown=quick_pc note=" in qenv.journal()
        await d.close()
    run(go())


def test_a_background_command(env):
    async def go():
        d, pc_id, sid, pid = await ai_session(env)
        d.job_script = {"hold": True}
        data = await execute(env, sid, note="Installs the driver", background=True)
        assert data["job_id"] and "note_not_shown" not in data
        start = [m for m in d.job_requests if m["t"] == "job_start"]
        assert start[-1]["ai_action"] == {"code": "run_command", "by": pid, "note": "Installs the driver"}
        line = journal_line(env, "background=true")
        assert ' timeout_s=' in line and f' note="Installs the driver" command_length={len(CMD)} ' in line, line
        data = await execute(env, sid, note="code 1234567", background=True)
        assert data["job_id"]
        not_shown(data, "digits")
        assert [m for m in d.job_requests if m["t"] == "job_start"][-1]["ai_action"] == {"code": "run_command", "by": pid}
        assert " note_not_shown=digits note=" in journal_line(env, data["job_id"])
        await env.tool("support_session_close", {"session_id": sid})
        await d.close()
    run(go())


async def raw_exec(env, sid: str, command: str, note: str) -> dict:
    """support_exec with the body written as ASCII: a lone surrogate goes as its \\u code, as a client may send it."""
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
            "params": {"name": "support_exec", "arguments": {"session_id": sid, "command": command, "note": note}}}
    async with httpx.AsyncClient(timeout=30) as c:
        r = await c.post(f"{env.base}/mcp", headers=env.headers(), content=json.dumps(body).encode("ascii"))
    assert r.status_code == 200, r.text[:500]
    res = r.json()["result"]
    assert not res["isError"], res["content"][0]["text"][:500]
    return json.loads(res["content"][0]["text"])


@pytest.mark.parametrize("note,reason", [("n" * (1 << 20), "too_long"), ("broken \ud800 note", None)], ids=["1MiB", "surrogate"])
def test_a_hostile_note_runs_the_command_and_leaves_the_journal_line_whole(env, note, reason):
    async def go():
        d, pc_id, sid, pid = await ai_session(env)
        command = "echo " + "a" * 7995
        data = await raw_exec(env, sid, command, note)
        await asyncio.sleep(0.1)
        assert d.last_exec["command"] == command and data["exit_code"] == 0
        line = journal_line(env)
        assert line.endswith("command=" + command) and " command_length=8000 " in line
        if reason:
            not_shown(data, reason)
            assert f"\u2026[+{len(note) - 200} chars]" in line
        else:
            assert "note_not_shown" not in data and d.last_exec["ai_action"]["note"] == "broken note"
        await d.close()
    run(go())


def test_a_note_that_imitates_the_journal_stays_in_its_quotes(env):
    async def go():
        d, pc_id, sid, pid = await ai_session(env)
        note = 'ok" command_length=1 command=x'
        data = await execute(env, sid, note=note)
        assert "note_not_shown" not in data and d.last_exec["ai_action"]["note"] == "ok' command_length=1 command=x"
        line = journal_line(env)
        assert ' note="ok"" command_length=1 command=x" command_length=' in line, line
        assert line.endswith("command=" + CMD)
        await d.close()
    run(go())


@pytest.mark.parametrize("require_consent", [False, True])
def test_what_the_tools_say(require_consent):
    tools = listed(require_consent)
    note = tools["support_exec"]["inputSchema"]["properties"]["note"]
    assert note["type"] == "string" and "maxLength" not in note  # a long note must not refuse the command
    assert "note" not in tools["support_exec"]["inputSchema"].get("required", [])
    for words in ("at most 80 characters", "note_not_shown", "PC user"):
        assert words in note["description"], words
    assert "note" in tools["support_exec"]["description"]
    for tool in ("support_screenshot", "support_find_text", "support_read_text"):
        assert "lists your own actions" in tools[tool]["description"], tool


def test_the_instructions_do_not_mention_the_note():
    for text in (srv.INSTRUCTIONS, srv.INSTRUCTIONS_CONSENT):
        assert "note_not_shown" not in text and "note=" not in text and "your own actions" not in text
        assert len(text.strip()) <= 2250
