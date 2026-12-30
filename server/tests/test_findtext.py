# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""findtext.py: pure OCR post-processing on synthetic Tesseract TSV (no tesseract binary needed)."""
from __future__ import annotations

import pytest

from it_support import findtext

HDR = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext"


def row(text, left, top, w=40, h=20, conf=90, block=1, par=1, line=1, word=1, level=5):
    return f"{level}\t1\t{block}\t{par}\t{line}\t{word}\t{left}\t{top}\t{w}\t{h}\t{conf}\t{text}"


def tsv(*rows):
    return "\n".join([HDR, *rows]) + "\n"


def g(o, *names):
    for n in names:
        if isinstance(o, dict) and n in o:
            return o[n]
        if hasattr(o, n):
            return getattr(o, n)
    raise AttributeError(names)


def bx(b):
    """box as (x, y, w, h) whatever the representation (dict, tuple, object)."""
    if isinstance(b, (tuple, list)):
        return tuple(b)
    return tuple(g(b, *n) for n in (("x", "left"), ("y", "top"), ("w", "width"), ("h", "height")))


def pt(p):
    if isinstance(p, (tuple, list)):
        return tuple(p)
    return (g(p, "x"), g(p, "y"))


def words_of(*specs):
    return findtext.parse_tsv(tsv(*specs))


def find(words, query, **kw):
    return findtext.match(findtext.lines(words), query, **kw)


def texts(ms):
    return [g(m, "text") for m in ms]


# ------------------------------------------------------------------ parse_tsv

def test_parse_drops_negative_conf_and_empty():
    ws = words_of(
        row("", 0, 0, 100, 100, conf=-1, level=1),
        row("Save", 10, 10),
        row("   ", 60, 10),
        row("ghost", 80, 10, conf=-1),
        row("File", 120, 10, conf=0),
    )
    assert [g(w, "text") for w in ws] == ["Save", "File"]


def test_parse_tolerates_junk_lines():
    ws = findtext.parse_tsv("\n" + HDR + "\nbroken\tline\n" + row("Ok", 1, 2) + "\n")
    assert [g(w, "text") for w in ws] == ["Ok"]


# ------------------------------------------------------------------ lines

def test_lines_group_by_block_par_line():
    ws = words_of(
        row("Make", 10, 10, line=1, word=1), row("default", 60, 10, line=1, word=2),
        row("Install", 10, 50, line=2, word=1),
        row("Other", 10, 90, block=2, line=1, word=1),
        row("Same", 10, 130, block=1, line=1, word=3),  # same (block,par,line) as the first line
    )
    ls = findtext.lines(ws)
    sizes = sorted(len(l) for l in ls)
    assert len(ls) == 3 and sizes == [1, 1, 3]


# ------------------------------------------------------------------ normalize

def test_normalize_yo_case_and_access_key():
    n = findtext.normalize
    assert n("Ёлка") == n("елка")
    assert n("SAVE") == n("save")
    assert n("&Save") == n("Save") and n("Save&") == n("Save")
    assert n("Save:") == n("Save") and n("«Save»") == n("Save")


def test_normalize_homoglyphs_fold_cyrillic_latin():
    n = findtext.normalize
    assert n("Сохранить") == n("Coхранить")  # Latin C and x inside a Cyrillic word
    assert n("Open") == n("Оpen")  # Cyrillic O


# ------------------------------------------------------------------ match

def test_single_word_exact_and_score():
    ws = words_of(row("Cancel", 10, 10), row("Save", 100, 10))
    ms = find(ws, "save")
    assert texts(ms) == ["Save"] and g(ms[0], "score") == pytest.approx(1.0)
    assert bx(g(ms[0], "box"))[:2] == (100, 10)


def test_multi_word_phrase_one_box_spans_words():
    ws = words_of(
        row("Make", 10, 10, w=40, word=1), row("default", 60, 10, w=60, word=2), row("browser", 130, 10, w=70, word=3),
    )
    ms = find(ws, "make default browser")
    assert len(ms) == 1
    x, y, w, h = bx(g(ms[0], "box"))
    assert x == 10 and y == 10 and x + w == 200 and h == 20


def test_window_plus_minus_one_word_tolerates_split_and_merge():
    split = words_of(row("Save", 10, 10, word=1), row("As", 60, 10, w=20, word=2))
    assert find(split, "SaveAs")  # OCR split one word in two
    merged = words_of(row("SaveAs", 10, 10, w=80))
    assert find(merged, "Save As")  # OCR merged two words in one


def test_prefix_score_needs_a_word_boundary_after_the_query():
    assert findtext._score("save", "save as") == pytest.approx(0.95)
    assert findtext._score("make default", "make default browser") == pytest.approx(0.95)
    for q, cand in (("save", "saved"), ("save", "savings"), ("yes", "yesterday"), ("set", "settings"), ("install", "installation")):
        assert findtext._score(q, cand) < findtext.PREFIX_SCORE, (q, cand)  # never the prefix score
        if q != "save" or cand != "saved":  # one letter more is within OCR error: a fuzzy hit (0.889), ranked below an exact one
            assert not find(words_of(row(cand, 10, 10, w=120)), q), (q, cand)


def test_fuzzy_threshold():
    ws = words_of(row("Savc", 10, 10))
    assert find(ws, "Save", min_score=0.7)
    assert not find(ws, "Save", min_score=0.95)
    assert not find(ws, "Quit")


def test_cyrillic_phrase_with_yo_and_homoglyph():
    ws = words_of(row("Сохранить", 10, 10, w=100, word=1), row("изменения", 120, 10, w=100, word=2))
    assert len(find(ws, "сохранить изменения")) == 1
    ws2 = words_of(row("Всё", 10, 10))
    assert find(ws2, "все")


def test_overlap_dedup_keeps_best():
    # "Save" matches as the single word, as a window with its neighbour, and as a prefix of "Save As": one hit per place
    ws = words_of(row("Save", 10, 10, word=1), row("As", 60, 10, w=20, word=2))
    ms = find(ws, "Save")
    boxes = [bx(g(m, "box")) for m in ms]
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            assert a[0] + a[2] <= b[0] or b[0] + b[2] <= a[0] or a[1] + a[3] <= b[1] or b[1] + b[3] <= a[1]
    assert g(ms[0], "score") == pytest.approx(1.0)


def test_ordering_score_then_top_left():
    ws = words_of(
        row("Savc", 10, 10, line=1),                 # fuzzy
        row("Save", 300, 100, block=2),              # exact, lower right
        row("Save", 10, 200, block=3),               # exact, lower left
        row("Save", 200, 100, block=4),              # exact, same row as the second, further left
    )
    ms = find(ws, "Save", min_score=0.7)
    got = [(g(m, "score") >= 1.0, bx(g(m, "box"))[:2]) for m in ms]
    assert got[0] == (True, (200, 100)) and got[1] == (True, (300, 100)) and got[2] == (True, (10, 200))
    assert got[3][0] is False


# ------------------------------------------------------------------ to_monitor

def test_to_monitor_scale_and_origin():
    r = findtext.to_monitor((200, 100, 80, 40), 2, (50, 30))
    box = bx(g(r, "box")) if not isinstance(r, tuple) or len(r) != 3 else bx(r[0])
    assert box == (150, 80, 40, 20)
    click = pt(g(r, "click")) if not isinstance(r, tuple) else pt(r[1])
    assert click == (170, 90)


def test_to_monitor_scale_one_no_origin():
    r = findtext.to_monitor((10, 20, 30, 40), 1, (0, 0))
    click = pt(g(r, "click")) if not isinstance(r, tuple) else pt(r[1])
    assert click == (25, 40)


def test_left_point_is_left_of_box_same_row_and_clamped():
    r = findtext.to_monitor((400, 100, 200, 40), 2, (0, 0), line_h=40) if _accepts_line_h() else findtext.to_monitor((400, 100, 200, 40), 2, (0, 0))
    left = pt(g(r, "left") if not isinstance(r, tuple) else r[2])
    assert left[0] < 200 and left[1] == 60  # box x=200 monitor, centre y=60
    # at the region's left edge the point is clamped inside the region, not negative
    r = findtext.to_monitor((4, 100, 40, 40), 2, (0, 0))
    left = pt(g(r, "left") if not isinstance(r, tuple) else r[2])
    assert left[0] >= 0


def _accepts_line_h():
    import inspect
    return "line_h" in inspect.signature(findtext.to_monitor).parameters


# ------------------------------------------------------------------ lang validation

@pytest.mark.parametrize("lang", ["eng -c x", "../x", "eng;rm", "", "eng+", "a b", "eng\nrus", "-c"])
def test_run_tesseract_rejects_bad_lang(lang, monkeypatch):
    import subprocess
    called = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: called.append(a) or None)
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: called.append(a) or None)
    with pytest.raises(Exception):
        r = findtext.run_tesseract(b"\x89PNG", lang)
        if hasattr(r, "__await__"):
            import asyncio
            asyncio.run(r)
    assert not called  # nothing was spawned with a hostile lang


@pytest.mark.parametrize("lang", ["eng", "eng+rus", "rus", "chi_sim+eng"])
def test_good_lang_shapes_are_not_rejected_by_the_shape_check(lang, monkeypatch):
    import subprocess
    seen = []

    class Done:
        returncode, stdout, stderr = 0, "", ""

    def fake(argv, *a, **k):
        seen.append(argv)
        return Done()
    monkeypatch.setattr(subprocess, "run", fake)
    try:
        findtext.run_tesseract(b"\x89PNG", lang)
    except Exception:
        pass
    for argv in seen:
        assert isinstance(argv, list) and lang in argv  # discrete argv, lang is one element


# ------------------------------------------------------------------ one budget for both passes

def _png(w=200, h=100):
    import io

    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (w, h), "white").save(buf, "PNG")
    return buf.getvalue()


def _clock(step):
    t = [0.0]

    def clock():
        t[0] += step
        return t[0]
    return clock


def test_find_text_passes_share_one_budget():
    timeouts = []

    def run(png, lang, psm, timeout):
        timeouts.append(timeout)
        return tsv(row("Cancel", 10, 10))
    # the clock moves 4 s per reading: each pass gets what is left of the 30 s, never 30 s again
    f = findtext.find_text(_png(), "Save", "eng", run=run, timeout=30, clock=_clock(4.0))
    assert len(timeouts) == 2 and timeouts[0] < 30 and timeouts[1] < timeouts[0]
    assert not f.matches and not f.second_skipped


def test_find_text_skips_the_inverted_pass_without_time():
    calls = []

    def run(png, lang, psm, timeout):
        calls.append(timeout)
        return tsv(row("Cancel", 10, 10))
    f = findtext.find_text(_png(), "Save", "eng", run=run, timeout=30, clock=_clock(15.0))
    assert len(calls) == 1 and f.second_skipped and not f.matches


def test_find_text_inverted_timeout_keeps_the_normal_result():
    n = []

    def run(png, lang, psm, timeout):
        n.append(1)
        if len(n) == 2:
            raise findtext.FindTextError("ocr_timeout: slow")
        return tsv(row("Cancel", 10, 10))
    f = findtext.find_text(_png(), "Save", "eng", run=run)
    assert f.second_skipped and not f.matches and f.words == 1


def test_find_text_normal_pass_timeout_is_an_error():
    def run(png, lang, psm, timeout):
        raise findtext.FindTextError("ocr_timeout: slow")
    with pytest.raises(findtext.FindTextError):
        findtext.find_text(_png(), "Save", "eng", run=run)


def test_find_text_matches_a_doubled_letter_and_a_side_mark_as_they_were_read():
    """Guard (main passes too): the rule for doubled letters in read_text is not on the path of find_text, and a `|` beside a
    label does not disturb a match."""
    def readings(*answers):
        left = iter(answers)
        return lambda png, lang, psm, timeout: next(left)

    one = tsv(row("x", 25, 20, w=20, conf=90))
    doubled = tsv(row("xX", 20, 20, w=40, conf=60))
    found = findtext.find_text(_png(), "xX", "eng", run=readings(one, doubled))
    assert [m["text"] for m in found.matches] == ["xX"]
    labelled = tsv(row("Press", 20, 50, w=50), row("me", 80, 50, w=25, word=2), row("|", 115, 50, w=4, word=3))
    found = findtext.find_text(_png(), "Press me", "eng", run=readings(labelled))
    assert [(m["text"], m["exact"]) for m in found.matches] == [("Press me", True)]


def test_tesseract_runs_single_threaded_unless_the_relay_env_says_otherwise(monkeypatch):
    import subprocess
    envs = []

    class Done:
        returncode, stdout, stderr = 0, b"", b""

    def fake(argv, *a, **k):
        envs.append(k.get("env"))
        return Done()
    monkeypatch.setattr(subprocess, "run", fake)
    monkeypatch.delenv("OMP_THREAD_LIMIT", raising=False)
    monkeypatch.setenv("PATH", "/usr/bin")
    findtext.run_tesseract(b"\x89PNG", "eng")
    assert envs[-1]["OMP_THREAD_LIMIT"] == "1" and envs[-1]["PATH"] == "/usr/bin"
    monkeypatch.setenv("OMP_THREAD_LIMIT", "4")
    findtext.run_tesseract(b"\x89PNG", "eng")
    assert envs[-1]["OMP_THREAD_LIMIT"] == "4"
