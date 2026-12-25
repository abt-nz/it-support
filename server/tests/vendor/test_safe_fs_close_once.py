# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""``safe_fs`` closes each descriptor once, also when ``os.close`` reports an error.

Linux releases the descriptor number even when ``close`` fails, so a second close of that number may hit another file
the process has opened meanwhile.

  - ``open_dir_beneath``: a failing close of a parent reaches the caller, the parent is not closed again, the child just
    opened is closed
  - ``open_file_beneath``: a failing close of the parent after the file was opened reaches the caller and the file
    descriptor is closed
  - a missing component or file raises ``FileNotFoundError`` and leaves nothing open
"""
from __future__ import annotations

import errno
import os
from pathlib import Path

import pytest

from it_support._vendor import safe_fs


def _key(target: int | Path) -> tuple[int, int]:
    """``(st_dev, st_ino)``: what a descriptor or a path IS, whatever its number."""
    st = os.stat(target)
    return st.st_dev, st.st_ino


class Tree:
    """``root/a/b`` with ``root/a/f.txt``, and a file ``other`` outside it that takes a freed descriptor number."""

    def __init__(self, base: Path) -> None:
        self.root = base / "root"
        (self.root / "a" / "b").mkdir(parents=True)
        (self.root / "a" / "f.txt").write_bytes(b"inside")
        (base / "other").write_bytes(b"other")
        self.dirs = [_key(self.root), _key(self.root / "a"), _key(self.root / "a" / "b")]
        self.file = _key(self.root / "a" / "f.txt")
        self.other = _key(base / "other")
        self.other_fd = os.open(base / "other", os.O_RDONLY)

    def held(self, *keys: tuple[int, int]) -> dict[int, tuple[int, int]]:
        """``fd -> key`` of every open descriptor of this process that is one of *keys*. Unrelated ones are ignored."""
        found = {}
        for name in os.listdir("/proc/self/fd"):
            fd = int(name)
            try:
                key = _key(fd)
            except OSError as exc:
                if exc.errno != errno.EBADF:
                    raise
                continue  # closed since the listing (the listing's own fd)
            if key in keys:
                found[fd] = key
        return found

    def leaked(self) -> dict[int, tuple[int, int]]:
        return self.held(*self.dirs, self.file)


@pytest.fixture
def tree(tmp_path):
    made = Tree(tmp_path)
    try:
        yield made
    finally:
        for fd in made.held(*made.dirs, made.file, made.other):
            os.close(fd)


class CloseSpy:
    """``os.close`` that records the closes of the test's descriptors. The first close of *fail* gives its number to
    ``other`` in one ``dup2`` (the number is never free) and raises ``OSError(EIO)``. Every other close passes
    through."""

    def __init__(self, tree: Tree, fail: tuple[int, int] | None = None) -> None:
        self.tree = tree
        self.fail = fail
        self.closed: list[tuple[int, int] | None] = []  # what was closed, in order; None: a number already free
        self.reused: int | None = None  # the number ``other`` took
        self._numbers: set[int] = set()
        self._close = os.close

    def __call__(self, fd: int) -> None:
        try:
            key = _key(fd)
        except OSError:
            if fd in self._numbers:
                self.closed.append(None)
            return self._close(fd)
        if key not in (*self.tree.dirs, self.tree.file, self.tree.other):
            return self._close(fd)
        self._numbers.add(fd)
        self.closed.append(key)
        if key == self.fail and self.reused is None:
            os.dup2(self.tree.other_fd, fd)  # closes the old descriptor atomically
            self.reused = fd
            raise OSError(errno.EIO, "close failed")
        self._close(fd)


def _assert_other_usable(tree: Tree, fd: int | None) -> None:
    assert fd is not None, "the close under test never happened"
    assert fd in tree.held(tree.other), "the file that took the freed number was closed"
    assert os.pread(fd, 16, 0) == b"other"


@pytest.mark.parametrize("level", [0, 1], ids=["root", "middle"])
def test_open_dir_beneath_failing_close_of_a_parent_is_not_repeated(tree, monkeypatch, level):
    spy = CloseSpy(tree, fail=tree.dirs[level])
    with monkeypatch.context() as patch:
        patch.setattr(os, "close", spy)
        with pytest.raises(OSError) as raised:
            safe_fs.open_dir_beneath(tree.root, "a", "b")
    assert raised.value.errno == errno.EIO
    # each directory opened up to the child of the failing one: closed once, nothing else closed
    assert spy.closed == tree.dirs[: level + 2]
    _assert_other_usable(tree, spy.reused)
    assert not tree.leaked(), "open_dir_beneath left a descriptor open"


def test_open_file_beneath_failing_close_of_the_parent_closes_the_file(tree, monkeypatch):
    parent = tree.dirs[1]
    spy = CloseSpy(tree, fail=parent)
    with monkeypatch.context() as patch:
        patch.setattr(os, "close", spy)
        with pytest.raises(OSError) as raised:
            safe_fs.open_file_beneath(tree.root, "a", "f.txt")
    assert raised.value.errno == errno.EIO
    assert spy.closed == [tree.dirs[0], parent, tree.file]
    _assert_other_usable(tree, spy.reused)
    assert not tree.leaked(), "open_file_beneath left a descriptor open"


@pytest.mark.parametrize(
    ("opener", "parts"),
    [(safe_fs.open_dir_beneath, ("a", "missing")), (safe_fs.open_file_beneath, ("a", "missing"))],
    ids=["component", "file"],
)
def test_a_missing_name_leaves_nothing_open(tree, monkeypatch, opener, parts):
    spy = CloseSpy(tree)
    with monkeypatch.context() as patch:
        patch.setattr(os, "close", spy)
        with pytest.raises(FileNotFoundError):
            opener(tree.root, *parts)
    assert spy.closed == tree.dirs[:2]
    assert not tree.leaked()
