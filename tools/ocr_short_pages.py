# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Scratch probe (not for merge): HTML test pages with a dark panel beside a light one, a sidebar, a focused input, a coloured
button and short texts, plus variants of them. Every element carries its text; the page writes the elements' rectangles into a
hidden <pre id="rects">, which `--dump-dom` of a headless browser gives back."""
from __future__ import annotations

import html
import json
import random
import sys
from pathlib import Path

SIDEBAR = ["Overview", "Reports", "Accounts", "Devices", "Settings", "Help"]
LEFT = ["Order 4182 was shipped on Monday", "Invoice total: 1,250.00 NZD", "Server backup finished at 02:15",
        r"D:\Data\logs\sync73.log", "User name: jsmith", "Printer queue is empty", "Version 3.14.2 build 8801",
        "Contact the help desk before Friday"]
RIGHT = ["Network status: connected", r"C:\Temp\demo\report42.txt", "Last sync 12 minutes ago", "Disk C: 118 GB free",
         "Update pending restart", "Session code K7P-42QX", "Battery 87 percent", "Ticket 20931 is open"]

BASE = dict(
    size=20, family="Segoe UI", path_family="", dx=0, dy=0,
    strip_gap=60, strip_order="OK,8,3,Z,Up", strip_style="panel",  # panel: the strip is on the dark panel itself
    lstrip_order="7,x,A,No,42", lstrip_gap=60,
    neighbour="button", button_bg="#0d6efd", radius=6, light_bg="#ffffff", light_fg="#1f2229", dark_bg="#1f2229", dark_fg="#f0f0f0",
    side_bg="#e9ecef", split=960, swap=False, x_style="plain", pressed="Pressed: 0",
)


def element(tid, text, x, y, style="", tag="div", attrs=""):
    css = f"left:{x}px;top:{y}px;{style}"
    body = "" if tag == "input" else html.escape(text)
    end = "" if tag == "input" else f"</{tag}>"
    return f'<{tag} data-t="{tid}" data-x="{html.escape(text, quote=True)}" style="{html.escape(css)}" {attrs}>{body}{end}'


def page(p: dict) -> str:
    s, out = p["size"], []
    split, dx, dy = p["split"], p["dx"], p["dy"]
    out.append(f'<div style="left:0;top:0;width:200px;height:1080px;background:{p["side_bg"]}"></div>')
    out.append(f'<div style="left:{split}px;top:0;width:{1920 - split}px;height:1080px;background:{p["dark_bg"]}"></div>')
    for i, t in enumerate(SIDEBAR):
        out.append(element(f"side{i}", t, 24, 40 + i * 52))
    out.append(element("title", "Screen reading test page", 222 + dx, 30, f"font-size:{round(s * 1.4)}px"))
    left, right = (RIGHT, LEFT) if p["swap"] else (LEFT, RIGHT)
    pf = f"font-family:'{p['path_family']}';" if p["path_family"] else ""
    for i, t in enumerate(left):
        out.append(element(f"L{i}", t, 222 + dx, 90 + i * 34 + dy, pf if "\\" in t else ""))
    for i, t in enumerate(right):
        out.append(element(f"R{i}", t, split + 22 + dx, 90 + i * 34 + dy, f"color:{p['dark_fg']};" + (pf if "\\" in t else "")))
    y = 383 + dy
    if p["strip_style"] == "band":  # a dark band on a light right panel
        out.insert(2, f'<div style="left:{split}px;top:0;width:{1920 - split}px;height:1080px;background:#2d3139"></div>')
        out.append(f'<div style="left:{split + 22}px;top:{y - 8}px;width:600px;height:44px;background:{p["dark_bg"]}"></div>')
    order = p["strip_order"].split(",")
    at = order.index("3") if "3" in order else 0
    for i, t in enumerate(order):
        out.append(element(f"D_{t}", t, 1239 + (i - at) * p["strip_gap"] + dx, y, f"color:{p['dark_fg']}"))
    for i, t in enumerate(p["lstrip_order"].split(",")):
        style = ""
        if t == "x" and p["x_style"] == "button":
            style = "border:1px solid #767676;border-radius:4px;padding:0 9px;background:#efefef;"
        elif t == "x" and p["x_style"] == "blue":
            style = f"border-radius:4px;padding:0 9px;background:{p['button_bg']};color:#fff;"
        out.append(element(f"S_{t}", t, 222 + i * p["lstrip_gap"] + dx, y, style))
    out.append(element("input", "lantern", 222 + dx, 440 + dy,
                       f"width:300px;height:40px;font:{s}px '{p['family']}';box-sizing:border-box", "input",
                       'value="lantern" autofocus'))
    by = 509 + dy
    out.append(element("press", "Press me", 222 + dx, by,
                       f"width:176px;height:48px;line-height:48px;text-align:center;background:{p['button_bg']};color:#fff;"
                       f"border-radius:{p['radius']}px"))
    n, nx = p["neighbour"], 424 + dx
    if n == "button":
        out.append(element("nb", "Cancel", nx, by, "width:120px;height:46px;line-height:46px;text-align:center;"
                           "border:1px solid #767676;border-radius:6px;background:#efefef"))
    elif n == "outline":
        out.append(element("nb", "Cancel", nx, by, f"width:120px;height:44px;line-height:44px;text-align:center;"
                           f"border:2px solid {p['button_bg']};border-radius:6px;color:{p['button_bg']}"))
    elif n == "input":
        out.append(element("nb", "note", nx, by - 2, f"width:200px;height:52px;font:{s}px '{p['family']}';box-sizing:border-box",
                           "input", 'value="note"'))
    elif n == "divider":
        out.append(f'<div style="left:{nx}px;top:{by - 2}px;width:2px;height:68px;background:#767676"></div>')
    elif n == "card":
        out.append(f'<div style="left:{nx}px;top:{by - 2}px;width:300px;height:68px;background:#dee2e6"></div>')
    out.append(element("pressed", p["pressed"], 222 + dx, 575 + dy))
    for i, t in enumerate(["Save", "Delete", "Refresh"]):
        out.append(element(f"b{i}", t, 222 + i * 130 + dx, 640 + dy, "width:110px;height:40px;line-height:40px;text-align:center;"
                           "border:1px solid #767676;border-radius:6px;background:#efefef"))
    css = (f"html,body{{margin:0;padding:0;width:1920px;height:1080px;overflow:hidden;background:{p['light_bg']}}}"
           f"body{{font-family:'{p['family']}';font-size:{s}px;color:{p['light_fg']}}}"
           "div,input{position:absolute;white-space:pre;margin:0}")
    js = ("addEventListener('load',()=>{const r=[...document.querySelectorAll('[data-t]')].map(e=>{const b=e.getBoundingClientRect();"
          "let q=b;if(e.tagName!=='INPUT'){const g=document.createRange();g.selectNodeContents(e);q=g.getBoundingClientRect();}"
          "return {id:e.dataset.t,text:e.dataset.x,box:[b.x,b.y,b.width,b.height],ink:[q.x,q.y,q.width,q.height]}});"
          "document.getElementById('rects').textContent=JSON.stringify({w:innerWidth,h:innerHeight,dpr:devicePixelRatio,"
          "font:document.fonts.check(\"20px 'Segoe UI'\"),els:r});});")
    return ('<!doctype html><html><head><meta charset="utf-8"><title>ocr test</title>'
            f"<style>{css}</style></head><body>{''.join(out)}<pre id=\"rects\" style=\"display:none\"></pre><script>{js}</script></body></html>")


ONE = dict(
    size=[14, 16, 17, 18, 19, 21, 22, 24, 28], family=["Arial", "Segoe UI Variable Text"], path_family=["Consolas", "Cascadia Mono"],
    dx=[1, 2, 3], dy=[1, 2, 3], strip_gap=[24, 32, 44, 80, 120], strip_order=["3,OK,8,Z,Up", "OK,8,Z,3,Up", "8,3,Z", "3", "OK,8,3,Z,Up,x"],
    strip_style=["band"], lstrip_order=["x,7,A,No,42", "7,A,x,No,42", "x"], lstrip_gap=[28, 44, 100],
    neighbour=["none", "outline", "input", "divider", "card"], button_bg=["#1a73e8", "#2563eb", "#0078d4", "#005a9e"], radius=[0, 4, 24],
    light_bg=["#f5f5f5", "#f8f9fa"], dark_bg=["#111111", "#2d2d30"], side_bg=["#f3f4f6", "#343a40"], split=[1100, 900], swap=[True],
    x_style=["button", "blue"],
)


def variants(n_random: int):
    yield "base", dict(BASE)
    for key, values in ONE.items():
        for i, v in enumerate(values):
            yield f"one-{key}-{i}", {**BASE, key: v}
    rng = random.Random(5535)
    keys = ["size", "dx", "dy", "strip_gap", "strip_order", "lstrip_order", "lstrip_gap", "neighbour", "button_bg", "swap", "x_style",
            "path_family", "strip_style"]
    for i in range(n_random):
        p = dict(BASE)
        for k in keys:
            if rng.random() < 0.6:
                p[k] = rng.choice([BASE[k], *ONE[k]])
        yield f"rnd-{i:03d}", p


def main():
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "pages")
    out.mkdir(parents=True, exist_ok=True)
    manifest = {}
    for name, p in variants(int(sys.argv[2]) if len(sys.argv) > 2 else 120):
        (out / f"{name}.html").write_text(page(p), encoding="utf-8")
        manifest[name] = {k: v for k, v in p.items() if v != BASE[k]}
    (out / "manifest.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
    print(len(manifest), "pages")


if __name__ == "__main__":
    main()
