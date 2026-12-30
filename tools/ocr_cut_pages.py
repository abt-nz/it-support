# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Scratch (not for merge): fresh HTML test pages with many icons, paths and lone short texts. Written like the pages of
tools/ocr_short_pages.py: every element carries its text (an icon carries none) and its rectangles go into <pre id="rects">."""
from __future__ import annotations

import html
import json
import random
import sys
from pathlib import Path

from ocr_cut_pool import POOLS
from ocr_short_pages import element

ICONS = ("E700 E713 E721 E74D E8B7 E8A5 E77B E715 E787 E72E E710 E711 E73E E7BA E946 E749 E896 E898 E80F E774").split()
SIDEBAR = ["Overview", "Reports", "Accounts", "Devices", "Settings", "Help", "Backups", "Alerts", "Printers", "History"]
TOOLS = ["Refresh", "Delete", "Export", "Share", "Rename", "Upload", "Archive", "Restart"]
LONE = ["8", "7", "42", "No", "3", "x", "A", "OK"]
JS = ("addEventListener('load',()=>{const r=[...document.querySelectorAll('[data-t]')].map(e=>{const b=e.getBoundingClientRect();"
      "let q=b;if(e.tagName!=='INPUT'){const g=document.createRange();g.selectNodeContents(e);q=g.getBoundingClientRect();}"
      "return {id:e.dataset.t,text:e.dataset.x,box:[b.x,b.y,b.width,b.height],ink:[q.x,q.y,q.width,q.height]}});"
      "document.getElementById('rects').textContent=JSON.stringify({w:innerWidth,h:innerHeight,dpr:devicePixelRatio,"
      "font:document.fonts.check(\"20px 'Segoe UI'\"),els:r});});")


def page(i: int):
    rng = random.Random(6120 + i)
    part = "choose" if i % 2 == 0 else "held"
    pool = POOLS[part]
    size = rng.choice([12, 13, 14, 15, 16, 18, 20])
    dark = rng.random() < 0.5
    bg, fg, side = ("#1f1f1f", "#f0f0f0", "#2b2b2b") if dark else ("#ffffff", "#1f2229", "#f3f3f3")
    out, count = [f'<div style="left:0;top:0;width:200px;height:1080px;background:{side}"></div>'], [0]

    def glyph(x, y, px, colour=None):
        code = rng.choice(ICONS)
        style = f"left:{x}px;top:{y}px;font:{px}px 'Segoe MDL2 Assets';line-height:{px}px" + (f";color:{colour}" if colour else "")
        out.append(f'<div data-t="icon{count[0]}" data-x="" style="{html.escape(style)}">&#x{code};</div>')
        count[0] += 1

    for k, t in enumerate(rng.sample(SIDEBAR, 10)):
        y = 40 + k * 44
        glyph(20, y + 2, size + 2)
        out.append(element(f"side{k}", t, 52, y))
    tool = rng.choice([16, 20, 24])
    for k in range(14):
        glyph(230 + k * 48, 24, tool)
    fill = rng.choice(["#0d6efd", "#2563eb", "#0078d4", "#198754", "#6c757d"])
    for k in range(6):
        x = 230 + k * 52
        out.append(f'<div style="left:{x}px;top:72px;width:40px;height:36px;background:{fill};border-radius:4px"></div>')
        glyph(x + 11, 81, 18, "#ffffff")
    for k, t in enumerate(rng.sample(TOOLS, 4)):
        x = 230 + k * 150
        out.append(f'<div style="left:{x}px;top:132px;width:136px;height:40px;border:1px solid #767676;border-radius:6px;'
                   'box-sizing:border-box"></div>')
        glyph(x + 12, 144, 16)
        out.append(element(f"btn{k}", t, x + 38, 138, "line-height:28px"))
    font = rng.choice(["Segoe UI", "Consolas"])
    names = rng.sample(pool, 14)
    for k, t in enumerate(names[:10]):
        y = 196 + k * 38
        glyph(240, y + 4, 16)
        out.append(element(f"name{k}", t, 280, y, f"font-family:'{font}'"))
        out.append(element(f"date{k}", f"2026-{rng.randint(1, 12):02d}-{rng.randint(1, 28):02d}", 1100, y))
        out.append(element(f"size{k}", f"{rng.randint(1, 940)} KB", 1400, y))
    for k, t in enumerate(names[10:]):
        out.append(element(f"line{k}", t, 240, 600 + k * 38))
    for k, t in enumerate(LONE):
        out.append(element(f"lone{k}", t, 240 + k * 60, 780))
    css = (f"html,body{{margin:0;padding:0;width:1920px;height:1080px;overflow:hidden;background:{bg}}}"
           f"body{{font-family:'Segoe UI';font-size:{size}px;color:{fg}}}div{{position:absolute;white-space:pre;margin:0}}")
    text = ('<!doctype html><html><head><meta charset="utf-8"><title>ocr test</title>'
            f"<style>{css}</style></head><body>{''.join(out)}<pre id=\"rects\" style=\"display:none\"></pre><script>{JS}</script></body></html>")
    return text, {"part": part, "size": size, "dark": dark, "tool": tool, "fill": fill, "font": font}


def main():
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "pages")
    out.mkdir(parents=True, exist_ok=True)
    manifest = {}
    for i in range(int(sys.argv[2]) if len(sys.argv) > 2 else 120):
        name = f"rnd-cut-{i:03d}"
        text, manifest[name] = page(i)
        (out / f"{name}.html").write_text(text, encoding="utf-8")
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    print(len(manifest), "pages")


if __name__ == "__main__":
    main()
