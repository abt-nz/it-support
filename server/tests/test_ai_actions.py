# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The field `ai_action` of the relay's requests (PROTOCOL.md "AI actions", feature `ai_actions`): every tool for an AI place only has a
code, one call names its action once, and nothing of what the tool was given is in it."""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import uuid
from pathlib import Path

from conftest import OP_ALICE, OP_BOB, new_daemon, run
from fake_daemon import DEFAULT_FEATURES
from it_support import ai_actions, frames, mcp_tools
from test_multi_operator import open_as
from test_quick import launch, live_session, qenv  # noqa: F401  (qenv: fixture)
from test_tools import session, tmp_slot
from test_viewer import attach, open_session, ticket_of

VECTORS = json.loads((Path(__file__).parent / "vectors" / "ai_actions_v1.json").read_text(encoding="utf-8"))
OLD_FEATURES = [*DEFAULT_FEATURES, "indicator_place"]  # what the calls below need of the PC, without the actions
FEATURES = [*OLD_FEATURES, VECTORS["feature"]]
LONG = "quarterly-report-for-the-accounting-department-2026.xlsx"


async def ai_session(env, **dkw):
    """An AI session on a PC with the feature: (daemon, pc_id, session_id, the AI place's participant id)."""
    dkw.setdefault("features", FEATURES)
    d, pc_id, sid = await session(env, "ai", **dkw)
    return d, pc_id, sid, d.starts[0]["participant_id"]


def carried(d, mark: int = 0) -> list[dict]:
    return [m for m in d.received[mark:] if "ai_action" in m]


async def one_action(env, d, sid: str, tool: str, args: dict, frame: str, user: str = OP_ALICE):
    """Call a tool; exactly one message of the call carries an action, and it is the ``frame`` request. Returns (answer, action)."""
    mark = len(d.received)
    r = await env.tool(tool, {"session_id": sid, **args} if sid else args, user=user)
    await d.wait_for(lambda: any(m["t"] == frame for m in d.received[mark:]), 5)
    await asyncio.sleep(0.15)  # whatever else the call sends
    got = carried(d, mark)
    assert [m["t"] for m in got] == [frame], (tool, r["text"], [m["t"] for m in d.received[mark:]], got)
    return r, got[0]["ai_action"]


def source(env, name: str, data: bytes = b"payload") -> str:
    (tmp_slot(env) / name).write_bytes(data)
    return f"storage/tmp/{OP_ALICE}/{name}"


def every_tool(env) -> list[tuple[str, dict, str, str]]:
    """(tool, arguments, the request that carries the action, its code); the background command and its kill are apart."""
    src = source(env, "in.bin")
    return [
        ("support_exec", {"command": "echo SECRET-CMD"}, "exec", "run_command"),
        ("support_screenshot", {}, "screenshot", "screenshot"),
        ("support_find_text", {"query": "SECRETQUERY"}, "screenshot", "find_text"),
        ("support_read_text", {}, "screenshot", "read_text"),
        ("support_ui_find", {}, "exec", "list_windows"),
        ("support_ui_find", {"window": "SECRETWINDOW", "name": "SECRETNAME", "automation_id": "SECRETID"}, "exec", "find_control"),
        ("support_ui_act", {"window": "SECRETWINDOW", "name": "SECRETNAME", "automation_id": "SECRETID", "action": "invoke"}, "exec",
         "use_control"),
        ("support_click", {"x": 10, "y": 11}, "input", "click"),
        ("support_type", {"text": "SECRET-TYPED"}, "input", "type_text"),
        ("support_keys", {"keys": "ctrl+shift+f9"}, "input", "press_keys"),
        ("support_scroll", {"x": 10, "y": 11, "dy": -3}, "input", "scroll"),
        ("support_steps", {"steps": [{"do": "keys", "keys": "ctrl+shift+f9"}]}, "input", "press_keys"),  # one step: one action
        ("support_indicator_place", {"corner": "top_left"}, "indicator_place", "move_indicator"),
        ("support_file_list", {"path": "C:\\SECRETFOLDER"}, "file_list", "list_files"),
        ("support_file_push", {"file_path": src, "dest_path": "C:\\SECRETFOLDER\\in.bin"}, "file_put", "send_file"),
        ("support_file_pull", {"path": "C:\\SECRETFOLDER\\report.txt"}, "file_get", "get_file"),
        ("support_clipboard_get", {}, "clip_get", "read_clipboard"),
        ("support_clipboard_set", {"text": "SECRETCLIP"}, "clip_set", "write_clipboard"),
    ]


def test_every_tool_for_an_ai_place_has_its_codes():
    found = set(re.findall(r'_ai_only\(c\.who, "(support_\w+)"\)', Path(mcp_tools.__file__).read_text(encoding="utf-8")))
    assert found == set(ai_actions.TOOL_CODES) == set(VECTORS["tools"])
    for tool, codes in VECTORS["tools"].items():
        assert sorted(ai_actions.TOOL_CODES[tool]) == sorted(codes), tool
    codes = {c for v in ai_actions.TOOL_CODES.values() for c in v}  # support_steps repeats the codes of the single tools
    assert sorted(codes) == sorted(VECTORS["codes"]) and all(re.fullmatch(r"[a-z][a-z_]{0,31}", c) for c in codes)
    assert ai_actions.FEATURE == VECTORS["feature"]


def test_one_action_for_each_call_and_nothing_of_the_arguments_in_it(env):
    async def go():
        d, pc_id, sid, pid = await ai_session(env)
        d.files["C:\\SECRETFOLDER\\report.txt"] = b"r"
        calls = every_tool(env)
        assert {c[0] for c in calls} | {"support_job_kill"} == set(VECTORS["tools"])
        seen = []
        for tool, args, frame, code in calls:
            _r, act = await one_action(env, d, sid, tool, args, frame)
            want = {"code": code, "by": pid}
            if code == "send_file":
                want["file"] = "in.bin"
            if code == "get_file":
                want["file"] = "report.txt"
            assert act == want, tool
            seen.append(act)
        d.job_script = {"hold": True}
        r, act = await one_action(env, d, sid, "support_exec", {"command": "echo SECRET-CMD", "background": True}, "job_start")
        assert act == {"code": "run_command", "by": pid}
        _r, kill = await one_action(env, d, "", "support_job_kill", {"job_id": r["data"]["job_id"]}, "job_kill")
        assert kill == {"code": "stop_command", "by": pid}
        text = json.dumps(seen + [act, kill]).replace(pid, "")  # a random id may hold "f9"
        assert "SECRET" not in text and "f9" not in text, text
        await d.close()
    run(go())


def test_the_look_after_an_action_names_nothing(env):
    async def go():
        d, pc_id, sid, pid = await ai_session(env)
        for mode in ("text", "image"):
            look = {"mode": mode, "delay_ms": 0}
            mark = len(d.received)
            _r, act = await one_action(env, d, sid, "support_click", {"x": 1, "y": 2, "look": look}, "input")
            assert act == {"code": "click", "by": pid}
            assert any(m["t"] == "screenshot" for m in d.received[mark:]), mode  # the look was taken, and without an action
        await d.close()
    run(go())


def test_an_upload_names_the_file_once(env):
    async def go():
        d, pc_id, sid, pid = await ai_session(env)
        # the first upload prepares the folder: that command carries the action, the file_put of the same call does not
        _r, act = await one_action(env, d, sid, "support_file_push", {"file_path": source(env, "setup.exe")}, "exec")
        assert act == {"code": "send_file", "by": pid, "file": "setup.exe"} and len(d.folder_execs) == 1
        assert any(m["t"] == "file_put" for m in d.received)
        # the folder is there: the file_put carries it
        r, act = await one_action(env, d, sid, "support_file_push", {"file_path": source(env, "tool2.exe")}, "file_put")
        assert act == {"code": "send_file", "by": pid, "file": "tool2.exe"} and len(d.folder_execs) == 1, r["text"]
        await d.close()
    run(go())


def test_the_file_name_is_cleaned_and_shortened(env):
    async def go():
        d, pc_id, sid, pid = await ai_session(env)
        for path, shown in (("C:\\data\\a\u200b \u201cq\u201d.txt", "a 'q'.txt"), ("C:\\data\\" + LONG, ai_actions.file_name(LONG))):
            d.files[path] = b"x"
            _r, act = await one_action(env, d, sid, "support_file_pull", {"path": path}, "file_get")
            assert act["file"] == shown and len(act["file"]) <= 40, act
        await d.close()
    run(go())


def test_a_kill_by_the_relay_names_nothing(env):
    async def go():
        d, pc_id = await new_daemon(env, features=FEATURES)
        await d.connect()
        sid = (await open_as(env, OP_ALICE, pc_id, kind="manual"))["data"]["session_id"]
        await open_as(env, OP_ALICE, pc_id, kind="ai")
        d.job_script = {"hold": True}
        r = await env.tool("support_exec", {"session_id": sid, "command": "sleep", "background": True})
        assert not r["isError"], r["text"]
        mark = len(d.received)
        c = await env.tool("support_session_close", {"session_id": sid, "kind": "ai", "kill_jobs": True})
        assert not c["isError"] and c["data"]["ended"] is False, c["text"]
        await d.wait_for(lambda: any(m["t"] == "job_kill" for m in d.received[mark:]), 5)
        assert carried(d, mark) == []
        await d.close()
    run(go())


def test_two_ai_places_each_name_their_own(env):
    async def go():
        d, pc_id, sid, alice = await ai_session(env)
        b = await open_as(env, OP_BOB, pc_id, kind="ai")
        assert not b["isError"], b["text"]
        bob = d.joins[0]["participant_id"]
        assert bob != alice
        for user, pid in ((OP_BOB, bob), (OP_ALICE, alice), (OP_BOB, bob)):
            _r, act = await one_action(env, d, sid, "support_clipboard_get", {}, "clip_get", user=user)
            assert act == {"code": "read_clipboard", "by": pid}
        await d.close()
    run(go())


def test_what_a_person_does_through_the_viewer_names_nothing(env):
    async def go():
        d, pc_id, data = await open_session(env, features=FEATURES)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        await v.send({"t": "input", "ev": [{"k": "text", "s": "hi"}]})
        await v.send({"t": "clip_send", "text": "from viewer"})
        await v.send({"t": "clip_fetch"})
        await v.wait(lambda: v.of("clip"))
        tid = str(uuid.uuid4())  # no dest_dir: the Desktop is looked up first
        await v.send({"t": "file_put", "transfer_id": tid, "name": "a.bin", "size": 3, "sha256": hashlib.sha256(b"abc").hexdigest()})
        await d.wait_for(lambda: tid in d.uploads)
        await v.ws.send(frames.encode_chunk(tid, 0, b"abc", True))
        await v.wait(lambda: v.of("file_done"))
        await v.send({"t": "file_get", "path": "C:\\data\\report.txt"})
        await v.wait(lambda: v.of("file_ready"))
        kinds = {m["t"] for m in d.received}
        assert {"input", "clip_set", "clip_get", "exec", "file_put", "file_get"} <= kinds, kinds
        assert carried(d) == []
        await v.ws.close()
        await d.close()
    run(go())


def test_without_the_feature_no_request_has_the_field(env):
    async def go():
        d, pc_id, sid, _pid = await ai_session(env, features=OLD_FEATURES)
        d.files["C:\\SECRETFOLDER\\report.txt"] = b"r"
        for tool, args, frame, _code in every_tool(env):
            mark = len(d.received)
            r = await env.tool(tool, {"session_id": sid, **args})
            await d.wait_for(lambda: any(m["t"] == frame for m in d.received[mark:]), 5)
        await env.tool("support_file_push", {"session_id": sid, "file_path": source(env, "setup.exe")})
        d.job_script = {"hold": True}
        r = await env.tool("support_exec", {"session_id": sid, "command": "sleep", "background": True})
        await env.tool("support_job_kill", {"job_id": r["data"]["job_id"]})
        await asyncio.sleep(0.2)
        assert {"exec", "job_start", "job_kill", "file_put", "input", "indicator_place"} <= {m["t"] for m in d.received}
        assert carried(d) == [] and "features" not in d.welcome
        await d.close()
    run(go())


def test_the_welcome_confirms_what_the_hello_listed(env):
    async def go():
        for extra, want in ((["support_requests", "ai_actions"], ["support_requests", "ai_actions"]),
                            (["ai_actions", "support_requests"], ["support_requests", "ai_actions"]),
                            (["ai_actions"], ["ai_actions"]), (["support_requests"], ["support_requests"]), ([], None)):
            d, _pc_id = await new_daemon(env, features=[*DEFAULT_FEATURES, *extra])
            await d.connect()
            assert d.welcome.get("features") == want and ("features" in d.welcome) is (want is not None), extra
            await d.close()
    run(go())


def test_a_quick_pc_is_never_given_the_feature(qenv):  # noqa: F811
    async def go():
        d, pc_id, _link = await launch(qenv, dkw={"features": [*FEATURES, "support_requests"], "quick": True})
        assert "features" not in d.welcome
        await live_session(qenv, pc_id)
        r = await qenv.tool("support_session_open", {"pc": pc_id, "purpose": "quick check", "kind": "ai"})
        assert not r["isError"], r["text"]
        c = await qenv.tool("support_clipboard_get", {"session_id": r["data"]["session_id"]})
        assert not c["isError"], c["text"]
        assert any(m["t"] == "clip_get" for m in d.received) and carried(d) == []
        await d.close()
    run(go())
