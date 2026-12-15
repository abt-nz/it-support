# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Release signing keys: `it-support keys init|show`.

The formats are the ones tools/sign_manifest.py and daemon/build.sh consume (no conversion step):
* private key file: the 32-byte ed25519 seed, std base64 (padded) plus a newline, mode 0600;
* public key file / build variable: base64 of the raw 32-byte public key, plus a newline in the file.

The private key never leaves the file this module writes: it is not printed, not logged, not put in argv.
"""
from __future__ import annotations

import base64
import binascii
import os
import stat
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

PRIVATE_NAME = "release-signing.key"
PUBLIC_NAME = "release-signing.pub"


class KeyFileError(ValueError):
    pass


def _public_b64(priv: Ed25519PrivateKey) -> str:
    raw = priv.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    return base64.b64encode(raw).decode("ascii")


def _write_new(path: Path, data: bytes, mode: int) -> None:
    """Create `path` exclusively (O_EXCL: an existing file, or a symlink at the name, is never followed or replaced)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
    except BaseException:
        try:
            os.unlink(path)
        except OSError:
            pass
        raise
    os.chmod(path, mode)  # the umask cannot have loosened it, but be explicit


def init_keypair(out_dir: Path) -> tuple[Path, Path, str]:
    """Write a fresh key pair into `out_dir` (created 0700 if missing); refuse to overwrite either file.
    Returns (private path, public path, public key b64)."""
    out_dir = Path(out_dir)
    priv_path, pub_path = out_dir / PRIVATE_NAME, out_dir / PUBLIC_NAME
    for p in (priv_path, pub_path):
        if os.path.lexists(p):
            raise KeyFileError(f"{p} already exists; refusing to overwrite a release key (choose another --out)")
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    priv = Ed25519PrivateKey.generate()
    seed = priv.private_bytes(serialization.Encoding.Raw, serialization.PrivateFormat.Raw, serialization.NoEncryption())
    pub = _public_b64(priv)
    _write_new(priv_path, base64.b64encode(seed).decode("ascii").encode() + b"\n", 0o600)
    try:
        _write_new(pub_path, pub.encode("ascii") + b"\n", 0o644)
    except BaseException:
        priv_path.unlink(missing_ok=True)  # never leave a private key without its public half
        raise
    return priv_path, pub_path, pub


def public_from_private_file(path: Path) -> str:
    """The public key (b64) of the private key file at `path`; the file must be a regular file nobody else can read."""
    path = Path(path)
    try:
        st = path.stat()
    except OSError as exc:
        raise KeyFileError(f"cannot read {path}: {exc.strerror or exc}")
    if not stat.S_ISREG(st.st_mode):
        raise KeyFileError(f"{path} is not a regular file")
    if st.st_mode & 0o077:
        raise KeyFileError(f"{path} is readable by group/others (mode {stat.S_IMODE(st.st_mode):04o}); chmod 600 it")
    try:
        seed = base64.b64decode(path.read_text(encoding="ascii").strip(), validate=True)
    except (binascii.Error, ValueError, OSError):
        raise KeyFileError(f"{path} is not a release private key (expected base64 of a 32-byte ed25519 seed)")
    if len(seed) != 32:
        raise KeyFileError(f"{path} is not a release private key (expected a 32-byte seed, got {len(seed)} bytes)")
    return _public_b64(Ed25519PrivateKey.from_private_bytes(seed))
