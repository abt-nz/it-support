# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""``safe_fs`` stays bounded and complete on hostile input.

  - ``latest_mtime_fd`` over a 3000-level chain of 255-byte names: peak memory is a few MB (it needs the newest mtime, not
    a list of every path), no fd is left open
  - ``rmtree_at`` removes that chain: no ``RecursionError``, no fd left open
  - a long non-ASCII file name (80 CJK characters, 244 bytes) is written by ``write_atomic_beneath`` and by
    ``save_tmp_bytes``; the temp ``.part`` name carries no user text
  - a published tmp file is created group-writable and never narrowed by an ``fchmod``, so a default ACL mask of ``rw-``
    stays writable for the runner uid (asserted on the mode the code decides, and on a real default ACL when the
    filesystem takes one)
"""
from __future__ import annotations

import errno
import os
import stat
import struct
import tracemalloc
from pathlib import Path

import pytest

from it_support._vendor import safe_fs
from it_support._vendor.user_scope import TMP_PREFIX, save_tmp_bytes

DEPTH = 3000
OLD = 1_000_000_000.0
MAX_PEAK = 4 * 1024 * 1024
CHAIN_NAME = "d" * 255
UID = "4b045fdf-f700-48da-b3b6-c8bdf4ec51ed"
_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def open_dir_fds() -> set[tuple[int, int, int]]:
    """``(fd, st_dev, st_ino)`` of every directory this process holds open. A set, not a count: unrelated descriptors
    that close during the call neither fail a test nor hide a leak."""
    found = set()
    for name in os.listdir("/proc/self/fd"):
        fd = int(name)
        try:
            st = os.fstat(fd)  # not readlink: the chain is far longer than PATH_MAX
        except OSError as exc:
            if exc.errno != errno.EBADF:
                raise
            continue  # closed since the listing (the listing's own fd)
        if stat.S_ISDIR(st.st_mode):
            found.add((fd, st.st_dev, st.st_ino))
    return found


def build_chain(root: Path, depth: int, old: float) -> None:
    """``root/top/<CHAIN_NAME>/.../f.bin``: ``depth`` directory levels, a file at the bottom, every mtime set to ``old``.
    Built level by level through directory fds (no path this long can be passed to the kernel in one piece)."""
    fd = os.open(root, _DIR)
    try:
        for level in range(depth + 1):
            name = "top" if level == 0 else CHAIN_NAME
            os.mkdir(name, 0o755, dir_fd=fd)
            nxt = os.open(name, _DIR, dir_fd=fd)
            os.utime(fd, (old, old))
            os.close(fd)
            fd = nxt
        leaf = os.open("f.bin", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644, dir_fd=fd)
        os.utime(leaf, (old, old))
        os.close(leaf)
        os.utime(fd, (old, old))
    finally:
        os.close(fd)


def force_remove(root: Path) -> None:
    """Remove ``root/top`` bottom-up without the code under test (a no-op when it is already gone)."""
    if not os.path.lexists(root / "top"):
        return
    fds = [os.open(root, _DIR)]
    names = ["top"]
    try:
        while True:
            fds.append(os.open(names[-1], _DIR, dir_fd=fds[-1]))
            child = [e for e in os.listdir(fds[-1]) if e != "f.bin"]
            if not child:
                break
            names.append(child[0])
        try:
            os.unlink("f.bin", dir_fd=fds[-1])
        except FileNotFoundError:
            pass
        while names:
            os.close(fds.pop())
            os.rmdir(names.pop(), dir_fd=fds[-1])
    finally:
        for fd in fds:
            os.close(fd)


@pytest.fixture
def chain(tmp_path):
    build_chain(tmp_path, DEPTH, old=OLD)
    yield tmp_path
    force_remove(tmp_path)


def _peak(fn):
    tracemalloc.start()
    try:
        out = fn()
        return out, tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def test_latest_mtime_fd_on_a_3000_level_chain_is_bounded(chain):
    fds = open_dir_fds()
    fd = os.open(chain / "top", _DIR)
    try:
        def run():
            try:
                return safe_fs.latest_mtime_fd(fd)
            except OSError:  # a depth cap may refuse the walk (a caller keeps the tree on any error)
                return None
        newest, peak = _peak(run)
    finally:
        os.close(fd)
    assert peak < MAX_PEAK, f"latest_mtime_fd peaked at {peak} bytes on a {DEPTH}-level chain"
    assert newest is None or newest >= OLD
    assert not open_dir_fds() - fds, "latest_mtime_fd leaked a directory fd"


def test_latest_mtime_fd_still_finds_the_newest_entry_below(tmp_path):
    build_chain(tmp_path, 5, old=OLD)
    try:
        bottom = tmp_path / "top"
        for _ in range(5):
            bottom = bottom / CHAIN_NAME
        fd = os.open(bottom / "f.bin", os.O_RDONLY)
        os.utime(fd, (OLD + 500, OLD + 500))
        os.close(fd)
        top = os.open(tmp_path / "top", _DIR)
        try:
            assert safe_fs.latest_mtime_fd(top) == OLD + 500
        finally:
            os.close(top)
    finally:
        force_remove(tmp_path)


def test_rmtree_at_removes_a_3000_level_chain_without_recursion_error(chain):
    fds = open_dir_fds()
    parent = os.open(chain, _DIR)
    try:
        _, peak = _peak(lambda: safe_fs.rmtree_at(parent, "top"))
    finally:
        os.close(parent)
    assert not os.path.lexists(chain / "top")
    assert peak < MAX_PEAK, f"rmtree_at peaked at {peak} bytes"
    assert not open_dir_fds() - fds, "rmtree_at leaked a directory fd"


def test_open_dir_fds_reports_a_directory_left_open(tmp_path):
    before = open_dir_fds()
    fd = os.open(tmp_path, _DIR)
    try:
        st = os.fstat(fd)
        added = open_dir_fds() - before
        assert [e for e in added if e[0] == fd] == [(fd, st.st_dev, st.st_ino)]
    finally:
        os.close(fd)


def test_open_dir_fds_difference_ignores_descriptors_closed_in_between(tmp_path):
    (tmp_path / "f.bin").touch()
    fds = []
    try:
        fds.append(os.open(tmp_path / "f.bin", os.O_RDONLY))
        fds.append(os.open(tmp_path, _DIR))
        before = open_dir_fds()
        while fds:
            os.close(fds.pop())
        assert not open_dir_fds() - before
    finally:
        for fd in fds:
            os.close(fd)


# --- long non-ASCII names ----------------------------------------------------------------------------------------------
def _request():
    return {"instance": "1002", "user_id": UID}


def test_long_non_ascii_name_via_write_atomic_beneath(tmp_path):
    name = "漢" * 80 + ".txt"
    assert len(name.encode()) <= 255
    safe_fs.write_atomic_beneath(tmp_path, "d", name, data=b"y")
    assert (tmp_path / "d" / name).read_bytes() == b"y"
    assert [p.name for p in (tmp_path / "d").iterdir()] == [name], "a temp file was left behind"


def test_part_name_carries_no_user_text(tmp_path, monkeypatch):
    name = "漢" * 80 + ".txt"
    seen: list[str] = []
    real_open = os.open

    def spy(path, flags, *a, **k):
        if flags & os.O_CREAT and isinstance(path, str) and path.endswith(".part"):
            seen.append(path)
        return real_open(path, flags, *a, **k)

    monkeypatch.setattr(os, "open", spy)
    safe_fs.write_atomic_beneath(tmp_path, "d", name, data=b"x")
    assert len(seen) == 1
    tmp = seen[0]
    assert tmp.isascii() and len(tmp.encode()) <= 255
    assert "漢" not in tmp and "txt" not in tmp, f"user text in the temp name {tmp!r}"


# --- published mode ----------------------------------------------------------------------------------------------------
def test_published_tmp_file_is_created_group_writable_and_never_narrowed(tmp_path, monkeypatch):
    creates: list[int] = []
    fchmods: list[int] = []
    real_open, real_fchmod = os.open, os.fchmod

    def spy_open(path, flags, mode=0o777, **k):
        if flags & os.O_CREAT and not flags & os.O_DIRECTORY and isinstance(path, str) and path.endswith(".part"):
            creates.append(mode)
        return real_open(path, flags, mode, **k)

    def spy_fchmod(fd, mode):
        fchmods.append(mode)
        return real_fchmod(fd, mode)

    monkeypatch.setattr(os, "open", spy_open)
    monkeypatch.setattr(os, "fchmod", spy_fchmod)
    save_tmp_bytes(content=b"x", ext="txt", **_request(), projects_root=tmp_path)
    assert len(creates) == 1
    # a by-path write created 0666 & ~umask: with a default ACL the group bits become the MASK, so they must allow w
    assert creates[0] & 0o020, f"created with mode {creates[0]:o}: a default-ACL mask would be r--"
    assert all(m & 0o020 for m in fchmods), f"fchmod {[oct(m) for m in fchmods]} narrows the group/mask bits"


_ACL_USER_OBJ, _ACL_USER, _ACL_GROUP_OBJ, _ACL_MASK, _ACL_OTHER = 0x01, 0x02, 0x04, 0x10, 0x20


def _acl(owner: int, uid: int) -> bytes:
    ents = [(_ACL_USER_OBJ, owner, 0xFFFFFFFF), (_ACL_USER, 7, uid), (_ACL_GROUP_OBJ, 7, 0xFFFFFFFF),
            (_ACL_MASK, 7, 0xFFFFFFFF), (_ACL_OTHER, 5, 0xFFFFFFFF)]
    return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *e) for e in ents)


def test_published_tmp_file_keeps_a_writable_acl_mask_under_a_default_acl(tmp_path):
    """Real filesystem ACL: the runner's named-user entry only works when the mask of the published file has w."""
    probe = tmp_path / "probe"
    probe.mkdir()
    try:
        os.setxattr(probe, "system.posix_acl_default", _acl(7, 64001))
    except OSError as exc:
        if exc.errno in (errno.ENOTSUP, errno.EPERM, errno.EACCES, errno.ENOSYS):
            pytest.skip("filesystem takes no POSIX ACL here")
        raise
    leaf = tmp_path / "1002" / Path(*TMP_PREFIX) / UID
    leaf.mkdir(parents=True)
    os.setxattr(leaf, "system.posix_acl_default", _acl(7, 64001))
    published = save_tmp_bytes(content=b"x", ext="txt", **_request(), projects_root=tmp_path)
    blob = os.getxattr(published, "system.posix_acl_access")
    ents = [struct.unpack_from("<HHI", blob, 4 + 8 * i) for i in range((len(blob) - 4) // 8)]
    mask = [perm for tag, perm, _ in ents if tag == _ACL_MASK]
    assert mask and mask[0] & 2, f"ACL mask of the published file is {mask}: the runner uid cannot write it"
