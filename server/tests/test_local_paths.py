# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Listing and download accept only a local path with a drive letter (PROTOCOL.md "Local paths"): the rule's table, the two tools and
the viewer's download against the fake PC, and the listing's round trip with odd file names."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from conftest import OP_ALICE, OP_BOB, new_daemon, run
from it_support import localpath, sessions, viewer_ws
from it_support.journal import quote_value
from test_journal_format import details, upload, written
from test_multi_operator import open_as, sess, until
from test_tool_hints import READ_ONLY, hints, listed
from test_tools import session, tmp_slot
from test_viewer_files import errors, watching

TABLE = json.loads((Path(__file__).parent / "vectors" / "local_paths_v1.json").read_text(encoding="utf-8"))
# What goes through the tools and the viewer; the whole table is the rule's own test.
REFUSED = ["\\\\server\\share\\f.txt", "//server/share", "\\\\?\\C:\\x", "\\\\.\\C:\\x", "\\??\\C:\\x", "C:x", "/etc/hosts",
           "C:\\a\\NUL.txt", "C:\\com1 \\x", "C:\\LPT¹"]


@pytest.fixture()
def env(env_factory):
    """A session of these tests may stay without a screen stream for as long as a test takes."""
    return env_factory(settings={"stream_start_s": 60.0})


def sent(d, frame: str) -> list[str]:
    """The paths of the frames of this kind that reached the PC."""
    return [m["path"] for m in d.received if m["t"] == frame]


def refusal_lines(path: str, *via: str) -> list[str]:
    """The two journal lines of a refused listing or download."""
    return [" ".join([f"path={quote_value(path)}", *via]), f"path={quote_value(path)} result=error error={quote_value(localpath.REFUSAL)}"]


def tmp_files(env) -> list[Path]:
    return [p for p in (env.root / "storage" / "tmp").rglob("*") if p.is_file()]


def transfer_files(env) -> list[Path]:
    return list((env.settings.data_dir / "transfers").glob("*"))


# ------------------------------------------------------------------ the rule

@pytest.mark.parametrize("path", TABLE["local"], ids=ascii)
def test_a_local_path(path):
    assert localpath.is_local(path) is True


@pytest.mark.parametrize("path", TABLE["refused"], ids=ascii)
def test_a_refused_path(path):
    assert localpath.is_local(path) is False


def test_the_reason_and_the_refusal_name_the_rule():
    assert localpath.REASON == "path_not_local"
    assert localpath.REFUSAL.startswith("path_not_local: give a local path with a drive letter, such as C:\\folder\\file")


# ------------------------------------------------------------------ the tools

@pytest.mark.parametrize("tool, frame, event, via", [
    ("support_file_list", "file_list", "FILE_LIST", ()),
    ("support_file_pull", "file_get", "FILE_GET", ("via=agent",)),
], ids=["list", "pull"])
def test_a_tool_refuses_a_path_that_is_not_local(env, tool, frame, event, via):
    async def go():
        d, _, sid = await session(env)
        want = []
        for path in [*REFUSED, " C:\\x"]:  # a tool sends the string as it is given: a leading space is not dropped
            r = await env.tool(tool, {"session_id": sid, "path": path})
            assert r["isError"] and localpath.REFUSAL in r["text"], (path, r["text"])
            want += refusal_lines(path, *via)
        assert await written(env, event, len(want)) == want
        assert not tmp_files(env)
        r = await env.tool(tool, {"session_id": sid, "path": "C:\\data\\report.txt"})
        assert not r["isError"], r["text"]
        assert sent(d, frame) == ["C:\\data\\report.txt"]  # none of the refused ones: the tunnel is ordered
        await d.close()
    run(go())


@pytest.mark.parametrize("tool, frame", [("support_file_list", "file_list"), ("support_file_pull", "file_get")], ids=["list", "pull"])
def test_a_tool_sends_a_local_path_unchanged(env, tool, frame):
    async def go():
        d, _, sid = await session(env)
        for path in TABLE["local"]:
            d.files[path] = b"x"
            r = await env.tool(tool, {"session_id": sid, "path": path})
            assert not r["isError"], (path, r["text"])
        assert sent(d, frame) == TABLE["local"]
        await d.close()
    run(go())


@pytest.mark.parametrize("tool", ["support_file_list", "support_file_pull"])
def test_a_manual_place_is_refused_before_the_path_is_looked_at(env, tool):
    async def go():
        d, _, sid = await session(env, kind="manual")
        r = await env.tool(tool, {"session_id": sid, "path": "\\\\server\\share"})
        assert r["isError"] and "manual_session" in r["text"] and "path_not_local" not in r["text"], r["text"]
        assert details(env, "FILE_LIST") == [] and details(env, "FILE_GET") == []
        assert not sent(d, "file_list") and not sent(d, "file_get")
        await d.close()
    run(go())


def test_a_place_that_is_not_active_is_refused_before_the_path_is_looked_at(env):
    async def go():
        d, pc_id = await new_daemon(env, join_consent="timeout")  # the PC user never answers the join prompt
        await d.connect()
        a = await open_as(env, OP_ALICE, pc_id)
        sid = a["data"]["session_id"]
        pending = asyncio.create_task(open_as(env, OP_BOB, pc_id, kind="ai"))
        await until(lambda: d.joins)
        assert [p.state for p in sess(env, sid).live_participants()] == ["active", "joining"]
        for tool in ("support_file_list", "support_file_pull"):
            r = await env.tool(tool, {"session_id": sid, "path": "\\\\server\\share"}, user=OP_BOB)
            assert r["isError"] and "not_active" in r["text"] and "path_not_local" not in r["text"], (tool, r["text"])
        assert details(env, "FILE_LIST") == [] and details(env, "FILE_GET") == []
        assert not sent(d, "file_list") and not sent(d, "file_get")
        await pending
        await d.close()
    run(go())


@pytest.mark.parametrize("require_consent", [False, True], ids=["consent-off", "consent-on"])
def test_the_tool_texts_name_the_rule_and_the_hints_stay(require_consent):
    tools = listed(require_consent)
    for name in ("support_file_list", "support_file_pull"):
        assert "local path with a drive letter" in tools[name]["description"], name
        assert tools[name]["inputSchema"]["properties"]["path"]["description"] == "Local path with a drive letter", name
        assert hints(tools[name]) == READ_ONLY, name


def test_uploads_take_a_network_path_as_before(env):
    async def go():
        d, _, sid = await session(env)
        (tmp_slot(env) / "in.bin").write_bytes(b"abc")
        r = await env.tool("support_file_push", {"session_id": sid, "file_path": f"storage/tmp/{OP_ALICE}/in.bin",
                                                 "dest_path": "\\\\server\\share\\in.bin"})
        assert not r["isError"], r["text"]
        assert sent(d, "file_put") == ["\\\\server\\share\\in.bin"]
        await d.close()
    run(go())


def test_an_upload_of_the_viewer_takes_a_network_folder_as_before(env):
    async def go():
        d, _, v, _p = await watching(env)
        await upload(d, v, "\\\\server\\share")
        assert sent(d, "file_put") == ["\\\\server\\share\\a.bin"]
        assert v.of("file_done")[-1]["ok"] is True
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ the viewer's download

def test_the_viewer_download_refuses_a_path_that_is_not_local_and_takes_no_slot(env):
    paths = REFUSED
    assert len(paths) > viewer_ws.MAX_DOWNLOADS_PER_SESSION  # a slot that stayed taken would show

    async def go():
        d, _, v, p = await watching(env)
        want = []
        for n, path in enumerate(paths, 1):
            await v.send({"t": "file_get", "path": path})
            await v.wait(lambda: len(errors(v, "file_get")) == n, 10)
            want += refusal_lines(path, "via=viewer")
        assert errors(v, "file_get") == ["path_not_local"] * len(paths)
        assert await written(env, "FILE_GET", len(want)) == want
        assert p.pulling == 0 and not p.downloads
        assert not transfer_files(env) and not v.of("file_ready")
        await v.send({"t": "file_get", "path": "C:\\data\\report.txt"})
        await v.wait(lambda: v.of("file_ready"), 10)
        assert sent(d, "file_get") == ["C:\\data\\report.txt"]
        await v.ws.close()
        await d.close()
    run(go())


def test_the_viewer_download_judges_the_path_it_sends(env):
    """The viewer's path is stripped first: the stripped string is what is judged, journaled and sent."""
    async def go():
        d, _, v, _p = await watching(env)
        await v.send({"t": "file_get", "path": "  \\\\server\\share\\f  "})
        await v.wait(lambda: errors(v, "file_get"), 10)
        assert await written(env, "FILE_GET", 2) == refusal_lines("\\\\server\\share\\f", "via=viewer")
        await v.send({"t": "file_get", "path": "  C:\\data\\report.txt  "})
        await v.wait(lambda: v.of("file_ready"), 10)
        assert sent(d, "file_get") == ["C:\\data\\report.txt"]
        await v.ws.close()
        await d.close()
    run(go())


def test_the_viewer_download_of_a_session_that_is_not_active_says_so_first(env, monkeypatch):
    def not_active(self, who=None):
        raise sessions.SessionError("not_active", "the session is not active")

    async def go():
        d, _, v, p = await watching(env)
        monkeypatch.setattr(sessions.Session, "require_active", not_active)
        await v.send({"t": "file_get", "path": "\\\\server\\share"})
        await v.wait(lambda: errors(v, "file_get"), 10)
        assert errors(v, "file_get") == ["the session is not active"]
        assert await written(env, "FILE_GET", 2) == [
            "path=\\\\server\\share via=viewer", 'path=\\\\server\\share result=error error="the session is not active"']
        assert p.pulling == 0 and not sent(d, "file_get")
        monkeypatch.undo()
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ a listing and its names

def go_json(obj) -> str:
    """JSON as the agent's Go encoder writes it: raw UTF-8, with < > & U+2028 U+2029 and U+FFFD (a byte that was not UTF-8) escaped."""
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    for ch in "<>&\u2028\u2029\ufffd":
        text = text.replace(ch, f"\\u{ord(ch):04x}")
    return text


def answer_lists_with(d, entries: list[dict]) -> None:
    original = d._res

    async def res(req, ok=True, **fields):
        if req["t"] == "file_list":
            await d.ws.send(go_json({"t": "res", "id": req["id"], "ok": True, "entries": entries}))
        else:
            await original(req, ok, **fields)
    d._res = res


def test_a_listing_and_its_odd_names_reach_the_agent_unchanged(env):
    names = ["report \U0001F4C4.txt", "a<b>&c.txt", "C:\\udata", "line\u2028\u2029end", "bad\ufffdname"]
    entries = [{"name": "sub", "dir": True, "size": 0, "mtime": 1700000001},
               *({"name": n, "dir": False, "size": 1, "mtime": 1700000000} for n in names)]
    path = "C:\\data\\uD8 folder"

    async def go():
        d, _, sid = await session(env)
        answer_lists_with(d, entries)
        r = await env.tool("support_file_list", {"session_id": sid, "path": path})
        assert not r["isError"], r["text"]
        data = r["data"]
        assert data["path"] == path and data["count"] == len(entries) and sent(d, "file_list") == [path]
        assert data["listing_columns"] == "type(d|f)\tsize\tmtime\tname" and "<untrusted:support" in data["listing"]
        assert "d\t0\t1700000001\tsub\n" in data["listing"]
        for name in names:
            assert f"f\t1\t1700000000\t{name}" in data["listing"], ascii(name)
        assert await written(env, "FILE_LIST") == [f"path={quote_value(path)}"]
        await d.close()
    run(go())
