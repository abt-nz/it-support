# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Release distribution (PROTOCOL.md §C): manifest + signature + allowlisted files from the read-only dist dir.
The relay never signs anything: manifest.sig is produced at publish time (an ed25519 signature the daemon verifies).
With release keys (setting release_pubkeys) the relay verifies it too, and the sha256 of the exe, before it hands out an installer;
the manifest, signature and file routes serve the dist dir as it is, the daemon checks those itself."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class ReleaseRefused(Exception):
    """The published release does not pass the check; the text is the reason, without paths."""


@dataclass(frozen=True)
class Release:
    """A checked release: the signed manifest's version and artifact, and the exe bytes that have its sha256."""
    version: str
    artifact: dict[str, Any]
    exe: bytes


def _parse(raw: bytes) -> dict[str, Any] | None:
    """The manifest with its valid artifacts only; None when it is not a manifest."""
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(doc, dict) or not isinstance(doc.get("version"), str) or not isinstance(doc.get("artifacts"), list):
        return None
    arts = []
    for a in doc["artifacts"]:
        if (isinstance(a, dict) and NAME_RE.match(str(a.get("file", ""))) and SHA_RE.match(str(a.get("sha256", "")))
                and isinstance(a.get("os"), str) and isinstance(a.get("arch"), str)):
            arts.append(a)
    return {**doc, "artifacts": arts}


def _find(doc: dict[str, Any] | None, os_name: str, arch: str) -> dict[str, Any] | None:
    for a in (doc or {}).get("artifacts", []):
        if a["os"] == os_name and a["arch"] == arch:
            return a
    return None


def _open_regular(p: Path) -> int | None:
    """A read descriptor of a regular file that is not a symlink, else None."""
    try:
        fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except OSError:
        return None
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        return None
    return fd


class Dist:
    def __init__(self, dist_dir: Path, release_keys: Sequence[Ed25519PublicKey] = ()) -> None:
        self.dir = Path(dist_dir)
        self.release_keys = tuple(release_keys)  # empty = releases are not checked
        self._cache: tuple[float, bytes, dict[str, Any]] | None = None
        self._exe: tuple[tuple[int, ...], str, bytes] | None = None  # file identity, sha256, the bytes that have it
        self._exe_lock = threading.Lock()

    def _read_manifest(self) -> tuple[bytes, dict[str, Any]] | None:
        p = self.dir / "manifest.json"
        try:
            st = p.stat()
            if self._cache and self._cache[0] == st.st_mtime_ns:
                return self._cache[1], self._cache[2]
            raw = p.read_bytes()
        except OSError:
            return None
        doc = _parse(raw)
        if doc is None:
            return None
        self._cache = (st.st_mtime_ns, raw, doc)
        return raw, doc

    def manifest_bytes(self) -> bytes | None:
        r = self._read_manifest()
        return r[0] if r else None

    def signature_bytes(self) -> bytes | None:
        try:
            return (self.dir / "manifest.sig").read_bytes()
        except OSError:
            return None

    def manifest(self) -> dict[str, Any] | None:
        r = self._read_manifest()
        return r[1] if r else None

    def artifact(self, os_name: str = "windows", arch: str = "amd64") -> dict[str, Any] | None:
        return _find(self.manifest(), os_name, arch)

    def release(self) -> Release:
        """The current release, checked against release_keys: manifest, signature and exe of one consistent state, or
        ReleaseRefused. Nothing is remembered about a refusal: the next call reads manifest and signature again."""
        try:
            raw = (self.dir / "manifest.json").read_bytes()
        except OSError:
            raise ReleaseRefused("no release is published") from None
        try:
            signature = base64.b64decode((self.dir / "manifest.sig").read_bytes().strip(), validate=True)
        except (OSError, ValueError):
            raise ReleaseRefused("manifest.sig is missing or is not a signature") from None
        if not any(self._signed_by(key, signature, raw) for key in self.release_keys):
            raise ReleaseRefused("the signature of the release manifest does not match a release key")
        doc = _parse(raw)
        art = _find(doc, "windows", "amd64")
        if doc is None or art is None:
            raise ReleaseRefused("the release manifest has no windows/amd64 artifact")
        sha, data = self._read_exe(art["file"])
        if sha != art["sha256"]:
            raise ReleaseRefused("the published exe does not match the release manifest")
        return Release(doc["version"], art, data)

    @staticmethod
    def _signed_by(key: Ed25519PublicKey, signature: bytes, raw: bytes) -> bool:
        try:
            key.verify(signature, raw)
        except InvalidSignature:
            return False
        return True

    def _read_exe(self, name: str) -> tuple[str, bytes]:
        """sha256 and bytes of the exe, read again only when the file is another one or was changed."""
        with self._exe_lock:
            fd = _open_regular(self.dir / name)
            if fd is None:
                raise ReleaseRefused("the published exe is missing from the dist dir")
            try:
                with os.fdopen(fd, "rb") as f:
                    st = os.fstat(f.fileno())
                    identity = (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
                    if self._exe is None or self._exe[0] != identity:
                        data = f.read()
                        self._exe = (identity, hashlib.sha256(data).hexdigest(), data)
            except OSError:
                raise ReleaseRefused("the published exe cannot be read") from None
            return self._exe[1], self._exe[2]

    def refusal(self) -> str | None:
        """None when releases are not checked or the current one passes, else the reason."""
        if not self.release_keys:
            return None
        try:
            self.release()
        except ReleaseRefused as exc:
            return str(exc)
        return None

    def update_for(self, daemon_version: str) -> dict[str, str] | None:
        if self.release_keys:
            try:
                checked = self.release()
            except ReleaseRefused:
                return None
            version, a = checked.version, checked.artifact
        else:
            m, a = self.manifest(), self.artifact()
            if not m or not a:
                return None
            version = m["version"]
        return None if version == daemon_version else {"version": version, "sha256": a["sha256"]}

    def file_for(self, name: str, v: str) -> Path | None:
        """Allowlisted by the manifest (name AND sha256 must match an artifact); regular file only."""
        m = self.manifest()
        if not m or not NAME_RE.match(name or ""):
            return None
        if not any(a["file"] == name and a["sha256"] == (v or "").lower() for a in m["artifacts"]):
            return None
        p = self.dir / name
        fd = _open_regular(p)
        if fd is None:
            return None
        os.close(fd)
        return p
