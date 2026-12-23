# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Request bodies are limited while they are read: `/enroll` 64 KiB, `/admin` 4 KiB, `/bot/reply` 32 KiB (bodies.py)."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json

import httpx
import pytest
from starlette.requests import Request

from conftest import run
from fake_daemon import new_key, pub_b64
from it_support import app as app_mod
from it_support import bodies
from it_support.config import parse_networks
from test_prelogin_raw import padded_json
from test_quick import add_notify_route, issue, publish, ticket_of

KIB = 1024
ADMIN = "adm-" + "q" * 40
BOT = "bot-" + "k" * 40
OP_NEW = "44444444-4444-4444-8444-444444444444"


@pytest.fixture()
def benv(env_factory):
    return env_factory(settings={"admin_token_sha256": hashlib.sha256(ADMIN.encode()).hexdigest(),
                                 "admin_allowed_networks": parse_networks("127.0.0.0/8"), "bot_token": BOT, "enroll_per_min": 1000})


# ------------------------------------------------------------------ a client that writes the body itself

def chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


def chunked(data: bytes, size: int = 1000) -> bytes:
    return b"".join(chunk(data[i:i + size]) for i in range(0, len(data), size))


def head(method: str, path: str, headers: dict[str, str]) -> bytes:
    lines = [f"{method} {path} HTTP/1.1", "Host: 127.0.0.1", "Content-Type: application/json"] + [f"{k}: {v}" for k, v in headers.items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


async def response(reader: asyncio.StreamReader) -> tuple[int, dict[str, str], bytes]:
    raw = (await reader.readuntil(b"\r\n\r\n")).decode("latin-1").split("\r\n")
    headers = {k.strip().lower(): v.strip() for k, _, v in (line.partition(":") for line in raw[1:] if line)}
    return int(raw[0].split()[1]), headers, await reader.readexactly(int(headers.get("content-length", 0)))


async def send(env, method: str, path: str, headers: dict[str, str], body: bytes = b"") -> tuple[int, dict[str, str], bytes]:
    """Write exactly `headers` and `body` (whatever they announce), then read the answer."""
    reader, writer = await asyncio.open_connection("127.0.0.1", env.port)
    try:
        writer.write(head(method, path, headers) + body)
        await writer.drain()
        got = await asyncio.wait_for(response(reader), 10)
        if got[0] == 413:
            assert got[1].get("connection") == "close"
            with contextlib.suppress(ConnectionError):
                assert await asyncio.wait_for(reader.read(), 10) == b""  # and the relay closes
        return got
    finally:
        writer.close()


def routes(env) -> dict:
    """path -> (method, headers, limit, a valid object, the status of that object at exactly the limit)"""
    enroll = {"install_key": env.relay.store.install_key(), "machine_id": "m-limit", "hostname": "h", "daemon_pubkey": pub_b64(new_key())}
    return {
        "enroll": ("POST", "/enroll", {}, 64 * KIB, enroll, 200),
        "admin": ("PUT", f"/admin/operators/{OP_NEW}", {"Authorization": f"Bearer {ADMIN}"}, 4 * KIB, {"name": "Ada"}, 200),
        "bot": ("POST", "/bot/reply", {"Authorization": f"Bearer {BOT}"}, 32 * KIB, {"x": 1}, 400),  # judged: no reply_id
    }


ROUTES = ["enroll", "admin", "bot"]
TOO_LARGE = {"enroll": "too_large", "admin": "payload_too_large", "bot": "payload_too_large"}


@pytest.mark.parametrize("route", ROUTES)
def test_a_body_of_the_limit_is_judged_on_its_content(benv, route):
    method, path, headers, limit, obj, status = routes(benv)[route]

    async def go():
        body = padded_json(obj, limit)
        got = await send(benv, method, path, {**headers, "Content-Length": str(limit)}, body)
        assert got[0] == status, got
        got = await send(benv, method, path, {**headers, "Transfer-Encoding": "chunked"}, chunked(body) + b"0\r\n\r\n")
        assert got[0] == status, got
    run(go())


@pytest.mark.parametrize("route", ROUTES)
def test_a_declared_length_over_the_limit_is_answered_without_the_body(benv, route):
    method, path, headers, limit, _obj, _status = routes(benv)[route]

    async def go():
        got = await send(benv, method, path, {**headers, "Content-Length": str(limit + 1)})
        assert got[0] == 413 and json.loads(got[2])["error"] == TOO_LARGE[route], got
    run(go())


@pytest.mark.parametrize("route", ROUTES)
def test_a_chunked_body_over_the_limit_is_answered_before_it_ends(benv, route):
    method, path, headers, limit, obj, _status = routes(benv)[route]

    async def go():
        got = await send(benv, method, path, {**headers, "Transfer-Encoding": "chunked"}, chunked(padded_json(obj, limit + 1))[:-2])  # ends at the last data byte
        assert got[0] == 413 and json.loads(got[2])["error"] == TOO_LARGE[route], got
    run(go())


def test_a_chunked_body_that_goes_on_is_answered_while_it_is_sent(benv):
    async def go():
        reader, writer = await asyncio.open_connection("127.0.0.1", benv.port)
        answer = asyncio.create_task(response(reader))
        writer.write(head("POST", "/enroll", {"Transfer-Encoding": "chunked"}))
        for _ in range(16):  # exactly the limit, piece by piece
            writer.write(chunk(b"x" * 4096))
            await writer.drain()
            await asyncio.sleep(0.001)
        assert not answer.done()
        writer.write(b"1000\r\nx")  # one byte over, of a chunk that is never finished; nothing is written after it
        await writer.drain()
        got = await asyncio.wait_for(answer, 10)
        assert got[0] == 413 and json.loads(got[2])["error"] == "too_large", got
        writer.close()
    run(go())


def test_bearer_mcp_takes_a_larger_body(benv):
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "support_list_pcs", "arguments": {}}}
    r = httpx.post(f"{benv.base}/mcp", headers=benv.headers(), timeout=10, content=json.dumps(call).encode() + b" " * (100 * KIB))
    assert r.status_code == 200


@pytest.mark.parametrize("route, nested", [("enroll", 30_000), ("admin", 4_000), ("bot", 30_000)])
def test_deeply_nested_json_is_a_bad_request(benv, route, nested):
    method, path, headers, _limit, _obj, _status = routes(benv)[route]
    r = httpx.request(method, benv.base + path, headers=headers, content=b"[" * nested, timeout=10)
    assert r.status_code == 400


def test_the_admin_body_may_stay_empty(benv):
    r = httpx.put(f"{benv.base}/admin/operators/{OP_NEW}", headers={"Authorization": f"Bearer {ADMIN}"}, content=b"", timeout=10)
    assert r.status_code == 400 and r.json()["error"] == "invalid_request"  # judged as {}: the name is missing


# ------------------------------------------------------------------ strings that cannot be encoded as UTF-8

def post(env, obj) -> httpx.Response:
    return httpx.post(f"{env.base}/enroll", content=json.dumps(obj).encode(), timeout=10)


BAD = "a\ud800"


def test_an_undecodable_install_key_is_one_wrong_key(env_factory):
    env = env_factory(settings={"enroll_bad_key_per_10min": 2})
    r = post(env, {"install_key": BAD})
    assert r.status_code == 403 and r.json()["error"] == "bad_key"
    assert post(env, {"install_key": "no"}).status_code == 403
    assert post(env, {"install_key": "no"}).status_code == 429


@pytest.mark.parametrize("field", ["machine_id", "hostname", "daemon_version"])
def test_an_undecodable_enrollment_string_is_a_bad_request(env, field):
    r = post(env, {"install_key": env.relay.store.install_key(), "machine_id": "m", "hostname": "h",
                   "daemon_pubkey": pub_b64(new_key()), "daemon_version": "1", field: BAD})
    assert r.status_code == 400 and r.json()["error"] == "bad_request"


def test_an_undecodable_quick_ticket_is_a_bad_ticket(env):
    r = post(env, {"quick_ticket": BAD, "hostname": "h", "daemon_pubkey": pub_b64(new_key())})
    assert r.status_code == 403 and r.json()["error"] == "bad_ticket"


def test_an_undecodable_hostname_leaves_the_quick_ticket_usable(env_factory):
    env = env_factory(settings={"idle_s": 1200.0})
    publish(env)
    add_notify_route(env)

    async def go():
        data = await issue(env)
        body = {"quick_ticket": ticket_of(data["download_url"]), "hostname": BAD, "daemon_pubkey": pub_b64(new_key()),
                "daemon_version": "261101-test"}
        r = post(env, body)
        assert r.status_code == 400 and r.json()["error"] == "bad_request"
        r = post(env, {**body, "hostname": "WIN-CLIENT"})
        assert r.status_code == 200, r.text
    run(go())


# ------------------------------------------------------------------ bodies.py itself

def request_of(chunks: list[bytes], headers: dict[str, str] | None = None) -> tuple[Request, list[int]]:
    """A request whose body arrives in `chunks`; the list counts how many were asked for."""
    asked = [0]

    async def receive():
        i = asked[0]
        asked[0] += 1
        return {"type": "http.request", "body": chunks[i], "more_body": i + 1 < len(chunks)}
    scope = {"type": "http", "method": "POST", "path": "/", "query_string": b"",
             "headers": [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]}
    return Request(scope, receive), asked


def test_read_limited():
    async def go():
        req, _ = request_of([b"ab", b"cd"])
        assert await bodies.read_limited(req, 4) == b"abcd"
        req, asked = request_of([b"ab", b"cd", b"e", b"f", b"g"])
        with pytest.raises(bodies.BodyTooLarge):
            await bodies.read_limited(req, 4)
        assert asked[0] == 3  # stops at the first chunk over the limit
        req, asked = request_of([b"x"], {"Content-Length": "5"})
        with pytest.raises(bodies.BodyTooLarge):
            await bodies.read_limited(req, 4)
        assert asked[0] == 0  # before a byte is read
        req, _ = request_of([b"x"], {"Content-Length": "no"})
        with pytest.raises(bodies.BadContentLength):
            await bodies.read_limited(req, 4)
    run(go())


def test_json_object():
    assert bodies.json_object(b'{"a": 1}') == {"a": 1}
    for raw in (b"[1]", b"1", b"", b"{", b"\xff", b"[" * 100_000):
        assert bodies.json_object(raw) is None, raw[:20]


def test_limit_values():
    assert app_mod.ENROLL_BODY_MAX == 64 * KIB and bodies.CLOSE == {"Connection": "close"}
    assert issubclass(bodies.BadContentLength, ValueError)
