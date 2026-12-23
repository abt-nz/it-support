# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""`it_support.surrogates` (code points U+D800..U+DFFF cannot be encoded to UTF-8) and `Journal.append` with any text."""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from it_support import surrogates
from it_support.journal import Journal
from it_support.surrogates import has_surrogate, may_hold_surrogate, replace_surrogates

BS = "\\"


@pytest.mark.parametrize("ch", ["\ud800", "\udbff", "\udc00", "\udfff"])
def test_has_surrogate_finds_every_end_of_the_range_anywhere_in_the_string(ch):
    for s in (ch, "a" + ch, ch + "a", "a" + ch + "b"):
        assert has_surrogate(s) is True


@pytest.mark.parametrize("s", ["", "plain", "\ud7ff", "\ue000", "\ufffd", "\U0001F600", "\U0010FFFF", "Ольга", "C:\\udata", "\\ud800", "a\x00b"])
def test_has_surrogate_is_false_for_encodable_text(s):
    assert has_surrogate(s) is False


def test_a_valid_pair_is_one_character_after_json_loads():
    s = json.loads('"' + BS + "ud83d" + BS + "ude00" + '"')
    assert s == "\U0001F600" and has_surrogate(s) is False


@pytest.mark.parametrize("raw", [BS + "ud800", BS + "uDFFF", 'x{"a":"' + BS + 'ud83d' + BS + 'ude00"}', "C:" + BS + BS + "udata", "C:" + BS + BS + "uD8 folder"])
def test_prefilter_matches_backslash_u_followed_by_d_or_D(raw):
    assert may_hold_surrogate(raw) is True


@pytest.mark.parametrize("raw", ["", "{}", BS + "u003c", BS + "u2028", BS + "ufffd", "udata", "u d800", BS + "n", BS + "Ud800", "\U0001F600"])
def test_prefilter_lets_everything_else_through(raw):
    assert may_hold_surrogate(raw) is False


def test_prefilter_never_misses_what_json_loads_would_turn_into_a_surrogate():
    for code in range(0xD800, 0xE000):
        for hexa in (f"{code:04x}", f"{code:04X}"):
            raw = '"' + BS + "u" + hexa + '"'
            assert has_surrogate(json.loads(raw)) and may_hold_surrogate(raw), raw


def test_replace_in_values_keys_and_any_nesting():
    obj = {"a\ud800": ["x\udfffy", {"k": "\udc00\udc00", "\ud800k": [[["\udbff"]]]}], "n": 1, "f": 1.5, "t": True, "z": None, "e": {}, "l": []}
    out = replace_surrogates(obj)
    assert out == {"a\ufffd": ["x\ufffdy", {"k": "\ufffd\ufffd", "\ufffdk": [[["\ufffd"]]]}], "n": 1, "f": 1.5, "t": True, "z": None, "e": {}, "l": []}
    assert out["t"] is True and out["z"] is None and type(out["n"]) is int and type(out["f"]) is float
    json.dumps(out, ensure_ascii=False).encode("utf-8")


def test_replace_keeps_clean_input_equal_and_key_order():
    obj = {"b": "C:\\udata", "a": "C:\\uD8 folder", "emoji \U0001F600": ["\U0001F600", "<>&\u2028\u2029\ufffd", 0, False, None, {"q": []}]}
    out = replace_surrogates(obj)
    assert out == obj and list(out) == list(obj)


@pytest.mark.parametrize("value,expected", [("\ud800", "\ufffd"), ("ok", "ok"), (5, 5), (None, None), (["\ud800"], ["\ufffd"]), ([], []), ({}, {})])
def test_replace_accepts_any_top_level_value(value, expected):
    assert replace_surrogates(value) == expected


@pytest.mark.parametrize("kind", ["list", "dict", "mixed"])
def test_replace_does_not_recurse(kind):
    depth = 100_000
    obj: object = "\ud800"
    for i in range(depth):
        obj = [obj] if kind == "list" or (kind == "mixed" and i % 2) else {"\udc00": obj}
    out = replace_surrogates(obj)
    for i in reversed(range(depth)):  # walked without ==, which would recurse
        if isinstance(out, list):
            assert len(out) == 1
            out = out[0]
        else:
            assert list(out) == ["\ufffd"]
            out = out["\ufffd"]
    assert out == "\ufffd"


def test_module_imports_nothing_of_the_package_and_has_the_licence_header():
    src = Path(surrogates.__file__).read_text(encoding="utf-8")
    assert src.splitlines()[:2] == Path(__file__).with_name("conftest.py").read_text(encoding="utf-8").splitlines()[:2]
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0 and not (node.module or "").startswith("it_support")
        elif isinstance(node, ast.Import):
            assert not any(a.name.startswith("it_support") for a in node.names)


# ------------------------------------------------------------------ the journal takes any text

def test_journal_append_writes_a_line_for_any_text(tmp_path):
    j = Journal(tmp_path)
    bad = "a\ud800b\udfffc"
    j.append("PC", "pc_0123456789", bad, bad, bad, f"{bad} emoji \U0001F600 nul \x00 path C:\\udata")
    j.append("PC", "pc_0123456789", "-", "-", "NEXT", "ok")
    data = j.abs_path("PC", "pc_0123456789").read_bytes()
    lines = data.decode("utf-8").split("\n")
    assert len(lines) == 3 and lines[2] == ""
    assert lines[0].count("a\\ud800b\\udfffc") == 4
    assert "emoji \U0001F600" in lines[0] and "C:\\udata" in lines[0]
    assert lines[1].endswith(" | NEXT | ok")
