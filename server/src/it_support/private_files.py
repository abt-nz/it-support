# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Owner-only permissions for the relay's secret-holding files.

`support.sqlite3` holds the install key and the PC keys, `auth.sqlite3` the hashes of the operator tokens. Both are
created 0600 (never briefly world-readable: the file is made with that mode, not chmod-ed afterwards), an existing file
is tightened at startup, and a directory the relay has to create for them is made 0700. A directory that already
exists is the operator's choice and is left alone."""
from __future__ import annotations

import logging
import os
import stat
from pathlib import Path

_LOG = logging.getLogger("it_support.private_files")

FILE_MODE = 0o600
DIR_MODE = 0o700
_SIDECARS = ("-wal", "-shm", "-journal")


def make_private_dirs(path: Path) -> None:
    """mkdir -p `path`; every directory that this call creates is 0700 (parents included, whatever the umask)."""
    path = Path(path)
    missing: list[Path] = []
    for p in (path, *path.parents):
        if p.exists():
            break
        missing.append(p)
    for p in reversed(missing):
        try:
            p.mkdir(mode=DIR_MODE)
        except FileExistsError:
            continue  # raced with another creator: not ours to change
        os.chmod(p, DIR_MODE)
    path.mkdir(parents=True, exist_ok=True)


def tighten(path: Path) -> None:
    """chmod 0600 on a regular file that is readable by group/others; a missing file is fine."""
    try:
        st = os.stat(path, follow_symlinks=False)
        if stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) & 0o077:
            os.chmod(path, FILE_MODE)
    except FileNotFoundError:
        return
    except OSError as exc:
        _LOG.warning("cannot restrict %s to its owner (%s)", path, exc.__class__.__name__)


def prepare_sqlite_file(path: Path) -> None:
    """Before sqlite opens `path`: make its directory (0700 if new), create the file 0600 if absent, tighten it if present."""
    path = Path(path)
    make_private_dirs(path.parent)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0), FILE_MODE)
        os.close(fd)
    except OSError as exc:
        _LOG.warning("cannot pre-create %s (%s); sqlite will create it", path, exc.__class__.__name__)
    secure_sqlite_files(path)


def secure_sqlite_files(path: Path) -> None:
    """The database and its WAL/shm/journal sidecars (sqlite creates those after the first write) are owner-only."""
    path = Path(path)
    tighten(path)
    for suffix in _SIDECARS:
        tighten(path.with_name(path.name + suffix))
