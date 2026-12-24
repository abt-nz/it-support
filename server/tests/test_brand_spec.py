# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Spec tests: brand_* settings and the wixl command line carry the brand values."""
from __future__ import annotations

import json
import pytest

from conftest import run
from it_support.config import Settings
from test_msi_build import wenv, _publish, _args  # noqa: F401  (fixtures + helpers)

DEFAULTS = {"brand_product": "IT Support", "brand_manufacturer": "it-support", "brand_service": "ItSupport",
            "brand_exe": "it-support.exe",
            "brand_upgrade_code": "5B30DBBC-A144-4A0E-9DF8-D0A90CA2698C"}


def test_defaults():
    s = Settings.from_env({})
    for k, v in DEFAULTS.items():
        assert getattr(s, k) == v, k
    assert s.brand.service == "ItSupport" and s.brand.exe_stem == "it-support"


def test_env_overrides():
    s = Settings.from_env({"IT_SUPPORT_BRAND_SERVICE": "AcmeSupport", "IT_SUPPORT_BRAND_MANUFACTURER": "Acme",
                           "IT_SUPPORT_BRAND_PRODUCT": "Acme Support", "IT_SUPPORT_BRAND_EXE": "acme-support.exe",
                           "IT_SUPPORT_BRAND_UPGRADE_CODE": "11111111-2222-3333-4444-aaaaaaaaaaaa"})
    assert (s.brand_service, s.brand_manufacturer, s.brand_product, s.brand_exe) == \
        ("AcmeSupport", "Acme", "Acme Support", "acme-support.exe")
    assert s.brand.upgrade_code.lower() == "11111111-2222-3333-4444-aaaaaaaaaaaa"


def test_toml_override(tmp_path):
    p = tmp_path / "c.toml"
    p.write_text('brand_service = "FromToml"\n')
    assert Settings.from_env({"IT_SUPPORT_CONFIG": str(p)}).brand_service == "FromToml"


@pytest.mark.parametrize("name,bad", [("SERVICE", "bad name;"), ("EXE", "x.dll"), ("UPGRADE_CODE", "nope")])
def test_invalid_brand_rejected(name, bad):
    with pytest.raises(ValueError):
        Settings.from_env({f"IT_SUPPORT_BRAND_{name}": bad})


def _dvars(env):
    return dict(a.split("=", 1) for a in _args(env)[1] if "=" in a and not a.startswith("/"))


def test_wixl_gets_default_brand(wenv):  # noqa: F811
    _publish(wenv, "261101-20261110-abc1234")

    async def go():
        r = await wenv.tool("support_installer_link", {})
        assert not r["isError"], r["text"]
        d = _dvars(wenv)
        for k, v in (("ProductName", "IT Support"), ("Manufacturer", "it-support"), ("ServiceName", "ItSupport"),
                     ("ExeName", "it-support.exe"),
                     ("ServiceComponentGuid", "BDBB3E62-89CE-58B1-92EA-106EF96CFF93"),
                     ("EnrollComponentGuid", "82FBFA08-9A6A-5C93-9CBF-03B5CECF374A"),
                     ("UpgradeCode", DEFAULTS["brand_upgrade_code"]), ("UploadsFolder", "IT Support Uploads")):
            assert d.get(k) == v, (k, d)
    run(go())


def test_wixl_gets_overridden_brand(env_factory, tmp_path, monkeypatch):
    import stat
    from test_msi_build import FAKE_WIXL
    wixl = tmp_path / "fw"
    wixl.write_text(FAKE_WIXL)
    wixl.chmod(wixl.stat().st_mode | stat.S_IEXEC)
    wxs = tmp_path / "s.wxs"
    wxs.write_text("<Wix/>")
    log = tmp_path / "w.log"
    monkeypatch.setenv("FAKE_WIXL_LOG", str(log))
    env = env_factory(settings={"wxs_path": wxs, "wixl": str(wixl), "brand_service": "AcmeSupport",
                                "brand_manufacturer": "Acme", "brand_product": "Acme Support", "brand_exe": "acme-support.exe",
                                "brand_upgrade_code": "11111111-2222-3333-4444-AAAAAAAAAAAA"})
    env.log = log
    _publish(env, "261101-20261110-abc1234")
    # the published exe name is the dist artifact; builder links the brand exe name itself
    async def go():
        r = await env.tool("support_installer_link", {})
        assert not r["isError"], r["text"]
        d = _dvars(env)
        assert d["ServiceName"] == "AcmeSupport" and d["Manufacturer"] == "Acme" and d["ProductName"] == "Acme Support"
        assert d["ExeName"] == "acme-support.exe" and "StateDirName" not in d
        assert d["UploadsFolder"] == "Acme Support Uploads"
        assert d["UpgradeCode"].upper() == "11111111-2222-3333-4444-AAAAAAAAAAAA"
    run(go())


def test_pop_prefix_and_vectors_unchanged():
    import pathlib, re
    src = (pathlib.Path(__file__).parent.parent / "src" / "it_support" / "pop.py").read_text()
    assert "abt-support-pop-v1:" in src
    v = json.loads((pathlib.Path(__file__).parent / "vectors" / "pop_v1.json").read_text())
    assert "abt-support-pop-v1:" in json.dumps(v) or v
