# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The admin pool API (auth/admin.py + pools.py) over HTTP on a real relay: the gate, the pool life cycle, enroll by pool key, orphans and assign,
migrate-legacy, principals/end, the journal lines and the webhook (agent_id on every event, pool_closed, pc_orphaned)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import uuid

import httpx
import pytest
from fastapi import Request
from fastapi.responses import JSONResponse

from conftest import OP_ALICE, OP_BOB, PROJECT_NUM, new_daemon, run
from fake_daemon import FakeDaemon, new_key, pub_b64
from gw_helpers import Gateway
from it_support.auth import Operator
from it_support.config import parse_networks
from test_jobs import until
from test_requests import FEATS, LOGIN, NAME, SECRET, SID, rdaemon

ADMIN = "adm-" + "q" * 40
ADMIN_HASH = hashlib.sha256(ADMIN.encode()).hexdigest()
GW = Gateway()
ALICE_G = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"  # a gateway user: not a row of the operators table
HOOK = {"notify_webhook_url": "http://hook/notify"}


def make(env_factory, modes="bearer,gateway", **extra):
    env = env_factory(settings={"admin_token_sha256": ADMIN_HASH, "admin_allowed_networks": parse_networks("127.0.0.0/8"), "auth_modes": modes,
                                "identity_pubkeys": GW.pub_b64, **HOOK, **extra})
    env.notes = []
    env.calls = []  # every delivery attempt with the status it got
    env.hook_status = 200  # a test may set another status: the webhook refuses (and records) every call until it is set back

    @env.hook.post("/notify")
    async def notify(request: Request):
        raw = await request.body()
        env.calls.append({"body": json.loads(raw), "status": env.hook_status})
        if env.hook_status < 400:
            env.notes.append(json.loads(raw))
        return JSONResponse({"ok": env.hook_status < 400}, status_code=env.hook_status)

    return env


def adm(env, method, path, body=None, token=ADMIN) -> httpx.Response:
    h = {"Authorization": f"Bearer {token}"} if token else {}
    return httpx.request(method, f"{env.base}{path}", headers=h, timeout=10, **({"json": body} if body is not None else {}))


async def aadm(env, method, path, body=None, token=ADMIN) -> httpx.Response:
    """`adm` off the test's loop: the fake daemon lives on it and must keep answering while the relay ends sessions."""
    return await asyncio.to_thread(adm, env, method, path, body, token)


def put_pool(env, agent):
    r = adm(env, "PUT", f"/admin/pools/{agent}")
    assert r.status_code == 200, r.text
    return env.relay.store.pool_by_agent(agent)


async def pool_daemon(env, agent, *, machine_id=None, key=None, features=None, connect=True, **kw):
    """Enroll a PC with the install key of ``agent``'s pool; (daemon, pc_id)."""
    sk = new_key()
    pool = env.relay.store.pool_by_agent(agent)
    r = await env.enroll(machine_id=machine_id or f"m-{uuid.uuid4().hex[:8]}", hostname="WIN-" + agent[:6].upper(), pubkey=pub_b64(sk),
                         key=key if key is not None else pool["install_key"])
    assert r.status_code == 200, r.text
    pc_id = r.json()["pc_id"]
    d = FakeDaemon(f"{env.ws_base}/tunnel", pc_id, sk, PROJECT_NUM, hostname="WIN-" + agent[:6].upper(), **({"features": features} if features else {}), **kw)
    if connect:
        await d.connect()
    return d, pc_id


# ------------------------------------------------------------------ the gate
ROUTES = (("GET", "/admin/pools", None), ("PUT", "/admin/pools/a", None), ("POST", "/admin/pools/a/suspend", {"reason": "r"}),
          ("POST", "/admin/pools/a/resume", None), ("POST", "/admin/pools/a/close", {"reason": "r"}), ("GET", "/admin/orphans", None),
          ("POST", "/admin/pcs/pc_" + "a" * 26 + "/assign", {"agent_id": "a"}), ("POST", "/admin/migrate-legacy", {"agent_id": "a"}),
          ("POST", "/admin/principals/end", {"user_id": ALICE_G, "agent_id": None}))


@pytest.mark.parametrize("method,path,body", ROUTES)
def test_every_pool_route_is_behind_the_admin_gate(env_factory, method, path, body):
    off = env_factory()  # no admin token set: the API is off
    assert adm(off, method, path, body).status_code == 404
    env = make(env_factory)
    assert adm(env, method, path, body, token=None).status_code == 401
    assert adm(env, method, path, body, token="wrong").status_code == 401
    # the operator bearer is not the admin token; a gateway header is not a credential here
    assert adm(env, method, path, body, token=env.token_for(OP_ALICE)).status_code == 401
    assert env.relay.store.pools() == []


def test_every_pool_change_is_journaled_in_the_audit_log(env_factory, caplog):
    import logging
    env = make(env_factory)
    with caplog.at_level(logging.INFO, logger="support.audit"):
        adm(env, "PUT", "/admin/pools/a")
        adm(env, "POST", "/admin/pools/a/suspend", {"reason": "abuse"})
        adm(env, "POST", "/admin/pools/a/resume")
        adm(env, "POST", "/admin/pools/a/close", {"reason": "gone"})
    events = [json.loads(r.getMessage())["event"] for r in caplog.records if r.getMessage().startswith("{")]
    for want in ("admin_pool_put", "pool_created", "admin_pool_suspend", "pool_suspended", "admin_pool_resume", "pool_resumed", "admin_pool_close", "pool_closed"):
        assert want in events, (want, events)


# ------------------------------------------------------------------ life cycle
def test_put_creates_once_and_a_closed_agent_stays_closed(env_factory):
    env = make(env_factory)
    assert adm(env, "PUT", "/admin/pools/agent-1").json() == {"agent_id": "agent-1", "state": "active", "created": True}
    assert adm(env, "PUT", "/admin/pools/agent-1").json() == {"agent_id": "agent-1", "state": "active", "created": False}
    assert adm(env, "POST", "/admin/pools/agent-1/close", {"reason": "bye"}).status_code == 200
    r = adm(env, "PUT", "/admin/pools/agent-1")
    assert r.status_code == 409 and r.json()["error"] == "pool_closed"
    assert adm(env, "PUT", "/admin/pools/-bad").status_code == 400 and adm(env, "PUT", "/admin/pools/" + "x" * 129).status_code == 400
    assert adm(env, "POST", "/admin/pools/nope/suspend", {"reason": "r"}).status_code == 404
    assert adm(env, "POST", "/admin/pools/agent-1/resume").json()["error"] == "pool_closed"


def test_put_of_a_suspended_pool_is_refused_and_does_not_resume_it(env_factory):
    env = make(env_factory)
    put_pool(env, "a")
    assert adm(env, "POST", "/admin/pools/a/suspend", {"reason": "abuse"}).status_code == 200
    r = adm(env, "PUT", "/admin/pools/a")
    assert r.status_code == 409 and r.json()["error"] == "pool_suspended"
    assert env.relay.store.pool_by_agent("a")["state"] == "suspended"  # still suspended
    assert adm(env, "POST", "/admin/pools/a/resume").status_code == 200
    assert adm(env, "PUT", "/admin/pools/a").json() == {"agent_id": "a", "state": "active", "created": False}


def test_list_shows_state_reason_counts_and_online(env_factory):
    env = make(env_factory)
    put_pool(env, "a")
    put_pool(env, "b")
    adm(env, "POST", "/admin/pools/b/suspend", {"reason": "abuse"})

    async def go():
        d, _pc = await pool_daemon(env, "a")
        await pool_daemon(env, "a", connect=False)
        await until(lambda: env.relay.registry.count() == 1)
        rows = {r["agent_id"]: r for r in adm(env, "GET", "/admin/pools").json()}
        assert rows["a"]["pcs"] == 2 and rows["a"]["online"] == 1 and rows["a"]["state"] == "active" and rows["a"]["state_reason"] is None
        assert rows["b"]["state"] == "suspended" and rows["b"]["state_reason"] == "abuse" and rows["b"]["pcs"] == 0 and rows["b"]["state_since"] > 0
        await d.close()
    run(go())


def test_the_gateway_call_creates_the_pool_and_refuses_a_closed_or_suspended_one(env_factory):
    env = make(env_factory)
    call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "support_list_pcs", "arguments": {}}}
    raw = json.dumps(call, separators=(",", ":")).encode()

    def gcall(agent):
        h = GW.signed("POST", "/mcp", raw, token=GW.delegated(agent_id=agent))
        return httpx.post(f"{env.base}/mcp", content=raw, headers={"Content-Type": "application/json", **h}, timeout=10)
    assert env.relay.store.pool_by_agent("g1") is None
    gcall("g1")
    assert env.relay.store.pool_by_agent("g1")["state"] == "active"  # created by the first verified call
    adm(env, "POST", "/admin/pools/g1/suspend", {"reason": "r"})
    r = gcall("g1")
    assert r.status_code == 403 and "pool_suspended" in r.text
    adm(env, "POST", "/admin/pools/g1/resume")
    assert "pool_" not in gcall("g1").text.replace("pools_unavailable", "")
    adm(env, "POST", "/admin/pools/g1/close", {"reason": "r"})
    r = gcall("g1")
    assert r.status_code == 403 and "pool_closed" in r.text and env.relay.store.pool_by_agent("g1")["state"] == "closed"  # a tombstone, not re-created
    assert len(env.relay.store.pools()) == 1


# ------------------------------------------------------------------ enroll: the key selects the pool
def test_enroll_by_pool_key_by_state(env_factory):
    env = make(env_factory)
    a, b = put_pool(env, "a"), put_pool(env, "b")

    async def go():
        sk = new_key()
        r = await env.enroll(machine_id="m1", pubkey=pub_b64(sk), key=a["install_key"])
        assert r.status_code == 200
        assert env.relay.store.pc(r.json()["pc_id"])["pool_id"] == a["pool_id"]
        # the same machine with another pool's key: a NEW row, the first one untouched
        r2 = await env.enroll(machine_id="m1", pubkey=pub_b64(new_key()), key=b["install_key"])
        assert r2.status_code == 200 and r2.json()["pc_id"] != r.json()["pc_id"]
        assert env.relay.store.pc(r.json()["pc_id"])["pool_id"] == a["pool_id"] and env.relay.store.pc(r2.json()["pc_id"])["pool_id"] == b["pool_id"]
        # a suspended pool: 403 pool_suspended (not bad_key); nothing is created
        adm(env, "POST", "/admin/pools/b/suspend", {"reason": "r"})
        n = len(env.relay.store.pcs(True))
        r3 = await env.enroll(machine_id="m9", pubkey=pub_b64(new_key()), key=b["install_key"])
        assert r3.status_code == 403 and r3.json() == {"error": "pool_suspended"} and len(env.relay.store.pcs(True)) == n
        adm(env, "POST", "/admin/pools/b/resume")
        assert (await env.enroll(machine_id="m9", pubkey=pub_b64(new_key()), key=b["install_key"])).status_code == 200
        # closed and unknown keys: bad_key
        adm(env, "POST", "/admin/pools/b/close", {"reason": "r"})
        for key in (b["install_key"], "0" * 64, ""):
            r4 = await env.enroll(machine_id="m8", pubkey=pub_b64(new_key()), key=key)
            assert r4.status_code == 403 and r4.json() == {"error": "bad_key"}
    run(go())


def test_the_global_key_enrolls_pool_less_pcs_in_bearer_mode_and_nothing_in_gateway_only_mode(env_factory):
    env = make(env_factory, modes="bearer,gateway")
    run(_global_enroll(env, expect=200))
    assert [p["pool_id"] for p in env.relay.store.pcs(True)] == [None]
    gw = make(env_factory, modes="gateway")
    run(_global_enroll(gw, expect=403))
    assert gw.relay.store.pcs(True) == []
    put_pool(gw, "a")  # a pool's key still works in gateway-only mode

    async def go():
        r = await gw.enroll(machine_id="m", pubkey=pub_b64(new_key()), key=gw.relay.store.pool_by_agent("a")["install_key"])
        assert r.status_code == 200
    run(go())


async def _global_enroll(env, expect):
    r = await env.enroll(machine_id="m", pubkey=pub_b64(new_key()))
    assert r.status_code == expect, r.text


def test_quick_enroll_takes_the_tickets_pool(env_factory):
    env = make(env_factory)
    a = put_pool(env, "a")
    t, _ = env.relay.store.quick_issue(issuer_id=ALICE_G, issuer_name="A", kind="manual", purpose="why", ttl_s=60, max_pending=5, pool_id=a["pool_id"])

    async def go():
        async with httpx.AsyncClient() as c:
            r = await c.post(f"{env.base}/enroll", json={"quick_ticket": t, "hostname": "QH", "daemon_pubkey": pub_b64(new_key()), "os": {}})
        assert r.status_code == 200 and r.json()["quick"] is True
        assert env.relay.store.pc(r.json()["pc_id"])["pool_id"] == a["pool_id"]
    run(go())


# ------------------------------------------------------------------ suspend / close act on the live relay
async def bearer_session(env, pc_id, user=OP_ALICE):
    r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "pool test"}, user=user)
    assert not r["isError"], r["text"]
    return env.relay.sessions.get(r["data"]["session_id"])


def test_suspend_ends_live_sessions_and_keeps_the_pcs_and_the_key(env_factory):
    env = make(env_factory)
    a = put_pool(env, "a")

    async def go():
        d, pc_id = await pool_daemon(env, "a")
        s = await bearer_session(env, pc_id)
        r = (await aadm(env, "POST", "/admin/pools/a/suspend", {"reason": "abuse"}))
        assert r.status_code == 200 and r.json()["state"] == "suspended" and r.json()["sessions"] == 1 and r.json()["changed"] is True
        await until(lambda: s.state == "ended")
        assert s.end_reason == "pool_suspended"
        assert env.relay.store.pc(pc_id)["pool_id"] == a["pool_id"] and env.relay.store.pool_by_agent("a")["install_key"] == a["install_key"]
        assert (await aadm(env, "POST", "/admin/pools/a/suspend", {"reason": "abuse"})).json()["changed"] is False
        assert "SESSION_END" in env.journal() and "pool_suspended" in env.journal()
        await d.close()
    run(go())


def test_close_ends_everything_orphans_the_pcs_and_tells_the_webhook(env_factory):
    env = make(env_factory)
    put_pool(env, "a")

    async def go():
        d, pc_id = await pool_daemon(env, "a")
        d2, pc2 = await pool_daemon(env, "a", connect=False)
        env.relay.store.revoke(pc2)
        s = await bearer_session(env, pc_id)
        env.relay.requests.store.responsible_add("r1", "R", "x", 0, env.relay.store.pool_by_agent("a")["pool_id"])
        op = Operator(ALICE_G, "Alice", None, "a")
        await env.on_relay_loop(lambda: _mk_push(env, op))
        r = (await aadm(env, "POST", "/admin/pools/a/close", {"reason": "agent removed"}))
        assert r.status_code == 200, r.text
        j = r.json()
        assert j["state"] == "closed" and j["pcs_orphaned"] == 2 and j["sessions"] == 1 and j["mcp_sessions"] == 1
        assert s.state == "ended" and s.end_reason == "pool_closed"
        pool = env.relay.store.pool_by_agent("a")
        assert pool["state"] == "closed" and pool["state_reason"] == "agent removed" and pool["install_key"] == ""
        assert env.relay.store._db.execute("SELECT COUNT(*) FROM support_responsibles WHERE pool_id=?", (pool["pool_id"],)).fetchone()[0] == 0
        for pid in (pc_id, pc2):
            row = env.relay.store.pc(pid)
            assert row["pool_id"] is None and row["former_agent_id"] == "a"
        assert env.relay.mcp_push.by_id == {}
        orphans = {o["pc_id"]: o for o in (await aadm(env, "GET", "/admin/orphans")).json()}
        assert set(orphans) == {pc_id, pc2} and orphans[pc_id]["former_agent_id"] == "a" and orphans[pc_id]["online"] is True and orphans[pc2]["state"] == "revoked"
        assert set(orphans[pc_id]) >= {"pc_id", "name", "hostname", "last_seen", "online", "former_agent_id"}
        assert "PC_ORPHANED" in env.journal() and "former_agent_id=a" in env.journal()
        await until(lambda: len([n for n in env.notes if n["event"] == "pc_orphaned"]) == 2)
        closed = [n for n in env.notes if n["event"] == "pool_closed"]
        assert len(closed) == 1 and closed[0]["agent_id"] == "a" and closed[0]["pcs_orphaned"] == 2
        orph = {n["pc_id"]: n for n in env.notes if n["event"] == "pc_orphaned"}
        assert set(orph) == {pc_id, pc2} and all(n["former_agent_id"] == "a" and n["agent_id"] is None for n in orph.values())
        await d.close()
    run(go())


async def _mk_push(env, op):
    env.relay.mcp_push.create(op)


# ------------------------------------------------------------------ orphans and assign
def test_assign_only_an_orphan_into_an_active_pool(env_factory):
    env = make(env_factory)
    put_pool(env, "a")
    put_pool(env, "b")
    put_pool(env, "s")
    adm(env, "POST", "/admin/pools/s/suspend", {"reason": "r"})

    async def go():
        d, pc_id = await pool_daemon(env, "a", connect=False)
        path = f"/admin/pcs/{pc_id}/assign"
        r = adm(env, "POST", path, {"agent_id": "b"})
        assert r.status_code == 409 and r.json()["error"] == "not_orphan"  # in a pool: not an orphan
        adm(env, "POST", "/admin/pools/a/close", {"reason": "r"})
        assert adm(env, "POST", path, {"agent_id": "s"}).json()["error"] == "pool_not_active"
        assert adm(env, "POST", path, {"agent_id": "a"}).json()["error"] == "pool_not_active"  # a closed pool is not active either
        assert adm(env, "POST", path, {"agent_id": "nope"}).status_code == 404
        assert adm(env, "POST", "/admin/pcs/pc_" + "z" * 26 + "/assign", {"agent_id": "b"}).status_code == 404
        assert adm(env, "POST", path, {}).status_code == 400 and adm(env, "POST", path, {"agent_id": "bad id"}).status_code == 400
        assert adm(env, "POST", "/admin/pcs/not-a-pc/assign", {"agent_id": "b"}).status_code == 400
        before = env.relay.store.pc(pc_id)
        r = adm(env, "POST", path, {"agent_id": "b"})
        assert r.status_code == 200 and r.json() == {"pc_id": pc_id, "agent_id": "b", "revoked": False}
        row = env.relay.store.pc(pc_id)
        assert row["pool_id"] == env.relay.store.pool_by_agent("b")["pool_id"] and row["pc_id"] == before["pc_id"] and row["pubkey"] == before["pubkey"]
        assert "PC_ASSIGNED" in env.journal() and "agent_id=b" in env.journal()
        assert adm(env, "GET", "/admin/orphans").json() == []
        assert adm(env, "POST", path, {"agent_id": "b"}).json()["error"] == "not_orphan"  # now it is in a pool
    run(go())


# ------------------------------------------------------------------ migrate-legacy
def test_migrate_legacy_over_http(env_factory):
    env = make(env_factory)

    async def go():
        d1, p1 = await new_daemon(env)  # the global key: pool-less PCs
        d2, p2 = await new_daemon(env)
        env.relay.store.revoke(p2)
        env.relay.requests.store.responsible_add("tg:1", "R", "x", 0)
        old_key = env.relay.store.install_key()
        r = adm(env, "POST", "/admin/migrate-legacy", {"agent_id": "agent-1", "dry_run": True})
        assert r.status_code == 200 and r.json()["dry_run"] is True and r.json()["pcs"] == 2 and r.json()["revoked_pcs"] == 1 and r.json()["responsibles"] == 1
        assert len(r.json()["pc_names"]) == 2 and env.relay.store.pools() == []
        assert adm(env, "POST", "/admin/migrate-legacy", {"agent_id": "agent-1"}).json()["dry_run"] is True  # no dry_run given: a plan, never the move
        assert adm(env, "POST", "/admin/migrate-legacy", {"agent_id": "agent-1", "dry_run": "no"}).status_code == 400
        assert adm(env, "POST", "/admin/migrate-legacy", {"dry_run": False}).status_code == 400
        r = adm(env, "POST", "/admin/migrate-legacy", {"agent_id": "agent-1", "dry_run": False})
        assert r.status_code == 200 and r.json()["migrated"] is True and r.json()["pcs"] == 2 and "repeat" not in r.json()
        pool = env.relay.store.pool_by_agent("agent-1")
        assert {p["pool_id"] for p in env.relay.store.pcs(True)} == {pool["pool_id"]} and pool["install_key"] == old_key
        assert env.relay.store._db.execute("SELECT pool_id FROM support_responsibles").fetchone()["pool_id"] == pool["pool_id"]
        again = adm(env, "POST", "/admin/migrate-legacy", {"agent_id": "agent-2", "dry_run": False})
        assert again.status_code == 200 and again.json()["repeat"] is True and again.json()["agent_id"] == "agent-1" and env.relay.store.pool_by_agent("agent-2") is None
        assert env.journal().count("via=migrate_legacy") == 2
        # the migrated PCs enroll again with the old key (now the pool's)
        r = await env.enroll(machine_id="new-machine", pubkey=pub_b64(new_key()), key=old_key)
        assert r.status_code == 200 and env.relay.store.pc(r.json()["pc_id"])["pool_id"] == pool["pool_id"]
        await d1.close()
    run(go())


def test_migrate_legacy_is_refused_when_a_pool_holds_pcs(env_factory):
    env = make(env_factory)
    put_pool(env, "a")

    async def go():
        await pool_daemon(env, "a", connect=False)
        r = adm(env, "POST", "/admin/migrate-legacy", {"agent_id": "b", "dry_run": False})
        assert r.status_code == 409 and r.json()["error"] == "pools_hold_pcs"
    run(go())


# ------------------------------------------------------------------ principals/end
def test_principals_end_ends_one_users_participants_in_one_pool_and_never_a_bearer(env_factory):
    env = make(env_factory)
    put_pool(env, "a")
    put_pool(env, "b")
    gate = Operator(ALICE_G, "Gate Alice", None, "a")
    gate_b = Operator(ALICE_G, "Gate Alice", None, "b")
    same_id_bearer = Operator(OP_ALICE, "Bearer Alice")

    async def go():
        d, pc_a = await pool_daemon(env, "a")
        d2, pc_b = await pool_daemon(env, "b")
        bearer_s = await bearer_session(env, pc_a)  # a bearer participant on the same PC

        async def join(op, pc_id):
            return await env.relay.sessions.open_participant(op, env.relay.store.pc(pc_id), "gw", "ask", "manual")
        s_a, p_a, _ = await env.on_relay_loop(lambda: join(gate, pc_a))
        s_b, p_b, _ = await env.on_relay_loop(lambda: join(gate_b, pc_b))
        assert s_a.id == bearer_s.id and len(s_a.live_participants()) == 2
        tk = env.relay.sessions.mint_ticket(s_a, p_a)
        env.relay.sessions.resume[p_a.resume_token] = (s_a.id, p_a.pid)  # a viewer attached and holds a resume token
        await env.on_relay_loop(lambda: _mk_push(env, gate))
        await env.on_relay_loop(lambda: _mk_push(env, gate_b))
        await env.on_relay_loop(lambda: _mk_push(env, same_id_bearer))
        qt, _ = env.relay.store.quick_issue(issuer_id=ALICE_G, issuer_name="A", kind="manual", purpose="why", ttl_s=60, max_pending=5,
                                            pool_id=env.relay.store.pool_by_agent("a")["pool_id"])
        qt_b, _ = env.relay.store.quick_issue(issuer_id=ALICE_G, issuer_name="A", kind="manual", purpose="why", ttl_s=60, max_pending=5,
                                              pool_id=env.relay.store.pool_by_agent("b")["pool_id"])
        r = (await aadm(env, "POST", "/admin/principals/end", {"user_id": ALICE_G.upper(), "agent_id": "a"}))
        assert r.status_code == 200, r.text
        out = r.json()
        assert out["participants"] == 1 and out["viewer_tickets"] == 1 and out["resume_tokens"] == 1 and out["quick_links"] == 1 and out["mcp_sessions"] == 1
        assert p_a.state == "left" and bearer_s.state != "ended" and len(bearer_s.live_participants()) == 1  # the bearer one stays
        assert env.relay.sessions.consume_ticket(tk) is None and env.relay.sessions.by_resume(p_a.resume_token) is None
        assert p_b.state != "left"  # the same user in another pool: untouched
        assert env.relay.store.quick_valid_for_download(qt, 3) is None and env.relay.store.quick_valid_for_download(qt_b, 3) is not None
        assert "PARTICIPANT_LEAVE" in env.journal() and "access_revoked" in env.journal()
        assert [s.agent_id for s in env.relay.mcp_push.by_id.values()].count("a") == 0 and len(env.relay.mcp_push.by_id) == 2
        # agent_id null: that user in every pool (the last participant of a session ends it)
        r = (await aadm(env, "POST", "/admin/principals/end", {"user_id": ALICE_G, "agent_id": None}))
        out = r.json()
        assert out["participants"] == 1 and out["quick_links"] == 1 and out["mcp_sessions"] == 1
        assert p_b.state == "left" and s_b.state == "ended" and s_b.end_reason == "access_revoked"
        assert [s.user_id for s in env.relay.mcp_push.by_id.values()] == [OP_ALICE]  # the bearer push session is not a gateway principal
        assert (await aadm(env, "POST", "/admin/principals/end", {"user_id": ALICE_G, "agent_id": None})).json()["participants"] == 0
        await d.close()
        await d2.close()
    run(go())


def test_a_bearer_operator_never_matches_a_gateway_principal_with_the_same_user_id():
    from types import SimpleNamespace
    from it_support.pools import _participant_like, _participant_matches
    bearer = SimpleNamespace(operator=Operator(ALICE_G, "B"))
    gateway = SimpleNamespace(operator=Operator(ALICE_G, "G", None, "a"))
    assert not _participant_matches(bearer, ALICE_G, None) and not _participant_matches(bearer, ALICE_G, "a")
    assert _participant_matches(gateway, ALICE_G, None) and _participant_matches(gateway, ALICE_G, "a") and not _participant_matches(gateway, ALICE_G, "b")
    assert not _participant_matches(gateway, OP_BOB, None)
    assert not _participant_like(bearer.operator, ALICE_G, None) and _participant_like(gateway.operator, ALICE_G, "a")


def test_principals_end_validates_and_answers_zeros_for_nobody(env_factory):
    env = make(env_factory)
    assert adm(env, "POST", "/admin/principals/end", {"user_id": ALICE_G, "agent_id": None}).json() == {
        "participants": 0, "viewer_tickets": 0, "resume_tokens": 0, "viewer_links": 0, "quick_links": 0, "mcp_sessions": 0}
    for body in ({}, {"user_id": ALICE_G}, {"user_id": "", "agent_id": None}, {"user_id": ALICE_G, "agent_id": "bad id"}, {"user_id": 5, "agent_id": None}):
        assert adm(env, "POST", "/admin/principals/end", body).status_code == 400, body


# ------------------------------------------------------------------ the webhook: agent_id on every event, stamped at send time
def test_every_event_carries_the_pcs_agent_id_stamped_at_send_time(env_factory):
    env = make(env_factory)
    put_pool(env, "agent-a")
    from it_support.notify import Event

    async def go():
        d, pc_id = await pool_daemon(env, "agent-a", features=FEATS)
        await until(lambda: env.relay.requests.tunnel(pc_id) is not None)
        a = await d.request_msg(SID, SECRET, login=LOGIN, full_name=NAME)  # agents mode: the support_request notice
        assert a["t"] == "request_ack"
        await until(lambda: any(n["event"] == "support_request" for n in env.notes))
        first = [n for n in env.notes if n["event"] == "support_request"][0]
        assert first["agent_id"] == "agent-a" and first["pc_id"] == pc_id
        # an event made while the PC was in the pool but SENT after it was orphaned goes out as an orphan event
        ev = Event("support_message", "-", "-", "late", {"pc_id": pc_id})
        await env.on_relay_loop(lambda: _close_then_send(env, ev))
        late = [n for n in env.notes if n["text"] == "late"][0]
        assert late["agent_id"] is None
        # explicit agent id (pool_closed) and an event of no PC
        await env.on_relay_loop(lambda: env.relay.notifier.notify(Event("x", "-", "-", "nopc", {})))
        assert [n for n in env.notes if n["text"] == "nopc"][0]["agent_id"] is None
        await d.close()
    run(go())


async def _close_then_send(env, ev):
    await env.relay.pools.close("agent-a", "r")
    await env.relay.notifier.notify(ev)


def test_a_support_request_of_an_orphan_goes_out_with_agent_id_null_and_never_to_a_bot(env_factory):
    env = make(env_factory)
    put_pool(env, "a")

    async def go():
        d, pc_id = await pool_daemon(env, "a", features=FEATS)
        await until(lambda: env.relay.requests.tunnel(pc_id) is not None)
        # the pool has a responsible: bot mode for its PC; then the pool closes: the PC is an orphan, always agents mode
        pool = env.relay.store.pool_by_agent("a")
        env.relay.requests.store.responsible_add("r1", "R", "x", 0, pool["pool_id"])
        await env.on_relay_loop(lambda: env.relay.pools.close("a", "bye"))
        await d.request_msg(SID, SECRET, login=LOGIN, full_name=NAME)
        await until(lambda: any(n["event"] == "support_request" for n in env.notes))
        n = [n for n in env.notes if n["event"] == "support_request"][0]
        assert n["agent_id"] is None and not [x for x in env.notes if x["event"] == "support_message"]
        await d.close()
    run(go())


def test_close_finishes_after_a_crash_between_the_state_change_and_the_orphaning(env_factory):
    env = make(env_factory)
    put_pool(env, "a")

    async def go():
        d, pc_id = await pool_daemon(env, "a", connect=False)
        env.relay.store.pool_set_state("a", "closed", "cut")  # a close that died after its first transaction
        assert env.relay.store.pc(pc_id)["pool_id"] is not None
        await env.on_relay_loop(lambda: _recover(env))
        assert env.relay.store.pc(pc_id)["pool_id"] is None and env.relay.store.pc(pc_id)["former_agent_id"] == "a"
        await until(lambda: any(n["event"] == "pc_orphaned" for n in env.notes))
    run(go())


async def _recover(env):
    env.relay.pools.recover()


# ------------------------------------------------------------------ installer link per pool
def test_msi_cache_names_say_the_pool():
    from it_support.msi import msi_pool
    assert msi_pool("pl_abc-3-0123456789abcdef.msi") == "pl_abc" and msi_pool("1-0123456789abcdef.msi") is None and msi_pool("2-x.msi") is None


FAKE_WIXL = """#!/bin/sh
# a stand-in for wixl: the "MSI" is the InstallKey it was given (one -D InstallKey=<key>), written to the -o file
out=""; key=""
while [ $# -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2;;
    -D) case "$2" in InstallKey=*) key="${2#InstallKey=}";; esac; shift 2;;
    *) shift;;
  esac
done
printf 'FAKEMSI key=%s' "$key" > "$out"
"""


def test_an_installer_ticket_downloads_the_msi_of_its_pool_with_its_pools_key(env_factory, tmp_path):
    from conftest import fake_exe
    wixl = tmp_path / "wixl"
    wixl.write_text(FAKE_WIXL)
    wixl.chmod(0o755)
    wxs = tmp_path / "support.wxs"
    wxs.write_text("<Wix/>")
    env = make(env_factory, wxs_path=wxs, wixl=str(wixl))
    exe = fake_exe("26.11.10.1718", b"\0" * 2000)
    (env.dist / "it-support.exe").write_bytes(exe)
    (env.dist / "manifest.json").write_text(json.dumps({"version": "261101-20261110-abc1234", "artifacts": [
        {"os": "windows", "arch": "amd64", "file": "it-support.exe", "sha256": hashlib.sha256(exe).hexdigest(), "size": len(exe)}]}))
    a, b = put_pool(env, "a"), put_pool(env, "b")

    async def go():
        ta = env.relay.store.ticket_issue(60, a["pool_id"])
        tg = env.relay.store.ticket_issue(60)
        async with httpx.AsyncClient() as c:
            res = await c.get(f"{env.base}/dist/installer?k={ta}")
            assert res.status_code == 200 and res.content == b"FAKEMSI key=" + a["install_key"].encode()  # the pool's own key, nobody else's
            assert (await c.get(f"{env.base}/dist/installer?k={ta}")).status_code == 403  # single use
            res = await c.get(f"{env.base}/dist/installer?k={tg}")  # the relay-wide ticket: the relay-wide key, its own cache entry
            assert res.status_code == 200 and res.content == b"FAKEMSI key=" + env.relay.store.install_key().encode()
            tb = env.relay.store.ticket_issue(60, b["pool_id"])
            await asyncio.to_thread(adm, env, "POST", "/admin/pools/b/suspend", {"reason": "r"})
            assert (await c.get(f"{env.base}/dist/installer?k={tb}")).status_code == 403  # a suspended pool serves no installer
        names = sorted(p.name for p in (env.settings.data_dir / "msi").glob("*.msi"))
        assert len(names) == 2 and sum(n.startswith(a["pool_id"] + "-1-") for n in names) == 1 and sum(n.startswith("1-") for n in names) == 1  # one per pool
        await asyncio.to_thread(adm, env, "POST", "/admin/pools/a/close", {"reason": "r"})
        assert [p.name for p in (env.settings.data_dir / "msi").glob("*.msi")] == [n for n in names if n.startswith("1-")]  # the closed pool's installer is gone
    run(go())


def test_migrate_legacy_with_an_equal_key_version_never_serves_an_msi_built_with_the_pools_old_key(env_factory, tmp_path):
    from conftest import fake_exe
    wixl = tmp_path / "wixl"
    wixl.write_text(FAKE_WIXL)
    wixl.chmod(0o755)
    wxs = tmp_path / "support.wxs"
    wxs.write_text("<Wix/>")
    env = make(env_factory, wxs_path=wxs, wixl=str(wixl))
    exe = fake_exe("26.11.10.1718", b"\0" * 2000)
    (env.dist / "it-support.exe").write_bytes(exe)
    (env.dist / "manifest.json").write_text(json.dumps({"version": "261101-20261110-abc1234", "artifacts": [
        {"os": "windows", "arch": "amd64", "file": "it-support.exe", "sha256": hashlib.sha256(exe).hexdigest(), "size": len(exe)}]}))
    a = put_pool(env, "a")
    global_key = env.relay.store.install_key()
    assert a["key_version"] == env.relay.store.key_version() == 1 and a["install_key"] != global_key  # nobody rotated: the same number

    async def go():
        async with httpx.AsyncClient() as c:
            ta = env.relay.store.ticket_issue(60, a["pool_id"])
            res = await c.get(f"{env.base}/dist/installer?k={ta}")  # built (and cached) with the pool's own key
            assert res.status_code == 200 and res.content == b"FAKEMSI key=" + a["install_key"].encode()
            r = await asyncio.to_thread(adm, env, "POST", "/admin/migrate-legacy", {"agent_id": "a", "dry_run": False})
            assert r.status_code == 200 and r.json()["migrated"] is True
            pool = env.relay.store.pool_by_agent("a")
            assert pool["install_key"] == global_key and pool["key_version"] == 1
            ta = env.relay.store.ticket_issue(60, a["pool_id"])
            res = await c.get(f"{env.base}/dist/installer?k={ta}")
            assert res.status_code == 200 and res.content == b"FAKEMSI key=" + global_key.encode()  # the new key, not the cached old one
        assert len(list((env.settings.data_dir / "msi").glob(a["pool_id"] + "-*.msi"))) == 1  # the stale build went with the rebuild
    run(go())
