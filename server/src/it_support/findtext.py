# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""support_find_text and support_read_text: find a text on a screenshot with Tesseract, or read all of it, with exact click points in
monitor pixels.

Pure functions (no relay state): the handler in mcp_tools.py takes a fresh screenshot and calls ``find_text`` in a worker
thread. CPU/memory heavy and fed by untrusted PC data (the PNG), so callers run it off the event loop.

Pipeline: ``prepare`` (crop to the region, grayscale, upscale) -> ``run_tesseract`` (TSV) -> ``parse_tsv`` -> ``lines``
-> ``match`` (word windows of n and n+-1 words per line) -> ``to_monitor`` (undo the scale, add the region origin).
When nothing is found, the pass is repeated once on the inverted image (light text on a dark theme)."""
from __future__ import annotations

import difflib
import io
import os
import re
import statistics
import subprocess
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field, replace
from typing import Any, Callable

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
NEAR_MIN_SCORE = 0.5
NEAR_COUNT = 3
PREFIX_SCORE = 0.95
LEFT_HEIGHTS = 1.0  # `left` = this many median line heights left of the text (a checkbox / radio of a label)
READ_MIN_CONF = 40.0  # support_read_text: a line read with a lower mean word confidence is noise (icons, textures)
READ_MAX_LINES = 1000  # of one pass, from the top: bounds the merge
READ_LINE_CHARS = 500  # of one line's text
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

def prepare(png: bytes, region: dict | None, limit: tuple[int, int] | None = None, *, invert: bool = False,
            max_pixels: int = MONITOR_MAX_PIXELS) -> Prepared:
    """Crop to ``region`` (gridmod.crop_and_overlay: header checks, region bounds -> ValueError), grayscale, LANCZOS x2."""
    from PIL import Image, ImageOps

    cropped, w, h, _grid, origin = gridmod.crop_and_overlay(png, region, "none", limit, max_pixels=max_pixels)
    img = Image.open(io.BytesIO(cropped)).convert("L")
    scale = UPSCALE if w * h * UPSCALE * UPSCALE <= MAX_SCALED_PIXELS else 1
    if scale > 1:
        img = img.resize((w * scale, h * scale), Image.LANCZOS)
    if invert:
        img = ImageOps.invert(img)
    out = io.BytesIO()
    img.save(out, "PNG")
    return Prepared(out.getvalue(), scale, origin, w, h)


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


def candidates(line_words: list[list[Word]], query: str, floor: float = NEAR_MIN_SCORE) -> list[Match]:
    """Every window of n-1, n and n+1 words per line scoring at least ``floor``, de-duplicated by overlap (best first),
    sorted by score, then closeness to n words, then top-left."""
    q = normalize(query)
    if not q:
        raise ValueError("the query has no letters or digits")
    n = len(q.split())
    raw: list[tuple[float, int, int, int, Match]] = []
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
                raw.append((score, abs(k - n), box[1], box[0],
                            Match(" ".join(w.text for w, _t in win), score, conf, box, float(height), k)))
    raw.sort(key=lambda r: (-r[0], r[1], r[2], r[3]))
    kept_m: list[Match] = []
    for _s, _d, _y, _x, m in raw:
        if not any(_overlaps(m.box, o.box) for o in kept_m):
            kept_m.append(m)
    return kept_m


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
    return {"n": n, "text": m.text, "score": m.score, "conf": m.conf, **pts}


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
    inverted: bool = False
    inverted_skipped: bool = False  # nothing found and the inverted pass had no time left or timed out (the result is the normal pass only)


def _pass(prep: Prepared, query: str, lang: str, min_score: float, timeout: float,
          run: Callable[..., str]) -> tuple[int, list[Match], list[Match]]:
    words = parse_tsv(run(prep.png, lang, 11, timeout))
    cands = candidates(lines(words), query)
    return len(words), [m for m in cands if m.score >= min_score], cands


def find_text(png: bytes, query: str, lang: str, *, region: dict | None = None, limit: tuple[int, int] | None = None,
              min_score: float = 0.8, max_matches: int = 5, timeout: float = TOTAL_TIMEOUT,
              run: Callable[..., str] | None = None, clock: Callable[[], float] = time.monotonic,
              max_pixels: int = MONITOR_MAX_PIXELS) -> Found:
    """Search ``query`` on the screenshot. ValueError for a bad region / query / image, FindTextError for Tesseract failures.
    ``timeout`` bounds the whole search (both Tesseract passes): each pass gets what is left of it. The inverted image is
    read only when the normal one yields no match; when it has less than MIN_PASS_SECONDS left or times out, the normal pass's (empty) result is returned with ``inverted_skipped`` set instead of an error."""
    check_lang(lang)
    if not normalize(query):
        raise ValueError("the query has no letters or digits")
    run = run or run_tesseract  # looked up at call time
    deadline = clock() + timeout
    prep = prepare(png, region, limit, max_pixels=max_pixels)
    n_words, hits, cands = _pass(prep, query, lang, min_score, max(MIN_PASS_SECONDS, deadline - clock()), run)
    inverted = skipped = False
    if not hits:
        left = deadline - clock()
        if left < MIN_PASS_SECONDS:
            skipped = True
        else:
            iprep = prepare(png, region, limit, invert=True, max_pixels=max_pixels)
            try:
                n2, hits2, cands2 = _pass(iprep, query, lang, min_score, max(MIN_PASS_SECONDS, deadline - clock()), run)
            except FindTextError as exc:
                if not str(exc).startswith("ocr_timeout"):
                    raise
                skipped = True
            else:
                if hits2:
                    prep, n_words, hits, cands, inverted = iprep, n2, hits2, cands2, True
                else:
                    n_words = max(n_words, n2)
                    # both passes share scale and crop, so the boxes of the near candidates are in the same coordinates
                    cands = cands + [m for m in cands2 if not any(_overlaps(m.box, o.box) for o in cands)]
    matches = [_view(m, i + 1, prep) for i, m in enumerate(hits[:max_matches])]
    near = [] if matches else [_view(m, i + 1, prep) for i, m in enumerate(_near(cands))]
    return Found(prep.origin, (prep.width, prep.height), n_words, matches, near, inverted, skipped)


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
    inverted_skipped: bool = False  # the inverted pass had no time left or failed (the lines are the normal pass's)


def clean_line(text: str) -> str:
    """Text of the PC's screen as ONE line that cannot look like the untrusted-data marker: everything not printable (line breaks,
    zero-width and bidi controls) is a space, `<` before `untrusted` is written `‹`, at most READ_LINE_CHARS characters."""
    t = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    t = _MARKER_OPEN.sub("‹", t)
    return t if len(t) <= READ_LINE_CHARS else t[:READ_LINE_CHARS] + "…"


def invert(prep: Prepared) -> Prepared:
    """The inverted image of ``prep`` (same scale, origin and size)."""
    from PIL import Image, ImageOps

    out = io.BytesIO()
    ImageOps.invert(Image.open(io.BytesIO(prep.png)).convert("L")).save(out, "PNG")
    return replace(prep, png=out.getvalue())


def text_lines(words: list[Word], min_conf: float = READ_MIN_CONF) -> list[Line]:
    """The words as lines in reading order (at most READ_MAX_LINES); empty ones and those under ``min_conf`` are dropped."""
    found: list[Line] = []
    for ws in lines(words):
        text = clean_line(" ".join(w.text for w in ws))
        conf = sum(w.conf for w in ws) / len(ws)
        if text and conf >= min_conf:
            found.append(Line(text, conf, _union(ws)))
    return reading_order(found)[:READ_MAX_LINES]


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


def merge_lines(*passes: list[Line]) -> list[Line]:
    """The lines of several passes over one image, one per place: where lines of different passes overlap, the longer and surer one
    stays (equal: the earlier pass). Lines of one pass never drop each other."""
    ranked = sorted(((i, line) for i, p in enumerate(passes) for line in p), key=lambda v: -v[1].conf * len(v[1].text.replace(" ", "")))
    kept: list[tuple[int, Line]] = []
    for i, line in ranked:
        if not any(i != j and _overlaps(line.box, o.box) for j, o in kept):
            kept.append((i, line))
    return reading_order([line for _i, line in kept])


def read_lines(png: bytes, lang: str, *, region: dict | None = None, limit: tuple[int, int] | None = None, both: bool = True,
               deadline: float | None = None, run: Callable[..., str] | None = None, clock: Callable[[], float] = time.monotonic,
               max_pixels: int = MONITOR_MAX_PIXELS) -> ReadResult:
    """All lines of text on the screenshot. ValueError for a bad region / image, FindTextError for a failure of the normal pass.
    The inverted image (light text on dark) is read too when ``both``, or when the normal one gave nothing; its failure or lack of
    time only sets ``inverted_skipped``. ``deadline`` is a value of ``clock``: time waited for a worker thread counts."""
    check_lang(lang)
    deadline = clock() + TOTAL_TIMEOUT if deadline is None else deadline
    run = run or run_tesseract  # looked up at call time
    prep = prepare(png, region, limit, max_pixels=max_pixels)
    left = deadline - clock()
    if left < MIN_PASS_SECONDS:
        raise FindTextError("ocr_timeout: no time was left for text recognition; narrow the region")
    normal = text_lines(parse_tsv(run(prep.png, lang, 11, left)))
    inverted: list[Line] = []
    skipped = False
    if both or not normal:
        iprep = invert(prep)
        left = deadline - clock()
        if left < MIN_PASS_SECONDS:
            skipped = True
        else:
            try:
                inverted = text_lines(parse_tsv(run(iprep.png, lang, 11, left)))
            except FindTextError:
                skipped = True
    res = ReadResult(prep.origin, (prep.width, prep.height), inverted_skipped=skipped)
    for line in merge_lines(normal, inverted):
        pts = to_monitor(line.box, prep.scale, prep.origin, res.size)
        box, click = pts["box"], pts["click"]
        res.lines.append(ReadLine(line.text, round(line.conf), (box["x"], box["y"], box["w"], box["h"]), (click["x"], click["y"])))
    return res
