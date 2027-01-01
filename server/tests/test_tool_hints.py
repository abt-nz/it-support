# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""What tools/list says about each tool (readOnlyHint, destructiveHint, openWorldHint, the _meta tag), and consent: the built-in default stays
off, deploy/.env.example switches it on, and the start log says so when it is off."""
from __future__ import annotations

import logging
from pathlib import Path

import pytest

import conftest
from conftest import run
from it_support import app as srv
from it_support import mcp_tools
from it_support.config import Settings

ROOT = Path(__file__).resolve().parents[2]

READ_ONLY = (True, False)  # (readOnlyHint, destructiveHint)
ADDITIVE = (False, False)
DESTRUCTIVE = (False, True)

HINTS = {
    "support_list_pcs": READ_ONLY,
    "support_session_status": READ_ONLY,
    "support_job_status": READ_ONLY,
    "support_job_output": READ_ONLY,
    "support_job_list": READ_ONLY,
    "support_requests_list": READ_ONLY,
    "support_responsibles_list": READ_ONLY,
    "support_screenshot": READ_ONLY,
    "support_find_text": READ_ONLY,
    "support_read_text": READ_ONLY,
    "support_ui_find": READ_ONLY,
    "support_file_list": READ_ONLY,
    "support_file_pull": READ_ONLY,
    "support_clipboard_get": READ_ONLY,
    "support_journal_read": READ_ONLY,
    "support_journal_export": READ_ONLY,
    "support_recordings": READ_ONLY,
    "support_session_link": ADDITIVE,
    "support_session_hold": ADDITIVE,
    "support_scroll": ADDITIVE,
    "support_indicator_place": ADDITIVE,
    "support_request_read": ADDITIVE,
    "support_request_reply": ADDITIVE,
    "support_request_close": ADDITIVE,
    "support_responsible_add": ADDITIVE,
    "support_delivery_resend": ADDITIVE,
    "support_quick_link": ADDITIVE,
    "support_file_link": ADDITIVE,
    "support_exec": DESTRUCTIVE,
    "support_pc_remove": DESTRUCTIVE,
    "support_pc_remove_bulk": DESTRUCTIVE,
    "support_file_push": DESTRUCTIVE,
    "support_job_kill": DESTRUCTIVE,
    "support_keys": DESTRUCTIVE,
    "support_type": DESTRUCTIVE,
    "support_click": DESTRUCTIVE,
    "support_steps": DESTRUCTIVE,
    "support_ui_act": DESTRUCTIVE,
    "support_session_open": DESTRUCTIVE,
    "support_session_close": DESTRUCTIVE,
    "support_clipboard_set": DESTRUCTIVE,
    "support_installer_link": DESTRUCTIVE,
    "support_responsible_remove": DESTRUCTIVE,
}

CONSENT = pytest.mark.parametrize("require_consent", [False, True], ids=["consent-off", "consent-on"])


def listed(require_consent: bool) -> dict[str, dict]:
    tools = srv._tools_list(require_consent)["tools"]
    by_name = {t["name"]: t for t in tools}
    assert len(by_name) == len(tools)
    return by_name


def hints(tool: dict) -> tuple[bool, bool]:
    return tool["annotations"]["readOnlyHint"], tool["annotations"]["destructiveHint"]


# ------------------------------------------------------------------ tool hints

@CONSENT
def test_the_hints_of_every_tool(require_consent):
    assert {name: hints(t) for name, t in listed(require_consent).items()} == HINTS


@CONSENT
def test_every_listed_tool_has_both_hints_as_booleans(require_consent):
    for name, t in listed(require_consent).items():
        for hint in ("readOnlyHint", "destructiveHint"):
            assert isinstance(t["annotations"].get(hint), bool), (name, hint)


@CONSENT
def test_the_meta_tag_agrees_with_the_read_only_hint(require_consent):
    for name, t in listed(require_consent).items():
        assert t["_meta"]["tags"] == (["read"] if t["annotations"]["readOnlyHint"] else ["write"]), name


@CONSENT
def test_session_link_is_a_write_that_is_not_destructive(require_consent):
    t = listed(require_consent)["support_session_link"]
    assert t["annotations"]["readOnlyHint"] is False
    assert t["annotations"]["destructiveHint"] is False
    assert t["_meta"]["tags"] == ["write"]


@CONSENT
def test_an_unclassified_write_tool_is_announced_destructive(monkeypatch, require_consent):
    new = mcp_tools._tool("support_unclassified", "A write tool nobody classified.", {}, [], rw="write", tier="high")
    monkeypatch.setattr(mcp_tools, "TOOLS", [*mcp_tools.TOOLS, new])
    monkeypatch.setattr(mcp_tools, "TOOLS_CONSENT", [*mcp_tools.TOOLS_CONSENT, new])
    assert hints(listed(require_consent)["support_unclassified"]) == DESTRUCTIVE


@CONSENT
def test_the_open_world_hint_of_every_tool(require_consent):
    # support_responsibles_list is the only read tool whose answer holds no text of a PC or its user
    tools = listed(require_consent)
    assert {name: t["annotations"]["openWorldHint"] for name, t in tools.items()} == {name: name != "support_responsibles_list" for name in HINTS}


@CONSENT
def test_an_unclassified_read_tool_is_announced_open_world(monkeypatch, require_consent):
    new = mcp_tools._tool("support_unclassified", "A read tool nobody classified.", {}, [], rw="read", tier="low")
    monkeypatch.setattr(mcp_tools, "TOOLS", [*mcp_tools.TOOLS, new])
    monkeypatch.setattr(mcp_tools, "TOOLS_CONSENT", [*mcp_tools.TOOLS_CONSENT, new])
    assert listed(require_consent)["support_unclassified"]["annotations"]["openWorldHint"] is True


# ------------------------------------------------------------------ the start log

def start_log(tmp_path, caplog, **settings) -> list[str]:
    async def go():
        relay = srv.Relay(Settings(data_dir=tmp_path / "d", storage_dir=tmp_path / "s", dist_dir=tmp_path / "x", **settings),
                          recorder_factory=conftest.FakeRecorder)
        try:
            with caplog.at_level(logging.INFO, logger="support"):
                await relay.startup()
            await relay.sessions.stop()
        finally:
            await relay.shutdown()

    run(go())
    return [r.getMessage() for r in caplog.records if r.name.startswith("support")]


def says_sessions_without_allow_are_possible(line: str) -> bool:
    return "without the PC user's Allow are possible" in line


ON_LINE = "require_consent is on: a session on an installed PC needs the PC user's Allow"


def test_the_start_log_says_that_sessions_without_allow_are_possible_when_consent_is_off(tmp_path, caplog):
    lines = start_log(tmp_path, caplog)  # the built-in default
    said = [line for line in lines if says_sessions_without_allow_are_possible(line)]
    assert len(said) == 1 and "require_consent is off" in said[0], lines
    assert ON_LINE not in lines


def test_the_start_log_does_not_say_it_when_consent_is_on(tmp_path, caplog):
    lines = start_log(tmp_path, caplog, require_consent=True)
    assert ON_LINE in lines
    assert not [line for line in lines if says_sessions_without_allow_are_possible(line) or "require_consent is off" in line]


# ------------------------------------------------------------------ the default and the example file

def example_env() -> dict[str, str]:
    """The settings deploy/.env.example sets as it ships: its uncommented NAME=value lines."""
    lines = (ROOT / "deploy/.env.example").read_text(encoding="utf-8").splitlines()
    return dict(line.strip().split("=", 1) for line in lines if line.strip() and not line.lstrip().startswith("#"))


def test_the_example_env_file_switches_consent_on():
    env = example_env()
    assert env.get("IT_SUPPORT_REQUIRE_CONSENT") == "true"
    assert Settings.from_env(env).require_consent is True


def test_the_built_in_default_of_require_consent_is_off():
    assert Settings.from_env({}).require_consent is False
