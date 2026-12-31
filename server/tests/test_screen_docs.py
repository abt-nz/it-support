# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""PROTOCOL.md (§H, the ai-place list, the journal events) and CHANGELOG.md say what the screen tools do."""
from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _text(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _section_h() -> str:
    return _text("PROTOCOL.md").split("### §H MCP tools", 1)[1].split("### §I ", 1)[0]


def _row(tool: str) -> str:
    rows = [ln for ln in _section_h().splitlines() if ln.startswith(f"| `{tool}` |")]
    assert len(rows) == 1, (tool, len(rows))
    return rows[0]


def _line(start: str) -> str:
    (line,) = [ln for ln in _text("PROTOCOL.md").splitlines() if ln.startswith(start)]
    return line


def _release_notes() -> str:
    """The section of the release that brought the screen tools."""
    return _text("CHANGELOG.md").split("## [0.1.1]", 1)[1].split("\n## ", 1)[0]


def test_section_h_describes_the_picture_the_reading_and_the_look():
    for tool in ("support_screenshot", "support_find_text"):
        assert "image" in _row(tool), tool
    for word in ("region", "limit", "rows", "texts", "truncated"):
        assert word in _row("support_read_text"), word
    for tool in ("support_click", "support_type", "support_keys", "support_scroll", "support_ui_act", "support_steps"):
        assert "look" in _row(tool), tool
    assert "bracketleft" in _row("support_keys") and "bracketright" in _row("support_keys")
    assert "A look after an action" in _section_h()


def test_the_ai_place_list_and_the_journal_events():
    assert "`support_read_text`" in _line("- Every tool that acts on or looks at the PC is for an AI place only")
    events = _line("- Journal events written by the relay:")
    for words in ("READ_TEXT", "look=", "image=true"):
        assert words in events, words


def test_the_page_of_a_chromium_window_is_described():
    for tool in ("support_ui_find", "support_ui_act"):
        assert "not_visible" in _row(tool), tool
    assert "page=woken" in _line("- Journal events written by the relay:")
    assert "not_visible" in _release_notes()


def test_the_changelog_of_the_release():
    notes = _release_notes()
    for words in ("support_read_text", "image=true", "`look`", "ctrl+,", "ctrl++"):
        assert words in notes, words


def test_the_ai_actions_of_the_indicator_are_described():
    text = _text("PROTOCOL.md")
    for words in ("`ai_actions`", "`ai_action`", "`note`", "`note_not_shown`", "`indicator_actions`"):
        assert words in text, words
    assert "`note`" in _row("support_exec")


def test_the_place_of_the_indicator_is_described():
    row = _row("support_indicator_place")
    for words in ("corner", "moved", "manual_session", "person_placed", "being_dragged", "prompt_open", "pointer_near", "too_soon",
                  "screen_locked", "window_busy", "pc_too_old", "quick_pc"):
        assert words in row, words
    assert "`support_indicator_place`" in _line("- Every tool that acts on or looks at the PC is for an AI place only")
    assert "INDICATOR_PLACE" in _line("- Journal events written by the relay:")
    text = _text("PROTOCOL.md")
    for words in ("feature `indicator_place`", "indicator_place_result", "`move_indicator`", "`wait_s`", "`expires`"):
        assert words in text, words
    assert "support_indicator_place" in _text("CHANGELOG.md")


def test_a_covered_window_activate_and_the_picked_control_are_described():
    find, act = _row("support_ui_find"), _row("support_ui_act")
    for words in ("foreground?", "covered?", "covered_by", "cover_note", "it_support", "filtered", "filter_note", "action=activate"):
        assert words in find, words
    for words in ('"activate"', "activate_failed", "bad_request", "already", "raised", "restored", "minimized_and_restored",
                  "covered", "covered_by", "picked"):
        assert words in act, words
    assert "script sent for the op and action" in _line("- Journal events written by the relay:")
    assert "No tool restores a window" not in _text("PROTOCOL.md")
    changes = _text("CHANGELOG.md")  # the whole file: the entry moves under a version at the release
    for words in ("`covered_by`", "`action=activate`", "`activate_failed`", "`element.picked`", "WinForms", "`automation_id` of a WinForms",
                  "`filtered`"):
        assert words in changes, words


def test_the_rows_of_ui_find_and_the_hidden_controls_are_described():
    find = _row("support_ui_find")
    for words in ("hidden?=false", "count", "monitor?", "rows", "hidden_note", "at_least", "cover=?", "selection=null",
                  "is not `index` of `support_ui_act`"):
        assert words in find, words
    assert "elements" not in find
    changes = _text("CHANGELOG.md")
    for words in ("`rows`", "`elements`", "`hidden=true`", "`index`"):
        assert words in changes, words
