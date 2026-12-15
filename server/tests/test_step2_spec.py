# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Spec tests: settings loading (env + TOML), /mcp network allow-list, X-Forwarded-For trust, enroll project_num."""
from __future__ import annotations

import ipaddress
from pathlib import Path

import httpx
import pytest

from conftest import run
from it_support.config import Settings

BODY = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}


def mcp_status(env, headers: dict | None = None) -> int:
    h = {**env.headers(), **(headers or {})}
    with httpx.Client(timeout=10) as c:
        return c.post(f"{env.base}/mcp", headers=h, json=BODY).status_code


def net(*cidrs: str):
    return tuple(ipaddress.ip_network(c) for c in cidrs)


# -- settings
def test_defaults():
    s = Settings.from_env({})
    assert s.instance_id == "1"
    assert s.data_dir.is_relative_to("/var/lib/it-support")
    assert s.storage_dir.is_relative_to("/var/lib/it-support")
    assert s.dist_dir.is_relative_to("/var/lib/it-support")


def test_env_values_are_read():
    s = Settings.from_env({"IT_SUPPORT_INSTANCE_ID": "7", "IT_SUPPORT_DATA_DIR": "/x/d", "IT_SUPPORT_PUBLIC_URL": "https://a.example"})
    assert s.instance_id == "7" and s.data_dir == Path("/x/d") and s.public_url == "https://a.example"


def test_toml_file_is_read(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('instance_id = "9"\nstorage_dir = "/t/s"\n')
    s = Settings.from_env({"IT_SUPPORT_CONFIG": str(f)})
    assert s.instance_id == "9" and s.storage_dir == Path("/t/s")


def test_env_overrides_toml(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('instance_id = "9"\ndist_dir = "/t/dist"\n')
    s = Settings.from_env({"IT_SUPPORT_CONFIG": str(f), "IT_SUPPORT_INSTANCE_ID": "3"})
    assert s.instance_id == "3" and s.dist_dir == Path("/t/dist")


def test_unknown_toml_key_names_it(tmp_path):
    f = tmp_path / "c.toml"
    f.write_text('instance_id = "9"\nbogus_key_xyz = 1\n')
    with pytest.raises(Exception, match="bogus_key_xyz"):
        Settings.from_env({"IT_SUPPORT_CONFIG": str(f)})


def test_open_wait_must_exceed_consent_plus_20():
    base = {"IT_SUPPORT_CONSENT_TIMEOUT_S": "60"}
    for bad in ("80", "79", "10"):
        with pytest.raises(ValueError):
            Settings.from_env({**base, "IT_SUPPORT_OPEN_WAIT_S": bad})
    assert Settings.from_env({**base, "IT_SUPPORT_OPEN_WAIT_S": "81"}).open_wait_s == 81.0


# -- /mcp allow-list
def test_mcp_outside_allowed_networks_is_403(env_factory):
    env = env_factory(settings={"mcp_allowed_networks": net("10.0.0.0/8")})
    assert mcp_status(env) == 403


def test_mcp_inside_allowed_networks_not_403(env_factory):
    env = env_factory(settings={"mcp_allowed_networks": net("127.0.0.0/8")})
    assert mcp_status(env) != 403


def test_xff_ignored_when_peer_not_trusted(env_factory):
    # allowed 10/8, peer is 127.0.0.1 (untrusted): a spoofed XFF inside the allow-list must not help
    env = env_factory(settings={"mcp_allowed_networks": net("10.0.0.0/8")})
    assert mcp_status(env, {"X-Forwarded-For": "10.1.2.3"}) == 403


def test_xff_ignored_when_trusted_proxies_elsewhere(env_factory):
    env = env_factory(settings={"mcp_allowed_networks": net("10.0.0.0/8"), "trusted_proxies": net("192.168.0.0/16")})
    assert mcp_status(env, {"X-Forwarded-For": "10.1.2.3"}) == 403


def test_xff_honoured_when_peer_trusted_allowed(env_factory):
    env = env_factory(settings={"mcp_allowed_networks": net("10.0.0.0/8"), "trusted_proxies": net("127.0.0.1/32")})
    assert mcp_status(env, {"X-Forwarded-For": "10.1.2.3"}) != 403


def test_xff_honoured_when_peer_trusted_denied(env_factory):
    # peer 127.0.0.1 is inside the allow-list, but the real client (via trusted proxy) is not
    env = env_factory(settings={"mcp_allowed_networks": net("127.0.0.0/8"), "trusted_proxies": net("127.0.0.1/32")})
    assert mcp_status(env, {"X-Forwarded-For": "8.8.8.8"}) == 403


# -- enroll
def test_enroll_answer_project_num_equals_instance_id(env_factory):
    from fake_daemon import new_key, pub_b64

    env = env_factory(settings={"instance_id": "4242"})
    r = run(env.enroll(pubkey=pub_b64(new_key())))
    assert r.status_code == 200, r.text
    assert r.json()["project_num"] == env.settings.instance_id == "4242"
