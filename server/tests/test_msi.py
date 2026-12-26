# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Per-install-key MSI from installer/support.wxs with wixl (skipped without wixl or the .wxs; the Docker image has both)."""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from pathlib import Path

import httpx
import pytest

from conftest import fake_exe, new_daemon, run
from it_support import protected_folder as pf

WXS = Path(__file__).resolve().parents[2] / "installer" / "support.wxs"
pytestmark = pytest.mark.skipif(not (shutil.which("wixl") and WXS.is_file()), reason="wixl or support.wxs not available")


def test_msi_is_built_per_server_and_served_once(env_factory):
    env = env_factory(settings={"wxs_path": WXS})
    exe = fake_exe("26.11.10.1718", b"\0" * 2000)
    sha = hashlib.sha256(exe).hexdigest()
    (env.dist / "it-support.exe").write_bytes(exe)
    (env.dist / "manifest.json").write_text(json.dumps({"version": "261101-20261110-abc1234", "artifacts": [
        {"os": "windows", "arch": "amd64", "file": "it-support.exe", "sha256": sha, "size": len(exe)}]}))

    async def go():
        r = await env.tool("support_installer_link", {})
        assert not r["isError"], r["text"]
        url = r["data"]["msi_url"]
        async with httpx.AsyncClient() as c:
            res = await c.get(url)
            assert res.status_code == 200 and res.content[:8] == bytes.fromhex("d0cf11e0a1b11ae1")  # OLE compound file
            assert (await c.get(url)).status_code == 403
        msi = next((env.settings.data_dir / "msi").glob("*.msi"))
        assert msi.name.startswith("1-")
        key = env.relay.store.install_key()
        assert key.encode() in msi.read_bytes() or shutil.which("msiinfo")  # the install key is baked in
        if shutil.which("msiinfo"):
            out = subprocess.run(["msiinfo", "export", str(msi), "Registry"], capture_output=True, text=True).stdout
            assert "EnrollUrl" in out and env.base in out
            rows = [c for c in (ln.split("\t") for ln in out.splitlines()[3:]) if len(c) == 6 and c[3] == "EnrollKey"]
            assert [c[4] for c in rows] == [key], out  # the Value column holds exactly the key
            svc = subprocess.run(["msiinfo", "export", str(msi), "ServiceInstall"], capture_output=True, text=True).stdout
            assert "ItSupport" in svc
            files = subprocess.run(["msiinfo", "export", str(msi), "File"], capture_output=True, text=True).stdout
            exe_row = next(ln.split("\t") for ln in files.splitlines() if ln.startswith("SupportExe\t"))
            assert exe_row[4] == "26.11.10.1718", exe_row  # File.Version = the exe's VERSIONINFO
            seq_out = subprocess.run(["msiinfo", "export", str(msi), "InstallExecuteSequence"], capture_output=True, text=True).stdout
            seq = {c[0]: int(c[2]) for c in (ln.split("\t") for ln in seq_out.splitlines()[3:]) if len(c) == 3 and c[2].isdigit()}
            # the old product goes AFTER the new one is installed (support.wxs header: early removal drops the service)
            assert seq["StartServices"] < seq["InstallExecute"] < seq["RemoveExistingProducts"] < seq["InstallFinalize"], seq
            # the uninstall removes the folder for uploaded programs (support.wxs header)
            ca_out = subprocess.run(["msiinfo", "export", str(msi), "CustomAction"], capture_output=True, text=True).stdout
            ca = {c[0]: c[1:4] for c in (ln.split("\t") for ln in ca_out.splitlines()[3:])}
            assert ca.get("RemoveUploadsFolder") == [
                "3186", "UploadsCmdExe", f'/d /c rd /s /q "[ProgramFiles64Folder]{pf.root_name(env.settings.brand.product)}"'], ca_out
            conds = {c[0]: c[1] for c in (ln.split("\t") for ln in seq_out.splitlines()[3:]) if len(c) == 3}
            assert conds.get("RemoveUploadsFolder") == (
                'Installed AND REMOVE="ALL" AND NOT UPGRADINGPRODUCTCODE AND ALLUSERS=1 AND $SupportService=2'), seq_out
        # rotation rebuilds under the new key version and drops the old file
        r2 = await env.tool("support_installer_link", {"rotate_key": True})
        assert not r2["isError"]
        names = [p.name for p in (env.settings.data_dir / "msi").glob("*.msi")]
        assert len(names) == 1 and names[0].startswith("2-")
    run(go())
