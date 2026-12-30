# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Scratch measurement (not for merge): the fix candidates against main, on the drawn pictures of tools/ocr_heldout.py plus new
ones (groups ``new_*``), and on the Edge pictures of tools/ocr_short_pages.py (``--edge``). The variants are switches of the
checkout's findtext.py; ``main`` is origin/main's file, ``head`` is the checkout with every switch off. Tesseract runs once per
prepared picture and is shared by all variants."""
from __future__ import annotations

import argparse
import io
import json
import multiprocessing
import os
import random
import statistics
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, "tools")
sys.path.insert(0, "server/src")
import ocr_heldout as H  # noqa: E402
import ocr_short_probe as P  # noqa: E402

# (up, down) of B9: from the job "bound" (--bound)
PAST = tuple(float(v) for v in os.environ.get("SIDE_BOUND", "0,0").split(","))
A = {"A3": {"DOUBLED_RULE": 3}, "A4": {"DOUBLED_RULE": 4}}
B = {"B1": {"SIDE_MARKS": 1}, "B6": {"SIDE_MARKS": 1, "SIDE_WHOLE": 1}, "B7": {"SIDE_MARKS": 1, "SIDE_STEP": 1},
     "B8": {"SIDE_MARKS": 1, "SIDE_WHOLE": 1, "SIDE_STEP": 1}, "B9": {"SIDE_MARKS": 1, "SIDE_WHOLE": 1, "SIDE_PAST": PAST}}
NEW_B = ("B6", "B7", "B8", "B9")
CONSTS = {**A, **B, **{f"{a}+{b}": {**A[a], **B[b]} for a in A for b in NEW_B}}
H.VARIANTS = {"main": ("origin/main", {}, None), "head": ("HEAD", {}, None),
              **{n: ("HEAD", c, None) for n, c in CONSTS.items()}}
FIND = ("main", "head", *CONSTS)
STRINGS: list = []  # (font, string) of every piped string
ROWS: dict[str, list] = {}
FOLD = str.maketrans("АВЕКМНОРСТХУаеорсухк", "ABEKMHOPCTXYaeopcyxk")


def setup():
    H.setup()
    H.NORM = H.MODS["head"].normalize
    for tag, mod in H.MODS.items():
        ROWS[tag] = []

        def _line(part, _real=mod._line, _rows=ROWS[tag]):
            _rows.append([(p.word.text, p.word.left, p.word.top, p.word.width, p.word.height) for p in part])
            return _real(part)

        mod._line = _line


def read(tag, data, both):
    """(ReadResult, rows of (word text, x0, y0, x1, y1) in monitor pixels)"""
    ROWS[tag].clear()
    res = H.MODS[tag].read_lines(data, H.LANG, both=both, run=H.run_cached, deadline=time.monotonic() + 600.0)
    s = H.STATE["scale"]
    return res, [[(t, x / s, y / s, (x + w) / s, (y + h) / s) for t, x, y, w, h in row] for row in ROWS[tag]]


def find(tag, data, q):
    res = H.MODS[tag].find_text(data, q, H.LANG, run=H.run_cached, timeout=600.0, max_matches=10)
    return res, json.dumps([res.matches, res.near], ensure_ascii=False, sort_keys=True)


def on(word, cx, y, tol):
    _, x0, y0, x1, y1 = word
    return x0 - tol <= cx <= x1 + tol and y0 - tol <= y <= y1 + tol


def pipe_counts(rows, pipes):
    """pipes: drawn (cx, y, size). Returns (counts, indices of the drawn ones a word with `|` lies on, the stray rows)"""
    kept = {i for i, (cx, y, size) in enumerate(pipes)
            if any("|" in w[0] and on(w, cx, y, max(4, size * 0.3)) for row in rows for w in row)}
    c, shown = Counter(), []
    for row in rows:
        stray = [w for w in row if w[0] == "|" and not any(on(w, cx, y, max(4, size * 0.3)) for cx, y, size in pipes)]
        if not stray:
            continue
        sizes = [sum(ch.isalnum() for ch in w[0]) for w in row]
        if not any(sizes):
            c["pipe_only_rows"] += 1
            continue
        c["stray_rows"] += 1
        c["stray_words"] += len(stray)
        c["stray_rows_text2"] += max(sizes) >= 2
        shown.append(" ".join(w[0] for w in row))
    c["pipes_drawn"], c["pipes_kept"] = len(pipes), len(kept)
    return c, kept, shown


def words_of(rows):
    return Counter(w[0] for row in rows for w in row if w[0] != "|")


def at_place(rows, x0, x1, y):
    here = [w for row in rows for w in row if x0 - 3 <= (w[1] + w[3]) / 2 <= x1 + 3 and w[2] - 3 <= y <= w[4] + 3]
    return " ".join(w[0] for w in sorted(here, key=lambda w: w[1]))


# ------------------------------------------------------------------ new pictures
def piped(p, x, y, s, f, fg):
    """a drawn string; every `|` of it that stands alone is recorded as a real one"""
    width = p.text(x, y, s, f, fg)
    STRINGS.append((f, s))
    pos = 0
    for word in s.split():
        i = s.index(word, pos)
        pos = i + len(word)
        if word == "|":
            p.pipes.append((x + (f.getlength(s[:i]) + f.getlength(s[:pos])) / 2, y, f.size))
    return width


def pic(group, name, w, h, bg):
    p = H.Pic(group, name, w, h, bg)
    p.pipes, p.exact = [], False
    return p


PIPE_LINES = ["Home | About | Contact", "new | use | more", "men | women", "see more | view as", "рус | eng", "вид | окно",
              "Name |", "Status | Type |", "View | Edit | Page", "| Owner | Size"]
FONTS = ("lib", "carlito", "roboto", "noto", "ubuntu", "serif")


def g_pipe_text(rng):
    k = 0
    for f in FONTS:
        for size in (12, 13, 14, 16, 18, 20, 24):
            dark = k % 3 == 1
            k += 1
            bg, fg = ("#1e1e1e", "#dddddd") if dark else ("#ffffff", "#111111")
            fo = H.font(f, size)
            lh = round(size * 2.3)
            p = pic("new_pipe_text", f"{f}{size}", 1000, lh * 10 + 60, bg)
            for i, s in enumerate(PIPE_LINES):
                piped(p, 24, 30 + i * lh, s, fo, fg)
            for i, gap in enumerate((8, 12, 16, 24)):
                x, y = 520, 30 + i * 2 * lh
                for s in rng.choice((("Home", "|", "About"), ("new", "|", "use"), ("Name", "|"), ("Open", "|", "Close"))):
                    x += piped(p, round(x), y, s, fo, fg) + gap
            yield p


def g_pipe_cells(rng):
    cells = ["Name |", "Size | Type", "| Owner", "see | use", "Total |", "new | old", "Да | Нет", "Date | Time", "A | B", "Free |"]
    k = 0
    for f in FONTS:
        for size in (12, 13, 14, 16, 18):
            dark = k % 4 == 1
            k += 1
            bg, fg, grid = ("#181a1b", "#d8d4cf", "#6a6f72") if dark else ("#ffffff", "#1a1a1a", "#808080")
            fo = H.font(f, size)
            rh, cw = round(size * rng.choice((1.6, 1.9, 2.3))), size * 11
            p = pic("new_pipe_cells", f"{f}{size}", 3 * cw + 41, 5 * rh + 41, bg)
            for i, s in enumerate(rng.sample(cells, 10) + rng.sample(cells, 5)):
                x, y = 20 + (i % 3) * cw, 20 + (i // 3) * rh + rh / 2
                piped(p, x + rng.choice((3, 6, 10)), y, s, fo, fg)
            for i in range(6):
                p.d.line([20, 20 + rh * i, 20 + 3 * cw, 20 + rh * i], fill=grid)
            for i in range(4):
                p.d.line([20 + cw * i, 20, 20 + cw * i, 20 + rh * 5], fill=grid)
            yield p


FILLS = {"outline": (None, "#111111", "#767676"), "grey": ("#efefef", "#111111", "#767676"), "blue": ("#0d6efd", "#ffffff", None),
         "red": ("#cf222e", "#ffffff", None), "outline_blue": (None, "#0d6efd", "#0d6efd"), "flat": ("#e0e0e0", "#111111", None)}


def button(p, x, y, h, w, radius, style):
    bg, fg, border = FILLS[style]
    p.d.rounded_rectangle([x, y - h // 2, x + w, y - h // 2 + h], radius=min(radius, h // 2), fill=bg, outline=border)
    return fg


def g_pipe_buttons(rng):
    labels = ["Home | About", "Save |", "| Save", "new | use", "Yes | No", "Open |", "Sort | Filter", "see | more"]
    for f, size in H.NEAR_FONTS:
        fo = H.font(f, size)
        for style in ("outline", "grey", "blue"):
            for radius in (0, 6):
                p = pic("new_pipe_buttons", f"{style}-{f}{size}-r{radius}", 1100, 5 * 64 + 20, "#ffffff")
                for i, h in enumerate((24, 28, 32, 40, 48)):
                    x, y = 20, 40 + i * 64
                    for s in rng.sample(labels, 4):
                        pad = rng.choice((4, 8, 16))
                        w = round(fo.getlength(s)) + 2 * pad
                        piped(p, x + pad, y, s, fo, button(p, x, y, h, w, radius, style))
                        x += w + rng.choice((8, 16, 40))
                yield p


def g_buttons(rng):
    words = H.BTN + ["Save", "Delete", "Refresh", "Cancel", "Press me", "Sign in", "OK", "new", "see", "menu"]
    for f, size in H.NEAR_FONTS:
        fo = H.font(f, size)
        for style in FILLS:
            for radius in (0, 6, 24):
                p = pic("new_buttons", f"{style}-{f}{size}-r{radius}", 1100, 6 * 62 + 20, "#ffffff")
                for i, h in enumerate((24, 28, 32, 36, 40, 48)):
                    x, y = 20, 36 + i * 62
                    for s in rng.sample(words, 5):
                        pad = rng.choice((8, 14, 24, 40))
                        w = round(fo.getlength(s)) + 2 * pad
                        p.text(x + pad, y, s, fo, button(p, x, y, h, w, radius, style))
                        x += w + rng.choice((8, 16, 24))
                yield p


PAIRS = ["Aa", "Oo", "Ss", "11", "00", "ll"]
MORE_PAIRS = ["Cc", "Vv", "Xx", "Zz", "Ww", "Uu"]
CYR_PAIRS = ["Аа", "Оо", "Сс", "Хх", "Вв", "Кк"]


def g_pairs(rng):
    k = 0
    for f in FONTS:
        for size in (11, 12, 13, 14, 16, 18, 20, 24):
            dark = k % 3 == 1
            k += 1
            bg, fg = ("#1e1e1e", "#dddddd") if dark else ("#ffffff", "#111111")
            fo = H.font(f, size)
            rh = round(size * 2.6)
            p = pic("new_pairs", f"{f}{size}", 800, rh * 6 + 40, bg)
            p.exact = True
            for row, pool in enumerate((PAIRS, MORE_PAIRS, CYR_PAIRS)):
                for i, s in enumerate(rng.sample(pool, len(pool))):
                    H.sign_item(p, 24 + i * 110 + rng.randrange(6), 24 + row * rh, s, fo, fg)
            for row, style in enumerate(("outline", "blue", "grey")):
                for i, s in enumerate(rng.sample(PAIRS, len(PAIRS))):
                    x, y = 24 + i * 110, 24 + (row + 3) * rh
                    w = max(round(size * 2.2), round(fo.getlength(s)) + 16)
                    colour = button(p, x, y, round(size * 2), w, 5, style)
                    H.sign_item(p, x + (w - fo.getlength(s)) / 2, y, s, fo, colour)
            yield p


EXTRA = [g_pipe_text, g_pipe_cells, g_pipe_buttons, g_buttons, g_pairs]


def pictures():
    """the pictures of tools/ocr_heldout.py unchanged (same seeds, same queries), then the new ones"""
    for p, q in H.all_pictures():
        yield p, q
    for gi, gen in enumerate(EXTRA):
        rng, qrng = random.Random(41000 + gi), random.Random(43000 + gi)
        for p in gen(rng):
            yield p, H.queries(p, qrng)


def rows_at(p, rows, strings):
    """the rows (word texts, height of the row box) that hold a drawn word of these strings (numbers as in H.layout)"""
    items = [[(x0, x1, y) for _, x0, x1, y, _ in item] for item in p.items] + [[(x0, x1, y)] for _, x0, x1, y, _ in p.shorts]
    marks = [((x0 + x1) / 2, y) for i in strings for x0, x1, y in items[i]]
    return [(" ".join(w[0] for w in row), round(max(w[4] for w in row) - min(w[2] for w in row))) for row in rows
            if any(on(w, cx, y, 4) for w in row for cx, y in marks)]


def bound():
    """how far a drawn real `|` reaches above and below the middle of the whole-word ink of the words beside it, in heights of
    the tallest of them (the measures of _without_side_marks), over every piped string with both; from the font metrics"""
    for gi, gen in enumerate(EXTRA[:3]):
        for _ in gen(random.Random(41000 + gi)):
            pass
    got = []
    for f, s in STRINGS:
        words = [w for w in s.split() if sum(ch.isalnum() for ch in w) >= 2]
        if "|" not in s.split() or not words:
            continue
        boxes, pipe = [f.getbbox(w) for w in words], f.getbbox("|")
        height = max(b[3] - b[1] for b in boxes)
        middle = statistics.median((b[1] + b[3]) / 2 for b in boxes)
        got.append(((middle - pipe[1]) / height, (pipe[3] - middle) / height, f.getname()[0], f.size, s))
    for k, name in enumerate(("up", "down")):
        values = sorted(g[k] for g in got)
        worst = max(got, key=lambda g: g[k])
        print(name, "of", len(got), "strings: median", round(values[len(values) // 2], 3), "p90",
              round(values[len(values) * 9 // 10], 3), "max", round(values[-1], 3), "at", worst[2:])
    return f"{max(g[0] for g in got):.3f},{max(g[1] for g in got):.3f}"


# ------------------------------------------------------------------ the time of a picture full of lines
def timing():
    """the test "picture full of lines" of server/tests/test_ocr_lost_text.py with every second word `|`: seconds the picture
    adds to the merge (CPU time, the best of 3)"""
    from PIL import Image

    main = H.MODS["main"]
    for per_row in (1, 50, main.MAX_WORDS):
        width, height = 60 * per_row, 40 * (main.MAX_WORDS // per_row) + 80
        stripes = (b"\xff" * 6 + b"\x00" * 2) * (width // 8 + 1)
        picture = Image.frombytes("L", (width, height), stripes[:width] * height)
        for tag, mod in H.MODS.items():
            if "+" in tag:
                continue
            added, lines = [], 0
            for _ in range(3):
                a, b = ([mod.Word(i // per_row, 1, 1, i % per_row, 60 * (i % per_row), 40 * (i // per_row) + 40, 50, 30, 90.0,
                                  "|" if i % 2 else f"w{i}") for i in range(mod.MAX_WORDS)] for _ in range(2))
                started = time.process_time()
                mod.merge_lines(a, b, scale=2)
                plain = time.process_time() - started
                started = time.process_time()
                lines = len(mod.merge_lines(a, b, scale=2, picture=picture))
                added.append(time.process_time() - started - plain)
            print(f"per_row {per_row} {tag}: picture adds {min(added):.2f} s, {lines} lines", flush=True)


# ------------------------------------------------------------------ why a real `|` is still lost
TRACED = ["new_pipe_buttons:blue-roboto14-r0", "new_pipe_buttons:grey-lib20-r6", "new_pipe_buttons:blue-roboto12-r0",
          "new_pipe_buttons:grey-carlito18-r0", "new_pipe_buttons:grey-ubuntu12-r0", "new_pipe_buttons:outline-noto16-r6",
          "new_pipe_buttons:outline-roboto14-r6", "new_pipe_cells:ubuntu13", "new_pipe_cells:serif12"]


def trace_doubled(dirs):
    """the Edge pictures where A4 leaves a place without a one-letter word: the words of both readings there, main's and A4's"""
    from PIL import Image

    names = ("r1/headless/rnd-100", "r1/headless/rnd-049", "r1/headless/rnd-118", "r1/headless/rnd-063")
    for path, _, name, _ in edge_jobs(dirs):
        if name not in names:
            continue
        data = Path(path).read_bytes()
        H.MEMO.clear()
        H.TSV.clear()
        out = {tag: read(tag, data, True)[1] for tag in ("main", "A4")}
        mod, s = H.MODS["A4"], H.STATE["scale"]
        mod.Image_open = lambda png: Image.open(io.BytesIO(png)).convert("L")
        prep = mod.prepare(data, None, None, max_pixels=mod.MONITOR_MAX_PIXELS)
        readings = [mod.parse_tsv(H.run_cached(png, H.LANG, 11)) for png in (prep.png, mod.normalise(prep).png)]
        kept = [[w for ws in mod.confident_lines(r) for w in ws] for r in readings]
        doubled = [w for r in kept for w in r if mod._doubled(w.text)]
        for d in doubled:
            box = mod._union([d])
            print(f"{name}: doubled {d.text!r} at {tuple(round(v / s, 1) for v in box)}")
            for k, r in enumerate(kept):
                print(f"   reading {k}: " + str([(w.text, round(w.conf), tuple(round(v / s, 1) for v in mod._union([w])))
                                                for w in r if mod._overlaps(box, mod._union([w]))]))
            for tag, rows in out.items():
                near = [[w[0] for w in row] for row in rows
                        if any(abs((w[1] + w[3]) / 2 - (d.left + d.width / 2) / s) < 6
                               and abs((w[2] + w[4]) / 2 - (d.top + d.height / 2) / s) < 8 for w in row)]
                print(f"   {tag} rows there: {near}", flush=True)
            for o in [w for r in kept for w in r if mod._letters(w) == 1 and mod._overlaps(box, mod._union([w]))]:
                big = mod._union([o])
                for k, r in enumerate(kept):
                    print(f"   over the one-letter box, reading {k}: "
                          + str([(w.text, round(w.conf), tuple(round(v / s, 1) for v in mod._union([w])))
                                 for w in r if mod._overlaps(big, mod._union([w]))]))
                for label, picture in (("no picture", None), ("picture", mod.Image_open(prep.png))):
                    lines = mod.merge_lines(*readings, scale=s, picture=picture)
                    print(f"   A4 merge, {label}: " + str([ln.text for ln in lines if mod._overlaps(big, ln.box)]), flush=True)


def trace(dirs):
    """for B6, B8, B9: every `|` left out that lies on a drawn real one, with what the rule saw (monitor pixels, x y w h)"""
    pics = [(p.name, H.png_of(p.img), p.pipes) for p, _ in pictures() if p.name in TRACED]
    for path, info, name, _ in edge_jobs(dirs):
        if name.endswith("f-250"):
            pipes = [(e["ink"][0] + e["ink"][2] / 2, e["ink"][1] + e["ink"][3] / 2, 20) for e in info["els"] if e["text"] == "|"]
            pics.append((name, Path(path).read_bytes(), pipes))
    for tag in ("B6", "B8", "B9"):
        mod, seen = H.MODS[tag], []

        def wrapped(part, picture, scale, _real=mod._without_side_marks, _mod=mod, _seen=seen):
            out = _real(part, picture, scale)
            stay = {id(p) for p in out}
            _seen += [(part, p.word, picture, scale) for p in part if id(p) not in stay]
            return out

        mod._without_side_marks = wrapped
        for name, data, pipes in pics:
            H.MEMO.clear()
            H.TSV.clear()
            for mode, both in (("full", True), ("look", False)):
                seen.clear()
                read(tag, data, both)
                for part, w, picture, s in seen:
                    mon = lambda v: (round(v.left / s), round(v.top / s), round(v.width / s), round(v.height / s))
                    box = (w.text, w.left / s, w.top / s, (w.left + w.width) / s, (w.top + w.height) / s)
                    near = [(round(cx), round(y), size) for cx, y, size in pipes if on(box, cx, y, max(4, size * 0.3))]
                    if not near:
                        continue
                    texts = [p.word for p in part if mod._letters(p.word) >= 2]
                    inks = [mod._ink_whole(picture, t, s) for t in texts]
                    height = max(i.height for i in inks)
                    middle = statistics.median(i.top + i.height / 2 for i in inks)
                    top, bottom = max(0, round(middle - mod.EDGE_REACH * height)), round(middle + mod.EDGE_REACH * height)
                    slack = mod.EDGE_SLACK * s
                    cols = sorted(mod._edges(picture, w.left - slack - s, w.left + w.width + slack + s, top, bottom, s))
                    cols = [x for x in cols if w.left - slack <= x <= w.left + w.width + slack]

                    def ground(a, b):
                        h = picture.crop((max(0, a), top, min(picture.width, b), bottom)).histogram()
                        return h.index(max(h))

                    grounds = [(ground(x - 4 * s, x - s), ground(x + s, x + 4 * s)) for x in (cols[:1] + cols[-1:])]
                    print(f"{tag} {mode} {name}: drawn {near} box {w.text!r} {mon(w)} texts "
                          f"{[(t.text, mon(i)) for t, i in zip(texts, inks)]} height {height / s} band {top / s}..{bottom / s} "
                          f"edge columns {[x / s for x in cols]} ground left/right of first and last {grounds}", flush=True)


# ------------------------------------------------------------------ one drawn picture
WORSE = ("lost", "shorts_lost", "joins", "splits", "junk_rows")


def one_picture(job):
    p, (present, absent) = job
    H.MEMO.clear()
    H.TSV.clear()
    data = H.png_of(p.img)
    pipes, exact = getattr(p, "pipes", []), getattr(p, "exact", False)
    ids = {(i, j) for i, item in enumerate(p.items) for j in range(len(item))}
    cropped = p.group in H.CROPPED
    stats, seen, details = {}, {}, defaultdict(list)
    name_of = lambda i: " ".join(t[0] for t in p.items[i]) if i < len(p.items) else p.shorts[i - len(p.items)][0]
    for tag in H.MODS:
        st = stats[tag] = Counter(pictures=1, words=len(ids), shorts=len(p.shorts))
        cur = seen[tag] = {}
        for mode, both in (("full", True), ("look", False)):
            res, rows = read(tag, data, both)
            got, junk_w, junk_r, junk = H.score_junk(p, res)
            sh = H.read_shorts(p, res)
            joins, splits = ({}, {}) if cropped else H.layout(p, res)
            pipe, kept, stray = pipe_counts(rows, pipes)
            reads = [at_place(rows, x0, x1, y) for _, x0, x1, y, _ in p.shorts] if exact else []
            cur[mode] = dict(got=got, sh=sh, pairs=H.pairs_in_one_row(joins), joins=joins, splits=splits, junk=junk, kept=kept,
                             stray=stray, words=words_of(rows), reads=reads,
                             placed=rows)
            m = Counter(lost=len(ids - got), shorts_lost=len(p.shorts) - len(sh), joins=len(joins), splits=len(splits),
                        joins_click_between=sum(not ok for _, ok in joins.values()))
            if not cropped:
                m.update(junk_words=junk_w, junk_rows=junk_r)
            m.update(pipe)
            if exact:
                for (s, *_), r in zip(p.shorts, reads):
                    kind = s if s in PAIRS[:3] else "other"
                    m[f"exact_{kind}"] += r.translate(FOLD) == s.translate(FOLD)
                    m[f"drawn_{kind}"] += 1
            for k, v in m.items():
                st[f"{mode}_{k}"] += v
        if tag in FIND:
            for q, there in [(q, True) for q in present] + [(q, False) for q in absent]:
                res, whole = find(tag, data, q)
                cur.setdefault("find", {})[q] = whole
                boxes = H.where(p, H.NORM(q)) if there else []
                st["find_exact_wrong"] += sum(m["score"] >= 1.0 and not H.inside(m, boxes) for m in res.matches) if there or not cropped else 0
                if there:
                    st["find_present"] += 1
                    st["find_right"] += bool(res.matches) and H.inside(res.matches[0], boxes)
                else:
                    st["find_absent"] += 1
                    st["find_absent_hit"] += bool(res.matches)
    for tag in H.MODS:
        if tag == "main":
            continue
        st = stats[tag]
        for mode in ("full", "look"):
            old, new = seen["main"][mode], seen[tag][mode]
            key = f"{tag}|{mode}"
            for k in WORSE:
                if st[f"{mode}_{k}"] > stats["main"][f"{mode}_{k}"]:
                    details[f"{key}|worse_{k}"].append(f"{p.name}: {stats['main'][f'{mode}_{k}']} -> {st[f'{mode}_{k}']}")
            for i, j in sorted(old["got"] - new["got"]):
                details[f"{key}|broken"].append(f"{p.name}: word {p.items[i][j][0]!r}")
            for i in sorted(old["sh"] - new["sh"]):
                details[f"{key}|broken"].append(f"{p.name}: short {p.shorts[i][0]!r}")
            st[f"{mode}_broken"] += len(old["got"] - new["got"]) + len(old["sh"] - new["sh"])
            st[f"{mode}_gained"] += len(new["got"] - old["got"]) + len(new["sh"] - old["sh"])
            fresh = new["pairs"] - old["pairs"]
            st[f"{mode}_joins_new"] += len(fresh)
            for (a, b), (text, _) in new["joins"].items():
                if (min(a, b), max(a, b)) in fresh:
                    details[f"{key}|new_join"].append(f"{p.name}: {text!r}; main rows {rows_at(p, old['placed'], (a, b))}")
            st[f"{mode}_splits_new"] += len(set(new["splits"]) - set(old["splits"]))
            for i in sorted(set(new["splits"]) - set(old["splits"])):
                details[f"{key}|new_split"].append(f"{p.name}: {name_of(i)!r} -> {new['splits'][i]}; main rows "
                                                   f"{rows_at(p, old['placed'], (i,))}")
            for i in sorted(old["kept"] - new["kept"]):
                cx, y, _ = pipes[i]
                details[f"{key}|pipe_lost"].append(f"{p.name}: at {round(cx)},{round(y)} main {at_place(old['placed'], cx - 60, cx + 60, y)!r}"
                                                   f" -> {at_place(new['placed'], cx - 60, cx + 60, y)!r}")
            st[f"{mode}_pipes_lost"] += len(old["kept"] - new["kept"])
            gone, came = old["words"] - new["words"], new["words"] - old["words"]
            if gone or came:
                st[f"{mode}_pictures_words_changed"] += 1
                details[f"{key}|words_changed"].append(f"{p.name}: -{sorted(gone.elements())} +{sorted(came.elements())}")
            for (s, *_), a, b in zip(p.shorts, old["reads"], new["reads"]):
                if a != b:
                    ok_a, ok_b = a.translate(FOLD) == s.translate(FOLD), b.translate(FOLD) == s.translate(FOLD)
                    details[f"{key}|pair_read"].append(f"{p.name}: drawn {s!r} main {a!r} -> {b!r}")
                    if ok_a and not ok_b:
                        st[f"{mode}_exact_lost"] += 1
                        details[f"{key}|exact_lost"].append(f"{p.name}: drawn {s!r} main {a!r} -> {b!r}")
        if tag in FIND:
            diff = [q for q, v in seen[tag].get("find", {}).items() if seen["main"]["find"].get(q) != v]
            st["find_differs"] += len(diff)
            details[f"{tag}|find|differs"] += [f"{p.name}: {q!r}" for q in diff]
    for mode in ("full", "look"):
        details[f"main|{mode}|stray_examples"] += [f"{p.name}: {r!r}" for r in seen["main"][mode]["stray"][:1]]
        for tag in B:
            details[f"{tag}|{mode}|stray_left"] += [f"{p.name}: {r!r}" for r in seen[tag][mode]["stray"]]
    return p.group, p.name, stats, dict(details)


# ------------------------------------------------------------------ one Edge picture
EDGE_QUERIES = ["Press me", "x", "3", "C:\\Temp\\demo\\report42.txt", "Refresh", "Delete", "Save", "Cancel", "lantern", "OK",
                "Network status", "Format partition"]


def one_edge(job):
    path, info, name, mode_of = job
    H.MEMO.clear()
    H.TSV.clear()
    data = Path(path).read_bytes()
    stats, seen, details = {}, {}, defaultdict(list)
    pipes = [(e["ink"][0] + e["ink"][2] / 2, e["ink"][1] + e["ink"][3] / 2, 20) for e in info["els"] if e["text"] == "|"]
    for tag in H.MODS:
        st = stats[tag] = Counter(pictures=1)
        cur = seen[tag] = {}
        for mode, both in (("full", True), ("look", False)):
            res, rows = read(tag, data, both)
            words = [w for row in rows for w in row]
            m = Counter()
            labels = {}
            for case, el in P.targets(info).items():
                rect = el["ink"] if case != "press" else el["box"]
                near = [w for w in words if rect[0] - 2 <= (w[1] + w[3]) / 2 <= rect[0] + rect[2] + 2
                        and rect[1] - 2 <= (w[2] + w[4]) / 2 <= rect[1] + rect[3] + 2]
                texts = [w[0] for w in sorted(near, key=lambda w: w[1])]
                cx, cy = rect[0] + rect[2] / 2, rect[1] + rect[3] / 2
                row = [ln.text for ln in res.lines if ln.box[0] <= cx <= ln.box[0] + ln.box[2]
                       and ln.box[1] <= cy <= ln.box[1] + ln.box[3]]
                label, symptom = P.outcome(case, texts, row)
                labels[case] = label
                m[f"{case}_symptom"] += symptom
                m[f"{case}_right"] += label == "read"
                if case == "x":
                    m["x_one_letter"] += H.NORM(" ".join(texts)) == "x"
            lost = []
            for e in info["els"]:
                if e["text"] == "|":
                    continue
                bx, by, bw, bh = e["box"]
                here = Counter(H.NORM(" ".join(w[0] for w in words if bx - 8 <= (w[1] + w[3]) / 2 <= bx + bw + 8
                                               and by - 4 <= (w[2] + w[4]) / 2 <= by + bh + 4)).split())
                missing = Counter(H.NORM(e["text"]).split()) - here
                lost += [f"{e['id']}:{t}" for t in missing.elements()]
            pipe, kept, stray = pipe_counts(rows, pipes)
            m.update(pipe)
            m["words_lost"] = len(lost)
            m["pictures_with_stray"] = bool(stray)
            m["rows"] = len(rows)
            for k, v in m.items():
                st[f"{mode}_{k}"] += v
            cur[mode] = dict(lost=Counter(lost), kept=kept, words=words_of(rows), stray=stray, labels=labels)
        if tag in FIND:
            cur["find"] = {q: find(tag, data, q)[1] for q in EDGE_QUERIES}
    for tag in H.MODS:
        if tag == "main":
            continue
        st = stats[tag]
        for mode in ("full", "look"):
            old, new, key = seen["main"][mode], seen[tag][mode], f"{tag}|{mode}"
            broke = old["kept"] - new["kept"]
            st[f"{mode}_pipes_lost"] += len(broke)
            details[f"{key}|pipe_lost"] += [f"{name}: pipe at {pipes[i]}" for i in broke]
            for x in (new["lost"] - old["lost"]).elements():
                st[f"{mode}_broken"] += 1
                details[f"{key}|broken"].append(f"{name}: {x}")
            st[f"{mode}_gained"] += sum((old["lost"] - new["lost"]).values())
            gone, came = old["words"] - new["words"], new["words"] - old["words"]
            if gone or came:
                st[f"{mode}_pictures_words_changed"] += 1
                details[f"{key}|words_changed"].append(f"{name}: -{sorted(gone.elements())} +{sorted(came.elements())}")
        if tag in FIND:
            diff = [q for q in EDGE_QUERIES if seen["main"]["find"][q] != seen[tag]["find"][q]]
            st["find_differs"] += len(diff)
            details[f"{tag}|find|differs"] += [f"{name}: {q!r}" for q in diff]
    for mode in ("full", "look"):
        for tag in ("main", *B):
            details[f"{tag}|{mode}|stray_left"] += [f"{name}: {r!r}" for r in seen[tag][mode]["stray"]]
    return f"edge_{mode_of}", name, stats, dict(details)


def edge_jobs(dirs):
    jobs = []
    for d in map(Path, dirs):
        for mode in ("headless", "headed"):
            for png in sorted((d / mode).glob("*.png")):
                jobs.append((str(png), P.rects(d / "headless" / f"{png.stem}.dom"), f"{d.name}/{mode}/{png.stem}", mode))
    return jobs


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="out")
    ap.add_argument("--shard", type=int, default=0)
    ap.add_argument("--shards", type=int, default=1)
    ap.add_argument("--edge", nargs="*", help="directories with the shots of Edge")
    ap.add_argument("--bound", action="store_true")
    ap.add_argument("--timing", action="store_true")
    ap.add_argument("--trace", nargs="*", help="directories with the shots of Edge: why a real `|` is still lost")
    args = ap.parse_args()
    setup()
    if args.bound:
        value = bound()
        Path(args.out).mkdir(exist_ok=True)
        Path(args.out, "bound.txt").write_text(value, encoding="utf-8")
        print("SIDE_BOUND", value)
        return
    if args.trace is not None:
        trace_doubled(args.trace)
        trace(args.trace)
        return
    if args.timing:
        print("SIDE_BOUND", PAST)
        timing()
        return
    if args.edge:
        jobs, run = edge_jobs(args.edge), one_edge
    else:
        jobs, run = list(pictures()), one_picture
    jobs = [job for n, job in enumerate(jobs) if n % args.shards == args.shard]
    if not args.edge:
        for p, _ in jobs:
            p.__dict__.pop("d", None)  # an ImageDraw does not go to a worker process
    stats = defaultdict(lambda: defaultdict(Counter))  # group -> variant -> counts
    details = defaultdict(list)
    with ProcessPoolExecutor(os.cpu_count(), mp_context=multiprocessing.get_context("fork")) as pool:
        for n, (group, name, st, det) in enumerate(pool.map(run, jobs)):
            for tag, c in st.items():
                stats[group][tag].update(c)
            for k, v in det.items():
                details[k] += v
            if n % 100 == 0:
                print(n, "of", len(jobs), name, flush=True)
    Path(args.out).mkdir(exist_ok=True)
    kind = "edge" if args.edge else "drawn"
    Path(args.out, f"{kind}{args.shard}.json").write_text(json.dumps({"stats": stats, "details": details}, ensure_ascii=False),
                                                          encoding="utf-8")


if __name__ == "__main__":
    main()
