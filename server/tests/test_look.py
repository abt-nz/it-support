# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""`look` of support_click, support_type, support_keys, support_scroll and support_ui_act: the effect in the same answer. Its
arguments are checked before the action and are in the action's one journal line; once the input is sent, a failure of the look
is a field of the answer and never an error of the action."""
from __future__ import annotations

import asyncio
import json
import re
import threading
import time

import pytest

pytest.importorskip("PIL")

from conftest import OP_BOB, run  # noqa: E402
from fake_daemon import png_head  # noqa: E402
from it_support import app as srv  # noqa: E402
from it_support import findtext, mcp_tools, ops, shots, uia  # noqa: E402
from it_support.journal import JournalError  # noqa: E402
from it_support.sessions import SessionError  # noqa: E402
from it_support.tunnel import TunnelClosed  # noqa: E402
from screen_helpers import (SECRET, BlockedOcr, HeldShot, free_slots, give_slots, payload, picture_of, raw,  # noqa: E402
                            revoke_access, rows_tsv, sent, take_slots, tmp_files, wait_free)
from test_gateway_pools import USER1, g, gok, gpost, pools_env  # noqa: E402
from test_journal_format import details  # noqa: E402
from test_jobs import until  # noqa: E402
from test_pools_admin import aadm, pool_daemon  # noqa: E402
from test_tools import UIA_EL, _mock_ocr, _tsv, _uia_out, _w, session  # noqa: E402

# name -> tool, its arguments, the journal event, the frame that carries the action, the fields of its answer
ACTIONS = {
    "click": ("support_click", {"x": 1, "y": 1}, "AI_CLICK", "input", {"ok": True, "x": 1, "y": 1}),
    "type": ("support_type", {"text": "hello"}, "AI_TYPE", "input", {"ok": True, "length": 5}),
    "keys": ("support_keys", {"keys": "enter"}, "AI_KEYS", "input", {"ok": True, "events": 2}),
    "scroll": ("support_scroll", {"x": 5, "y": 6, "dy": -3}, "AI_SCROLL", "input", {"ok": True}),
    "ui_act": ("support_ui_act", {"window": "Setup", "name": "Install", "action": "invoke"}, "AI_UI", "exec", None),
}
ALL = pytest.mark.parametrize("name", list(ACTIONS))
ACT_OK = {"ok": True, "done": True, "action": "invoke", "element": UIA_EL}
ACT_KEYS = ["done", "action", "window", "element", "coords"]
LOOK_TOOLS = [a[0] for a in ACTIONS.values()] + ["support_steps"]  # its answer has another shape: test_steps.py
TEXT = {"mode": "text", "delay_ms": 0}
IMAGE = {"mode": "image", "delay_ms": 0}
FAILED_KEYS = ["ok", "mode", "monitor", "error", "message", "note"]
TEXT_KEYS = ["ok", "mode", "monitor", "origin", "size", "lines", "rows", "texts", "truncated"]
TWO_MONITORS = [{"i": 0, "x": 0, "y": 0, "w": 640, "h": 360, "primary": True}, {"i": 1, "x": 640, "y": 0, "w": 800, "h": 600, "primary": False}]


async def opened(env, **dkw):
    d, pc_id, sid = await session(env, **dkw)
    d.exec_result = _uia_out(ACT_OK)
    return d, pc_id, sid


async def act(env, sid, name, look, **more) -> dict:
    """The whole MCP result of one action with this look."""
    tool, args, *_ = ACTIONS[name]
    return await raw(env, tool, {"session_id": sid, **args, **more, "look": look})


def check_sent_and_failed(res: dict, name: str, code: str) -> dict:
    """The action succeeded, its look did not: no error of the call, no picture."""
    assert res["isError"] is False, res["content"][0]["text"]
    assert len(res["content"]) == 1
    data = payload(res)
    if name == "ui_act":
        assert data["done"] is True and "sent" not in data
    else:
        assert data["ok"] is True and data["sent"] is True
    look = data["look"]
    assert list(look) == FAILED_KEYS and look["ok"] is False and look["error"] == code, look
    assert look["note"] == (mcp_tools.LOOK_LATER if code in ("timeout", "ocr_timeout") else mcp_tools.LOOK_SENT)
    return look


def reached(d, name):
    """The predicate: the action reached the PC."""
    return lambda: bool(d.inputs if ACTIONS[name][3] == "input" else sent(d, "exec"))


# ------------------------------------------------------------------ the schema and the texts

def test_the_look_argument_is_the_same_object_in_every_tool_that_has_it():
    with_look = {t["name"]: t["inputSchema"]["properties"]["look"] for t in mcp_tools.TOOLS if "look" in t["inputSchema"]["properties"]}
    assert sorted(with_look) == sorted(LOOK_TOOLS)
    look = with_look["support_click"]
    assert all(other == look for other in with_look.values())
    assert look["type"] == "object" and look["additionalProperties"] is False and look["required"] == ["mode"]
    assert set(look["properties"]) == {"mode", "delay_ms", "monitor", "region"}
    assert look["properties"]["mode"]["enum"] == ["text", "image"]
    assert (look["properties"]["delay_ms"]["minimum"], look["properties"]["delay_ms"]["maximum"]) == (0, 5000)
    assert look["properties"]["region"]["required"] == ["x", "y", "w", "h"]
    for t in mcp_tools.TOOLS:
        if t["name"] in LOOK_TOOLS:
            assert "look" not in t["inputSchema"]["required"]
            assert "look.ok=false" in t["description"] and "do not repeat it" in t["description"], t["name"]


def test_the_limits_and_the_notes():
    assert (mcp_tools.CALL_MAX_S, mcp_tools.LOOK_TOTAL_S, mcp_tools.LOOK_MIN_S) == (50.0, 20.0, 2.0)
    assert (mcp_tools.LOOK_DELAY_MS, mcp_tools.LOOK_DELAY_MAX_MS) == (500, 5000)
    assert mcp_tools.LOOK_SENT == "The action was sent; do not repeat it to get a look."
    assert mcp_tools.LOOK_LATER == "The action was sent; do not repeat it. Call support_read_text to see the screen."


# ------------------------------------------------------------------ without and with a look

@ALL
def test_without_look_the_answer_is_as_before(env, name):
    tool, args, _event, _frame, fields = ACTIONS[name]

    async def go():
        d, _, sid = await opened(env)
        for more in ({}, {"look": None}):
            res = await raw(env, tool, {"session_id": sid, **args, **more})
            data = payload(res)
            assert len(res["content"]) == 1 and "look" not in data and "sent" not in data
            if fields is None:
                assert list(data) == ACT_KEYS
            else:
                assert data == fields and res["content"][0] == srv._mcp_text(fields)["content"][0]  # byte for byte
        assert not sent(d, "screenshot")
        await d.close()
    run(go())


@ALL
def test_a_text_look_shows_the_screen_after_the_action(env, monkeypatch, name):
    tool, args, _event, frame, fields = ACTIONS[name]
    calls = _mock_ocr(monkeypatch, rows_tsv("Save"))

    async def go():
        d, _, sid = await opened(env)
        res = await act(env, sid, name, TEXT)
        data = payload(res)
        assert len(res["content"]) == 1
        if fields is None:
            assert list(data) == [*ACT_KEYS, "look"]
        else:
            assert list(data) == [*fields, "sent", "look"] and data["sent"] is True
            assert {k: data[k] for k in fields} == fields
        look = data["look"]
        assert list(look) == TEXT_KEYS and look["ok"] is True and look["mode"] == "text" and look["monitor"] == 0
        assert look["rows"] == [{"n": 1, "x": 120, "y": 60, "box": [100, 50, 40, 20]}] and look["lines"] == 1
        assert re.fullmatch(r'<untrusted:support id="(\w+)">\n1: Save\n</untrusted:support id="\1">', look["texts"])
        kinds = [m["t"] for m in d.received]
        assert kinds.index(frame) < kinds.index("screenshot") and kinds.count("screenshot") == 1
        assert len(calls) == 1  # the normal picture only, it had text
        assert 0 < calls[0][0][3] <= mcp_tools.LOOK_TOTAL_S - mcp_tools.READ_MARGIN_S
        await d.close()
    run(go())


@pytest.mark.parametrize("nothing", [_tsv(), _tsv(_w("noise", 0, 0, conf=20))], ids=["no-words", "noise"])
def test_a_text_look_reads_the_inverted_picture_only_when_nothing_was_read(env, monkeypatch, nothing):
    calls = _mock_ocr(monkeypatch, nothing, rows_tsv("Dark"))

    async def go():
        d, _, sid = await opened(env)
        look = payload(await act(env, sid, "click", TEXT))["look"]
        assert look["ok"] is True and look["lines"] == 1 and "1: Dark" in look["texts"] and len(calls) == 2
        await d.close()
    run(go())


@ALL
def test_an_image_look_is_a_picture_without_file_grid_or_journal_line_of_its_own(env, name):
    async def go():
        d, _, sid = await opened(env)
        assert not (await env.tool("support_screenshot", {"session_id": sid, "region": {"x": 100, "y": 50, "w": 240, "h": 120}}))["isError"]
        s = env.relay.sessions.get(sid)
        grids, files = json.dumps(s.grids, sort_keys=True), tmp_files(env)
        res = await act(env, sid, name, {**IMAGE, "region": {"x": 10, "y": 20, "w": 300, "h": 200}})
        data = payload(res)
        look = data["look"]
        assert list(look) == ["ok", "mode", "monitor", "image"] and look["ok"] is True and look["mode"] == "image"
        assert look["image"] == {"width": 300, "height": 200, "scale": 1.0, "origin": {"x": 10, "y": 20}, "mime": "image/png",
                                 "note": mcp_tools.PICTURE_NOTE}
        assert [c["type"] for c in res["content"]] == ["text", "image"]
        img = picture_of(res["content"][1])
        assert img.size == (300, 200) and img.convert("RGB").getcolors() == [(300 * 200, (30, 90, 160))]  # no grid on it
        assert json.dumps(s.grids, sort_keys=True) == grids and tmp_files(env) == files
        assert len(details(env, "SCREENSHOT")) == 1 and details(env, "READ_TEXT") == []
        await d.close()
    run(go())


def test_an_image_look_at_a_4k_screen_is_scaled(env):
    async def go():
        d, _, sid = await opened(env, monitors=[{"i": 0, "x": 0, "y": 0, "w": 3840, "h": 2160, "primary": True}])
        d.SCREEN = (3840, 2160)
        res = await act(env, sid, "keys", IMAGE)
        image = payload(res)["look"]["image"]
        assert (image["width"], image["height"], image["scale"]) == (1920, 1080, 0.5)
        assert picture_of(res["content"][1]).size == (1920, 1080)
        await d.close()
    run(go())


# ------------------------------------------------------------------ arguments: refused before anything

BAD_LOOKS = [
    ({}, "look.mode"), ({"mode": "video"}, "look.mode"), ({"mode": "text", "delay_ms": -1}, "look.delay_ms"),
    ({"mode": "text", "delay_ms": 5001}, "look.delay_ms"), ({"mode": "text", "delay_ms": "5"}, "look.delay_ms"),
    ({"mode": "text", "bogus": 1}, "look.bogus"), ("text", "look"), ({"mode": "text", "monitor": 7}, "unknown monitor 7"),
    ({"mode": "text", "region": {"x": 600, "y": 0, "w": 100, "h": 10}}, "look.region must lie inside monitor 0 (640x360)"),
    ({"mode": "image", "region": {"x": 0, "y": 0, "w": 0, "h": 10}}, "look.region"),
    ({"mode": "image", "region": {"x": 0, "y": -1, "w": 5, "h": 5}}, "look.region"),
    ({"mode": "text", "region": {"x": 0, "y": 0, "h": 10}}, "look.region.w"),
]


@ALL
def test_a_bad_look_is_refused_before_the_journal_and_the_action(env, monkeypatch, name):
    tool, args, event, frame, _fields = ACTIONS[name]
    calls = _mock_ocr(monkeypatch, _tsv())

    async def go():
        d, _, sid = await opened(env)
        for look, words in BAD_LOOKS:
            res = await act(env, sid, name, look)
            assert res["isError"] and words in res["content"][0]["text"], (look, res["content"][0]["text"])
        assert details(env, event) == [] and calls == [] and not sent(d, "screenshot")
        # the tunnel is ordered: a frame of a refused call would be here before the one of this call
        assert not (await env.tool(tool, {"session_id": sid, **args}))["isError"]
        await d.wait_for(reached(d, name))
        assert len(sent(d, frame)) == 1
        await d.close()
    run(go())


# ------------------------------------------------------------------ the journal

NOTE = "look=text look_monitor=0 look_region=1,2,30,40 look_delay_ms=0"
DETAIL = {"click": "monitor=0 x=1 y=1 cell=None button=left double=False", "type": "length=5", "keys": "keys=enter",
          "scroll": "x=5 y=6 dy=-3"}


@ALL
def test_one_journal_line_written_before_the_action_names_the_look(env, monkeypatch, name):
    _tool, _args, event, _frame, _fields = ACTIONS[name]
    _mock_ocr(monkeypatch, rows_tsv(SECRET))
    at_action = []
    real_input, real_exec = ops.send_input, ops.run_exec

    async def send_input(s, events):
        at_action.append(details(env, event))
        return await real_input(s, events)

    async def run_exec(*a, **k):
        at_action.append(details(env, event))
        return await real_exec(*a, **k)
    monkeypatch.setattr(ops, "send_input", send_input)
    monkeypatch.setattr(ops, "run_exec", run_exec)

    async def go():
        d, _, sid = await opened(env)
        data = payload(await act(env, sid, name, {**TEXT, "region": {"x": 1, "y": 2, "w": 30, "h": 40}}))
        assert data["look"]["ok"] is True and SECRET in data["look"]["texts"]
        lines = details(env, event)
        if name == "ui_act":
            assert len(lines) == 2 and lines[0].startswith("phase=start ") and lines[1].startswith("phase=end ")
            assert lines[0].endswith(f"script_sha256={uia.script_sha256("act", "invoke")} {NOTE}") and "look" not in lines[1]
            assert at_action == [lines[:1]]
        else:
            assert lines == [f"{DETAIL[name]} {NOTE}"] and at_action == [lines]
        journal = env.journal()
        assert SECRET not in journal and " | SCREENSHOT | " not in journal and " | READ_TEXT | " not in journal
        await d.close()
    run(go())


def test_the_default_delay_is_half_a_second_and_is_journaled(env, monkeypatch):
    _mock_ocr(monkeypatch, rows_tsv("Save"))
    times = []
    real_input, real_shot = ops.send_input, ops.screenshot

    async def send_input(s, events):
        await real_input(s, events)
        times.append(time.monotonic())

    async def screenshot(s, monitor):
        times.append(time.monotonic())
        return await real_shot(s, monitor)
    monkeypatch.setattr(ops, "send_input", send_input)
    monkeypatch.setattr(ops, "screenshot", screenshot)

    async def go():
        d, _, sid = await opened(env)
        assert payload(await act(env, sid, "keys", {"mode": "text"}))["look"]["ok"] is True
        assert times[1] - times[0] >= 0.45
        assert details(env, "AI_KEYS") == ["keys=enter look=text look_monitor=0 look_region=None look_delay_ms=500"]
        assert payload(await act(env, sid, "keys", {"mode": "image", "delay_ms": 0.0}, keys="ctrl+="))["look"]["ok"] is True
        assert details(env, "AI_KEYS")[1] == 'keys="ctrl+=" look=image look_monitor=0 look_region=None look_delay_ms=0'
        await d.close()
    run(go())


@ALL
def test_nothing_is_sent_when_the_journal_cannot_be_written(env, monkeypatch, name):
    frame = ACTIONS[name][3]

    async def go():
        d, _, sid = await opened(env)

        def full(*_a, **_k):
            raise JournalError("disk full")
        monkeypatch.setattr(env.relay.journal, "append", full)
        res = await act(env, sid, name, TEXT)
        assert res["isError"] and "journal_failed" in res["content"][0]["text"], res["content"][0]["text"]
        await d.wait_for(lambda: env.relay.sessions.get(sid).state == "ended")  # fail closed
        assert not sent(d, frame) and not d.inputs and not sent(d, "screenshot")
        await d.close()
    run(go())


# ------------------------------------------------------------------ the monitor of a look

def test_the_look_is_at_the_clicked_monitor_else_the_streamed_one(env):
    async def go():
        d, _, sid = await opened(env, monitors=TWO_MONITORS)
        s = env.relay.sessions.get(sid)
        data = payload(await act(env, sid, "click", IMAGE, monitor=1))
        assert data["look"]["monitor"] == 1 and sent(d, "screenshot")[-1]["monitor"] == 1
        assert payload(await act(env, sid, "keys", IMAGE))["look"]["monitor"] == 1  # the click switched the stream
        data = payload(await act(env, sid, "keys", {**IMAGE, "monitor": 0}))
        assert data["look"]["monitor"] == 0 and sent(d, "screenshot")[-1]["monitor"] == 0
        assert s.monitor == 1  # a look does not switch
        await d.close()
    run(go())


# ------------------------------------------------------------------ an action that fails has no look

def test_an_act_that_fails_stays_an_error_and_takes_no_screenshot(env):
    async def go():
        d, _, sid = await opened(env)
        d.exec_result = _uia_out({"ok": False, "error": "no_pattern", "element": dict(UIA_EL, patterns=[]), "click": {"x": 140, "y": 212}})
        res = await act(env, sid, "ui_act", TEXT)
        assert res["isError"] and "no_pattern" in res["content"][0]["text"], res["content"][0]["text"]
        assert not sent(d, "screenshot")
        await d.close()
    run(go())


# ------------------------------------------------------------------ after the delay: session, place and access again

async def during_delay(env, d, sid, name, mode, end) -> dict:
    """An action with a look; ``end()`` runs after the action reached the PC and before the delay is over."""
    task = asyncio.create_task(act(env, sid, name, {"mode": mode, "delay_ms": 1500}))
    await d.wait_for(reached(d, name), 10)
    await end()
    return await task


@pytest.mark.parametrize("mode", ["text", "image"])
@pytest.mark.parametrize("name", ["click", "ui_act"])
def test_a_session_closed_during_the_delay_gets_no_screen(env, monkeypatch, name, mode):
    calls = _mock_ocr(monkeypatch, rows_tsv(SECRET))

    async def go():
        d, _, sid = await opened(env)

        async def close():
            assert not (await env.tool("support_session_close", {"session_id": sid}))["isError"]
        res = await during_delay(env, d, sid, name, mode, close)
        check_sent_and_failed(res, name, "session_ended")
        assert not sent(d, "screenshot") and calls == []
        await d.close()
    run(go())


def test_a_place_left_during_the_delay_gets_no_screen(env, monkeypatch):
    calls = _mock_ocr(monkeypatch, rows_tsv(SECRET))

    async def go():
        d, pc_id, sid = await opened(env)
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "tool tests", "kind": "ai"}, user=OP_BOB)
        assert not r["isError"] and r["data"]["session_id"] == sid, r["text"]

        async def leave():
            r = await env.tool("support_session_close", {"session_id": sid})
            assert not r["isError"] and r["data"]["ended"] is False, r["text"]
        res = await during_delay(env, d, sid, "click", "text", leave)
        check_sent_and_failed(res, "click", "not_a_participant")
        assert not sent(d, "screenshot") and calls == [] and env.relay.sessions.get(sid).state == "active"
        await d.close()
    run(go())


@pytest.mark.parametrize("broken", [False, True], ids=["revoked", "store-error"])
def test_access_revoked_during_the_delay_gets_no_screen(env, monkeypatch, broken):
    calls = _mock_ocr(monkeypatch, rows_tsv(SECRET))

    async def go():
        d, _, sid = await opened(env)

        async def revoke():
            revoke_access(env, monkeypatch, broken=broken)
        res = await during_delay(env, d, sid, "click", "text", revoke)
        check_sent_and_failed(res, "click", "access_ended")
        assert not sent(d, "screenshot") and calls == []
        await d.close()
    run(go())


def test_a_pc_that_went_offline_during_the_delay_is_a_field(env, monkeypatch):
    _mock_ocr(monkeypatch, rows_tsv(SECRET))

    async def go():
        d, _, sid = await opened(env)
        task = asyncio.create_task(act(env, sid, "click", {"mode": "text", "delay_ms": 1500}))
        await d.wait_for(reached(d, "click"), 10)
        await d.close()
        res = await task
        assert res["isError"] is False and len(res["content"]) == 1, res["content"][0]["text"]
        data = payload(res)
        assert data["sent"] is True and data["look"]["ok"] is False
        assert data["look"]["error"] in ("pc_offline", "session_ended", "not_active"), data["look"]
        assert data["look"]["note"] == mcp_tools.LOOK_SENT
    run(go())


def test_principals_end_during_the_delay_gets_no_screen(env_factory, monkeypatch):
    env = pools_env(env_factory)
    calls = _mock_ocr(monkeypatch, rows_tsv(SECRET))

    async def go():
        da, pa = await pool_daemon(env, "a")
        s = await gok(env, "a", "support_session_open", {"pc": pa, "purpose": "look at it", "kind": "ai", "mode": "no_prompt"})
        task = asyncio.create_task(g(env, "a", "support_click", {"session_id": s["session_id"], "x": 1, "y": 1,
                                                                   "look": {"mode": "text", "delay_ms": 2500}}))
        await until(lambda: bool(da.inputs))
        r = await aadm(env, "POST", "/admin/principals/end", {"user_id": USER1, "agent_id": "a"})
        assert r.status_code == 200, r.text
        res = await task
        assert res["isError"] is False, res["text"]
        look = res["data"]["look"]
        assert res["data"]["sent"] is True and look["ok"] is False and look["error"] == "principal_ended", look
        assert not sent(da, "screenshot") and calls == [] and SECRET not in res["text"]
        await da.close()
    run(go())


@pytest.mark.parametrize("how, code", [("closed", "session_ended"), ("revoked", "access_ended")])
@pytest.mark.parametrize("mode", ["text", "image"])
def test_nothing_of_the_screen_when_access_ends_while_the_look_waits(env, monkeypatch, mode, how, code):
    """The look is past its first check: it waits for Tesseract (text) or for the PC's picture (image)."""
    if mode == "text":
        held = BlockedOcr(monkeypatch, rows_tsv(SECRET))
        waiting = held.started.is_set
    else:
        held = HeldShot(monkeypatch)
        waiting = held.taken.is_set

    async def go():
        d, _, sid = await opened(env)
        task = asyncio.create_task(act(env, sid, "click", {"mode": mode, "delay_ms": 0}))
        try:
            await d.wait_for(waiting, 10)
            if how == "closed":
                assert not (await env.tool("support_session_close", {"session_id": sid}))["isError"]
            else:
                revoke_access(env, monkeypatch)
        finally:
            held.release.set()
        res = await task
        check_sent_and_failed(res, "click", code)
        assert SECRET not in json.dumps(res)
        await d.close()
    run(go())


# ------------------------------------------------------------------ every failure of the look is a field

def _raising(exc):
    async def screenshot(_s, _monitor):
        raise exc
    return screenshot


FAILURES = {
    "pc-timeout": (lambda: ops.OpError("timeout: the screenshot did not arrive"), "timeout", "the screenshot did not arrive"),
    "offline": (lambda: ops.OpError("PC went offline"), "pc_offline", "the PC went offline"),
    "tunnel": (lambda: TunnelClosed("gone"), "pc_offline", "the PC went offline"),
    "pc-error": (lambda: ops.OpError(f"no helper {SECRET}", "no helper (marked)"), "pc_error", "no helper (marked)"),
    "pc-timeout-bare": (lambda: ops.OpError("timeout", "timeout"), "timeout", "timeout"),
    "pc-unknown-code": (lambda: ops.OpError(f"odd {SECRET}", "pc_error: odd (marked)"), "pc_error", "odd (marked)"),
    "session": (lambda: SessionError("pc_offline", "PC WIN-TEST is offline"), "pc_offline", "PC WIN-TEST is offline"),
    "journal": (lambda: JournalError("disk full"), "journal_failed", "disk full"),
    "timeout": (lambda: TimeoutError(), "timeout", "the look did not finish in time"),
    "bug": (lambda: RuntimeError(f"boom {SECRET}"), "internal_error", "the relay failed"),
}


@pytest.mark.parametrize("failure", list(FAILURES))
@ALL
def test_a_failed_screenshot_of_the_look_is_a_field(env, monkeypatch, name, failure):
    make, code, message = FAILURES[failure]

    async def go():
        d, _, sid = await opened(env)
        monkeypatch.setattr(ops, "screenshot", _raising(make()))
        res = await act(env, sid, name, TEXT)
        look = check_sent_and_failed(res, name, code)
        assert look["message"] == message and look["mode"] == "text" and look["monitor"] == 0
        assert SECRET not in json.dumps(res)
        await d.wait_for(reached(d, name))
        await d.close()
    run(go())


@pytest.mark.parametrize("mode", ["text", "image"])
def test_an_unreadable_screenshot_of_the_look_is_a_field(env, monkeypatch, mode):
    import fake_daemon

    _mock_ocr(monkeypatch, _tsv())
    monkeypatch.setattr(fake_daemon, "png", lambda w, h: png_head(640, 360))

    async def go():
        d, _, sid = await opened(env)
        check_sent_and_failed(await act(env, sid, "click", {"mode": mode, "delay_ms": 0}), "click", "bad_picture")
        await d.close()
    run(go())


@pytest.mark.parametrize("exc", [ValueError("the picture is too large to return: narrow the region"), RuntimeError(f"boom {SECRET}")],
                         ids=["too-large", "pillow"])
def test_a_picture_that_cannot_be_made_is_a_field(env, monkeypatch, exc):
    def broken(_png):
        raise exc
    monkeypatch.setattr(shots, "picture", broken)

    async def go():
        d, _, sid = await opened(env)
        res = await act(env, sid, "scroll", IMAGE)
        check_sent_and_failed(res, "scroll", "bad_picture")
        assert SECRET not in json.dumps(res)
        await d.close()
    run(go())


@pytest.mark.parametrize("code, message", [
    ("ocr_unavailable", "tesseract is not installed on the relay"), ("ocr_timeout", "text recognition did not finish within 19 s"),
    ("ocr_failed", "tesseract exited with 1: x"),
])
def test_an_ocr_failure_of_the_look_is_a_field(env, monkeypatch, code, message):
    def fail(*_a, **_k):
        raise findtext.FindTextError(f"{code}: {message}")
    monkeypatch.setattr(findtext, "run_tesseract", fail)

    async def go():
        d, _, sid = await opened(env)
        look = check_sent_and_failed(await act(env, sid, "type", TEXT), "type", code)
        assert look["message"] == message
        assert await free_slots(env) == 2
        await d.close()
    run(go())


# ------------------------------------------------------------------ the 20 s of a look and the 50 s of the call

def test_a_look_has_one_deadline(env, monkeypatch):
    async def hang(_s, _monitor):
        await asyncio.sleep(30)
    monkeypatch.setattr(ops, "screenshot", hang)
    monkeypatch.setattr(mcp_tools, "LOOK_TOTAL_S", 1.0)
    monkeypatch.setattr(mcp_tools, "LOOK_MIN_S", 0.2)

    async def go():
        d, _, sid = await opened(env)
        started = time.monotonic()
        look = check_sent_and_failed(await act(env, sid, "click", TEXT), "click", "timeout")
        assert look["message"] == "the look did not finish in time" and 0.9 <= time.monotonic() - started < 10
        await d.close()
    run(go())


def test_a_look_that_waits_for_a_slot_times_out_and_takes_none(env, monkeypatch):
    calls = _mock_ocr(monkeypatch, rows_tsv("Save"))
    monkeypatch.setattr(mcp_tools, "LOOK_TOTAL_S", 1.0)
    monkeypatch.setattr(mcp_tools, "LOOK_MIN_S", 0.2)

    async def go():
        d, _, sid = await opened(env)
        taken = await take_slots(env)
        assert taken == 2
        try:
            check_sent_and_failed(await act(env, sid, "click", TEXT), "click", "timeout")
            assert calls == []
        finally:
            await give_slots(env, taken)
        assert await free_slots(env) == 2
        monkeypatch.setattr(mcp_tools, "LOOK_TOTAL_S", 20.0)
        assert payload(await act(env, sid, "click", TEXT))["look"]["ok"] is True
        assert await free_slots(env) == 2
        await d.close()
    run(go())


def test_a_timed_out_look_gives_its_ocr_slot_back_when_the_worker_ends(env, monkeypatch):
    ocr = BlockedOcr(monkeypatch, rows_tsv(SECRET))
    monkeypatch.setattr(mcp_tools, "LOOK_TOTAL_S", 2.5)
    monkeypatch.setattr(mcp_tools, "LOOK_MIN_S", 0.2)
    monkeypatch.setattr(mcp_tools, "READ_MARGIN_S", 0.0)

    async def go():
        d, _, sid = await opened(env)
        try:
            res = await act(env, sid, "click", TEXT)
            check_sent_and_failed(res, "click", "timeout")
            assert ocr.started.is_set() and SECRET not in json.dumps(res)
            assert await free_slots(env) == 1
        finally:
            ocr.release.set()
        await wait_free(env, 2)
        await d.close()
    run(go())


def test_no_look_is_started_when_the_call_has_too_little_time_left(env, monkeypatch):
    monkeypatch.setattr(mcp_tools, "CALL_MAX_S", 1.0)  # less than the delay and LOOK_MIN_S

    async def go():
        d, _, sid = await opened(env)
        for name in ("ui_act", "click"):
            check_sent_and_failed(await act(env, sid, name, {"mode": "text"}), name, "timeout")
        assert not sent(d, "screenshot")
        await d.close()
    run(go())


def test_the_time_of_the_action_counts_for_the_50_seconds(env, monkeypatch):
    _mock_ocr(monkeypatch, rows_tsv("Save"))
    real = ops.run_exec

    async def slow(*a, **k):
        await asyncio.sleep(1.5)
        return await real(*a, **k)
    monkeypatch.setattr(ops, "run_exec", slow)
    monkeypatch.setattr(mcp_tools, "CALL_MAX_S", 3.0)  # 3.0 - 1.5 < LOOK_MIN_S; a look of its own 20 s would still run

    async def go():
        d, _, sid = await opened(env)
        check_sent_and_failed(await act(env, sid, "ui_act", TEXT), "ui_act", "timeout")
        assert not sent(d, "screenshot")
        await d.close()
    run(go())


def test_tesseract_and_pillow_of_a_look_run_off_the_event_loop(env, monkeypatch):
    seen = []
    real = shots.picture

    def picture(*a, **k):
        seen.append(threading.get_ident())
        return real(*a, **k)

    def tesseract(*_a, **_k):
        seen.append(threading.get_ident())
        return rows_tsv("Save")
    monkeypatch.setattr(shots, "picture", picture)
    monkeypatch.setattr(findtext, "run_tesseract", tesseract)

    async def go():
        d, _, sid = await opened(env)
        for look in (TEXT, IMAGE):
            assert payload(await act(env, sid, "click", look))["look"]["ok"] is True
        assert len(seen) == 2 and env.thread.ident not in seen
        await d.close()
    run(go())


# ------------------------------------------------------------------ the signed gateway path

def test_the_signed_gateway_path_delivers_the_picture_of_a_look(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa = await pool_daemon(env, "a")
        s = await gok(env, "a", "support_session_open", {"pc": pa, "purpose": "look at it", "kind": "ai", "mode": "no_prompt"})
        call = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "support_keys", "arguments": {
            "session_id": s["session_id"], "keys": "enter", "look": IMAGE}}}
        r = await asyncio.to_thread(gpost, env, call, agent="a")
        assert r.status_code == 200, r.text
        res = r.json()["result"]
        assert payload(res)["look"]["ok"] is True
        assert [c["type"] for c in res["content"]] == ["text", "image"] and picture_of(res["content"][1]).size == (640, 360)
        await da.close()
    run(go())
