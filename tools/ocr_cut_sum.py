# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Scratch (not for merge): add up the shards of tools/ocr_cut_decide.py, check the run against itself and against the earlier
baseline, apply the acceptance numbers. Exit status 1 on a failed self-check, never on a rule that does not pass."""
import gzip
import json
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

CFG = json.loads(Path("tools/ocr_cut_run.json").read_text(encoding="utf-8"))
HELD_198 = {"fonts_sizes", "themes", "russian", "mixed", "tables", "terminal", "headings", "selected", "icons", "backgrounds",
            "full_1080", "page_4k", "reported_like"}
SETS = {
    "DRAWN_1202": lambda g: not g.startswith(("new_", "fresh_", "edge")),
    "HELD_198": lambda g: g in HELD_198,
    "NEW_312": lambda g: g.startswith("new_"),
    "EDGE_headless": lambda g: g == "edge_headless",
    "EDGE_headed": lambda g: g == "edge_headed",
    "FRESH_DRAWN": lambda g: g.startswith("fresh_"),
    "FRESH_EDGE": lambda g: g == "edgefresh",
}
LANGS, MODES = ("eng+rus", "eng"), ("full", "look")
COLUMNS = ("lost shorts_lost joins splits junk_rows junk_no_text junk_words broken gained br_right br_part br_wrong br_none "
           "path_exact path_right path_wrong path_no_row pool_right pool_no_row").split()
# main, eng+rus, all pictures, of the earlier run 52744316211 (variant head): lost, shorts_lost, joins, junk_rows
BASELINE = {("DRAWN_1202", "full"): (1042, 1032, 205, 970), ("DRAWN_1202", "look"): (3208, 1093, 210, 1138),
            ("NEW_312", "full"): (1618, 508, 341, 1276), ("NEW_312", "look"): (2502, 955, 259, 1108)}
BASE_HELD = {"full": (244, 536), "look": (898, 665)}  # lost, junk_rows
BASE_EDGE = {("EDGE_headless", "full"): 1320, ("EDGE_headless", "look"): 2941, ("EDGE_headed", "full"): 1072,
             ("EDGE_headed", "look"): 2447}
ORDER = ["path0", "same4", "same8", "same1", "long0", "near0", "path", "same4_path0"]
NEED = {"choose": 20, "held": 13}


def cause_tables(records):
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


def main():
    shards, out = Path(sys.argv[1]), Path(sys.argv[2])
    out.mkdir(exist_ok=True)
    stats, details, cpu, free_none = {}, defaultdict(list), defaultdict(lambda: [0.0, 0]), defaultdict(set)
    pictures = defaultdict(Counter)
    files = sorted(shards.rglob("counts-*.json"))
    for f in files:
        d = json.loads(f.read_text(encoding="utf-8"))
        for group, parts in d["stats"].items():
            for part, langs in parts.items():
                for lang, tags in langs.items():
                    for tag, c in tags.items():
                        stats.setdefault((group, part, lang, tag), Counter()).update(c)
        for k, v in d["details"].items():
            details[k] += v
        for tag, (s, n) in d["cpu"].items():
            cpu[tag][0] += s
            cpu[tag][1] += n
        for part, v in d["free_none"].items():
            free_none[part].update(v)
        for group, c in d["pictures"].items():
            pictures[group].update(c)
    timing = {}
    for f in shards.rglob("timing.json"):
        timing = json.loads(f.read_text(encoding="utf-8"))
    ruled = ["choose", "held"] if CFG["parts"] == "all" else [CFG["parts"]]
    evaluated = ruled + (["all"] if len(ruled) == 2 else [])
    tags = ["main", "head", "none", "ceiling", *CFG["rules"]] + (["final"] if CFG["final_ref"] else [])

    def agg(name, part, lang, tag):
        total = Counter()
        for (g, p, l, t), c in stats.items():
            if (l, t) == (lang, tag) and SETS[name](g) and (part == "all" or p == part):
                total.update(c)
        return total

    cache = {}
    for name in SETS:
        for part in ("choose", "held", "all"):
            for lang in LANGS:
                for tag in tags:
                    c = agg(name, part, lang, tag)
                    if c and (tag == "main" or part in evaluated):
                        cache[(name, part, lang, tag)] = c
    zero = Counter()
    get = lambda name, part, lang, tag: cache.get((name, part, lang, tag), zero)

    print("files:", len(files), "| parts with rules:", ruled, "| limit:", CFG["limit"])
    print("pictures by group set and part:")
    for name, member in SETS.items():
        c = Counter()
        for g, v in pictures.items():
            if member(g):
                c.update(v)
        print(f"   {name}: {dict(c)}")

    # ---------------------------------------------------------------- self-checks
    failed = []
    for (g, p, l, t), c in stats.items():
        if c["full_runs_differ"] or c["look_runs_differ"]:
            failed.append(f"Tesseract runs differ from main: {g} {p} {l} {t}")
        same_as = "main" if t in ("head", "none") else CFG["rules"][0] if t == "final" and len(CFG["rules"]) == 1 else None
        if same_as and p in ruled:
            other = stats.get((g, p, l, same_as), zero)
            diff = {k: (other[k], c[k]) for k in set(c) | set(other) if "_br_" not in k and c[k] != other[k]}
            if diff:
                failed.append(f"{t} != {same_as}: {g} {p} {l} {diff}")
    if files and not CFG["limit"]:
        for (name, mode), want in BASELINE.items():
            c = get(name, "all", "eng+rus", "main") if "all" in evaluated else agg(name, "all", "eng+rus", "main")
            got = tuple(c[f"{mode}_{k}"] for k in ("lost", "shorts_lost", "joins", "junk_rows"))
            print(f"baseline {name} {mode}: lost/shorts_lost/joins/junk_rows got {got} expected {want}")
            if got != want:
                failed.append(f"baseline {name} {mode}: {got} != {want}")
        for mode, want in BASE_HELD.items():
            c = agg("HELD_198", "all", "eng+rus", "main")
            got = (c[f"{mode}_lost"], c[f"{mode}_junk_rows"])
            print(f"baseline HELD_198 {mode}: lost/junk_rows got {got} expected {want}")
            if got != want:
                failed.append(f"baseline HELD_198 {mode}: {got} != {want}")
        for (name, mode), want in BASE_EDGE.items():
            got = agg(name, "all", "eng+rus", "main")[f"{mode}_words_lost"]
            print(f"baseline {name} {mode}: words_lost got {got} expected {want}")
            if got != want:
                failed.append(f"baseline {name} {mode}: {got} != {want}")
        rows = {p: agg("EDGE_headless", p, "eng+rus", "main")["full_path_no_row"] for p in ("choose", "held")}
        print(f"baseline path_no_row headless: got {rows} expected choose 39 held 26")
        if rows != {"choose": 39, "held": 26}:
            failed.append(f"baseline path_no_row: {rows}")
    print("SELF-CHECKS:", "ok" if not failed else f"FAILED ({len(failed)})")
    for f in failed[:40]:
        print("  ", f)

    # ---------------------------------------------------------------- tables
    def column(c, mode, k, name):
        if k == "lost" and name.endswith(("EDGE_headless", "EDGE_headed", "FRESH_EDGE")):
            return c[f"{mode}_words_lost"]
        return c[f"{mode}_{k}"]

    for part in ("choose", "held", "all"):
        for name in SETS:
            for lang in LANGS:
                for mode in MODES:
                    present = [t for t in tags if (name, part, lang, t) in cache]
                    if not present or (part == "all" and part not in evaluated):
                        continue
                    print(f"\n== {part} {name} {lang} {mode} (pictures {get(name, part, lang, 'main')['pictures']}; Edge: lost = words_lost)")
                    print("   variant     " + " ".join(COLUMNS))
                    for t in present:
                        c = get(name, part, lang, t)
                        print(f"   {t:11s} " + " ".join(str(column(c, mode, k, name)).rjust(len(k)) for k in COLUMNS))

    # ---------------------------------------------------------------- dropped lines
    lines, causes = Counter(), []
    with gzip.open(out / "dropped.jsonl.gz", "wt", encoding="utf-8") as joined:
        for f in sorted(shards.rglob("dropped-*.jsonl.gz")):
            with gzip.open(f, "rt", encoding="utf-8") as src:
                for line in src:
                    joined.write(line)
                    r = json.loads(line)
                    name = next(n for n, member in SETS.items() if n != "HELD_198" and member(r["group"]))
                    band = min(3, int(r["mean"] // 10))
                    lines[(r["part"], r["lang"], name, r["truth"], "all", band)] += 1
                    if r["free"]:
                        lines[(r["part"], r["lang"], name, r["truth"], "free", band)] += 1
    for f in sorted(shards.rglob("causes-*.jsonl.gz")):
        with gzip.open(f, "rt", encoding="utf-8") as src:
            causes += [json.loads(line) for line in src]
    print("\n== dropped lines (each reading) by truth and mean confidence 0-10 10-20 20-30 30-40: all / free")
    for head in sorted({k[:4] for k in lines}):
        print("  ", *head, "all", [lines[(*head, "all", b)] for b in range(4)], "free", [lines[(*head, "free", b)] for b in range(4)])
    free = {p: len(free_none[p]) for p in ("choose", "held")}
    print("different free dropped lines with truth none (eng+rus, not Edge headed, key not empty):", free)

    # ---------------------------------------------------------------- acceptance
    ms = {t: 1000 * s / n for t, (s, n) in cpu.items() if n}
    verdict = {"self_checks": failed, "free_none": free, "power_D": {p: free[p] >= 100 for p in free}, "rules": {}}
    for tag in CFG["rules"]:
        v = verdict["rules"][tag] = {}
        cost = [f"per_row {r} case {case}: {t[case][tag]} > main {t[ref]['main']} + {slack}" for r, t in timing.items()
                for case, ref, slack in (("b", "a", 0.5), ("c", "c", 0.3)) if t[case][tag] > t[ref]["main"] + slack]
        if tag in ms and ms[tag] > ms["main"] + 10:
            cost.append(f"mean merge_lines {ms[tag]:.1f} ms > main {ms['main']:.1f} + 10")
        v["C"] = cost if timing else ["no timing"]
        for part in evaluated:
            fails = []
            for name in SETS:
                edge = name in ("EDGE_headless", "EDGE_headed", "FRESH_EDGE")
                for lang in LANGS:
                    for mode in MODES:
                        a, b = get(name, part, lang, "main"), get(name, part, lang, tag)
                        for k in (("junk_rows", "words_lost", "joins") if edge else ("junk_rows", "lost", "shorts_lost", "joins")):
                            d = b[f"{mode}_{k}"] - a[f"{mode}_{k}"]
                            if d > 0:
                                fails.append(f"{name} {lang} {mode} {k} +{d}")
                        if b[f"{mode}_runs_differ"]:
                            fails.append(f"{name} {lang} {mode} Tesseract runs")
            p = v[part] = {"A_fails": fails}
            if part in NEED:
                a, b = get("EDGE_headless", part, "eng+rus", "main"), get("EDGE_headless", part, "eng+rus", tag)
                e_a, e_b = get("EDGE_headless", part, "eng", "main"), get("EDGE_headless", part, "eng", tag)
                p["B"] = {"path_back": b["full_path_back"], "main_no_row": a["full_path_no_row"], "need": NEED[part],
                          "d_path_wrong": b["full_path_wrong"] - a["full_path_wrong"],
                          "eng_no_row_main_rule": [e_a["full_path_no_row"], e_b["full_path_no_row"]]}
                p["B"]["pass"] = (b["full_path_back"] >= NEED[part] and p["B"]["d_path_wrong"] <= 0
                                  and e_b["full_path_no_row"] <= e_a["full_path_no_row"])
            g = {"path_back": 0, "pool_back": 0, "lost_gain": 0}
            for lang in LANGS:
                g["path_back"] += get("EDGE_headless", part, lang, tag)["full_path_back"]
                for name in ("FRESH_DRAWN", "FRESH_EDGE"):
                    g["pool_back"] += get(name, part, lang, tag)["full_pool_back"]
                for name in ("DRAWN_1202", "NEW_312", "FRESH_DRAWN"):
                    g["lost_gain"] += get(name, part, lang, "main")["full_lost"] - get(name, part, lang, tag)["full_lost"]
            p["G"] = sum(g.values())
            p["G_parts"] = g
    if "choose" in evaluated:
        ok = [t for t, v in verdict["rules"].items() if not v["C"] and not v["choose"]["A_fails"] and v["choose"]["B"]["pass"]]
        verdict["pass_A_B_C_on_choose"] = ok
        if ok:
            best = max(verdict["rules"][t]["choose"]["G"] for t in ok)
            near = [t for t in ok if verdict["rules"][t]["choose"]["G"] >= best - 0.05 * abs(best)]
            verdict["choice"] = min(near, key=lambda t: ORDER.index(t) if t in ORDER else len(ORDER))
        else:
            verdict["choice"] = None
    print("\n== acceptance (power D:", verdict["power_D"], ")")
    for tag, v in verdict["rules"].items():
        print(f"{tag}: C {'PASS' if not v['C'] else 'FAIL ' + str(v['C'][:4])}")
        for part in evaluated:
            p = v[part]
            b = p.get("B")
            print(f"   {part}: A {'PASS' if not p['A_fails'] else 'FAIL ' + str(len(p['A_fails']))}"
                  + (f" | B {'PASS' if b['pass'] else 'FAIL'} {b}" if b else "") + f" | G {p['G']} {p['G_parts']}")
            for f in p["A_fails"][:12]:
                print("        ", f)
    if "choice" in verdict:
        print("passes A, B, C on choose:", verdict["pass_A_B_C_on_choose"], "| choice:", verdict["choice"])

    # ---------------------------------------------------------------- causes
    found = cause_tables(causes)
    print("\n== lone texts (part|set|lang|mode|text)")
    for k, c in sorted(found["lone"].items()):
        print("  ", k, c["n"], c["causes"], "cut conf", c["cut_conf"], "line mean", c["cut_mean"], "fixed_by", c["fixed_by"])
    print("\n== Press me (part|set|lang|mode|[first x normalised] -> final second word)")
    for k, c in sorted(found["press"].items()):
        print("  ", k, c)
    print("under eng, of the pictures with a Cyrillic second word under eng+rus:", found["press_eng"])

    # ---------------------------------------------------------------- CPU
    print("\n== merge_lines CPU, mean ms per read:", {t: round(v, 2) for t, v in ms.items()})
    for r, t in timing.items():
        for case, per in t.items():
            print(f"   synthetic per_row {r} case {case} (s):", per)

    (out / "totals.json").write_text(json.dumps({"sets": {"|".join(k): v for k, v in cache.items()},
                                                 "groups": {"|".join(k): v for k, v in stats.items()},
                                                 "cpu_ms": ms, "timing": timing}), encoding="utf-8")
    (out / "details.json").write_text(json.dumps(details, ensure_ascii=False, indent=0), encoding="utf-8")
    (out / "causes.json").write_text(json.dumps(found, ensure_ascii=False, indent=0), encoding="utf-8")
    (out / "verdict.json").write_text(json.dumps(verdict, ensure_ascii=False, indent=1), encoding="utf-8")
    sys.exit(1 if failed or not files else 0)


if __name__ == "__main__":
    main()
