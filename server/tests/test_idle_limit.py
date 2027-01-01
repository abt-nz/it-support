# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""An agent sees the idle limit and the end of a session: `idle_limit_s`, `you_idle` and `ended_at` in the answers; `session_ended`
and `not_a_participant` say when and why the session ended or the caller's own place left, and name the limit for reason idle."""
from __future__ import annotations

import asyncio
import re
import time

import pytest

import conftest
from conftest import IDLE_CLOCK, MEMBERS, OP_ALICE, OP_BOB, new_daemon, run
from it_support import mcp_tools
from test_default_kind import NOT_JOINED
from test_multi_operator import sess, until
from test_viewer import attach, ticket_of

OP_CAROL = "44444444-4444-4444-8444-444444444444"
T = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"
ERR = "Tool Access Error: "
LIMIT = {**IDLE_CLOCK, "idle_s": 1200.0}  # nothing idles out while a test ages a clock by 100 s


def idle_why(limit) -> str:
    return rf"\(idle: no activity for {re.escape(str(limit))} s, the idle limit\)"


def left(kind: str, why: str) -> str:
    """The clause of one left place; its group is the time."""
    return rf"your {kind} place left at ({T}) {why}"


async def opened(env, pc_id, user=OP_ALICE, kind="ai") -> dict:
    r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "idle limit", "kind": kind}, user=user)
    assert not r["isError"], r["text"]
    return r["data"]


async def started(env, *places):
    """A connected fake daemon and one session with these (user, kind) places. Returns (daemon, pc_id, session_id)."""
    d, pc_id = await new_daemon(env)
    await d.connect()
    sids = {(await opened(env, pc_id, user, kind))["session_id"] for user, kind in places or [(OP_ALICE, "ai")]}
    (sid,) = sids
    return d, pc_id, sid


def place(env, sid, user=OP_ALICE, kind="ai"):
    (p,) = [p for p in sess(env, sid).live_participants() if p.name == MEMBERS[user] and p.kind == kind]
    return p


async def status(env, sid, user=OP_ALICE, **args) -> dict:
    r = await env.tool("support_session_status", {"session_id": sid, **args}, user=user)
    assert not r["isError"], r["text"]
    return r["data"]


async def call(env, name, sid, user=OP_ALICE, **args) -> dict:
    extra = {"command": "whoami"} if name == "support_exec" else {}
    return await env.tool(name, {"session_id": sid, **extra, **args}, user=user)


async def refused(env, name, sid, user=OP_ALICE, **args) -> str:
    r = await call(env, name, sid, user, **args)
    assert r["isError"], r["text"]
    return r["text"]


async def idle_out(env, *places) -> None:
    """Age these places past idle_s (IDLE_CLOCK: 600 s) and wait until each has left."""
    await env.rewind_activity(700, *places)
    await until(lambda: not any(p.live for p in places), 30)


# ------------------------------------------------------------------ the limit and the idle clocks

def test_open_and_join_answer_the_idle_limit(env_factory):
    env = env_factory(settings=LIMIT)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        first = await opened(env, pc_id)
        again = await opened(env, pc_id)  # the caller's own place is returned
        joined = await opened(env, pc_id, kind="manual")
        assert again["joined"] is False and joined["joined"] is True
        for data in (first, again, joined):
            assert data["idle_limit_s"] == 1200 and type(data["idle_limit_s"]) is int
        await d.close()
    run(go())


def test_status_of_a_running_session(env_factory):
    env = env_factory(settings=LIMIT)

    async def go():
        d, _, sid = await started(env)
        st = await status(env, sid)
        assert st["idle_limit_s"] == 1200 and type(st["idle_limit_s"]) is int
        assert st["ended_at"] is None
        assert st["you"] == {"ai": place(env, sid).pid}
        assert set(st["you_idle"]) == {"ai"} and set(st["you_idle"]["ai"]) == {"idle_s", "held_by_job", "held_by_call", "held_until"}
        assert st["you_idle"]["ai"]["held_until"] is None
        assert type(st["you_idle"]["ai"]["idle_s"]) is int and st["you_idle"]["ai"]["held_by_job"] is False and st["you_idle"]["ai"]["held_by_call"] is False
        await d.close()
    run(go())


def test_status_and_link_do_not_restart_the_clock_another_call_does(env_factory):
    env = env_factory(settings=LIMIT)

    async def go():
        d, _, sid = await started(env)
        await env.rewind_activity(100, place(env, sid))
        for _ in range(2):
            assert (await status(env, sid))["you_idle"]["ai"]["idle_s"] >= 100
        r = await call(env, "support_session_link", sid)
        assert not r["isError"], r["text"]
        assert (await status(env, sid))["you_idle"]["ai"]["idle_s"] >= 100
        r = await call(env, "support_job_list", sid)
        assert not r["isError"], r["text"]
        assert (await status(env, sid))["you_idle"]["ai"]["idle_s"] < 5
        await d.close()
    run(go())


def test_each_place_has_its_own_clock(env_factory):
    env = env_factory(settings=LIMIT)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "manual"), (OP_ALICE, "ai"))
        await env.rewind_activity(100, place(env, sid, kind="manual"), place(env, sid), sess(env, sid))
        r = await call(env, "support_clipboard_get", sid)  # acts as the AI place
        assert not r["isError"], r["text"]
        for args in ({}, {"kind": "manual"}):  # `kind` filters neither `you` nor `you_idle`
            st = await status(env, sid, **args)
            assert set(st["you"]) == set(st["you_idle"]) == {"manual", "ai"}
            assert st["you_idle"]["ai"]["idle_s"] < 5 and st["you_idle"]["manual"]["idle_s"] >= 100
            assert st["idle_s"] < 5  # the clock of the whole session
        await d.close()
    run(go())


def test_a_running_job_holds_the_clock_of_its_place(env_factory):
    env = env_factory(settings=LIMIT)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "manual"), (OP_ALICE, "ai"))
        d.job_script = {"hold": True}
        r = await call(env, "support_exec", sid, background=True)
        assert not r["isError"], r["text"]
        jid = r["data"]["job_id"]
        ai = place(env, sid)
        await env.rewind_activity(100, place(env, sid, kind="manual"), ai)
        mine = (await status(env, sid))["you_idle"]
        assert mine["ai"]["held_by_job"] is True and mine["manual"]["held_by_job"] is False
        assert mine["ai"]["idle_s"] >= 100  # held, and still told
        await d._job_end(d.jobs[jid], "exited", exit_code=0)
        # the end of the job is handled in steps: wait for the last one that matters here, the restart of the owner's clock
        await until(lambda: not env.relay.jobs.get(jid).running and time.monotonic() - ai.last_activity < 5, 30)
        mine = (await status(env, sid))["you_idle"]
        assert mine["ai"]["held_by_job"] is False and mine["ai"]["idle_s"] < 5  # a finished job is activity
        assert mine["manual"]["idle_s"] >= 100
        await d.close()
    run(go())


def test_a_join_that_waits_for_consent_has_no_idle_clock(env_factory):
    env = env_factory(settings={"consent_timeout_s": 30.0})

    async def go():
        d, pc_id, sid = await started(env)
        gate, real = asyncio.Event(), d._session_join

        async def gated(m):
            async def answer():
                await gate.wait()
                await real(m)
            d._later(answer())
        d._session_join = gated
        join = asyncio.create_task(opened(env, pc_id, OP_BOB))
        await d.wait_for(lambda: any(m["t"] == "session_join" for m in d.received), 10)
        st = await status(env, sid, OP_BOB)
        assert set(st) == {"session_id", "pc", "state", "asking"} and st["state"] == "pending"  # no you, no you_idle
        gate.set()
        await join
        assert set((await status(env, sid, OP_BOB))["you_idle"]) == {"ai"}
        await d.close()
    run(go())


def test_you_idle_has_only_the_callers_own_places(env_factory):
    env = env_factory(settings=LIMIT)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "manual"), (OP_BOB, "ai"))
        await env.rewind_activity(100, place(env, sid, OP_BOB))
        alice = (await status(env, sid))["you_idle"]
        bob = (await status(env, sid, OP_BOB))["you_idle"]
        assert set(alice) == {"manual"} and alice["manual"]["idle_s"] < 100
        assert set(bob) == {"ai"} and bob["ai"]["idle_s"] >= 100
        await d.close()
    run(go())


# ------------------------------------------------------------------ an ended session

async def assert_ended(env, sid, why: str, user=OP_ALICE, tools=("support_exec",)) -> None:
    """The whole text: the end, its time and reason, and no clause about a place that left."""
    ended_at = (await status(env, sid, user))["ended_at"]
    assert re.fullmatch(T, ended_at), ended_at
    for name in tools:
        text = await refused(env, name, sid, user)
        assert re.fullmatch(rf"{ERR}session_ended: session {re.escape(sid)} ended at {ended_at} {why}; open a new one", text), text


def test_a_session_that_idled_out_names_the_end_and_the_limit(env_factory):
    env = env_factory(settings={"idle_s": 0.6})

    async def go():
        d, _, sid = await started(env)
        s = sess(env, sid)
        await until(lambda: s.ended.is_set(), 30)
        st = await status(env, sid)
        assert st["state"] == "ended" and st["end_reason"] == "idle" and st["you_idle"] == {}
        assert st["idle_limit_s"] == 0.6  # not rounded to 0, and told for an ended session too
        await assert_ended(env, sid, idle_why(0.6), tools=("support_exec", "support_session_link"))
        await d.close()
    run(go())


def test_two_places_that_idle_out_together_are_told_once(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_ALICE, "manual"))  # ai leaves first: it is the caller without kind
        s = sess(env, sid)
        await env.rewind_activity(700, place(env, sid, kind="manual"), place(env, sid))
        await until(lambda: s.ended.is_set(), 30)
        assert (await status(env, sid))["you_idle"] == {}
        await assert_ended(env, sid, idle_why(600))
        await d.close()
    run(go())


def test_a_call_that_the_end_of_the_session_cuts_is_told_the_end(env):
    async def go():
        d, _, sid = await started(env)
        gate, running = asyncio.Event(), []

        async def cut(m):
            running.append(m)
            await gate.wait()
            return {"ok": False, "error": "session_ended: the support session ended; the process tree was terminated"}
        d.exec_result = cut
        task = asyncio.create_task(call(env, "support_exec", sid))
        await d.wait_for(lambda: running)
        r = await call(env, "support_session_close", sid)
        assert not r["isError"] and r["data"]["ended"] is True, r["text"]
        gate.set()
        text = (await task)["text"]
        assert re.fullmatch(rf"{ERR}session_ended: session {re.escape(sid)} ended at {T} \(operator_close\); "
                            r"the call was cut short; open a new one", text), text
        await d.close()
    run(go())


@pytest.mark.parametrize("limit", [float("inf"), float("nan")], ids=["inf", "nan"])
def test_a_limit_that_is_not_finite_is_told_as_null(env_factory, limit):
    env = env_factory(settings={"idle_s": limit})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        data = await opened(env, pc_id)
        assert data["idle_limit_s"] is None
        assert (await status(env, data["session_id"]))["idle_limit_s"] is None
        await d.close()
    run(go())


def test_a_closed_session_names_the_close_and_no_limit(env):
    async def go():
        d, _, sid = await started(env)
        r = await call(env, "support_session_close", sid)
        assert not r["isError"] and r["data"]["ended"] is True, r["text"]
        await assert_ended(env, sid, r"\(operator_close\)")
        await d.close()
    run(go())


def test_a_place_that_left_before_the_end_is_told_both(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        await idle_out(env, place(env, sid))
        r = await call(env, "support_session_close", sid, OP_BOB)
        assert not r["isError"] and r["data"]["ended"] is True, r["text"]
        ended_at = (await status(env, sid))["ended_at"]
        for name in ("support_exec", "support_session_link"):
            text = await refused(env, name, sid)
            assert re.fullmatch(rf"{ERR}session_ended: session {re.escape(sid)} ended at {ended_at} \(operator_close\); "
                                rf"{left('ai', idle_why(600))}; open a new one", text), text
        await assert_ended(env, sid, r"\(operator_close\)", OP_BOB)  # Bob's own place left with the session
        await d.close()
    run(go())


# ------------------------------------------------------------------ a place that left while the session goes on

def assert_left(text: str, *clauses: str) -> list[str]:
    """``text`` is not_a_participant with exactly these clauses after it, in this order. Returns their times."""
    m = re.fullmatch(rf"{ERR}not_a_participant: you are not connected to this session[^;]*; {'; '.join(clauses)}", text)
    assert m, text
    return list(m.groups())


def test_a_place_that_idled_out_is_told_when_and_why(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        await idle_out(env, place(env, sid))
        for name in ("support_session_status", "support_exec", "support_session_close"):
            text = await refused(env, name, sid)
            assert_left(text, left("ai", idle_why(600)))
            if name != "support_exec":
                assert text.startswith(f"{ERR}{NOT_JOINED}; "), text  # the text of before, the note after it
        assert sess(env, sid).state == "active"
        r = await call(env, "support_exec", sid, OP_BOB)
        assert not r["isError"], r["text"]
        await d.close()
    run(go())


def test_a_rejoined_place_has_no_note_and_the_newest_leave_is_told(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, pc_id, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        await idle_out(env, place(env, sid))
        (first,) = assert_left(await refused(env, "support_session_status", sid), left("ai", idle_why(600)))
        await asyncio.sleep(1.1)  # the times are told to the second
        assert (await opened(env, pc_id))["session_id"] == sid
        await status(env, sid)
        r = await call(env, "support_exec", sid)
        assert not r["isError"], r["text"]
        r = await call(env, "support_session_close", sid)
        assert not r["isError"] and r["data"]["ended"] is False, r["text"]
        (second,) = assert_left(await refused(env, "support_exec", sid), left("ai", r"\(operator_close\)"))
        assert second > first
        await d.close()
    run(go())


def test_two_left_places_are_both_named_and_kind_picks_one(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "manual"), (OP_ALICE, "ai"), (OP_BOB, "ai"))
        await idle_out(env, place(env, sid, kind="manual"), place(env, sid))
        both = (left("ai", idle_why(600)), left("manual", idle_why(600)))
        assert_left(await refused(env, "support_session_close", sid), *both)
        assert_left(await refused(env, "support_session_close", sid, kind="manual"), left("manual", idle_why(600)))
        assert_left(await refused(env, "support_session_close", sid, kind="ai"), left("ai", idle_why(600)))
        await d.close()
    run(go())


def test_the_place_of_the_viewer_link_is_told_only_with_its_kind(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        data = await opened(env, pc_id)
        sid = data["session_id"]
        v = await attach(env, ticket_of(data))  # a person on the AI place's link: a manual place of the same operator
        await v.wait(lambda: v.of("attached"))
        await opened(env, pc_id, OP_BOB)
        r = await call(env, "support_session_close", sid)
        assert not r["isError"] and r["data"]["ended"] is False, r["text"]
        text = await refused(env, "support_session_close", sid)  # only the viewer's place is left
        assert "kind=manual" in text and "support_session_open" not in text and "manual place left" not in text, text
        assert re.search(rf"; {left('ai', r'\(operator_close\)')}$", text), text
        r = await call(env, "support_session_close", sid, kind="manual")
        assert not r["isError"] and r["data"]["ended"] is False, r["text"]
        assert_left(await refused(env, "support_session_close", sid), left("ai", r"\(operator_close\)"))
        assert_left(await refused(env, "support_session_close", sid, kind="manual"), left("manual", r"\(operator_close\)"))
        await v.ws.close()
        await d.close()
    run(go())


def test_a_refused_join_is_not_a_place_that_left(env):
    async def go():
        d, pc_id, sid = await started(env, (OP_BOB, "ai"))
        d.join_consent = "denied"
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "idle limit", "kind": "ai"})
        assert r["isError"], r["text"]
        st = await status(env, sid)
        assert set(st) == {"session_id", "pc", "state", "error"} and st["state"] == "refused", st
        assert "place left" not in await refused(env, "support_exec", sid)
        await d.close()
    run(go())


def test_a_caller_who_was_never_there_gets_no_note(env_factory, monkeypatch):
    monkeypatch.setitem(conftest.MEMBERS, OP_CAROL, "Carol")
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        await idle_out(env, place(env, sid))  # somebody else's place has left
        for name in ("support_session_status", "support_session_link", "support_session_close"):
            assert await refused(env, name, sid, OP_CAROL) == ERR + NOT_JOINED, name
        assert "place left" not in await refused(env, "support_exec", sid, OP_CAROL)
        await d.close()
    run(go())


def test_a_place_that_leaves_during_a_wait_step_is_told_why(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        items = [{"do": "keys", "keys": "a"}, {"do": "wait", "ms": 4000}, {"do": "keys", "keys": "b"}]
        task = asyncio.create_task(call(env, "support_steps", sid, steps=items))
        await until(lambda: "AI_WAIT" in env.journal(), 30)
        await asyncio.sleep(0.3)
        closed = await call(env, "support_session_close", sid)  # the running call holds the idle clock, not the place itself
        assert not closed["isError"] and closed["data"]["ended"] is False, closed["text"]
        r = await task
        assert not r["isError"], r["text"]
        data = r["data"]
        assert data["ok"] is False and data["sent"] == 1 and data["stopped_at"] in (2, 3), data
        last = data["steps"][-1]
        assert last["error"] == "not_a_participant", last
        assert re.search(left("ai", r"\(operator_close\)"), last["message"]), last
        await d.close()
    run(go())


def test_a_place_joined_again_during_a_wait_is_told_why_the_old_one_left(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, pc_id, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        alice = place(env, sid)

        async def begin():  # on the relay's loop: the start of a call that then waits
            c = mcp_tools.Ctx(env.relay, alice.operator, None)
            c.session(sid, kind="ai")
            return c
        c = await env.on_relay_loop(begin)
        closed = await call(env, "support_session_close", sid)
        assert not closed["isError"] and closed["data"]["ended"] is False, closed["text"]
        assert (await opened(env, pc_id))["session_id"] == sid  # joined again meanwhile

        async def after_the_wait():
            with pytest.raises(mcp_tools.ToolError) as refusal:
                mcp_tools._recheck(c, sess(env, sid))
            return str(refusal.value)
        text = await env.on_relay_loop(after_the_wait)
        assert re.fullmatch(rf"not_a_participant: your ai place in this session has ended; {left('ai', r'\(operator_close\)')}", text), text
        await d.close()
    run(go())


# ------------------------------------------------------------------ the tool texts

@pytest.mark.parametrize("tools", [mcp_tools.TOOLS, mcp_tools.TOOLS_CONSENT], ids=["default", "consent"])
def test_the_tool_texts_state_the_idle_rules(tools):
    texts = {t["name"]: t["description"] for t in tools}
    for fact in ("idle_limit_s", "per place", "support_session_link", "background job"):
        assert fact in texts["support_session_status"], fact
    assert "idle_limit_s" in texts["support_session_open"]
