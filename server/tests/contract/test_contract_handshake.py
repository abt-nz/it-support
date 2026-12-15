# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""§A handshake, PoP, rejection codes, heartbeat, replacement, revocation."""
import base64
import json
import time

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from contract_harness import relay, make_relay, daemon, online  # noqa: F401  (fixtures)
from contract_harness import OP1, Daemon, PROJECT


def _code(ws):
    """Drain until closed; return the close code and any reject reason seen."""
    reason = None
    try:
        while True:
            m = ws.recv(timeout=5)
            if isinstance(m, str):
                j = json.loads(m)
                if j.get("t") == "reject":
                    reason = j.get("reason")
    except ConnectionClosed as e:
        return (e.rcvd.code if e.rcvd else None), reason


def test_challenge_nonce_is_32_bytes_and_fresh(daemon):
    nonces = []
    for _ in range(2):
        ws = connect(daemon.relay.ws_url())
        ws.send(json.dumps(daemon.hello()))
        m = json.loads(ws.recv(timeout=5))
        assert m["t"] == "challenge"
        nonces.append(base64.b64decode(m["nonce"]))
        ws.close()
    assert all(len(n) == 32 for n in nonces) and nonces[0] != nonces[1]


def test_welcome_on_valid_pop(daemon):
    w = daemon.connect()
    assert w["t"] == "welcome" and w["heartbeat_s"] > 0 and "server_time" in w
    assert "update" in w


def test_welcome_update_null_when_current_and_set_when_different(relay):
    cur = Daemon(relay)
    cur.version = relay.manifest["version"]
    cur.enroll()
    assert cur.connect()["update"] is None
    cur.close()
    old = Daemon(relay)
    old.version = "0.0.1"
    old.enroll()
    u = old.connect()["update"]
    assert u["version"] == relay.manifest["version"]
    assert u["sha256"] == relay.manifest["artifacts"][0]["sha256"]
    old.close()


def test_pop_wrong_key_rejected_4401(daemon):
    ws, m = daemon.handshake(sig_key=Ed25519PrivateKey.generate())
    code, reason = (4401, "x") if m.get("t") == "reject" and _code(ws)[0] == 4401 else _code(ws)
    assert m.get("t") == "reject", m
    assert code == 4401


def test_pop_signature_bound_to_project_num(daemon):
    ws, m = daemon.handshake(project="9999")
    assert m.get("t") == "reject", m
    assert _code(ws)[0] == 4401


def test_pop_signature_bound_to_pc_id_and_domain(daemon):
    ws = connect(daemon.relay.ws_url())
    ws.send(json.dumps(daemon.hello()))
    n = base64.b64decode(json.loads(ws.recv(timeout=5))["nonce"])
    for payload in (b"other-service-pop-v1:" + n + daemon.pc_id.encode() + b"\n" + PROJECT.encode(),
                    b"abt-support-pop-v1:" + n + daemon.pc_id.encode() + PROJECT.encode(),  # no newline
                    b"abt-support-pop-v1:" + n):
        ws2 = connect(daemon.relay.ws_url())
        ws2.send(json.dumps(daemon.hello()))
        json.loads(ws2.recv(timeout=5))
        ws2.send(json.dumps({"t": "proof", "sig": base64.b64encode(daemon.key.sign(payload)).decode()}))
        assert json.loads(ws2.recv(timeout=5))["t"] == "reject"
        assert _code(ws2)[0] == 4401
    ws.close()


def test_pop_replayed_signature_with_other_nonce_rejected(daemon):
    ws = connect(daemon.relay.ws_url())
    ws.send(json.dumps(daemon.hello()))
    n1 = base64.b64decode(json.loads(ws.recv(timeout=5))["nonce"])
    sig1 = daemon.sign(n1)
    ws.close()
    ws = connect(daemon.relay.ws_url())
    ws.send(json.dumps(daemon.hello()))
    json.loads(ws.recv(timeout=5))
    ws.send(json.dumps({"t": "proof", "sig": sig1}))
    assert json.loads(ws.recv(timeout=5))["t"] == "reject"
    assert _code(ws)[0] == 4401


def test_garbage_proof_and_bad_hello_4401(daemon):
    ws = connect(daemon.relay.ws_url())
    ws.send(json.dumps(daemon.hello()))
    ws.recv(timeout=5)
    ws.send(json.dumps({"t": "proof", "sig": "!!!not-b64"}))
    assert _code(ws)[0] == 4401
    ws = connect(daemon.relay.ws_url())
    ws.send("{not json")
    assert _code(ws)[0] in (4401, 1002, 1003, 1008)
    ws = connect(daemon.relay.ws_url())
    h = daemon.hello()
    h["proto"] = 99
    ws.send(json.dumps(h))
    assert _code(ws)[0] == 4401


def test_unknown_pc_4404(relay):
    d = Daemon(relay)
    d.pc_id = "pc_" + "a" * 26
    ws, m = d.handshake()
    assert m["t"] == "reject" and m["reason"] == "unknown_pc"
    assert _code(ws)[0] == 4404


def test_no_proof_times_out_closed(daemon):
    ws = connect(daemon.relay.ws_url())
    ws.send(json.dumps(daemon.hello()))
    ws.recv(timeout=5)
    t0 = time.time()
    code, _ = _code(ws)
    assert time.time() - t0 < 10 and code in (4401, 1000, 1008, 1001, 1013, 1011)


def test_no_hello_times_out_closed(relay):
    ws = connect(relay.ws_url())
    t0 = time.time()
    _code(ws)
    assert time.time() - t0 < 10


def test_duplicate_connection_newer_wins_old_gets_4409(daemon):
    daemon.connect()
    old_ws = daemon.ws
    daemon.stop = False
    ws2, m = daemon.handshake()
    assert m["t"] == "welcome"
    code = daemon.wait_closed(10)
    assert code == 4409
    reasons = [x.get("reason") for x in daemon.msgs if x.get("t") == "reject"]
    assert reasons in ([], ["replaced"])
    # the new one is the live tunnel
    pcs = daemon.relay.mcp_ok("support_list_pcs", {})["pcs"]
    assert [p["online"] for p in pcs if p["pc_id"] == daemon.pc_id] == [True]
    ws2.close()


def test_revoked_gets_4403_only_after_valid_proof(daemon):
    relay = daemon.relay
    daemon.connect()
    relay.mcp_ok("support_pc_remove", {"pc": daemon.pc_id})
    daemon.wait_closed(10)  # the live tunnel of a removed PC is closed
    ws, m = daemon.handshake()
    assert m["t"] == "reject", m
    assert _code(ws)[0] == 4403


def test_revoked_pc_with_wrong_proof_does_not_learn_revoked(daemon):
    daemon.relay.mcp_ok("support_pc_remove", {"pc": daemon.pc_id})
    ws, m = daemon.handshake(sig_key=Ed25519PrivateKey.generate())
    if m.get("t") == "reject":
        assert m.get("reason") != "revoked"
        assert _code(ws)[0] != 4403


def test_pc_removed_cannot_enroll_with_old_install_key(daemon):
    relay = daemon.relay
    relay.mcp_ok("support_pc_remove", {"pc": daemon.pc_id})
    d2 = Daemon(relay)
    d2.machine = daemon.machine
    d2.enroll(key=relay.get_install_key(), expect=403)


def test_heartbeat_ping_pong_and_dead_tunnel_dropped(make_relay):
    r = make_relay(heartbeat_s=0.4, dead_after_s=1.5)
    d = Daemon(r)
    d.enroll()
    d.connect()
    ping = d.wait_msg("ping", timeout=5)
    assert "ts" in ping
    d.stop = True  # stop answering pings
    t0 = time.time()
    while time.time() - t0 < 10:
        pcs = r.mcp_ok("support_list_pcs", {})["pcs"]
        if not pcs[0]["online"]:
            break
        time.sleep(0.2)
    else:
        pytest.fail("silent tunnel never dropped")


def test_tunnel_capacity_limit(make_relay):
    r = make_relay(max_tunnels=2)
    ds = []
    for i in range(3):
        d = Daemon(r, name=f"P{i}")
        d.enroll()
        ds.append(d)
    ds[0].connect()
    ds[1].connect()
    ws, m = ds[2].handshake()
    assert m["t"] == "reject" and _code(ws)[0] == 1013
    for d in ds:
        d.close()
