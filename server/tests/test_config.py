# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Settings loading (TOML + IT_SUPPORT_* env), the client-IP helper and the /mcp network allow-list."""
from __future__ import annotations

import asyncio
import ipaddress
from pathlib import Path

import httpx
import pytest
from starlette.requests import Request

from it_support.clientip import client_ip, in_networks, normalise_ip, same_ip
from it_support.config import Brand, Settings, parse_networks

NETS = parse_networks


def test_defaults_are_single_instance_and_platform_independent():
    s = Settings.from_env({})
    assert s.instance_id == "1"
    assert s.data_dir == Path("/var/lib/it-support/data")
    assert s.storage_dir == Path("/var/lib/it-support/storage")
    assert s.dist_dir == Path("/var/lib/it-support/dist")
    assert s.notify_webhook_url == "" and s.notify_webhook_secret == "" and s.public_url == "" and s.mcp_allowed_networks == () and s.trusted_proxies == ()
    assert s.open_wait_s == 90.0
    assert s.require_consent is False


def test_env_sets_everything_and_strips_trailing_slash():
    s = Settings.from_env({
        "IT_SUPPORT_INSTANCE_ID": " 42 ", "IT_SUPPORT_STORAGE_DIR": "/s", "IT_SUPPORT_DATA_DIR": "/d", "IT_SUPPORT_DIST_DIR": "/x",
        "IT_SUPPORT_PUBLIC_URL": "https://h.example/", "IT_SUPPORT_NOTIFY_WEBHOOK_URL": "http://hook:1/n", "IT_SUPPORT_NOTIFY_WEBHOOK_SECRET": "s3", "IT_SUPPORT_MAX_TUNNELS": "7",
        "IT_SUPPORT_IDLE_S": "5", "IT_SUPPORT_MCP_ALLOWED_NETWORKS": "10.0.0.0/8, 192.168.1.5",
        "IT_SUPPORT_TRUSTED_PROXIES": "127.0.0.1", "IT_SUPPORT_REQUIRE_CONSENT": "true",
    })
    assert s.require_consent is True
    assert (s.instance_id, s.storage_dir, s.data_dir, s.dist_dir) == ("42", Path("/s"), Path("/d"), Path("/x"))
    assert (s.public_url, s.notify_webhook_url, s.notify_webhook_secret, s.max_tunnels, s.idle_s) == ("https://h.example", "http://hook:1/n", "s3", 7, 5.0)
    assert s.mcp_allowed_networks == (ipaddress.ip_network("10.0.0.0/8"), ipaddress.ip_network("192.168.1.5/32"))
    assert s.trusted_proxies == (ipaddress.ip_network("127.0.0.1/32"),)


def test_brand_defaults_are_the_it_support_brand():
    s = Settings.from_env({})
    assert (s.brand_product, s.brand_manufacturer, s.brand_service, s.brand_exe, s.brand_upgrade_code) == (
        "IT Support", "it-support", "ItSupport", "it-support.exe", "5B30DBBC-A144-4A0E-9DF8-D0A90CA2698C")
    assert s.brand == Brand() and s.brand.exe_stem == "it-support"


def test_brand_from_env_and_toml(tmp_path):
    s = Settings.from_env({"IT_SUPPORT_BRAND_PRODUCT": "Acme Help", "IT_SUPPORT_BRAND_MANUFACTURER": "Acme", "IT_SUPPORT_BRAND_SERVICE": "AcmeHelp",
                           "IT_SUPPORT_BRAND_EXE": "acme-help.exe",
                           "IT_SUPPORT_BRAND_UPGRADE_CODE": "3f2b7c1e-8d4a-4e65-9b0f-6a1c2d3e4f50"})
    assert s.brand == Brand("Acme Help", "Acme", "AcmeHelp", "acme-help.exe", "3F2B7C1E-8D4A-4E65-9B0F-6A1C2D3E4F50")
    f = tmp_path / "c.toml"
    f.write_text('brand_product = "Acme Help"\nbrand_exe = "acme.exe"\n')
    t = Settings.from_env({"IT_SUPPORT_CONFIG": str(f), "IT_SUPPORT_BRAND_EXE": "other.exe"})
    assert (t.brand_product, t.brand_exe, t.brand.exe_stem) == ("Acme Help", "other.exe", "other")


def test_brand_registry_key_defaults_to_the_product_and_can_differ():
    s = Settings.from_env({"IT_SUPPORT_BRAND_PRODUCT": "ABC Help"})
    assert s.brand_registry_key == "" and s.brand.registry_subkey == "ABC Help"
    s = Settings.from_env({"IT_SUPPORT_BRAND_PRODUCT": "ABC Help", "IT_SUPPORT_BRAND_REGISTRY_KEY": "Help"})
    assert s.brand_registry_key == "Help" and s.brand.registry_subkey == "Help"
    with pytest.raises(ValueError, match="brand_registry_key"):
        Settings.from_env({"IT_SUPPORT_BRAND_REGISTRY_KEY": "a\\b"})


@pytest.mark.parametrize("name,bad", [
    ("PRODUCT", 'Evil"; rm'), ("PRODUCT", "-lead"), ("MANUFACTURER", "a=b"), ("SERVICE", "has space"),
    ("EXE", "x.dll"), ("EXE", "dir/x.exe"), ("EXE", ".exe"), ("UPGRADE_CODE", "not-a-guid"), ("UPGRADE_CODE", "{5B30DBBC-A144-4A0E-9DF8-D0A90CA2698C}"),
])
def test_bad_brand_values_are_errors_naming_the_setting(name, bad):
    with pytest.raises(ValueError, match=f"IT_SUPPORT_BRAND_{name}"):
        Settings.from_env({f"IT_SUPPORT_BRAND_{name}": bad})


def test_file_links_are_on_unless_switched_off():
    assert Settings.from_env({}).file_links is True
    for word in ("false", "off"):
        assert Settings.from_env({"IT_SUPPORT_FILE_LINKS": word}).file_links is False


def test_old_env_names_are_ignored():
    s = Settings.from_env({"SUPPORT_PUBLIC_URL": "https://old", "PROJECT_NUM": "9", "OLD_PROJECTS_ROOT": "/p"})
    assert s.public_url == "" and s.instance_id == "1"


def test_toml_file_then_env_overrides(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('instance_id = "5"\npublic_url = "https://file.example/"\nmax_tunnels = 3\nconsent_timeout_s = 30\n'
                 'trusted_proxies = ["10.0.0.0/8", "::1"]\nmcp_allowed_networks = "172.16.0.0/12"\n')
    s = Settings.from_env({"IT_SUPPORT_CONFIG": str(f), "IT_SUPPORT_PUBLIC_URL": "https://env.example", "IT_SUPPORT_MAX_TUNNELS": ""})
    assert s.instance_id == "5" and s.public_url == "https://env.example" and s.max_tunnels == 3
    assert s.consent_timeout_s == 30.0 and s.open_wait_s == 60.0
    assert len(s.trusted_proxies) == 2 and s.mcp_allowed_networks == (ipaddress.ip_network("172.16.0.0/12"),)


def test_unknown_toml_key_is_an_error_naming_it(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('public_url = "x"\nproject_num = "1"\n')
    with pytest.raises(ValueError, match="unknown setting 'project_num'"):
        Settings.from_env({"IT_SUPPORT_CONFIG": str(f)})


def test_require_consent_from_a_toml_file(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text("require_consent = true\n")
    assert Settings.from_env({"IT_SUPPORT_CONFIG": str(f)}).require_consent is True


def test_bad_values_and_files_are_errors(tmp_path):
    with pytest.raises(ValueError, match="IT_SUPPORT_MAX_TUNNELS"):
        Settings.from_env({"IT_SUPPORT_MAX_TUNNELS": "many"})
    with pytest.raises(ValueError, match="not a CIDR"):
        Settings.from_env({"IT_SUPPORT_TRUSTED_PROXIES": "10.0.0.0/8,nope"})
    with pytest.raises(ValueError, match="IT_SUPPORT_REQUIRE_CONSENT"):  # a typo must not silently leave consent optional
        Settings.from_env({"IT_SUPPORT_REQUIRE_CONSENT": "ture"})
    with pytest.raises(ValueError, match="cannot read"):
        Settings.from_env({"IT_SUPPORT_CONFIG": str(tmp_path / "missing.toml")})
    f = tmp_path / "bad.toml"
    f.write_text("max_tunnels = [1\n")
    with pytest.raises(ValueError, match="not valid TOML"):
        Settings.from_env({"IT_SUPPORT_CONFIG": str(f)})
    f.write_text('max_tunnels = "5"\nidle_s = true\n')
    with pytest.raises(ValueError, match="idle_s"):
        Settings.from_env({"IT_SUPPORT_CONFIG": str(f)})


def test_open_wait_validated_for_file_values_too(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text("consent_timeout_s = 60\nopen_wait_s = 80\n")
    with pytest.raises(ValueError, match="open_wait_s"):
        Settings.from_env({"IT_SUPPORT_CONFIG": str(f)})


def test_the_limit_on_new_pcs_a_day(tmp_path):
    assert Settings.from_env({}).enroll_new_per_day == 200
    for raw, want in (("0", 0), ("1", 1), ("5000", 5000)):  # 0: no limit
        assert Settings.from_env({"IT_SUPPORT_ENROLL_NEW_PER_DAY": raw}).enroll_new_per_day == want
    with pytest.raises(ValueError, match="IT_SUPPORT_ENROLL_NEW_PER_DAY"):
        Settings.from_env({"IT_SUPPORT_ENROLL_NEW_PER_DAY": "-1"})
    f = tmp_path / "c.toml"
    f.write_text("enroll_new_per_day = -5\n")
    with pytest.raises(ValueError, match="enroll_new_per_day"):
        Settings.from_env({"IT_SUPPORT_CONFIG": str(f)})


def test_recording_limit_defaults():
    for s in (Settings(), Settings.from_env({})):
        assert (s.recorder_max_mpixels, s.recording_max_mb, s.quick_recording_max_mb) == (512, 16384, 4096)


@pytest.mark.parametrize("name,low,ok", [("RECORDER_MAX_MPIXELS", "79", "80"), ("RECORDING_MAX_MB", "99", "100"), ("QUICK_RECORDING_MAX_MB", "99", "100")])
def test_recording_limits_have_a_floor(name, low, ok):
    with pytest.raises(ValueError, match=f"IT_SUPPORT_{name}"):
        Settings.from_env({f"IT_SUPPORT_{name}": low})
    assert getattr(Settings.from_env({f"IT_SUPPORT_{name}": ok}), name.lower()) == int(ok)


def test_the_relay_limit_is_at_least_the_limit_of_one_pc():
    pytest.importorskip("PIL")
    from it_support import recorder

    assert recorder.PC_MAX_PIXELS == 80 * recorder.MPIXEL >= 2 * recorder.MONITOR_MAX_PIXELS
    with pytest.raises(ValueError, match="recorder_max_mpixels"):
        Settings.from_env({"IT_SUPPORT_RECORDER_MAX_MPIXELS": str(recorder.PC_MAX_PIXELS // recorder.MPIXEL - 1)})


def test_the_quick_recording_limit_is_at_most_the_normal_one(tmp_path):
    with pytest.raises(ValueError, match="quick_recording_max_mb"):
        Settings.from_env({"IT_SUPPORT_RECORDING_MAX_MB": "1000", "IT_SUPPORT_QUICK_RECORDING_MAX_MB": "1001"})
    f = tmp_path / "c.toml"
    f.write_text("quick_recording_max_mb = 20000\n")  # over the default of the normal one
    with pytest.raises(ValueError, match="quick_recording_max_mb"):
        Settings.from_env({"IT_SUPPORT_CONFIG": str(f)})
    s = Settings.from_env({"IT_SUPPORT_RECORDING_MAX_MB": "1000", "IT_SUPPORT_QUICK_RECORDING_MAX_MB": "1000"})
    assert (s.recording_max_mb, s.quick_recording_max_mb) == (1000, 1000)


def test_an_unset_quick_recording_limit_follows_a_lowered_normal_one(tmp_path):
    assert Settings.from_env({"IT_SUPPORT_RECORDING_MAX_MB": "1000"}).quick_recording_max_mb == 1000
    assert Settings.from_env({"IT_SUPPORT_RECORDING_MAX_MB": "20000"}).quick_recording_max_mb == 4096
    f = tmp_path / "c.toml"
    f.write_text("recording_max_mb = 500\n")
    assert Settings.from_env({"IT_SUPPORT_CONFIG": str(f)}).quick_recording_max_mb == 500


def _req(peer: str | None, xff: list[str] | None = None) -> Request:
    headers = [(b"x-forwarded-for", v.encode()) for v in (xff or [])]
    return Request({"type": "http", "headers": headers, "client": (peer, 1) if peer else None})


def test_client_ip_ignores_xff_without_trusted_proxy():
    assert client_ip(_req("203.0.113.9", ["1.2.3.4"]), ()) == "203.0.113.9"
    assert client_ip(_req("203.0.113.9", ["1.2.3.4"]), NETS("10.0.0.0/8")) == "203.0.113.9"  # peer is not a trusted proxy
    assert client_ip(_req(None), ()) == "?"


def test_client_ip_from_trusted_proxy_takes_the_nearest_untrusted_hop():
    trusted = NETS("10.0.0.0/8, 127.0.0.1")
    assert client_ip(_req("10.0.0.2", ["198.51.100.7"]), trusted) == "198.51.100.7"
    # a forged leftmost entry does not win over the hop the proxy appended
    assert client_ip(_req("10.0.0.2", ["6.6.6.6, 198.51.100.7, 10.0.0.9"]), trusted) == "198.51.100.7"
    assert client_ip(_req("10.0.0.2", ["10.1.1.1", "10.2.2.2"]), trusted) == "10.1.1.1"  # every hop trusted: the origin
    assert client_ip(_req("10.0.0.2"), trusted) == "10.0.0.2"  # no header


def test_in_networks():
    nets = NETS("10.0.0.0/8, fd00::/8")
    assert in_networks("10.9.9.9", nets) and in_networks("fd00::1", nets) and in_networks("::ffff:10.1.1.1", nets)
    assert not in_networks("11.0.0.1", nets) and not in_networks("testclient", nets) and not in_networks("?", nets)
    assert not in_networks("10.0.0.1", ())


def _post_mcp(env, headers=None):
    async def go():
        async with httpx.AsyncClient() as c:
            return await c.post(f"{env.base}/mcp", headers={**env.headers(), **(headers or {})},
                                json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
    return asyncio.run(go())


def test_mcp_refused_outside_allowed_networks_before_auth(env_factory):
    e = env_factory(settings={"mcp_allowed_networks": NETS("10.0.0.0/8")})
    r = _post_mcp(e, {"Authorization": "Bearer garbage"})
    assert r.status_code == 403 and r.json() == {"error": "forbidden"}  # not the 401 of the bearer check
    # the same request path stays open elsewhere
    assert httpx.get(f"{e.base}/healthz").status_code == 200


def test_mcp_allowed_from_listed_network(env_factory):
    e = env_factory(settings={"mcp_allowed_networks": NETS("127.0.0.0/8")})
    assert _post_mcp(e).status_code == 200


def test_mcp_allow_list_uses_xff_only_from_trusted_proxy(env_factory):
    e = env_factory(settings={"mcp_allowed_networks": NETS("10.0.0.0/8"), "trusted_proxies": NETS("127.0.0.1")})
    assert _post_mcp(e, {"X-Forwarded-For": "10.1.2.3"}).status_code == 200
    assert _post_mcp(e, {"X-Forwarded-For": "8.8.8.8"}).status_code == 403
    e2 = env_factory(settings={"mcp_allowed_networks": NETS("10.0.0.0/8")})  # no trusted proxy: header is not believed
    assert _post_mcp(e2, {"X-Forwarded-For": "10.1.2.3"}).status_code == 403


def test_notify_webhook_url_must_be_http():
    with pytest.raises(ValueError, match="NOTIFY_WEBHOOK_URL"):
        Settings.from_env({"IT_SUPPORT_NOTIFY_WEBHOOK_URL": "file:///etc/passwd"})
    assert Settings.from_env({"IT_SUPPORT_NOTIFY_WEBHOOK_URL": "https://h/x"}).notify_webhook_url == "https://h/x"
    assert "s3cr3t" not in repr(Settings.from_env({"IT_SUPPORT_NOTIFY_WEBHOOK_SECRET": "s3cr3t"}))


def test_example_toml_lists_every_setting_with_its_default():
    import dataclasses
    import re
    example = Path(__file__).resolve().parents[2] / "deploy" / "config.example.toml"
    text = example.read_text()
    for f in dataclasses.fields(Settings):
        if f.name != "extra":
            assert re.search(rf"^(# )?{f.name} = ", text, re.M), f"{f.name} missing from deploy/config.example.toml"
    assert Settings.from_env({"IT_SUPPORT_CONFIG": str(example)}) == Settings()


def test_component_guids_are_per_brand():
    default = Brand().component_guids
    assert default == ("BDBB3E62-89CE-58B1-92EA-106EF96CFF93", "82FBFA08-9A6A-5C93-9CBF-03B5CECF374A")  # derived, not the legacy pair
    acme = Brand("Acme Help", "Acme", "AcmeHelp", "acme-help.exe", "3F2B7C1E-8D4A-4E65-9B0F-6A1C2D3E4F50")
    other = Brand("Other Help", "Other", "OtherHelp", "other-help.exe", "11111111-2222-3333-4444-AAAAAAAAAAAA")
    assert len(set(default + acme.component_guids + other.component_guids)) == 6  # no GUID shared between brands
    assert acme.component_guids == ("3688A13E-B063-5E6A-A361-3129621F8826", "658B7AE7-5153-5D68-861F-2A260BC4059E")
    assert acme.component_guids[0] != acme.component_guids[1]


def test_component_guids_can_be_pinned_for_an_installed_fleet():
    s = Settings.from_env({"IT_SUPPORT_BRAND_UPGRADE_CODE": "3f2b7c1e-8d4a-4e65-9b0f-6a1c2d3e4f50",
                           "IT_SUPPORT_BRAND_SERVICE_COMPONENT_GUID": "aaaaaaaa-1111-4222-8333-444444444444",
                           "IT_SUPPORT_BRAND_ENROLL_COMPONENT_GUID": "bbbbbbbb-1111-4222-8333-444444444444"})
    assert s.brand.component_guids == ("AAAAAAAA-1111-4222-8333-444444444444", "BBBBBBBB-1111-4222-8333-444444444444")
    with pytest.raises(ValueError):
        Settings.from_env({"IT_SUPPORT_BRAND_SERVICE_COMPONENT_GUID": "nope"})


def test_removed_brand_state_dir_is_ignored_in_the_file(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('brand_state_dir = "Old"\n')
    assert Settings.from_env({"IT_SUPPORT_CONFIG": str(f)}).brand == Brand()


def test_link_reuse_window_is_range_checked():
    assert Settings.from_env({"IT_SUPPORT_LINK_REUSE_WINDOW_S": "0"}).link_reuse_window_s == 0
    assert Settings.from_env({}).link_reuse_window_s == 3600.0
    for bad in ("-1", "90000"):
        with pytest.raises(ValueError, match="link_reuse_window_s"):
            Settings.from_env({"IT_SUPPORT_LINK_REUSE_WINDOW_S": bad})


def test_same_ip_and_normalise_ip():
    assert same_ip("10.0.0.1", "10.0.0.1") and not same_ip("10.0.0.1", "10.0.0.2")
    assert same_ip("::ffff:10.0.0.1", "10.0.0.1") and normalise_ip("::ffff:10.0.0.1") == "10.0.0.1"
    assert not same_ip("?", "?") and not same_ip("testclient", "testclient") and not same_ip("?", "10.0.0.1")
    assert same_ip("2001:db8::1", "2001:db8::1")
    assert not same_ip("2001:db8::1", "2001:db8::2")  # same /64, still a different address
    assert normalise_ip("garbage") == "garbage"
