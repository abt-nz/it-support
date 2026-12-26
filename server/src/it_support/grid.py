# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Screenshot grid overlay: lets the agent point at a screen cell ("C7") instead of guessing pixels."""
from __future__ import annotations

import io
import math
import re
import string

from .recorder import MONITOR_MAX_PIXELS, MPIXEL

CELL_RE = re.compile(r"^([A-Za-z]{1,2})(\d{1,3})$")


def make_grid(w: int, h: int) -> dict[str, int]:
    cell = max(120, math.ceil(max(w, h) / 26))
    return {"cols": max(1, math.ceil(w / cell)), "rows": max(1, math.ceil(h / cell)), "cell_w": cell, "cell_h": cell}


def col_label(i: int) -> str:
    letters = string.ascii_uppercase
    return letters[i] if i < 26 else letters[i // 26 - 1] + letters[i % 26]


def cell_center(label: str, grid: dict, origin: tuple[int, int] = (0, 0)) -> tuple[int, int]:
    m = CELL_RE.match((label or "").strip())
    if not m:
        raise ValueError(f"cell {label!r} must look like C7 (column letters, row number)")
    letters, row = m.group(1).upper(), int(m.group(2))
    col = ord(letters) - 65 if len(letters) == 1 else (ord(letters[0]) - 64) * 26 + (ord(letters[1]) - 65)
    if not (0 <= col < grid["cols"]) or not (1 <= row <= grid["rows"]):
        raise ValueError(f"cell {label} is outside the grid ({grid['cols']} columns A.., {grid['rows']} rows 1..)")
    return (origin[0] + col * grid["cell_w"] + grid["cell_w"] // 2, origin[1] + (row - 1) * grid["cell_h"] + grid["cell_h"] // 2)


MAX_DIM = 16384  # no real screen is wider; bounds what Pillow may allocate for a PNG the PC sent


def crop_and_overlay(png: bytes, region: dict | None, overlay: str,
                     limit: tuple[int, int] | None = None,
                     max_pixels: int = MONITOR_MAX_PIXELS,
                     view_side: int | None = None) -> tuple[bytes, int, int, dict | None, tuple[int, int]]:
    """Returns (png, width, height, grid|None, origin). ``region`` crops first; the grid belongs to the returned image.
    ``view_side``: the image will be shown scaled down to this long side, so the grid's labels are drawn larger by that much.

    CPU/memory heavy and fed by untrusted PC data: callers run it off the event loop (asyncio.to_thread). The PNG header is
    checked against MAX_DIM, ``limit`` (the monitor size from the daemon's hello) and ``max_pixels`` before any pixel is decoded.
    Only PNG is opened."""
    from PIL import Image, ImageDraw, ImageFont

    img = Image.open(io.BytesIO(png), formats=("PNG",))  # lazy: only the header is read here
    if img.width > MAX_DIM or img.height > MAX_DIM or (limit and (img.width > limit[0] or img.height > limit[1])):
        raise ValueError(f"the PC sent a {img.width}x{img.height} screenshot, larger than its monitor")
    if img.width * img.height > max_pixels:
        raise ValueError(f"the PC sent a {img.width}x{img.height} screenshot, over the limit of {max_pixels // MPIXEL} megapixels")
    img = img.convert("RGB")
    origin = (0, 0)
    if region:
        x, y, w, h = (int(region[k]) for k in ("x", "y", "w", "h"))
        if w < 1 or h < 1 or x < 0 or y < 0 or x + w > img.width or y + h > img.height:
            raise ValueError(f"region must lie inside the {img.width}x{img.height} screen")
        img = img.crop((x, y, x + w, y + h))
        origin = (x, y)
    grid = None
    if overlay == "grid":
        grid = make_grid(img.width, img.height)
        d = ImageDraw.Draw(img, "RGBA")
        for c in range(grid["cols"] + 1):
            d.line([(c * grid["cell_w"], 0), (c * grid["cell_w"], img.height)], fill=(255, 0, 0, 90), width=1)
        for r in range(grid["rows"] + 1):
            d.line([(0, r * grid["cell_h"]), (img.width, r * grid["cell_h"])], fill=(255, 0, 0, 90), width=1)
        zoom = max(1, math.ceil(max(img.width, img.height) / view_side)) if view_side else 1
        font = {"font": ImageFont.load_default(10 * zoom)} if zoom > 1 else {}
        for r in range(grid["rows"]):
            for c in range(grid["cols"]):
                tx, ty = c * grid["cell_w"] + 3, r * grid["cell_h"] + 2
                label = f"{col_label(c)}{r + 1}"
                d.rectangle([tx - 2, ty - 1, tx + 7 * zoom * len(label) + 2, ty + 11 * zoom], fill=(255, 255, 255, 170))
                d.text((tx, ty), label, fill=(200, 0, 0, 255), **font)
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue(), img.width, img.height, grid, origin
