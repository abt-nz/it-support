# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""WP-C independent spec tests: background exec jobs end to end (relay side, against the fake daemon). Written from the plan only."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time

import httpx

from conftest import IDLE_CLOCK, OP_ALICE, OP_BOB, new_daemon, run
from test_mcp_push_spec import Stream, init, post, rpc, subscribe  # noqa: F401
from test_multi_operator import more_members, open_as, sess, until  # noqa: F401  (more_members: autouse fixture)

JOB_RE = re.compile(r"^j_[0-9a-f]{16}$")


async def tool(env, name, args, user=OP_ALICE, mcp_sid=None, timeout=30):
    h = env.headers(user)
    if mcp_sid:
        h["Mcp-Session-Id"] = mcp_sid
    async with httpx.AsyncClient(timeout=timeout) as c:
        r = await c.post(f"{env.base}/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                            "params": {"name": name, "arguments": args}})
    res = r.json()["result"]
    text = res["content"][0]["text"]
    return {"isError": res["isError"], "text": text, "data": None if res["isError"] else json.loads(text)}


async def setup(env, *, kind="ai", **dkw):
    d, pc = await new_daemon(env, **dkw)
    await d.connect()
    a = await open_as(env, OP_ALICE, pc, kind=kind)
    assert not a["isError"], a["text"]
    return d, pc, a["data"]["session_id"]


async def bg(env, sid, command="build.cmd", **kw):
    r = await tool(env, "support_exec", {"session_id": sid, "command": command, "background": True, **kw.pop("args", {})}, **kw)
    return r


async def start(env, sid, **kw):
    r = await bg(env, sid, **kw)
    assert not r["isError"], r["text"]
    return r["data"]


async def read_resource(env, jid, user=OP_ALICE):
    r = await post(env, rpc("resources/read", {"uri": f"it-support://job/{jid}"}), user)
    return r.json()


def journal_lines(env, token):
    return [ln for ln in env.journal().splitlines() if token in ln]


# ---------------------------------------------------------------- start

def test_start_returns_handle_and_sends_job_start(env):
    async def go():
        d, pc, sid = await setup(env)
        d.job_script = {"hold": True}
        data = await start(env, sid)
        assert JOB_RE.match(data["job_id"]) and data["state"] == "running"
        assert data["resource_uri"] == f"it-support://job/{data['job_id']}"
        assert data["timeout_s"] == 1800 and data["started_at"]
        req = [m for m in d.job_requests if m["t"] == "job_start"][0]
        assert req["job_id"] == data["job_id"] and req["session_id"] == sid and req["command"] == "build.cmd"
        assert req["timeout_s"] == 1800 and req["max_output"] == 1048576 and req["participant_id"]
        assert req["shell"] == "powershell" and req["run_as"] == "system"
        assert not [m for m in d.received if m["t"] == "exec"]
        await d.close()
    run(go())


def test_timeout_bounds_background_and_sync_unchanged(env):
    async def go():
        d, pc, sid = await setup(env)
        d.job_script = {"hold": True}
        # the daemon table is limited to 4 running jobs: free each slot by killing
        for ok in (1, 7200):
            data = await start(env, sid, args={"timeout_s": ok})
            assert data["timeout_s"] == ok
            assert [m for m in d.job_requests if m["t"] == "job_start"][-1]["timeout_s"] == ok
            k = await tool(env, "support_job_kill", {"job_id": data["job_id"]})
            assert not k["isError"], k["text"]
        n_before = len([m for m in d.job_requests if m["t"] == "job_start"])
        for bad in (7201, 0, -5):
            r = await bg(env, sid, args={"timeout_s": bad})
            assert r["isError"], bad
        assert len([m for m in d.job_requests if m["t"] == "job_start"]) == n_before  # rejected before reaching the PC
        # sync exec: 600 ok, 601 rejected
        r = await tool(env, "support_exec", {"session_id": sid, "command": "whoami", "timeout_s": 600})
        assert not r["isError"], r["text"]
        r = await tool(env, "support_exec", {"session_id": sid, "command": "whoami", "timeout_s": 601})
        assert r["isError"]
        await d.close()
    run(go())


def test_background_keeps_exec_guards(env):
    async def go():
        d, pc, sid = await setup(env)
        n = len(d.job_requests)
        r = await bg(env, sid, command='powershell -Command "$x=1; $x"')  # nested powershell refusal
        assert r["isError"]
        r = await bg(env, sid, command="x" * 8001)
        assert r["isError"]
        r = await bg(env, sid, command="")
        assert r["isError"]
        assert len(d.job_requests) == n
        await d.close()
    run(go())


def test_manual_place_cannot_start_or_kill(env):
    async def go():
        d, pc, sid = await setup(env, kind="manual")
        r = await bg(env, sid)
        assert r["isError"] and not d.job_requests
        await d.close()
    run(go())


def test_daemon_without_jobs_feature_is_unsupported(env):
    async def go():
        d, pc, sid = await setup(env, features=["exec", "screen", "input", "files", "clipboard", "multi_operator"])
        r = await bg(env, sid)
        assert r["isError"] and "unsupported" in r["text"].lower() and "background" in r["text"].lower()
        assert not [m for m in d.job_requests if m["t"] == "job_start"]
        # sync exec still works
        r = await tool(env, "support_exec", {"session_id": sid, "command": "whoami"})
        assert not r["isError"], r["text"]
        await d.close()
    run(go())


def test_fifth_running_job_is_busy_and_slot_frees_on_finish(env):
    async def go():
        d, pc, sid = await setup(env)
        d.job_script = {"hold": True}
        jobs = [await start(env, sid) for _ in range(4)]
        r = await bg(env, sid)
        assert r["isError"] and ("busy" in r["text"].lower() or "too many" in r["text"].lower())
        assert len([m for m in d.job_requests if m["t"] == "job_start"]) <= 5
        k = await tool(env, "support_job_kill", {"job_id": jobs[0]["job_id"]})
        assert not k["isError"], k["text"]
        await until(lambda: sess(env, sid) is not None and all(j.state != "running" for j in env.relay.jobs.by_id.values() if j.job_id == jobs[0]["job_id"]))
        d.job_script = {"hold": True}
        r = await bg(env, sid)
        assert not r["isError"], r["text"]
        await d.close()
    run(go())


# ---------------------------------------------------------------- status / output / list

def test_status_output_paging_and_wrapping(env):
    async def go():
        d, pc, sid = await setup(env)
        payload = "".join(f"line{i:04d}\n" for i in range(500))  # 5000 bytes
        d.job_script = {"hold": True, "stdout": payload, "stderr": "oops"}
        jid = (await start(env, sid))["job_id"]
        st = await tool(env, "support_job_status", {"job_id": jid})
        assert not st["isError"], st["text"]
        s = st["data"]
        assert s["job_id"] == jid and s["state"] == "running" and s["stdout_total"] == len(payload) and s["stderr_total"] == 4
        # page through stdout with a small page
        got, off, pages = "", 0, 0
        while pages < 100:
            o = await tool(env, "support_job_output", {"job_id": jid, "stream": "stdout", "offset": off, "max_bytes": 1000})
            assert not o["isError"], o["text"]
            o = o["data"]
            m = re.match(r'^<untrusted:support id="([^"]+)">\n(.*)\n?</untrusted:support id="\1">$', o["data"], re.S)
            assert m, o["data"][:80]
            got += m.group(2)
            assert o["offset"] == off and o["next_offset"] >= off and o["total"] == len(payload) and o["gap"] is False
            pages += 1
            if o["next_offset"] >= o["total"]:
                break
            assert o["next_offset"] > off
            off = o["next_offset"]
        assert pages == 5
        err = await tool(env, "support_job_output", {"job_id": jid, "stream": "stderr"})
        assert "oops" in err["data"]["data"] and "<untrusted:support" in err["data"]["data"]
        # default stream is stdout, default offset 0
        dflt = await tool(env, "support_job_output", {"job_id": jid})
        assert "line0000" in dflt["data"]["data"] and dflt["data"]["stream"] == "stdout"
        bad = await tool(env, "support_job_output", {"job_id": jid, "stream": "stdin"})
        assert bad["isError"]
        await d.close()
    run(go())


def test_unknown_and_foreign_job_ids_look_the_same(env):
    async def go():
        d, pc, sid = await setup(env)
        d.job_script = {"hold": True}
        jid = (await start(env, sid))["job_id"]  # Bob is not in this session
        for name in ("support_job_status", "support_job_output", "support_job_kill"):
            a = await tool(env, name, {"job_id": "j_0000000000000000"})
            b = await tool(env, name, {"job_id": jid}, user=OP_BOB)
            assert a["isError"] and b["isError"], name
            assert a["text"].replace("j_0000000000000000", "X") == b["text"].replace(jid, "X"), name
        # the resource: the same -32002 for both
        r1 = await read_resource(env, "j_0000000000000000")
        r2 = await read_resource(env, jid, user=OP_BOB)
        assert r1["error"] == r2["error"] and r1["error"]["code"] == -32002
        # Bob does not see it in resources/list nor support_job_list of the foreign session
        lst = await post(env, rpc("resources/list"), OP_BOB)
        assert jid not in json.dumps(lst.json())
        lst = await post(env, rpc("resources/list"), OP_ALICE)
        assert f"it-support://job/{jid}" in [x["uri"] for x in lst.json()["result"]["resources"]]
        r = await tool(env, "support_job_list", {"session_id": sid}, user=OP_BOB)
        assert r["isError"]
        await d.close()
    run(go())


def test_job_list_and_participants_read_but_only_owner_kills(env):
    async def go():
        d, pc, sid = await setup(env)
        b = await open_as(env, OP_BOB, pc, kind="ai", mode="ask")
        assert not b["isError"], b["text"]
        d.job_script = {"hold": True}
        j1 = (await start(env, sid))["job_id"]
        lst = await tool(env, "support_job_list", {"session_id": sid})
        assert lst["data"]["count"] == 1 and lst["data"]["jobs"][0]["job_id"] == j1
        # Bob (participant) reads everything
        assert (await tool(env, "support_job_status", {"job_id": j1}, user=OP_BOB))["data"]["state"] == "running"
        assert not (await tool(env, "support_job_output", {"job_id": j1}, user=OP_BOB))["isError"]
        assert (await tool(env, "support_job_list", {"session_id": sid}, user=OP_BOB))["data"]["count"] == 1
        assert "result" in await read_resource(env, j1, user=OP_BOB)
        # but cannot kill
        k = await tool(env, "support_job_kill", {"job_id": j1}, user=OP_BOB)
        assert k["isError"] and "not_job_owner" in k["text"]
        assert not [m for m in d.job_requests if m["t"] == "job_kill"]
        assert (await tool(env, "support_job_status", {"job_id": j1}))["data"]["state"] == "running"
        # Bob's own job is not killable by Alice
        j2 = (await start(env, sid, user=OP_BOB))["job_id"]
        k = await tool(env, "support_job_kill", {"job_id": j2})
        assert k["isError"] and "not_job_owner" in k["text"]
        k = await tool(env, "support_job_kill", {"job_id": j1})
        assert not k["isError"] and k["data"]["state"] == "killed"
        await d.close()
    run(go())


# ---------------------------------------------------------------- finish, push, journal, resource

def test_finish_pushes_to_auto_subscribed_mcp_session_and_resource_shows_final(env):
    async def go():
        d, pc, sid = await setup(env)
        mcp = await init(env)
        other = await init(env)
        s_main = await Stream(env, mcp).open()
        s_other = await Stream(env, other).open()
        try:
            d.job_script = {"hold": True, "stdout": "all good\n", "stderr": "warn\n", "exit_code": 3}
            jid = (await start(env, sid, mcp_sid=mcp))["job_id"]
            assert env.relay.mcp_push.subscribers(f"it-support://job/{jid}")  # auto-subscribed (D5)
            await asyncio.sleep(0.2)
            assert s_main.events == []  # nothing before the end
            job = [j for j in d.jobs.values()][0]
            await d._job_end(job, "exited", exit_code=3)
            evs = await s_main.wait_events(1)
            assert len(evs) >= 1
            msg = json.loads(evs[0]["data"])
            assert msg["method"] == "notifications/resources/updated" and msg["params"]["uri"] == f"it-support://job/{jid}"
            assert msg["params"]["_meta"]["it-support/event"] == "finished"
            assert "all good" not in evs[0]["data"] and "warn" not in evs[0]["data"]  # PC text never in the notification
            await asyncio.sleep(0.3)
            assert s_other.events == []  # another MCP session of the operator is not subscribed
            doc = await read_resource(env, jid)
            body = json.loads(doc["result"]["contents"][0]["text"])
            assert body["state"] == "exited" and body["exit_code"] == 3
            assert re.search(r'<untrusted:support id="[^"]+">\s*all good', body["stdout"])
            assert "warn" in body["stderr"] and body["stderr"].startswith("<untrusted:support")
            # the daemon was told to release the job after the final output fetch
            await until(lambda: [m for m in d.job_requests if m["t"] == "job_release"])
            # and the result stays readable from the relay afterwards
            o = await tool(env, "support_job_output", {"job_id": jid})
            assert "all good" in o["data"]["data"]
            st = await tool(env, "support_job_status", {"job_id": jid})
            assert st["data"]["state"] == "exited" and st["data"]["exit_code"] == 3
        finally:
            await s_main.close()
            await s_other.close()
        await d.close()
    run(go())


def test_timed_out_and_killed_events_are_published_with_their_names(env, monkeypatch):
    # above the 30 s event wait: the relay's own "killed" must not stand in for a lost PC event
    monkeypatch.setattr("it_support.jobs.KILL_GRACE_S", 120.0)

    async def go():
        d, pc, sid = await setup(env)
        mcp = await init(env)
        s = await Stream(env, mcp).open()
        try:
            d.job_script = {"delay": 0.05, "event": "timed_out"}
            j1 = (await start(env, sid, mcp_sid=mcp))["job_id"]
            evs = await s.wait_events(1)
            assert json.loads(evs[0]["data"])["params"]["_meta"]["it-support/event"] == "timed_out"
            assert (await tool(env, "support_job_status", {"job_id": j1}))["data"]["state"] == "timed_out"
            d.job_script = {"hold": True}
            j2 = (await start(env, sid, mcp_sid=mcp))["job_id"]
            k = await tool(env, "support_job_kill", {"job_id": j2})
            assert not k["isError"], k["text"]
            evs = await s.wait_events(2)
            m2 = json.loads(evs[1]["data"])
            assert m2["params"]["uri"].endswith(j2) and m2["params"]["_meta"]["it-support/event"] == "killed"
            kills = [m for m in d.job_requests if m["t"] == "job_kill"]
            assert kills and kills[0]["job_id"] == j2 and kills[0]["reason"]
        finally:
            await s.close()
        await d.close()
    run(go())


def test_journal_start_before_job_start_and_end_with_sha256(env):
    async def go():
        d, pc, sid = await setup(env)
        big = ("é" * 3000) + "tail\n"  # > 2 KiB of utf-8
        err = "bad things\n"
        d.job_script = {"delay": 0.05, "stdout": big, "stderr": err, "exit_code": 0}
        jid = (await start(env, sid, command="make all"))["job_id"]
        await until(lambda: any("phase=end" in ln and jid in ln for ln in env.journal().splitlines()))
        lines = env.journal().splitlines()
        start_l = [ln for ln in lines if "AI_EXEC" in ln and "phase=start" in ln and jid in ln]
        assert len(start_l) == 1 and "background=true" in start_l[0] and "timeout_s=1800" in start_l[0] and "command=make all" in start_l[0]
        end_l = [ln for ln in lines if "AI_EXEC" in ln and "phase=end" in ln and jid in ln]
        assert len(end_l) == 1
        e = end_l[0]
        assert "state=exited" in e and "exit_code=0" in e and "duration_ms=" in e and "truncated=" in e
        assert f"stdout_sha256={hashlib.sha256(big.encode()).hexdigest()}" in e
        assert f"stderr_sha256={hashlib.sha256(err.encode()).hexdigest()}" in e
        assert "stdout_head=" in e and len(e) < 2048 + 700  # the head is capped at 2 KiB
        assert big not in e
        await d.close()
    run(go())


def test_journal_start_is_written_before_the_daemon_sees_job_start(env):
    async def go():
        d, pc, sid = await setup(env)
        seen = {}
        orig = d._job_start

        async def spy(m):
            seen["journal"] = env.journal()
            await orig(m)
        d._job_start = spy
        d.job_script = {"hold": True}
        jid = (await start(env, sid))["job_id"]
        assert f"phase=start background=true job_id={jid}" in seen["journal"]
        await d.close()
    run(go())


def test_kill_is_journaled_with_actor_and_reason(env):
    async def go():
        d, pc, sid = await setup(env)
        d.job_script = {"hold": True}
        jid = (await start(env, sid))["job_id"]
        await tool(env, "support_job_kill", {"job_id": jid})
        await until(lambda: any("phase=end" in ln and jid in ln for ln in env.journal().splitlines()))
        k = journal_lines(env, "JOB_KILL")
        assert len(k) == 1 and f"job_id={jid}" in k[0] and "by=" in k[0] and "reason=" in k[0]
        assert "state=killed" in [ln for ln in env.journal().splitlines() if "phase=end" in ln][0]
        # idempotent: killing a finished job is not an error and sends nothing new that matters
        again = await tool(env, "support_job_kill", {"job_id": jid})
        assert not again["isError"] and again["data"]["state"] == "killed"
        await d.close()
    run(go())


def test_large_final_output_is_fetched_whole(env):
    async def go():
        d, pc, sid = await setup(env)
        big = "0123456789abcdef" * (40 * 1024)  # 640 KiB: needs several 256 KiB pages
        d.job_script = {"delay": 0.05, "stdout": big}
        jid = (await start(env, sid))["job_id"]
        await until(lambda: any("phase=end" in ln and jid in ln for ln in env.journal().splitlines()))
        e = [ln for ln in env.journal().splitlines() if "phase=end" in ln][0]
        assert f"stdout_sha256={hashlib.sha256(big.encode()).hexdigest()}" in e
        reads = [m for m in d.job_requests if m["t"] == "job_output"]
        assert len(reads) >= 3 and all(m["max_bytes"] <= 262144 for m in reads)
        await until(lambda: any(m["t"] == "job_release" for m in d.job_requests))
        await d.close()
    run(go())


def test_late_or_unknown_job_event_is_ignored(env):
    async def go():
        d, pc, sid = await setup(env)
        await d.send({"t": "job_event", "session_id": sid, "job_id": "j_ffffffffffffffff", "seq": 1, "event": "exited", "exit_code": 0,
                      "duration_ms": 1, "stdout_total": 0, "stderr_total": 0, "truncated": False, "at": 1})
        await d.send({"t": "job_event", "session_id": "s_nope", "job_id": "j_eeeeeeeeeeeeeeee", "seq": 1, "event": "killed",
                      "duration_ms": 1, "stdout_total": 0, "stderr_total": 0, "truncated": False, "at": 1})
        await asyncio.sleep(0.3)
        r = await tool(env, "support_job_list", {"session_id": sid})
        assert not r["isError"] and r["data"]["count"] == 0
        assert not d.closed.is_set()
        await d.close()
    run(go())


# ---------------------------------------------------------------- session lifetime (D1, D2)

def test_session_close_ends_jobs_and_publishes_killed_and_status_survives(env):
    async def go():
        d, pc, sid = await setup(env)
        mcp = await init(env)
        s = await Stream(env, mcp).open()
        try:
            d.job_script = {"hold": True, "stdout": "partial\n"}
            jid = (await start(env, sid, mcp_sid=mcp))["job_id"]
            r = await tool(env, "support_session_close", {"session_id": sid, "kill_jobs": True})
            assert not r["isError"], r["text"]
            evs = await s.wait_events(1)
            assert json.loads(evs[0]["data"])["params"]["_meta"]["it-support/event"] == "killed"
            st = await tool(env, "support_job_status", {"job_id": jid})
            assert not st["isError"], st["text"]  # the job outlives the session in the registry (1 h retention)
            assert st["data"]["state"] in ("killed", "lost")
            assert st["data"]["end_reason"]
            doc = await read_resource(env, jid)
            assert "result" in doc
            assert any("JOB_END" in ln and jid in ln or ("phase=end" in ln and jid in ln) for ln in env.journal().splitlines())
        finally:
            await s.close()
        await d.close()
    run(go())


def test_daemon_session_end_marks_jobs_not_running(env):
    async def go():
        d, pc, sid = await setup(env)
        d.job_script = {"hold": True}
        jid = (await start(env, sid))["job_id"]
        await d.end_session("client_abort")
        await until(lambda: env.relay.sessions.get(sid) is None or sess(env, sid).state != "active", 8)
        st = await tool(env, "support_job_status", {"job_id": jid})
        assert not st["isError"] and st["data"]["state"] != "running"
        await d.close()
    run(go())


def test_a_manual_place_still_reads_the_jobs_of_its_session(env):
    async def go():
        d, pc, sid = await setup(env)
        b = await open_as(env, OP_BOB, pc, kind="manual", mode="ask")
        assert not b["isError"], b["text"]
        d.job_script = {"hold": True}
        jid = (await start(env, sid))["job_id"]
        st = await tool(env, "support_job_status", {"job_id": jid}, user=OP_BOB)
        assert not st["isError"] and st["data"]["state"] == "running", st["text"]
        out = await tool(env, "support_job_output", {"job_id": jid}, user=OP_BOB)
        assert not out["isError"], out["text"]
        lst = await tool(env, "support_job_list", {"session_id": sid}, user=OP_BOB)
        assert not lst["isError"] and lst["data"]["count"] == 1, lst["text"]
        await d.close()
    run(go())


def test_owner_ai_place_leaving_kills_only_its_jobs(env):
    async def go():
        d, pc, sid = await setup(env, kind="manual")  # alice manual
        a_ai = await open_as(env, OP_ALICE, pc, kind="ai", mode="ask")
        assert not a_ai["isError"], a_ai["text"]
        b = await open_as(env, OP_BOB, pc, kind="ai", mode="ask")
        assert not b["isError"], b["text"]
        d.job_script = {"hold": True}
        mcp = await init(env)
        s = await Stream(env, mcp).open()
        try:
            ja = (await start(env, sid, mcp_sid=mcp))["job_id"]
            jb = (await start(env, sid, user=OP_BOB))["job_id"]
            r = await tool(env, "support_session_close", {"session_id": sid, "kind": "ai", "kill_jobs": True})
            assert not r["isError"], r["text"]
            assert sess(env, sid).state == "active"  # others stay
            st_a = await tool(env, "support_job_status", {"job_id": ja}, user=OP_BOB)
            assert st_a["data"]["state"] == "killed" and "owner_left" in (st_a["data"]["end_reason"] or "")
            st_b = await tool(env, "support_job_status", {"job_id": jb}, user=OP_BOB)
            assert st_b["data"]["state"] == "running"
            kills = [m for m in d.job_requests if m["t"] == "job_kill"]
            assert [m["job_id"] for m in kills] == [ja] and kills[0]["reason"] == "owner_left"
            evs = await s.wait_events(1)
            assert json.loads(evs[0]["data"])["params"]["_meta"]["it-support/event"] == "killed"
        finally:
            await s.close()
        await d.close()
    run(go())


def test_running_job_keeps_idle_owner_in_the_session(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, pc, sid = await setup(env)
        d.job_script = {"hold": True}
        jid = (await start(env, sid))["job_id"]
        s = sess(env, sid)
        await env.rewind_activity(700, s.opener)  # well past idle_s with no tool call at all
        await asyncio.sleep(0.4)  # a few watchdog ticks
        assert s.state == "active" and len(s.live_participants()) == 1
        # after the job ends the normal idle clock applies again
        await tool(env, "support_job_kill", {"job_id": jid})
        await until(lambda: env.relay.jobs.get(jid).done.is_set(), 30)  # set after the owner was touched
        await env.rewind_activity(400, s.opener)
        await asyncio.sleep(0.4)
        assert s.state == "active"
        await env.rewind_activity(400, s.opener)
        await until(lambda: s.ended.is_set(), 30)
        assert s.end_reason == "idle"
        await d.close()
    run(go())


def test_control_without_job_the_idle_owner_is_dropped(env_factory):
    env = env_factory(settings={"idle_s": 1.0})

    async def go():
        d, pc, sid = await setup(env)
        await until(lambda: env.relay.sessions.get(sid) is None or sess(env, sid).state != "active", 8)
        await d.close()
    run(go())


# ---------------------------------------------------------------- long poll (orchestrator addition)

def test_wait_s_returns_on_state_change_and_on_timeout(env):
    async def go():
        d, pc, sid = await setup(env)
        d.job_script = {"hold": True}
        jid = (await start(env, sid))["job_id"]
        # wait_s=0 (default): immediate
        t0 = time.monotonic()
        r = await tool(env, "support_job_status", {"job_id": jid, "wait_s": 0})
        assert r["data"]["state"] == "running" and time.monotonic() - t0 < 0.5
        # timeout elapses with no change
        t0 = time.monotonic()
        r = await tool(env, "support_job_status", {"job_id": jid, "wait_s": 1})
        dt = time.monotonic() - t0
        assert r["data"]["state"] == "running" and 0.8 <= dt < 3.0, dt
        # state change releases the poll early
        job = d.jobs[jid]

        async def finish_later():
            await asyncio.sleep(0.5)
            await d._job_end(job, "exited", exit_code=0)
        t = asyncio.create_task(finish_later())
        t0 = time.monotonic()
        r = await tool(env, "support_job_status", {"job_id": jid, "wait_s": 30})
        dt = time.monotonic() - t0
        await t
        assert r["data"]["state"] == "exited" and r["data"]["exit_code"] == 0 and dt < 5.0, (dt, r["data"])
        # already finished: returns at once even with a long wait
        t0 = time.monotonic()
        r = await tool(env, "support_job_status", {"job_id": jid, "wait_s": 60})
        assert r["data"]["state"] == "exited" and time.monotonic() - t0 < 1.0
        await d.close()
    run(go())


def test_wait_s_bounds_and_kill_wakes_the_poll(env):
    async def go():
        d, pc, sid = await setup(env)
        d.job_script = {"hold": True}
        jid = (await start(env, sid))["job_id"]
        for bad in (-1, 121, 1000):
            assert (await tool(env, "support_job_status", {"job_id": jid, "wait_s": bad}))["isError"], bad
        poll = asyncio.create_task(tool(env, "support_job_status", {"job_id": jid, "wait_s": 120}))
        await asyncio.sleep(0.4)
        assert not poll.done()
        t0 = time.monotonic()
        await tool(env, "support_job_kill", {"job_id": jid})
        r = await asyncio.wait_for(poll, 5)
        assert r["data"]["state"] == "killed" and time.monotonic() - t0 < 3.0
        await d.close()
    run(go())


def test_wait_s_poll_is_released_by_session_end(env):
    async def go():
        d, pc, sid = await setup(env)
        d.job_script = {"hold": True}
        jid = (await start(env, sid))["job_id"]
        poll = asyncio.create_task(tool(env, "support_job_status", {"job_id": jid, "wait_s": 60}))
        await asyncio.sleep(0.4)
        await tool(env, "support_session_close", {"session_id": sid, "kill_jobs": True})
        r = await asyncio.wait_for(poll, 8)
        assert not r["isError"] and r["data"]["state"] != "running"
        await d.close()
    run(go())


# ---------------------------------------------------------------- tool surface

def test_tools_list_has_job_tools_with_annotations(env):
    async def go():
        r = await post(env, rpc("tools/list"))
        tools = {t["name"]: t for t in r.json()["result"]["tools"]}
        for n in ("support_job_status", "support_job_output", "support_job_kill", "support_job_list"):
            assert n in tools, n
        assert tools["support_job_kill"]["annotations"]["destructiveHint"] is True
        for n in ("support_job_status", "support_job_output", "support_job_list"):
            assert tools[n]["annotations"].get("readOnlyHint") is True, n
        props = tools["support_exec"]["inputSchema"]["properties"]
        assert props["background"]["type"] == "boolean"
        assert "wait_s" in tools["support_job_status"]["inputSchema"]["properties"]
        assert {"job_id", "stream", "offset", "max_bytes"} <= set(tools["support_job_output"]["inputSchema"]["properties"])
        assert "job_id" in tools["support_job_status"]["inputSchema"]["required"]
        assert "session_id" in tools["support_job_list"]["inputSchema"]["required"]
        init_r = await post(env, rpc("initialize", {"protocolVersion": "2025-03-26"}))
        ins = init_r.json()["result"].get("instructions", "")
        assert "background" in ins and "support_job_status" in ins
    run(go())


def test_background_start_works_without_any_mcp_session_header(env):
    async def go():
        d, pc, sid = await setup(env)
        d.job_script = {"delay": 0.05}
        jid = (await start(env, sid))["job_id"]  # stateless client: no auto-subscribe, no crash
        await until(lambda: any("phase=end" in ln and jid in ln for ln in env.journal().splitlines()))
        assert env.relay.mcp_push.subscribers(f"it-support://job/{jid}") == []
        await d.close()
    run(go())
