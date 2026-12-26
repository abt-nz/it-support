# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Screen recorder. A composited canvas (Pillow) fed with SCREEN_TILE JPEGs; every ``interval`` seconds, when the
canvas changed (or ``keepalive`` passed), it is JPEG-encoded and piped to ``ffmpeg -f image2pipe -c:v copy`` into a
Matroska/MJPEG file. Everything heavy runs in ONE worker thread so the event loop never decodes. The canvas also
serves late-joining viewers (snapshot).

Fail closed: any write/ffmpeg/disk problem or a limit (canvas pixels, queued bytes, recording size) sets ``failed``; the
session manager ends the session when it sees it.

Threading contract:

- event loop (never blocks): ``feed``, ``set_monitor``, ``backlog``, ``fits``, ``set_interval``, ``signal_stop``, reading
  ``failed`` / ``bytes_written`` / ``frame_bytes``;
- worker: the canvas, ``CanvasBudget.adjust`` (nothing else calls it), the limits, encoding, writes to ffmpeg;
- ``asyncio.to_thread``: ``snapshot``, ``stop``.

``_lock`` protects the canvas and every ``save``/``resize`` of it (Pillow keeps the save options on the image)."""
from __future__ import annotations

import io
import os
import queue
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import BinaryIO, Callable

from .frames import Tile

MPIXEL = 1_000_000
MONITOR_MAX_PIXELS = 40 * MPIXEL
QUICK_MONITOR_MAX_PIXELS = 24 * MPIXEL
PC_MAX_PIXELS = 80 * MPIXEL
TILE_MAX_BYTES = 4 * 1024 * 1024
TILE_MAX_PIXELS = 2_097_152  # a 16384 px wide strip of 128 lines
QUEUE_BYTES = 64 * 1024 * 1024  # queued payload, per recorder
ITEM_OVERHEAD = 512  # counted per queued item on top of its payload
DRAIN_S = 2.0  # how long the queue is still applied after signal_stop
HEALTH_S = 0.5  # how often a dead ffmpeg and a short disk are looked for, however far apart the frames are
LARGE_RECORDING = 1 << 30  # the disk reserve ends only recordings over this
RESERVE_FACTOR = 10  # the disk reserve is this many times min_free_mb ...
RESERVE_EXTRA_MB = 2048  # ... but at most this much above it, so that a large min_free_mb does not exceed the disk
MAX_DIM = 16384  # canvas side cap even when the monitor size is unknown
_BUDGET_PIXELS = 512 * MPIXEL  # of a recorder made without a shared budget
_PIPE_CHUNK = 256 * 1024


class RecorderError(RuntimeError):
    pass


def ffmpeg_available(binary: str) -> bool:
    return shutil.which(binary) is not None


def reserve_mb(min_free_mb: int) -> int:
    """The free space (MB) below which recordings over LARGE_RECORDING end."""
    return min(RESERVE_FACTOR * min_free_mb, min_free_mb + RESERVE_EXTRA_MB)


class CanvasBudget:
    """The canvas pixels of all recorders, in total and per PC. Thread-safe; nothing waits for room."""

    def __init__(self, total: int, per_pc: int = PC_MAX_PIXELS) -> None:
        self._total, self._per_pc = total, per_pc
        self._lock = threading.Lock()
        self._used = 0
        self._by_pc: dict[str, int] = {}

    def _fits(self, pc: str, held: int, need: int) -> bool:
        more = need - held
        return more <= 0 or (self._used + more <= self._total and self._by_pc.get(pc, 0) + more <= self._per_pc)

    def adjust(self, pc: str, held: int, need: int) -> bool:
        """Change a reservation from ``held`` to ``need`` pixels in one step. False changes nothing; shrinking always succeeds.
        One step, so that replacing a canvas never counts it twice and never leaves a window with nothing reserved."""
        with self._lock:
            if not self._fits(pc, held, need):
                return False
            self._used += need - held
            mine = self._by_pc.get(pc, 0) + need - held
            if mine > 0:
                self._by_pc[pc] = mine
            else:
                self._by_pc.pop(pc, None)
            return True

    def fits(self, pc: str, held: int, need: int) -> bool:
        """What ``adjust`` would answer now, without changing anything (advisory)."""
        with self._lock:
            return self._fits(pc, held, need)

    def used(self, pc: str | None = None) -> int:
        with self._lock:
            return self._used if pc is None else self._by_pc.get(pc, 0)


def _open_spool() -> BinaryIO:
    """A real file descriptor to encode into: Pillow releases the GIL for the whole encode only then."""
    if hasattr(os, "memfd_create"):
        try:
            return os.fdopen(os.memfd_create("it-support-frame", os.MFD_CLOEXEC), "w+b", buffering=0)
        except OSError:
            pass
    return tempfile.TemporaryFile(buffering=0)


def _encode_jpeg(img, spool: BinaryIO, quality: int) -> int:
    """Encode ``img`` into ``spool`` (replacing its content) and return the size."""
    spool.seek(0)
    spool.truncate(0)
    img.save(spool, "JPEG", quality=quality)
    size = os.fstat(spool.fileno()).st_size
    # Pillow ignores a short write to a descriptor: check that the end-of-image marker is there
    if size < 4 or os.pread(spool.fileno(), 2, size - 2) != b"\xff\xd9":
        raise OSError("short frame")
    return size


def _cost(item: tuple) -> int:
    return ITEM_OVERHEAD + (len(item[1].jpeg) if item[0] == "tile" else 0)


class Recorder:
    def __init__(self, path: Path, *, ffmpeg: str = "ffmpeg", interval: float = 0.5, keepalive: float = 2.0,
                 quality: int = 70, min_free_mb: int = 50,
                 monitor_dims: Callable[[int], tuple[int, int] | None] | None = None,
                 pc: str = "", budget: CanvasBudget | None = None, max_pixels: int = MONITOR_MAX_PIXELS,
                 max_bytes: int = 16 << 30, reserve_free_mb: int = 0) -> None:
        self.path = Path(path)
        # (monitor index) -> (w, h) from the daemon's hello; a tile claiming a bigger screen fails the recording closed
        self._monitor_dims = monitor_dims
        self._ffmpeg, self._interval, self._keepalive, self._quality = ffmpeg, interval, keepalive, quality
        self._min_free = min_free_mb * 1024 * 1024
        self._reserve_free = reserve_free_mb * 1024 * 1024
        self._pc, self._max_pixels, self._max_bytes = pc, max_pixels, max_bytes
        self._budget = budget if budget is not None else CanvasBudget(_BUDGET_PIXELS)
        self._reserved = 0  # pixels held in the budget; only the worker writes it
        self._q: "queue.Queue[tuple]" = queue.Queue()  # bounded in bytes by _put
        self._q_bytes = 0
        self._q_lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._drain_until = 0.0
        self._lock = threading.Lock()  # canvas
        self._canvas = None
        self._frame_size: tuple[int, int] | None = None
        self._spool: BinaryIO | None = None  # the worker's encode buffer, reused
        self._monitor = 0
        self._dirty = False
        self._last_write = 0.0
        self.failed: str | None = None
        self.frames_written = 0
        self.tiles_seen = 0
        self.bytes_written = 0  # bytes handed to ffmpeg
        self.frame_bytes = 0  # running average size of a written frame

    # -- lifecycle
    def start(self, monitor: int = 0) -> None:
        self._monitor = monitor
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._spool = _open_spool()
            self._proc = subprocess.Popen(
                [self._ffmpeg, "-nostdin", "-loglevel", "error", "-y", "-use_wallclock_as_timestamps", "1",
                 # probesize/analyzeduration: do not wait for seconds of input before creating the file; flush_packets: a
                 # killed ffmpeg (relay crash) leaves a readable file, only the tail is lost
                 "-probesize", "32", "-analyzeduration", "0", "-f", "image2pipe", "-c:v", "mjpeg", "-i", "-",
                 "-c:v", "copy", "-flush_packets", "1", str(self.path)],
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except OSError as exc:
            self._close_spool()
            raise RecorderError(f"recorder cannot start ({exc.__class__.__name__})") from None
        self._thread = threading.Thread(target=self._run, name="support-recorder", daemon=True)
        try:
            self._thread.start()
        except RuntimeError as exc:  # no thread left: do not leave ffmpeg running
            self._thread = None
            proc, self._proc = self._proc, None
            proc.kill()
            try:
                proc.stdin.close()  # type: ignore[union-attr]
            except (OSError, ValueError):
                pass
            proc.wait(5)
            self._close_spool()
            raise RecorderError(f"recorder cannot start ({exc.__class__.__name__})") from None

    def set_monitor(self, monitor: int) -> None:
        """Never blocks and never raises; a full queue fails the recording."""
        if not self.failed:
            self._put(("monitor", monitor))

    def feed(self, tile: Tile) -> None:
        """Called from the event loop; never blocks. A tile or a queue over the limit, or an earlier failure, raises RecorderError."""
        if self.failed:
            raise RecorderError(self.failed)
        if len(tile.jpeg) > TILE_MAX_BYTES:
            self._fail("recorder_tile_too_large")
            raise RecorderError(self.failed)
        if not self._put(("tile", tile)):
            raise RecorderError(self.failed)

    def pending(self) -> int:
        return self._q.qsize()

    def backlog(self) -> int:
        """Queued bytes not yet applied to the canvas."""
        return self._q_bytes

    def fits(self, w: int, h: int) -> bool:
        """Whether a ``w`` x ``h`` canvas would fit the budget now (advisory: the worker decides)."""
        frame = self._frame_size
        return self._budget.fits(self._pc, self._reserved, max(w * h, frame[0] * frame[1] if frame else 0))

    def set_interval(self, seconds: float) -> None:
        self._interval = seconds

    def signal_stop(self) -> None:
        """Tell the worker to finish: it applies what is queued for at most DRAIN_S. Does not wait."""
        if not self._stop.is_set():
            self._drain_until = time.monotonic() + DRAIN_S
            self._stop.set()

    def snapshot(self) -> tuple[bytes, int, int] | None:
        """JPEG of the current canvas for a late-joining viewer, or None before the first tile. One at a time, no canvas copy."""
        with self._lock:
            if self._canvas is None:
                return None
            w, h = self._canvas.size
            with _open_spool() as spool:
                _encode_jpeg(self._canvas, spool, 70)
                spool.seek(0)
                return spool.read(), w, h

    def stop(self, timeout: float = 10.0) -> None:
        """Finalize the file (idempotent): flush the last frame, close ffmpeg's stdin, wait for it."""
        self.signal_stop()
        proc = self._proc
        stuck = False
        if self._thread is not None:
            self._thread.join(timeout)
            if self._thread.is_alive():
                self._fail("recorder_stuck")
                # kill BEFORE closing stdin: a worker blocked in write() holds the pipe's lock and close() would wait for it forever
                if proc is not None:
                    proc.kill()
                self._thread.join(2)
                stuck = self._thread.is_alive()
        if proc is None:
            return
        if not stuck:
            try:
                if proc.stdin and not proc.stdin.closed:
                    proc.stdin.close()
            except (OSError, ValueError):
                pass
        try:
            proc.wait(timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(5)
        if proc.returncode not in (0, None) and self.frames_written and not self.failed:
            self.failed = f"ffmpeg_exit_{proc.returncode}"

    # -- queue
    def _fail(self, code: str) -> None:
        self.failed = self.failed or code

    def _put(self, item: tuple) -> bool:
        cost = _cost(item)
        with self._q_lock:
            if self._q_bytes + cost > QUEUE_BYTES:
                self._fail("recorder_overflow")
                return False
            self._q_bytes += cost
            self._q.put(item)
        return True

    def _done(self, item: tuple) -> None:
        """Give an item's bytes back, after it was applied."""
        with self._q_lock:
            self._q_bytes -= _cost(item)

    # -- worker
    def _run(self) -> None:
        try:
            from PIL import Image  # local: keeps import of this module cheap in tests that fake the recorder

            last = checked = time.monotonic()
            while not self._stop.is_set() and not self.failed:
                try:
                    item = self._q.get(timeout=0.1)
                except queue.Empty:
                    item = None
                if item is not None:
                    try:
                        self._apply(Image, item)
                    finally:
                        self._done(item)
                if not self.failed and time.monotonic() - checked >= HEALTH_S:
                    self._check_health()
                    checked = time.monotonic()
                if not self.failed and time.monotonic() - last >= self._interval:
                    self._tick(final=False)
                    last = time.monotonic()  # planned from the END of the tick: a slow one does not starve the queue
            while not self.failed and time.monotonic() < self._drain_until:  # what the loop fed before stop()
                try:
                    item = self._q.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._apply(Image, item)
                finally:
                    self._done(item)
            if not self.failed:
                self._tick(final=True)  # one last frame
        except Exception as exc:  # noqa: BLE001 — any failure here must fail the session closed
            self._fail(f"recorder_error_{exc.__class__.__name__}")
        finally:
            self._release()

    def _release(self) -> None:
        """The worker is done (also after a failure): memory and budget go back at once, not at stop()."""
        with self._lock:
            self._canvas = None
        self._budget.adjust(self._pc, self._reserved, 0)
        self._reserved = 0
        with self._q_lock:
            while True:
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    break
            self._q_bytes = 0
        self._close_spool()

    def _close_spool(self) -> None:
        spool, self._spool = self._spool, None
        if spool is not None:
            try:
                spool.close()
            except OSError:
                pass

    def _apply(self, Image, item: tuple) -> None:  # noqa: N803
        if item[0] == "monitor":
            with self._lock:
                self._canvas = None
            self._dirty = False
            self._budget.adjust(self._pc, self._reserved, 0)
            self._reserved = 0
            self._monitor = item[1]
            return
        tile: Tile = item[1]
        if tile.monitor != self._monitor:
            return
        self.tiles_seen += 1
        # the screen size is the PC's claim: check it before anything is allocated, fail closed, do not clamp
        dims = self._monitor_dims(tile.monitor) if self._monitor_dims else None
        if tile.screen_w < 1 or tile.screen_h < 1 or (dims and (tile.screen_w > dims[0] or tile.screen_h > dims[1])):
            self._fail("recorder_bad_screen_size")
            return
        if tile.screen_w * tile.screen_h > self._max_pixels:
            self._fail("screen_too_large")
            return
        if tile.screen_w > MAX_DIM or tile.screen_h > MAX_DIM:
            self._fail("recorder_bad_screen_size")
            return
        try:
            img = Image.open(io.BytesIO(tile.jpeg), formats=("JPEG",))  # lazy header read
            if img.width * img.height > TILE_MAX_PIXELS:
                self._fail("recorder_tile_too_large")
                return
            if img.width > tile.screen_w or img.height > tile.screen_h:
                return
            img = img.convert("RGB")
        except Image.DecompressionBombError:  # Pillow's own refusal of a huge header
            self._fail("recorder_tile_too_large")
            return
        except Exception:  # noqa: BLE001 — a corrupt tile is skipped, not fatal
            return
        if not self._ensure_canvas(tile.screen_w, tile.screen_h):
            return
        with self._lock:
            self._canvas.paste(img, (tile.x, tile.y))
            self._dirty = True

    def _ensure_canvas(self, w: int, h: int) -> bool:
        """A canvas of this size, within the budget. The larger of canvas and frame size is reserved (a resized frame is a copy)."""
        if self._canvas is not None and self._canvas.size == (w, h):
            return True
        with self._lock:
            self._canvas = None  # drop the old one first
        frame = self._frame_size
        need = max(w * h, frame[0] * frame[1] if frame else 0)
        if not self._budget.adjust(self._pc, self._reserved, need):
            self._fail("relay_busy")
            return False
        self._reserved = need
        from PIL import Image

        canvas = Image.new("RGB", (w, h))
        with self._lock:
            self._canvas = canvas
        return True

    def _check_health(self, final: bool = False) -> bool:
        """ffmpeg is alive and the disk has room. False: nothing more is to be written."""
        proc = self._proc
        if proc is None or proc.poll() is not None:
            if not final:
                self._fail("ffmpeg_exited")
            return False
        try:
            free = shutil.disk_usage(self.path.parent).free
        except OSError:
            return True
        if free < self._min_free:
            self._fail("disk_full")
            return False
        if free < self._reserve_free and self.bytes_written > LARGE_RECORDING:
            self._fail("disk_reserve")
            return False
        return True

    def _tick(self, final: bool = False) -> None:
        if not self._check_health(final):
            return
        proc = self._proc
        if self._canvas is None:
            return
        now = time.monotonic()
        if not (self._dirty or final or now - self._last_write >= self._keepalive):
            return
        try:
            if self._spool is None:
                self._spool = _open_spool()
            resized = None
            with self._lock:
                self._dirty = False
                if self._frame_size is None:
                    self._frame_size = self._canvas.size
                if self._canvas.size == self._frame_size:
                    size = _encode_jpeg(self._canvas, self._spool, self._quality)
                else:
                    from PIL import Image
                    resized = self._canvas.resize(self._frame_size, Image.BILINEAR)
            if resized is not None:
                size = _encode_jpeg(resized, self._spool, self._quality)
        except Exception:  # noqa: BLE001
            self._fail("recorder_encode_failed")
            return
        # counted: the bytes handed to ffmpeg. The Matroska overhead (tens of bytes per frame) is not.
        if self.bytes_written + size > self._max_bytes:
            if not final:
                self._fail("recording_limit")
            return
        try:
            # copied through user space on purpose: sendfile/splice may leave the pipe referring to pages the next frame overwrites
            fd, off = self._spool.fileno(), 0
            while off < size:
                chunk = os.pread(fd, min(_PIPE_CHUNK, size - off), off)
                if not chunk:
                    raise OSError("short frame")
                proc.stdin.write(chunk)  # type: ignore[union-attr]
                off += len(chunk)
            proc.stdin.flush()  # type: ignore[union-attr]
        except (OSError, ValueError):
            self._fail("recorder_write_failed")
            return
        self.bytes_written += size
        self.frame_bytes = (7 * self.frame_bytes + size) // 8
        self._last_write = now
        self.frames_written += 1
