# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""WP-B independent spec tests: MCP stateful-optional sessions, GET SSE, resources, subscribe (written from the plan only)."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from conftest import OP_ALICE, OP_BOB, run

URI = "it-support://job/j_spec1"
URI2 = "it-support://job/j_spec2"
SECRET_URI = "it-support://job/j_secret"


class Provider:
    prefix = "it-support://job/"

    def __init__(self):
        self.allowed: dict[str, set[str]] = {}  # uri -> user ids allowed

    def list(self, op):
        return [{"uri": u, "name": u, "mimeType": "application/json"} for u, us in self.allowed.items() if op.user_id in us]

    def read(self, op, uri):
        return [{"uri": uri, "mimeType": "application/json", "text": json.dumps({"hello": uri})}]

    def can_read(self, op, uri):
        return op.user_id in self.allowed.get(uri, set())


@pytest.fixture()
def prov(env):
    p = Provider()
    p.allowed = {URI: {OP_ALICE}, URI2: {OP_ALICE}, SECRET_URI: {OP_BOB}}
    env.relay.mcp_push.register(p)
    return p


def rpc(method, params=None, id_=1):
    m = {"jsonrpc": "2.0", "method": method}
    if id_ is not None:
        m["id"] = id_
    if params is not None:
        m["params"] = params
    return m


async def post(env, body, user=OP_ALICE, sid=None, headers=None):
    h = env.headers(user)
    if sid:
        h["Mcp-Session-Id"] = sid
    h.update(headers or {})
    async with httpx.AsyncClient(timeout=10) as c:
        return await c.post(f"{env.base}/mcp", headers=h, json=body)


async def init(env, user=OP_ALICE) -> str:
    r = await post(env, rpc("initialize", {"protocolVersion": "2025-03-26"}), user)
    assert r.status_code == 200
    sid = r.headers.get("Mcp-Session-Id")
    assert sid
    return sid


class Stream:
    """A GET /mcp SSE reader collecting events and comments."""

    def __init__(self, env, sid, user=OP_ALICE, last_id=None):
        self.env, self.sid, self.user, self.last_id = env, sid, user, last_id
        self.events: list[dict] = []
        self.comments: list[str] = []
        self.ended = asyncio.Event()
        self.status = None
        self.headers = None
        self.started = asyncio.Event()
        self.task = None

    async def _run(self):
        h = self.env.headers(self.user)
        h["Accept"] = "text/event-stream"
        h["Mcp-Session-Id"] = self.sid
        if self.last_id is not None:
            h["Last-Event-ID"] = str(self.last_id)
        try:
            async with httpx.AsyncClient(timeout=None) as c:
                async with c.stream("GET", f"{self.env.base}/mcp", headers=h) as r:
                    self.status, self.headers = r.status_code, r.headers
                    self.started.set()
                    cur: dict = {}
                    async for line in r.aiter_lines():
                        if line == "":
                            if cur:
                                self.events.append(cur)
                            cur = {}
                        elif line.startswith(":"):
                            self.comments.append(line)
                        else:
                            k, _, v = line.partition(":")
                            cur[k] = v.lstrip(" ")
        except Exception:
            pass
        finally:
            self.started.set()
            self.ended.set()

    async def open(self):
        self.task = asyncio.create_task(self._run())
        await asyncio.wait_for(self.started.wait(), 5)
        return self

    async def wait_events(self, n, timeout=30):
        # long on purpose: a stalled runner must not fail a test
        end = time.monotonic() + timeout
        while len(self.events) < n and time.monotonic() < end:
            await asyncio.sleep(0.02)
        return self.events

    async def close(self):
        if self.task:
            self.task.cancel()
            try:
                await self.task
            except BaseException:
                pass


def publish(env, uri, meta=None):
    async def go():
        return env.relay.mcp_push.publish(uri, meta or {})
    return env.on_relay_loop(go)


async def subscribe(env, sid, uri, user=OP_ALICE):
    return await post(env, rpc("resources/subscribe", {"uri": uri}), user, sid=sid)


# ---------------- JSON-RPC surface

def test_initialize_session_and_capabilities(env):
    async def go():
        r = await post(env, rpc("initialize", {"protocolVersion": "2025-03-26"}))
        res = r.json()["result"]
        assert r.headers["Mcp-Session-Id"]
        assert res["capabilities"]["tools"] == {}
        assert res["capabilities"]["resources"] == {"subscribe": True, "listChanged": False}
        r2 = await post(env, rpc("initialize", {"protocolVersion": "2025-03-26"}))
        assert r2.headers["Mcp-Session-Id"] != r.headers["Mcp-Session-Id"]
    run(go())


def test_ping_notifications_and_batch(env):
    async def go():
        r = await post(env, rpc("ping"))
        assert r.status_code == 200 and r.json()["result"] == {}
        for m in ("notifications/initialized", "notifications/cancelled", "notifications/whatever"):
            r = await post(env, rpc(m, {"requestId": 1}, id_=None))
            assert r.status_code == 202, m
        r = await post(env, [rpc("ping")])
        assert r.status_code < 500
        assert r.json()["error"]["code"] == -32600
        assert "batch" in r.json()["error"]["message"].lower()
        r = await post(env, rpc("nope"))
        assert r.json()["error"]["code"] == -32601
    run(go())


def test_stateless_clients_still_served(env):
    async def go():
        for sid in (None, "deadbeef" * 4):
            r = await post(env, rpc("tools/list"), sid=sid)
            assert r.status_code == 200 and r.json()["result"]["tools"]
            r = await post(env, rpc("ping"), sid=sid)
            assert r.status_code == 200
            r = await post(env, rpc("resources/list"), sid=sid)
            assert r.status_code == 200
        r = await post(env, rpc("tools/call", {"name": "support_list_pcs", "arguments": {}}), sid="nope")
        assert r.status_code == 200 and "result" in r.json()
    run(go())


def test_resources_list_templates_read(env, prov):
    async def go():
        r = await post(env, rpc("resources/list"))
        uris = [x["uri"] for x in r.json()["result"]["resources"]]
        assert URI in uris and SECRET_URI not in uris
        r = await post(env, rpc("resources/templates/list"))
        t = {x["uriTemplate"] for x in r.json()["result"]["resourceTemplates"]}
        assert {"it-support://job/{job_id}", "it-support://request/{request_id}"} <= t
        r = await post(env, rpc("resources/read", {"uri": URI}))
        c = r.json()["result"]["contents"]
        assert c[0]["uri"] == URI and c[0]["mimeType"] and ("text" in c[0] or "blob" in c[0])
        # unknown URI, foreign resource, and non-string uri: the same not-found error
        for u in ("it-support://job/nonexistent", SECRET_URI, "other://x"):
            r = await post(env, rpc("resources/read", {"uri": u}))
            assert r.json()["error"]["code"] == -32002, u
            assert r.json()["error"]["message"] == "resource not found"
        # the foreign error is indistinguishable from the unknown one
        a = (await post(env, rpc("resources/read", {"uri": SECRET_URI}))).json()["error"]
        b = (await post(env, rpc("resources/read", {"uri": "it-support://job/zzz"}))).json()["error"]
        assert a == b
    run(go())


def test_subscribe_needs_valid_session(env, prov):
    async def go():
        for sid in (None, "unknownid"):
            r = await subscribe(env, sid, URI)
            assert r.status_code == 404
            assert r.json()["error"]["code"] == -32600
            r = await post(env, rpc("resources/unsubscribe", {"uri": URI}), sid=sid)
            assert r.status_code == 404
        sid = await init(env)
        # a foreign operator's session id is not valid for another operator
        r = await subscribe(env, sid, URI, user=OP_BOB)
        assert r.status_code == 404
        r = await subscribe(env, sid, URI)
        assert r.status_code == 200 and r.json()["result"] == {}
        r = await post(env, rpc("resources/unsubscribe", {"uri": URI}), sid=sid)
        assert r.status_code == 200 and r.json()["result"] == {}
        # subscribe to something not readable
        r = await subscribe(env, sid, SECRET_URI)
        assert "error" in r.json() and r.json()["error"]["code"] == -32002
        r = await subscribe(env, sid, "it-support://job/nope")
        assert r.json()["error"]["code"] == -32002
        assert env.relay.mcp_push.subscribers(SECRET_URI) == []
    run(go())


# ---------------- GET SSE

def test_get_validation(env, prov):
    async def go():
        sid = await init(env)
        bsid = await init(env, OP_BOB)
        async with httpx.AsyncClient(timeout=5) as c:
            base = env.headers()
            sse = {"Accept": "text/event-stream"}
            r = await c.get(f"{env.base}/mcp", headers={**base, **sse})
            assert r.status_code == 400  # no session id
            r = await c.get(f"{env.base}/mcp", headers={**base, **sse, "Mcp-Session-Id": "unknown"})
            assert r.status_code == 404
            r = await c.get(f"{env.base}/mcp", headers={**base, **sse, "Mcp-Session-Id": bsid})
            assert r.status_code == 404  # another operator's id
            r = await c.get(f"{env.base}/mcp", headers={**base, "Accept": "application/json", "Mcp-Session-Id": sid})
            assert r.status_code == 405
            r = await c.get(f"{env.base}/mcp", headers={**base, "Accept": "", "Mcp-Session-Id": sid})
            assert r.status_code == 405
            r = await c.get(f"{env.base}/mcp", headers={"Authorization": "Bearer its_" + "z" * 43, **sse, "Mcp-Session-Id": sid})
            assert r.status_code == 401
            r = await c.get(f"{env.base}/mcp", headers={**sse, "Mcp-Session-Id": sid})
            assert r.status_code == 401
    run(go())


def test_sse_headers_and_push(env, prov):
    async def go():
        sid = await init(env)
        s = await Stream(env, sid).open()
        try:
            assert s.status == 200
            assert s.headers["content-type"].startswith("text/event-stream")
            assert "no-store" in s.headers["cache-control"]
            assert s.headers.get("x-accel-buffering") == "no"
            assert (await subscribe(env, sid, URI)).status_code == 200
            assert await publish(env, URI, {"it-support/event": "finished"}) == 1
            evs = await s.wait_events(1)
            assert len(evs) == 1
            e = evs[0]
            assert e["event"] == "message" and int(e["id"]) >= 0
            msg = json.loads(e["data"])
            assert msg["jsonrpc"] == "2.0" and msg["method"] == "notifications/resources/updated"
            assert msg["params"]["uri"] == URI
            assert msg["params"]["_meta"]["it-support/event"] == "finished"
            assert "id" not in msg  # a notification
            # not subscribed -> no event, and returns 0
            assert await publish(env, URI2) == 0
            # unsubscribe stops pushes
            await post(env, rpc("resources/unsubscribe", {"uri": URI}), sid=sid)
            assert await publish(env, URI) == 0
            await asyncio.sleep(0.2)
            assert len(s.events) == 1
        finally:
            await s.close()
    run(go())


def test_event_ids_increase_and_other_sessions_isolated(env, prov):
    async def go():
        sid1, sid2 = await init(env), await init(env)
        s1 = await Stream(env, sid1).open()
        s2 = await Stream(env, sid2).open()
        try:
            await subscribe(env, sid1, URI)  # sid2 not subscribed
            for _ in range(3):
                await publish(env, URI)
            evs = await s1.wait_events(3)
            ids = [int(e["id"]) for e in evs]
            assert ids == sorted(ids) and len(set(ids)) == 3
            await asyncio.sleep(0.2)
            assert s2.events == []
        finally:
            await s1.close()
            await s2.close()
    run(go())


def test_access_lost_no_push(env, prov):
    async def go():
        sid = await init(env)
        s = await Stream(env, sid).open()
        try:
            await subscribe(env, sid, URI)
            prov.allowed[URI] = set()  # access removed
            assert await publish(env, URI) == 0
            await asyncio.sleep(0.2)
            assert s.events == []
        finally:
            await s.close()
    run(go())


def test_replay_after_last_event_id(env, prov):
    async def go():
        sid = await init(env)
        await subscribe(env, sid, URI)
        s = await Stream(env, sid).open()
        for _ in range(2):
            await publish(env, URI, {"n": 1})
        evs = await s.wait_events(2)
        first, second = int(evs[0]["id"]), int(evs[1]["id"])
        await s.close()
        await asyncio.sleep(0.1)
        for _ in range(3):
            await publish(env, URI, {"n": 2})  # no stream open: buffered
        s2 = await Stream(env, sid, last_id=first).open()
        try:
            evs2 = await s2.wait_events(4)
            ids = [int(e["id"]) for e in evs2]
            assert ids[0] == second and len(ids) == 4 and ids == sorted(ids)
            assert first not in ids
            await asyncio.sleep(0.2)
            assert len(s2.events) == 4
        finally:
            await s2.close()
        # Last-Event-ID at the end: nothing replayed
        s3 = await Stream(env, sid, last_id=ids[-1]).open()
        try:
            await asyncio.sleep(0.3)
            assert s3.events == []
        finally:
            await s3.close()
    run(go())


def test_ring_drops_oldest(env_factory):
    env = env_factory(settings={"mcp_event_buffer": 5})
    p = Provider()
    p.allowed = {URI: {OP_ALICE}}
    env.relay.mcp_push.register(p)

    async def go():
        sid = await init(env)
        await subscribe(env, sid, URI)
        for i in range(12):
            await publish(env, URI, {"n": i})
        s = await Stream(env, sid).open()  # no Last-Event-ID: replays whatever the ring holds
        try:
            await asyncio.sleep(0.5)
            evs = s.events
            assert 0 < len(evs) <= 5
            ns = [json.loads(e["data"])["params"]["_meta"]["n"] for e in evs]
            assert ns[-1] == 11 and 0 not in ns  # the oldest went
        finally:
            await s.close()
    run(go())


def test_second_get_replaces_first(env, prov):
    async def go():
        sid = await init(env)
        await subscribe(env, sid, URI)
        s1 = await Stream(env, sid).open()
        s2 = await Stream(env, sid).open()
        try:
            await asyncio.wait_for(s1.ended.wait(), 5)
            await publish(env, URI)
            await s2.wait_events(1)
            assert len(s2.events) == 1 and s1.events == []
        finally:
            await s1.close()
            await s2.close()
    run(go())


def test_delete_ends_stream_and_drops_session(env, prov):
    async def go():
        sid = await init(env)
        s = await Stream(env, sid).open()
        try:
            async with httpx.AsyncClient(timeout=5) as c:
                r = await c.delete(f"{env.base}/mcp", headers={**env.headers(), "Mcp-Session-Id": sid})
                assert r.status_code == 204
            await asyncio.wait_for(s.ended.wait(), 5)
            r = await subscribe(env, sid, URI)
            assert r.status_code == 404
        finally:
            await s.close()
    run(go())


def test_delete_foreign_session_keeps_it(env, prov):
    async def go():
        sid = await init(env)
        async with httpx.AsyncClient(timeout=5) as c:
            await c.delete(f"{env.base}/mcp", headers={**env.headers(OP_BOB), "Mcp-Session-Id": sid})
        r = await subscribe(env, sid, URI)
        assert r.status_code == 200
    run(go())


def test_revoke_token_closes_stream(env, prov):
    async def go():
        sid = await init(env)
        s = await Stream(env, sid).open()
        try:
            ops = env.relay.auth
            op = ops.lookup(env.tokens[OP_ALICE])
            cred = op.credential
            tid = getattr(cred, "token_id", None) or getattr(cred, "id", None)
            assert tid
            assert ops.revoke_token(tid)
            await asyncio.wait_for(s.ended.wait(), 5)
            for _ in range(50):
                if sid not in env.relay.mcp_push.by_id:
                    break
                await asyncio.sleep(0.1)
            assert sid not in env.relay.mcp_push.by_id
        finally:
            await s.close()
    run(go())


def test_ping_comment_line(env_factory):
    env = env_factory(settings={"mcp_sse_ping_s": 0.2})

    async def go():
        sid = await init(env)
        s = await Stream(env, sid).open()
        try:
            end = time.monotonic() + 3
            while not any(c.replace(" ", "") == ":ping" for c in s.comments) and time.monotonic() < end:
                await asyncio.sleep(0.05)
            assert any(c.replace(" ", "") == ":ping" for c in s.comments)
        finally:
            await s.close()
    run(go())


# ---------------- limits and expiry

def test_sessions_per_operator_cap(env_factory):
    env = env_factory(settings={"mcp_sessions_per_operator": 3})

    async def go():
        sids = [await init(env) for _ in range(5)]
        bob = await init(env, OP_BOB)
        live = env.relay.mcp_push.by_id
        assert len([s for s in live.values() if s.user_id == OP_ALICE]) == 3
        assert sids[0] not in live and sids[1] not in live and sids[4] in live  # the oldest were dropped
        assert bob in live
    run(go())


def test_expiry_idle_session_without_stream(env_factory):
    env = env_factory(settings={"mcp_session_ttl_s": 0.5})

    async def go():
        idle = await init(env)
        streamed = await init(env)
        s = await Stream(env, streamed).open()
        try:
            for _ in range(60):
                if idle not in env.relay.mcp_push.by_id:
                    break
                await asyncio.sleep(0.1)
            assert idle not in env.relay.mcp_push.by_id
            assert streamed in env.relay.mcp_push.by_id  # open stream: not expired
        finally:
            await s.close()
    run(go())


# ---------------- shutdown regression

def test_stop_with_open_stream_is_prompt(env_factory):
    env = env_factory()

    async def go():
        sid = await init(env)
        s = await Stream(env, sid).open()
        assert s.status == 200
        t0 = time.monotonic()
        await asyncio.get_running_loop().run_in_executor(None, env.stop)
        took = time.monotonic() - t0
        assert not env.thread.is_alive(), "relay did not stop with an open SSE stream"
        assert took < 8
        await s.close()
    run(go())


# ---------------- unit tests without the server

def _op(uid="u1"):
    from it_support.auth.store import Operator
    return Operator(user_id=uid, name=uid)


def test_unit_ring_and_replay():
    from it_support.mcp_push import McpPush
    p = McpPush(buffer=4)
    s = p.create(_op())
    ids = [s.push({"n": i}) for i in range(10)]
    assert ids == sorted(ids) and len(set(ids)) == 10
    kept = s.missed(None)
    assert len(kept) == 4 and [m["n"] for _, m in kept] == [6, 7, 8, 9]
    last = kept[1][0]
    assert [m["n"] for _, m in s.missed(last)] == [8, 9]
    assert s.missed(ids[-1]) == []


def test_unit_get_isolated_and_cap():
    from it_support.mcp_push import McpPush
    p = McpPush(per_operator=2)
    a1, a2, a3 = (p.create(_op("a")) for _ in range(3))
    b = p.create(_op("b"))
    assert p.get(a1.id, _op("a")) is None and p.get(a3.id, _op("a")) is a3
    assert p.get(a3.id, _op("b")) is None
    assert p.get(None, _op("a")) is None and p.get("x", _op("a")) is None
    assert p.get(b.id, _op("b")) is b
    assert p.drop(b.id) and not p.drop(b.id)


def test_unit_expire_idle_and_revoked():
    from it_support.mcp_push import McpPush
    now = [0.0]
    live = {"ok": True}
    p = McpPush(ttl_s=100, clock=lambda: now[0], credential_live=lambda uid, cred: live["ok"] or uid != "r")
    a = p.create(_op("a"))
    r = p.create(_op("r"))
    assert p.expire() == []
    live["ok"] = False
    assert p.expire() == [r.id] and a.id in p.by_id
    now[0] = 101
    assert p.expire() == [a.id]


def test_unit_publish_requires_subscription_and_read_access():
    from it_support.mcp_push import McpPush
    p = McpPush()
    prov = Provider()
    prov.allowed = {URI: {"a"}}
    p.register(prov)
    a = p.create(_op("a"))
    b = p.create(_op("b"))
    assert p.publish(URI) == 0
    assert a.subscribe(URI)
    b.subs.add(URI)  # even if forced in, can_read is rechecked
    assert p.publish(URI, {"k": "v"}) == 1
    (eid, msg), = a.missed(None)
    assert msg["params"] == {"uri": URI, "_meta": {"k": "v"}}
    assert b.missed(None) == []


def test_every_new_session_is_subscribed_to_the_shared_requests_resource(env):
    async def go():
        a, b = await init(env), await init(env, OP_BOB)
        for sid in (a, b):
            assert env.relay.mcp_push.by_id[sid].subs == {"it-support://requests"}
        assert [x["uri"] for x in (await post(env, rpc("resources/list"), sid=a)).json()["result"]["resources"] if "request" in x["uri"]] == ["it-support://requests"]
        assert (await post(env, rpc("resources/unsubscribe", {"uri": "it-support://requests"}), sid=a)).json()["result"] == {}
        assert env.relay.mcp_push.by_id[a].subs == set()
    run(go())
