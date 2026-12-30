# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Scratch (not for merge): candidate exceptions to the confidence cut-off of findtext.py, put on a loaded copy of it."""
from __future__ import annotations

import difflib
import re
from dataclasses import dataclass

SEP = re.compile(r"(?<=[\w.:;])[\\/]+(?=\w)")


@dataclass(frozen=True, eq=False)
class Dropped:
    ws: list
    reading: int
    mean: float
    box: tuple
    key: str


def split(mod, words, reading, min_conf):
    """(all lines in Tesseract's order, the ids of the confident ones, the dropped ones)"""
    every, sure, dropped = [], set(), []
    for ws in mod.lines(words):
        ws = [w for w in ws if mod.clean_line(w.text)]
        if not ws:
            continue
        every.append(ws)
        mean = sum(w.conf for w in ws) / len(ws)
        if mean >= min_conf:
            sure.add(id(ws))
        else:
            key = "".join(mod.normalize(w.text) for w in ws).replace(" ", "")
            dropped.append(Dropped(ws, reading, mean, mod._union(ws), key))
    return every, sure, dropped


def path_line(mod, ws):
    """two separators or more inside its path words, 6 letters or more in them, and they are two thirds of the line"""
    parts = [w for w in ws if SEP.search(w.text) and mod._letters(w) >= 3]
    if sum(len(SEP.findall(w.text)) for w in parts) < 2 or sum(ch.isalpha() for w in parts for ch in w.text) < 6:
        return False
    return 3 * sum(mod._letters(w) for w in parts) >= 2 * sum(mod._letters(w) for w in ws)


def same(least, floor):
    def rule(mod, d, there):
        return len(d.key) >= least and any(o.key == d.key and max(o.mean, d.mean) >= floor for o in there)
    return rule


def path(readings, floor=10.0):
    return lambda mod, d, there: d.reading in readings and d.mean >= floor and path_line(mod, d.ws)


def long0(mod, d, there):
    return d.reading == 0 and d.mean >= 25.0 and max(mod._letters(w) for w in d.ws) >= 12


def near0(mod, d, there):
    return (d.reading == 0 and d.mean >= 10.0 and 8 <= len(d.key) <= 200
            and any(len(o.key) <= 200 and difflib.SequenceMatcher(None, d.key, o.key, autojunk=False).ratio() >= 0.85 for o in there))


def either(*rules):
    return lambda mod, d, there: any(r(mod, d, there) for r in rules)


def both(*rules):
    return lambda mod, d, there: all(r(mod, d, there) for r in rules)


def one_word(mod, d, there):
    return len(d.ws) == 1


RULES = {  # tag: (rule, with the guard)
    "none": (lambda mod, d, there: False, True), "ceiling": (lambda mod, d, there: True, False),
    "same1": (same(1, 20.0), True), "same4": (same(4, 10.0), True), "same8": (same(8, 0.0), True),
    "path": (path((0, 1)), True), "path0": (path((0,)), True), "long0": (long0, True), "near0": (near0, True),
    "same4_path0": (either(same(4, 10.0), path((0,))), True),
    # refinement after run A: both readings give the same key AND the line looks like a path, with a higher floor
    "same_path36": (both(same(1, 36.0), path((0, 1), 0.0)), True),
    "same_path33_one": (both(same(1, 33.0), path((0, 1), 0.0), one_word), True),
}


def choose(mod, readings, rule, guard, min_conf):
    """(for each reading the lines that go on to the merge, the lines brought back)"""
    parts = [split(mod, words, i, min_conf) for i, words in enumerate(readings)]
    taken, places = mod._Places(), mod._Places()
    if guard:
        for every, sure, _ in parts:
            for ws in every:
                if id(ws) in sure:
                    for w in ws:
                        taken.add(mod._union([w]))
    free = [d for _, _, dropped in parts for d in dropped
            if d.key and (not guard or not any(taken.overlaps(mod._union([w])) for w in d.ws))]
    for d in free:
        places.add(d.box, d.reading, d)
    back = [d for d in free if rule(mod, d, list({id(o): o for o in places.overlapping(d.box, d.reading)}.values()))]
    ids = {id(d.ws) for d in back}
    return [[ws for ws in every if id(ws) in sure or id(ws) in ids] for every, sure, _ in parts], back


def install(mod, tag):
    """the rule works inside merge_lines only; read_lines asks the plain cut-off whether the second picture is read"""
    rule, guard = RULES[tag]
    real_merge, plain, now = mod.merge_lines, mod.confident_lines, []

    def confident_lines(words, min_conf=mod.READ_MIN_CONF):
        for reading, kept in now:
            if reading is words:
                return kept
        return plain(words, min_conf)

    def merge_lines(*readings, **kw):
        kept, mod.BACK = choose(mod, readings, rule, guard, mod.READ_MIN_CONF)
        now[:] = list(zip(readings, kept))
        try:
            return real_merge(*readings, **kw)
        finally:
            now.clear()

    mod.BACK = []
    mod.confident_lines, mod.merge_lines = confident_lines, merge_lines
