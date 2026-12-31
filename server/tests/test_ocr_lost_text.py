# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Screen OCR loses less text: the second reading is of a cleaned-up picture (flat background taken away, long straight lines
painted out), the two readings are merged word by word, and support_find_text says whether a match is exact. Drawn pictures read
by the real Tesseract, then the pure parts and the tool texts."""
from __future__ import annotations

import io
import json
import re
import time
import tracemalloc

import pytest

pytest.importorskip("PIL")

from PIL import Image, ImageDraw, ImageFont  # noqa: E402

from conftest import run  # noqa: E402
from fake_daemon import png  # noqa: E402
from it_support import app as srv  # noqa: E402
from it_support import findtext, mcp_tools  # noqa: E402
from it_support.recorder import MONITOR_MAX_PIXELS  # noqa: E402
from test_read_text import Run  # noqa: E402
from test_tools import _font, _tesseract_langs, _tsv, _w, session  # noqa: E402

real_ocr = pytest.mark.skipif(not {"eng", "rus"} <= _tesseract_langs() or _font() is None,
                              reason="needs tesseract with the eng and rus packs and DejaVu Sans")
needs_font = pytest.mark.skipif(_font() is None, reason="needs DejaVu Sans")


def _png_of(img) -> bytes:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return buf.getvalue()


def _norm(text: str) -> str:
    return findtext.normalize(text)


# ------------------------------------------------------------------ drawn screens, read by the real Tesseract

def _put(dr, x, y_mid, text, font, fill):
    """Left edge x, vertical middle y_mid."""
    ascent, descent = font.getmetrics()
    dr.text((x, round(y_mid - (ascent + descent) / 2)), text, font=font, fill=fill)


def _read(img):
    got = findtext.read_lines(_png_of(img), "eng+rus")
    assert got.second_skipped is False
    return got.lines


def _rows_with(lines, text):
    """The rows that hold the words of `text`, one after the other."""
    return [ln for ln in lines if f" {_norm(text)} " in f" {_norm(ln.text)} "]


def _said(lines):
    return [(ln.text, ln.box) for ln in lines]


@real_ocr
def test_light_and_dark_panel_side_by_side_are_both_read_and_never_one_row():
    split, font = 952, ImageFont.truetype(_font(), 16)
    img = Image.new("RGB", (1895, 414), "#ffffff")
    dr = ImageDraw.Draw(img)
    dr.rectangle([0, 0, split - 1, 413], fill="#ffffff", outline="#30363d")
    dr.rectangle([split, 0, 1894, 413], fill="#0d1117", outline="#30363d")
    rows = [(30, "East row apple 111", "West column cherry 333"), (94, "East row grape 555", "West column lemon 666"),
            (126, "East row mango 777", "West column olive 888"), (158, "East row plum 999", "West column peach 121")]
    for y, left, right in rows:  # the same height on both sides
        _put(dr, 16, y, left, font, "#000000")
        _put(dr, split + 16, y, right, font, "#8b949e")
    lines = _read(img)
    for y, left, right in rows:
        for text, x0 in ((left, 16), (right, split + 16)):
            found = _rows_with(lines, text)
            assert len(found) == 1, (text, _said(lines))
            x, top, _w_, h = found[0].box
            assert abs(x - x0) < 30 and abs(top + h / 2 - y) < 12, (text, found[0].box)
    for ln in lines:
        words = _norm(ln.text).split()
        assert not ("east" in words and "west" in words), ln.text
        x, _y, w, _h = ln.box
        if "east" in words:
            assert x + w <= split + 2, (ln.text, ln.box)
        if "west" in words:
            assert x >= split - 2, (ln.text, ln.box)


def _page_part():
    """A label, an input with a focus ring and a caret holding a word, a blue button with white text, a counter."""
    font = ImageFont.truetype(_font(), 20)
    img = Image.new("RGB", (900, 500), "#ffffff")
    dr = ImageDraw.Draw(img)
    mid, gap, high, wide = 128, 16, 38, 220
    _put(dr, 8, mid, "Test input", font, "#000000")
    x = round(8 + font.getlength("Test input") + gap)
    top, bottom = mid - high // 2, mid + high // 2
    dr.rounded_rectangle([x, top, x + wide, bottom], radius=3, fill="#ffffff", outline="#767676", width=1)
    dr.rounded_rectangle([x - 1, top - 1, x + wide + 1, bottom + 1], radius=4, outline="#101010", width=2)
    _put(dr, x + 9, mid, "lantern", font, "#000000")
    caret = x + 10 + round(font.getlength("lantern"))
    dr.line([caret, mid - 12, caret, mid + 12], fill="#000000", width=1)
    bx = x + wide + gap
    bw = round(font.getlength("Send report")) + 24
    button = (bx, top, bx + bw, bottom)
    dr.rounded_rectangle(list(button), radius=4, fill="#0d6efd")
    _put(dr, bx + 12, mid, "Send report", font, "#ffffff")
    _put(dr, bx + bw + gap, mid, "Pressed: 3", font, "#000000")
    return img, (x, top, x + wide, bottom), button


@real_ocr
def test_a_focused_input_a_blue_button_and_a_counter_are_read():
    img, field, button = _page_part()
    lines = _read(img)
    for text in ("Test input", "lantern", "Send report", "Pressed: 3"):
        assert _rows_with(lines, text), (text, _said(lines))
    found = findtext.find_text(_png_of(img), "Send report", "eng+rus")
    assert found.matches, found.near
    click = found.matches[0]["click"]
    assert button[0] <= click["x"] <= button[2] and button[1] <= click["y"] <= button[3], found.matches
    typed = findtext.find_text(_png_of(img), "lantern", "eng+rus").matches
    assert typed and field[0] <= typed[0]["click"]["x"] <= field[2] and field[1] <= typed[0]["click"]["y"] <= field[3], typed


@real_ocr
def test_plain_light_text_on_dark_is_read():
    font = ImageFont.truetype(_font(), 18)
    img = Image.new("RGB", (640, 240), "#1e1e1e")
    dr = ImageDraw.Draw(img)
    texts = ["Download finished", "Restart the computer later", "Version 12 is installed"]
    for i, text in enumerate(texts):
        _put(dr, 40, 50 + i * 60, text, font, "#d4d4d4")
    lines = _read(img)
    for text in texts:
        assert len(_rows_with(lines, text)) == 1, (text, _said(lines))


@real_ocr
def test_russian_and_mixed_lines_are_read():
    font = ImageFont.truetype(_font(), 28)
    img = Image.new("RGB", (640, 360), "#ffffff")
    dr = ImageDraw.Draw(img)
    dr.rectangle([0, 220, 639, 359], fill="#1e1e1e")
    texts = [(50, "Сохранить изменения", "#000000"), (130, "Открыть настройки Windows", "#000000"),
             (290, "Отменить установку", "#e0e0e0")]
    for y, text, fill in texts:
        _put(dr, 40, y, text, font, fill)
    lines = _read(img)
    for _y, text, _fill in texts:
        assert len(_rows_with(lines, text)) == 1, (text, _said(lines))


def _controls_page():
    """A sidebar 8 px from the content, filled buttons and bordered boxes side by side, an input beside its label."""
    font = ImageFont.truetype(_font(), 16)
    img = Image.new("RGB", (900, 420), "#ffffff")
    dr = ImageDraw.Draw(img)
    edge = round(16 + font.getlength("Needs attention")) + 4
    dr.rectangle([0, 0, edge, 419], fill="#f1f3f5")
    _put(dr, 16, 40, "Needs attention", font, "#2b2d31")
    _put(dr, edge + 4, 40, "Retention period is ninety days", font, "#111111")

    def button(x, y, text, fill, ink, border=None):
        width = round(font.getlength(text)) + 16
        dr.rounded_rectangle([x, y - 15, x + width, y + 15], radius=5, fill=fill, outline=border)
        _put(dr, x + 8, y, text, font, ink)
        return x + width

    groups = []
    for y, fill, ink, border in ((110, "#1a73e8", "#ffffff", None), (170, "#cf222e", "#ffffff", None),
                                 (230, "#ffffff", "#111111", "#767676")):
        x = edge + 24
        for text in ("Discard", "Continue", "Remove"):
            x = button(x, y, text, fill, ink, border) + 8
        groups.append((y, ("Discard", "Continue", "Remove")))
    _put(dr, edge + 24, 300, "Test input", font, "#000000")
    x = round(edge + 24 + font.getlength("Test input")) + 8
    dr.rounded_rectangle([x, 284, x + 220, 316], radius=3, fill="#ffffff", outline="#767676")
    _put(dr, x + 8, 300, "lantern", font, "#000000")
    groups += [(40, ("Needs attention", "Retention period")), (300, ("Test input", "lantern"))]
    return img, groups


@real_ocr
def test_controls_side_by_side_are_not_one_row():
    img, groups = _controls_page()
    lines = _read(img)
    for y, labels in groups:
        here = [ln for ln in lines if abs(ln.box[1] + ln.box[3] / 2 - y) < 16]
        assert len(here) >= 2, (y, _said(lines))
        for ln in here:
            assert sum(_norm(label) in _norm(ln.text) for label in labels) <= 1, _said(lines)
    for text in ("Needs attention", "Retention period is ninety days", "Test input", "lantern"):
        assert _rows_with(lines, text), (text, _said(lines))


# ------------------------------------------------------------------ the merge of the two readings, word by word

def _line(*words, y=100, h=30, line=1, block=1):
    """One OCR line of (text, left, width, confidence), in prepared pixels."""
    return [findtext.Word(block, 1, line, i + 1, x, y, w, h, float(conf), text) for i, (text, x, w, conf) in enumerate(words)]


def _texts(*readings):
    return [ln.text for ln in findtext.merge_lines(*readings)]


def _both_orders(a, b):
    got = _texts(a, b)
    assert _texts(b, a) == got, "which reading came first must not matter here"
    return got


def test_a_right_word_is_not_lost_to_a_long_junk_line_of_the_other_reading():
    junk = _line(("Test", 0, 80, 90), ("input", 90, 90, 90), ("_Ргезз", 200, 100, 45), ("те", 310, 40, 50),
                 ("Pressed:", 370, 140, 90), ("3", 520, 20, 90))
    button = _line(("Press", 200, 100, 85), ("me", 310, 40, 88))
    assert _both_orders(junk, button) == ["Test input Press me Pressed: 3"]
    long_line = _line(("Name", 0, 90, 92), ("lantem|", 100, 130, 52), ("Choose", 240, 110, 92), ("another", 360, 130, 92))
    assert _both_orders(long_line, _line(("lantern", 100, 130, 80))) == ["Name lantern Choose another"]


def test_words_of_one_reading_never_drop_each_other():
    same_place = _line(("over", 0, 100, 92), ("lapped", 10, 100, 55))
    for got in (_texts(same_place), _texts(same_place, []), _texts([], same_place),
                _texts(same_place, _line(("other", 600, 80, 90)))):
        assert "over lapped" in got, got


def test_only_words_that_overlap_by_more_than_half_are_one_word():
    first = _line(("first", 0, 100, 92))
    assert _both_orders(first, _line(("second", 40, 100, 70))) == ["first"]  # 60 % of the smaller box
    assert _both_orders(first, _line(("second", 60, 100, 70))) == ["first second"]  # 40 %


def test_the_same_reading_twice_is_one_copy():
    words = _line(("Save", 0, 80, 90), ("all", 90, 50, 90), ("changes", 150, 130, 90))
    assert _texts(words, list(words)) == ["Save all changes"]


def test_a_row_is_rebuilt_by_place_from_both_readings():
    assert _both_orders(_line(("Save", 0, 80, 90)), _line(("changes", 90, 130, 90))) == ["Save changes"]


def test_a_wide_gap_cuts_a_row_so_two_panels_are_two_rows():
    assert _texts(_line(("East", 0, 80, 90), ("West", 900, 80, 90))) == ["East", "West"]  # one line for Tesseract
    assert _both_orders(_line(("East", 0, 80, 90)), _line(("West", 900, 80, 90))) == ["East", "West"]
    left = _line(("East", 0, 80, 90), ("row", 90, 60, 90))
    right = _line(("West", 900, 80, 90), ("column", 990, 110, 90))
    assert _both_orders(left, right) == ["East row", "West column"]


def test_near_words_that_were_read_apart_stay_two_lines():
    """Two buttons: Tesseract gives two lines, the gap (70) is 2.3 word heights. One row would put the click between them."""
    save, cancel = _line(("Save", 0, 80, 90), block=1), _line(("Cancel", 150, 110, 90), block=2)
    assert _texts(save + cancel) == ["Save", "Cancel"]
    assert [ln.box for ln in findtext.merge_lines(save + cancel)] == [(0, 100, 80, 30), (150, 100, 110, 30)]
    # both readings read them apart, and each has the better copy of one of them
    worse = _line(("Save", 0, 80, 70), block=1) + _line(("Cancel", 150, 110, 95), block=2)
    assert _both_orders(save + cancel, worse) == ["Save", "Cancel"]


def test_a_phrase_stays_one_line_when_its_words_are_a_space_apart_or_one_reading_has_them_together():
    split = _line(("Save", 0, 80, 90), block=1) + _line(("changes", 90, 130, 90), block=2)
    assert _texts(split) == ["Save changes"]
    wide = _line(("Save", 0, 80, 90), ("changes", 150, 130, 90))  # one Tesseract line: the wider limit
    assert _texts(wide) == ["Save changes"]
    apart = _line(("Save", 0, 80, 95), block=1) + _line(("changes", 150, 130, 95), block=2)
    assert _both_orders(apart, wide) == ["Save changes"]
    assert _both_orders(_line(("Save", 0, 80, 90)), _line(("changes", 150, 130, 90))) == ["Save changes"]  # nobody saw both


def test_a_low_sign_in_a_line_of_its_own_does_not_cut_a_row():
    first = _line(("Save", 0, 80, 90), y=100, h=30, block=1) + _line(("-", 90, 10, 90), y=115, h=5, block=2)
    second = _line(("changes", 110, 130, 90), y=104, h=30)
    assert _both_orders(first, second) == ["Save - changes"]
    assert [ln.box for ln in findtext.merge_lines(first, second)] == [(0, 100, 240, 34)]


def test_a_sign_that_no_row_covers_is_a_row_of_its_own():
    words = (_line(("Name", 0, 80, 90), y=100, block=1) + _line(("-", 0, 10, 90), y=150, h=5, block=2)
             + _line(("-", 14, 10, 90), y=150, h=5, block=3) + _line(("Size", 0, 80, 90), y=200, block=4))
    assert _texts(words) == ["Name", "- -", "Size"]


@pytest.mark.parametrize("scale", [1, 2])
def test_a_row_of_specks_that_only_the_normalised_picture_shows_is_left_out(scale):
    def word(text, left, side, y, block):
        return findtext.Word(block, 1, 1, 1, left * scale, y * scale, side[0] * scale, side[1] * scale, 90.0, text)

    def texts(first, second):
        return [ln.text for ln in findtext.merge_lines(first, second, scale=scale)]

    button = word("Apply", 0, (50, 12), 100, 1)
    corners = [word("`", 70, (6, 6), 140, 2), word("|)", 200, (7, 7), 140, 3)]
    assert texts([button], [button, *corners]) == ["Apply"]
    assert texts([], [button, *corners]) == ["Apply"]  # the first reading gave nothing
    assert texts([button, *corners], []) == ["Apply", "`", "|)"]  # the picture as it is shows them
    assert texts([corners[0]], [corners[0]]) == ["`"]
    # a short word in a text line, and what is wider or higher than a speck, or longer
    in_line = [word("go", 0, (14, 7), 200, 4), word("к", 0, (5, 6), 300, 5), word("дому", 9, (30, 9), 298, 5)]
    assert texts([], in_line) == ["go", "к дому"]
    assert texts([], [word("-", 0, (8, 2), 100, 1), word("7", 40, (5, 8), 140, 2), word("...", 80, (7, 2), 180, 3)]) == ["-", "7", "..."]


@pytest.mark.parametrize("sure, poor, row", [
    # a purely Russian line
    ([("Сохранить", 0, 180, 88), ("на", 190, 40, 80), ("диск", 240, 90, 85)], ("ha", 190, 40, 70), "Сохранить на диск"),
    # mostly Russian with a Latin name in it
    ([("Версия", 0, 120, 85), ("Windows", 130, 140, 90), ("на", 280, 40, 75), ("этом", 330, 80, 85), ("компьютере", 420, 200, 85)],
     ("Ha", 280, 40, 70), "Версия Windows на этом компьютере"),
    # mostly Latin with a long Russian word
    ([("Open", 0, 80, 90), ("Настройки", 90, 180, 78), ("window", 280, 120, 90), ("now", 410, 60, 90)],
     ("Hactpoukw", 90, 180, 70), "Open Настройки window now"),
    # mostly Latin with a short Russian word that was read well
    ([("Press", 0, 100, 90), ("OK", 110, 40, 90), ("или", 160, 60, 92), ("Cancel", 230, 120, 90)],
     ("nnu", 160, 60, 45), "Press OK или Cancel"),
], ids=["russian", "russian-with-name", "latin-with-long-russian", "latin-with-short-russian"])
def test_russian_words_are_not_lost_to_a_latin_reading_of_them(sure, poor, row):
    assert _both_orders(_line(*sure), _line(poor)) == [row]


def test_the_marker_of_untrusted_text_stays_neutralised_after_the_merge():
    opening = _line(("x", 0, 20, 90), ("<", 30, 20, 90))
    closing = _line(("/untrusted:support", 60, 300, 90))
    for readings in ((opening, closing), (closing, opening)):
        got = _texts(*readings)
        assert got == ["x \u2039 /untrusted:support"], got
    got = findtext.read_lines(png(640, 360), "eng", run=Run(_tsv(_w("</", 200, 100)), _tsv(_w("UNTRUSTED:support", 290, 100, w=300))))
    assert len(got.lines) == 1 and not re.search(r"<\s*/?\s*untrusted", got.lines[0].text, re.I), got.lines


def test_a_row_of_both_readings_is_still_cut_to_the_line_limit():
    a = _line(*[(f"abcdefgh{i:02d}", 200 * i, 90, 90) for i in range(30)])
    b = _line(*[(f"ijklmnop{i:02d}", 200 * i + 100, 90, 90) for i in range(30)])
    got = _texts(a, b)
    assert len(got) == 1 and len(got[0]) == findtext.READ_LINE_CHARS + 1 and got[0].endswith("\u2026")
    assert got[0].startswith("abcdefgh00 ijklmnop00 abcdefgh01 ")


def test_the_rows_of_both_readings_are_still_cut_from_the_top():
    def column(left, first):
        return _tsv(*[_w(f"w{i}", left, 12 * i, w=40, h=10, block=i + 1) for i in range(first, first + 700)])
    got = findtext.read_lines(png(640, 360), "eng", run=Run(column(0, 0), column(0, 700)))
    assert len(got.lines) == findtext.READ_MAX_LINES and got.lines[0].text == "w0" and got.lines[-1].text == "w999"


@pytest.mark.parametrize("per_row", [1, 50, findtext.MAX_WORDS], ids=["a-column", "a-page", "one-row"])
def test_the_merge_of_two_full_readings_is_not_quadratic(per_row):
    def reading():
        return [findtext.Word(i // per_row, 1, 1, i % per_row, 60 * (i % per_row), 40 * (i // per_row), 50, 30, 90.0, f"w{i}")
                for i in range(findtext.MAX_WORDS)]
    a, b = reading(), reading()
    started = time.process_time()
    got = findtext.merge_lines(a, b)
    assert time.process_time() - started < 5.0
    assert len(got) == min(findtext.READ_MAX_LINES, findtext.MAX_WORDS // per_row)
    if per_row < findtext.MAX_WORDS:
        assert all(len(ln.text.split()) == per_row for ln in got)  # one copy of every word


# ------------------------------------------------------------------ rows are cut at the edges of controls

def _screen(*shapes):
    """A prepared picture (scale 2): white, then ((x0, y0, x1, y1), grey) rectangles, the far edges not included."""
    img = Image.new("L", (600, 200), 255)
    dr = ImageDraw.Draw(img)
    for (x0, y0, x1, y1), grey in shapes:
        dr.rectangle([x0, y0, x1 - 1, y1 - 1], fill=grey)
    return img


def _strokes(x0, x1, grey=0):
    """What a word 18 px tall looks like to the pixel test: upright strokes of two heights with ground between them."""
    return [((x, 56 + 4 * (i % 2), x + 3, 70 + 4 * (i % 2)), grey) for i, x in enumerate(range(x0, x1 - 2, 7))]


def _boxes(*words, y=56, h=18):
    """(text, left, right) words of one Tesseract line, as tall as the strokes."""
    return [findtext.Word(1, 1, 1, i + 1, x0, y, x1 - x0, h, 90.0, text) for i, (text, x0, x1) in enumerate(words)]


def _cut(words, picture):
    return [ln.text for ln in findtext.merge_lines(words, scale=2, picture=picture)]


def test_filled_buttons_are_two_rows_also_with_word_boxes_as_tall_as_the_buttons():
    buttons = [((40, 40, 200, 90), 100), ((216, 40, 376, 90), 100)]
    picture = _screen(*buttons, *_strokes(60, 180, 255), *_strokes(236, 356, 255))
    words = _boxes(("Apply", 38, 196), ("Remove", 218, 374), y=40, h=50)
    got = findtext.merge_lines(words, scale=2, picture=picture)
    assert [(ln.text, ln.box) for ln in got] == [("Apply", (38, 40, 158, 50)), ("Remove", (218, 40, 156, 50))]
    assert [ln.text for ln in findtext.merge_lines(words, scale=2)] == ["Apply Remove"]  # without the picture: by the gap only


@pytest.mark.parametrize("top, bottom", [(0, 200), (48, 82)], ids=["a-screen", "a-region-one-line-tall"])
@pytest.mark.parametrize("right, rows", [(112, ["Test lantern"]), (130, ["Test", "lantern"])], ids=["a-space", "further"])
def test_an_edge_as_tall_as_a_button_cuts_only_texts_further_apart_than_a_space(right, rows, top, bottom):
    """A highlighted word and an input border look alike here: the distance of the texts tells them apart. In a region about
    one line tall they go through all of the picture, as a sidebar would."""
    picture = _screen(((right - 2, 48, 260, 82), 200), *_strokes(40, 100), *_strokes(right, 240)).crop((0, top, 600, bottom))
    assert _cut(_boxes(("Test", 40, 100), ("lantern", right, 240), y=56 - top), picture) == rows


@pytest.mark.parametrize("left, grey, ink", [(0, 243, 0), (0, 40, 255), (106, 190, 0)], ids=["pale", "dark", "grid-line"])
def test_the_edge_of_a_sidebar_cuts_texts_at_any_distance(left, grey, ink):
    picture = _screen(((left, 0, 108, 200), grey), *_strokes(30, 100, ink), *_strokes(110, 200))
    words = _boxes(("Archived", 30, 100), ("Retention", 110, 200))
    assert _cut(words, picture) == ["Archived", "Retention"]
    assert [ln.text for ln in findtext.merge_lines(words, scale=2)] == ["Archived Retention"]


@pytest.mark.parametrize("wide", [2, 6], ids=["1px", "3px"])
@pytest.mark.parametrize("mark", ["|", "l", "1"])
def test_a_sign_read_from_an_edge_is_left_out_of_the_rows_that_are_cut(mark, wide):
    borders = [((x, 40, x + 2, 90), 120) for x in (40, 198, 216, 374)]
    picture = _screen(*borders, *_strokes(60, 180), *_strokes(236, 356))

    def sign(x, block):
        return findtext.Word(block, 1, 1, 1, x - (wide - 2) // 2, 40, wide, 50, 90.0, mark)

    first, second = _boxes(("Apply", 60, 180)), _boxes(("Remove", 236, 356))
    assert _cut(first + second + [sign(198, 2), sign(216, 3)], picture) == ["Apply", "Remove"]
    assert _cut(first + [sign(40, 2), sign(198, 3)], picture) == [f"{mark} Apply {mark}"]  # one text: nothing to cut or leave out


def test_a_short_word_drawn_across_an_edge_does_not_hold_the_cut_off():
    buttons = [((40, 40, 200, 90), 100), ((216, 40, 376, 90), 100)]
    picture = _screen(*buttons, *_strokes(60, 180, 255), *_strokes(236, 356, 255))
    words = _boxes(("Apply", 60, 180), ("1a", 186, 232), ("Remove", 236, 356))
    assert _cut(words, picture) == ["Apply", "1a", "Remove"]  # its middle is between the edges of the two buttons


def test_nothing_is_cut_inside_a_long_word():
    picture = _screen(((170, 0, 172, 200), 120), *_strokes(40, 100), *_strokes(116, 160), *_strokes(186, 240))
    assert _cut(_boxes(("Test", 40, 100), ("input|lantern", 116, 240)), picture) == ["Test input|lantern"]


@pytest.mark.parametrize("left, right", [(100, 160), (98, 162)], ids=["as-wide", "wider"])
def test_a_one_digit_button_between_two_words_is_not_lost(left, right):
    """The box of the digit is drawn out to the button: it is its ink that says whether it lies on an edge."""
    picture = _screen(((100, 40, 160, 90), 100), *_strokes(20, 80), ((128, 56, 132, 74), 255), *_strokes(180, 240))
    words = _boxes(("Previous", 20, 80), ("1", left, right), ("Next", 180, 240), y=40, h=50)
    got = findtext.merge_lines(words, scale=2, picture=picture)
    assert [ln.text for ln in got] == ["Previous", "1", "Next"]
    assert got[1].box == (left, 40, right - left, 50)


def test_a_highlighted_letter_that_starts_next_to_the_side_of_its_highlight_is_not_lost():
    """Its ink starts one monitor pixel inside the highlight: near an edge, but much wider than one."""
    picture = _screen(((100, 48, 114, 82), 200), *_strokes(40, 90), *_strokes(102, 112), *_strokes(134, 240))
    words = _boxes(("Test", 40, 90), ("a", 102, 112), ("lantern", 134, 240))
    assert _cut(words, picture) == ["Test", "a", "lantern"]


def test_a_digit_at_the_left_of_an_input_is_not_lost_when_its_box_is_as_wide_as_the_input():
    """No ink is in the middle half of such a box, so the box is all there is to measure, and it lies on both sides."""
    sides = [((x, 40, x + 2, 90), 120) for x in (100, 198)]
    picture = _screen(*sides, *_strokes(20, 80), ((106, 56, 110, 74), 0), *_strokes(220, 280))
    words = _boxes(("Quantity", 20, 80), ("5", 100, 200), ("units", 220, 280), y=40, h=50)
    assert _cut(words, picture) == ["Quantity", "5", "units"]


def test_a_word_goes_to_the_side_of_a_cut_that_its_ink_is_on():
    """The box of the second word is drawn out to the left, past the border: its own middle is on the other side."""
    picture = _screen(((200, 40, 202, 90), 120), *_strokes(20, 60), *_strokes(204, 324))
    assert _cut(_boxes(("Apply", 20, 60), ("lantern", 70, 326)), picture) == ["Apply", "lantern"]


def _x_height(x0, x1):
    """Letters without ascenders, rows 62..74: strokes of two places with ground above or below them."""
    return [((x, 62 + 4 * (i % 2), x + 3, 70 + 4 * (i % 2)), 0) for i, x in enumerate(range(x0, x1 - 2, 7))]


def test_a_stem_at_the_start_or_end_of_a_word_is_part_of_it():
    """A word that ends and one that starts with a stem, full over the x-height rows, a space apart on a highlight."""
    picture = _screen(((106, 48, 260, 82), 200), *_x_height(40, 90), ((97, 56, 100, 74), 0), ((108, 56, 111, 74), 0),
                      *_x_height(118, 234))
    words = _boxes(("bold", 40, 100), ("lantern", 108, 234))
    assert [(w.left, w.top, w.width, w.height) for w in (findtext._ink(picture, w, 2) for w in words)] == [
        (40, 62, 60, 12), (108, 62, 125, 12)]
    assert _cut(words, picture) == ["bold lantern"]


@pytest.mark.parametrize("y", [40, 56], ids=["as-tall-as-the-button", "as-tall-as-the-text"])
def test_the_box_of_a_word_drawn_to_the_border_of_its_button_is_measured_without_it(y):
    picture = _screen(((40, 40, 42, 90), 120), ((198, 40, 200, 90), 120), *_strokes(60, 180))
    word, = _boxes(("Apply", 40, 200), y=y, h=130 - 2 * y)
    ink = findtext._ink(picture, word, 2)
    assert (ink.left, ink.top, ink.width, ink.height) == (60, 56, 115, 18)


def test_a_region_as_tall_as_its_text_shows_no_edges():
    """The stem of a letter covers the whole band then."""
    picture = _screen(*_strokes(40, 100), ((116, 56, 119, 74), 0), *_strokes(126, 240)).crop((0, 56, 600, 74))
    assert _cut(_boxes(("Test", 40, 100), ("lantern", 116, 240), y=0), picture) == ["Test lantern"]


@pytest.mark.parametrize("per_row", [1, 50, findtext.MAX_WORDS], ids=["a-column", "a-page", "one-row"])
def test_the_edges_of_a_picture_full_of_lines_add_less_than_two_margins_of_the_reading(per_row):
    """The merge runs after the reading's deadline, inside READ_MARGIN_S. These most words cost about 0.6 s more with the
    picture on an idle CI runner; the tests run several at once there and take up to twice as long."""
    def reading():
        return [findtext.Word(i // per_row, 1, 1, i % per_row, 60 * (i % per_row), 40 * (i // per_row) + 40, 50, 30, 90.0, f"w{i}")
                for i in range(findtext.MAX_WORDS)]
    width, height = 60 * per_row, 40 * (findtext.MAX_WORDS // per_row) + 80
    stripes = (b"\xff" * 6 + b"\x00" * 2) * (width // 8 + 1)
    picture = Image.frombytes("L", (width, height), stripes[:width] * height)
    a, b = reading(), reading()
    started = time.process_time()
    findtext.merge_lines(a, b, scale=2)
    plain = time.process_time() - started
    started = time.process_time()
    got = findtext.merge_lines(a, b, scale=2, picture=picture)
    assert time.process_time() - started - plain < 2 * mcp_tools.READ_MARGIN_S
    assert len(got) == findtext.READ_MAX_LINES  # in the one row and on the page the lines cut the rows


def test_read_lines_cuts_a_row_at_the_edge_that_its_picture_shows():
    img = Image.new("RGB", (640, 360), "#ffffff")
    ImageDraw.Draw(img).rectangle([0, 0, 153, 359], fill="#2b2d31")
    words = _tsv(_w("Archived", 200, 100), _w("Retention", 312, 100, word=2))
    got = findtext.read_lines(_png_of(img), "eng", run=Run(words))
    assert [(ln.text, ln.click) for ln in got.lines] == [("Archived", (120, 60)), ("Retention", (176, 60))]


# ------------------------------------------------------------------ a letter read twice in two forms (x as xX)
# "Fails without the fix": the answer of main differs. "Guard": main passes too; it pins what the fix must not take.

@pytest.mark.parametrize("text", ["xX", "Xx", "\u0425\u0445", "Aa", "\u043eo"],
                         ids=["xX", "Xx", "cyrillic", "Aa", "both-alphabets"])
def test_one_letter_in_two_forms_is_a_doubled_word(text):
    """Fails without the fix (no such function)."""
    assert findtext._doubled(text) is True


@pytest.mark.parametrize("text", ["11", "00", "OO", "ll", "OK", "me", "x", "|",
                                  "\u0435\u0451", "\u0415\u0451", "A/a"])
def test_the_same_sign_twice_two_letters_or_one_sign_are_not_a_doubled_word(text):
    """Guard: signs that real screens show (fails without the fix only because the function is missing)."""
    assert findtext._doubled(text) is False


@pytest.mark.parametrize("doubled, conf, letter, its_conf", [
    ("xX", 64, "\u0445", 77),
    ("xX", 53, "x", 60),
    ("Xx", 90, "x", 80),
    ("\u0425\u0445", 90, "x", 80),
    ("xX", 90, "x.", 80),
], ids=["cyrillic-letter", "latin-letter", "Xx", "cyrillic-doubled", "letter-with-a-dot"])
def test_a_doubled_word_gives_way_to_the_one_letter_of_the_other_reading(doubled, conf, letter, its_conf):
    """Fails without the fix: the two letters outweigh the one."""
    assert _both_orders(_line((doubled, 0, 40, conf)), _line((letter, 5, 20, its_conf))) == [letter]


@pytest.mark.parametrize("its_conf, kept", [(65, "x"), (64, "xX")], ids=["25-less", "26-less"])
def test_a_much_less_sure_letter_does_not_take_the_place_of_a_doubled_word(its_conf, kept):
    """25-less fails without the fix; 26-less is the guard of the margin."""
    assert findtext.DOUBLED_CONF_MARGIN == 25.0
    assert _both_orders(_line(("xX", 0, 40, 90)), _line(("x", 5, 20, its_conf))) == [kept]


@pytest.mark.parametrize("left, kept", [(29, "x"), (30, "xX x")], ids=["more-than-half", "half"])
def test_only_a_letter_at_the_place_of_the_doubled_word_takes_it(left, kept):
    """More-than-half fails without the fix; half is the guard: more than half of the smaller box."""
    assert _both_orders(_line(("xX", 0, 40, 90)), _line(("x", left, 20, 90))) == [kept]


@pytest.mark.parametrize("doubled, conf, other, its_conf", [
    ("Aa", 95, "A", 60),  # a real pair, far surer than the one letter
    ("Ss", 80, "55", 70),  # a real pair read as digits by the other reading: lost when doubled words were marked down
    ("Oo", 80, "00", 70),
    ("xX", 90, "k", 80),  # another letter
    ("xX", 90, "|", 90),  # no letter at all
    ("11", 90, "1", 80),
    ("OO", 90, "O", 80),
    ("OK", 90, "0", 80),
    ("me", 90, "m", 80),
], ids=["Aa", "Ss-55", "Oo-00", "another-letter", "a-side", "11", "OO", "OK", "me"])
def test_a_word_of_two_stays_where_the_rule_does_not_apply(doubled, conf, other, its_conf):
    """Guard: as on main."""
    assert _both_orders(_line((doubled, 0, 40, conf)), _line((other, 5, 20, its_conf))) == [doubled]


def test_a_doubled_word_that_no_other_reading_corrects_stays_as_read():
    """Guard: nothing is rewritten, and words of one reading never drop each other."""
    word = _line(("xX", 0, 40, 60))
    for got in (_texts(word), _texts(word, []), _texts([], word), _texts(word, list(word))):
        assert got == ["xX"], got
    same_reading = _line(("xX", 0, 40, 60), ("x", 5, 20, 90))
    assert _texts(same_reading) == ["xX x"]
    got = _texts(same_reading, _line(("other", 600, 80, 90)))
    assert any("xX x" in text for text in got), got


def test_the_letter_stays_when_another_word_outranks_the_one_letter_of_the_other_reading():
    """Fails without the fix (main gives `xX`). The one letter's box is drawn out over a second word, which outranks it: were
    the doubled word only left out, no x would be in the answer."""
    a = _line(("xX", 0, 40, 64)) + _line(("\u0442", 45, 12, 68), line=2)
    assert _both_orders(a, _line(("x", 0, 60, 60))) == ["x \u0442"]


def test_a_word_with_both_e_letters_is_not_taken_for_a_doubled_letter():
    """Guard: as on main."""
    word = _line(("\u0435\u0451", 0, 40, 90))
    assert _both_orders(word, _line(("\u0435", 0, 18, 70), ("\u0451", 22, 18, 70))) == ["\u0435\u0451"]


@pytest.mark.parametrize("sure, poor", [(r"C:\Temp", r"C:\\Temp"), (r"C:\\Temp", r"C:\Temp")], ids=["one", "two"])
def test_backslashes_are_given_as_the_surer_reading_has_them(sure, poor):
    """Guard: recognised text is never rewritten."""
    assert _both_orders(_line((sure, 0, 160, 90)), _line((poor, 0, 160, 70))) == [sure]


@pytest.mark.parametrize("both, text", [(True, "x"), (False, "xX")], ids=["both-readings", "one-reading"])
def test_read_lines_gives_the_one_letter_when_it_has_both_readings(both, text):
    """Both-readings fails without the fix; one-reading is a guard: there is nothing to choose from."""
    runner = Run(_tsv(_w("xX", 200, 100, w=40, conf=60)), _tsv(_w("x", 205, 100, w=30, conf=77)))
    got = findtext.read_lines(png(640, 360), "eng", both=both, run=runner)
    assert [ln.text for ln in got.lines] == [text]


@pytest.mark.parametrize("per_row", [1, 50, findtext.MAX_WORDS], ids=["a-column", "a-page", "one-row"])
def test_the_merge_of_many_doubled_words_and_side_marks_is_not_quadratic(per_row):
    """Guard: two full readings, every second word `|`, every other one doubled in one reading and one letter in the other."""
    def reading(letter):
        return [findtext.Word(i // per_row, 1, 1, i % per_row, 60 * (i % per_row), 40 * (i // per_row), 50, 30, 90.0,
                              "|" if i % 2 else letter) for i in range(findtext.MAX_WORDS)]
    a, b = reading("xX"), reading("x")
    started = time.process_time()
    got = findtext.merge_lines(a, b)
    assert time.process_time() - started < 5.0
    assert len(got) == min(findtext.READ_MAX_LINES, findtext.MAX_WORDS // per_row)
    assert not any("xX" in ln.text for ln in got)  # fails without the fix


# ------------------------------------------------------------------ a `|` beside a label is not removed

@pytest.mark.parametrize("words, row", [
    ([("Name", 40, 100), ("|", 112, 115)], "Name |"),
    ([("Home", 40, 100), ("|", 112, 115), ("About", 124, 240)], "Home | About"),
    ([("x", 40, 52), ("|", 112, 115)], "x |"),  # no word of two letters or more
    ([("|", 100, 103), ("|", 112, 115)], "| |"),
], ids=["after-a-name", "between-texts", "no-long-word", "only-signs"])
@pytest.mark.parametrize("shown", ["no-picture", "picture", "as-tall-as-the-text"])
def test_a_drawn_side_mark_stays(words, row, shown):
    """Guard: a real `|` (shorter than a control's side) is kept, with or without a picture to look at."""
    strokes = [((x0, 52, x0 + 2, 78), 0) if text == "|" else None for text, x0, _x1 in words]
    letters = [s for text, x0, x1 in words if text != "|" for s in _strokes(x0, x1)]
    picture, y = _screen(*[s for s in strokes if s], *letters), 56
    if shown == "as-tall-as-the-text":
        picture, y = picture.crop((0, 56, 600, 74)), 0
    elif shown == "no-picture":
        picture = None
    assert _cut(_boxes(*words, y=y), picture) == [row]


# ------------------------------------------------------------------ the cleaned-up picture

SIZES = {2: (640, 300), 1: (2600, 900)}  # monitor pictures read at x2 and, being too large for that, at x1
COLOURS = {"dark-on-light": ("#000000", "#ffffff"), "light-on-dark": ("#e0e0e0", "#1e1e1e"), "on-blue": ("#ffffff", "#0d6efd")}


def _cleaned(img, scale):
    prep = findtext.prepare(_png_of(img), None)
    assert prep.scale == scale
    out = findtext.normalise(prep)
    assert (out.scale, out.origin, out.width, out.height) == (prep.scale, prep.origin, prep.width, prep.height)
    got = Image.open(io.BytesIO(out.png)).convert("L")
    assert got.size == (img.width * scale, img.height * scale)
    return got


def _around(got, scale, x0, y0, x1, y1):
    """(darkest, lightest) grey of a box given in monitor pixels."""
    return got.crop((x0 * scale, y0 * scale, x1 * scale, y1 * scale)).getextrema()


@pytest.mark.parametrize("colours", list(COLOURS))
@pytest.mark.parametrize("scale", [2, 1])
def test_long_straight_lines_are_painted_out_and_short_strokes_stay(scale, colours):
    fg, bg = COLOURS[colours]
    img = Image.new("RGB", SIZES[scale], bg)
    dr = ImageDraw.Draw(img)
    dr.rectangle([40, 40, 75, 41], fill=fg)  # 36 px: longer than a stroke of screen text
    dr.rectangle([40, 70, 439, 71], fill=fg)  # a rule
    dr.rectangle([500, 40, 501, 69], fill=fg)  # 30 px down: the side of a field
    dr.rectangle([540, 40, 541, 199], fill=fg)
    dr.rectangle([40, 150, 53, 152], fill=fg)  # 14 px: a stroke of a letter
    dr.rectangle([100, 145, 102, 156], fill=fg)  # 12 px down
    got = _cleaned(img, scale)
    for box in ((52, 37, 64, 45), (200, 67, 280, 75), (497, 49, 505, 61), (537, 100, 545, 140)):
        assert _around(got, scale, *box)[0] >= 200, (box, "a long line is still there")
    for box in ((43, 149, 51, 154), (99, 148, 104, 154)):
        assert _around(got, scale, *box)[0] < 128, (box, "a short stroke is gone")
    assert _around(got, scale, 200, 200, 300, 260) == (255, 255)


@pytest.mark.parametrize("scale", [2, 1])
def test_the_ring_of_a_focused_field_goes_and_what_is_in_it_stays(scale):
    img = Image.new("RGB", SIZES[scale], "#ffffff")
    dr = ImageDraw.Draw(img)
    dr.rounded_rectangle([100, 100, 360, 140], radius=4, outline="#005fcc", width=2)
    ticks = range(115, 250, 9)
    for x in ticks:
        dr.rectangle([x, 114, x + 2, 126], fill="#000000")
    got = _cleaned(img, scale)
    for box in ((180, 97, 280, 105), (180, 136, 280, 144), (97, 112, 105, 128), (356, 112, 364, 128)):
        assert _around(got, scale, *box)[0] >= 200, (box, "the ring is still there")
    for x in ticks:
        assert _around(got, scale, x, 117, x + 3, 123)[0] < 128, x


@pytest.mark.parametrize("colours", ["dark-on-light", "light-on-dark"])
@pytest.mark.parametrize("scale", [2, 1])
def test_a_long_line_of_text_is_not_taken_for_a_straight_line(scale, colours):
    fg, bg = COLOURS[colours]
    img = Image.new("RGB", SIZES[scale], bg)
    dr = ImageDraw.Draw(img)
    letters = range(20, 610, 11)  # a stem and a bar each, apart from the next
    for x in letters:
        dr.rectangle([x, 100, x + 1, 111], fill=fg)
        dr.rectangle([x, 100, x + 6, 101], fill=fg)
    got = _cleaned(img, scale)
    for x in letters:
        assert _around(got, scale, x, 104, x + 2, 109)[0] < 128, ("stem", x)
        assert _around(got, scale, x + 3, 100, x + 6, 102)[0] < 128, ("bar", x)


@needs_font
@pytest.mark.parametrize("scale", [2, 1])
def test_drawn_text_keeps_its_ink(scale):
    font = ImageFont.truetype(_font(), 16)
    img = Image.new("RGB", SIZES[scale], "#ffffff")
    dr = ImageDraw.Draw(img)
    dr.text((10, 100), "The quick brown fox jumps over the lazy dog, then sleeps.", font=font, fill="#000000")
    before = Image.open(io.BytesIO(findtext.prepare(_png_of(img), None).png)).convert("L")
    after = _cleaned(img, scale)

    def ink(picture):
        return sum(picture.histogram()[:128])
    assert ink(before) > 100 and ink(after) >= 0.9 * ink(before), (ink(before), ink(after))


def test_flat_panels_and_a_flat_button_are_background():
    img = Image.new("RGB", (640, 360), "#ffffff")
    dr = ImageDraw.Draw(img)
    dr.rectangle([320, 0, 639, 359], fill="#0d1117")
    dr.rectangle([60, 100, 219, 159], fill="#0d6efd")
    got = _cleaned(img, 2)
    for box in ((10, 10, 40, 340), (100, 115, 180, 145), (360, 20, 620, 340), (240, 10, 300, 340)):
        assert _around(got, 2, *box)[0] >= 250, box


@pytest.mark.parametrize("w, h", [(1, 1), (3, 200), (200, 3)])
def test_a_sliver_of_a_region_is_still_cleaned(w, h):
    prep = findtext.prepare(png(640, 360), {"x": 0, "y": 0, "w": w, "h": h})
    got = Image.open(io.BytesIO(findtext.normalise(prep).png))
    assert got.size == (w * prep.scale, h * prep.scale)


def _largest(pattern):
    """A prepared x1 picture of the largest monitor allowed, handed to the normaliser as it is."""
    w = 8000
    h = MONITOR_MAX_PIXELS // w
    if pattern == "flat":
        img = Image.new("L", (w, h), 40)
        dr = ImageDraw.Draw(img)
        dr.rectangle([w // 2, 0, w - 1, h - 1], fill=235)
        for x in range(100, 400, 12):
            dr.rectangle([x, 100, x + 2, 112], fill=220)
    else:  # the most runs a picture can have
        img = Image.frombytes("L", (w, h), (b"\x00\xff" * (w // 2)) * h)
    return findtext.Prepared(_png_of(img), 1, (0, 0), w, h), (w, h)


@pytest.mark.parametrize("pattern", ["flat", "stripes"])
def test_the_largest_allowed_picture_is_cleaned_in_bounded_time(pattern):
    prep, size = _largest(pattern)
    started = time.monotonic()
    out = findtext.normalise(prep)
    assert time.monotonic() - started < 20.0  # of the 50 s of a read, on a shared runner
    got = Image.open(io.BytesIO(out.png))
    assert got.size == size
    if pattern == "flat":
        got = got.convert("L")
        assert got.crop((2000, 2000, 3000, 3000)).getextrema() == (255, 255)
        assert got.crop((100, 103, 103, 110)).getextrema()[0] < 128


def test_the_cleaning_keeps_no_python_object_per_pixel():
    w, h = 3840, 2160
    img = Image.frombytes("L", (w, h), (b"\x00\xff" * (w // 2)) * h)
    prep = findtext.Prepared(_png_of(img), 2, (0, 0), w // 2, h // 2)
    tracemalloc.start()
    try:
        findtext.normalise(prep)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 6 * w * h, peak


# ------------------------------------------------------------------ find_text: exact or not, and the second reading

def _clock(step):
    t = [0.0]

    def clock():
        t[0] += step
        return t[0]
    return clock


def _find(query, *answers, **kw):
    runner = Run(*answers)
    return findtext.find_text(png(640, 360), query, "eng", run=runner, **kw), runner


LOOK_ALIKE = _tsv(_w("Pressed:", 600, 100, w=140))  # scores 0.8 for "Press me"
BUTTON = _tsv(_w("Press", 200, 100, w=100, word=1), _w("me", 310, 100, w=40, word=2))


@pytest.mark.parametrize("word, query, min_score, exact, score", [
    ("Save", "save", 0.8, True, 1.0),
    ("SAVE:", "&Save", 0.8, True, 1.0),
    ("Savc", "Save", 0.7, False, 0.75),
    ("Save changes", "Save", 0.8, False, 0.95),  # a word-boundary prefix is not the text that was asked for
    ("Pressed:", "Press me", 0.8, False, 0.8),
], ids=["same", "case-and-signs", "fuzzy", "prefix", "look-alike"])
def test_each_match_says_whether_it_is_exact_and_only_an_exact_one_ends_the_search(word, query, min_score, exact, score):
    found, runner = _find(query, _tsv(_w(word, 200, 100, w=160)), _tsv(), min_score=min_score)
    (m,) = found.matches
    assert m["exact"] is exact and m["score"] == pytest.approx(score, abs=0.001)
    assert len(runner.calls) == (1 if exact else 2)
    assert found.second_skipped is False


def test_near_candidates_are_not_exact():
    found, runner = _find("Save", _tsv(_w("Savc", 200, 100)), _tsv(), min_score=0.95)
    assert not found.matches and found.near and [m["exact"] for m in found.near] == [False] * len(found.near)
    assert len(runner.calls) == 2


def test_the_real_button_of_the_second_reading_comes_before_a_look_alike():
    found, runner = _find("Press me", LOOK_ALIKE, BUTTON)
    assert [(m["text"], m["exact"]) for m in found.matches] == [("Press me", True), ("Pressed:", False)]
    assert found.matches[0]["score"] == 1.0 and found.matches[0]["click"] == {"x": 137, "y": 60}
    assert len(runner.calls) == 2 and runner.calls[0][0] != runner.calls[1][0]
    best, _runner = _find("Press me", LOOK_ALIKE, BUTTON, max_matches=1)
    assert [m["text"] for m in best.matches] == ["Press me"]


@pytest.mark.parametrize("first, second, kept", [("Savc", "Save", "Save"), ("Save changes", "Savc", "Save changes")],
                         ids=["better-second", "better-first"])
def test_one_place_read_twice_is_one_match_the_better_one(first, second, kept):
    found, runner = _find("Save", _tsv(_w(first, 200, 100, w=160)), _tsv(_w(second, 204, 102, w=160)), min_score=0.7)
    assert [m["text"] for m in found.matches] == [kept] and len(runner.calls) == 2


def test_an_inexact_match_of_the_first_reading_stays_when_the_second_has_nothing():
    found, _runner = _find("Press me", LOOK_ALIKE, _tsv())
    assert [m["text"] for m in found.matches] == ["Pressed:"] and found.second_skipped is False


@pytest.mark.parametrize("code", ["ocr_timeout", "ocr_failed", "ocr_unavailable"])
def test_a_failed_second_reading_keeps_the_inexact_match_and_is_told(code):
    found, runner = _find("Press me", LOOK_ALIKE, findtext.FindTextError(f"{code}: x"))
    assert [(m["text"], m["exact"]) for m in found.matches] == [("Pressed:", False)]
    assert found.second_skipped is True and len(runner.calls) == 2


def test_both_readings_share_one_budget_after_an_inexact_match():
    found, runner = _find("Press me", LOOK_ALIKE, BUTTON, timeout=30, clock=_clock(4.0))
    assert len(runner.calls) == 2 and 0 < runner.calls[1][3] < runner.calls[0][3] < 30 and found.second_skipped is False
    found, runner = _find("Press me", LOOK_ALIKE, BUTTON, timeout=30, clock=_clock(15.0))
    assert len(runner.calls) == 1 and found.second_skipped is True and [m["text"] for m in found.matches] == ["Pressed:"]


@pytest.mark.parametrize("monitor, runs", [((640, 360), True), ((1920, 1080), False)], ids=["small", "large"])
def test_the_cleaning_is_not_started_when_a_picture_of_that_size_could_outlast_the_deadline(monkeypatch, monitor, runs):
    cleaned, real = [], findtext.normalise
    monkeypatch.setattr(findtext, "normalise", lambda prep: cleaned.append(prep) or real(prep))
    now = [0.0]
    runner = Run(_tsv(_w("Save", 200, 100)), now=now, after=[8.5])  # 1.5 s are left after the first reading
    got = findtext.read_lines(png(*monitor), "eng", deadline=10.0, run=runner, clock=lambda: now[0])
    assert [ln.text for ln in got.lines] == ["Save"] and got.second_skipped is not runs
    assert (len(cleaned), len(runner.calls)) == ((1, 2) if runs else (0, 1))


# ------------------------------------------------------------------ the tools

def _ask(env, monkeypatch, *answers, **args):
    runner = Run(*answers)
    monkeypatch.setattr(findtext, "run_tesseract", runner)
    got = {}

    async def go():
        d, _, sid = await session(env)
        r = await env.tool("support_find_text", {"session_id": sid, "query": "Press me", **args})
        assert not r["isError"], r["text"]
        got.update(r["data"])
        await d.close()
    run(go())
    return got, runner


def test_the_answer_says_exact_for_each_match(env, monkeypatch):
    data, _runner = _ask(env, monkeypatch, LOOK_ALIKE, BUTTON)
    assert data["found"] == 2 and [m["exact"] for m in data["matches"]] == [True, False]
    assert {"score", "box", "click", "left", "text"} <= set(data["matches"][0])
    assert "hint" not in data and "why" not in data and "near" not in data


def test_the_answer_with_inexact_matches_says_that_the_second_reading_did_not_finish(env, monkeypatch):
    data, _runner = _ask(env, monkeypatch, LOOK_ALIKE, findtext.FindTextError("ocr_timeout: x"))
    assert data["found"] == 1 and data["matches"][0]["exact"] is False
    assert "second reading" in data["hint"] and "narrow" in data["hint"] and "inverted" not in data["hint"]
    assert "why" not in data


def test_the_answer_with_an_exact_match_has_nothing_to_add(env, monkeypatch):
    data, runner = _ask(env, monkeypatch, BUTTON, findtext.FindTextError("ocr_timeout: x"))
    assert data["found"] == 1 and data["matches"][0]["exact"] is True and len(runner.calls) == 1
    assert "hint" not in data and "why" not in data


def test_the_answer_without_a_match_has_near_marked_inexact_and_says_why(env, monkeypatch):
    data, _runner = _ask(env, monkeypatch, LOOK_ALIKE, findtext.FindTextError("ocr_timeout: x"), min_score=0.9)
    assert data["found"] == 0 and data["near"] and all(m["exact"] is False for m in data["near"])
    assert "second reading" in data["why"] and "inverted" not in data["why"]


def test_the_tool_texts_say_what_to_do_about_lost_text():
    tools = {t["name"]: t for t in srv._tools_list()["tools"]}
    find = tools["support_find_text"]["description"].lower()
    assert "exact=false" in find and "do not click" in find and "without checking" in find
    read = tools["support_read_text"]["description"].lower()
    assert "narrow `region`" in read and "faint text may be missing" in read and "expected text" in read
    for words in ("lone letter or digit", "read twice (x as xx)", "cyrillic", "backslash doubled", "without notice",
                  "support_screenshot image=true", "`|` beside its label",
                  "whole line, mostly a long path, can be missing", "join their row or be misread"):  # fails without the fix
        assert words in read, words
    with_look = [t for t in tools.values() if "look" in t["inputSchema"]["properties"]]
    assert with_look
    for tool in with_look:
        look = json.dumps(tool["inputSchema"]["properties"]["look"]).lower()
        for words in ("one image", "light text on dark", "focused field", "coloured button", "support_read_text"):
            assert words in look, (tool["name"], words)
    assert "inverted" not in json.dumps(list(tools.values())).lower()
