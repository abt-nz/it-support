# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Parallel support sessions on one PC, one per Windows user (feature `multi_session`), relay side end to end: the real relay on uvicorn,
the fake daemon playing the installed service of a multi-user PC. Written from the spec (PROTOCOL.md "Parallel
sessions"): a session for user B opens while A's runs; the same user joins; an untargeted open joins the only session and is refused with
target_required when several run; tiles are routed by (tunnel, stream) and never leak across sessions; monitors, jobs, end and idle are per
session; without the flag everything is as before (busy_other_user, no stream)."""
from __future__ import annotations

import asyncio
import json
import threading

import httpx
import pytest

import conftest
from conftest import IDLE_CLOCK, OP_ALICE, OP_BOB, new_daemon, run
from fake_daemon import DEFAULT_FEATURES
from it_support import frames
from test_quick import launch as quick_launch, live_session, qenv  # noqa: F401  (qenv is a fixture)
from test_target_user_spec import U, open_for, open_ok, pc_entry, refused, sid, until, users_in
from test_viewer import ticket_of
from test_viewer_link_reuse import attach, first_open, starts

MULTI = DEFAULT_FEATURES + ["target_user", "multi_session"]
OLD = DEFAULT_FEATURES + ["target_user"]
REQ_MULTI = DEFAULT_FEATURES + ["support_requests", "target_user", "multi_session"]
ALICE = "Алиса Админова"

UA = U(2, 1001, "EXAMPLE\\a")
UB = U(3, 1002, "EXAMPLE\\b")
UC = U(4, 1003, "EXAMPLE\\c")
USERS = [UA, UB]


@pytest.fixture(autouse=True)
def more_members():
    yield


async def mdaemon(env, users=USERS, *, features=None, **kw):
    d, pc_id = await new_daemon(env, features=features or MULTI, win_users=users, **kw)
    await d.connect()
    return d, pc_id


async def two(env, *, kind="manual", **dkw):
    """A multi_session daemon with users A (ws2) and B (ws3) and a running session for each: (d, pc_id, data_a, data_b)."""
    d, pc_id = await mdaemon(env, **dkw)
    a = await open_ok(env, pc_id, user="EXAMPLE\\a", kind=kind)
    b = await open_ok(env, pc_id, user="EXAMPLE\\b", kind=kind)
    return d, pc_id, a, b


def code_of(r):
    assert r["isError"], r
    text = r["text"].removeprefix("Tool Access Error: ")
    return text.split(":", 1)[0]


async def status(env, session_id, user=OP_ALICE):
    r = await env.tool("support_session_status", {"session_id": session_id}, user=user)
    assert not r["isError"], r["text"]
    return r["data"]


def tiles_with(viewer, seq):
    return [t for t in viewer.tiles if frames.decode_tile(t).seq == seq]


def recorder_of(session_id):
    mine = [r for r in conftest.FakeRecorder.instances if r.path.stem == session_id]
    assert len(mine) == 1, [str(r.path) for r in conftest.FakeRecorder.instances]
    return mine[0]


# ------------------------------------------------------------------ opening in parallel

def test_a_session_for_user_b_opens_while_a_runs_with_distinct_streams_and_targets(env):
    async def go():
        d, pc_id, a, b = await two(env)
        assert a["session_id"] != b["session_id"] and a["joined"] is False and b["joined"] is False
        assert len(starts(d)) == 2
        s1, s2 = starts(d)
        assert (s1["session_id"], s2["session_id"]) == (a["session_id"], b["session_id"])
        assert (s1["stream"], s2["stream"]) == (1, 2)
        assert s1["target"] == {"sid": sid(1001), "win_session": 2} and s2["target"] == {"sid": sid(1002), "win_session": 3}
        assert a["target"]["win_session"] == 2 and a["target"]["sid"] == sid(1001)
        assert b["target"]["win_session"] == 3 and b["target"]["sid"] == sid(1002)
        assert (await status(env, a["session_id"]))["state"] == "active" and (await status(env, b["session_id"]))["state"] == "active"
        assert d.stopped_by_relay == [] and d.joins == []
        await d.close()
    run(go())


def test_the_same_user_joins_the_running_session_and_only_that_one_is_asked(env):
    async def go():
        d, pc_id, a, b = await two(env)
        j = await open_ok(env, pc_id, OP_BOB, user="EXAMPLE\\a")
        assert j["joined"] is True and j["session_id"] == a["session_id"]
        assert len(d.joins) == 1 and d.joins[0]["session_id"] == a["session_id"] and len(starts(d)) == 2
        assert (await status(env, a["session_id"]))["operators"] == [ALICE, "Bob"]
        assert (await status(env, b["session_id"]))["operators"] == [ALICE]
        jb = await open_ok(env, pc_id, OP_BOB, win_session=3)
        assert jb["joined"] is True and jb["session_id"] == b["session_id"] and d.joins[-1]["session_id"] == b["session_id"]
        await d.close()
    run(go())


def test_untargeted_open_with_one_running_session_joins_it(env):
    async def go():
        d, pc_id = await mdaemon(env)
        a = await open_ok(env, pc_id, user="EXAMPLE\\b")
        j = await open_ok(env, pc_id, OP_BOB)
        assert j["joined"] is True and j["session_id"] == a["session_id"]
        assert j["target"]["win_session"] == 3 and len(starts(d)) == 1
        await d.close()
    run(go())


def test_untargeted_open_with_several_running_is_target_required_listing_sessions_and_users(env):
    async def go():
        d, pc_id, a, b = await two(env)
        quiet = lambda: [m["t"] for m in d.received if m["t"] not in ("screen_ack", "screen_config", "ping")]  # noqa: E731  (the live stream and the tunnel heartbeat keep talking)
        before = quiet()
        text = refused(await open_for(env, pc_id, OP_BOB), "target_required")
        assert "sessions=" in text and "users=" in text
        raw = text.split("sessions=", 1)[1].rsplit(" users=", 1)[0]
        listed = json.loads(raw)
        assert sorted(s["session_id"] for s in listed) == sorted([a["session_id"], b["session_id"]])
        by = {s["session_id"]: s for s in listed}
        assert by[a["session_id"]]["login"] == "EXAMPLE\\a" and by[a["session_id"]]["win_session"] == 2 and by[a["session_id"]]["sid"] == sid(1001)
        assert by[b["session_id"]]["login"] == "EXAMPLE\\b" and by[b["session_id"]]["operators"] == [ALICE]
        assert {u["login"] for u in users_in(text)} == {"EXAMPLE\\a", "EXAMPLE\\b"}
        await asyncio.sleep(0.2)
        assert quiet() == before  # nothing was sent to the PC
        assert d.joins == [] and len(starts(d)) == 2
        # the same refusal for a repeat by an operator who already holds a place
        refused(await open_for(env, pc_id, OP_ALICE), "target_required")
        await d.close()
    run(go())


def test_user_b_after_a_ended_opens_a_session_and_a_user_can_be_reopened_beside_b(env):
    async def go():
        d, pc_id, a, b = await two(env)
        await d.end_session("client_abort", a["session_id"])
        await until(lambda: env.relay.sessions.get(a["session_id"]).state == "ended")
        a2 = await open_ok(env, pc_id, user="EXAMPLE\\a")
        assert a2["joined"] is False and a2["session_id"] not in (a["session_id"], b["session_id"])
        assert starts(d)[-1]["target"]["win_session"] == 2
        assert (await status(env, b["session_id"]))["state"] == "active"
        await d.close()
    run(go())


def test_one_user_logged_on_twice_needs_win_session_to_open_a_second_parallel_session(env):
    async def go():
        ua2 = U(4, 1001, "EXAMPLE\\a")  # the same SID in a second Windows session
        d, pc_id = await mdaemon(env, [UA, ua2])
        a = await open_ok(env, pc_id, user="EXAMPLE\\a", win_session=2)
        # SID only / login only while W2's session runs: joins W2's
        j = await open_ok(env, pc_id, OP_BOB, user=sid(1001))
        assert j["joined"] is True and j["session_id"] == a["session_id"]
        # user + win_session=4 opens a parallel session in W4
        b = await open_ok(env, pc_id, user="EXAMPLE\\a", win_session=4)
        assert b["joined"] is False and b["session_id"] != a["session_id"]
        assert starts(d)[-1]["target"]["win_session"] == 4 and starts(d)[-1]["stream"] == 2
        await d.close()
    run(go())


def test_concurrent_opens_for_two_users_make_two_sessions_with_distinct_streams(env):
    async def go():
        d, pc_id = await mdaemon(env)
        ra, rb = await asyncio.gather(open_for(env, pc_id, OP_ALICE, user="EXAMPLE\\a"), open_for(env, pc_id, OP_BOB, user="EXAMPLE\\b"))
        assert not ra["isError"] and not rb["isError"], (ra["text"], rb["text"])
        assert ra["data"]["session_id"] != rb["data"]["session_id"]
        ss = starts(d)
        assert len(ss) == 2 and len({s["stream"] for s in ss}) == 2 and all(1 <= s["stream"] <= 255 for s in ss)
        assert {s["target"]["win_session"] for s in ss} == {2, 3}
        await d.close()
    run(go())


def test_concurrent_opens_for_two_users_pending_consent_still_get_distinct_streams(env):
    async def go():
        d, pc_id = await mdaemon(env, consent="timeout")  # the PC never answers
        ta = asyncio.create_task(open_for(env, pc_id, OP_ALICE, user="EXAMPLE\\a"))
        tb = asyncio.create_task(open_for(env, pc_id, OP_BOB, user="EXAMPLE\\b"))
        await until(lambda: len(starts(d)) == 2)
        ss = starts(d)
        assert len({s["stream"] for s in ss}) == 2 and {s["target"]["win_session"] for s in ss} == {2, 3}
        await asyncio.gather(ta, tb)
        await d.close()
    run(go())


def test_concurrent_opens_for_the_same_user_make_one_session_and_the_other_is_busy(env):
    async def go():
        d, pc_id = await mdaemon(env, consent="timeout")
        first = asyncio.create_task(open_for(env, pc_id, OP_ALICE, user="EXAMPLE\\a"))
        await until(lambda: len(starts(d)) == 1)
        second = await open_for(env, pc_id, OP_BOB, user="EXAMPLE\\a")  # the first is still pending: not started yet
        assert code_of(second) == "busy"
        assert len(starts(d)) == 1 and d.joins == []
        await first
        await d.close()
    run(go())


def test_two_simultaneous_opens_for_the_same_user_never_start_two_sessions(env):
    async def go():
        d, pc_id = await mdaemon(env)
        ra, rb = await asyncio.gather(open_for(env, pc_id, OP_ALICE, user="EXAMPLE\\a"), open_for(env, pc_id, OP_BOB, user="EXAMPLE\\a"))
        assert len(starts(d)) == 1
        oks = [r for r in (ra, rb) if not r["isError"]]
        assert oks and [r["data"]["joined"] for r in oks].count(False) == 1  # exactly one opened; the other joined it or was told busy
        assert all(code_of(r) == "busy" for r in (ra, rb) if r["isError"])
        await d.close()
    run(go())


# ------------------------------------------------------------------ refusals

def test_a_pinned_windows_session_is_refused_busy_other_user_before_anything_is_sent(env):
    async def go():
        d, pc_id = await mdaemon(env, [UB])
        d.start_target = {"win_session": 3, "sid": None, "login": None}  # the running session is pinned to ws3 but its user is unknown
        a = await open_ok(env, pc_id, mode="no_prompt")
        assert a["target"]["win_session"] == 3
        text = refused(await open_for(env, pc_id, OP_BOB, user="EXAMPLE\\b"), "busy_other_user")
        assert text
        assert len(starts(d)) == 1 and d.joins == []
        assert (await status(env, a["session_id"]))["state"] == "active"
        await d.close()
    run(go())


def test_the_session_cap_per_pc_is_busy_and_nothing_is_sent(env, monkeypatch):
    from it_support import config, sessions
    monkeypatch.setattr(config, "MAX_PC_SESSIONS", 2, raising=False)
    monkeypatch.setattr(sessions, "MAX_PC_SESSIONS", 2, raising=False)

    async def go():
        d, pc_id = await mdaemon(env, [UA, UB, UC])
        await open_ok(env, pc_id, user="EXAMPLE\\a")
        await open_ok(env, pc_id, user="EXAMPLE\\b")
        text = refused(await open_for(env, pc_id, OP_BOB, user="EXAMPLE\\c"), "busy")
        assert "2" in text
        assert len(starts(d)) == 2
        # joining a running session is not a new session: still possible at the cap
        j = await open_ok(env, pc_id, OP_BOB, user="EXAMPLE\\a")
        assert j["joined"] is True
        await d.close()
    run(go())


def test_the_daemon_refusing_a_start_with_busy_leaves_the_other_session_alone(env):
    async def go():
        d, pc_id = await mdaemon(env)
        a = await open_ok(env, pc_id, user="EXAMPLE\\a")
        d.start_error = {"error": "busy", "detail": "windows session 3 already has a support session"}
        assert code_of(await open_for(env, pc_id, OP_BOB, user="EXAMPLE\\b")) == "busy"
        assert (await status(env, a["session_id"]))["state"] == "active" and d.stopped_by_relay == []
        b = await open_ok(env, pc_id, OP_BOB, user="EXAMPLE\\b")  # and a retry works
        assert b["joined"] is False
        await d.close()
    run(go())


# ------------------------------------------------------------------ old daemon / quick PC: one session per PC

def test_without_the_flag_another_user_is_busy_other_user_and_no_stream_is_sent(env):
    async def go():
        d, pc_id = await mdaemon(env, features=OLD)
        a = await open_ok(env, pc_id, user="EXAMPLE\\a")
        text = refused(await open_for(env, pc_id, OP_BOB, user="EXAMPLE\\b"), "busy_other_user")
        assert "one session per PC" in text
        assert len(starts(d)) == 1 and "stream" not in starts(d)[0]
        j = await open_ok(env, pc_id, OP_BOB, user="EXAMPLE\\a")
        assert j["joined"] is True and j["session_id"] == a["session_id"]
        await d.close()
    run(go())


def test_without_the_flag_byte_3_zero_tiles_reach_the_single_session(env):
    async def go():
        d, pc_id = await mdaemon(env, features=OLD)
        a = await open_ok(env, pc_id, user="EXAMPLE\\a")
        v = await attach(env, ticket_of(a))
        await v.wait(lambda: v.of("attached"))
        await d.send_tile(stream=0, seq=700001)
        await v.wait(lambda: tiles_with(v, 700001))
        assert tiles_with(v, 700001)[0][3] == 0
        assert 700001 in {t.seq for t in recorder_of(a["session_id"]).tiles}
        await v.ws.close()
        await d.close()
    run(go())


def test_a_plain_single_user_pc_without_target_user_is_unchanged(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = await open_ok(env, pc_id)
        assert "stream" not in starts(d)[0] and "target" not in starts(d)[0]
        j = await open_ok(env, pc_id, OP_BOB)
        assert j["joined"] is True and j["session_id"] == a["session_id"]
        await d.close()
    run(go())


def test_quick_pc_second_operator_still_joins_and_no_stream_is_sent(qenv):
    async def go():
        d, pc_id, _ = await quick_launch(qenv)
        s = await live_session(qenv, pc_id)
        r = await qenv.tool("support_session_open", {"pc": pc_id, "purpose": "bob joins"}, user=OP_BOB)
        assert not r["isError"], r["text"]
        assert r["data"]["joined"] is True and r["data"]["session_id"] == s.id
        assert all("stream" not in m for m in starts(d)) and len(starts(d)) == 1
        await d.close()
    run(go())


def test_quick_pc_claiming_multi_session_is_still_one_session_and_no_stream(qenv):
    async def go():
        d, pc_id, _ = await quick_launch(qenv, dkw={"features": MULTI})
        s = await live_session(qenv, pc_id)
        assert all("stream" not in m for m in starts(d))
        r = await qenv.tool("support_session_open", {"pc": pc_id, "purpose": "bob joins"}, user=OP_BOB)
        assert not r["isError"], r["text"]
        assert r["data"]["joined"] is True and r["data"]["session_id"] == s.id
        await d.close()
    run(go())


# ------------------------------------------------------------------ tile routing

def test_tiles_reach_only_the_viewer_and_recorder_of_their_stream(env):
    async def go():
        d, pc_id, a, b = await two(env)
        d.stream_allowed = False
        va, vb = await attach(env, ticket_of(a)), await attach(env, ticket_of(b))
        await va.wait(lambda: va.of("attached"))
        await vb.wait(lambda: vb.of("attached"))
        sa, sb = starts(d)[0]["stream"], starts(d)[1]["stream"]
        await d.send_tile(stream=sa, seq=777001)
        await d.send_tile(stream=sb, seq=777002)
        await va.wait(lambda: tiles_with(va, 777001))
        await vb.wait(lambda: tiles_with(vb, 777002))
        await asyncio.sleep(0.3)
        assert not tiles_with(va, 777002) and not tiles_with(vb, 777001)
        # byte for byte, with the stream byte as the daemon wrote it
        assert tiles_with(va, 777001)[0][3] == sa and tiles_with(vb, 777002)[0][3] == sb
        ra, rb = recorder_of(a["session_id"]), recorder_of(b["session_id"])
        assert 777001 in {t.seq for t in ra.tiles} and 777002 not in {t.seq for t in ra.tiles}
        assert 777002 in {t.seq for t in rb.tiles} and 777001 not in {t.seq for t in rb.tiles}
        await va.ws.close()
        await vb.ws.close()
        await d.close()
    run(go())


def test_a_tile_with_an_unknown_stream_or_stream_zero_is_dropped_but_still_acked_without_a_session(env):
    async def go():
        d, pc_id, a, b = await two(env)
        d.stream_allowed = False
        va, vb = await attach(env, ticket_of(a)), await attach(env, ticket_of(b))
        await va.wait(lambda: va.of("attached"))
        await vb.wait(lambda: vb.of("attached"))
        await d.send_tile(stream=9, seq=888001)
        await d.send_tile(stream=0, seq=888002)
        await d.wait_for(lambda: {888001, 888002} <= {m["seq"] for m in d.acks_seen})
        for m in d.acks_seen:
            if m["seq"] in (888001, 888002):
                assert "session_id" not in m
        await asyncio.sleep(0.2)
        for v in (va, vb):
            assert not tiles_with(v, 888001) and not tiles_with(v, 888002)
        for sess in (a, b):
            assert not {888001, 888002} & {t.seq for t in recorder_of(sess["session_id"]).tiles}
        await va.ws.close()
        await vb.ws.close()
        await d.close()
    run(go())


def test_a_non_eof_unroutable_tile_is_not_acked_and_a_routed_eof_is_acked_with_its_session(env):
    async def go():
        d, pc_id, a, b = await two(env)
        d.stream_allowed = False
        sb = starts(d)[1]["stream"]
        await d.send_tile(stream=99, seq=888101, flags=1)  # keyframe, not end-of-frame
        await d.send_tile(stream=sb, seq=888102)  # routed, eof
        await d.wait_for(lambda: any(m["seq"] == 888102 for m in d.acks_seen))
        ack = next(m for m in d.acks_seen if m["seq"] == 888102)
        assert ack["session_id"] == b["session_id"]
        assert not any(m["seq"] == 888101 for m in d.acks_seen)
        await d.close()
    run(go())


def test_the_tiles_of_an_ended_session_are_dropped_and_never_reach_a_new_session(env):
    async def go():
        d, pc_id, a, b = await two(env)
        d.stream_allowed = False
        sa = starts(d)[0]["stream"]
        await d.end_session("client_abort", a["session_id"])
        await until(lambda: env.relay.sessions.get(a["session_id"]).state == "ended")
        c = await open_ok(env, pc_id, user="EXAMPLE\\a")
        assert starts(d)[-1]["stream"] != sa  # the number of the ended session is not handed out again at once
        vc = await attach(env, ticket_of(c))
        await vc.wait(lambda: vc.of("attached"))
        await d.send_tile(stream=sa, seq=888201)  # a late tile of the ended session
        await d.wait_for(lambda: any(m["seq"] == 888201 for m in d.acks_seen))
        assert "session_id" not in next(m for m in d.acks_seen if m["seq"] == 888201)
        await asyncio.sleep(0.2)
        assert not tiles_with(vc, 888201)
        assert 888201 not in {t.seq for t in recorder_of(c["session_id"]).tiles}
        await vc.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ monitors per session

async def click_error(env, session_id, x, y):
    """The error text of an AI click at (x, y), or None when it went through."""
    r = await env.tool("support_click", {"session_id": session_id, "x": x, "y": y})
    return r["text"] if r["isError"] else None


def test_monitors_with_a_session_id_change_only_that_session(env):
    async def go():
        d, pc_id, a, b = await two(env, kind="ai")
        small = [{"i": 0, "x": 0, "y": 0, "w": 200, "h": 100, "primary": True}]
        await d.send_monitors("s_unknown_000", [{"i": 0, "x": 0, "y": 0, "w": 111, "h": 111, "primary": True}])  # unknown: dropped
        await d.send_monitors(b["session_id"], small)
        for _ in range(100):
            if await click_error(env, b["session_id"], 300, 50):
                break
            await asyncio.sleep(0.05)
        err = await click_error(env, b["session_id"], 300, 50)
        assert err and "200x100" in err
        assert await click_error(env, a["session_id"], 300, 50) is None  # A still has the 640x360 screen of the hello
        assert await click_error(env, a["session_id"], 300, 200) is None
        # a viewer attaching later sees its own session's monitors
        va, vb = await attach(env, ticket_of(a)), await attach(env, ticket_of(b))
        await va.wait(lambda: va.of("attached"))
        await vb.wait(lambda: vb.of("attached"))
        assert va.of("attached")[0]["monitors"][0]["w"] == 640 and vb.of("attached")[0]["monitors"][0]["w"] == 200
        # the click that went through carried A's session id
        inputs = [m for m in d.received if m["t"] == "input"]
        assert inputs and all(m["session_id"] == a["session_id"] for m in inputs)
        await va.ws.close()
        await vb.ws.close()
        await d.close()
    run(go())


def test_monitors_without_a_session_id_apply_to_every_session_of_the_tunnel(env):
    async def go():
        d, pc_id, a, b = await two(env, kind="ai")
        await d.send_monitors(None, [{"i": 0, "x": 0, "y": 0, "w": 320, "h": 200, "primary": True}])
        for sess in (a, b):
            for _ in range(100):
                if await click_error(env, sess["session_id"], 400, 50):
                    break
                await asyncio.sleep(0.05)
            err = await click_error(env, sess["session_id"], 400, 50)
            assert err and "320x200" in err
        await d.close()
    run(go())


# ------------------------------------------------------------------ end isolation

def test_session_ended_by_the_daemon_for_one_session_leaves_the_other_and_its_job(env):
    async def go():
        d, pc_id, a, b = await two(env, kind="ai")
        d.job_script = {"hold": True}
        r = await env.tool("support_exec", {"session_id": b["session_id"], "command": "build.cmd", "background": True})
        assert not r["isError"], r["text"]
        jid = r["data"]["job_id"]
        await d.end_session("client_abort", a["session_id"])
        await until(lambda: env.relay.sessions.get(a["session_id"]).state == "ended")
        assert env.relay.sessions.get(a["session_id"]).end_reason == "client_abort"
        assert (await status(env, b["session_id"]))["state"] == "active"
        js = await env.tool("support_job_status", {"job_id": jid})
        assert not js["isError"] and js["data"]["state"] == "running"
        ended = [ln for ln in env.journal().splitlines() if "SESSION_END" in ln]
        assert len(ended) == 1 and a["session_id"] in ended[0] and "reason=client_abort" in ended[0]
        assert d.stopped_by_relay == []  # no stop is echoed to a PC that ended it
        x = await env.tool("support_exec", {"session_id": b["session_id"], "command": "whoami"})
        assert not x["isError"], x["text"]
        assert d.last_exec["session_id"] == b["session_id"]
        x = await env.tool("support_exec", {"session_id": a["session_id"], "command": "whoami"})
        assert x["isError"] and "session_ended" in x["text"]
        await d.close()
    run(go())


def test_closing_one_session_sends_session_stop_for_that_one_only(env):
    async def go():
        d, pc_id, a, b = await two(env)
        r = await env.tool("support_session_close", {"session_id": a["session_id"]})
        assert not r["isError"] and r["data"]["ended"] is True, r["text"]
        await d.wait_for(lambda: d.stopped_by_relay)
        await asyncio.sleep(0.2)
        assert [m["session_id"] for m in d.stopped_by_relay] == [a["session_id"]]
        assert (await status(env, b["session_id"]))["state"] == "active"
        assert env.relay.sessions.get(a["session_id"]).state == "ended"
        # B's place is still usable, and A's user can be opened again beside it
        a2 = await open_ok(env, pc_id, user="EXAMPLE\\a")
        assert a2["joined"] is False and a2["session_id"] != a["session_id"]
        await d.close()
    run(go())


def test_idle_expiry_of_one_session_does_not_touch_the_other(env_factory):
    env = env_factory(settings={**IDLE_CLOCK, "max_session_s": 3600})

    async def go():
        d, pc_id, a, b = await two(env, kind="ai")
        sa, sb = env.relay.sessions.get(a["session_id"]), env.relay.sessions.get(b["session_id"])
        for _ in range(3):  # B is used all the time, A is not; one 400 s step is under idle_s, two are over it
            await env.rewind_activity(400, sa.opener, sb.opener)
            await asyncio.sleep(0.4)  # a few watchdog ticks
            assert sb.state == "active"
            x = await env.tool("support_exec", {"session_id": b["session_id"], "command": "whoami"})
            assert not x["isError"], x["text"]
        await until(lambda: sa.ended.is_set(), 30)
        await d.wait_for(lambda: d.stopped_by_relay, 30)
        assert sa.end_reason == "idle"
        assert (await status(env, b["session_id"]))["state"] == "active"
        assert [m["session_id"] for m in d.stopped_by_relay] == [a["session_id"]]
        await d.close()
    run(go())


def test_tunnel_loss_ends_every_session_of_the_pc_each_with_its_own_journal_line(env):
    async def go():
        d, pc_id, a, b = await two(env)
        await d.close()
        for sess in (a, b):
            await until(lambda sess=sess: env.relay.sessions.get(sess["session_id"]).state == "ended")
            assert env.relay.sessions.get(sess["session_id"]).end_reason == "tunnel_lost"
        def lost():
            return [ln for ln in env.journal().splitlines() if "SESSION_END" in ln and "reason=tunnel_lost" in ln]
        await until(lambda: len(lost()) >= 2)  # a session reads as ended a moment before its line is written
        lines = lost()
        assert len(lines) == 2
        assert sum(a["session_id"] in ln for ln in lines) == 1 and sum(b["session_id"] in ln for ln in lines) == 1
        await until(lambda: not env.relay.sessions.by_pc.get(pc_id))
    run(go())


def test_tunnel_closed_with_several_sessions_frees_the_pc_before_the_first_await(env, monkeypatch):
    """_retire_replaced relies on one sleep(0) being enough for a new connection to see the PC as free: the state/map part of
    every session's end() must run before the first await, not in gather()'s child tasks (review finding)."""
    async def go():
        d, pc_id, a, b = await two(env)
        sa, sb = env.relay.sessions.get(a["session_id"]), env.relay.sessions.get(b["session_id"])
        tunnel = sa.tunnel
        monkeypatch.setattr(conftest.FakeRecorder, "stop", lambda self, timeout=10.0: __import__("time").sleep(0.3))
        task = asyncio.ensure_future(env.relay.sessions.on_tunnel_closed(tunnel, "tunnel_replaced"))
        await asyncio.sleep(0)
        assert sa.state == "ended" and sb.state == "ended"
        assert env.relay.sessions.live_for_pc(pc_id) == [] and env.relay.sessions.for_pc(pc_id) is None
        assert not tunnel.sessions and not tunnel.streams
        await task
        assert sa.ended.is_set() and sb.ended.is_set()
        await d.close()
    run(go())


def test_cancelling_the_tunnel_close_still_marks_every_session_ended(env, monkeypatch):
    release = threading.Event()

    def slow_stop(self, timeout=10.0):
        release.wait(30)
        self.stopped = True

    async def go():
        d, pc_id, a, b = await two(env)
        sa, sb = env.relay.sessions.get(a["session_id"]), env.relay.sessions.get(b["session_id"])
        monkeypatch.setattr(conftest.FakeRecorder, "stop", slow_stop)

        async def close_then_cancel():
            task = asyncio.ensure_future(env.relay.sessions.on_tunnel_closed(sa.tunnel, "tunnel_lost"))
            await asyncio.sleep(0)
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        try:
            await env.on_relay_loop(close_then_cancel)
            assert sa.state == "ended" and sb.state == "ended"
            assert not sa.ended.is_set() and not sb.ended.is_set()  # the recordings are still open
        finally:
            release.set()
        for s in (sa, sb):  # nobody waiting on s.ended hangs
            await asyncio.wait_for(env.on_relay_loop(s.ended.wait), 20)
            assert recorder_of(s.id).stopped
        await d.close()
    run(go())


def test_pc_remove_ends_every_session(env):
    async def go():
        d, pc_id, a, b = await two(env)
        r = await env.tool("support_pc_remove", {"pc": pc_id})
        assert not r["isError"], r["text"]
        for sess in (a, b):
            await until(lambda sess=sess: env.relay.sessions.get(sess["session_id"]).state == "ended")
        await d.close()
    run(go())


def test_session_tools_keep_working_per_session_id(env):
    async def go():
        d, pc_id, a, b = await two(env, kind="ai")
        for sess in (a, b):
            r = await env.tool("support_exec", {"session_id": sess["session_id"], "command": "whoami"})
            assert not r["isError"], r["text"]
            assert d.last_exec["session_id"] == sess["session_id"]
            r = await env.tool("support_clipboard_get", {"session_id": sess["session_id"]})
            assert not r["isError"], r["text"]
            assert [m for m in d.received if m["t"] == "clip_get"][-1]["session_id"] == sess["session_id"]
            r = await env.tool("support_screenshot", {"session_id": sess["session_id"]})
            assert not r["isError"], r["text"]
            assert [m for m in d.received if m["t"] == "screenshot"][-1]["session_id"] == sess["session_id"]
        await d.close()
    run(go())


def test_jobs_belong_to_their_session_and_survive_the_end_of_another(env):
    async def go():
        d, pc_id, a, b = await two(env, kind="ai")
        d.job_script = {"hold": True}
        ja = (await env.tool("support_exec", {"session_id": a["session_id"], "command": "a.cmd", "background": True}))["data"]["job_id"]
        jb = (await env.tool("support_exec", {"session_id": b["session_id"], "command": "b.cmd", "background": True}))["data"]["job_id"]
        starts_j = [m for m in d.job_requests if m["t"] == "job_start"]
        assert [m["session_id"] for m in starts_j] == [a["session_id"], b["session_id"]]
        r = await env.tool("support_session_close", {"session_id": a["session_id"], "kill_jobs": True})
        assert not r["isError"], r["text"]
        await until(lambda: env.relay.sessions.get(a["session_id"]).state == "ended")
        assert (await env.tool("support_job_status", {"job_id": jb}))["data"]["state"] == "running"
        ka = await env.tool("support_job_status", {"job_id": ja})
        assert ka["isError"] or ka["data"]["state"] != "running"
        assert all(m["job_id"] != jb for m in d.job_requests if m["t"] == "job_kill")
        await d.close()
    run(go())


# ------------------------------------------------------------------ list_pcs / healthz / requests

def test_list_pcs_shows_every_running_session_oldest_first(env):
    async def go():
        d, pc_id = await mdaemon(env)
        e = await pc_entry(env, pc_id)
        assert e["sessions"] == [] and e["active_session"] is None and e["operators"] == []
        a = await open_ok(env, pc_id, user="EXAMPLE\\a")
        b = await open_ok(env, pc_id, user="EXAMPLE\\b")
        await open_ok(env, pc_id, OP_BOB, user="EXAMPLE\\a")
        e = await pc_entry(env, pc_id)
        assert [s["session_id"] for s in e["sessions"]] == [a["session_id"], b["session_id"]]
        s1, s2 = e["sessions"]
        assert s1["session_user"]["login"] == "EXAMPLE\\a" and s1["session_user"]["win_session"] == 2 and s1["session_user"]["sid"] == sid(1001)
        assert s2["session_user"]["login"] == "EXAMPLE\\b" and s2["session_user"]["win_session"] == 3
        assert s1["operators"] == [ALICE, "Bob"] and s1["slots_free"] == 1 and s2["operators"] == [ALICE] and s2["slots_free"] == 2
        assert s1["state"] == "active" and s2["state"] == "active" and s1["created_at"] and s2["created_at"]
        assert e["active_session"] == a["session_id"]  # the oldest, as before
        assert e["session_user"]["win_session"] == 2
        async with httpx.AsyncClient() as c:
            h = (await c.get(f"{env.base}/healthz")).json()
        assert h["sessions"] == 2
        # A's session ended: B's is the only one left
        await d.end_session("client_abort", a["session_id"])
        await until(lambda: env.relay.sessions.get(a["session_id"]).state == "ended")
        e = await pc_entry(env, pc_id)
        assert [s["session_id"] for s in e["sessions"]] == [b["session_id"]] and e["active_session"] == b["session_id"]
        await d.close()
    run(go())


def test_request_read_and_reply_name_the_session_of_the_requests_own_user(env):
    async def go():
        d, pc_id = await mdaemon(env, features=REQ_MULTI)
        await until(lambda: env.relay.requests.tunnel(pc_id) is not None)
        ra = await d.request_msg(sid(1001), "printer A", login="EXAMPLE\\a", full_name="A A")
        rb = await d.request_msg(sid(1002), "printer B", login="EXAMPLE\\b", full_name="B B")
        # only A's session runs: B's request does not advertise it
        a = await open_ok(env, pc_id, user="EXAMPLE\\a")
        read_b = await env.tool("support_request_read", {"request_id": rb["request_id"]})
        assert not read_b["isError"], read_b["text"]
        assert "active_session" not in read_b["data"]
        rep_b = await env.tool("support_request_reply", {"request_id": rb["request_id"], "text": "looking"})
        assert not rep_b["isError"] and "active_session" not in rep_b["data"]
        b = await open_ok(env, pc_id, user="EXAMPLE\\b")
        for req, sess in ((ra, a), (rb, b)):
            read = await env.tool("support_request_read", {"request_id": req["request_id"]})
            assert not read["isError"], read["text"]
            assert read["data"]["active_session"] == sess["session_id"]
            rep = await env.tool("support_request_reply", {"request_id": req["request_id"], "text": "on it"})
            assert not rep["isError"], rep["text"]
            assert rep["data"]["active_session"] == sess["session_id"]
        await d.close()
    run(go())


def test_a_request_of_another_user_opens_a_parallel_session_and_a_request_of_the_running_user_joins(env):
    async def go():
        d, pc_id = await mdaemon(env, features=REQ_MULTI)
        await until(lambda: env.relay.requests.tunnel(pc_id) is not None)
        a = await open_ok(env, pc_id, user="EXAMPLE\\a")
        rb = await d.request_msg(sid(1002), "help", login="EXAMPLE\\b", full_name="B B")
        b = await open_ok(env, pc_id, OP_BOB, request_id=rb["request_id"])
        assert b["joined"] is False and b["session_id"] != a["session_id"]
        assert starts(d)[-1]["target"] == {"sid": sid(1002), "win_session": 3}
        ra = await d.request_msg(sid(1001), "me too", login="EXAMPLE\\a", full_name="A A")
        j = await open_ok(env, pc_id, OP_BOB, request_id=ra["request_id"])
        assert j["joined"] is True and j["session_id"] == a["session_id"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ reusable viewer links

def test_a_reusable_link_reopens_a_session_for_its_own_user_beside_the_other(env):
    async def go():
        d, pc_id, a, b = await two(env)
        first, secret = await first_open(env, a)
        await first.ws.close()
        await d.end_session("client_abort", a["session_id"])
        await until(lambda: env.relay.sessions.get(a["session_id"]).state == "ended")
        v = await attach(env, ticket_of(a), secret)
        await v.wait(lambda: v.of("link_ended"))
        assert len(starts(d)) == 2
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("attached"))
        new = v.of("attached")[0]
        assert new["session_id"] not in (a["session_id"], b["session_id"])
        assert len(starts(d)) == 3 and starts(d)[-1]["target"] == {"sid": sid(1001), "win_session": 2}
        assert starts(d)[-1]["stream"] not in (starts(d)[1]["stream"],)
        assert d.joins == []  # never attached to B's session
        assert (await status(env, b["session_id"]))["operators"] == [ALICE]
        await v.ws.close()
        await d.close()
    run(go())
