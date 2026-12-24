# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""VIEWER_CONTROL: the journal lines of the periods in which a person controls the PC from the web viewer. One start line and one end
line per period and per place; pointer movement alone is forwarded without a line; the end line holds counts, never what was typed; and
every forwarded control event lies between a start line and its end line."""
from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time

import pytest
import websockets

from conftest import MEMBERS, OP_ALICE, OP_BOB, new_daemon, run
from it_support import sessions, viewer_ws
from it_support.journal import JournalError
from test_multi_operator import two, until
from test_target_user_spec import LFEATS, open_ok, tdaemon
from test_viewer import Viewer, attach, open_session, ticket_of

ALICE, BOB = MEMBERS[OP_ALICE], MEMBERS[OP_BOB]
# Settings of a test that holds the tunnel's send lock: nothing but the event under test may be waiting for it, and a PC that streams
# nothing must not end the session.
QUIET = {"heartbeat_s": 60.0, "dead_after_s": 120.0, "stream_start_s": 60.0}

START = re.compile(r"phase=start pid=(?P<pid>p_[0-9a-f]{10})")
END = re.compile(
    r"phase=end pid=(?P<pid>p_[0-9a-f]{10}) duration_s=(?P<duration_s>\d+) last_input=(?P<last_input>\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ)"
    r" clicks=(?P<clicks>\d+) wheel=(?P<wheel>\d+) keys=(?P<keys>\d+) sas=(?P<sas>\d+)"
)

MOVE = {"k": "move", "x": 10, "y": 20}
DOWN = {"k": "down", "b": "left"}
UP = {"k": "up", "b": "left"}
KEY = {"k": "key", "code": "KeyA", "down": True}
KEY_UP = {"k": "key", "code": "KeyA", "down": False}


# ------------------------------------------------------------------ harness

def rows(env) -> list[list[str]]:
    """Every journal line, split into time, session, operator, event, detail."""
    return [ln.split(" | ", 4) for ln in env.journal().splitlines() if ln]


def control(env, pid: str | None = None) -> list[tuple[str, str]]:
    """(operator, detail) of the VIEWER_CONTROL lines, of one place when ``pid`` is given."""
    return of_place([(r[2], r[4]) for r in rows(env) if r[3] == "VIEWER_CONTROL"], pid)


def of_place(lines, pid: str | None):
    return [ln for ln in lines if pid is None or f"pid={pid}" in ln[1].split()]


def phases(lines) -> list[str]:
    return [detail.split(" ", 1)[0].removeprefix("phase=") for _, detail in lines]


def assert_paired(lines) -> None:
    """The lines of one place are strictly start, end, start, end, ..., each in the exact format."""
    assert phases(lines) == ["start", "end"] * (len(lines) // 2), lines
    for _, detail in lines:
        assert (START if detail.startswith("phase=start") else END).fullmatch(detail), detail


def ends(env, pid: str | None = None) -> list[dict[str, str]]:
    out = []
    for _, detail in control(env, pid):
        if detail.startswith("phase=end"):
            m = END.fullmatch(detail)
            assert m, detail
            out.append(m.groupdict())
    return out


def counts(end: dict[str, str]) -> tuple[int, int, int, int]:
    return int(end["clicks"]), int(end["wheel"]), int(end["keys"]), int(end["sas"])


def index_of(env, event: str, *, operator: str | None = None, detail: str = "") -> int:
    """The place in the journal of the only line of this kind."""
    found = [i for i, r in enumerate(rows(env)) if r[3] == event and (operator is None or r[2] == operator) and r[4].startswith(detail)]
    assert len(found) == 1, (event, operator, detail, rows(env))
    return found[0]


async def on_loop(env, fn):
    """Run the plain function ``fn`` on the relay's loop."""
    async def call():
        return fn()
    return await env.on_relay_loop(call)


async def send_input(v: Viewer, *events) -> None:
    await v.send({"t": "input", "ev": list(events)})


async def forwarded(d, n: int) -> None:
    await d.wait_for(lambda: len(d.inputs) >= n)


async def attached(env, data) -> tuple[Viewer, str]:
    """Attach a viewer; return it with the pid of its place."""
    v = await attach(env, ticket_of(data))
    await v.wait(lambda: v.of("attached"))
    return v, v.of("attached")[0]["participant_id"]


async def viewing(env, **dkw):
    """A manual session with one attached viewer: (daemon, pc_id, session data, viewer, pid)."""
    d, pc_id, data = await open_session(env, **dkw)
    v, pid = await attached(env, data)
    return d, pc_id, data, v, pid


async def quiet_viewing(env, *, places: int = 1):
    """A PC that streams nothing, ``places`` operators in its session and a viewer of the LAST one only: (daemon, pc_id, data of that
    place, viewer, pid). Once the viewer's screen_config is at the PC, the relay sends it nothing by itself."""
    d, pc_id = await new_daemon(env)
    d.stream_allowed = False
    await d.connect()
    data = None
    for user in (OP_ALICE, OP_BOB)[:places]:
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "viewer control", "kind": "manual"}, user=user)
        assert not r["isError"], r["text"]
        data = r["data"]
    v, pid = await attached(env, data)
    await d.wait_for(lambda: d.screen_configs and d.screen_configs[-1]["fps_max"] == 15)
    return d, pc_id, data, v, pid


async def close(env, data, user: str = OP_ALICE) -> None:
    r = await env.tool("support_session_close", {"session_id": data["session_id"]}, user=user)
    assert not r["isError"], r["text"]


def wire(env, pc_id):
    """(tunnel, sent): for every input frame put on the PC's socket, its events and the control lines the journal held AT THAT MOMENT."""
    tunnel = env.relay.registry.get(pc_id)
    sent: list[tuple[list[dict], list[tuple[str, str]]]] = []
    real = tunnel.ws.send_text

    async def send_text(data):
        m = json.loads(data)
        if m.get("t") == "input":
            sent.append((m["ev"], control(env)))
        await real(data)
    tunnel.ws.send_text = send_text
    return tunnel, sent


def assert_sent_inside_a_period(sent, pid: str) -> None:
    for events, lines in sent:
        if any(e["k"] != "move" for e in events):
            seen = phases(of_place(lines, pid))
            assert seen and seen[-1] == "start", (events, lines)


def break_journal(env, monkeypatch, phase: str) -> list[str]:
    """Every VIEWER_CONTROL line of this phase fails; returns the details that were tried."""
    real = env.relay.journal.append
    tried: list[str] = []

    def append(pc_name, pc_id, session_id, operator, event, detail="", **kw):
        if event == "VIEWER_CONTROL" and detail.startswith(f"phase={phase}"):
            tried.append(detail)
            raise JournalError("journal not writable (OSError)")
        return real(pc_name, pc_id, session_id, operator, event, detail, **kw)
    monkeypatch.setattr(env.relay.journal, "append", append)
    return tried


def set_pause(monkeypatch, seconds: float) -> None:
    monkeypatch.setattr(sessions, "VIEWER_CONTROL_PAUSE_S", seconds)


async def soft_until(pred, timeout: float) -> None:
    """Give the relay ``timeout`` to reach ``pred``; it may also rightly wait for the send that the test holds back."""
    end = asyncio.get_running_loop().time() + timeout
    while not pred() and asyncio.get_running_loop().time() < end:
        await asyncio.sleep(0.02)


async def hold_sends(env, tunnel) -> None:
    await env.on_relay_loop(tunnel._send_lock.acquire)


async def release_sends(env, tunnel) -> None:
    """Let the held sends go and return when every one that was waiting is done."""
    async def release():
        tunnel._send_lock.release()
        async with tunnel._send_lock:  # first come, first served: behind everybody who waited
            pass
    await env.on_relay_loop(release)
    await asyncio.sleep(0.2)


def waiting_to_send(tunnel) -> bool:
    return bool(tunnel._send_lock._waiters)


# ------------------------------------------------------------------ start, and what starts nothing

def test_the_default_pause_is_five_minutes():
    assert sessions.VIEWER_CONTROL_PAUSE_S == 300.0


def test_the_start_line_is_written_before_the_first_control_event_is_forwarded(env):
    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        _, sent = wire(env, pc_id)
        await send_input(v, MOVE, DOWN)
        await forwarded(d, 2)
        assert d.inputs == [MOVE, DOWN]
        (events, lines), = sent
        assert lines == [(ALICE, f"phase=start pid={pid}")], lines
        await send_input(v, UP)
        await forwarded(d, 3)
        assert control(env) == [(ALICE, f"phase=start pid={pid}")]  # one line for the period, not one per message
        await d.close()
    run(go())


def test_pointer_movement_alone_is_forwarded_without_a_line(env):
    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        moves = [{"k": "move", "x": i, "y": i} for i in range(5)]
        for m in moves:
            await send_input(v, m)
        await send_input(v)  # an empty list is no control input either
        await send_input(v, *moves)
        await forwarded(d, 10)
        assert d.inputs == moves + moves
        await v.send({"t": "screen_config", "monitor": 0, "quality": 55})  # viewing, not control
        await d.wait_for(lambda: d.screen_configs[-1]["quality"] == 55)
        assert control(env) == []
        await close(env, data)
        assert control(env) == []
        await d.close()
    run(go())


@pytest.mark.parametrize("event, expected", [
    (DOWN, (1, 0, 0, 0)),
    (UP, (0, 0, 0, 0)),  # a release alone starts a period too
    ({"k": "wheel", "dy": -120}, (0, 1, 0, 0)),
    (KEY, (0, 0, 1, 0)),
    (KEY_UP, (0, 0, 0, 0)),
    ({"k": "text", "s": "abc"}, (0, 0, 3, 0)),
], ids=["down", "up", "wheel", "key_down", "key_up", "text"])
def test_each_kind_of_control_input_starts_a_period(env, event, expected):
    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        await send_input(v, event)
        await forwarded(d, 1)
        assert control(env) == [(ALICE, f"phase=start pid={pid}")]
        await close(env, data)
        assert_paired(control(env))
        end, = ends(env, pid)
        assert counts(end) == expected and end["duration_s"] == "0"
        await d.close()
    run(go())


def test_input_of_the_ai_tools_is_not_viewer_control(env):
    async def go():
        d, pc_id, data = await open_session(env, kind="ai")
        r = await env.tool("support_keys", {"session_id": data["session_id"], "keys": "enter"})
        assert not r["isError"], r["text"]
        await forwarded(d, 1)
        await close(env, data)
        assert control(env) == []
        await d.close()
    run(go())


# ------------------------------------------------------------------ the end line

def test_the_end_line_counts_every_kind_and_never_says_what_was_typed(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)  # Ctrl+Alt+Del needs the logon_screen feature
        data = await open_ok(env, pc_id, mode="no_prompt")
        v, pid = await attached(env, data)
        typed, more = "Zebra-Quartz-77", "пароль"
        messages = [
            [{"k": "move", "x": 43217, "y": 58123}, DOWN, UP, {"k": "down", "b": "right"}, {"k": "up", "b": "right"},
             {"k": "down", "b": "middle"}, {"k": "wheel", "dy": 5}, {"k": "move", "x": 43219, "y": 58125}, {"k": "wheel", "dy": -3}],
            [KEY, KEY_UP, {"k": "key", "code": "ShiftLeft", "down": True}, {"k": "text", "s": typed}],
            [{"k": "sas"}, {"k": "text", "s": more}, {"k": "sas"}],
        ]
        before = sessions._iso(time.time())
        for ev in messages:
            await send_input(v, *ev)
        await forwarded(d, sum(len(ev) for ev in messages))
        after = sessions._iso(time.time())
        await close(env, data)
        lines = control(env)
        assert_paired(lines)
        assert [op for op, _ in lines] == [ALICE, ALICE]
        assert lines[0][1] == f"phase=start pid={pid}"
        end, = ends(env, pid)
        assert end["pid"] == pid and counts(end) == (3, 2, 2 + len(typed) + len(more), 2)
        assert before <= end["last_input"] <= after
        assert lines[1][1] == (f"phase=end pid={pid} duration_s={end['duration_s']} last_input={end['last_input']}"
                               f" clicks=3 wheel=2 keys={2 + len(typed) + len(more)} sas=2")
        journal = env.journal()
        for secret in (typed, "Zebra", more, "KeyA", "ShiftLeft", "43217", "58123", "sha256"):
            assert secret not in journal, secret
        await d.close()
    run(go())


def test_duration_and_last_input_run_to_the_last_control_input_not_to_the_end_line(env):
    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        t0 = time.time()
        await send_input(v, KEY)
        await forwarded(d, 1)
        await asyncio.sleep(1.1)
        await send_input(v, KEY)
        await forwarded(d, 2)
        t1 = time.time()
        await asyncio.sleep(2.1)
        await send_input(v, MOVE)  # neither counted nor the last input
        await forwarded(d, 3)
        await close(env, data)
        end, = ends(env, pid)
        assert 1 <= int(end["duration_s"]) <= int(t1 - t0) + 1
        assert sessions._iso(t0 + 1) <= end["last_input"] <= sessions._iso(t1)
        await d.close()
    run(go())


# ------------------------------------------------------------------ pause

def test_a_pause_ends_the_period_and_the_next_input_starts_a_new_one(env, monkeypatch):
    set_pause(monkeypatch, 0.5)

    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        await send_input(v, KEY)
        await forwarded(d, 1)
        await until(lambda: len(ends(env)) == 1)  # written by the relay itself: no further input
        assert env.relay.sessions.get(data["session_id"]).state == "active"
        await send_input(v, DOWN)
        await forwarded(d, 2)
        await close(env, data)
        lines = control(env)
        assert_paired(lines)
        assert [counts(e) for e in ends(env, pid)] == [(0, 0, 1, 0), (1, 0, 0, 0)]  # each period counts its own
        await d.close()
    run(go())


def test_pointer_movement_does_not_prolong_a_period(env, monkeypatch):
    set_pause(monkeypatch, 1.0)

    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        await send_input(v, KEY)
        await forwarded(d, 1)
        moves = 0
        deadline = time.monotonic() + 6
        while not ends(env) and time.monotonic() < deadline:
            await send_input(v, MOVE)
            moves += 1
            await asyncio.sleep(0.2)
        end, = ends(env, pid)
        assert counts(end) == (0, 0, 1, 0) and end["duration_s"] == "0"
        await forwarded(d, 1 + moves)
        assert phases(control(env)) == ["start", "end"]
        await d.close()
    run(go())


def test_control_input_prolongs_a_period(env, monkeypatch):
    set_pause(monkeypatch, 2.0)

    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        for i in range(8):  # longer than the pause as a whole, each gap far below it
            await send_input(v, KEY)
            await forwarded(d, i + 1)
            await asyncio.sleep(0.4)
        assert phases(control(env)) == ["start"]
        await close(env, data)
        end, = ends(env, pid)
        assert counts(end) == (0, 0, 8, 0) and int(end["duration_s"]) >= 2
        await d.close()
    run(go())


def test_input_after_an_elapsed_pause_writes_the_old_end_line_first(env_factory, monkeypatch):
    env = env_factory(settings={"watchdog_s": 60.0})  # nobody else gets to write the end line

    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        _, sent = wire(env, pc_id)
        await send_input(v, KEY)
        await forwarded(d, 1)
        first_done = sessions._iso(time.time())
        set_pause(monkeypatch, 0.05)
        await asyncio.sleep(0.2)
        await send_input(v, DOWN)
        await forwarded(d, 2)
        set_pause(monkeypatch, 300.0)
        _, at_second = sent[1]
        assert phases(at_second) == ["start", "end", "start"], at_second
        await close(env, data)
        assert_paired(control(env))
        first, second = ends(env, pid)
        assert counts(first) == (0, 0, 1, 0) and counts(second) == (1, 0, 0, 0)
        assert first["last_input"] <= first_done
        await d.close()
    run(go())


# ------------------------------------------------------------------ one period per place

def test_a_second_tab_and_a_reload_do_not_split_the_period(env):
    async def go():
        d, pc_id, data, v1, pid = await viewing(env)
        link = await env.tool("support_session_link", {"session_id": data["session_id"]})
        assert not link["isError"], link["text"]
        v2, pid2 = await attached(env, link["data"])
        assert pid2 == pid
        await send_input(v1, KEY)
        await forwarded(d, 1)
        await send_input(v2, KEY)
        await forwarded(d, 2)
        token = v1.of("attached")[0]["resume_token"]
        await v1.ws.close()
        await v2.ws.close()
        s = env.relay.sessions.get(data["session_id"])
        await until(lambda: not s.viewers)  # no viewer at all: the place is still here, so is its period
        ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
        await ws.send(json.dumps({"t": "resume", "resume_token": token}))
        v3 = Viewer(ws)
        await v3.wait(lambda: v3.of("attached"))
        assert v3.of("attached")[0]["participant_id"] == pid
        await send_input(v3, KEY)
        await forwarded(d, 3)
        assert control(env) == [(ALICE, f"phase=start pid={pid}")]
        await close(env, data)
        assert_paired(control(env))
        end, = ends(env, pid)
        assert counts(end) == (0, 0, 3, 0)
        await d.close()
    run(go())


def test_each_place_has_its_own_period_under_its_own_name(env):
    async def go():
        d, pc_id, a, b = await two(env)
        va, alice = await attached(env, a)
        vb, bob = await attached(env, b)
        assert alice != bob
        for n, (v, event) in enumerate(((va, KEY), (vb, DOWN), (va, KEY), (vb, DOWN)), 1):
            await send_input(v, event)
            await forwarded(d, n)
        assert control(env, alice) == [(ALICE, f"phase=start pid={alice}")]
        assert control(env, bob) == [(BOB, f"phase=start pid={bob}")]
        await close(env, b, OP_BOB)
        assert phases(control(env, bob)) == ["start", "end"] and phases(control(env, alice)) == ["start"]  # Alice goes on
        await send_input(va, KEY)
        await forwarded(d, 5)
        await close(env, a)
        for pid, name, expected in ((alice, ALICE, (0, 0, 3, 0)), (bob, BOB, (2, 0, 0, 0))):
            lines = control(env, pid)
            assert_paired(lines)
            assert [op for op, _ in lines] == [name, name]
            end, = ends(env, pid)
            assert counts(end) == expected
        await d.close()
    run(go())


# ------------------------------------------------------------------ leave and session end

@pytest.mark.parametrize("how", ["tool", "viewer_end", "revoked"])
def test_the_end_line_comes_before_participant_leave(env, how):
    async def go():
        d, pc_id, a, b = await two(env)
        vb, bob = await attached(env, b)
        await send_input(vb, DOWN)
        await forwarded(d, 1)
        if how == "tool":
            await close(env, b, OP_BOB)
        elif how == "viewer_end":
            await vb.send({"t": "end"})
        else:
            assert env.relay.auth.disable_operator(OP_BOB)
        await until(lambda: any(r[3] == "PARTICIPANT_LEAVE" for r in rows(env)))
        assert_paired(control(env, bob))
        assert index_of(env, "VIEWER_CONTROL", operator=BOB, detail="phase=end") < index_of(env, "PARTICIPANT_LEAVE", operator=BOB)
        assert env.relay.sessions.get(a["session_id"]).state == "active"
        await d.close()
    run(go())


async def end_session(env, d, data, v: Viewer, how: str) -> None:
    if how == "tool":
        await close(env, data)
    elif how == "viewer_end":
        await v.send({"t": "end"})
    elif how == "daemon_abort":
        await d.end_session("helper_lost")
    elif how == "tunnel_lost":
        await d.close()
    else:
        s = env.relay.sessions.get(data["session_id"])
        await env.on_relay_loop(lambda: env.relay.sessions.end(s, "relay", "max_duration"))


@pytest.mark.parametrize("how", ["tool", "viewer_end", "daemon_abort", "tunnel_lost", "relay"])
def test_the_end_line_comes_before_session_end(env, how):
    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        await send_input(v, KEY)
        await forwarded(d, 1)
        s = env.relay.sessions.get(data["session_id"])
        await end_session(env, d, data, v, how)
        await until(lambda: s.ended.is_set(), 15)
        assert_paired(control(env, pid))
        assert len(control(env)) == 2
        assert index_of(env, "VIEWER_CONTROL", detail="phase=end") < index_of(env, "SESSION_END")
        await d.close()
    run(go())


def test_a_session_end_ends_the_periods_of_all_places_first(env):
    async def go():
        d, pc_id, a, b = await two(env)
        va, alice = await attached(env, a)
        vb, bob = await attached(env, b)
        await send_input(va, KEY)
        await send_input(vb, KEY)
        await forwarded(d, 2)
        s = env.relay.sessions.get(a["session_id"])
        await d.end_session("helper_lost")
        await until(lambda: s.ended.is_set(), 15)
        session_end = index_of(env, "SESSION_END")
        for pid, name in ((alice, ALICE), (bob, BOB)):
            assert_paired(control(env, pid))
            assert len(control(env, pid)) == 2
            assert index_of(env, "VIEWER_CONTROL", operator=name, detail="phase=end") < session_end
        await d.close()
    run(go())


# ------------------------------------------------------------------ a journal that cannot be written

def test_an_unwritable_start_line_forwards_nothing_and_ends_the_session(env, monkeypatch):
    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        s = env.relay.sessions.get(data["session_id"])
        break_journal(env, monkeypatch, "start")
        await send_input(v, MOVE, DOWN)
        await until(lambda: s.ended.is_set(), 15)
        await d.wait_for(lambda: d.stopped_by_relay)  # behind anything the relay sent before it
        assert d.inputs == []
        assert s.end_reason == "journal_failed" and control(env) == []
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["tool", "daemon_abort"])
def test_an_unwritable_end_line_does_not_block_the_session_end(env, monkeypatch, how):
    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        await send_input(v, KEY)
        await forwarded(d, 1)
        s = env.relay.sessions.get(data["session_id"])
        tried = break_journal(env, monkeypatch, "end")
        await end_session(env, d, data, v, how)
        await until(lambda: s.ended.is_set(), 15)
        assert s.end_reason == ("operator_close" if how == "tool" else "helper_lost")
        index_of(env, "SESSION_END")
        assert env.relay.sessions.for_pc(pc_id) is None
        await asyncio.sleep(0.3)  # several watchdog periods
        assert len(tried) == 1, tried
        await d.close()
    run(go())


def test_an_unwritable_end_line_does_not_block_a_leave(env, monkeypatch):
    async def go():
        d, pc_id, a, b = await two(env)
        vb, bob = await attached(env, b)
        await send_input(vb, KEY)
        await forwarded(d, 1)
        s = env.relay.sessions.get(a["session_id"])
        tried = break_journal(env, monkeypatch, "end")
        await close(env, b, OP_BOB)
        index_of(env, "PARTICIPANT_LEAVE", operator=BOB)
        assert s.participants[bob].state == "left"
        await asyncio.sleep(0.3)
        assert len(tried) == 1, tried
        await d.close()
    run(go())


def test_an_end_line_that_fails_after_a_pause_ends_the_session(env, monkeypatch):
    set_pause(monkeypatch, 0.3)

    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        s = env.relay.sessions.get(data["session_id"])
        break_journal(env, monkeypatch, "end")
        await send_input(v, KEY)
        await forwarded(d, 1)
        await until(lambda: s.ended.is_set(), 15)
        assert s.end_reason == "journal_failed"
        index_of(env, "SESSION_END")
        await d.close()
    run(go())


def test_input_after_a_pause_is_not_forwarded_when_the_old_end_line_fails(env_factory, monkeypatch):
    env = env_factory(settings={"watchdog_s": 60.0})

    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        await send_input(v, KEY)
        await forwarded(d, 1)
        s = env.relay.sessions.get(data["session_id"])
        break_journal(env, monkeypatch, "end")
        set_pause(monkeypatch, 0.05)
        await asyncio.sleep(0.2)
        with contextlib.suppress(websockets.ConnectionClosed):
            await send_input(v, DOWN)
        await until(lambda: s.ended.is_set(), 15)
        await d.wait_for(lambda: d.stopped_by_relay)
        assert d.inputs == [KEY] and s.end_reason == "journal_failed"
        assert phases(control(env)) == ["start"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ refused input

def test_refused_and_malformed_input_writes_no_line_and_is_not_counted(env):
    refused = [
        [DOWN, {"k": "zap"}], [{"k": "down", "b": "thumb"}], [{"k": "key", "code": "../x", "down": True}], [{"k": "text", "s": "x" * 4097}],
        [{"k": "wheel", "dy": "a"}], [{"k": "sas"}], [DOWN, {"k": "sas"}], "nope",  # this PC has no logon_screen feature: sas is unsupported
    ]

    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        for ev in refused:
            await v.send({"t": "input", "ev": ev})
        await v.wait(lambda: len(v.of("error")) >= len(refused))
        assert control(env) == [] and d.inputs == []
        await send_input(v, KEY)
        await forwarded(d, 1)
        for ev in refused:
            await v.send({"t": "input", "ev": ev})
        await v.wait(lambda: len(v.of("error")) >= 2 * len(refused))
        await close(env, data)
        assert_paired(control(env))
        end, = ends(env, pid)
        assert counts(end) == (0, 0, 1, 0)
        assert d.inputs == [KEY]
        await d.close()
    run(go())


def test_input_to_an_offline_pc_or_an_inactive_session_writes_no_line(env):
    async def go():
        d, pc_id, data, v, pid = await viewing(env)
        s = env.relay.sessions.get(data["session_id"])
        sv = await on_loop(env, lambda: next(iter(s.participants[pid].viewers)))
        message = {"t": "input", "ev": [KEY]}

        async def offline():
            s.tunnel.closed = True
            try:
                await viewer_ws._on_message(env.relay, s, sv, {}, message)
            finally:
                s.tunnel.closed = False

        async def inactive():
            s.state = "starting"
            try:
                await viewer_ws._on_message(env.relay, s, sv, {}, message)
            finally:
                s.state = "active"

        await env.on_relay_loop(offline)
        await env.on_relay_loop(inactive)
        await v.wait(lambda: len(v.of("error")) >= 2)
        assert control(env) == [] and d.inputs == []
        await close(env, data)
        assert control(env) == []
        await d.close()
    run(go())


# ------------------------------------------------------------------ races: the send to the PC waits

@pytest.mark.parametrize("how", ["tool", "daemon_abort", "relay"])
@pytest.mark.parametrize("open_period", [True, False], ids=["inside_a_period", "first_event"])
def test_an_event_waiting_to_be_sent_is_not_sent_after_the_session_end(env_factory, how, open_period):
    env = env_factory(settings=QUIET)

    async def go():
        d, pc_id, data, v, pid = await quiet_viewing(env)
        tunnel, sent = wire(env, pc_id)
        if open_period:
            await send_input(v, KEY)
            await forwarded(d, 1)
        s = env.relay.sessions.get(data["session_id"])
        await hold_sends(env, tunnel)
        await send_input(v, DOWN)
        await until(lambda: waiting_to_send(tunnel))
        ending = asyncio.create_task(end_session(env, d, data, v, how))
        await soft_until(lambda: any(r[3] == "SESSION_END" for r in rows(env)), 1.0)
        await release_sends(env, tunnel)
        await ending
        await until(lambda: s.ended.is_set(), 15)
        assert_sent_inside_a_period(sent, pid)
        assert_paired(control(env, pid))
        if control(env):
            assert index_of(env, "VIEWER_CONTROL", detail="phase=end") < index_of(env, "SESSION_END")
        if open_period:
            assert len(control(env)) == 2 and ends(env, pid)[0]["keys"] == "1"
        await d.close()
    run(go())


def test_an_event_waiting_to_be_sent_is_not_sent_after_the_place_left(env_factory):
    env = env_factory(settings=QUIET)

    async def go():
        d, pc_id, data, v, pid = await quiet_viewing(env, places=2)  # the viewer is Bob's; Alice stays
        tunnel, sent = wire(env, pc_id)
        await send_input(v, KEY)
        await forwarded(d, 1)
        await hold_sends(env, tunnel)
        await send_input(v, DOWN)
        await until(lambda: waiting_to_send(tunnel))
        leaving = asyncio.create_task(close(env, data, OP_BOB))
        await soft_until(lambda: any(r[3] == "PARTICIPANT_LEAVE" for r in rows(env)), 1.0)
        await release_sends(env, tunnel)
        await leaving
        assert_sent_inside_a_period(sent, pid)
        assert_paired(control(env, pid))
        assert len(control(env)) == 2
        assert index_of(env, "VIEWER_CONTROL", detail="phase=end") < index_of(env, "PARTICIPANT_LEAVE")
        await d.close()
    run(go())


def test_an_event_waiting_to_be_sent_while_the_pause_runs_out_stays_inside_a_period(env_factory, monkeypatch):
    env = env_factory(settings=QUIET)

    async def go():
        d, pc_id, data, v, pid = await quiet_viewing(env)
        tunnel, sent = wire(env, pc_id)
        await send_input(v, KEY)
        await forwarded(d, 1)
        await hold_sends(env, tunnel)
        await send_input(v, DOWN)
        await until(lambda: waiting_to_send(tunnel))
        set_pause(monkeypatch, 0.05)
        await soft_until(lambda: len(ends(env)) >= 1, 0.6)
        await release_sends(env, tunnel)
        set_pause(monkeypatch, 300.0)
        assert_sent_inside_a_period(sent, pid)
        await close(env, data)
        assert_sent_inside_a_period(sent, pid)
        assert_paired(control(env, pid))
        await d.close()
    run(go())


def test_lines_stay_paired_while_pauses_run_out_and_the_session_ends(env, monkeypatch):
    set_pause(monkeypatch, 0.05)
    total = 60

    async def go():
        d, pc_id, data, v1, pid = await viewing(env)
        link = await env.tool("support_session_link", {"session_id": data["session_id"]})
        assert not link["isError"], link["text"]
        v2, _ = await attached(env, link["data"])
        _, sent = wire(env, pc_id)

        async def type_on():
            for i in range(total):
                with contextlib.suppress(websockets.ConnectionClosed):
                    await send_input((v1, v2)[i % 2], KEY)
                await asyncio.sleep(0.12 if i % 4 == 3 else 0.01)  # every fourth gap is a pause

        typing = asyncio.create_task(type_on())
        await until(lambda: phases(control(env)).count("start") >= 3, 10)
        await close(env, data)
        await typing
        await d.wait_for(lambda: d.stopped_by_relay)
        lines = control(env)
        assert_paired(lines)
        assert len(lines) >= 6 and all(f"pid={pid}" in detail.split() for _, detail in lines)
        assert_sent_inside_a_period(sent, pid)
        assert len(d.inputs) <= sum(int(e["keys"]) for e in ends(env, pid)) <= total
        assert max(i for i, r in enumerate(rows(env)) if r[3] == "VIEWER_CONTROL") < index_of(env, "SESSION_END")
        await d.close()
    run(go())
