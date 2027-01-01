# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Up to 3 operators per PC (PROTOCOL.md "Several operators"): one session per PC, the 2nd and 3rd operator JOIN, the 4th is busy.
Join consent, leave, shared end causes, per-participant tokens / idle / journal names, viewer broadcasts, tool access."""
from __future__ import annotations

import asyncio
import json
import os
import re

import httpx
import pytest
import websockets

import conftest
from it_support import frames
from conftest import IDLE_CLOCK, OP_ALICE, OP_BOB, new_daemon, run
from test_viewer import Viewer, attach, ticket_of

OP_CAROL = "44444444-4444-4444-8444-444444444444"
OP_DAVE = "55555555-5555-4555-8555-555555555555"
OP_ERIN = "66666666-6666-4666-8666-666666666666"
ALICE = "Алиса Админова"


@pytest.fixture(autouse=True)
def more_members():
    extra = {OP_CAROL: "Carol", OP_DAVE: "Dave", OP_ERIN: "Erin"}
    conftest.MEMBERS.update(extra)
    yield
    for k in extra:
        conftest.MEMBERS.pop(k, None)


async def open_as(env, user, pc, **extra):
    return await env.tool("support_session_open", {"pc": pc, "purpose": "multi operator test", "kind": "manual", **extra}, user=user)


async def two(env, *, bob_kind="manual", alice_kind="manual", bob_mode="ask", **dkw):
    """A connected fake daemon, Alice's session and Bob joined to it. Returns (daemon, pc_id, alice_data, bob_data)."""
    d, pc_id = await new_daemon(env, **dkw)
    await d.connect()
    a = await open_as(env, OP_ALICE, pc_id, kind=alice_kind)
    assert not a["isError"], a["text"]
    b = await open_as(env, OP_BOB, pc_id, kind=bob_kind, mode=bob_mode)
    assert not b["isError"], b["text"]
    return d, pc_id, a["data"], b["data"]


def sess(env, sid):
    return env.relay.sessions.get(sid)


async def until(pred, timeout=30.0):
    # long on purpose: a stalled runner must not fail a test
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.03)


def journal_rows(env):
    return [ln.split(" | ", 4) for ln in env.journal().splitlines() if ln]


def names_of(data):
    return [p["name"] for p in data["participants"]]


# ------------------------------------------------------------------ join / capacity

def test_second_operator_joins_the_running_session(env):
    async def go():
        d, pc_id, a, b = await two(env)
        assert a["joined"] is False and b["joined"] is True
        assert b["session_id"] == a["session_id"]
        assert names_of(b) == [ALICE, "Bob"] and b["slots_free"] == 1 and b["consent"] == "granted"
        assert b["viewer_url"] != a["viewer_url"]
        # one daemon session, one join request carrying the joiner's own identity
        assert len([m for m in d.received if m["t"] == "session_start"]) == 1
        assert len(d.joins) == 1
        j = d.joins[0]
        assert j["session_id"] == a["session_id"] and j["operator"] == {"name": "Bob"} and j["mode"] == "ask" and j["kind"] == "manual"
        assert j["participant_id"] and j["participant_id"] != d.received[[m["t"] for m in d.received].index("session_start")]["participant_id"]
        assert [o["name"] for o in d.operators] == [ALICE, "Bob"]
        st = (await env.tool("support_session_status", {"session_id": a["session_id"]}, user=OP_BOB))["data"]
        assert st["operators"] == [ALICE, "Bob"] and st["slots_free"] == 1 and st["state"] == "active"
        pcs = (await env.tool("support_list_pcs", {}))["data"]["pcs"]
        assert pcs[0]["operators"] == [ALICE, "Bob"] and pcs[0]["slots_free"] == 1 and pcs[0]["active_session"] == a["session_id"]
        await d.close()
    run(go())


def test_third_joins_fourth_is_busy_naming_the_operators(env):
    async def go():
        d, pc_id, a, b = await two(env)
        c = await open_as(env, OP_CAROL, pc_id)
        assert not c["isError"] and c["data"]["joined"] and names_of(c["data"]) == [ALICE, "Bob", "Carol"] and c["data"]["slots_free"] == 0
        r = await open_as(env, OP_DAVE, pc_id)
        assert r["isError"] and "busy" in r["text"]
        for n in (ALICE, "Bob", "Carol"):
            assert n in r["text"], r["text"]
        assert len(d.joins) == 2  # the 4th never reached the PC
        assert len(sess(env, a["session_id"]).live_participants()) == 3
        # ... and a free place appears when one leaves
        assert not (await env.tool("support_session_close", {"session_id": b["session_id"]}, user=OP_BOB))["isError"]
        r2 = await open_as(env, OP_DAVE, pc_id)
        assert not r2["isError"] and names_of(r2["data"]) == [ALICE, "Carol", "Dave"]
        await d.close()
    run(go())


def test_concurrent_joins_never_exceed_three(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id)
        assert not a["isError"]
        res = await asyncio.gather(*(open_as(env, u, pc_id) for u in (OP_BOB, OP_CAROL, OP_DAVE, OP_ERIN)))
        ok = [r for r in res if not r["isError"]]
        busy = [r for r in res if r["isError"]]
        assert len(ok) == 2 and len(busy) == 2, [r["text"] for r in res]
        assert all("busy" in r["text"] for r in busy)
        s = sess(env, a["data"]["session_id"])
        assert len(s.live_participants()) == 3 and len(d.operators) == 3 and len(d.joins) == 2
        await d.close()
    run(go())


def test_concurrent_opens_from_idle_make_one_session(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        res = await asyncio.gather(*(open_as(env, u, pc_id) for u in (OP_ALICE, OP_BOB, OP_CAROL, OP_DAVE)))
        # whoever got there first opened it; the others joined or were told busy (join needs an ACTIVE session) - never a 2nd session
        assert len([m for m in d.received if m["t"] == "session_start"]) == 1
        ids = {r["data"]["session_id"] for r in res if not r["isError"]}
        assert len(ids) == 1
        assert len(sess(env, ids.pop()).live_participants()) <= 3
        assert all("busy" in r["text"] for r in res if r["isError"])
        await d.close()
    run(go())


def test_old_daemon_without_multi_operator_stays_busy(env):
    async def go():
        d, pc_id = await new_daemon(env, features=["exec", "screen", "input", "files", "clipboard"])
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id)
        assert not a["isError"] and a["data"]["slots_free"] == 0 and a["data"]["joined"] is False
        r = await open_as(env, OP_BOB, pc_id)
        assert r["isError"] and "busy" in r["text"] and ALICE in r["text"]
        assert d.joins == []
        pcs = (await env.tool("support_list_pcs", {}))["data"]["pcs"]
        assert pcs[0]["slots_free"] == 0
        await d.close()
    run(go())


def test_join_refused_by_the_daemon_as_busy_is_busy(env):
    """The daemon's own busy answer reaches the operator as busy and frees the place."""
    async def go():
        d, pc_id = await new_daemon(env, join_consent="busy")
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id)
        r = await open_as(env, OP_BOB, pc_id)
        assert r["isError"] and "busy" in r["text"]
        assert len(sess(env, a["data"]["session_id"]).live_participants()) == 1
        await d.close()
    run(go())


# ------------------------------------------------------------------ join consent

def test_ask_joiner_gets_its_own_prompt_no_prompt_joiner_none(env):
    async def go():
        d, pc_id, a, b = await two(env, bob_mode="ask")
        assert d.joins[0]["mode"] == "ask" and b["consent"] == "granted"
        c = await open_as(env, OP_CAROL, pc_id, mode="no_prompt")
        assert not c["isError"] and c["data"]["consent"] == "not_required"
        assert d.joins[1]["mode"] == "no_prompt" and d.joins[1]["operator"] == {"name": "Carol"}
        j = env.journal()
        assert re.search(r"Bob \| CONSENT \| result=granted pid=p_", j)
        assert re.search(r"Carol \| CONSENT \| result=not_required pid=p_", j)
        await d.close()
    run(go())


@pytest.mark.parametrize("answer,expect,state,code", [
    ("denied", "denied", "refused", "denied"), ("no_user", "nobody is logged on", "failed", "no_user"),
    ("timeout_err", "did not answer", "timed_out", "timeout"), ("helper_failed", "failed to start", "failed", "helper_failed"),
    ("helper_blocked", "blocked", "failed", "helper_blocked")])
def test_refused_joiner_only_is_refused_and_the_session_goes_on(env, answer, expect, state, code):
    async def go():
        d, pc_id = await new_daemon(env, join_consent=answer)
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="ai")
        sid = a["data"]["session_id"]
        r = await open_as(env, OP_BOB, pc_id)
        assert r["isError"] and (expect in r["text"].lower() or expect in r["text"]), r["text"]
        s = sess(env, sid)
        assert s.state == "active" and [p.name for p in s.live_participants()] == [ALICE]
        assert d.session_id == sid and not d.stopped_by_relay
        assert not (await env.tool("support_clipboard_get", {"session_id": sid}))["isError"]  # Alice carries on
        # Bob is not in: status tells how his request ended and nothing else; no access, no link
        st = await env.tool("support_session_status", {"session_id": sid}, user=OP_BOB)
        assert not st["isError"] and set(st["data"]) == {"session_id", "pc", "state", "error"}, st["text"]
        assert st["data"]["state"] == state and st["data"]["error"].startswith(f"{code}: "), st["text"]
        for tool in ("support_session_link", "support_clipboard_get"):
            x = await env.tool(tool, {"session_id": sid}, user=OP_BOB)
            assert x["isError"] and "not_a_participant" in x["text"]
        assert sess(env, sid).slots_free() == 2
        assert re.search(r"Bob \| CONSENT \| result=", env.journal())
        await d.close()
    run(go())


def test_joiner_consent_timeout_refuses_only_the_joiner(env):
    async def go():
        d, pc_id = await new_daemon(env, join_consent="timeout")  # the PC never answers the join
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id)
        sid = a["data"]["session_id"]
        r = await open_as(env, OP_BOB, pc_id)
        assert r["isError"] and "no answer" in r["text"]
        s = sess(env, sid)
        assert s.state == "active" and len(s.live_participants()) == 1
        await d.wait_for(lambda: d.leaves, 3)  # the PC is told to drop the half-added name
        assert d.leaves[0]["participant_id"] == d.joins[0]["participant_id"] and d.leaves[0]["session_id"] == sid
        await d.close()
    run(go())


@pytest.mark.parametrize("answer", ["omit", "not_required", "bogus"])
def test_ask_joiner_without_explicit_grant_is_denied(env, answer):
    async def go():
        d, pc_id = await new_daemon(env, join_consent=answer)
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id)
        sid = a["data"]["session_id"]
        r = await open_as(env, OP_BOB, pc_id)
        assert r["isError"] and ("denied" in r["text"].lower() or "refused" in r["text"]), r["text"]
        assert sess(env, sid).state == "active" and len(sess(env, sid).live_participants()) == 1
        assert "reason=no_explicit_grant" in env.journal()
        await d.close()
    run(go())


def test_same_operator_reopening_gets_a_fresh_link_not_a_new_slot(env):
    async def go():
        d, pc_id, a, b = await two(env)
        again = await open_as(env, OP_BOB, pc_id)
        assert not again["isError"] and again["data"]["joined"] is False and again["data"]["session_id"] == a["session_id"]
        assert again["data"]["viewer_url"] != b["viewer_url"]
        assert names_of(again["data"]) == [ALICE, "Bob"] and again["data"]["slots_free"] == 1
        assert len(d.joins) == 1 and len(sess(env, a["session_id"]).live_participants()) == 2
        # Alice too; and the fresh link attaches as the same participant
        again_a = await open_as(env, OP_ALICE, pc_id)
        assert again_a["data"]["joined"] is False and len(d.joins) == 1
        v = await attach(env, ticket_of(again["data"]))
        await v.wait(lambda: v.of("attached"))
        pid_bob = [p.pid for p in sess(env, a["session_id"]).live_participants() if p.name == "Bob"][0]
        assert v.of("attached")[0]["participant_id"] == pid_bob and v.of("attached")[0]["operator"] == "Bob"
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ leave / end

def test_leave_relabels_and_the_last_leave_ends_the_session(env):
    async def go():
        d, pc_id, a, b = await two(env, alice_kind="ai")
        sid = a["session_id"]
        pid_bob = d.joins[0]["participant_id"]
        r = await env.tool("support_session_close", {"session_id": sid}, user=OP_BOB)
        assert not r["isError"] and r["data"]["ended"] is False and r["data"]["operators_left"] == [ALICE]
        await d.wait_for(lambda: d.leaves, 3)
        assert d.leaves[0]["participant_id"] == pid_bob and d.leaves[0]["reason"] == "operator_close"
        assert [o["name"] for o in d.operators] == [ALICE]
        assert not d.stopped_by_relay and d.session_id == sid
        st = (await env.tool("support_session_status", {"session_id": sid}))["data"]
        assert st["state"] == "active" and st["operators"] == [ALICE] and st["slots_free"] == 2
        assert not (await env.tool("support_clipboard_get", {"session_id": sid}))["isError"]
        # Bob is out: his link is gone, he can come back as a new participant
        x = await env.tool("support_session_link", {"session_id": sid}, user=OP_BOB)
        assert x["isError"] and "not_a_participant" in x["text"]
        back = await open_as(env, OP_BOB, pc_id)
        assert back["data"]["joined"] is True and back["data"]["session_id"] == sid
        # the last one out ends it
        await env.tool("support_session_close", {"session_id": sid}, user=OP_BOB)
        end = await env.tool("support_session_close", {"session_id": sid})
        assert end["data"]["ended"] is True and end["data"]["end_reason"] == "operator_close" and end["data"]["operators_left"] == []
        await d.wait_for(lambda: d.stopped_by_relay, 3)
        assert d.stopped_by_relay[0]["reason"] == "operator_close"
        rows = journal_rows(env)
        assert [r[3] for r in rows].count("PARTICIPANT_LEAVE") == 2 and rows[-1][3] == "SESSION_END" and rows[-1][2] == ALICE
        await d.close()
    run(go())


def test_opener_may_leave_first_the_session_goes_on(env):
    async def go():
        d, pc_id, a, b = await two(env, bob_kind="ai")
        sid = a["session_id"]
        r = await env.tool("support_session_close", {"session_id": sid})
        assert r["data"]["ended"] is False and r["data"]["operators_left"] == ["Bob"]
        s = sess(env, sid)
        assert s.state == "active"
        assert not (await env.tool("support_clipboard_get", {"session_id": sid}, user=OP_BOB))["isError"]
        await d.close()
    run(go())


def test_pc_abort_ends_everybody(env):
    async def go():
        d, pc_id, a, b = await two(env)
        c = await open_as(env, OP_CAROL, pc_id)
        sid = a["session_id"]
        va = await attach(env, ticket_of(a))
        vb = await attach(env, ticket_of(b))
        await va.wait(lambda: va.of("attached")); await vb.wait(lambda: vb.of("attached"))
        await d.end_session("client_abort")
        for v in (va, vb):
            await v.wait(lambda v=v: any(m["state"] == "ended" for m in v.of("state")))
            assert [m for m in v.of("state") if m["state"] == "ended"][0]["reason"] == "client_abort"
        await until(lambda: pc_id not in env.relay.sessions.by_pc)
        s = sess(env, sid)
        assert s.end_reason == "client_abort" and not s.live_participants()
        for user in (OP_ALICE, OP_BOB, OP_CAROL):
            x = await env.tool("support_exec", {"session_id": sid, "command": "x"}, user=user)
            assert x["isError"] and ("session_ended" in x["text"] or "manual_session" in x["text"]), x["text"]
            st = await env.tool("support_session_status", {"session_id": sid}, user=user)
            assert st["data"]["state"] == "ended" and st["data"]["end_reason"] == "client_abort"
        assert env.journal().count("SESSION_END") == 1 and "by=daemon reason=client_abort" in env.journal()
        assert d.stopped_by_relay == []
        # the PC is free again for one new session
        n = await open_as(env, OP_DAVE, pc_id)
        assert not n["isError"] and n["data"]["joined"] is False and n["data"]["session_id"] != sid
        await d.close()
    run(go())


def test_tunnel_loss_ends_everybody(env):
    async def go():
        d, pc_id, a, b = await two(env)
        sid = a["session_id"]
        await d.close()
        await until(lambda: pc_id not in env.relay.sessions.by_pc)
        s = sess(env, sid)
        assert s.end_reason == "tunnel_lost" and all(p.state == "left" for p in s.participants.values())
        assert "by=relay reason=tunnel_lost" in env.journal() and env.journal().count("SESSION_END") == 1
        for user in (OP_ALICE, OP_BOB):
            st = await env.tool("support_session_status", {"session_id": sid}, user=user)
            assert st["data"]["state"] == "ended"
    run(go())


def test_max_duration_ends_everybody(env_factory):
    env = env_factory(settings={"max_session_s": 2.0, "idle_s": 60.0})

    async def go():
        d, pc_id, a, b = await two(env)
        sid = a["session_id"]
        await until(lambda: sess(env, sid).state == "ended", 8)
        s = sess(env, sid)
        assert s.end_reason == "max_duration" and not s.live_participants()
        await until(lambda: "by=relay reason=max_duration" in env.journal(), 8)  # the line follows the state
        await d.wait_for(lambda: d.stopped_by_relay, 3)
        assert d.stopped_by_relay[0]["reason"] == "max_duration"
        await d.close()
    run(go())


def test_no_live_place_is_visible_once_the_session_reads_as_ended(env):
    """The state is written before the slow cleanup (DB rows, viewers); a reader on another thread that sees "ended" must find no live place.
    Deterministic: the first store write after the state flips is the observation point."""
    async def go():
        d, pc_id, a, b = await two(env)
        s = sess(env, a["session_id"])
        seen = []
        store = env.relay.store
        orig = store.session_update

        def spy(sid, **kw):
            if kw.get("state") == "ended":
                seen.append((s.state, [p.live for p in s.participants.values()]))
            return orig(sid, **kw)

        store.session_update = spy
        try:
            await env.on_relay_loop(lambda: env.relay.sessions.end(s, "relay", "test_end"))
        finally:
            store.session_update = orig
        assert seen == [("ended", [False, False])]
        await d.close()
    run(go())


def test_idle_makes_only_that_participant_leave(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, pc_id, a, b = await two(env, alice_kind="ai")
        sid = a["session_id"]
        pid_bob = d.joins[0]["participant_id"]
        s = sess(env, sid)
        places = {p.name: p for p in s.live_participants()}
        alice, bob = places[ALICE], places["Bob"]
        # Alice keeps working, Bob does nothing; one 400 s step is under idle_s, two with no call between them are over it
        for _ in range(3):
            await env.rewind_activity(400, alice, bob)
            await asyncio.sleep(0.4)  # a few watchdog ticks
            assert s.state == "active" and alice.live
            assert not (await env.tool("support_clipboard_get", {"session_id": sid}))["isError"]
        await d.wait_for(lambda: d.leaves, 30)
        assert s.state == "active" and [p.name for p in s.live_participants()] == [ALICE]
        assert d.leaves[0]["participant_id"] == pid_bob and d.leaves[0]["reason"] == "idle" and not d.stopped_by_relay
        assert re.search(r"Bob \| PARTICIPANT_LEAVE \| pid=\S+ by=relay reason=idle", env.journal())
        x = await env.tool("support_session_status", {"session_id": sid}, user=OP_BOB)
        assert x["isError"] and "not_a_participant" in x["text"]
        # then Alice idles out too: the last one leaving ends the session
        await env.rewind_activity(700, alice)
        await until(lambda: s.ended.is_set(), 30)
        assert sess(env, sid).end_reason == "idle"
        await d.close()
    run(go())


# ------------------------------------------------------------------ journal

def test_journal_lines_carry_each_actors_name(env):
    async def go():
        d, pc_id, a, b = await two(env, alice_kind="ai", bob_kind="ai")
        sid = a["session_id"]
        assert not (await env.tool("support_exec", {"session_id": sid, "command": "whoami"}, user=OP_BOB))["isError"]
        assert not (await env.tool("support_clipboard_set", {"session_id": sid, "text": "x"}))["isError"]
        assert not (await env.tool("support_clipboard_get", {"session_id": sid}, user=OP_BOB))["isError"]
        await env.tool("support_session_close", {"session_id": sid}, user=OP_BOB)
        await env.tool("support_session_close", {"session_id": sid})
        rows = journal_rows(env)
        by = [(r[2], r[3]) for r in rows]
        assert by[0] == (ALICE, "SESSION_OPEN")
        assert (ALICE, "CONSENT") in by and ("Bob", "CONSENT") in by
        assert ("Bob", "PARTICIPANT_JOIN") in by
        assert ("Bob", "AI_EXEC") in by and (ALICE, "AI_EXEC") not in by
        assert (ALICE, "CLIP_SET") in by and ("Bob", "CLIP_SET") not in by
        assert ("Bob", "CLIP_GET") in by and (ALICE, "CLIP_GET") not in by
        assert ("Bob", "PARTICIPANT_LEAVE") in by
        assert by[-1] == (ALICE, "SESSION_END")
        assert all(r[1] == sid for r in rows)
        join = next(r for r in rows if r[3] == "PARTICIPANT_JOIN")
        assert "kind=ai" in join[4] and "mode=ask" in join[4]
        await d.close()
    run(go())


# ------------------------------------------------------------------ viewers

def test_all_participants_receive_tiles_and_may_send_input(env):
    async def go():
        d, pc_id, a, b = await two(env)
        c = await open_as(env, OP_CAROL, pc_id)
        vs = [await attach(env, ticket_of(x)) for x in (a, b, c["data"])]
        for v in vs:
            await v.wait(lambda v=v: v.of("attached") and v.tiles, 8)
        # a tile reaches each viewer unchanged
        await d.wait_for(lambda: d.frames_sent >= 3, 5)
        for v in vs:
            await v.wait(lambda v=v: [x for x in v.tiles if frames.decode_tile(x).seq != 0])
        for code, v in zip(("KeyA", "KeyB", "KeyC"), vs):
            await v.send({"t": "input", "ev": [{"k": "key", "code": code, "down": True}]})
        await d.wait_for(lambda: len(d.inputs) >= 3)
        assert sorted(e["code"] for e in d.inputs) == ["KeyA", "KeyB", "KeyC"]
        # the cursor goes to everybody
        await d.send({"t": "cursor", "session_id": a["session_id"], "x": 5, "y": 6})
        for v in vs:
            await v.wait(lambda v=v: v.of("cursor"))
        for v in vs:
            await v.ws.close()
        await d.close()
    run(go())


def test_participants_message_is_broadcast_on_join_and_leave(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = (await open_as(env, OP_ALICE, pc_id))["data"]
        va = await attach(env, ticket_of(a))
        await va.wait(lambda: va.of("attached"))
        att = va.of("attached")[0]
        assert [p["name"] for p in att["participants"]] == [ALICE] and att["participant_id"] and att["operator"] == ALICE
        b = (await open_as(env, OP_BOB, pc_id, kind="ai"))["data"]
        await va.wait(lambda: va.of("participants"))
        msg = va.of("participants")[-1]
        assert [(p["name"], p["kind"]) for p in msg["list"]] == [(ALICE, "manual"), ("Bob", "ai")]
        assert all(set(p) == {"pid", "name", "kind"} for p in msg["list"])  # nothing but who is connected
        n = len(va.of("participants"))
        c = await open_as(env, OP_CAROL, pc_id)
        await va.wait(lambda: len(va.of("participants")) > n)
        assert [p["name"] for p in va.of("participants")[-1]["list"]] == [ALICE, "Bob", "Carol"]
        n = len(va.of("participants"))
        await env.tool("support_session_close", {"session_id": a["session_id"]}, user=OP_CAROL)
        await va.wait(lambda: len(va.of("participants")) > n)
        assert [p["name"] for p in va.of("participants")[-1]["list"]] == [ALICE, "Bob"]
        # a human opening Bob's AI link gets Bob's OWN manual place (a third place; the AI place stays)
        n = len(va.of("participants"))
        vb = await attach(env, ticket_of(b))
        await vb.wait(lambda: vb.of("attached"))
        att_b = vb.of("attached")[0]
        assert att_b["operator"] == "Bob" and att_b["kind"] == "manual" and att_b["participant_id"] != att["participant_id"]
        assert [(p["name"], p["kind"]) for p in att_b["participants"]] == [(ALICE, "manual"), ("Bob", "ai"), ("Bob", "manual")]
        await va.wait(lambda: len(va.of("participants")) > n)
        await va.ws.close(); await vb.ws.close()
        await d.close()
    run(go())


def test_viewer_end_is_a_leave(env):
    async def go():
        d, pc_id, a, b = await two(env)
        sid = a["session_id"]
        va = await attach(env, ticket_of(a))
        vb = await attach(env, ticket_of(b))
        await va.wait(lambda: va.of("attached")); await vb.wait(lambda: vb.of("attached"))
        await vb.send({"t": "end"})
        await vb.wait(lambda: any(m["state"] == "ended" for m in vb.of("state")))  # Bob's own viewer is closed
        await vb.wait(lambda: vb.closed.is_set())
        await va.wait(lambda: va.of("participants") and [p["name"] for p in va.of("participants")[-1]["list"]] == [ALICE])
        s = sess(env, sid)
        assert s.state == "active" and [p.name for p in s.live_participants()] == [ALICE]
        assert not [m for m in va.of("state") if m["state"] == "ended"]
        await d.wait_for(lambda: d.leaves, 3)
        assert d.leaves[0]["reason"] == "operator_close" and not d.stopped_by_relay
        # Alice's viewer ending is the last leave: the session ends
        await va.send({"t": "end"})
        await va.wait(lambda: va.closed.is_set())
        await d.wait_for(lambda: d.stopped_by_relay, 3)
        assert sess(env, sid).end_reason == "operator_close"
        await d.close()
    run(go())


def test_ticket_and_resume_token_name_one_participant(env):
    async def go():
        d, pc_id, a, b = await two(env)
        sid = a["session_id"]
        va = await attach(env, ticket_of(a))
        vb = await attach(env, ticket_of(b))
        await va.wait(lambda: va.of("attached")); await vb.wait(lambda: vb.of("attached"))
        ta, tb = va.of("attached")[0], vb.of("attached")[0]
        assert ta["resume_token"] != tb["resume_token"] and ta["operator"] == ALICE and tb["operator"] == "Bob"
        await vb.ws.close()
        ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
        await ws.send(json.dumps({"t": "resume", "resume_token": tb["resume_token"]}))
        r = Viewer(ws)
        await r.wait(lambda: r.of("attached"))
        got = r.of("attached")[0]
        assert got["operator"] == "Bob" and got["participant_id"] == tb["participant_id"] and got["resume_token"] == tb["resume_token"]
        # what Bob's resumed viewer does is journaled as Bob, never as Alice
        await r.send({"t": "clip_send", "text": "from bob"})
        await d.wait_for(lambda: d.clipboard == "from bob")
        assert re.search(r"Bob \| CLIP_SET \| length=8", env.journal()) and not re.search(rf"{ALICE} \| CLIP_SET", env.journal())
        # once Bob left, his token is dead (it never turns into Alice's)
        await env.tool("support_session_close", {"session_id": sid}, user=OP_BOB)
        await r.wait(lambda: r.closed.is_set())
        ws2 = await websockets.connect(f"{env.ws_base}/viewer/ws")
        await ws2.send(json.dumps({"t": "resume", "resume_token": tb["resume_token"]}))
        v2 = Viewer(ws2)
        await v2.wait(lambda: v2.closed.is_set())
        assert ws2.close_code == 4401
        await va.ws.close()
        await d.close()
    run(go())


def test_one_participants_download_cannot_be_fetched_by_another(env):
    async def go():
        d, pc_id, a, b = await two(env)
        va = await attach(env, ticket_of(a))
        vb = await attach(env, ticket_of(b))
        await va.wait(lambda: va.of("attached")); await vb.wait(lambda: vb.of("attached"))
        tok_a, tok_b = va.of("attached")[0]["resume_token"], vb.of("attached")[0]["resume_token"]
        blob_a, blob_b = os.urandom(5000), os.urandom(7000)
        d.files["C:\\a.bin"], d.files["C:\\b.bin"] = blob_a, blob_b
        await va.send({"t": "file_get", "path": "C:\\a.bin"})
        await va.wait(lambda: va.of("file_ready"))
        await vb.send({"t": "file_get", "path": "C:\\b.bin"})
        await vb.wait(lambda: vb.of("file_ready"))
        ta, tb = va.of("file_ready")[0]["transfer_id"], vb.of("file_ready")[0]["transfer_id"]
        async with httpx.AsyncClient() as c:
            # Bob's token on Alice's transfer (and the other way round): not found, and nothing is consumed
            assert (await c.get(f"{env.base}/viewer/download/{ta}", headers={"X-Support-Resume": tok_b})).status_code == 404
            assert (await c.get(f"{env.base}/viewer/download/{tb}", headers={"X-Support-Resume": tok_a})).status_code == 404
            ok_a = await c.get(f"{env.base}/viewer/download/{ta}", headers={"X-Support-Resume": tok_a})
            ok_b = await c.get(f"{env.base}/viewer/download/{tb}", headers={"X-Support-Resume": tok_b})
            assert ok_a.status_code == 200 and ok_a.content == blob_a
            assert ok_b.status_code == 200 and ok_b.content == blob_b
        # a leaver's pending download goes with them
        await va.send({"t": "file_get", "path": "C:\\a.bin"})
        await va.wait(lambda: len(va.of("file_ready")) == 2)
        t2 = va.of("file_ready")[1]["transfer_id"]
        await env.tool("support_session_close", {"session_id": a["session_id"]})
        async with httpx.AsyncClient() as c:
            assert (await c.get(f"{env.base}/viewer/download/{t2}", headers={"X-Support-Resume": tok_a})).status_code == 404
            assert (await c.get(f"{env.base}/viewer/download/{t2}", headers={"X-Support-Resume": tok_b})).status_code == 404
        assert not list((env.settings.data_dir / "transfers").glob("*.bin"))
        await vb.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ tool access / AI + manual

SESSION_TOOLS = [
    ("support_session_status", {}), ("support_session_link", {}), ("support_session_close", {}),
    ("support_exec", {"command": "whoami"}), ("support_screenshot", {}), ("support_click", {"x": 1, "y": 1}),
    ("support_type", {"text": "x"}), ("support_keys", {"keys": "ctrl+c"}), ("support_scroll", {"x": 1, "y": 1, "dy": 1}),
    ("support_file_list", {"path": "C:\\"}), ("support_file_pull", {"path": "C:\\data\\report.txt"}),
    ("support_clipboard_get", {}), ("support_clipboard_set", {"text": "x"}),
    ("support_steps", {"steps": [{"do": "keys", "keys": "ctrl+c"}]}),
    ("support_indicator_place", {"corner": "top_left"}),
]


def test_tools_refuse_a_non_participant(env):
    async def go():
        d, pc_id, a, b = await two(env, alice_kind="ai", bob_kind="ai")
        sid = a["session_id"]
        for user in (OP_CAROL, OP_ERIN):  # members of the server, but not connected to this session
            for tool, args in SESSION_TOOLS:
                r = await env.tool(tool, {"session_id": sid, **args}, user=user)
                assert r["isError"] and "not_a_participant" in r["text"], (tool, r["text"])
        assert not any(m["t"] in ("exec", "clip_get", "clip_set", "file_list", "screenshot", "indicator_place") for m in d.received)
        assert not d.leaves and len(sess(env, sid).live_participants()) == 2 and sess(env, sid).state == "active"
        # a refused stranger cannot close the session by calling close
        assert sess(env, sid).state == "active"
        # an unknown id is still unknown_session
        r = await env.tool("support_session_status", {"session_id": "s_nope"}, user=OP_CAROL)
        assert r["isError"] and "unknown_session" in r["text"]
        await d.close()
    run(go())


def test_ai_participant_acts_while_a_manual_one_is_connected(env):
    async def go():
        d, pc_id, a, b = await two(env, alice_kind="manual", bob_kind="ai")
        sid = a["session_id"]
        va = await attach(env, ticket_of(a))
        await va.wait(lambda: va.of("attached") and va.tiles)
        # Bob (AI) drives
        r = await env.tool("support_exec", {"session_id": sid, "command": "whoami"}, user=OP_BOB)
        assert not r["isError"], r["text"]
        assert d.last_exec["command"] == "whoami"
        assert not (await env.tool("support_click", {"session_id": sid, "x": 10, "y": 12}, user=OP_BOB))["isError"]
        assert not (await env.tool("support_type", {"session_id": sid, "text": "hello"}, user=OP_BOB))["isError"]
        assert not (await env.tool("support_keys", {"session_id": sid, "keys": "ctrl+c"}, user=OP_BOB))["isError"]
        await d.wait_for(lambda: len(d.inputs) >= 3)
        # Alice's place is kind=manual: she cannot use the AI-only tools (the indicator says a person drives)
        for tool, args in (("support_exec", {"command": "x"}), ("support_click", {"x": 1, "y": 1}), ("support_type", {"text": "x"})):
            x = await env.tool(tool, {"session_id": sid, **args})
            assert x["isError"] and "manual_session" in x["text"], (tool, x["text"])
        # the AI's own work is its own activity; the manual viewer is still attached and sees tiles
        assert sess(env, sid).state == "active" and len(sess(env, sid).viewers) == 1
        n = len(va.tiles)
        await va.wait(lambda: len(va.tiles) > n, 5)
        ex = [ln for ln in journal_rows(env) if ln[3] == "AI_EXEC"]
        assert ex and all(r[2] == "Bob" for r in ex)
        await va.ws.close()
        await d.close()
    run(go())


def test_stream_rate_is_full_while_a_manual_participant_is_connected(env):
    async def go():
        d, pc_id, a, b = await two(env, alice_kind="manual", bob_kind="ai")
        s = sess(env, a["session_id"])
        va = await attach(env, ticket_of(a))
        await va.wait(lambda: va.of("attached"))
        assert s.fps == 15
        await env.tool("support_session_close", {"session_id": a["session_id"]})  # Alice (the manual one) leaves
        assert [p.kind for p in s.live_participants()] == ["ai"]
        assert s.fps in (2, 5)  # AI only: a slower stream is enough
        await d.close()
    run(go())


# ------------------------------------------------------------------ a joiner is admitted only after consent

JOINING_TOOLS = [
    ("support_session_link", {}), ("support_clipboard_get", {}), ("support_screenshot", {}), ("support_file_list", {"path": "desktop"}),
    ("support_exec", {"command": "hostname"}),
]


def test_a_joiner_waiting_for_consent_cannot_use_the_session(env):
    async def go():
        d, pc_id = await new_daemon(env, join_consent="timeout")  # the PC user never answers the join prompt
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id)
        sid = a["data"]["session_id"]
        pending = asyncio.create_task(open_as(env, OP_BOB, pc_id, kind="ai"))
        await until(lambda: d.joins)
        s = sess(env, sid)
        assert [p.state for p in s.live_participants()] == ["active", "joining"]
        for tool, extra in JOINING_TOOLS:
            r = await env.tool(tool, {"session_id": sid, **extra}, user=OP_BOB)
            assert r["isError"] and "not_active" in r["text"], (tool, r["text"])
        assert not any(m["t"] in ("exec", "clip_get", "screenshot") for m in d.received)
        assert not env.relay.sessions.tickets or all(pid != s.live_participants()[1].pid for _, pid, _ in env.relay.sessions.tickets.values())
        # status is read-only and fine; the half-admitted one is told of its request only, never of the session
        st = await env.tool("support_session_status", {"session_id": sid}, user=OP_BOB)
        assert not st["isError"] and set(st["data"]) == {"session_id", "pc", "state", "asking"}, st["text"]
        assert st["data"]["state"] == "pending" and st["data"]["asking"] is True
        # closing cancels the pending join and the PC is told
        c = await env.tool("support_session_close", {"session_id": sid}, user=OP_BOB)
        assert not c["isError"] and not c["data"]["ended"]
        await d.wait_for(lambda: d.leaves, 3)
        assert s.state == "active" and [p.name for p in s.live_participants()] == [ALICE]
        r = await pending
        assert r["isError"] and "withdrawn" in r["text"], r["text"]
        await d.close()
    run(go())


def test_consent_is_required_for_resume_and_ticket_of_a_joining_participant(env):
    async def go():
        d, pc_id = await new_daemon(env, join_consent="timeout")
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id)
        pending = asyncio.create_task(open_as(env, OP_BOB, pc_id))
        await until(lambda: d.joins)
        s = sess(env, a["data"]["session_id"])
        joiner = s.live_participants()[1]

        async def probe():
            mgr = env.relay.sessions
            t = mgr.mint_ticket(s, joiner)
            return mgr.consume_ticket(t), mgr.by_resume(joiner.resume_token)
        got = await env.on_relay_loop(probe)
        assert got == (None, None)
        await pending
        await d.close()
    run(go())


def test_cancelled_join_tells_the_pc_to_drop_the_operator(env):
    async def go():
        from it_support.auth import Operator
        d, pc_id = await new_daemon(env, join_consent="timeout")
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id)
        sid = a["data"]["session_id"]
        env.token_for(OP_BOB)  # creates the operator: the join below does not come through a tool, and the watchdog drops an unknown one

        async def cancelled_open():
            t = asyncio.create_task(env.relay.sessions.open_participant(
                Operator(OP_BOB, "Bob"), env.relay.store.pc(pc_id), "cancel test", "ask", "manual"))
            for _ in range(100):
                await asyncio.sleep(0.02)
                if len(sess(env, sid).live_participants()) == 2:
                    break
            t.cancel()
            try:
                await t
            except asyncio.CancelledError:
                pass
        await env.on_relay_loop(cancelled_open)
        assert [p.left_reason for p in sess(env, sid).participants.values() if p.operator.user_id == OP_BOB] == ["join_failed"]  # the cancel, no revocation
        await d.wait_for(lambda: d.leaves)  # not left on the PC holding one of its three places
        assert d.leaves[0]["participant_id"] == d.joins[0]["participant_id"]
        assert len(sess(env, sid).live_participants()) == 1 and sess(env, sid).slots_free() == 2
        await d.close()
    run(go())


# ------------------------------------------------------------------ one operator, two places: a manual one and an AI one

def test_same_operator_manual_then_ai_joins(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual")
        assert not a["isError"], a["text"]
        sid = a["data"]["session_id"]
        va = await attach(env, ticket_of(a["data"]))
        await va.wait(lambda: va.of("attached") and va.tiles)
        r = await open_as(env, OP_ALICE, pc_id, kind="ai")  # the same operator, the other kind: a second place
        assert not r["isError"], r["text"]
        b = r["data"]
        assert b["joined"] is True and b["participant_kind"] == "ai" and b["session_id"] == sid
        assert [p["kind"] for p in b["participants"]] == ["manual", "ai"] and names_of(b) == [ALICE, ALICE]
        assert b["slots_free"] == 1 and b["consent"] == "granted"
        assert b["viewer_url"] != a["data"]["viewer_url"]
        # the PC user was asked again (a join prompt in ask mode) and told the new place's own identity
        assert len(d.joins) == 1 and d.joins[0]["kind"] == "ai" and d.joins[0]["mode"] == "ask" and d.joins[0]["operator"] == {"name": ALICE}
        assert [o["kind"] for o in d.operators] == ["manual", "ai"]
        s = sess(env, sid)
        manual, ai = s.participant_for(OP_ALICE, "manual"), s.participant_for(OP_ALICE, "ai")
        assert manual and ai and manual.pid != ai.pid and manual.resume_token != ai.resume_token
        assert len(s.places_for(OP_ALICE)) == 2
        assert any(ln[3] == "PARTICIPANT_JOIN" and "kind=ai" in ln[4] for ln in journal_rows(env))
        # exec works from MCP (it acts as the AI place) while the manual viewer stays attached
        x = await env.tool("support_exec", {"session_id": sid, "command": "whoami"})
        assert not x["isError"], x["text"]
        assert d.last_exec["command"] == "whoami"
        ex = [ln for ln in journal_rows(env) if ln[3] == "AI_EXEC"]
        assert ex and all(ln[2] == ALICE for ln in ex)
        assert len(s.viewers) == 1 and s.state == "active"
        n = len(va.tiles)
        await va.wait(lambda: len(va.tiles) > n, 5)
        # status names both places
        st = (await env.tool("support_session_status", {"session_id": sid}))["data"]
        assert st["you"] == {"manual": manual.pid, "ai": ai.pid}
        # another operator has no `you` entries of Alice's
        await va.ws.close()
        await d.close()
    run(go())


def test_same_operator_ai_then_manual_joins_and_acts_as_ai(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="ai")
        sid = a["data"]["session_id"]
        r = await open_as(env, OP_ALICE, pc_id, kind="manual")
        assert not r["isError"] and r["data"]["joined"] is True and r["data"]["participant_kind"] == "manual"
        assert not (await env.tool("support_exec", {"session_id": sid, "command": "hostname"}))["isError"]
        await d.close()
    run(go())


def test_reopening_the_same_kind_gives_a_fresh_link_not_a_new_place(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual")
        b = await open_as(env, OP_ALICE, pc_id, kind="ai")
        assert not b["isError"]
        for kind, first in (("manual", a), ("ai", b)):
            again = await open_as(env, OP_ALICE, pc_id, kind=kind)
            assert not again["isError"] and again["data"]["joined"] is False and again["data"]["participant_kind"] == kind
            assert again["data"]["viewer_url"] != first["data"]["viewer_url"]
        assert len(d.joins) == 1 and len(sess(env, a["data"]["session_id"]).live_participants()) == 2
        await d.close()
    run(go())


def test_two_places_count_against_the_three_and_a_fourth_is_busy(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual")
        assert not (await open_as(env, OP_ALICE, pc_id, kind="ai"))["isError"]
        bob = await open_as(env, OP_BOB, pc_id, kind="manual")
        assert not bob["isError"] and bob["data"]["slots_free"] == 0
        # Alice 2 + Bob 1 = 3: Bob's second place and everybody else are busy
        r = await open_as(env, OP_BOB, pc_id, kind="ai")
        assert r["isError"] and "busy" in r["text"], r["text"]
        r = await open_as(env, OP_CAROL, pc_id)
        assert r["isError"] and "busy" in r["text"]
        assert len(d.joins) == 2 and len(sess(env, a["data"]["session_id"]).live_participants()) == 3
        await d.close()
    run(go())


def test_concurrent_opens_of_both_kinds_reserve_places(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual")
        assert not a["isError"]
        res = await asyncio.gather(open_as(env, OP_BOB, pc_id, kind="manual"), open_as(env, OP_BOB, pc_id, kind="ai"),
                                   open_as(env, OP_CAROL, pc_id, kind="manual"))
        assert sum(1 for r in res if not r["isError"]) >= 2
        assert len(sess(env, a["data"]["session_id"]).live_participants()) <= 3
        for r in res:
            assert not r["isError"] or "busy" in r["text"], r["text"]
        await d.close()
    run(go())


def test_link_and_close_without_kind_are_ambiguous_when_both_places_are_held(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual")
        sid = a["data"]["session_id"]
        assert not (await open_as(env, OP_ALICE, pc_id, kind="ai"))["isError"]
        for tool in ("support_session_link", "support_session_close"):
            r = await env.tool(tool, {"session_id": sid})
            assert r["isError"] and "ambiguous_place" in r["text"] and "pass kind" in r["text"], (tool, r["text"])
        assert sess(env, sid).state == "active" and len(sess(env, sid).live_participants()) == 2
        lm = await env.tool("support_session_link", {"session_id": sid, "kind": "manual"})
        la = await env.tool("support_session_link", {"session_id": sid, "kind": "ai"})
        assert not lm["isError"] and not la["isError"] and lm["data"]["viewer_url"] != la["data"]["viewer_url"]
        bad = await env.tool("support_session_link", {"session_id": sid, "kind": "robot"})
        assert bad["isError"] and "invalid_arguments: kind: must be one of: manual, ai" in bad["text"], bad["text"]
        # close kind=ai keeps the manual place and the session
        c = await env.tool("support_session_close", {"session_id": sid, "kind": "ai"})
        assert not c["isError"] and c["data"]["ended"] is False and c["data"]["operators_left"] == [ALICE]
        s = sess(env, sid)
        assert s.state == "active" and [p.kind for p in s.live_participants()] == ["manual"]
        await d.wait_for(lambda: d.leaves, 3)
        assert d.leaves[0]["participant_id"] == d.joins[0]["participant_id"]
        # now she holds one place: kind may be omitted, the AI tools are refused (her place is manual)
        x = await env.tool("support_exec", {"session_id": sid, "command": "x"})
        assert x["isError"] and "manual_session" in x["text"]
        assert not (await env.tool("support_session_link", {"session_id": sid}))["isError"]
        # a kind she does not hold
        r = await env.tool("support_session_link", {"session_id": sid, "kind": "ai"})
        assert r["isError"] and "not_a_participant" in r["text"]
        # closing the last place ends the session
        last = await env.tool("support_session_close", {"session_id": sid})
        assert not last["isError"] and last["data"]["ended"] is True
        await d.close()
    run(go())


def test_closing_the_manual_place_keeps_the_ai_place_acting(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual")
        sid = a["data"]["session_id"]
        assert not (await open_as(env, OP_ALICE, pc_id, kind="ai"))["isError"]
        c = await env.tool("support_session_close", {"session_id": sid, "kind": "manual"})
        assert not c["isError"] and c["data"]["ended"] is False
        assert not (await env.tool("support_exec", {"session_id": sid, "command": "whoami"}))["isError"]
        assert (await env.tool("support_session_status", {"session_id": sid}))["data"]["you"].keys() == {"ai"}
        await d.close()
    run(go())


def test_second_kind_on_an_old_daemon_without_multi_operator_is_busy(env):
    async def go():
        d, pc_id = await new_daemon(env, features=["exec", "screen", "input", "files", "clipboard"])
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual")
        assert not a["isError"]
        r = await open_as(env, OP_ALICE, pc_id, kind="ai")
        assert r["isError"] and "busy" in r["text"], r["text"]
        assert d.joins == [] and len(sess(env, a["data"]["session_id"]).live_participants()) == 1
        await d.close()
    run(go())


def test_denied_second_place_leaves_the_first_one_alone(env):
    async def go():
        d, pc_id = await new_daemon(env, join_consent="denied")
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual")
        r = await open_as(env, OP_ALICE, pc_id, kind="ai")
        assert r["isError"]
        s = sess(env, a["data"]["session_id"])
        assert s.state == "active" and [p.kind for p in s.live_participants()] == ["manual"]
        await d.close()
    run(go())


def test_pending_second_place_answers_a_repeat_open_as_pending_and_is_not_acted_as(env):
    async def go():
        d, pc_id = await new_daemon(env, join_consent="timeout")  # the PC user never answers
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual")
        sid = a["data"]["session_id"]
        pending = asyncio.create_task(open_as(env, OP_ALICE, pc_id, kind="ai"))
        await until(lambda: d.joins)
        r = await open_as(env, OP_ALICE, pc_id, kind="ai")
        assert not r["isError"] and set(r["data"]) == {"session_id", "pc", "state", "asking"}, r["text"]
        assert r["data"]["session_id"] == sid and r["data"]["state"] == "pending" and len(d.joins) == 1
        # AI tools are refused: the caller still acts as its admitted manual place (never as the half-admitted AI one)
        x = await env.tool("support_exec", {"session_id": sid, "command": "hostname"})
        assert x["isError"] and "manual_session" in x["text"], x["text"]
        assert not any(m["t"] == "exec" for m in d.received)
        # the joining AI place cannot be linked (not admitted) but close kind=ai cancels it
        r = await env.tool("support_session_link", {"session_id": sid, "kind": "ai"})
        assert r["isError"] and "not_active" in r["text"]
        c = await env.tool("support_session_close", {"session_id": sid, "kind": "ai"})
        assert not c["isError"] and not c["data"]["ended"]
        assert (await pending)["isError"]
        assert [p.kind for p in sess(env, sid).live_participants()] == ["manual"]
        await d.close()
    run(go())


def test_ended_session_answers_for_any_place_the_operator_had(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual")
        sid = a["data"]["session_id"]
        assert not (await open_as(env, OP_ALICE, pc_id, kind="ai"))["isError"]
        await env.on_relay_loop(lambda: env.relay.sessions.end(sess(env, sid), "relay", "test_end"))
        st = await env.tool("support_session_status", {"session_id": sid})
        assert not st["isError"] and st["data"]["state"] == "ended" and set(st["data"]["you"]) == {"manual", "ai"}
        lk = await env.tool("support_session_link", {"session_id": sid})
        assert lk["isError"] and "session_ended" in lk["text"]  # not ambiguous_place: nothing is live
        cl = await env.tool("support_session_close", {"session_id": sid})
        assert not cl["isError"] and cl["data"]["ended"] is True
        await d.close()
    run(go())


def test_revoked_credential_drops_both_places(env):
    async def go():
        d, pc_id, a, b = await two(env)
        sid = a["session_id"]
        assert not (await open_as(env, OP_ALICE, pc_id, kind="ai"))["isError"]
        s = sess(env, sid)
        assert len(s.places_for(OP_ALICE)) == 2
        real = env.relay.auth.credential_live
        env.relay.auth.credential_live = lambda uid, cred: uid != OP_ALICE and real(uid, cred)

        async def sweep():
            await env.relay.sessions._drop_revoked(s)
        try:
            await env.on_relay_loop(sweep)
        finally:
            env.relay.auth.credential_live = real
        assert s.places_for(OP_ALICE) == [] and [p.name for p in s.live_participants()] == ["Bob"] and s.state == "active"
        await d.close()
    run(go())


# ------------------------------------------------------------------ session-level lines never name a departed opener

def test_session_level_fields_name_a_present_operator_after_the_opener_left(env):
    async def go():
        d, pc_id, a, b = await two(env)
        sid = a["session_id"]
        assert not (await env.tool("support_session_close", {"session_id": sid}))["isError"]  # Alice (the opener) leaves
        st = (await env.tool("support_session_status", {"session_id": sid}, user=OP_BOB))["data"]
        assert st["operator"] == "Bob" and st["kind"] == "manual"
        s = sess(env, sid)

        async def relay_line():
            s.log("TEST_LINE", "written by the relay")
        await env.on_relay_loop(relay_line)
        assert re.search(r"Bob \| TEST_LINE", env.journal()) and not re.search(rf"{ALICE} \| TEST_LINE", env.journal())
        await d.close()
    run(go())


# ------------------------------------------------------------------ setting require_consent

def test_require_consent_refuses_a_no_prompt_join_and_a_no_prompt_reopen(env_factory):
    env = env_factory(settings={"require_consent": True})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id, kind="manual")
        assert not a["isError"], a["text"]
        sid = a["data"]["session_id"]

        async def refuse(user, **extra):
            r = await open_as(env, user, pc_id, mode="no_prompt", **extra)
            assert r["isError"] and "consent_required:" in r["text"], r["text"]
            assert sess(env, sid).state == "active"

        await refuse(OP_BOB)  # another operator
        assert d.joins == [] and [p.name for p in sess(env, sid).live_participants()] == [ALICE]
        b = await open_as(env, OP_BOB, pc_id, mode="ask")
        assert not b["isError"], b["text"]
        assert b["data"]["joined"] is True and b["data"]["consent"] == "granted"
        assert [j["mode"] for j in d.joins] == ["ask"]
        await refuse(OP_ALICE, kind="manual")  # the place she already holds: one rule, no special case
        again = await open_as(env, OP_ALICE, pc_id, kind="manual", mode="ask")
        assert not again["isError"], again["text"]
        assert again["data"]["joined"] is False and again["data"]["session_id"] == sid
        await refuse(OP_ALICE, kind="ai")  # a second place of the same operator
        assert len(d.joins) == 1 and len(sess(env, sid).live_participants()) == 2
        await d.close()
    run(go())
