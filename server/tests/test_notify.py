# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The generic notify webhook client: payload, headers, signature, result mapping, never raises."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time

import httpx
import pytest

from it_support.notify import Event, Notifier, sign

EVENT = Event("quick_session_started", "op-1", "Alice", "hello", {"pc": "WIN-1", "session_id": "s1", "viewer_url": "http://v/view#k=1"})


def run(coro):
    return asyncio.run(coro)


def _notifier(handler, secret: str = "", url: str = "http://hook/n", timeout: float = 5.0) -> Notifier:
    return Notifier(url, secret, transport=httpx.MockTransport(handler), timeout=timeout)


def test_payload_and_headers_without_a_secret():
    seen: list[httpx.Request] = []

    def handler(req):
        seen.append(req)
        return httpx.Response(204)

    async def go():
        n = _notifier(handler)
        assert await n.notify(EVENT) == "ok"
        await n.aclose()
    run(go())
    req = seen[0]
    body = json.loads(req.content)
    assert req.method == "POST" and str(req.url) == "http://hook/n" and req.headers["content-type"] == "application/json"
    assert body["v"] == 1 and body["event"] == "quick_session_started" and body["text"] == "hello"
    assert body["operator"] == {"id": "op-1", "name": "Alice"}
    assert body["pc"] == "WIN-1" and body["session_id"] == "s1" and body["viewer_url"] == "http://v/view#k=1"
    assert abs(body["ts"] - time.time()) < 5 and isinstance(body["ts"], int)
    assert req.headers["x-it-support-event"] == "quick_session_started" and req.headers["x-it-support-timestamp"] == str(body["ts"])
    assert "x-it-support-signature" not in req.headers


def test_signature_is_hmac_sha256_over_timestamp_dot_raw_body():
    seen: list[httpx.Request] = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200)

    async def go():
        n = _notifier(handler, secret="s3cret")
        assert await n.notify(Event("e", "o", "Ольга", "текст")) == "ok"
        await n.aclose()
    run(go())
    req = seen[0]
    ts = req.headers["x-it-support-timestamp"]
    want = "sha256=" + hmac.new(b"s3cret", ts.encode() + b"." + req.content, hashlib.sha256).hexdigest()
    assert req.headers["x-it-support-signature"] == want == sign("s3cret", ts, req.content)
    assert json.loads(req.content)["text"] == "текст"  # UTF-8, not \u escapes: the signature covers these exact bytes


def test_event_fields_cannot_override_the_envelope():
    seen: list[httpx.Request] = []

    def handler(req):
        seen.append(req)
        return httpx.Response(200)

    async def go():
        n = _notifier(handler)
        await n.notify(Event("real", "o", "O", "t", {"v": 9, "event": "x", "ts": 1, "operator": "x", "text": "x", "pc": "p"}))
        await n.aclose()
    run(go())
    body = json.loads(seen[0].content)
    assert body["v"] == 1 and body["event"] == "real" and body["operator"] == {"id": "o", "name": "O"} and body["text"] == "t" and body["pc"] == "p"
    assert body["ts"] > 1000


def test_result_mapping_and_never_raises():
    def handler(status):
        def h(req):
            if status == "boom":
                raise httpx.ConnectError("down")
            return httpx.Response(status)
        return h

    async def go():
        got = {}
        for st in (200, 201, 204, 302, 400, 404, 500, "boom"):
            n = _notifier(handler(st))
            got[st] = await n.notify(EVENT)
            await n.aclose()
        return got
    # 5xx and a transport error may pass: "retrying" (a task of the Notifier tries again); other 3xx/4xx are final
    assert run(go()) == {200: "ok", 201: "ok", 204: "ok", 302: "failed", 400: "failed", 404: "failed", 500: "retrying", "boom": "retrying"}


def test_redirects_are_not_followed():
    hits: list[str] = []

    def handler(req):
        hits.append(str(req.url))
        return httpx.Response(307, headers={"Location": "http://elsewhere/x"})

    async def go():
        n = _notifier(handler)
        assert await n.notify(EVENT) == "failed"
        await n.aclose()
    run(go())
    assert hits == ["http://hook/n"]


def test_one_attempt_without_a_retry_schedule():
    hits: list[int] = []

    def handler(req):
        hits.append(1)
        return httpx.Response(500)

    async def go():
        n = Notifier("http://hook/n", transport=httpx.MockTransport(handler), retry_delays_s=(0,))
        assert await n.notify(EVENT) == "failed"
        await asyncio.sleep(0.1)
        await n.aclose()
    run(go())
    assert len(hits) == 1


def test_a_failing_first_attempt_is_inline_and_retried_in_the_background():
    hits: list[int] = []
    done: list[tuple[str, int]] = []

    def handler(req):
        hits.append(1)
        return httpx.Response(503)

    async def go():
        n = _notifier(handler)
        assert await n.notify(EVENT, on_done=lambda r, a: done.append((r, a))) == "retrying"
        assert len(hits) == 1  # the first attempt is made before notify returns
        for _ in range(100):
            if done:
                break
            await asyncio.sleep(0.02)
        await n.aclose()
    run(go())
    assert len(hits) == 3 and done == [("failed", 3)]


def test_slow_receiver_times_out():
    async def handler(req):
        await asyncio.sleep(5)
        return httpx.Response(200)

    async def go():
        n = _notifier(handler, timeout=0.2)
        t0 = time.monotonic()
        assert await n.notify(EVENT) == "retrying"  # a timeout may pass
        assert time.monotonic() - t0 < 2
        await n.aclose()
    run(go())


def test_unserialisable_field_does_not_raise():
    async def go():
        n = _notifier(lambda req: httpx.Response(200))
        assert await n.notify(Event("e", "o", "O", "t", {"x": object()})) == "ok"  # default=str
        await n.aclose()
    run(go())


def test_empty_url_is_disabled():
    async def go():
        n = Notifier("")
        assert not n.enabled and await n.notify(EVENT) == "disabled"
        await n.aclose()
    run(go())


# ------------------------------------------------------------------ retries and delivery_id

async def _until(pred, timeout=30.0):
    end = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < end, "condition not reached"
        await asyncio.sleep(0.01)


def _scripted(statuses, seen):
    """A handler answering the given statuses in order (the last one repeats); records every request."""
    def handler(req):
        seen.append(req)
        st = statuses[min(len(seen) - 1, len(statuses) - 1)]
        if st == "boom":
            raise httpx.ConnectError("down", request=req)
        return httpx.Response(st)
    return handler


def test_fail_fail_ok_is_three_attempts_with_one_delivery_id_and_a_valid_signature_each():
    seen: list[httpx.Request] = []
    done: list[tuple[str, int]] = []

    async def go():
        n = _notifier(_scripted([500, "boom", 200], seen), secret="s3cret")
        assert await n.notify(EVENT, on_done=lambda r, a: done.append((r, a))) == "retrying"
        await _until(lambda: done)
        await n.aclose()
    run(go())
    assert done == [("ok", 3)] and len(seen) == 3
    ids = {json.loads(r.content)["delivery_id"] for r in seen}
    assert len(ids) == 1 and {r.headers["x-it-support-delivery"] for r in seen} == ids
    for r in seen:
        ts = r.headers["x-it-support-timestamp"]
        assert r.headers["x-it-support-signature"] == sign("s3cret", ts, r.content) and json.loads(r.content)["ts"] == int(ts)


def test_each_notice_has_its_own_delivery_id_and_fields_cannot_forge_it():
    seen: list[httpx.Request] = []

    async def go():
        n = _notifier(_scripted([200], seen))
        await n.notify(Event("e", "o", "O", "t", {"delivery_id": "forged"}))
        await n.notify(EVENT)
        await n.aclose()
    run(go())
    a, b = (json.loads(r.content)["delivery_id"] for r in seen)
    assert a != b and a != "forged" and len(a) == 36


@pytest.mark.parametrize("status,retried", [(500, True), (503, True), (408, True), (429, True), (400, False), (401, False),
                                            (404, False), (410, False), (301, False)])
def test_which_statuses_are_retried(status, retried):
    seen: list[httpx.Request] = []

    async def go():
        n = _notifier(_scripted([status], seen))
        assert await n.notify(EVENT) == ("retrying" if retried else "failed")
        await _until(lambda: not n._tasks)
        await n.aclose()
    run(go())
    assert len(seen) == (3 if retried else 1)


def test_still_relevant_false_stops_the_retries_as_dropped():
    seen: list[httpx.Request] = []
    done: list[tuple[str, int]] = []
    alive = [True]

    async def go():
        n = _notifier(_scripted([500], seen))
        assert await n.notify(EVENT, still_relevant=lambda: alive[0], on_done=lambda r, a: done.append((r, a))) == "retrying"
        alive[0] = False
        await _until(lambda: done)
        await n.aclose()
    run(go())
    assert done == [("dropped", 1)] and len(seen) == 1


def test_aclose_cancels_pending_retries_without_a_post_or_on_done(monkeypatch):
    monkeypatch.setattr("it_support.notify.RETRY_DELAYS_S", (0, 5, 5))
    seen: list[httpx.Request] = []
    done: list[tuple[str, int]] = []

    async def go():
        n = _notifier(_scripted([500], seen))
        assert await n.notify(EVENT, on_done=lambda r, a: done.append((r, a))) == "retrying"
        assert len(n._tasks) == 1
        await n.aclose()
        assert not n._tasks
    run(go())
    assert len(seen) == 1 and not done


def test_raising_callbacks_are_swallowed():
    seen: list[httpx.Request] = []

    def boom_relevant():
        raise RuntimeError("x")

    def boom_done(r, a):
        raise RuntimeError("y")

    async def go():
        n = _notifier(_scripted([500, 500, 200], seen))
        await n.notify(EVENT, still_relevant=boom_relevant, on_done=boom_done)
        await _until(lambda: len(seen) == 3 and not n._tasks)
        await n.aclose()
    run(go())
    assert len(seen) == 3


def test_a_one_entry_schedule_means_no_retries():
    seen: list[httpx.Request] = []

    async def go():
        n = Notifier("http://hook/n", transport=httpx.MockTransport(_scripted([500], seen)), retry_delays_s=(0,))
        assert await n.notify(EVENT) == "failed"
        await n.aclose()
    run(go())
    assert len(seen) == 1
