# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Key chords for support_keys -> DOM KeyboardEvent.code events (PROTOCOL.md §A input)."""
from __future__ import annotations

import re

_MODS = {"ctrl": "ControlLeft", "control": "ControlLeft", "shift": "ShiftLeft", "alt": "AltLeft",
         "win": "MetaLeft", "meta": "MetaLeft", "cmd": "MetaLeft", "super": "MetaLeft"}
# The signs a US keyboard types without shift. `+` is not here: it separates the keys of a chord.
_SIGNS = {",": "Comma", ".": "Period", "/": "Slash", ";": "Semicolon", "'": "Quote", "[": "BracketLeft", "]": "BracketRight",
          "-": "Minus", "=": "Equal", "\\": "Backslash", "`": "Backquote"}
_NAMED = {
    "enter": "Enter", "return": "Enter", "esc": "Escape", "escape": "Escape", "tab": "Tab", "space": "Space",
    "backspace": "Backspace", "delete": "Delete", "del": "Delete", "insert": "Insert", "home": "Home", "end": "End",
    "pageup": "PageUp", "pagedown": "PageDown", "up": "ArrowUp", "down": "ArrowDown", "left": "ArrowLeft",
    "right": "ArrowRight", "capslock": "CapsLock", "printscreen": "PrintScreen", "menu": "ContextMenu",
    "minus": "Minus", "equal": "Equal", "comma": "Comma", "period": "Period", "slash": "Slash", "backslash": "Backslash",
    "semicolon": "Semicolon", "quote": "Quote", "backquote": "Backquote", "bracketleft": "BracketLeft", "bracketright": "BracketRight",
    **_SIGNS,
}


class KeyError_(ValueError):
    pass


def _code(name: str) -> str:
    n = name.strip().lower()
    if n in _MODS:
        return _MODS[n]
    if n in _NAMED:
        return _NAMED[n]
    if re.fullmatch(r"[a-z]", n):
        return "Key" + n.upper()
    if re.fullmatch(r"[0-9]", n):
        return "Digit" + n
    if re.fullmatch(r"f([1-9]|1[0-2])", n):
        return "F" + n[1:]
    raise KeyError_(f"unknown key {name!r}")


def chords_to_events(keys: str | list[str], *, sas: bool = False) -> list[dict]:
    """"ctrl+alt+t enter" or ["ctrl+c", "enter"] -> key down/up events. Ctrl+Alt+Delete (the secure attention sequence) cannot be
    typed as keys: with `sas` (the PC's program has the logon_screen feature) it becomes one {"k": "sas"} event, without it KeyError_."""
    chords = keys if isinstance(keys, list) else str(keys).split()
    if not chords or len(chords) > 32:
        raise KeyError_("keys must name 1..32 chords, e.g. 'ctrl+c' or 'win+r enter'")
    events: list[dict] = []
    for chord in chords:
        parts = str(chord).split("+")
        if any(not p.strip() for p in parts):
            raise KeyError_(f"empty key in chord {chord!r}: + separates the keys of a chord; plus = shift+equal")
        codes = [_code(p) for p in parts]
        if {"ControlLeft", "AltLeft", "Delete"} <= set(codes):
            if not sas:
                raise KeyError_("unsupported: Ctrl+Alt+Delete is not supported on this PC (its program lacks the logon_screen feature: update it)")
            if len(codes) != 3:
                raise KeyError_("Ctrl+Alt+Delete cannot be combined with other keys in one chord")
            events.append({"k": "sas"})
            continue
        mods, main = codes[:-1], codes[-1]
        for c in mods:
            events.append({"k": "key", "code": c, "down": True})
        events.append({"k": "key", "code": main, "down": True})
        events.append({"k": "key", "code": main, "down": False})
        for c in reversed(mods):
            events.append({"k": "key", "code": c, "down": False})
    return events
