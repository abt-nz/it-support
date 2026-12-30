# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Scratch probe (not for merge): add up the shards of tools/ocr_heldout.py."""
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

HELD_OUT = {"fonts_sizes", "themes", "russian", "mixed", "tables", "terminal", "headings", "selected", "icons", "backgrounds",
            "full_1080", "page_4k", "reported_like"}
stats = defaultdict(lambda: defaultdict(Counter))
details = defaultdict(list)
files = sorted(Path(sys.argv[1]).rglob("shard*.json"))
for f in files:
    d = json.loads(f.read_text())
    for group, tags in d["stats"].items():
        for tag, c in tags.items():
            stats[group][tag].update(c)
    for k, v in d["details"].items():
        details[k] += v
print("shards:", len(files), "groups:", sorted(stats))
KEYS = ("pictures words shorts full_lost full_shorts_lost look_lost look_shorts_lost full_joins full_joins_click_between look_joins "
        "full_splits look_splits full_junk_rows full_junk_words look_junk_rows find_present find_right find_exact_wrong "
        "find_absent find_absent_hit").split()
for name, groups in (("ALL", sorted(stats)), ("HELD_OUT(13 groups)", sorted(g for g in stats if g in HELD_OUT)),
                     ("NEW_GROUPS", sorted(g for g in stats if g not in HELD_OUT and not g.startswith("probe_"))),
                     ("PROBE", sorted(g for g in stats if g.startswith("probe_")))):
    for tag in ("main", "head"):
        total = Counter()
        for g in groups:
            total.update(stats[g][tag])
        print(name, tag, " ".join(f"{k}={total[k]}" for k in KEYS))
print("differences main/head:", {g: {k: (v["main"][k], v["head"][k]) for k in KEYS if v["main"][k] != v["head"][k]}
                                 for g, v in stats.items() if any(v["main"][k] != v["head"][k] for k in KEYS)})
print("per group (main): pictures words full_lost shorts shorts_lost joins splits junk_rows find_right/present")
for g in sorted(stats):
    c = stats[g]["main"]
    print(f"  {g}: {c['pictures']} {c['words']} {c['full_lost']} {c['shorts']} {c['full_shorts_lost']} {c['full_joins']} "
          f"{c['full_splits']} {c['full_junk_rows']} {c['find_right']}/{c['find_present']}")
