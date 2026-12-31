# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Closed viewer links and links past their total age (PROTOCOL.md "Reusable viewer links"): a browser that was already waiting,
a close while the PC user is being asked, the 24 h cap, and what support_session_close says and does for a place that is gone."""
from __future__ import annotations

import asyncio
import re

import pytest

from conftest import IDLE_CLOCK, OP_ALICE, OP_BOB, new_daemon, run
from it_support import sessions
from it_support.sessions import SessionError
from test_multi_operator import OP_CAROL, journal_rows, more_members, open_as, sess, two  # noqa: F401  (more_members: autouse fixture)
from test_viewer import Viewer, open_session, ticket_of
from test_viewer_after_end import ai_open, idle_out, live, reopened_page, watch
from test_viewer_link_reuse import refused, until

# a request the PC does not answer stays on screen until the test is done with it: keep this well above the default wait of
# Viewer.wait, or a request that a close failed to withdraw runs out in time to look withdrawn
SLOW_USER = {"open_wait_s": 120.0}


# ------------------------------------------------------------------ helpers

def asked(d) -> int:
    """How often the PC was asked to let somebody in."""
    return len(d.starts) + len(d.joins)


def the_link(env):
    (link,) = env.relay.sessions.links.values()
    return link


async def age(env, link, monkeypatch, cap: float = 7.0) -> None:
    """``link`` was first opened longer ago than the (shortened) total age a link may have."""
    monkeypatch.setattr(sessions, "LINK_MAX_AGE_S", cap)

    async def go() -> None:
        link.created -= cap + 3
    await env.on_relay_loop(go)


async def sweep(env) -> None:
    async def go() -> None:
        env.relay.sessions.sweep_links()
    await env.on_relay_loop(go)


async def close(env, sid, user=OP_ALICE, **kw) -> dict:
    return await env.tool("support_session_close", {"session_id": sid, **kw}, user=user)


async def closed_ok(env, sid, user=OP_ALICE, **kw) -> dict:
    r = await close(env, sid, user, **kw)
    assert not r["isError"], r["text"]
    return r["data"]


async def link_refused(v: Viewer) -> None:
    await v.wait(lambda: v.closed.is_set())
    assert v.of("error") == [{"t": "error", "reason": "link_closed", "ref": "reopen"}], v.msgs
    assert v.ws.close_code == 4401 and not v.of("attached")


async def waiting_after_pc_end(env):
    """The PC ended the session and the link was opened again: (daemon, pc_id, data, secret, the browser in link_ended)."""
    d, pc_id, data = await open_session(env)
    v, a = await watch(env, data)
    await v.ws.close()
    await d.end_session("client_abort")
    await until(lambda: sess(env, data["session_id"]).state == "ended")
    w = await reopened_page(env, data, a["link_secret"])
    return d, pc_id, data, a["link_secret"], w


async def bob_left(env, links: int = 1):
    """Alice and Bob in one session, Bob opened ``links`` viewer links of his place and left it: (daemon, data, Bob's secrets)."""
    d, pc_id, a, b = await two(env)
    pages, secrets, datas = [], [], [b]
    for _ in range(links - 1):
        r = await env.tool("support_session_link", {"session_id": b["session_id"]}, user=OP_BOB)
        assert not r["isError"], r["text"]
        datas.append(r["data"])
    for data in datas:
        v, first = await watch(env, data)
        pages.append(v)
        secrets.append(first["link_secret"])
    await pages[0].send({"t": "end"})
    for v in pages:
        await v.wait(lambda v=v: v.closed.is_set())
    await until(lambda: live(env, a["session_id"]) == [(OP_ALICE, "manual")])
    return d, b, secrets


# ------------------------------------------------------------------ A: a close kills the link, waiting browsers included

@pytest.mark.parametrize("how", ["session_ended", "place_left"])
def test_a_browser_that_was_waiting_before_the_close_cannot_reopen(env, how):
    async def go():
        if how == "session_ended":
            d, _pc, data, secret, w = await waiting_after_pc_end(env)
            user = OP_ALICE
        else:
            d, data, (secret,) = await bob_left(env)
            w = await reopened_page(env, data, secret)
            user = OP_BOB
        before = asked(d)
        await closed_ok(env, data["session_id"], user)
        await asyncio.sleep(0.3)
        assert not w.closed.is_set() and not w.of("error"), w.msgs  # nothing is said at the moment of the close
        await w.send({"t": "reopen"})
        await link_refused(w)
        assert not w.of("reopening") and asked(d) == before
        # ... and the link is gone for a browser that comes now
        err, code = await refused(env, ticket_of(data), secret)
        assert err["reason"] == "bad_ticket" and code == 4401
        await d.close()
    run(go())


def test_two_waiting_browsers_are_both_refused_after_the_close(env):
    async def go():
        d, pc_id, data, secret, w1 = await waiting_after_pc_end(env)
        w2 = await reopened_page(env, data, secret)
        before = asked(d)
        await closed_ok(env, data["session_id"])
        for w in (w1, w2):
            await w.send({"t": "reopen"})
            await link_refused(w)
        assert asked(d) == before and env.relay.sessions.for_pc(pc_id) is None
        await d.close()
    run(go())


# ------------------------------------------------------------------ B: the total age of a link, and a link that left the table

@pytest.mark.parametrize("swept", [False, True])
def test_a_waiting_browser_cannot_reopen_a_link_past_its_total_age(env_factory, monkeypatch, swept):
    env = env_factory(settings={"watchdog_s": 30.0})

    async def go():
        d, _pc, data, _secret, w = await waiting_after_pc_end(env)
        before = asked(d)
        await age(env, the_link(env), monkeypatch)
        if swept:
            await sweep(env)
            assert not env.relay.sessions.links
        await w.send({"t": "reopen"})
        await w.wait(lambda: w.closed.is_set())
        assert w.of("error") == [{"t": "error", "reason": "link_expired", "ref": "reopen", "max_age_s": 7}], w.msgs
        assert w.ws.close_code == 4401 and not w.of("reopening") and asked(d) == before
        assert not env.relay.sessions.links
        await d.close()
    run(go())


def test_a_fresh_attach_past_the_total_age_names_the_cap(env_factory, monkeypatch):
    env = env_factory(settings={"watchdog_s": 30.0})  # the sweeper stays out of the way

    async def go():
        d, pc_id, data = await open_session(env)
        v, a = await watch(env, data)
        await v.ws.close()
        await age(env, the_link(env), monkeypatch)
        err, code = await refused(env, ticket_of(data), a["link_secret"])
        window = int(env.settings.link_reuse_window_s)
        assert err == {"t": "error", "reason": "link_expired", "window_s": window, "max_age_s": 7} and code == 4401
        await d.close()
    run(go())


def test_a_link_that_left_the_table_cannot_be_reopened_from_a_waiting_browser(env):
    async def go():
        d, _pc, _data, _secret, w = await waiting_after_pc_end(env)
        mgr = env.relay.sessions
        link = the_link(env)
        before = asked(d)

        async def forget() -> None:
            mgr.links.clear()
            assert mgr.reopen_precheck(link) is not None
            with pytest.raises(SessionError):
                mgr.start_reopen(link)
        await env.on_relay_loop(forget)
        await w.send({"t": "reopen"})
        await w.wait(lambda: w.closed.is_set())
        assert [m.get("ref") for m in w.of("error")] == ["reopen"] and w.ws.close_code == 4401, w.msgs
        assert not w.of("reopening") and asked(d) == before
        await d.close()
    run(go())


# ------------------------------------------------------------------ C: a close while the PC user is being asked

@pytest.mark.parametrize("by", ["ended_session", "session_asked_for"])
def test_a_close_during_the_request_withdraws_it_and_tells_every_waiting_browser(env_factory, by):
    env = env_factory(settings=SLOW_USER)

    async def go():
        d, pc_id, data, secret, w1 = await waiting_after_pc_end(env)
        w2 = await reopened_page(env, data, secret)
        link = the_link(env)
        d.consent = "timeout"  # the PC user does not answer
        for w in (w1, w2):
            await w.send({"t": "reopen"})
            await w.wait(lambda w=w: w.of("reopening"))
        await until(lambda: len(d.starts) == 2)
        new_sid = d.starts[-1]["session_id"]
        await closed_ok(env, data["session_id"] if by == "ended_session" else new_sid)
        for w in (w1, w2):
            await link_refused(w)
        await d.wait_for(lambda: any(m.get("session_id") == new_sid for m in d.stopped_by_relay))
        await until(lambda: link.reopening is None and sess(env, new_sid).state == "ended")
        assert env.relay.sessions.for_pc(pc_id) is None and len(d.starts) == 2
        await d.close()
    run(go())


def test_a_close_during_a_join_request_withdraws_it(env_factory):
    env = env_factory(settings=SLOW_USER)

    async def go():
        d, data, (secret,) = await bob_left(env)
        sid = data["session_id"]
        w = await reopened_page(env, data, secret)
        d.join_consent = "timeout"
        joins = len(d.joins)
        await w.send({"t": "reopen"})
        await w.wait(lambda: w.of("reopening"))
        await until(lambda: len(d.joins) == joins + 1)
        pid = d.joins[-1]["participant_id"]
        await closed_ok(env, sid, OP_BOB)
        await link_refused(w)
        await d.wait_for(lambda: any(m.get("participant_id") == pid for m in d.leaves))
        await until(lambda: live(env, sid) == [(OP_ALICE, "manual")])
        assert sess(env, sid).state == "active"
        await d.close()
    run(go())


@pytest.mark.parametrize("by", ["ended_session", "new_session"])
def test_a_close_after_allow_ends_the_new_session_as_an_operator_close(env, monkeypatch, by):
    async def go():
        d, _pc, data, _secret, w = await waiting_after_pc_end(env)
        old = data["session_id"]
        held: list[str] = []
        real = sessions.Session.push_screen_config

        async def after_allow(self, keyframe: bool = False):
            # the last thing a new session waits for once the PC user has allowed it: the close arrives here
            if self.id != old and keyframe and not held:
                held.append(self.id)
                await asyncio.sleep(600)  # far past any wait below: only the close can end it
            return await real(self, keyframe)
        monkeypatch.setattr(sessions.Session, "push_screen_config", after_allow)
        await w.send({"t": "reopen"})
        await until(lambda: held)
        new = sess(env, held[0])
        assert new.state == "active"
        await closed_ok(env, old if by == "ended_session" else new.id)
        await link_refused(w)
        await until(lambda: new.state == "ended")
        assert new.end_reason == "operator_close" and not new.live_participants()
        await d.wait_for(lambda: any(m.get("session_id") == new.id and m.get("reason") == "operator_close" for m in d.stopped_by_relay))

        def rows():
            return [r for r in journal_rows(env) if r[1] == new.id]
        await until(lambda: any(r[3] == "SESSION_END" for r in rows()))
        (end,) = [r[4] for r in rows() if r[3] == "SESSION_END"]
        assert "reason=operator_close" in end
        assert not any("link_closed" in field for r in rows() for field in r[3:]), rows()
        await d.close()
    run(go())


def test_a_close_of_the_place_being_joined_in_another_session_withdraws_the_request(env_factory):
    env = env_factory(settings=SLOW_USER)

    async def go():
        d, pc_id, _data, _secret, w = await waiting_after_pc_end(env)
        bob = await open_as(env, OP_BOB, pc_id)
        assert not bob["isError"], bob["text"]
        sid = bob["data"]["session_id"]
        d.join_consent = "timeout"
        joins = len(d.joins)
        await w.send({"t": "reopen"})
        await w.wait(lambda: w.of("reopening"))
        await until(lambda: len(d.joins) == joins + 1)
        pid = d.joins[-1]["participant_id"]
        await closed_ok(env, sid)
        await link_refused(w)
        await d.wait_for(lambda: any(m.get("participant_id") == pid for m in d.leaves))
        await until(lambda: live(env, sid) == [(OP_BOB, "manual")])
        assert sess(env, sid).state == "active" and not env.relay.sessions.links
        await d.close()
    run(go())


def test_a_joined_place_that_meets_a_closed_link_leaves_as_an_operator_close(env, monkeypatch):
    async def go():
        d, data, (secret,) = await bob_left(env)
        sid = data["session_id"]
        w = await reopened_page(env, data, secret)
        mgr = env.relay.sessions
        link = the_link(env)
        real = mgr.open_participant

        async def allowed_then_closed(*args, **kw):
            out = await real(*args, **kw)
            link.revoked = "link_closed"  # the close came between Allow and the link taking the new place
            mgr.links.pop(link.key, None)
            return out
        monkeypatch.setattr(mgr, "open_participant", allowed_then_closed)
        await w.send({"t": "reopen"})
        await link_refused(w)
        pid = d.joins[-1]["participant_id"]
        await d.wait_for(lambda: any(m.get("participant_id") == pid for m in d.leaves))
        assert [m["reason"] for m in d.leaves if m.get("participant_id") == pid] == ["operator_close"]
        left = [r[4] for r in journal_rows(env) if r[3] == "PARTICIPANT_LEAVE" and f"pid={pid} " in r[4]]
        assert len(left) == 1 and "reason=operator_close" in left[0], left
        assert sess(env, sid).state == "active" and live(env, sid) == [(OP_ALICE, "manual")]
        await d.close()
    run(go())


# ------------------------------------------------------------------ D: the total age and what is already under way

def test_a_request_on_screen_when_the_total_age_runs_out_is_carried_through(env_factory, monkeypatch):
    env = env_factory(settings=SLOW_USER)

    async def go():
        d, _pc, data, _secret, w = await waiting_after_pc_end(env)
        link = the_link(env)
        allow = asyncio.Event()
        pending: list[asyncio.Task] = []
        real = d._session_start

        async def on_screen(m):
            async def answer():
                await allow.wait()
                await real(m)
            pending.append(asyncio.create_task(answer()))
        d._session_start = on_screen
        await w.send({"t": "reopen"})
        await until(lambda: pending)
        await age(env, link, monkeypatch)
        await sweep(env)
        await asyncio.sleep(0.3)
        assert not w.closed.is_set() and not w.of("error"), w.msgs
        allow.set()
        await w.wait(lambda: w.of("attached") or w.closed.is_set())
        assert w.of("attached") and not w.of("error"), w.msgs
        sid = w.of("attached")[0]["session_id"]
        assert sid != data["session_id"] and sess(env, sid).state == "active"
        await w.ws.close()
        await d.close()
    run(go())


def test_a_request_made_in_time_is_carried_through_when_the_age_runs_out_before_it_starts(env, monkeypatch):
    async def go():
        d, _pc, data, _secret, _w = await waiting_after_pc_end(env)
        link = the_link(env)
        monkeypatch.setattr(sessions, "LINK_MAX_AGE_S", 7.0)

        async def ask():
            task = env.relay.sessions.start_reopen(link)
            link.created -= 10.0  # the task has not taken its first step yet
            return await task
        s, _p = await env.on_relay_loop(ask)
        assert s.id != data["session_id"] and s.state == "active"
        await d.close()
    run(go())


def test_the_total_age_does_not_cut_a_running_view(env, monkeypatch):
    async def go():
        d, pc_id, data = await open_session(env)
        v, _a = await watch(env, data)
        await age(env, the_link(env), monkeypatch)
        await sweep(env)
        await asyncio.sleep(0.4)  # several rounds of the watchdog
        assert not v.closed.is_set() and not v.of("error") and not [m for m in v.of("state") if m["state"] == "ended"]
        assert sess(env, data["session_id"]).state == "active"
        seen = len(v.tiles)
        await v.wait(lambda: len(v.tiles) > seen)
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ E: the session has ended, the closed place is the AI's

async def ai_link_opened_by_a_person(env):
    """An AI session whose link a person opened, which gave them their own manual place: (daemon, pc_id, ai data, secret)."""
    d, pc_id = await new_daemon(env)
    await d.connect()
    ai = await ai_open(env, pc_id)
    v, a = await watch(env, ai)
    assert a["kind"] == "manual", a
    await v.ws.close()
    return d, pc_id, ai, a["link_secret"]


async def end_on_the_pc(env, d, sid) -> None:
    await d.end_session("client_abort")
    await until(lambda: sess(env, sid).state == "ended")


@pytest.mark.parametrize("how, kw", [("pc_ended", {}), ("pc_ended", {"kind": "ai"}), ("this_close_ends_it", {})])
def test_closing_the_ai_place_of_an_ended_session_says_the_persons_link_lives(env_factory, how, kw):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _pc, ai, secret = await ai_link_opened_by_a_person(env)
        sid = ai["session_id"]
        if how == "pc_ended":
            await end_on_the_pc(env, d, sid)
        else:
            await idle_out(env, next(p for p in sess(env, sid).live_participants() if p.kind == "manual"))
            assert live(env, sid) == [(OP_ALICE, "ai")] and sess(env, sid).state == "active"
        data = await closed_ok(env, sid, **kw)
        assert sess(env, sid).state == "ended"
        assert data["viewer_link_alive"] is True, data
        assert "kind=manual" in data["hint"] and "consent" in data["hint"], data
        # the link does what the answer says: a new session, asked of the PC user
        w = await reopened_page(env, ai, secret)
        before = len(d.starts)
        await w.send({"t": "reopen"})
        await w.wait(lambda: w.of("attached") or w.closed.is_set())
        assert w.of("attached"), w.msgs
        assert len(d.starts) == before + 1 and d.starts[-1]["mode"] == "ask" and w.of("attached")[0]["kind"] == "manual"
        await w.ws.close()
        await d.close()
    run(go())


def test_closing_with_kind_manual_on_the_ended_session_kills_the_persons_link(env):
    async def go():
        d, _pc, ai, secret = await ai_link_opened_by_a_person(env)
        sid = ai["session_id"]
        await end_on_the_pc(env, d, sid)
        w = await reopened_page(env, ai, secret)
        assert (await closed_ok(env, sid))["viewer_link_alive"] is True
        data = await closed_ok(env, sid, kind="manual")
        assert "viewer_link_alive" not in data, data
        assert "viewer_link_alive" not in await closed_ok(env, sid, kind="ai")
        before = asked(d)
        await w.send({"t": "reopen"})
        await link_refused(w)
        assert asked(d) == before and not env.relay.sessions.links
        await d.close()
    run(go())


@pytest.mark.parametrize("case", ["never_opened", "too_old", "closed_before", "own_manual_link", "another_operator"])
def test_no_live_link_through_the_ai_link_leaves_the_close_answer_as_it_was(env, monkeypatch, case):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        manual = None
        if case == "own_manual_link":
            manual = await open_as(env, OP_ALICE, pc_id, kind="manual")
            assert not manual["isError"], manual["text"]
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        user = OP_ALICE
        if case == "another_operator":
            r = await open_as(env, OP_BOB, pc_id, kind="ai")
            assert not r["isError"], r["text"]
            user = OP_BOB
        if case != "never_opened":
            v, _a = await watch(env, manual["data"] if manual else ai)
            await v.ws.close()
        await end_on_the_pc(env, d, sid)
        if case == "too_old":
            await age(env, the_link(env), monkeypatch)
        if case == "closed_before":
            await closed_ok(env, sid, kind="manual")
        data = await closed_ok(env, sid, user, kind="ai")
        assert "viewer_link_alive" not in data and "hint" not in data, data
        await d.close()
    run(go())


def test_the_close_of_a_running_session_does_not_speak_of_a_link_that_lives(env):
    async def go():
        d, _pc, ai, _secret = await ai_link_opened_by_a_person(env)
        data = await closed_ok(env, ai["session_id"], kind="ai")
        assert data["ended"] is False and "viewer_place_left" in data and "viewer_link_alive" not in data, data
        await d.close()
    run(go())


# ------------------------------------------------------------------ F: the session goes on, the caller's place has left

def test_closing_a_place_that_has_left_kills_its_links_and_says_nothing_else(env):
    async def go():
        d, data, secrets = await bob_left(env, links=2)
        sid = data["session_id"]
        leaves = len(d.leaves)
        assert len(env.relay.sessions.links) == 2
        answer = await closed_ok(env, sid, OP_BOB)
        assert answer == {"ended": False, "end_reason": "", "links_closed": 2}  # no operators, journal or recording
        assert not env.relay.sessions.links and len(d.leaves) == leaves
        assert sess(env, sid).state == "active" and live(env, sid) == [(OP_ALICE, "manual")]
        again = await close(env, sid, OP_BOB)
        stranger = await close(env, sid, OP_CAROL)
        assert again["isError"] and "not_a_participant" in again["text"], again["text"]
        assert "place left" not in stranger["text"], stranger["text"]  # only the owner of the place is told
        assert re.fullmatch(re.escape(stranger["text"]) + r"; your manual place left at \S+ \(operator_close\)",
                            again["text"]), again["text"]
        await d.close()
    run(go())


def test_the_close_that_ends_the_session_kills_the_links_of_a_place_left_earlier(env):
    async def go():
        d, data, (secret,) = await bob_left(env)
        sid = data["session_id"]
        w = await reopened_page(env, data, secret)
        again = await open_as(env, OP_BOB, sess(env, sid).pc_id)
        assert not again["isError"], again["text"]
        await closed_ok(env, sid)
        assert len(env.relay.sessions.links) == 1  # Bob's, not the closer's
        assert (await closed_ok(env, sid, OP_BOB))["ended"] is True
        assert not env.relay.sessions.links
        before = asked(d)
        await w.send({"t": "reopen"})
        await link_refused(w)
        assert asked(d) == before
        await d.close()
    run(go())


def test_a_session_that_ends_during_the_close_loses_the_links_of_a_place_left_earlier(env, monkeypatch):
    async def go():
        d, data, (secret,) = await bob_left(env)
        sid = data["session_id"]
        w = await reopened_page(env, data, secret)
        again = await open_as(env, OP_BOB, sess(env, sid).pc_id)
        assert not again["isError"], again["text"]
        mgr = env.relay.sessions

        async def the_other_leaves_meanwhile(s, p, reason) -> None:
            (other,) = s.active_participants()
            await mgr.leave(s, other, "operator", "operator_close")  # the last one out: no further notify
        monkeypatch.setattr(mgr, "_notify_leave", the_other_leaves_meanwhile)
        answer = await asyncio.wait_for(closed_ok(env, sid, OP_BOB), 15)
        assert answer["ended"] is True
        assert not mgr.links
        before = asked(d)
        await w.send({"t": "reopen"})
        await link_refused(w)
        assert asked(d) == before
        await d.close()
    run(go())


def test_another_operator_cannot_close_the_links_of_a_place_that_left(env):
    async def go():
        d, data, (secret,) = await bob_left(env)
        sid = data["session_id"]
        r = await close(env, sid, OP_CAROL)
        assert r["isError"] and "not_a_participant" in r["text"], r["text"]
        assert len(env.relay.sessions.links) == 1
        w = await reopened_page(env, data, secret)
        await w.send({"t": "reopen"})
        await w.wait(lambda: w.of("attached") or w.closed.is_set())
        assert w.of("attached"), w.msgs
        await w.ws.close()
        await d.close()
    run(go())


def test_a_place_that_left_and_whose_link_is_too_old_is_not_a_participant(env, monkeypatch):
    async def go():
        d, data, _secrets = await bob_left(env)
        await age(env, the_link(env), monkeypatch)
        r = await close(env, data["session_id"], OP_BOB)
        assert r["isError"] and "not_a_participant" in r["text"], r["text"]
        await d.close()
    run(go())


def test_a_refused_join_is_not_a_place_to_close(env):
    async def go():
        d, data, (secret,) = await bob_left(env)
        sid = data["session_id"]
        d.join_consent = "denied"
        r = await open_as(env, OP_CAROL, sess(env, sid).pc_id)
        assert r["isError"] and "denied" in r["text"], r["text"]
        r = await close(env, sid, OP_CAROL)
        assert r["isError"] and "not_a_participant" in r["text"], r["text"]
        # a refused request to come back does not hide the place that was admitted before
        w = await reopened_page(env, data, secret)
        await w.send({"t": "reopen"})
        await w.wait(lambda: [m for m in w.of("error") if m["reason"] == "denied"])
        before = asked(d)
        assert await closed_ok(env, sid, OP_BOB) == {"ended": False, "end_reason": "", "links_closed": 1}
        await w.send({"t": "reopen"})
        await w.wait(lambda: w.closed.is_set())
        assert w.of("error")[-1] == {"t": "error", "reason": "link_closed", "ref": "reopen"} and w.ws.close_code == 4401, w.msgs
        assert asked(d) == before
        await d.close()
    run(go())


def test_links_on_left_places_of_both_kinds_need_the_kind(env_factory):
    env = env_factory(settings={"require_consent": True})  # the AI link stays on the AI place

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        bob = await open_as(env, OP_BOB, pc_id)
        assert not bob["isError"], bob["text"]
        sid = bob["data"]["session_id"]
        ai = await ai_open(env, pc_id)
        v_ai, a_ai = await watch(env, ai)
        manual = await open_as(env, OP_ALICE, pc_id, kind="manual")
        assert not manual["isError"], manual["text"]
        v_manual, a_manual = await watch(env, manual["data"])
        assert (a_ai["kind"], a_manual["kind"]) == ("ai", "manual")
        for v in (v_ai, v_manual):
            await v.send({"t": "end"})
            await v.wait(lambda v=v: v.closed.is_set())
        await until(lambda: live(env, sid) == [(OP_BOB, "manual")])
        r = await close(env, sid)
        assert r["isError"] and "ambiguous_place" in r["text"], r["text"]
        assert len(env.relay.sessions.links) == 2
        assert await closed_ok(env, sid, kind="ai") == {"ended": False, "end_reason": "", "links_closed": 1}
        assert [l.kind for l in env.relay.sessions.links.values()] == ["manual"]
        assert await closed_ok(env, sid) == {"ended": False, "end_reason": "", "links_closed": 1}
        assert not env.relay.sessions.links
        await d.close()
    run(go())


def test_a_left_place_made_through_the_ai_link_is_closed_only_with_kind_manual(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        bob = await open_as(env, OP_BOB, pc_id)
        assert not bob["isError"], bob["text"]
        sid = bob["data"]["session_id"]
        ai = await ai_open(env, pc_id)
        v, a = await watch(env, ai)
        assert a["kind"] == "manual", a
        await v.send({"t": "end"})  # End on an AI link: the person's place and the AI's
        await v.wait(lambda: v.closed.is_set())
        await until(lambda: live(env, sid) == [(OP_BOB, "manual")])
        r = await close(env, sid)
        assert r["isError"] and "not_a_participant" in r["text"] and "kind=manual" in r["text"], r["text"]
        assert "; your ai place left at " in r["text"] and "manual place left" not in r["text"], r["text"]
        assert len(env.relay.sessions.links) == 1
        assert await closed_ok(env, sid, kind="manual") == {"ended": False, "end_reason": "", "links_closed": 1}
        assert not env.relay.sessions.links
        await d.close()
    run(go())


def test_a_live_place_goes_before_the_links_of_a_left_one(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        bob = await open_as(env, OP_BOB, pc_id)
        assert not bob["isError"], bob["text"]
        sid = bob["data"]["session_id"]
        manual = await open_as(env, OP_ALICE, pc_id, kind="manual")
        assert not manual["isError"], manual["text"]
        await ai_open(env, pc_id)
        v, _a = await watch(env, manual["data"])
        await v.send({"t": "end"})
        await v.wait(lambda: v.closed.is_set())
        await until(lambda: live(env, sid) == [(OP_ALICE, "ai"), (OP_BOB, "manual")])
        answer = await closed_ok(env, sid)  # no kind: the live AI place, as before
        assert "links_closed" not in answer and len(env.relay.sessions.links) == 1, answer
        assert live(env, sid) == [(OP_BOB, "manual")]
        r = await close(env, sid, kind="ai")  # no link of an AI place is left
        assert r["isError"] and "not_a_participant" in r["text"], r["text"]
        assert await closed_ok(env, sid) == {"ended": False, "end_reason": "", "links_closed": 1}
        await d.close()
    run(go())
