# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Remote input and the PC's own windows (PROTOCOL.md feature ``input_guard``), the relay's part: the mark on the web viewer's input,
the PC's reports of dropped input (status, journal, limit, the agents' last click), and the agent's input tools and the viewers' notice
while one more operator's join is being asked.

A held join is released by the test, so no test here depends on how fast a prompt is answered. A message the relay must ignore is
followed by a later one of the same connection, so "nothing happened" is read after it was read."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path

import httpx
import pytest

pytest.importorskip("PIL")

from conftest import IDLE_CLOCK, OP_ALICE, OP_BOB, run  # noqa: E402
from fake_daemon import DEFAULT_FEATURES  # noqa: E402
from field_helpers import FieldPC, typed  # noqa: E402
from it_support import input_guard, mcp_tools  # noqa: E402
from it_support.auth import Operator  # noqa: E402
from it_support.journal import JournalError  # noqa: E402
from test_jobs import until  # noqa: E402
from test_multi_operator import OP_CAROL, more_members, open_as  # noqa: E402,F401 (more_members: an autouse fixture)
from test_pc_event_lines import clock, details, due, late, session_of  # noqa: E402,F401 (clock: a fixture)
from test_quick import add_notify_route, launch, live_session, publish  # noqa: E402
from test_screen_errors import attached, barrier, status  # noqa: E402
from test_target_user_spec import LFEATS, open_ok, tdaemon  # noqa: E402
from test_tools import session  # noqa: E402

FEATS = DEFAULT_FEATURES + ["input_guard"]
ERR = "INPUT_REFUSED"
HELD = {**IDLE_CLOCK, "open_wait_s": 60.0, "consent_timeout_s": 60.0}  # a held join does not run out under the test
VECTORS = json.loads((Path(__file__).resolve().parent / "vectors" / "input_guard_v1.json").read_text(encoding="utf-8"))
VALID = {c["name"]: c["report"] for c in VECTORS["valid"]}
INVALID = {c["name"]: c["report"] for c in VECTORS["invalid"]} | {
    "count_whole_float": {"window": "prompt", "by": "agent", "count": 3.0},
    "count_huge": {"window": "prompt", "by": "agent", "count": 2 ** 63},
    "count_list": {"window": "prompt", "by": "agent", "count": [3]},
    "window_list": {"window": ["prompt"], "by": "agent", "count": 3},
    "window_object": {"window": {"prompt": 1}, "by": "agent", "count": 3},
    "by_object": {"window": "prompt", "by": {"agent": 1}, "count": 3},
}
# the four input tools: arguments and the journal line of the action
INPUT_TOOLS = [("support_click", {"x": 10, "y": 20}, "AI_CLICK"), ("support_type", {"text": "abc"}, "AI_TYPE"),
               ("support_keys", {"keys": "enter"}, "AI_KEYS"), ("support_scroll", {"x": 10, "y": 20, "dy": -120}, "AI_SCROLL")]
ACTION_EVENTS = [event for _, _, event in INPUT_TOOLS]
CLICK_EVENTS = [{"k": "move", "x": 10, "y": 20}, {"k": "down", "b": "left"}, {"k": "up", "b": "left"}]
OPEN, CLOSED = {"t": "pc_prompt", "open": True}, {"t": "pc_prompt", "open": False}


@pytest.fixture()
def env(env_factory):
    return env_factory(settings=dict(HELD))


# ------------------------------------------------------------------ helpers

def report(session_id, window="prompt", by="agent", count=1) -> dict:
    return {"t": "input_refused", "session_id": session_id, "window": window, "by": by, "count": count}


def line(window="prompt", by="agent", count=1) -> str:
    return f"window={window} by={by} count={count}"


def without_time(entries) -> list[tuple]:
    return [(e["window"], e["by"], e["count"]) for e in entries]


def inputs_since(d, mark) -> list[dict]:
    return [m for m in d.received[mark:] if m["t"] == "input"]


async def input_frames(d, mark, n) -> list[dict]:
    await d.wait_for(lambda: len(inputs_since(d, mark)) >= n, 30)
    return inputs_since(d, mark)


async def ok(env, name, sid, user=OP_ALICE, **args) -> dict:
    r = await env.tool(name, {"session_id": sid, **args}, user=user)
    assert not r["isError"], r["text"]
    return r["data"]


async def nothing_sent(env, d, sid, mark) -> None:
    """A command is not paused, and frames are ordered: input sent before it would be at the PC by the time it is answered."""
    await ok(env, "support_exec", sid, command="whoami")
    assert inputs_since(d, mark) == []


async def refused_for_the_prompt(env, sid, name="support_keys", args=None, user=OP_ALICE) -> None:
    r = await env.tool(name, {"session_id": sid, **(args or {"keys": "enter"})}, user=user)
    assert r["isError"], (name, r["text"])
    assert "prompt_open:" in r["text"] and "this input was not sent" in r["text"], r["text"]


class Rig:
    """Alice has an AI place (the agent's tools) and a manual one (a viewer can attach); the next join is held until `gate` is set."""

    def __init__(self, env, d, pc_id, sid, manual) -> None:
        self.env, self.d, self.pc_id, self.sid, self.manual = env, d, pc_id, sid, manual
        self.gate = asyncio.Event()

    async def join(self, user=OP_BOB, **extra) -> asyncio.Task:
        """One more operator asks to join; returns when the PC has the request."""
        had = len(self.d.joins)
        self.d.join_gate = self.gate
        task = asyncio.create_task(open_as(self.env, user, self.pc_id, **extra))
        await until(lambda: len(self.d.joins) > had)
        return task

    async def viewer(self):
        data = await ok(self.env, "support_session_link", self.sid, kind="manual")
        return await attached(self.env, data)

    @property
    def s(self):
        return session_of(self.env, self.sid)


async def rig(env, features=FEATS, **dkw) -> Rig:
    d, pc_id, sid = await session(env, features=features, **dkw)
    r = await open_as(env, OP_ALICE, pc_id, mode="no_prompt")  # her own second place: the PC user is not asked
    assert not r["isError"], r["text"]
    return Rig(env, d, pc_id, sid, r["data"])


# ------------------------------------------------------------------ the list and the check

def test_the_words_and_the_limit_are_the_vector_file_s():
    assert input_guard.FEATURE == VECTORS["feature"] == "input_guard"
    assert sorted(input_guard.WINDOWS) == sorted(VECTORS["windows"])
    assert sorted(input_guard.BY) == sorted(VECTORS["by"])
    assert input_guard.COUNT_MAX == VECTORS["count_max"]


@pytest.mark.parametrize("name", VALID)
def test_parse_takes_a_valid_report(name):
    assert input_guard.parse({"t": "input_refused", "session_id": "s_x", **VALID[name]}) is not None


@pytest.mark.parametrize("name", INVALID)
def test_parse_refuses_a_bad_report(name):
    assert input_guard.parse({"t": "input_refused", "session_id": "s_x", **INVALID[name]}) is None


# ------------------------------------------------------------------ the mark on the viewer's input

@pytest.mark.parametrize("features", [FEATS, DEFAULT_FEATURES], ids=["input_guard", "old_pc"])
def test_viewer_input_is_marked_and_the_agent_s_is_not(env, features):
    async def go():
        r = await rig(env, features=features)
        d = r.d
        assert "input_guard" not in (d.welcome.get("features") or [])  # the welcome does not echo it
        v = await r.viewer()
        marked = features == FEATS
        for events in ([{"k": "move", "x": 1, "y": 2}], CLICK_EVENTS, [{"k": "key", "code": "KeyA", "down": True}],
                       [{"k": "text", "s": "hi"}]):
            mark = len(d.received)
            await v.send({"t": "input", "ev": events})
            (frame,) = await input_frames(d, mark, 1)
            assert frame["ev"] == events
            assert (frame.get("viewer") is True) if marked else ("viewer" not in frame), frame
        for name, args, _ in INPUT_TOOLS:
            mark = len(d.received)
            await ok(env, name, r.sid, **args)
            (frame,) = await input_frames(d, mark, 1)
            assert "viewer" not in frame, (name, frame)
        mark = len(d.received)
        await ok(env, "support_steps", r.sid, steps=[{"do": "click", "x": 10, "y": 20}, {"do": "keys", "keys": "enter"}])
        assert all("viewer" not in f for f in await input_frames(d, mark, 2))
        await v.ws.close()
        await d.close()
    run(go())


def test_the_viewer_s_ctrl_alt_del_is_marked_too(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS + ["input_guard"])
        data = await open_ok(env, pc_id, mode="no_prompt", kind="manual")
        v = await attached(env, data)
        mark = len(d.received)
        await v.send({"t": "input", "ev": [{"k": "sas"}]})
        (frame,) = await input_frames(d, mark, 1)
        assert frame["ev"] == [{"k": "sas"}] and frame.get("viewer") is True
        await v.ws.close()
        await d.close()
    run(go())


def test_a_quick_pc_keeps_the_feature(env_factory):
    env = env_factory(settings={**IDLE_CLOCK, "idle_s": 1200.0})
    publish(env)
    env.notes = add_notify_route(env)

    async def go():
        d, pc_id, _ = await launch(env, dkw={"features": FEATS})
        s = await live_session(env, pc_id)
        await d.send_input_refused("indicator", "viewer", 2, session_id=s.id)
        await until(lambda: details(env, s, ERR))
        assert details(env, s, ERR) == [line("indicator", "viewer", 2)]
        v = await attached(env, await ok(env, "support_session_link", s.id))
        mark = len(d.received)
        await v.send({"t": "input", "ev": CLICK_EVENTS})
        (frame,) = await input_frames(d, mark, 1)
        assert frame.get("viewer") is True
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ the reports: status and journal

def test_reports_are_summed_in_the_status_and_journaled(env):
    async def go():
        d, _, sid = await session(env, features=FEATS)
        s = session_of(env, sid)
        assert (await status(env, s))["input_refused"] is None
        sent = []
        for name in ("prompt_agent", "prompt_viewer", "indicator_agent", "indicator_viewer_largest"):
            await d.send_input_refused(**VALID[name], session_id=sid)
            sent.append((VALID[name]["window"], VALID[name]["by"], VALID[name]["count"]))
        await barrier(env, d)
        st = await status(env, s)
        entries = st["input_refused"]
        assert without_time(entries) == sent[::-1]  # newest first
        assert all(set(e) == {"window", "by", "count", "at"} and e["at"] for e in entries)
        assert st["last_error"] is None and st["state"] == "active" and s.reports_refused == 0
        assert details(env, s, ERR) == [line(*x) for x in sent]

        before = next(e["at"] for e in entries if (e["window"], e["by"]) == ("prompt", "agent"))
        # nothing but the three words is taken from the message
        await d.send({**report(sid, count=2), "x": 5, "y": 6, "text": "secret of the PC"})
        await barrier(env, d)
        entries = (await status(env, s))["input_refused"]
        assert without_time(entries) == [("prompt", "agent", 5), sent[3], sent[2], sent[1]]
        assert set(entries[0]) == {"window", "by", "count", "at"} and entries[0]["at"] >= before
        assert details(env, s, ERR)[4:] == [line(count=2)] and "secret of the PC" not in env.journal()
        await d.close()
    run(go())


def test_a_report_does_not_touch_last_error(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS + ["input_guard"])
        data = await open_ok(env, pc_id, mode="no_prompt")
        s = session_of(env, data["session_id"])
        await d.send({"t": "error", "session_id": s.id, "error": "sas_failed", "detail": "not allowed"})
        await until(lambda: s.last_error is not None)
        before = dict(s.last_error)  # the server's own: each status answer wraps `detail` in its own marker id
        await d.send(report(s.id))
        await barrier(env, d)
        st = await status(env, s)
        assert s.last_error == before and without_time(st["input_refused"]) == [("prompt", "agent", 1)]
        assert st["last_error"]["error"] == "sas_failed" and "not allowed" in st["last_error"]["detail"], st["last_error"]
        await d.close()
    run(go())


def test_bad_reports_are_counted_and_not_shown(env, caplog):
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        d, _, sid = await session(env, features=FEATS)
        s = session_of(env, sid)
        warnings = lambda: [r for r in caplog.records if r.levelno >= logging.WARNING and r.name.startswith("support")]  # noqa: E731
        before = len(warnings())
        for bad in INVALID.values():
            await d.send({"t": "input_refused", "session_id": sid, **bad})
        await until(lambda: s.reports_refused == len(INVALID))
        assert len(warnings()) == before + 1, [r.getMessage() for r in warnings()]
        assert (await status(env, s))["input_refused"] is None and details(env, s, ERR) == [] and s.state == "active"
        await d.send(report(sid))  # the tunnel and the session go on
        await until(lambda: details(env, s, ERR))
        assert details(env, s, ERR) == [line()] and s.reports_refused == len(INVALID)
        await d.close()
    run(go())


def test_a_report_for_no_session_of_this_pc_is_dropped(env):
    async def go():
        d1, _, sid1 = await session(env, features=FEATS)
        d2, _, sid2 = await session(env, features=FEATS)
        s1, s2 = session_of(env, sid1), session_of(env, sid2)
        await d2.send(report(sid1))
        await d2.send(report(sid1, window="desktop"))
        for session_id in ("s_unknown", None, 7, [sid2], {"id": sid2}):
            await d2.send(report(session_id))
        await d2.send({k: v for k, v in report(sid2).items() if k != "session_id"})
        await barrier(env, d2)
        assert (await status(env, s1))["input_refused"] is None and (await status(env, s2))["input_refused"] is None
        assert s1.reports_refused == 0 and ERR not in env.journal()
        await d2.send(report(sid2))
        await until(lambda: details(env, s2, ERR))
        assert details(env, s2, ERR) == [line()] and details(env, s1, ERR) == []
        await d1.close()
        await d2.close()
    run(go())


def test_a_report_after_the_end_is_dropped(env):
    async def go():
        d, _, sid = await session(env, features=FEATS)
        s = session_of(env, sid)
        await ok(env, "support_session_close", sid)
        await until(lambda: s.state == "ended")
        await d.send(report(sid))
        await d.send(report(sid, window="desktop"))
        await barrier(env, d)
        assert ERR not in env.journal() and s.reports_refused == 0
        await d.close()
    run(go())


def test_a_pc_without_the_feature_is_ignored(env):
    async def go():
        d, _, sid = await session(env)
        s = session_of(env, sid)
        await d.send(report(sid))
        await d.send(report(sid, window="desktop"))
        await barrier(env, d)
        assert (await status(env, s))["input_refused"] is None
        assert ERR not in env.journal() and s.reports_refused == 0 and s.state == "active"
        await d.close()
    run(go())


def test_a_journal_that_cannot_be_written_ends_the_session(env, monkeypatch):
    async def go():
        d, _, sid = await session(env, features=FEATS)
        s = session_of(env, sid)
        real = env.relay.journal.append

        def append(*args, **kwargs):
            if args[4] == ERR:
                raise JournalError("journal not writable (OSError)")
            return real(*args, **kwargs)
        monkeypatch.setattr(env.relay.journal, "append", append)
        await d.send(report(sid))
        await until(lambda: s.state == "ended")
        assert s.end_reason == "journal_failed" and details(env, s, ERR) == []
        await d.close()
    run(go())


def test_a_flood_of_reports_stays_under_the_journal_limit(env, clock):
    async def go():
        d, _, sid = await session(env, features=FEATS)
        s = session_of(env, sid)
        for n in range(1, 31):
            await d.send(report(sid, count=n))
        await barrier(env, d)
        assert details(env, s, ERR) == [line(count=n) for n in range(1, 21)]
        assert without_time((await status(env, s))["input_refused"]) == [("prompt", "agent", sum(range(1, 31)))]  # every report counts
        clock.now += 30
        await due(env, s, ERR)
        lines = details(env, s, ERR)
        assert len(lines) == 21 and late(lines[20])[1:] == (9, line(count=30))
        await d.close()
    run(go())


# ------------------------------------------------------------------ the agents' last click

async def clicked(env, d, sid, user=OP_ALICE) -> None:
    mark = len(d.received)
    await ok(env, "support_click", sid, user, x=100, y=50)
    await input_frames(d, mark, 1)


async def has_no_click(env, d, sid, user=OP_ALICE) -> None:
    r = await env.tool("support_type", {"session_id": sid, "text": "after", "check": True}, user=user)
    assert r["isError"] and "no_click" in r["text"], r["text"]
    assert "a click that the PC refused does not count" in r["text"]


@pytest.mark.parametrize("window", ["prompt", "indicator"])
def test_an_agent_s_refusal_forgets_the_last_click_of_every_ai_place(env, window):
    async def go():
        d, pc_id, sid = await session(env, features=FEATS)
        r = await open_as(env, OP_BOB, pc_id, kind="ai")
        assert not r["isError"], r["text"]
        FieldPC(d)
        await clicked(env, d, sid)
        await clicked(env, d, sid, OP_BOB)
        await d.send(report(sid, window=window))  # it does not say which place it was
        await barrier(env, d)
        await has_no_click(env, d, sid)
        await has_no_click(env, d, sid, OP_BOB)
        assert typed(d) == []
        await d.close()
    run(go())


@pytest.mark.parametrize("window", ["prompt", "indicator"])
def test_a_viewer_s_refusal_keeps_the_agent_s_last_click(env, window):
    async def go():
        d, _, sid = await session(env, features=FEATS)
        FieldPC(d)
        await clicked(env, d, sid)
        await d.send(report(sid, window=window, by="viewer"))
        await barrier(env, d)
        got = await ok(env, "support_type", sid, text="after", check=True)
        assert got["focus"] == "checked"
        await d.close()
    run(go())


# ------------------------------------------------------------------ the agent's tools while a join is asked

@pytest.mark.parametrize("features", [FEATS, DEFAULT_FEATURES], ids=["input_guard", "old_pc"])
def test_the_input_tools_answer_prompt_open_and_send_nothing(env, features):
    async def go():
        r = await rig(env, features=features)
        d, s = r.d, r.s
        task = await r.join()
        mark = len(d.received)
        for name, args, _ in INPUT_TOOLS:
            await refused_for_the_prompt(env, r.sid, name, args)
        await nothing_sent(env, d, r.sid, mark)  # commands are not paused
        assert [details(env, s, event) for event in ACTION_EVENTS] == [[], [], [], []]
        r.gate.set()
        joined = await task
        assert not joined["isError"], joined["text"]
        for name, args, event in INPUT_TOOLS:
            mark = len(d.received)
            await ok(env, name, r.sid, **args)
            await input_frames(d, mark, 1)
            assert len(details(env, s, event)) == 1, name
        await d.close()
    run(go())


@pytest.mark.parametrize("step", [{"do": "click", "x": 10, "y": 20}, {"do": "type", "text": "abc", "check": False},
                                  {"do": "keys", "keys": "enter"}], ids=["click", "type", "keys"])
def test_steps_stop_at_the_first_input_while_a_join_is_asked(env, step):
    async def go():
        r = await rig(env)
        d = r.d
        task = await r.join()
        mark = len(d.received)
        got = await ok(env, "support_steps", r.sid, steps=[{"do": "wait", "ms": 1}, step, {"do": "keys", "keys": "tab"}])
        assert (got["ok"], got["sent"], got["stopped_at"]) == (False, 0, 2)
        assert [x["result"] for x in got["steps"]] == ["done", "failed"]  # waiting is no input; nothing after the refusal
        assert got["steps"][1]["error"] == "prompt_open"
        if step["do"] == "type":
            assert got["steps"][1]["typed"] is False
        await nothing_sent(env, d, r.sid, mark)
        assert [details(env, r.s, event) for event in ACTION_EVENTS] == [[], [], [], []]
        r.gate.set()
        await task
        await d.close()
    run(go())


def test_a_click_tied_to_a_window_answers_prompt_open_before_the_window_check(env):
    async def go():
        r = await rig(env)
        d = r.d
        task = await r.join()
        mark = len(d.received)
        await refused_for_the_prompt(env, r.sid, "support_click", {"x": 10, "y": 20, "window": "Setup"})
        got = await ok(env, "support_steps", r.sid, steps=[{"do": "click", "x": 10, "y": 20, "window": "Setup"}])
        assert (got["ok"], got["sent"], got["stopped_at"]) == (False, 0, 1)
        assert got["steps"][0]["error"] == "prompt_open"
        assert [m for m in d.received[mark:] if m["t"] == "exec"] == []  # the window check did not start
        assert [details(env, r.s, event) for event in ["AI_UI", *ACTION_EVENTS]] == [[], [], [], [], []]
        await nothing_sent(env, d, r.sid, mark)
        r.gate.set()
        await task
        await d.close()
    run(go())


def test_a_refusal_for_the_prompt_forgets_the_caller_s_last_click(env):
    async def go():
        r = await rig(env)
        d = r.d
        FieldPC(d)
        await clicked(env, d, r.sid)
        task = await r.join()
        await refused_for_the_prompt(env, r.sid)
        r.gate.set()
        await task
        await has_no_click(env, d, r.sid)
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["type", "steps"])
def test_a_join_that_starts_during_the_field_check_stops_the_typing(env, how):
    async def go():
        r = await rig(env)
        d = r.d
        pc = FieldPC(d)
        await clicked(env, d, r.sid)
        tasks = []

        async def join_now() -> None:
            tasks.append(await r.join())
        pc.on["before"] = join_now
        if how == "type":
            await refused_for_the_prompt(env, r.sid, "support_type", {"text": "during", "check": True})
        else:
            got = await ok(env, "support_steps", r.sid, steps=[{"do": "type", "text": "during"}, {"do": "keys", "keys": "tab"}])
            assert (got["sent"], got["stopped_at"]) == (0, 1)
            assert got["steps"][0]["error"] == "prompt_open" and got["steps"][0]["typed"] is False
        assert tasks and details(env, r.s, "AI_TYPE") == []
        r.gate.set()
        await tasks[0]
        await ok(env, "support_keys", r.sid, keys="f9")  # behind anything sent before it
        await d.wait_for(lambda: any(e.get("code") == "F9" for e in d.inputs), 30)
        assert typed(d) == []
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["click", "steps"])
def test_a_join_that_starts_during_the_monitor_switch_stops_the_click(env, monkeypatch, how):
    async def go():
        r = await rig(env)
        d = r.d
        tasks = []
        switch = mcp_tools._switch_monitor
        here = asyncio.get_running_loop()

        async def join_during_the_switch(s, monitor) -> None:
            # the hook runs on the relay's loop; the join and its task belong to the test's loop, which awaits them
            tasks.append(await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(r.join(), here)))
            await switch(s, monitor)
        monkeypatch.setattr(mcp_tools, "_switch_monitor", join_during_the_switch)
        mark = len(d.received)
        if how == "click":
            await refused_for_the_prompt(env, r.sid, "support_click", {"x": 10, "y": 20})
        else:
            got = await ok(env, "support_steps", r.sid, steps=[{"do": "click", "x": 10, "y": 20}, {"do": "keys", "keys": "tab"}])
            assert (got["sent"], got["stopped_at"]) == (0, 1)
            assert got["steps"][0]["error"] == "prompt_open"
        assert tasks
        await nothing_sent(env, d, r.sid, mark)
        r.gate.set()
        await tasks[0]
        await d.close()
    run(go())


@pytest.mark.parametrize("end", ["granted", "denied", "closed"])
def test_after_the_join_is_over_the_tools_and_viewers_go_on(env, end):
    async def go():
        r = await rig(env)
        d = r.d
        v = await r.viewer()
        task = await r.join()
        await refused_for_the_prompt(env, r.sid)
        await v.wait(lambda: v.of("pc_prompt"), 30)
        assert v.of("pc_prompt") == [OPEN]
        if end == "closed":  # the joiner gives up; the PC has not answered yet
            await ok(env, "support_session_close", r.sid, OP_BOB)
        else:
            if end == "denied":
                d.join_consent = "denied"
            r.gate.set()
            joined = await task
            assert joined["isError"] == (end == "denied"), joined["text"]
        await ok(env, "support_keys", r.sid, keys="enter")
        await v.wait(lambda: len(v.of("pc_prompt")) >= 2, 30)
        assert v.of("pc_prompt") == [OPEN, CLOSED]
        late_viewer = await r.viewer()
        assert late_viewer.of("pc_prompt") == []
        if end == "closed":  # the PC's late answer changes nothing
            r.gate.set()
            assert (await task)["isError"]
            await ok(env, "support_keys", r.sid, keys="enter")
            assert v.of("pc_prompt") == [OPEN, CLOSED]
        await v.ws.close()
        await late_viewer.ws.close()
        await d.close()
    run(go())


def test_a_join_that_times_out_is_over(env_factory):
    env = env_factory(settings={**IDLE_CLOCK, "open_wait_s": 8.0})

    async def go():
        r = await rig(env)
        d = r.d
        v = await r.viewer()
        d.join_consent = "timeout"  # the PC never answers
        r.gate.set()
        task = await r.join()
        await refused_for_the_prompt(env, r.sid)
        joined = await task
        assert joined["isError"] and "no answer" in joined["text"], joined["text"]
        await ok(env, "support_keys", r.sid, keys="enter")
        await v.wait(lambda: len(v.of("pc_prompt")) >= 2, 30)
        assert v.of("pc_prompt") == [OPEN, CLOSED]
        await v.ws.close()
        await d.close()
    run(go())


def test_a_cancelled_join_is_over(env):
    async def go():
        r = await rig(env)
        d = r.d
        v = await r.viewer()
        d.join_gate = r.gate
        had = len(d.joins)
        env.token_for(OP_BOB)  # creates the operator: the join below does not come through a tool, and the watchdog drops an unknown one

        async def start():
            return asyncio.create_task(env.relay.sessions.open_participant(
                Operator(OP_BOB, "Bob"), env.relay.store.pc(r.pc_id), "cancel test", "ask", "manual"))
        task = await env.on_relay_loop(start)
        await until(lambda: len(d.joins) > had)
        await refused_for_the_prompt(env, r.sid)

        async def cancel():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await env.on_relay_loop(cancel)
        assert [p.left_reason for p in r.s.participants.values() if p.operator.user_id == OP_BOB] == ["join_failed"]  # the cancel, no revocation
        await ok(env, "support_keys", r.sid, keys="enter")
        await v.wait(lambda: len(v.of("pc_prompt")) >= 2, 30)
        assert v.of("pc_prompt") == [OPEN, CLOSED]
        await v.ws.close()
        await d.close()
    run(go())


def test_two_joins_end_the_pause_only_when_both_are_over(env):
    async def go():
        # there are 3 places: Alice takes only a manual one (for the viewer), Bob is the agent, Carol the second join
        d, pc_id, sid = await session(env, kind="manual", features=FEATS)
        r = Rig(env, d, pc_id, sid, None)
        v = await r.viewer()
        first_gate = r.gate
        first = await r.join(kind="ai")
        r.gate = asyncio.Event()
        second = await r.join(OP_CAROL)
        await v.wait(lambda: v.of("pc_prompt"), 30)
        first_gate.set()
        assert not (await first)["isError"]
        await refused_for_the_prompt(env, r.sid, user=OP_BOB)
        assert v.of("pc_prompt") == [OPEN]
        r.gate.set()
        assert not (await second)["isError"]
        await ok(env, "support_keys", r.sid, OP_BOB, keys="enter")
        await v.wait(lambda: len(v.of("pc_prompt")) >= 2, 30)
        assert v.of("pc_prompt") == [OPEN, CLOSED]
        await v.ws.close()
        await d.close()
    run(go())


def test_a_join_that_asks_nobody_pauses_nothing(env):
    async def go():
        r = await rig(env)
        d = r.d
        v = await r.viewer()
        task = await r.join(mode="no_prompt")
        mark = len(d.received)
        await ok(env, "support_keys", r.sid, keys="enter")
        await input_frames(d, mark, 1)
        r.gate.set()
        assert not (await task)["isError"]
        await v.wait(lambda: v.of("participants"), 30)  # sent after the join is over
        assert v.of("pc_prompt") == []
        await v.ws.close()
        await d.close()
    run(go())


def test_a_pc_that_requires_consent_is_asked_for_no_prompt_too(env):
    async def go():
        r = await rig(env, features=FEATS + ["consent_required"], join_consent="granted")
        v = await r.viewer()
        task = await r.join(mode="no_prompt")
        await refused_for_the_prompt(env, r.sid)
        await v.wait(lambda: v.of("pc_prompt"), 30)
        r.gate.set()
        assert not (await task)["isError"]
        await ok(env, "support_keys", r.sid, keys="enter")
        await v.wait(lambda: len(v.of("pc_prompt")) >= 2, 30)
        assert v.of("pc_prompt") == [OPEN, CLOSED]
        await v.ws.close()
        await r.d.close()
    run(go())


def test_a_viewer_that_attaches_during_the_join_is_told_once(env):
    async def go():
        r = await rig(env)
        task = await r.join()
        v = await r.viewer()
        assert v.of("pc_prompt") == [OPEN]
        r.gate.set()
        await task
        await v.wait(lambda: len(v.of("pc_prompt")) >= 2, 30)
        assert v.of("pc_prompt") == [OPEN, CLOSED]
        await v.ws.close()
        await r.d.close()
    run(go())


def test_the_viewer_s_input_is_still_forwarded_during_a_join(env):
    async def go():
        r = await rig(env)
        d = r.d
        v = await r.viewer()
        task = await r.join()
        mark = len(d.received)
        await v.send({"t": "input", "ev": CLICK_EVENTS})  # the PC drops it, not the relay
        (frame,) = await input_frames(d, mark, 1)
        assert frame["ev"] == CLICK_EVENTS and frame.get("viewer") is True
        r.gate.set()
        await task
        await v.ws.close()
        await d.close()
    run(go())


def test_an_old_pc_s_viewers_get_no_notice(env):
    async def go():
        r = await rig(env, features=DEFAULT_FEATURES)
        v = await r.viewer()
        task = await r.join()
        await refused_for_the_prompt(env, r.sid)
        during = await r.viewer()
        r.gate.set()
        assert not (await task)["isError"]
        await v.wait(lambda: v.of("participants"), 30)  # sent after the join is over
        await during.wait(lambda: during.of("participants"), 30)
        assert v.of("pc_prompt") == [] and during.of("pc_prompt") == []
        await v.ws.close()
        await during.ws.close()
        await r.d.close()
    run(go())


def test_a_join_pauses_only_its_own_session(env):
    async def go():
        r = await rig(env)
        d2, _, sid2 = await session(env, features=FEATS)
        task = await r.join()
        await refused_for_the_prompt(env, r.sid)
        mark = len(d2.received)
        await ok(env, "support_keys", sid2, keys="enter")
        await input_frames(d2, mark, 1)
        r.gate.set()
        await task
        await r.d.close()
        await d2.close()
    run(go())


# ------------------------------------------------------------------ what the tools say

def test_the_tool_texts_tell_what_the_pc_drops(env):
    async def go():
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{env.base}/mcp", headers=env.headers(), json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        texts = {t["name"]: t["description"] for t in r.json()["result"]["tools"]}
        for name in ("support_click", "support_type", "support_keys", "support_scroll", "support_steps"):
            assert "prompt_open" in texts[name], name
        for name in ("support_click", "support_steps"):
            assert "does nothing" in texts[name] and "the program that had the focus" in texts[name], name
        assert "does not take the focus" in texts["support_type"]
        assert "input_refused [{window, by, count, at}]" in texts["support_session_status"]
        assert not [name for name, text in texts.items() if "may press Abort" in text]
    run(go())
