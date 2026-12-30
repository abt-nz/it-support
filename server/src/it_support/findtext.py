# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""support_find_text and support_read_text: find a text on a screenshot with Tesseract, or read all of it, with exact click points in
monitor pixels.

Pure functions (no relay state): the handler in mcp_tools.py takes a fresh screenshot and calls ``find_text`` in a worker
thread. CPU/memory heavy and fed by untrusted PC data (the PNG), so callers run it off the event loop.

Pipeline: ``prepare`` (crop to the region, grayscale, upscale) -> ``run_tesseract`` (TSV) -> ``parse_tsv`` -> ``lines``
-> ``match`` (word windows of n and n+-1 words per line) -> ``to_monitor`` (undo the scale, add the region origin).
A second reading takes the ``normalise``d picture (background and long straight lines removed): Tesseract alone does not read
some text of the screen as it is (light and dark panels side by side, a focused input, a coloured button). ``find_text`` does it
unless the first one has an exact match; ``read_lines`` puts the words of both together (``merge_lines``)."""
from __future__ import annotations

import bisect
import difflib
import functools
import io
import itertools
import os
import re
import statistics
import subprocess
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Iterator

from . import grid as gridmod
from .recorder import MONITOR_MAX_PIXELS

LANG_RE = re.compile(r"^[a-z_]{3,}(\+[a-z_]{3,})*$")
UPSCALE = 2
MAX_SCALED_PIXELS = 8_300_000  # a 1920x1080 monitor at x2 (8.29 MP) still scales; bigger ones are read at x1
MAX_WORDS = 5000
TOTAL_TIMEOUT = 30.0  # one find_text call: all Tesseract passes together
# Tesseract's OpenMP threads spin-wait; on a busy host they starve each other: a 600x400 region took >90 s with the
# default threads and 0.9 s with one (full 1920x1080 screen: >90 s vs 3.4 s, host load ~45 on 16 cores). One thread per
# call; the relay may run several calls at once anyway. An explicit OMP_THREAD_LIMIT in the relay env still wins.
OMP_THREADS = "1"
MIN_PASS_SECONDS = 1.0  # a pass is not started with less time than this left
# normalise() has no time bound of its own: before it, this much more is needed per million prepared pixels, or a large
# picture would run past the deadline of the call and lose the finished first reading. A reserve on the safe side: on a CI
# runner the whole second reading (Tesseract included) of 8 million pixels took under 3 s.
NORMALISE_S_PER_MPIXEL = 0.2
NEAR_MIN_SCORE = 0.5
NEAR_COUNT = 3
PREFIX_SCORE = 0.95
LEFT_HEIGHTS = 1.0  # `left` = this many median line heights left of the text (a checkbox / radio of a label)
READ_MIN_CONF = 40.0  # support_read_text: a line read with a lower mean word confidence is noise (icons, textures)
READ_MAX_LINES = 1000  # of one reading, from the top
READ_LINE_CHARS = 500  # of one line's text
# The normalised picture of the second reading (values measured with the real Tesseract on drawn pictures of the screen).
BG_REDUCE = 4  # the background is estimated on the picture reduced by this: a quarter of the side is enough and 16 times cheaper
BG_MEDIAN = 9  # median window on the reduced picture: wider than the strokes of screen text, so text is not taken as background
INK_DIFF = 30  # grey levels from the background: a pixel further off is ink (text or a line)
LINE_MIN_W = 24  # monitor pixels: a longer horizontal run of ink is a border, a rule or a focus ring, not a stroke of screen text
LINE_MIN_H = 20  # the same for a vertical run (the side of an input or of a button); 28 and 60 lose more words than 20
# Putting the words of two readings together.
SHORT_WORD = 5  # letters. Without context eng+rus reads a short Latin word in Cyrillic look-alikes (`me` as `те`); longer words hold
CYRILLIC_PENALTY = 25.0  # confidence points such a short Cyrillic word loses in a line that is not mostly Cyrillic (see _rank)
ROW_GAP_HEIGHTS = 4.0  # words of one row further apart than this many word heights are two lines (two panels, far buttons)
# The same for two words that a reading put into different Tesseract lines (and no reading into one): near buttons stay two
# lines with a click point each. Wider than a space between words, so a phrase that Tesseract split is one line again.
ROW_GAP_APART_HEIGHTS = 1.5
# A speck: at most this many characters in a box of at most this many monitor pixels each way. The normalised picture shows
# what is left of the rounded corners of a filled button, and Tesseract reads it as a letter or a mark, often with a high
# confidence. A row of nothing but specks that only that picture shows is left out (about 3 junk rows in 10 on drawn pictures
# of the screen, no word lost); a speck in a row with other text stays, and so does what the picture as it is shows.
SPECK_CHARS = 2
SPECK_SIDE = 7
# A control's edge: a vertical step of grey through a whole band around a row (a side of a button or an input, the border of a
# sidebar), in the picture as it is. Texts with such an edge between them are two lines with a click point each, however near
# they are and whatever signs the readings show between them. Values measured with the real Tesseract on drawn pictures.
EDGE_STEP = 6  # grey levels between two pixels one monitor pixel apart (a pale sidebar on white: about 12)
EDGE_COVER = 0.95  # of the band's height has the step in the same column
EDGE_REACH = 0.9  # the band reaches this many text heights above and below the middle of the row: past a letter, inside a button
EDGE_GAP_HEIGHTS = 0.8  # such an edge cuts texts further apart than this: more than a space, so a highlighted word mostly stays
WALL_REACH = 2.0  # an edge through this taller band (a sidebar, a pane, a grid line) cuts at any distance
EDGE_SLACK = 1  # monitor pixels: a sign or a lone letter this near an edge is what a reading made of the edge itself
EDGE_THIN = 3  # monitor pixels: what a reading made of an edge is no wider than this, so a wider letter or digit stays
# The band of WALL_REACH that the picture cuts to less than this many text heights (a region about one line tall) shows no
# edge that cuts at any distance: a highlight or a button side goes through all of it.
WALL_BAND_HEIGHTS = 3.0
# A band that the picture cuts to less than this many text heights (a region as tall as its text) shows no edges: the stem
# of a letter would cover it.
EDGE_BAND_HEIGHTS = 1.5
# A word box drawn further than this many monitor pixels across an edge: with EDGE_LONG_WORD letters or digits the edge is
# inside a word and nothing is cut there; a shorter word does not decide where to cut and goes to the side its middle is on.
EDGE_INSIDE = 2
EDGE_LONG_WORD = 4
FULL_INK = 0.95  # a line of pixels with this share of ink is a full one
# A full column of a word box that goes on this many monitor pixels above and below the word's rows is a border or the ground
# outside its button, not the word's: the stem of a letter ends on one of the two.
LINE_PAST = 2
PLACE_CELL = 64  # prepared pixels: the grid in which overlapping boxes are looked up, so that not every pair is compared
_MARKER_OPEN = re.compile(r"<(?=\s*/?\s*untrusted)", re.I)

# Cyrillic letters that look like Latin ones, folded to the Latin look (both the query and the OCR text are folded).
_HOMOGLYPHS = str.maketrans({
    "а": "a", "в": "b", "е": "e", "к": "k", "м": "m", "н": "h", "о": "o", "р": "p", "с": "c", "т": "t", "у": "y", "х": "x",
    "і": "i", "ј": "j", "ѕ": "s",
})


class FindTextError(Exception):
    """A failure with a machine-readable code as the first word of the message (ocr_unavailable, ocr_timeout, ...)."""


@dataclass(frozen=True)
class Word:
    block: int
    par: int
    line: int
    num: int
    left: int
    top: int
    width: int
    height: int
    conf: float
    text: str


@dataclass(frozen=True)
class Match:
    text: str  # the recognised words, as Tesseract read them
    score: float
    conf: int  # mean word confidence, 0..100
    box: tuple[int, int, int, int]  # x, y, w, h in the prepared (scaled) image
    line_height: float  # median word height of the line, prepared image pixels
    n_words: int = 1


@dataclass(frozen=True)
class Prepared:
    png: bytes  # grayscale, scaled
    scale: int  # prepared pixels per monitor pixel
    origin: tuple[int, int]  # the region's top-left in monitor pixels
    width: int  # the region's size in monitor pixels
    height: int


def check_lang(lang: str) -> str:
    if not isinstance(lang, str) or not LANG_RE.fullmatch(lang):
        raise ValueError(f"ocr_lang {lang!r} must be Tesseract language codes joined by '+', e.g. eng+rus")
    return lang


# ---------------------------------------------------------------- image

def prepare(png: bytes, region: dict | None, limit: tuple[int, int] | None = None, *,
            max_pixels: int = MONITOR_MAX_PIXELS) -> Prepared:
    """Crop to ``region`` (gridmod.crop_and_overlay: header checks, region bounds -> ValueError), grayscale, LANCZOS x2."""
    from PIL import Image

    cropped, w, h, _grid, origin = gridmod.crop_and_overlay(png, region, "none", limit, max_pixels=max_pixels)
    img = Image.open(io.BytesIO(cropped)).convert("L")
    scale = UPSCALE if w * h * UPSCALE * UPSCALE <= MAX_SCALED_PIXELS else 1
    if scale > 1:
        img = img.resize((w * scale, h * scale), Image.LANCZOS)
    out = io.BytesIO()
    img.save(out, "PNG")
    return Prepared(out.getvalue(), scale, origin, w, h)


def _shift(img, dx: int, dy: int):
    """``img`` moved by (-dx, -dy), same size; what comes from outside it is 0."""
    return img.crop((dx, dy, img.width + dx, img.height + dy))


def _long_runs(ink, length: int, dx: int, dy: int):
    """The pixels of ``ink`` (0 / 255) that lie in a straight run of at least ``length`` pixels along (dx, dy): an opening with a
    line, in about 2 * log2(length) operations on the whole picture, so time and memory depend on its size only, not on what it
    shows."""
    from PIL import ImageChops

    for combine, sign in ((ImageChops.darker, 1), (ImageChops.lighter, -1)):  # erode, then dilate back
        span = 1
        while span < length:
            step = min(span, length - span)
            ink = combine(ink, _shift(ink, sign * step * dx, sign * step * dy))
            span += step
    return ink


def normalise(prep: Prepared) -> Prepared:
    """The picture of the second reading (same scale, origin and size): every pixel is its distance from the local background,
    drawn dark on white, so light text on dark, dark on light and text on a coloured button look alike; long straight lines
    (input borders, focus rings), which keep Tesseract from reading what they enclose, are painted out."""
    from PIL import Image, ImageChops, ImageFilter, ImageOps

    img = Image.open(io.BytesIO(prep.png)).convert("L")
    bg = img.reduce(BG_REDUCE).filter(ImageFilter.MedianFilter(BG_MEDIAN)).resize(img.size, Image.BILINEAR)
    ink = ImageChops.difference(img, bg).point([255 if v > INK_DIFF else 0 for v in range(256)])
    mask = ImageChops.lighter(_long_runs(ink, LINE_MIN_W * prep.scale, 1, 0), _long_runs(ink, LINE_MIN_H * prep.scale, 0, 1))
    del ink
    for dx, dy in ((1, 0), (0, 1)):  # one pixel wider on each side: the soft edge of a line goes with it
        mask = ImageChops.lighter(mask, ImageChops.lighter(_shift(mask, dx, dy), _shift(mask, -dx, -dy)))
    img.paste(bg, (0, 0), mask)
    del mask
    out = io.BytesIO()
    ImageOps.invert(ImageChops.difference(img, bg)).save(out, "PNG")
    return replace(prep, png=out.getvalue())


def run_tesseract(png: bytes, lang: str, psm: int = 11, timeout: float = 30.0) -> str:
    """The TSV Tesseract prints for ``png``. Discrete argv (no shell); the temp file is removed in every case."""
    check_lang(lang)
    fd, path = tempfile.mkstemp(prefix="findtext-", suffix=".png")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(png)
        argv = ["tesseract", path, "stdout", "-l", lang, "--psm", str(int(psm)), "tsv"]
        try:
            env = {**os.environ, "OMP_THREAD_LIMIT": os.environ.get("OMP_THREAD_LIMIT") or OMP_THREADS}
            res = subprocess.run(argv, capture_output=True, timeout=timeout, check=False, env=env)
        except FileNotFoundError:
            raise FindTextError("ocr_unavailable: tesseract is not installed on the relay") from None
        except subprocess.TimeoutExpired:
            raise FindTextError(f"ocr_timeout: text recognition did not finish within {timeout:.0f} s; narrow the region") from None
        if res.returncode != 0:
            tail = res.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
            raise FindTextError(f"ocr_failed: tesseract exited with {res.returncode}: {tail[0][:200]}")
        return res.stdout.decode("utf-8", "replace")
    finally:
        try:
            os.unlink(path)
        except OSError:
            pass


# ---------------------------------------------------------------- parsing

def parse_tsv(tsv: str) -> list[Word]:
    """Word rows (level 5) of Tesseract's TSV; rows without text or with a negative confidence are dropped."""
    words: list[Word] = []
    for row in tsv.splitlines():
        cols = row.split("\t")
        if len(cols) < 12 or cols[0] != "5":
            continue
        text = "\t".join(cols[11:]).strip()
        try:
            block, par, line, num, left, top, width, height = (int(c) for c in cols[2:10])
            conf = float(cols[10])
        except ValueError:
            continue
        if not text or conf < 0 or width < 1 or height < 1:
            continue
        words.append(Word(block, par, line, num, left, top, width, height, conf, text))
        if len(words) >= MAX_WORDS:
            break
    return words


def lines(words: list[Word]) -> list[list[Word]]:
    """Words grouped by (block, paragraph, line), in reading order inside a line."""
    groups: dict[tuple[int, int, int], list[Word]] = {}
    for w in words:
        groups.setdefault((w.block, w.par, w.line), []).append(w)
    return [sorted(g, key=lambda w: (w.left, w.num)) for g in groups.values()]


def normalize(text: str) -> str:
    """casefold, ё -> е, Cyrillic look-alikes -> Latin, punctuation / symbols (and the `&` access key) removed, one space."""
    t = unicodedata.normalize("NFKC", text or "").casefold().replace("ё", "е").translate(_HOMOGLYPHS)
    t = "".join(" " if ch.isspace() else ch for ch in t if not unicodedata.category(ch).startswith(("P", "S")))
    return " ".join(t.split())


# ---------------------------------------------------------------- matching

def _score(q: str, cand: str) -> float:
    if cand == q:
        return 1.0
    if len(q) >= 3 and cand.startswith(q + " "):  # the query is the whole first word(s) of the window: a word-boundary prefix
        return PREFIX_SCORE
    sm = difflib.SequenceMatcher(None, q, cand, autojunk=False)
    if sm.real_quick_ratio() < NEAR_MIN_SCORE or sm.quick_ratio() < NEAR_MIN_SCORE:
        return 0.0
    return round(sm.ratio(), 3)


def _union(ws: list[Word]) -> tuple[int, int, int, int]:
    x0, y0 = min(w.left for w in ws), min(w.top for w in ws)
    x1, y1 = max(w.left + w.width for w in ws), max(w.top + w.height for w in ws)
    return x0, y0, x1 - x0, y1 - y0


def _overlaps(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    iw = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    ih = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    if iw <= 0 or ih <= 0:
        return False
    return iw * ih * 2 > min(a[2] * a[3], b[2] * b[3])  # more than half of the smaller box


_FREE = object()  # no taken box is there


class _Places:
    """The boxes taken so far, filed by the grid squares they cover: a box is compared with its neighbours only."""

    def __init__(self) -> None:
        self._cells: dict[tuple[int, int], list[tuple[int | None, tuple[int, int, int, int], Any]]] = {}

    @staticmethod
    def _squares(box: tuple[int, int, int, int]) -> list[tuple[int, int]]:
        x, y, w, h = box
        return [(cx, cy) for cx in range(x // PLACE_CELL, (x + w - 1) // PLACE_CELL + 1)
                for cy in range(y // PLACE_CELL, (y + h - 1) // PLACE_CELL + 1)]

    def overlapping(self, box: tuple[int, int, int, int], group: int | None = None) -> Iterator[Any]:
        """The ``item`` of every taken box that overlaps ``box``; with ``group``, the boxes of that group do not count."""
        return (item for cell in self._squares(box) for g, b, item in self._cells.get(cell, ())
                if (group is None or g != group) and _overlaps(box, b))

    def overlaps(self, box: tuple[int, int, int, int], group: int | None = None) -> bool:
        return next(self.overlapping(box, group), _FREE) is not _FREE

    def add(self, box: tuple[int, int, int, int], group: int | None = None, item: Any = None) -> None:
        for cell in self._squares(box):
            self._cells.setdefault(cell, []).append((group, box, item))


def _best_per_place(found: list[Match], n: int) -> list[Match]:
    """One match per place, sorted by score, then closeness to ``n`` words, then top-left (equal: the earlier one of ``found``)."""
    places, kept = _Places(), []
    for m in sorted(found, key=lambda m: (-m.score, abs(m.n_words - n), m.box[1], m.box[0])):
        if not places.overlaps(m.box):
            places.add(m.box)
            kept.append(m)
    return kept


def candidates(line_words: list[list[Word]], query: str, floor: float = NEAR_MIN_SCORE) -> list[Match]:
    """Every window of n-1, n and n+1 words per line scoring at least ``floor``, de-duplicated by overlap (best first),
    sorted by score, then closeness to n words, then top-left."""
    q = normalize(query)
    if not q:
        raise ValueError("the query has no letters or digits")
    n = len(q.split())
    raw: list[Match] = []
    for ws in line_words:
        kept = [(w, normalize(w.text)) for w in ws]
        kept = [(w, t) for w, t in kept if t]
        height = statistics.median(w.height for w in ws) if ws else 0
        for k in {max(1, n - 1), n, n + 1}:
            for i in range(0, len(kept) - k + 1):
                win = kept[i:i + k]
                score = _score(q, " ".join(t for _w, t in win))
                if score < floor:
                    continue
                box = _union([w for w, _t in win])
                conf = round(sum(w.conf for w, _t in win) / k)
                raw.append(Match(" ".join(w.text for w, _t in win), score, conf, box, float(height), k))
    return _best_per_place(raw, n)


def match(line_words: list[list[Word]], query: str, min_score: float = 0.8) -> list[Match]:
    """The matches scoring at least ``min_score`` (see ``candidates`` for the windows, de-dup and order)."""
    return [m for m in candidates(line_words, query, min(min_score, 1.0)) if m.score >= min_score]


def _near(cands: list[Match]) -> list[Match]:
    return sorted(cands, key=lambda m: (-m.score, m.box[1], m.box[0]))[:NEAR_COUNT]


# ---------------------------------------------------------------- coordinates

def to_monitor(box: tuple[int, int, int, int], scale: int, origin: tuple[int, int], size: tuple[int, int] | None = None,
               line_h: float | None = None) -> dict[str, Any]:
    """Monitor-pixel view of a box of the prepared image: {box {x,y,w,h}, click (centre), left}. ``left`` is one median line
    height (``line_h``, prepared pixels; default the box height) left of the box at its mid height. Click and left are clamped
    into the region of ``size`` = (w, h) at ``origin`` (the whole screen when ``size`` is None: only the lower edge is kept)."""
    bx, by, bw, bh = box
    x0, y0 = origin[0] + round(bx / scale), origin[1] + round(by / scale)
    x1, y1 = origin[0] + round((bx + bw) / scale), origin[1] + round((by + bh) / scale)
    w, h = max(1, x1 - x0), max(1, y1 - y0)
    cx, cy = x0 + w // 2, y0 + h // 2
    left_x, left_y = x0 - round(LEFT_HEIGHTS * (bh if line_h is None else line_h) / scale), cy
    lo_x, lo_y = origin
    hi_x = origin[0] + size[0] - 1 if size else None
    hi_y = origin[1] + size[1] - 1 if size else None

    def clamp(x: int, y: int) -> dict[str, int]:
        x, y = max(x, lo_x), max(y, lo_y)
        if hi_x is not None and hi_y is not None:
            x, y = min(x, hi_x), min(y, hi_y)
        return {"x": x, "y": y}

    return {"box": {"x": x0, "y": y0, "w": w, "h": h}, "click": clamp(cx, cy), "left": clamp(left_x, left_y)}


def _view(m: Match, n: int, prep: Prepared) -> dict[str, Any]:
    pts = to_monitor(m.box, prep.scale, prep.origin, (prep.width, prep.height), m.line_height)
    return {"n": n, "text": m.text, "score": m.score, "exact": m.score >= 1.0, "conf": m.conf, **pts}


def annotate(png: bytes, region: dict | None, limit: tuple[int, int] | None, matches: list[dict[str, Any]], *,
             max_pixels: int = MONITOR_MAX_PIXELS) -> bytes:
    """The (cropped) screenshot with a numbered rectangle on each match box and a dot on `click` and `left`."""
    from PIL import Image, ImageDraw

    cropped, _w, _h, _g, origin = gridmod.crop_and_overlay(png, region, "none", limit, max_pixels=max_pixels)
    img = Image.open(io.BytesIO(cropped)).convert("RGB")
    d = ImageDraw.Draw(img)
    for m in matches:
        b = m["box"]
        x, y = b["x"] - origin[0], b["y"] - origin[1]
        d.rectangle([x, y, x + b["w"], y + b["h"]], outline=(255, 0, 0), width=2)
        d.text((x + 2, max(0, y - 12)), str(m["n"]), fill=(255, 0, 0))
        for key, color in (("click", (0, 160, 0)), ("left", (0, 0, 255))):
            px, py = m[key]["x"] - origin[0], m[key]["y"] - origin[1]
            d.ellipse([px - 3, py - 3, px + 3, py + 3], fill=color)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


# ---------------------------------------------------------------- the whole search

@dataclass
class Found:
    origin: tuple[int, int]
    size: tuple[int, int]
    words: int
    matches: list[dict[str, Any]] = field(default_factory=list)
    near: list[dict[str, Any]] = field(default_factory=list)
    second_skipped: bool = False  # no exact match, and the second reading did not finish: the result is the first one's only


def _second_reading(prep: Prepared, lang: str, deadline: float, run: Callable[..., str],
                    clock: Callable[[], float]) -> list[Word] | None:
    """The words of the normalised picture; None when there was not enough time left for it or Tesseract failed."""
    mpixels = prep.width * prep.height * prep.scale ** 2 / 1e6
    if deadline - clock() < MIN_PASS_SECONDS + NORMALISE_S_PER_MPIXEL * mpixels:
        return None
    second = normalise(prep)
    left = deadline - clock()
    if left < MIN_PASS_SECONDS:
        return None
    try:
        return parse_tsv(run(second.png, lang, 11, left))
    except FindTextError:
        return None


def find_text(png: bytes, query: str, lang: str, *, region: dict | None = None, limit: tuple[int, int] | None = None,
              min_score: float = 0.8, max_matches: int = 5, timeout: float = TOTAL_TIMEOUT,
              run: Callable[..., str] | None = None, clock: Callable[[], float] = time.monotonic,
              max_pixels: int = MONITOR_MAX_PIXELS) -> Found:
    """Search ``query`` on the screenshot. ValueError for a bad region / query / image, FindTextError for a failure of the first
    reading. ``timeout`` bounds the whole search (both readings): each gets what is left of it. Only an exact match (score 1.0)
    ends the search after the first one; otherwise the normalised picture is read too and the matches of both are put together.
    When that second reading has not enough time left (see ``_second_reading``) or fails, the first one's result is returned with
    ``second_skipped`` set."""
    check_lang(lang)
    q = normalize(query)
    if not q:
        raise ValueError("the query has no letters or digits")
    run = run or run_tesseract  # looked up at call time
    deadline = clock() + timeout
    prep = prepare(png, region, limit, max_pixels=max_pixels)
    words = parse_tsv(run(prep.png, lang, 11, max(MIN_PASS_SECONDS, deadline - clock())))
    n_words, cands, skipped = len(words), candidates(lines(words), query), False
    if not any(m.score >= 1.0 for m in cands):
        second = _second_reading(prep, lang, deadline, run, clock)
        if second is None:
            skipped = True
        else:
            n_words = max(n_words, len(second))
            # both pictures share scale and crop, so the boxes are in the same coordinates
            cands = _best_per_place(cands + candidates(lines(second), query), len(q.split()))
    hits = [m for m in cands if m.score >= min_score]
    matches = [_view(m, i + 1, prep) for i, m in enumerate(hits[:max_matches])]
    near = [] if matches else [_view(m, i + 1, prep) for i, m in enumerate(_near(cands))]
    return Found(prep.origin, (prep.width, prep.height), n_words, matches, near, skipped)


# ---------------------------------------------------------------- reading all text (support_read_text)

@dataclass(frozen=True)
class Line:
    """A recognised line in the prepared (scaled) image."""
    text: str  # clean_line'd
    conf: float
    box: tuple[int, int, int, int]


@dataclass(frozen=True)
class ReadLine:
    """A recognised line in monitor pixels."""
    text: str
    conf: int
    box: tuple[int, int, int, int]  # x, y, w, h
    click: tuple[int, int]


@dataclass
class ReadResult:
    origin: tuple[int, int]
    size: tuple[int, int]
    lines: list[ReadLine] = field(default_factory=list)
    second_skipped: bool = False  # the second reading had no time left or failed (the lines are the first one's)


def clean_line(text: str) -> str:
    """Text of the PC's screen as ONE line that cannot look like the untrusted-data marker: everything not printable (line breaks,
    zero-width and bidi controls) is a space, `<` before `untrusted` is written `‹`, at most READ_LINE_CHARS characters."""
    t = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    t = _MARKER_OPEN.sub("‹", t)
    return t if len(t) <= READ_LINE_CHARS else t[:READ_LINE_CHARS] + "…"


def reading_order(items: list[Line]) -> list[Line]:
    """Top to bottom, then left to right. A line belongs to a row when its middle and that of the row's first line are less than
    half of the SMALLER of the two heights apart: a tall box (a pane border read as `|`) does not pull other rows into its own."""
    def middle(v: Line) -> float:
        return v.box[1] + v.box[3] / 2

    rows: list[list[Line]] = []
    for line in sorted(items, key=lambda v: (middle(v), v.box[0])):
        if rows and middle(line) - middle(rows[-1][0]) < min(line.box[3], rows[-1][0].box[3]) / 2:
            rows[-1].append(line)
        else:
            rows.append([line])
    return [line for row in rows for line in sorted(row, key=lambda v: v.box[0])]


def confident_lines(words: list[Word], min_conf: float = READ_MIN_CONF) -> list[list[Word]]:
    """Tesseract's lines of one reading without the noise: words with nothing printable are dropped, then the lines whose mean
    word confidence is under ``min_conf``."""
    kept = []
    for ws in lines(words):
        ws = [w for w in ws if clean_line(w.text)]
        if ws and sum(w.conf for w in ws) / len(ws) >= min_conf:
            kept.append(ws)
    return kept


@dataclass(frozen=True)
class _Placed:
    """A word of one reading, with what decides whether it stays and which row it belongs to."""
    word: Word
    reading: int
    rank: float
    middle: float  # of the row it belongs to
    height: float
    seen: dict[int, tuple[int, int, int]]  # reading -> the Tesseract line it put this word (or one at this place) into


def _cyrillic(text: str) -> bool:
    return any("\u0400" <= ch <= "\u04ff" for ch in text)


# scratch switches of the candidate fixes; all off is the code of main
DOUBLED_RULE = 0  # 1 (A1): a letter read twice in two forms counts as one letter; 2 (A2): and is marked down
DOUBLED_PENALTY = 25.0
SIDE_MARKS = 0  # 1 (B1): a `|` on the side of a control is left out beside a text
SIDE_HEIGHT_MEDIAN = 0  # B2: the height is the median low of the texts, not the tallest
SIDE_SLACK = EDGE_SLACK  # B3: 2
SIDE_ANY_SIGN = 0  # B4: every sign without a letter or a digit, not only `|`
# third round: DOUBLED_RULE 3 (A3): the doubled word gives way only to the same letter read once at its place; 4 (A4): and only
# when that one is at most DOUBLED_PENALTY less sure
SIDE_WHOLE = 0  # B6: the height is that of the ink of the whole word
SIDE_STEP = 0  # B7: the edge counts only when the ground left of it differs from that right of it
SIDE_PAST = None  # B9: (up, down) in text heights from the middle: the edge must go on past both


def _doubled(text: str) -> bool:
    """One letter read twice in two forms: `xX`, `Xx`."""
    raw = [ch for ch in text if ch.isalnum()]
    core = normalize(text)
    return len(raw) == 2 and len(core) == 2 and core[0] == core[1] and raw[0] != raw[1]


def _rank(w: Word, mostly_cyrillic: bool) -> float:
    """Which of two words of different readings at one place stays: the confidence, weighted by the length up to 4 letters (a
    stray sign does not beat a word). A short Cyrillic word is marked down, but never in a mostly Cyrillic line: a Russian line
    and a long Russian word compete on confidence alone. Two readings that both give Cyrillic are marked alike, so the mark
    decides only when they disagree on the alphabet."""
    letters = len(normalize(w.text))
    conf = w.conf
    if DOUBLED_RULE in (1, 2) and _doubled(w.text):
        if DOUBLED_RULE == 2:
            return conf - DOUBLED_PENALTY
        letters = 1
    if not mostly_cyrillic and letters <= SHORT_WORD and _cyrillic(w.text):
        conf -= CYRILLIC_PENALTY
    return conf * max(1, min(4, letters))


def _without_doubled(placed: list[_Placed]) -> list[_Placed]:
    """Leaves out a letter read twice (`xX`) where another reading has the same letter once at its place."""
    singles = _Places()
    for p in placed:
        if _letters(p.word) == 1 and len(normalize(p.word.text)) == 1:
            singles.add(_union([p.word]), p.reading, p)
    out = []
    for p in placed:
        if _doubled(p.word.text):
            letter = normalize(p.word.text)[0]
            there = next((q for q in singles.overlapping(_union([p.word]), p.reading) if normalize(q.word.text) == letter
                          and (DOUBLED_RULE == 3 or q.word.conf >= p.word.conf - DOUBLED_PENALTY)), None)
            if there is not None:
                there.seen.setdefault(p.reading, p.seen[p.reading])
                continue
        out.append(p)
    return out


def _place(ws: list[Word], reading: int) -> list[_Placed]:
    """The words of one Tesseract line. They take the row of its longest word, so that a dash or a comma stays with its text; a
    word that is not at that height (a tall border read as `|`) keeps its own."""
    ref = max(ws, key=lambda w: (len(normalize(w.text)), w.conf))
    ref_middle = ref.top + ref.height / 2
    words = [w for w in ws if any(ch.isalpha() for ch in w.text)]  # dashes and numbers say nothing about the language
    mostly_cyrillic = sum(_cyrillic(w.text) for w in words) * 2 > len(words)
    placed = []
    for w in ws:
        middle, height = w.top + w.height / 2, w.height
        if abs(middle - ref_middle) < ref.height / 2:
            middle, height = ref_middle, ref.height
        placed.append(_Placed(w, reading, _rank(w, mostly_cyrillic), middle, height, {reading: (w.block, w.par, w.line)}))
    return placed


def _line(part: list[_Placed]) -> Line:
    ws = [p.word for p in part]
    return Line(clean_line(" ".join(w.text for w in ws)), sum(w.conf for w in ws) / len(ws), _union(ws))


def _bands(placed: list[_Placed]) -> list[list[_Placed]]:
    """Words sorted by the middle of their row, cut where the next one is not at that height."""
    rows: list[list[_Placed]] = []
    for p in sorted(placed, key=lambda p: (p.middle, p.word.left)):
        if rows and p.middle - rows[-1][0].middle < min(p.height, rows[-1][0].height) / 2:
            rows[-1].append(p)
        else:
            rows.append([p])
    return rows


def _by_height(placed: list[_Placed]) -> list[list[_Placed]]:
    """The words in rows. Those with a letter or a digit make the rows. A sign without one (a dash, a dot: low, often a Tesseract
    line of its own) then goes to the row that covers its middle, so it does not cut that row in two; signs that no row covers
    make rows of their own."""
    words, signs = [], []
    for p in placed:
        (words if any(ch.isalnum() for ch in p.word.text) else signs).append(p)
    rows = _bands(words)
    middles = [row[0].middle for row in rows]
    alone = []
    for p in signs:
        i = bisect.bisect_left(middles, p.middle)  # the nearest rows are on both sides of this place
        near = [j for j in (i - 1, i) if 0 <= j < len(rows) and abs(p.middle - middles[j]) < rows[j][0].height / 2]
        if near:
            j = min(near, key=lambda j: abs(p.middle - middles[j]))
            rows[j].append(replace(p, middle=middles[j], height=rows[j][0].height))
        else:
            alone.append(p)
    return rows + _bands(alone)


def _apart(a: _Placed, b: _Placed) -> bool:
    """A reading saw both words, and none that did had them in one Tesseract line."""
    shared = a.seen.keys() & b.seen.keys()
    return bool(shared) and all(a.seen[r] != b.seen[r] for r in shared)


def _speck(p: _Placed, scale: int) -> bool:
    """A speck that no word of the first reading (the picture as it is) lies on."""
    w = p.word
    return 0 not in p.seen and len(w.text) <= SPECK_CHARS and max(w.width, w.height) <= SPECK_SIDE * scale


def _letters(w: Word) -> int:
    return sum(ch.isalnum() for ch in w.text)


def _centre(w: Word) -> float:
    return w.left + w.width / 2


@functools.lru_cache(maxsize=256)
def _off_ground(ground: int) -> bytes:
    """The table for ``bytes.translate``: 1 for a grey further than INK_DIFF from ``ground``, else 0."""
    return bytes(abs(v - ground) > INK_DIFF for v in range(256))


def _ink(picture, w: Word, scale: int) -> Word:
    """``w`` with its box drawn close around its ink: a reading of the normalised picture can draw the box of a word to the edges
    of the filled button it is on. The ground is the commonest grey of the middle half of the box, the word's rows are those where
    that half has ink but is not full of it. A column full of ink over these rows is the stem of a letter unless it goes on both
    above and below them (see LINE_PAST). The pixels are counted in bytes: there are very many words to a second."""
    past = LINE_PAST * scale
    over = min(past, w.top)  # rows of the picture above the box that are looked at too
    crop = picture.crop((w.left, w.top - over, w.left + w.width, min(picture.height, w.top + w.height + past)))
    width, tall = crop.size
    start, end = width // 4, width - width // 4  # the middle half
    counts = crop.crop((start, over, end, over + w.height)).histogram()
    ink = crop.tobytes().translate(_off_ground(counts.index(max(counts))))  # row after row
    full = FULL_INK * (end - start)
    rows = [y for y in range(w.height) if 0 < ink.count(1, (over + y) * width + start, (over + y) * width + end) < full]
    if not rows:
        return w
    top, bottom = over + rows[0], over + rows[-1] + 1  # in the crop

    def column(x: int, y0: int, y1: int) -> int:  # the pixels of ink of a column between these rows
        return ink[y0 * width + x:y1 * width:width].count(1)

    own = [column(x, top, bottom) for x in range(width)]
    lines: set[int] = set()
    if top >= past and bottom + past <= tall:
        lines = {x for x, n in enumerate(own) if n >= FULL_INK * (bottom - top)
                 and column(x, top - past, top) == past and column(x, bottom, bottom + past) == past}
    inked = [x for x, n in enumerate(own) if n and x not in lines]
    if not inked:
        return w
    return replace(w, left=w.left + inked[0], top=w.top + rows[0], width=inked[-1] + 1 - inked[0], height=bottom - top)


def _ink_whole(picture, w: Word, scale: int) -> Word:
    """``_ink`` with the rows taken from the whole width of its ink, not its middle half: ascenders and capitals count wherever
    they are. The rows go on from those of ``_ink`` over gaps of at most LINE_PAST (the dot of a letter)."""
    ink = _ink(picture, w, scale)
    if ink is w:
        return w
    counts = picture.crop((w.left + w.width // 4, w.top, w.left + w.width - w.width // 4, w.top + w.height)).histogram()
    crop = picture.crop((ink.left, w.top, ink.left + ink.width, w.top + w.height))
    data = crop.tobytes().translate(_off_ground(counts.index(max(counts))))
    width, full = crop.width, FULL_INK * crop.width
    rows = {y for y in range(w.height) if 0 < data.count(1, y * width, (y + 1) * width) < full}
    top, bottom = ink.top - w.top, ink.top - w.top + ink.height - 1
    for y in sorted((y for y in rows if y < top), reverse=True):
        if top - y - 1 > LINE_PAST * scale:
            break
        top = y
    for y in sorted(y for y in rows if y > bottom):
        if y - bottom - 1 > LINE_PAST * scale:
            break
        bottom = y
    return replace(ink, top=w.top + top, height=bottom + 1 - top)


def _step_across(picture, columns: list[int], top: int, bottom: int, scale: int) -> bool:
    """The ground a few pixels left of an edge differs from that right of it: the side of a filled control, not a line."""
    runs = [[columns[0], columns[0]]]
    for x in columns[1:]:
        if x - runs[-1][1] > EDGE_THIN * scale:
            runs.append([x, x])
        else:
            runs[-1][1] = x

    def ground(a: int, b: int) -> int | None:
        a, b = max(0, a), min(picture.width, b)
        if b <= a:
            return None
        counts = picture.crop((a, top, b, bottom)).histogram()
        return counts.index(max(counts))

    for lo, hi in runs:
        left, right = ground(lo - 4 * scale, lo - scale), ground(hi + scale, hi + 4 * scale)
        if left is not None and right is not None and abs(left - right) > EDGE_STEP:
            return True
    return False


def _edges(picture, x0: int, x1: int, top: int, bottom: int, scale: int) -> set[int]:
    """The columns of ``picture`` (grayscale, prepared pixels) from ``x0`` to ``x1`` where the grey steps on almost every row from
    ``top`` to ``bottom``."""
    from PIL import Image, ImageChops

    x0, x1 = max(0, x0), min(picture.width, x1)
    top, bottom = max(0, top), min(picture.height, bottom)
    if x1 - x0 <= scale or bottom - top < 2:
        return set()
    strip = picture.crop((x0, top, x1, bottom))
    step = ImageChops.difference(strip, _shift(strip, scale, 0)).point([255 if v > EDGE_STEP else 0 for v in range(256)])
    columns = step.resize((strip.width, 1), Image.BOX).tobytes()[:-scale]  # the mean of each column; the last have no neighbour
    return {x0 + x + scale // 2 for x, v in enumerate(columns) if v >= EDGE_COVER * 255}


def _cut_at_edges(part: list[_Placed], picture, scale: int) -> list[list[_Placed]]:
    """A part of a row cut at the edges of controls between its texts. A text is a word with two letters or digits: a lone sign or
    letter may be a mark of an edge, so it does not decide. A word goes to the side of a cut that the middle of its ink is on, a
    sign to that of its box. In a cut row a lone letter or digit whose ink is as thin as an edge and on one is left out (its box,
    where no ink is found), and so is a sign without either whose box is on one."""
    words = [p.word for p in part if _letters(p.word) >= 2]
    if picture is None or len(words) < 2:
        return [part]
    texts = [_ink(picture, w, scale) for w in words]
    inked = {id(w): ink for w, ink in zip(words, texts)}
    height = statistics.median_low(w.height for w in texts)
    middle = statistics.median(w.top + w.height / 2 for w in texts)
    first, last = int(min(map(_centre, texts))), int(max(map(_centre, texts)))

    def edges(reach: float, least: float) -> set[int]:
        top, bottom = max(0, round(middle - reach * height)), min(picture.height, round(middle + reach * height))
        if bottom - top < least * height:
            return set()
        return _edges(picture, first, last, top, bottom, scale)

    walls = edges(WALL_REACH, WALL_BAND_HEIGHTS)
    found = sorted(walls | edges(EDGE_REACH, EDGE_BAND_HEIGHTS))  # sorted and searched by bisection: a picture can have very many

    def crossed(w: Word) -> list[int]:
        inside = EDGE_INSIDE * scale
        return found[bisect.bisect_right(found, w.left + inside):bisect.bisect_left(found, w.left + w.width - inside)]

    in_words = {x for w in texts if _letters(w) >= EDGE_LONG_WORD for x in crossed(w)}
    found = [x for x in found if x not in in_words]
    texts = sorted((w for w in texts if not crossed(w)), key=_centre)
    centres = [_centre(w) for w in texts]
    ends = list(itertools.accumulate((w.left + w.width for w in texts), max))  # the furthest right of texts[:i + 1]
    starts = list(itertools.accumulate((w.left for w in reversed(texts)), min))[::-1]  # the furthest left of texts[i:]
    cuts = []
    for x in found:
        i = bisect.bisect_left(centres, x)  # texts[:i] are left of the edge
        if 0 < i < len(texts) and (x in walls or starts[i] - ends[i - 1] > EDGE_GAP_HEIGHTS * height):
            cuts.append(x)
    if not cuts:
        return [part]
    slack = EDGE_SLACK * scale

    def on_edge(w: Word) -> bool:
        i = bisect.bisect_left(found, w.left - slack)
        return i < len(found) and found[i] <= w.left + w.width + slack

    pieces: dict[int, list[_Placed]] = {}
    for p in part:
        letters, w = _letters(p.word), inked.get(id(p.word), p.word)
        if letters == 1:  # the box of a reading can be drawn out to the edges of its button
            w = _ink(picture, w, scale)
        if letters >= 2 or not on_edge(w) or (letters == 1 and w.width > EDGE_THIN * scale):
            pieces.setdefault(bisect.bisect_right(cuts, _centre(w)), []).append(p)
    return [pieces[i] for i in sorted(pieces)]


def _without_side_marks(part: list[_Placed], picture, scale: int) -> list[_Placed]:
    """Leaves out a `|` that a reading made of the side of a control, also left of the first and right of the last text."""
    if picture is None:
        return part
    signs = [p.word for p in part if (not _letters(p.word) if SIDE_ANY_SIGN else p.word.text == "|")]
    words = [p.word for p in part if _letters(p.word) >= 2]
    if not signs or not words:
        return part
    texts = [(_ink_whole if SIDE_WHOLE else _ink)(picture, w, scale) for w in words]
    heights = [w.height for w in texts]
    height = statistics.median_low(heights) if SIDE_HEIGHT_MEDIAN else max(heights)
    middle = statistics.median(w.top + w.height / 2 for w in texts)
    top, bottom = max(0, round(middle - EDGE_REACH * height)), min(picture.height, round(middle + EDGE_REACH * height))
    if bottom - top < EDGE_BAND_HEIGHTS * height:
        return part
    slack = SIDE_SLACK * scale
    x0 = min(w.left for w in signs) - slack - scale
    x1 = max(w.left + w.width for w in signs) + slack + scale
    found = sorted(_edges(picture, x0, x1, top, bottom, scale))
    if SIDE_PAST:
        past = LINE_PAST * scale
        above, below = round(middle - SIDE_PAST[0] * height), round(middle + SIDE_PAST[1] * height)
        if above < past or below + past > picture.height:
            return part
        beyond = _edges(picture, x0, x1, above - past, above, scale) & _edges(picture, x0, x1, below, below + past, scale)
        found = [x for x in found if x in beyond]

    def on_edge(w: Word) -> bool:
        i = bisect.bisect_left(found, w.left - slack)
        here = found[i:bisect.bisect_right(found, w.left + w.width + slack)]
        return bool(here) and (not SIDE_STEP or _step_across(picture, here, top, bottom, scale))

    drop = {id(w) for w in signs if on_edge(w)}
    return [p for p in part if id(p.word) not in drop]


def _rows(placed: list[_Placed], scale: int, picture=None) -> list[Line]:
    """Words put into rows by place (whichever reading they are of), each row cut where the gap is wide and, with ``picture``,
    at the edges of controls; a row of specks only is left out."""
    parts: list[list[_Placed]] = []
    for row in _by_height(placed):
        row.sort(key=lambda p: p.word.left)
        part, last = [row[0]], row[0]  # last: the word of the part that reaches furthest to the right
        for p in row[1:]:
            heights = ROW_GAP_APART_HEIGHTS if _apart(last, p) else ROW_GAP_HEIGHTS
            if p.word.left - (last.word.left + last.word.width) > heights * min(last.height, p.height):
                parts.append(part)
                part = []
            if not part or p.word.left + p.word.width > last.word.left + last.word.width:
                last = p
            part.append(p)
        parts.append(part)
    if SIDE_MARKS:
        parts = [_without_side_marks(part, picture, scale) for part in parts]
    pieces = [piece for part in parts for piece in _cut_at_edges(part, picture, scale)]
    return [_line(piece) for piece in pieces if not all(_speck(p, scale) for p in piece)]


def merge_lines(*readings: list[Word], scale: int = 1, picture=None) -> list[Line]:
    """The words of one or more readings of one picture as lines in reading order (at most READ_MAX_LINES). Each reading loses
    its noise lines (``confident_lines``). Where words of different readings overlap, the better one stays (``_rank``; equal: of
    the earlier reading), so a right word is not lost together with a line of junk; words of one reading never drop each other.
    The rows are then built anew by place and cut at wide gaps (narrower ones between words that were read apart) and at the
    edges of controls that ``picture`` shows (the prepared picture as it is, a grayscale PIL image). The first reading is that
    of this picture; a row of specks that it does not show is left out (``scale``: prepared pixels per monitor pixel)."""
    placed = [p for i, words in enumerate(readings) for ws in confident_lines(words) for p in _place(ws, i)]
    if DOUBLED_RULE in (3, 4):
        placed = _without_doubled(placed)
    places, kept = _Places(), []
    for p in sorted(placed, key=lambda p: (-p.rank, p.reading)):
        box = _union([p.word])
        there = next(places.overlapping(box, p.reading), None)
        if there is None:
            places.add(box, p.reading, p)
            kept.append(p)
        else:
            there.seen.setdefault(p.reading, p.seen[p.reading])  # the word that stays was in this line of that reading too
    return reading_order(_rows(kept, scale, picture))[:READ_MAX_LINES]


def read_lines(png: bytes, lang: str, *, region: dict | None = None, limit: tuple[int, int] | None = None, both: bool = True,
               deadline: float | None = None, run: Callable[..., str] | None = None, clock: Callable[[], float] = time.monotonic,
               max_pixels: int = MONITOR_MAX_PIXELS) -> ReadResult:
    """All lines of text on the screenshot. ValueError for a bad region / image, FindTextError for a failure of the first reading.
    The normalised picture is read too when ``both``, or when the first reading gave nothing; its failure or lack of time only
    sets ``second_skipped``. ``deadline`` is a value of ``clock``: time waited for a worker thread counts."""
    check_lang(lang)
    deadline = clock() + TOTAL_TIMEOUT if deadline is None else deadline
    run = run or run_tesseract  # looked up at call time
    prep = prepare(png, region, limit, max_pixels=max_pixels)
    left = deadline - clock()
    if left < MIN_PASS_SECONDS:
        raise FindTextError("ocr_timeout: no time was left for text recognition; narrow the region")
    words = parse_tsv(run(prep.png, lang, 11, left))
    second: list[Word] = []
    skipped = False
    if both or not confident_lines(words):
        got = _second_reading(prep, lang, deadline, run, clock)
        second, skipped = got or [], got is None
    res = ReadResult(prep.origin, (prep.width, prep.height), second_skipped=skipped)
    from PIL import Image

    picture = Image.open(io.BytesIO(prep.png)).convert("L")
    for line in merge_lines(words, second, scale=prep.scale, picture=picture):
        pts = to_monitor(line.box, prep.scale, prep.origin, res.size)
        box, click = pts["box"], pts["click"]
        res.lines.append(ReadLine(line.text, round(line.conf), (box["x"], box["y"], box["w"], box["h"]), (click["x"], click["y"])))
    return res
