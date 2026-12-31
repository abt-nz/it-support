# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Text of the AI that the PC's session indicator shows (PROTOCOL.md "AI actions"): the relay's side of the shared vectors, which
daemon/core/showntext reads too, and what holds for any input."""
from __future__ import annotations

import json
import random
import unicodedata
from pathlib import Path

import pytest

from it_support import ai_actions

TABLE = json.loads((Path(__file__).parent / "vectors" / "shown_text_v1.json").read_text(encoding="utf-8"))
QUOTES = "\"\u201c\u201d\u201e\u201f\u00ab\u00bb\u2033\uff02\u301d\u301e\u301f\u2039\u203a"
DROPPED = {0x034F, 0x115F, 0x1160, 0x17B4, 0x17B5, 0x180B, 0x180C, 0x180D, 0x180F, 0x20E3, 0x3164, 0xFFA0,
           *range(0xFE00, 0xFE10), *range(0xE0100, 0xE01F0), *range(0x1F3FB, 0x1F400)}
# What the rules are about, and ordinary text around it. No full-width solidus or backslash: cleaned, they would be separators.
POOL = ([*"ab Zz09.-_@/\\:\u2026", *QUOTES, *"\u0430\u044f\u4e2d\u05d0\u0661", "\t", "\r", "\n", "\x00", "\x1b", "\x7f", "\x85", "\u00a0",
         "\u2028", "\u3000", "\u200b", "\u200d", "\u202e", "\u2066", "\u00ad", "\ufeff", "\ud800", "\udfff", "\ue000", "\u0378",
         "\U000e0041", "\U0001F600", "\U0001F44D", "\u2705", "\u00b0", "\u2116", "\u00a9", "\uff21", "\uff0e", "\u0301"]
        + [chr(c) for c in (0x034F, 0x115F, 0x17B4, 0x180E, 0x20E3, 0x3164, 0xFFA0, 0xFE0F, 0xE0100, 0x1F3FD)])


def ids(rows):
    return [ascii(r["in"])[:40] for r in rows]


@pytest.mark.parametrize("row", TABLE["notes"], ids=ids(TABLE["notes"]))
def test_note_vectors(row):
    assert ai_actions.clean(row["in"]) == row["out"]
    out, reason = ai_actions.check_note(row["in"])
    assert (out, reason or "") == (row["out"], row["reason"])


@pytest.mark.parametrize("row", TABLE["files"], ids=ids(TABLE["files"]))
def test_file_name_vectors(row):
    assert ai_actions.file_name(row["in"]) == row["out"]


@pytest.mark.parametrize("row", TABLE["middle"], ids=ids(TABLE["middle"]))
def test_middle_vectors(row):
    assert ai_actions.middle(row["in"], row["max"]) == row["out"]


def samples(count: int = 3000):
    rng = random.Random(20261230)
    for _ in range(count):
        yield "".join(rng.choice(POOL) for _ in range(rng.choice((0, 1, 2, 5, 12, 45, 90))))


def assert_clean(out: str) -> None:
    assert out == out.strip(" ") and "  " not in out, ascii(out)
    for ch in out:
        cat = unicodedata.category(ch)
        assert ch == " " or cat[0] in "LMNPS", ascii(ch)
        assert cat != "So" or ch in "\u00b0\u2116", ascii(ch)
        assert ch not in QUOTES and ord(ch) not in DROPPED and not 0xFF01 <= ord(ch) <= 0xFF5E, ascii(ch)


def test_clean_is_idempotent_and_leaves_nothing_of_a_dropped_class():
    for text in samples():
        out = ai_actions.clean(text)
        assert_clean(out)
        assert ai_actions.clean(out) == out, ascii(text)


def test_every_code_point_is_cleaned():
    for start in range(0, 0x110000, 0x400):
        assert_clean(ai_actions.clean("".join(map(chr, range(start, start + 0x400)))))


def test_a_file_name_is_short_clean_and_idempotent():
    for text in samples():
        for path in (text, "C:\\dir\\" + text, text * 4 + ".xlsx"):
            out = ai_actions.file_name(path)
            assert len(out) <= 40, ascii(path)
            assert_clean(out)
            assert ai_actions.file_name(out) == out, ascii(path)
