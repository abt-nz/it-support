# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The picture of the PC's screen that goes into a tool answer (PROTOCOL.md §H `image`): at most MAX_SIDE pixels on the long side and
MAX_BYTES bytes. CPU heavy: callers run it off the event loop. Its input is a PNG the relay itself wrote (grid.crop_and_overlay, findtext.annotate)."""
from __future__ import annotations

import io
from dataclasses import dataclass

MAX_SIDE = 1920
MAX_BYTES = 2_000_000  # of the file, before base64
JPEG_QUALITIES = (85, 70, 50, 30)


@dataclass(frozen=True)
class Picture:
    data: bytes
    mime: str  # "image/png" | "image/jpeg"
    width: int  # of the picture
    height: int
    scale: float  # picture pixels per monitor pixel, 1.0 = 1:1; rounded to 4 places


def picture(png: bytes) -> Picture:
    """``png`` as it goes into an answer: scaled down to MAX_SIDE (never up), JPEG when the PNG is over MAX_BYTES.
    ValueError when no JPEG quality fits either."""
    from PIL import Image

    img = Image.open(io.BytesIO(png), formats=("PNG",))
    width, height = img.size
    side = max(width, height)
    data, mime, scale, rgb = png, "image/png", 1.0, None
    if side > MAX_SIDE:
        width, height = max(1, round(width * MAX_SIDE / side)), max(1, round(height * MAX_SIDE / side))
        rgb = img.convert("RGB").resize((width, height), Image.LANCZOS)
        out = io.BytesIO()
        rgb.save(out, "PNG")
        data, scale = out.getvalue(), round(MAX_SIDE / side, 4)
    if len(data) > MAX_BYTES:
        rgb = rgb or img.convert("RGB")
        mime = "image/jpeg"
        for quality in JPEG_QUALITIES:
            out = io.BytesIO()
            rgb.save(out, "JPEG", quality=quality)
            data = out.getvalue()
            if len(data) <= MAX_BYTES:
                break
        else:
            raise ValueError("the picture is too large to return: narrow the region")
    return Picture(data, mime, width, height, scale)
