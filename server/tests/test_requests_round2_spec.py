# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Round-2 contract tests for support requests (PROTOCOL.md "Support requests (PC user <-> support)"): the real `request_state`, the ack for every
well-formed `request_msg`, same-tunnel cmid dedupe, `cmid` on thread user messages only, close kind separate from the operator's name, the
per-(operator, request) reply rate limit, and feature gating. Black-box: frames, tools, resources and the journal."""
from __future__ import annotations

import asyncio
import json
import re
import sqlite3

import pytest

import conftest
from conftest import OP_ALICE, OP_BOB, run
from test_jobs import journal_lines, until
from test_mcp_push import initialize, post, rpc
from test_requests import FEATS, SID, SID2, rdaemon, msg, ok, tool

OP_IDLE = "44444444-4444-4444-8444-444444444444"
OP_PCR = "55555555-5555-4555-8555-555555555555"


@pytest.fixture()
def named_ops():
    conftest.MEMBERS[OP_IDLE] = "idle"
    conftest.MEMBERS[OP_PCR] = "pc_removed"
    yield
    conftest.MEMBERS.pop(OP_IDLE, None)
    conftest.MEMBERS.pop(OP_PCR, None)


def fields(line):
    return [p.strip() for p in line.split(" | ", 4)]


# ------------------------------------------------------------------ 1. request_state carries the real state

def test_read_of_a_closed_request_sends_closed_with_reason_and_seen_upto(env):
    async def go():
        d, _ = await rdaemon(env)
        a = await msg(d)
        await ok(env, "support_request_close", {"request_id": a["request_id"]})
        await until(lambda: any(s["state"] == "closed" for s in d.request_states))
        n = len(d.request_states)
        await ok(env, "support_request_read", {"request_id": a["request_id"]})
        await until(lambda: len(d.request_states) > n)
        s = d.request_states[-1]
        assert s["state"] == "closed" and s["reason"] == "support" and s["seen_upto"] == 1
        assert s["request_id"] == a["request_id"] and s["user"]["sid"] == SID
        await d.close()
    run(go())


def test_read_of_an_open_request_sends_open_without_reason(env):
    async def go():
        d, _ = await rdaemon(env)
        a = await msg(d)
        await ok(env, "support_request_read", {"request_id": a["request_id"]})
        await until(lambda: len(d.request_states) >= 1)
        s = d.request_states[0]
        assert s["state"] == "open" and s["seen_upto"] == 1 and "reason" not in s
        await d.close()
    run(go())


# ------------------------------------------------------------------ 2. every well-formed request_msg gets an ack

@pytest.mark.parametrize("name", ["cmid_ack", "open_for", "count_open", "get"])
def test_store_error_gives_store_failed_with_the_same_cmid(env, name):
    async def go():
        d, _ = await rdaemon(env)
        st = env.relay.requests.store
        if name == "open_for":  # the open lookup is hit by every message
            pass
        if name == "get":  # reached only with an existing request (re-read after insert / lookup of the open one)
            await msg(d, "first", cmid="c-first")
        orig = getattr(st, name)

        def boom(*a, **k):
            raise sqlite3.OperationalError("disk I/O error")
        setattr(st, name, boom)
        try:
            ack = await msg(d, "second", cmid="c-" + name)
        finally:
            setattr(st, name, orig)
        assert ack["ok"] is False and ack["error"] == "store_failed" and ack["cmid"] == "c-" + name
        # a later retry works: the failure was not remembered
        ack = await msg(d, "second", cmid="c-" + name)
        assert ack["ok"] is True
        await d.close()
    run(go())


def test_failing_push_and_notice_do_not_swallow_the_ack(env):
    async def go():
        d, _ = await rdaemon(env)
        rm = env.relay.requests

        def boom(*a, **k):
            raise RuntimeError("broken")

        async def aboom(*a, **k):
            raise RuntimeError("broken")
        rm.publish, rm._notice, rm._webhook = boom, boom, aboom
        try:
            a1 = await msg(d, "one", cmid="x1")
            a2 = await msg(d, "two", cmid="x2")
        finally:
            for n in ("publish", "_notice", "_webhook"):
                rm.__dict__.pop(n, None)
        assert a1["ok"] is True and a2["ok"] is True and a2["msg_id"] == 2
        await d.close()
    run(go())


def test_webhook_failure_alone_keeps_the_ack_ok(env):
    async def go():
        d, _ = await rdaemon(env)
        rm = env.relay.requests

        async def aboom(*a, **k):
            raise RuntimeError("webhook down")
        rm._webhook = aboom
        try:
            a = await msg(d, "one")
        finally:
            rm.__dict__.pop("_webhook", None)
        assert a["ok"] is True and a["opened"] is True
        await d.close()
    run(go())


def test_the_ack_is_sent_before_any_push(env):
    async def go():
        d, pc_id = await rdaemon(env)
        rm = env.relay.requests
        order: list[str] = []
        t = rm.tunnel(pc_id)
        orig_send, orig_pub = t.send_json, rm.publish

        async def send_spy(frame, *a, **k):
            if isinstance(frame, dict) and frame.get("t") == "request_ack":
                order.append("ack")
            return await orig_send(frame, *a, **k)

        def pub_spy(*a, **k):
            order.append("publish")
            return orig_pub(*a, **k)
        t.send_json, rm.publish = send_spy, pub_spy
        try:
            a = await msg(d)
            await until(lambda: "publish" in order)
        finally:
            t.__dict__.pop("send_json", None)
            rm.__dict__.pop("publish", None)
        assert a["ok"] is True
        assert order.index("ack") < order.index("publish"), order
        await d.close()
    run(go())


# ------------------------------------------------------------------ 3. same cmid on the same tunnel

def test_same_cmid_twice_on_one_tunnel_one_message_one_journal_line(env):
    async def go():
        d, _ = await rdaemon(env)
        a1 = await msg(d, "hello", cmid="dup-1")
        a2 = await msg(d, "hello", cmid="dup-1")
        assert a2 == a1
        assert len(env.relay.requests.store.messages(a1["request_id"])) == 1
        assert len(journal_lines(env, "REQUEST_MSG")) == 1 and len(journal_lines(env, "REQUEST_OPEN")) == 1
        await d.close()
    run(go())


# ------------------------------------------------------------------ 4. cmid only on the daemon thread's user messages

def test_thread_user_messages_have_cmid_support_have_shown_agent_docs_have_no_cmid(env):
    async def go():
        d, _ = await rdaemon(env)
        a = await msg(d, "q", cmid="cm-1")
        b = await msg(d, "q2", cmid="cm-2")
        await ok(env, "support_request_reply", {"request_id": a["request_id"], "text": "answer"})
        t = await d.request_sync(SID)
        users = [m for m in t["messages"] if m["from"] == "user"]
        sup = [m for m in t["messages"] if m["from"] == "support"]
        assert [m["cmid"] for m in users] == ["cm-1", "cm-2"] and b["request_id"] == a["request_id"]
        assert len(sup) == 1 and isinstance(sup[0]["shown"], bool) and "cmid" not in sup[0]
        assert t["request_id"] == a["request_id"] and t["state"] == "open"
        read = await ok(env, "support_request_read", {"request_id": a["request_id"]})
        lst = await ok(env, "support_requests_list", {"state": "all"})
        assert "cmid" not in json.dumps(read) and "cmid" not in json.dumps(lst)
        mcp = await initialize(env)
        for uri in (f"it-support://request/{a['request_id']}", "it-support://requests"):
            got = (await post(env, rpc("resources/read", {"uri": uri}), sid=mcp)).json()["result"]["contents"][0]["text"]
            assert "cmid" not in got and "cm-1" not in got, uri
        await d.close()
    run(go())


# ------------------------------------------------------------------ 5. close kind is not the operator's name

def test_operators_named_idle_and_pc_removed_close_with_kind_support(env_factory, named_ops):
    env = env_factory()

    async def go():
        d, _ = await rdaemon(env)
        a = await msg(d, "x")
        b = await msg(d, "y", sid=SID2)
        await ok(env, "support_request_close", {"request_id": a["request_id"]}, user=OP_IDLE)
        await ok(env, "support_request_close", {"request_id": b["request_id"]}, user=OP_PCR)
        for x in (a, b):
            row = env.relay.requests.store.get(x["request_id"])
            assert row["state"] == "closed" and row["close_reason"] == "support"
        lines = journal_lines(env, "REQUEST_CLOSE")
        assert len(lines) == 2
        by_op = {fields(ln)[2]: fields(ln)[4] for ln in lines}
        assert set(by_op) == {"idle", "pc_removed"}
        for who, rid in (("idle", a["request_id"]), ("pc_removed", b["request_id"])):
            assert by_op[who].startswith(f"request_id={rid} by=support"), by_op[who]
        await until(lambda: len(d.request_states) >= 2)
        closed = [s for s in d.request_states if s["state"] == "closed"]
        assert len(closed) == 2 and {s["reason"] for s in closed} == {"support"}
        await d.close()
    run(go())


def test_idle_and_pc_remove_closes_have_their_kind_and_no_operator(env):
    import time

    async def go():
        d, pc_id = await rdaemon(env)
        a = await msg(d, "x")
        b = await msg(d, "y", sid=SID2)
        await env.on_relay_loop(lambda: env.relay.requests.tick(now=time.time() + 8 * 86400))
        st = env.relay.requests.store
        assert st.get(a["request_id"])["close_reason"] == "idle"
        c = await msg(d, "z", sid=SID)
        assert c["opened"] is True
        await ok(env, "support_pc_remove", {"pc": pc_id})
        assert st.get(c["request_id"])["close_reason"] == "pc_removed"
        lines = journal_lines(env, "REQUEST_CLOSE")
        kinds = {}
        for ln in lines:
            f = fields(ln)
            assert f[2] == "-", ln
            kinds[re.search(r"request_id=(\S+)", f[4]).group(1)] = re.search(r"by=(\S+)", f[4]).group(1)
        assert kinds[a["request_id"]] == "idle" and kinds[c["request_id"]] == "pc_removed"
        await until(lambda: {"idle", "pc_removed"} <= {s.get("reason") for s in d.request_states})
        await d.close()
    run(go())


# ------------------------------------------------------------------ 6. reply rate limit

def test_reply_rate_limit_is_per_operator_and_request(env_factory):
    env = env_factory(settings={"request_reply_rate_per_min": 3})

    async def go():
        d, _ = await rdaemon(env)
        a = await msg(d, "one")
        b = await msg(d, "two", sid=SID2)
        for i in range(3):
            await ok(env, "support_request_reply", {"request_id": a["request_id"], "text": f"r{i}"})
        journal_n, replies_n = len(journal_lines(env, "REQUEST_MSG")), len(d.replies)
        stored = len(env.relay.requests.store.messages(a["request_id"]))
        r = await tool(env, "support_request_reply", {"request_id": a["request_id"], "text": "too many"})
        assert r["isError"] and "rate_limited" in r["text"] and "retry" in r["text"].lower()
        assert len(journal_lines(env, "REQUEST_MSG")) == journal_n and len(d.replies) == replies_n
        assert len(env.relay.requests.store.messages(a["request_id"])) == stored
        assert "too many" not in env.journal()
        # another operator, and another request, are not limited
        await ok(env, "support_request_reply", {"request_id": a["request_id"], "text": "from bob"}, user=OP_BOB)
        await ok(env, "support_request_reply", {"request_id": b["request_id"], "text": "other request"})
        await d.close()
    run(go())


def test_default_reply_limit_is_ten(env):
    async def go():
        d, _ = await rdaemon(env)
        a = await msg(d)
        for i in range(10):
            await ok(env, "support_request_reply", {"request_id": a["request_id"], "text": f"r{i}"})
        r = await tool(env, "support_request_reply", {"request_id": a["request_id"], "text": "r10"})
        assert r["isError"] and "rate_limited" in r["text"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ 7. compatibility

def test_a_tunnel_without_the_feature_gets_no_request_frames(env):
    from conftest import new_daemon

    async def go():
        feat, pc_feat = await rdaemon(env)
        old, pc_old = await new_daemon(env)  # DEFAULT_FEATURES only
        await old.connect()
        assert "features" not in old.welcome
        await old.send({"t": "request_msg", "cmid": "c1", "user": {"sid": SID, "login": "A\\b"}, "full_name": "N N", "text": "hi", "at": "x"})
        await old.send({"t": "request_sync", "user": {"sid": SID, "login": "A\\b"}})
        a = await msg(feat, "hi from a feature PC")
        await ok(env, "support_request_read", {"request_id": a["request_id"]})
        await ok(env, "support_request_reply", {"request_id": a["request_id"], "text": "r"})
        await ok(env, "support_request_close", {"request_id": a["request_id"]})
        await ok(env, "support_pc_remove", {"pc": pc_old})
        await asyncio.sleep(0.5)
        assert old.acks == {} and old.threads == [] and old.replies == [] and old.request_states == []
        await feat.close()
        await old.close()
    run(go())


def test_thread_frame_keeps_its_existing_fields(env):
    async def go():
        d, _ = await rdaemon(env)
        a = await msg(d, "hi", cmid="k1")
        t = await d.request_sync(SID)
        assert t["t"] == "request_thread" and t["user"]["sid"] == SID and t["request_id"] == a["request_id"] and t["state"] == "open"
        assert t["last_id"] == 1 and t["seen_upto"] == 0
        m = t["messages"][0]
        assert m["id"] == 1 and m["from"] == "user" and m["text"] == "hi" and m["status"] == "stored" and m["at"].endswith("Z")
        await d.close()
    run(go())
