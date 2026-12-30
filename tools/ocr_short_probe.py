# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Scratch probe (not for merge): read the pictures of tools/ocr_short_pages.py with findtext.py as it is and say for the four
short texts where they are lost or garbled: each Tesseract pass alone, the confidence cut, the word merge, the rows."""
from __future__ import annotations

import argparse
import io
import json
import multiprocessing
import os
import re
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from html import unescape
from pathlib import Path

from PIL import Image

sys.path.insert(0, "server/src")
from it_support import findtext as ft  # noqa: E402

LANG = "eng+rus"
CASES = ("three", "x", "press", "path")


def rects(dom: Path) -> dict:
    m = re.search(r'<pre id="rects"[^>]*>(.*?)</pre>', dom.read_text(encoding="utf-8", errors="replace"), re.S)
    return json.loads(unescape(m.group(1)))


def targets(info: dict) -> dict:
    out = {}
    for e in info["els"]:
        if e["id"] == "D_3":
            out["three"] = e
        elif e["text"] == "x" and "x" not in out:  # D_x of the dark strip comes first
            out["x"] = e
        elif e["id"] == "press":
            out["press"] = e
        elif e["text"].startswith("C:\\Temp"):
            out["path"] = e
    return out


def inside(box_prep, scale, rect, pad=2) -> bool:
    """the centre of a box of the prepared picture lies in ``rect`` (monitor pixels, x y w h)"""
    x, y = (box_prep[0] + box_prep[2] / 2) / scale, (box_prep[1] + box_prep[3] / 2) / scale
    return rect[0] - pad <= x <= rect[0] + rect[2] + pad and rect[1] - pad <= y <= rect[1] + rect[3] + pad


def touches(box_prep, scale, rect, pad=2) -> bool:
    x0, y0, w, h = (v / scale for v in box_prep)
    return (x0 < rect[0] + rect[2] + pad and rect[0] - pad < x0 + w
            and y0 < rect[1] + rect[3] + pad and rect[1] - pad < y0 + h)


def box(w: ft.Word, scale) -> str:
    return f"[{w.left / scale:g},{w.top / scale:g},{w.width / scale:g},{w.height / scale:g}]"


def explain_cut(part, picture, scale) -> str:
    """what findtext._cut_at_edges looks at in this row, and the edges at the signs, which it does not search"""
    words = [p.word for p in part if ft._letters(p.word) >= 2]
    head = f"_cut_at_edges row {[p.word.text for p in part]}: texts of 2+ letters {[w.text for w in words]}"
    if len(words) < 2:
        return head + " -> fewer than 2, the row is returned as it is"
    texts = [ft._ink(picture, w, scale) for w in words]
    height = statistics.median_low(w.height for w in texts)
    middle = statistics.median(w.top + w.height / 2 for w in texts)
    first, last = int(min(map(ft._centre, texts))), int(max(map(ft._centre, texts)))

    def edges(x0, x1, reach, least):
        top, bottom = max(0, round(middle - reach * height)), min(picture.height, round(middle + reach * height))
        return [] if bottom - top < least * height else sorted(ft._edges(picture, x0, x1, top, bottom, scale))

    def both(x0, x1):
        return sorted({round(x / scale) for x in edges(x0, x1, ft.WALL_REACH, ft.WALL_BAND_HEIGHTS)
                       + edges(x0, x1, ft.EDGE_REACH, ft.EDGE_BAND_HEIGHTS)})

    out = head + f"; searched x {first / scale:g}..{last / scale:g} -> edges {both(first, last)}"
    for p in part:
        if not ft._letters(p.word):
            w = p.word
            out += (f"; sign {w.text!r} x {w.left / scale:g}..{(w.left + w.width) / scale:g}: edges over it (NOT searched) "
                    f"{both(w.left - 4 * scale, w.left + w.width + 4 * scale)}")
    return out


def trace_merge(readings, picture, scale, ft=ft):
    """findtext.merge_lines step by step, with what happens to every word; checked against merge_lines itself"""
    fate = {}  # (reading, block, par, line, num) -> list of texts
    key = lambda i, w: (i, w.block, w.par, w.line, w.num)
    placed = []
    for i, words in enumerate(readings):
        confident = ft.confident_lines(words)
        kept_keys = {key(i, w) for ws in confident for w in ws}
        for ws in ft.lines(words):
            mean = sum(w.conf for w in ws) / len(ws)
            for w in ws:
                if key(i, w) not in kept_keys:
                    fate[key(i, w)] = [f"DROPPED by confident_lines (line {w.block}/{w.par}/{w.line} mean conf {mean:.1f}, "
                                       f"words {[x.text for x in ws]})"]
        placed += [p for ws in confident for p in ft._place(ws, i)]
    places, kept = ft._Places(), []
    for p in sorted(ft._undoubled(placed), key=lambda p: (-p.rank, p.reading)):
        b = ft._union([p.word])
        there = next(places.overlapping(b, p.reading), None)
        if there is None:
            places.add(b, p.reading, p)
            kept.append(p)
            fate[key(p.reading, p.word)] = [f"kept in merge (rank {p.rank:.0f})"]
        else:
            there.seen.setdefault(p.reading, p.seen[p.reading])
            o = there.word
            fate[key(p.reading, p.word)] = [f"REPLACED in merge (rank {p.rank:.0f}) by pass{there.reading} {o.text!r} "
                                            f"{box(o, scale)} conf {o.conf:.0f} rank {there.rank:.0f}"]
    parts = []
    for row in ft._by_height(kept):
        row.sort(key=lambda p: p.word.left)
        part, last = [row[0]], row[0]
        for p in row[1:]:
            heights = ft.ROW_GAP_APART_HEIGHTS if ft._apart(last, p) else ft.ROW_GAP_HEIGHTS
            if p.word.left - (last.word.left + last.word.width) > heights * min(last.height, p.height):
                parts.append(part)
                part = []
            if not part or p.word.left + p.word.width > last.word.left + last.word.width:
                last = p
            part.append(p)
        parts.append(part)
    lines = []
    for part in parts:
        pieces = ft._cut_at_edges(part, picture, scale)
        if any(not ft._letters(p.word) for p in part):
            for p in part:
                fate[key(p.reading, p.word)].append(explain_cut(part, picture, scale) + f" -> {len(pieces)} piece(s)")
        left_in = {key(p.reading, p.word) for piece in pieces for p in piece}
        before = [p.word.text for p in part]
        for p in part:
            if key(p.reading, p.word) not in left_in:
                fate[key(p.reading, p.word)].append(f"LEFT OUT by _cut_at_edges (row before the cut {before})")
        for piece in pieces:
            line = ft._line(piece)
            speck = all(ft._speck(p, scale) for p in piece)
            note = f"row {line.text!r} {[round(v / scale) for v in line.box]} conf {line.conf:.0f}"
            if len(pieces) > 1:
                note += f" (piece of a row cut at edges; before {before})"
            for p in piece:
                fate[key(p.reading, p.word)].append(("DROPPED as a speck " if speck else "") + note)
            if not speck:
                lines.append(line)
    final = ft.reading_order(lines)[:ft.READ_MAX_LINES]
    assert [x.text for x in final] == [x.text for x in ft.merge_lines(*readings, scale=scale, picture=picture)]
    return final, fate, kept


def read_image(png: bytes):
    prep = ft.prepare(png, None)
    tsv = [ft.run_tesseract(prep.png, LANG, 11, 300.0)]
    norm = ft.normalise(prep)
    tsv.append(ft.run_tesseract(norm.png, LANG, 11, 300.0))
    return prep, norm, [ft.parse_tsv(t) for t in tsv]


def outcome(case, texts, row):
    """(label, reproduced the reported symptom)"""
    joined = " ".join(texts)
    if case == "three":
        if "3" in joined:
            return ("read" if joined == "3" else f"read in {joined!r}"), False
        return ("MISSING" if not joined else f"misread {joined!r}"), not joined
    if case == "x":
        if joined == "x":
            return "read", False
        return ("MISSING" if not joined else f"read {joined!r}"), "xX" in joined
    if case == "press":
        r = " / ".join(row)
        if r == "Press me":
            return "read", False
        return f"row {r!r}", "|" in r and ("Press me" in r or "Press те" in r)
    r = " / ".join(row)
    if "\\\\" in r:
        return f"doubled: {r!r}", "C:\\\\" in r
    return ("read" if r == r"C:\Temp\demo\report42.txt" else f"row {r!r}"), False


def one(job):
    path, info = job
    data = Path(path).read_bytes()
    prep, norm, readings = read_image(data)
    scale = prep.scale
    picture = Image.open(io.BytesIO(prep.png)).convert("L")
    final, fate, kept = trace_merge(readings, picture, scale)
    res = {"name": Path(path).stem, "mode": Path(path).parent.name, "cases": {}}
    for case, el in targets(info).items():
        rect = el["ink"] if case != "press" else el["box"]
        near = []
        for p in kept:
            w = p.word
            notes = " ".join(fate[(p.reading, w.block, w.par, w.line, w.num)])
            if inside(ft._union([w]), scale, rect) and "LEFT OUT" not in notes and "as a speck" not in notes:
                near.append(w)
        texts = [w.text for w in sorted(near, key=lambda w: w.left)]
        cx, cy = rect[0] + rect[2] / 2, rect[1] + rect[3] / 2
        row = [line.text for line in final if line.box[0] / scale <= cx <= (line.box[0] + line.box[2]) / scale
               and line.box[1] / scale <= cy <= (line.box[1] + line.box[3]) / scale]
        label, symptom = outcome(case, texts, row)
        trace = [f"element {el['text']!r} box={[round(v, 1) for v in el['box']]} ink={[round(v, 1) for v in el['ink']]}"]
        wide = [rect[0] - 4, rect[1], rect[2] + 8, rect[3]]
        if case == "press":
            wide = [rect[0] - 40, rect[1] - 4, rect[2] + 80, rect[3] + 8]
        for i, words in enumerate(readings):
            trace.append(f" pass{i} ({'normal' if i == 0 else 'normalised'}) alone:")
            here = [w for w in words if touches(ft._union([w]), scale, wide, 0)]
            if not here:
                trace.append("   (no word here)")
            for w in here:
                trace.append(f"   {w.text!r} {box(w, scale)} conf {w.conf:.0f} tess-line {w.block}/{w.par}/{w.line} -> "
                             + "; ".join(fate.get((i, w.block, w.par, w.line, w.num), ["not placed (nothing printable)"])))
        trace.append(f" final rows here: {[(x.text, [round(v / scale) for v in x.box]) for x in final if touches(x.box, scale, wide, 0)]}")
        res["cases"][case] = {"label": label, "symptom": symptom, "words": texts, "rows": row, "trace": "\n".join(trace)}
    # the other texts of the page: which are not there as drawn
    other = []
    for el in info["els"]:
        if el["id"] in ("D_3", "press") or el["text"] == "x" or el["text"].startswith("C:\\Temp"):
            continue
        got = " ".join(x.text for x in final if touches(x.box, scale, el["ink"], 0) and inside(x.box, scale, el["box"], 8))
        have = Counter(ft.normalize(got).split())
        if Counter(ft.normalize(el["text"]).split()) - have:
            other.append(f"{el['text']!r} -> {got!r}")
    res["other"] = other
    res["rows"] = [f"{x.text!r} {[round(v / scale) for v in x.box]} {x.conf:.0f}" for x in final]
    return res


def check_picture(png: Path, info: dict) -> str:
    """the button is where the page says, and whether the text has coloured (subpixel) fringes"""
    img = Image.open(png).convert("RGB")
    el = targets(info)["press"]["box"]
    at = img.getpixel((int(el[0] + 8), int(el[1] + el[3] / 2)))
    title = next(e for e in info["els"] if e["id"] == "title")["ink"]
    crop = img.crop((int(title[0]), int(title[1]), int(title[0] + title[2]), int(title[1] + title[3])))
    pixels = crop.load()
    coloured = sum(max(pixels[x, y]) - min(pixels[x, y]) > 40 for x in range(crop.width) for y in range(crop.height))
    return f"button_pixel={at} title_coloured_pixels={coloured} size={img.size}"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shots", default="shots")
    ap.add_argument("--out", default="results")
    args = ap.parse_args()
    shots, out = Path(args.shots), Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((shots / "manifest.json").read_text(encoding="utf-8"))
    print(subprocess.run(["tesseract", "--version"], capture_output=True, text=True).stdout.splitlines()[0])
    print((shots / "render-info.txt").read_text(encoding="utf-8-sig", errors="replace").strip())
    jobs = []
    for mode in ("headless", "headed"):
        for png in sorted((shots / mode).glob("*.png")):
            jobs.append((str(png), rects(shots / "headless" / f"{png.stem}.dom")))
    for png, info in jobs:
        if Path(png).stem == "base":
            print(Path(png).parent.name, "innerWidth/Height", info["w"], info["h"], "dpr", info["dpr"], "segoe", info["font"],
                  check_picture(Path(png), info))
    print("images:", len(jobs), flush=True)
    with ProcessPoolExecutor(os.cpu_count(), mp_context=multiprocessing.get_context("fork")) as pool:
        results = list(pool.map(one, jobs))
    (out / "results.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")
    with (out / "traces.txt").open("w", encoding="utf-8") as f:
        for r in results:
            for case, c in r["cases"].items():
                f.write(f"=== {r['mode']}/{r['name']} {manifest.get(r['name'])} case {case}: {c['label']} symptom={c['symptom']}\n{c['trace']}\n")
    for case in CASES:
        print(f"\n######## case {case}")
        for mode in ("headless", "headed"):
            rs = [r for r in results if r["mode"] == mode and case in r["cases"]]
            kinds = defaultdict(list)
            for r in rs:
                kinds[(r["cases"][case]["symptom"], r["cases"][case]["label"])].append(r["name"])
            print(f"-- {mode}: {len(rs)} pictures, symptom in {sum(r['cases'][case]['symptom'] for r in rs)}, "
                  f"read right in {len(kinds.get((False, 'read'), []))}")
            for (sym, label), names in sorted(kinds.items(), key=lambda kv: (-kv[0][0], -len(kv[1])))[:14]:
                print(f"   {'SYMPTOM ' if sym else ''}{label}: {len(names)} {names[:6]}")
        shown = [r for r in results if r["name"] == "base" and case in r["cases"]]
        shown += sorted((r for r in results if case in r["cases"] and r["cases"][case]["symptom"] and r["name"] != "base"),
                        key=lambda r: (r["mode"] != "headed", len(manifest.get(r["name"], {}))))[:3]
        for r in shown + ([x for x in results if case == "press" and x["mode"] == "headed" and case in x["cases"]
                           and x["cases"][case]["symptom"] and x not in shown]):
            c = r["cases"][case]
            print(f"\n[{r['mode']}/{r['name']} {manifest.get(r['name'])}] {c['label']}\n{c['trace']}")
    print("\n######## other texts of the page that are not read as drawn")
    for mode in ("headless", "headed"):
        n = Counter(o.split(" -> ")[0] for r in results if r["mode"] == mode for o in r["other"])
        print(mode, n.most_common(15))
        for r in results:
            if r["mode"] == mode and r["name"] == "base":
                print(" base:", r["other"])
                print(" base rows:", r["rows"])


if __name__ == "__main__":
    main()
