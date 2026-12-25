# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Text that cannot be encoded to UTF-8 on the relay (PROTOCOL.md "Support requests"): a refused support message leaves no trace, other frames are
delivered with U+FFFD, the rate limit counts a message before its first journal line, a store failure is journaled, and failure tracebacks are
bounded per PC. Real uvicorn through `env`, the fake daemon playing the service side of the tray chat."""
from __future__ import annotations

import asyncio
import gc
import json
import logging
import re
import sqlite3
import time

import httpx
import pytest

from conftest import OP_ALICE, PROJECT_NUM, new_daemon, run
from fake_daemon import FakeDaemon
from it_support import app as srv
from it_support import requests as requests_mod
from it_support import tunnel as tunnel_mod
from it_support import wsguard
from it_support.journal import JournalError
from test_capacity_notices import audits
from test_jobs import journal_lines, until
from test_requests import FEATS, LOGIN, NAME, SID, SID2, msg, ok, rdaemon
from test_quick import add_notify_route
from test_support_bot_topics import BOT_TOKEN, HOOK_URL, bot_ready, breply, rbody
from test_tools import session
from test_viewer import attach, open_session, ticket_of

BS = "\\"
LONE = "a\ud800b"
SID3 = "S-1-5-21-1111111111-2222222222-3333333333-1003"


def frame(cmid="c1", text="hello", sid=SID, login=LOGIN, full_name=NAME, company="Acme"):
    return {"t": "request_msg", "cmid": cmid, "user": {"sid": sid, "login": login}, "full_name": full_name, "company": company, "text": text,
            "at": "2026-01-01T00:00:00Z"}


async def ack_of(d, f, cmid):
    """Send a frame as it is (json.dumps escapes a lone code point) and return the ack that carries ``cmid``."""
    d.acks.pop(cmid, None)
    await d.send(f)
    await d.wait_for(lambda: cmid in d.acks)
    return d.acks[cmid]


def rows(env):
    return env.relay.requests.store.select(state="all")


def raiser(exc):
    def boom(*a, **k):
        raise exc
    return boom


# ------------------------------------------------------------------ a refused message

REFUSED = [
    ("text", "a\ud800b", "text_invalid"), ("text", "\udfff", "text_invalid"), ("text", "tail \udc00", "text_invalid"),
    ("text", "\ude00\ud83d", "text_invalid"),  # the two halves in the wrong order are two lone code points
    ("login", "EXAMPLE\\o\ud800", "bad_request"), ("full_name", "Ann \udc00", "bad_request"), ("company", "Ac\udbffme", "bad_request"),
]


@pytest.mark.parametrize("field,value,error", REFUSED)
def test_refused_message_leaves_no_trace_and_is_not_counted(env_factory, caplog, capsys, field, value, error):
    env = env_factory(settings={"request_rate_per_min": 1})

    async def go():
        d, pc_id = await rdaemon(env)
        journal = env.journal()
        caplog.set_level(logging.INFO)
        caplog.clear()
        capsys.readouterr()
        for _ in range(3):
            ack = await ack_of(d, frame(**{field: value}), "c1")
            assert ack == {"t": "request_ack", "cmid": "c1", "ok": False, "error": error}
        assert [r.getMessage() for r in caplog.records if r.levelno >= logging.INFO] == []
        out = capsys.readouterr()
        assert out.out == "" and out.err == ""
        assert env.journal() == journal and journal_lines(env, "REQUEST_OPEN") == [] and journal_lines(env, "REQUEST_MSG") == []
        assert rows(env) == []
        # the budget of one a minute is untouched, and the cmid was not remembered
        ack = await ack_of(d, frame(), "c1")
        assert ack["ok"] is True and ack["msg_id"] == 1 and ack["opened"] is True
        await d.close()
    run(go())


def test_cmid_with_such_a_code_point_is_refused_and_not_echoed(env):
    async def go():
        d, _ = await rdaemon(env)
        for cmid in ("\ud800", "c\udfff1"):
            ack = await ack_of(d, frame(cmid=cmid), None)
            assert ack == {"t": "request_ack", "cmid": None, "ok": False, "error": "bad_request"}
        assert env.journal() == "" and rows(env) == []
        await d.close()
    run(go())


def test_outer_handler_does_not_echo_such_a_cmid(env):
    async def go():
        d, _ = await rdaemon(env)
        env.relay.store.pc = raiser(sqlite3.OperationalError("disk I/O error"))  # fails before any check of the frame
        try:
            ack = await ack_of(d, frame(cmid="c\ud800"), None)
            assert ack == {"t": "request_ack", "cmid": None, "ok": False, "error": "store_failed"}
            ack = await ack_of(d, frame(cmid="c-\U0001F600"), "c-\U0001F600")  # a valid pair is echoed
            assert ack["error"] == "store_failed"
        finally:
            del env.relay.store.pc
        await d.close()
    run(go())


def test_sid_with_such_a_code_point_is_bad_request(env):
    async def go():
        d, _ = await rdaemon(env)
        ack = await ack_of(d, frame(sid=SID + "\ud800"), "c1")
        assert ack["error"] == "bad_request" and env.journal() == "" and rows(env) == []
        await d.close()
    run(go())


def test_valid_surrogate_pairs_are_accepted_everywhere(env):
    async def go():
        d, _ = await rdaemon(env)
        smile = "\U0001F600"
        f = frame(cmid="c" + smile, text="hi " + smile, login="EXAMPLE\\" + smile, full_name="Ann " + smile, company="Acme " + smile)
        raw = json.dumps(f)
        assert BS + "ud83d" + BS + "ude00" in raw
        ack = await ack_of(d, f, "c" + smile)
        assert ack["ok"] is True, ack
        row = env.relay.requests.store.get(ack["request_id"])
        assert row["windows_login"] == "EXAMPLE\\" + smile and row["full_name"] == "Ann " + smile
        assert env.relay.requests.store.messages(ack["request_id"])[0]["text"] == "hi " + smile
        assert journal_lines(env, "REQUEST_MSG")[0].split(" | ", 4)[4] == f"request_id={ack['request_id']} msg_id=1 dir=from_user length=4"
        assert f'full_name="Ann {smile}" company="Acme {smile}"' in journal_lines(env, "REQUEST_OPEN")[0]
        await d.close()
    run(go())


def test_a_literal_backslash_u_d_in_a_message_stays_as_it_is(env):
    async def go():
        d, _ = await rdaemon(env)
        text = "see C:\\udata, C:\\uD8 folder and \\ud800"
        ack = await msg(d, text)
        assert ack["ok"] is True
        assert env.relay.requests.store.messages(ack["request_id"])[0]["text"] == text
        await d.close()
    run(go())


# ------------------------------------------------------------------ agent reply and bot reply

def test_agent_reply_with_such_a_code_point_is_text_invalid(env):
    async def go():
        d, _ = await rdaemon(env)
        a = await msg(d)
        journal = env.journal()
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "support_request_reply", "arguments": {"request_id": a["request_id"], "text": LONE}}})
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{env.base}/mcp", headers=env.headers(OP_ALICE), content=body.encode("ascii"))
        assert r.status_code == 200
        res = r.json()["result"]
        assert res["isError"] and "text_invalid" in res["content"][0]["text"]
        assert env.journal() == journal and len(env.relay.requests.store.messages(a["request_id"])) == 1 and d.replies == []
        await d.close()
    run(go())


def test_bot_reply_with_such_a_code_point_is_text_invalid(env_factory):
    env = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env.notes = add_notify_route(env)

    async def go():
        d, _, a, cv = await bot_ready(env, "hello")
        journal = env.journal()
        r = await breply(env, raw=json.dumps(rbody(cv, LONE)).encode("ascii"))
        assert r.status_code == 400 and r.json()["error"] == "text_invalid", r.text
        assert env.journal() == journal and len(env.relay.requests.store.messages(a["request_id"])) == 1 and d.replies == []
        await d.close()
    run(go())


def test_bot_operator_name_with_such_a_code_point_is_invalid_request(env_factory):
    env = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env.notes = add_notify_route(env)

    async def go():
        d, _, a, cv = await bot_ready(env, "hello")
        journal = env.journal()
        r = await breply(env, raw=json.dumps(rbody(cv, "hi", name="Ann \ud800")).encode("ascii"))
        assert r.status_code == 400 and r.json()["error"] == "invalid_request", r.text
        assert env.journal() == journal and len(env.relay.requests.store.messages(a["request_id"])) == 1 and d.replies == []
        await d.close()
    run(go())


def test_tool_argument_with_such_a_code_point_is_refused_and_the_pc_stays_online(env):
    async def go():
        d, pc_id, sid = await session(env)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                           "params": {"name": "support_exec", "arguments": {"session_id": sid, "command": "echo \ud83d"}}})
        async with httpx.AsyncClient(timeout=15) as c:
            r = await c.post(f"{env.base}/mcp", headers=env.headers(OP_ALICE), content=body.encode("ascii"))
        assert r.json()["result"]["isError"]
        assert journal_lines(env, "AI_EXEC") == [] and env.relay.registry.get(pc_id) is not None
        await d.close()
    run(go())


def test_a_message_that_cannot_be_encoded_does_not_close_the_tunnel(env, monkeypatch):
    async def go():
        d, pc_id = await rdaemon(env)
        t = env.relay.registry.get(pc_id)
        aborts: list[float] = []
        monkeypatch.setattr(wsguard.of(t.ws), "abort_in", aborts.append)
        with pytest.raises(UnicodeError):
            await env.on_relay_loop(lambda: t.send_json({"t": "probe", "v": "\ud800"}))
        assert t.closed is False and aborts == []
        await d.close()
    run(go())


def test_viewer_message_with_such_a_code_point_is_delivered_with_u_fffd(env):
    async def go():
        d, _, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        texts = [LONE, "hi \U0001F600", "C:\\udata"]
        await v.send({"t": "input", "ev": [{"k": "text", "s": x} for x in texts]})
        await d.wait_for(lambda: len(d.inputs) >= 3)
        assert [e["s"] for e in d.inputs] == ["a\ufffdb", "hi \U0001F600", "C:\\udata"]
        await v.ws.close()
        await d.close()
    run(go())


async def raw_tool(env, name, args):
    """Call a tool with an ASCII body (json.dumps escapes a lone code point) and return the MCP result."""
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}})
    async with httpx.AsyncClient(timeout=15) as c:
        r = await c.post(f"{env.base}/mcp", headers=env.headers(OP_ALICE), content=body.encode("ascii"))
    assert r.status_code == 200
    return r.json()["result"]


@pytest.mark.parametrize("name,bad,good,sent,error,line", [
    ("support_keys", {"keys": "ctrl+\ud800"}, {"keys": "enter"}, "input", "keys must not hold surrogate code points", "AI_KEYS"),
    ("support_keys", {"keys": ["enter", "\udfff"]}, {"keys": "enter"}, "input", "keys must not hold surrogate code points", "AI_KEYS"),
    ("support_clipboard_set", {"text": LONE}, {"text": "ok"}, "clip_set", "without surrogate code points", "CLIP_SET"),
])
def test_tool_text_with_such_a_code_point_is_not_sent_to_the_pc(env, name, bad, good, sent, error, line):
    async def go():
        d, pc_id, sid = await session(env)
        t = env.relay.registry.get(pc_id)
        res = await raw_tool(env, name, {"session_id": sid, **bad})
        assert res["isError"] and error in res["content"][0]["text"]
        assert journal_lines(env, line) == []
        assert not (await env.tool(name, {"session_id": sid, **good}))["isError"]
        # support_keys waits for no answer from the PC. The next call does, and frames of one tunnel arrive in order: once it is through, the PC
        # has read everything the two calls above sent
        assert not (await env.tool("support_clipboard_get", {"session_id": sid}))["isError"]
        assert len([m for m in d.received if m["t"] == sent]) == 1
        assert env.relay.registry.get(pc_id) is t and t.closed is False
        await d.close()
    run(go())


def test_session_open_user_with_such_a_code_point_is_invalid_target(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        t = env.relay.registry.get(pc_id)
        args = {"pc": pc_id, "purpose": "tool tests"}
        res = await raw_tool(env, "support_session_open", {**args, "user": "EXAMPLE\\o\ud800"})
        assert res["isError"] and "invalid_target" in res["content"][0]["text"]
        r = await env.tool("support_session_open", args)
        assert not r["isError"], r["text"]
        assert len([m for m in d.received if m["t"] == "session_start"]) == 1
        assert env.relay.registry.get(pc_id) is t and t.closed is False
        await d.close()
    run(go())


def test_reply_that_the_store_cannot_encode_is_store_failed(env, caplog):
    async def go():
        d, _ = await rdaemon(env)
        a = await msg(d)
        st = env.relay.requests.store
        st.add_support_message = raiser(UnicodeEncodeError("utf-8", "\ud800", 0, 1, "surrogates not allowed"))
        caplog.clear()
        r = await env.tool("support_request_reply", {"request_id": a["request_id"], "text": "hello"})
        assert r["isError"] and "store_failed" in r["text"] and "conversation_closed" not in r["text"]
        assert [x.getMessage() for x in traces(caplog)] == [f"support request store failed for {a['request_id']}"]
        assert len(st.messages(a["request_id"])) == 1 and d.replies == []
        del st.add_support_message
        await d.close()
    run(go())


# ------------------------------------------------------------------ what counts against the rate limit

@pytest.mark.parametrize("exc,error", [(JournalError("disk full"), "journal_failed"), (RuntimeError("boom"), "store_failed")])
def test_message_counts_when_the_journal_fails(env_factory, exc, error):
    env = env_factory(settings={"request_rate_per_min": 2})

    async def go():
        d, _ = await rdaemon(env)
        env.relay.journal.append = raiser(exc)
        assert (await msg(d, "one"))["error"] == error
        assert (await msg(d, "two"))["error"] == error
        del env.relay.journal.append
        ack = await msg(d, "three")
        assert ack["error"] == "rate_limited" and 1 <= ack["retry_after_s"] <= 60
        assert rows(env) == [] and journal_lines(env, "REQUEST_MSG") == []
        await d.close()
    run(go())


def test_message_counts_when_the_store_fails(env_factory):
    env = env_factory(settings={"request_rate_per_min": 2})

    async def go():
        d, _ = await rdaemon(env)
        st = env.relay.requests.store
        st.add_user_message = raiser(sqlite3.OperationalError("disk I/O error"))
        assert (await msg(d, "one"))["error"] == "store_failed"
        assert (await msg(d, "two"))["error"] == "store_failed"
        del st.add_user_message
        assert (await msg(d, "three"))["error"] == "rate_limited"
        await d.close()
    run(go())


def test_message_is_counted_before_the_first_journal_line(env):
    async def go():
        d, pc_id = await rdaemon(env)
        jr, rm = env.relay.journal, env.relay.requests
        real, seen = jr.append, []

        def spy(*a, **k):
            seen.append(len(rm._hits.get((pc_id, SID), ())))
            real(*a, **k)
        jr.append = spy
        assert (await msg(d))["ok"]
        del jr.append
        assert seen == [1, 1]
        await d.close()
    run(go())


def test_repeats_and_refusals_by_a_limit_are_not_counted(env_factory, monkeypatch):
    monkeypatch.setattr(requests_mod, "LONG_RUN_REFILL_S", 1e-6)  # no long-run counter stays in use: the open-request limit is what refuses
    env = env_factory(settings={"request_rate_per_min": 2, "request_max_open_per_pc": 1})

    async def go():
        d, pc_id = await rdaemon(env)
        rm = env.relay.requests
        a = await msg(d, "one", cmid="c1")
        assert await msg(d, "one", cmid="c1") == a
        assert len(rm._hits[(pc_id, SID)]) == 1
        assert (await msg(d, "x", sid=SID2))["error"] == "too_many_requests"
        assert len(rm._hits.get((pc_id, SID2), ())) == 0
        assert (await msg(d, "two"))["ok"]
        assert (await msg(d, "three"))["error"] == "rate_limited"
        assert len(rm._hits[(pc_id, SID)]) == 2
        await d.close()
    run(go())


# ------------------------------------------------------------------ journal first, then store

@pytest.mark.parametrize("exc", [sqlite3.OperationalError("disk I/O error"), RuntimeError("boom")])
def test_store_failure_adds_one_store_failed_line(env, exc):
    async def go():
        d, _ = await rdaemon(env)
        st = env.relay.requests.store
        real, before = st.add_user_message, []

        def boom(*a, **k):
            before.append((len(journal_lines(env, "REQUEST_OPEN")), len(journal_lines(env, "REQUEST_MSG"))))
            raise exc
        st.add_user_message = boom
        ack = await msg(d, cmid="c1")
        assert ack == {"t": "request_ack", "cmid": "c1", "ok": False, "error": "store_failed"}
        assert before == [(1, 1)]  # the journal is written before the store is tried
        opens, msgs = journal_lines(env, "REQUEST_OPEN"), journal_lines(env, "REQUEST_MSG")
        assert len(opens) == 1 and len(msgs) == 2
        rid = opens[0].split("request_id=")[1].split()[0]
        assert msgs[1].split(" | ", 4)[4] == f"request_id={rid} msg_id=1 dir=from_user result=store_failed"
        assert rows(env) == []
        # a later message of an open request names its own msg_id
        st.add_user_message = real
        a = await msg(d)
        st.add_user_message = boom
        assert (await msg(d, "again"))["error"] == "store_failed"
        assert journal_lines(env, "REQUEST_MSG")[-1].split(" | ", 4)[4] == f"request_id={a['request_id']} msg_id=2 dir=from_user result=store_failed"
        await d.close()
    run(go())


@pytest.mark.parametrize("exc", [JournalError("disk full"), RuntimeError("boom")])
def test_failure_of_the_store_failed_line_is_ignored(env, exc):
    async def go():
        d, _ = await rdaemon(env)
        jr, st = env.relay.journal, env.relay.requests.store
        real, tried = jr.append, []

        def append(*a, **k):
            if any("result=store_failed" in str(x) for x in (*a, *k.values())):
                tried.append(1)
                raise exc
            real(*a, **k)
        jr.append = append
        st.add_user_message = raiser(sqlite3.OperationalError("disk I/O error"))
        ack = await msg(d, cmid="c1")
        assert ack == {"t": "request_ack", "cmid": "c1", "ok": False, "error": "store_failed"}
        assert tried == [1] and len(journal_lines(env, "REQUEST_MSG")) == 1
        del jr.append, st.add_user_message
        await d.close()
    run(go())


def test_both_details_are_built_before_the_first_line_is_written(env, monkeypatch):
    async def go():
        d, _ = await rdaemon(env)
        class Unmeasurable(str):  # only the message line asks for the length: its detail fails, the one of the open line does not
            def __len__(self):
                raise RuntimeError("boom")
        monkeypatch.setattr(requests_mod, "check_text", Unmeasurable)
        assert (await msg(d))["error"] == "store_failed"
        assert env.journal() == "" and rows(env) == []
        await d.close()
    run(go())


# ------------------------------------------------------------------ the receive step of a logged-in PC

def record_frames(monkeypatch):
    """Every object `_recv_loop` hands on, in order."""
    got: list[dict] = []
    real = tunnel_mod._on_json

    async def spy(relay, t, m):
        got.append(m)
        await real(relay, t, m)
    monkeypatch.setattr(tunnel_mod, "_on_json", spy)
    return got


async def step(d, got, raw):
    """Send one raw text frame and return what the relay's receive step made of it."""
    n = len(got)
    await d.ws.send(raw)
    await until(lambda: any(m.get("t") == "probe" for m in got[n:]))
    return next(m for m in got[n:] if m.get("t") == "probe")


def test_other_frames_get_u_fffd_and_request_msg_goes_on_untouched(env, monkeypatch):
    async def go():
        got = record_frames(monkeypatch)
        d, _ = await rdaemon(env)
        out = await step(d, got, json.dumps({"t": "probe", "k\ud800": ["v\udfff", {"n": "\udc00"}], "pair": "\U0001F600"}))
        assert out == {"t": "probe", "k\ufffd": ["v\ufffd", {"n": "\ufffd"}], "pair": "\U0001F600"}
        # upper-case hex digits in the escape
        out = await step(d, got, '{"t":"probe","v":"' + BS + 'uDBFF"}')
        assert out["v"] == "\ufffd"
        f = frame(text=LONE, full_name="n\udc00")
        ack = await ack_of(d, f, "c1")
        assert ack["ok"] is False
        assert [m for m in got if m.get("t") == "request_msg"] == [f]
        await d.close()
    run(go())


# Frames exactly as Go's encoding/json writes them: raw UTF-8, < > & and U+2028 / U+2029 escaped, U+FFFD (escaped) for invalid input.
GO_FRAMES = [
    '{"t":"probe","stdout":"done \U0001F600 \U0001F680\\n","stderr":""}',
    '{"t":"probe","entries":[{"name":"report \U0001F4C4.txt","dir":false},{"name":"a\\u003cb\\u003e\\u0026c.txt","dir":false}]}',
    '{"t":"probe","path":"C:\\\\udata","other":"C:\\\\uD8 folder","lit":"\\\\ud800"}',
    '{"t":"probe","stdout":"line\\u2028para\\u2029end","bad":"x\\ufffdy","path":"C:\\\\Users\\\\Ольга\\\\udata\\\\\U0001F600"}',
]
GO_MEANING = [
    {"t": "probe", "stdout": "done \U0001F600 \U0001F680\n", "stderr": ""},
    {"t": "probe", "entries": [{"name": "report \U0001F4C4.txt", "dir": False}, {"name": "a<b>&c.txt", "dir": False}]},
    {"t": "probe", "path": "C:\\udata", "other": "C:\\uD8 folder", "lit": "\\ud800"},
    {"t": "probe", "stdout": "line\u2028para\u2029end", "bad": "x\ufffdy", "path": "C:\\Users\\Ольга\\udata\\\U0001F600"},
]


def test_frames_as_the_go_agent_encodes_them_keep_their_meaning(env, monkeypatch):
    async def go():
        got = record_frames(monkeypatch)
        d, _ = await rdaemon(env)
        for raw, meaning in zip(GO_FRAMES, GO_MEANING, strict=True):
            assert await step(d, got, raw) == meaning, raw
        await d.close()
    run(go())


def test_exec_result_with_such_a_code_point_is_delivered_with_u_fffd(env):
    async def go():
        d, _, sid = await session(env)
        d.exec_result = {"exit_code": 0, "stdout": "a\ud800b \U0001F600 C:\\udata", "stderr": "\udfff", "truncated": False, "duration_ms": 1}
        r = await env.tool("support_exec", {"session_id": sid, "command": "whoami"})
        assert not r["isError"], r["text"]
        assert "a\ufffdb \U0001F600 C:\\udata" in r["data"]["stdout"] and "\n\ufffd\n" in r["data"]["stderr"]
        await d.close()
    run(go())


def test_request_sync_with_such_a_login_is_answered(env):
    async def go():
        d, _ = await rdaemon(env)
        await d.send({"t": "request_sync", "user": {"sid": SID, "login": "x\ud800"}})
        await d.wait_for(lambda: len(d.threads) == 1)
        assert d.threads[0]["user"] == {"sid": SID}
        await d.close()
    run(go())


# ------------------------------------------------------------------ bounded tracebacks

class Clock:
    """Stands in for the `time` module inside it_support.app; `monotonic` only moves when a test moves it."""

    def __init__(self):
        self.offset = 0.0
        self.base = time.monotonic()

    def monotonic(self):
        return self.base + self.offset

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture()
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(srv, "time", c)
    return c


def traces(caplog):
    return [r for r in caplog.records if r.exc_info]


def fail_frames(monkeypatch):
    """Both handlers of `_recv_loop` fail: any binary frame, and a text frame of type `boom`."""
    real = tunnel_mod._on_json

    async def on_json(relay, t, m):
        if m.get("t") == "boom":
            raise RuntimeError("text handler")
        await real(relay, t, m)

    async def on_binary(relay, t, raw):
        raise RuntimeError("binary handler")
    monkeypatch.setattr(tunnel_mod, "_on_json", on_json)
    monkeypatch.setattr(tunnel_mod, "_on_binary", on_binary)


async def fail_text(d):
    await d.send({"t": "boom"})


async def fail_binary(d):
    await d.ws.send(b"\x00\x01")


async def barrier(d):
    """Frames of one tunnel are handled in order: after this answer everything sent before has been handled."""
    await d.request_sync(SID)


def test_one_traceback_per_minute_per_pc_with_the_skipped_count(env, caplog, monkeypatch, clock):
    fail_frames(monkeypatch)

    async def go():
        d, pc_id = await rdaemon(env)
        caplog.clear()
        await fail_text(d)
        await fail_text(d)
        await fail_binary(d)
        await barrier(d)
        assert [r.getMessage() for r in traces(caplog)] == [f"tunnel {pc_id}: message handler failed"]
        clock.offset = 59.0
        await fail_binary(d)
        await barrier(d)
        assert len(traces(caplog)) == 1
        clock.offset = 61.0
        await fail_binary(d)
        await barrier(d)
        assert [r.getMessage() for r in traces(caplog)][1:] == [f"tunnel {pc_id}: binary frame handler failed (3 more failures not logged)"]
        clock.offset = 122.0
        await fail_text(d)
        await barrier(d)
        assert traces(caplog)[-1].getMessage() == f"tunnel {pc_id}: message handler failed"  # nothing was skipped since
        assert not [r for r in caplog.records if "handler failed" in r.getMessage() and not r.exc_info]
        await d.close()
    run(go())


def test_all_the_failure_sites_share_the_budget_of_a_pc(env_factory, caplog, monkeypatch, clock):
    env = env_factory(settings={"request_rate_per_min": 1000})
    fail_frames(monkeypatch)

    async def go():
        d, pc_id = await rdaemon(env)
        a = await msg(d)
        st = env.relay.requests.store
        caplog.clear()

        async def every_site():
            st.cmid_ack = raiser(RuntimeError("accept"))  # _accept
            assert (await msg(d))["error"] == "store_failed"
            del st.cmid_ack
            st.add_user_message = raiser(sqlite3.OperationalError("store"))  # the store failure inside the accept
            assert (await msg(d))["error"] == "store_failed"
            del st.add_user_message
            st.open_for = raiser(sqlite3.OperationalError("sync"))  # on_request_sync
            await d.send({"t": "request_sync", "user": {"sid": SID, "login": LOGIN}})
            await d.send({"t": "boom"})
            await until_handled()
            del st.open_for
            st.get = raiser(sqlite3.OperationalError("shown"))  # on_request_shown
            await d.request_shown(SID, a["request_id"], 1)
            await until_handled()
            del st.get
            await fail_binary(d)
            await barrier(d)

        async def until_handled():
            await msg(d, "")  # refused by the checks before the store: a barrier that logs nothing

        await every_site()
        assert [r.getMessage() for r in traces(caplog)] == [f"support request store failed for {pc_id}"]
        clock.offset = 61.0
        await fail_text(d)
        await barrier(d)
        # accept, store, sync, text, shown, binary = 6 failures, the first one logged
        assert traces(caplog)[-1].getMessage() == f"tunnel {pc_id}: message handler failed (5 more failures not logged)"
        assert len(traces(caplog)) == 2
        await d.close()
    run(go())


@pytest.mark.parametrize("site,text", [("store", "support request store failed for {}"), ("accept", "support request store failed for {}"),
                                       ("sync", "support request sync failed for {}"), ("shown", "support request shown failed for {}")])
def test_each_request_failure_site_keeps_its_wording(env, caplog, site, text):
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        d, pc_id = await rdaemon(env)
        a = await msg(d)
        await until(lambda: audits(caplog, "support_request_notice"))  # the first message's notice task has read the store
        st = env.relay.requests.store
        caplog.clear()
        boom = raiser(sqlite3.OperationalError("disk I/O error"))
        if site in ("store", "accept"):
            name = "add_user_message" if site == "store" else "cmid_ack"
            setattr(st, name, boom)
            await msg(d)
        elif site == "sync":
            name = "open_for"
            st.open_for = boom
            await d.send({"t": "request_sync", "user": {"sid": SID, "login": LOGIN}})
        else:
            name = "get"
            st.get = boom
            await d.request_shown(SID, a["request_id"], 1)
        await until(lambda: traces(caplog))
        delattr(st, name)
        assert [r.getMessage() for r in traces(caplog)] == [text.format(pc_id)]
        await d.close()
    run(go())


async def notice_tasks_over(env):
    """Every notice task the relay has started is over, and one that ended with an exception nobody read has been reported."""
    async def drain():
        while any(not t.done() and t.get_coro().__qualname__ == "RequestManager._webhook" for t in list(env.relay.sessions._tasks)):
            await asyncio.sleep(0.01)
        gc.collect()
    await env.on_relay_loop(lambda: asyncio.wait_for(drain(), 30))


@pytest.mark.parametrize("read", ["last_user_text", "get"])
def test_a_store_failure_in_the_notice_task_is_audited_and_logged(env, caplog, read):
    caplog.set_level(logging.INFO, logger="support.audit")
    env.notes = add_notify_route(env)

    def webhooks(request_id):
        return [c["body"] for c in env.notes if c["body"].get("request_id") == request_id]

    def audited(request_id):
        return [x for x in audits(caplog, "support_request_notice") if x["request_id"] == request_id]

    async def go():
        d, pc_id = await rdaemon(env)
        st = env.relay.requests.store
        real = getattr(st, read)

        def fail_in_the_notice_task(*args):
            # `get` is also read while the message is accepted: only the read of the notice task fails
            if asyncio.current_task().get_coro().__qualname__ == "RequestManager._webhook":
                raise sqlite3.OperationalError("disk I/O error")
            return real(*args)
        setattr(st, read, fail_in_the_notice_task)
        gc.collect()  # unread task exceptions left by earlier tests are reported now, not into the capture below
        caplog.clear()
        a = await msg(d, "one")
        assert a["ok"] is True and a["opened"] is True, a
        rid = a["request_id"]
        await until(lambda: audited(rid))
        await notice_tasks_over(env)
        delattr(st, read)
        line, = audited(rid)
        assert set(line) == {"ts", "event", "request_id", "reason", "result"}
        assert line["reason"] == "opened" and line["result"] == "store_failed"
        assert [(r.getMessage(), r.exc_info[0]) for r in traces(caplog)] == [(f"support request notice failed for {pc_id}", sqlite3.OperationalError)]
        assert not [r for r in caplog.records if "never retrieved" in r.getMessage()]
        assert webhooks(rid) == []
        # the store works again: a later message of the request is taken (the hourly limit holds: no second notice), a new request is notified
        later = await msg(d, "two")
        assert later["ok"] is True and later["request_id"] == rid and later["opened"] is False, later
        b = await msg(d, "three", sid=SID2)
        assert b["ok"] is True and b["opened"] is True, b
        await until(lambda: audited(b["request_id"]))
        await notice_tasks_over(env)
        assert [x["result"] for x in audited(b["request_id"])] == ["ok"] and len(webhooks(b["request_id"])) == 1
        assert len(audited(rid)) == 1 and webhooks(rid) == [] and len(traces(caplog)) == 1
        await d.close()
    run(go())


def test_a_reconnect_does_not_reset_the_budget(env, caplog, monkeypatch, clock):
    fail_frames(monkeypatch)

    async def go():
        d, pc_id = await rdaemon(env)
        caplog.clear()
        await fail_text(d)
        await barrier(d)
        old = env.relay.registry.get(pc_id)
        await d.close()
        await until(lambda: env.relay.registry.get(pc_id) is None)
        d2 = FakeDaemon(d.ws_url, pc_id, d.sk, PROJECT_NUM, features=FEATS)
        await d2.connect()
        await until(lambda: env.relay.requests.tunnel(pc_id) is not None)
        assert env.relay.registry.get(pc_id) is not old
        await fail_text(d2)
        await barrier(d2)
        assert len(traces(caplog)) == 1
        clock.offset = 61.0
        await fail_text(d2)
        await barrier(d2)
        assert len(traces(caplog)) == 2 and traces(caplog)[-1].getMessage().endswith("(1 more failures not logged)")
        await d2.close()
    run(go())


def test_separate_pcs_do_not_share_the_budget(env, caplog, monkeypatch, clock):
    fail_frames(monkeypatch)

    async def go():
        d1, pc1 = await rdaemon(env)
        d2, pc2 = await rdaemon(env)
        caplog.clear()
        for d in (d1, d2, d1, d2):
            await fail_text(d)
            await barrier(d)
        assert [r.getMessage() for r in traces(caplog)] == [f"tunnel {pc1}: message handler failed", f"tunnel {pc2}: message handler failed"]
        await d1.close()
        await d2.close()
    run(go())


def state_sizes(obj):
    """The sizes of the containers an object holds, whatever their names."""
    names = list(getattr(obj, "__dict__", {})) + list(getattr(type(obj), "__slots__", ()))
    return [len(v) for v in (getattr(obj, n) for n in names) if isinstance(v, dict)]


def test_stale_entries_are_removed(env, caplog, clock):
    log = env.relay.failure_log

    def fail(pc_id):
        try:
            raise RuntimeError("x")
        except RuntimeError:
            log.exception(pc_id, "failed for %s", pc_id)

    for i in range(50):
        fail(f"pc_{i}")
        fail(f"pc_{i}")  # one skipped each
    assert max(state_sizes(log)) == 50
    fail("pc_once")  # nothing skipped: dropped without a line
    clock.offset = 25 * 3600.0
    caplog.clear()
    fail("pc_new")
    dropped = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
    assert sorted(dropped) == sorted(f"1 more failures of pc_{i} not logged" for i in range(50))
    assert state_sizes(log) and max(state_sizes(log)) <= 1
    assert traces(caplog)[-1].getMessage() == "failed for pc_new"


# ------------------------------------------------------------------ deployment

def test_compose_limits_the_relay_log():
    from test_packaging_docs import read
    compose = "\n".join(ln for ln in read("deploy/docker-compose.yml").splitlines() if ln.strip() and not ln.strip().startswith("#"))
    relay = re.search(r"(?ms)^  relay:\n(.*?)(?=^  \S|^\S|\Z)", compose)
    assert relay, "no relay service"
    q = "[\"']"
    assert re.search(rf"logging:\s*\n\s+driver: {q}?json-file{q}?\s*\n\s+options:\s*\n\s+max-size: {q}10m{q}\s*\n\s+max-file: {q}5{q}", relay.group(1))
