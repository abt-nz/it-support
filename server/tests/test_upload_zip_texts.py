# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Several files on the PC (one zip, unpacked by the one command of the relay), the same file pushed again in a new session, what the
texts of support_exec and of `look` say, and what PROTOCOL.md and CHANGELOG.md say about the hold. The command itself runs in
daemon/core/ops/protected_folder_unpack_windows_test.go."""
from __future__ import annotations

import hashlib
import json
import ntpath
import re
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import run
from it_support import file_links, mcp_tools
from it_support import protected_folder as pf
from test_file_links import link, put
from test_protected_folder import ok_push, put_file
from test_screen_docs import _line, _row, _text
from test_tools import session

ALL_LISTS = ("TOOLS", "TOOLS_CONSENT", "TOOLS_NO_LINKS", "TOOLS_CONSENT_NO_LINKS")
LISTS_WITH_LINKS = ("TOOLS", "TOOLS_CONSENT")
KEPT = f"{int(file_links.UPLOAD_KEEP_S // 3600)} h"  # the texts state what the sweep does


def tool(which: str, name: str) -> dict:
    return next(t for t in getattr(mcp_tools, which) if t["name"] == name)


def sentences(text: str) -> list[str]:
    return re.split(r"(?<=[.!?])\s+", text)


# ------------------------------------------------------------------ the tool texts

@pytest.mark.parametrize("which", ALL_LISTS)
def test_the_push_says_how_to_bring_several_files_and_to_push_again(which):
    text = tool(which, "support_file_push")["description"]
    assert text.count(pf.UNPACK_COMMAND) == 1  # as it is: the Windows test runs this very command
    for sentence in ("same file_path again", KEPT, "7 days", "one zip", "without dest_path", "as SYSTEM", "pushed there", "file by file",
                     "do not move or copy files", "ASCII names", "removes that folder"):
        assert sentence in text, sentence
    assert len(text) < 2048  # Claude Code cuts a longer description
    assert f"\n{pf.UNPACK_COMMAND}\n" in text  # on a line of its own: where it ends is seen
    assert ("zip on your own machine" in text) == (which in LISTS_WITH_LINKS)


@pytest.mark.parametrize("which", LISTS_WITH_LINKS)
def test_the_link_says_that_a_new_session_needs_no_new_link(which):
    text = tool(which, "support_file_link")["description"]
    for sentence in (KEPT, "within 24 h", "same executor_path again", "no new link or curl", "one zip"):
        assert sentence in text, sentence


@pytest.mark.parametrize("which", ALL_LISTS)
def test_exec_says_that_a_system_program_has_no_window(which):
    text = tool(which, "support_exec")["description"]
    (said,) = [s for s in sentences(text) if "no window on the user's desktop" in s]
    assert "SYSTEM" in said and "run_as=user" in said, said


@pytest.mark.parametrize("which", ALL_LISTS)
def test_look_advises_a_region_and_does_not_require_it(which):
    look = tool(which, "support_click")["inputSchema"]["properties"]["look"]
    for sentence in ("region", "whole monitor", "private windows", "mode=text too"):
        assert sentence in look["description"], sentence
    assert "region" in look["properties"] and look["required"] == ["mode"]


# ------------------------------------------------------------------ the unpack command

def test_the_unpack_command_is_one_plain_line_with_one_placeholder():
    command = pf.UNPACK_COMMAND
    assert command.startswith("$z='<path>'")
    assert command.count("<path>") == 1
    assert [c for c in command if not 32 <= ord(c) < 127] == []
    # what it removes on a failure is the folder it made itself: New-Item stops the command before that when the folder is there
    assert command.index("New-Item -ItemType Directory $d -ea Stop; try{") < command.index("cmd.exe\" /d /c rd /s /q $d; throw}")


def test_the_windows_test_gets_the_very_command():
    path = "C:\\Program Files\\IT Support Uploads\\u_0123456789abcdef\\good.zip"
    got = subprocess.run([sys.executable, "-B", str(Path(__file__).with_name("protected_folder_cli.py"))],
                         input=json.dumps({"op": "unpack", "path": path}), capture_output=True, text=True, check=True, timeout=60)
    assert json.loads(got.stdout) == {"command": pf.UNPACK_COMMAND.replace("<path>", path)}


def test_exec_sends_the_filled_command_to_the_pc_unchanged(env):
    async def go():
        d, _, sid = await session(env)
        pushed = await ok_push(env, sid, put_file(env, "tools.zip", b"PK test"))
        command = pf.UNPACK_COMMAND.replace("<path>", pushed["path"])
        r = await env.tool("support_exec", {"session_id": sid, "command": command})
        assert not r["isError"], r["text"]
        assert d.last_exec["command"] == command and d.last_exec["run_as"] == "system" and d.last_exec["shell"] == "powershell"
        await d.close()
    run(go())


# ------------------------------------------------------------------ the same file in a new session

@pytest.mark.parametrize("way", ["storage", "link"])
def test_the_same_file_is_pushed_again_in_a_new_session(env, way):
    async def go():
        data = b"MZ program"
        d, pc_id, sid = await session(env)
        if way == "link":
            issued = await link(env, direction="upload", name="tool.exe")
            sent = await put(issued["url"], data)
            assert sent.status_code == 200, sent.text
            source = sent.json()["executor_path"]  # in the answer of the PUT, not of the tool
        else:
            source = put_file(env, "tool.exe", data)
        first = await ok_push(env, sid, source)
        r = await env.tool("support_session_close", {"session_id": sid})
        assert not r["isError"] and r["data"]["ended"] is True, r["text"]
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "the second visit", "kind": "ai"})
        assert not r["isError"], r["text"]
        second = await ok_push(env, r["data"]["session_id"], source)  # no new upload
        assert second["sha256"] == first["sha256"] == hashlib.sha256(data).hexdigest()
        assert second["folder"] == "protected" and ntpath.dirname(second["path"]) != ntpath.dirname(first["path"])
        await d.close()
    run(go())


# ------------------------------------------------------------------ the documents of the repository

def test_protocol_describes_the_hold():
    row = _row("support_session_hold")
    for word in ("held_until", "hold_too_long", "hold_max_s"):
        assert word in row, word
    assert "held_until" in _row("support_session_status")
    assert "PLACE_HOLD" in _line("- Journal events written by the relay:")


def test_the_changelog_names_the_hold():
    assert "support_session_hold" in _text("CHANGELOG.md")
