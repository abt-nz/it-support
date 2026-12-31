# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Pool isolation end to end, written from the briefs: ONE user reaching the relay through TWO agents sees the other agent's objects exactly as
missing ones on every path (pcs, sessions, jobs, the job resource and its stall pictures, the tmp slot, requests, conversations, responsibles,
journal, recordings, push sessions), the bearer keeps the global view in `bearer,gateway`, and a bot message queued when its pool is closed
goes out as an orphan event, never to the closed pool's bot."""
from __future__ import annotations

import asyncio
import base64
import json
import time

import httpx

from conftest import new_daemon, run
from fake_daemon import DEFAULT_FEATURES, png
from it_support import support_bot
from test_gateway_pools import (BOT_TOKEN, USER1, _body, _reply, g, gok, missing_form, note_uris, opost, optoken, outbox, pools_env, push_session, rpc)
from test_jobs import until
from test_pools_admin import aadm, make, pool_daemon, put_pool
from test_requests import FEATS, LOGIN, NAME, SECRET, SID

STALL_FEATS = DEFAULT_FEATURES + ["job_stall", "support_requests"]


async def aop(*a, **k):
    """`opost` off the test's loop: the fake daemons live on it and must keep answering the relay's pings."""
    return await asyncio.to_thread(opost, *a, **k)


async def apush(*a, **k):
    return await asyncio.to_thread(push_session, *a, **k)


def _err(r: dict) -> str:
    return missing_form(r["text"])


def _rpc_error(r: httpx.Response) -> dict:
    return r.json()["error"]


def test_one_user_two_agents_sees_the_other_agents_objects_as_missing_on_every_path(env_factory):
    """USER1 owns everything below as agent `a`; the same USER1 as agent `b` gets the answer a missing object gets, for each tool and resource."""
    env = pools_env(env_factory)

    async def go():
        da, pa = await pool_daemon(env, "a", features=STALL_FEATS)
        db, pb = await pool_daemon(env, "b", features=STALL_FEATS)
        await until(lambda: env.relay.requests.tunnel(pa) is not None and env.relay.requests.tunnel(pb) is not None)
        da.job_script = {"hold": True}

        # a: a session, a background job that stalls with a picture, a screenshot in the tmp slot, a request, a responsible
        s = await gok(env, "a", "support_session_open", {"pc": pa, "purpose": "check the printer", "kind": "ai", "mode": "no_prompt"})
        sid = s["session_id"]
        job = await gok(env, "a", "support_exec", {"session_id": sid, "command": "sleep", "background": True})
        jid = job["job_id"]
        shot = png(40, 30)
        seq = await da.stall_job(jid, shots=[shot])
        await until(lambda: env.relay.jobs.get(jid).stall is not None and env.relay.jobs.get(jid).stall.get("shots"))
        shot_uri = f"it-support://job/{jid}/stall/{seq}/shot/0.png"
        tmp_shot = (await gok(env, "a", "support_screenshot", {"session_id": sid}))["executor_path"]
        ack = await da.request_msg(SID, SECRET, login=LOGIN, full_name=NAME, company="Acme")
        rid = ack["request_id"]
        conv = env.relay.requests.store.get(rid)["conversation_id"]
        await gok(env, "a", "support_responsible_add", {"user_id": USER1, "name": "Оля"})
        await gok(env, "b", "support_responsible_add", {"user_id": "tg-b", "name": "Борис"})  # b's own list, never a's
        # b: its own session (to run the file tools with) and PC
        sb = (await gok(env, "b", "support_session_open", {"pc": pb, "purpose": "check the vpn", "kind": "ai", "mode": "no_prompt"}))["session_id"]

        # ---- pcs
        for tool, args in (("support_session_open", {"purpose": "snoop around"}), ("support_pc_remove", {}), ("support_journal_read", {}),
                           ("support_journal_export", {}), ("support_recordings", {}), ("support_requests_list", {})):
            r = await g(env, "b", tool, {**args, "pc": pa})
            missing = await g(env, "b", tool, {**args, "pc": "pc_nope"})
            assert r["isError"] and "unknown_pc" in r["text"] and _err(r) == _err(missing), (tool, r["text"])
        assert [p["pc_id"] for p in (await gok(env, "b", "support_list_pcs"))["pcs"]] == [pb]
        assert env.relay.store.pc(pa)["state"] == "active"
        # ---- sessions
        for tool, args in (("support_session_status", {}), ("support_session_link", {}), ("support_session_close", {}), ("support_exec", {"command": "whoami"}),
                           ("support_screenshot", {}), ("support_click", {"x": 1, "y": 1}), ("support_file_list", {"path": "C:\\"}),
                           ("support_clipboard_get", {}), ("support_job_list", {})):
            r = await g(env, "b", tool, {"session_id": sid, **args})
            missing = await g(env, "b", tool, {"session_id": "s_nope", **args})
            assert r["isError"] and "unknown_session" in r["text"] and r["text"] == missing["text"], (tool, r["text"])
        assert (await gok(env, "a", "support_session_status", {"session_id": sid}))["you"]["ai"]  # nothing of a was closed
        # ---- jobs
        for tool in ("support_job_status", "support_job_output", "support_job_kill"):
            r = await g(env, "b", tool, {"job_id": jid})
            missing = await g(env, "b", tool, {"job_id": "j_nope"})
            assert r["isError"] and "unknown_job" in r["text"] and r["text"] == missing["text"], (tool, r["text"])
        # ---- the job resource and its stall picture: a reads them, b's push session cannot (read, subscribe, list), and the error is the missing one's
        pa_s, pb_s = await apush(env, "a"), await apush(env, "b")
        for uri in (f"it-support://job/{jid}", shot_uri):
            ok = (await aop(env, rpc("resources/read", {"uri": uri}), "a", session=pa_s)).json()
            assert "result" in ok, (uri, ok)
        pic = (await aop(env, rpc("resources/read", {"uri": shot_uri}), "a", session=pa_s)).json()["result"]["contents"][0]
        assert pic["mimeType"] == "image/png" and base64.b64decode(pic["blob"]) == shot
        for uri, nope in ((f"it-support://job/{jid}", "it-support://job/j_0000000000000000"), (shot_uri, "it-support://job/j_0000000000000000/stall/1/shot/0.png")):
            for method in ("resources/read", "resources/subscribe"):
                r = _rpc_error(await aop(env, rpc(method, {"uri": uri}), "b", session=pb_s))
                m = _rpc_error(await aop(env, rpc(method, {"uri": nope}), "b", session=pb_s))
                assert r["code"] == m["code"] == -32002 and missing_form(r["message"]) == missing_form(m["message"]), (uri, method, r, m)
        assert all(jid not in x["uri"] for x in (await aop(env, rpc("resources/list"), "b", session=pb_s)).json()["result"]["resources"])
        # ---- the tmp slot: a's screenshot is not a source for b (the same user, another agent), a's own slot still is
        assert f"/agent=a/" in tmp_shot
        denied = await g(env, "b", "support_file_push", {"session_id": sb, "file_path": tmp_shot, "dest_path": "C:\\Temp\\x.png"})
        absent = await g(env, "b", "support_file_push", {"session_id": sb, "file_path": tmp_shot.replace("agent=a", "agent=b"), "dest_path": "C:\\Temp\\x.png"})
        assert denied["isError"] and absent["isError"], (denied, absent)  # a's slot is not b's: refused whether or not the file is there
        assert not [m for m in db.received if m.get("t") == "file_put"] and "x.png" not in "".join(db.files)  # nothing reached b's PC
        own = await g(env, "a", "support_file_push", {"session_id": sid, "file_path": tmp_shot, "dest_path": "C:\\Temp\\x.png"})
        assert not own["isError"], own["text"]
        exported = await g(env, "a", "support_journal_export", {"pc": pa})
        assert not exported["isError"] and "/agent=a/" in exported["data"]["executor_path"]
        # ---- requests
        for tool, args in (("support_request_read", {}), ("support_request_reply", {"text": "hi"}), ("support_request_close", {}), ("support_delivery_resend", {})):
            r = await g(env, "b", tool, {"request_id": rid, **args})
            missing = await g(env, "b", tool, {"request_id": "rq_" + "0" * 20, **args})
            assert r["isError"] and "unknown_request" in r["text"] and r["text"] == missing["text"], (tool, r["text"])
        for uri in (f"it-support://request/{rid}", "it-support://request/rq_" + "0" * 20):
            assert _rpc_error(await aop(env, rpc("resources/read", {"uri": uri}), "b", session=pb_s))["code"] == -32002
        assert env.relay.requests.store.get(rid)["state"] == "open" and da.replies == []
        # ---- the conversation: the same id, a responsible in both pools, but b has no such conversation
        await gok(env, "b", "support_responsible_add", {"user_id": USER1, "name": "Оля"})
        r = await asyncio.to_thread(_reply, env, "b", USER1, _body(conv, "x", "rc-1"))
        miss = await asyncio.to_thread(_reply, env, "b", USER1, _body("cv_" + "0" * 20, "x", "rc-2"))
        assert r.status_code == miss.status_code == 404 and r.json()["error"] == miss.json()["error"] == "unknown_conversation" and da.replies == []
        # ---- responsibles: each pool has its own list; a removal in one never touches the other
        removed = await gok(env, "b", "support_responsible_remove", {"user_id": USER1})
        assert removed["removed"] is True and [x["user_id"] for x in (await gok(env, "a", "support_responsibles_list"))["responsibles"]] == [USER1]
        assert [x["user_id"] for x in (await gok(env, "b", "support_responsibles_list"))["responsibles"]] == ["tg-b"]
        # ---- journal and recordings of a's PC read as a
        jr = await gok(env, "a", "support_journal_read", {"pc": pa})
        assert "pool=a" in jr["journal"] and "pool=b" not in jr["journal"]
        assert "recordings" in await gok(env, "a", "support_recordings", {"pc": pa})
        # ---- push sessions: a's session id with b's token (and the reverse) is not found, a's notifications never reach b
        assert (await aop(env, rpc("resources/subscribe", {"uri": "it-support://requests"}), "b", session=pa_s)).status_code == 404
        assert (await aop(env, rpc("resources/subscribe", {"uri": "it-support://requests"}), "a", session=pb_s)).status_code == 404
        assert (await asyncio.to_thread(httpx.delete, f"{env.base}/mcp", headers={"Mcp-Session-Id": pa_s, **optoken("b")})).status_code == 404
        assert pa_s in env.relay.mcp_push.by_id and note_uris(env, pb_s) == []  # (the push of requests per pool: test_gateway_pools)
        assert not any(jid in json.dumps(m) for m in outbox(env, pb_s))
        await da.close(); await db.close()
    run(go())


def test_the_bearer_keeps_the_global_view_next_to_gateway_pools(env_factory):
    """`bearer,gateway`: the bearer operator reads every pool's session, job, request and the pool-less PC; gateway principals never see the pool-less one."""
    env = pools_env(env_factory)

    async def go():
        da, pa = await pool_daemon(env, "a", features=FEATS)
        db, pb = await pool_daemon(env, "b", features=FEATS)
        dl, pl = await new_daemon(env, features=FEATS)  # no pool: the legacy key
        await dl.connect()
        await until(lambda: all(env.relay.requests.tunnel(p) is not None for p in (pa, pb, pl)))
        for agent in ("a", "b", "c"):
            assert pl not in [p["pc_id"] for p in (await gok(env, agent, "support_list_pcs"))["pcs"]]
            r = await g(env, agent, "support_journal_read", {"pc": pl})
            assert r["isError"] and "unknown_pc" in r["text"]
        assert sorted(p["pc_id"] for p in (await env.tool("support_list_pcs", {}))["data"]["pcs"]) == sorted([pa, pb, pl])
        ra = (await da.request_msg(SID, "a asks", login=LOGIN, full_name=NAME))["request_id"]
        rb = (await db.request_msg(SID, "b asks", login=LOGIN, full_name=NAME))["request_id"]
        rl = (await dl.request_msg(SID, "legacy asks", login=LOGIN, full_name=NAME))["request_id"]
        listed = (await env.tool("support_requests_list", {}))["data"]
        assert sorted(r["request_id"] for r in listed["requests"]) == sorted([ra, rb, rl])
        for rid in (ra, rb, rl):  # the bearer reads a request of any pool and of no pool
            assert (await env.tool("support_request_read", {"request_id": rid}))["data"]["request_id"] == rid
        for agent in ("a", "b"):
            seen = [r["request_id"] for r in (await gok(env, agent, "support_requests_list"))["requests"]]
            assert rl not in seen and len(seen) == 1
        r = await g(env, "a", "support_request_read", {"request_id": rl})
        assert r["isError"] and "unknown_request" in r["text"]
        # a bearer session on a pool PC works, the gateway principal of that pool does not see the bearer's session as its own
        opened = await env.tool("support_session_open", {"pc": pb, "purpose": "bearer looks", "kind": "ai", "mode": "no_prompt"})
        assert not opened["isError"], opened["text"]
        assert (await g(env, "b", "support_session_status", {"session_id": opened["data"]["session_id"]}))["isError"]
        for d in (da, db, dl):
            await d.close()
    run(go())


def test_a_bot_message_queued_when_its_pool_closes_goes_out_as_an_orphan_event(env_factory, monkeypatch):
    LONG = 3600.0
    monkeypatch.setattr(support_bot, "BOT_RETRY_EXTRA_S", (LONG,))
    monkeypatch.setattr(support_bot, "BOT_RETRY_REPEAT_S", LONG)
    monkeypatch.setattr(support_bot, "BOT_IDLE_MAX_S", LONG)  # no tick of the worker within this test: only the close can wake it
    env = make(env_factory, bot_token=BOT_TOKEN)
    env.hook_status = 503  # the webhook of make() answers this status (see test_pools_admin.make)
    calls = env.calls  # every delivery attempt: {"body", "status"}
    put_pool(env, "a")

    async def go():
        d, pc = await pool_daemon(env, "a", features=FEATS)
        await until(lambda: env.relay.requests.tunnel(pc) is not None)
        pool = env.relay.store.pool_by_agent("a")["pool_id"]
        env.relay.requests.store.responsible_add("r1", "Resp", "x", 0, pool)
        ack = await d.request_msg(SID, "the printer is on fire", login=LOGIN, full_name=NAME)
        rid = ack["request_id"]
        await until(lambda: any(c["body"]["event"] == "support_message" for c in calls))
        first = [c["body"] for c in calls if c["body"]["event"] == "support_message"]
        assert all(b["agent_id"] == "a" and b["responsible_user_ids"] == ["r1"] for b in first)  # while the pool lives: its bot's event
        def parked():  # on the hour's retry, past the short in-call ones (they show `retrying` too)
            rows = env.relay.requests.store.bot_messages(("retrying",))
            return len(rows) == 1 and rows[0]["bot_next_at"] > time.time() + LONG / 2

        await until(parked)  # the bot's endpoint kept refusing it
        n_before = len(calls)
        env.hook_status = 200  # the webhook is back; nothing is sent before the close: the only waiting event is an hour away
        assert (await aadm(env, "POST", "/admin/pools/a/close", {"reason": "agent gone"})).status_code == 200
        # both events of the close are sent in the background, in either order
        await until(lambda: {"support_request", "pool_closed"} <= {c["body"]["event"] for c in calls[n_before:] if c["status"] == 200}, timeout=10)
        after = [c["body"] for c in calls[n_before:]]
        notice = next(b for b in after if b["event"] == "support_request")
        assert notice["agent_id"] is None and notice["pc_id"] == pc  # the closed pool's message is announced to the agents as an orphan's
        assert not [b for b in after if b["event"] == "support_message" and b.get("agent_id")]  # and never again to the closed agent's bot
        assert {b["event"]: b for b in after}["pool_closed"]["agent_id"] == "a"
        await d.close()
    run(go())
