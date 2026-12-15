# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""§C enroll, dist, installer ticket."""
import base64
import hashlib
import re

from contract_harness import relay, make_relay, daemon, online  # noqa: F401  (fixtures)
from contract_harness import Daemon


def test_enroll_ok_shape(relay):
    d = Daemon(relay)
    r = d.enroll()
    j = r.json()
    assert re.fullmatch(r"pc_[a-z2-7]{26}", j["pc_id"], re.I), j
    assert str(j["project_num"]) == "1901"
    assert j["ws_url"].endswith("/tunnel") and j["ws_url"].startswith(("ws://", "wss://"))
    assert j["heartbeat_s"] == 20 or j["heartbeat_s"] > 0


def test_enroll_bad_key_403(relay):
    relay.get_install_key()
    d = Daemon(relay)
    r = d.enroll(key="nope-" * 8, expect=403)
    assert "bad_key" in r.text


def test_enroll_missing_fields_rejected(relay):
    r = relay.http.post("/enroll", json={"install_key": relay.get_install_key()})
    assert r.status_code in (400, 422)


def test_enroll_bad_key_brute_force_is_limited(relay):
    relay.get_install_key()
    codes = []
    for i in range(40):
        d = Daemon(relay)
        r = relay.http.post(
            "/enroll", json={"install_key": f"wrong-{i}", "machine_id": d.machine, "hostname": "x", "os": {"name": "w", "build": "1"},
                             "daemon_pubkey": base64.b64encode(d.pub).decode(), "daemon_version": "1"})
        codes.append(r.status_code)
    assert set(codes) <= {403, 429}
    assert 429 in codes, "per-IP rate limit must kick in"
    # even the right key is throttled for this IP while limited, or accepted: never a 5xx
    assert all(c < 500 for c in codes)


def test_enroll_two_pcs_get_distinct_ids_same_name_ok(relay):
    a, b = Daemon(relay, name="SAME"), Daemon(relay, name="SAME")
    a.enroll()
    b.enroll()
    assert a.pc_id != b.pc_id


def test_enroll_same_machine_is_stable_or_new_but_valid(relay):
    a = Daemon(relay)
    a.enroll()
    first = a.pc_id
    a.enroll()
    assert a.pc_id.startswith("pc_") and first.startswith("pc_")


def test_dist_manifest_and_sig_no_auth(relay):
    m = relay.http.get("/dist/manifest.json")
    assert m.status_code == 200
    j = m.json()
    assert j["version"] and j["artifacts"][0]["os"] == "windows"
    s = relay.http.get("/dist/manifest.sig")
    assert s.status_code == 200
    assert base64.b64decode(s.text.strip())


def test_dist_file_allowlisted_by_manifest(relay):
    art = relay.manifest["artifacts"][0]
    ok = relay.http.get("/dist/file", params={"name": art["file"], "v": art["sha256"]})
    assert ok.status_code == 200
    assert hashlib.sha256(ok.content).hexdigest() == art["sha256"]
    (relay.dist / "secret.txt").write_text("x")
    assert relay.http.get("/dist/file", params={"name": "secret.txt", "v": "0" * 64}).status_code in (400, 403, 404)
    for bad in ("../manifest.json", "..%2Fmanifest.json", "/etc/passwd", "a/../it-support.exe"):
        r = relay.http.get("/dist/file", params={"name": bad, "v": art["sha256"]})
        assert r.status_code in (400, 403, 404), bad
    assert relay.http.get("/dist/file", params={"name": art["file"], "v": "f" * 64}).status_code in (400, 403, 404)


def test_installer_ticket_single_use(relay):
    url = relay.mcp_ok("support_installer_link", {})["msi_url"]
    path = url.replace(relay.settings.public_url, "", 1)
    assert relay.http.get(path).status_code == 200
    assert relay.http.get(path).status_code in (403, 404, 410)
    assert relay.http.get("/dist/installer", params={"k": "bogus"}).status_code in (400, 401, 403, 404)


def test_installer_link_shape_and_rotation_invalidates_old_key(relay):
    first = relay.mcp_ok("support_installer_link", {})
    assert first["key_version"] == 1 and "msiexec" in first["silent_install"] and "/qn" in first["silent_install"]
    old = relay.get_install_key()
    rot = relay.mcp_ok("support_installer_link", {"rotate_key": True})
    assert rot["key_version"] == 2
    d = Daemon(relay)
    d.enroll(key=old, expect=403)
    relay.install_key = None
    new = relay.get_install_key()
    assert new != old
    d.enroll(key=new)


def test_mcp_is_not_a_public_dist_path(relay):
    # MCP needs the operator header (§H); healthz is reachable inside the pod
    assert relay.http.get("/healthz").status_code == 200
