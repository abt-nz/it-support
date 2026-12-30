# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Scratch (not for merge): why main does not give a lone short text, and what the second word of "Press me" is made from."""
from __future__ import annotations

import statistics

import ocr_short_probe as P

LONE = ("8", "7", "42", "No")
CONTROL = ("3", "x", "A", "Z", "OK", "Up")


def key(mod, text):
    return mod.normalize(text).replace(" ", "")


def raw_rows(tsv):
    """every word row (level 5) of the raw TSV: (block, par, line, num, left, top, width, height, conf, text)"""
    out = []
    for row in tsv.splitlines():
        c = row.split("\t")
        if len(c) >= 11 and c[0] == "5":
            out.append((*(int(v) for v in c[2:10]), float(c[10]), "\t".join(c[11:]).strip()))
    return out


def lone_targets(job_kind, ctx):
    """(text, rect of its ink in monitor pixels)"""
    if job_kind == "edge":
        return [(e["text"], e["ink"]) for e in ctx["els"] if e["text"] in LONE + CONTROL]
    if ctx.group not in ("shorts", "fresh_shorts"):
        return []
    return [(s, [x0, y - size / 2, x1 - x0, size]) for s, x0, x1, y, size in ctx.shorts if s in LONE + CONTROL]


def press_targets(job_kind, ctx):
    """(ink, button box)"""
    if job_kind == "edge":
        return [(e["ink"], e["box"]) for e in ctx["els"] if e["id"] == "press"]
    if ctx.group not in ("probe_c", "probe_e"):
        return []
    out = []
    for item in ctx.items:
        if " ".join(t[0] for t in item) == "Press me":
            x0, x1, y, size = item[0][1], item[-1][2], item[0][3], item[0][4]
            out.append(([x0, y - size / 2, x1 - x0, size], [x0 - 12, y - size / 2 - 8, x1 - x0 + 24, size + 16]))
    return out


def there(box, rect, scale):
    """None: not at the rectangle; False: the centre of the word is in it (widened 4 px); True: the word holds its centre"""
    x, y, w, h = (v / scale for v in box)
    cx, cy = x + w / 2, y + h / 2
    if rect[0] - 4 <= cx <= rect[0] + rect[2] + 4 and rect[1] - 4 <= cy <= rect[1] + rect[3] + 4:
        return False
    rx, ry = rect[0] + rect[2] / 2, rect[1] + rect[3] / 2
    return True if x <= rx <= x + w and y <= ry <= y + h else None


def main_words(rows, rect):
    """(word text, the row's words) of the answer's rows at the rectangle"""
    out = []
    for row in rows:
        for t, x0, y0, x1, y1 in row:
            if there((x0, y0, x1 - x0, y1 - y0), rect, 1) is not None:
                out.append((t, [w[0] for w in row]))
    return out


def lone(mod, text, rect, raws, sure, rows, fate, scale):
    want, readings, keys = key(P.ft, text), [], []
    for i, raw in enumerate(raws):
        hits = [(r, there(r[4:8], rect, scale)) for r in raw]
        hits = [(r, wide) for r, wide in hits if wide is not None]
        valid = [(r, wide) for r, wide in hits if r[9] and r[8] >= 0]
        if not valid:
            readings.append({"state": "empty" if hits else "no_word"})
            keys.append(None)
            continue
        r, wide = max(valid, key=lambda h: (key(P.ft, h[0][9]) == want, not h[1], h[0][8]))
        state = ("sure_" if r[:3] in sure[i] else "cut_") + ("right" if key(P.ft, r[9]) == want else "wrong")
        line = [o[8] for o in raw if o[:3] == r[:3] and o[9] and o[8] >= 0]
        readings.append({"state": state, "text": r[9], "conf": round(r[8], 1), "mean": round(sum(line) / len(line), 1), "wide": wide})
        keys.append((i, *r[:4]))
    states = [r["state"] for r in readings]
    answer = [(t, row) for t, row in main_words(rows, rect) if key(P.ft, t) == want]
    row_text = " / ".join(dict.fromkeys(" ".join(row) for _, row in main_words(rows, rect)))
    if answer:
        cause, sub = "read", "own_row" if any(len(row) == 1 for _, row in answer) else "in_row"
    elif "sure_right" in states:
        note = fate.get(keys[states.index("sure_right")], ["not placed"])
        last = " ".join(note)
        sub = ("replaced" if "REPLACED" in last else "left_out_at_edge" if "LEFT OUT" in last
               else "speck" if "as a speck" in last else "in_row")
        cause, row_text = "lost_in_merge", last[:300]
    elif "cut_right" in states:
        cause, sub = "cut_off", "both" if states.count("cut_right") > 1 else "one"
    elif "sure_wrong" in states or "cut_wrong" in states:
        cause, sub = "misread", "sure_wrong" if "sure_wrong" in states else "cut_wrong"
    else:
        cause, sub = "no_word", "empty" if "empty" in states else "no_row"
    return {"text": text, "cause": cause, "sub": sub, "readings": readings, "row": row_text}


def word_class(text):
    if P.ft._cyrillic(text):
        return "cyrillic"
    return "latin" if P.ft.normalize(text) == "me" else "other"


def nearest(words, ink):
    """words: (text, left, top, width, height, ...) in monitor pixels"""
    x = ink[0] + 0.82 * ink[2]
    return min(words, key=lambda w: abs(w[1] + w[3] / 2 - x), default=None)


def second_word(words, ink, box):
    out = []
    for w in words:
        cx, cy = w[1] + w[3] / 2, w[2] + w[4] / 2
        if (ink[0] + 0.6 * ink[2] < cx and box[0] <= cx <= box[0] + box[2] and box[1] <= cy <= box[1] + box[3]
                and len(P.ft.normalize(w[0])) <= 5):
            out.append(w)
    return nearest(out, ink)


def press(ink, box, raws, sure, rows, kept, scale):
    readings = []
    for i, raw in enumerate(raws):
        words = [(r[9], r[4] / scale, r[5] / scale, r[6] / scale, r[7] / scale, r[8], r[:3]) for r in raw if r[9] and r[8] >= 0]
        w = second_word(words, ink, box)
        readings.append({"state": "none"} if w is None else
                        {"state": word_class(w[0]), "text": w[0], "conf": round(w[5], 1), "cut": w[6] not in sure[i]})
    flat = [(t, x0, y0, x1 - x0, y1 - y0) for row in rows for t, x0, y0, x1, y1 in row]
    win = second_word(flat, ink, box)
    cx, cy = box[0] + box[2] / 2, box[1] + box[3] / 2
    row_text = " / ".join(" ".join(w[0] for w in row) for row in rows
                          if min(w[1] for w in row) <= cx <= max(w[3] for w in row)
                          and min(w[2] for w in row) <= cy <= max(w[4] for w in row))
    out = {"text": "Press me", "cause": "press", "sub": "none" if win is None else word_class(win[0]), "readings": readings,
           "row": row_text, "word": None, "conf": None, "rank": None}
    if win is not None:
        out["word"] = win[0]
        for p in kept:
            w = p.word
            if w.text == win[0] and abs(w.left / scale - win[1]) < 1 and abs(w.top / scale - win[2]) < 1:
                out["conf"], out["rank"] = round(w.conf, 1), round(p.rank, 1)
                break
    return out


def causes(kind, ctx, tsvs, mode, rows, picture, scale):
    """tsvs: the raw TSV of the readings the answer had. rows: main's rows of this read (words in monitor pixels)."""
    ones, presses = lone_targets(kind, ctx), press_targets(kind, ctx)
    if not ones and not presses:
        return []
    mod = P.ft
    readings = [mod.parse_tsv(t) for t in tsvs]
    raws = [raw_rows(t) for t in tsvs]
    sure = [{(w.block, w.par, w.line) for ws in mod.confident_lines(r) for w in ws} for r in readings]
    _, fate, kept = P.trace_merge(readings + [[]] * (2 - len(readings)), picture, scale)
    out = [lone(mod, text, rect, raws, sure, rows, fate, scale) for text, rect in ones]
    out += [press(ink, box, raws, sure, rows, kept, scale) for ink, box in presses]
    return out


def table(records):
    """counts of a list of records, for the totals"""
    lone_t, press_t = {}, {}
    for r in records:
        kind = "edge" if r["set"].startswith("edge") else "drawn"
        if r["cause"] == "press":
            a = r["readings"][0]["state"]
            b = r["readings"][1]["state"] if len(r["readings"]) > 1 else "not_read"
            k = f"{r['part']}|{kind}|{r['lang']}|{r['mode']}|first {a} x normalised {b} -> {r['sub']} {r['word']!r}"
            press_t.setdefault(k, []).append(r["conf"])
        else:
            k = f"{r['part']}|{kind}|{r['lang']}|{r['mode']}|{r['text']}"
            c = lone_t.setdefault(k, {"n": 0, "causes": {}, "cut_conf": [], "cut_mean": [], "fixed_by": {}})
            c["n"] += 1
            name = f"{r['cause']}:{r['sub']}"
            c["causes"][name] = c["causes"].get(name, 0) + 1
            if r["cause"] == "cut_off":
                c["cut_conf"] += [x["conf"] for x in r["readings"] if x["state"] == "cut_right"]
                c["cut_mean"] += [x["mean"] for x in r["readings"] if x["state"] == "cut_right"]
                for tag in r.get("fixed_by", ()):
                    c["fixed_by"][tag] = c["fixed_by"].get(tag, 0) + 1

    def spread(v):
        v = [x for x in v if x is not None]
        return [round(min(v), 1), round(statistics.median(v), 1), round(max(v), 1)] if v else None

    for c in lone_t.values():
        c["cut_conf"], c["cut_mean"] = spread(c["cut_conf"]), spread(c["cut_mean"])
    press_t = {k: {"n": len(v), "conf_min_med_max": spread(v)} for k, v in press_t.items()}
    other = {}
    for part in sorted({r["part"] for r in records}):
        for mode in ("full", "look"):
            by = {(r["set"], r["pic"], r["lang"]): r for r in records if r["cause"] == "press" and r["part"] == part and r["mode"] == mode}
            c = {"pictures_cyrillic_under_eng+rus": 0, "eng_row_is_Press_me": 0, "eng_garbled": 0, "eng_missing": 0}
            for (s, pic, lang), r in by.items():
                if lang == "eng+rus" and r["sub"] == "cyrillic":
                    e = by[(s, pic, "eng")]
                    c["pictures_cyrillic_under_eng+rus"] += 1
                    c["eng_row_is_Press_me" if e["row"] == "Press me" else "eng_missing" if e["sub"] == "none" else "eng_garbled"] += 1
            other[f"{part}|{mode}"] = c
    return {"lone": lone_t, "press": press_t, "press_eng": other}
