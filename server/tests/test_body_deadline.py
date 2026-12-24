# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""A request body has one total time limit (bodies.py, 408), OAuth bodies are limited like the others, and only so many gateway
bodies that are not verified yet are read at once (auth/gate.py, 503)."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging

import httpx
import pytest
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response

from conftest import run
from fake_daemon import new_key, pub_b64
from gw_helpers import Gateway
from it_support import bodies
from it_support.auth import gate
from it_support.config import parse_networks
from it_support.loginslots import LoginSlots
from test_prelogin_bodies import chunked, head, response
from test_prelogin_raw import padded_json, until

GW = Gateway()
ADMIN = "adm-" + "q" * 40
BOT = "bot-" + "k" * 40
OPERATOR = "44444444-4444-4444-8444-444444444444"
CB = "https://claude.ai/api/mcp/auth_callback"
OAUTH_MAX = 16 * 1024
LIST = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, separators=(",", ":")).encode()


@pytest.fixture()
def tenv(env_factory):
    return env_factory(settings={"auth_modes": "bearer,gateway", "identity_pubkeys": GW.pub_b64,
                                 "admin_token_sha256": hashlib.sha256(ADMIN.encode()).hexdigest(),
                                 "admin_allowed_networks": parse_networks("127.0.0.0/8"), "bot_token": BOT, "enroll_per_min": 1000})


def deadline(monkeypatch, seconds: float) -> None:
    monkeypatch.setattr(bodies, "BODY_DEADLINE_S", seconds)


def caller(name: str) -> tuple[str, str, dict[str, str]]:
    """(method, path, the headers that get this caller as far as reading its body)"""
    if name == "gateway":
        return "POST", "/mcp", GW.signed("POST", "/mcp", LIST)
    if name == "gateway_delete":
        return "DELETE", "/mcp", GW.signed("DELETE", "/mcp", b"")
    return {
        "enroll": ("POST", "/enroll", {}),
        "register": ("POST", "/oauth/register", {}),
        "token": ("POST", "/oauth/token", {}),
        "revoke": ("POST", "/oauth/revoke", {}),
        "authorize": ("POST", "/oauth/authorize", {}),
        "admin": ("PUT", f"/admin/operators/{OPERATOR}", {"Authorization": f"Bearer {ADMIN}"}),
        "bot": ("POST", "/bot/reply", {"Authorization": f"Bearer {BOT}"}),
    }[name]


CALLERS = ["enroll", "register", "token", "revoke", "authorize", "gateway", "gateway_delete", "admin", "bot"]


# ------------------------------------------------------------------ a client that writes the body itself

@contextlib.asynccontextmanager
async def connection(env, method: str, path: str, headers: dict[str, str], body: bytes = b""):
    reader, writer = await asyncio.open_connection("127.0.0.1", env.port)
    try:
        writer.write(head(method, path, headers) + body)
        await writer.drain()
        yield reader, writer
    finally:
        writer.close()


async def answer(reader: asyncio.StreamReader) -> tuple[int, dict[str, str], bytes]:
    return await asyncio.wait_for(response(reader), 10)


async def closing_answer(reader: asyncio.StreamReader) -> tuple[int, dict[str, str], bytes]:
    """The answer, which announces the close, and then the close."""
    got = await answer(reader)
    assert got[1].get("connection") == "close", got
    with contextlib.suppress(ConnectionError):
        assert await asyncio.wait_for(reader.read(), 10) == b""
    return got


def assert_error(name: str, got: tuple[int, dict[str, str], bytes], status: int, code: str) -> None:
    """`code` in the error shape of this caller."""
    assert got[0] == status, got
    if name == "authorize":
        assert got[1]["content-type"].startswith("text/html") and b"<!doctype html>" in got[2], got
        return
    data = json.loads(got[2])
    if name == "gateway":
        assert data["jsonrpc"] == "2.0" and data["error"]["message"].startswith(code), got
    else:
        assert data["error"] == code, got


def assert_busy(name: str, got: tuple[int, dict[str, str], bytes]) -> None:
    assert_error(name, got, 503, "busy")
    assert int(got[1]["retry-after"]) > 0, got


@contextlib.asynccontextmanager
async def held(env, name: str = "gateway"):
    """A gateway request that has sent only the start of its body. Yields (reader, writer, the rest of the body)."""
    method, path, headers = caller(name)
    async with connection(env, method, path, {**headers, "Content-Length": str(len(LIST))}, LIST[:5]) as (reader, writer):
        yield reader, writer, LIST[5:]


async def reading(env, count: int) -> None:
    await until(lambda: len(env.relay.gateway_bodies) == count)


# ------------------------------------------------------------------ the total time limit

def test_the_time_limit_is_thirty_seconds():
    assert bodies.BODY_DEADLINE_S == 30.0


@pytest.mark.parametrize("name", CALLERS)
def test_a_body_that_does_not_arrive_in_time_is_answered_408_and_closed(tenv, monkeypatch, name):
    deadline(monkeypatch, 0.4)
    method, path, headers = caller(name)

    async def go():
        async with connection(tenv, method, path, {**headers, "Content-Length": "100"}, b"{") as (reader, _writer):
            assert_error(name, await closing_answer(reader), 408, "request_timeout")
        await reading(tenv, 0)
    run(go())


@pytest.mark.parametrize("name", ["enroll", "gateway"])
def test_a_body_that_keeps_trickling_is_cut_at_the_total_time_limit(tenv, monkeypatch, name):
    deadline(monkeypatch, 0.6)
    method, path, headers = caller(name)

    async def go():
        async with connection(tenv, method, path, {**headers, "Content-Length": "1000"}) as (reader, writer):
            got = asyncio.create_task(closing_answer(reader))
            for _ in range(80):  # about 8 s of steady bytes, never a long pause
                if got.done():
                    break
                with contextlib.suppress(ConnectionError):
                    writer.write(b" ")
                    await writer.drain()
                await asyncio.wait([got], timeout=0.1)
            assert got.done(), "still reading long after the time limit"
            assert_error(name, got.result(), 408, "request_timeout")
    run(go())


@pytest.mark.parametrize("name", ["enroll", "register", "gateway"])
def test_a_slow_body_that_completes_in_time_is_accepted(tenv, monkeypatch, name):
    deadline(monkeypatch, 20.0)
    method, path, headers = caller(name)
    body, status = {
        "enroll": (json.dumps({"install_key": tenv.relay.store.install_key(), "machine_id": "m-slow", "hostname": "h",
                               "daemon_pubkey": pub_b64(new_key())}).encode(), 200),
        "register": (json.dumps({"redirect_uris": [CB]}).encode(), 201),
        "gateway": (LIST, 200),
    }[name]

    async def go():
        async with connection(tenv, method, path, {**headers, "Content-Length": str(len(body))}) as (reader, writer):
            step = len(body) // 4 + 1
            for i in range(0, len(body), step):
                await asyncio.sleep(0.1)
                writer.write(body[i:i + step])
                await writer.drain()
            got = await answer(reader)
            assert got[0] == status, got
    run(go())


def test_bearer_mcp_has_no_body_time_limit(tenv, monkeypatch):
    deadline(monkeypatch, 0.3)
    headers = {"Authorization": tenv.headers()["Authorization"], "Content-Length": str(len(LIST))}

    async def go():
        async with connection(tenv, "POST", "/mcp", headers, LIST[:5]) as (reader, writer):
            await asyncio.sleep(0.9)
            writer.write(LIST[5:])
            await writer.drain()
            got = await answer(reader)
            assert got[0] == 200 and b"support_list_pcs" in got[2], got
    run(go())


def test_a_late_body_adds_no_log_or_journal_line(tenv, monkeypatch, caplog):
    deadline(monkeypatch, 0.3)
    caplog.set_level(logging.INFO)
    journal = tenv.journal()
    caplog.clear()

    async def go():
        for name in ("enroll", "token", "gateway", "admin", "bot"):
            method, path, headers = caller(name)
            async with connection(tenv, method, path, {**headers, "Content-Length": "100"}) as (reader, _writer):
                assert (await closing_answer(reader))[0] == 408
    run(go())
    assert [r.getMessage() for r in caplog.records if r.name.startswith("support")] == []
    assert tenv.journal() == journal


# ------------------------------------------------------------------ read_limited itself

def request_with(receive, headers: dict[str, str] | None = None, app=None) -> Request:
    scope = {"type": "http", "method": "POST", "path": "/mcp", "root_path": "", "query_string": b"", "client": ("127.0.0.1", 50000),
             "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]}
    if app is not None:
        scope["app"] = app
    return Request(scope, receive)


async def never():
    await asyncio.Event().wait()


def test_reading_raises_body_timeout_when_the_time_limit_passes(monkeypatch):
    deadline(monkeypatch, 0.1)

    async def go():
        with pytest.raises(bodies.BodyTimeout):
            await asyncio.wait_for(bodies.read_limited(request_with(never), 100), 10)
    run(go())


def test_an_empty_body_is_read(monkeypatch):
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def go():
        assert await bodies.read_limited(request_with(receive), 100) == b""
    run(go())


def test_a_timeout_error_from_elsewhere_is_not_relabelled():
    async def receive():
        raise TimeoutError("elsewhere")

    async def go():
        with pytest.raises(TimeoutError, match="elsewhere") as e:
            await bodies.read_limited(request_with(receive), 100)
        assert not isinstance(e.value, bodies.BodyTimeout)
    run(go())


def test_a_cancelled_read_stays_cancelled():
    async def go():
        task = asyncio.create_task(bodies.read_limited(request_with(never), 100))
        await asyncio.sleep(0.05)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
    run(go())


def test_a_client_disconnect_is_reported_as_a_disconnect():
    async def receive():
        return {"type": "http.disconnect"}

    async def go():
        with pytest.raises(ClientDisconnect):
            await bodies.read_limited(request_with(receive), 100)
    run(go())


# ------------------------------------------------------------------ OAuth bodies

OAUTH = ["register", "token", "revoke", "authorize"]


@pytest.mark.parametrize("name", OAUTH)
def test_a_declared_oauth_length_over_the_limit_is_answered_413_without_the_body(tenv, name):
    method, path, headers = caller(name)

    async def go():
        async with connection(tenv, method, path, {**headers, "Content-Length": str(OAUTH_MAX + 1)}) as (reader, _writer):
            assert_error(name, await closing_answer(reader), 413, "payload_too_large")
    run(go())


@pytest.mark.parametrize("name", OAUTH)
def test_a_chunked_oauth_body_over_the_limit_is_answered_413_before_it_ends(tenv, name):
    method, path, headers = caller(name)

    async def go():
        body = chunked(b"x" * (OAUTH_MAX + 1))[:-2]  # ends at the last data byte
        async with connection(tenv, method, path, {**headers, "Transfer-Encoding": "chunked"}, body) as (reader, _writer):
            assert_error(name, await closing_answer(reader), 413, "payload_too_large")
    run(go())


def test_an_oauth_body_of_the_limit_is_accepted(tenv):
    r = httpx.post(f"{tenv.base}/oauth/register", content=padded_json({"redirect_uris": [CB]}, OAUTH_MAX), timeout=10)
    assert r.status_code == 201, r.text


@pytest.mark.parametrize("name", OAUTH)
def test_a_bad_oauth_content_length_is_a_bad_request(tenv, name):
    method, path, _headers = caller(name)

    async def go():  # in process: the HTTP server itself would refuse such a header
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=tenv.app), base_url=tenv.base) as c:
            r = await c.request(method, path, headers={"Content-Length": "no"}, content=b"x")
            assert r.status_code == 400, r.text
    run(go())


# ------------------------------------------------------------------ gateway bodies read at once

def test_the_gateway_cap_values(tenv):
    assert gate.GATEWAY_BODIES_MAX == 64 and gate.GATEWAY_BODY_DROP_AFTER_S == 5.0
    slots = tenv.relay.gateway_bodies
    assert isinstance(slots, LoginSlots) and (slots.total, slots.per_key, slots.drop_after_s) == (64, None, 5.0)
    assert len(slots) == 0


@pytest.mark.parametrize("name", ["gateway", "gateway_delete"])
def test_a_newcomer_is_answered_503_without_its_body_when_no_reader_is_old_enough(tenv, name):
    tenv.relay.gateway_bodies.total = 2
    tenv.relay.gateway_bodies.drop_after_s = 60.0

    async def go():
        async with held(tenv) as first, held(tenv) as second:
            await reading(tenv, 2)
            method, path, headers = caller(name)
            async with connection(tenv, method, path, {**headers, "Content-Length": "100"}) as (reader, _writer):
                assert_busy(name, await closing_answer(reader))
            assert len(tenv.relay.gateway_bodies) == 2
            for reader, writer, rest in (first, second):  # nobody was dropped
                writer.write(rest)
                await writer.drain()
                assert (await answer(reader))[0] == 200
        await reading(tenv, 0)
    run(go())


def test_the_oldest_old_reader_is_dropped_for_a_newcomer(tenv):
    tenv.relay.gateway_bodies.total = 2
    tenv.relay.gateway_bodies.drop_after_s = 0.2

    async def go():
        async with held(tenv) as (first, _w1, _rest1):
            await reading(tenv, 1)
            async with held(tenv) as (second, w2, rest2):
                await reading(tenv, 2)
                await asyncio.sleep(0.5)
                _method, _path, headers = caller("gateway")
                async with connection(tenv, "POST", "/mcp", {**headers, "Content-Length": str(len(LIST))}, LIST) as (third, _w3):
                    got = await answer(third)
                    assert got[0] == 200 and b"support_list_pcs" in got[2], got
                assert_busy("gateway", await closing_answer(first))  # it sent nothing more: reading stopped at once
                await reading(tenv, 1)
                w2.write(rest2)
                await w2.drain()
                assert (await answer(second))[0] == 200
        await reading(tenv, 0)
    run(go())


@pytest.mark.parametrize("length, status", [(None, 200), ("0", 200), (str(gate.GATEWAY_BODY_MAX + 1), 413)])
def test_a_request_with_nothing_to_read_takes_no_place(tenv, length, status):
    slots = tenv.relay.gateway_bodies
    slots.total, slots.drop_after_s = 1, -1.0  # any reader may be dropped

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def go():
        dropped = []
        slot = slots.admit("reader", dropped.append)
        headers = {} if length is None else {"Content-Length": length}
        got = await asyncio.wait_for(gate.read_body(request_with(receive, headers, app=tenv.app)), 10)
        assert got == b"" if status == 200 else got.status_code == status, got
        assert dropped == [] and len(slots) == 1
        slot.release()
    run(go())


def test_the_cap_does_not_apply_to_other_callers(tenv):
    tenv.relay.gateway_bodies.total = 0  # no gateway body can be read at all

    async def go():
        method, path, headers = caller("gateway")
        async with connection(tenv, method, path, {**headers, "Content-Length": str(len(LIST))}) as (reader, _writer):
            assert_busy("gateway", await closing_answer(reader))
    run(go())
    enroll = {"install_key": tenv.relay.store.install_key(), "machine_id": "m-cap", "hostname": "h", "daemon_pubkey": pub_b64(new_key())}
    assert httpx.post(f"{tenv.base}/enroll", json=enroll, timeout=10).status_code == 200
    assert httpx.post(f"{tenv.base}/oauth/register", json={"redirect_uris": [CB]}, timeout=10).status_code == 201
    assert httpx.post(f"{tenv.base}/mcp", headers=tenv.headers(), content=LIST, timeout=10).status_code == 200
    r = httpx.put(f"{tenv.base}/admin/operators/{OPERATOR}", headers={"Authorization": f"Bearer {ADMIN}"}, json={"name": "Ada"}, timeout=10)
    assert r.status_code == 200, r.text
    r = httpx.post(f"{tenv.base}/bot/reply", headers={"Authorization": f"Bearer {BOT}"}, json={}, timeout=10)
    assert r.status_code == 400, r.text


def test_a_place_is_free_again_after_a_body_that_was_read(tenv):
    tenv.relay.gateway_bodies.total = 1

    async def go():
        for _ in range(3):
            _method, _path, headers = caller("gateway")
            async with connection(tenv, "POST", "/mcp", {**headers, "Content-Length": str(len(LIST))}, LIST) as (reader, _writer):
                assert (await answer(reader))[0] == 200
            await reading(tenv, 0)
    run(go())


def test_a_request_with_no_body_passes_and_leaves_no_place_taken(tenv):
    tenv.relay.gateway_bodies.total = 1
    for _ in range(2):
        r = httpx.delete(f"{tenv.base}/mcp", headers=GW.signed("DELETE", "/mcp", b""), timeout=10)
        assert r.json()["error"] == "identity_required", r.text  # judged on its credentials, after the body
        assert len(tenv.relay.gateway_bodies) == 0


def test_a_place_is_free_again_after_a_408(tenv, monkeypatch):
    deadline(monkeypatch, 0.4)
    tenv.relay.gateway_bodies.total = 1

    async def go():
        async with held(tenv) as (reader, _writer, _rest):
            assert_error("gateway", await closing_answer(reader), 408, "request_timeout")
        await reading(tenv, 0)
    run(go())


@pytest.mark.parametrize("framing", ["declared", "chunked"])
def test_a_place_is_free_again_after_a_413(tenv, framing):
    tenv.relay.gateway_bodies.total = 1
    method, path, headers = caller("gateway_delete")  # the small limit: 4096 bytes
    extra, body = ({"Content-Length": "4097"}, b"") if framing == "declared" else ({"Transfer-Encoding": "chunked"}, chunked(b"x" * 4097)[:-2])

    async def go():
        async with connection(tenv, method, path, {**headers, **extra}, body) as (reader, _writer):
            assert_error("gateway_delete", await closing_answer(reader), 413, "payload_too_large")
        await reading(tenv, 0)
    run(go())


def test_a_place_is_free_again_after_the_client_disconnects(tenv):
    tenv.relay.gateway_bodies.total = 1

    async def go():
        async with held(tenv):
            await reading(tenv, 1)
        await reading(tenv, 0)
        async with held(tenv) as (reader, writer, rest):
            await reading(tenv, 1)
            writer.write(rest)
            await writer.drain()
            assert (await answer(reader))[0] == 200
    run(go())


def test_a_place_is_free_again_after_a_bad_content_length(tenv):
    async def go():
        req = request_with(never, {"Content-Length": "no"}, app=tenv.app)
        got = await asyncio.wait_for(gate.read_body(req), 10)
        assert isinstance(got, Response) and got.status_code == 400
        assert len(tenv.relay.gateway_bodies) == 0
    run(go())


def test_a_place_is_free_again_after_the_read_is_cancelled(tenv):
    async def go():
        task = asyncio.create_task(gate.read_body(request_with(never, {"Content-Length": "3"}, app=tenv.app)))
        await reading(tenv, 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 10)
        assert len(tenv.relay.gateway_bodies) == 0
    run(go())


def test_a_drop_as_the_body_completes_leaves_no_place_taken(tenv):
    slots = tenv.relay.gateway_bodies
    slots.total, slots.drop_after_s = 1, -1.0  # any reader may be dropped
    newcomers = []

    async def receive():
        newcomers.append(slots.admit("newcomer", lambda reason: None))  # drops the reader in the same step as its last bytes
        return {"type": "http.request", "body": b"abc", "more_body": False}

    async def read():
        got = await gate.read_body(request_with(receive, {"Content-Length": "3"}, app=tenv.app))
        await asyncio.sleep(0)  # nothing of the drop is left to hit what the request does next
        return got

    async def go():
        got = await asyncio.wait_for(asyncio.create_task(read()), 10)
        assert got == b"abc" or (isinstance(got, Response) and got.status_code == 503), got
        assert newcomers[0] is not None and len(slots) == 1
        newcomers[0].release()
        assert len(slots) == 0
    run(go())
