# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""MSI built on demand with wixl from support.wxs (PROTOCOL.md §F), cached under <data_dir>/msi. The brand settings
(config.Brand: product, manufacturer, service, exe, state dir, UpgradeCode, registry subkey) are passed to wixl as -D variables.
The install key is not: wixl builds from a private copy of support.wxs that defines it.

The MSI embeds the install key, so it is only ever served through a single-use download ticket."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import shutil
import struct
import tempfile
from pathlib import Path
from typing import Callable

from . import protected_folder
from .config import Brand
from .dist import Dist, Release, ReleaseRefused
from .private_files import DIR_MODE, FILE_MODE, make_private_dirs, tighten

_LOG = logging.getLogger("it_support.msi")

_BUILD_PREFIX = ".build-"  # the private folder of one build, below <data_dir>/msi
_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")  # the key goes into the XML text of the copy
_BOM = b"\xef\xbb\xbf"


class MsiError(RuntimeError):
    pass


def msi_release_ab(version: str) -> tuple[int, int]:
    """The `a.b` part of ProductVersion from the manifest version. `261101-20261110-abc123` -> (26, 11) (snapshot YYMM);
    a plain `a.b.c` -> (a, b); anything else -> (1, 0). The third field is the per-server build counter, see
    Store.next_msi_version."""
    m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", version or "")
    if m:
        return int(m.group(1)) % 256, int(m.group(2)) % 256
    m = re.match(r"^(\d{2})(\d{2})\d{2}-\d{8}", version or "")
    if m:
        return int(m.group(1)), int(m.group(2))
    return 1, 0


_VS_KEY = "VS_VERSION_INFO".encode("utf-16-le")
_VS_FIXED_SIG = struct.pack("<I", 0xFEEF04BD)


def pe_file_version(data: bytes) -> str | None:
    """`a.b.c.d` from the VS_FIXEDFILEINFO of an exe's VERSIONINFO resource (build.sh stamps it with go-winres),
    None when there is none. support.wxs needs it as File/@DefaultVersion: wixl does not read it from the PE, and
    an unversioned package entry never replaces the versioned exe on disk, so a major upgrade would drop it."""
    i = data.find(_VS_KEY)
    while i >= 0:
        # VS_VERSIONINFO: wLength, wValueLength, wType, szKey (16 UTF-16 chars incl. NUL), padding to 4, Value
        j = data.find(_VS_FIXED_SIG, i + len(_VS_KEY), i + len(_VS_KEY) + 8)
        if j >= 0 and len(data) >= j + 16:
            ms, ls = struct.unpack_from("<II", data, j + 8)
            return f"{ms >> 16}.{ms & 0xFFFF}.{ls >> 16}.{ls & 0xFFFF}"
        i = data.find(_VS_KEY, i + 1)
    return None


def msi_pool(name: str) -> str | None:
    """The pool a cached MSI file name belongs to (`<pool_id>-<key version>-<tag>.msi`); None for the global ones (`<key version>-<tag>.msi`)."""
    return name.split("-", 1)[0] if name.startswith("pl_") else None


def uploads_folder(product: str) -> str:
    """The folder of support_file_push without dest_path below Program Files, which the uninstall removes: the same function and
    the same rule as the upload. The name stands in a cmd command inside the MSI, so nothing outside the rule gets there."""
    name = protected_folder.root_name(product)
    if not protected_folder.ROOT_RE.fullmatch(name):
        raise MsiError(f"the uninstall cannot name the folder for uploaded programs {name!r}: brand_product may hold only letters, "
                       "digits, spaces and . _ ( ) -, and must start with a letter or digit")
    return name


def define_install_key(template: bytes, install_key: str) -> bytes:
    """`template` (a .wxs) plus one line, the preprocessor definition of InstallKey: after the XML declaration, else at
    the start (behind a UTF-8 BOM, which must stay first)."""
    define = f'<?define InstallKey = "{install_key}"?>'.encode("ascii")
    start = len(_BOM) if template.startswith(_BOM) else 0
    declaration = re.compile(rb"<\?xml\s.*?\?>", re.DOTALL).match(template, start)
    if declaration:
        end = declaration.end()
        return template[:end] + b"\n" + define + template[end:]
    return template[:start] + define + b"\n" + template[start:]


class MsiBuilder:
    def __init__(self, data_dir: Path, wxs: Path, wixl: str, dist: Dist, next_version: Callable[[int, int], str] | None = None,
                 brand: Brand | None = None) -> None:
        self.dir, self.wxs, self.wixl, self.dist = Path(data_dir) / "msi", Path(wxs), wixl, dist
        self.brand = brand or Brand()
        self._next_version = next_version  # (a, b) -> "a.b.c", strictly increasing per server (Store.next_msi_version)
        self._lock = asyncio.Lock()
        if self.brand.unpinned_rebrand:
            _LOG.warning("brand_upgrade_code is not the default and the component GUIDs are not both pinned "
                         "(brand_service_component_guid / brand_enroll_component_guid): an existing fleet upgrading with "
                         "derived component GUIDs loses its service; pin the GUIDs your installed MSI used")
        self._secure_cache()
        self._remove_leftover_builds()

    def _secure_cache(self) -> None:
        """Cached MSIs embed the install key: an existing cache dir becomes 0700 and its .msi files 0600."""
        try:
            if self.dir.is_dir() and not self.dir.is_symlink():
                os.chmod(self.dir, DIR_MODE)
                for f in self.dir.glob("*.msi"):
                    tighten(f)
        except OSError as exc:
            _LOG.warning("cannot restrict %s to its owner (%s)", self.dir, exc.__class__.__name__)

    def _remove_leftover_builds(self) -> None:
        """A process that was killed during a build leaves its build folder, with the copy that holds the install key."""
        try:
            if self.dir.is_symlink() or not self.dir.is_dir():
                return
            with os.scandir(self.dir) as entries:
                leftovers = [e.path for e in entries if e.name.startswith(_BUILD_PREFIX) and e.is_dir(follow_symlinks=False)]
        except OSError as exc:
            _LOG.warning("cannot look for unfinished builds in %s (%s)", self.dir, exc.__class__.__name__)
            return
        for path in leftovers:
            try:
                shutil.rmtree(path)
            except OSError as exc:
                _LOG.warning("cannot remove the unfinished build %s (%s)", path, exc.__class__.__name__)

    def available(self) -> str | None:
        """None when MSIs can be built, else the reason."""
        if shutil.which(self.wixl) is None:
            return "wixl is not installed in the relay image"
        if not self.wxs.is_file():
            return "support.wxs is missing from the relay image"
        if not self.dist.release_keys and self.dist.artifact() is None:  # with keys, release() reads and checks the manifest
            return "no release is published (dist manifest has no windows/amd64 artifact)"
        return None

    async def release(self) -> Release | None:
        """The checked release for one build; None when releases are not checked."""
        if not self.dist.release_keys:
            return None
        try:
            return await asyncio.to_thread(self.dist.release)
        except ReleaseRefused as exc:
            raise MsiError(str(exc)) from None

    async def build(self, install_key: str, key_version: int, enroll_url: str, pool_id: str | None = None,
                    checked: Release | None = None) -> Path:
        why = self.available()
        if why:
            raise MsiError(why)
        if not _KEY_RE.fullmatch(install_key):
            raise MsiError("the install key is empty or holds characters other than letters, digits, - and _")
        uploads = uploads_folder(self.brand.product)
        checked = checked or await self.release()
        if checked:  # with the check on, everything below comes from this one snapshot
            art, release, data = checked.artifact, checked.version, checked.exe
        else:
            art = self.dist.artifact()
            assert art is not None
            exe = self.dist.file_for(art["file"], art["sha256"])
            if exe is None:
                raise MsiError("the published exe is missing from the dist dir")
            release = str(self.dist.manifest()["version"])  # type: ignore[index]
            data = exe.read_bytes()
        file_version = pe_file_version(data)
        if file_version is None:
            raise MsiError("the published exe has no VERSIONINFO file version (build.sh stamps it); "
                           "an MSI without one cannot upgrade an installed exe")
        # the .wxs is part of the key: a fixed support.wxs must not keep serving MSIs cached from the old one
        template = self.wxs.read_bytes()
        wxs_sha = hashlib.sha256(template).hexdigest()
        b = self.brand
        brand_key = "|".join((b.product, b.manufacturer, b.service, b.exe, b.upgrade_code, b.registry_subkey, *b.component_guids, uploads))
        # the install key is part of the name: a key that changes without a key_version bump (migrate-legacy hands a pool the global key) must not serve an MSI built with the old one
        key_fp = hashlib.sha256(install_key.encode()).hexdigest()[:8]
        mark = "|checked" if checked else ""  # an MSI cached without the check is not served with it
        tag = hashlib.sha256(f"{enroll_url}|{release}|{art['sha256']}|{wxs_sha}|{brand_key}|{key_fp}{mark}".encode()).hexdigest()[:16]
        out = self.dir / (f"{key_version}-{tag}.msi" if pool_id is None else f"{pool_id}-{key_version}-{tag}.msi")  # cache key: (pool, key version, build)
        async with self._lock:
            if out.is_file():
                return out
            make_private_dirs(self.dir)
            try:
                version = self._next_version(*msi_release_ab(release)) if self._next_version else "{}.{}.1".format(*msi_release_ab(release))
            except ValueError as exc:
                raise MsiError(str(exc)) from None
            with tempfile.TemporaryDirectory(dir=self.dir, prefix=_BUILD_PREFIX) as tmp:
                bindir = Path(tmp) / "bin"
                bindir.mkdir()
                if checked:
                    (bindir / b.exe).write_bytes(data)
                else:
                    (bindir / b.exe).symlink_to(exe.resolve())
                part = Path(tmp) / "out.msi"
                # the install key is in no argument, only in this owner-only file
                fd = os.open(Path(tmp) / "support.wxs", os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
                with os.fdopen(fd, "wb") as copy:
                    copy.write(define_install_key(template, install_key))
                cmd = [self.wixl, "-a", "x64", "-D", f"EnrollUrl={enroll_url}",
                       "-D", f"ProductVersion={version}", "-D", f"FileVersion={file_version}", "-D", "BinDir=bin",
                       "-D", f"ProductName={b.product}", "-D", f"Manufacturer={b.manufacturer}", "-D", f"ServiceName={b.service}",
                       "-D", f"ExeName={b.exe}", "-D", f"UpgradeCode={b.upgrade_code}",
                       "-D", f"RegistryProduct={b.registry_subkey}", "-D", f"UploadsFolder={uploads}",
                       "-D", f"ServiceComponentGuid={b.component_guids[0]}", "-D", f"EnrollComponentGuid={b.component_guids[1]}",
                       "-o", "out.msi", "support.wxs"]
                # wixl 0.101 rejects an absolute File Source, so BinDir is relative to the wixl cwd (the build dir)
                proc = await asyncio.create_subprocess_exec(*cmd, cwd=tmp, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
                try:
                    _, err = await asyncio.wait_for(proc.communicate(), 120)
                except asyncio.TimeoutError:
                    raise MsiError("wixl timed out") from None
                finally:  # after a timeout or a cancellation: wixl is gone before the build folder is removed
                    if proc.returncode is None:
                        with contextlib.suppress(ProcessLookupError):  # it has just ended
                            proc.kill()
                        with contextlib.suppress(asyncio.TimeoutError):  # a child of a wrapper script may hold the pipes open
                            await asyncio.wait_for(proc.communicate(), 5)  # reads the pipes to their end, then waits
                if proc.returncode != 0 or not part.is_file():
                    raise MsiError("wixl failed: " + err.decode("utf-8", "replace").replace(install_key, "***")[-300:])
                os.chmod(part, FILE_MODE)
                part.replace(out)
            for old in self.dir.glob("*.msi"):  # a rotated key or a new release obsoletes the older builds (of the same pool)
                if old != out and msi_pool(old.name) == pool_id:
                    try:
                        old.unlink()
                    except OSError:
                        pass
            return out
