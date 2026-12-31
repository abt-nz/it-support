# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""support_type with check=true: it types only when the keyboard focus is in the field clicked last, and says whether that field then
holds exactly the text. The text and the field's value are in no command, answer, journal line or log; the slow hash of the text leaves
only after the run before typing said `field`."""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import time

import pytest

pytest.importorskip("PIL")

from conftest import OP_BOB, run  # noqa: E402
from field_helpers import IDENT, SILENT, FieldPC, answer, presses, typed  # noqa: E402
from it_support import app as srv  # noqa: E402
from it_support import mcp_tools, uia  # noqa: E402
from it_support.journal import JournalError  # noqa: E402
from screen_helpers import payload, raw, revoke_access, sent  # noqa: E402
from test_journal_format import details, env_lines  # noqa: E402
from test_tools import session  # noqa: E402

TEXT = "sample text one"
SECRET = "Zq7 pineapple 42"
PREFIX = "Tool Access Error: "


async def opened(env, **dkw):
    d, pc_id, sid = await session(env, **dkw)
    return d, pc_id, sid, FieldPC(d)


async def click(env, d, sid, x=100, y=50, **more) -> None:
    """A click that the PC has got: the call returns once it is sent, so a mark taken then would come before its frame."""
    def ups() -> int:
        return sum(1 for e in d.inputs if e["k"] == "up")

    had = ups()
    r = await env.tool("support_click", {"session_id": sid, "x": x, "y": y, **more})
    assert not r["isError"], r["text"]
    await d.wait_for(lambda: ups() > had, 5)


async def checked(env, sid, text=TEXT, **more) -> dict:
    return await env.tool("support_type", {"session_id": sid, "text": text, "check": True, **more})


async def arrived(d, texts) -> None:
    await d.wait_for(lambda: typed(d) == texts, 5)


async def nothing_typed(env, d, sid) -> None:
    """The frames are ordered: a text of an earlier call would be at the PC before the key of this one."""
    r = await env.tool("support_keys", {"session_id": sid, "keys": "f9"})
    assert not r["isError"], r["text"]
    await d.wait_for(lambda: presses(d, "F9") == 1, 5)
    assert typed(d) == []


# ------------------------------------------------------------------ the schema and the limits

def test_the_arguments_of_support_type():
    tool = next(t for t in mcp_tools.TOOLS if t["name"] == "support_type")
    props = tool["inputSchema"]["properties"]
    assert props["check"]["type"] == "boolean" and props["check"].get("default") in (False, None)
    for key in ("name", "automation_id"):
        assert (props[key]["type"], props[key]["maxLength"]) == ("string", 100)
    assert set(tool["inputSchema"]["required"]) == {"session_id", "text"}
    assert "focus_elsewhere" in tool["description"] and "never" in tool["description"]
    assert ("focus=not_checked: the app does not report its fields. A keyboard layout switcher on the PC can change typed text: "
            "use check=true when it matters. value=no: look, clear, type again. ") in tool["description"]
    for t in mcp_tools.TOOLS:
        if t["name"] in ("support_click", "support_keys", "support_scroll"):
            assert len(t["description"]) < 2048, t["name"]
        if t["name"] in ("support_type", "support_steps"):
            assert "salted hash of the text reaches a command line" in t["description"] and "pass check=false" in t["description"]
            for said in ("not_a_text_field: ", "click the text field itself", "web grid cell", "note with why=changed"):
                assert said in t["description"], (t["name"], said)
            assert len(t["description"]) < 2048, t["name"]  # some clients cut a longer text
            assert "read_only: the control reports read-only text, nothing typed" in t["description"]
            assert "grid cell use check=false" in t["description"]


def test_the_limits_of_the_check_fit_the_call():
    assert (mcp_tools.CHECK_EXEC_S, mcp_tools.CHECK_CALL_S) == (15, 12.0)
    assert (mcp_tools.CHECK_BEFORE_S, mcp_tools.CHECK_AFTER_S, mcp_tools.CHECK_NEED_S) == (2.0, 2.5, 3.0)
    assert 2 * mcp_tools.CHECK_CALL_S < mcp_tools.CALL_MAX_S == 50.0


# ------------------------------------------------------------------ the two runs around the typing

def test_a_checked_typing_runs_before_types_and_compares(env):
    async def go():
        d, _, sid, pc = await opened(env)
        await click(env, d, sid)
        mark = len(d.received)
        r = await checked(env, sid, name="Amount", automation_id="amt")
        assert not r["isError"], r["text"]
        assert r["data"] == {"ok": True, "length": len(TEXT), "sent": True, "focus": "checked", "value": "yes"}
        assert [m["t"] for m in d.received[mark:] if m["t"] in ("exec", "input")] == ["exec", "input", "exec"]
        assert typed(d) == [TEXT]
        for m in pc.requests:
            assert (m["shell"], m["run_as"], m["timeout_s"]) == ("powershell", "user", mcp_tools.CHECK_EXEC_S) and "ai_action" not in m
        before, after = pc.runs
        assert before["when"] == "before" and (before["x"], before["y"], before["vw"]) == (100, 50, 640)
        assert (before["name"], before["automation_id"], before["wait"]) == ("Amount", "amt", mcp_tools.CHECK_BEFORE_S)
        assert set(before) <= {"op", "when", "x", "y", "vw", "name", "automation_id", "wait"}  # nothing that depends on the text
        assert after["when"] == "after" and after["id"] == IDENT and after["wait"] == mcp_tools.CHECK_AFTER_S
        assert after["rounds"] == uia.CHECK_ROUNDS and after["spaces"] == uia.CHECK_SPACES
        salt = base64.b64decode(after["salt"], validate=True)
        assert len(salt) == 16 and after["hash"] == uia.slow_hash(TEXT, salt, uia.CHECK_ROUNDS)
        assert set(after) <= {"op", "when", "id", "salt", "rounds", "hash", "spaces", "wait"}
        for command, args in zip(pc.commands, pc.runs):
            assert TEXT not in command and TEXT not in json.dumps(args) and command.endswith(uia.script("check"))
        sha = uia.script_sha256("check")
        assert details(env, "AI_UI") == [
            f"phase=start op=check when=before monitor=0 x=100 y=50 name=Amount automation_id=amt script_sha256={sha}",
            "phase=end op=check when=before result=field exit_code=0",
            f"phase=start op=check when=after script_sha256={sha}",
            "phase=end op=check when=after result=yes exit_code=0",
        ]
        assert details(env, "AI_TYPE") == [f"length={len(TEXT)} focus=checked"]
        order = [ln.split(" | ")[3] for ln in env_lines(env) if " | AI_" in ln]
        assert order == ["AI_CLICK", "AI_UI", "AI_UI", "AI_TYPE", "AI_UI", "AI_UI"]
        await d.close()
    run(go())


def test_a_label_in_the_journal_cannot_pass_for_another_field(env):
    async def go():
        d, _, sid, _pc = await opened(env)
        await click(env, d, sid)
        r = await checked(env, sid, name='x" script_sha256="0', automation_id="a b")
        assert not r["isError"], r["text"]
        assert ' name="x"" script_sha256=""0" automation_id="a b" script_sha256=' in details(env, "AI_UI")[0]
        await d.close()
    run(go())


def test_every_typing_step_has_its_own_salt(env):
    async def go():
        d, _, sid, pc = await opened(env)
        for _ in range(2):
            await click(env, d, sid)
            assert (await checked(env, sid))["data"]["value"] == "yes"
        first, second = [a for a in pc.runs if a["when"] == "after"]
        assert first["salt"] != second["salt"] and first["hash"] != second["hash"]
        await d.close()
    run(go())


def test_a_field_that_held_something_answers_no(env):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.held = "old "
        await click(env, d, sid)
        r = await checked(env, sid, "new")
        assert r["data"] == {"ok": True, "length": 3, "sent": True, "focus": "checked", "value": "no"}
        assert details(env, "AI_UI")[-1] == "phase=end op=check when=after result=no exit_code=0"
        await d.close()
    run(go())


def test_spaces_are_ignored_by_the_comparison(env):
    async def go():
        d, _, sid, pc = await opened(env)
        await click(env, d, sid)
        r = await checked(env, sid, "1234 5678")
        args = pc.runs[-1]
        assert args["hash"] == uia.slow_hash("12345678", base64.b64decode(args["salt"]), args["rounds"])
        assert r["data"]["value"] == "yes"
        await d.close()
    run(go())


def test_the_text_and_the_value_are_nowhere(env, caplog, capsys):
    caplog.set_level(logging.DEBUG, logger="support")
    held = "OTHER-VALUE-OF-THE-FIELD"
    extra = {"value": held, "name": held}

    async def go():
        d, _, sid, pc = await opened(env)
        pc.held = held
        pc.before = {**answer("field", IDENT, stderr=held, more=extra)}
        pc.after = {**answer("no", stderr=held, more=extra)}
        pc.after["stdout"] = held + "\n" + pc.after["stdout"] + held + "\n"
        await click(env, d, sid)
        res = await raw(env, "support_type", {"session_id": sid, "text": SECRET, "check": True})
        assert payload(res)["value"] == "no"
        after = pc.runs[-1]
        answered, journal = json.dumps(res), env.journal()
        out = capsys.readouterr()
        logs = caplog.text + out.out + out.err
        for secret in (SECRET, "pineapple", held):
            assert secret not in answered and secret not in journal and secret not in logs
            assert all(secret not in c for c in pc.commands) and all(secret not in json.dumps(a) for a in pc.runs)
        for hidden in (after["hash"], after["salt"], IDENT):  # of the two runs only; never shown
            assert hidden not in answered and hidden not in journal and hidden not in logs
        await d.close()
    run(go())


# ------------------------------------------------------------------ before typing: refused, nothing typed

@pytest.mark.parametrize("code, said", [("elsewhere", "focus_elsewhere"), ("wrong_field", "wrong_field"), ("read_only", "read_only"),
                                        ("not_a_text_field", "not_a_text_field")])
def test_a_focus_that_is_not_the_field_types_nothing(env, code, said):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.before = code
        await click(env, d, sid)
        r = await checked(env, sid, name="Amount")
        assert r["isError"] and r["text"].startswith(f"{PREFIX}{said}: ") and "nothing was typed" in r["text"], r["text"]
        if code == "elsewhere":
            assert "empty spot" in r["text"]  # Firefox, first time after its start
        if code == "read_only":
            assert "type without check (check=false)" in r["text"], r["text"]  # the way out
        if code == "not_a_text_field":
            # the focus is at the clicked point, so the same click again cannot help
            assert "the text field itself" in r["text"] and "check=false" in r["text"] and "again" not in r["text"], r["text"]
        assert [a["when"] for a in pc.runs] == ["before"] and "hash" not in pc.runs[0]
        assert details(env, "AI_TYPE") == []
        assert details(env, "AI_UI")[-1] == f"phase=end op=check when=before result={code} exit_code=0"
        await nothing_typed(env, d, sid)
        await d.close()
    run(go())


@pytest.mark.parametrize("plan", [SILENT, {"ok": False, "error": "timeout"}, {"ok": False, "error": "helper_failed"}],
                         ids=["silent", "pc_timeout", "pc_error"])
def test_a_check_that_the_pc_does_not_finish_types_nothing(env, monkeypatch, plan):
    monkeypatch.setattr(mcp_tools, "CHECK_CALL_S", 0.5)

    async def go():
        d, _, sid, pc = await opened(env)
        pc.before = plan
        await click(env, d, sid)
        r = await checked(env, sid)
        assert r["isError"] and r["text"].startswith(f"{PREFIX}check_failed: ") and "nothing was typed" in r["text"], r["text"]
        assert details(env, "AI_TYPE") == []
        await nothing_typed(env, d, sid)
        await d.close()
    run(go())


def test_a_pc_that_goes_offline_before_typing_is_an_error(env):
    async def go():
        d, _, sid, pc = await opened(env)

        async def drop():
            await d.ws.close()
        pc.on["before"] = drop
        pc.before = SILENT
        await click(env, d, sid)
        r = await checked(env, sid)
        assert r["isError"] and any(c in r["text"] for c in ("offline", "check_failed", "session_ended", "not_active")), r["text"]
        assert typed(d) == [] and details(env, "AI_TYPE") == []
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["abort", "revoked", "left"])
def test_access_that_ends_during_the_check_types_nothing(env, monkeypatch, how):
    async def go():
        d, pc_id, sid, pc = await opened(env)
        if how == "left":
            r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "tool tests", "kind": "ai"}, user=OP_BOB)
            assert not r["isError"] and r["data"]["session_id"] == sid, r["text"]
        await click(env, d, sid)

        async def end():
            if how == "abort":
                await d.end_session("client_abort")
            elif how == "revoked":
                revoke_access(env, monkeypatch)
            else:
                assert not (await env.tool("support_session_close", {"session_id": sid}))["isError"]
        pc.on["before"] = end
        r = await checked(env, sid)
        codes = {"abort": ("session_ended", "not_active", "check_failed"), "revoked": ("access_ended",), "left": ("not_a_participant",)}
        assert r["isError"] and any(c in r["text"] for c in codes[how]), r["text"]
        await asyncio.sleep(0.3)
        assert typed(d) == [] and [a["when"] for a in pc.runs] == ["before"]
        await d.close()
    run(go())


def test_a_journal_that_cannot_be_written_stops_before_the_check(env, monkeypatch):
    async def go():
        d, _, sid, pc = await opened(env)
        await click(env, d, sid)
        real = env.relay.journal.append

        def append(pc_name, pc_id, session_id, operator, event, detail="", **kw):
            if event == "AI_UI":
                raise JournalError("disk full")
            return real(pc_name, pc_id, session_id, operator, event, detail, **kw)
        monkeypatch.setattr(env.relay.journal, "append", append)
        r = await checked(env, sid)
        assert r["isError"] and "journal_failed" in r["text"], r["text"]
        await d.wait_for(lambda: env.relay.sessions.get(sid).state == "ended", 5)
        assert pc.runs == [] and typed(d) == []
        await d.close()
    run(go())


def test_a_blank_text_is_refused_as_without_check(env):
    async def go():
        d, _, sid, pc = await opened(env)
        await click(env, d, sid)
        r = await checked(env, sid, " \t\n ")
        assert r["isError"] and "text is required" in r["text"] and pc.runs == [], r["text"]
        await nothing_typed(env, d, sid)
        await d.close()
    run(go())


# ------------------------------------------------------------------ typed, but not checked

_NO_MARKER = {"exit_code": 1, "stdout": "SECRET junk\n", "stderr": "SECRET junk", "truncated": False, "duration_ms": 1}
_CLM = {"exit_code": 1, "stdout": "", "stderr": "    + FullyQualifiedErrorId : MethodInvocationNotSupportedInConstrainedLanguage\r\n",
        "truncated": False, "duration_ms": 1}
NOT_CHECKED = {
    "no_info": ("no_info", "no_info"),
    "unavailable": ("unavailable", "unavailable"),
    "failed": ("failed", "failed"),
    "junk": (_NO_MARKER, "failed"),
    "constrained_language": (_CLM, "unavailable"),
    "hostile_id": (answer("field", "SECRET; calc"), "failed"),
    "code_of_the_other_run": (answer("yes"), "failed"),
}


@pytest.mark.parametrize("case", list(NOT_CHECKED))
def test_an_app_that_does_not_report_its_fields_is_typed_unchecked(env, case):
    plan, why = NOT_CHECKED[case]

    async def go():
        d, _, sid, pc = await opened(env)
        pc.before = plan
        await click(env, d, sid)
        res = await raw(env, "support_type", {"session_id": sid, "text": TEXT, "check": True})
        data = payload(res)
        assert data["ok"] is True and data["sent"] is True and data["length"] == len(TEXT)
        assert (data["focus"], data["why"]) == ("not_checked", why) and data["value"] in ("not_compared", "not_readable"), data
        await arrived(d, [TEXT])
        assert [a["when"] for a in pc.runs] == ["before"] and "hash" not in pc.runs[0]
        assert details(env, "AI_TYPE")[0].startswith(f"length={len(TEXT)} focus=not_checked")
        assert "SECRET" not in json.dumps(res) and "SECRET" not in env.journal()
        await d.close()
    run(go())


def test_the_logon_screen_has_no_script(env):
    async def go():
        d, _, sid, pc = await opened(env)
        await click(env, d, sid)
        env.relay.sessions.get(sid).screen = "logon"
        r = await checked(env, sid)
        assert not r["isError"], r["text"]
        data = r["data"]
        assert (data["focus"], data["why"], data["sent"]) == ("not_checked", "logon_screen", True)
        await arrived(d, [TEXT])
        assert pc.runs == []
        await d.close()
    run(go())


@pytest.mark.parametrize("code", ["password", "password_unknown"])
def test_a_password_field_gets_no_hash_and_no_second_run(env, code):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.before = code
        await click(env, d, sid)
        r = await checked(env, sid, SECRET)
        assert not r["isError"], r["text"]
        assert r["data"] == {"ok": True, "length": len(SECRET), "sent": True, "focus": "checked", "value": "not_readable", "why": code}
        await arrived(d, [SECRET])
        assert [a["when"] for a in pc.runs] == ["before"] and "hash" not in pc.runs[0] and "salt" not in pc.runs[0]
        assert details(env, "AI_TYPE")[0].startswith(f"length={len(SECRET)} focus=checked")
        assert SECRET not in env.journal() and SECRET not in pc.commands[0]
        await d.close()
    run(go())


# ------------------------------------------------------------------ after typing: every failure is a field of the answer

@pytest.mark.parametrize("code, why", [("changed", "changed"), ("elsewhere", "changed"), ("password", "password"),
                                       ("password_unknown", "password_unknown"), ("no_value", "no_value"), ("no_info", "no_info"),
                                       ("unavailable", "unavailable"), ("failed", "failed")])
def test_a_field_that_cannot_be_compared(env, code, why):
    async def go():
        d, _, sid, pc = await opened(env)
        pc.after = code
        await click(env, d, sid)
        r = await checked(env, sid)
        assert not r["isError"], r["text"]
        expected = {"ok": True, "length": len(TEXT), "sent": True, "focus": "checked", "value": "not_readable", "why": why}
        if why == "changed":  # the focus left the field: the answer says that a part of the text may be elsewhere
            expected["note"] = mcp_tools._FOCUS_LEFT
            assert "a part of it may be elsewhere" in r["data"]["note"] and "Look at the screen" in r["data"]["note"], r["data"]
        assert r["data"] == expected
        await arrived(d, [TEXT])
        await d.close()
    run(go())


@pytest.mark.parametrize("plan, why", [(SILENT, "timeout"), ({"ok": False, "error": "helper_failed"}, "pc_error"),
                                       (_NO_MARKER, "failed")], ids=["silent", "pc_error", "junk"])
def test_a_second_run_that_fails_is_no_error_of_the_typing(env, monkeypatch, plan, why):
    monkeypatch.setattr(mcp_tools, "CHECK_CALL_S", 0.5)

    async def go():
        d, _, sid, pc = await opened(env)
        pc.after = plan
        await click(env, d, sid)
        res = await raw(env, "support_type", {"session_id": sid, "text": TEXT, "check": True})
        data = payload(res)
        assert (data["sent"], data["focus"], data["value"], data["why"]) == (True, "checked", "not_readable", why), data
        assert "note" not in data, data
        assert "SECRET" not in json.dumps(res)
        await arrived(d, [TEXT])
        await d.close()
    run(go())


@pytest.mark.parametrize("how, codes", [("offline", ("pc_offline", "session_ended")), ("abort", ("session_ended",))])
def test_a_pc_or_session_lost_after_the_typing_keeps_sent(env, monkeypatch, how, codes):
    monkeypatch.setattr(mcp_tools, "CHECK_CALL_S", 3.0)

    async def go():
        d, _, sid, pc = await opened(env)

        async def lose():
            if how == "offline":
                await d.ws.close()
            else:
                await d.end_session("client_abort")
        pc.on["after"] = lose
        pc.after = SILENT if how == "offline" else None  # after an abort the PC's answer still comes: the recheck refuses it
        await click(env, d, sid)
        r = await checked(env, sid)
        assert not r["isError"], r["text"]
        data = r["data"]
        assert data["sent"] is True and data["value"] == "not_readable" and data["why"] in codes, data
        await d.close()
    run(go())


@pytest.mark.parametrize("phase", ["before", "after"])
def test_a_hanging_pc_does_not_hold_the_call_past_its_budget(env, monkeypatch, phase):
    async def go():
        d, _, sid, pc = await opened(env)
        setattr(pc, phase, SILENT)
        await click(env, d, sid)
        monkeypatch.setattr(mcp_tools, "CALL_MAX_S", 4.0)  # CHECK_CALL_S stays 12 s
        start = time.monotonic()
        r = await checked(env, sid)
        assert time.monotonic() - start < 11
        if phase == "before":
            assert r["isError"] and "check_failed" in r["text"] and typed(d) == [], r["text"]
        else:
            assert not r["isError"] and (r["data"]["sent"], r["data"]["why"]) == (True, "timeout"), r["text"]
        await d.close()
    run(go())


def test_a_look_comes_after_the_comparison(env):
    async def go():
        d, _, sid, pc = await opened(env)
        await click(env, d, sid)
        mark = len(d.received)
        res = await raw(env, "support_type", {"session_id": sid, "text": TEXT, "check": True, "look": {"mode": "image", "delay_ms": 0}})
        data = payload(res)
        assert data["value"] == "yes" and data["look"]["ok"] is True and len(res["content"]) == 2
        assert [m["t"] for m in d.received[mark:] if m["t"] in ("exec", "input", "screenshot")] == ["exec", "input", "exec", "screenshot"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ without check

@pytest.mark.parametrize("more", [{}, {"check": False}], ids=["absent", "false"])
def test_without_check_the_answer_is_byte_for_byte_as_before(env, more):
    async def go():
        d, _, sid, pc = await opened(env)
        res = await raw(env, "support_type", {"session_id": sid, "text": "hello", **more})
        assert res["isError"] is False and len(res["content"]) == 1
        assert res["content"][0] == srv._mcp_text({"ok": True, "length": 5})["content"][0]
        await arrived(d, ["hello"])
        assert pc.runs == [] and not sent(d, "exec") and details(env, "AI_TYPE") == ["length=5"]
        await d.close()
    run(go())


@pytest.mark.parametrize("args", [{"name": "Amount"}, {"automation_id": "amt"}, {"name": "Amount", "check": False}])
def test_a_field_name_needs_check(env, args):
    async def go():
        d, _, sid, pc = await opened(env)
        await click(env, d, sid)
        r = await env.tool("support_type", {"session_id": sid, "text": "a", **args})
        assert r["isError"] and "bad_request: " in r["text"] and "need check=true" in r["text"], r["text"]
        assert pc.runs == [] and details(env, "AI_TYPE") == []
        await nothing_typed(env, d, sid)
        await d.close()
    run(go())


# ------------------------------------------------------------------ the point: the last left click of this ai place

def no_click(r) -> None:
    assert r["isError"] and r["text"].startswith(f"{PREFIX}no_click: ") and "nothing was typed" in r["text"], r["text"]


def test_check_needs_a_left_click_of_the_same_place(env):
    async def go():
        d, pc_id, sid, pc = await opened(env)
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "tool tests", "kind": "ai"}, user=OP_BOB)
        assert not r["isError"] and r["data"]["session_id"] == sid, r["text"]

        async def bob(tool, **args):
            r = await env.tool(tool, {"session_id": sid, **args}, user=OP_BOB)
            assert not r["isError"], r["text"]
        no_click(await checked(env, sid))
        await bob("support_click", x=30, y=40)
        no_click(await checked(env, sid))  # the other place's click is not this one's
        assert pc.runs == [] and typed(d) == []

        async def point():
            del pc.runs[:]
            assert (await checked(env, sid))["data"]["value"] == "yes"
            return pc.runs[0]["x"], pc.runs[0]["y"]
        await click(env, d, sid, 10, 20)
        await bob("support_click", x=70, y=80)
        assert await point() == (10, 20)
        for button in ("right", "middle"):
            await click(env, d, sid, 11, 21)
            await click(env, d, sid, 12, 22, button=button)
            no_click(await checked(env, sid))
        await click(env, d, sid, 13, 23, double=True)
        assert await point() == (13, 23)
        del pc.runs[:]
        await bob("support_type", text="b", check=True)
        assert (pc.runs[0]["x"], pc.runs[0]["y"]) == (70, 80)
        await d.close()
    run(go())


@pytest.mark.parametrize("second_x, x", [(640, 650), (-800, -790)], ids=["right_of_the_first", "left_of_the_first"])
def test_the_point_is_given_in_virtual_desktop_pixels(env, second_x, x):
    monitors = [{"i": 0, "x": 0, "y": 0, "w": 640, "h": 360, "primary": True},
                {"i": 1, "x": second_x, "y": 0, "w": 800, "h": 600, "primary": False}]

    async def go():
        d, _, sid, pc = await opened(env, monitors=monitors)
        await click(env, d, sid, 10, 20, monitor=1)
        r = await checked(env, sid)
        assert not r["isError"], r["text"]
        assert (pc.runs[0]["x"], pc.runs[0]["y"], pc.runs[0]["vw"]) == (x, 20, 1440)
        await d.close()
    run(go())
