# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""A human who opens the viewer link of an AI place gets their OWN manual place (same operator) in that session, so the AI
leaving frees only the AI place: the viewer stays attached, the session and a quick-link PC live while the manual place lives."""
from __future__ import annotations

import asyncio
import json

import pytest
import websockets

from conftest import OP_ALICE, OP_BOB, new_daemon, run
from test_multi_operator import ALICE, OP_CAROL, more_members, open_as, sess, until  # noqa: F401  (more_members: autouse fixture)
from it_support.sessions import SessionError
from test_quick import assert_ended, launch, live_session, qenv, qenv_consent, row  # noqa: F401  (qenv, qenv_consent: fixtures)
from test_viewer import Viewer, attach, ticket_of


def live(env, sid, name=None, kind=None):
    return [p for p in sess(env, sid).live_participants() if (name is None or p.name == name) and (kind is None or p.kind == kind)]


async def watch(env, ticket) -> tuple[Viewer, dict]:
    v = await attach(env, ticket)
    await v.wait(lambda: v.of("attached"))
    return v, v.of("attached")[0]


async def close_ai(env, sid, user=OP_ALICE):
    r = await env.tool("support_session_close", {"session_id": sid, "kind": "ai"}, user=user)
    assert not r["isError"], r["text"]
    return r


def not_closed(v: Viewer):
    assert not v.closed.is_set() and not [m for m in v.of("state") if m["state"] == "ended"], v.msgs[-4:]


async def ai_open(env, pc_id, **kw):
    r = await open_as(env, OP_ALICE, pc_id, kind="ai", **kw)
    assert not r["isError"], r["text"]
    return r["data"]


# ------------------------------------------------------------------ A

def test_A_ai_link_with_a_manual_place_attaches_to_the_manual_place_and_survives_ai_close(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        m = await open_as(env, OP_ALICE, pc_id, kind="manual")
        assert not m["isError"], m["text"]
        sid = m["data"]["session_id"]
        ai = await ai_open(env, pc_id, mode="ask")
        assert ai["session_id"] == sid and len(live(env, sid, ALICE)) == 2
        manual_pid = sess(env, sid).participant_for(OP_ALICE, "manual").pid
        v, a = await watch(env, ticket_of(ai))
        assert a["kind"] == "manual" and a["participant_id"] == manual_pid
        assert sorted(p.kind for p in live(env, sid)) == ["ai", "manual"]  # no third place
        await close_ai(env, sid)
        await asyncio.sleep(0.4)
        not_closed(v)
        assert sess(env, sid).state == "active" and [p.kind for p in live(env, sid)] == ["manual"]
        assert len(sess(env, sid).viewers) == 1
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ B

def test_B_ai_is_the_only_place_human_watches_ai_close_keeps_session_until_manual_leaves(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        assert [p.kind for p in live(env, sid)] == ["ai"] and len(d.joins) == 0
        v, a = await watch(env, ticket_of(ai))
        assert a["kind"] == "manual", a                                       # own manual place, not the AI's
        await until(lambda: len(live(env, sid, ALICE, "manual")) == 1)
        assert sorted(p.kind for p in live(env, sid)) == ["ai", "manual"]
        assert len(d.joins) == 1 and d.joins[0]["kind"] == "manual" and d.joins[0]["participant_id"] == a["participant_id"]
        assert d.joins[0]["operator"] == {"name": ALICE}
        r = await close_ai(env, sid)
        assert r["data"]["ended"] is False
        await asyncio.sleep(0.4)
        not_closed(v)
        s = sess(env, sid)
        assert s.state == "active" and [p.kind for p in live(env, sid)] == ["manual"]
        assert not d.stopped_by_relay
        # later the manual place closes -> the session ends
        await v.send({"t": "end"})
        await v.wait(lambda: any(m["state"] == "ended" for m in v.of("state")))
        await until(lambda: s.state == "ended")
        await d.wait_for(lambda: d.stopped_by_relay)
        await d.close()
    run(go())


# ------------------------------------------------------------------ C

def test_C_quick_link_ai_issuer_watches_ai_close_keeps_pc_then_manual_leaves_revokes_and_kicks(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv, kind="ai", dkw={"quick": True})
        s = await live_session(qenv, pc_id)
        await until(lambda: len(qenv.notes) >= 1)
        url = qenv.notes[0]["body"]["viewer_url"]
        v, a = await watch(qenv, url.split("#k=", 1)[1])
        assert a["kind"] == "manual", a
        assert d.join_prompts == 0                                              # the PC user is not asked again
        await close_ai(qenv, s.id)
        await asyncio.sleep(0.5)
        not_closed(v)
        assert row(qenv, pc_id)["state"] == "active" and d.close_code is None and not d.closed.is_set()
        assert s.state == "active" and [p.kind for p in s.live_participants()] == ["manual"]
        await v.send({"t": "end"})
        await until(lambda: row(qenv, pc_id)["state"] == "revoked")
        await asyncio.wait_for(d.closed.wait(), 5)
        assert d.close_code == 4403
        assert_ended(qenv, pc_id)
    run(go())


# ------------------------------------------------------------------ D

def test_D1_existing_manual_place_is_reused_no_new_place_no_new_join(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        m = await open_as(env, OP_ALICE, pc_id, kind="manual")
        sid = m["data"]["session_id"]
        ai = await ai_open(env, pc_id)
        joins = len(d.joins)
        v, a = await watch(env, ticket_of(ai))
        assert a["participant_id"] == sess(env, sid).participant_for(OP_ALICE, "manual").pid
        assert len(live(env, sid)) == 2 and len(d.joins) == joins
        await v.ws.close()
        await d.close()
    run(go())


def test_D2_no_free_place_falls_back_to_the_ai_place_and_attach_does_not_fail(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        for u in (OP_BOB, OP_CAROL):
            r = await open_as(env, u, pc_id, kind="manual")
            assert not r["isError"], r["text"]
        assert len(live(env, sid)) == 3
        joins = len(d.joins)
        v, a = await watch(env, ticket_of(ai))
        assert a["kind"] == "ai" and a["participant_id"] == sess(env, sid).participant_for(OP_ALICE, "ai").pid
        assert not v.of("error") and len(live(env, sid)) == 3 and len(d.joins) == joins
        await v.ws.close()
        await d.close()
    run(go())


def test_D3_place_is_created_lazily_only_on_attach(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        await asyncio.sleep(0.3)
        assert [p.kind for p in live(env, sid)] == ["ai"] and len(d.joins) == 0
        await close_ai(env, sid)
        assert sess(env, sid).state == "ended"                                    # nobody watched: unchanged behaviour
        await d.close()
    run(go())


def test_D4_link_stays_valid_after_ai_left_and_reopen_reaches_the_manual_place(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        v, a = await watch(env, ticket_of(ai))
        secret = a["link_secret"]
        pid = a["participant_id"]
        assert a["kind"] == "manual"
        await close_ai(env, sid)
        await v.ws.close()                                                          # the human reloads the page
        ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
        await ws.send(json.dumps({"t": "attach", "ticket": ticket_of(ai), "link_secret": secret}))
        v2 = Viewer(ws)
        await v2.wait(lambda: v2.of("attached") or v2.of("error"))
        assert not v2.of("error"), v2.of("error")
        b = v2.of("attached")[0]
        assert b["kind"] == "manual" and b["participant_id"] == pid and b["session_id"] == sid
        assert sess(env, sid).state == "active"
        await v2.ws.close()
        await d.close()
    run(go())


def test_D5_manual_link_behaves_as_before(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        m = await open_as(env, OP_ALICE, pc_id, kind="manual")
        sid = m["data"]["session_id"]
        await ai_open(env, pc_id)
        v, a = await watch(env, ticket_of(m["data"]))
        assert a["kind"] == "manual" and a["participant_id"] == sess(env, sid).participant_for(OP_ALICE, "manual").pid
        assert len(live(env, sid)) == 2 and len(d.joins) == 1
        # closing the manual place (explicit close) still ends its viewer and revokes its link
        r = await env.tool("support_session_close", {"session_id": sid, "kind": "manual"})
        assert not r["isError"], r["text"]
        await v.wait(lambda: v.closed.is_set())
        assert [m_["reason"] for m_ in v.of("state") if m_["state"] == "ended"] == ["operator_close"]
        await d.close()
    run(go())


def test_D7_two_browsers_on_one_ai_link_share_one_manual_place(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        v1, a1 = await watch(env, ticket_of(ai))                                   # first open issues the link secret
        ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)  # the second browser reopens with it
        await ws.send(json.dumps({"t": "attach", "ticket": ticket_of(ai), "link_secret": a1["link_secret"]}))
        v2 = Viewer(ws)
        await v2.wait(lambda: v2.of("attached") or v2.of("error"))
        assert not v2.of("error"), v2.of("error")
        a2 = v2.of("attached")[0]
        pids = {a1["participant_id"], a2["participant_id"]}
        assert a1["kind"] == a2["kind"] == "manual", (a1, a2)
        assert len(pids) == 1, pids
        assert len(live(env, sid, ALICE, "manual")) == 1 and len(live(env, sid)) == 2 and len(d.joins) == 1
        await v1.ws.close()
        await v2.ws.close()
        await d.close()
    run(go())


def test_D8_ended_session_errors_are_unchanged(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id)
        await close_ai(env, ai["session_id"])
        assert sess(env, ai["session_id"]).state == "ended"
        v = await attach(env, ticket_of(ai))
        await v.wait(lambda: v.closed.is_set())
        assert v.of("error") and v.of("error")[0]["reason"] == "bad_ticket" and not v.of("attached")
        assert not live(env, ai["session_id"])
        await d.close()
    run(go())


# ------------------------------------------------------------------ review fixes

def test_E_close_without_kind_after_the_human_watches_closes_the_ai_place_and_a_second_close_is_harmless(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        v, a = await watch(env, ticket_of(ai))
        assert a["kind"] == "manual"
        r = await env.tool("support_session_close", {"session_id": sid})            # no kind: the AI place, not ambiguous
        assert not r["isError"], r["text"]
        await asyncio.sleep(0.4)
        not_closed(v)
        assert sess(env, sid).state == "active" and [p.kind for p in live(env, sid)] == ["manual"]
        r2 = await env.tool("support_session_close", {"session_id": sid})           # a retry must not close the human's place
        assert r2["isError"], r2["text"]
        not_closed(v)
        assert sess(env, sid).state == "active" and len(live(env, sid)) == 1
        await v.ws.close()
        await d.close()
    run(go())


def test_F_end_in_the_viewer_of_an_ai_link_stops_the_ai_too(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        v, a = await watch(env, ticket_of(ai))
        await v.send({"t": "end"})
        await until(lambda: sess(env, sid).state == "ended")
        assert not live(env, sid)
        await d.close()
    run(go())


def test_F2_a_session_never_reads_ended_while_a_place_is_still_live(env):
    """The relay runs in its own thread: a reader there (a poll, a test) that sees `ended` must find every place left. The first thing
    ending does after `state = ended` is the jobs kill: look at the places right there."""
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        v, _a = await watch(env, ticket_of(ai))
        seen: list = []
        jobs = env.relay.jobs
        orig = jobs.kill_session

        def spy(s, reason):
            seen.append((s.state, [(p.kind, p.state) for p in s.participants.values()]))
            return orig(s, reason)
        jobs.kill_session = spy
        try:
            await v.send({"t": "end"})
            await until(lambda: sess(env, sid).state == "ended")
        finally:
            jobs.kill_session = orig
        assert seen and seen[0][0] == "ended" and all(st == "left" for _k, st in seen[0][1]), seen
        await d.close()
    run(go())


def test_G_browser_gone_during_the_join_leaves_no_place(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        d.join_delay = 0.8
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
        await ws.send(json.dumps({"t": "attach", "ticket": ticket_of(ai)}))
        await until(lambda: len(d.joins) == 1)
        await ws.close()
        await until(lambda: any(p.get("reason") == "viewer_gone" for p in d.leaves), 6)
        assert [p.kind for p in live(env, sid)] == ["ai"] and sess(env, sid).state == "active"
        await d.close()
    run(go())


def test_H_ai_close_while_the_own_place_is_being_made_keeps_the_session(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        d.join_delay = 0.8
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
        await ws.send(json.dumps({"t": "attach", "ticket": ticket_of(ai)}))
        v = Viewer(ws)
        await until(lambda: len(d.joins) == 1)
        await close_ai(env, sid)                                                    # waits for the join
        await v.wait(lambda: v.of("attached"))
        assert v.of("attached")[0]["kind"] == "manual"
        not_closed(v)
        assert sess(env, sid).state == "active" and [p.kind for p in live(env, sid)] == ["manual"]
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ review remarks

def test_R1_close_ai_reports_the_viewer_place_that_stays(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        r = await close_ai(env, sid)                       # nobody opened the link: no viewer place
        assert "viewer_place_left" not in r["data"]
        ai = await ai_open(env, pc_id)                     # the first session ended with its only place: a new one
        sid = ai["session_id"]
        v, a = await watch(env, ticket_of(ai))
        r = await close_ai(env, sid)
        data = r["data"]
        assert data["viewer_place_left"] == {"pid": a["participant_id"], "kind": "manual"}, data
        assert "kind=manual" in data["hint"] and data["ended"] is False
        r2 = await env.tool("support_session_close", {"session_id": sid, "kind": "manual"}, user=OP_ALICE)   # how to end it
        assert not r2["isError"], r2["text"]
        assert r2["data"]["ended"] is True and "viewer_place_left" not in r2["data"]
        await v.ws.close()
        await d.close()
    run(go())


def test_R2_own_place_join_is_journaled_with_its_origin(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        v, a = await watch(env, ticket_of(ai))
        ai_pid = sess(env, sid).participant_for(OP_ALICE, "ai").pid
        rows = [r for r in journal_rows_of(env) if r[3] == "PARTICIPANT_JOIN" and f"pid={a['participant_id']} " in r[4]]
        assert len(rows) == 1, rows
        assert "mode=no_prompt kind=manual" in rows[0][4] and f"via=ai_link ai_pid={ai_pid}" in rows[0][4], rows[0]
        ai_rows = [r for r in journal_rows_of(env) if r[3] == "PARTICIPANT_JOIN" and f"pid={ai_pid} " in r[4]]
        assert not ai_rows or "via=" not in ai_rows[0][4]
        await v.ws.close()
        await d.close()
    run(go())


def journal_rows_of(env):
    return [ln.split(" | ", 4) for ln in env.journal().splitlines() if ln]


def test_R3_refused_own_place_closes_the_viewer_and_never_attaches_to_the_ai_place(env):
    async def go():
        for consent, reason in (("denied", "denied"), ("timeout_err", "timeout")):
            d, pc_id = await new_daemon(env)
            await d.connect()
            ai = await ai_open(env, pc_id)
            sid = ai["session_id"]
            d.join_consent = consent
            ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
            await ws.send(json.dumps({"t": "attach", "ticket": ticket_of(ai)}))
            v = Viewer(ws)
            await asyncio.wait_for(v.closed.wait(), 5)
            assert not v.of("attached"), v.msgs
            assert [m["reason"] for m in v.of("error")] == [reason], v.msgs
            assert [p.kind for p in live(env, sid)] == ["ai"] and not sess(env, sid).viewers
            await d.close()
    run(go())


def test_R5_manual_place_with_another_credential_appearing_meanwhile_falls_back_to_the_ai_place(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        mgr = env.relay.sessions
        orig = mgr._join

        async def racing(s, op, pc, purpose, mode, kind, via=""):
            _s, q, _j = await orig(s, op, pc, purpose, mode, kind, via)   # a manual place of this operator appears ...
            q.credential = "another-credential"                            # ... opened with another credential
            return await orig(s, op, pc, purpose, mode, kind, via)         # the own join now finds it: joined=False
        mgr._join = racing
        v, a = await watch(env, ticket_of(ai))
        assert a["kind"] == "ai" and a["participant_id"] == sess(env, sid).participant_for(OP_ALICE, "ai").pid, a
        assert not v.of("error")
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ setting require_consent: a viewer link never adds a place without a prompt

def test_require_consent_ai_link_attaches_to_the_ai_place_and_ends_with_it(env_factory):
    env = env_factory(settings={"require_consent": True})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id, mode="ask")
        sid = ai["session_id"]
        pid = sess(env, sid).participant_for(OP_ALICE, "ai").pid
        v, a = await watch(env, ticket_of(ai))
        assert a["kind"] == "ai" and a["participant_id"] == pid, a
        assert not v.of("error") and d.joins == [] and [p.kind for p in live(env, sid)] == ["ai"]
        await close_ai(env, sid)
        await v.wait(lambda: any(m["state"] == "ended" for m in v.of("state")))
        await until(lambda: sess(env, sid).state == "ended")
        assert d.joins == []
        await d.close()
    run(go())


def test_require_consent_ai_link_still_uses_an_allowed_manual_place(env_factory):
    env = env_factory(settings={"require_consent": True})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        m = await open_as(env, OP_ALICE, pc_id, kind="manual")
        assert not m["isError"], m["text"]
        sid = m["data"]["session_id"]
        ai = await ai_open(env, pc_id, mode="ask")
        assert [j["mode"] for j in d.joins] == ["ask"]
        v, a = await watch(env, ticket_of(ai))
        assert a["kind"] == "manual" and a["participant_id"] == sess(env, sid).participant_for(OP_ALICE, "manual").pid
        assert len(d.joins) == 1 and len(live(env, sid)) == 2
        await v.ws.close()
        await d.close()
    run(go())


def test_require_consent_blocks_the_own_place_join_itself(env_factory):
    env = env_factory(settings={"require_consent": True})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id, mode="ask")
        sid = ai["session_id"]
        mgr = env.relay.sessions
        s = sess(env, sid)
        p = s.participant_for(OP_ALICE, "ai")
        with pytest.raises(SessionError) as e:  # the one join that does not come through support_session_open
            await env.on_relay_loop(lambda: mgr._join_own_manual(s, p))
        assert e.value.code == "consent_required"
        assert d.joins == [] and [q.kind for q in live(env, sid)] == ["ai"]
        await d.close()
    run(go())


def test_require_consent_quick_link_ai_issuer_still_gets_an_own_place(qenv_consent):
    env = qenv_consent

    async def go():
        d, pc_id, _ = await launch(env, kind="ai", dkw={"quick": True})
        s = await live_session(env, pc_id)
        await until(lambda: len(env.notes) >= 1)
        url = env.notes[0]["body"]["viewer_url"]
        v, a = await watch(env, url.split("#k=", 1)[1])
        assert a["kind"] == "manual", a
        assert d.join_prompts == 0
        assert sorted(p.kind for p in s.live_participants()) == ["ai", "manual"]
        await v.ws.close()
        await d.close()
    run(go())
