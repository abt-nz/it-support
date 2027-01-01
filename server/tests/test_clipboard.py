# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The answer of the clipboard (PROTOCOL.md §A, §D, §H): ok means Windows took the text, a refusal is an error; an older program on
the PC does not confirm; on the operator page the clipboard actions run beside the reader."""
from __future__ import annotations

import asyncio
import logging

import pytest

from conftest import run
from it_support import mcp_tools, ops
from it_support.tunnel import TunnelClosed
from test_journal_format import details
from test_pc_result_fields import ERR, body_of
from test_prelogin_raw import until
from test_prelogin_relay import server_log  # noqa: F401  (fixture)
from test_tools import session
from test_viewer import open_quiet, ticket_of
from test_viewer_files import errors, resumed, round_trip, watching
from test_viewer_sender import closed_with, log_lines, session_of, watch

TEXT = "new-clipboard-7731"
OLD = "old-clipboard-5512"
NOT_OPEN = "the PC's clipboard could not be opened: the screen is locked or another program holds it. "
SET_WHY = {
    "clipboard_busy": NOT_OPEN + "Nothing was changed, the old content is still there",
    "clipboard_failed": "Windows refused the new text. It is not on the PC's clipboard, and the old text may be gone",
}
GET_WHY = {
    "clipboard_busy": NOT_OPEN + "This does not say that it is empty",
    "clipboard_failed": "Windows refused to give the text of the PC's clipboard. This does not say that it is empty",
}
UNCONFIRMED = ("the program on this PC is an older one and does not confirm that the text was replaced: the old text may still be on "
               "the clipboard. Check with support_clipboard_get: only the new text in its answer proves it")
NOT_DONE = "failed: the PC's program did not carry out the request; nothing was done"
TOOL = {"clip_set": ("support_clipboard_set", {"text": TEXT}), "clip_get": ("support_clipboard_get", {})}
# the other errors the service of the PC sends: the relay passes them on, the code plain and the rest marked
OTHER = {
    "clip_set": [NOT_DONE, "busy: another clipboard action is running on the PC; nothing was changed",
                 "timeout: the PC's program did not answer; it is not known whether the text was replaced",
                 "helper_lost: the PC's program was lost; it is not known whether the text was replaced",
                 "session_ended", "failed: some_new_word"],
    "clip_get": [NOT_DONE, "too_large: clipboard text is over the 1 MiB limit", "failed: busy",
                 "busy: another clipboard action is running on the PC", "timeout: the clipboard did not answer",
                 "helper_lost", "session_ended", "failed: some_new_word"],
}
VIEWER_MSG = {"clip_send": {"t": "clip_send", "text": TEXT}, "clip_fetch": {"t": "clip_fetch"}}
PC_KIND = {"clip_send": "clip_set", "clip_fetch": "clip_get"}
MOVE = {"t": "input", "ev": [{"k": "move", "x": 1, "y": 1}]}
ACTION_TEXT = "text-of-the-clipboard-error"


def clip_frames(d) -> list[tuple]:
    return [(m["t"], m.get("text")) for m in d.received if m["t"] in ("clip_set", "clip_get")]


def answer_with(d, kind: str, fields) -> None:
    setattr(d, "clip_set_result" if kind == "clip_set" else "clip_get_result", fields)


def held(d) -> tuple[list, asyncio.Event]:
    """The PC keeps its clipboard answers until the gate is set: (the requests it got, the gate)."""
    asked, gate = [], asyncio.Event()

    async def answer(m):
        asked.append(m)
        await gate.wait()
        return {"confirmed": True} if m["t"] == "clip_set" else {"text": d.clipboard}
    d.clip_set_result = d.clip_get_result = answer
    return asked, gate


async def call(env, sid: str, kind: str) -> dict:
    name, args = TOOL[kind]
    return await env.tool(name, {"session_id": sid, **args})


async def still_alive(env, d, sid: str) -> None:
    """The session goes on: the next set is confirmed and the next get reads it."""
    d.clip_set_result, d.clip_get_result = {"confirmed": True}, None
    r = await call(env, sid, "clip_set")
    assert not r["isError"] and r["data"]["confirmed"] is True, r["text"]
    r = await call(env, sid, "clip_get")
    assert not r["isError"] and TEXT in r["data"]["text"], r["text"]
    assert session_of(env, {"session_id": sid}).state == "active" and d.stopped_by_relay == []


# ------------------------------------------------------------------ the tools

def test_a_confirmed_set_says_so(env):
    async def go():
        d, _, sid = await session(env)
        r = await call(env, sid, "clip_set")
        assert not r["isError"] and r["data"] == {"ok": True, "length": len(TEXT), "confirmed": True}, r["text"]
        assert d.clipboard == TEXT and clip_frames(d) == [("clip_set", TEXT)]
        assert details(env, "CLIP_SET") == [f"length={len(TEXT)}"]
        await d.close()
    run(go())


@pytest.mark.parametrize("res", [{}, {"confirmed": False}, {"confirmed": None}, {"confirmed": "true"}, {"confirmed": 1}],
                         ids=["no_field", "false", "null", "a_string", "one"])
def test_an_older_pc_is_ok_with_a_note(env, res):
    async def go():
        d, _, sid = await session(env)
        d.clip_set_result = res
        r = await call(env, sid, "clip_set")
        assert not r["isError"], r["text"]
        assert r["data"] == {"ok": True, "length": len(TEXT), "confirmed": False, "note": UNCONFIRMED}
        assert ops.CLIP_UNCONFIRMED == UNCONFIRMED
        await d.close()
    run(go())


@pytest.mark.parametrize("word", list(SET_WHY))
@pytest.mark.parametrize("kind", ["clip_set", "clip_get"])
def test_a_refusal_has_the_relay_s_text(env, caplog, kind, word):
    caplog.set_level(logging.INFO)
    why = SET_WHY if kind == "clip_set" else GET_WHY

    async def go():
        d, _, sid = await session(env)
        d.clipboard = OLD
        answer_with(d, kind, {"ok": False, "error": word})
        r = await call(env, sid, kind)
        assert r["isError"] and r["text"] == f"{ERR}{word}: {why[word]}", r["text"]
        assert d.clipboard == OLD and [t for t, _ in clip_frames(d)] == [kind]  # the relay does not repeat
        for secret in (TEXT, OLD):
            assert secret not in env.journal() and secret not in caplog.text and secret not in r["text"]
        await still_alive(env, d, sid)
        await d.close()
    run(go())


@pytest.mark.parametrize("kind", ["clip_set", "clip_get"])
def test_the_other_errors_of_the_pc_reach_the_agent_and_the_session_stays(env, kind):
    async def go():
        d, _, sid = await session(env)
        for error in OTHER[kind]:
            answer_with(d, kind, {"ok": False, "error": error})
            r = await call(env, sid, kind)
            assert r["isError"] and r["text"].startswith(ERR), (error, r["text"])
            code, _, detail = error.partition(": ")
            if detail:
                assert body_of(r["text"][len(ERR):], code + ": ") == detail
            else:
                assert r["text"] == ERR + code
        # only the bare word gets the relay's own text
        for error in ("clipboard_busy: more", "not_done"):
            answer_with(d, kind, {"ok": False, "error": error})
            r = await call(env, sid, kind)
            assert r["isError"] and body_of(r["text"][len(ERR):], "pc_error: ") == error, r["text"]
        assert len(clip_frames(d)) == len(OTHER[kind]) + 2
        await still_alive(env, d, sid)
        await d.close()
    run(go())


@pytest.mark.parametrize("word", list(SET_WHY))
@pytest.mark.parametrize("kind", ["clip_set", "clip_get"])
def test_an_older_relay_gets_a_plain_error_and_the_session_stays(env, monkeypatch, kind, word):
    # a relay from before the words knows neither table: they reach it as an unknown code
    monkeypatch.setattr(ops, "CLIP_SET_WHY", {})
    monkeypatch.setattr(ops, "CLIP_GET_WHY", {})

    async def go():
        d, _, sid = await session(env)
        answer_with(d, kind, {"ok": False, "error": word})
        r = await call(env, sid, kind)
        assert r["isError"] and body_of(r["text"][len(ERR):], "pc_error: ") == word, r["text"]
        await still_alive(env, d, sid)
        await d.close()
    run(go())


def test_no_answer_to_a_set_is_an_unknown_outcome(env, monkeypatch):
    async def go():
        d, _, sid = await session(env)
        monkeypatch.setattr(ops, "OP_TIMEOUT_S", 0.3)
        d.clip_set_result = lambda m: None
        r = await call(env, sid, "clip_set")
        assert r["isError"] and r["text"] == ERR + "timeout: the PC did not answer; it is not known whether the text was replaced", r["text"]
        assert clip_frames(d) == [("clip_set", TEXT)]
        assert session_of(env, {"session_id": sid}).state == "active"
        await d.close()
    run(go())


def test_the_tool_texts_say_what_an_answer_proves():
    tools = {t["name"]: t["description"] for t in mcp_tools.TOOLS}
    said = tools["support_clipboard_set"]
    for part in ("confirmed=true", "confirmed=false", "support_clipboard_get", "clipboard_busy", "clipboard_failed",
                 "old text may be gone", "not known whether"):
        assert part in said, part
    got = tools["support_clipboard_get"]
    for part in ("failed: busy", "cannot be put back yet", "repeat later", "clipboard_busy", "clipboard_failed", "empty"):
        assert part in got, part
    assert len(said) < 2048 and len(got) < 2048


# ------------------------------------------------------------------ the operator page

@pytest.mark.parametrize("what", list(VIEWER_MSG))
def test_input_and_end_work_while_the_clipboard_is_awaited(env, what):
    async def go():
        d, data, v, _p = await watching(env)
        s = session_of(env, data)
        asked, gate = held(d)
        await v.send(VIEWER_MSG[what])
        await d.wait_for(lambda: asked)
        await v.send(MOVE)
        await d.wait_for(lambda: d.inputs)
        await v.send({"t": "end"})
        await closed_with(v, 1000)
        await d.wait_for(lambda: d.stopped_by_relay)
        await until(lambda: s.state == "ended")
        assert not gate.is_set()  # all of it before the PC answered
        gate.set()
        await d.close()
    run(go())


def test_clipboard_actions_of_a_viewer_keep_their_order(env):
    async def go():
        d, _data, v, _p = await watching(env)
        asked, gate = held(d)
        await v.send({"t": "clip_send", "text": "first"})
        await v.send({"t": "clip_send", "text": "second"})
        await v.send({"t": "clip_fetch"})
        await v.send(MOVE)  # the reader is past all three
        await d.wait_for(lambda: d.inputs and asked)
        assert clip_frames(d) == [("clip_set", "first")]  # the others wait for the PC's answer
        gate.set()
        await v.wait(lambda: v.of("clip"), 10)
        assert clip_frames(d) == [("clip_set", "first"), ("clip_set", "second"), ("clip_get", None)]
        assert v.of("clip")[0]["text"] == "second" and not v.of("error")
        await v.ws.close()
        await d.close()
    run(go())


def test_a_viewer_has_a_limit_of_waiting_clipboard_actions(env):
    async def go():
        d, _data, v, _p = await watching(env)
        asked, gate = held(d)
        for text in ("one", "two", "three"):
            await v.send({"t": "clip_send", "text": text})
        await v.send({"t": "clip_fetch"})  # the 4th
        await v.send({"t": "clip_send", "text": "five"})
        await v.wait(lambda: errors(v, "clip_send"), 10)
        assert errors(v, "clip_send") == ["too many clipboard actions at once: wait for the PC's answer"]
        gate.set()
        await v.wait(lambda: v.of("clip"), 10)
        await v.send({"t": "clip_send", "text": "six"})
        await d.wait_for(lambda: d.clipboard == "six")
        assert [text for _t, text in clip_frames(d)] == ["one", "two", "three", None, "six"]
        assert len(v.of("error")) == 1 and not v.closed.is_set()
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("what, error, reason", [
    ("clip_send", "clipboard_busy", "clipboard_busy: " + SET_WHY["clipboard_busy"]),
    ("clip_send", "clipboard_failed", "clipboard_failed: " + SET_WHY["clipboard_failed"]),
    ("clip_send", NOT_DONE, NOT_DONE),
    ("clip_fetch", "clipboard_busy", "clipboard_busy: " + GET_WHY["clipboard_busy"]),
    ("clip_fetch", "clipboard_failed", "clipboard_failed: " + GET_WHY["clipboard_failed"]),
    ("clip_fetch", "failed: busy", "failed: busy"),
], ids=["send_busy", "send_failed", "send_not_done", "fetch_busy", "fetch_failed", "fetch_paste_busy"])
def test_a_refusal_reaches_the_viewer_with_its_ref(env, what, error, reason):
    async def go():
        d, data, v, _p = await watching(env)
        answer_with(d, PC_KIND[what], {"ok": False, "error": error})
        await v.send(VIEWER_MSG[what])
        await v.send(VIEWER_MSG[what])  # an equal one is told again
        await v.wait(lambda: len(errors(v, what)) >= 2, 10)
        assert errors(v, what) == [reason, reason] and not v.of("clip")
        # the session and the viewer go on; a send that an older PC does not confirm says nothing to the page
        d.clip_set_result, d.clip_get_result = {}, None
        await v.send({"t": "clip_send", "text": "after"})
        await v.send({"t": "clip_fetch"})
        await v.wait(lambda: v.of("clip"), 10)
        assert v.of("clip")[0]["text"] == "after" and len(v.of("error")) == 2
        assert session_of(env, data).state == "active"
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["tab_closed", "session_ended"])
def test_a_waiting_action_of_a_viewer_that_left_is_not_sent(env, how):
    async def go():
        d, _pc, data = await open_quiet(env)
        v, sv = await watch(env, data, ticket_of(data))
        s = session_of(env, data)
        asked, gate = held(d)
        await v.send({"t": "clip_send", "text": "first"})
        await v.send({"t": "clip_send", "text": "second"})
        await v.send(MOVE)
        await d.wait_for(lambda: d.inputs and asked)
        if how == "tab_closed":
            await v.ws.close()
        else:
            await v.send({"t": "end"})
            await until(lambda: s.state == "ended")
        await until(lambda: sv.closed)
        gate.set()
        await until(lambda: sv.clips == 0)  # both actions are over
        assert clip_frames(d) == [("clip_set", "first")] and details(env, "CLIP_SET") == ["length=5"]
        await d.close()
    run(go())


@pytest.mark.parametrize("what, failing", [("clip_send", "CLIP_SET"), ("clip_fetch", "CLIP_GET")])
def test_a_journal_error_ends_the_session_and_nothing_is_sent(env, monkeypatch, what, failing):
    async def go():
        d, _data, v, _p = await watching(env)
        real = env.relay.journal.append

        def append(pc_name, pc_id, session_id, operator, event, detail="", **kw):
            if event == failing:
                raise mcp_tools.JournalError("disk full")
            return real(pc_name, pc_id, session_id, operator, event, detail, **kw)
        monkeypatch.setattr(env.relay.journal, "append", append)
        await v.send(VIEWER_MSG[what])
        # the end drops the viewer's queue, the error with the ref included: the final state is what the viewer gets
        await v.wait(lambda: any(m.get("state") == "ended" for m in v.of("state")), 10)
        assert [m["reason"] for m in v.of("state") if m.get("state") == "ended"] == ["journal_failed"]
        await closed_with(v, 1000)
        assert clip_frames(d) == []
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("what", list(VIEWER_MSG))
@pytest.mark.parametrize("error", [RuntimeError, KeyError, TunnelClosed])
def test_an_unexpected_error_of_a_clipboard_action(env, monkeypatch, caplog, server_log, what, error):  # noqa: F811
    real_set, real_get = ops.clip_set, ops.clip_get
    calls = []

    async def broken(s, *args, **kw):
        calls.append(1)
        raise error(ACTION_TEXT)
    monkeypatch.setattr(ops, "clip_set", broken)
    monkeypatch.setattr(ops, "clip_get", broken)
    server_log()
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        d, data, v, _p = await watching(env)
        w = await resumed(env, v)  # another connection of the same place
        await v.send(VIEWER_MSG[what])
        await until(lambda: calls)
        if error is not TunnelClosed:
            await closed_with(v, 1011)
        monkeypatch.setattr(ops, "clip_set", real_set)
        monkeypatch.setattr(ops, "clip_get", real_get)
        await round_trip(w)
        if error is TunnelClosed:  # the PC went offline: nothing to tell, the viewer is not closed for it
            await round_trip(v)
            assert not v.closed.is_set() and not v.of("error")
            await v.ws.close()
        failed = log_lines(caplog, "viewer action failed")
        assert len(failed) == (0 if error is TunnelClosed else 1) and all(error.__name__ in line for line in failed), failed
        assert ACTION_TEXT not in caplog.text and "Exception in ASGI application" not in caplog.text
        assert session_of(env, data).state == "active"
        await w.ws.close()
        await d.close()
    run(go())
