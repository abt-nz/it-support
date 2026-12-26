# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The free space of the disks the relay writes to (journal, storage, recordings, database and transfers) and the steps below which the owner is
told (capacity.py makes the notices). MB is 1024*1024 bytes, as in the recorder.

`os.stat` and `shutil.disk_usage` may hang (a network disk that stopped answering), so `DiskWatch` calls them in a daemon thread of its own, never
on the event loop and never in the default executor; a hung one holds up neither the relay nor its shutdown."""
from __future__ import annotations

import os
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .recorder import reserve_mb

MB = 1024 * 1024


@dataclass(frozen=True)
class Disk:
    """One disk at one measurement. ``roles``: what the relay keeps on it, sorted: "data", "journal", "recordings", "storage"."""
    roles: tuple[str, ...]  # sorted role ids
    free: int  # bytes
    total: int  # bytes


def steps(roles: tuple[str, ...], total: int, min_free_mb: int) -> tuple[int, int]:
    """(low, full) in bytes for a disk of ``total`` bytes: free space strictly below a step reaches it. A disk with recordings or storage: twice
    the recorder's reserve and `min_free_mb`; one with only the journal and the database: no more than 10 % and 5 % of its size.
    (0, 0), never reached: `min_free_mb` is 0 or less."""
    if min_free_mb <= 0:
        return 0, 0
    low, full = 2 * reserve_mb(min_free_mb) * MB, min_free_mb * MB
    if "recordings" in roles or "storage" in roles:
        return low, full
    return min(low, total // 10), min(full, total // 20)


def _existing(path: Path) -> tuple[Path, int]:
    """``path`` or, while it is not made yet, its nearest existing parent, and the device that one is on."""
    while True:
        try:
            return path, os.stat(path).st_dev
        except FileNotFoundError:
            if path.parent == path:
                raise
            path = path.parent


def measure(dirs: dict[str, Path]) -> tuple[list[Disk], frozenset[str]]:
    """``dirs``: role id -> directory. -> (the disks, sorted by roles; the roles that could not be measured). Creates nothing. Blocks."""
    found: dict[int, tuple[list[str], Any]] = {}  # st_dev -> (roles, usage); the device number only groups within this measurement
    failed: set[str] = set()
    for role, path in dirs.items():
        try:
            where, device = _existing(Path(path))
            if device not in found:
                found[device] = ([], shutil.disk_usage(where))
        except OSError:
            failed.add(role)
            continue
        found[device][0].append(role)
    disks = [Disk(tuple(sorted(roles)), usage.free, usage.total) for roles, usage in found.values()]
    return sorted(disks, key=lambda d: d.roles), frozenset(failed)


class DiskWatch:
    """The last measurement of the disks of ``dirs``, made again every ``every_s`` in a daemon thread; one older than ``max_age_s``, counted
    from its start, is not given out. Safe between that thread and the event loop."""

    def __init__(self, dirs: dict[str, Path], log: Any, *, every_s: float = 60.0, max_age_s: float = 180.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.dirs = dict(dirs)
        self.log = log
        self.every_s = every_s
        self.max_age_s = max_age_s
        self.clock = clock
        self._lock = threading.Lock()  # what both threads touch; never held while measuring
        self._measuring = False
        self._started: float | None = None  # the start of the newest measurement
        self._disks: list[Disk] = []
        self._at: float | None = None  # the start of the measurement that gave _disks
        self._stale_logged = False
        self._failed: frozenset[str] = frozenset()  # the measuring thread's alone

    def poll(self) -> None:
        """Start a measurement when one is due and none is running. Never blocks."""
        with self._lock:
            now = self.clock()
            if self._measuring or (self._started is not None and now - self._started < self.every_s):
                return
            self._measuring, self._started = True, now
        try:
            threading.Thread(target=self._run, args=(now,), name="support-disk-space", daemon=True).start()
        except RuntimeError:  # no thread to be had: the next due poll tries again
            with self._lock:
                self._measuring = False
            raise

    def latest(self) -> list[Disk]:
        """The disks of the last measurement; [] when there is none or it is too old (a log line when that begins)."""
        with self._lock:
            # without any result yet, a first measurement that does not end counts from its start
            since = self._at if self._at is not None else self._started if self._measuring else None
            age = 0.0 if since is None else self.clock() - since
            if age <= self.max_age_s:
                if self._at is None:
                    return []
                self._stale_logged = False
                return list(self._disks)
            first, self._stale_logged = not self._stale_logged, True
        if first:
            self.log.warning("no measurement of the disk space for %.0f s: no disk notices until one ends in time", age)
        return []

    def _run(self, started: float) -> None:
        result: list[Disk] | None = None
        try:
            disks, failed = measure(self.dirs)
            self._log_changes(failed)
            result = disks
        except Exception:  # noqa: BLE001 — the next one is tried all the same
            self.log.exception("the measurement of the disk space failed")
        finally:
            with self._lock:
                if result is not None:
                    self._disks, self._at = result, started
                self._measuring = False

    def _log_changes(self, failed: frozenset[str]) -> None:
        """A line when a directory stops or starts being measurable, none while that stays as it is."""
        for role in sorted(failed - self._failed):
            self.log.warning("the disk space of the %s directory (%s) cannot be measured: no disk notice for it", role, self.dirs.get(role))
        for role in sorted(self._failed - failed):
            self.log.warning("the disk space of the %s directory (%s) is measured again", role, self.dirs.get(role))
        self._failed = failed
