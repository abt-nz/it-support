# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Scratch (not for merge): add up the shards of tools/ocr_decide.py; writes totals.json and details.json."""
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

HELD_OUT = {"fonts_sizes", "themes", "russian", "mixed", "tables", "terminal", "headings", "selected", "icons", "backgrounds",
            "full_1080", "page_4k", "reported_like"}
SHOWN = ["main", "head", "A3", "A4", "B1", "B6", "B7", "B8", "B9"] + [f"{a}+{b}" for a in ("A3", "A4") for b in ("B6", "B7", "B8", "B9")]
KEYS = ("lost shorts_lost joins joins_click_between splits junk_rows junk_words stray_rows stray_rows_text2 stray_words "
        "pipe_only_rows pipes_drawn pipes_kept pipes_lost broken gained exact_Aa exact_Oo exact_Ss exact_other exact_lost "
        "three_symptom x_symptom x_one_letter press_symptom press_right path_symptom words_lost pictures_with_stray "
        "pictures_words_changed").split()


def main():
    stats, details = defaultdict(lambda: defaultdict(Counter)), defaultdict(list)
    files = sorted(Path(sys.argv[1]).rglob("*.json"))
    for f in files:
        d = json.loads(f.read_text(encoding="utf-8"))
        for group, tags in d["stats"].items():
            for tag, c in tags.items():
                stats[group][tag].update(c)
        for k, v in d["details"].items():
            details[k] += v
    print("files:", len(files), "groups:", len(stats))
    sets = {
        "ALL_1202": [g for g in stats if not g.startswith(("new_", "edge_"))],
        "HELD_198": [g for g in stats if g in HELD_OUT],
        "NEW": [g for g in stats if g.startswith("new_")],
        "EDGE_headless": ["edge_headless"],
        "EDGE_headed": ["edge_headed"],
    }
    totals = {}
    for name, groups in sets.items():
        totals[name] = {}
        for tag in stats[groups[0]] if groups and groups[0] in stats else []:
            total = Counter()
            for g in groups:
                total.update(stats[g][tag])
            totals[name][tag] = total
    out = Path(sys.argv[2])
    out.mkdir(exist_ok=True)
    (out / "totals.json").write_text(json.dumps({"sets": totals, "groups": stats}), encoding="utf-8")
    (out / "details.json").write_text(json.dumps(details, ensure_ascii=False, indent=0), encoding="utf-8")
    for name, per in totals.items():
        if not per:
            continue
        t = per["main"]
        print(f"\n=== {name}: pictures {t['pictures']} words {t['words']} shorts {t['shorts']} "
              f"find {t['find_right']}/{t['find_present']}")
        for mode in ("full", "look"):
            keys = [k for k in KEYS if any(per[v][f"{mode}_{k}"] for v in per)]
            print(f"-- {mode}: variant " + " ".join(keys))
            for tag in SHOWN:
                print(f"   {tag:6s} " + " ".join(str(per[tag][f"{mode}_{k}"]) for k in keys))
        print("   find_differs", {tag: per[tag]["find_differs"] for tag in SHOWN if tag in per})


if __name__ == "__main__":
    main()
