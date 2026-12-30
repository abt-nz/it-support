# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Scratch measurement (not for merge): exceptions to the confidence cut-off (tools/ocr_cut_rules.py) against main, on the drawn
pictures of tools/ocr_decide.py and new ones, and on the Edge pictures (``--edge``), under eng+rus and eng. Every picture belongs
to the part ``choose`` or ``held``; the rules run only on the parts named in tools/ocr_cut_run.json. Tesseract runs once per
prepared picture and language and is shared by all variants."""
from __future__ import annotations

import argparse
import difflib
import gzip
import hashlib
import inspect
import io
import json
import multiprocessing
import os
import random
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

sys.path.insert(0, "tools")
sys.path.insert(0, "server/src")
import ocr_heldout as H  # noqa: E402
import ocr_decide as D  # noqa: E402
import ocr_short_probe as P  # noqa: E402
import ocr_cut_causes as C  # noqa: E402
import ocr_cut_rules as R  # noqa: E402
from ocr_cut_pool import POOLS  # noqa: E402

BASE = "55b12e56d6d8c09598a41d1925b9b46b359d597d"
LANGS = ("eng+rus", "eng")
MODES = (("full", True), ("look", False))
CFG = json.loads(Path("tools/ocr_cut_run.json").read_text(encoding="utf-8"))
PARTS = ("choose", "held") if CFG["parts"] == "all" else (CFG["parts"],)
PATCHED = ("none", "ceiling", *CFG["rules"])
H.VARIANTS = {tag: (BASE, {}, None) for tag in ("main", "head", *PATCHED)}
if CFG["final_ref"]:
    H.VARIANTS["final"] = (CFG["final_ref"], {}, None)
POOL = {s for v in POOLS.values() for s in v}
CALLS = [0]
GIVEN, STRICT, USED = {}, [False], {}
CPU, CPU_N = Counter(), Counter()


def run_cached(png, lang, psm=11, timeout=60.0):
    CALLS[0] += 1
    k = f"{hashlib.sha1(png).hexdigest()}|{lang}|{psm}"
    if k not in USED:
        if k in GIVEN:
            USED[k] = GIVEN[k]
        elif STRICT[0]:
            raise RuntimeError(f"no TSV of the reused run for {k}")
        else:
            USED[k] = H.MODS["head"].run_tesseract(png, lang, psm, 120.0)
    return USED[k]


def setup():
    D.setup()
    H.run_cached = run_cached
    for tag in PATCHED:
        R.install(H.MODS[tag], tag)
    for tag, mod in H.MODS.items():
        def timed(*readings, _real=mod.merge_lines, _tag=tag, **kw):
            started = time.process_time()
            try:
                return _real(*readings, **kw)
            finally:
                CPU[_tag] += time.process_time() - started
                CPU_N[_tag] += 1

        mod.merge_lines = timed
    source = inspect.getsource(H.MODS["main"].find_text)
    assert "confident_lines" not in source and "merge_lines" not in source, "find_text reaches the cut-off"


# ------------------------------------------------------------------ fresh drawn pictures
H.NAMES["dv"] = ["DejaVuSans.ttf"]
SIGNS = "☰⚙✉⌂☎⚠⬇⟳✎⌕✚✖★☆▶■●◆⏏♫"


def g_fresh_paths(start):
    k = start
    n = 0
    for f in ("lib", "carlito", "roboto", "noto", "ubuntu", "mlib"):
        for size in (12, 13, 14, 16, 18, 20):
            rng = random.Random(27600 + n)
            dark = n % 3 == 2
            bg, fg = ("#1e1e1e", "#dddddd") if dark else ("#ffffff", "#111111")
            lh = round(2.3 * size)
            p = H.Pic("fresh_paths", f"{f}{size}", 1100, 10 * lh + 40, bg)
            fo = H.font(f, size)
            s = round(size * 1.15)
            for i, text in enumerate(rng.sample(POOLS["choose" if k % 2 == 0 else "held"], 10)):
                y = 30 + i * lh
                if i % 2:
                    H.icon(p, (i // 2) % 7, 20, y, s, fg)
                p.text(60, y, text, fo, fg)
            yield p
            k += 1
            n += 1


def g_fresh_toolbar():
    n = 0
    for size in (12, 14, 16, 18, 20, 24, 28, 32):
        for theme, bg, fg in (("light", "#ffffff", "#111111"), ("dark", "#1e1e1e", "#dddddd"), ("blue", "#2563eb", "#ffffff")):
            rng = random.Random(27700 + n)
            rh = round(size * 2.6)
            p = H.Pic("fresh_toolbar", f"{theme}{size}", 1400, 4 * rh + 40, bg)
            fo, sym = H.font("lib", size), H.font("dv", size)
            s = round(size * 1.15)
            y = 20 + rh // 2
            for i in range(14):
                H.icon(p, (i + n) % 7, 24 + i * round(size * 2.2), y, s, fg)
            glyphs = rng.sample(SIGNS, 14)
            for row, boxed in ((1, False), (2, True)):
                y = 20 + rh // 2 + row * rh
                for i, ch in enumerate(glyphs):
                    x = 24 + i * round(size * 2.2)
                    asc, desc = sym.getmetrics()
                    top = round(y - (asc + desc) / 2)
                    p.d.text((x, top), ch, font=sym, fill=fg)
                    x0, y0, x1, y1 = p.d.textbbox((x, top), ch, font=sym)
                    p.zones.append((x0 - 2, y0 - 2, x1 + 2, y1 + 2))
                    if boxed:
                        half = round(size * 0.85)
                        mid = (x0 + x1) // 2
                        p.d.rectangle([mid - half, y - half, mid + half, y + half], outline=fg)
                        p.zones.append((mid - half - 2, y - half - 2, mid + half + 2, y + half + 2))
            y = 20 + rh // 2 + 3 * rh
            x = 24
            for i, word in enumerate(rng.sample(H.BTN, 5)):
                H.icon(p, (i + n + 3) % 7, x, y, s, fg)
                p.text(x + s + 8, y, word, fo, fg)
                x += s + 8 + round(fo.getlength(word)) + size * 3
            yield p
            n += 1


def fresh_drawn():
    """(picture, unit, part); the running number gives the part"""
    k = 0
    gens = ((H.g_icons, 3), (H.g_backgrounds, 2), (H.g_full, 2), (H.g_controls, 1), (H.g_shorts, 1), (H.g_tables, 1))
    for index, (gen, repeats) in enumerate(gens):
        for s in range(repeats):
            for p in gen(random.Random(27000 + 100 * index + s)):
                p.group, p.name = "fresh_" + p.group, f"fresh_{p.name}~{s}"
                yield p, p.name, "choose" if k % 2 == 0 else "held"
                k += 1
    for p in g_fresh_paths(k):
        yield p, p.name, "choose" if k % 2 == 0 else "held"
        k += 1
    for p in g_fresh_toolbar():
        yield p, p.name, "choose" if k % 2 == 0 else "held"
        k += 1


# ------------------------------------------------------------------ the split
def digest(text):
    return hashlib.sha1(("cutoff-split-1:" + text).encode()).hexdigest()


def old_drawn():
    """(picture, unit, part) for the pictures of tools/ocr_decide.py: half of the units of every group is ``choose``"""
    pics, units, keys = [p for p, _ in D.pictures()], defaultdict(set), []
    for p in pics:
        if p.group.startswith("probe_"):
            group, unit = "probe", "probe:" + p.name.split(":", 1)[1].split("-", 1)[1]
        elif p.group == "reported_like":
            group, unit = p.group, "reported_like:" + p.name.split("-", 1)[1]
        else:
            group, unit = p.group, p.name
        units[group].add(unit)
        keys.append((group, unit))
    choose = {(g, u) for g, v in units.items() for u in sorted(v, key=digest)[:(len(v) + 1) // 2]}
    return [(p, unit, "choose" if (group, unit) in choose else "held") for p, (group, unit) in zip(pics, keys)]


def edge_jobs(dirs):
    jobs = []
    for path, info, name, mode in D.edge_jobs(dirs):
        stem = Path(path).stem
        if name.startswith("fresh/"):
            group, part = "edgefresh", "choose" if int(stem.rsplit("-", 1)[1]) % 2 == 0 else "held"
        else:
            group, part = f"edge_{mode}", "choose" if int(digest("edge/" + stem)[:8], 16) % 2 == 0 else "held"
        jobs.append(dict(kind="edge", group=group, part=part, name=name, unit="edge/" + stem, path=path, info=info))
    return jobs


def drawn_jobs():
    return [dict(kind="drawn", group=p.group, part=part, name=p.name, unit=unit, pic=p)
            for p, unit, part in [*old_drawn(), *fresh_drawn()]]


# ------------------------------------------------------------------ scores
def norm(text):
    return H.NORM(text)


def covers(box, cx, cy):
    return box[0] <= cx <= box[0] + box[2] and box[1] <= cy <= box[1] + box[3]


def four(m, prefix, text, row):
    """exact / right / wrong / no_row of one string that is at a place; True: right"""
    right = bool(row) and norm(" ".join(row)) == norm(text)
    m[f"{prefix}_exact"] += " / ".join(row) == text
    m[f"{prefix}_right"] += right
    m[f"{prefix}_wrong"] += bool(row) and not right
    m[f"{prefix}_no_row"] += not row
    return right


def score_drawn(p, res, rows):
    ids = {(i, j) for i, item in enumerate(p.items) for j in range(len(item))}
    cropped = p.group in H.CROPPED
    got, junk_w, junk_r, _ = H.score_junk(p, res)
    sh = H.read_shorts(p, res)
    joins, splits = ({}, {}) if cropped else H.layout(p, res)
    m = Counter(lost=len(ids - got), shorts_lost=len(p.shorts) - len(sh), joins=len(joins), splits=len(splits))
    junk = Counter()
    if not cropped:
        m.update(junk_rows=junk_r, junk_words=junk_w)
        centres = [((x0 + x1) / 2, y) for item in p.items for _, x0, x1, y, _ in item] + \
                  [((x0 + x1) / 2, y) for _, x0, x1, y, _ in p.shorts]
        for ln in res.lines:
            if any(H.over(ln, (x0 + x1) / 2, y, size) for _, x0, x1, y, size in p.shorts):
                continue
            if H.score_read(p, type(res)(res.origin, res.size, [ln]))[2]:
                junk[f"{ln.text!r} {tuple(ln.box)}"] += 1
                m["junk_no_text"] += not any(covers(ln.box, cx, cy) for cx, cy in centres)
    strings = {}
    if p.group.startswith("fresh_"):
        for i, item in enumerate(p.items):
            for j, (word, x0, x1, y, size) in enumerate(item):
                if word in POOL:
                    row = [ln.text for ln in res.lines if H.over(ln, (x0 + x1) / 2, y, size)]
                    strings[(i, j)] = ("pool", four(m, "pool", word, row), not row)
    return m, dict(got=got, sh=sh, joins=H.pairs_in_one_row(joins), junk=junk, strings=strings)


def element_of(els, cx, cy):
    """the smallest element with a text whose box, widened by 4 px, holds the point"""
    found = [e for e in els if e["text"] and e["box"][0] - 4 <= cx <= e["box"][0] + e["box"][2] + 4
             and e["box"][1] - 4 <= cy <= e["box"][1] + e["box"][3] + 4]
    return min(found, key=lambda e: e["box"][2] * e["box"][3], default=None)


def score_edge(info, res, rows):
    els = info["els"]
    words = [w for row in rows for w in row]
    m = Counter()
    lost = Counter()
    for e in els:
        if e["text"] == "|":
            continue
        bx, by, bw, bh = e["box"]
        here = Counter(norm(" ".join(w[0] for w in words if bx - 8 <= (w[1] + w[3]) / 2 <= bx + bw + 8
                                     and by - 4 <= (w[2] + w[4]) / 2 <= by + bh + 4)).split())
        for t in (Counter(norm(e["text"]).split()) - here).elements():
            lost[f"{e['id']}:{t}"] += 1
    m["words_lost"] = sum(lost.values())
    avail = {e["id"]: Counter(norm(e["text"]).split()) for e in els if e["text"]}
    signs = [e for e in els if e["text"] and not norm(e["text"])]
    junk, joins = Counter(), set()
    for row in rows:
        right, any_element = [], False
        for t, x0, y0, x1, y1 in row:
            e = element_of(els, (x0 + x1) / 2, (y0 + y1) / 2)
            any_element |= e is not None
            tokens = Counter(norm(t).split())
            if e is not None and tokens and not tokens - avail[e["id"]]:
                avail[e["id"]] -= tokens
                right.append(e["id"])
        here = sorted(set(right))
        m["joins"] += max(0, len(here) - 1)
        joins |= {(a, b) for a in here for b in here if a < b}
        if not right:
            cx = (min(w[1] for w in row) + max(w[3] for w in row)) / 2
            cy = (min(w[2] for w in row) + max(w[4] for w in row)) / 2
            if not (signs and element_of(signs, cx, cy)):
                m["junk_rows"] += 1
                junk[" ".join(w[0] for w in row) + f" {round(cx)},{round(cy)}"] += 1
                m["junk_no_text"] += not any_element
    strings = {}
    path = P.targets(info).get("path")
    targets = [("path", path)] if path else []
    targets += [("pool", e) for e in els if e["text"] in POOL]
    for prefix, e in targets:
        rect = e["ink"]
        cx, cy = rect[0] + rect[2] / 2, rect[1] + rect[3] / 2
        row = [ln.text for ln in res.lines if covers(ln.box, cx, cy)]
        if prefix == "path":
            near = sorted((w for w in words if rect[0] - 2 <= (w[1] + w[3]) / 2 <= rect[0] + rect[2] + 2
                           and rect[1] - 2 <= (w[2] + w[4]) / 2 <= rect[1] + rect[3] + 2), key=lambda w: w[1])
            right = four(m, prefix, e["text"], row)
            # exact is the label of tools/ocr_short_probe.py
            m["path_exact"] += (P.outcome("path", [w[0] for w in near], row)[0] == "read") - (" / ".join(row) == e["text"])
        else:
            right = four(m, prefix, e["text"], row)
        strings[e["id"]] = (prefix, right, not row)
    return m, dict(lost=lost, joins=joins, junk=junk, strings=strings)


def compare(m, mine, main, is_edge):
    """broken / gained / recovered strings against main"""
    if is_edge:
        m["broken"] = sum((mine["lost"] - main["lost"]).values())
        m["gained"] = sum((main["lost"] - mine["lost"]).values())
        broken = list((mine["lost"] - main["lost"]).elements())
    else:
        m["broken"] = len(main["got"] - mine["got"]) + len(main["sh"] - mine["sh"])
        m["gained"] = len(mine["got"] - main["got"]) + len(mine["sh"] - main["sh"])
        broken = [f"word {i}" for i in sorted(main["got"] - mine["got"])] + [f"short {i}" for i in sorted(main["sh"] - mine["sh"])]
    for k, (prefix, right, _) in mine["strings"].items():
        m[f"{prefix}_back"] += right and main["strings"][k][2]
    return broken


# ------------------------------------------------------------------ truth of a dropped line
def under(job, box):
    """what is drawn under a box (monitor pixels). drawn: [(id, raw word)]; edge: [element]"""
    if job["kind"] == "drawn":
        p = job["pic"]
        out = []
        ln = type("Box", (), {"box": box})
        for i, item in enumerate(p.items):
            for j, (word, x0, x1, y, size) in enumerate(item):
                if H.over(ln, (x0 + x1) / 2, y, size):
                    out.append((("w", i, j), word, x0, y))
        for i, (s, x0, x1, y, size) in enumerate(p.shorts):
            if H.over(ln, (x0 + x1) / 2, y, size):
                out.append((("s", i), s, x0, y))
        return sorted(out, key=lambda t: (round(t[3] / 8), t[2]))
    return [e for e in job["info"]["els"] if e["text"]
            and covers(box, e["ink"][0] + e["ink"][2] / 2, e["ink"][1] + e["ink"][3] / 2)]


def truth(job, mod, ws, scale):
    """(none / right / part / wrong, exact, the drawn texts)"""
    box = tuple(v / scale for v in mod._union(ws))
    raw = [w.text for w in ws]
    k = "".join(mod.normalize(t) for t in raw).replace(" ", "")
    found = under(job, box)
    if job["kind"] == "drawn":
        texts = [t[1] for t in found]
        if not found:
            return "none", False, texts
        keys = [mod.normalize(t).replace(" ", "") for t in texts]
        if k == "".join(keys):
            return "right", " ".join(raw) == " ".join(texts), texts
        have = set(keys) - {""}
    else:
        els = list(found)
        for w in ws:
            e = element_of(job["info"]["els"], (w.left + w.width / 2) / scale, (w.top + w.height / 2) / scale)
            if e is not None and e not in els:
                els.append(e)
        els.sort(key=lambda e: (round(e["box"][1] / 8), e["box"][0]))
        texts = [e["text"] for e in els]
        if not els:
            return "none", False, texts
        if k == "".join(mod.normalize(t) for t in texts).replace(" ", ""):
            return "right", " ".join(raw) == " ".join(texts), texts
        for e in els:
            tokens, rawt = mod.normalize(e["text"]).split(), e["text"].split()
            if any("".join(tokens[a:b]) == k for a in range(len(tokens)) for b in range(a + 1, len(tokens) + 1)) and k:
                return "right", f" {' '.join(raw)} " in f" {' '.join(rawt)} ", texts
        have = {t for e in els for t in mod.normalize(e["text"]).split()}
    return ("part" if any(mod.normalize(t) in have for t in raw) else "wrong"), False, texts


def main_gives(job, mod, ws, scale, main):
    """main's answer has all the drawn words under the line"""
    found = under(job, tuple(v / scale for v in mod._union(ws)))
    if not found:
        return None
    if job["kind"] == "drawn":
        return all(t[0][1:] in main["got"] if t[0][0] == "w" else t[0][1] in main["sh"] for t in found)
    ids = {e["id"] for e in found}
    return not any(k.split(":", 1)[0] in ids for k in main["lost"])


def overlap(a, b):
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0


def split_readings(mod, readings):
    parts = [R.split(mod, words, i, mod.READ_MIN_CONF) for i, words in enumerate(readings)]
    taken = mod._Places()
    for every, sure, _ in parts:
        for ws in every:
            if id(ws) in sure:
                for w in ws:
                    taken.add(mod._union([w]))
    free = {id(d.ws) for _, _, dropped in parts for d in dropped if not any(taken.overlaps(mod._union([w])) for w in d.ws)}
    return parts, free


def records(job, lang, mod, scale, parts, free, main, backs):
    out = []
    for i, (_, _, dropped) in enumerate(parts):
        every, sure, _ = parts[1 - i]
        for d in dropped:
            best = max(every, key=lambda ws: overlap(d.box, mod._union(ws)), default=None)
            other = None
            if best is not None and overlap(d.box, mod._union(best)) > 0:
                k = "".join(mod.normalize(w.text) for w in best).replace(" ", "")
                other = {"text": " ".join(w.text for w in best), "key": k,
                         "mean": round(sum(w.conf for w in best) / len(best), 1), "dropped": id(best) not in sure,
                         "ratio": round(difflib.SequenceMatcher(None, d.key, k, autojunk=False).ratio(), 3)}
            what, exact, drawn = truth(job, mod, d.ws, scale)
            w0 = d.ws[0]
            line = (w0.block, w0.par, w0.line)
            out.append({"set": job["group"], "group": job["group"], "pic": job["name"], "unit": job["unit"], "part": job["part"],
                        "lang": lang, "scale": scale, "reading": i, "line": line, "mean": round(d.mean, 2),
                        "words": [[w.text, round(w.conf, 1), w.left, w.top, w.width, w.height] for w in d.ws], "box": d.box,
                        "key": d.key, "free": id(d.ws) in free, "other": other, "truth": what, "exact": exact, "drawn": drawn,
                        "in_main_full": main_gives(job, mod, d.ws, scale, main["full"]),
                        "in_main_look": main_gives(job, mod, d.ws, scale, main["look"]),
                        "rules": [tag for tag, keys in backs.items() if (i, *line) in keys]})
    return out


# ------------------------------------------------------------------ one picture
def one(job):
    H.MEMO.clear()
    H.TSV.clear()
    USED.clear()
    CPU.clear()
    CPU_N.clear()
    is_edge = job["kind"] == "edge"
    data = Path(job["path"]).read_bytes() if is_edge else H.png_of(job["pic"].img)
    pngsha = hashlib.sha1(data).hexdigest()
    wanted = job["part"] in PARTS
    tags = list(H.MODS) if wanted else ["main"]
    stats, details, recs, why, free_none = {}, defaultdict(list), [], [], set()
    base = H.MODS["main"]
    for lang in LANGS:
        H.LANG = lang
        main, main_calls, backs, rows_of = {}, {}, {}, {}
        stats[lang] = {tag: Counter(pictures=1) for tag in tags}
        for tag in tags:
            mod, st = H.MODS[tag], stats[lang][tag]
            if not is_edge:
                p = job["pic"]
                st.update(words=sum(map(len, p.items)), shorts=len(p.shorts))
            for mode, both in MODES:
                if tag in PATCHED:
                    mod.BACK = []
                CALLS[0] = 0
                res, rows = D.read(tag, data, both)
                if res.second_skipped:
                    raise RuntimeError(f"{job['name']} {lang} {tag} {mode}: the second reading was skipped")
                calls = CALLS[0]
                m, got = score_edge(job["info"], res, rows) if is_edge else score_drawn(job["pic"], res, rows)
                rows_of[(tag, mode)] = rows
                if tag == "main":
                    main[mode], main_calls[mode] = got, calls
                broken = compare(m, got, main[mode], is_edge)
                m["runs"] = calls
                m["runs_differ"] = calls != main_calls[mode]
                if tag != "main":
                    key = f"{tag}|{lang}|{mode}"
                    details[f"{key}|broken"] += [f"{job['name']}: {x}" for x in broken]
                    details[f"{key}|new_junk"] += [f"{job['name']}: {x}" for x in (got["junk"] - main[mode]["junk"]).elements()]
                    details[f"{key}|new_join"] += [f"{job['name']}: {x}" for x in sorted(got["joins"] - main[mode]["joins"])]
                if tag in PATCHED:
                    scale = H.STATE["scale"]
                    if mode == "full":
                        backs[tag] = {(d.reading, d.ws[0].block, d.ws[0].par, d.ws[0].line) for d in mod.BACK}
                    boxes = {(round(x0 * scale), round(y0 * scale), round(x1 * scale), round(y1 * scale))
                             for row in rows for _, x0, y0, x1, y1 in row}
                    for d in mod.BACK:
                        here = [b for b in ((w.left, w.top, w.left + w.width, w.top + w.height) for w in d.ws) if b in boxes]
                        if not here:
                            continue
                        boxes.difference_update(here)
                        what, _, drawn = truth(job, mod, d.ws, scale)
                        m["br_total"] += 1
                        m[f"br_{what}"] += 1
                        if what in ("wrong", "none"):
                            details[f"{tag}|{lang}|{mode}|br_{what}"].append(
                                f"{job['name']}: {' '.join(w.text for w in d.ws)!r} mean {d.mean:.1f} drawn {drawn}")
                for k, v in m.items():
                    st[f"{mode}_{k}"] += int(v)
        prep = base.prepare(data, None, None, max_pixels=base.MONITOR_MAX_PIXELS)
        norm_prep = base.normalise(prep)
        raw = [run_cached(prep.png, lang, 11), run_cached(norm_prep.png, lang, 11)]
        readings = [base.parse_tsv(t) for t in raw]
        parts, free = split_readings(base, readings)
        if lang == "eng+rus" and job["group"] != "edge_headed":
            for i, (_, _, dropped) in enumerate(parts):
                for d in dropped:
                    if d.key and id(d.ws) in free and truth(job, base, d.ws, prep.scale)[0] == "none":
                        free_none.add(hashlib.sha1(f"{pngsha}|{i}|{d.box}".encode()).hexdigest()[:16])
        if not wanted:
            continue
        recs += records(job, lang, base, prep.scale, parts, free, main, backs)
        from PIL import Image

        picture = Image.open(io.BytesIO(prep.png)).convert("L")
        for mode, _ in MODES:
            second = mode == "full" or not base.confident_lines(readings[0])
            found = C.causes(job["kind"], job["info"] if is_edge else job["pic"], raw[:2 if second else 1], mode,
                             rows_of[("main", mode)], picture, prep.scale)
            rects = C.lone_targets(job["kind"], job["info"] if is_edge else job["pic"])
            for n, r in enumerate(found):
                if r["cause"] != "press":
                    text, rect = rects[n]
                    r["fixed_by"] = [tag for tag in tags if tag != "main" and any(
                        C.key(base, w) == C.key(base, text) for w, _ in C.main_words(rows_of[(tag, mode)], rect))]
                why.append({"set": job["group"], "pic": job["name"], "part": job["part"], "lang": lang, "mode": mode, **r})
    return dict(group=job["group"], part=job["part"], name=job["name"], stats=stats, details=dict(details), records=recs,
                causes=why, tsvs=dict(USED), cpu=dict(CPU), cpu_n=dict(CPU_N), free_none=sorted(free_none))


# ------------------------------------------------------------------ cost on a picture full of dropped lines
def timing():
    """CPU seconds of merge_lines (the best of 3), 5000 words in each of two readings, with a picture full of lines"""
    from PIL import Image

    main, out = H.MODS["main"], {}
    for per_row in (1, 50, main.MAX_WORDS):
        width, height = 60 * per_row, 40 * (main.MAX_WORDS // per_row) + 80
        stripes = (b"\xff" * 6 + b"\x00" * 2) * (width // 8 + 1)
        picture = Image.frombytes("L", (width, height), stripes[:width] * height)
        cases = {"a": (90.0, "w{i}", "w{i}"), "b": (30.0, "w1\\w2\\word{i}", "w1\\w2\\word{i}"), "c": (30.0, "a{i}x", "b{i}y")}
        for case, (conf, *texts) in cases.items():
            for tag in ("main", *PATCHED):
                mod, spent = H.MODS[tag], []
                for _ in range(3):
                    readings = [[mod.Word(i // per_row, 1, 1, i % per_row, 60 * (i % per_row), 40 * (i // per_row) + 40, 50, 30,
                                          conf, t.format(i=i)) for i in range(mod.MAX_WORDS)] for t in texts]
                    started = time.process_time()
                    lines = mod.merge_lines(*readings, scale=2, picture=picture)
                    spent.append(time.process_time() - started)
                out.setdefault(str(per_row), {}).setdefault(case, {})[tag] = round(min(spent), 3)
                print(f"per_row {per_row} case {case} {tag}: {min(spent):.2f} s, {len(lines)} lines", flush=True)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="out")
    ap.add_argument("--shard", type=int, default=0)
    ap.add_argument("--shards", type=int, default=1)
    ap.add_argument("--edge", nargs="*", help="directories with the shots of Edge")
    ap.add_argument("--tsv", help="the TSV cache of an earlier run; a missing key is an error")
    ap.add_argument("--timing", action="store_true")
    args = ap.parse_args()
    if args.tsv:
        with gzip.open(args.tsv, "rt", encoding="utf-8") as f:
            GIVEN.update(json.load(f))
        STRICT[0] = True
    setup()
    jobs = edge_jobs(args.edge) if args.edge else drawn_jobs()
    kind = "edge" if args.edge else "drawn"
    split = Counter((j["group"], j["part"]) for j in jobs)
    groups = Counter()
    for (group, part), n in split.items():
        groups[(group if kind == "edge" else "fresh drawn" if group.startswith("fresh_") else "old drawn", part)] += n
    print("pictures of all shards:", sorted(groups.items()), flush=True)
    jobs = [job for n, job in enumerate(jobs) if n % args.shards == args.shard]
    if CFG["limit"]:
        n = min(CFG["limit"], len(jobs))  # spread to the end, where the fresh pictures are
        jobs = [jobs[i * (len(jobs) - 1) // max(1, n - 1)] for i in range(n)]
    for job in jobs:
        if "pic" in job:
            job["pic"].__dict__.pop("d", None)  # an ImageDraw does not go to a worker process
    stats = defaultdict(lambda: defaultdict(lambda: defaultdict(lambda: defaultdict(Counter))))  # group part lang tag
    details, tsvs, cpu, free_none = defaultdict(list), {}, defaultdict(lambda: [0.0, 0]), defaultdict(set)
    pictures = defaultdict(Counter)
    out = Path(args.out)
    out.mkdir(exist_ok=True)
    with gzip.open(out / f"dropped-{kind}{args.shard}.jsonl.gz", "wt", encoding="utf-8") as drop, \
            gzip.open(out / f"causes-{kind}{args.shard}.jsonl.gz", "wt", encoding="utf-8") as why, \
            ProcessPoolExecutor(os.cpu_count(), mp_context=multiprocessing.get_context("fork")) as pool:
        for n, got in enumerate(pool.map(one, jobs)):
            pictures[got["group"]][got["part"]] += 1
            for lang, per in got["stats"].items():
                for tag, c in per.items():
                    stats[got["group"]][got["part"]][lang][tag].update(c)
            for k, v in got["details"].items():
                details[k] += v
            for r in got["records"]:
                drop.write(json.dumps(r, ensure_ascii=False) + "\n")
            for r in got["causes"]:
                why.write(json.dumps(r, ensure_ascii=False) + "\n")
            tsvs.update(got["tsvs"])
            for tag, v in got["cpu"].items():
                cpu[tag][0] += v
                cpu[tag][1] += got["cpu_n"][tag]
            free_none[got["part"]].update(got["free_none"])
            if n % 25 == 0:
                print(n, "of", len(jobs), got["name"], flush=True)
    with gzip.open(out / f"tsv-{kind}-{args.shard}.json.gz", "wt", encoding="utf-8") as f:
        json.dump(tsvs, f, ensure_ascii=False)
    (out / f"counts-{kind}{args.shard}.json").write_text(json.dumps(
        {"stats": stats, "details": details, "cpu": cpu, "free_none": {k: sorted(v) for k, v in free_none.items()},
         "pictures": pictures}, ensure_ascii=False), encoding="utf-8")
    if args.timing:
        (out / "timing.json").write_text(json.dumps(timing()), encoding="utf-8")


if __name__ == "__main__":
    main()
