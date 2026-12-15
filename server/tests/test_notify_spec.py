# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Spec tests for the generic webhook notifier (it_support.notify) and its use by the quick-support flow."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json

import httpx
import pytest

from it_support.notify import Event, Notifier
from conftest import OP_ALICE, run
from test_quick import ALICE, launch, live_session, qenv, row, until  # noqa: F401  (qenv is a fixture)

EV = Event("unit_event", "op-1", "Оператор", "hello мир", {"pc": "PC-1", "n": 3})


def recorder(status: int = 200):
    calls: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req)
        return httpx.Response(status)

    return calls, httpx.MockTransport(handler)


def test_disabled_without_url_sends_nothing():
    calls, tr = recorder()

    async def go():
        n = Notifier("", "secret", transport=tr)
        assert await n.notify(EV) == "disabled"
        await n.aclose()
    run(go())
    assert calls == []


def test_post_body_and_headers_without_secret():
    calls, tr = recorder()

    async def go():
        n = Notifier("http://hook.test/in", transport=tr)
        assert await n.notify(EV) == "ok"
        await n.aclose()
    run(go())
    assert len(calls) == 1
    r = calls[0]
    assert r.method == "POST" and str(r.url) == "http://hook.test/in"
    body = json.loads(r.content)
    assert body["v"] == 1 and body["event"] == "unit_event" and isinstance(body["ts"], int)
    assert body["operator"] == {"id": "op-1", "name": "Оператор"} and body["text"] == "hello мир"
    assert body["pc"] == "PC-1" and body["n"] == 3
    assert r.headers["x-it-support-event"] == "unit_event"
    assert r.headers["x-it-support-timestamp"] == str(body["ts"])
    assert "x-it-support-signature" not in r.headers


def test_signature_is_hmac_sha256_over_timestamp_dot_body():
    calls, tr = recorder()

    async def go():
        n = Notifier("http://hook.test/in", "s3cret", transport=tr)
        assert await n.notify(EV) == "ok"
        await n.aclose()
    run(go())
    r = calls[0]
    ts = r.headers["x-it-support-timestamp"]
    want = "sha256=" + hmac.new(b"s3cret", ts.encode() + b"." + r.content, hashlib.sha256).hexdigest()
    assert r.headers["x-it-support-signature"] == want


def test_reserved_fields_cannot_be_overridden():
    calls, tr = recorder()

    async def go():
        n = Notifier("http://hook.test/in", transport=tr)
        await n.notify(Event("e", "i", "n", "t", {"v": 9, "event": "x", "operator": "y", "text": "z"}))
        await n.aclose()
    run(go())
    b = json.loads(calls[0].content)
    assert b["v"] == 1 and b["event"] == "e" and b["operator"] == {"id": "i", "name": "n"} and b["text"] == "t"


@pytest.mark.parametrize("status", [200, 204])
def test_2xx_is_ok(status):
    _, tr = recorder(status)
    assert run(Notifier("http://hook.test/in", transport=tr).notify(EV)) == "ok"


def test_500_is_retrying_without_exception():
    calls, tr = recorder(500)
    assert run(Notifier("http://hook.test/in", transport=tr).notify(EV)) == "retrying"
    assert len(calls) == 1  # the inline first attempt; the retries run in the background


def test_connection_error_is_retrying():
    def handler(req):
        raise httpx.ConnectError("refused", request=req)
    assert run(Notifier("http://hook.test/in", transport=httpx.MockTransport(handler)).notify(EV)) == "retrying"


def test_timeout_is_retrying():
    async def handler(req):
        await asyncio.sleep(5)
        return httpx.Response(200)
    n = Notifier("http://hook.test/in", transport=httpx.MockTransport(handler), timeout=0.2)
    assert run(n.notify(EV)) == "retrying"


def test_redirect_is_failed_and_not_followed():
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        if req.url.path == "/in":
            return httpx.Response(302, headers={"Location": "http://other.test/elsewhere"})
        return httpx.Response(200)
    assert run(Notifier("http://hook.test/in", transport=httpx.MockTransport(handler)).notify(EV)) == "failed"
    assert seen == ["http://hook.test/in"]


def test_quick_flow_emits_a_webhook_event(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv)
        s = await live_session(qenv, pc_id)
        await until(lambda: len(qenv.notes) >= 1)
        b = qenv.notes[0]["body"]
        assert b["v"] == 1 and b["event"] == "quick_session_started" and b["operator"] == {"id": OP_ALICE, "name": ALICE}
        assert b["session_id"] == s.id and b["viewer_url"] in b["text"]
        h = qenv.notes[0]["headers"]
        assert h["x-it-support-event"] == "quick_session_started"
        ts = h["x-it-support-timestamp"]
        want = "sha256=" + hmac.new(b"test-secret", ts.encode() + b"." + qenv.notes[0]["raw"], hashlib.sha256).hexdigest()
        assert h["x-it-support-signature"] == want
        await d.close()
    run(go())


def test_support_request_event_is_a_plain_notice_without_an_operator():
    calls, tr = recorder()
    ev = Event("support_request", "-", "-", "The user EXAMPLE\\u on PC WIN wrote to support.",
               {"pc": "WIN", "pc_id": "pc_1", "login": "EXAMPLE\\u", "request_id": "rq_" + "a" * 20, "reason": "opened"})

    async def go():
        n = Notifier("http://hook.test/in", "s3cret", transport=tr)
        assert await n.notify(ev) == "ok"
        await n.aclose()
    run(go())
    body = json.loads(calls[0].content)
    assert calls[0].headers["x-it-support-event"] == "support_request" and calls[0].headers["x-it-support-signature"].startswith("sha256=")
    assert body["event"] == "support_request" and body["operator"] == {"id": "-", "name": "-"} and body["reason"] == "opened"
    assert set(body) == {"v", "event", "ts", "operator", "text", "delivery_id", "pc", "pc_id", "login", "request_id", "reason", "agent_id"}
