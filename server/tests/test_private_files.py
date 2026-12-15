# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The sqlite files that hold secrets are owner-only, and the directories the relay creates for them are 0700."""
from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from it_support.auth import AuthStore
from it_support.private_files import make_private_dirs
from it_support.state import Store

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX permission bits")


def mode(p: Path) -> int:
    return stat.S_IMODE(p.stat().st_mode)


@pytest.fixture(params=[0o022, 0o000])
def umask(request):
    old = os.umask(request.param)
    yield request.param
    os.umask(old)


@pytest.mark.parametrize("cls,name", [(Store, "support.sqlite3"), (AuthStore, "auth.sqlite3")])
def test_new_database_is_0600_and_its_new_directories_0700(tmp_path, umask, cls, name):
    path = tmp_path / "a" / "b" / name
    db = cls(path)
    try:
        assert mode(path) == 0o600
        assert mode(path.parent) == 0o700 and mode(path.parent.parent) == 0o700
        for side in path.parent.glob(name + "-*"):  # WAL and shm sidecars
            assert mode(side) == 0o600, side
    finally:
        db.close()


@pytest.mark.parametrize("cls,name", [(Store, "support.sqlite3"), (AuthStore, "auth.sqlite3")])
def test_existing_loose_database_is_tightened_at_startup(tmp_path, umask, cls, name):
    path = tmp_path / name
    cls(path).close()
    for p in [path, *tmp_path.glob(name + "-*")]:
        os.chmod(p, 0o666)
    db = cls(path)
    try:
        assert mode(path) == 0o600
        for side in tmp_path.glob(name + "-*"):
            assert mode(side) == 0o600, side
    finally:
        db.close()


def test_existing_directory_keeps_its_mode(tmp_path):
    d = tmp_path / "data"
    d.mkdir(mode=0o755)
    os.chmod(d, 0o755)
    Store(d / "support.sqlite3").close()
    assert mode(d) == 0o755


def test_make_private_dirs_is_idempotent(tmp_path):
    make_private_dirs(tmp_path / "x" / "y")
    make_private_dirs(tmp_path / "x" / "y")
    assert mode(tmp_path / "x") == 0o700 and mode(tmp_path / "x" / "y") == 0o700
