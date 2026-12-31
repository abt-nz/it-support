# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Uploaded files are deleted by their age (`storage.sweep_uploads`): the upload directories and nothing else, never through a
symlink, never a file that is being received."""
from __future__ import annotations

import logging
import os
import time
from pathlib import Path

import pytest

from conftest import OP_ALICE, Env, run
from it_support import file_links, storage
from test_file_links import HEX, answer, drop, link, send_rest, sql, started_upload, up, upload_dirs
from test_prelogin_raw import until

OLD = 23 * 3600 + 60
YOUNG = 23 * 3600 - 60
UPLOAD = f"upload-{HEX}"
NOT_ROOT = pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() == 0, reason="root opens any directory")


def aged(path: Path, seconds: float = OLD) -> Path:
    at = time.time() - seconds
    os.utime(path, (at, at), follow_symlinks=False)
    return path


def put_file(path: Path, seconds: float = OLD) -> Path:
    """A file of this age (its directory's time is set by the caller, after the last change in it)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    return aged(path, seconds)


def sweep(storage_dir: Path) -> tuple[int, int]:
    return storage.sweep_uploads(storage_dir, time.time() - file_links.UPLOAD_KEEP_S)


def slot(storage_dir: Path, agent: str = "", user: str = OP_ALICE) -> Path:
    base = storage_dir / "tmp" / user / "support"
    return base / f"agent={agent}" if agent else base


@pytest.mark.parametrize("agent", ["", "a"], ids=["bearer", "agent"])
def test_an_upload_older_than_23_hours_goes_with_its_directory(tmp_path, agent):
    old = put_file(slot(tmp_path, agent) / UPLOAD / "old.bin")
    young = put_file(slot(tmp_path, agent) / f"upload-{'b' * 32}" / "young.bin", YOUNG)
    aged(old.parent)
    aged(young.parent, YOUNG)
    assert sweep(tmp_path) == (1, 0)
    assert not old.parent.exists() and young.read_bytes() == b"x"
    assert slot(tmp_path, agent).is_dir()


def test_an_unfinished_part_goes_and_a_young_file_stays(tmp_path):
    part = put_file(slot(tmp_path) / UPLOAD / ".0123456789abcdef.part")
    mixed = slot(tmp_path) / f"upload-{'c' * 32}"
    gone, kept = put_file(mixed / "old.bin"), put_file(mixed / "young.bin", YOUNG)
    aged(part.parent)
    aged(mixed)
    assert sweep(tmp_path) == (2, 0)
    assert not part.parent.exists() and not gone.exists() and kept.exists()


def test_an_empty_directory_goes_only_when_it_is_old(tmp_path):
    old, young = slot(tmp_path) / UPLOAD, slot(tmp_path) / f"upload-{'d' * 32}"
    old.mkdir(parents=True)
    young.mkdir()
    aged(old)
    assert sweep(tmp_path) == (0, 0)
    assert not old.exists() and young.is_dir()


def test_nothing_else_is_deleted(tmp_path):
    user = f"tmp/{OP_ALICE}"
    kept = [put_file(tmp_path / p) for p in (
        f"{user}/support/s_{'0' * 20}/f", f"{user}/support/export/f", f"{user}/support/recordings/f", f"{user}/x.bin",
        f"{user}/support/x.bin", f"{user}/support/upload-{'e' * 32}",  # a file with the name of an upload directory
        f"inbox/{OP_ALICE}/x.bin", f"outbox/{OP_ALICE}/x.bin", f"outbox/{OP_ALICE}/support/{UPLOAD}/f", "support/journal/PC.log",
        f"support/{UPLOAD}/f", f"{UPLOAD}/f",
        f"{user}/support/upload-/f", f"{user}/support/upload-{HEX[:31]}/f", f"{user}/support/upload-{HEX.upper()}/f",
        f"{user}/support/{UPLOAD}x/f", f"{user}/{UPLOAD}/f", f"{user}/other/{UPLOAD}/f", f"{user}/support/s_1/{UPLOAD}/f",
        f"{user}/support/x=a/{UPLOAD}/f",
    )]
    for path in sorted(tmp_path.rglob("*"), key=lambda p: -len(p.parts)):
        aged(path)
    removed, _errors = sweep(tmp_path)
    assert removed == 0
    assert [str(p) for p in kept if not p.is_file()] == []


def test_no_symlink_is_followed(tmp_path):
    root, outside = tmp_path / "storage", tmp_path / "outside"
    targets = [put_file(outside / p) for p in ("dir/f", "file", f"support/{UPLOAD}/f", f"user/support/{UPLOAD}/f")]
    base = slot(root, user="u1")
    mixed = base / f"upload-{'b' * 32}"
    gone = put_file(mixed / "gone")
    nested = put_file(mixed / "sub" / "f")
    os.mkfifo(mixed / "fifo")
    aged(mixed / "fifo")
    (root / "tmp" / "u2").mkdir(parents=True)
    links = {
        base / f"upload-{'a' * 32}": outside / "dir",            # an upload directory
        mixed / "link-to-file": outside / "file",                # inside one
        mixed / "link-to-directory": outside / "dir",
        root / "tmp" / "u2" / "support": outside / "support",    # the level `support`
        root / "tmp" / "u3": outside / "user",                   # the level of the user
        base / "agent=a": outside / "support",                   # the level of the agent
    }
    for where, target in links.items():
        os.symlink(target, where)
        aged(where)
    for path in (nested.parent, mixed, outside / "dir", outside / "support" / UPLOAD, outside / "user" / "support" / UPLOAD):
        aged(path)
    removed, _errors = sweep(root)
    assert removed == 1 and not gone.exists()
    assert [str(p) for p in targets if not p.is_file()] == []
    assert [str(p) for p in links if not p.is_symlink()] == []
    assert nested.is_file() and (mixed / "fifo").exists()


def test_no_tmp_directory(tmp_path):
    assert sweep(tmp_path) == (0, 0)
    assert list(tmp_path.iterdir()) == []


@NOT_ROOT
def test_a_directory_that_cannot_be_read_does_not_stop_the_others(tmp_path):
    closed = put_file(slot(tmp_path) / UPLOAD / "f")
    other = put_file(slot(tmp_path, user="u2") / UPLOAD / "f")
    same = put_file(slot(tmp_path) / f"upload-{'b' * 32}" / "f")
    for f in (closed, other, same):
        aged(f.parent)
    closed.parent.chmod(0)
    try:
        removed, errors = sweep(tmp_path)
    finally:
        closed.parent.chmod(0o700)
    assert removed == 2 and errors >= 1
    assert closed.exists() and not other.exists() and not same.exists()


# ------------------------------------------------------------------ the small helpers

def test_upload_directory_names():
    first, second = storage.new_upload_dir(), storage.new_upload_dir()
    assert first != second and storage.UPLOAD_DIR_RE.fullmatch(first) and storage.UPLOAD_DIR_RE.fullmatch(second)
    for name in ("s_" + "0" * 20, "export", "recordings", "upload-" + HEX[:31], first + "x"):
        assert not storage.UPLOAD_DIR_RE.fullmatch(name), name


@pytest.mark.parametrize("agent", ["", "a"], ids=["bearer", "agent"])
def test_only_an_empty_upload_directory_is_removed(tmp_path, agent):
    empty, full = slot(tmp_path, agent) / UPLOAD, slot(tmp_path, agent) / f"upload-{'b' * 32}"
    empty.mkdir(parents=True)
    put_file(full / "f")
    storage.remove_upload_dir(tmp_path, OP_ALICE, empty.name, agent)
    storage.remove_upload_dir(tmp_path, OP_ALICE, full.name, agent)
    storage.remove_upload_dir(tmp_path, OP_ALICE, f"upload-{'c' * 32}", agent)  # not there: no exception
    assert not empty.exists() and (full / "f").is_file()


# ------------------------------------------------------------------ in the relay

def test_an_upload_that_is_being_received_survives(env):
    async def go():
        url = (await link(env, direction="upload", name="f.bin"))["url"]
        reader, writer = await started_upload(env, url, 20)
        try:
            await send_rest(writer, b"x" * 10)
            [directory] = upload_dirs(env)
            aged(directory)  # even a directory that looks old: it is not empty, and its part file is young
            assert sweep(env.root / "storage") == (0, 0)
            await env.on_relay_loop(env.relay.file_links.sweep)
            await send_rest(writer, b"y" * 10)
            status, _, body = await answer(reader)
        finally:
            drop(writer)
        assert status == 200, body
        assert (directory / "f.bin").read_bytes() == b"x" * 10 + b"y" * 10
    run(go())


def test_the_files_go_without_their_rows(env, caplog):
    caplog.set_level(logging.INFO)

    async def go():
        for name in ("secret-one.bin", "secret-two.bin"):
            r = await up(env, b"data", name=name)
            assert r.status_code == 200, r.text
        for directory in upload_dirs(env):
            for f in directory.iterdir():
                aged(f)
            aged(directory)
        sql(env, "DELETE FROM file_links")
        caplog.clear()
        await env.on_relay_loop(env.relay.file_links.sweep)
        assert upload_dirs(env) == []
        said = [r.getMessage() for r in caplog.records]
        assert [m for m in said if "removed 2 uploaded files older than 23 hours" in m], said
        assert not [m for m in said if "secret-" in m], said
    run(go())


@pytest.mark.parametrize("on", [True, False], ids=["links-on", "links-off"])
def test_the_relay_deletes_at_its_start(tmp_path, on):
    env = Env(tmp_path / "e", settings={"file_links": on})
    old = put_file(slot(env.root / "storage") / UPLOAD / "f")
    aged(old.parent)
    env.start()
    try:
        run(until(lambda: not old.parent.exists()))
    finally:
        env.stop()


def test_the_relay_goes_on_after_a_pass_that_failed(env_factory, monkeypatch):
    real, passes = storage.sweep_uploads, []

    def failing_once(*a, **k):
        passes.append(1)
        if len(passes) == 1:
            raise OSError("the disk is away")
        return real(*a, **k)
    monkeypatch.setattr(storage, "sweep_uploads", failing_once)
    monkeypatch.setattr(file_links, "SWEEP_EVERY_S", 0.05)
    env = env_factory()

    async def go():
        await until(lambda: len(passes) >= 2)
        old = put_file(slot(env.root / "storage") / UPLOAD / "f")
        aged(old.parent)
        await until(lambda: not old.parent.exists())  # a later pass, at the pace of SWEEP_EVERY_S
    run(go())


def test_a_file_is_gone_within_24_hours_of_its_upload():
    assert file_links.UPLOAD_KEEP_S + file_links.SWEEP_EVERY_S <= 24 * 3600
