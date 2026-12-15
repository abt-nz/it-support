# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The request cursor and the long-poll wake-up of a gateway principal are its pool's: another pool's support traffic (its volume, its timing)
is not observable through them. The bearer operator keeps the global cursor."""
from __future__ import annotations

import asyncio
import json
import time

from conftest import OP_ALICE, run
from test_gateway_pools import gok, opost, pools_env, push_session, request_daemons, rpc
from test_jobs import until
from test_requests import LOGIN, NAME, SID


def test_a_pool_does_not_see_another_pools_cursor_move(env_factory):
    env = pools_env(env_factory)
    st = env.relay.requests.store

    async def go():
        da, pa, db, pb = await request_daemons(env)
        before_b = (await gok(env, "b", "support_requests_list"))["cursor"]
        before_a = (await gok(env, "a", "support_requests_list"))["cursor"]
        before_bearer = (await env.tool("support_requests_list", {}))["data"]["cursor"]
        ack = await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME)
        la, lb = await gok(env, "a", "support_requests_list"), await gok(env, "b", "support_requests_list")
        assert lb["cursor"] == before_b and lb["requests"] == [] and lb["open"] == 0  # pool b saw nothing: no cursor movement, no rows
        assert la["cursor"] > before_a and [r["request_id"] for r in la["requests"]] == [ack["request_id"]]
        assert (await env.tool("support_requests_list", {}))["data"]["cursor"] > before_bearer  # the bearer's global cursor moved
        # each pool's own writes move its own cursor only
        cb = lb["cursor"]
        await db.request_msg(SID, "vpn is down", login=LOGIN, full_name=NAME)
        assert (await gok(env, "b", "support_requests_list"))["cursor"] > cb
        assert (await gok(env, "a", "support_requests_list"))["cursor"] == la["cursor"]
        await da.close(); await db.close()
    run(go())


def test_a_pool_scoped_long_poll_is_not_woken_by_another_pool(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa, db, pb = await request_daemons(env)
        cur_b = (await gok(env, "b", "support_requests_list"))["cursor"]
        poll = asyncio.ensure_future(gok(env, "b", "support_requests_list", {"since": cur_b, "wait_s": 2}))
        await asyncio.sleep(0.3)
        t0 = time.monotonic()
        await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME)  # another pool's traffic
        doc = await poll
        assert time.monotonic() - t0 >= 1.2, "the long poll of pool b returned early for a change in pool a"
        assert doc["cursor"] == cur_b and doc["requests"] == []
        # its own pool's change does wake it
        poll = asyncio.ensure_future(gok(env, "b", "support_requests_list", {"since": cur_b, "wait_s": 5}))
        await asyncio.sleep(0.3)
        t0 = time.monotonic()
        await db.request_msg(SID, "vpn is down", login=LOGIN, full_name=NAME)
        doc = await poll
        assert time.monotonic() - t0 < 3 and doc["cursor"] > cur_b and len(doc["requests"]) == 1
        # the bearer's long poll is global: any pool wakes it
        cur = (await env.tool("support_requests_list", {}))["data"]["cursor"]
        poll = asyncio.ensure_future(env.tool("support_requests_list", {"since": cur, "wait_s": 5}))
        await asyncio.sleep(0.3)
        await da.request_msg(SID, "second", login=LOGIN, full_name=NAME)
        assert (await poll)["data"]["cursor"] > cur
        await da.close(); await db.close()
    run(go())


def test_the_resource_read_carries_the_pools_cursor_and_an_agent_without_a_pool_sees_zero(env_factory):
    env = pools_env(env_factory)

    async def go():
        da, pa, db, pb = await request_daemons(env)
        sb, snew = push_session(env, "b"), push_session(env, "c-no-pool-yet")
        await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME)
        await until(lambda: env.relay.requests.store.cursor() > 0)
        doc_b = json.loads(opost(env, rpc("resources/read", {"uri": "it-support://requests"}), "b", session=sb).json()["result"]["contents"][0]["text"])
        assert doc_b["cursor"] == 0 and doc_b["requests"] == []  # pool b's queue never changed
        # an agent that has no pool yet (the operator-token resources/read of the queue): zero, whatever other pools do
        doc_n = json.loads(opost(env, rpc("resources/read", {"uri": "it-support://requests"}), "c-no-pool-yet", session=snew).json()["result"]["contents"][0]["text"])
        assert doc_n["cursor"] == 0 and doc_n["requests"] == []
        await da.close(); await db.close()
    run(go())


def test_closing_and_marking_seen_bump_the_requests_own_pool(env_factory):
    env = pools_env(env_factory)
    st = env.relay.requests.store

    async def go():
        da, pa, db, pb = await request_daemons(env)
        ack = await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME)
        pool_a, pool_b = env.relay.store.pool_by_agent("a")["pool_id"], env.relay.store.pool_by_agent("b")["pool_id"]
        a0, b0 = st.cursor(pool_a), st.cursor(pool_b)
        assert (await gok(env, "a", "support_request_close", {"request_id": ack["request_id"]}))["state"] == "closed"
        assert st.cursor(pool_a) > a0 and st.cursor(pool_b) == b0
        assert st.pool_of_request(ack["request_id"]) == pool_a and st.pool_of_request("rq_" + "0" * 20) is None
        await da.close(); await db.close()
    run(go())


def test_an_assigned_orphan_wakes_and_moves_its_new_pools_cursor(env_factory):
    from test_pools_admin import aadm
    env = pools_env(env_factory)
    st = env.relay.requests.store

    async def go():
        da, pa, db, pb = await request_daemons(env)
        await da.request_msg(SID, "printer is down", login=LOGIN, full_name=NAME)
        assert (await aadm(env, "POST", "/admin/pools/a/close", {"reason": "gone"})).status_code == 200
        pool_b = env.relay.store.pool_by_agent("b")["pool_id"]
        b0 = st.cursor(pool_b)
        assert (await gok(env, "b", "support_requests_list"))["requests"] == []
        r = await aadm(env, "POST", f"/admin/pcs/{pa}/assign", {"agent_id": "b"})
        assert r.status_code == 200, r.text
        assert st.cursor(pool_b) > b0
        doc = await gok(env, "b", "support_requests_list")
        assert doc["cursor"] == st.cursor(pool_b) and len(doc["requests"]) == 1
        await da.close(); await db.close()
    run(go())
