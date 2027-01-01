# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""support_job_status with tail=false, and the update an explicit resources/subscribe to an ended or stalled job gets at once."""
from __future__ import annotations

import asyncio
import itertools
import json

import pytest

from conftest import OP_ALICE, OP_BOB, run
from fake_daemon import DEFAULT_FEATURES, png
from it_support import mcp_push
from test_jobs_spec import setup, start, tool
from test_mcp_push_spec import Stream, init, publish, subscribe
from test_multi_operator import more_members, until  # noqa: F401  (more_members: autouse fixture)
from test_requests import msg, rdaemon

REQUESTS = "it-support://requests"
MARKS = itertools.count(1)


def job_uri(jid):
    return f"it-support://job/{jid}"


def expected(sid, jid, event, **extra):
    meta = {"it-support/event": event, "it-support/session_id": sid, "it-support/job_id": jid}
    meta.update({f"it-support/{k}": v for k, v in extra.items()})
    return {"uri": job_uri(jid), "_meta": meta}


async def updates(env, stream):
    """Every update so far, without the shared requests resource. A marker published there now is behind all earlier events."""
    mark = next(MARKS)
    await publish(env, REQUESTS, {"marker": mark})

    def params():
        return [json.loads(e["data"])["params"] for e in list(stream.events) if "data" in e]
    await until(lambda: any(p.get("_meta", {}).get("marker") == mark for p in params()))
    return [p for p in params() if p["uri"] != REQUESTS]


async def arrive(stream, uri, n=1):
    """Wait for the n-th update of ``uri`` (markers reach every session, so a plain event count says nothing)."""
    await until(lambda: sum(uri in e.get("data", "") for e in list(stream.events)) >= n)


async def listen(env, user=OP_ALICE):
    mcp = await init(env, user)
    return mcp, await Stream(env, mcp, user).open()


async def sub(env, mcp, uri, user=OP_ALICE):
    r = await subscribe(env, mcp, uri, user)
    assert r.json().get("result") == {}, r.text


def job_of(env, jid):
    return env.relay.jobs.by_id[jid]


async def held_job(env, features=None, mcp_sid=None, **script):
    d, pc, sid = await setup(env, **({"features": features} if features else {}))
    d.job_script = {"hold": True, **script}
    jid = (await start(env, sid, mcp_sid=mcp_sid))["job_id"]
    return d, sid, jid


async def finish(env, d, jid, event="exited"):
    await d._job_end(d.jobs[jid], event, exit_code=0 if event == "exited" else None)
    await until(lambda: job_of(env, jid).done.is_set())


def asked(d, kind):
    return len([m for m in d.job_requests if m["t"] == kind])


# ---------------------------------------------------------------- tail

def test_status_tail_false_asks_no_output(env):
    async def go():
        d, sid, jid = await held_job(env, stdout="out\n", stderr="oops")

        async def status(**args):
            r = await tool(env, "support_job_status", {"job_id": jid, **args})
            assert not r["isError"], r["text"]
            return r["data"]

        for args in ({}, {"tail": False, "wait_s": 1}, {"tail": False, "command": True}):
            outputs, statuses = asked(d, "job_output"), asked(d, "job_status")
            doc = await status(**args)
            assert doc["state"] == "running" and doc["stdout_total"] == 4 and doc["stderr_total"] == 4
            assert asked(d, "job_status") > statuses  # the live request stays
            if args:
                assert "tail" not in doc and asked(d, "job_output") == outputs, args
            else:
                full = doc
                assert "tail" in doc and asked(d, "job_output") > outputs
        assert doc["command"] == "build.cmd" and set(doc) == set(full) - {"tail"}
        outputs = asked(d, "job_output")
        assert "tail" in await status(tail=True) and asked(d, "job_output") > outputs

        # null in an optional argument is dropped by the relay (argcheck.drop_null_optionals): tail=None is the default, true
        outputs = asked(d, "job_output")
        assert "tail" in await status(tail=None) and asked(d, "job_output") > outputs

        for bad in ("false", 0, 1):
            r = await tool(env, "support_job_status", {"job_id": jid, "tail": bad})
            assert r["isError"] and "tail" in r["text"], (bad, r["text"])

        poll = asyncio.create_task(status(tail=False, wait_s=30))
        await finish(env, d, jid)
        doc = await poll
        assert "tail" not in doc
        outputs = asked(d, "job_output")
        doc = await status(tail=False)
        assert doc["state"] == "exited" and "tail" not in doc and doc["stdout_total"] == 4 and doc["stderr_total"] == 4
        assert asked(d, "job_output") == outputs
        assert "tail" in await status() and "tail" in await status(tail=True)
        await d.close()
    run(go())


# ---------------------------------------------------------------- late subscription

@pytest.mark.parametrize("how,event", [("exited", "finished"), ("timed_out", "timed_out"), ("killed", "killed"), ("lost", "killed")])
def test_late_subscribe_to_an_ended_job(env, how, event):
    async def go():
        d, sid, jid = await held_job(env)
        uri = job_uri(jid)
        (late, s_late), (early, s_early), (_, s_none) = [await listen(env) for _ in range(3)]
        try:
            await sub(env, early, uri)
            assert await updates(env, s_early) == []  # running, not stalled
            if how == "lost":
                await d.close()
                await until(lambda: job_of(env, jid).done.is_set())
                assert job_of(env, jid).state == "lost"
            else:
                await finish(env, d, jid, how)
            want = expected(sid, jid, event)
            await arrive(s_early, uri)
            assert await updates(env, s_early) == [want]
            assert await updates(env, s_late) == []

            await sub(env, late, uri)
            await arrive(s_late, uri)
            assert await updates(env, s_late) == [want]
            assert await updates(env, s_early) == [want] and await updates(env, s_none) == []
            await sub(env, late, uri)  # already subscribed: sent again
            await arrive(s_late, uri, 2)
            assert await updates(env, s_late) == [want, want]
            assert await updates(env, s_early) == [want] and await updates(env, s_none) == []
        finally:
            for s in (s_late, s_early, s_none):
                await s.close()
            if how != "lost":
                await d.close()
    run(go())


def test_subscribe_during_the_final_fetch_gives_one_update(env):
    async def go():
        d, sid, jid = await held_job(env, stdout="abc")
        asked_out, gate = asyncio.Event(), asyncio.Event()

        async def hold(m, fields):
            asked_out.set()
            await gate.wait()
            return fields

        mcp, s = await listen(env)
        try:
            d.job_output_hook = hold
            await d._job_end(d.jobs[jid], "exited", exit_code=0)
            await asyncio.wait_for(asked_out.wait(), 30)
            await sub(env, mcp, job_uri(jid))
            assert await updates(env, s) == []  # not settled yet
            gate.set()
            await until(lambda: job_of(env, jid).done.is_set())
            await arrive(s, job_uri(jid))
            assert await updates(env, s) == [expected(sid, jid, "finished")]
        finally:
            gate.set()
            await s.close()
            await d.close()
    run(go())


def test_automatic_subscription_sends_nothing_extra(env):
    async def go():
        mcp, s = await listen(env)
        d, sid, jid = await held_job(env, mcp_sid=mcp)
        try:
            assert await updates(env, s) == []
            await finish(env, d, jid)
            assert await updates(env, s) == [expected(sid, jid, "finished")]
        finally:
            await s.close()
            await d.close()
    run(go())


def test_late_subscribe_to_a_stalled_job(env):
    async def go():
        d, sid, jid = await held_job(env, features=DEFAULT_FEATURES + ["job_stall"])
        uri, shot = job_uri(jid), f"{job_uri(jid)}/stall/1/shot/0.png"
        streams = []
        try:
            for _ in range(5):
                streams.append(await listen(env))
            (a, sa), (b, sb), (c, sc), (e, se), (_, s_none) = streams

            d.job_report_gate = asyncio.Event()  # stalled, but the report is not installed yet
            await d.stall_job(jid, shots=[png(10, 10)])
            await until(lambda: job_of(env, jid).stall_seen == 1)
            await sub(env, a, uri)
            assert await updates(env, sa) == []
            d.job_report_gate.set()
            await until(lambda: job_of(env, jid).stall is not None)
            want = expected(sid, jid, "stalled", stall_seq=1)
            await arrive(sa, uri)
            assert await updates(env, sa) == [want]

            await sub(env, b, uri)
            await arrive(sb, uri)
            assert await updates(env, sb) == [want]
            assert await updates(env, sa) == [want] and await updates(env, s_none) == []
            await sub(env, c, shot)
            assert await updates(env, sc) == []

            await d.resume_job(jid)
            await until(lambda: not job_of(env, jid).stalled)
            await sub(env, e, uri)
            assert await updates(env, se) == []

            await finish(env, d, jid)
            done = expected(sid, jid, "finished")
            assert await updates(env, se) == [done]
            await sub(env, c, shot)  # a picture of an ended job: nothing either
            assert await updates(env, sc) == []
        finally:
            for _, s in streams:
                await s.close()
            await d.close()
    run(go())


def test_refused_subscriptions_send_nothing(env):
    async def go():
        d, sid, jid = await held_job(env)
        await finish(env, d, jid)
        mcp, s = await listen(env)
        bob, s_bob = await listen(env, OP_BOB)
        try:
            for who, user, uri in ((mcp, OP_ALICE, job_uri("j_0000000000000000")), (bob, OP_BOB, job_uri(jid))):
                r = await subscribe(env, who, uri, user)
                assert r.json()["error"]["code"] == -32002, r.text
            subs = env.relay.mcp_push.by_id[mcp].subs
            subs.update(f"x:{i}" for i in range(mcp_push.MAX_SUBS_PER_SESSION - len(subs)))
            r = await subscribe(env, mcp, job_uri(jid))
            assert r.json()["error"]["code"] == -32602, r.text
            r = await subscribe(env, None, job_uri(jid))
            assert r.status_code == 404 and r.json()["error"]["code"] == -32600, r.text
            assert await updates(env, s) == [] and await updates(env, s_bob) == []
        finally:
            await s.close()
            await s_bob.close()
            await d.close()
    run(go())


def test_update_without_a_stream_is_replayed(env):
    async def go():
        d, sid, jid = await held_job(env)
        await finish(env, d, jid)
        mcp = await init(env)
        await sub(env, mcp, job_uri(jid))
        await until(lambda: len(env.relay.mcp_push.by_id[mcp].outbox) >= 1)
        s = await Stream(env, mcp).open()
        try:
            await s.wait_events(1)
            assert await updates(env, s) == [expected(sid, jid, "finished")]
        finally:
            await s.close()
            await d.close()
    run(go())


def test_failure_to_send_the_update_does_not_fail_the_subscribe(env, monkeypatch):
    async def go():
        d, sid, jid = await held_job(env)
        await finish(env, d, jid)
        mcp = await init(env)
        tried = []

        def broken(self, message):
            tried.append(message)
            raise RuntimeError("boom")
        monkeypatch.setattr(mcp_push.McpSession, "push", broken)
        await sub(env, mcp, job_uri(jid))
        await until(lambda: tried)
        assert job_uri(jid) in env.relay.mcp_push.by_id[mcp].subs
        await d.close()
    run(go())


def test_subscribe_to_a_support_request_sends_nothing(env):
    async def go():
        d, _ = await rdaemon(env)
        request_id = (await msg(d))["request_id"]
        mcp, s = await listen(env)
        try:
            await sub(env, mcp, f"it-support://request/{request_id}")
            await sub(env, mcp, REQUESTS)
            assert await updates(env, s) == []
        finally:
            await s.close()
            await d.close()
    run(go())
