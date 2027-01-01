# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The journal line that tells the outcome of a join the relay gives up on by itself: PARTICIPANT_LEAVE by=relay with the reason
timeout, join_failed or cancelled, exactly once, and none where another line already tells the outcome."""
from __future__ import annotations

import asyncio

import pytest

from conftest import IDLE_CLOCK, OP_ALICE, OP_BOB, new_daemon, run
from it_support.auth import Operator
from it_support.journal import JournalError
from it_support.sessions import SessionError
from test_multi_operator import journal_rows, open_as, sess, until
from test_open_pending import requests_over

# SHORT: the join runs out by itself. HELD: nothing runs out under a test.
SHORT = {**IDLE_CLOCK, "consent_timeout_s": 1.0, "open_wait_s": 3.0}
HELD = {**IDLE_CLOCK, "consent_timeout_s": 60.0, "open_wait_s": 90.0}
BOOM = "boom-text-of-the-exception"


@pytest.fixture()
def held(env_factory):
    return env_factory(settings=dict(HELD))


@pytest.fixture()
def short(env_factory):
    return env_factory(settings=dict(SHORT))


async def running(env, **dkw):
    """Alice's session on a connected fake daemon; Bob exists and may join it. -> (daemon, pc_id, session)."""
    d, pc_id = await new_daemon(env, **dkw)
    await d.connect()
    a = await open_as(env, OP_ALICE, pc_id, kind="ai")
    assert not a["isError"], a["text"]
    env.token_for(OP_BOB)  # creates the operator: the join below does not come through a tool, and the watchdog drops an unknown one
    return d, pc_id, sess(env, a["data"]["session_id"])


async def start_join(env, pc_id: str) -> asyncio.Task:
    """Bob's join as a task of the relay's loop."""
    async def go():
        return asyncio.get_running_loop().create_task(env.relay.sessions.open_participant(
            Operator(OP_BOB, "Bob"), env.relay.store.pc(pc_id), "join outcome test", "ask", "manual"))
    return await env.on_relay_loop(go)


async def ended_with(env, task: asyncio.Task) -> BaseException:
    """What the join raised to its caller."""
    async def go():
        done, _ = await asyncio.wait({task}, timeout=30)
        assert done, "the join did not end"
        if task.cancelled():
            return asyncio.CancelledError()
        assert task.exception() is not None, "the join did not fail"
        return task.exception()
    return await env.on_relay_loop(go)


async def cancel(env, task: asyncio.Task) -> BaseException:
    async def go():
        task.cancel()
    await env.on_relay_loop(go)
    return await ended_with(env, task)


def bob(s):
    (p,) = [p for p in list(s.participants.values()) if p.operator.user_id == OP_BOB]
    return p


def lines(env, event: str) -> list[tuple[str, str]]:
    """(operator, detail) of every journal line of this event."""
    return [(r[2], r[4]) for r in journal_rows(env) if r[3] == event]


def db_reason(env, s, pid: str) -> str:
    (row,) = [r for r in env.relay.store.session_participants(s.id) if r["pid"] == pid]
    assert row["state"] == "left", dict(row)
    return row["leave_reason"]


def assert_outcome(env, s, reason: str, *, row: bool = True) -> None:
    p = bob(s)
    assert lines(env, "PARTICIPANT_LEAVE") == [("Bob", f"pid={p.pid} by=relay reason={reason}")], env.journal()
    assert p.state == "left" and p.left_reason == reason
    if row:
        assert db_reason(env, s, p.pid) == reason


async def assert_goes_on(env, s) -> None:
    assert s.state == "active" and [p.operator.user_id for p in s.live_participants()] == [OP_ALICE]
    assert not lines(env, "SESSION_END")
    r = await env.tool("support_clipboard_get", {"session_id": s.id})
    assert not r["isError"], r["text"]


async def told(d) -> None:
    """The PC has been told to drop the joiner."""
    await d.wait_for(lambda: d.leaves, 30)
    if d.joins:  # none when the relay failed before it asked
        assert d.leaves[0]["participant_id"] == d.joins[0]["participant_id"]


def refuse_lines(env, monkeypatch, event: str) -> list[str]:
    """The journal cannot write lines of this event. -> the details of the refused writes."""
    real, refused = env.relay.journal.append, []

    def append(pc_name, pc_id, session_id, operator, ev, detail="", **kw):
        if ev == event and operator == "Bob":
            refused.append(detail)
            raise JournalError("journal not writable (OSError)")
        return real(pc_name, pc_id, session_id, operator, ev, detail, **kw)
    monkeypatch.setattr(env.relay.journal, "append", append)
    return refused


def fail_request(s, monkeypatch, kind: str) -> None:
    """The relay's own request of this kind to the PC raises before anything is sent."""
    real = s.tunnel.request

    async def request(t, *args, **kw):
        if t == kind:
            raise RuntimeError(BOOM)
        return await real(t, *args, **kw)
    monkeypatch.setattr(s.tunnel, "request", request)


def hang_first_leave(env, monkeypatch) -> list:
    """The relay's first word to the PC that a joiner is gone never comes back: no limit of its own can end the wait, so the
    cancel of a test always finds the join there. -> non-empty once the relay waits."""
    real, waiting = env.relay.sessions._notify_leave, []

    async def notify(s, p, reason):
        if not waiting:
            waiting.append(reason)
            await asyncio.Event().wait()
        await real(s, p, reason)
    monkeypatch.setattr(env.relay.sessions, "_notify_leave", notify)
    return waiting


def fail_after_grant(env, monkeypatch) -> None:
    real = env.relay.store.participant_update

    def update(session_id, pid, *, state, reason=None):
        if state == "active":
            raise RuntimeError(BOOM)
        return real(session_id, pid, state=state, reason=reason)
    monkeypatch.setattr(env.relay.store, "participant_update", update)


# ------------------------------------------------------------------ the three outcomes

def test_a_join_the_pc_never_answers_is_told_as_timeout(short):
    env = short

    async def go():
        d, pc_id, s = await running(env, join_consent="timeout")
        exc = await ended_with(env, await start_join(env, pc_id))
        assert isinstance(exc, SessionError) and exc.code == "timeout", repr(exc)
        assert_outcome(env, s, "timeout")
        await told(d)
        await assert_goes_on(env, s)
        await d.close()
    run(go())


@pytest.mark.parametrize("fault", ["insert", "request", "after_grant"])
def test_a_failure_of_the_relay_is_told_as_join_failed(held, monkeypatch, fault):
    env = held

    async def go():
        d, pc_id, s = await running(env)
        if fault == "insert":
            def broken(session_id, p):
                raise RuntimeError(BOOM)
            monkeypatch.setattr(env.relay.store, "participant_insert", broken)
        elif fault == "request":
            fail_request(s, monkeypatch, "session_join")
        else:
            fail_after_grant(env, monkeypatch)
        exc = await ended_with(env, await start_join(env, pc_id))
        assert isinstance(exc, RuntimeError) and str(exc) == BOOM, repr(exc)
        assert_outcome(env, s, "join_failed", row=fault != "insert")  # no row was made when the insert failed
        assert BOOM not in env.journal()
        if fault == "after_grant":
            assert ("Bob", f"result=granted pid={bob(s).pid}") in lines(env, "CONSENT")
        if fault != "insert":
            await told(d)
        await assert_goes_on(env, s)
        await d.close()
    run(go())


def test_a_cancelled_join_is_told_as_cancelled(held):
    env = held

    async def go():
        d, pc_id, s = await running(env, join_consent="timeout")
        task = await start_join(env, pc_id)
        await d.wait_for(lambda: d.joins, 30)
        assert isinstance(await cancel(env, task), asyncio.CancelledError)
        assert_outcome(env, s, "cancelled")
        await told(d)
        await assert_goes_on(env, s)
        await d.close()
    run(go())


# ------------------------------------------------------------------ the first outcome stands

def test_a_cancel_while_the_pc_is_told_of_a_timeout_keeps_the_timeout(short, monkeypatch):
    env = short

    async def go():
        d, pc_id, s = await running(env, join_consent="timeout")
        waiting = hang_first_leave(env, monkeypatch)
        task = await start_join(env, pc_id)
        await until(lambda: waiting)
        assert isinstance(await cancel(env, task), asyncio.CancelledError)
        assert_outcome(env, s, "timeout")
        await assert_goes_on(env, s)
        await d.close()
    run(go())


def test_a_cancel_while_the_pc_is_told_of_a_refusal_adds_no_line(held, monkeypatch):
    env = held

    async def go():
        d, pc_id, s = await running(env, join_consent="omit")  # ok without consent: a refusal the relay writes, then tells the PC
        waiting = hang_first_leave(env, monkeypatch)
        task = await start_join(env, pc_id)
        await until(lambda: waiting)
        assert isinstance(await cancel(env, task), asyncio.CancelledError)
        p = bob(s)
        assert len(lines(env, "CONSENT")) == 2 and not lines(env, "PARTICIPANT_LEAVE"), env.journal()  # Alice's and Bob's
        assert p.state == "left" and p.left_reason == db_reason(env, s, p.pid) == "denied"
        await assert_goes_on(env, s)
        await d.close()
    run(go())


# ------------------------------------------------------------------ outcomes another line tells

@pytest.mark.parametrize("answer", ["denied", "helper_failed", "omit", "access_ended"])
def test_a_refusal_is_told_by_consent_alone(held, monkeypatch, answer):
    env = held

    async def go():
        d, pc_id, s = await running(env)
        if answer == "access_ended":
            monkeypatch.setattr(env.relay.sessions, "_still_allowed", lambda p, pc: False)
        else:
            d.join_consent = answer
        exc = await ended_with(env, await start_join(env, pc_id))
        assert isinstance(exc, SessionError), repr(exc)
        assert [who for who, detail in lines(env, "CONSENT") if f"pid={bob(s).pid}" in detail] == ["Bob"]
        assert not lines(env, "PARTICIPANT_LEAVE"), env.journal()
        await assert_goes_on(env, s)
        await d.close()
    run(go())


def test_a_withdrawn_join_has_one_leave_line(held):
    env = held

    async def go():
        d, pc_id, s = await running(env)
        d.join_gate = asyncio.Event()
        r = await open_as(env, OP_BOB, pc_id, wait_s=0)
        assert not r["isError"] and r["data"]["state"] == "pending", r["text"]
        await d.wait_for(lambda: d.joins, 30)
        r = await env.tool("support_session_close", {"session_id": s.id}, user=OP_BOB)
        assert not r["isError"], r["text"]
        d.join_gate.set()
        await requests_over(env)
        (line,) = lines(env, "PARTICIPANT_LEAVE")
        assert line[0] == "Bob" and f"pid={bob(s).pid} " in line[1] and "by=relay" not in line[1], line
        await assert_goes_on(env, s)
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["pc_offline", "session_closed"])
def test_a_session_that_ends_under_a_join_is_told_by_session_end(held, how):
    env = held

    async def go():
        d, pc_id, s = await running(env)
        d.join_gate = asyncio.Event()  # the PC user's answer
        task = await start_join(env, pc_id)
        await d.wait_for(lambda: d.joins, 30)
        if how == "pc_offline":
            await d.close()
        else:
            r = await env.tool("support_session_close", {"session_id": s.id})
            assert not r["isError"], r["text"]
            d.join_gate.set()  # the answer comes after the session ended
        exc = await ended_with(env, task)
        assert isinstance(exc, SessionError), repr(exc)
        await until(lambda: s.state == "ended")
        assert len(lines(env, "SESSION_END")) == 1 and not lines(env, "PARTICIPANT_LEAVE"), env.journal()
        await d.close()
    run(go())


def test_a_join_cancelled_over_a_closed_tunnel_is_left_to_session_end(held):
    env = held

    async def go():
        d, pc_id, s = await running(env, join_consent="timeout")
        task = await start_join(env, pc_id)
        await d.wait_for(lambda: d.joins, 30)

        async def close_and_cancel():  # one step of the relay's loop: the join ends before the session does
            s.tunnel.closed = True
            task.cancel()
        await env.on_relay_loop(close_and_cancel)
        assert isinstance(await ended_with(env, task), asyncio.CancelledError)
        p = bob(s)
        assert s.state == "active" and p.state == "left" and p.left_reason == db_reason(env, s, p.pid) == "cancelled"
        assert not lines(env, "PARTICIPANT_LEAVE"), env.journal()
        await d.close()
        await until(lambda: s.state == "ended")
        assert len(lines(env, "SESSION_END")) == 1 and not lines(env, "PARTICIPANT_LEAVE"), env.journal()
    run(go())


def test_a_join_that_was_not_journaled_has_no_leave_line(held, monkeypatch):
    env = held

    async def go():
        d, pc_id, s = await running(env)
        refused = refuse_lines(env, monkeypatch, "PARTICIPANT_JOIN")
        exc = await ended_with(env, await start_join(env, pc_id))
        assert isinstance(exc, SessionError) and exc.code == "journal_unavailable", repr(exc)
        await until(lambda: s.state == "ended")
        assert len(refused) == 1 and not lines(env, "PARTICIPANT_LEAVE"), env.journal()
        await d.close()
    run(go())


# ------------------------------------------------------------------ a journal that cannot be written

@pytest.mark.parametrize("how", ["timeout", "join_failed", "cancelled"])
def test_an_outcome_line_that_cannot_be_written_ends_the_session(env_factory, monkeypatch, how):
    env = env_factory(settings=dict(SHORT if how == "timeout" else HELD))

    async def go():
        d, pc_id, s = await running(env, join_consent="timeout")
        refused = refuse_lines(env, monkeypatch, "PARTICIPANT_LEAVE")
        if how == "join_failed":
            fail_request(s, monkeypatch, "session_join")
        task = await start_join(env, pc_id)
        if how == "cancelled":
            await d.wait_for(lambda: d.joins, 30)
            exc = await cancel(env, task)
            assert isinstance(exc, asyncio.CancelledError), repr(exc)
        else:
            exc = await ended_with(env, task)
            if how == "timeout":
                assert isinstance(exc, SessionError) and exc.code == "timeout", repr(exc)
            else:
                assert isinstance(exc, RuntimeError) and str(exc) == BOOM, repr(exc)
        await until(lambda: s.state == "ended")
        assert s.end_reason == "journal_failed"
        assert refused == [f"pid={bob(s).pid} by=relay reason={how}"]  # tried once
        await d.close()
    run(go())


@pytest.mark.parametrize("answer", ["denied", "grant"])
def test_a_consent_line_that_cannot_be_written_is_not_followed_by_a_leave_line(held, monkeypatch, answer):
    env = held

    async def go():
        d, pc_id, s = await running(env)
        d.join_consent = answer
        refused = refuse_lines(env, monkeypatch, "CONSENT")
        exc = await ended_with(env, await start_join(env, pc_id))
        assert isinstance(exc, SessionError) and exc.code == ("denied" if answer == "denied" else "journal_unavailable"), repr(exc)
        await until(lambda: s.state == "ended")
        assert s.end_reason == "journal_failed" and len(refused) == 1
        assert not lines(env, "PARTICIPANT_LEAVE"), env.journal()
        await d.close()
    run(go())
