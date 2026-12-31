# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The watchdog looks again right before each idle place leaves: a place that got a call while an earlier one was leaving stays.
An idle AI place is passed over while the viewer's own manual place is being made, and that holds up nothing. A call that
starts when the leave of its place is under way is refused and never reaches the PC.

The answer to session_leave is held by an event, and the clocks are aged by hand: no result depends on the runner's speed."""
from __future__ import annotations

import asyncio
import time

from conftest import IDLE_CLOCK, OP_ALICE, OP_BOB, run
from test_call_hold import HeldPC, past_the_limit
from test_idle_limit import assert_left, idle_out, idle_why, left, opened, place, refused, started
from test_multi_operator import sess, until
from test_viewer import attach, ticket_of


def hold_leaves(env, monkeypatch, d) -> tuple[asyncio.Event, list]:
    """The fake PC answers a session_leave only once the returned event is set; the returned list has those it has received.
    The relay waits for that answer far longer than its own 5 s, so a slow runner cannot end the wait before the test does."""
    async def patient(s, p, reason):
        if s.tunnel.closed or s.state == "ended":
            return
        await s.tunnel.request("session_leave", 60, session_id=s.id, participant_id=p.pid, reason=reason)
    monkeypatch.setattr(env.relay.sessions, "_notify_leave", patient)
    gate, held, real = asyncio.Event(), [], d._on_json

    async def on_json(m):
        if m["t"] != "session_leave":
            await real(m)
            return
        held.append(m)

        async def answer():
            await gate.wait()
            await real(m)
        d._later(answer())  # the receive loop goes on: a call reaches the PC while the leave waits
    d._on_json = on_json
    return gate, held


# ------------------------------------------------------------------ the watchdog looks again before each leave

def test_a_call_that_starts_while_an_earlier_place_leaves_keeps_its_place(env_factory, monkeypatch):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        d2, _, other = await started(env, (OP_ALICE, "ai"))  # another session, later in the watchdog's round: the canary
        canary = place(env, other)
        pc = HeldPC(d)
        gate, held = hold_leaves(env, monkeypatch, d)
        s, alice, bob = sess(env, sid), place(env, sid), place(env, sid, OP_BOB)
        await env.rewind_activity(700, alice, bob)  # in one step: one look of the watchdog lists both
        await d.wait_for(lambda: held, 30)
        assert held[0]["participant_id"] == alice.pid and bob.live
        task = await pc.start(env, sid, user=OP_BOB)
        gate.set()
        # the canary's session comes after this one: once it has left, the watchdog has judged Bob's place
        await past_the_limit(env, canary, bob)
        assert not alice.live and s.state == "active"
        pc.answer()
        r = await task
        assert not r["isError"], r["text"]
        assert [m["participant_id"] for m in held if m["session_id"] == sid] == [alice.pid]
        await idle_out(env, bob)  # after the call and a new idle time
        await until(lambda: s.ended.is_set(), 30)
        assert s.end_reason == "idle"
        await d.close()
        await d2.close()
    run(go())


def test_two_idle_places_without_a_call_both_leave(env_factory, monkeypatch):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        gate, held = hold_leaves(env, monkeypatch, d)
        s, alice, bob = sess(env, sid), place(env, sid), place(env, sid, OP_BOB)
        await env.rewind_activity(700, alice, bob)
        await d.wait_for(lambda: held, 30)
        gate.set()
        await until(lambda: s.ended.is_set(), 30)
        assert s.end_reason == "idle" and not alice.live and not bob.live
        await d.close()
    run(go())


def test_a_leave_that_raises_leaves_no_leaving_mark_on_a_place_that_stays(env_factory, monkeypatch):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        s, alice, bob = sess(env, sid), place(env, sid), place(env, sid, OP_BOB)
        raised = []

        async def broken(_s, _p, _reason):
            raised.append(True)
            bob.last_activity = time.monotonic()  # on the relay's loop: Bob is not idle for any later look
            raise RuntimeError("the leave failed")
        monkeypatch.setattr(env.relay.sessions, "_notify_leave", broken)
        await env.rewind_activity(700, alice, bob)
        await until(lambda: raised and not bob.leaving, 30)
        assert bob.live and not alice.live and s.state == "active"
        await d.close()
    run(go())


# ------------------------------------------------------------------ an AI place while the viewer's own place is being made

async def own_place_pending(env, d, data):
    """A person opens the link of the AI place of ``data``; the PC does not answer the join of their own manual place until
    ``d.join_gate`` is set. Returns the viewer."""
    d.join_gate = asyncio.Event()
    joins = len(d.joins)
    v = await attach(env, ticket_of(data))
    await d.wait_for(lambda: len(d.joins) > joins, 30)
    assert d.joins[-1]["kind"] == "manual"
    return v


def test_an_idle_ai_place_waits_for_the_viewers_own_place_and_holds_up_nothing(env_factory):
    env = env_factory(settings={**IDLE_CLOCK, "open_wait_s": 120.0})  # the join stays pending for as long as the test needs

    async def go():
        d, pc_id, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))  # Alice's place is listed first
        data = await opened(env, pc_id)  # her own place again, with a link
        d2, _, other = await started(env, (OP_BOB, "ai"))  # another session, later in the watchdog's round
        s, s2 = sess(env, sid), sess(env, other)
        alice, bob, far = place(env, sid), place(env, sid, OP_BOB), place(env, other, OP_BOB)
        v = await own_place_pending(env, d, data)
        await env.rewind_activity(700, alice, bob, far)
        await until(lambda: not bob.live and s2.ended.is_set(), 30)
        assert s2.end_reason == "idle" and not far.live
        assert alice.live and not alice.leaving and s.state == "active"
        assert not d.join_gate.is_set()
        d.join_gate.set()
        await v.wait(lambda: v.of("attached"), 30)
        await idle_out(env, alice)
        assert s.state == "active" and [p.kind for p in s.live_participants()] == ["manual"]
        await v.ws.close()
        await d.close()
        await d2.close()
    run(go())


def test_a_passed_over_ai_place_does_not_starve_the_other_checks(env_factory):
    env = env_factory(settings={**IDLE_CLOCK, "open_wait_s": 120.0})

    async def go():
        d, pc_id, sid = await started(env)
        data = await opened(env, pc_id)  # the caller's own place again, with a link
        s, alice = sess(env, sid), place(env, sid)
        v = await own_place_pending(env, d, data)

        async def age():  # in one step: the AI place is idle and the session is over its maximum duration
            alice.last_activity -= 700
            s.expires_at = time.time() - 1
        await env.on_relay_loop(age)
        await until(lambda: s.ended.is_set(), 30)
        assert s.end_reason == "max_duration" and not d.join_gate.is_set()
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ a call that comes after the check

def test_a_call_that_starts_while_its_place_is_leaving_is_refused_and_not_carried_out(env_factory, monkeypatch):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        gate, held = hold_leaves(env, monkeypatch, d)
        s, alice = sess(env, sid), place(env, sid)
        await env.rewind_activity(700, alice)
        await d.wait_for(lambda: held, 30)
        for tool in ("support_exec", "support_clipboard_get"):
            assert_left(await refused(env, tool, sid), left("ai", idle_why(600)))
        assert not gate.is_set()
        gate.set()
        r = await env.tool("support_exec", {"session_id": sid, "command": "whoami"}, user=OP_BOB)
        assert not r["isError"], r["text"]
        # Bob's command is the only one the PC got, and no other request of the refused calls
        assert [m["t"] for m in d.received if m["t"] in ("exec", "job_start", "clip_get")] == ["exec"]
        assert s.state == "active" and not alice.live
        await d.close()
    run(go())


def test_a_call_that_starts_while_its_session_is_ending_is_told_the_end(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env)
        s, alice = sess(env, sid), place(env, sid)
        await env.rewind_activity(700, alice)
        await until(lambda: s.state == "ended", 30)  # the state changes first; the slow steps of the end may still run
        text = await refused(env, "support_exec", sid)
        assert "session_ended: " in text, text
        assert not [m for m in d.received if m["t"] == "exec"]
        await d.close()
    run(go())
