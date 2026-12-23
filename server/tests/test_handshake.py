# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Enrollment, proof of possession, rejection codes, replacement, revocation, capacity (PROTOCOL.md §A/§C)."""
from __future__ import annotations

import base64
import json

import httpx
import pytest

from conftest import OP_ALICE, PROJECT_NUM, new_daemon, run
from fake_daemon import FakeDaemon, Rejected, new_key, pub_b64
from test_prelogin_bodies import send


def test_enroll_bad_key_and_rate_limit(env):
    async def go():
        sk = new_key()
        r = await env.enroll(pubkey=pub_b64(sk), key="nope")
        assert r.status_code == 403 and r.json()["error"] == "bad_key"
        # the per-IP bad-key budget (5 / 10 min) is exhausted by repeated failures
        for _ in range(6):
            r = await env.enroll(pubkey=pub_b64(sk), key="nope")
        assert r.status_code == 429
        # even a correct key is refused from a blocked IP
        r = await env.enroll(pubkey=pub_b64(sk))
        assert r.status_code == 429
    run(go())


def test_enroll_ok_shape_and_reenroll_keeps_pc_id(env):
    async def go():
        sk = new_key()
        r = await env.enroll(machine_id="mm", pubkey=pub_b64(sk))
        body = r.json()
        assert r.status_code == 200
        assert body["pc_id"].startswith("pc_") and len(body["pc_id"]) == 3 + 26
        assert body["project_num"] == PROJECT_NUM
        assert body["ws_url"] == env.ws_base + "/tunnel" and body["heartbeat_s"] == 0
        r2 = await env.enroll(machine_id="mm", pubkey=pub_b64(sk))  # the same device key: idempotent
        assert r2.status_code == 200 and r2.json()["pc_id"] == body["pc_id"]
    run(go())


def test_enroll_with_another_key_for_a_known_machine_is_refused(env):
    """The install key ships in every MSI and machine_id is readable locally: neither may take over a PC's pc_id."""
    async def go():
        sk = new_key()
        pc_id = (await env.enroll(machine_id="mm", pubkey=pub_b64(sk))).json()["pc_id"]
        thief = new_key()
        r = await env.enroll(machine_id="mm", pubkey=pub_b64(thief))
        assert r.status_code == 409 and r.json()["error"] == "pc_exists" and "pc_id" not in r.json()
        assert env.relay.store.pc(pc_id)["pubkey"] == pub_b64(sk)
        # the real device still connects with its own key
        d = FakeDaemon(env.ws_base + "/tunnel", pc_id, sk, PROJECT_NUM)
        await d.connect()
        await d.close()
        # after the operator removed the PC and rotated the install key, the new key is accepted
        assert (await env.tool("support_pc_remove", {"pc": pc_id}))["data"]["removed"] is True
        env.relay.store.rotate_key()
        r = await env.enroll(machine_id="mm", pubkey=pub_b64(thief))
        assert r.status_code == 200 and r.json()["pc_id"] == pc_id
    run(go())


def test_enroll_bad_pubkey_rejected(env):
    async def go():
        r = await env.enroll(pubkey=base64.b64encode(b"short").decode())
        assert r.status_code == 400
    run(go())


def test_handshake_welcome_and_ping(env):
    async def go():
        d, pc_id = await new_daemon(env)
        w = await d.connect()
        assert w["t"] == "welcome" and w["update"] is None and "server_time" in w
        await d.wait_for(lambda: any(m["t"] == "ping" for m in d.received), 3)
        r = await env.tool("support_list_pcs", {})
        pcs = r["data"]["pcs"]
        assert pcs[0]["pc_id"] == pc_id and pcs[0]["online"] is True and pcs[0]["name"] == "WIN-TEST"
        await d.close()
        await _until_offline(env, pc_id)
    run(go())


async def _until_offline(env, pc_id):
    import asyncio
    for _ in range(100):
        if env.relay.registry.get(pc_id) is None:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("still online")


def test_bad_proof_is_4401(env):
    async def go():
        d, _ = await new_daemon(env)
        with pytest.raises(Rejected) as ei:
            await d.connect(bad_sig=True)
        assert ei.value.reason == "auth" and ei.value.code == 4401
    run(go())


def test_pop_is_bound_to_project_num(env):
    """A proof signed for another project number must not verify."""
    async def go():
        d, _ = await new_daemon(env)
        d.project_num = "9999"
        with pytest.raises(Rejected) as ei:
            await d.connect()
        assert ei.value.code == 4401
    run(go())


def test_unknown_pc_is_4404(env):
    async def go():
        d = FakeDaemon(f"{env.ws_base}/tunnel", "pc_" + "a" * 26, new_key(), PROJECT_NUM)
        with pytest.raises(Rejected) as ei:
            await d.connect()
        assert ei.value.reason == "unknown_pc" and ei.value.code == 4404
    run(go())


def test_bad_hello_is_rejected(env):
    async def go():
        d, _ = await new_daemon(env)
        with pytest.raises(Rejected) as ei:
            await d.connect(hello_extra={"proto": 2})
        assert ei.value.code == 4401
    run(go())


def test_duplicate_connection_newer_wins_old_gets_4409(env):
    async def go():
        d1, pc_id = await new_daemon(env)
        await d1.connect()
        d2 = FakeDaemon(d1.ws_url, pc_id, d1.sk, PROJECT_NUM)
        await d2.connect()
        await d1.wait_for(lambda: d1.closed.is_set(), 5)
        assert d1.close_code == 4409
        assert any(m["t"] == "reject" and m["reason"] == "replaced" for m in d1.received)
        assert env.relay.registry.get(pc_id) is not None
        await d2.close()
    run(go())


def test_revoked_pc_gets_4403_and_live_tunnel_is_dropped(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        r = await env.tool("support_pc_remove", {"pc": pc_id})
        assert r["data"]["removed"] is True and r["data"]["was_online"] is True
        await d.wait_for(lambda: d.closed.is_set(), 5)
        assert d.close_code == 4403
        d2 = FakeDaemon(d.ws_url, pc_id, d.sk, PROJECT_NUM)
        with pytest.raises(Rejected) as ei:
            await d2.connect()
        assert ei.value.reason == "revoked" and ei.value.code == 4403
        # a revoked PC does not come back by re-enrolling with the SAME key; it does after a rotation
        r = await env.enroll(machine_id=_machine_of(env, pc_id), pubkey=pub_b64(d.sk))
        assert r.status_code == 403 and r.json()["error"] == "revoked"
        env.relay.store.rotate_key()
        r = await env.enroll(machine_id=_machine_of(env, pc_id), pubkey=pub_b64(d.sk))
        assert r.status_code == 200 and r.json()["pc_id"] == pc_id
    run(go())


def _machine_of(env, pc_id):
    return env.relay.store._db.execute("SELECT machine_id FROM pcs WHERE pc_id=?", (pc_id,)).fetchone()[0]


def test_tunnel_capacity_cap(env_factory):
    env = env_factory(settings={"max_tunnels": 3, "enroll_per_min": 1000})

    async def go():
        ds = []
        for _ in range(3):
            d, _ = await new_daemon(env)
            await d.connect()
            ds.append(d)
        extra, _ = await new_daemon(env)
        with pytest.raises(Rejected) as ei:
            await extra.connect()
        assert ei.value.reason == "capacity"
        # an already-registered PC may still reconnect (replace) at the cap
        again = FakeDaemon(ds[0].ws_url, ds[0].pc_id, ds[0].sk, PROJECT_NUM)
        await again.connect()
        for d in ds + [again]:
            await d.close()
    run(go())


def test_welcome_carries_update_when_manifest_differs(env):
    (env.dist / "manifest.json").write_text(json.dumps({"version": "261101-new", "artifacts": [
        {"os": "windows", "arch": "amd64", "file": "it-support.exe", "sha256": "a" * 64, "size": 3}]}))

    async def go():
        d, _ = await new_daemon(env)
        w = await d.connect()
        assert w["update"] == {"version": "261101-new", "sha256": "a" * 64}
        await d.close()
        d2, _ = await new_daemon(env, version="261101-new")
        assert (await d2.connect())["update"] is None
        await d2.close()
    run(go())


def test_mass_idle_tunnels_stay_cheap(env_factory):
    """Many idle tunnels: the registry holds them, a heartbeat reaches them, nothing per-tunnel blocks the loop."""
    env = env_factory(settings={"max_tunnels": 1000, "enroll_per_min": 1000, "handshake_per_min": 1000})

    async def go():
        ds = []
        for i in range(60):
            d, _ = await new_daemon(env)
            await d.connect()
            ds.append(d)
        assert env.relay.registry.count() == 60
        r = await env.tool("support_list_pcs", {"online": True, "limit": 200})
        assert len(r["data"]["pcs"]) == 60
        for d in ds:
            await d.close()
    run(go())


def test_enroll_body_limits(env):
    async def go():
        async with httpx.AsyncClient() as c:
            assert (await c.post(f"{env.base}/enroll", content=b"{" )).status_code == 400
            assert (await c.post(f"{env.base}/enroll", json=[1, 2])).status_code == 400
            got = await send(env, "POST", "/enroll", {"Content-Length": "70000"})  # the head only: the relay does not read the body
            assert got[0] == 413 and json.loads(got[2])["error"] == "too_large", got
            assert (await c.post(f"{env.base}/enroll", json={"install_key": env.relay.store.install_key()})).status_code == 400
    run(go())


def test_replacing_a_tunnel_does_not_wait_for_the_old_sessions_end(env, monkeypatch):
    """Ending the old session can take ~25 s (daemon stop + recorder finalisation): welcome must not wait for it."""
    import asyncio
    import time

    from conftest import FakeRecorder

    async def go():
        d1, pc_id = await new_daemon(env)
        await d1.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "replace me"}))["data"]["session_id"]
        monkeypatch.setattr(FakeRecorder, "stop", lambda self, timeout=10.0: time.sleep(1.5))
        # The relay closes the old socket right after writing the 4409 frame (uvicorn does not wait for the peer's close
        # reply). A daemon that is still writing tiles at that moment makes the kernel answer with an RST, and the client
        # then sees 1006 instead of the close frame (BrokenPipe / ConnectionReset on its side). Stop d1's tile stream first
        # and let it finish: everything it sent is read by the relay long before the retire (>= 1.5 s of recorder stop).
        d1.stream_allowed = False
        if d1._stream is not None:
            d1._stream.cancel()
            await asyncio.gather(d1._stream, return_exceptions=True)
        d2 = FakeDaemon(d1.ws_url, pc_id, d1.sk, PROJECT_NUM)
        t0 = time.monotonic()
        await d2.connect()
        assert time.monotonic() - t0 < 1.0, "welcome waited for the old session's recorder"
        s = env.relay.sessions.get(sid)
        assert s.state == "ended" and s.end_reason == "tunnel_replaced"
        assert "reason=tunnel_replaced" in env.journal()
        assert env.relay.sessions.for_pc(pc_id) is None  # the new connection already sees the PC as free
        await d1.wait_for(lambda: d1.closed.is_set(), 5)
        assert d1.close_code == 4409
        await d2.close()
    run(go())


def test_failed_welcome_does_not_leave_a_dead_tunnel_in_the_registry(env, monkeypatch):
    from it_support import tunnel as tunnel_mod

    real = tunnel_mod.Tunnel.send_json

    async def fail_welcome(self, obj):
        if obj.get("t") == "welcome":
            raise tunnel_mod.TunnelClosed("peer gone")
        return await real(self, obj)
    monkeypatch.setattr(tunnel_mod.Tunnel, "send_json", fail_welcome)

    async def go():
        d, pc_id = await new_daemon(env)
        with pytest.raises(Exception):
            await d.connect()
        for _ in range(50):
            if env.relay.registry.count() == 0:
                break
            await __import__("asyncio").sleep(0.05)
        assert env.relay.registry.count() == 0 and env.relay.registry.get(pc_id) is None
        assert len(env.relay.tunnel_slots) == 0
    run(go())
