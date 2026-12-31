# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""support_steps: clicks, typing, keys and waits in one call. All steps are checked before anything is journaled or sent; it stops at
the first failed step and says what was sent; session, ai place and access are checked again before every step; the call stays within
its 50 s."""
from __future__ import annotations

import asyncio
import json
import time

import pytest

pytest.importorskip("PIL")

from conftest import OP_BOB, run  # noqa: E402
from fake_daemon import DEFAULT_FEATURES  # noqa: E402
from field_helpers import SILENT, FieldPC, presses, typed, window_answer  # noqa: E402
from it_support import mcp_tools, uia  # noqa: E402
from it_support.journal import JournalError  # noqa: E402
from screen_helpers import payload, raw, revoke_access, rows_tsv, sent  # noqa: E402
from test_ai_actions import ai_session, carried  # noqa: E402
from test_journal_format import details, env_lines  # noqa: E402
from test_screen_errors import barrier, status  # noqa: E402
from test_target_user_spec import LFEATS, U9, open_ok, tdaemon  # noqa: E402
from test_tools import _mock_ocr, session  # noqa: E402

LOOK = {"mode": "image", "delay_ms": 0}


def click_(x=100, y=50, **more) -> dict:
    return {"do": "click", "x": x, "y": y, **more}


def type_(text, **more) -> dict:
    return {"do": "type", "text": text, **more}


def keys_(keys) -> dict:
    return {"do": "keys", "keys": keys}


def wait_(ms) -> dict:
    return {"do": "wait", "ms": ms}


async def opened(env, **dkw):
    d, pc_id, sid = await session(env, **dkw)
    return d, pc_id, sid, FieldPC(d)


async def steps(env, sid, items, **more) -> dict:
    return await env.tool("support_steps", {"session_id": sid, "steps": items, **more})


def data_of(r) -> dict:
    assert not r["isError"], r["text"]
    return r["data"]


def failed_at(data: dict, n: int, error: str) -> dict:
    """The list stopped at step `n`: it is the last one listed."""
    assert data["ok"] is False and data["stopped_at"] == n and len(data["steps"]) == n, data
    last = data["steps"][-1]
    assert (last["n"], last["result"], last["error"]) == (n, "failed", error), last
    assert last["message"], last
    return last


def ai_events(env) -> list[str]:
    return [ln.split(" | ")[3] for ln in env_lines(env) if " | AI_" in ln]


# ------------------------------------------------------------------ the schema

def test_the_schema_and_the_limits():
    tool = next(t for t in mcp_tools.TOOLS if t["name"] == "support_steps")
    schema = tool["inputSchema"]
    assert set(schema["required"]) == {"session_id", "steps"} and set(schema["properties"]) == {"session_id", "steps", "look"}
    arr = schema["properties"]["steps"]
    assert (arr["type"], arr["minItems"], arr["maxItems"]) == ("array", 1, 20)
    item = arr["items"]
    assert item["additionalProperties"] is False and item["required"] == ["do"]
    props = item["properties"]
    assert set(props) == {"do", "x", "y", "monitor", "button", "double", "text", "check", "name", "automation_id", "method", "keys", "ms", "window"}
    assert props["do"]["enum"] == ["click", "type", "keys", "wait"]
    assert props["check"]["type"] == "boolean" and props["check"].get("default") is not False
    assert (props["ms"]["minimum"], props["ms"]["maximum"]) == (1, 20000)  # above 5000 only with `window`, which the relay checks
    assert props["text"]["maxLength"] == 4096 and props["name"]["maxLength"] == props["automation_id"]["maxLength"] == 100
    assert "stopped_at" in tool["description"] and "not_checked" in tool["description"]
    assert (mcp_tools.STEPS_MAX, mcp_tools.STEPS_WAIT_MS) == (20, 20000)


# ------------------------------------------------------------------ all steps sent

def test_a_form_is_filled_in_one_call(env):
    async def go():
        d, _, sid, pc = await opened(env)
        mark = len(d.received)
        data = data_of(await steps(env, sid, [click_(), type_("sample text one"), keys_("tab"), wait_(100), type_("two", check=False),
                                               click_(100, 90), type_("three", name="Amount", automation_id="amt")]))
        ok = {"result": "checked", "focus": "checked", "value": "yes"}
        assert data == {"ok": True, "count": 7, "sent": 6, "steps": [  # `sent`: the steps whose input left the relay, not the wait
            {"n": 1, "do": "click", "result": "sent"}, {"n": 2, "do": "type", **ok}, {"n": 3, "do": "keys", "result": "sent"},
            {"n": 4, "do": "wait", "result": "done"}, {"n": 5, "do": "type", "result": "sent"},
            {"n": 6, "do": "click", "result": "sent"}, {"n": 7, "do": "type", **ok}]}
        assert [m["t"] for m in d.received[mark:] if m["t"] in ("exec", "input")] == [
            "input", "exec", "input", "exec", "input", "input", "input", "exec", "input", "exec"]
        assert typed(d) == ["sample text one", "two", "three"] and presses(d, "Tab") == 1
        before = [a for a in pc.runs if a["when"] == "before"]
        assert [(a["x"], a["y"]) for a in before] == [(100, 50), (100, 90)]
        assert (before[1]["name"], before[1]["automation_id"]) == ("Amount", "amt") and "name" not in before[0]
        for text in ("sample text one", "three"):
            assert all(text not in c for c in pc.commands) and text not in env.journal() and text not in json.dumps(data)
        await d.close()
    run(go())


def test_a_click_made_before_the_call_is_the_point(env):
    async def go():
        d, _, sid, pc = await opened(env)
        assert not (await env.tool("support_click", {"session_id": sid, "x": 7, "y": 8}))["isError"]
        data = data_of(await steps(env, sid, [type_("a")]))
        assert data["ok"] is True and data["steps"][0]["result"] == "checked"
        assert (pc.runs[0]["x"], pc.runs[0]["y"]) == (7, 8)
        await d.close()
    run(go())


@pytest.mark.parametrize("code", ["password", "password_unknown"])
def test_a_password_step_is_sent_and_the_list_goes_on(env, code):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.before = code
        data = data_of(await steps(env, sid, [click_(), type_("pw-sample"), keys_("enter")]))
        assert data["ok"] is True and data["sent"] == 3
        assert data["steps"][1] == {"n": 2, "do": "type", "result": "sent", "focus": "checked", "value": "not_readable", "why": code}
        assert [a["when"] for a in pc.runs] == ["before"] and "hash" not in pc.runs[0]
        await d.wait_for(lambda: presses(d, "Enter") == 1, 5)
        await d.close()
    run(go())


def test_an_app_without_fields_is_typed_unchecked_and_the_list_goes_on(env):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.before = "no_info"
        data = data_of(await steps(env, sid, [click_(), type_("a"), keys_("enter")]))
        entry = data["steps"][1]
        assert data["ok"] is True and (entry["result"], entry["focus"], entry["why"]) == ("sent", "not_checked", "no_info")
        await d.wait_for(lambda: presses(d, "Enter") == 1, 5)
        assert typed(d) == ["a"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ refused before anything

GOOD = keys_("a")
BAD_STEPS = {
    "click_without_y": ([GOOD, {"do": "click", "x": 1}], 2),
    "click_without_x": ([GOOD, {"do": "click", "y": 1}], 2),
    "click_with_text": ([GOOD, click_(1, 1, text="a")], 2),
    "type_without_text": ([GOOD, {"do": "type", "check": False}], 2),
    "type_blank": ([GOOD, type_("   ", check=False)], 2),
    "type_with_keys": ([GOOD, type_("a", check=False, keys="enter")], 2),
    "keys_without_keys": ([GOOD, {"do": "keys"}], 2),
    "keys_with_a_point": ([GOOD, {"do": "keys", "keys": "enter", "x": 1}], 2),
    "wait_without_ms": ([GOOD, {"do": "wait"}], 2),
    "wait_with_text": ([GOOD, {"do": "wait", "ms": 5, "text": "a"}], 2),
    "point_outside": ([GOOD, click_(640, 1)], 2),
    "unknown_monitor": ([GOOD, click_(1, 1, monitor=7)], 2),
    "unknown_key": ([GOOD, keys_("ctrl+nosuchkey")], 2),
    "check_without_a_click": ([GOOD, type_("a")], 2),
    "check_before_the_click": ([type_("a"), click_()], 1),
    "waits_together": ([GOOD, wait_(5000), wait_(5000), wait_(5000), wait_(5000), wait_(1)], 6),
}


@pytest.mark.parametrize("case", list(BAD_STEPS))
def test_every_step_is_checked_before_anything_is_journaled_or_sent(env, case):
    items, n = BAD_STEPS[case]

    async def go():
        d, _, sid, pc = await opened(env)
        r = await steps(env, sid, items)
        assert r["isError"] and r["text"].startswith(f"Tool Access Error: bad_step: step {n}: "), r["text"]
        assert ai_events(env) == [] and pc.runs == []
        # the frames are ordered: one of the refused call would be at the PC before this key
        assert not (await env.tool("support_keys", {"session_id": sid, "keys": "f9"}))["isError"]
        await d.wait_for(lambda: presses(d, "F9") == 1, 5)
        assert len(sent(d, "input")) == 1
        await d.close()
    run(go())


@pytest.mark.parametrize("items", [
    [], [GOOD] * 21, "keys", [GOOD, {"do": "keys", "keys": "a", "bogus": 1}], [GOOD, {"do": "drag"}], [GOOD, {}],
    [GOOD, wait_(0)], [GOOD, wait_(5001)], [GOOD, type_("a" * 4097, check=False)], [GOOD, type_("a", name="n" * 101)],
    [GOOD, {"do": "click", "x": "1", "y": 1}],
], ids=["none", "too_many", "not_a_list", "unknown_field", "unknown_do", "no_do", "wait_zero", "wait_long", "text_long", "name_long",
        "x_not_a_number"])
def test_the_limits_of_the_schema(env, items):
    async def go():
        d, _, sid, pc = await opened(env)
        r = await steps(env, sid, items)
        assert r["isError"], r["text"]
        assert ai_events(env) == [] and pc.runs == [] and not sent(d, "input")
        await d.close()
    run(go())


def test_ctrl_alt_del_is_refused_with_the_tool_that_takes_it(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        sid = (await open_ok(env, pc_id, kind="ai"))["session_id"]
        r = await steps(env, sid, [keys_("a"), keys_("ctrl+alt+del")])
        assert r["isError"] and "bad_step: step 2: " in r["text"] and "support_keys" in r["text"], r["text"]
        assert ai_events(env) == [] and not sent(d, "input")
        await d.close()
    run(go())


def test_a_bad_look_is_refused_before_the_first_step(env):
    async def go():
        d, _, sid, _pc = await opened(env)
        r = await steps(env, sid, [keys_("a")], look={"mode": "video"})
        assert r["isError"] and "look.mode" in r["text"], r["text"]
        assert ai_events(env) == [] and not sent(d, "input")
        await d.close()
    run(go())


# ------------------------------------------------------------------ it stops at the first failed step

@pytest.mark.parametrize("before, error", [("elsewhere", "focus_elsewhere"), ("wrong_field", "wrong_field"), ("read_only", "read_only"),
                                           ("not_a_text_field", "not_a_text_field"), (SILENT, "check_failed")],
                         ids=["elsewhere", "wrong_field", "read_only", "not_a_text_field", "silent"])
def test_a_refused_typing_stops_the_list(env, monkeypatch, before, error):
    monkeypatch.setattr(mcp_tools, "CHECK_CALL_S", 0.5)

    async def go():
        d, _, sid, pc = await opened(env)
        pc.before = before
        r = await steps(env, sid, [click_(), type_("a"), keys_("enter")])
        data = data_of(r)  # not an error of the call: a step was sent
        assert data["count"] == 3 and data["sent"] == 1 and data["steps"][0] == {"n": 1, "do": "click", "result": "sent"}
        last = failed_at(data, 2, error)
        assert last["do"] == "type" and last["typed"] is False and "nothing was typed" in last["message"]
        if error == "read_only":
            assert "type without check (check=false)" in last["message"], last
        if error == "not_a_text_field":
            assert "the text field itself" in last["message"] and "check=false" in last["message"], last
        assert "AI_KEYS" not in ai_events(env) and "AI_TYPE" not in ai_events(env)
        assert not (await env.tool("support_keys", {"session_id": sid, "keys": "f9"}))["isError"]
        await d.wait_for(lambda: presses(d, "F9") == 1, 5)
        assert typed(d) == [] and presses(d, "Enter") == 0
        await d.close()
    run(go())


@pytest.mark.parametrize("after", ["changed", "elsewhere"])
def test_a_focus_that_left_during_the_typing_is_noted_and_the_list_goes_on(env, after):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.after = after
        data = data_of(await steps(env, sid, [click_(), type_("a"), keys_("enter")]))
        assert data["ok"] is True and data["sent"] == 3, data
        assert data["steps"][1] == {"n": 2, "do": "type", "result": "sent", "focus": "checked", "value": "not_readable", "why": "changed",
                                    "note": mcp_tools._FOCUS_LEFT}
        assert data["steps"][2] == {"n": 3, "do": "keys", "result": "sent"}
        await d.wait_for(lambda: presses(d, "Enter") == 1, 5)
        assert typed(d) == ["a"]
        await d.close()
    run(go())


def test_a_refused_first_step_is_still_no_error_of_the_call(env):
    async def go():
        d, _, sid, pc = await opened(env)
        assert not (await env.tool("support_click", {"session_id": sid, "x": 1, "y": 1}))["isError"]
        pc.before = "elsewhere"
        data = data_of(await steps(env, sid, [type_("a"), keys_("enter")]))
        assert data["sent"] == 0 and failed_at(data, 1, "focus_elsewhere")["typed"] is False
        await d.close()
    run(go())


def test_a_value_that_differs_stops_the_list_after_the_typing(env):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.held = "OLD-VALUE "
        data = data_of(await steps(env, sid, [click_(), type_("new"), keys_("enter")]))
        last = failed_at(data, 2, "value_differs")
        assert last["typed"] is True and data["sent"] == 2
        assert last["message"].endswith("(ctrl+a); a keyboard layout switcher on the PC may have changed it")
        assert "OLD-VALUE" not in json.dumps(data) and "OLD-VALUE" not in env.journal()
        assert not (await env.tool("support_keys", {"session_id": sid, "keys": "f9"}))["isError"]
        await d.wait_for(lambda: presses(d, "F9") == 1, 5)
        assert typed(d) == ["new"] and presses(d, "Enter") == 0
        await d.close()
    run(go())


# ------------------------------------------------------------------ session, place and access before every step

async def finish_access(env, d, sid, monkeypatch, how) -> None:
    if how == "abort":
        await d.end_session("client_abort")
    elif how == "offline":
        await d.ws.close()
    elif how == "revoked":
        revoke_access(env, monkeypatch)
    else:
        r = await env.tool("support_session_close", {"session_id": sid})
        assert not r["isError"] and r["data"]["ended"] is False, r["text"]


ENDS = {"abort": ("session_ended",), "offline": ("pc_offline", "session_ended"), "revoked": ("access_ended",),
        "left": ("not_a_participant",)}


async def with_bob(env, pc_id, sid) -> None:
    r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "tool tests", "kind": "ai"}, user=OP_BOB)
    assert not r["isError"] and r["data"]["session_id"] == sid, r["text"]


@pytest.mark.parametrize("how", list(ENDS))
def test_an_end_during_a_wait_stops_the_rest(env, monkeypatch, how):
    async def go():
        d, pc_id, sid, _pc = await opened(env)
        if how == "left":
            await with_bob(env, pc_id, sid)
        task = asyncio.create_task(steps(env, sid, [keys_("a"), wait_(1500), keys_("b")], look=LOOK))
        await d.wait_for(lambda: presses(d, "KeyA") == 1, 10)
        await finish_access(env, d, sid, monkeypatch, how)
        data = data_of(await task)
        assert data["ok"] is False and data["sent"] == 1 and data["stopped_at"] in (2, 3), data
        last = data["steps"][-1]
        assert last["result"] == "failed" and last["error"] in ENDS[how], last
        await asyncio.sleep(0.3)
        assert presses(d, "KeyB") == 0 and not sent(d, "screenshot")
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["revoked", "left"])
def test_access_is_checked_again_right_before_typing(env, monkeypatch, how):
    async def go():
        d, pc_id, sid, pc = await opened(env)
        if how == "left":
            await with_bob(env, pc_id, sid)

        async def end():
            await finish_access(env, d, sid, monkeypatch, how)
        pc.on["before"] = end
        data = data_of(await steps(env, sid, [click_(), type_("a"), keys_("b")]))
        assert data["sent"] == 1 and failed_at(data, 2, ENDS[how][0])["typed"] is False
        await asyncio.sleep(0.3)
        assert typed(d) == [] and presses(d, "KeyB") == 0
        await d.close()
    run(go())


def test_access_is_checked_again_between_two_steps_without_a_wait(env, monkeypatch):
    async def go():
        d, _, sid, pc = await opened(env)

        async def revoke():
            revoke_access(env, monkeypatch)
        pc.on["after"] = revoke
        data = data_of(await steps(env, sid, [click_(), type_("a"), keys_("b")]))
        assert data["ok"] is False and data["stopped_at"] in (2, 3) and data["steps"][-1]["error"] == "access_ended", data
        await asyncio.sleep(0.3)
        assert presses(d, "KeyB") == 0
        await d.close()
    run(go())


def test_access_that_ends_during_a_monitor_switch_stops_the_click(env, monkeypatch):
    async def go():
        d, _, sid, _pc = await opened(env)

        async def switch(s, monitor):
            revoke_access(env, monkeypatch)
        monkeypatch.setattr(mcp_tools, "_switch_monitor", switch)
        data = data_of(await steps(env, sid, [click_(), keys_("a")]))
        assert data["sent"] == 0 and failed_at(data, 1, "access_ended")
        await asyncio.sleep(0.3)
        assert not sent(d, "input")
        await d.close()
    run(go())


# ------------------------------------------------------------------ the 50 s of one call

def test_a_checked_typing_is_not_started_without_time_for_it(env, monkeypatch):
    async def go():
        d, _, sid, pc = await opened(env)
        monkeypatch.setattr(mcp_tools, "CALL_MAX_S", 2.0)  # less than CHECK_NEED_S
        data = data_of(await steps(env, sid, [click_(), type_("a")]))
        assert data["sent"] == 1 and failed_at(data, 2, "out_of_time").get("typed") in (False, None)
        assert pc.runs == [] and typed(d) == []
        await d.close()
    run(go())


def test_a_wait_longer_than_what_is_left_is_not_started(env, monkeypatch):
    async def go():
        d, _, sid, _pc = await opened(env)
        monkeypatch.setattr(mcp_tools, "CALL_MAX_S", 3.0)
        start = time.monotonic()
        data = data_of(await steps(env, sid, [keys_("a"), wait_(5000), keys_("b")]))
        assert time.monotonic() - start < 4.5  # the wait was not slept
        assert data["sent"] == 1
        failed_at(data, 2, "out_of_time")
        assert presses(d, "KeyB") == 0
        await d.close()
    run(go())


def test_a_slow_pc_does_not_hold_the_call_past_its_budget(env, monkeypatch):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.before = SILENT
        monkeypatch.setattr(mcp_tools, "CALL_MAX_S", 5.0)  # CHECK_CALL_S stays 12 s
        start = time.monotonic()
        data = data_of(await steps(env, sid, [click_(), type_("a"), keys_("b")]))
        assert time.monotonic() - start < 11
        assert data["stopped_at"] == 2 and data["steps"][-1]["error"] in ("check_failed", "out_of_time"), data
        assert typed(d) == [] and presses(d, "KeyB") == 0
        await d.close()
    run(go())


# ------------------------------------------------------------------ the look

def test_a_look_after_the_last_step(env, monkeypatch):
    _mock_ocr(monkeypatch, rows_tsv("Save"))

    async def go():
        d, _, sid, _pc = await opened(env)
        data = data_of(await steps(env, sid, [keys_("a"), keys_("b")], look={"mode": "text", "delay_ms": 0}))
        assert data["ok"] is True and data["look"]["ok"] is True and data["look"]["mode"] == "text"
        assert len(sent(d, "screenshot")) == 1
        await d.close()
    run(go())


def test_a_look_also_after_a_failed_step(env):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.before = "elsewhere"
        res = await raw(env, "support_steps", {"session_id": sid, "steps": [click_(), type_("a")], "look": LOOK})
        data = payload(res)
        failed_at(data, 2, "focus_elsewhere")
        assert data["look"]["ok"] is True and len(res["content"]) == 2 and len(sent(d, "screenshot")) == 1
        await d.close()
    run(go())


# ------------------------------------------------------------------ one action per step, and the journal

def test_each_step_names_its_own_action(env):
    async def go():
        d, _, sid, pid = await ai_session(env)
        FieldPC(d)
        mark = len(d.received)
        data = data_of(await steps(env, sid, [click_(), type_("one"), keys_("enter"), wait_(10), type_("two", check=False)]))
        assert data["ok"] is True
        await d.wait_for(lambda: typed(d) == ["one", "two"], 5)
        # the runs of the check carry none: the PC user reads one line for one step
        assert [(m["t"], m["ai_action"]) for m in carried(d, mark)] == [
            ("input", {"code": code, "by": pid}) for code in ("click", "type_text", "press_keys", "type_text")]
        await d.close()
    run(go())


def test_the_journal_has_one_line_per_step_with_its_number(env):
    async def go():
        d, _, sid, _pc = await opened(env)
        data_of(await steps(env, sid, [click_(), type_("one"), keys_("enter"), wait_(10)]))
        assert ai_events(env) == ["AI_STEPS", "AI_CLICK", "AI_UI", "AI_UI", "AI_TYPE", "AI_UI", "AI_UI", "AI_KEYS", "AI_WAIT"]
        assert details(env, "AI_STEPS")[0].startswith("count=4")
        assert details(env, "AI_CLICK") == ["monitor=0 x=100 y=50 cell=None button=left double=False step=1/4"]
        line = details(env, "AI_TYPE")[0]
        assert "length=3" in line and "focus=checked" in line and "step=2/4" in line, line
        assert len(details(env, "AI_UI")) == 4 and all("step=2/4" in ln for ln in details(env, "AI_UI"))
        assert details(env, "AI_KEYS") == ["keys=enter step=3/4"]
        assert details(env, "AI_WAIT") == ["ms=10 step=4/4"]
        await d.close()
    run(go())


def fail_journal_at(env, monkeypatch, at: str) -> None:
    real = env.relay.journal.append

    def append(pc_name, pc_id, session_id, operator, event, detail="", **kw):
        if event == at:
            raise JournalError("disk full")
        return real(pc_name, pc_id, session_id, operator, event, detail, **kw)
    monkeypatch.setattr(env.relay.journal, "append", append)


def test_nothing_is_sent_when_the_journal_cannot_be_written(env, monkeypatch):
    async def go():
        d, _, sid, _pc = await opened(env)
        fail_journal_at(env, monkeypatch, "AI_STEPS")
        r = await steps(env, sid, [keys_("a")])
        assert r["isError"] and "journal_failed" in r["text"], r["text"]
        await d.wait_for(lambda: env.relay.sessions.get(sid).state == "ended", 5)
        assert not sent(d, "input")
        await d.close()
    run(go())


def test_a_journal_that_fails_in_the_middle_stops_the_list(env, monkeypatch):
    async def go():
        d, _, sid, _pc = await opened(env)
        fail_journal_at(env, monkeypatch, "AI_KEYS")
        data = data_of(await steps(env, sid, [click_(), keys_("a"), keys_("b")], look=LOOK))
        assert data["sent"] == 1
        failed_at(data, 2, "journal_failed")
        await asyncio.sleep(0.3)
        assert presses(d, "KeyA") == 0 and presses(d, "KeyB") == 0 and not sent(d, "screenshot")
        await d.close()
    run(go())


# ------------------------------------------------------------------ window: on a click and on a wait

def test_a_click_and_a_wait_with_window(env):
    async def go():
        d, _, sid, pc = await opened(env)
        mark = len(d.received)
        data = data_of(await steps(env, sid, [click_(window="Amount report"), type_("sample text one"),
                                              {**wait_(2000), "window": "Saved as"}]))
        assert data == {"ok": True, "count": 3, "sent": 2, "steps": [
            {"n": 1, "do": "click", "result": "sent"},
            {"n": 2, "do": "type", "result": "checked", "focus": "checked", "value": "yes"},
            {"n": 3, "do": "wait", "result": "done"}]}
        assert [m["t"] for m in d.received[mark:] if m["t"] in ("exec", "input")] == ["exec", "input", "exec", "input", "exec", "exec"]
        point, front = pc.window_runs
        assert point == {"op": "window", "when": "point", "x": 100, "y": 50, "window": "Amount report", "own": "it-support"}
        assert front == {"op": "window", "when": "front", "window": "Saved as", "own": "it-support", "wait": 2.0}
        assert [m["timeout_s"] for m in pc.window_requests] == [15, 17]
        assert all((m["shell"], m["run_as"]) == ("powershell", "user") and "ai_action" not in m for m in pc.window_requests)
        assert ai_events(env) == ["AI_STEPS", "AI_UI", "AI_UI", "AI_CLICK", "AI_UI", "AI_UI", "AI_TYPE", "AI_UI", "AI_UI",
                                  "AI_WAIT", "AI_UI", "AI_UI"]
        sha = uia.script_sha256("window")
        lines = [ln for ln in details(env, "AI_UI") if "op=window" in ln]
        assert lines == [
            f'phase=start op=window when=point monitor=0 x=100 y=50 window="Amount report" script_sha256={sha} step=1/3',
            "phase=end op=window when=point result=yes exit_code=0 step=1/3",
            f'phase=start op=window when=front ms=2000 window="Saved as" script_sha256={sha} step=3/3',
            "phase=end op=window when=front result=yes exit_code=0 step=3/3",
        ]
        assert details(env, "AI_WAIT") == ['ms=2000 window="Saved as" step=3/3']
        assert [ln.endswith(" step=2/3") for ln in details(env, "AI_UI") if "op=check" in ln] == [True] * 4
        await d.close()
    run(go())


@pytest.mark.parametrize("plan, error, said", [
    (window_answer("no", "notepad", "Notes"), "window_not_there", "another window is at that point; nothing was clicked."),
    ("own", "window_not_there", "a window of this support program (it-support) lies over that point; nothing was clicked."),
    ("none", "window_unknown", "it cannot be told which window is at that point (Windows names no window there); nothing was clicked."),
], ids=["another", "own", "unknown"])
def test_a_refused_click_stops_the_list(env, plan, error, said):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.window = plan
        data = data_of(await steps(env, sid, [keys_("a"), click_(window="Report"), keys_("b")]))
        assert data["sent"] == 1 and data["count"] == 3, data
        last = failed_at(data, 2, error)
        assert last["do"] == "click" and last["message"].startswith(said), last
        if isinstance(plan, dict):
            assert "Notes" in last["message"] and "<untrusted:support" in last["message"], last
        assert "AI_CLICK" not in ai_events(env)
        assert not (await env.tool("support_keys", {"session_id": sid, "keys": "f9"}))["isError"]
        await d.wait_for(lambda: presses(d, "F9") == 1, 5)
        assert [e for e in d.inputs if e["k"] in ("down", "up", "move")] == [] and presses(d, "KeyB") == 0
        await d.close()
    run(go())


@pytest.mark.parametrize("plan, error, said", [
    (window_answer("no", "notepad", "Notes"), "window_not_there",
     "that window did not come to the front within 2500 ms; nothing more was sent. Look at the screen; "),
    ("own", "window_not_there", "a window of this support program (it-support) is in front, not that window, after 2500 ms; "
     "nothing more was sent. Look at the screen"),
    ("failed", "window_unknown", "it cannot be told which window is in front (the check failed on the PC); nothing more was sent. "
     "To go on without the check, repeat without window and look at the screen"),
], ids=["another", "own", "unknown"])
def test_a_wait_for_a_window_that_is_not_in_front_stops_the_list(env, plan, error, said):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.window = plan
        data = data_of(await steps(env, sid, [keys_("a"), {**wait_(2500), "window": "Report"}, keys_("b")]))
        last = failed_at(data, 2, error)
        assert data["sent"] == 1 and last["do"] == "wait", data
        if isinstance(plan, dict):
            assert last["message"].startswith(said), last
            got = json.loads(last["message"][len(said):])
            assert set(got) == {"in_front"} and "notepad" in got["in_front"]["process"] and "Notes" in got["in_front"]["title"]
            assert got["in_front"]["title"].startswith("<untrusted:support")
        else:
            assert last["message"] == said, last
        assert (pc.window_requests[0]["timeout_s"], pc.window_runs[0]["wait"]) == (18, 2.5)  # 15 s and the whole seconds of ms
        await asyncio.sleep(0.3)
        assert presses(d, "KeyB") == 0
        await d.close()
    run(go())


def test_the_relay_waits_for_the_check_of_a_wait_as_long_as_the_wait_and_the_check(env, monkeypatch):
    monkeypatch.setattr(mcp_tools, "CHECK_CALL_S", 0.5)

    async def go():
        d, _, sid, pc = await opened(env)

        async def late():
            await asyncio.sleep(1.5)
        pc.on["window"] = late  # later than CHECK_CALL_S, within CHECK_CALL_S + ms
        data = data_of(await steps(env, sid, [{**wait_(4000), "window": "Report"}]))
        assert data["ok"] is True and data["steps"][0]["result"] == "done", data
        del pc.on["window"]
        pc.window = SILENT
        start = time.monotonic()
        data = data_of(await steps(env, sid, [{**wait_(1000), "window": "Report"}]))
        assert time.monotonic() - start >= 1.5
        last = failed_at(data, 1, "window_unknown")
        assert "(the PC did not finish the check in time)" in last["message"], last
        await d.close()
    run(go())


def test_a_wait_with_window_may_take_20_s(env):
    async def go():
        d, _, sid, pc = await opened(env)
        data = data_of(await steps(env, sid, [{**wait_(20000), "window": "Report"}]))
        assert data["ok"] is True, data
        assert (pc.window_requests[0]["timeout_s"], pc.window_runs[0]["wait"]) == (35, 20.0)
        await d.close()
    run(go())


BAD_WINDOW_STEPS = {
    "wait_over_20_s": ([GOOD, {**wait_(20001), "window": "Report"}], None),
    "wait_over_5_s_without_window": ([GOOD, wait_(5001)], "bad_step: step 2: ms must be within 1..5000"),
    "waits_over_20_s_together": ([GOOD, {**wait_(20000), "window": "Report"}, wait_(1)], "bad_step: step 3: "),
    "window_on_type": ([GOOD, type_("a", check=False, window="Report")], "bad_step: step 2: "),
    "window_on_keys": ([GOOD, {**GOOD, "window": "Report"}], "bad_step: step 2: "),
    "empty_window_on_click": ([GOOD, click_(window="&")], None),
    "blank_window_on_wait": ([GOOD, {**wait_(10), "window": " "}], None),
}


@pytest.mark.parametrize("case", list(BAD_WINDOW_STEPS))
def test_a_bad_window_step_is_refused_before_anything(env, case):
    items, said = BAD_WINDOW_STEPS[case]

    async def go():
        d, _, sid, pc = await opened(env)
        r = await steps(env, sid, items)
        assert r["isError"], r["text"]
        if said:
            assert r["text"].startswith(f"Tool Access Error: {said}"), r["text"]
        if "window_on" in case:
            assert "window" in r["text"], r["text"]
        assert ai_events(env) == [] and pc.window_runs == [] and not sent(d, "input")
        await d.close()
    run(go())


@pytest.mark.parametrize("limit, items", [
    (2.0, [click_(window="Report")]),
    (4.0, [{**wait_(2000), "window": "Report"}]),
], ids=["click", "wait"])
def test_a_check_is_not_started_without_time_for_it(env, monkeypatch, limit, items):
    async def go():
        d, _, sid, pc = await opened(env)
        monkeypatch.setattr(mcp_tools, "CALL_MAX_S", limit)
        data = data_of(await steps(env, sid, items))
        failed_at(data, 1, "out_of_time")
        assert data["sent"] == 0 and pc.window_runs == [] and not sent(d, "exec") and not sent(d, "input")
        assert "AI_CLICK" not in ai_events(env)
        await d.close()
    run(go())


def test_the_texts_say_what_the_window_check_does():
    texts = {t["name"]: t["description"] for t in mcp_tools.TOOLS}
    for said in ("window_not_there", "window_unknown", "1-2 s", "quick", "can still change"):
        assert said in texts["support_click"], said
    for said in ("window_not_there", "window_unknown", "1-2 s"):
        assert said in texts["support_steps"], said
    assert len(texts["support_steps"]) < 2048  # some clients cut a longer text


# ------------------------------------------------------------------ input that Windows did not take (feature input_failed)

FAILED_FEATS = DEFAULT_FEATURES + ["input_failed"]


def reports_in_waits(env, d, monkeypatch, plan: dict[int, dict]) -> list[int]:
    """``plan``: {number of a step: a report}. When that step has run, the PC sends the report and the step ends only after the relay
    has read it, so the report's place between two steps does not depend on any speed. Returns the steps whose report went out."""
    real, here, out = mcp_tools._run_step, asyncio.get_running_loop(), []

    async def send(report) -> None:
        await d.send_input_failed(**report)
        await barrier(env, d)

    async def run_step(c, s, step, tail, until):
        got = await real(c, s, step, tail, until)
        n = int(tail.split("=")[1].split("/")[0])  # " step=2/4"
        if n in plan:  # the hook runs on the relay's loop; the fake PC belongs to the test's loop
            await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(send(plan[n]), here))
            out.append(n)
        return got
    monkeypatch.setattr(mcp_tools, "_run_step", run_step)
    return out


def input_frames_since(d, mark) -> int:
    return sum(1 for m in d.received[mark:] if m["t"] == "input")


async def all_read_by_the_pc(env, sid) -> None:
    """Frames are ordered: input sent before this command is at the PC by the time it is answered."""
    assert not (await env.tool("support_exec", {"session_id": sid, "command": "whoami"}))["isError"]


@pytest.mark.parametrize("last", [keys_("b"), type_("sample"), type_("sample", check=False), click_(100, 90), wait_(1)],
                         ids=["keys", "type", "type_unchecked", "click", "wait"])
def test_steps_stop_before_the_step_after_a_report(env, monkeypatch, last):
    async def go():
        d, _, sid = await session(env, features=FAILED_FEATS)
        plain = d.exec_result
        pc = FieldPC(d)  # answers only the runs of the field and window checks
        reports_in_waits(env, d, monkeypatch, {2: {"count": 12}})
        mark = len(d.received)
        data = data_of(await steps(env, sid, [click_(), wait_(1), last, keys_("c")]))
        failed = failed_at(data, 3, "input_failed")
        assert [x["result"] for x in data["steps"]] == ["sent", "done", "failed"] and data["sent"] == 1, data
        assert failed["message"].startswith("the PC reported that input of an agent was not entered"), failed
        assert "support_session_status input_failed" in failed["message"], failed
        assert failed.get("typed") == (False if last["do"] == "type" else None)
        events = ai_events(env)  # before the command below, which journals its own
        d.exec_result = plain
        await all_read_by_the_pc(env, sid)
        assert input_frames_since(d, mark) == 1 and pc.runs == []  # the step was not started
        assert events == ["AI_STEPS", "AI_CLICK", "AI_WAIT"]
        await d.close()
    run(go())


@pytest.mark.parametrize("report", [{"kind": "move", "count": 0}, {"kind": "button", "count": 0}], ids=["move", "release"])
def test_a_report_with_nothing_lost_stops_too(env, monkeypatch, report):
    async def go():
        d, _, sid = await session(env, features=FAILED_FEATS)
        reports_in_waits(env, d, monkeypatch, {2: report})
        data = data_of(await steps(env, sid, [keys_("a"), wait_(1), keys_("b")]))
        failed_at(data, 3, "input_failed")
        await all_read_by_the_pc(env, sid)
        assert presses(d, "KeyB") == 0
        await d.close()
    run(go())


@pytest.mark.parametrize("features, report", [
    (FAILED_FEATS, {"by": "viewer"}),
    (FAILED_FEATS, {"kind": "click"}),
    (FAILED_FEATS, {"session_id": "s_unknown"}),
    (DEFAULT_FEATURES, {}),
], ids=["viewer", "bad", "other_session", "old_pc"])
def test_a_report_that_does_not_stop_the_steps(env, monkeypatch, features, report):
    async def go():
        d, _, sid = await session(env, features=features)
        sent_at = reports_in_waits(env, d, monkeypatch, {2: report})
        data = data_of(await steps(env, sid, [keys_("a"), wait_(1), keys_("b")]))
        assert sent_at == [2] and data["ok"] is True and data["sent"] == 2, data
        await all_read_by_the_pc(env, sid)
        assert presses(d, "KeyB") == 1
        await d.close()
    run(go())


def test_a_report_before_the_first_input_of_a_call_is_of_an_earlier_one(env, monkeypatch):
    async def go():
        d, _, sid = await session(env, features=FAILED_FEATS)
        s = env.relay.sessions.get(sid)
        await d.send_input_failed()  # before the call
        await barrier(env, d)
        sent_at = reports_in_waits(env, d, monkeypatch, {1: {}})  # during the call, before its first input
        data = data_of(await steps(env, sid, [wait_(1), keys_("a"), keys_("b")]))
        assert sent_at == [1] and data["ok"] is True and data["sent"] == 2, data
        assert (await status(env, s))["input_failed"][0]["count"] == 2  # both were taken
        await d.close()
    run(go())


def test_a_report_after_the_last_step_leaves_the_answer_and_the_next_call(env, monkeypatch):
    async def go():
        d, _, sid = await session(env, features=FAILED_FEATS)
        sent_at = reports_in_waits(env, d, monkeypatch, {2: {}})
        data = data_of(await steps(env, sid, [keys_("a"), wait_(1)]))
        assert sent_at == [2] and data["ok"] is True, data
        data = data_of(await steps(env, sid, [keys_("b"), keys_("c")]))  # an old report does not stop a new call
        assert data["ok"] is True and data["sent"] == 2, data
        await d.close()
    run(go())
