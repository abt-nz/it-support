# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""A tool call holds the idle clock of its place while it runs, and the clock starts again when the call ends; `you_idle` says
`held_by_call`. `manual_session` also says when and why the caller's own ai place left. A PC lost during a request is
`pc_offline` in every tool, and a text of the PC cannot pass for that answer."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time

import pytest

from conftest import IDLE_CLOCK, OP_ALICE, OP_BOB, new_daemon, run
from fake_daemon import DEFAULT_FEATURES
from it_support import mcp_tools
from test_field_check import click
from test_idle_limit import ERR, call, idle_out, idle_why, left, opened, place, refused, started, status
from test_multi_operator import sess, until
from test_tools import session, tmp_slot

PC_OFFLINE = ERR + "pc_offline: the PC went offline"
PC_TEXT = "PC went offline"  # the relay's wording for people; here also what a PC may answer as its own error
OK = {"exit_code": 0, "stdout": "ok\n", "stderr": "", "truncated": False, "duration_ms": 7}
FAILED = {"ok": False, "error": "exec_error: boom"}


class HeldPC:
    """The fake PC answers an `exec` only when the test says so. Each call of a test has a command of its own."""

    def __init__(self, d) -> None:
        self.d, self.gates, self.results = d, {}, {}
        d.exec_result = self._exec

    async def _exec(self, m):
        command = m["command"]
        await self.gates.setdefault(command, asyncio.Event()).wait()
        return self.results[command]

    async def start(self, env, sid, command="first", user=OP_ALICE) -> asyncio.Task:
        """support_exec in a task; returns once the PC has the command, so the call is running in the relay."""
        task = asyncio.create_task(env.tool("support_exec", {"session_id": sid, "command": command}, user=user, timeout=120))
        await self.d.wait_for(lambda: command in self.gates, 30)
        return task

    def answer(self, command="first", res=OK) -> None:
        self.results[command] = res
        self.gates[command].set()


async def idle_of(env, sid, kind="ai", user=OP_ALICE) -> dict:
    return (await status(env, sid, user))["you_idle"][kind]


async def held(env, sid, kind="ai", user=OP_ALICE) -> bool:
    flag = (await idle_of(env, sid, kind, user))["held_by_call"]
    assert type(flag) is bool, flag
    return flag


async def past_the_limit(env, canary, *places) -> None:
    """Age the held `places` and the `canary` past idle_s (600 s) in one step. The look of the watchdog that removes the canary has
    judged the others too: no fixed wait is needed to know that they were not taken for idle."""
    await env.rewind_activity(700, canary, *places)
    await until(lambda: not canary.live, 30)
    assert all(p.live and not p.leaving for p in places)


# ------------------------------------------------------------------ a call holds the clock of its place

def test_the_clock_starts_again_when_the_call_ends(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        pc, ai = HeldPC(d), place(env, sid)
        task = await pc.start(env, sid)
        await past_the_limit(env, place(env, sid, OP_BOB), ai)
        pc.answer()
        r = await task
        assert not r["isError"], r["text"]
        mine = await idle_of(env, sid)
        assert mine["held_by_call"] is False and mine["idle_s"] < 60  # 700 s and more without the restart at the end
        await idle_out(env, ai)
        st = await status(env, sid)
        assert st["state"] == "ended" and st["end_reason"] == "idle"
        await d.close()
    run(go())


@pytest.mark.parametrize("res", [OK, FAILED], ids=["ok", "error"])
@pytest.mark.parametrize("order", [("first", "second"), ("second", "first")], ids=["older_ends_first", "newer_ends_first"])
def test_the_end_of_one_call_does_not_free_the_place_while_another_runs(env_factory, order, res):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        pc, ai = HeldPC(d), place(env, sid)
        tasks = {name: await pc.start(env, sid, name) for name in ("first", "second")}
        sooner, later = order
        pc.answer(sooner, res)
        assert (await tasks[sooner])["isError"] is (res is FAILED)
        r = await call(env, "support_job_list", sid)  # a short call that runs and ends meanwhile
        assert not r["isError"], r["text"]
        assert await held(env, sid)
        await past_the_limit(env, place(env, sid, OP_BOB), ai)
        assert await held(env, sid)
        pc.answer(later)
        r = await tasks[later]
        assert not r["isError"], r["text"]
        mine = await idle_of(env, sid)
        assert mine["held_by_call"] is False and mine["idle_s"] < 60
        await idle_out(env, ai)
        await d.close()
    run(go())


def test_a_call_that_ends_with_an_error_of_the_pc_releases_the_place(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        pc, ai = HeldPC(d), place(env, sid)
        task = await pc.start(env, sid)
        assert await held(env, sid)
        await past_the_limit(env, place(env, sid, OP_BOB), ai)
        pc.answer(res=FAILED)
        r = await task
        assert r["isError"] and "exec_error" in r["text"], r["text"]
        mine = await idle_of(env, sid)
        assert mine["held_by_call"] is False and mine["idle_s"] < 60
        await idle_out(env, ai)
        await d.close()
    run(go())


@pytest.mark.parametrize("kind, tool, args, code", [
    ("ai", "support_exec", {"command": "whoami", "shell": "cmd", "distribution": "x"}, "bad_request"),
    ("manual", "support_screenshot", {}, "manual_session"),
], ids=["bad_argument", "manual_session"])
def test_a_call_refused_after_it_found_the_place_releases_it(env_factory, kind, tool, args, code):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, kind))
        r = await env.tool(tool, {"session_id": sid, **args})
        assert r["isError"] and r["text"].startswith(f"{ERR}{code}: "), r["text"]
        assert not await held(env, sid, kind)
        await idle_out(env, place(env, sid, kind=kind))
        await d.close()
    run(go())


def test_a_cancelled_call_releases_the_place(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        HeldPC(d)  # the command is never answered
        ai = place(env, sid)

        async def begin():  # on the relay's loop, so that the test can cancel the call
            args = {"session_id": sid, "command": "first"}
            return asyncio.create_task(mcp_tools.call(env.relay, None, "support_exec", args, ai.operator))
        task = await env.on_relay_loop(begin)
        await d.wait_for(lambda: any(m["t"] == "exec" for m in d.received), 30)
        assert await held(env, sid)
        await past_the_limit(env, place(env, sid, OP_BOB), ai)

        async def cancel():
            task.cancel()
            await asyncio.wait([task])
            return task.cancelled()
        assert await env.on_relay_loop(cancel)
        mine = await idle_of(env, sid)
        assert mine["held_by_call"] is False and mine["idle_s"] < 60
        await idle_out(env, ai)
        await d.close()
    run(go())


def test_status_and_link_hold_nothing_and_restart_nothing(env_factory):
    env = env_factory(settings={**IDLE_CLOCK, "idle_s": 1200.0})

    async def go():
        d, _, sid = await started(env)
        await env.rewind_activity(100, place(env, sid))
        for _ in range(2):
            mine = await idle_of(env, sid)
            assert mine["held_by_call"] is False and mine["held_by_job"] is False and mine["idle_s"] >= 100
        r = await call(env, "support_session_link", sid)
        assert not r["isError"], r["text"]
        mine = await idle_of(env, sid)
        assert mine["held_by_call"] is False and mine["idle_s"] >= 100
        await d.close()
    run(go())


def test_a_job_and_a_call_are_told_apart_and_a_call_that_looks_twice_holds_once(env_factory):
    """support_job_status with wait_s looks its place up before and after the wait."""
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env)
        d.job_script = {"hold": True}
        r = await call(env, "support_exec", sid, background=True)
        assert not r["isError"], r["text"]
        jid, ai = r["data"]["job_id"], place(env, sid)
        mine = await idle_of(env, sid)
        assert mine["held_by_job"] is True and mine["held_by_call"] is False
        task = asyncio.create_task(env.tool("support_job_status", {"job_id": jid, "wait_s": 50}, timeout=120))
        end = time.monotonic() + 30
        while not await held(env, sid):
            assert time.monotonic() < end and not task.done()
            await asyncio.sleep(0.05)
        await d._job_end(d.jobs[jid], "exited", exit_code=0)
        r = await task
        assert not r["isError"], r["text"]
        # the end of the job restarts the owner's clock too, in its own steps: wait for that before the clock is aged
        await until(lambda: not env.relay.jobs.get(jid).running and time.monotonic() - ai.last_activity < 60, 30)
        mine = await idle_of(env, sid)
        assert mine["held_by_job"] is False and mine["held_by_call"] is False
        await idle_out(env, ai)
        await d.close()
    run(go())


def test_a_screenshot_with_an_image_leaves_nothing_held(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env)
        r = await call(env, "support_screenshot", sid, image=True)
        assert not r["isError"], r["text"]
        assert not await held(env, sid)
        await idle_out(env, place(env, sid))
        await d.close()
    run(go())


def test_a_context_built_without_a_call_leaves_nothing_held(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env)
        ai = place(env, sid)

        async def look():
            c = mcp_tools.Ctx(env.relay, ai.operator, None)
            c.session(sid)
            c.session(sid, kind="ai")
        await env.on_relay_loop(look)
        await idle_out(env, ai)
        await d.close()
    run(go())


def test_other_places_idle_out_while_a_call_holds_one(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_ALICE, "manual"), (OP_BOB, "ai"))
        pc = HeldPC(d)
        ai, manual, bob = place(env, sid), place(env, sid, kind="manual"), place(env, sid, OP_BOB)
        task = await pc.start(env, sid)
        mine = (await status(env, sid))["you_idle"]
        assert mine["ai"]["held_by_call"] is True and mine["manual"]["held_by_call"] is False
        assert (await idle_of(env, sid, user=OP_BOB))["held_by_call"] is False
        await env.rewind_activity(700, ai, manual, bob)
        await until(lambda: not manual.live and not bob.live, 30)
        assert ai.live and not ai.leaving and sess(env, sid).state == "active"
        assert set((await status(env, sid))["you_idle"]) == {"ai"}
        pc.answer()
        r = await task
        assert not r["isError"], r["text"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ a place or a session that ends during the call

def test_a_place_that_left_during_its_call_is_not_touched_by_the_end_of_the_call(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        pc, ai = HeldPC(d), place(env, sid)
        task = await pc.start(env, sid)
        r = await call(env, "support_session_close", sid)
        assert not r["isError"] and r["data"]["ended"] is False, r["text"]
        clock = ai.last_activity
        pc.answer()
        r = await task
        assert "internal_error" not in r["text"], r["text"]
        assert not ai.live and ai.last_activity == clock and sess(env, sid).state == "active"
        await d.close()
    run(go())


def test_the_end_of_an_old_call_does_not_restart_the_clock_of_a_new_place(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, pc_id, sid = await started(env, (OP_ALICE, "ai"), (OP_BOB, "ai"))
        pc = HeldPC(d)
        task = await pc.start(env, sid)
        r = await call(env, "support_session_close", sid)
        assert not r["isError"] and r["data"]["ended"] is False, r["text"]
        assert (await opened(env, pc_id))["session_id"] == sid
        ai = place(env, sid)
        assert not await held(env, sid)  # the old call holds the place that left, not this one
        await env.rewind_activity(100, ai)
        clock = ai.last_activity
        pc.answer()
        r = await task
        assert "internal_error" not in r["text"], r["text"]
        mine = await idle_of(env, sid)
        assert ai.last_activity == clock and mine["idle_s"] >= 100 and mine["held_by_call"] is False
        await idle_out(env, ai)
        await d.close()
    run(go())


@pytest.mark.parametrize("how, reason", [("max_duration", "max_duration"), ("abort", "client_abort")])
def test_a_held_call_does_not_keep_a_session_from_ending(env_factory, how, reason):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env)
        pc, s, ai = HeldPC(d), sess(env, sid), place(env, sid)
        task = await pc.start(env, sid)
        if how == "abort":
            await d.end_session("client_abort")
        else:
            async def expire():
                s.expires_at = time.time() - 1
            await env.on_relay_loop(expire)
        await until(lambda: s.ended.is_set(), 30)
        assert s.end_reason == reason
        clocks = (s.last_activity, ai.last_activity)
        pc.answer()
        r = await task
        assert "internal_error" not in r["text"], r["text"]
        assert (s.last_activity, ai.last_activity) == clocks and s.state == "ended"
        assert (await status(env, sid))["you_idle"] == {}
        await d.close()
    run(go())


# ------------------------------------------------------------------ manual_session says when the ai place left

def manual_session(tool: str) -> str:
    return (f"{ERR}manual_session: {tool} is only available in an AI session (your place in this one is kind=manual, operated by a person "
            "through the viewer); open again with support_session_open kind=ai: it adds an AI place beside this one, no need to close")


@pytest.mark.parametrize("how", ["idle", "closed"])
def test_manual_session_says_when_and_why_the_ai_place_left(env_factory, how):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "manual"), (OP_ALICE, "ai"))
        if how == "idle":
            await idle_out(env, place(env, sid))
            why = idle_why(600)
        else:
            r = await call(env, "support_session_close", sid, kind="ai")
            assert not r["isError"] and r["data"]["ended"] is False, r["text"]
            why = r"\(operator_close\)"
        r = await call(env, "support_job_list", sid)  # the manual place is there and may call this
        assert not r["isError"], r["text"]
        for tool in ("support_screenshot", "support_exec", "support_clipboard_get"):
            text = await refused(env, tool, sid)
            assert re.fullmatch(re.escape(manual_session(tool)) + "; " + left("ai", why), text), text
        assert place(env, sid, kind="manual").live
        await d.close()
    run(go())


@pytest.mark.parametrize("others", [False, True], ids=["alone", "another_operator_left"])
def test_manual_session_of_a_caller_without_an_ai_place_is_unchanged(env_factory, others):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "manual"), *([(OP_BOB, "ai")] if others else []))
        if others:
            await idle_out(env, place(env, sid, OP_BOB))
        for tool in ("support_screenshot", "support_exec"):
            assert await refused(env, tool, sid) == manual_session(tool)
        await d.close()
    run(go())


# ------------------------------------------------------------------ a PC lost during a request

def on_request(d, kind: str, act) -> None:
    """``act(message)`` answers the requests of this kind in place of the fake PC."""
    real = d._on_json

    async def on_json(m):
        if m["t"] == kind:
            await act(m)
        else:
            await real(m)
    d._on_json = on_json


def drop_on(d, kind: str) -> None:
    """The PC goes away when this request reaches it."""
    async def drop(_m):
        d._later(d.ws.close())
    on_request(d, kind, drop)


def refuse_on(d, kind: str, error: str) -> None:
    """The PC answers this request with an error text of its own."""
    async def refuse(m):
        await d._res(m, ok=False, error=error)
    on_request(d, kind, refuse)


def outcomes(caplog, tool: str) -> list[str]:
    rows = [json.loads(r.getMessage()) for r in caplog.records if r.name == "support.audit"]
    return [r["outcome"] for r in rows if r["event"] == "tool" and r["tool"] == tool]


def source(env) -> str:
    (tmp_slot(env) / "tool.exe").write_bytes(b"MZ tool")
    return f"storage/tmp/{OP_ALICE}/tool.exe"


# id -> (tool, its arguments, the request at which the PC goes away)
LOST = {
    "exec": ("support_exec", {"command": "whoami"}, "exec"),
    "background": ("support_exec", {"command": "whoami", "background": True}, "job_start"),
    "screenshot": ("support_screenshot", {}, "screenshot"),
    "ui_find": ("support_ui_find", {}, "exec"),
    "clipboard_get": ("support_clipboard_get", {}, "clip_get"),
    "clipboard_set": ("support_clipboard_set", {"text": "x"}, "clip_set"),
    "file_list": ("support_file_list", {"path": "C:\\data"}, "file_list"),
    "file_pull": ("support_file_pull", {"path": "C:\\data\\report.txt"}, "file_get"),
    "file_push": ("support_file_push", {"dest_path": "C:\\drop\\tool.exe"}, "file_put"),
    "protected_folder": ("support_file_push", {}, "exec"),
    "indicator_place": ("support_indicator_place", {"corner": "top_left"}, "indicator_place"),
}


@pytest.mark.parametrize("case", list(LOST))
def test_a_pc_lost_during_a_request_is_pc_offline(env_factory, caplog, case):
    env = env_factory(settings=IDLE_CLOCK)
    caplog.set_level(logging.INFO, logger="support.audit")
    tool, args, kind = LOST[case]

    async def go():
        d, _, sid = await session(env, features=[*DEFAULT_FEATURES, "indicator_place"])
        drop_on(d, kind)
        if tool == "support_file_push":
            r = await env.tool(tool, {"session_id": sid, "file_path": source(env), **args})
        else:
            r = await env.tool(tool, {"session_id": sid, **args})
        assert r["isError"] and r["text"] == PC_OFFLINE, r["text"]
        assert outcomes(caplog, tool) == ["pc_offline"]
        await d.close()
    run(go())


def test_a_pc_lost_during_the_check_of_a_field_is_pc_offline(env_factory, caplog):
    env = env_factory(settings=IDLE_CLOCK)
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        d, _, sid = await session(env)
        await click(env, d, sid)
        drop_on(d, "exec")
        r = await env.tool("support_type", {"session_id": sid, "text": "sample", "check": True})
        assert r["isError"] and r["text"] == PC_OFFLINE, r["text"]
        assert outcomes(caplog, "support_type") == ["pc_offline"]
        await d.close()
    run(go())


def test_the_journal_keeps_the_words_for_people(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await session(env)
        drop_on(d, "exec")
        r = await env.tool("support_exec", {"session_id": sid, "command": "whoami"})
        assert r["text"] == PC_OFFLINE, r["text"]
        assert PC_TEXT in env.journal() and "pc_offline: the PC went offline" not in env.journal()
        await d.close()
    run(go())


def test_a_pc_lost_during_the_final_output_of_a_job_has_the_code(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await session(env)
        d.job_script = {"hold": True}
        r = await env.tool("support_exec", {"session_id": sid, "command": "whoami", "background": True})
        assert not r["isError"], r["text"]
        jid = r["data"]["job_id"]
        drop_on(d, "job_output")
        await d._job_end(d.jobs[jid], "exited", exit_code=0)
        await until(lambda: env.relay.jobs.get(jid).output_error is not None, 30)
        r = await env.tool("support_job_status", {"job_id": jid})
        assert not r["isError"] and r["data"]["output_error"] == "pc_offline: the PC went offline", r["text"]
        assert env.relay.jobs.get(jid).fetch_error == PC_TEXT  # the journal's words stay
        await d.close()
    run(go())


@pytest.mark.parametrize("kind", ["session_start", "session_join"])
def test_a_pc_lost_while_a_place_is_opened_has_the_code(env_factory, kind):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        if kind == "session_join":
            await opened(env, pc_id, OP_BOB)
        drop_on(d, kind)
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "tool tests", "kind": "ai"})
        assert r["isError"] and r["text"].startswith(f"{ERR}pc_offline: "), r["text"]
        await d.close()
    run(go())


SUPPLIED = ["exec", "background", "screenshot", "clipboard_get", "clipboard_set", "file_list", "file_pull", "file_push"]


@pytest.mark.parametrize("case", SUPPLIED)
def test_the_same_words_from_the_pc_are_its_own_error(env_factory, caplog, case):
    env = env_factory(settings=IDLE_CLOCK)
    caplog.set_level(logging.INFO, logger="support.audit")
    tool, args, kind = LOST[case]

    async def go():
        d, _, sid = await session(env)
        if tool == "support_file_push":
            d.put_error = {"error": PC_TEXT}
            args_sent = {"file_path": source(env), **args}
        else:
            refuse_on(d, kind, PC_TEXT)
            args_sent = args
        r = await env.tool(tool, {"session_id": sid, **args_sent})
        assert r["isError"] and r["text"].startswith(f"{ERR}pc_error: ") and "pc_offline" not in r["text"], r["text"]
        (outcome,) = outcomes(caplog, tool)
        assert outcome != "pc_offline"
        await d.close()
    run(go())


@pytest.mark.parametrize("tool, args", [
    ("support_type", {"text": "sample", "check": True}),
    ("support_click", {"x": 100, "y": 50, "window": "Setup"}),
], ids=["field_check", "window_check"])
def test_the_same_words_from_the_pc_during_a_check_are_not_pc_offline(env_factory, caplog, tool, args):
    env = env_factory(settings=IDLE_CLOCK)
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        d, _, sid = await session(env)
        await click(env, d, sid)
        caplog.clear()
        refuse_on(d, "exec", PC_TEXT)
        r = await env.tool(tool, {"session_id": sid, **args})
        assert r["isError"] and not r["text"].startswith(f"{ERR}pc_offline"), r["text"]
        (outcome,) = outcomes(caplog, tool)
        assert outcome != "pc_offline"
        await d.close()
    run(go())
