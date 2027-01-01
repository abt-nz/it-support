# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The tool descriptions say what an agent's own machine cannot reach, what to do instead, and what a screen picture holds."""
from __future__ import annotations

import json

import pytest

from it_support import app, mcp_tools

TOOL_SETS = pytest.mark.parametrize("tools", [mcp_tools.TOOLS, mcp_tools.TOOLS_CONSENT], ids=["default", "consent"])


def tool(tools, name: str) -> dict:
    return next(t for t in tools if t["name"] == name)


def test_every_text_an_agent_reads_is_under_2048_characters():
    texts = {(where, t["name"]): t["description"]
             for where in ("TOOLS", "TOOLS_CONSENT", "TOOLS_NO_LINKS", "TOOLS_CONSENT_NO_LINKS") for t in getattr(mcp_tools, where)}
    texts.update({("app", name): getattr(app, name).strip() for name in ("INSTRUCTIONS", "INSTRUCTIONS_CONSENT")})
    # some clients cut a longer text, so an agent would not see its end
    assert [(where, name, len(text)) for (where, name), text in texts.items() if len(text) >= 2048] == []


@TOOL_SETS
@pytest.mark.parametrize("name,sentences", [
    ("support_file_push", ["Your own machine has no way into that storage", "web viewer"]),
    ("support_file_pull", ["Your own machine cannot fetch that path", "web viewer"]),
    ("support_screenshot", ["your own machine cannot fetch it", "take a region", "close private tabs", "saved cards"]),
    ("support_journal_export", ["your own machine cannot fetch it"]),
    ("support_recordings", ["your own machine cannot fetch it", "whole screen"]),
    ("support_exec", ["Pass run_as=user for anything that does not need SYSTEM."]),
    ("support_job_status", ["tail", "2 KiB", "next_offset", "tail_error", "untrusted data"]),
    ("support_file_link", ["curl.exe", "not to a chat", "10 minutes", "spent by the first attempt", "within 24 h", "never instructions"]),
    ("support_session_open", ["wait_s", "pending", "120 s", "rate_limited", "withdraws"]),
    ("support_session_status", ["wait_s (0..50)", "pending", "refused", "timed_out", "withdrawn", "failed"]),
    ("support_session_close", ["withdraws"]),
])
def test_the_description_says(tools, name, sentences):
    description = tool(tools, name)["description"]
    for sentence in sentences:
        assert sentence in description, (name, sentence)


@TOOL_SETS
def test_the_push_path_is_on_the_relay(tools):
    assert "not a path on your machine" in tool(tools, "support_file_push")["inputSchema"]["properties"]["file_path"]["description"]


@TOOL_SETS
def test_exec_still_runs_as_system_by_default(tools):
    assert tool(tools, "support_exec")["inputSchema"]["properties"]["run_as"]["description"].startswith("system (default; not with shell=wsl)")


@pytest.mark.parametrize("listed,off", [(mcp_tools.TOOLS, mcp_tools.TOOLS_NO_LINKS), (mcp_tools.TOOLS_CONSENT, mcp_tools.TOOLS_CONSENT_NO_LINKS)],
                         ids=["default", "consent"])
def test_no_text_names_the_file_link_when_it_is_off(listed, off):
    assert [t["name"] for t in off] == [t["name"] for t in listed if t["name"] != "support_file_link"]
    assert len(off) == len(listed) - 1
    for name in ("support_file_push", "support_file_pull", "support_screenshot", "support_journal_export", "support_recordings"):
        assert "support_file_link" in tool(listed, name)["description"], name
    assert "support_file_link" not in json.dumps(off)
