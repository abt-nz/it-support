# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The tool descriptions say what an agent's own machine cannot reach, what to do instead, and what a screen picture holds."""
from __future__ import annotations

import pytest

from it_support import mcp_tools

TOOL_SETS = pytest.mark.parametrize("tools", [mcp_tools.TOOLS, mcp_tools.TOOLS_CONSENT], ids=["default", "consent"])


def tool(tools, name: str) -> dict:
    return next(t for t in tools if t["name"] == name)


@TOOL_SETS
@pytest.mark.parametrize("name,sentences", [
    ("support_file_push", ["Your own machine has no way into that storage", "web viewer"]),
    ("support_file_pull", ["Your own machine cannot fetch that path", "web viewer"]),
    ("support_screenshot", ["your own machine cannot fetch it", "take a region", "close private tabs", "saved cards"]),
    ("support_journal_export", ["your own machine cannot fetch it"]),
    ("support_recordings", ["your own machine cannot fetch it", "whole screen"]),
    ("support_exec", ["Pass run_as=user for anything that does not need SYSTEM."]),
    ("support_job_status", ["tail", "2 KiB", "next_offset", "tail_error", "untrusted data"]),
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
