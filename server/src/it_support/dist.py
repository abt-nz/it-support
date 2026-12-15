# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Release distribution (PROTOCOL.md §C): manifest + signature + allowlisted files from the read-only dist dir.
The relay never signs anything: manifest.sig is produced at publish time (an ed25519 signature the daemon verifies)."""
from __future__ import annotations

import json
import os
import re
import stat
import time
from pathlib import Path
from typing import Any

NAME_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
SHA_RE = re.compile(r"^[0-9a-f]{64}$")


class Dist:
    def __init__(self, dist_dir: Path) -> None:
        self.dir = Path(dist_dir)
        self._cache: tuple[float, bytes, dict[str, Any]] | None = None

    def _read_manifest(self) -> tuple[bytes, dict[str, Any]] | None:
        p = self.dir / "manifest.json"
        try:
            st = p.stat()
            if self._cache and self._cache[0] == st.st_mtime_ns:
                return self._cache[1], self._cache[2]
            raw = p.read_bytes()
            doc = json.loads(raw)
        except (OSError, ValueError):
            return None
        if not isinstance(doc, dict) or not isinstance(doc.get("version"), str) or not isinstance(doc.get("artifacts"), list):
            return None
        arts = []
        for a in doc["artifacts"]:
            if (isinstance(a, dict) and NAME_RE.match(str(a.get("file", ""))) and SHA_RE.match(str(a.get("sha256", "")))
                    and isinstance(a.get("os"), str) and isinstance(a.get("arch"), str)):
                arts.append(a)
        doc = {**doc, "artifacts": arts}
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
        m = self.manifest()
        for a in (m or {}).get("artifacts", []):
            if a["os"] == os_name and a["arch"] == arch:
                return a
        return None

    def update_for(self, daemon_version: str) -> dict[str, str] | None:
        m, a = self.manifest(), self.artifact()
        if not m or not a or m["version"] == daemon_version:
            return None
        return {"version": m["version"], "sha256": a["sha256"]}

    def file_for(self, name: str, v: str) -> Path | None:
        """Allowlisted by the manifest (name AND sha256 must match an artifact); regular file only."""
        m = self.manifest()
        if not m or not NAME_RE.match(name or ""):
            return None
        if not any(a["file"] == name and a["sha256"] == (v or "").lower() for a in m["artifacts"]):
            return None
        p = self.dir / name
        try:
            fd = os.open(p, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        except OSError:
            return None
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
        finally:
            os.close(fd)
        return p
