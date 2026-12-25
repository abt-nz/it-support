# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Journal lines of the events a PC reports (PROTOCOL.md §I "Events of the PC"): SAS_FAILED and TARGET_CHANGE have at most 20 lines in a row
per session and kind, then one per 30 seconds. Over that the session follows every event, only the newest one of a kind waits for a line, and
it is written when the limit allows, before any other line of the session, or at its end.

The events are handed to the relay on its own loop, many in one step. The clock of the limit is the test's; the relay's timers stay at 30 real
seconds (the tests run them by hand), except where the timer itself is under test."""
from __future__ import annotations

import asyncio
import re

import pytest

from conftest import MEMBERS, OP_ALICE, OP_BOB, new_daemon, run
from it_support import sessions as sessionsmod
from it_support.journal import JournalError, now_iso
from test_jobs import ai_session, open_as, start, until
from test_quick import launch, live_session, qenv  # noqa: F401 (qenv: a fixture)
from test_target_user_spec import LFEATS, open_for, sid, tdaemon
from test_viewer import attach, open_session, ticket_of

SAS, TARGET = "SAS_FAILED", "TARGET_CHANGE"
LATE = re.compile(r"event_at=(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z) skipped=(\d+)(?: (.*))?")


class Clock:
    """The clock of the limit: it moves only when the test says so."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture()
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(sessionsmod, "pc_event_clock", c)
    return c


# ------------------------------------------------------------------ helpers

async def on_loop(env, fn):
    """Run the plain function ``fn`` on the relay's loop."""
    async def call():
        return fn()
    return await env.on_relay_loop(call)


def session_of(env, session_id):
    return env.relay.sessions.get(session_id)


async def sas(env, s, *details):
    """The PC reports these failed Ctrl+Alt+Del, all in one step of the relay's loop."""
    def send():
        for detail in details:
            env.relay.sessions.on_daemon_error(s.tunnel, {"session_id": s.id, "error": "sas_failed", "detail": detail})
    await on_loop(env, send)


async def moves(env, s, *steps, login=None):
    """The PC reports these changes of user or screen, each ``(win_session, screen)``, all in one step of the relay's loop."""
    async def send():
        for win, screen in steps:
            await env.relay.sessions.on_daemon_session_target(
                s.tunnel, {"session_id": s.id, "screen": screen, "target": {"win_session": win, "sid": None, "login": login}})
    await env.on_relay_loop(send)


def steps(count, first=100):
    """``count`` changes, each different from the one before."""
    return [(first + i, "locked" if i % 2 else "desktop") for i in range(count)]


def moved(win, screen="desktop", login="none"):
    """The detail of a TARGET_CHANGE line without the keys of a late one."""
    return f"win_session={win} target_sid=none login={login} screen={screen}"


def failures(first, last):
    return [f"e{i}" for i in range(first, last + 1)]


async def both_wait(env, s):
    """Both kinds use up their twenty lines, then one event of each waits: the change ``steps(21)[-1]``, then the failure ``e21``.
    In this order, because a line of one kind writes what waits of the other."""
    changes = steps(21)
    await moves(env, s, *changes[:20])
    await sas(env, s, *failures(1, 20))
    await moves(env, s, changes[20])
    await sas(env, s, "e21")
    assert list(s.events_waiting) == [TARGET, SAS]


async def due(env, s, event):
    """The timer of ``event`` runs now, by the test's clock."""
    def go():
        limit = s.event_limits[event]
        if limit.timer is not None:
            limit.timer.cancel()
        s._event_due(event)
    await on_loop(env, go)


def session_lines(env, s) -> list[list[str]]:
    """The journal lines of the session, each split into time, session, operator, event, detail."""
    lines = (ln.split(" | ", 4) for ln in env.journal().splitlines() if ln)
    return [ln for ln in lines if ln[1] == s.id]


def details(env, s, event) -> list[str]:
    return [ln[4] for ln in session_lines(env, s) if ln[3] == event]


def late(detail):
    """(event_at, skipped, the rest or None) of a line that was not written at once, or stands for more than one event."""
    m = LATE.fullmatch(detail)
    assert m, detail
    return m[1], int(m[2]), m[3]


def late_lines(env, s) -> list[list[str]]:
    return [ln for ln in session_lines(env, s) if ln[4].startswith("event_at=")]


async def new_session(env, **dkw):
    d, pc_id, session_id = await ai_session(env, **dkw)
    return d, session_of(env, session_id)


async def ended(env, s):
    await until(lambda: details(env, s, "SESSION_END"))


# ------------------------------------------------------------------ the limit

def test_the_limit_has_its_values():
    assert sessionsmod.PC_EVENT_BURST == 20 and sessionsmod.PC_EVENT_EVERY_S == 30.0
    limit = sessionsmod.PCEventLimit()
    now, lines = 0.0, 0
    while now <= 8 * 3600:
        if limit.wait_s(now) > 0:
            now += limit.wait_s(now)
            continue
        limit.take(now)
        lines += 1
        if lines == 20:
            assert now == 0.0 and limit.full_at == 600.0 and limit.wait_s(now) == 30.0
    assert lines == 20 + 960  # in eight hours


def test_twenty_events_in_a_row_have_their_lines_and_the_rest_wait(env, clock):
    async def go():
        d, _, data = await open_session(env, kind="ai")
        s = session_of(env, data["session_id"])
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        await sas(env, s, *failures(1, 20))
        changes = steps(25)
        await moves(env, s, *changes[:20])
        assert details(env, s, SAS) == [f"detail=e{i}" for i in range(1, 21)]
        assert details(env, s, TARGET) == [moved(win, screen) for win, screen in changes[:20]]
        assert not s.events_waiting
        await sas(env, s, *failures(21, 25))
        await moves(env, s, *changes[20:])
        assert len(details(env, s, SAS)) == 20 and len(details(env, s, TARGET)) == 20
        assert list(s.events_waiting) == [SAS, TARGET]
        # the session and its viewers follow every event
        win, screen = changes[-1]
        assert s.screen == screen and s.target["win_session"] == win and s.last_error["detail"] == "e25"
        await v.wait(lambda: len(v.of("screen")) >= 25 and len(v.of("error")) >= 25)
        assert v.of("screen") == [{"t": "screen", "screen": sc, "login": None} for _, sc in changes]
        assert [m["detail"] for m in v.of("error")] == failures(1, 25)
        await v.ws.close()
        await d.close()
    run(go())


def test_the_waiting_event_is_written_when_the_limit_allows(env, clock):
    async def go():
        d, s = await new_session(env)
        t0 = clock.now
        await sas(env, s, *failures(1, 21))
        limit = s.event_limits[SAS]
        handle = limit.timer
        assert handle is not None
        await sas(env, s, *failures(22, 24))
        before = now_iso()
        await sas(env, s, "e25")
        after = now_iso()
        assert limit.timer is handle  # one timer for the kind
        clock.now = t0 + 29.9
        await due(env, s, SAS)
        assert len(details(env, s, SAS)) == 20 and list(s.events_waiting) == [SAS]
        clock.now = t0 + 30
        await due(env, s, SAS)
        lines = details(env, s, SAS)
        assert len(lines) == 21 and not s.events_waiting
        at, skipped, rest = late(lines[20])
        assert (skipped, rest) == (4, "detail=e25") and before <= at <= after  # the time of the event, not of the line

        await sas(env, s, "e26")  # from now on one per 30 s
        clock.now = t0 + 59.9
        await due(env, s, SAS)
        assert len(details(env, s, SAS)) == 21
        clock.now = t0 + 60
        await due(env, s, SAS)
        assert late(details(env, s, SAS)[21])[1:] == (0, "detail=e26")
        await due(env, s, SAS)
        assert len(details(env, s, SAS)) == 22  # nothing waits, nothing is written

        clock.now += 600  # quiet for so long: twenty in a row again
        await sas(env, s, *failures(100, 119))
        assert details(env, s, SAS)[22:] == [f"detail=e{i}" for i in range(100, 120)]
        await sas(env, s, "e120")
        assert len(details(env, s, SAS)) == 42 and list(s.events_waiting) == [SAS]
        await d.close()
    run(go())


def test_each_kind_and_each_session_has_its_own_limit(env, clock):
    async def go():
        d1, s1 = await new_session(env)
        d2, pc2 = await new_daemon(env)
        await d2.connect()
        s2 = session_of(env, (await open_as(env, OP_BOB, pc2, kind="ai"))["session_id"])
        await sas(env, s1, *failures(1, 20))
        await moves(env, s1, *steps(20))
        await sas(env, s1, "e21")
        await sas(env, s2, *failures(1, 20))
        await moves(env, s2, *steps(21))
        for s in (s1, s2):
            assert len(details(env, s, SAS)) == 20 and len(details(env, s, TARGET)) == 20
        assert list(s1.events_waiting) == [SAS] and list(s2.events_waiting) == [TARGET]
        await d1.close()
        await d2.close()
    run(go())


@pytest.mark.parametrize("again", [False, True], ids=["in_order", "the_first_kind_again"])
def test_the_waiting_lines_stand_before_the_line_of_an_action(env, clock, again):
    async def go():
        d, s = await new_session(env)
        t0 = clock.now
        await both_wait(env, s)
        if again:  # the change is now the newer of the two waiting events
            await moves(env, s, (200, "desktop"))
        r = await env.tool("support_type", {"session_id": s.id, "text": "hello"})
        assert not r["isError"], r["text"]
        lines = session_lines(env, s)
        order = [SAS, TARGET] if again else [TARGET, SAS]
        assert [ln[3] for ln in lines][-3:] == [*order, "AI_TYPE"]
        written = {ln[3]: late(ln[4])[1:] for ln in lines[-3:-1]}
        assert written[SAS] == (0, "detail=e21")
        assert written[TARGET] == ((1, moved(200)) if again else (0, moved(*steps(21)[-1])))
        assert len(details(env, s, "AI_TYPE")) == 1 and len(late_lines(env, s)) == 2 and not s.events_waiting

        await due(env, s, TARGET)  # the armed timer finds nothing
        await due(env, s, SAS)
        assert session_lines(env, s) == lines
        clock.now = t0 + 30  # a line written early took nothing from the limit
        await moves(env, s, (300, "desktop"))
        assert details(env, s, TARGET)[-1] == moved(300) and not s.events_waiting
        await d.close()
    run(go())


def test_a_change_back_to_the_last_journaled_target_is_written(env, clock):
    async def go():
        d, s = await new_session(env)
        changes = steps(20)
        await moves(env, s, *changes)
        await moves(env, s, (200, "desktop"), changes[-1])
        assert s.target["win_session"] == changes[-1][0] and len(details(env, s, TARGET)) == 20
        clock.now += 30
        await due(env, s, TARGET)
        lines = details(env, s, TARGET)
        assert len(lines) == 21 and late(lines[20])[1:] == (1, lines[19])
        await d.close()
    run(go())


def test_a_direct_line_in_place_of_a_waiting_one_says_so(env, clock):
    async def go():
        d, s = await new_session(env)
        await sas(env, s, *failures(1, 21))
        clock.now += 30  # the limit is free, the timer has not run yet
        await sas(env, s, "e22")
        lines = details(env, s, SAS)
        assert len(lines) == 21 and late(lines[20])[1:] == (1, "detail=e22") and not s.events_waiting
        await due(env, s, SAS)
        assert len(details(env, s, SAS)) == 21
        await d.close()
    run(go())


@pytest.mark.parametrize("detail, direct, rest", [
    ("event_at=x skipped=9", 'detail="event_at=x skipped=9"', 'detail="event_at=x skipped=9"'),
    ("", "", None),
], ids=["looks_like_the_keys", "none"])
def test_the_keys_of_a_late_line_stand_before_the_pc_s_detail(env, clock, detail, direct, rest):
    async def go():
        d, s = await new_session(env)
        await sas(env, s, detail, *failures(2, 20), detail)
        assert details(env, s, SAS)[0] == direct
        clock.now += 30
        await due(env, s, SAS)
        assert late(details(env, s, SAS)[20])[1:] == (0, rest)
        await d.close()
    run(go())


def test_the_login_of_a_late_line_cannot_look_like_the_keys(env, clock):
    async def go():
        d, s = await new_session(env)
        await moves(env, s, *steps(20))
        await moves(env, s, (7, "desktop"), login="a skipped=9")
        clock.now += 30
        await due(env, s, TARGET)
        assert late(details(env, s, TARGET)[20])[1:] == (0, moved(7, login="a?skipped?9"))
        await d.close()
    run(go())


def test_the_timer_writes_a_waiting_line_by_itself(env, clock, monkeypatch):
    monkeypatch.setattr(sessionsmod, "PC_EVENT_EVERY_S", 0.25)  # exact in binary: the burst of 20 has no rounding error

    async def go():
        d, s = await new_session(env)

        def send():
            for detail in failures(1, 21):
                env.relay.sessions.on_daemon_error(s.tunnel, {"session_id": s.id, "error": "sas_failed", "detail": detail})
            return s.event_limits[SAS].timer
        first = await on_loop(env, send)
        assert first is not None
        # run while the clock of the limit stands still, the timer writes nothing and is armed again
        await until(lambda: s.event_limits[SAS].timer not in (None, first))
        assert len(details(env, s, SAS)) == 20
        clock.now += 10_000
        await until(lambda: len(details(env, s, SAS)) == 21)
        assert late(details(env, s, SAS)[20])[1:] == (0, "detail=e21") and not s.events_waiting
        await d.close()
    run(go())


def test_a_session_target_that_overtakes_the_open_answer_is_one_event(env_factory, clock):
    env = env_factory(settings={"open_wait_s": 60.0})

    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        gate = asyncio.Event()
        real = d._session_start

        async def held(m):
            async def answer():
                await gate.wait()
                await real(m)
            d._later(answer())
        d._session_start = held
        task = asyncio.create_task(open_for(env, pc_id, mode="no_prompt"))
        await until(lambda: any(m["t"] == "session_start" for m in d.received))
        session_id = next(m["session_id"] for m in d.received if m["t"] == "session_start")
        await d.send_session_target({"win_session": 7, "sid": sid(1010), "login": "EXAMPLE\\carol"}, "desktop", session_id=session_id)
        s = session_of(env, session_id)
        await until(lambda: s.pending_target is not None)
        gate.set()
        r = await task
        assert not r["isError"], r["text"]
        first = f"win_session=7 target_sid={sid(1010)} login=EXAMPLE?carol screen=desktop"
        await until(lambda: details(env, s, TARGET))
        assert details(env, s, TARGET) == [first]
        await moves(env, s, *steps(20))  # nineteen more have their lines at once
        assert len(details(env, s, TARGET)) == 20 and list(s.events_waiting) == [TARGET]
        await d.close()
    run(go())


def test_a_quick_notify_line_stands_behind_a_waiting_line(qenv, clock, monkeypatch):
    env = qenv
    entered, release = [], []

    async def notify(*args, **kwargs):
        entered.append(1)
        while not release:
            await asyncio.sleep(0.01)
        return "ok"
    monkeypatch.setattr(env.relay.notifier, "notify", notify)

    async def go():
        d, pc_id, _ = await launch(env)
        s = await live_session(env, pc_id)
        await until(lambda: entered)
        await sas(env, s, *failures(1, 21))
        assert list(s.events_waiting) == [SAS]
        release.append(1)
        await until(lambda: details(env, s, "QUICK_NOTIFY"))
        lines = session_lines(env, s)
        assert [ln[3] for ln in lines][-2:] == [SAS, "QUICK_NOTIFY"]
        assert late(lines[-2][4])[1:] == (0, "detail=e21")
        await d.close()
    run(go())


# ------------------------------------------------------------------ the end of the session

async def timers_of(env, s):
    return await on_loop(env, lambda: [limit.timer for limit in s.event_limits.values()])


async def assert_nothing_later(env, s, clock, handles):
    """The timers of an ended session are cancelled, and a late one writes nothing."""
    assert len(handles) == 2 and all(h is not None and h.cancelled() for h in handles)
    assert await timers_of(env, s) == [None, None]
    lines = session_lines(env, s)
    clock.now += 10_000
    await due(env, s, SAS)
    await due(env, s, TARGET)
    assert session_lines(env, s) == lines


@pytest.mark.parametrize("how", ["operator", "pc", "tunnel"])
def test_the_end_writes_what_waits_before_session_end(env, clock, how):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        await open_as(env, OP_ALICE, pc_id, kind="ai")
        s = session_of(env, (await open_as(env, OP_BOB, pc_id, kind="ai"))["session_id"])
        r = await env.tool("support_session_close", {"session_id": s.id})  # the opener leaves: Bob leads the session
        assert not r["isError"], r["text"]
        await both_wait(env, s)
        handles = await timers_of(env, s)
        if how == "operator":
            r = await env.tool("support_session_close", {"session_id": s.id}, user=OP_BOB)
            assert not r["isError"], r["text"]
        elif how == "pc":
            await d.end_session("client_abort")
        else:
            await d.close()
        await ended(env, s)
        last = session_lines(env, s)[-3:]
        assert [ln[3] for ln in last] == [TARGET, SAS, "SESSION_END"]
        assert [ln[2] for ln in last] == [MEMBERS[OP_BOB]] * 3
        assert late_lines(env, s) == last[:2]  # once each
        assert late(last[1][4])[1:] == (0, "detail=e21")
        await assert_nothing_later(env, s, clock, handles)
        await d.close()
    run(go())


def assert_late_lines_before(env, s, event, prefix=""):
    """Both waiting lines stand before the line of ``event`` whose detail begins with ``prefix``, under the name of SESSION_END."""
    lines = session_lines(env, s)
    waiting = [i for i, ln in enumerate(lines) if ln[4].startswith("event_at=")]
    (other,) = [i for i, ln in enumerate(lines) if ln[3] == event and ln[4].startswith(prefix)]
    (end,) = [i for i, ln in enumerate(lines) if ln[3] == "SESSION_END"]
    assert [lines[i][3] for i in waiting] == [TARGET, SAS], lines
    assert waiting[1] < other < end, lines
    assert {lines[i][2] for i in waiting} == {lines[end][2]}


@pytest.mark.parametrize("how", ["operator", "pc"])
def test_the_end_writes_what_waits_before_the_line_of_a_killed_job(env, clock, how):
    async def go():
        d, s = await new_session(env)
        d.job_script = {"hold": True}
        await start(env, s.id)
        await both_wait(env, s)
        handles = await timers_of(env, s)
        if how == "operator":
            r = await env.tool("support_session_close", {"session_id": s.id, "kill_jobs": True})
            assert not r["isError"], r["text"]
        else:
            await d.end_session("client_abort")
        await ended(env, s)
        assert_late_lines_before(env, s, "JOB_END")
        await assert_nothing_later(env, s, clock, handles)
        await d.close()
    run(go())


def test_the_end_writes_what_waits_before_the_end_line_of_viewer_control(env, clock):
    async def go():
        d, _, data = await open_session(env)
        s = session_of(env, data["session_id"])
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        key = {"k": "key", "code": "KeyA", "down": True}
        await v.send({"t": "input", "ev": [key, {**key, "down": False}]})
        await d.wait_for(lambda: d.inputs)
        await both_wait(env, s)
        handles = await timers_of(env, s)
        await d.end_session("client_abort")
        await ended(env, s)
        assert_late_lines_before(env, s, "VIEWER_CONTROL", "phase=end")
        await assert_nothing_later(env, s, clock, handles)
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ a journal that fails for a waiting line

def refuse_late_lines(env, monkeypatch, event) -> list[str]:
    """The journal refuses the late line of ``event``; the list holds the details it was asked to write."""
    real = env.relay.journal.append
    tried = []

    def append(*args, **kwargs):
        if args[4] == event and str(args[5]).startswith("event_at="):
            tried.append(args[5])
            raise JournalError("journal not writable (OSError)")
        return real(*args, **kwargs)
    monkeypatch.setattr(env.relay.journal, "append", append)
    return tried


def test_a_line_that_fails_from_the_timer_ends_the_session(env, clock, monkeypatch):
    async def go():
        d, s = await new_session(env)
        await sas(env, s, *failures(1, 21))
        tried = refuse_late_lines(env, monkeypatch, SAS)
        clock.now += 30
        await due(env, s, SAS)
        await ended(env, s)
        assert "reason=journal_failed" in details(env, s, "SESSION_END")[0]
        assert len(tried) == 1 and len(details(env, s, SAS)) == 20
        await d.close()
    run(go())


def test_a_waiting_line_that_fails_refuses_the_action(env, clock, monkeypatch):
    async def go():
        d, s = await new_session(env)
        await both_wait(env, s)
        tried = refuse_late_lines(env, monkeypatch, TARGET)
        r = await env.tool("support_type", {"session_id": s.id, "text": "hello"})
        assert r["isError"] and "journal" in r["text"], r["text"]
        await ended(env, s)
        await d.wait_for(lambda: d.stopped_by_relay)
        assert d.inputs == [] and details(env, s, "AI_TYPE") == []  # nothing went to the PC
        assert "reason=journal_failed" in details(env, s, "SESSION_END")[0]
        assert len(tried) == 1 and len(details(env, s, TARGET)) == 20
        (line,) = late_lines(env, s)  # the other kind had its one try at the end
        assert line[3] == SAS and late(line[4])[1:] == (0, "detail=e21")
        await d.close()
    run(go())


def test_a_waiting_line_that_fails_at_the_end_does_not_stop_the_end(env, clock, monkeypatch):
    async def go():
        d, s = await new_session(env)
        await both_wait(env, s)
        tried = refuse_late_lines(env, monkeypatch, TARGET)
        r = await env.tool("support_session_close", {"session_id": s.id})
        assert not r["isError"], r["text"]
        await ended(env, s)
        assert "reason=operator_close" in details(env, s, "SESSION_END")[0] and s.end_reason == "operator_close"
        assert len(tried) == 1 and len(details(env, s, TARGET)) == 20
        (line,) = late_lines(env, s)
        assert line[3] == SAS
        await d.close()
    run(go())
