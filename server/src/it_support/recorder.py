# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Screen recorder. A composited canvas (Pillow) fed with SCREEN_TILE JPEGs; every ``interval`` seconds, when the
canvas changed (or ``keepalive`` passed), it is JPEG-encoded and piped to ``ffmpeg -f image2pipe -c:v copy`` into a
Matroska/MJPEG file. Everything heavy runs in ONE worker thread so the event loop never decodes. The canvas also
serves late-joining viewers (snapshot).

Fail closed: any write/ffmpeg/disk problem sets ``failed``; the session manager ends the session when it sees it."""
from __future__ import annotations

import io
import queue
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from .frames import Tile

QUEUE_MAX = 8000
MAX_DIM = 16384  # canvas side cap even when the monitor size is unknown


class RecorderError(RuntimeError):
    pass


def ffmpeg_available(binary: str) -> bool:
    return shutil.which(binary) is not None


class Recorder:
    def __init__(self, path: Path, *, ffmpeg: str = "ffmpeg", interval: float = 0.5, keepalive: float = 2.0,
                 quality: int = 70, min_free_mb: int = 50,
                 monitor_dims: Callable[[int], tuple[int, int] | None] | None = None) -> None:
        self.path = Path(path)
        # (monitor index) -> (w, h) from the daemon's hello; a tile claiming a bigger screen fails the recording closed
        self._monitor_dims = monitor_dims
        self._ffmpeg, self._interval, self._keepalive, self._quality = ffmpeg, interval, keepalive, quality
        self._min_free = min_free_mb * 1024 * 1024
        self._q: "queue.Queue[tuple]" = queue.Queue(maxsize=QUEUE_MAX)
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._lock = threading.Lock()  # canvas
        self._canvas = None
        self._frame_size: tuple[int, int] | None = None
        self._monitor = 0
        self._dirty = False
        self._last_write = 0.0
        self.failed: str | None = None
        self.frames_written = 0
        self.tiles_seen = 0

    # -- lifecycle
    def start(self, monitor: int = 0) -> None:
        self._monitor = monitor
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._proc = subprocess.Popen(
                [self._ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-use_wallclock_as_timestamps", "1",
                 # probesize/analyzeduration: do not wait for seconds of input before creating the file; flush_packets: a
                 # killed ffmpeg (relay crash) leaves a readable file, only the tail is lost
                 "-probesize", "32", "-analyzeduration", "0", "-f", "image2pipe", "-c:v", "mjpeg", "-i", "-",
                 "-c:v", "copy", "-flush_packets", "1", str(self.path)],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            raise RecorderError(f"recorder cannot start ({exc.__class__.__name__})") from None
        self._thread = threading.Thread(target=self._run, name="support-recorder", daemon=True)
        self._thread.start()

    def set_monitor(self, monitor: int) -> None:
        self._q.put(("monitor", monitor))

    def feed(self, tile: Tile) -> None:
        """Called from the event loop; never blocks. Overflow or an earlier failure raises RecorderError."""
        if self.failed:
            raise RecorderError(self.failed)
        try:
            self._q.put_nowait(("tile", tile))
        except queue.Full:
            self.failed = "recorder_overflow"
            raise RecorderError(self.failed) from None

    def pending(self) -> int:
        return self._q.qsize()

    def snapshot(self) -> tuple[bytes, int, int] | None:
        """JPEG of the current canvas for a late-joining viewer, or None before the first tile."""
        with self._lock:
            if self._canvas is None:
                return None
            img = self._canvas.copy()
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=70)
        return buf.getvalue(), img.width, img.height

    def stop(self, timeout: float = 10.0) -> None:
        """Finalize the file (idempotent): flush the last frame, close ffmpeg's stdin, wait for it."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout)
        proc = self._proc
        if proc is None:
            return
        try:
            if proc.stdin and not proc.stdin.closed:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(5)
        if proc.returncode not in (0, None) and self.frames_written and not self.failed:
            self.failed = f"ffmpeg_exit_{proc.returncode}"

    # -- worker
    def _run(self) -> None:
        from PIL import Image  # local: keeps import of this module cheap in tests that fake the recorder

        next_tick = time.monotonic() + self._interval
        try:
            while not self._stop.is_set():
                try:
                    item = self._q.get(timeout=0.1)
                except queue.Empty:
                    item = None
                if item is not None:
                    self._apply(Image, item)
                now = time.monotonic()
                if now >= next_tick:
                    next_tick = now + self._interval
                    self._tick(now, final=False)
            while True:  # drain what the loop fed before stop(), then one last frame
                try:
                    self._apply(Image, self._q.get_nowait())
                except queue.Empty:
                    break
            self._tick(time.monotonic(), final=True)
        except Exception as exc:  # noqa: BLE001 — any failure here must fail the session closed
            self.failed = self.failed or f"recorder_error_{exc.__class__.__name__}"

    def _apply(self, Image, item: tuple) -> None:  # noqa: N803
        kind = item[0]
        if kind == "monitor":
            with self._lock:
                self._monitor = item[1]
                self._canvas = None
            return
        tile: Tile = item[1]
        if tile.monitor != self._monitor:
            return
        self.tiles_seen += 1
        dims = self._monitor_dims(tile.monitor) if self._monitor_dims else None
        limit_w, limit_h = (min(dims[0], MAX_DIM), min(dims[1], MAX_DIM)) if dims else (MAX_DIM, MAX_DIM)
        if not (1 <= tile.screen_w <= limit_w and 1 <= tile.screen_h <= limit_h):
            # untrusted size from the PC: Image.new(65535x65535) would allocate ~12 GB. Fail closed, do not clamp.
            self.failed = self.failed or "recorder_bad_screen_size"
            return
        try:
            img = Image.open(io.BytesIO(tile.jpeg))  # lazy header read
            if img.width > tile.screen_w or img.height > tile.screen_h:
                return
            img = img.convert("RGB")
        except Exception:  # noqa: BLE001 — a corrupt tile is skipped, not fatal
            return
        with self._lock:
            if self._canvas is None or self._canvas.size != (tile.screen_w, tile.screen_h):
                self._canvas = Image.new("RGB", (max(tile.screen_w, 1), max(tile.screen_h, 1)))
            self._canvas.paste(img, (tile.x, tile.y))
            self._dirty = True

    def _tick(self, now: float, final: bool) -> None:
        proc = self._proc
        if proc is None or proc.poll() is not None:
            if not final:
                self.failed = "ffmpeg_exited"
            return
        try:
            if shutil.disk_usage(self.path.parent).free < self._min_free:
                self.failed = "disk_full"
                return
        except OSError:
            pass
        if self._canvas is None:
            return
        if not (self._dirty or final or now - self._last_write >= self._keepalive):
            return
        with self._lock:
            img = self._canvas.copy()
            self._dirty = False
        if self._frame_size is None:
            self._frame_size = img.size
        elif img.size != self._frame_size:
            from PIL import Image
            img = img.resize(self._frame_size, Image.BILINEAR)
        buf = io.BytesIO()
        img.save(buf, "JPEG", quality=self._quality)
        try:
            proc.stdin.write(buf.getvalue())  # type: ignore[union-attr]
            proc.stdin.flush()  # type: ignore[union-attr]
        except (OSError, ValueError):
            self.failed = "recorder_write_failed"
            return
        self._last_write = now
        self.frames_written += 1
