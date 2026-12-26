# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The notices about a disk that is short of space: the steps, what is measured and on which thread, `disk_low` and `disk_full` (audit line and
webhook), the `notice` of `support_list_pcs`, and a store that cannot keep the time of a notice.

No test depends on the free space of the machine: either `disk_space.measure` or what it calls is replaced, or only its shape is looked at."""
from __future__ import annotations

import asyncio
import collections
import errno
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from conftest import run
from it_support import capacity, disk_space
from it_support.disk_space import Disk, DiskWatch
from test_capacity_notices import HIGH, age, audits, calls, fields, listing, notes, quiet, state
from test_gateway_pools import gok
from test_jobs import until
from test_pools_admin import make, put_pool
from test_relay_places import close, connect, fleet

MB = 1 << 20
GB = 1 << 30
LOW, FULL = "disk_low", "disk_full"
ROLES = ("data", "journal", "recordings", "storage")
KEY = "+".join(ROLES)
FIELDS = {"roles", "free_mb", "total_mb", "threshold_mb", "min_free_mb"}
SHORT = "The relay is short of disk space: new sessions may fail."
REFUSED = "new recorded sessions are refused"
Usage = collections.namedtuple("Usage", "total used free")


def disk(free_mb: int, total_mb: int = 100_000, roles: tuple[str, ...] = ROLES) -> Disk:
    return Disk(roles=roles, free=free_mb * MB, total=total_mb * MB)


class Shown:
    """Stands in for `Capacity.disks`: the test says what was measured."""

    def __init__(self) -> None:
        self.disks: list[Disk] = []
        self.polls = 0

    def poll(self) -> None:
        self.polls += 1

    def latest(self) -> list[Disk]:
        return list(self.disks)


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def relay(env_factory, monkeypatch, **settings):
    """A relay with min_free_mb 200 (steps of a disk with recordings or storage: 4000 and 200 MB) that measures nothing: `env.disks` says."""
    monkeypatch.setattr(disk_space, "measure", lambda dirs: ([], frozenset()))
    env = make(env_factory, **{"enroll_per_min": 1000, "min_free_mb": 200, **settings})
    env.disks = env.relay.capacity.disks = Shown()
    return env


async def check(env, times: int = 3) -> None:
    async def go() -> None:
        for _ in range(times):
            env.relay.capacity.check_disks()
    await env.on_relay_loop(go)
    await quiet(env)


def made(env, caplog, event: str) -> tuple[int, int]:
    """(audit lines, delivery attempts) of the event."""
    return len(audits(caplog, event)), len(calls(env, event))


def wait_for(pred, poll=lambda: None) -> None:
    """Until another thread has done it; ``poll`` is called while it has not."""
    end = time.monotonic() + 30
    while not pred():
        assert time.monotonic() < end, "condition not reached"
        poll()
        time.sleep(0.01)


# ------------------------------------------------------------------ the steps

@pytest.mark.parametrize("roles", [("recordings",), ("storage",), ("data", "storage"), ("journal", "recordings"), ROLES])
@pytest.mark.parametrize("total", [GB, 8 * GB], ids=["1GB", "8GB"])
@pytest.mark.parametrize("min_free_mb, low_mb, full_mb", [(200, 4000, 200), (10240, 24576, 10240), (0, 0, 0)])
def test_the_steps_of_a_disk_with_recordings_or_storage_follow_min_free_mb(roles, total, min_free_mb, low_mb, full_mb):
    assert disk_space.steps(roles, total, min_free_mb) == (low_mb * MB, full_mb * MB)


@pytest.mark.parametrize("roles", [("data",), ("journal",), ("data", "journal")])
@pytest.mark.parametrize("total, min_free_mb, low, full", [
    (GB, 200, GB // 10, GB // 20),
    (8 * GB, 200, 8 * GB // 10, 200 * MB),
    (1024 * GB, 200, 4000 * MB, 200 * MB),
    (GB, 10240, GB // 10, GB // 20),
    (8 * GB, 10240, 8 * GB // 10, 8 * GB // 20),
])
def test_the_steps_of_a_disk_without_them_are_capped_by_its_size(roles, total, min_free_mb, low, full):
    got_low, got_full = disk_space.steps(roles, total, min_free_mb)
    assert got_low == pytest.approx(low, abs=1) and got_full == pytest.approx(full, abs=1)


@pytest.mark.parametrize("roles", [("data",), ("journal",), ("recordings",), ("storage",), ROLES])
@pytest.mark.parametrize("total", [GB, 8 * GB, 1024 * GB])
def test_the_full_step_is_always_below_the_low_one(roles, total):
    for min_free_mb in (1, 10, 200, 227, 228, 2048, 10240, 10 ** 9):
        low, full = disk_space.steps(roles, total, min_free_mb)
        assert 0 < full < low, min_free_mb


@pytest.mark.parametrize("roles", [("data",), ("journal",), ROLES])
def test_min_free_mb_0_has_no_steps(roles):
    assert disk_space.steps(roles, 8 * GB, 0) == (0, 0)


# ------------------------------------------------------------------ what is measured

def some_dirs(root: Path) -> dict[str, Path]:
    storage = root / "storage"
    dirs = {"data": root / "data", "journal": storage / "support" / "journal", "recordings": storage / "support" / "recordings",
            "storage": storage}
    for path in dirs.values():
        path.mkdir(parents=True, exist_ok=True)
    return dirs


def fake_devices(monkeypatch, devices: dict[Path, int], usage: dict[int, tuple[int, int]], stat_fails=(), usage_fails=()) -> None:
    """`os.stat` puts each directory on the device of its longest prefix in ``devices``; `shutil.disk_usage` answers ``usage`` (device ->
    (total, free)). A directory in ``stat_fails`` or ``usage_fails`` answers that call with an I/O error."""
    real_stat = os.stat
    real_usage = shutil.disk_usage
    roots = {os.path.abspath(path): dev for path, dev in devices.items()}

    def name(path) -> str:
        return os.path.abspath(os.fsdecode(path))

    def device(p: str) -> int | None:
        found = [r for r in roots if p == r or p.startswith(r + os.sep)]
        return roots[max(found, key=len)] if found else None

    def stat(path, *args, **kwargs):
        if isinstance(path, int):
            return real_stat(path, *args, **kwargs)
        p = name(path)
        if p in {name(f) for f in stat_fails}:
            raise OSError(errno.EIO, "I/O error")
        st = real_stat(path, *args, **kwargs)
        dev = device(p)
        if dev is None:
            return st
        return os.stat_result((st.st_mode, st.st_ino, dev, st.st_nlink, st.st_uid, st.st_gid, st.st_size, st.st_atime, st.st_mtime, st.st_ctime))

    def disk_usage(path):
        p = name(path)
        if p in {name(f) for f in usage_fails}:
            raise OSError(errno.EIO, "I/O error")
        real_stat(path)  # a missing directory raises, as with the real one
        dev = device(p)
        if dev is None:
            return real_usage(path)
        total, free = usage[dev]
        return Usage(total, total - free, free)

    monkeypatch.setattr(disk_space.os, "stat", stat)
    monkeypatch.setattr(disk_space.shutil, "disk_usage", disk_usage)


def test_directories_on_one_disk_give_one_disk(tmp_path, monkeypatch):
    dirs = some_dirs(tmp_path)
    fake_devices(monkeypatch, {tmp_path: 1}, {1: (1000 * MB, 300 * MB)})
    assert disk_space.measure(dirs) == ([Disk(ROLES, 300 * MB, 1000 * MB)], frozenset())


def test_directories_on_two_devices_give_two_disks(tmp_path, monkeypatch):
    dirs = some_dirs(tmp_path)
    fake_devices(monkeypatch, {tmp_path: 1, dirs["recordings"]: 2}, {1: (1000 * MB, 300 * MB), 2: (5000 * MB, 40 * MB)})
    disks, failed = disk_space.measure(dirs)
    assert disks == [Disk(("data", "journal", "storage"), 300 * MB, 1000 * MB), Disk(("recordings",), 40 * MB, 5000 * MB)]
    assert not failed


def test_a_missing_directory_measures_its_nearest_parent_and_is_not_created(tmp_path, monkeypatch):
    mount = tmp_path / "mount"
    mount.mkdir()
    fake_devices(monkeypatch, {tmp_path: 1, mount: 3}, {1: (1000 * MB, 300 * MB), 3: (2000 * MB, 70 * MB)})
    assert disk_space.measure({"data": mount / "a" / "b"}) == ([Disk(("data",), 70 * MB, 2000 * MB)], frozenset())
    assert not (mount / "a").exists()


@pytest.mark.parametrize("call", ["stat", "disk_usage"])
def test_a_directory_that_cannot_be_measured_does_not_stop_the_others(tmp_path, monkeypatch, call):
    dirs = some_dirs(tmp_path)
    broken = [dirs["recordings"]]
    fake_devices(monkeypatch, {tmp_path: 1, dirs["recordings"]: 2}, {1: (1000 * MB, 300 * MB), 2: (5000 * MB, 40 * MB)},
                 stat_fails=broken if call == "stat" else (), usage_fails=broken if call == "disk_usage" else ())
    disks, failed = disk_space.measure(dirs)
    assert disks == [Disk(("data", "journal", "storage"), 300 * MB, 1000 * MB)] and failed == {"recordings"}


def test_the_real_measurement_of_the_test_directories(tmp_path):
    dirs = some_dirs(tmp_path)
    dirs["data"] = tmp_path / "not" / "there"
    disks, failed = disk_space.measure(dirs)
    (only,) = disks
    assert only.roles == ROLES and 0 <= only.free <= only.total and only.total > 0 and not failed
    assert not (tmp_path / "not").exists()


# ------------------------------------------------------------------ the watch

class Measure:
    """Stands in for `disk_space.measure`: counts its calls, can be held, and answers one disk whose free space is the number of the call."""

    def __init__(self, monkeypatch) -> None:
        self.calls = 0
        self.threads: list[threading.Thread] = []
        self.failed: frozenset[str] = frozenset()
        self.entered = threading.Event()
        self.go = threading.Event()
        self.go.set()
        monkeypatch.setattr(disk_space, "measure", self)

    def __call__(self, dirs):
        self.calls += 1
        n = self.calls
        self.threads.append(threading.current_thread())
        self.entered.set()
        assert self.go.wait(30)
        return [Disk(("storage",), n, 1000)], self.failed


def watch(caplog, clock: Clock) -> DiskWatch:
    log = logging.getLogger("test.disk_watch")
    caplog.set_level(logging.INFO, logger=log.name)
    return DiskWatch({"storage": Path("storage")}, log, every_s=60.0, max_age_s=180.0, clock=clock)


def said(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "test.disk_watch" and r.levelno >= logging.INFO]


def number(w: DiskWatch) -> list[int]:
    return [d.free for d in w.latest()]


def test_poll_does_not_block_and_one_measurement_runs_at_a_time(monkeypatch, caplog):
    measure, clock = Measure(monkeypatch), Clock()
    measure.go.clear()
    w = watch(caplog, clock)
    try:
        assert w.latest() == []
        w.poll()
        assert measure.entered.wait(10)
        thread = measure.threads[0]
        assert thread is not threading.current_thread() and thread.daemon  # a hung one does not hold up the relay's stop
        for _ in range(3):
            clock.t += 100
            w.poll()
        time.sleep(0.2)  # time for a second thread to show, if one had been started
        assert measure.calls == 1 and w.latest() == []
    finally:
        measure.go.set()
    wait_for(lambda: number(w) == [2], w.poll)  # the next one starts when the hung one is over


def test_a_measurement_is_due_once_in_every_s(monkeypatch, caplog):
    measure, clock = Measure(monkeypatch), Clock()
    w = watch(caplog, clock)
    w.poll()
    wait_for(lambda: number(w) == [1])
    clock.t += 59
    w.poll()
    w.poll()
    time.sleep(0.2)
    assert measure.calls == 1
    clock.t += 2
    wait_for(lambda: number(w) == [2], w.poll)
    assert measure.calls == 2


def test_an_old_result_is_ignored_and_logged_once_and_its_age_counts_from_the_start(monkeypatch, caplog):
    measure, clock = Measure(monkeypatch), Clock()
    w = watch(caplog, clock)
    w.poll()
    wait_for(lambda: number(w) == [1])
    clock.t = 1180.0
    assert number(w) == [1] and not said(caplog)
    clock.t = 1181.0
    assert [w.latest() for _ in range(3)] == [[], [], []]
    assert len(said(caplog)) == 1
    measure.go.clear()
    try:
        wait_for(lambda: measure.calls == 2, w.poll)  # started at 1181
        assert w.latest() == [] and len(said(caplog)) == 1
        clock.t = 1320.0  # it took long
    finally:
        measure.go.set()
    wait_for(lambda: number(w) == [2])
    clock.t = 1181.0 + 181
    assert w.latest() == [] and w.latest() == []
    assert len(said(caplog)) == 2  # another episode


def test_a_directory_that_cannot_be_measured_is_logged_when_that_changes(monkeypatch, caplog):
    measure, clock = Measure(monkeypatch), Clock()
    w = watch(caplog, clock)

    def measured(n: int, failed: set[str]) -> None:
        measure.failed = frozenset(failed)
        clock.t += 61
        wait_for(lambda: number(w) == [n], w.poll)

    measured(1, {"recordings"})
    wait_for(lambda: said(caplog))
    measured(2, {"recordings"})
    measured(3, {"recordings"})
    assert len(said(caplog)) == 1
    measured(4, set())
    measured(5, set())
    after = len(said(caplog))
    assert after in (1, 2)  # with or without a line that it can be measured again
    measured(6, {"recordings"})
    wait_for(lambda: len(said(caplog)) == after + 1)


def test_the_watchdog_checks_the_disks_of_the_settings(env_factory, monkeypatch):
    seen: list[dict] = []

    def measure(dirs):
        seen.append(dict(dirs))
        return [disk(137)], frozenset()

    monkeypatch.setattr(disk_space, "measure", measure)
    env = make(env_factory, min_free_mb=200)

    async def go():
        await until(lambda: state(env, f"{FULL}:{KEY}").get("sent_at"))
        await quiet(env)
        assert len(notes(env, FULL)) == 1 and not calls(env, LOW)
        st = env.settings
        assert seen[0] == {"data": st.data_dir, "journal": st.journal_root, "recordings": st.recordings_root, "storage": st.storage_dir}
    run(go())


def test_the_disks_are_measured_off_the_loop(env_factory, monkeypatch):
    threads: list[threading.Thread] = []

    def disk_usage(path):
        threads.append(threading.current_thread())
        return Usage(1 << 40, 0, 1 << 40)

    monkeypatch.setattr(shutil, "disk_usage", disk_usage)
    env = make(env_factory, min_free_mb=200)

    async def go():
        await until(lambda: threads)
        await check(env)
        await listing(env)
        assert all(t is not env.thread and t.daemon and not t.name.startswith("asyncio_") for t in threads)
    run(go())


def test_a_check_of_the_disks_polls_and_never_raises(env_factory, monkeypatch):
    env = relay(env_factory, monkeypatch)

    class Broken:
        def poll(self) -> None:
            raise RuntimeError("no thread")

        def latest(self) -> list[Disk]:
            raise RuntimeError("no result")

    async def go():
        await check(env, times=1)
        assert env.disks.polls >= 1
        env.relay.capacity.disks = Broken()
        await check(env)
    run(go())


# ------------------------------------------------------------------ disk_low and disk_full

@pytest.mark.parametrize("event, free, threshold", [(LOW, 3999, 4000), (FULL, 137, 200)])
def test_a_disk_short_of_space_gives_one_notice_a_day_to_the_owner(env_factory, monkeypatch, caplog, event, free, threshold):
    env = relay(env_factory, monkeypatch)
    put_pool(env, "alpha")
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        env.disks.disks = [disk(free)]
        await check(env)
        await check(env)
        assert made(env, caplog, event) == (1, 1)
        assert made(env, caplog, FULL if event == LOW else LOW) == (0, 0)
        (note,) = notes(env, event)
        assert note["agent_id"] is None and fields(note) == FIELDS
        expected = {"roles": list(ROLES), "free_mb": free, "total_mb": 100_000, "threshold_mb": threshold, "min_free_mb": 200}
        assert {name: note[name] for name in FIELDS} == expected
        (line,) = audits(caplog, event)
        assert {name: line[name] for name in FIELDS} == expected and not line.get("agent_id")
        text = note["text"].lower()
        assert all(role in text for role in ("journal", "storage", "recordings", "database and transfers"))
        assert "IT_SUPPORT_MIN_FREE_MB" in note["text"]
        assert str(env.tmp) not in json.dumps(env.notes) + json.dumps(audits(caplog, event))  # never a path
        assert state(env, f"{event}:{KEY}")["sent_at"]
        age(env, f"{event}:{KEY}")
        await check(env)
        await check(env)
        assert made(env, caplog, event) == (2, 2)
    run(go())


@pytest.mark.parametrize("roles, total, free, event", [
    (ROLES, 100_000, 4000, None),
    (ROLES, 100_000, 3999, LOW),
    (ROLES, 100_000, 200, LOW),
    (ROLES, 100_000, 199, FULL),
    (("data", "journal"), 1000, 100, None),
    (("data", "journal"), 1000, 99, LOW),
    (("data", "journal"), 1000, 50, LOW),
    (("data", "journal"), 1000, 49, FULL),
])
def test_a_step_is_reached_strictly_below_it(env_factory, monkeypatch, caplog, roles, total, free, event):
    env = relay(env_factory, monkeypatch)
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        env.disks.disks = [disk(free, total, roles)]
        await check(env)
        assert made(env, caplog, LOW) == ((1, 1) if event == LOW else (0, 0))
        assert made(env, caplog, FULL) == ((1, 1) if event == FULL else (0, 0))
    run(go())


def test_a_disk_that_goes_from_low_to_full_is_told_at_once(env_factory, monkeypatch, caplog):
    env = relay(env_factory, monkeypatch)
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        env.disks.disks = [disk(3999)]
        await check(env)
        assert made(env, caplog, LOW) == (1, 1) and made(env, caplog, FULL) == (0, 0)
        env.disks.disks = [disk(199)]
        await check(env)
        assert made(env, caplog, LOW) == (1, 1) and made(env, caplog, FULL) == (1, 1)
    run(go())


def test_after_disk_full_a_partial_clean_up_does_not_send_disk_low(env_factory, monkeypatch, caplog):
    env = relay(env_factory, monkeypatch)
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        env.disks.disks = [disk(137)]
        await check(env)
        assert made(env, caplog, FULL) == (1, 1) and made(env, caplog, LOW) == (0, 0)
        env.disks.disks = [disk(3999)]
        await check(env)
        await check(env)
        assert made(env, caplog, LOW) == (0, 0)
        age(env, f"{LOW}:{KEY}")  # the day that disk_full started for disk_low is over
        await check(env)
        assert made(env, caplog, LOW) == (1, 1) and made(env, caplog, FULL) == (1, 1)
    run(go())


def test_a_disk_full_that_was_not_delivered_still_starts_the_day_of_disk_low(env_factory, monkeypatch, caplog):
    env = relay(env_factory, monkeypatch)
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        env.hook_status = 500
        env.disks.disks = [disk(137)]
        await check(env)
        assert calls(env, FULL) and not notes(env, FULL)
        env.hook_status = 200
        env.disks.disks = [disk(3999)]
        await check(env)
        await check(env)
        assert made(env, caplog, LOW) == (0, 0)
    run(go())


def test_each_disk_has_its_own_notice_that_says_only_what_its_roles_mean(env_factory, monkeypatch, caplog):
    env = relay(env_factory, monkeypatch)
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        env.disks.disks = [disk(49, 1000, ("data", "journal")), disk(3999, roles=("recordings",))]
        await check(env)
        await check(env)
        assert made(env, caplog, LOW) == (1, 1) and made(env, caplog, FULL) == (1, 1)
        (low,), (full,) = notes(env, LOW), notes(env, FULL)
        assert (low["roles"], low["threshold_mb"]) == (["recordings"], 4000)
        assert (full["roles"], full["threshold_mb"], full["total_mb"]) == (["data", "journal"], 50, 1000)
        text = low["text"].lower()
        assert "2000" in text and "1 gib" in text and "recordings" in text
        assert "stall pictures" not in text and "journal" not in text and "database" not in text
        text = full["text"].lower()
        assert "database and transfers" in text and "journal" in text
        assert "stall pictures" not in text and "1 gib" not in text and "recorded sessions are refused" not in text
        assert state(env, f"{LOW}:recordings")["sent_at"] and state(env, f"{FULL}:data+journal")["sent_at"]
    run(go())


@pytest.mark.parametrize("roles", [("recordings",), ("storage",), ("data", "journal"), ("journal",), ("data",)], ids="+".join)
def test_the_texts_follow_the_roles_of_the_disk(env_factory, monkeypatch, roles):
    env = relay(env_factory, monkeypatch)

    async def go():
        low_free, full_free = (3999, 199) if {"recordings", "storage"} & set(roles) else (99, 49)
        total = 100_000 if {"recordings", "storage"} & set(roles) else 1000
        env.disks.disks = [disk(low_free, total, roles)]
        await check(env)
        env.disks.disks = [disk(full_free, total, roles)]
        await check(env)
        (low,), (full,) = notes(env, LOW), notes(env, FULL)
        low_text, full_text = low["text"].lower(), full["text"].lower()
        assert (REFUSED in full_text) == ("recordings" in roles)
        if "recordings" not in roles:
            assert "recorded sessions are refused" not in low_text and "1 gib" not in low_text
        else:
            assert "1 gib" in low_text and "2000" in low_text
        if "storage" in roles:
            assert "stall pictures" in low_text and "2000" in low_text
        else:
            assert "stall pictures" not in low_text
        assert ("journal" in low_text) == ("journal" in roles) and ("journal" in full_text) == ("journal" in roles)
        if {"recordings", "storage"} & set(roles):
            assert "IT_SUPPORT_MIN_FREE_MB" in low["text"] and "IT_SUPPORT_MIN_FREE_MB" in full["text"]
    run(go())


def test_min_free_mb_0_gives_no_disk_notice(env_factory, monkeypatch, caplog):
    env = relay(env_factory, monkeypatch, min_free_mb=0)
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        env.disks.disks = [disk(0), disk(0, 1000, ("data",))]
        await check(env)
        assert made(env, caplog, LOW) == (0, 0) and made(env, caplog, FULL) == (0, 0)
        assert "notice" not in await listing(env)
    run(go())


# ------------------------------------------------------------------ support_list_pcs

def test_the_list_notice_gives_the_owner_the_numbers_and_a_pool_only_that_a_disk_is_full(env_factory, monkeypatch):
    env = relay(env_factory, monkeypatch)
    put_pool(env, "alpha")

    async def go():
        assert "notice" not in await listing(env)
        env.disks.disks = [disk(3111)]
        assert "3111" in (await listing(env))["notice"]
        assert "notice" not in await gok(env, "alpha", "support_list_pcs")  # low is the owner's business
        env.disks.disks = [disk(137)]
        owner = (await listing(env))["notice"]
        assert "137" in owner and str(env.tmp) not in owner
        assert (await gok(env, "alpha", "support_list_pcs"))["notice"] == SHORT
        env.disks.disks = [disk(31, 1000, ("data", "journal")), disk(137, roles=("recordings", "storage"))]
        owner = (await listing(env))["notice"]
        assert "31" in owner and "137" in owner
        assert (await gok(env, "alpha", "support_list_pcs"))["notice"] == SHORT  # once, however many disks
        env.disks.disks = [disk(90_000)]
        assert "notice" not in await listing(env)
        assert "notice" not in await gok(env, "alpha", "support_list_pcs")
    run(go())


def test_the_disk_sentence_of_a_pool_comes_with_its_other_parts(env_factory, monkeypatch):
    env = relay(env_factory, monkeypatch, max_tunnels=1)
    put_pool(env, "alpha")

    async def go():
        (pc,) = await fleet(env, 1)
        await connect(pc)
        before = (await gok(env, "alpha", "support_list_pcs"))["notice"]
        assert "no free place" in before
        env.disks.disks = [disk(137)]
        both = (await gok(env, "alpha", "support_list_pcs"))["notice"]
        assert SHORT in both and both.replace(SHORT, "").strip() == before
        owner = (await listing(env))["notice"]
        assert "The relay is full" in owner and "137" in owner
        await close(pc)
    run(go())


def test_the_list_notice_ignores_an_old_measurement(env_factory, monkeypatch):
    env = relay(env_factory, monkeypatch)
    release = threading.Event()
    started: list[int] = []

    def measure(dirs):
        started.append(1)
        if len(started) > 1:
            release.wait(30)  # a disk that hangs
        return [disk(137)], frozenset()

    monkeypatch.setattr(disk_space, "measure", measure)
    clock = Clock()

    async def go():
        watched = env.relay.capacity.disks = DiskWatch({}, env.relay.log, clock=clock)
        try:
            await until(lambda: watched.latest())  # the watchdog polls it
            assert "137" in (await listing(env))["notice"]
            clock.t += 181
            assert "notice" not in await listing(env)
        finally:
            release.set()
    run(go())


# ------------------------------------------------------------------ a store that fails, a disk that is full

def break_store(env, monkeypatch, *names: str) -> None:
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")
    for name in names:
        monkeypatch.setattr(env.relay.store, name, broken)


def age_memory(env, key: str) -> None:
    """A day later, for this notice as the relay remembers it: the store cannot be written."""
    async def go() -> None:
        st = env.relay.capacity._notices[key]
        for name in ("audit_at", "sent_at"):
            if name in st:
                st[name] -= 86401
    asyncio.run_coroutine_threadsafe(go(), env.loop).result(30)


def warnings_since(caplog, start: int) -> list[str]:
    return [r.getMessage() for r in caplog.records[start:] if r.name == "support" and r.levelno >= logging.WARNING]


BROKEN = [("notice_mark",), ("notice_state",), ("notice_state", "notice_mark")]


@pytest.mark.parametrize("broken", BROKEN, ids="+".join)
def test_a_store_that_fails_neither_stops_nor_repeats_a_disk_notice(env_factory, monkeypatch, caplog, broken):
    env = relay(env_factory, monkeypatch)
    caplog.set_level(logging.INFO, logger="support.audit")
    break_store(env, monkeypatch, *broken)

    async def go():
        start = len(caplog.records)
        env.disks.disks = [disk(3999)]
        for _ in range(3):
            await check(env)
        assert made(env, caplog, LOW) == (1, 1) and len(notes(env, LOW)) == 1
        assert len(warnings_since(caplog, start)) == 1, warnings_since(caplog, start)
        age_memory(env, f"{LOW}:{KEY}")
        await check(env)
        await check(env)
        assert made(env, caplog, LOW) == (2, 2)
    run(go())


@pytest.mark.parametrize("broken", BROKEN, ids="+".join)
def test_a_store_that_fails_neither_stops_nor_repeats_the_notice_of_the_tunnels(env_factory, monkeypatch, caplog, broken):
    env = relay(env_factory, monkeypatch, max_tunnels=5)
    caplog.set_level(logging.INFO, logger="support.audit")
    break_store(env, monkeypatch, *broken)

    async def checks() -> None:
        async def go() -> None:
            for _ in range(5):
                env.relay.capacity.check()
        await env.on_relay_loop(go)
        await quiet(env)

    async def go():
        start = len(caplog.records)
        pcs = await fleet(env, 4)
        await connect(*pcs)
        await checks()
        await checks()
        assert made(env, caplog, HIGH) == (1, 1)
        assert len(warnings_since(caplog, start)) == 1, warnings_since(caplog, start)
        await close(*pcs)
    run(go())


def test_with_a_failing_store_a_failed_delivery_is_tried_again(env_factory, monkeypatch, caplog):
    monkeypatch.setattr(capacity, "NOTICE_FAILED_PAUSE_S", 0.0)
    env = relay(env_factory, monkeypatch)
    caplog.set_level(logging.INFO, logger="support.audit")
    break_store(env, monkeypatch, "notice_state", "notice_mark")

    async def go():
        env.hook_status = 500
        env.disks.disks = [disk(137)]
        await check(env)
        assert calls(env, FULL) and not notes(env, FULL)
        env.hook_status = 200
        await check(env)
        await check(env)
        assert len(notes(env, FULL)) == 1 and len(audits(caplog, FULL)) == 1
    run(go())


def test_the_store_is_read_only_for_a_notice_the_relay_does_not_remember(env_factory, monkeypatch, caplog):
    env = relay(env_factory, monkeypatch)
    caplog.set_level(logging.INFO, logger="support.audit")
    key = f"{LOW}:{KEY}"
    reads: list[str] = []
    real = env.relay.store.notice_state

    def counted(name):
        reads.append(name)
        return real(name)

    async def go():
        env.disks.disks = [disk(3999)]
        await check(env)
        assert made(env, caplog, LOW) == (1, 1)
        monkeypatch.setattr(env.relay.store, "notice_state", counted)
        await check(env)
        await check(env)
        assert not reads

        async def forget() -> None:  # as after a restart
            env.relay.capacity._notices.clear()
        await env.on_relay_loop(forget)
        await check(env)
        assert set(reads) == {key} and made(env, caplog, LOW) == (1, 1)  # the stored time still holds
    run(go())
