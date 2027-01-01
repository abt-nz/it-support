# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The MCP client gives up on a request that stays unanswered for too long: ``wait_s`` is advertised as 0..50, a larger value up to
120 is still accepted and waits 50 s, and the texts say what to do after the client's own timeout. No test waits 50 s: the seconds handed
to the wait method of the job, of the request manager or of a place that waits for the PC user are recorded."""
from __future__ import annotations

import asyncio
import inspect
import json
import re

import pytest

from conftest import new_daemon, run
from it_support import mcp_tools
from test_jobs_spec import setup, start, tool
from test_mcp_push_spec import post, rpc
from test_multi_operator import more_members, until  # noqa: F401  (more_members: autouse fixture)
from test_requests import msg, rdaemon
from test_target_user_spec import U9, U18, tdaemon

WAIT_TOOLS = ("support_job_status", "support_requests_list", "support_request_read", "support_list_pcs", "support_session_status")
# without wait_s support_session_open blocks, so it is not among WAIT_TOOLS: its schema and text are the same
WAIT_SCHEMAS = (*WAIT_TOOLS, "support_session_open")


@pytest.fixture()
def env(env_factory):
    return env_factory(settings={"consent_timeout_s": 30.0, "open_wait_s": 60.0})  # a held request does not run out under a test


async def waiting_call(env, name):
    """A call of ``name`` that has something to wait for: (daemon, arguments without wait_s, object and method that wait, what ends the wait)."""
    if name == "support_session_status":
        d, pc_id = await new_daemon(env)
        d.start_gate = asyncio.Event()  # the PC user has not answered
        await d.connect()
        r = await tool(env, "support_session_open", {"pc": pc_id, "purpose": "call limit", "wait_s": 0})
        assert not r["isError"], r["text"]
        sid = r["data"]["session_id"]
        (place,) = env.relay.sessions.get(sid).participants.values()

        async def change():
            d.start_gate.set()
        return d, {"session_id": sid}, place, "wait_settled", change
    if name == "support_job_status":
        d, _, sid = await setup(env)
        d.job_script = {"hold": True}
        jid = (await start(env, sid))["job_id"]

        async def change():
            assert not (await tool(env, "support_job_kill", {"job_id": jid}))["isError"]
        return d, {"job_id": jid}, env.relay.jobs.get(jid), "wait_change", change
    if name == "support_list_pcs":
        d, pc_id = await tdaemon(env, [U9])  # no logon_screen: without `seen` the call would not wait at all
        seen = (await tool(env, name, {"query": pc_id}))["data"]["seen"]

        async def change():
            await d.send_win_users([U9, U18])
        return d, {"query": pc_id, "seen": seen}, env.relay.registry, "wait_change", change
    d, _ = await rdaemon(env)
    rid = (await msg(d, "first"))["request_id"]

    async def change():
        await msg(d, "second")
    if name == "support_requests_list":
        cur = (await tool(env, "support_requests_list", {}))["data"]["cursor"]
        return d, {"since": cur}, env.relay.requests, "wait_cursor", change
    return d, {"request_id": rid, "after_id": 1}, env.relay.requests, "wait_message", change


def record_waits(monkeypatch, target, method, *, really_wait=False) -> list:
    """The returned list gets the ``timeout`` of every call of the wait method; without ``really_wait`` the method returns at once."""
    original = getattr(target, method)
    signature = inspect.signature(original)
    seconds: list = []

    async def wait(*args, **kwargs):
        seconds.append(signature.bind(*args, **kwargs).arguments["timeout"])
        return await original(*args, **kwargs) if really_wait else 0

    monkeypatch.setattr(target, method, wait)
    return seconds


@pytest.mark.parametrize("asked,waited", [(1, 1), (49, 49), (50, 50), (51, 50), (60, 50), (120, 50)])
@pytest.mark.parametrize("name", WAIT_TOOLS)
def test_wait_s_is_accepted_up_to_120_and_waits_at_most_50(env, monkeypatch, name, asked, waited):
    async def go():
        d, args, target, method, _ = await waiting_call(env, name)
        seconds = record_waits(monkeypatch, target, method)
        r = await tool(env, name, {**args, "wait_s": asked})
        assert not r["isError"], r["text"]
        assert seconds == [waited]
        await d.close()
    run(go())


@pytest.mark.parametrize("name", WAIT_TOOLS)
def test_wait_s_zero_or_absent_does_not_wait_and_out_of_range_is_an_error(env, monkeypatch, name):
    async def go():
        d, args, target, method, _ = await waiting_call(env, name)
        seconds = record_waits(monkeypatch, target, method)
        for extra in ({}, {"wait_s": 0}):
            r = await tool(env, name, {**args, **extra})
            assert not r["isError"], r["text"]
        assert not any(seconds), seconds
        seconds.clear()
        for bad in (-1, 121, 1000):
            assert (await tool(env, name, {**args, "wait_s": bad}))["isError"], bad
        assert seconds == []
        await d.close()
    run(go())


@pytest.mark.parametrize("name", WAIT_TOOLS)
def test_a_capped_wait_still_ends_early_on_a_change(env, monkeypatch, name):
    async def go():
        d, args, target, method, change = await waiting_call(env, name)
        seconds = record_waits(monkeypatch, target, method, really_wait=True)
        poll = asyncio.create_task(tool(env, name, {**args, "wait_s": 120}))
        await until(lambda: seconds)
        assert not poll.done()
        await change()
        r = await asyncio.wait_for(poll, 10)  # far below the 50 s the call would wait without the change
        assert not r["isError"], r["text"]
        assert seconds == [50]
        if name == "support_job_status":
            assert r["data"]["state"] == "killed"
        elif name == "support_session_status":
            assert r["data"]["state"] == "active" and r["data"]["viewer_url"]
        elif name == "support_requests_list":
            assert r["data"]["cursor"] > args["since"]
        elif name == "support_list_pcs":
            assert r["data"]["wait"] == {"changed": ["users"], "timed_out": False}
        else:
            assert [m["id"] for m in r["data"]["messages"]] == [2]
        await d.close()
    run(go())


# ------------------------------------------------------------------ what the client is told

async def told(env) -> tuple[str, dict]:
    """(the instructions, the listed tools by name) as an MCP client gets them."""
    ins = (await post(env, rpc("initialize", {"protocolVersion": "2025-03-26"}))).json()["result"]["instructions"]
    lst = (await post(env, rpc("tools/list"))).json()["result"]["tools"]
    return ins, {t["name"]: t for t in lst}


def line_with(text: str, needle: str) -> str:
    found = [line for line in text.splitlines() if needle.lower() in line.lower()]
    assert len(found) == 1, (needle, found)
    return found[0].lower()


@pytest.mark.parametrize("consent", [False, True])
def test_every_waiting_tool_lists_wait_s_as_0_to_50(env_factory, consent):
    env = env_factory(settings={"require_consent": consent})

    async def go():
        _, tools = await told(env)
        for name in WAIT_SCHEMAS:
            wait = tools[name]["inputSchema"]["properties"]["wait_s"]
            assert (wait["minimum"], wait["maximum"]) == (0, 50), name
            assert "0..50" in wait["description"] and "0..50" in tools[name]["description"], name
            assert "0..120" not in json.dumps(tools[name]), name
    run(go())


@pytest.mark.parametrize("consent", [False, True])
def test_the_instructions_keep_the_client_timeout_apart_and_except_the_journal_busy(env_factory, consent):
    env = env_factory(settings={"require_consent": consent})

    async def go():
        ins, _ = await told(env)
        assert "wait_s=50" in ins and "wait_s=60" not in ins
        # the relay's own answers: report, except the busy of the journal tools
        relay = line_with(ins, "report, don't retry")
        for word in ("relay", "busy", "timeout", "support_journal_read", "support_journal_export", "repeat"):
            assert word in relay, word
        # the client's own timeout is another thing, with its own advice
        client = line_with(ins, "The operation timed out")
        assert client != relay
        assert "client" in client and re.search(r"\b(no|not)\b[^.]*\brelay\b", client), client
        for word in ("support_session_open", "support_list_pcs", "lists you", "again", "same pc", "kind", "no new prompt"):
            assert word in client, word
        assert re.search(r"pending`?[^.]*not answered", client), client
    run(go())
    assert mcp_tools.JOURNAL_BUSY.startswith("busy") and "repeat" in mcp_tools.JOURNAL_BUSY  # what the exception answers to


@pytest.mark.parametrize("consent", [False, True])
def test_session_open_and_exec_descriptions_say_what_to_do_about_the_client_limit(env_factory, consent):
    env = env_factory(settings={"require_consent": consent})

    async def go():
        _, tools = await told(env)
        opener = tools["support_session_open"]["description"]
        low = opener.lower()
        for word in ("client", "the operation timed out", "no answer from the relay", "60 s", "support_list_pcs",
                     "support_session_open again", "lists you in `operators`",
                     "same pc and kind", "user/request_id", "no new prompt", "not listed"):
            assert word in low, word
        assert re.search(r"`pending`[^.]*not answered", opener), opener
        exe = tools["support_exec"]
        assert re.search(r"\bover 50 s\b[^.]*background=true", exe["description"]), exe["description"]
        assert "over a minute" not in exe["description"]
        # the limits and defaults of a command are what they were
        timeout_s = exe["inputSchema"]["properties"]["timeout_s"]
        assert (timeout_s["minimum"], timeout_s["maximum"]) == (1, 7200)
        assert "1..600 (default 60)" in timeout_s["description"] and "1..7200 (default 1800)" in timeout_s["description"]
    run(go())
