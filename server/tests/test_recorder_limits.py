# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The limits of the recorder: canvas budget, screen / tile / queue / recording size, disk reserve, stopping.

Most tests drive the Recorder with a stand-in ffmpeg (a shell script that copies stdin into the output file), so the written
bytes can be read back exactly. Limits are lowered by parameter or monkeypatch: nothing here allocates a large canvas."""
from __future__ import annotations

import collections
import io
import json
import os
import random
import shutil
import subprocess
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("PIL")

from PIL import Image  # noqa: E402

from it_support import frames  # noqa: E402
from it_support import grid  # noqa: E402
from it_support import recorder as R  # noqa: E402
from it_support.recorder import CanvasBudget, Recorder, RecorderError  # noqa: E402
from fake_daemon import jpeg, png  # noqa: E402

REPO = Path(__file__).resolve().parents[2]
W, H = 640, 360
PIXELS = W * H
COPY = 'for a; do out=$a; done\nexec cat > "$out"'  # the output path is ffmpeg's last argument
DEAF = "exec sleep 600"  # never reads its stdin: a writer blocks once the pipe is full


def until(pred, timeout: float = 30.0) -> None:
    end = time.monotonic() + timeout
    while not pred():
        if time.monotonic() > end:
            raise AssertionError("condition not reached")
        time.sleep(0.01)


def tile(w=W, h=H, *, sw=W, sh=H, monitor=0, x=0, y=0, color=(200, 40, 40), data: bytes | None = None) -> frames.Tile:
    return frames.Tile(3, monitor, 1, x, y, w, h, sw, sh, data if data is not None else jpeg(w, h, color))


def noise(w: int, h: int) -> bytes:
    buf = io.BytesIO()
    Image.frombytes("RGB", (w, h), random.Random(1).randbytes(w * h * 3)).save(buf, "JPEG", quality=90)
    return buf.getvalue()


def written_frames(path: Path) -> list[bytes]:
    """The pictures of a stand-in recording: JPEGs back to back."""
    data = path.read_bytes()
    if not data:
        return []
    parts = data.split(b"\xff\xd9\xff\xd8")
    return [(b"\xff\xd8" if i else b"") + p + (b"\xff\xd9" if i < len(parts) - 1 else b"") for i, p in enumerate(parts)]


def size_of(data: bytes) -> tuple[int, int]:
    img = Image.open(io.BytesIO(data))
    img.load()
    return img.size


@pytest.fixture()
def script(tmp_path):
    def make(body: str = COPY) -> str:
        p = tmp_path / f"ffmpeg-{len(list(tmp_path.glob('ffmpeg-*')))}"
        p.write_text("#!/bin/sh\n" + body + "\n")
        p.chmod(0o755)
        return str(p)
    return make


@pytest.fixture()
def make_rec(tmp_path, script):
    made: list[Recorder] = []

    def make(*, start: bool = True, body: str = COPY, **kw) -> Recorder:
        kw.setdefault("interval", 0.05)
        kw.setdefault("keepalive", 0.05)
        kw.setdefault("min_free_mb", 1)
        kw.setdefault("ffmpeg", script(body))
        rec = Recorder(tmp_path / f"r{len(made)}.mkv", **kw)
        made.append(rec)
        if start:
            rec.start(0)
        return rec

    yield make
    for rec in made:
        rec.stop(timeout=5.0)


def test_the_fixed_limits():
    assert R.MPIXEL == 1_000_000
    assert (R.MONITOR_MAX_PIXELS, R.QUICK_MONITOR_MAX_PIXELS, R.PC_MAX_PIXELS) == (40_000_000, 24_000_000, 80_000_000)
    assert (R.TILE_MAX_BYTES, R.TILE_MAX_PIXELS, R.QUEUE_BYTES) == (4 * 1024 * 1024, 2_097_152, 64 * 1024 * 1024)
    assert (R.ITEM_OVERHEAD, R.LARGE_RECORDING, R.RESERVE_FACTOR, R.MAX_DIM) == (512, 1 << 30, 10, 16384)
    assert R.RESERVE_EXTRA_MB == 2048
    assert R.DRAIN_S < 10.0  # shorter than stop()'s wait for the thread


# ---------------------------------------------------------------- the canvas budget

def test_budget_per_pc_and_total_and_a_refused_adjust_changes_nothing():
    b = CanvasBudget(100, per_pc=60)
    assert b.adjust("a", 0, 50) and (b.used(), b.used("a"), b.used("b")) == (50, 50, 0)
    assert not b.fits("a", 0, 20) and b.fits("a", 0, 10)  # per PC
    assert b.fits("b", 0, 50) and not b.fits("b", 0, 51)  # total
    assert b.used() == 50  # fits() reserves nothing
    assert not b.adjust("a", 0, 20) and b.used("a") == 50
    assert b.adjust("b", 0, 50)
    assert not b.adjust("a", 50, 51) and (b.used(), b.used("a")) == (100, 50)
    assert b.adjust("a", 50, 40) and b.used() == 90  # smaller always succeeds
    assert b.adjust("a", 40, 0) and b.adjust("b", 50, 0) and b.used() == 0 and b.used("a") == 0


def test_budget_replacing_a_canvas_counts_it_once():
    b = CanvasBudget(60, per_pc=60)
    assert b.adjust("a", 0, 50)
    assert b.fits("a", 50, 60) and b.adjust("a", 50, 60) and b.used() == 60


def test_budget_default_per_pc_limit():
    b = CanvasBudget(3 * R.PC_MAX_PIXELS)
    assert b.adjust("a", 0, R.PC_MAX_PIXELS)
    assert not b.adjust("a", 0, 1) and b.adjust("b", 0, 1)


def test_budget_from_many_threads_ends_at_zero():
    b = CanvasBudget(1000, per_pc=500)
    over: list[int] = []

    def work(n: int) -> None:
        pc = f"pc{n % 3}"
        held = 0
        for i in range(500):
            need = (i * 37 + n * 11) % 400
            if b.adjust(pc, held, need):
                held = need
            if b.used() > 1000 or b.used(pc) > 500:
                over.append(b.used())
        b.adjust(pc, held, 0)

    threads = [threading.Thread(target=work, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    assert not over and b.used() == 0


# ---------------------------------------------------------------- screen size

def test_a_screen_over_the_cap_is_refused_before_anything_is_allocated():
    b = CanvasBudget(10 * PIXELS)
    rec = Recorder(Path("/nonexistent/a.mkv"), budget=b, max_pixels=PIXELS)
    rec._apply(Image, ("tile", tile(16, 16, sw=W + 2, sh=H)))
    assert rec.failed == "screen_too_large" and rec._canvas is None and b.used() == 0


def test_a_screen_exactly_at_the_cap_is_accepted():
    b = CanvasBudget(10 * PIXELS)
    rec = Recorder(Path("/nonexistent/a.mkv"), budget=b, max_pixels=PIXELS)
    rec._apply(Image, ("tile", tile(16, 16)))
    assert rec.failed is None and rec._canvas.size == (W, H) and b.used() == PIXELS


@pytest.mark.parametrize("cap,screen", [(None, (8000, 5001)), (R.QUICK_MONITOR_MAX_PIXELS, (6000, 4001))])
def test_the_real_caps_refuse_without_allocating(cap, screen):
    rec = Recorder(Path("/nonexistent/a.mkv"), **({} if cap is None else {"max_pixels": cap}))
    rec._apply(Image, ("tile", tile(16, 16, sw=screen[0], sh=screen[1])))
    assert rec.failed == "screen_too_large" and rec._canvas is None


def test_only_jpeg_tiles_are_painted():
    rec = Recorder(Path("/nonexistent/a.mkv"))
    rec._apply(Image, ("tile", tile(64, 64, data=png(64, 64))))
    assert rec.failed is None and rec._canvas is None


# ---------------------------------------------------------------- budget inside the recorder

def test_a_recorder_that_does_not_fit_gets_relay_busy_and_the_first_one_goes_on(make_rec):
    b = CanvasBudget(PIXELS)
    first = make_rec(budget=b, pc="pc-a")
    first.feed(tile())
    until(lambda: first.frames_written >= 1)
    second = make_rec(budget=b, pc="pc-b")
    second.feed(tile())
    until(lambda: second.failed is not None)
    assert second.failed == "relay_busy" and b.used("pc-b") == 0 and b.used() == PIXELS
    with pytest.raises(RecorderError):
        second.feed(tile())
    n = first.frames_written
    until(lambda: first.frames_written >= n + 2)
    assert first.failed is None


def test_the_per_pc_limit_stops_only_that_pc(make_rec):
    b = CanvasBudget(10 * PIXELS, per_pc=PIXELS)
    first = make_rec(budget=b, pc="pc-a")
    first.feed(tile())
    until(lambda: b.used("pc-a") == PIXELS)
    second, third = make_rec(budget=b, pc="pc-a"), make_rec(budget=b, pc="pc-b")
    second.feed(tile())
    third.feed(tile())
    until(lambda: second.failed == "relay_busy" and b.used("pc-b") == PIXELS)
    assert first.failed is None and third.failed is None


def test_stop_releases_the_budget(make_rec):
    b = CanvasBudget(10 * PIXELS)
    rec = make_rec(budget=b)
    rec.feed(tile())
    until(lambda: b.used() == PIXELS)
    rec.stop()
    assert b.used() == 0 and rec.failed is None and rec.backlog() == 0


def test_signal_stop_alone_releases_the_budget(make_rec):
    b = CanvasBudget(10 * PIXELS)
    rec = make_rec(budget=b)
    rec.feed(tile())
    until(lambda: b.used() == PIXELS)
    rec.signal_stop()
    rec.signal_stop()
    until(lambda: b.used() == 0)
    assert rec.failed is None


def test_a_monitor_switch_releases_the_budget_until_the_next_tile(make_rec):
    b = CanvasBudget(10 * PIXELS)
    rec = make_rec(budget=b)
    rec.feed(tile())
    until(lambda: b.used() == PIXELS)
    rec.set_monitor(1)
    until(lambda: b.used() == 0)
    assert rec.snapshot() is None and rec.failed is None
    rec.feed(tile(sw=800, sh=600, monitor=1))
    until(lambda: b.used() == 800 * 600)


def test_a_resize_replaces_the_reservation_and_stop_releases_it(make_rec):
    b = CanvasBudget(800 * 600)  # room for the new canvas only: the old one must be gone first
    rec = make_rec(budget=b)
    rec.feed(tile())
    until(lambda: rec.frames_written >= 1)
    rec.feed(tile(sw=800, sh=600))
    until(lambda: b.used() == 800 * 600)
    rec.feed(tile(16, 16, sw=320, sh=180))
    until(lambda: b.used() == PIXELS)  # never less than the size of the written frames
    assert rec.failed is None
    rec.stop()
    assert b.used() == 0


def test_an_exception_in_the_worker_releases_the_budget(make_rec):
    b = CanvasBudget(10 * PIXELS)
    broken = threading.Event()

    def dims(index: int):
        if broken.is_set():
            raise ValueError("boom")
        return W, H

    rec = make_rec(budget=b, monitor_dims=dims)
    rec.feed(tile())
    until(lambda: b.used() == PIXELS)
    broken.set()
    rec.feed(tile())
    until(lambda: b.used() == 0 and not rec._thread.is_alive())
    assert rec.failed == "recorder_error_ValueError" and rec.backlog() == 0


def test_a_failed_recorder_gives_memory_back_without_stop(make_rec):
    b = CanvasBudget(10 * PIXELS)
    rec = make_rec(budget=b, max_pixels=PIXELS)
    rec.feed(tile())
    until(lambda: b.used() == PIXELS)
    rec.feed(tile(sw=800, sh=600))
    until(lambda: b.used() == 0 and not rec._thread.is_alive())
    assert rec.failed == "screen_too_large" and rec._canvas is None and rec.backlog() == 0


def test_fits_is_advisory_and_counts_its_own_canvas_as_replaced(make_rec):
    b = CanvasBudget(PIXELS)
    rec = make_rec(budget=b)
    assert rec.fits(W, H) and not rec.fits(800, 600)
    rec.feed(tile())
    until(lambda: rec.snapshot() is not None)
    assert rec.fits(W, H) and not rec.fits(800, 600)
    assert b.used() == PIXELS


# ---------------------------------------------------------------- tile and queue size

def test_a_tile_over_the_byte_limit_is_refused_by_feed():
    rec = Recorder(Path("/nonexistent/a.mkv"))
    rec.feed(tile(data=bytes(R.TILE_MAX_BYTES)))  # exactly the limit is queued
    with pytest.raises(RecorderError):
        rec.feed(tile(data=bytes(R.TILE_MAX_BYTES + 1)))
    assert rec.failed == "recorder_tile_too_large" and rec.backlog() == R.TILE_MAX_BYTES + 512


def test_a_full_width_strip_is_accepted_and_one_line_more_is_not():
    strip = Recorder(Path("/nonexistent/a.mkv"))
    strip._apply(Image, ("tile", tile(16384, 128, sw=16384, sh=200)))
    assert strip.failed is None and strip._canvas.size == (16384, 200)
    over = Recorder(Path("/nonexistent/b.mkv"))
    over._apply(Image, ("tile", tile(16384, 129, sw=16384, sh=200)))
    assert over.failed == "recorder_tile_too_large" and over._canvas is None


def test_the_tile_pixel_limit_is_read_from_the_picture_not_the_header(monkeypatch):
    monkeypatch.setattr(R, "TILE_MAX_PIXELS", 64 * 64)
    rec = Recorder(Path("/nonexistent/a.mkv"))
    rec._apply(Image, ("tile", tile(64, 64, data=jpeg(65, 64, (1, 2, 3)))))  # the header says 64x64
    assert rec.failed == "recorder_tile_too_large" and rec._canvas is None


def test_feed_over_the_queue_limit_fails_closed(monkeypatch):
    t = tile(8, 8)
    cost = len(t.jpeg) + 512
    monkeypatch.setattr(R, "QUEUE_BYTES", 3 * cost)
    rec = Recorder(Path("/nonexistent/a.mkv"))  # no worker: nothing is consumed
    for _ in range(3):
        rec.feed(t)
    assert rec.backlog() == 3 * cost and rec.pending() == 3 and rec.failed is None
    with pytest.raises(RecorderError):
        rec.feed(t)
    assert rec.failed == "recorder_overflow" and rec.backlog() == 3 * cost


def test_set_monitor_over_the_queue_limit_returns_and_fails_the_recording(monkeypatch):
    monkeypatch.setattr(R, "QUEUE_BYTES", 1024)
    rec = Recorder(Path("/nonexistent/a.mkv"))
    rec.set_monitor(1)
    rec.set_monitor(0)
    assert rec.failed is None and rec.backlog() == 1024
    rec.set_monitor(1)  # does not raise and does not wait
    assert rec.failed == "recorder_overflow" and rec.pending() == 2
    rec.set_monitor(0)
    assert rec.pending() == 2
    with pytest.raises(RecorderError):
        rec.feed(tile(8, 8))


def test_queued_bytes_return_to_zero_after_stop(make_rec):
    rec = make_rec()
    for _ in range(50):
        rec.feed(tile(8, 8))
    rec.set_monitor(1)
    rec.stop()
    assert rec.backlog() == 0 and rec.pending() == 0 and rec.failed is None


# ---------------------------------------------------------------- recording size and disk

def test_the_recording_stops_at_the_limit(make_rec):
    limit = 40_000
    rec = make_rec(max_bytes=limit)
    rec.feed(tile())
    until(lambda: rec.failed is not None)
    assert rec.failed == "recording_limit"
    with pytest.raises(RecorderError):
        rec.feed(tile())
    rec.stop()
    assert rec.failed == "recording_limit"
    pictures = written_frames(rec.path)
    assert 0 < rec.bytes_written <= limit and rec.path.stat().st_size == rec.bytes_written
    assert len(pictures) == rec.frames_written >= 2 and all(size_of(p) == (W, H) for p in pictures)
    assert rec.bytes_written + len(pictures[-1]) > limit and rec.frame_bytes > 0  # equal frames: one more did not fit


def test_a_frame_over_the_limit_is_not_written_at_all(make_rec):
    rec = make_rec(max_bytes=10)
    rec.feed(tile())
    until(lambda: rec.failed is not None)
    rec.stop()
    assert rec.failed == "recording_limit" and rec.bytes_written == 0 and rec.frames_written == 0
    assert rec.path.read_bytes() == b""


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="ffmpeg/ffprobe not installed")
def test_the_file_of_a_recording_that_reached_its_limit_plays(make_rec):
    limit = 40_000
    rec = make_rec(ffmpeg="ffmpeg", max_bytes=limit)
    rec.feed(tile())
    until(lambda: rec.failed is not None)
    rec.stop()
    assert rec.failed == "recording_limit" and rec.bytes_written <= limit
    assert rec.path.stat().st_size <= limit + 4096  # plus the container's own bytes
    out = subprocess.run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0", "-show_entries",
                          "stream=codec_name,width,height,nb_read_frames", "-of", "json", str(rec.path)],
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    s = json.loads(out.stdout)["streams"][0]
    assert s["codec_name"] == "mjpeg" and (s["width"], s["height"]) == (W, H) and int(s["nb_read_frames"]) >= 1


def _low_disk(monkeypatch, free: int) -> None:
    usage = collections.namedtuple("u", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: usage(1 << 40, (1 << 40) - free, free))


def test_the_disk_reserve_ends_a_large_recording(make_rec, monkeypatch):
    _low_disk(monkeypatch, 100 << 20)
    monkeypatch.setattr(R, "LARGE_RECORDING", 5_000)
    rec = make_rec(reserve_free_mb=1000)
    rec.feed(tile())
    until(lambda: rec.failed is not None)
    assert rec.failed == "disk_reserve" and rec.bytes_written > 5_000


def test_the_disk_reserve_leaves_a_small_recording_alone(make_rec, monkeypatch):
    _low_disk(monkeypatch, 100 << 20)
    rec = make_rec(reserve_free_mb=1000)
    rec.feed(tile())
    until(lambda: rec.frames_written >= 5 or rec.failed is not None)
    assert rec.failed is None


@pytest.mark.parametrize("min_free_mb, expected", [(1, 10), (200, 2000), (227, 2270), (228, 2276), (10240, 12288)])
def test_the_reserve_is_ten_times_min_free_capped_at_an_extra(min_free_mb, expected):
    assert R.reserve_mb(min_free_mb) == expected


def test_a_large_min_free_mb_ends_a_large_recording_only_below_its_capped_reserve(make_rec, monkeypatch):
    _low_disk(monkeypatch, 20 << 30)
    rec = make_rec(min_free_mb=10240 // 4, reserve_free_mb=R.reserve_mb(10240))
    rec.bytes_written = R.LARGE_RECORDING + 1  # set before the first tile: the worker has written nothing yet
    rec.feed(tile())
    until(lambda: rec.frames_written >= 5 or rec.failed is not None)
    assert rec.failed is None
    _low_disk(monkeypatch, 11 << 30)
    until(lambda: rec.failed is not None)
    assert rec.failed == "disk_reserve"


@pytest.mark.parametrize("why", ["ffmpeg_exited", "disk_full"])
def test_a_long_interval_does_not_delay_the_health_checks(make_rec, monkeypatch, why):
    rec = make_rec(interval=3600.0, keepalive=3600.0)
    if why == "ffmpeg_exited":
        rec._proc.kill()
    else:
        _low_disk(monkeypatch, 0)
    until(lambda: rec.failed is not None, 10)
    assert rec.failed == why


# ---------------------------------------------------------------- tick, interval, encoding

def test_a_slow_tick_does_not_starve_the_queue(make_rec, monkeypatch):
    real = R._encode_jpeg
    encodes: list[int] = []

    def slow(*a, **k):
        encodes.append(1)
        time.sleep(0.25)  # longer than the interval
        return real(*a, **k)

    monkeypatch.setattr(R, "_encode_jpeg", slow)
    rec = make_rec(interval=0.2, keepalive=600.0)
    rec.feed(tile())
    until(lambda: encodes)
    for _ in range(300):  # one item per tick would take more than a minute
        rec.feed(tile(8, 8))
    until(lambda: rec.backlog() == 0, 30)
    assert rec.failed is None


def test_set_interval_is_read_by_the_running_worker(make_rec):
    b = CanvasBudget(10 * PIXELS)
    rec = make_rec(budget=b, interval=3600.0, keepalive=0.05)
    rec.feed(tile())
    until(lambda: b.used() == PIXELS)
    assert rec.frames_written == 0
    rec.set_interval(0.05)
    until(lambda: rec.frames_written >= 2)


def test_encode_writes_one_whole_jpeg_and_reuses_the_spool():
    with R._open_spool() as spool:
        big = R._encode_jpeg(Image.open(io.BytesIO(noise(128, 128))).convert("RGB"), spool, 70)
        small = R._encode_jpeg(Image.new("RGB", (16, 16)), spool, 70)
        assert small < big and os.fstat(spool.fileno()).st_size == small
        data = os.pread(spool.fileno(), small, 0)
        assert data[:3] == b"\xff\xd8\xff" and data[-2:] == b"\xff\xd9" and size_of(data) == (16, 16)


@pytest.mark.parametrize("written", [b"", b"\xff\xd8\xff\xe0 cut off"])
def test_encode_refuses_a_short_frame(written):
    class Short:
        def save(self, fh, *a, **k):
            fh.write(written)

    with R._open_spool() as spool, pytest.raises(OSError):
        R._encode_jpeg(Short(), spool, 70)


def test_a_short_frame_fails_the_recording(make_rec, monkeypatch):
    t = tile()
    monkeypatch.setattr(Image.Image, "save", lambda self, fp, *a, **k: fp.write(b"\xff\xd8\xff\xe0 cut off"))
    rec = make_rec()
    rec.feed(t)
    until(lambda: rec.failed is not None)
    assert rec.failed == "recorder_encode_failed"
    rec.stop()
    assert rec.bytes_written == 0 and rec.path.read_bytes() == b""


@pytest.mark.parametrize("how", ["absent", "refused"])
def test_the_spool_works_without_memfd(make_rec, monkeypatch, how):
    if how == "absent":
        monkeypatch.delattr(os, "memfd_create", raising=False)
    else:
        def refuse(*a, **k):
            raise OSError("not permitted")
        monkeypatch.setattr(os, "memfd_create", refuse, raising=False)
    rec = make_rec()
    rec.feed(tile())
    until(lambda: rec.frames_written >= 2 or rec.failed is not None)
    rec.stop()
    assert rec.failed is None
    assert all(size_of(p) == (W, H) for p in written_frames(rec.path))


def test_snapshots_beside_the_ticks_are_whole_pictures(make_rec):
    rec = make_rec(interval=0.01, keepalive=0.01)
    rec.feed(tile(data=noise(W, H)))
    until(lambda: rec.frames_written >= 1)
    bad: list[object] = []

    def shoot() -> None:
        try:
            for _ in range(20):
                data, w, h = rec.snapshot()
                if (w, h) != (W, H) or size_of(data) != (W, H):
                    bad.append((w, h))
        except Exception as exc:  # noqa: BLE001 — reported by the test below
            bad.append(repr(exc))

    n = rec.frames_written
    threads = [threading.Thread(target=shoot) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(120)
    until(lambda: rec.frames_written > n)
    rec.stop()
    assert not bad and rec.failed is None
    assert all(size_of(p) == (W, H) for p in written_frames(rec.path))


# ---------------------------------------------------------------- start and stop

def test_start_without_a_spool_starts_no_ffmpeg(make_rec, monkeypatch):
    def refuse():
        raise OSError("no room")

    monkeypatch.setattr(R, "_open_spool", refuse)
    rec = make_rec(start=False)
    with pytest.raises(RecorderError):
        rec.start(0)
    assert rec._proc is None


def test_start_without_a_thread_kills_ffmpeg(make_rec, monkeypatch):
    def refuse(self):
        raise RuntimeError("can't start new thread")

    started: list[subprocess.Popen] = []
    real = subprocess.Popen

    def kept(*a, **k):
        started.append(real(*a, **k))
        return started[-1]

    rec = make_rec(start=False, body=DEAF)
    with monkeypatch.context() as m:
        m.setattr(subprocess, "Popen", kept)
        m.setattr(threading.Thread, "start", refuse)
        with pytest.raises(RecorderError):
            rec.start(0)
    assert len(started) == 1 and started[0].poll() is not None
    assert rec._proc is None


def test_stop_drains_the_queue_for_a_bounded_time(make_rec, monkeypatch):
    monkeypatch.setattr(R, "DRAIN_S", 0.3)
    b = CanvasBudget(10 * PIXELS)

    def slow_dims(index: int):
        time.sleep(0.05)
        return W, H

    rec = make_rec(budget=b, monitor_dims=slow_dims)
    rec.feed(tile())
    until(lambda: b.used() == PIXELS)
    for _ in range(1000):  # 50 s of work
        rec.feed(tile(8, 8))
    t0 = time.monotonic()
    rec.stop()
    assert time.monotonic() - t0 < 9.0
    assert not rec._thread.is_alive() and rec.failed is None and rec.frames_written >= 1
    assert rec.backlog() == 0 and b.used() == 0


def test_stop_of_a_stuck_worker_kills_ffmpeg_and_returns(make_rec, monkeypatch):
    real = R._encode_jpeg
    encoded = threading.Event()

    def noted(*a, **k):
        n = real(*a, **k)
        encoded.set()
        return n

    monkeypatch.setattr(R, "_encode_jpeg", noted)
    b = CanvasBudget(10 * PIXELS)
    rec = make_rec(budget=b, body=DEAF)
    rec.feed(tile(data=noise(W, H)))  # its frame is larger than a pipe buffer
    assert encoded.wait(30)
    stopper = threading.Thread(target=rec.stop, kwargs={"timeout": 1.0}, daemon=True)
    stopper.start()
    stopper.join(60)
    returned = not stopper.is_alive()
    if not returned:
        rec._proc.kill()
    assert returned
    assert rec.failed == "recorder_stuck" and rec._proc.poll() is not None
    until(lambda: not rec._thread.is_alive())
    assert b.used() == 0 and rec.frames_written == 0


# ---------------------------------------------------------------- pictures made by the agent's encoders

@pytest.mark.skipif(subprocess.run(["which", "go"], capture_output=True).returncode != 0, reason="go missing")
def test_pictures_of_the_go_encoders_pass_the_format_checks(tmp_path):
    env = dict(os.environ, IT_SUPPORT_TEST_PICTURE_DIR=str(tmp_path))
    r = subprocess.run(["go", "test", "-count=1", "-v", "-run", "TestPictureFormats", "./helper/"],
                       cwd=REPO / "daemon", env=env, capture_output=True, text=True, timeout=500)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "--- PASS: TestPictureFormats" in r.stdout
    delta, strip, shot = ((tmp_path / n).read_bytes() for n in ("tile.jpg", "strip.jpg", "screen.png"))
    assert frames.is_jpeg(delta) and frames.is_jpeg(strip) and not frames.is_jpeg(shot)
    rec = Recorder(tmp_path / "x.mkv")
    rec._apply(Image, ("tile", tile(W, 128, data=strip)))
    rec._apply(Image, ("tile", tile(64, 64, x=64, y=192, data=delta)))
    assert rec.failed is None and rec._canvas.size == (W, H)
    assert rec._canvas.getpixel((10, 10)) != (0, 0, 0) and rec._canvas.getpixel((96, 224)) != (0, 0, 0)
    _out, w, h, _grid, _origin = grid.crop_and_overlay(shot, None, "none", limit=(W, H))
    assert (w, h) == (W, H)
