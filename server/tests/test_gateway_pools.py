# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Per-agent pools on the gateway path (a real relay): every tool and resource scoped to the caller's pool (a foreign object answers exactly like a
missing one), principal equality (kind, user, agent), operator identity tokens on push and POST /bot/reply, responsibles and bot mode per pool,
orphans, the bearer operator's global view, display names, the journal's pool tag, the storage settings and the per-pool notice cap."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import sqlite3
import threading
import time

import httpx
import pytest

from conftest import OP_ALICE, OP_BOB, PROJECT_NUM, new_daemon, read_journal, run
from fake_daemon import DEFAULT_FEATURES
from gw_helpers import Gateway
from it_support import app as srv
from it_support import support_bot
from it_support.auth import Operator
from it_support.mcp_push import McpPush
from it_support.storage import StorageError, resolve_source, write_tmp
from test_jobs import until
from test_pools_admin import ADMIN, adm, aadm, make, pool_daemon, put_pool
from test_requests import FEATS, LOGIN, NAME, SECRET, SID, SID2

GW = Gateway()
USER1 = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"  # gateway users: not rows of the operators table
USER2 = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
BOT_TOKEN = "bot-" + "k" * 40
SSE = {"Accept": "text/event-stream"}
JSONH = {"Content-Type": "application/json"}
GOOD = (OP_ALICE, "1")


def gpost(env, payload, *, agent, user=USER1, method_path="/mcp") -> httpx.Response:
    """A gateway tools/call: the signature, and a delegated token of (user, agent)."""
    raw = json.dumps(payload, separators=(",", ":")).encode()
    h = GW.signed("POST", method_path, raw, user=user, token=GW.delegated(user=user, agent_id=agent))
    return httpx.post(f"{env.base}{method_path}", content=raw, headers={**JSONH, **h}, timeout=20)


def _tool_result(r: httpx.Response) -> dict:
    if r.status_code != 200:
        return {"isError": True, "text": r.text, "data": None, "status": r.status_code}
    res = r.json()["result"]
    text = res["content"][0]["text"]
    return {"isError": res["isError"], "text": text, "data": None if res["isError"] else json.loads(text)}


async def g(env, agent, tool, args=None, user=USER1) -> dict:
    """A tool call as the gateway principal (user, agent), off the test's loop (the fake daemon lives on it)."""
    payload = {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": tool, "arguments": args or {}}}
    return _tool_result(await asyncio.to_thread(gpost, env, payload, agent=agent, user=user))


async def gok(env, agent, tool, args=None, user=USER1) -> dict:
    r = await g(env, agent, tool, args, user)
    assert not r["isError"], r["text"]
    return r["data"]


def optoken(agent, user=USER1, life=600, **kw) -> dict:
    return {"X-ABT-Identity-Token": GW.operator(user=user, agent_id=agent, life=life, **kw)}


def opost(env, payload, agent, user=USER1, session=None, life=600, token=None) -> httpx.Response:
    h = {**JSONH, "X-ABT-Identity-Token": token or GW.operator(user=user, agent_id=agent, life=life)}
    if session:
        h["Mcp-Session-Id"] = session
    return httpx.post(f"{env.base}/mcp", content=json.dumps(payload).encode(), headers=h, timeout=10)


def rpc(method, params=None, rid=1):
    return {"jsonrpc": "2.0", "id": rid, "method": method, **({"params": params} if params is not None else {})}


def push_session(env, agent, user=USER1) -> str:
    r = opost(env, rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}), agent, user)
    assert r.status_code == 200, r.text
    return r.headers["mcp-session-id"]


def outbox(env, sid):
    return [m for _i, _t, m in env.relay.mcp_push.by_id[sid].outbox]


def note_uris(env, sid):
    return [m["params"]["uri"] for m in outbox(env, sid) if m.get("method") == "notifications/resources/updated"]


def pools_env(env_factory, **extra):
    """A relay in `bearer,gateway` with the webhook, the bot token and the admin API; pools a and b."""
    env = make(env_factory, bot_token=BOT_TOKEN, **extra)
    put_pool(env, "a")
    put_pool(env, "b")
    return env


async def request_daemons(env):
    """One PC in pool a and one in pool b, both connected with the tray-chat feature."""
    da, pa = await pool_daemon(env, "a", features=FEATS)
    db, pb = await pool_daemon(env, "b", features=FEATS)
    await until(lambda: env.relay.requests.tunnel(pa) is not None and env.relay.requests.tunnel(pb) is not None)
    return da, pa, db, pb


def missing_form(text: str) -> str:
    """An error text without the quoted reference it echoes, so a foreign and a missing object compare equal."""
    return re.sub(r"'[^']*'", "'X'", text)


# ============================================================ pcs: list, find, remove; foreign = missing
def test_list_pcs_shows_each_pool_its_own_and_the_bearer_everything(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa = await pool_daemon(env, "a")
        db, pb = await pool_daemon(env, "b")
        dl, pl = await new_daemon(env)  # a PC without a pool (the global key): the bearer's
        await dl.connect()
        put_pool(env, "z")
        dz, pz = await pool_daemon(env, "z")  # an orphan after its pool closed
        await aadm(env, "POST", "/admin/pools/z/close", {"reason": "gone"})
        ids = lambda d: sorted(p["pc_id"] for p in d["pcs"])  # noqa: E731
        assert ids(await gok(env, "a", "support_list_pcs")) == [pa]
        assert ids(await gok(env, "b", "support_list_pcs")) == [pb]
        assert ids(await gok(env, "a", "support_list_pcs", user=USER2)) == [pa]  # another user of the same agent: the same pool
        assert ids(await gok(env, "c", "support_list_pcs")) == []  # an agent with no PCs (its pool is created by the call)
        listed = (await env.tool("support_list_pcs", {}))["data"]
        assert ids(listed) == sorted([pa, pb, pl, pz])  # the bearer: global, pool-less and orphans included
        for d in (da, db, dl, dz):
            await d.close()
    run(go())


def test_a_foreign_pc_answers_exactly_like_a_missing_one(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa = await pool_daemon(env, "a")
        db, pb = await pool_daemon(env, "b")
        dl, pl = await new_daemon(env)
        await dl.connect()
        for tool, args in (("support_session_open", {"purpose": "fix it please"}), ("support_pc_remove", {}), ("support_journal_read", {}),
                           ("support_journal_export", {}), ("support_recordings", {}), ("support_requests_list", {})):
            missing = await g(env, "a", tool, {**args, "pc": "pc_nope"})
            assert missing["isError"] and "unknown_pc" in missing["text"], (tool, missing)
            for foreign in (pb, pl, "WIN-B"):  # another pool's PC (by id and by name), a PC without a pool
                r = await g(env, "a", tool, {**args, "pc": foreign})
                assert r["isError"] and missing_form(r["text"]) == missing_form(missing["text"]), (tool, foreign, r["text"])
        assert env.relay.store.pc(pb)["state"] == "active" and env.relay.store.pc(pl)["state"] == "active"  # nothing was removed
        await da.close(); await db.close(); await dl.close()
    run(go())


def test_pc_remove_acts_on_the_callers_pool_only(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa = await pool_daemon(env, "a")
        db, pb = await pool_daemon(env, "b")
        r = await gok(env, "a", "support_pc_remove", {"pc": pa})
        assert r["removed"] is True and env.relay.store.pc(pa)["state"] == "revoked" and env.relay.store.pc(pb)["state"] == "active"
        # the revoke is stamped with the key version of the PC's own pool
        assert env.relay.store.pc(pa)["revoked_key_version"] == env.relay.store.key_version(env.relay.store.pool_by_agent("a")["pool_id"])
        await da.close(); await db.close()
    run(go())


# ============================================================ sessions, jobs, screens: foreign = missing
def test_sessions_belong_to_one_pool_and_one_principal(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa = await pool_daemon(env, "a")
        s = await gok(env, "a", "support_session_open", {"pc": pa, "purpose": "fix the printer", "kind": "ai", "mode": "no_prompt"})
        sid = s["session_id"]
        # the same user through another agent: not that pool's session
        for tool, args in (("support_session_status", {}), ("support_session_link", {}), ("support_session_close", {}), ("support_exec", {"command": "whoami"}),
                           ("support_screenshot", {}), ("support_find_text", {"query": "x"}), ("support_read_text", {}), ("support_ui_find", {}), ("support_click", {"x": 1, "y": 1}),
                           ("support_type", {"text": "x"}), ("support_keys", {"keys": "a"}), ("support_scroll", {"x": 1, "y": 1, "dy": 1}),
                           ("support_file_list", {"path": "C:\\"}), ("support_clipboard_get", {}), ("support_clipboard_set", {"text": "x"}),
                           ("support_file_pull", {"path": "C:\\x"}), ("support_job_list", {}),
                           ("support_steps", {"steps": [{"do": "keys", "keys": "a"}]}), ("support_indicator_place", {"corner": "top_left"})):
            r = await g(env, "b", tool, {"session_id": sid, **args})
            missing = await g(env, "b", tool, {"session_id": "s_nope", **args})
            assert r["isError"] and "unknown_session" in r["text"] and r["text"] == missing["text"], (tool, r["text"])
        # another user of the SAME agent is in the pool but not a participant
        r = await g(env, "a", "support_session_status", {"session_id": sid}, user=USER2)
        assert r["isError"] and "not_a_participant" in r["text"]
        # a bearer operator with the same user id is a different principal: global view of the session, but not its participant
        bearer_same_user = Operator(USER1, "x")
        assert env.relay.sessions.get(sid).participant_for(bearer_same_user) is None
        assert env.relay.sessions.get(sid).participant_for(Operator(USER1, "x", None, "a")) is not None
        assert env.relay.sessions.get(sid).places_for(Operator(USER1, "x", None, "b")) == []
        assert (await gok(env, "a", "support_session_status", {"session_id": sid}))["you"]["ai"]
        closed = await gok(env, "a", "support_session_close", {"session_id": sid})
        assert closed["ended"] is True
        await da.close()
    run(go())


def test_the_pool_of_a_session_is_checked_even_for_the_bearer_free_path(env_factory):
    """A gateway principal cannot open a PC outside its pool even if a caller above forgot to look (sessions.open_participant)."""
    env = pools_env(env_factory)

    async def go():
        db, pb = await pool_daemon(env, "b")
        from it_support.sessions import SessionError
        pc = env.relay.store.pc(pb)

        async def on_loop():
            with pytest.raises(SessionError) as e:
                await env.relay.sessions.open_participant(Operator(USER1, "n", None, "a"), pc, "purpose", "no_prompt", "ai")
            assert e.value.code == "unknown_pc"
        await env.on_relay_loop(on_loop)
        await db.close()
    run(go())


def test_jobs_are_read_only_by_their_pool_and_owner_principal(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa = await pool_daemon(env, "a")
        s = await gok(env, "a", "support_session_open", {"pc": pa, "purpose": "long task", "kind": "ai", "mode": "no_prompt"})
        job = await gok(env, "a", "support_exec", {"session_id": s["session_id"], "command": "sleep", "background": True})
        jid, uri = job["job_id"], job["resource_uri"]
        for tool in ("support_job_status", "support_job_output", "support_job_kill"):
            r = await g(env, "b", tool, {"job_id": jid})
            missing = await g(env, "b", tool, {"job_id": "j_nope"})
            assert r["isError"] and "unknown_job" in r["text"] and r["text"] == missing["text"], (tool, r["text"])
        assert (await gok(env, "a", "support_job_status", {"job_id": jid}))["state"] in ("running", "exited")
        # resources: the push session of the same principal reads it, another agent's does not (and cannot subscribe)
        sa, sb = push_session(env, "a"), push_session(env, "b")
        ok_read = opost(env, rpc("resources/read", {"uri": uri}), "a", session=sa)
        assert ok_read.status_code == 200 and "result" in ok_read.json(), ok_read.text
        bad = opost(env, rpc("resources/read", {"uri": uri}), "b", session=sb)
        assert bad.json()["error"]["code"] == -32002
        sub = opost(env, rpc("resources/subscribe", {"uri": uri}), "b", session=sb)
        assert sub.json()["error"]["code"] == -32002
        listed = opost(env, rpc("resources/list"), "b", session=sb).json()["result"]["resources"]
        assert all(uri != x["uri"] for x in listed)
        job_obj = env.relay.jobs.get(jid)
        assert job_obj.owned_by(Operator(USER1, "n", None, "a")) and not job_obj.owned_by(Operator(USER1, "n")) and not job_obj.owned_by(Operator(USER1, "n", None, "b"))
        assert env.relay.jobs.can_read(Operator(USER1, "n", None, "a"), job_obj) and not env.relay.jobs.can_read(Operator(USER1, "n"), job_obj)  # a bearer of the same user id
        assert not env.relay.jobs.can_read(Operator(USER1, "n", None, "b"), job_obj)
        assert any(uri == x["uri"] for x in opost(env, rpc("resources/list"), "a", session=sa).json()["result"]["resources"])
        await da.close()
    run(go())


def test_an_operator_token_push_session_reads_and_hears_of_a_job_of_the_same_principal_started_by_a_delegated_call(env_factory):
    """Principal equality is (is_gateway, user, agent): the delegated principal of tools/call and the operator principal of the push stream are
    one, so the bot's push session reads the job its user started, and is notified when it ends; another agent's session is neither."""
    env = pools_env(env_factory)
    sa, sb = push_session(env, "a"), push_session(env, "b")

    async def go():
        da, pa = await pool_daemon(env, "a")
        da.job_script = {"hold": True}
        s = await gok(env, "a", "support_session_open", {"pc": pa, "purpose": "long task", "kind": "ai", "mode": "no_prompt"})
        job = await gok(env, "a", "support_exec", {"session_id": s["session_id"], "command": "sleep", "background": True})  # delegated tools/call
        uri = job["resource_uri"]
        owner = env.relay.jobs.get(job["job_id"])
        from it_support.auth.principal import KIND_DELEGATED, KIND_OPERATOR, Principal
        assert Principal(KIND_DELEGATED, USER1, "a") == Principal(KIND_OPERATOR, USER1, "a")
        assert owner.owned_by(Operator(USER1, "n", None, "a")) and owner.owner_agent_id == "a"
        assert "result" in (await asyncio.to_thread(opost, env, rpc("resources/read", {"uri": uri}), "a", session=sa)).json()
        assert "result" in (await asyncio.to_thread(opost, env, rpc("resources/subscribe", {"uri": uri}), "a", session=sa)).json()
        assert (await asyncio.to_thread(opost, env, rpc("resources/subscribe", {"uri": uri}), "b", session=sb)).json()["error"]["code"] == -32002
        heard = lambda sid: [m for _i, _at, m in env.relay.mcp_push.by_id[sid].outbox if uri in json.dumps(m)]  # noqa: E731
        await gok(env, "a", "support_job_kill", {"job_id": job["job_id"]})
        await until(lambda: heard(sa))  # the push session of the operator token hears of its user's job ...
        assert heard(sb) == []  # ... another agent's does not
        await da.close()
    run(go())


# ============================================================ tmp slot keyed by (agent, user)
def test_the_tmp_slot_is_keyed_by_agent_and_user(tmp_path):
    root = tmp_path / "storage"
    pa = write_tmp(root, USER1, "s_1", "shot.png", b"png", "a")
    pbl = write_tmp(root, USER1, "s_1", "shot.png", b"png", "b")
    pb = write_tmp(root, USER1, "s_1", "shot.png", b"png")
    assert pa == f"storage/tmp/{USER1}/support/agent=a/s_1/shot.png" and pbl.endswith("support/agent=b/s_1/shot.png")
    assert pb == f"storage/tmp/{USER1}/support/s_1/shot.png"  # the bearer's layout is unchanged
    assert resolve_source(root, USER1, pa, "a").name == "shot.png"
    for path, agent in ((pa, "b"), (pbl, "a"), (pb, "a")):  # another agent's slot of the same user, and the bearer's layout
        with pytest.raises(StorageError):
            resolve_source(root, USER1, path, agent)
    assert resolve_source(root, USER1, pb, "").name == "shot.png"  # a bearer reads what it always read
    with pytest.raises(StorageError):
        resolve_source(root, USER2, pa, "a")  # another user: the existing user scope


def test_a_screenshot_lands_in_the_callers_agent_slot(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa = await pool_daemon(env, "a")
        s = await gok(env, "a", "support_session_open", {"pc": pa, "purpose": "look at it", "kind": "ai", "mode": "no_prompt"})
        shot = await gok(env, "a", "support_screenshot", {"session_id": s["session_id"]})
        assert shot["executor_path"].startswith(f"storage/tmp/{USER1}/support/agent=a/{s['session_id']}/")
        assert (env.settings.storage_dir.parent / shot["executor_path"]).is_file()
        await da.close()
    run(go())


# ============================================================ requests
def test_the_request_queue_is_the_pools_and_a_foreign_request_is_a_missing_one(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa, db, pb = await request_daemons(env)
        ack = await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME)
        ackb = await db.request_msg(SID, "vpn is down", login=LOGIN, full_name=NAME)
        rid, ridb = ack["request_id"], ackb["request_id"]
        la, lb = await gok(env, "a", "support_requests_list"), await gok(env, "b", "support_requests_list")
        assert [r["request_id"] for r in la["requests"]] == [rid] and [r["request_id"] for r in lb["requests"]] == [ridb]
        assert la["open"] == 1 and lb["open"] == 1 and la["awaiting_reply"] == 1
        both = (await env.tool("support_requests_list", {}))["data"]
        assert sorted(r["request_id"] for r in both["requests"]) == sorted([rid, ridb]) and both["open"] == 2  # the bearer: global
        for tool, args in (("support_request_read", {}), ("support_request_reply", {"text": "hello"}), ("support_request_close", {}),
                           ("support_delivery_resend", {})):
            r = await g(env, "b", tool, {"request_id": rid, **args})
            missing = await g(env, "b", tool, {"request_id": "rq_" + "0" * 20, **args})
            assert r["isError"] and "unknown_request" in r["text"] and r["text"] == missing["text"], (tool, r["text"])
        assert env.relay.requests.store.get(rid)["state"] == "open" and da.replies == []  # nothing was sent or closed
        assert (await gok(env, "a", "support_request_read", {"request_id": rid}))["request_id"] == rid
        rep = await gok(env, "a", "support_request_reply", {"request_id": rid, "text": "we are on it"})
        assert rep["delivery"] == "shown" and len(da.replies) == 1 and db.replies == []
        # the foreign pc filter of the list is the same unknown_pc
        r = await g(env, "a", "support_requests_list", {"pc": pb})
        assert r["isError"] and "unknown_pc" in r["text"]
        assert (await gok(env, "a", "support_request_close", {"request_id": rid}))["state"] == "closed"
        await da.close(); await db.close()
    run(go())


def test_requests_resources_and_pushes_stay_in_the_pool(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa, db, pb = await request_daemons(env)
        sa, sb, sbear = push_session(env, "a"), push_session(env, "b"), None
        sbear = httpx.post(f"{env.base}/mcp", headers=env.headers(OP_ALICE), json=rpc("initialize", {"protocolVersion": "2025-03-26"})).headers["mcp-session-id"]
        ack = await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME)
        rid = ack["request_id"]
        await until(lambda: note_uris(env, sa))
        assert "it-support://requests" in note_uris(env, sa) and f"it-support://request/{rid}" not in note_uris(env, sb) and note_uris(env, sb) == []
        assert "it-support://requests" in note_uris(env, sbear)  # the bearer hears of every pool
        doc_a = json.loads(opost(env, rpc("resources/read", {"uri": "it-support://requests"}), "a", session=sa).json()["result"]["contents"][0]["text"])
        doc_b = json.loads(opost(env, rpc("resources/read", {"uri": "it-support://requests"}), "b", session=sb).json()["result"]["contents"][0]["text"])
        assert [r["request_id"] for r in doc_a["requests"]] == [rid] and doc_b["requests"] == [] and doc_b["open"] == 0
        one = opost(env, rpc("resources/read", {"uri": f"it-support://request/{rid}"}), "b", session=sb).json()
        assert one["error"]["code"] == -32002
        sub = opost(env, rpc("resources/subscribe", {"uri": f"it-support://request/{rid}"}), "b", session=sb).json()
        assert sub["error"]["code"] == -32002
        assert opost(env, rpc("resources/read", {"uri": f"it-support://request/{rid}"}), "a", session=sa).json()["result"]["contents"]
        for who in ("a", "b"):  # the list of resources: the pool's open requests
            uris = [x["uri"] for x in opost(env, rpc("resources/list"), who, session=sa if who == "a" else sb).json()["result"]["resources"]]
            assert (f"it-support://request/{rid}" in uris) == (who == "a")
        await da.close(); await db.close()
    run(go())


# ============================================================ responsibles and bot mode per pool
def test_responsibles_and_bot_mode_are_per_pool(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa, db, pb = await request_daemons(env)
        added = await gok(env, "a", "support_responsible_add", {"user_id": "tg-1", "name": "Ольга"})
        assert added["mode"] == "bot" and [x["user_id"] for x in added["responsibles"]] == ["tg-1"]
        la, lb = await gok(env, "a", "support_responsibles_list"), await gok(env, "b", "support_responsibles_list")
        assert la["mode"] == "bot" and [x["user_id"] for x in la["responsibles"]] == ["tg-1"] and lb["mode"] == "agents" and lb["responsibles"] == []
        assert (await env.tool("support_responsibles_list", {}))["data"]["responsibles"] == []  # the bearer's list is the global one
        await gok(env, "b", "support_responsible_add", {"user_id": "tg-2", "name": "Иван"})
        removed = await gok(env, "a", "support_responsible_remove", {"user_id": "tg-2"})  # a's list does not hold it
        assert removed["removed"] is False and [x["user_id"] for x in (await gok(env, "b", "support_responsibles_list"))["responsibles"]] == ["tg-2"]
        await gok(env, "b", "support_responsible_remove", {"user_id": "tg-2"})
        # a message of a's PC goes to the bot with a's list; b's PC (no responsible) is announced to the agents
        await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME)
        await db.request_msg(SID, "vpn is down", login=LOGIN, full_name=NAME)
        await until(lambda: {n["event"] for n in env.notes} >= {"support_message", "support_request"})
        msg = next(n for n in env.notes if n["event"] == "support_message")
        notice = next(n for n in env.notes if n["event"] == "support_request")
        assert msg["agent_id"] == "a" and msg["responsible_user_ids"] == ["tg-1"] and msg["pc_id"] == pa
        assert notice["agent_id"] == "b" and notice["pc_id"] == pb and notice["responsibles_missing"] is True
        await da.close(); await db.close()
    run(go())


def test_the_first_responsible_of_a_pool_flushes_only_its_backlog(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa, db, pb = await request_daemons(env)
        await da.request_msg(SID, "a waits", login=LOGIN, full_name=NAME)
        await db.request_msg(SID, "b waits", login=LOGIN, full_name=NAME)
        await until(lambda: len([n for n in env.notes if n["event"] == "support_request"]) == 2)
        env.notes.clear()
        added = await gok(env, "a", "support_responsible_add", {"user_id": "tg-1"})
        assert added["backlog"] == 1
        await until(lambda: any(n["event"] == "support_message" for n in env.notes))
        await asyncio.sleep(0.3)
        flushed = [n for n in env.notes if n["event"] == "support_message"]
        assert len(flushed) == 1 and flushed[0]["agent_id"] == "a" and flushed[0]["backlog"] is True
        b_rows = env.relay.requests.store.bot_messages(("hold",))
        assert len(b_rows) == 1  # b's message is still parked
        await da.close(); await db.close()
    run(go())


def test_a_restart_style_recovery_keeps_each_pool_in_its_own_mode(env_factory):
    """BotLink.recover: a pool with a responsible gets its parked messages back, a pool without keeps them parked."""
    env = pools_env(env_factory)

    async def go():
        da, pa, db, pb = await request_daemons(env)
        await da.request_msg(SID, "a waits", login=LOGIN, full_name=NAME)
        await db.request_msg(SID, "b waits", login=LOGIN, full_name=NAME)
        pool_a = env.relay.store.pool_by_agent("a")["pool_id"]
        env.relay.requests.store._db.execute("INSERT INTO support_responsibles(pool_id,user_id,name,added_at,added_by) VALUES(?,?,?,?,?)", (pool_a, "tg-1", "", 1.0, "x"))

        async def on_loop():
            env.relay.requests.bot.recover()
        await env.on_relay_loop(on_loop)
        await until(lambda: any(n["event"] == "support_message" for n in env.notes))
        assert {n["agent_id"] for n in env.notes if n["event"] == "support_message"} == {"a"}
        assert [r["state"] for r in [env.relay.requests.store.get(r["request_id"]) for r in env.relay.requests.store.select(pool_id=env.relay.store.pool_by_agent("b")["pool_id"])]] == ["open"]
        await da.close(); await db.close()
    run(go())


# ============================================================ parked messages of a PC that joins a pool (assign, migrate-legacy)
def _rows(env, *states):
    return env.relay.requests.store.bot_messages(states)


def _sent(env):
    return [n for n in env.notes if n["event"] == "support_message"]


def _audit(caplog, event):
    rows = [json.loads(r.getMessage()) for r in caplog.records if r.name == "support.audit" and r.getMessage().startswith("{")]
    return [x for x in rows if x.get("event") == event]


async def _pc_in_a(env):
    d, pc = await pool_daemon(env, "a", features=FEATS)
    await until(lambda: env.relay.requests.tunnel(pc) is not None, timeout=30)
    return d, pc


async def _say(d, text, sid=SID):
    return (await d.request_msg(sid, text, login=LOGIN, full_name=NAME, timeout=30))["request_id"]


async def _close_and_assign(env, pc):
    assert (await aadm(env, "POST", "/admin/pools/a/close", {"reason": "gone"})).status_code == 200
    r = await aadm(env, "POST", f"/admin/pcs/{pc}/assign", {"agent_id": "b"})
    assert r.status_code == 200 and r.json() == {"pc_id": pc, "agent_id": "b", "revoked": False}, r.text  # the answer does not change


def _slow_retries(monkeypatch):
    """A refused event waits an hour and the worker has no tick within a test: only a `kick` can make it look again."""
    for name, value in (("BOT_RETRY_EXTRA_S", (3600.0,)), ("BOT_RETRY_REPEAT_S", 3600.0), ("BOT_IDLE_MAX_S", 3600.0)):
        monkeypatch.setattr(support_bot, name, value)


def _on_the_long_retry(env):
    rows = _rows(env, "retrying")
    return len(rows) == 1 and rows[0]["bot_next_at"] > time.time() + 1800


def test_assign_sends_the_parked_messages_to_the_new_pools_bot_before_a_newer_one(env_factory, caplog):
    env = pools_env(env_factory)

    async def go():
        await gok(env, "b", "support_responsible_add", {"user_id": "tg-b"})
        d, pc = await _pc_in_a(env)
        rid = await _say(d, "first")  # pool a has no responsible operator: parked
        assert (await aadm(env, "POST", "/admin/pools/a/close", {"reason": "gone"})).status_code == 200
        assert await _say(d, "second") == rid  # an orphan's: parked too
        assert [r["id"] for r in _rows(env, "hold")] == [1, 2] and not _sent(env)
        with caplog.at_level(logging.INFO, logger="support.audit"):
            r = await aadm(env, "POST", f"/admin/pcs/{pc}/assign", {"agent_id": "b"})
        assert r.status_code == 200 and r.json() == {"pc_id": pc, "agent_id": "b", "revoked": False}, r.text  # the answer does not change
        assert await _say(d, "third") == rid
        await until(lambda: len(_sent(env)) >= 3, timeout=30)
        got = _sent(env)
        assert [(n["message_text"], n["message_id"], n["backlog"]) for n in got] == [("first", f"{rid}/1", True), ("second", f"{rid}/2", True), ("third", f"{rid}/3", False)]
        assert all(n["agent_id"] == "b" and n["pc_id"] == pc and n["responsible_user_ids"] == ["tg-b"] for n in got), got
        assert [x["backlog"] for x in _audit(caplog, "pc_assigned")] == [2]
        await d.close()
    run(go())


def test_assign_takes_a_closed_requests_message_only_when_it_was_accepted_in_bot_mode(env_factory, monkeypatch, caplog):
    _slow_retries(monkeypatch)
    env = pools_env(env_factory)

    async def go():
        await gok(env, "a", "support_responsible_add", {"user_id": "tg-a"})
        await gok(env, "b", "support_responsible_add", {"user_id": "tg-b"})
        d, pc = await _pc_in_a(env)
        env.hook_status = 503
        accepted = await _say(d, "accepted in bot mode")
        await until(lambda: _on_the_long_retry(env), timeout=30)
        delivery_id = _rows(env, "retrying")[0]["bot_delivery_id"]
        assert delivery_id
        assert (await aadm(env, "POST", "/admin/pools/a/close", {"reason": "gone"})).status_code == 200
        await until(lambda: [r["request_id"] for r in _rows(env, "hold")] == [accepted], timeout=30)
        agents = await _say(d, "written in agents mode", SID2)
        for rid in (accepted, agents):
            closed = await env.tool("support_request_close", {"request_id": rid})
            assert not closed["isError"], closed["text"]
        env.hook_status = 200
        with caplog.at_level(logging.INFO, logger="support.audit"):
            r = await aadm(env, "POST", f"/admin/pcs/{pc}/assign", {"agent_id": "b"})
        assert r.status_code == 200, r.text
        assert [x["request_id"] for x in _rows(env, "hold")] == [agents]  # decided by the time the assign answers
        await until(lambda: [x["request_id"] for x in _rows(env, "sent")] == [accepted], timeout=30)
        assert [(n["message_id"], n["backlog"], n["agent_id"]) for n in _sent(env)] == [(f"{accepted}/1", True, "b")]
        assert _rows(env, "sent")[0]["bot_delivery_id"] == delivery_id  # the same delivery as before the close
        assert [x["backlog"] for x in _audit(caplog, "pc_assigned")] == [1]
        await d.close()
    run(go())


@pytest.mark.parametrize("missing", ["responsible", "webhook"])
def test_assign_into_a_pool_that_is_not_in_bot_mode_leaves_the_messages_parked(env_factory, monkeypatch, caplog, missing):
    env = pools_env(env_factory)

    async def go():
        if missing == "webhook":
            await gok(env, "b", "support_responsible_add", {"user_id": "tg-b"})
            monkeypatch.setattr(type(env.relay.notifier), "enabled", property(lambda _self: False))
        d, pc = await _pc_in_a(env)
        await _say(d, "first")
        await _say(d, "second")
        with caplog.at_level(logging.INFO, logger="support.audit"):
            await _close_and_assign(env, pc)
        await _say(d, "third")
        assert [r["id"] for r in _rows(env, "hold")] == [1, 2, 3]
        assert not _rows(env, "queued", "sending", "retrying", "sent", "failed")
        assert not [c for c in env.calls if c["body"]["event"] == "support_message"]
        assert [x["backlog"] for x in _audit(caplog, "pc_assigned")] == [0]
        await d.close()
    run(go())


def test_assign_wakes_the_bot_worker_so_a_pc_from_before_the_pools_is_announced_to_the_agents_at_once(env_factory, monkeypatch):
    """No pool and no former one: the message waits for the bot of the relay-wide list; pool b has no responsible operator."""
    _slow_retries(monkeypatch)
    env = make(env_factory, bot_token=BOT_TOKEN)
    put_pool(env, "b")

    async def go():
        assert not (await env.tool("support_responsible_add", {"user_id": "tg-1"}))["isError"]
        d, pc = await new_daemon(env, features=FEATS)
        await d.connect()
        await until(lambda: env.relay.requests.tunnel(pc) is not None, timeout=30)
        env.hook_status = 503
        rid = await _say(d, "printer is down")
        await until(lambda: _on_the_long_retry(env), timeout=30)
        bot = env.relay.requests.bot

        async def asleep():  # the finished attempt has woken the worker and it went back to sleep: nothing left over wakes it later
            while bot._active or bot._wake.is_set():
                await asyncio.sleep(0.01)
        await env.on_relay_loop(asleep)
        assert not [c for c in env.calls if c["body"]["event"] == "support_request"]
        env.hook_status = 200
        r = await aadm(env, "POST", f"/admin/pcs/{pc}/assign", {"agent_id": "b"})
        assert r.status_code == 200, r.text
        await until(lambda: any(n["event"] == "support_request" for n in env.notes), timeout=30)
        notice = next(n for n in env.notes if n["event"] == "support_request")
        assert notice["agent_id"] == "b" and notice["pc_id"] == pc
        assert [x["request_id"] for x in _rows(env, "hold")] == [rid] and not _sent(env)
        await d.close()
    run(go())


def test_migrate_legacy_into_a_pool_with_a_responsible_sends_the_parked_messages(env_factory, caplog):
    env = make(env_factory, bot_token=BOT_TOKEN)
    put_pool(env, "a")

    async def go():
        await gok(env, "a", "support_responsible_add", {"user_id": "tg-a"})  # the pool has no PCs and the relay-wide list is empty
        d, pc = await new_daemon(env, features=FEATS)
        await d.connect()
        await until(lambda: env.relay.requests.tunnel(pc) is not None, timeout=30)
        rid = await _say(d, "printer is down")
        assert [r["request_id"] for r in _rows(env, "hold")] == [rid]
        with caplog.at_level(logging.INFO, logger="support.audit"):
            r = await aadm(env, "POST", "/admin/migrate-legacy", {"agent_id": "a", "dry_run": True})
            assert r.status_code == 200 and r.json()["dry_run"] is True, r.text
            assert [x["request_id"] for x in _rows(env, "hold")] == [rid] and not _sent(env) and not _audit(caplog, "legacy_migrated")
            r = await aadm(env, "POST", "/admin/migrate-legacy", {"agent_id": "a", "dry_run": False})
        assert r.status_code == 200 and r.json()["migrated"] is True and "backlog" not in r.json(), r.text
        await until(lambda: _sent(env), timeout=30)
        assert [(n["message_id"], n["backlog"], n["agent_id"], n["pc_id"]) for n in _sent(env)] == [(f"{rid}/1", True, "a", pc)]
        assert [x["backlog"] for x in _audit(caplog, "legacy_migrated")] == [1]
        await d.close()
    run(go())


def test_a_message_queued_by_assign_is_not_queued_again_by_a_responsible_add_or_a_recovery(env_factory):
    env = pools_env(env_factory)

    async def go():
        await gok(env, "b", "support_responsible_add", {"user_id": "tg-b"})
        d, pc = await _pc_in_a(env)
        rid = await _say(d, "first")
        await _close_and_assign(env, pc)
        added = await gok(env, "b", "support_responsible_add", {"user_id": "tg-c"})
        assert not added.get("backlog")

        async def on_loop():
            env.relay.requests.bot.recover()
        await env.on_relay_loop(on_loop)
        await _say(d, "last")  # one queue per request, in msg id order: a second delivery of the first would arrive before this one
        await until(lambda: any(n["message_text"] == "last" for n in _sent(env)), timeout=30)
        assert [c["body"]["message_id"] for c in env.calls if c["body"]["event"] == "support_message"] == [f"{rid}/1", f"{rid}/2"]
        await d.close()
    run(go())


def test_assign_succeeds_when_queueing_the_parked_messages_fails_and_the_next_start_sends_them(env_factory, monkeypatch, caplog):
    env = pools_env(env_factory)

    async def go():
        await gok(env, "b", "support_responsible_add", {"user_id": "tg-b"})
        d, pc = await _pc_in_a(env)
        rid = await _say(d, "first")
        assert (await aadm(env, "POST", "/admin/pools/a/close", {"reason": "gone"})).status_code == 200
        failed, kicks, bot = [], [], env.relay.requests.bot
        kick = bot.kick

        def broken(*_a, **_k):
            failed.append(True)
            raise sqlite3.OperationalError("disk I/O error")

        def counted():
            kicks.append(True)
            kick()

        with monkeypatch.context() as m:
            m.setattr(env.relay.requests.store, "_flush_hold", broken)
            m.setattr(bot, "kick", counted)
            r = await aadm(env, "POST", f"/admin/pcs/{pc}/assign", {"agent_id": "b"})
        assert r.status_code == 200 and r.json() == {"pc_id": pc, "agent_id": "b", "revoked": False}, r.text
        assert failed and kicks  # the write was tried, and the worker is woken all the same
        assert env.relay.store.pc(pc)["pool_id"] == env.relay.store.pool_by_agent("b")["pool_id"]
        assert [x["request_id"] for x in _rows(env, "hold")] == [rid] and not _sent(env)
        assert [x for x in caplog.records if x.levelno >= logging.ERROR]

        async def on_loop():  # what a relay start does
            bot.recover()
        await env.on_relay_loop(on_loop)
        await until(lambda: _sent(env), timeout=30)
        assert [(n["message_id"], n["backlog"], n["agent_id"]) for n in _sent(env)] == [(f"{rid}/1", True, "b")]
        await d.close()
    run(go())


# ============================================================ /bot/reply with an operator identity token
def _reply(env, agent, user=USER1, body=None, token=None, life=60):
    h = {**JSONH, "X-ABT-Identity-Token": token or GW.operator(user=user, agent_id=agent, life=life)}
    return httpx.post(f"{env.base}/bot/reply", content=json.dumps(body, ensure_ascii=False).encode(), headers=h, timeout=15)


def _body(conv, text="ok", rid="r1", uid=USER1):
    return {"reply_id": rid, "conversation_id": conv, "operator": {"user_id": uid, "name": "Оператор"}, "text": text}


def test_bot_reply_resolves_the_conversation_only_in_the_tokens_pool(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa, db, pb = await request_daemons(env)
        a1 = await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME, company="Acme")
        b1 = await db.request_msg(SID, "vpn is down", login=LOGIN, full_name=NAME, company="Acme")  # the same name in both pools: two conversations
        conv_a = env.relay.requests.store.get(a1["request_id"])["conversation_id"]
        conv_b = env.relay.requests.store.get(b1["request_id"])["conversation_id"]
        assert conv_a != conv_b
        await gok(env, "a", "support_responsible_add", {"user_id": USER1, "name": "Оля"})
        await gok(env, "b", "support_responsible_add", {"user_id": USER2, "name": "Иван"})
        r = await asyncio.to_thread(_reply, env, "a", USER1, _body(conv_a, "reply for a", "r-a"))
        assert r.status_code == 200 and r.json()["request_id"] == a1["request_id"], r.text
        assert [m["msg"]["text"] for m in da.replies] == ["reply for a"] and db.replies == []
        # user1 is a responsible of a, not of b: not_responsible, and nothing reaches b's request
        r = await asyncio.to_thread(_reply, env, "b", USER1, _body(conv_b, "to b", "r-b"))
        assert r.status_code == 403 and r.json()["error"] == "not_responsible" and db.replies == []
        # a conversation of another pool is unknown to this one
        r = await asyncio.to_thread(_reply, env, "b", USER2, _body(conv_a, "to a's", "r-x", USER2))
        assert r.status_code == 404 and r.json()["error"] == "unknown_conversation" and db.replies == [], r.text
        r = await asyncio.to_thread(_reply, env, "b", USER2, _body(conv_b, "reply for b", "r-a", USER2))  # the same reply_id as in pool a: its own key space
        assert r.status_code == 200 and r.json()["request_id"] == b1["request_id"] and r.json()["duplicate"] is False, r.text
        assert [m["msg"]["text"] for m in db.replies] == ["reply for b"]
        # idempotency is per pool: a repeat in the pool is a duplicate and sends nothing
        r = await asyncio.to_thread(_reply, env, "a", USER1, _body(conv_a, "reply for a", "r-a"))
        assert r.status_code == 200 and r.json()["duplicate"] is True and len(da.replies) == 1
        r = await asyncio.to_thread(_reply, env, "a", USER1, _body(conv_a, "another text", "r-a"))
        assert r.status_code == 409 and r.json()["error"] == "reply_id_conflict"
        await da.close(); await db.close()
    run(go())


def test_bot_reply_unknown_conversation_across_pools_and_user_mismatch(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa, db, pb = await request_daemons(env)
        a1 = await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME, company="Acme")
        conv = env.relay.requests.store.get(a1["request_id"])["conversation_id"]
        await gok(env, "a", "support_responsible_add", {"user_id": USER1})
        await gok(env, "b", "support_responsible_add", {"user_id": USER1})  # responsible in b, but b has no such conversation
        r = await asyncio.to_thread(_reply, env, "b", USER1, _body(conv, "x", "r1"))
        assert r.status_code == 404 and r.json()["error"] == "unknown_conversation" and da.replies == []
        # operator.user_id must be the token's user
        r = await asyncio.to_thread(_reply, env, "a", USER1, _body(conv, "x", "r2", uid=USER2))
        assert r.status_code == 403 and r.json()["error"] == "operator_mismatch" and da.replies == []
        # a signature or a delegated token never replies; a bot token next to an identity token is refused
        raw = json.dumps(_body(conv, "x", "r3")).encode()
        h = {**JSONH, **GW.signed("POST", "/bot/reply", raw)}
        assert httpx.post(f"{env.base}/bot/reply", content=raw, headers=h).status_code == 403  # token_not_allowed
        both = {**JSONH, "Authorization": f"Bearer {BOT_TOKEN}", **optoken("a")}
        assert httpx.post(f"{env.base}/bot/reply", content=raw, headers=both).status_code == 400
        # the token is single-use, 60 s long
        token = GW.operator(user=USER1, agent_id="a", life=60)
        assert (await asyncio.to_thread(_reply, env, "a", USER1, _body(conv, "first", "r4"), token)).status_code == 200
        assert (await asyncio.to_thread(_reply, env, "a", USER1, _body(conv, "again", "r5"), token)).status_code == 401
        assert (await asyncio.to_thread(_reply, env, "a", USER1, _body(conv, "long", "r6"), None, 300)).status_code == 401
        await da.close(); await db.close()
    run(go())


def test_bot_reply_is_refused_for_a_suspended_or_closed_pool(env_factory):
    env = pools_env(env_factory)
    conv = "cv_" + "0" * 20
    adm(env, "POST", "/admin/pools/a/suspend", {"reason": "abuse"})
    r = _reply(env, "a", body=_body(conv))
    assert r.status_code == 403 and "pool_suspended" in r.text
    adm(env, "POST", "/admin/pools/a/resume")
    assert _reply(env, "a", body=_body(conv, rid="r9")).status_code in (403, 404)  # a normal refusal now (not responsible)
    adm(env, "POST", "/admin/pools/b/close", {"reason": "gone"})
    r = _reply(env, "b", body=_body(conv, rid="r10"))
    assert r.status_code == 403 and "pool_closed" in r.text


def test_the_bearer_bot_token_keeps_working_globally(env_factory):
    """Bearer mode is permanent: the bot token finds a conversation in any pool and the user must be a responsible of the pool that request lives in."""
    env = pools_env(env_factory)

    async def go():
        da, pa, db, pb = await request_daemons(env)
        a1 = await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME, company="Acme")
        conv = env.relay.requests.store.get(a1["request_id"])["conversation_id"]
        await gok(env, "a", "support_responsible_add", {"user_id": "tg-1"})

        def breply(uid, rid):
            return httpx.post(f"{env.base}/bot/reply", headers={**JSONH, "Authorization": f"Bearer {BOT_TOKEN}"}, timeout=15,
                              content=json.dumps({"reply_id": rid, "conversation_id": conv, "operator": {"user_id": uid, "name": "n"}, "text": "hello"}).encode())
        r = await asyncio.to_thread(breply, "tg-1", "b1")
        assert r.status_code == 200 and r.json()["request_id"] == a1["request_id"], r.text
        r = await asyncio.to_thread(breply, "tg-9", "b2")
        assert r.status_code == 403 and r.json()["error"] == "not_responsible"
        await da.close(); await db.close()
    run(go())


def _breply(env, conv, uid, rid, text="hello"):
    return httpx.post(f"{env.base}/bot/reply", headers={**JSONH, "Authorization": f"Bearer {BOT_TOKEN}"}, timeout=15,
                      content=json.dumps({"reply_id": rid, "conversation_id": conv, "operator": {"user_id": uid, "name": "n"}, "text": text}).encode())


def test_the_bearer_bot_cannot_reply_into_an_orphans_request(env_factory):
    """An orphan (a closed pool's PC) is agents mode only: its events went to no bot list, so a global responsible does not reply into it."""
    env = pools_env(env_factory)

    async def go():
        da, pa = await pool_daemon(env, "a", features=FEATS)
        await until(lambda: env.relay.requests.tunnel(pa) is not None)
        a1 = await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME, company="Acme")
        conv = env.relay.requests.store.get(a1["request_id"])["conversation_id"]
        assert not (await env.tool("support_responsible_add", {"user_id": "tg-9"}, user=OP_ALICE))["isError"]  # a global responsible
        await aadm(env, "POST", "/admin/pools/a/close", {"reason": "gone"})
        assert env.relay.store.pc(pa)["pool_id"] is None
        r = await asyncio.to_thread(_breply, env, conv, "tg-9", "o1")
        assert r.status_code == 403 and r.json()["error"] == "not_responsible" and da.replies == [], r.text
        await da.close()
    run(go())


def test_a_bearer_bot_reply_retried_after_migrate_legacy_is_a_duplicate(env_factory):
    env = make(env_factory, bot_token=BOT_TOKEN)

    async def go():
        d, pc = await new_daemon(env, features=FEATS)  # a PC of no pool: the global list
        await d.connect()
        await until(lambda: env.relay.requests.tunnel(pc) is not None)
        r1 = await d.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME, company="Acme")
        conv = env.relay.requests.store.get(r1["request_id"])["conversation_id"]
        assert not (await env.tool("support_responsible_add", {"user_id": "tg-1"}, user=OP_ALICE))["isError"]
        first = await asyncio.to_thread(_breply, env, conv, "tg-1", "r1")
        assert first.status_code == 200 and first.json()["duplicate"] is False and len(d.replies) == 1, first.text
        r = await aadm(env, "POST", "/admin/migrate-legacy", {"agent_id": "a", "dry_run": False})
        assert r.status_code == 200 and r.json()["migrated"] is True, r.text
        again = await asyncio.to_thread(_breply, env, conv, "tg-1", "r1")  # the bot retries what it sent before the migration
        assert again.status_code == 200 and again.json()["duplicate"] is True and again.json()["msg_id"] == first.json()["msg_id"], again.text
        assert len(d.replies) == 1  # nothing reached the PC user a second time
        await d.close()
    run(go())


def test_a_bearer_sees_the_document_and_counts_of_every_pool(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa, db, pb = await request_daemons(env)
        await gok(env, "a", "support_responsible_add", {"user_id": "tg-1"})  # a: bot mode; b: agents mode
        a1 = await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME)
        b1 = await db.request_msg(SID, "vpn is down", login=LOGIN, full_name=NAME)
        doc = (await env.tool("support_requests_list", {}))["data"]
        assert doc["responsibles_missing"] is True  # b's entry is in agents mode: the document says so (not the empty relay-wide list's mode) ...
        by = {x["request_id"]: x for x in doc["requests"]}
        assert set(by) == {a1["request_id"], b1["request_id"]}
        assert "responsibles_missing" not in by[a1["request_id"]] and by[b1["request_id"]]["responsibles_missing"] is True  # ... each entry has its own pool's
        only_a = (await env.tool("support_requests_list", {"pc": pa}))["data"]
        assert "responsibles_missing" not in only_a and "notice" not in only_a  # only bot-mode entries listed: no document-level notice, though the relay-wide list is empty
        assert (await gok(env, "a", "support_requests_list")).get("responsibles_missing") is None
        assert (await gok(env, "b", "support_requests_list"))["responsibles_missing"] is True  # a gateway principal keeps its pool's document-level mode
        # the counts of the bearer cover every pool, as does its resend
        held_b = (await gok(env, "b", "support_responsibles_list"))["held"]
        assert held_b >= 1
        assert (await env.tool("support_responsibles_list", {}))["data"]["held"] == held_b + (await gok(env, "a", "support_responsibles_list"))["held"]
        await da.close(); await db.close()
    run(go())


def test_uuid_user_ids_compare_case_insensitively_on_bot_reply_and_responsibles(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa, db, pb = await request_daemons(env)
        a1 = await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME, company="Acme")
        conv = env.relay.requests.store.get(a1["request_id"])["conversation_id"]
        added = await gok(env, "a", "support_responsible_add", {"user_id": USER1.upper(), "name": "Оля"})
        assert [x["user_id"] for x in added["responsibles"]] == [USER1]  # stored in the canonical lower case
        assert (await gok(env, "a", "support_responsible_add", {"user_id": USER1, "name": "Оля"}))["added"] is False
        r = await asyncio.to_thread(_reply, env, "a", USER1, _body(conv, "upper body", "u1", USER1.upper()))
        assert r.status_code == 200, r.text  # an upper-case uuid in the body is the token's user
        # a list that holds an upper-case uuid (stored before ids were normalised) still matches
        pool = env.relay.store.pool_by_agent("a")["pool_id"]
        env.relay.requests.store._db.execute("UPDATE support_responsibles SET user_id=? WHERE pool_id=?", (USER1.upper(), pool))
        r = await asyncio.to_thread(_reply, env, "a", USER1, _body(conv, "upper list", "u2"))
        assert r.status_code == 200, r.text
        assert (await gok(env, "a", "support_responsible_remove", {"user_id": USER1.lower()}))["removed"] is True
        # a non-uuid id is kept exactly as typed
        assert (await gok(env, "a", "support_responsible_add", {"user_id": "TG-Mixed"}))["responsibles"][0]["user_id"] == "TG-Mixed"
        await da.close(); await db.close()
    run(go())


# ============================================================ operator identity tokens on push
def test_an_operator_token_opens_a_push_session_of_its_principal(env_factory):
    env = pools_env(env_factory)
    token = GW.operator(user=USER1, agent_id="a", life=600)
    r = opost(env, rpc("initialize", {"protocolVersion": "2025-03-26"}), "a", token=token)
    sid = r.headers["mcp-session-id"]
    s = env.relay.mcp_push.by_id[sid]
    assert (s.user_id, s.agent_id) == (USER1, "a") and "it-support://requests" in s.subs  # autosubscribed
    # the same token serves every request of the connection; ping and notifications work; tools do not
    assert opost(env, rpc("ping"), "a", session=sid, token=token).json()["result"] == {}
    assert opost(env, {"jsonrpc": "2.0", "method": "notifications/initialized"}, "a", session=sid, token=token).status_code == 202
    assert opost(env, rpc("tools/call", {"name": "support_list_pcs", "arguments": {}}), "a", session=sid, token=token).status_code == 403
    assert opost(env, rpc("tools/list"), "a", token=token).status_code == 403
    # another agent's token, or another user's, does not find the session (a bearer session id is not theirs either)
    other_agent = opost(env, rpc("resources/subscribe", {"uri": "it-support://requests"}), "b", session=sid)
    other_user = opost(env, rpc("resources/subscribe", {"uri": "it-support://requests"}), "a", user=USER2, session=sid)
    assert other_agent.status_code == 404 and other_user.status_code == 404
    bearer_sid = httpx.post(f"{env.base}/mcp", headers=env.headers(OP_ALICE), json=rpc("initialize", {"protocolVersion": "2025-03-26"})).headers["mcp-session-id"]
    assert opost(env, rpc("resources/subscribe", {"uri": "it-support://requests"}), "a", session=bearer_sid).status_code == 404
    # delete: only the principal's own session
    assert httpx.delete(f"{env.base}/mcp", headers={"Mcp-Session-Id": sid, **optoken("b")}).status_code == 404
    assert httpx.delete(f"{env.base}/mcp", headers={"Mcp-Session-Id": bearer_sid, **optoken("a")}).status_code == 404
    assert httpx.delete(f"{env.base}/mcp", headers={"Mcp-Session-Id": sid, **optoken("a")}).status_code == 204 and sid not in env.relay.mcp_push.by_id
    # a signature alone has no principal for resources, GET or DELETE
    raw = json.dumps(rpc("resources/list")).encode()
    assert httpx.post(f"{env.base}/mcp", content=raw, headers={**JSONH, **GW.signed("POST", "/mcp", raw)}).status_code == 401
    assert httpx.delete(f"{env.base}/mcp", headers={**GW.signed("DELETE", "/mcp", b""), "Mcp-Session-Id": bearer_sid}).status_code == 401


def test_the_per_operator_cap_counts_principals_not_users(env_factory):
    env = pools_env(env_factory, mcp_sessions_per_operator=2)
    sa = [push_session(env, "a") for _ in range(3)]
    assert len([s for s in env.relay.mcp_push.by_id.values() if s.agent_id == "a"]) == 2 and sa[0] not in env.relay.mcp_push.by_id  # the oldest went
    sb = push_session(env, "b")  # the same user through another agent: its own count
    assert sb in env.relay.mcp_push.by_id and len([s for s in env.relay.mcp_push.by_id.values() if s.agent_id == "a"]) == 2
    bearer = [httpx.post(f"{env.base}/mcp", headers=env.headers(USER1 if False else OP_ALICE), json=rpc("initialize", {})).headers["mcp-session-id"] for _ in range(2)]
    assert all(b in env.relay.mcp_push.by_id for b in bearer) and sb in env.relay.mcp_push.by_id


def test_the_watchdog_drops_bearer_sessions_but_never_a_gateway_principal_absent_from_the_operators_table():
    live = {"v": True}
    push = McpPush(credential_live=lambda user, cred: live["v"])
    bear = push.create(Operator(OP_ALICE, "alice"))
    gate = push.create(Operator(USER1, "u", None, "a"))
    live["v"] = False
    assert push.expire() == [bear.id] and gate.id in push.by_id


def test_a_push_session_of_a_closed_pool_is_refused_and_dropped(env_factory):
    env = pools_env(env_factory)
    sid = push_session(env, "a")
    adm(env, "POST", "/admin/pools/a/suspend", {"reason": "abuse"})
    assert sid not in env.relay.mcp_push.by_id
    r = opost(env, rpc("initialize", {}), "a")
    assert r.status_code == 403 and "pool_suspended" in r.text
    adm(env, "POST", "/admin/pools/a/close", {"reason": "gone"})
    r = httpx.get(f"{env.base}/mcp", headers={**optoken("a"), **SSE}, timeout=5)
    assert r.status_code == 403 and "pool_closed" in r.text


def test_the_sse_stream_is_cut_at_the_tokens_end_or_the_stream_max(env_factory):
    env = pools_env(env_factory, identity_stream_max_s=1.5)
    sid = push_session(env, "a")
    started = time.monotonic()
    chunks = []
    with httpx.stream("GET", f"{env.base}/mcp", headers={**optoken("a"), **SSE, "Mcp-Session-Id": sid}, timeout=10) as r:
        assert r.status_code == 200 and r.headers["content-type"].startswith("text/event-stream")
        for line in r.iter_lines():
            chunks.append(line)
    took = time.monotonic() - started
    assert any("stream open" in c for c in chunks) and 1.0 <= took < 4.0, took  # cut by IT_SUPPORT_IDENTITY_STREAM_MAX_S, the session stays
    assert sid in env.relay.mcp_push.by_id and env.relay.mcp_push.by_id[sid].stream is None
    # a signed GET without an operator token has no principal; a wrong pool's token has no session
    assert httpx.get(f"{env.base}/mcp", headers={**GW.signed("GET", "/mcp", b""), **SSE, "Mcp-Session-Id": sid}).status_code == 401
    assert httpx.get(f"{env.base}/mcp", headers={**optoken("b"), **SSE, "Mcp-Session-Id": sid}).status_code == 404


def test_the_sse_stream_ends_at_the_token_expiry_plus_skew(env_factory):
    env = pools_env(env_factory, identity_token_skew_s=0.0, identity_stream_max_s=600.0)
    sid = push_session(env, "a")
    started = time.monotonic()
    with httpx.stream("GET", f"{env.base}/mcp", headers={**optoken("a", life=2), **SSE, "Mcp-Session-Id": sid}, timeout=10) as r:
        assert r.status_code == 200
        for _ in r.iter_lines():
            pass
    assert time.monotonic() - started < 5.0


def test_a_push_event_reaches_the_live_stream_of_the_pool_only(env_factory):
    env = pools_env(env_factory)
    got: dict[str, list[str]] = {"a": [], "b": []}

    def reader(agent: str, sid: str) -> None:
        with httpx.stream("GET", f"{env.base}/mcp", headers={**optoken(agent), **SSE, "Mcp-Session-Id": sid}, timeout=10) as r:
            for line in r.iter_lines():
                got[agent].append(line)

    sids = {x: push_session(env, x) for x in ("a", "b")}
    threads = [threading.Thread(target=reader, args=(x, sids[x]), daemon=True) for x in ("a", "b")]
    for t in threads:
        t.start()

    async def go():
        da, pa, db, pb = await request_daemons(env)
        await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME)
        await until(lambda: any("notifications/resources/updated" in x for x in got["a"]))
        await asyncio.sleep(0.3)
        assert not any("resources/updated" in x for x in got["b"])
        await da.close(); await db.close()
    run(go())
    for sid in sids.values():
        env.relay.mcp_push.drop(sid)


# ============================================================ names, journal, orphans, bearer
def test_display_names_come_from_the_operator_directory(env_factory):
    env = pools_env(env_factory)

    async def go():
        assert adm(env, "PUT", f"/admin/operators/{USER1}", {"name": "Ольга Петрова"}).status_code == 200
        da, pa = await pool_daemon(env, "a")
        s1 = await gok(env, "a", "support_session_open", {"pc": pa, "purpose": "named user", "kind": "ai", "mode": "no_prompt"})
        assert [p["name"] for p in s1["participants"]] == ["Ольга Петрова"]
        s2 = await gok(env, "a", "support_session_open", {"pc": pa, "purpose": "unnamed user", "kind": "manual", "mode": "no_prompt"}, user=USER2)
        assert sorted(p["name"] for p in s2["participants"]) == sorted(["Ольга Петрова", f"user {USER2[:8]}"])
        await da.close()
    run(go())


def test_journal_lines_of_a_pool_pc_carry_the_pool(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa = await pool_daemon(env, "a")
        dl, pl = await new_daemon(env)
        await dl.connect()
        await gok(env, "a", "support_session_open", {"pc": pa, "purpose": "tag the journal", "kind": "ai", "mode": "no_prompt"})
        pc = env.relay.store.pc(pa)
        lines = read_journal(env.relay.journal, pc["name"], pa)
        assert lines and all(" | pool=a " in ln or ln.split(" | ", 4)[4].startswith("pool=a") for ln in lines if " | PARTICIPANT_JOIN | " in ln or " | SESSION_START | " in ln)
        assert any(ln.split(" | ", 4)[4].startswith("pool=a ") for ln in lines)
        read = await gok(env, "a", "support_journal_read", {"pc": pa})
        assert "pool=a" in read["journal"]
        # a PC without a pool has no tag
        await env.tool("support_session_open", {"pc": pl, "purpose": "no pool here", "mode": "no_prompt"})
        assert "pool=" not in "\n".join(read_journal(env.relay.journal, env.relay.store.pc(pl)["name"], pl))
        await da.close(); await dl.close()
    run(go())


def test_closing_a_pool_orphans_its_pcs_for_gateway_and_leaves_them_to_the_bearer(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa, = await pool_daemon(env, "a", features=FEATS)
        await until(lambda: env.relay.requests.tunnel(pa) is not None)
        await gok(env, "a", "support_responsible_add", {"user_id": "tg-1"})
        await aadm(env, "POST", "/admin/pools/a/close", {"reason": "gone"})
        r = await g(env, "a", "support_list_pcs")
        assert r["isError"] and "pool_closed" in r["text"]  # the tombstone: the agent cannot call at all
        # an orphan is invisible to every gateway principal (any other pool too) ...
        assert (await gok(env, "b", "support_list_pcs"))["pcs"] == []
        r = await g(env, "b", "support_session_open", {"pc": pa, "purpose": "take the orphan"})
        assert r["isError"] and "unknown_pc" in r["text"]
        # ... its requests go out as agents-mode events with agent_id null, whatever a responsible is stored for it
        env.notes.clear()
        await da.request_msg(SID, "who is there", login=LOGIN, full_name=NAME)
        await until(lambda: any(n["event"] == "support_request" for n in env.notes))
        notice = next(n for n in env.notes if n["event"] == "support_request")
        assert notice["agent_id"] is None and notice["pc_id"] == pa and not any(n["event"] == "support_message" for n in env.notes)
        # the bearer still sees the PC and its request
        assert [p["pc_id"] for p in (await env.tool("support_list_pcs", {}))["data"]["pcs"]] == [pa]
        assert len((await env.tool("support_requests_list", {}))["data"]["requests"]) == 1
        assert (await gok(env, "b", "support_requests_list"))["requests"] == []
        await da.close()
    run(go())


def test_the_bearer_acts_on_pool_pcs_with_its_own_identity(env_factory):
    """Isolation is between gateway principals only: a bearer operator opens a session on a pool's PC, and is a participant of its own, not of the pool's."""
    env = pools_env(env_factory)

    async def go():
        da, pa = await pool_daemon(env, "a")
        s = await env.tool("support_session_open", {"pc": pa, "purpose": "admin looks", "kind": "ai", "mode": "no_prompt"})
        assert not s["isError"], s["text"]
        sid = s["data"]["session_id"]
        joined = await gok(env, "a", "support_session_open", {"pc": pa, "purpose": "the agent joins", "kind": "manual", "mode": "no_prompt"})
        assert joined["joined"] is True and len(joined["participants"]) == 2
        # the gateway principal does not hold the bearer's AI place, nor the other way round
        assert (await gok(env, "a", "support_session_status", {"session_id": sid}))["you"] == {"manual": next(iter([q.pid for q in env.relay.sessions.get(sid).participants.values()
                                                                                                                     if q.operator.agent_id == "a"]))}
        await da.close()
    run(go())


# ============================================================ settings: journal_dir, recordings_dir, the notice cap
def test_journal_and_recordings_can_live_outside_storage(env_factory, tmp_path, caplog):
    jd, rd = tmp_path / "elsewhere" / "journal", tmp_path / "elsewhere" / "rec"
    env = pools_env(env_factory, journal_dir=str(jd), recordings_dir=str(rd))

    async def go():
        da, pa = await pool_daemon(env, "a")
        s = await gok(env, "a", "support_session_open", {"pc": pa, "purpose": "outside storage", "kind": "ai", "mode": "no_prompt"})
        assert list(jd.glob("*.log")) and not (env.settings.storage_dir / "support" / "journal").exists()
        closed = await gok(env, "a", "support_session_close", {"session_id": s["session_id"]})
        assert closed["journal_path"].startswith("journal/") and closed["recording_path"].startswith("recordings/")
        read = await gok(env, "a", "support_journal_read", {"pc": pa})
        assert read["total"] > 0 and read["path"].startswith("journal/")
        exported = await gok(env, "a", "support_journal_export", {"pc": pa})
        assert exported["executor_path"].startswith(f"storage/tmp/{USER1}/support/agent=a/export/")
        files = list(rd.glob("*/*/*.mkv"))
        assert len(files) == 1
        listed = await gok(env, "a", "support_recordings", {"pc": pa})
        assert len(listed["recordings"]) == 1 and "path" not in listed["recordings"][0]  # not readable by the caller's tools: copy on request
        one = listed["recordings"][0]
        copied = await gok(env, "a", "support_recordings", {"pc": pa, "date": one["date"], "session_id": one["session_id"]})
        assert copied["executor_path"].startswith(f"storage/tmp/{USER1}/support/agent=a/recordings/")
        assert (env.settings.storage_dir.parent / copied["executor_path"]).read_bytes() == files[0].read_bytes()
        r = await g(env, "b", "support_recordings", {"pc": pa})
        assert r["isError"] and "unknown_pc" in r["text"]
        await da.close()
    run(go())


def test_a_warning_at_start_when_the_old_default_dir_holds_data(env_factory, tmp_path, caplog):
    first = pools_env(env_factory)
    old = first.settings.storage_dir / "support" / "journal"
    old.mkdir(parents=True)
    (old / "WIN_x.log").write_text("line\n")
    with caplog.at_level(logging.WARNING, logger="support"):
        second = env_factory(settings={"journal_dir": str(tmp_path / "new-journal"), "storage_dir": first.settings.storage_dir, "data_dir": tmp_path / "data2"})
    assert any("journal_dir" in r.getMessage() and "still holds data" in r.getMessage() for r in caplog.records), [r.getMessage() for r in caplog.records]
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="support"):  # no data at the old location: silence
        env_factory(settings={"recordings_dir": str(tmp_path / "new-rec"), "storage_dir": first.settings.storage_dir, "data_dir": tmp_path / "data3"})
    assert not any("recordings_dir" in r.getMessage() for r in caplog.records)
    assert second is not None


def test_the_per_pool_notice_cap(env_factory):
    env = pools_env(env_factory, pool_notice_max_per_hour=1)

    async def go():
        da, pa, db, pb = await request_daemons(env)
        await da.request_msg("S-1-5-21-1-1-1-1001", "first", login=LOGIN, full_name=NAME)
        await da.request_msg("S-1-5-21-1-1-1-1002", "second", login="EXAMPLE\\other", full_name="Иван Иванов")
        await db.request_msg(SID, "from b", login=LOGIN, full_name=NAME)
        await until(lambda: len([n for n in env.notes if n["event"] == "support_request"]) >= 2)
        await asyncio.sleep(0.3)
        notices = [n for n in env.notes if n["event"] == "support_request"]
        assert sorted(n["agent_id"] for n in notices) == ["a", "b"]  # a: one of two; b: its own allowance
        assert len(env.relay.requests.store.select(state="open", limit=10)) == 3  # the requests are all there
        await da.close(); await db.close()
    run(go())


# ============================================================ links: installer key and quick links per pool
def test_rotate_key_acts_on_the_callers_pool_only(env_factory, tmp_path):
    from test_pools_admin import FAKE_WIXL
    wixl = tmp_path / "wixl"
    wixl.write_text(FAKE_WIXL)
    wixl.chmod(0o755)
    wxs = tmp_path / "support.wxs"
    wxs.write_text("<Wix/>")
    env = pools_env(env_factory, wxs_path=wxs, wixl=str(wixl))
    from conftest import fake_exe
    exe = fake_exe("26.11.10.1718", b"\0" * 2000)
    (env.dist / "it-support.exe").write_bytes(exe)
    (env.dist / "manifest.json").write_text(json.dumps({"version": "261101-20261110-abc1234", "artifacts": [
        {"os": "windows", "arch": "amd64", "file": "it-support.exe", "sha256": hashlib.sha256(exe).hexdigest(), "size": len(exe)}]}))
    st = env.relay.store
    pa, pb = st.pool_by_agent("a")["pool_id"], st.pool_by_agent("b")["pool_id"]
    global_key, global_ver = st.install_key(), st.key_version()

    async def go():
        link = await gok(env, "a", "support_installer_link", {"rotate_key": True})
        assert link["key_version"] == 2 and st.key_version(pa) == 2 and st.key_version(pb) == 1 and st.key_version() == global_ver and st.install_key() == global_key
        ticket = link["msi_url"].split("k=")[1]
        assert st.ticket_info(ticket)["pool_id"] == pa
        async with httpx.AsyncClient() as c:
            res = await c.get(link["msi_url"])
        assert res.content == b"FAKEMSI key=" + st.install_key(pa).encode()
        bear = (await env.tool("support_installer_link", {}))["data"]  # the bearer: the global key and ticket
        assert st.ticket_info(bear["msi_url"].split("k=")[1])["pool_id"] is None and bear["key_version"] == global_ver
    run(go())


def test_quick_links_bind_the_pool_and_the_issuer_principal(env_factory):
    from test_quick import add_notify_route, enroll_quick, publish, ticket_of
    env = pools_env(env_factory, idle_s=1200.0, quick_max_pending=1)
    publish(env)
    st = env.relay.store

    async def go():
        a1 = await gok(env, "a", "support_quick_link", {"purpose": "fix the printer", "kind": "ai"})
        row = st.quick_for_pc  # (kept for readability below)
        pool_a = st.pool_by_agent("a")["pool_id"]
        h = ticket_of(a1["download_url"])
        trow = st._db.execute("SELECT * FROM quick_tickets WHERE ticket_hash=?", (hashlib.sha256(h.encode()).hexdigest(),)).fetchone()
        assert trow["pool_id"] == pool_a and trow["issuer_id"] == USER1 and trow["issuer_name"] == f"user {USER1[:8]}"
        # the cap counts the issuer principal (user, pool): the same user through agent b has its own allowance
        again = await g(env, "a", "support_quick_link", {"purpose": "second link"})
        assert again["isError"] and "quick_limit" in again["text"]
        assert not (await g(env, "b", "support_quick_link", {"purpose": "from b"}))["isError"]
        assert not (await env.tool("support_quick_link", {"purpose": "bearer"}, user=OP_ALICE))["isError"]
        # the quick PC row joins the ticket's pool, and only that pool sees it
        from fake_daemon import FakeDaemon, new_key, pub_b64
        sk = new_key()
        r = await enroll_quick(env, h, pubkey=pub_b64(sk))
        assert r.status_code == 200
        pc_id = r.json()["pc_id"]
        assert st.pc(pc_id)["pool_id"] == pool_a
        d = FakeDaemon(f"{env.ws_base}/tunnel", pc_id, sk, PROJECT_NUM, hostname="WIN-CLIENT")
        await d.connect()
        await until(lambda: env.relay.sessions.for_pc(pc_id) is not None and env.relay.sessions.for_pc(pc_id).state == "active")
        s = env.relay.sessions.for_pc(pc_id)  # the relay opened it for the issuer principal, with no prompt
        assert s.opener.operator.principal_key == (USER1, "a") and s.opener.mode == "no_prompt"
        assert [p["pc_id"] for p in (await gok(env, "a", "support_list_pcs"))["pcs"]] == [pc_id]
        assert (await gok(env, "b", "support_list_pcs"))["pcs"] == []
        # the issuer is the principal: the same user as a bearer operator, or through another agent, is asked like anybody else
        pc = st.pc(pc_id)
        fm = env.relay.sessions._forced_mode
        assert fm(Operator(USER1, "n", None, "a"), pc, "ask") == "no_prompt"
        assert fm(Operator(USER1, "n"), pc, "no_prompt") == "ask" and fm(Operator(USER1, "n", None, "b"), pc, "no_prompt") == "ask"
        await d.close()
    run(go())



def test_a_bearer_quick_ticket_moved_by_migrate_legacy_stays_a_bearer_run(env_factory):
    """migrate-legacy puts a bearer operator's unspent quick ticket into a pool; the run must still open for the bearer operator (its row and
    credential checked), not for a phantom principal (bearer user, the pool's agent), and a gateway principal of the same user id is asked."""
    from test_quick import enroll_quick, publish, ticket_of
    from fake_daemon import FakeDaemon, new_key, pub_b64
    env = make(env_factory, bot_token=BOT_TOKEN, idle_s=1200.0)
    publish(env)
    st = env.relay.store

    async def go():
        link = await env.tool("support_quick_link", {"purpose": "fix the printer", "kind": "ai"}, user=OP_ALICE)
        assert not link["isError"], link["text"]
        h = ticket_of(link["data"]["download_url"])
        trow = st._db.execute("SELECT * FROM quick_tickets WHERE ticket_hash=?", (hashlib.sha256(h.encode()).hexdigest(),)).fetchone()
        assert trow["issuer_agent_id"] == "" and trow["pool_id"] is None
        r = await aadm(env, "POST", "/admin/migrate-legacy", {"agent_id": "a", "dry_run": False})
        assert r.status_code == 200 and r.json()["quick_tickets"] == 1, r.text
        pool_a = st.pool_by_agent("a")["pool_id"]
        trow = st._db.execute("SELECT * FROM quick_tickets WHERE ticket_hash=?", (hashlib.sha256(h.encode()).hexdigest(),)).fetchone()
        assert trow["pool_id"] == pool_a and st.quick_issuer_agent(dict(trow)) == ""  # moved into the pool, issued by nobody's agent
        sk = new_key()
        r = await enroll_quick(env, h, pubkey=pub_b64(sk))
        assert r.status_code == 200
        pc_id = r.json()["pc_id"]
        assert st.pc(pc_id)["pool_id"] == pool_a
        d = FakeDaemon(f"{env.ws_base}/tunnel", pc_id, sk, PROJECT_NUM, hostname="WIN-CLIENT")
        await d.connect()
        await until(lambda: env.relay.sessions.for_pc(pc_id) is not None and env.relay.sessions.for_pc(pc_id).state == "active")
        s = env.relay.sessions.for_pc(pc_id)
        assert s.opener.operator.principal_key == (OP_ALICE, "") and s.opener.mode == "no_prompt"  # the bearer operator, not (alice, "a")
        pc = st.pc(pc_id)
        fm = env.relay.sessions._forced_mode
        assert fm(Operator(OP_ALICE, "n"), pc, "ask") == "no_prompt"  # the real issuer joining its own run is not asked
        assert fm(Operator(OP_ALICE, "n", None, "a"), pc, "no_prompt") == "ask"  # a gateway principal of the same id is
        await d.close()
    run(go())


# ------------------------------------------------------------------ setting require_consent on the gateway path

def test_require_consent_refuses_a_principals_no_prompt_and_hides_foreign_pcs_as_before(env_factory, caplog):
    env = pools_env(env_factory, require_consent=True)

    async def go():
        da, pa = await pool_daemon(env, "a")
        db, pb = await pool_daemon(env, "b")
        args = {"purpose": "silent fix", "mode": "no_prompt"}
        with caplog.at_level(logging.INFO, logger="support.audit"):
            r = await g(env, "a", "support_session_open", {**args, "pc": pa})
        assert r["isError"] and "consent_required:" in r["text"], r["text"]
        rows = [json.loads(x.getMessage()) for x in caplog.records if x.name == "support.audit"]
        rows = [x for x in rows if x.get("event") == "tool"]
        assert len(rows) == 1 and rows[0]["outcome"] == "consent_required" and rows[0]["agent_id"] == "a", rows
        missing = await g(env, "a", "support_session_open", {**args, "pc": "pc_nope"})
        foreign = await g(env, "a", "support_session_open", {**args, "pc": pb})
        assert missing["isError"] and "unknown_pc" in missing["text"], missing
        assert foreign["isError"] and missing_form(foreign["text"]) == missing_form(missing["text"]), foreign
        assert not [m for d in (da, db) for m in d.received if m["t"] == "session_start"]
        await da.close(); await db.close()
    run(go())


def test_require_consent_is_reflected_to_a_signed_initialize_and_tools_list(env_factory):
    env = pools_env(env_factory, require_consent=True)
    r = gpost(env, rpc("initialize", {"protocolVersion": "2025-03-26"}), agent="a")
    assert r.status_code == 200, r.text
    assert r.json()["result"]["instructions"] == srv.INSTRUCTIONS_CONSENT.strip()
    r = gpost(env, rpc("tools/list"), agent="a")
    assert r.status_code == 200, r.text
    assert r.json()["result"] == srv._tools_list(True)
