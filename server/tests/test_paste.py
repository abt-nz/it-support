# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""support_type and the type step of support_steps with method=paste (PROTOCOL.md "Entering text by paste"), the relay's part: keys
stay the default and unchanged on the wire; a paste is one `paste_text` request and no input; every answer of the PC becomes a text of
the relay's own; an older PC and a line break are refused before anything is journaled or sent; the journal has the length and the
method, never the text."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import pytest

pytest.importorskip("PIL")

from conftest import IDLE_CLOCK, OP_BOB, run  # noqa: E402
from fake_daemon import DEFAULT_FEATURES  # noqa: E402
from field_helpers import FieldPC, presses, typed, window_answer  # noqa: E402
from it_support import mcp_tools, ops, paste  # noqa: E402
from screen_helpers import revoke_access, sent  # noqa: E402
from test_ai_actions import FEATURES as ACTION_FEATURES  # noqa: E402
from test_call_hold import idle_of  # noqa: E402
from test_field_check import click  # noqa: E402
from test_input_guard import HELD, Rig, refused_for_the_prompt  # noqa: E402
from test_journal_format import details, env_lines  # noqa: E402
from test_multi_operator import more_members, open_as  # noqa: E402,F401 (more_members: an autouse fixture)
from test_quick import add_notify_route, launch, live_session, publish  # noqa: E402
from test_tools import session  # noqa: E402

FEATS = DEFAULT_FEATURES + ["paste_text"]
TEXT = "sample text one"
SECRET = "Zq7 pineapple 42"
PREFIX = "Tool Access Error: "
VECTORS = json.loads((Path(__file__).resolve().parent / "vectors" / "paste_text_v1.json").read_text(encoding="utf-8"))
REFUSED = [n for lo, hi in VECTORS["refused"] for n in range(lo, hi + 1)]
# the line breaks and a few control characters; NUL is refused earlier, as for typing
BREAKS = [chr(n) for n in (10, 11, 12, 13, 0x85, 0x2028, 0x2029, 4, 9, 15, 27, 127, 0x9B)]

# the texts of the relay, one per word of the PC
WHY = {
    "secure_desktop": "the PC shows the logon, lock or UAC screen, where paste does not work; nothing was entered. Use method=keys there",
    "prompt_open": "the PC user is being asked, nothing was entered. Repeat in a few seconds",
    "own_window": "the keyboard focus is in a window of this support program; nothing was entered. Click the field, then repeat",
    "no_focus": "no window on the PC has the keyboard focus; nothing was entered. Click the field, then repeat",
    "modifier_held": "a ctrl, shift, alt, win or V key is held down on the PC; nothing was entered. Repeat in a few seconds",
    "clipboard_busy": "another program holds the PC's clipboard open; nothing was entered. Repeat in a few seconds",
    "clipboard_not_text": "the PC's clipboard holds more than plain text, or a very large text (a picture, files or formatted text count), "
                          "which paste would not put back; "
                          "nothing was entered. support_clipboard_set replaces the user's clipboard, then repeat; or use method=keys",
    "clipboard_failed": "Windows refused a clipboard call; nothing was entered. Repeat, or use method=keys",
    "keys_failed": "ctrl+v could not be sent completely. Look at the screen before you repeat",
    "not_read": "the program with the keyboard focus did not read the text from the clipboard, so it was not entered. ctrl+v may not "
                "paste there: then use method=keys. A busy program may still paste what the clipboard holds now: look at the screen. "
                "An older program on the PC answers this in Chromium-based windows (Edge, Chrome, Electron programs); method=keys works there",
    "busy": "another clipboard action is running on the PC; nothing was entered. Repeat in a few seconds",
}
ENDINGS = {
    None: "",
    "restored": ". The user's clipboard is as before",
    "changed_by_other": ". Another program changed the clipboard meanwhile, its content was left there",
    "not_restored": ". The user's clipboard could not be put back; the text may still be on it: support_clipboard_set replaces it",
}
NOTE = "the user's clipboard could not be put back; the text of the paste may still be on it: support_clipboard_set replaces it"
# of a PC that goes on trying (clipboard_retry=pending): the note of a success and the end of a refusal
NOTE_RETRY = ("the user's clipboard could not be put back yet, for example because the screen is locked. The PC goes on trying and puts "
              "the old text back when it can, for at most 30 minutes; it stops when the session ends or the PC's Windows session reconnects "
              "(the quick-support program: at the lock itself). Until then the text of the paste may "
              "still be on it: support_clipboard_set replaces it for good, but only once the clipboard can be opened (not while "
              "the screen is locked). Only an answer with confirmed=true proves that it was replaced, otherwise check with support_clipboard_get")
RETRY_WHY = (". The user's clipboard could not be put back yet; the PC goes on trying, for at most 30 minutes; it stops when the session "
             "ends or the PC's Windows session reconnects (the quick-support program: at the lock itself). Until then the text may still be "
             "on it: support_clipboard_set replaces it for good, but only once the clipboard can be opened (not while the screen is "
             "locked). Only an answer with confirmed=true proves that it was replaced, otherwise check with support_clipboard_get")
UNKNOWN = ("paste_unknown: the PC gave no usable answer about the paste: the text may or may not have been entered, and it may still be "
           "on the PC's clipboard. Look at the screen before you repeat")
TOO_OLD = "pc_too_old: the program on this PC cannot paste; nothing was entered. Update it, or use method=keys"
LINE_BREAK = ("line_break: method=paste does not take a text with a line break or control character; nothing was entered. "
              "Enter the lines one by one, or use method=keys")


class PastePC(FieldPC):
    """A field that also holds what was pasted: the frames in their order, a paste the PC answered ok included."""

    def field(self) -> str:
        text = ""
        for m in self.d.received:
            if m["t"] == "input":
                for e in m["ev"]:
                    text = "" if e["k"] == "down" else text + e["s"] if e["k"] == "text" else text
            elif m["t"] == "paste_text":
                text += m["text"]
        return self.held + text


async def opened(env, features=FEATS, **dkw):
    d, pc_id, sid = await session(env, features=features, **dkw)
    return d, pc_id, sid, PastePC(d)


async def pasted(env, sid, text=TEXT, **more) -> dict:
    return await env.tool("support_type", {"session_id": sid, "text": text, "method": "paste", **more})


async def steps(env, sid, items, **more) -> dict:
    r = await env.tool("support_steps", {"session_id": sid, "steps": items, **more})
    assert not r["isError"], r["text"]
    return r["data"]


def click_(x=100, y=50, **more) -> dict:
    return {"do": "click", "x": x, "y": y, **more}


def paste_(text=TEXT, **more) -> dict:
    return {"do": "type", "text": text, "method": "paste", "check": False, **more}


def keys_(keys) -> dict:
    return {"do": "keys", "keys": keys}


def frames_of(d, mark: int = 0) -> list[str]:
    return [m["t"] for m in d.received[mark:] if m["t"] in ("input", "exec", "paste_text")]


async def flushed(env, d, sid) -> None:
    """The frames are ordered: what an earlier call sent is at the PC before the key of this one."""
    had = presses(d, "F9")
    r = await env.tool("support_keys", {"session_id": sid, "keys": "f9"})
    assert not r["isError"], r["text"]
    await d.wait_for(lambda: presses(d, "F9") > had, 5)


async def nothing_entered(env, d, sid) -> None:
    await flushed(env, d, sid)
    assert d.pastes == [] and typed(d) == []


def refused(r, text: str) -> None:
    assert r["isError"] and r["text"] == PREFIX + text, r["text"]


def not_leaked(env, caplog, secret: str, *answers) -> None:
    assert secret not in env.journal() and secret not in caplog.text
    for a in answers:
        assert secret not in json.dumps(a, ensure_ascii=False)


# ------------------------------------------------------------------ the schema and the shared words

def test_the_words_are_the_vector_file_s():
    assert paste.FEATURE == VECTORS["feature"]
    assert list(paste.CODES) == VECTORS["errors"] == list(WHY)
    assert list(paste.CLIPBOARD) == VECTORS["clipboard"] == [k for k in ENDINGS if k]
    assert VECTORS["max_chars"] == 4096
    assert [n for n in range(0x3000) if paste.REFUSED_CHARS.search(chr(n))] == REFUSED


def test_the_arguments_and_the_texts():
    tools = {t["name"]: t for t in mcp_tools.TOOLS}
    single = tools["support_type"]["inputSchema"]
    assert single["properties"]["method"]["enum"] == ["keys", "paste"] and "method" not in single["required"]
    step = tools["support_steps"]["inputSchema"]["properties"]["steps"]["items"]
    assert step["properties"]["method"]["enum"] == ["keys", "paste"] and step["required"] == ["do"]
    said = single["properties"]["method"]["description"]
    for part in ("ctrl+v", "No line breaks or control characters", "clipboard_not_text", "support_clipboard_set",
                 "marked to stay out",
                 "other clipboard programs may see it", "secure_desktop", "does not prove", "Never falls back to keys"):
        assert part in said, part
    assert "method=paste avoids it. " in tools["support_type"]["description"]
    assert "method=paste: as for support_type" in tools["support_steps"]["description"]
    for name in ("support_type", "support_steps"):
        assert len(tools[name]["description"]) < 2048, name


def test_the_relay_waits_longer_than_the_pc_does():
    assert ops.PASTE_TIMEOUT_S == 15.0 < mcp_tools.CALL_MAX_S


# ------------------------------------------------------------------ keys stay as they were

@pytest.mark.parametrize("more", [{}, {"method": "keys"}], ids=["default", "keys"])
@pytest.mark.parametrize("features", [FEATS, DEFAULT_FEATURES], ids=["new_pc", "old_pc"])
def test_keys_are_unchanged_on_the_wire_the_answer_and_the_journal(env, features, more):
    async def go():
        d, _, sid, _pc = await opened(env, features)
        text = "one\ntwo"  # keys take line breaks
        mark = len(d.received)
        r = await env.tool("support_type", {"session_id": sid, "text": text, **more})
        assert not r["isError"] and r["data"] == {"ok": True, "length": len(text)}, r["text"]
        got = await steps(env, sid, [{"do": "type", "text": "abc", "check": False, **more}])
        assert got["steps"] == [{"n": 1, "do": "type", "result": "sent"}]
        await d.wait_for(lambda: typed(d) == [text, "abc"], 5)
        first, second = [m for m in d.received[mark:] if m["t"] == "input"]
        assert set(first) - {"id"} == {"t", "session_id", "ev"} and first["ev"] == [{"k": "text", "s": text}]
        assert second["ev"] == [{"k": "text", "s": "abc"}]
        assert d.pastes == []
        assert details(env, "AI_TYPE") == [f"length={len(text)}", "length=3 step=1/1"]
        await d.close()
    run(go())


@pytest.mark.parametrize("value", ["clipboard", "", "PASTE", 1, True])
def test_another_method_is_refused(env, value):
    async def go():
        d, _, sid, _pc = await opened(env)
        r = await env.tool("support_type", {"session_id": sid, "text": "a", "method": value})
        assert r["isError"] and "method" in r["text"], r["text"]
        r = await env.tool("support_steps", {"session_id": sid, "steps": [keys_("a"), paste_(method=value)]})
        assert r["isError"] and "method" in r["text"], r["text"]
        await nothing_entered(env, d, sid)
        assert details(env, "AI_TYPE") == []
        await d.close()
    run(go())


@pytest.mark.parametrize("step", [click_(), keys_("a"), {"do": "wait", "ms": 1}], ids=["click", "keys", "wait"])
def test_only_a_type_step_takes_method(env, step):
    async def go():
        d, _, sid, _pc = await opened(env)
        r = await env.tool("support_steps", {"session_id": sid, "steps": [{**step, "method": "paste"}]})
        refused(r, f"bad_step: step 1: do={step['do']} does not take method")
        await d.close()
    run(go())


# ------------------------------------------------------------------ a paste

@pytest.mark.parametrize("word", VECTORS["clipboard"])
def test_a_paste_is_one_request_and_no_input(env, word):
    async def go():
        d, _, sid, _pc = await opened(env)
        d.paste_result = {"clipboard": word}
        text = "Sample text ü ☂ 𝄞"
        mark = len(d.received)
        r = await pasted(env, sid, text)
        note = {"clipboard_note": NOTE} if word == "not_restored" else {}
        assert not r["isError"], r["text"]
        assert r["data"] == {"ok": True, "length": len(text), "clipboard": word, **note}
        assert frames_of(d, mark) == ["paste_text"]
        (m,) = d.pastes
        assert set(m) == {"t", "id", "session_id", "text"} and (m["session_id"], m["text"]) == (sid, text)
        assert details(env, "AI_TYPE") == [f"length={len(text)} method=paste"]
        assert text not in env.journal()
        await nothing_sent_but_the_paste(env, d, sid)
        await d.close()
    run(go())


async def nothing_sent_but_the_paste(env, d, sid) -> None:
    await flushed(env, d, sid)
    assert typed(d) == [] and len(d.pastes) == 1


def test_a_paste_names_the_action_of_typing(env):
    async def go():
        d, _, sid, _pc = await opened(env, [*ACTION_FEATURES, "paste_text"])
        assert not (await pasted(env, sid))["isError"]
        await steps(env, sid, [paste_()])
        by = d.starts[0]["participant_id"]
        assert [m["ai_action"] for m in d.pastes] == [{"code": "type_text", "by": by}] * 2
        await d.close()
    run(go())


def test_a_quick_pc_keeps_the_feature(env_factory):
    env = env_factory(settings={**IDLE_CLOCK, "idle_s": 1200.0})
    publish(env)
    env.notes = add_notify_route(env)

    async def go():
        d, pc_id, _ = await launch(env, dkw={"features": FEATS})
        await live_session(env, pc_id)
        # the session the relay opened itself is a manual place: pasting is an AI place's
        o = await env.tool("support_session_open", {"pc": pc_id, "purpose": "quick check", "kind": "ai"})
        assert not o["isError"], o["text"]
        r = await pasted(env, o["data"]["session_id"])
        assert not r["isError"] and r["data"]["clipboard"] == "restored", r["text"]
        assert len(d.pastes) == 1
        await d.close()
    run(go())


def test_a_checked_paste_runs_before_pastes_and_compares(env):
    async def go():
        d, _, sid, pc = await opened(env)
        await click(env, d, sid)
        mark = len(d.received)
        r = await pasted(env, sid, check=True)
        assert not r["isError"], r["text"]
        assert r["data"] == {"ok": True, "length": len(TEXT), "sent": True, "focus": "checked", "value": "yes", "clipboard": "restored"}
        assert frames_of(d, mark) == ["exec", "paste_text", "exec"]
        assert all(TEXT not in c for c in pc.commands)
        assert details(env, "AI_TYPE") == [f"length={len(TEXT)} method=paste focus=checked"]
        assert TEXT not in env.journal()
        await d.close()
    run(go())


def test_a_checked_paste_into_a_field_that_differs_says_no(env):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.held = "OLD "
        await click(env, d, sid)
        r = await pasted(env, sid, check=True)
        assert not r["isError"] and (r["data"]["value"], r["data"]["clipboard"]) == ("no", "restored"), r["text"]
        await d.close()
    run(go())


@pytest.mark.parametrize("code", ["password", "password_unknown"])
def test_a_paste_into_a_password_field_is_sent_and_not_read_back(env, code):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.before = code
        await click(env, d, sid)
        r = await pasted(env, sid, SECRET, check=True)
        assert not r["isError"], r["text"]
        assert (r["data"]["value"], r["data"]["why"], r["data"]["clipboard"]) == ("not_readable", code, "restored")
        assert [a["when"] for a in pc.runs] == ["before"] and "hash" not in pc.runs[0]
        assert [m["text"] for m in d.pastes] == [SECRET]
        assert details(env, "AI_TYPE") == [f"length={len(SECRET)} method=paste focus=checked value=not_readable"]
        assert SECRET not in env.journal()
        await d.close()
    run(go())


def test_a_paste_without_a_field_report_is_sent_unchecked(env):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.before = "no_info"
        await click(env, d, sid)
        r = await pasted(env, sid, check=True)
        assert not r["isError"], r["text"]
        assert (r["data"]["focus"], r["data"]["value"], r["data"]["clipboard"]) == ("not_checked", "not_compared", "restored")
        assert len(d.pastes) == 1
        await d.close()
    run(go())


@pytest.mark.parametrize("before,code", [("elsewhere", "focus_elsewhere"), ("wrong_field", "wrong_field"), ("read_only", "read_only"),
                                         ("not_a_text_field", "not_a_text_field")])
def test_a_check_that_refuses_pastes_nothing(env, before, code):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.before = before
        await click(env, d, sid)
        r = await pasted(env, sid, check=True)
        assert r["isError"] and r["text"].startswith(f"{PREFIX}{code}: "), r["text"]
        got = await steps(env, sid, [click_(), paste_(check=True)])
        assert (got["steps"][1]["error"], got["steps"][1]["typed"], got["sent"]) == (code, False, 1)
        assert d.pastes == [] and details(env, "AI_TYPE") == []
        await d.close()
    run(go())


def test_a_checked_paste_needs_a_click(env):
    async def go():
        d, _, sid, _pc = await opened(env)
        r = await pasted(env, sid, check=True)
        assert r["isError"] and "no_click" in r["text"], r["text"]
        assert d.pastes == []
        await d.close()
    run(go())


def test_a_look_follows_a_paste(env):
    async def go():
        d, _, sid, _pc = await opened(env)
        mark = len(d.received)
        r = await pasted(env, sid, look={"mode": "image", "delay_ms": 0})
        assert not r["isError"], r["text"]
        assert (r["data"]["sent"], r["data"]["clipboard"], r["data"]["look"]["ok"]) == (True, "restored", True)
        assert [m["t"] for m in d.received[mark:] if m["t"] in ("paste_text", "screenshot")] == ["paste_text", "screenshot"]
        d.paste_result = {"ok": False, "error": "not_read", "clipboard": "restored"}
        r = await pasted(env, sid, look={"mode": "image", "delay_ms": 0})
        assert r["isError"] and len(sent(d, "screenshot")) == 1, r["text"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ steps

def test_paste_steps_among_the_others(env):
    async def go():
        d, _, sid, pc = await opened(env)
        mark = len(d.received)
        got = await steps(env, sid, [click_(), paste_("one", check=True), keys_("tab"), paste_("two"),
                                     {"do": "type", "text": "three", "check": False}])
        assert got == {"ok": True, "count": 5, "sent": 5, "steps": [
            {"n": 1, "do": "click", "result": "sent"},
            {"n": 2, "do": "type", "result": "checked", "focus": "checked", "value": "yes", "clipboard": "restored"},
            {"n": 3, "do": "keys", "result": "sent"},
            {"n": 4, "do": "type", "result": "sent", "clipboard": "restored"},
            {"n": 5, "do": "type", "result": "sent"}]}
        await d.wait_for(lambda: typed(d) == ["three"], 5)
        assert frames_of(d, mark) == ["input", "exec", "paste_text", "exec", "input", "paste_text", "input"]
        assert [m["text"] for m in d.pastes] == ["one", "two"]
        assert details(env, "AI_TYPE") == ["length=3 method=paste focus=checked step=2/5", "length=3 method=paste step=4/5",
                                           "length=5 step=5/5"]
        await d.close()
    run(go())


def test_a_type_step_with_paste_checks_by_default(env):
    async def go():
        d, _, sid, pc = await opened(env)
        got = await steps(env, sid, [click_(), {"do": "type", "text": "one", "method": "paste"}])
        assert (got["steps"][1]["result"], got["steps"][1]["clipboard"]) == ("checked", "restored")
        assert [a["when"] for a in pc.runs] == ["before", "after"]
        await d.close()
    run(go())


def test_a_pasted_value_that_differs_stops_the_list(env):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.held = "OLD "
        d.paste_result = {"clipboard": "not_restored"}
        got = await steps(env, sid, [click_(), paste_("new", check=True), keys_("enter")])
        last = got["steps"][-1]
        assert (got["stopped_at"], got["sent"], last["error"], last["typed"]) == (2, 2, "value_differs", True)
        assert (last["clipboard"], last["clipboard_note"]) == ("not_restored", NOTE)
        assert "paste was sent" in last["message"] and "layout" not in last["message"]  # not the hint for typed text
        await flushed(env, d, sid)
        assert presses(d, "Enter") == 0
        await d.close()
    run(go())


# ------------------------------------------------------------------ what the PC refuses

@pytest.mark.parametrize("word", [None, *VECTORS["clipboard"]])
@pytest.mark.parametrize("code", VECTORS["errors"])
def test_every_word_of_the_pc_has_a_text_of_the_relay(env, code, word):
    async def go():
        d, _, sid, _pc = await opened(env)
        d.paste_result = {"ok": False, "error": code, **({"clipboard": word} if word else {})}
        text = f"{code}: {WHY[code]}{ENDINGS[word]}"
        refused(await pasted(env, sid), text)
        got = await steps(env, sid, [paste_(), keys_("enter")])
        assert got == {"ok": False, "count": 2, "sent": 0, "stopped_at": 1, "steps": [
            {"n": 1, "do": "type", "result": "failed", "error": code, "message": f"{WHY[code]}{ENDINGS[word]}", "typed": False}]}
        await flushed(env, d, sid)
        assert typed(d) == [] and presses(d, "Enter") == 0 and len(d.pastes) == 2  # never keys instead, no retry
        await d.close()
    run(go())


@pytest.mark.parametrize("code", ["bad_request", "too_large", "no_session", "not_active", "unsupported"])
def test_a_request_the_pc_does_not_take_is_not_an_unknown_outcome(env, code):
    async def go():
        d, _, sid, _pc = await opened(env)
        d.paste_result = {"ok": False, "error": f"{code}: nope"}
        r = await pasted(env, sid)
        assert r["isError"] and code in r["text"] and "paste_unknown" not in r["text"], r["text"]
        got = await steps(env, sid, [paste_(), keys_("enter")])
        assert (got["sent"], got["steps"][0]["typed"]) == (0, False), got
        assert got["steps"][0]["error"] != "paste_unknown"
        await flushed(env, d, sid)
        assert typed(d) == []
        await d.close()
    run(go())


PC_WORDS = "PCWORDS-7731"
UNUSABLE = {
    "silent": None,
    "unknown_word": {"ok": False, "error": PC_WORDS},
    "a_code_with_a_text": {"ok": False, "error": f"not_read: {PC_WORDS}"},
    "no_error": {"ok": False},
    "ok_without_clipboard": {},
    "ok_with_another_word": {"clipboard": PC_WORDS},
    "ok_with_a_list": {"clipboard": ["restored"]},
    **{c: {"ok": False, "error": f"{c}: {PC_WORDS}"} for c in ("timeout", "helper_lost", "session_ended", "failed")},
}


@pytest.mark.parametrize("case", list(UNUSABLE))
def test_no_usable_answer_is_an_unknown_outcome(env, monkeypatch, caplog, case):
    caplog.set_level(logging.INFO)
    if case == "silent":
        monkeypatch.setattr(ops, "PASTE_TIMEOUT_S", 0.5)
    res = UNUSABLE[case]

    async def go():
        d, _, sid, _pc = await opened(env)
        d.paste_result = (lambda m: None) if res is None else res
        r = await pasted(env, sid, SECRET)
        refused(r, UNKNOWN)
        got = await steps(env, sid, [paste_(SECRET), keys_("enter")])
        last = got["steps"][-1]
        assert (got["stopped_at"], got["sent"], last["error"], last["typed"]) == (1, 1, "paste_unknown", "unknown"), got
        assert last["message"] == UNKNOWN.partition(": ")[2]
        await flushed(env, d, sid)
        assert typed(d) == [] and presses(d, "Enter") == 0 and len(d.pastes) == 2
        not_leaked(env, caplog, PC_WORDS, r, got)
        not_leaked(env, caplog, SECRET, r, got)
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["type", "steps"])
def test_a_pc_lost_during_a_paste_is_pc_offline(env_factory, how):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid, _pc = await opened(env)

        async def drop(m):
            await d.ws.close()
        d.paste_result = drop
        if how == "type":
            refused(await pasted(env, sid), "pc_offline: the PC went offline")
        else:
            got = await steps(env, sid, [paste_(), keys_("enter")])
            last = got["steps"][-1]
            assert (got["stopped_at"], got["sent"], last["error"], last["typed"]) == (1, 1, "pc_offline", "unknown"), got
        await d.close()
    run(go())


# ------------------------------------------------------------------ refused before anything

@pytest.mark.parametrize("check", [False, True])
def test_an_older_pc_gets_nothing(env, check):
    async def go():
        d, _, sid, pc = await opened(env, DEFAULT_FEATURES)
        await click(env, d, sid)
        mark = len(d.received)
        refused(await pasted(env, sid, check=check), TOO_OLD)
        r = await env.tool("support_steps", {"session_id": sid, "steps": [click_(), keys_("a"), paste_(check=check)]})
        refused(r, TOO_OLD)  # of the whole call, not a bad_step of the third
        await flushed(env, d, sid)
        assert frames_of(d, mark) == ["input"]  # the key of `flushed`
        assert pc.runs == [] and d.pastes == [] and typed(d) == []
        assert details(env, "AI_TYPE") == [] and details(env, "AI_STEPS") == [] and len(details(env, "AI_CLICK")) == 1
        await d.close()
    run(go())


@pytest.mark.parametrize("features", [FEATS, DEFAULT_FEATURES], ids=["new_pc", "old_pc"])
@pytest.mark.parametrize("break_", BREAKS, ids=[f"U+{ord(c):04X}" for c in BREAKS])
def test_a_line_break_is_refused(env, break_, features):
    async def go():
        d, _, sid, pc = await opened(env, features)
        await click(env, d, sid)
        for text in (f"a{break_}b", f"ab{break_}"):
            refused(await pasted(env, sid, text, check=True), LINE_BREAK)
        r = await env.tool("support_steps", {"session_id": sid, "steps": [click_(), keys_("a"), paste_(f"a{break_}b")]})
        refused(r, f"bad_step: step 3: {LINE_BREAK}")
        await nothing_entered(env, d, sid)
        assert pc.runs == [] and details(env, "AI_TYPE") == [] and details(env, "AI_STEPS") == []
        await d.close()
    run(go())


def test_the_length_limit_is_that_of_typing(env):
    async def go():
        d, _, sid, _pc = await opened(env)
        for text in ("a" * 4097, "a\x00b", ""):
            r = await pasted(env, sid, text)
            assert r["isError"], r["text"]
            r = await env.tool("support_steps", {"session_id": sid, "steps": [keys_("a"), paste_(text)]})
            assert r["isError"], r["text"]  # by the schema or as a bad_step: nothing of the call is sent either way
        await nothing_entered(env, d, sid)
        assert details(env, "AI_TYPE") == []
        r = await pasted(env, sid, "a" * 4096)
        assert not r["isError"] and r["data"]["length"] == 4096, r["text"]
        assert d.pastes[0]["text"] == "a" * 4096
        await d.close()
    run(go())


# ------------------------------------------------------------------ the guards that typing has

@pytest.mark.parametrize("how", ["type", "steps"])
def test_no_paste_while_a_join_is_asked(env_factory, how):
    env = env_factory(settings=dict(HELD))

    async def go():
        r = Rig(env, *await session(env, features=FEATS), None)
        d = r.d
        task = await r.join()
        if how == "type":
            await refused_for_the_prompt(env, r.sid, "support_type", {"text": "abc", "method": "paste"})
        else:
            got = await steps(env, r.sid, [paste_()])
            assert (got["sent"], got["steps"][0]["error"], got["steps"][0]["typed"]) == (0, "prompt_open", False)
        assert d.pastes == [] and details(env, "AI_TYPE") == []
        r.gate.set()
        await task
        await d.close()
    run(go())


def test_a_join_that_starts_during_the_field_check_stops_the_paste(env_factory):
    env = env_factory(settings=dict(HELD))

    async def go():
        r = Rig(env, *await session(env, features=FEATS), None)
        d = r.d
        pc = PastePC(d)
        await click(env, d, r.sid)
        tasks = []

        async def join_now() -> None:
            tasks.append(await r.join())
        pc.on["before"] = join_now
        await refused_for_the_prompt(env, r.sid, "support_type", {"text": "during", "method": "paste", "check": True})
        assert tasks and d.pastes == [] and details(env, "AI_TYPE") == []
        r.gate.set()
        await tasks[0]
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["revoked", "left"])
def test_access_is_checked_again_right_before_the_paste(env, monkeypatch, how):
    async def go():
        d, pc_id, sid, pc = await opened(env)
        if how == "left":
            r = await open_as(env, OP_BOB, pc_id, kind="ai")
            assert not r["isError"], r["text"]
        await click(env, d, sid)

        async def end():
            if how == "revoked":
                revoke_access(env, monkeypatch)
            else:
                r = await env.tool("support_session_close", {"session_id": sid})
                assert not r["isError"], r["text"]
        pc.on["before"] = end
        r = await pasted(env, sid, check=True)
        code = "access_ended" if how == "revoked" else "not_a_participant"
        assert r["isError"] and code in r["text"], r["text"]
        await asyncio.sleep(0.3)
        assert d.pastes == [] and details(env, "AI_TYPE") == []
        await d.close()
    run(go())


@pytest.mark.parametrize("code", VECTORS["errors"])
def test_only_a_prompt_or_our_own_window_forgets_the_last_click(env, code):
    async def go():
        d, _, sid, _pc = await opened(env)
        await click(env, d, sid)
        d.paste_result = {"ok": False, "error": code}
        assert (await pasted(env, sid))["isError"]
        r = await env.tool("support_type", {"session_id": sid, "text": "after", "check": True})
        if code in ("prompt_open", "own_window"):
            assert r["isError"] and "no_click" in r["text"], r["text"]
        else:
            assert not r["isError"], r["text"]
        await d.close()
    run(go())


def test_a_click_tied_to_a_window_that_is_not_there_pastes_nothing(env):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.window = window_answer("no", "other.exe", "Other")
        got = await steps(env, sid, [click_(window="Setup"), paste_()])
        assert (got["stopped_at"], got["sent"], got["steps"][0]["error"]) == (1, 0, "window_not_there")
        assert d.pastes == []
        await d.close()
    run(go())


def test_a_running_paste_holds_the_idle_clock(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid, _pc = await opened(env)
        gate = asyncio.Event()

        async def held(m):
            await gate.wait()
            return {"clipboard": "restored"}
        d.paste_result = held
        task = asyncio.create_task(pasted(env, sid))
        await d.wait_for(lambda: len(d.pastes) == 1, 30)
        assert (await idle_of(env, sid))["held_by_call"] is True
        gate.set()
        r = await task
        assert not r["isError"], r["text"]
        assert (await idle_of(env, sid))["held_by_call"] is False
        await d.close()
    run(go())


# ------------------------------------------------------------------ the 50 s of one call

@pytest.mark.parametrize("check", [False, True])
def test_a_paste_is_not_begun_without_time_for_its_answer(env, monkeypatch, check):
    async def go():
        d, _, sid, _pc = await opened(env)
        await click(env, d, sid)
        monkeypatch.setattr(mcp_tools, "CALL_MAX_S", 14.0)  # less than PASTE_TIMEOUT_S
        r = await pasted(env, sid, check=check)
        assert r["isError"] and r["text"].startswith(PREFIX + "out_of_time: ") and "nothing was entered" in r["text"], r["text"]
        assert d.pastes == [] and details(env, "AI_TYPE") == []
        r = await env.tool("support_type", {"session_id": sid, "text": "a"})  # keys still go
        assert not r["isError"], r["text"]
        await d.close()
    run(go())


@pytest.mark.parametrize("check,limit", [(False, 14.0), (True, 17.0)])
def test_a_paste_step_without_time_is_not_started(env, monkeypatch, check, limit):
    async def go():
        d, _, sid, pc = await opened(env)
        await click(env, d, sid)
        monkeypatch.setattr(mcp_tools, "CALL_MAX_S", limit)
        got = await steps(env, sid, [keys_("a"), paste_(check=check)])
        assert (got["stopped_at"], got["sent"], got["steps"][1]["error"], got["steps"][1]["typed"]) == (2, 1, "out_of_time", False)
        assert d.pastes == [] and pc.runs == []
        await d.close()
    run(go())


# ------------------------------------------------------------------ the text and the journal

@pytest.mark.parametrize("res", [{"clipboard": "restored"}, {"clipboard": "not_restored"},
                                 {"ok": False, "error": "not_read", "clipboard": "restored"}, {"ok": False, "error": f"failed: {SECRET}"},
                                 {"clipboard": "not_restored", "clipboard_retry": "pending"}],
                         ids=["restored", "not_restored", "not_read", "failed_with_the_text", "restore_goes_on"])
def test_the_text_and_the_clipboard_are_in_no_journal_log_or_answer(env, caplog, res):
    caplog.set_level(logging.INFO)

    async def go():
        d, _, sid, _pc = await opened(env)
        d.clipboard = "OLD-CLIPBOARD-5512"
        d.paste_result = {**res, "text": SECRET, "old": d.clipboard}  # nothing else of the PC's answer is taken
        r = await pasted(env, sid, SECRET)
        got = await steps(env, sid, [paste_(SECRET)])
        not_leaked(env, caplog, SECRET, r, got)
        not_leaked(env, caplog, "OLD-CLIPBOARD-5512", r, got)
        assert details(env, "AI_TYPE") == [f"length={len(SECRET)} method=paste", f"length={len(SECRET)} method=paste step=1/1"]
        assert not any("clipboard" in ln.lower() for ln in env_lines(env) if " | AI_" in ln)
        await d.close()
    run(go())


def test_nothing_is_pasted_when_the_journal_cannot_be_written(env, monkeypatch):
    async def go():
        d, _, sid, _pc = await opened(env)
        real = env.relay.journal.append

        def append(pc_name, pc_id, session_id, operator, event, detail="", **kw):
            if event == "AI_TYPE":
                raise mcp_tools.JournalError("disk full")
            return real(pc_name, pc_id, session_id, operator, event, detail, **kw)
        monkeypatch.setattr(env.relay.journal, "append", append)
        r = await pasted(env, sid)
        assert r["isError"] and "journal_failed" in r["text"], r["text"]
        assert d.pastes == []
        await d.close()
    run(go())


# ------------------------------------------------------------------ a reader that could not be told

UNVERIFIED = {"clipboard": "restored", "reader": "unverified"}
# the text was handed over: nothing said about such a paste reads as a confirmed entry
CLAIMS = ("the text was entered", "the text is entered", "the text has been entered", "entered the text", "the entered text",
          "was typed", "was pasted", "is in the field")


def claims_no_entry(*said: str) -> None:
    for text in said:
        for claim in CLAIMS:
            assert claim not in text.lower(), claim


def says_handed_over(said: str) -> None:
    assert "handed over" in said.lower(), said
    claims_no_entry(said)


def test_the_reader_words_are_the_vector_file_s():
    assert list(paste.READERS) == VECTORS["reader"] == ["unverified"]


def test_the_reader_note_names_the_risk_and_claims_no_entry():
    note = paste.NOTE_UNVERIFIED
    for part in ("may be empty", "previous clipboard text", "look at the screen"):
        assert part in note.lower(), part
    says_handed_over(note)


def test_the_tool_text_says_what_an_unverified_paste_is():
    tools = {t["name"]: t for t in mcp_tools.TOOLS}
    said = tools["support_type"]["inputSchema"]["properties"]["method"]["description"]
    assert "Chromium-based windows (Edge, Chrome, Electron programs)" in said
    about = said[said.index("Chromium-based windows"):]
    for part in ("reader=unverified", "may be empty", "previous clipboard text", "check=true", "look at the screen", "not_read",
                 "older program", "method=keys"):
        assert part in about, part
    says_handed_over(about)


@pytest.mark.parametrize("word", VECTORS["clipboard"])
def test_a_paste_whose_reader_could_not_be_told_says_so(env, word):
    async def go():
        d, _, sid, _pc = await opened(env)
        d.paste_result = {"clipboard": word, "reader": "unverified"}
        r = await pasted(env, sid)
        assert not r["isError"], r["text"]
        note = {"clipboard_note": NOTE} if word == "not_restored" else {}  # both notes may be there
        assert r["data"] == {"ok": True, "length": len(TEXT), "clipboard": word, "reader": "unverified",
                             "reader_note": paste.NOTE_UNVERIFIED, **note}
        assert details(env, "AI_TYPE") == [f"length={len(TEXT)} method=paste"]  # the journal is unchanged
        await nothing_sent_but_the_paste(env, d, sid)
        await d.close()
    run(go())


@pytest.mark.parametrize("held,before,value", [("", None, "yes"), ("OLD ", None, "no"), ("", "password", "not_readable"),
                                               ("", "no_info", "not_compared")], ids=["yes", "no", "not_readable", "not_compared"])
def test_only_a_check_that_finds_the_text_drops_the_reader_note(env, held, before, value):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.held = held
        if before:
            pc.before = before
        await click(env, d, sid)
        d.paste_result = dict(UNVERIFIED)
        r = await pasted(env, sid, check=True)
        assert not r["isError"], r["text"]
        assert (r["data"]["value"], r["data"]["reader"], r["data"]["clipboard"]) == (value, "unverified", "restored")
        assert r["data"].get("reader_note") == (None if value == "yes" else paste.NOTE_UNVERIFIED)
        assert ("reader_note" in r["data"]) is (value != "yes")
        await d.close()
    run(go())


def test_an_unverified_step_is_no_failure(env):
    async def go():
        d, _, sid, _pc = await opened(env)
        d.paste_result = dict(UNVERIFIED)
        got = await steps(env, sid, [click_(), paste_("one", check=True), keys_("tab"), paste_("two"), keys_("enter")])
        assert got == {"ok": True, "count": 5, "sent": 5, "steps": [
            {"n": 1, "do": "click", "result": "sent"},
            {"n": 2, "do": "type", "result": "checked", "focus": "checked", "value": "yes", "clipboard": "restored",
             "reader": "unverified"},
            {"n": 3, "do": "keys", "result": "sent"},
            {"n": 4, "do": "type", "result": "sent", "clipboard": "restored", "reader": "unverified",
             "reader_note": paste.NOTE_UNVERIFIED},
            {"n": 5, "do": "keys", "result": "sent"}]}
        await d.wait_for(lambda: presses(d, "Enter") == 1, 5)
        await d.close()
    run(go())


def test_an_unverified_step_whose_value_differs_keeps_the_note(env):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.held = "OLD "
        d.paste_result = {**UNVERIFIED, "clipboard": "not_restored"}  # every text that can come with it
        got = await steps(env, sid, [click_(), paste_("new", check=True), keys_("enter")])
        last = got["steps"][-1]
        assert (got["stopped_at"], last["error"]) == (2, "value_differs")
        assert (last["reader"], last["reader_note"]) == ("unverified", paste.NOTE_UNVERIFIED)
        assert last["clipboard_note"] == NOTE
        claims_no_entry(last["message"], last["reader_note"], last["clipboard_note"])
        await d.close()
    run(go())


@pytest.mark.parametrize("reader", ["Unverified", "UNVERIFIED", "unverified ", "unknown", "", PC_WORDS, ["unverified"], True, 1,
                                    {"unverified": 1}, None],
                         ids=["case", "upper", "space", "another", "empty", "pc_words", "list", "true", "number", "object", "null"])
def test_a_reader_word_that_is_not_listed_is_dropped(env, caplog, reader):
    caplog.set_level(logging.INFO)

    async def go():
        d, _, sid, _pc = await opened(env)
        d.paste_result = {"clipboard": "restored", "reader": reader}
        r = await pasted(env, sid)
        assert not r["isError"], r["text"]
        assert r["data"] == {"ok": True, "length": len(TEXT), "clipboard": "restored"}
        got = await steps(env, sid, [paste_(), keys_("enter")])
        assert got["ok"] is True and got["steps"][0] == {"n": 1, "do": "type", "result": "sent", "clipboard": "restored"}
        not_leaked(env, caplog, PC_WORDS, r, got)
        await d.close()
    run(go())


@pytest.mark.parametrize("code", ["not_read", "keys_failed", "prompt_open"])
def test_a_reader_beside_an_error_is_ignored(env, code):
    async def go():
        d, _, sid, _pc = await opened(env)
        d.paste_result = {"ok": False, "error": code, "clipboard": "restored", "reader": "unverified"}
        refused(await pasted(env, sid), f"{code}: {WHY[code]}{ENDINGS['restored']}")
        got = await steps(env, sid, [paste_(), keys_("enter")])
        assert got["steps"] == [{"n": 1, "do": "type", "result": "failed", "error": code,
                                 "message": f"{WHY[code]}{ENDINGS['restored']}", "typed": False}]
        d.paste_result = {"reader": "unverified"}  # a success that does not say what became of the clipboard
        refused(await pasted(env, sid), UNKNOWN)
        await d.close()
    run(go())


# ------------------------------------------------------------------ a clipboard the PC goes on trying to put back

PENDING = {"clipboard": "not_restored", "clipboard_retry": "pending"}
# what the agent is told of such a paste
SAID_PENDING = {**PENDING, "clipboard_note": NOTE_RETRY}


def test_the_retry_words_are_the_vector_file_s():
    assert list(paste.RETRIES) == VECTORS["clipboard_retry"] == ["pending"]


def test_the_retry_texts_claim_no_entry():
    assert (paste.NOTE_NOT_RESTORED, paste.NOTE_RETRY, paste.RETRY_WHY) == (NOTE, NOTE_RETRY, RETRY_WHY)
    claims_no_entry(paste.NOTE_RETRY, paste.RETRY_WHY)


def test_the_tool_texts_say_that_a_restore_goes_on():
    tools = {t["name"]: t for t in mcp_tools.TOOLS}
    said = tools["support_type"]["inputSchema"]["properties"]["method"]["description"]
    for part in ("clipboard_retry=pending", "goes on trying", "clipboard_note"):
        assert part in said, part
    get = tools["support_clipboard_get"]["description"]
    for part in ("failed: busy", "cannot be put back yet", "repeat later"):
        assert part in get, part
    for name in ("support_type", "support_steps", "support_clipboard_get"):
        assert len(tools[name]["description"]) < 2048, name


def test_a_restore_that_goes_on_is_said(env):
    async def go():
        d, _, sid, _pc = await opened(env)
        d.paste_result = dict(PENDING)
        r = await pasted(env, sid)
        assert not r["isError"], r["text"]
        assert r["data"] == {"ok": True, "length": len(TEXT), **SAID_PENDING}
        got = await steps(env, sid, [paste_(), keys_("enter")])
        assert got == {"ok": True, "count": 2, "sent": 2, "steps": [
            {"n": 1, "do": "type", "result": "sent", **SAID_PENDING},
            {"n": 2, "do": "keys", "result": "sent"}]}
        assert details(env, "AI_TYPE") == [f"length={len(TEXT)} method=paste",  # the journal is unchanged
                                           f"length={len(TEXT)} method=paste step=1/2"]
        await d.close()
    run(go())


@pytest.mark.parametrize("more", [{}, {"reader": "unverified"}], ids=["reader_told", "unverified"])
def test_a_checked_paste_keeps_what_is_said_of_the_restore(env, more):
    async def go():
        d, _, sid, _pc = await opened(env)
        await click(env, d, sid)
        d.paste_result = {**PENDING, **more}
        r = await pasted(env, sid, check=True)
        assert not r["isError"], r["text"]
        # value=yes removes reader_note only
        assert r["data"] == {"ok": True, "length": len(TEXT), "sent": True, "focus": "checked", "value": "yes", **SAID_PENDING, **more}
        got = await steps(env, sid, [click_(), paste_("one", check=True)])
        assert got["steps"][1] == {"n": 2, "do": "type", "result": "checked", "focus": "checked", "value": "yes", **SAID_PENDING, **more}
        await d.close()
    run(go())


def test_an_unchecked_unverified_paste_says_both(env):
    async def go():
        d, _, sid, _pc = await opened(env)
        d.paste_result = {**PENDING, "reader": "unverified"}
        said = {**SAID_PENDING, "reader": "unverified", "reader_note": paste.NOTE_UNVERIFIED}
        r = await pasted(env, sid)
        assert not r["isError"], r["text"]
        assert r["data"] == {"ok": True, "length": len(TEXT), **said}
        got = await steps(env, sid, [paste_()])
        assert got["steps"] == [{"n": 1, "do": "type", "result": "sent", **said}]
        await d.close()
    run(go())


def test_a_pasted_value_that_differs_keeps_the_retry(env):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.held = "OLD "
        d.paste_result = dict(PENDING)
        got = await steps(env, sid, [click_(), paste_("new", check=True), keys_("enter")])
        last = got["steps"][-1]
        assert (got["stopped_at"], last["error"], last["typed"]) == (2, "value_differs", True)
        assert {k: last.get(k) for k in SAID_PENDING} == SAID_PENDING
        await d.close()
    run(go())


@pytest.mark.parametrize("check", [False, True])
@pytest.mark.parametrize("code", ["not_read", "keys_failed"])
def test_a_refusal_says_that_the_restore_goes_on(env, code, check):
    async def go():
        d, _, sid, _pc = await opened(env)
        await click(env, d, sid)
        d.paste_result = {"ok": False, "error": code, **PENDING}
        refused(await pasted(env, sid, check=check), f"{code}: {WHY[code]}{RETRY_WHY}")
        got = await steps(env, sid, [click_(), paste_(check=check), keys_("enter")])
        # the step has the message only: no clipboard_retry field, as it has no clipboard field
        assert got["steps"][1] == {"n": 2, "do": "type", "result": "failed", "error": code,
                                   "message": f"{WHY[code]}{RETRY_WHY}", "typed": False}
        assert (got["stopped_at"], got["sent"]) == (2, 1)
        await flushed(env, d, sid)
        assert typed(d) == [] and presses(d, "Enter") == 0 and len(d.pastes) == 2
        await d.close()
    run(go())


@pytest.mark.parametrize("check", [False, True])
def test_an_older_pc_keeps_today_s_note(env, check):
    async def go():
        d, _, sid, _pc = await opened(env)
        await click(env, d, sid)
        d.paste_result = {"clipboard": "not_restored"}  # it can paste and does not send the field
        r = await pasted(env, sid, check=check)
        assert not r["isError"], r["text"]
        assert r["data"]["clipboard_note"] == NOTE and "clipboard_retry" not in r["data"]
        got = await steps(env, sid, [click_(), paste_("one", check=check)])
        assert got["steps"][1]["clipboard_note"] == NOTE and "clipboard_retry" not in got["steps"][1]
        d.paste_result = {"ok": False, "error": "not_read", "clipboard": "not_restored"}
        refused(await pasted(env, sid, check=check), f"not_read: {WHY['not_read']}{ENDINGS['not_restored']}")
        await d.close()
    run(go())


@pytest.mark.parametrize("word", ["Pending", "PENDING", "pending ", "retrying", "", PC_WORDS, ["pending"], True, 1, {"pending": 1}, None],
                         ids=["case", "upper", "space", "another", "empty", "pc_words", "list", "true", "number", "object", "null"])
def test_a_retry_word_that_is_not_listed_is_dropped(env, caplog, word):
    caplog.set_level(logging.INFO)

    async def go():
        d, _, sid, _pc = await opened(env)
        d.paste_result = {"clipboard": "not_restored", "clipboard_retry": word}
        r = await pasted(env, sid)
        assert not r["isError"], r["text"]
        assert r["data"] == {"ok": True, "length": len(TEXT), "clipboard": "not_restored", "clipboard_note": NOTE}
        got = await steps(env, sid, [paste_()])
        assert got["steps"] == [{"n": 1, "do": "type", "result": "sent", "clipboard": "not_restored", "clipboard_note": NOTE}]
        d.paste_result = {"ok": False, "error": "not_read", "clipboard": "not_restored", "clipboard_retry": word}
        text = f"{WHY['not_read']}{ENDINGS['not_restored']}"
        bad = await pasted(env, sid)
        refused(bad, f"not_read: {text}")
        failed = await steps(env, sid, [paste_()])
        assert failed["steps"][0]["message"] == text
        not_leaked(env, caplog, PC_WORDS, r, got, bad, failed)
        await d.close()
    run(go())


@pytest.mark.parametrize("word", [None, "restored", "changed_by_other"])
def test_a_retry_beside_another_clipboard_word_is_dropped(env, word):
    async def go():
        d, _, sid, _pc = await opened(env)
        beside = {"clipboard_retry": "pending", **({"clipboard": word} if word else {})}
        d.paste_result = dict(beside)
        r = await pasted(env, sid)
        if word:
            assert not r["isError"], r["text"]
            assert r["data"] == {"ok": True, "length": len(TEXT), "clipboard": word}
            got = await steps(env, sid, [paste_()])
            assert got["steps"] == [{"n": 1, "do": "type", "result": "sent", "clipboard": word}]
        else:
            refused(r, UNKNOWN)  # a success that does not say what became of the clipboard
        d.paste_result = {"ok": False, "error": "not_read", **beside}
        text = f"{WHY['not_read']}{ENDINGS[word]}"
        refused(await pasted(env, sid), f"not_read: {text}")
        failed = await steps(env, sid, [paste_()])
        assert failed["steps"][0]["message"] == text and "clipboard_retry" not in failed["steps"][0]
        await d.close()
    run(go())
