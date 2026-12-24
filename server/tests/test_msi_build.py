# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""MsiBuilder against a FAKE wixl (always runs): the command line contract with installer/support.wxs (PROTOCOL.md §F),
without needing wixl on the host."""
from __future__ import annotations

import dataclasses
import hashlib
import json
import os
import re
import stat
import textwrap
import xml.etree.ElementTree as ET
from pathlib import Path

import httpx
import pytest

from conftest import fake_exe, run
from it_support import protected_folder as pf
from it_support.msi import pe_file_version

SUPPORT_WXS = Path(__file__).resolve().parents[2] / "installer" / "support.wxs"

FAKE_WIXL = textwrap.dedent(r"""
    #!/bin/sh
    # records its cwd and arguments; fails like wixl 0.101 on an absolute File Source (BinDir)
    echo "$PWD" > "$FAKE_WIXL_LOG"
    for a in "$@"; do echo "$a" >> "$FAKE_WIXL_LOG"; done
    for a in "$@"; do
      case "$a" in
        BinDir=/*) echo "absolute BinDir" >&2; exit 1;;
        BinDir=*) bin="${a#BinDir=}";;
        ExeName=*) exe="${a#ExeName=}";;
      esac
    done
    [ -f "$bin/$exe" ] || { echo "no $bin/$exe" >&2; exit 1; }
    out=""; prev=""
    for a in "$@"; do [ "$prev" = "-o" ] && out="$a"; prev="$a"; done
    echo "MSI" > "$out"
""").lstrip()


def _publish(env, version, file_version="26.11.10.1718"):
    exe = fake_exe(file_version, version.encode()) if file_version else b"MZ" + version.encode() + b"\0" * 100
    (env.dist / "it-support.exe").write_bytes(exe)
    (env.dist / "manifest.json").write_text(json.dumps({"version": version, "artifacts": [
        {"os": "windows", "arch": "amd64", "file": "it-support.exe", "sha256": hashlib.sha256(exe).hexdigest(), "size": len(exe)}]}))


@pytest.fixture()
def wenv(env_factory, tmp_path, monkeypatch):
    wixl = tmp_path / "fake-wixl"
    wixl.write_text(FAKE_WIXL)
    wixl.chmod(wixl.stat().st_mode | stat.S_IEXEC)
    wxs = tmp_path / "support.wxs"
    wxs.write_text("<Wix/>")
    log = tmp_path / "wixl.log"
    monkeypatch.setenv("FAKE_WIXL_LOG", str(log))
    env = env_factory(settings={"wxs_path": wxs, "wixl": str(wixl)})
    env.log = log
    return env


def _args(env):
    lines = env.log.read_text().splitlines()
    return lines[0], lines[1:]


def test_wixl_gets_a_relative_bindir_and_runs_in_the_build_dir(wenv):
    _publish(wenv, "261101-20261110-abc1234")

    async def go():
        r = await wenv.tool("support_installer_link", {})
        assert not r["isError"], r["text"]
        cwd, args = _args(wenv)
        assert "BinDir=bin" in args and not any(a.startswith("BinDir=/") for a in args)
        assert os.path.basename(cwd).startswith(".build-")
        assert "ProductVersion=26.11.1" in args and "InstallKey=" + wenv.relay.store.install_key() in args
        assert "FileVersion=26.11.10.1718" in args  # the exe's own VERSIONINFO, support.wxs File/@DefaultVersion
        assert "-a" in args and args[args.index("-a") + 1] == "x64"
        assert args[args.index("-o") + 1] == "out.msi"
    run(go())


def test_product_version_grows_for_every_build_of_a_server(wenv):
    _publish(wenv, "261101-20261110-abc1234")

    async def go():
        async def build(**args):
            wenv.log.unlink(missing_ok=True)
            r = await wenv.tool("support_installer_link", args)
            assert not r["isError"], r["text"]
            if not wenv.log.exists():
                return None  # served from the cache: wixl did not run
            return tuple(int(x) for x in next(a for a in _args(wenv)[1] if a.startswith("ProductVersion=")).split("=", 1)[1].split("."))
        v1 = await build()                     # first install
        v2 = await build(rotate_key=True)      # key rotation: same manifest, new MSI
        v3 = await build()                     # nothing changed: the cached MSI, no new build
        _publish(wenv, "261101-20261110-def5678")
        v4 = await build()                     # a same-day release
        v5 = await build(rotate_key=True)      # and another rotation
        assert v3 is None
        real = [v1, v2, v4, v5]
        assert real == sorted(real) and len(set(real)) == 4, real
        assert real[0] == (26, 11, 1)
        assert all(p[0] <= 255 and p[1] <= 255 and p[2] <= 65535 for p in real)
    run(go())


def test_pe_file_version_reads_the_fixed_file_info():
    assert pe_file_version(fake_exe("26.11.11.501", b"VS_VERSION_INFO")) == "26.11.11.501"
    assert pe_file_version(fake_exe("1.2.65535.0")) == "1.2.65535.0"
    assert pe_file_version(b"MZ" + b"\0" * 100) is None
    # the key without a VS_FIXEDFILEINFO right after it is not a version resource
    assert pe_file_version(b"MZ" + "VS_VERSION_INFO".encode("utf-16-le") + b"\0" * 64) is None


def test_exe_without_a_file_version_is_refused(wenv):
    """An unversioned File row cannot replace the installed (versioned) exe: the major upgrade would drop the
    service. The builder refuses instead of producing such an MSI."""
    _publish(wenv, "261101-20261110-abc1234", file_version=None)

    async def go():
        r = await wenv.tool("support_installer_link", {})
        assert r["isError"] and "installer_unavailable" in r["text"] and "VERSIONINFO" in r["text"], r["text"]
        assert not wenv.log.exists()  # wixl never ran
    run(go())


def test_changed_wxs_is_not_served_from_the_cache(wenv):
    _publish(wenv, "261101-20261110-abc1234")

    async def go():
        assert not (await wenv.tool("support_installer_link", {}))["isError"]
        assert wenv.log.exists()
        wenv.log.unlink()
        assert not (await wenv.tool("support_installer_link", {}))["isError"]
        assert not wenv.log.exists()  # same inputs: the cached MSI
        wenv.settings.wxs_path.write_text("<Wix><!-- fixed --></Wix>")
        assert not (await wenv.tool("support_installer_link", {}))["isError"]
        assert wenv.log.exists()  # a new support.wxs rebuilds
    run(go())


def _dvars(env):
    """The -D variables wixl got, as a dict."""
    args = _args(env)[1]
    return {a.split("=", 1)[0]: a.split("=", 1)[1] for i, a in enumerate(args) if i and args[i - 1] == "-D"}


def test_default_brand_reaches_wixl(wenv):
    _publish(wenv, "261101-20261110-abc1234")

    async def go():
        r = await wenv.tool("support_installer_link", {})
        assert not r["isError"], r["text"]
        v = _dvars(wenv)
        assert (v["ProductName"], v["Manufacturer"], v["ServiceName"], v["ExeName"]) == (
            "IT Support", "it-support", "ItSupport", "it-support.exe")
        assert "StateDirName" not in v
        assert (v["ServiceComponentGuid"], v["EnrollComponentGuid"]) == (
            "BDBB3E62-89CE-58B1-92EA-106EF96CFF93", "82FBFA08-9A6A-5C93-9CBF-03B5CECF374A")
        assert v["UpgradeCode"] == "5B30DBBC-A144-4A0E-9DF8-D0A90CA2698C"
        assert v["RegistryProduct"] == "IT Support"  # empty brand_registry_key = the product name
        assert r["data"]["silent_install"] == "msiexec /i it-support-1901.msi /qn"
    run(go())


def test_brand_settings_reach_wixl_and_the_offered_names(env_factory, tmp_path, monkeypatch):
    wixl = tmp_path / "fake-wixl"
    wixl.write_text(FAKE_WIXL)
    wixl.chmod(wixl.stat().st_mode | stat.S_IEXEC)
    wxs = tmp_path / "support.wxs"
    wxs.write_text("<Wix/>")
    monkeypatch.setenv("FAKE_WIXL_LOG", str(tmp_path / "wixl.log"))
    env = env_factory(settings={"wxs_path": wxs, "wixl": str(wixl), "brand_product": "Acme Help", "brand_manufacturer": "Acme",
                                "brand_service": "AcmeHelp", "brand_exe": "acme-help.exe",
                                "brand_upgrade_code": "3F2B7C1E-8D4A-4E65-9B0F-6A1C2D3E4F50",
                                "brand_registry_key": "Help"})
    env.log = tmp_path / "wixl.log"
    _publish(env, "261101-20261110-abc1234")

    async def go():
        r = await env.tool("support_installer_link", {})
        assert not r["isError"], r["text"]
        v = _dvars(env)
        assert (v["ProductName"], v["Manufacturer"], v["ServiceName"], v["ExeName"], v["UpgradeCode"]) == (
            "Acme Help", "Acme", "AcmeHelp", "acme-help.exe", "3F2B7C1E-8D4A-4E65-9B0F-6A1C2D3E4F50")
        assert v["RegistryProduct"] == "Help"  # an installed fleet keeps the subkey its exes read
        assert r["data"]["silent_install"] == "msiexec /i acme-help-1901.msi /qn"
        async with httpx.AsyncClient() as c:
            res = await c.get(r["data"]["msi_url"])
            assert res.status_code == 200 and 'filename="acme-help-1901.msi"' in res.headers["content-disposition"]
    run(go())


def test_changed_brand_is_not_served_from_the_cache(wenv):
    _publish(wenv, "261101-20261110-abc1234")

    async def go():
        assert not (await wenv.tool("support_installer_link", {}))["isError"]
        wenv.log.unlink()
        assert not (await wenv.tool("support_installer_link", {}))["isError"]
        assert not wenv.log.exists()  # same inputs: the cached MSI
        wenv.relay.msi.brand = dataclasses.replace(wenv.relay.msi.brand, service="OtherService")
        assert not (await wenv.tool("support_installer_link", {}))["isError"]
        assert wenv.log.exists() and _dvars(wenv)["ServiceName"] == "OtherService"
    run(go())


@pytest.mark.parametrize("product,folder", [
    ("IT Support", "IT Support Uploads"),
    ("Brand.", "Brand Uploads"),
    ("Acme (EU) Help", "Acme (EU) Help Uploads"),
    ("B" * 64, "B" * 64 + " Uploads"),
])
def test_the_msi_names_the_folder_of_the_upload(wenv, product, folder):
    """The uninstall removes the folder that support_file_push without dest_path fills: one name for both."""
    _publish(wenv, "261101-20261110-abc1234")

    async def go():
        wenv.relay.msi.brand = dataclasses.replace(wenv.relay.msi.brand, product=product)
        r = await wenv.tool("support_installer_link", {})
        assert not r["isError"], r["text"]
        assert _dvars(wenv)["UploadsFolder"] == pf.new_names(product).root == folder
    run(go())


@pytest.mark.parametrize("product", [
    *(f"Ac{c}me" for c in "[]{}%\"&|<>^!$';,=~\\/"),
    "Ac\nme", "Ac\r\nme", " Acme", "Acm\u00e9", "B" * 65,
])
def test_a_product_name_that_the_uninstall_cannot_name_is_refused(wenv, product):
    """The name stands in a cmd command inside the MSI: what cmd or Windows Installer would interpret never gets there."""
    from it_support.msi import MsiError, uploads_folder

    with pytest.raises(MsiError) as refused:
        uploads_folder(product)
    assert "brand_product" in str(refused.value) and repr(pf.root_name(product)) in str(refused.value)
    _publish(wenv, "261101-20261110-abc1234")

    async def go():
        wenv.relay.msi.brand = dataclasses.replace(wenv.relay.msi.brand, product=product)
        r = await wenv.tool("support_installer_link", {})
        assert r["isError"] and "installer_unavailable" in r["text"] and "brand_product" in r["text"], r["text"]
        assert not wenv.log.exists()  # wixl never ran
    run(go())


def test_another_folder_name_is_not_served_from_the_cache(wenv, monkeypatch):
    _publish(wenv, "261101-20261110-abc1234")

    async def go():
        assert not (await wenv.tool("support_installer_link", {}))["isError"]
        first = _dvars(wenv)
        wenv.log.unlink()
        assert not (await wenv.tool("support_installer_link", {}))["isError"]
        assert not wenv.log.exists()  # same inputs: the cached MSI
        monkeypatch.setattr(pf, "root_name", lambda product: "Other Uploads")
        assert not (await wenv.tool("support_installer_link", {}))["isError"]
        assert wenv.log.exists()
        second = _dvars(wenv)
        assert second["UploadsFolder"] == "Other Uploads" != first["UploadsFolder"]
        changed = {"UploadsFolder", "ProductVersion"}  # every build has a new version; nothing else differs
        assert {k: v for k, v in second.items() if k not in changed} == {k: v for k, v in first.items() if k not in changed}
    run(go())


def test_support_wxs_removes_the_folder_only_at_an_uninstall():
    """Static, without wixl: the source of the two actions. wixl drops a condition that is not one plain text without an error."""
    ns = "{http://schemas.microsoft.com/wix/2006/wi}"
    raw = SUPPORT_WXS.read_text(encoding="utf-8")
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))  # a comment inside an element must be seen
    root = ET.fromstring(raw.encode("utf-8"), parser=parser)
    actions = {e.get("Id"): e.attrib for e in root.iter(ns + "CustomAction")}
    assert actions == {
        "SetUploadsCmd": {"Id": "SetUploadsCmd", "Property": "UploadsCmdExe", "Value": "[System64Folder]cmd.exe"},
        "RemoveUploadsFolder": {"Id": "RemoveUploadsFolder", "Property": "UploadsCmdExe",
                                "ExeCommand": '/d /c rd /s /q "[ProgramFiles64Folder]$(var.UploadsFolder)"',
                                "Execute": "deferred", "Impersonate": "no", "Return": "ignore"},
    }
    command = actions["RemoveUploadsFolder"]["ExeCommand"]
    assert "INSTALLDIR" not in command and "TARGETDIR" not in command  # public: the msiexec command line can set them
    scheduled = list(root.iter(ns + "Custom"))
    assert [e.attrib for e in scheduled] == [{"Action": "SetUploadsCmd", "Sequence": "3540"},
                                             {"Action": "RemoveUploadsFolder", "Sequence": "3550"}]  # no Before, no After
    assert all(len(e) == 0 for e in scheduled)
    setter, removal = scheduled
    assert not (setter.text or "").strip()
    condition = (removal.text or "").strip()
    assert condition == 'Installed AND REMOVE="ALL" AND NOT UPGRADINGPRODUCTCODE AND ALLUSERS=1 AND $$SupportService=2'
    execute = [e for s in root.iter(ns + "InstallExecuteSequence") for e in s.iter(ns + "Custom")]
    assert execute == scheduled  # in no other sequence
    assert not re.search(r"<\?\s*(define|ifdef|ifndef)\b[^?]*UploadsFolder", raw)  # no default: the relay passes it
    assert not [e for e in root.iter(ns + "Property") if e.get("Id") == "UploadsCmdExe"]


def test_built_msi_is_private_and_an_existing_cache_is_tightened(wenv):
    _publish(wenv, "261101-20261110-abc1234")

    async def go():
        assert not (await wenv.tool("support_installer_link", {}))["isError"]
    run(go())
    d = wenv.settings.data_dir / "msi"
    msis = list(d.glob("*.msi"))
    assert msis and all(stat.S_IMODE(f.stat().st_mode) == 0o600 for f in msis)
    old = d / "1-old.msi"
    old.write_text("MSI")
    old.chmod(0o644)
    d.chmod(0o755)
    from it_support.msi import MsiBuilder
    MsiBuilder(wenv.settings.data_dir, wenv.settings.wxs_path, wenv.settings.wixl, None, brand=wenv.settings.brand)  # type: ignore[arg-type]
    assert stat.S_IMODE(d.stat().st_mode) == 0o700 and stat.S_IMODE(old.stat().st_mode) == 0o600


def test_unpinned_rebrand_warns_at_startup(tmp_path, caplog):
    import logging
    from it_support.config import Brand
    from it_support.msi import MsiBuilder
    acme = dict(product="Acme Help", manufacturer="Acme", service="AcmeHelp", exe="acme-help.exe",
                upgrade_code="3F2B7C1E-8D4A-4E65-9B0F-6A1C2D3E4F50")
    pinned = dict(acme, service_component_guid="AAAAAAAA-1111-4222-8333-444444444444",
                  enroll_component_guid="BBBBBBBB-1111-4222-8333-444444444444")

    def warned(brand):
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger="it_support.msi"):
            MsiBuilder(tmp_path, tmp_path / "x.wxs", "wixl", None, brand=brand)  # type: ignore[arg-type]
        return any("loses its service" in r.getMessage() for r in caplog.records)
    assert warned(Brand(**acme))
    assert warned(Brand(**dict(acme, service_component_guid=pinned["service_component_guid"])))
    assert not warned(Brand(**pinned))
    assert not warned(Brand())
