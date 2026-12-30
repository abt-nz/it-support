# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Scratch probe (not for merge): draw screen-like pictures, read them with the real Tesseract through findtext.py and
say for every drawn word where it is lost; try cheap preprocessing options and merge rules."""
from __future__ import annotations

import argparse
import io
import itertools
import os
import re
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field

from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageOps

sys.path.insert(0, "server/src")
from it_support import findtext as ft  # noqa: E402

LANG = "eng+rus"
ROOT = os.environ.get("PROBE_FONTS", "/usr/share/fonts")
FONTS = {"os": ROOT + "/truetype/open-sans/OpenSans-Regular.ttf", "dv": ROOT + "/truetype/dejavu/DejaVuSans.ttf"}


# ------------------------------------------------------------------ drawing
@dataclass
class Token:
    text: str
    item: str  # the expected text it belongs to
    panel: str
    cx: float
    cy: float


@dataclass
class Pic:
    name: str
    group: str
    img: Image.Image
    tokens: list = field(default_factory=list)


class Canvas:
    def __init__(self, name, group, w, h, bg):
        self.pic = Pic(name, group, Image.new("RGB", (w, h), bg))
        self.d = ImageDraw.Draw(self.pic.img)

    def text(self, x, y_mid, s, font, fg, panel="p", ct=False):
        """left x, vertical middle; records a ground-truth point per word"""
        asc, desc = font.getmetrics()
        y = round(y_mid - (asc + desc) / 2)
        if ct:
            cleartype(self.pic.img, x, y, s, font, fg)
        else:
            self.d.text((x, y), s, font=font, fill=fg)
        pos = 0
        for word in s.split(" "):
            i = s.index(word, pos)
            pos = i + len(word)
            x0, x1 = x + font.getlength(s[:i]), x + font.getlength(s[:pos])
            if ft.normalize(word):
                self.pic.tokens.append(Token(word, s, panel, (x0 + x1) / 2, y_mid))
        return font.getlength(s)


def cleartype(img, x, y, s, font, fg):
    """subpixel (RGB stripe) antialiasing, as a Windows browser draws it"""
    w, h = int(font.getlength(s)) + 6, sum(font.getmetrics()) + 4
    big = ImageFont.truetype(font.path, font.size * 3)
    m = Image.new("L", (w * 3, h * 3), 0)
    ImageDraw.Draw(m).text((0, 0), s, font=big, fill=255)
    m = m.resize((w * 3, h), Image.BOX).filter(ImageFilter.BoxBlur(0))
    chans = [m.transform((w, h), Image.AFFINE, (3, 0, c - 1, 0, 1, 0), Image.BILINEAR) for c in range(3)]
    base = img.crop((x, y, x + w, y + h))
    out = [Image.composite(Image.new("L", (w, h), fg_c), b, a) for fg_c, b, a in zip(rgb(fg), base.split(), chans)]
    img.paste(Image.merge("RGB", out), (x, y))


def rgb(c):
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))


def font(f, size):
    return ImageFont.truetype(FONTS[f], size)


LEFT = ["East row apple 111", "East row banana 222", "East row grape 555", "East row mango 777", "East row plum 999"]
RIGHT = ["West column cherry 333", "West column date 444", "West column lemon 666", "West column olive 888",
         "West column peach 121"]
THEMES = {  # light bg, light fg, dark bg, dark fg, pane border
    "t1": ("#ffffff", "#222222", "#1e1e1e", "#d4d4d4", None),
    "t2": ("#f3f3f3", "#333333", "#252526", "#cccccc", "#808080"),
    "t3": ("#ffffff", "#000000", "#0d1117", "#8b949e", "#30363d"),
    "t4": ("#e8e8e8", "#444444", "#2d2d30", "#f1f1f1", None),
}


def panels(size, f, theme, gap, pad=16, pitch=2.0, ct=False, skew=0):
    lbg, lfg, dbg, dfg, border = THEMES[theme]
    name = f"a-{f}{size}-{theme}-gap{gap}-pad{pad}" + ("-ct" if ct else "") + (f"-skew{skew}" if skew else "")
    c = Canvas(name, "a", 1895, 414, "#c8c8c8" if gap else lbg)
    fo = font(f, size)
    split = 952
    c.d.rectangle([0, 0, split - 1 - gap, 413], fill=lbg, outline=border)
    c.d.rectangle([split, 0, 1894, 413], fill=dbg, outline=border)
    for i, (l, r) in enumerate(zip(LEFT, RIGHT)):
        y = 30 + i * round(size * pitch)
        c.text(pad, y, l, fo, lfg, "L", ct)
        c.text(split + pad, y + skew, r, fo, dfg, "R", ct)
    return c.pic


def dark_alone(p):
    tokens = [Token(t.text, t.item, t.panel, t.cx - 952, t.cy) for t in p.tokens if t.panel == "R"]
    return Pic("b" + p.name[1:], "b", p.img.crop((952, 0, 1895, 414)), tokens)


PAGE = {"light": dict(bg="#ffffff", fg="#000000", field="#ffffff", border="#767676"),
        "dark": dict(bg="#1e1e1e", fg="#e0e0e0", field="#2d2d2d", border="#858585")}
BUTTON = {"primary": ("#0d6efd", "#ffffff", None), "grey": ("#e0e0e0", "#222222", None),
          "outline": (None, "#0d6efd", "#0d6efd"), "chrome": ("#efefef", "#000000", "#767676")}
RING = {"none": None, "chrome": ("#101010", 2), "blue2": ("#005fcc", 2), "blue3": ("#0d6efd", 3)}


def page(size, f, ring, button, theme, gap, padx, pady, layout="row", caret=True, ct=False, word="lantern"):
    p = PAGE[theme]
    name = f"c-{f}{size}-{theme}-{ring}-{button}-gap{gap}-pad{padx}x{pady}-{layout}" + ("" if caret else "-nocaret") + ("-ct" if ct else "")
    c = Canvas(name, "c", 900, 500, p["bg"])
    fo = font(f, size)
    lh = round(size * 1.35)
    h = lh + 2 * pady + 2
    iw = round(size * 11)
    y = 110 + h / 2
    x = 8
    x += c.text(x, y, "Test input", fo, p["fg"], ct=ct) + gap
    x = round(x)
    box = [x, round(y - h / 2), x + iw, round(y + h / 2)]
    c.d.rounded_rectangle(box, radius=3, fill=p["field"], outline=p["border"], width=1)
    if RING[ring]:
        col, wd = RING[ring]
        c.d.rounded_rectangle([box[0] - wd + 1, box[1] - wd + 1, box[2] + wd - 1, box[3] + wd - 1], radius=4, outline=col, width=wd)
    tx = x + 1 + padx
    tw = c.text(tx, y, word, fo, p["fg"], ct=ct)
    if ring != "none" and caret:
        c.d.line([tx + tw + 1, y - lh / 2 + 1, tx + tw + 1, y + lh / 2 - 1], fill=p["fg"], width=1)
    if layout == "row":
        bx, by = x + iw + gap, y
    else:
        bx, by = x, y + h + gap + 4
    bbg, bfg, bbr = BUTTON[button]
    bw = round(fo.getlength("Press me")) + 24
    c.d.rounded_rectangle([bx, round(by - h / 2), bx + bw, round(by + h / 2)], radius=4, fill=bbg, outline=bbr)
    c.text(bx + 12, by, "Press me", fo, bfg, ct=ct)
    if layout == "row":
        c.text(bx + bw + gap, by, "Pressed: 3", fo, p["fg"], ct=ct)
    else:
        c.text(8, by + h + gap + 4, "Pressed: 3", fo, p["fg"], ct=ct)
    pic = c.pic
    pic.input_box = box
    return pic


def input_alone(p):
    b = p.input_box
    x0, y0 = b[0] - 10, (b[1] + b[3]) // 2 - 17
    tokens = [Token(t.text, t.item, t.panel, t.cx - x0, t.cy - y0) for t in p.tokens if t.item == "lantern"]
    return Pic("ci" + p.name[1:], "ci", p.img.crop((x0, y0, x0 + 320, y0 + 34)), tokens)


def low(size, f):
    c = Canvas(f"d-{f}{size}", "d", 1000, 200, "#ffffff")
    c.d.rectangle([500, 0, 999, 199], fill="#1e1e1e")
    fo = font(f, size)
    for i, s in enumerate(["Grey hint about saving", "Last synced five minutes ago"]):
        c.text(16, 40 + i * 2 * size, s, fo, "#b4b4b4", "L")
        c.text(516, 40 + i * 2 * size, s, fo, "#555555", "R")
    c.text(16, 160, "Normal control line", fo, "#222222", "L")
    return c.pic


def pictures():
    pics = []
    for size, f, theme, gap in itertools.product((14, 16, 20), ("os", "dv"), ("t1", "t2", "t3", "t4"), (0, 12)):
        pics.append(panels(size, f, theme, gap))
    for size, f, theme in itertools.product((14, 16), ("os", "dv"), ("t1", "t2")):
        pics.append(panels(size, f, theme, 0, ct=True))
        pics.append(panels(size, f, theme, 0, pad=200))
        pics.append(panels(size, f, theme, 0, pitch=1.5, skew=3))
    pics += [dark_alone(p) for p in pics if p.group == "a"]
    cs = []
    pads = itertools.cycle([(2, 1), (8, 4), (12, 6)])
    gaps = itertools.cycle([4, 8, 16, 6, 12])
    for size, f, ring, button, theme in itertools.product((14, 16, 20), ("os", "dv"), RING, BUTTON, PAGE):
        if theme == "dark" and button == "chrome":
            continue
        px, py = next(pads)
        cs.append(page(size, f, ring, button, theme, next(gaps), px, py))
    for size, f, ring in itertools.product((14, 16), ("os", "dv"), RING):
        cs.append(page(size, f, ring, "primary", "light", 8, 2, 1, ct=True))
        cs.append(page(size, f, ring, "grey", "light", 8, 8, 4, layout="stack"))
        cs.append(page(size, f, ring, "chrome", "light", 4, 2, 1, caret=False))
    pics += cs
    seen = set()
    for size, f, ring, theme, pad, caret, ct in itertools.product((14, 16, 20), ("os", "dv"), RING, PAGE, ((2, 1), (8, 4)), (True, False), (False, True)):
        if (ct and theme == "dark") or (ring == "none" and not caret):
            continue
        p = input_alone(page(size, f, ring, "grey", theme, 8, pad[0], pad[1], caret=caret, ct=ct))
        if p.name not in seen:
            seen.add(p.name)
            pics.append(p)
    for size, f, button, pad, ring in itertools.product((14, 16, 20), ("os", "dv"), ("primary", "grey"), ((2, 1), (8, 4)), RING):
        p = page(size, f, ring, button, "light", 8, pad[0], pad[1])
        p.group, p.name = "e", "e" + p.name[1:]
        pics.append(p)
    pics += [low(s, f) for s, f in itertools.product((14, 16, 20), ("os", "dv"))]
    return pics


# ------------------------------------------------------------------ reading
def png(img):
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


def tsv_words(img, psm=11):
    return ft.parse_tsv(ft.run_tesseract(png(img), LANG, psm, 60.0))


def prep(pic, scale=None):
    pr = ft.prepare(png(pic.img), None)
    return Image.open(io.BytesIO(pr.png)).convert("L"), pr.scale


def background(img):
    return img.reduce(4).filter(ImageFilter.MedianFilter(9)).resize(img.size, Image.BILINEAR)


def normalised(img):
    return ImageOps.invert(ImageChops.difference(img, background(img)))


def thresholded(img):
    return ImageChops.difference(img, background(img)).point(lambda v: 0 if v > 28 else 255)


def no_lines(img, hl=48, vl=40):
    """paint runs of 'ink' longer than hl (horizontal) / vl (vertical) prepared pixels with the background"""
    bg = background(img)
    ink = ImageChops.difference(img, bg).point(lambda v: 1 if v > 30 else 0)

    def runs(m, n):
        w, h = m.size
        data = m.tobytes()
        out = bytearray(w * h)
        pat = re.compile(b"\x01{%d,}" % n)
        for y in range(h):
            for mt in pat.finditer(data, y * w, (y + 1) * w):
                out[mt.start():mt.end()] = b"\xff" * (mt.end() - mt.start())
        return Image.frombytes("L", m.size, bytes(out))

    hm = runs(ink, hl)
    vm = runs(ink.transpose(Image.Transpose.TRANSPOSE), vl).transpose(Image.Transpose.TRANSPOSE)
    mask = ImageChops.lighter(hm, vm).filter(ImageFilter.MaxFilter(3))
    out = img.copy()
    out.paste(bg, (0, 0), mask)
    return out


def split_columns(img):
    """x positions (prepared) where the background changes strongly over most of the height"""
    small = img.reduce(8).filter(ImageFilter.MedianFilter(5))
    w, h = small.size
    px = small.load()
    cuts = []
    for x in range(2, w - 2):
        frac = sum(abs(px[x + 1, y] - px[x - 1, y]) > 60 for y in range(h)) / h
        if frac >= 0.6 and (not cuts or x - cuts[-1] > 6):
            cuts.append(x)
    return [c * 8 + 4 for c in cuts]


def segmented(img, both):
    cuts = [0] + split_columns(img) + [img.width]
    normal, inv = [], []
    for s, (a, b) in enumerate(zip(cuts, cuts[1:])):
        if b - a < 24:
            continue
        seg = img.crop((a, 0, b, img.height))

        def shift(ws):
            return [ft.Word(w.block + 1000 * (s + 1), w.par, w.line, w.num, w.left + a, w.top, w.width, w.height, w.conf, w.text) for w in ws]

        if both:
            normal += shift(tsv_words(seg))
            inv += shift(tsv_words(ImageOps.invert(seg)))
        else:
            dark = statistics.median(seg.reduce(8).tobytes()) < 128
            normal += shift(tsv_words(ImageOps.invert(seg) if dark else seg))
    return [normal, inv] if both else [normal]


def two(img, psm=11):
    return [tsv_words(img, psm), tsv_words(ImageOps.invert(img), psm)]


def gained(img):
    return normalised(no_lines(img)).point(lambda v: max(0, 255 - (255 - v) * 2))


def padded(img):
    out = ImageOps.expand(normalised(no_lines(img)), 40, 255)
    return [ft.Word(w.block, w.par, w.line, w.num, w.left - 40, w.top - 40, w.width, w.height, w.conf, w.text)
            for w in tsv_words(out)]


OPTIONS = {
    "nolines_norm1_gain": lambda i: [tsv_words(gained(i))],
    "nolines_norm1_psm6": lambda i: [tsv_words(normalised(no_lines(i)), 6)],
    "nolines_norm1_pad": lambda i: [padded(i)],
    "psm6": lambda i: two(i, 6),
    "psm4": lambda i: two(i, 4),
    "psm3": lambda i: two(i, 3),
    "psm12": lambda i: two(i, 12),
    "x1.5of2": lambda i: two(i.resize((i.width * 3 // 2, i.height * 3 // 2), Image.LANCZOS)),
    "split2": lambda i: segmented(i, True),
    "split1pol": lambda i: segmented(i, False),
    "norm1": lambda i: [tsv_words(normalised(i))],
    "thresh1": lambda i: [tsv_words(thresholded(i))],
    "nolines2": lambda i: two(no_lines(i)),
    "nolines_norm1": lambda i: [tsv_words(normalised(no_lines(i)))],
}


def read_option(name, img):
    if name != "x1.5of2":
        return OPTIONS[name](img)
    res = OPTIONS[name](img)  # map back to the x2 coordinates
    return [[ft.Word(w.block, w.par, w.line, w.num, w.left * 2 // 3, w.top * 2 // 3, max(1, w.width * 2 // 3),
                     max(1, w.height * 2 // 3), w.conf, w.text) for w in ws] for ws in res]


# ------------------------------------------------------------------ merge rules
def as_line(ws):
    return ft.Line(ft.clean_line(" ".join(w.text for w in ws)), sum(w.conf for w in ws) / len(ws), ft._union(ws))


def groups(ws, min_conf=ft.READ_MIN_CONF):
    return [g for g in ft.lines(ws) if as_line(g).text and as_line(g).conf >= min_conf]


def m_current(passes):
    """findtext.merge_lines, keeping the words and naming who pushed a line out"""
    cand = [(i, g, as_line(g)) for i, ws in enumerate(passes) for g in groups(ws)]
    kept, pushed = [], []
    for i, g, line in sorted(cand, key=lambda v: -v[2].conf * len(v[2].text.replace(" ", ""))):
        by = next(((j, o) for j, _h, o in kept if i != j and ft._overlaps(line.box, o.box)), None)
        if by:
            pushed.append((i, g, line, by))
        else:
            kept.append((i, g, line))
    return [(i, g) for i, g, _l in kept], pushed


def pieces(g, gapk):
    h = statistics.median(w.height for w in g)
    out = [[g[0]]]
    for a, b in zip(g, g[1:]):
        if b.left - (a.left + a.width) > gapk * h:
            out.append([])
        out[-1].append(b)
    return out


def merge_units(units, key):
    kept = []
    for i, g in sorted(units, key=key):
        box = ft._union(g)
        if not any(i != j and ft._overlaps(box, ft._union(o)) for j, o in kept):
            kept.append((i, g))
    return kept


def by_line_rank(u):
    return -(sum(w.conf for w in u[1]) / len(u[1])) * sum(len(w.text) for w in u[1])


def by_conf(u):
    return (-u[1][0].conf, -len(u[1][0].text), u[0])


def regroup(kept):
    d = defaultdict(list)
    for i, g in kept:
        for w in g:
            d[(i, w.block, w.par, w.line)].append(w)
    return [(k[0], sorted(g, key=lambda w: w.left)) for k, g in d.items()]


def split_gaps(out, gapk=2.0):
    return [(i, p) for i, g in out for p in pieces(g, gapk)]


def m_pieces(gapk, floor_after):
    def run(passes):
        units = []
        for i, ws in enumerate(passes):
            if floor_after:
                units += [(i, p) for g in ft.lines(ws) for p in pieces(g, gapk) if as_line(p).conf >= ft.READ_MIN_CONF]
            else:
                units += [(i, p) for g in groups(ws) for p in pieces(g, gapk)]
        return merge_units(units, by_line_rank)
    return run


def m_words(floor, split=None, solo_floor=0.0, line_filter=True):
    def run(passes):
        units = []
        for i, ws in enumerate(passes):
            gs = groups(ws) if line_filter else ft.lines(ws)
            units += [(i, [w]) for g in gs for w in g if w.conf >= floor]
        if solo_floor:
            units = [(i, g) for i, g in units if g[0].conf >= solo_floor
                     or any(i != j and ft._overlaps(ft._union(g), ft._union(o)) for j, o in units)]
        out = regroup(merge_units(units, by_conf))
        return split_gaps(out, split) if split else out
    return run


MERGES = {
    "current": lambda p: m_current(p)[0],
    "pieces1.0": m_pieces(1.0, False),
    "pieces2.0": m_pieces(2.0, False),
    "pieces1.0+floor": m_pieces(1.0, True),
    "words": m_words(0),
    "words_gap2": m_words(0, 2.0),
    "words_floor20": m_words(20, 2.0),
    "words_floor40": m_words(40, 2.0),
    "words_solo50": m_words(0, 2.0, 50.0),
    "words_nolinefilter_floor40": m_words(40, 2.0, line_filter=False),
}


# ------------------------------------------------------------------ evaluation
def covers(w, t, s):
    x, y = t.cx * s, t.cy * s
    return w.left - 2 <= x <= w.left + w.width + 2 and w.top - 3 <= y <= w.top + w.height + 3


def has(ws, t, s):
    want = ft.normalize(t.text)
    return any(covers(w, t, s) and ft.normalize(w.text) == want for w in ws)


def found(units, t, s):
    return has([w for _i, g in units for w in g], t, s)


def junk_words(pic, units, s):
    """(kept words covering no drawn word, drawn words covered by two or more kept words)"""
    ws = [w for _i, g in units for w in g]
    junk = sum(bool(ft.normalize(w.text)) and not any(covers(w, t, s) for t in pic.tokens) for w in ws)
    dup = sum(sum(covers(w, t, s) and bool(ft.normalize(w.text)) for w in ws) > 1 for t in pic.tokens)
    return junk, dup


def quality(pic, units, s):
    """(junk rows: no drawn word under it, rows with a word that is not drawn text, rows joining two panels)"""
    junk = dirty = joined = 0
    want = {ft.normalize(t.text) for t in pic.tokens}
    for _i, g in units:
        under = [t for t in pic.tokens if any(covers(w, t, s) for w in g)]
        if not under:
            junk += 1
        elif any(ft.normalize(w.text) and ft.normalize(w.text) not in want for w in g):
            dirty += 1
        if len({t.panel for t in under}) > 1:
            joined += 1
    return junk, dirty, joined


def at(ws, t, s):
    return " ".join(f"'{w.text}'({w.conf:.0f} {w.block}/{w.par}/{w.line})" for w in ws if covers(w, t, s)) or "-"


def analyse(pic):
    img, s = prep(pic)
    passes = two(img)
    units, pushed = m_current(passes)
    ref = ft.merge_lines(*[ft.text_lines(ws) for ws in passes])
    assert sorted(line.text for line in ref) == sorted(as_line(g).text for _i, g in units), pic.name
    losses = []
    for t in pic.tokens:
        if found(units, t, s):
            continue
        raw = [i for i, ws in enumerate(passes) if has(ws, t, s)]
        passed = [i for i in raw if has([w for g in groups(passes[i]) for w in g], t, s)]
        info = f"normal[{at(passes[0], t, s)}] inv[{at(passes[1], t, s)}]"
        if not raw:
            cause = "NOT_RECOGNISED"
        elif not passed:
            cause = "DROPPED_CONF"
            for i in raw:
                for g in ft.lines(passes[i]):
                    if has(g, t, s):
                        info += f" line{i}='{as_line(g).text[:90]}' mean={as_line(g).conf:.1f}"
        else:
            cause = "LOST_MERGE"
            for i, g, line, (j, o) in pushed:
                if has(g, t, s):
                    info += (f" lost pass{i} '{line.text[:70]}' conf={line.conf:.0f} rank={line.conf * len(line.text.replace(' ', '')):.0f}"
                             f" pushed by pass{j} '{o.text[:90]}' conf={o.conf:.0f} rank={o.conf * len(o.text.replace(' ', '')):.0f}")
        losses.append((t, cause, info))
    return dict(pic=pic, img=img, s=s, passes=passes, units=units, losses=losses,
                normal_only=[t for t in pic.tokens if not found([(0, g) for g in groups(passes[0])], t, s)])


def find_press(r):
    calls = []

    def run(data, lang, psm, timeout):
        calls.append(1)
        return ft.run_tesseract(data, lang, psm, timeout)

    got = ft.find_text(png(r["pic"].img), "Press me", LANG, run=run)
    cand2 = ft.match(ft.lines(r["passes"][1]), "Press me")
    fmt = lambda ms: ";".join(f"'{m['text']}' {m['score']} @{m['box']['x']},{m['box']['y']}" for m in ms) or "-"
    btn = [t for t in r["pic"].tokens if t.item == "Press me"]
    hit = any(abs(m["click"]["x"] - btn[0].cx) < 60 and abs(m["click"]["y"] - btn[0].cy) < 12 and "me" in m["text"] for m in got.matches)
    return dict(name=r["pic"].name, ok=hit, passes=len(calls), inverted=got.inverted, matches=fmt(got.matches), near=fmt(got.near),
                inv_pass=";".join(f"'{m.text}' {m.score}" for m in cand2) or "-")


def cyr(t):
    return any("\u0400" <= c <= "\u04ff" for c in t)


def m_ranked(rank):
    """word-level merge (lines filtered as today), the overlap winner chosen by ``rank(word, line_is_mostly_latin)``"""
    def run(passes):
        units, latin = [], {}
        for i, ws in enumerate(passes):
            for g in groups(ws):
                mostly = sum(not cyr(w.text) for w in g) * 2 >= len(g)
                for w in g:
                    latin[id(w)] = mostly
                    units.append((i, [w]))
        return regroup(merge_units(units, lambda u: (-rank(u[1][0], latin[id(u[1][0])]), u[0])))
    return run


def letters(w):
    return len(ft.normalize(w.text))


def script(w, mostly_latin):
    return 25 if mostly_latin and cyr(w.text) else 0


RANKS = {
    "w_conf": m_ranked(lambda w, m: w.conf),
    "w_conf_x_len": m_ranked(lambda w, m: w.conf * max(1, letters(w))),
    "w_conf_x_len4": m_ranked(lambda w, m: w.conf * max(1, min(4, letters(w)))),
    "w_longest": m_ranked(lambda w, m: (w.conf >= 40) * 100000 + letters(w) * 1000 + w.conf),
    "w_conf_script": m_ranked(lambda w, m: w.conf - script(w, m)),
    "w_conf_x_len_script": m_ranked(lambda w, m: (w.conf - script(w, m)) * max(1, letters(w))),
    "w_conf_x_len4_script": m_ranked(lambda w, m: (w.conf - script(w, m)) * max(1, min(4, letters(w)))),
}


def visual_rows(units, gapk):
    """kept words put back into rows by place (not by pass): same row when the middles are close, cut at wide gaps"""
    ws = sorted(((w, i) for i, g in units for w in g), key=lambda v: (v[0].top + v[0].height / 2, v[0].left))
    rows = []
    for w, i in ws:
        first = rows[-1][0][0] if rows else None
        if first and (w.top + w.height / 2) - (first.top + first.height / 2) < min(w.height, first.height) / 2:
            rows[-1].append((w, i))
        else:
            rows.append([(w, i)])
    out = []
    for row in rows:
        row.sort(key=lambda v: v[0].left)
        cur = [row[0]]
        for a, b in zip(row, row[1:]):
            if b[0].left - (a[0].left + a[0].width) > gapk * min(a[0].height, b[0].height):
                out.append((cur[0][1], [w for w, _i in cur]))
                cur = []
            cur.append(b)
        out.append((cur[0][1], [w for w, _i in cur]))
    return out


def merge_study(out, res):
    with ThreadPoolExecutor(4) as pool:
        nl = list(pool.map(lambda r: tsv_words(normalised(no_lines(r["img"]))), res))
    pipes = {"today(normal+inv)": lambda r, n: r["passes"], "three(normal+inv+nl)": lambda r, n: r["passes"] + [n],
             "two(normal+nl)": lambda r, n: [r["passes"][0], n]}
    best = RANKS["w_conf_x_len4_script"]
    rules = {"current": MERGES["current"], **RANKS}
    for k in (1.0, 2.0, 4.0):
        rules[f"best+rows_gap{k}"] = lambda p, k=k: visual_rows(best(p), k)
    total = sum(len(r["pic"].tokens) for r in res)
    out(f"\n== MERGE STUDY drawn words={total}; 'readable' = some pass of the pipeline has the word")
    for pn, pf in pipes.items():
        for rn, rule in rules.items():
            lost = readable = broke = jw = dup = junk = rows = joined = 0
            per, words = Counter(), Counter()
            for r, n in zip(res, nl):
                passes = pf(r, n)
                u = rule(passes)
                j, d = junk_words(r["pic"], u, r["s"])
                jw, dup, rows = jw + j, dup + d, rows + len(u)
                q = quality(r["pic"], u, r["s"])
                junk, joined = junk + q[0], joined + q[2]
                for t in r["pic"].tokens:
                    if found(u, t, r["s"]):
                        continue
                    lost += 1
                    per[r["pic"].group] += 1
                    words[(r["pic"].group, t.text)] += 1
                    readable += any(has(ws, t, r["s"]) for ws in passes)
                    broke += found(r["units"], t, r["s"])
            out(f"MS {pn} {rn}: lost={lost} readable_but_lost={readable} broke_vs_today={broke} junk_words={jw} doubled={dup} "
                f"junk_rows={junk} rows={rows} joined_panel_rows={joined} by_group={dict(per)}")
            if pn.startswith("two") and rn in ("current", "w_conf_x_len4_script"):
                out(f"MSW {pn} {rn}: {dict(words.most_common(20))}")
    cs = [(r, n) for r, n in zip(res, nl) if r["pic"].group == "c"]
    def best(r, words):
        btn = [t for t in r["pic"].tokens if t.item == "Press me"][0]
        return max((m.score for m in ft.match(ft.lines(words), "Press me") if "me" in ft.normalize(m.text)
                    and abs((m.box[0] + m.box[2] / 2) / r["s"] - btn.cx) < 60), default=0)
    v = [max(best(r, r["passes"][0]), best(r, n)) for r, n in cs]
    out(f"P2 normal|nolines_norm1: found={sum(x >= 0.8 for x in v)}/{len(cs)} exact={sum(x == 1.0 for x in v)}")
    cause = Counter()
    for r in res:
        for t, c, _i in r["losses"]:
            if c == "NOT_RECOGNISED":
                nothing = not any(covers(w, t, r["s"]) and ft.normalize(w.text) for ws in r["passes"] for w in ws)
                cause[(r["pic"].group, "no_word_there" if nothing else "misread")] += 1
    out(f"NR NOT_RECOGNISED split: {dict(cause)}")
    pair = defaultdict(Counter)
    for r in res:
        if r["pic"].group == "e":
            part = r["pic"].name.split("-")
            for t in r["pic"].tokens:
                pair[(part[3], part[4], t.text)][found(r["units"], t, r["s"])] += 1
    out("E found/total by ring,button,word: " + " ".join(f"{a}/{b}/{w}={c[True]}/{c[True] + c[False]}" for (a, b, w), c in sorted(pair.items())
                                                      if w in ("lantern", "Press")))


def os_info():
    rel = dict(line.rstrip().split("=", 1) for line in open("/etc/os-release") if "=" in line)
    ver = subprocess.run(["tesseract", "--version"], capture_output=True, text=True).stdout.split("\n")[0]
    return f"{rel.get('PRETTY_NAME')} | {ver}"


def rows_text(r):
    ls = ft.merge_lines(*[ft.text_lines(ws) for ws in r["passes"]])
    return " || ".join(x.text for x in ls)


def symptoms(out, res):
    out("\n== SYMPTOMS as seen live")

    def state(r):
        return {(t.item, t.text): found(r["units"], t, r["s"]) for t in r["pic"].tokens}

    one = [r for r in res if r["pic"].group == "a" and any(
        state(r)[(i, "cherry")] and not state(r)[(i, "333")] for i in [RIGHT[0]])]
    out(f"S1 'West column cherry' read without '333': {len(one)} pictures {[r['pic'].name for r in one][:6]}")
    for r in one[:2]:
        out(f"S1 rows {r['pic'].name}: {rows_text(r)[:700]}")
    a_bad = [r for r in res if r["pic"].group == "a" and r["losses"]]
    for r in a_bad[:4]:
        out(f"S1 bad {r['pic'].name}: {rows_text(r)[:600]}")
    two_ = []
    for r in res:
        if r["pic"].group in ("c", "e"):
            st = state(r)
            gone = not st[("lantern", "lantern")] and not st[("Press me", "Press")] and not st[("Press me", "me")]
            kept = st[("Test input", "Test")] and st[("Pressed: 3", "Pressed:")]
            if gone and kept:
                two_.append(r)
    out(f"S2 lantern+button missing, label+'Pressed' read: {len(two_)} pictures, by ring "
        f"{dict(Counter(r['pic'].name.split('-')[3] for r in two_))}")
    for r in two_[:4]:
        out(f"S2 rows {r['pic'].name}: {rows_text(r)[:300]}")
    for g in ("c", "e", "ci"):
        for idx, label in ((3, "ring"), (4, "button/theme"), (2, "theme/ring")):
            n, miss = Counter(), Counter()
            for r in res:
                if r["pic"].group != g:
                    continue
                key = r["pic"].name.split("-")[idx]
                n[key] += 1
                for (item, word), ok in state(r).items():
                    if not ok and word in ("lantern", "Press", "me", "Test", "input", "Pressed:"):
                        miss[(key, word)] += 1
            out(f"S3 {g} missed by {label}: n={dict(n)} " + " ".join(f"{k}:{w}={v}" for (k, w), v in sorted(miss.items())))


def timing(out):
    a = panels(16, "os", "t1", 0)
    c = page(16, "os", "chrome", "primary", "light", 8, 2, 1)
    full = Image.new("RGB", (1920, 1080), "#ffffff")
    for y, p in ((0, a), (420, a)):
        full.paste(p.img, (0, y))
    full.paste(c.img.crop((0, 0, 900, 240)), (0, 840))
    out("\n== TIME (sequential, one thread, seconds; all passes of the variant incl. preprocessing)")
    for p in (c, a, Pic("full1920x1080", "t", full)):
        img, _s = prep(p)
        row = []
        for name in ["current2", "one_pass"] + list(OPTIONS):
            best = 1e9
            for _ in range(2):
                t0 = time.monotonic()
                if name == "current2":
                    two(img)
                elif name == "one_pass":
                    tsv_words(img)
                else:
                    read_option(name, img)
                best = min(best, time.monotonic() - t0)
            row.append(f"{name}={best:.2f}")
        out(f"T {p.img.width}x{p.img.height} " + " ".join(row))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--report", required=True)
    ap.add_argument("--merge-study", action="store_true")
    args = ap.parse_args()
    rep = open(args.report, "w")

    def out(line, echo=True):
        rep.write(line + "\n")
        if echo:
            print(line, flush=True)

    out(f"ENV {os_info()}")
    t0 = time.monotonic()
    pics = pictures()
    with ThreadPoolExecutor(4) as pool:
        res = list(pool.map(analyse, pics))
    out(f"pictures={len(res)} baseline_s={time.monotonic() - t0:.0f}")
    if args.merge_study:
        merge_study(out, res)
        out(f"total_s={time.monotonic() - t0:.0f}")
        return

    out("\n== BASELINE per group: pictures, pictures with a loss, drawn words, lost by cause, words missed by the normal pass alone, junk/dirty/joined rows")
    for g in ("a", "b", "c", "ci", "d", "e"):
        rs = [r for r in res if r["pic"].group == g]
        cnt = Counter(c for r in rs for _t, c, _i in r["losses"])
        q = [sum(x) for x in zip(*(quality(r["pic"], r["units"], r["s"]) for r in rs))]
        out(f"B {g}: n={len(rs)} bad={sum(bool(r['losses']) for r in rs)} words={sum(len(r['pic'].tokens) for r in rs)} {dict(cnt)} "
            f"normal_only_missed={sum(len(r['normal_only']) for r in rs)} junk={q[0]} dirty={q[1]} joined={q[2]}")
    out("\n== LOST words by (group, cause, word)")
    by = Counter((r["pic"].group, c, t.text) for r in res for t, c, _i in r["losses"])
    for k, n in sorted(by.items()):
        out(f"W {k[0]} {k[1]} '{k[2]}' x{n}")
    out("\n== EXAMPLES (all in the report file; 6 per group+cause here)")
    shown = Counter()
    for r in res:
        for t, c, info in r["losses"]:
            key = (r["pic"].group, c)
            shown[key] += 1
            out(f"L {r['pic'].name} {c} '{t.text}' of '{t.item}': {info}", echo=shown[key] <= 6)
    out("\n== JUNK rows in the current result (up to 20)")
    n = 0
    for r in res:
        for i, g in r["units"]:
            if not any(covers(w, t, r["s"]) for w in g for t in r["pic"].tokens):
                n += 1
                line = as_line(g)
                out(f"J {r['pic'].name} pass{i} '{line.text[:60]}' conf={line.conf:.0f} box={line.box}", echo=n <= 20)
    out(f"J total={n}")
    out("\n== loss detail by factor: bad pictures / pictures")
    for g in ("a", "b", "c", "ci"):
        rs = [r for r in res if r["pic"].group == g]
        fac = defaultdict(lambda: [0, 0])
        for r in rs:
            for part in r["pic"].name.split("-")[1:]:
                part = re.sub(r"^(gap|pad)", r"\1_", part)
                fac[part][1] += 1
                fac[part][0] += bool(r["losses"])
        out(f"F {g}: " + " ".join(f"{k}={v[0]}/{v[1]}" for k, v in sorted(fac.items())))

    out("\n== MERGE rules over all pictures: lost drawn words, of them read by some pass; junk rows, dirty rows, joined rows, rows total")
    readable = [(r, t) for r in res for t in r["pic"].tokens if any(has(ws, t, r["s"]) for ws in r["passes"])]
    for name, rule in MERGES.items():
        us = [rule(r["passes"]) for r in res]
        idx = {id(r): u for r, u in zip(res, us)}
        lost = sum(not found(idx[id(r)], t, r["s"]) for r in res for t in r["pic"].tokens)
        lost_read = sum(not found(idx[id(r)], t, r["s"]) for r, t in readable)
        q = [sum(x) for x in zip(*(quality(r["pic"], u, r["s"]) for r, u in zip(res, us)))]
        new = sum(found(r["units"], t, r["s"]) and not found(idx[id(r)], t, r["s"]) for r in res for t in r["pic"].tokens)
        per = Counter(r["pic"].group for r in res for t in r["pic"].tokens if not found(idx[id(r)], t, r["s"]))
        jw = [sum(x) for x in zip(*(junk_words(r["pic"], u, r["s"]) for r, u in zip(res, us)))]
        fixed = sum(found(idx[id(r)], t, r["s"]) for r in res for t, c, _i in r["losses"] if c == "LOST_MERGE")
        total_merge = sum(c == "LOST_MERGE" for r in res for _t, c, _i in r["losses"])
        out(f"M {name}: junk_words={jw[0]} doubled={jw[1]} merge_losses_fixed={fixed}/{total_merge} lost={lost} lost_readable={lost_read} "
            f"newly_lost_vs_current={new} junk={q[0]} dirty={q[1]} joined={q[2]} "
            f"rows={sum(len(u) for u in us)} lost_by_group={dict(per)}")

    out("\n== FIND_TEXT 'Press me' (c pictures)")
    with ThreadPoolExecutor(4) as pool:
        fr = list(pool.map(find_press, [r for r in res if r["pic"].group == "c"]))
    cnt = Counter((f["ok"], f["passes"], f["matches"] == "-", f["inverted"]) for f in fr)
    out(f"P n={len(fr)} (button_hit, passes, no_match, inverted) -> count: {dict(cnt)}")
    shown = Counter()
    for f in fr:
        k = (f["ok"], f["passes"], f["matches"] == "-")
        shown[k] += 1
        out(f"P {f['name']} hit={f['ok']} passes={f['passes']} matches=[{f['matches']}] near=[{f['near']}] inverted_pass=[{f['inv_pass']}]",
            echo=not f["ok"] and shown[k] <= 5)

    bad = [r for r in res if any(c != "LOST_MERGE" for _t, c, _i in r["losses"])]
    good = [r for r in res if not r["losses"]]
    ctrl = good[:: max(1, len(good) // 60)]
    sel = bad + ctrl
    out(f"\n== OPTIONS on {len(bad)} pictures with a Tesseract/confidence loss + {len(ctrl)} clean controls")
    hard = [(r, t) for r in bad for t in r["pic"].tokens if not any(has([w for g in groups(ws) for w in g], t, r["s"]) for ws in r["passes"])]
    out(f"hard words (no pass gives them past READ_MIN_CONF)={len(hard)} by_group={dict(Counter(r['pic'].group for r, _t in hard))}")
    merges = {"cur": lambda p: m_current(p)[0], "words": MERGES["words"]}
    lib = {}
    for name in OPTIONS:
        with ThreadPoolExecutor(4) as pool:
            lib[name] = dict(zip(map(id, sel), pool.map(lambda r: read_option(name, r["img"]), sel)))

    def score(label, units_by_id):
        rec = [(r, t) for r, t in hard if found(units_by_id[id(r)], t, r["s"])]
        broke = sum(found(r["units"], t, r["s"]) and not found(units_by_id[id(r)], t, r["s"]) for r in sel for t in r["pic"].tokens)
        jw = [sum(x) for x in zip(*(junk_words(r["pic"], units_by_id[id(r)], r["s"]) for r in sel))]
        out(f"O {label}: recovers={len(rec)}/{len(hard)} {dict(Counter(r['pic'].group for r, _t in rec))} breaks={broke} "
            f"junk_words={jw[0]} doubled={jw[1]} words={dict(Counter(t.text for _r, t in rec).most_common(5))}")

    for m, rule in merges.items():
        score(f"today(normal+inv) merge={m}", {id(r): rule(r["passes"]) for r in sel})
    for name, got in lib.items():
        for m, rule in merges.items():
            score(f"{name} alone merge={m}", {k: rule(v) for k, v in got.items()})
            score(f"{name} extra(normal+inv+it) merge={m}", {id(r): rule(r["passes"] + got[id(r)]) for r in sel})
            if len(next(iter(got.values()))) == 1:
                score(f"{name} instead-of-inv(normal+it) merge={m}", {id(r): rule(r["passes"][:1] + got[id(r)]) for r in sel})

    out("\n== FIND 'Press me' exact-or-not on c pictures: pictures where a match >=0.8 over the button exists, per pass")
    cs = [r for r in res if r["pic"].group == "c"]
    def over_button(r, words):
        btn = [t for t in r["pic"].tokens if t.item == "Press me"]
        ms = [m for m in ft.match(ft.lines(words), "Press me") if "me" in normalised_text(m.text)
              and abs((m.box[0] + m.box[2] / 2) / r["s"] - btn[0].cx) < 60]
        return max((m.score for m in ms), default=0)
    def normalised_text(x):
        return ft.normalize(x)
    with ThreadPoolExecutor(4) as pool:
        nn = list(pool.map(lambda r: tsv_words(normalised(no_lines(r["img"]))), cs))
    for label, vals in (("normal", [over_button(r, r["passes"][0]) for r in cs]), ("inverted", [over_button(r, r["passes"][1]) for r in cs]),
                        ("normal|inverted", [max(over_button(r, r["passes"][0]), over_button(r, r["passes"][1])) for r in cs]),
                        ("nolines_norm1", [over_button(r, w) for r, w in zip(cs, nn)]),
                        ("normal|inverted|nolines_norm1", [max(over_button(r, r["passes"][0]), over_button(r, r["passes"][1]), over_button(r, w))
                                                           for r, w in zip(cs, nn)])):
        out(f"P2 {label}: found={sum(v >= 0.8 for v in vals)}/{len(cs)} exact={sum(v == 1.0 for v in vals)}")
    symptoms(out, res)
    out("hard words by (group, word): " + str(dict(Counter((r['pic'].group, t.text) for r, t in hard))))
    timing(out)
    out(f"total_s={time.monotonic() - t0:.0f}")


if __name__ == "__main__":
    main()
