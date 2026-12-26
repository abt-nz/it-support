#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The MSIs of the CI job `msi-windows`, built inside the relay image with the relay's own settings, store and MsiBuilder
(installer/support.wxs as the image carries it):

    windows_msis.py <exe dir> <out dir>

<exe dir> holds it-support-windows-amd64.exe and VERSION (daemon/build.sh). <out dir> gets first.msi, second.msi (the same relay,
a greater ProductVersion), twin.msi (another relay: the version of first.msi, another ProductCode) and msis.json (the brand's
names, and per MSI its file, ProductCode, ProductVersion and the GUID of the service's component)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from it_support import protected_folder
from it_support.config import Settings
from it_support.dist import Dist
from it_support.msi import MsiBuilder
from it_support.state import Store

EXE = "it-support-windows-amd64.exe"


def require(ok: bool, text: str) -> None:
    if not ok:
        raise SystemExit(f"windows_msis: {text}")
    print(f"ok   {text}")


def table(msi: Path, name: str) -> list[list[str]]:
    """The rows of one MSI table, without the three header lines; msiinfo fails when the table is absent."""
    out = subprocess.run(["msiinfo", "export", str(msi), name], capture_output=True, text=True, check=True).stdout
    return [line.split("\t") for line in out.splitlines()[3:] if line.strip()]


def publish(exe_dir: Path, dist: Path) -> None:
    """A release directory as the builder reads it (no signature: MsiBuilder does not check one)."""
    dist.mkdir()
    shutil.copyfile(exe_dir / EXE, dist / EXE)
    data = (dist / EXE).read_bytes()
    (dist / "manifest.json").write_text(json.dumps({
        "version": (exe_dir / "VERSION").read_text().strip(),
        "artifacts": [{"os": "windows", "arch": "amd64", "file": EXE, "sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}]}))


async def build_all(settings: Settings, work: Path, out: Path) -> None:
    builders = {}
    for relay in ("a", "b"):  # two relays = two build counters: equal versions without faking a number
        store = Store(work / relay / "support.sqlite3")
        builders[relay] = MsiBuilder(work / relay, settings.wxs_path, settings.wixl, Dist(work / "dist"),
                                     next_version=store.next_msi_version, brand=settings.brand)
    for name, relay in (("first", "a"), ("second", "a"), ("twin", "b")):
        built = await builders[relay].build(f"ci-key-{name}", 1, "https://relay.invalid/support")
        shutil.copyfile(built, out / f"{name}.msi")  # at once: the next build of this relay deletes it


def main(exe_dir: Path, out: Path) -> None:
    settings = Settings.from_env({})
    out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        publish(exe_dir, work / "dist")
        asyncio.run(build_all(settings, work, out))

    msis, upgrade_codes = {}, set()
    for name in ("first", "second", "twin"):
        msi = out / f"{name}.msi"
        props = {row[0]: row[1] for row in table(msi, "Property")}
        upgrade_codes.add(props["UpgradeCode"])
        components = {row[0]: row[1] for row in table(msi, "Component")}
        msis[name] = {"file": msi.name, "code": props["ProductCode"], "version": props["ProductVersion"],
                      "component": components["SupportService"]}
        enroll_key = [row[4] for row in table(msi, "Registry") if row[3] == "EnrollKey"]
        require(enroll_key == [f"ci-key-{name}"], f"{name}.msi has its install key in the EnrollKey row")
        require("SupportExe" in {row[0] for row in table(msi, "File")}, f"{name}.msi has the file key SupportExe")
        require("RemoveUploadsFolder" in {row[0] for row in table(msi, "CustomAction")}, f"{name}.msi has RemoveUploadsFolder")
    version = {name: tuple(int(x) for x in m["version"].split(".")) for name, m in msis.items()}
    require(version["second"] > version["first"], "second.msi has a greater ProductVersion than first.msi")
    require(version["twin"] == version["first"], "twin.msi has the ProductVersion of first.msi")
    require(len({m["code"] for m in msis.values()}) == 3, "three different ProductCodes")
    require(len(upgrade_codes) == 1, "one UpgradeCode")

    brand = settings.brand
    (out / "msis.json").write_text(json.dumps({
        "product": brand.product, "service": brand.service, "exe": brand.exe,
        "uploads": protected_folder.root_name(brand.product),
        "registry": f"SOFTWARE\\{brand.manufacturer}\\{brand.registry_subkey}", "msis": msis}, indent=1) + "\n")


if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("usage: windows_msis.py <exe dir> <out dir>")
    main(Path(sys.argv[1]), Path(sys.argv[2]))
