# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""support_keys takes the signs of a US keyboard, alone and in chords; an empty key in a chord is an error; the chords are a
quoted journal value."""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from conftest import run
from it_support import keys as keysmod
from it_support.journal import quote_value
from test_journal_format import details
from test_tools import session

ROOT = Path(__file__).resolve().parents[2]

SIGNS = {",": "Comma", ".": "Period", "/": "Slash", ";": "Semicolon", "'": "Quote", "[": "BracketLeft", "]": "BracketRight",
         "-": "Minus", "=": "Equal", "\\": "Backslash", "`": "Backquote"}


def _key(code: str, down: bool) -> dict:
    return {"k": "key", "code": code, "down": down}


def _alone(code: str) -> list[dict]:
    return [_key(code, True), _key(code, False)]


def _ctrl(code: str) -> list[dict]:
    return [_key("ControlLeft", True), *_alone(code), _key("ControlLeft", False)]


@pytest.mark.parametrize("sign, code", list(SIGNS.items()), ids=list(SIGNS.values()))
def test_every_sign_works_alone_and_in_a_chord_in_both_forms(sign, code):
    assert keysmod.chords_to_events(sign) == _alone(code)
    assert keysmod.chords_to_events([sign]) == _alone(code)
    assert keysmod.chords_to_events(f"ctrl+{sign}") == _ctrl(code)
    assert keysmod.chords_to_events([f"ctrl+{sign}"]) == _ctrl(code)


def test_the_bracket_names_and_two_chords_with_signs():
    assert keysmod.chords_to_events("bracketleft") == _alone("BracketLeft")
    assert keysmod.chords_to_events("ctrl+bracketright") == _ctrl("BracketRight")
    assert keysmod.chords_to_events("ctrl+, ctrl+.") == _ctrl("Comma") + _ctrl("Period")
    assert keysmod.chords_to_events(["ctrl + c"]) == _ctrl("KeyC")  # spaces inside a chord of a list are still fine


@pytest.mark.parametrize("keys", ["ctrl++", "ctrl+", "+", "+a", "a++b", ["ctrl++"], ["ctrl+"], [""], [" "], ["a", "+"]], ids=repr)
def test_an_empty_key_in_a_chord_is_an_error_with_the_hint(keys):
    with pytest.raises(keysmod.KeyError_, match=re.escape("plus = shift+equal")):
        keysmod.chords_to_events(keys)


@pytest.mark.parametrize("keys", ["?", ":", '"', "_", "{", "}", "shift+?"])
def test_a_shifted_sign_stays_unknown(keys):
    with pytest.raises(keysmod.KeyError_, match="unknown key"):
        keysmod.chords_to_events(keys)


def test_every_key_the_relay_names_is_known_to_the_pc_program():
    src = (ROOT / "daemon" / "helper" / "keymap.go").read_text(encoding="utf-8")
    table = src.split("var codeToVK", 1)[1].split("\n}", 1)[0]
    known = set(re.findall(r'"(\w+)":\s*0x[0-9A-Fa-f]+', table))
    assert {"Comma", "BracketLeft", "KeyA"} <= known
    assert not (set(keysmod._MODS.values()) | set(keysmod._NAMED.values())) - known
    assert set(SIGNS.values()) <= set(keysmod._NAMED.values())


def test_a_sign_reaches_the_pc_and_a_refused_chord_sends_and_journals_nothing(env):
    async def go():
        d, _, sid = await session(env)
        r = await env.tool("support_keys", {"session_id": sid, "keys": "ctrl+,"})
        assert not r["isError"], r["text"]
        assert r["data"] == {"ok": True, "events": 4}
        await d.wait_for(lambda: len(d.inputs) >= 4)
        assert d.inputs == _ctrl("Comma")
        for bad in ("ctrl++", ["ctrl+"]):
            r = await env.tool("support_keys", {"session_id": sid, "keys": bad})
            assert r["isError"] and "plus = shift+equal" in r["text"], r["text"]
        # the tunnel is ordered: a frame of a refused call would be here before the one of the next call
        r = await env.tool("support_keys", {"session_id": sid, "keys": "]"})
        assert not r["isError"], r["text"]
        await d.wait_for(lambda: len(d.inputs) >= 6)
        assert d.inputs[4:] == _alone("BracketRight")
        assert details(env, "AI_KEYS") == ["keys=ctrl+,", "keys=]"]
        await d.close()
    run(go())


@pytest.mark.parametrize("keys, shown", [
    ("ctrl+,", "ctrl+,"), ("ctrl+shift+esc", "ctrl+shift+esc"), ("win+r enter", '"win+r enter"'), (["win+r", "enter"], '"win+r enter"'),
    ("ctrl+=", '"ctrl+="'), ("ctrl+'", '"ctrl+\'"'), ("ctrl+\\", "ctrl+\\"),
], ids=["comma", "bare", "string", "list", "equal", "quote", "backslash"])
def test_the_chords_are_a_quoted_journal_value(env, keys, shown):
    async def go():
        d, _, sid = await session(env)
        r = await env.tool("support_keys", {"session_id": sid, "keys": keys})
        assert not r["isError"], r["text"]
        assert details(env, "AI_KEYS") == [f"keys={shown}"]
        assert shown == quote_value(keys if isinstance(keys, str) else " ".join(keys))
        await d.close()
    run(go())
