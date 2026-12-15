# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""WP-B: MCP push infrastructure. Stateful-optional MCP sessions (`Mcp-Session-Id`), `ping`/`notifications/*`, resources and
subscriptions, the SSE stream of `GET /mcp` (replay with Last-Event-ID, replacing GET, DELETE, revoke), and the shutdown with a
stream open. Real uvicorn through `env`; the McpSession ring and the expiry are also tested without a server."""
from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest

from conftest import OP_ALICE, OP_BOB, run
from it_support import mcp_push
from it_support.auth import Operator
from it_support.auth.store import Credential
from it_support.mcp_push import McpPush, McpSession

TEST_URI = "it-support://test/one"
REQ = "it-support://requests"  # every new MCP session is subscribed to it at initialize (requests_autosubscribe)


def not_requests(resources):
    return [x for x in resources if not x["uri"].startswith("it-support://request")]


class TestProvider:
    """A resource provider for the tests: `it-support://test/<name>`, readable by `owner` only (None = everybody)."""

    __test__ = False
    prefix = "it-support://test/"

    def __init__(self, owner: str | None = None) -> None:
        self.owner = owner
        self.denied: set[str] = set()
        self.text = "hello"

    def can_read(self, op, uri):
        return uri not in self.denied and (self.owner is None or op.user_id == self.owner)

    def list(self, op):
        return [{"uri": TEST_URI, "name": "one", "mimeType": "text/plain"}] if self.can_read(op, TEST_URI) else []

    def read(self, op, uri):
        return [{"uri": uri, "mimeType": "text/plain", "text": self.text}]


def rpc(method: str, params: dict | None = None, id: int = 1) -> dict:
    return {"jsonrpc": "2.0", "id": id, "method": method, **({"params": params} if params is not None else {})}


async def post(env, body, user=OP_ALICE, sid: str | None = None, raw: bytes | None = None, headers: dict | None = None) -> httpx.Response:
    h = env.headers(user) | ({"Mcp-Session-Id": sid} if sid else {}) | (headers or {})
    async with httpx.AsyncClient(timeout=10) as c:
        if raw is not None:
            return await c.post(f"{env.base}/mcp", headers=h, content=raw)
        return await c.post(f"{env.base}/mcp", headers=h, json=body)


async def initialize(env, user=OP_ALICE) -> str:
    r = await post(env, rpc("initialize", {"protocolVersion": "2025-03-26"}), user)
    assert r.status_code == 200
    sid = r.headers["mcp-session-id"]
    assert len(sid) == 32
    return sid


def sse_headers(env, sid: str | None, user=OP_ALICE, last: str | None = None) -> dict:
    h = env.headers(user) | {"Accept": "text/event-stream"}
    if sid:
        h["Mcp-Session-Id"] = sid
    if last is not None:
        h["Last-Event-ID"] = last
    return h


def _lines(resp: httpx.Response):
    """One line iterator per response (a response can be streamed once); kept on the response itself."""
    if not hasattr(resp, "_sse_lines"):
        resp._sse_lines = resp.aiter_lines()  # type: ignore[attr-defined]
    return resp._sse_lines  # type: ignore[attr-defined]


async def read_events(resp: httpx.Response, n: int, timeout: float = 5.0) -> list[dict]:
    """The first ``n`` SSE events (comments skipped): [{id, event, data(parsed)}]. Fails when they do not arrive in time."""
    out: list[dict] = []
    cur: dict = {}
    lines = _lines(resp)

    async def go() -> None:
        async for line in lines:
            if line == "":
                if "data" in cur:
                    out.append({"id": cur.get("id"), "event": cur.get("event"), "data": json.loads(cur["data"])})
                    if len(out) >= n:
                        return
                cur.clear()
            elif not line.startswith(":"):
                k, _, v = line.partition(":")
                cur[k] = v.lstrip(" ")

    await asyncio.wait_for(go(), timeout)
    return out


async def stream_ended(resp: httpx.Response, timeout: float = 5.0) -> bool:
    """True when the server ends the stream within ``timeout`` (only comments may arrive)."""
    lines = _lines(resp)

    async def go() -> None:
        async for line in lines:
            assert line == "" or line.startswith(":"), line
    try:
        await asyncio.wait_for(go(), timeout)
        return True
    except (asyncio.TimeoutError, httpx.HTTPError):
        return False


def publish(env, uri=TEST_URI, **meta) -> int:
    async def go():
        return env.relay.mcp_push.publish(uri, {mcp_push.EVENT_META: "changed", **meta})
    return go  # type: ignore[return-value]


async def pub(env, uri=TEST_URI, **meta) -> int:
    return await env.on_relay_loop(publish(env, uri, **meta))


async def subscribe(env, sid: str, uri=TEST_URI, user=OP_ALICE) -> httpx.Response:
    return await post(env, rpc("resources/subscribe", {"uri": uri}), user, sid)


# ------------------------------------------------------------------ envelope

def test_initialize_returns_session_id_and_resources_capability(env):
    async def go():
        r = await post(env, rpc("initialize", {"protocolVersion": "2025-03-26"}))
        res = r.json()["result"]
        assert res["capabilities"] == {"tools": {}, "resources": {"subscribe": True, "listChanged": False}}
        sid = r.headers["mcp-session-id"]
        assert sid in env.relay.mcp_push.by_id and env.relay.mcp_push.by_id[sid].user_id == OP_ALICE
        assert await initialize(env) != sid  # a new id every time
    run(go())


def test_ping_notifications_and_bad_bodies(env):
    async def go():
        assert (await post(env, rpc("ping"))).json() == {"jsonrpc": "2.0", "id": 1, "result": {}}
        for m in ("notifications/initialized", "notifications/cancelled", "notifications/roots/list_changed"):
            r = await post(env, {"jsonrpc": "2.0", "method": m, "params": {}})
            assert r.status_code == 202 and r.content == b"", m
        # a client's answer to a server request is accepted and ignored
        assert (await post(env, {"jsonrpc": "2.0", "id": 5, "result": {}})).status_code == 202
        r = await post(env, [rpc("ping"), rpc("ping", id=2)])
        assert r.status_code == 400 and r.json()["error"]["code"] == -32600 and "batch" in r.json()["error"]["message"]
        r = await post(env, None, raw=b"{not json")
        assert r.status_code == 400 and r.json()["error"]["code"] == -32700
        r = await post(env, None, raw=b'"a string"')
        assert r.status_code == 400 and r.json()["error"]["code"] == -32600
        r = await post(env, {"jsonrpc": "2.0", "id": 1, "method": 7})
        assert r.status_code == 400 and r.json()["error"]["code"] == -32600
        assert (await post(env, rpc("nope"))).json()["error"]["code"] == -32601
    run(go())


def test_stateless_client_and_foreign_or_unknown_id_are_served(env):
    async def go():
        for sid in (None, "0" * 32, "garbage"):
            r = await post(env, rpc("tools/list"), sid=sid)
            assert r.status_code == 200 and r.json()["result"]["tools"], sid
        alice = await initialize(env)
        # Bob presenting Alice's id is served as a stateless caller; nothing of Alice's session is touched or revealed
        before = env.relay.mcp_push.by_id[alice].last_seen
        r = await post(env, rpc("tools/list"), OP_BOB, alice)
        assert r.status_code == 200 and env.relay.mcp_push.by_id[alice].last_seen == before
        assert (await post(env, rpc("ping"), sid=alice)).status_code == 200
        assert env.relay.mcp_push.by_id[alice].last_seen > before
        # but subscribing needs a session of one's own
        r = await post(env, rpc("resources/subscribe", {"uri": TEST_URI}), OP_BOB, alice)
        assert r.status_code == 404 and r.json()["error"]["code"] == -32600
    run(go())


def test_unauthenticated_and_old_suite_paths(env):
    async def go():
        async with httpx.AsyncClient() as c:
            r = await c.post(f"{env.base}/mcp", json=rpc("ping"))
            assert r.status_code == 401
            r = await c.get(f"{env.base}/mcp", headers={"Accept": "text/event-stream", "Authorization": "Bearer its_" + "x" * 43})
            assert r.status_code == 401 and "www-authenticate" in r.headers
            r = await c.delete(f"{env.base}/mcp", headers={"Authorization": "Bearer its_" + "x" * 43})
            assert r.status_code == 401
    run(go())


# ------------------------------------------------------------------ resources

def test_resources_list_templates_read(env):
    async def go():
        provider = TestProvider(owner=OP_ALICE)
        env.relay.mcp_push.register(provider)
        sid = await initialize(env)
        r = (await post(env, rpc("resources/list"), sid=sid)).json()["result"]
        assert not_requests(r["resources"]) == [{"uri": TEST_URI, "name": "one", "mimeType": "text/plain"}]
        assert [x["uri"] for x in r["resources"]] == [REQ, TEST_URI] or TEST_URI in [x["uri"] for x in r["resources"]]
        assert not_requests((await post(env, rpc("resources/list"), OP_BOB)).json()["result"]["resources"]) == []
        t = (await post(env, rpc("resources/templates/list"))).json()["result"]["resourceTemplates"]
        assert [x["uriTemplate"] for x in t] == ["it-support://job/{job_id}", "it-support://request/{request_id}"]
        assert all(x["name"] and x["mimeType"] for x in t)
        r = (await post(env, rpc("resources/read", {"uri": TEST_URI}))).json()["result"]
        assert r == {"contents": [{"uri": TEST_URI, "mimeType": "text/plain", "text": "hello"}]}
        for who, uri in ((OP_BOB, TEST_URI), (OP_ALICE, "it-support://nothing/x"), (OP_ALICE, "file:///etc/passwd")):
            r = (await post(env, rpc("resources/read", {"uri": uri}), who)).json()
            assert r["error"]["code"] == -32002 and "result" not in r, (who, uri)  # no access looks like "unknown"
        for bad in ({}, {"uri": 3}, {"uri": ""}, None):
            assert (await post(env, rpc("resources/read", bad))).json()["error"]["code"] == -32602, bad
    run(go())


def test_subscribe_checks_can_read_and_needs_a_session(env):
    async def go():
        provider = TestProvider(owner=OP_ALICE)
        env.relay.mcp_push.register(provider)
        no = await post(env, rpc("resources/subscribe", {"uri": TEST_URI}))  # no Mcp-Session-Id
        assert no.status_code == 404 and no.json()["error"]["code"] == -32600
        unk = await post(env, rpc("resources/unsubscribe", {"uri": TEST_URI}), sid="f" * 32)
        assert unk.status_code == 404 and unk.json()["error"]["code"] == -32600
        sid = await initialize(env)
        ok = await subscribe(env, sid)
        assert ok.status_code == 200 and ok.json()["result"] == {}
        assert env.relay.mcp_push.by_id[sid].subs == {REQ, TEST_URI}
        # not readable: -32002, nothing subscribed
        bob = await initialize(env, OP_BOB)
        r = await subscribe(env, bob, user=OP_BOB)
        assert r.status_code == 200 and r.json()["error"]["code"] == -32002 and env.relay.mcp_push.by_id[bob].subs == {REQ}
        r = await subscribe(env, sid, "it-support://nothing/x")
        assert r.json()["error"]["code"] == -32002
        un = await post(env, rpc("resources/unsubscribe", {"uri": TEST_URI}), sid=sid)
        assert un.json()["result"] == {} and env.relay.mcp_push.by_id[sid].subs == {REQ}
        assert (await post(env, rpc("resources/subscribe", {}), sid=sid)).json()["error"]["code"] == -32602
    run(go())


def test_subscription_cap(env):
    async def go():
        env.relay.mcp_push.register(TestProvider())
        sid = await initialize(env)
        for i in range(mcp_push.MAX_SUBS_PER_SESSION - 1):  # one slot is taken by the autosubscription to it-support://requests
            assert "result" in (await subscribe(env, sid, f"it-support://test/{i}")).json()
        r = (await subscribe(env, sid, "it-support://test/over")).json()
        assert r["error"]["code"] == -32602
        assert "result" in (await subscribe(env, sid, "it-support://test/0")).json()  # re-subscribing an existing one is fine
    run(go())


# ------------------------------------------------------------------ SSE

def test_get_refusals(env):
    async def go():
        sid = await initialize(env)
        bob = await initialize(env, OP_BOB)
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(f"{env.base}/mcp", headers=sse_headers(env, None))
            assert r.status_code == 400 and r.json()["error"]["code"] == -32600
            r = await c.get(f"{env.base}/mcp", headers=sse_headers(env, "e" * 32))
            assert r.status_code == 404
            r = await c.get(f"{env.base}/mcp", headers=sse_headers(env, bob))  # Bob's id used by Alice: the same 404
            assert r.status_code == 404 and r.content == (await c.get(f"{env.base}/mcp", headers=sse_headers(env, "e" * 32))).content
            r = await c.get(f"{env.base}/mcp", headers=env.headers() | {"Mcp-Session-Id": sid})  # no Accept
            assert r.status_code == 405 and "POST" in r.headers["allow"]
            r = await c.get(f"{env.base}/mcp", headers=env.headers() | {"Mcp-Session-Id": sid, "Accept": "application/json"})
            assert r.status_code == 405
            r = await c.delete(f"{env.base}/mcp", headers=env.headers())
            assert r.status_code == 400
            r = await c.delete(f"{env.base}/mcp", headers=env.headers() | {"Mcp-Session-Id": bob})
            assert r.status_code == 404 and bob in env.relay.mcp_push.by_id  # not Alice's to delete
    run(go())


def test_subscribe_publish_and_read_the_event(env):
    async def go():
        env.relay.mcp_push.register(TestProvider(owner=OP_ALICE))
        sid = await initialize(env)
        await subscribe(env, sid)
        async with httpx.AsyncClient(timeout=10) as c:
            async with c.stream("GET", f"{env.base}/mcp", headers=sse_headers(env, sid)) as resp:
                assert resp.status_code == 200
                assert resp.headers["content-type"].startswith("text/event-stream")
                assert resp.headers["cache-control"] == "no-store" and resp.headers["x-accel-buffering"] == "no"
                assert await pub(env, **{"it-support/session_id": "s1"}) == 1
                (ev,) = await read_events(resp, 1)
        assert ev["id"] == "1" and ev["event"] == "message"
        assert ev["data"] == {"jsonrpc": "2.0", "method": "notifications/resources/updated",
                              "params": {"uri": TEST_URI, "_meta": {"it-support/event": "changed", "it-support/session_id": "s1"}}}
    run(go())


def test_publish_reaches_only_subscribed_readers(env):
    async def go():
        provider = TestProvider()  # everybody may read
        env.relay.mcp_push.register(provider)
        a, b, a2 = await initialize(env), await initialize(env, OP_BOB), await initialize(env)
        await subscribe(env, a)
        await subscribe(env, b, user=OP_BOB)
        await subscribe(env, a2, "it-support://test/other")
        assert await pub(env) == 2
        # access is re-checked at every publish: Bob loses it, his subscription is dropped, Alice still gets events
        provider.owner = OP_ALICE
        assert await pub(env) == 1
        assert env.relay.mcp_push.by_id[b].subs == {REQ}
        assert [e[0] for e in env.relay.mcp_push.by_id[a].outbox] == [1, 2]
        assert len(env.relay.mcp_push.by_id[b].outbox) == 1 and not env.relay.mcp_push.by_id[a2].outbox
    run(go())


def test_reconnect_replays_only_the_missed_events(env):
    async def go():
        env.relay.mcp_push.register(TestProvider())
        sid = await initialize(env)
        await subscribe(env, sid)
        async with httpx.AsyncClient(timeout=10) as c:
            async with c.stream("GET", f"{env.base}/mcp", headers=sse_headers(env, sid)) as resp:
                await pub(env, n=1)
                await pub(env, n=2)
                got = await read_events(resp, 2)
            assert [e["id"] for e in got] == ["1", "2"]
            for n in (3, 4, 5):  # the agent is offline: the outbox keeps them
                await pub(env, n=n)
            async with c.stream("GET", f"{env.base}/mcp", headers=sse_headers(env, sid, last="2")) as resp:
                got = await read_events(resp, 3)
                assert [e["id"] for e in got] == ["3", "4", "5"] and got[0]["data"]["params"]["_meta"]["n"] == 3
                await pub(env, n=6)
                assert [e["id"] for e in await read_events(resp, 1)] == ["6"]
            # Last-Event-ID in the middle of the ring, and past the end (nothing to replay, no error)
            async with c.stream("GET", f"{env.base}/mcp", headers=sse_headers(env, sid, last="4")) as resp:
                assert [e["id"] for e in await read_events(resp, 2)] == ["5", "6"]
            async with c.stream("GET", f"{env.base}/mcp", headers=sse_headers(env, sid, last="99")) as resp:
                await pub(env, n=7)
                assert [e["id"] for e in await read_events(resp, 1)] == ["7"]
    run(go())


def test_connect_without_last_event_id_gets_what_no_stream_wrote(env):
    async def go():
        env.relay.mcp_push.register(TestProvider())
        sid = await initialize(env)
        await subscribe(env, sid)
        await pub(env, n=1)
        await pub(env, n=2)  # nobody listens yet
        async with httpx.AsyncClient(timeout=10) as c:
            async with c.stream("GET", f"{env.base}/mcp", headers=sse_headers(env, sid)) as resp:
                assert [e["id"] for e in await read_events(resp, 2)] == ["1", "2"]
            await asyncio.sleep(0.2)
            await pub(env, n=3)
            async with c.stream("GET", f"{env.base}/mcp", headers=sse_headers(env, sid, last="garbage")) as resp:
                assert [e["id"] for e in await read_events(resp, 1)] == ["3"]  # 1 and 2 were written already: not repeated
    run(go())


def test_second_get_replaces_the_first_and_delete_ends_the_stream(env):
    async def go():
        env.relay.mcp_push.register(TestProvider())
        sid = await initialize(env)
        await subscribe(env, sid)
        async with httpx.AsyncClient(timeout=10) as c:
            async with c.stream("GET", f"{env.base}/mcp", headers=sse_headers(env, sid)) as first:
                async with c.stream("GET", f"{env.base}/mcp", headers=sse_headers(env, sid)) as second:
                    assert await stream_ended(first), "the replaced stream must end"
                    await pub(env)
                    assert len(await read_events(second, 1)) == 1
                    r = await c.delete(f"{env.base}/mcp", headers=env.headers() | {"Mcp-Session-Id": sid})
                    assert r.status_code == 204
                    assert await stream_ended(second), "DELETE must end the stream"
            assert sid not in env.relay.mcp_push.by_id
            # the dropped session is gone for streams and subscriptions, but a stateless POST still works
            r = await c.get(f"{env.base}/mcp", headers=sse_headers(env, sid))
            assert r.status_code == 404
            assert (await subscribe(env, sid)).status_code == 404
            assert (await post(env, rpc("ping"), sid=sid)).status_code == 200
    run(go())


def test_revoked_token_closes_the_stream_and_drops_the_session(env):
    async def go():
        env.relay.mcp_push.register(TestProvider())
        env.token_for(OP_BOB)
        tid, token = env.relay.auth.create_token(OP_BOB, "mcp-push")
        h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        async with httpx.AsyncClient(timeout=10) as c:
            r = await c.post(f"{env.base}/mcp", headers=h, json=rpc("initialize", {"protocolVersion": "2025-03-26"}))
            sid = r.headers["mcp-session-id"]
            other = await initialize(env, OP_BOB)  # a session made with another (live) token of the same operator
            async with c.stream("GET", f"{env.base}/mcp", headers={**h, "Accept": "text/event-stream", "Mcp-Session-Id": sid}) as resp:
                assert resp.status_code == 200
                assert env.relay.auth.revoke_token(tid)
                assert await stream_ended(resp, 5), "the watchdog tick must close the stream of a revoked token"
        assert sid not in env.relay.mcp_push.by_id and other in env.relay.mcp_push.by_id
    run(go())


def test_disabled_operator_drops_sessions(env):
    async def go():
        sid = await initialize(env, OP_BOB)
        assert env.relay.auth.disable_operator(OP_BOB)
        for _ in range(50):
            if sid not in env.relay.mcp_push.by_id:
                break
            await asyncio.sleep(0.1)
        assert sid not in env.relay.mcp_push.by_id
    run(go())


def test_per_operator_cap_drops_the_oldest_and_ends_its_stream(env_factory):
    env = env_factory(settings={"mcp_sessions_per_operator": 2})

    async def go():
        first = await initialize(env)
        bob = await initialize(env, OP_BOB)
        async with httpx.AsyncClient(timeout=10) as c:
            async with c.stream("GET", f"{env.base}/mcp", headers=sse_headers(env, first)) as resp:
                second = await initialize(env)
                third = await initialize(env)  # the third of Alice's: the oldest (first) goes
                assert await stream_ended(resp)
        ids = set(env.relay.mcp_push.by_id)
        assert first not in ids and {second, third, bob} <= ids
    run(go())


def test_idle_session_expires_but_one_with_a_stream_stays(env_factory):
    env = env_factory(settings={"mcp_session_ttl_s": 0.5})

    async def go():
        idle = await initialize(env)
        live = await initialize(env)
        async with httpx.AsyncClient(timeout=10) as c:
            async with c.stream("GET", f"{env.base}/mcp", headers=sse_headers(env, live)) as resp:
                await asyncio.sleep(1.5)
                assert idle not in env.relay.mcp_push.by_id and live in env.relay.mcp_push.by_id
                assert resp.status_code == 200
            # the stream is gone: its idle clock runs from now
            assert live in env.relay.mcp_push.by_id
            await asyncio.sleep(1.5)
            assert live not in env.relay.mcp_push.by_id
    run(go())


def test_stream_pings(env_factory):
    env = env_factory(settings={"mcp_sse_ping_s": 0.2})

    async def go():
        sid = await initialize(env)
        async with httpx.AsyncClient(timeout=10) as c:
            async with c.stream("GET", f"{env.base}/mcp", headers=sse_headers(env, sid)) as resp:
                lines: list[str] = []

                async def go2():
                    async for line in resp.aiter_lines():
                        lines.append(line)
                        if lines.count(": ping") >= 2:
                            return
                await asyncio.wait_for(go2(), 5)
    run(go())


# ------------------------------------------------------------------ shutdown

def test_stop_returns_within_the_grace_period_with_a_stream_open(env_factory):
    """Regression: uvicorn waits for open responses at shutdown; an SSE stream never ends by itself."""
    env = env_factory(settings={"mcp_sse_ping_s": 60.0})

    async def go():
        sid = await initialize(env)
        async with httpx.AsyncClient(timeout=30) as c:
            async with c.stream("GET", f"{env.base}/mcp", headers=sse_headers(env, sid)) as resp:
                assert resp.status_code == 200
                t0 = time.monotonic()
                env.server.should_exit = True  # what a SIGTERM does when nothing else tells the stream to stop
                await asyncio.get_running_loop().run_in_executor(None, env.thread.join, 15)
                took = time.monotonic() - t0
        assert not env.thread.is_alive(), "the server did not stop with an SSE stream open"
        from it_support.cli import GRACEFUL_SHUTDOWN_S
        assert took < GRACEFUL_SHUTDOWN_S + 4
    run(go())


def test_first_sigterm_ends_the_streams_at_once(env_factory):
    env = env_factory(settings={"mcp_sse_ping_s": 60.0})

    async def go():
        import signal
        sid = await initialize(env)
        async with httpx.AsyncClient(timeout=30) as c:
            async with c.stream("GET", f"{env.base}/mcp", headers=sse_headers(env, sid)) as resp:
                t0 = time.monotonic()
                env.server.handle_exit(signal.SIGTERM, None)  # the signal handler (RelayServer) without a real signal
                assert await stream_ended(resp, 3)
                assert time.monotonic() - t0 < 3
                await asyncio.get_running_loop().run_in_executor(None, env.thread.join, 15)
        assert not env.thread.is_alive()
        # a stream asked for while stopping is refused, not left hanging
        assert env.relay.mcp_push.stopping
    run(go())


# ------------------------------------------------------------------ units (no server)

class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def msg(n: int) -> dict:
    return {"jsonrpc": "2.0", "method": "x", "params": {"n": n}}


def test_ring_drops_the_oldest_events():
    s = McpSession("u", "U", None, buffer=3)
    ids = [s.push(msg(i)) for i in range(5)]
    assert ids == [1, 2, 3, 4, 5]
    assert [i for i, _ in s.missed(0)] == [3, 4, 5]  # 1 and 2 are gone
    assert [i for i, _ in s.missed(3)] == [4, 5]
    assert s.missed(5) == [] and s.missed(100) == []


def test_ring_drops_events_older_than_max_age():
    clock = Clock()
    s = McpSession("u", "U", None, buffer=10, max_age_s=60, clock=clock)
    s.push(msg(1))
    clock.t += 30
    s.push(msg(2))
    clock.t += 40  # event 1 is 70 s old, event 2 is 40 s old
    assert [i for i, _ in s.missed(0)] == [2]
    s.push(msg(3))
    assert [i for i, _ in s.missed(0)] == [2, 3] and s.seq == 3  # ids keep growing


def test_missed_without_last_event_id_skips_what_a_stream_wrote():
    s = McpSession("u", "U", None)
    for i in range(3):
        s.push(msg(i))
    assert [i for i, _ in s.missed(None)] == [1, 2, 3]
    s.mark_sent(2)
    assert [i for i, _ in s.missed(None)] == [3]
    assert [i for i, _ in s.missed(1)] == [2, 3]  # an explicit Last-Event-ID wins


def test_attach_replaces_the_previous_stream_and_feeds_the_new_one():
    async def go():
        s = McpSession("u", "U", None)
        q1, _ = s.attach(None)
        s.push(msg(1))
        q2, replay = s.attach(0)
        assert [i for i, _ in replay] == [1]
        assert q1.get_nowait() == (1, msg(1)) and q1.get_nowait() is None  # the old stream drains, then ends
        s.push(msg(2))
        assert q2.get_nowait() == (2, msg(2)) and q2.empty()
        s.detach(q1)  # a late detach of the replaced stream does not unplug the new one
        assert s.stream is q2
        s.detach(q2)
        assert s.stream is None
        s.push(msg(3))  # no stream: kept in the outbox only
        assert [i for i, _ in s.missed(2)] == [3]
        q3, _ = s.attach(None)
        s.close()
        assert q3.get_nowait() is None and s.closed
    run(go())


def test_expire_idle_and_revoked_sessions():
    clock = Clock()
    live = {"alive": True}
    push = McpPush(ttl_s=100, per_operator=3, credential_live=lambda uid, cred: live["alive"] or uid != "u", clock=clock)
    a, b = push.create(Operator("u", "U")), push.create(Operator("v", "V"))
    with_stream = push.create(Operator("v", "V"))
    with_stream.attach(None)
    clock.t += 50
    assert push.expire() == []
    clock.t += 60  # 110 s idle > ttl: the two without a stream go; the one with a stream stays
    assert sorted(push.expire()) == sorted([a.id, b.id]) and list(push.by_id) == [with_stream.id]
    c = push.create(Operator("u", "U"))
    live["alive"] = False  # u's credential is revoked
    assert push.expire() == [c.id] and c.closed
    # an auth store failure drops nobody
    push._credential_live = lambda uid, cred: (_ for _ in ()).throw(RuntimeError("db"))
    assert push.expire() == [] and with_stream.id in push.by_id


def test_per_operator_cap_and_ownership():
    push = McpPush(per_operator=2)
    alice, bob = Operator("a", "A"), Operator("b", "B")
    s1, s2 = push.create(alice), push.create(alice)
    b1 = push.create(bob)
    s3 = push.create(alice)
    assert s1.closed and s1.id not in push.by_id and {s2.id, s3.id, b1.id} <= set(push.by_id)
    assert push.get(s2.id, alice) is s2
    assert push.get(s2.id, bob) is None and push.get("nope", alice) is None and push.get(None, alice) is None
    assert push.drop(s2.id) and not push.drop(s2.id) and push.get(s2.id, alice) is None


def test_publish_without_server():
    async def go():
        push = McpPush()

        class P:
            prefix = "x://"
            allow = {"a"}

            def can_read(self, op, uri):
                return op.user_id in self.allow

            def list(self, op):
                return []

            def read(self, op, uri):
                async def r():
                    return [{"uri": uri, "mimeType": "text/plain", "text": op.user_id}]
                return r()  # an awaitable result is fine too

        p = P()
        push.register(p)
        a, b = push.create(Operator("a", "A")), push.create(Operator("b", "B"))
        a.subscribe("x://1"), b.subscribe("x://1"), a.subscribe("y://1")
        assert push.publish("x://1", {"k": "v"}) == 1 and push.publish("y://1") == 0  # y:// has no provider: nobody may read it
        assert b.subs == set() and a.subs == {"x://1"}
        (eid, m), = a.missed(0)
        assert m["params"] == {"uri": "x://1", "_meta": {"k": "v"}}
        assert (await push.read(a.operator, "x://1"))[0]["text"] == "a"
        with pytest.raises(mcp_push.ResourceNotFound):
            await push.read(b.operator, "x://1")
        with pytest.raises(mcp_push.ResourceNotFound):
            await push.read(a.operator, "z://1")

        class Broken(P):
            def can_read(self, op, uri):
                raise RuntimeError("bug")

        push.register(Broken())  # replaces P (same prefix); a provider bug means no access
        assert not push.can_read(a.operator, "x://1")
    run(go())


def test_parse_last_event_id():
    assert mcp_push.parse_last_event_id("5") == 5 and mcp_push.parse_last_event_id(" 0 ") == 0
    for bad in (None, "", "x", "-1", "1.5"):
        assert mcp_push.parse_last_event_id(bad) is None


def test_credential_is_kept_per_session():
    cred = Credential(token_id="t1")
    push = McpPush()
    s = push.create(Operator("u", "U", cred))
    assert s.credential == cred and s.operator.user_id == "u" and s.operator.credential == cred
