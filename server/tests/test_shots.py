# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The picture of a tool answer (shots.picture): at most 1920 px on the long side and a byte cap with JPEG as the fallback; and the
grid labels drawn large enough to survive the scaling."""
from __future__ import annotations

import io
import random

import pytest

pytest.importorskip("PIL")

from PIL import Image  # noqa: E402

from fake_daemon import png  # noqa: E402
from it_support import grid, shots  # noqa: E402


def _open(data: bytes):
    img = Image.open(io.BytesIO(data))
    img.load()
    return img


def _noise(w: int, h: int) -> bytes:
    """A PNG that does not compress: random pixels, the same on every run."""
    buf = io.BytesIO()
    Image.frombytes("RGB", (w, h), random.Random(1).randbytes(w * h * 3)).save(buf, "PNG")
    return buf.getvalue()


def test_the_limits():
    assert shots.MAX_SIDE == 1920 and shots.MAX_BYTES == 2_000_000


@pytest.mark.parametrize("w, h", [(1920, 1080), (240, 120), (1080, 1920), (1, 1)])
def test_a_picture_within_the_limit_is_returned_unchanged(w, h):
    data = png(w, h)
    pic = shots.picture(data)
    assert pic.data == data and pic.mime == "image/png"
    assert (pic.width, pic.height, pic.scale) == (w, h, 1.0)


@pytest.mark.parametrize("w, h, size, scale", [
    (3840, 2160, (1920, 1080), 0.5), (1080, 3840, (540, 1920), 0.5), (2000, 1000, (1920, 960), 0.96),
    (1921, 1080, (1920, 1079), 0.9995), (5000, 1, (1920, 1), 0.384),
], ids=["4k", "portrait", "a-little-over", "one-over", "a-line"])
def test_a_larger_picture_is_scaled_to_1920_on_the_long_side(w, h, size, scale):
    pic = shots.picture(png(w, h))
    assert (pic.width, pic.height) == size and pic.scale == scale and pic.mime == "image/png"
    img = _open(pic.data)
    assert img.format == "PNG" and img.size == size


def test_a_png_over_the_byte_cap_becomes_a_jpeg(monkeypatch):
    data = _noise(400, 300)
    assert len(data) > 150_000
    monkeypatch.setattr(shots, "MAX_BYTES", 150_000)  # read at call time
    pic = shots.picture(data)
    assert pic.mime == "image/jpeg" and len(pic.data) <= 150_000
    assert (pic.width, pic.height, pic.scale) == (400, 300, 1.0)
    img = _open(pic.data)
    assert img.format == "JPEG" and img.size == (400, 300)


def test_a_picture_that_fits_no_quality_is_refused(monkeypatch):
    monkeypatch.setattr(shots, "MAX_BYTES", 10)
    with pytest.raises(ValueError, match="too large"):
        shots.picture(_noise(64, 64))


def test_only_a_png_is_opened():
    buf = io.BytesIO()
    Image.new("RGB", (10, 10)).save(buf, "BMP")
    with pytest.raises(Exception):
        shots.picture(buf.getvalue())


def test_the_grid_of_a_picture_within_the_view_is_drawn_as_without_it():
    data = png(640, 360)
    assert grid.crop_and_overlay(data, None, "grid", view_side=1920) == grid.crop_and_overlay(data, None, "grid")
    assert grid.crop_and_overlay(png(3840, 2160), None, "none", view_side=1920) == grid.crop_and_overlay(png(3840, 2160), None, "none")


def test_the_grid_labels_grow_when_the_picture_will_be_scaled_and_the_cells_stay():
    data = png(3840, 2160)
    plain = grid.crop_and_overlay(data, None, "grid")
    large = grid.crop_and_overlay(data, None, "grid", view_side=1920)
    assert large[1:] == plain[1:]  # width, height, grid, origin: monitor pixels
    assert large[3] == {"cols": 26, "rows": 15, "cell_w": 148, "cell_h": 148}
    assert large[0] != plain[0]

    def label_pixels(out: bytes) -> int:
        """Pixels of the first cell, away from its lines, that are not the screen's colour."""
        cell = _open(out).convert("RGB").crop((1, 1, 74, 40))
        return sum(n for n, colour in cell.getcolors(10_000) if colour != (30, 90, 160))
    assert label_pixels(large[0]) > label_pixels(plain[0]) * 2
