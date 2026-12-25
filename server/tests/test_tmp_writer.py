# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""`storage.TmpWriter` closes each of its descriptors exactly once, whichever step fails and however often `abort()` follows.

A descriptor number is free the moment it is closed and the next open gets it, so a second close hits another file. The fake `os.close`
always releases the number first and only then reports an error, as Linux does. The writer's numbers are read off the `os.open` call that
creates its .part file, and the fakes act only on those numbers or on .part names."""
from __future__ import annotations

import errno
import os

import pytest

from it_support import storage

DATA = b"payload of the pulled file"


def is_part(path) -> bool:
    return str(path).endswith(".part")


def make_writer(root, monkeypatch) -> tuple[storage.TmpWriter, int, int]:
    """A writer with DATA written, the number of its file descriptor and of its directory descriptor."""
    real_open = os.open
    seen: list[tuple[int, int]] = []

    def recording_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if is_part(path):
            seen.append((fd, kwargs["dir_fd"]))
        return fd

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", recording_open)
        writer = storage.TmpWriter(root, "user-1", "session-1", "pulled.bin")
    [(file_fd, dir_fd)] = seen
    writer.write(DATA)
    return writer, file_fd, dir_fd


def watch_close(patch, watched: tuple[int, ...], failing: int) -> list[int]:
    """Record every close of the `watched` numbers; a close of `failing` releases the number and then raises EIO."""
    real_close = os.close
    closed: list[int] = []

    def fake_close(fd):
        if fd not in watched:
            return real_close(fd)
        closed.append(fd)
        real_close(fd)
        if fd == failing:
            raise OSError(errno.EIO, "close failed")

    patch.setattr(os, "close", fake_close)
    return closed


def assert_closed(fd: int) -> None:
    with pytest.raises(OSError) as caught:
        os.fstat(fd)
    assert caught.value.errno == errno.EBADF


def test_failed_rename_leaves_the_file_that_took_the_freed_number(tmp_path, monkeypatch):
    root = tmp_path / "root"
    writer, file_fd, dir_fd = make_writer(root, monkeypatch)
    other_path = tmp_path / "other.bin"
    real_replace = os.replace
    others: list[int] = []

    def failing_replace(src, dst, *args, **kwargs):
        if not is_part(src):
            return real_replace(src, dst, *args, **kwargs)
        others.append(os.open(other_path, os.O_RDWR | os.O_CREAT, 0o600))  # the lowest free number
        raise PermissionError(errno.EACCES, "rename refused")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", failing_replace)
            with pytest.raises(storage.StorageError) as caught:
                writer.commit()
        assert str(caught.value) == "cannot write the tmp slot (PermissionError)"
        assert others == [file_fd], "the other file must get the writer's former number"
        writer.abort()
        writer.abort()

        os.fstat(others[0])
        assert os.write(others[0], b"still mine") == len(b"still mine")
        assert other_path.read_bytes() == b"still mine"
        assert_closed(dir_fd)
        assert not list(root.rglob("*.part"))
        assert not list(root.rglob("pulled.bin"))
    finally:
        for fd in others:
            try:
                os.close(fd)
            except OSError:
                pass


def test_failed_directory_close_after_the_rename_is_not_an_error(tmp_path, monkeypatch):
    root = tmp_path / "root"
    writer, file_fd, dir_fd = make_writer(root, monkeypatch)

    with monkeypatch.context() as patch:
        closed = watch_close(patch, (file_fd, dir_fd), failing=dir_fd)
        logical = writer.commit()
        assert sorted(closed) == sorted([file_fd, dir_fd])
        closed.clear()
        writer.abort()
        writer.abort()
        assert closed == []

    top, *below = logical.split("/")
    assert top == "storage"
    assert root.joinpath(*below).read_bytes() == DATA
    assert not list(root.rglob("*.part"))


def test_part_file_not_created_closes_the_directory(tmp_path, monkeypatch):
    root = tmp_path / "root"
    real_open = os.open
    dir_fds: list[int] = []

    def failing_open(path, flags, *args, **kwargs):
        if not is_part(path):
            return real_open(path, flags, *args, **kwargs)
        dir_fds.append(kwargs["dir_fd"])
        raise PermissionError(errno.EACCES, "create refused")

    with monkeypatch.context() as patch:
        patch.setattr(os, "open", failing_open)
        with pytest.raises(storage.StorageError) as caught:
            storage.TmpWriter(root, "user-1", "session-1", "pulled.bin")

    assert str(caught.value) == "cannot write the tmp slot (PermissionError)"
    [dir_fd] = dir_fds
    assert_closed(dir_fd)
    assert not list(root.rglob("*.part"))


def test_failed_file_close_is_not_repeated(tmp_path, monkeypatch):
    root = tmp_path / "root"
    writer, file_fd, dir_fd = make_writer(root, monkeypatch)

    with monkeypatch.context() as patch:
        closed = watch_close(patch, (file_fd, dir_fd), failing=file_fd)
        with pytest.raises(storage.StorageError) as caught:
            writer.commit()
        writer.abort()
        writer.abort()

    assert str(caught.value) == "cannot write the tmp slot (OSError)"
    assert sorted(closed) == sorted([file_fd, dir_fd]), "each number is closed exactly once"
    assert_closed(file_fd)
    assert_closed(dir_fd)
    assert not list(root.rglob("*.part"))
    assert not list(root.rglob("pulled.bin"))
