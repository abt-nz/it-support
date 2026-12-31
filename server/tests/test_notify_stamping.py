# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Webhook pool stamping fails closed: an event whose pc -> pool lookup RAISED is never sent with agent_id null (that means "an orphan's", and
the receiver would route a pool's message text as nobody's traffic). null goes out only when the lookup succeeded and found no active pool."""
from __future__ import annotations

import asyncio
import json
import time

import httpx

from conftest import run
from it_support.notify import Event, Notifier

EV = Event("support_message", "-", "-", "hello", {"pc_id": "pc_1", "message_text": "my printer is on fire"})


def hook(statuses=(200,)):
    seen: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(json.loads(req.content))
        return httpx.Response(statuses[min(len(seen) - 1, len(statuses) - 1)])

    return seen, httpx.MockTransport(handler)


async def settled(n: Notifier, timeout: float = 30.0) -> None:
    # long on purpose: a stalled runner must not fail a test
    end = time.monotonic() + timeout
    while n._tasks:
        assert time.monotonic() < end, "retries did not finish"
        await asyncio.sleep(0.01)


def test_a_failed_lookup_is_a_retry_and_is_stamped_at_the_next_attempt():
    async def go():
        seen, tr = hook()
        calls = {"n": 0}

        def agent_of(pc_id):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("database is locked")
            return "agent-a"

        n = Notifier("http://hook.test/in", "s", transport=tr, retry_delays_s=(0, 0.01, 0.01), agent_of=agent_of)
        assert await n.notify(EV) == "retrying"
        assert seen == []  # nothing went out unstamped
        await settled(n)
        assert [b["agent_id"] for b in seen] == ["agent-a"] and n.stamp_failures == 1 and seen[0]["message_text"] == "my printer is on fire"
        await n.aclose()
    run(go())


def test_when_the_lookups_keep_failing_the_notice_is_dropped_never_sent():
    async def go():
        seen, tr = hook()
        results = []

        def boom(pc_id):
            raise RuntimeError("Cannot operate on a closed database")

        n = Notifier("http://hook.test/in", "s", transport=tr, retry_delays_s=(0, 0.01, 0.01), agent_of=boom)
        first = await n.notify(EV, on_done=lambda result, attempts: results.append((result, attempts)))
        await settled(n)
        assert first == "retrying" and results == [("failed", 3)] and seen == [] and n.stamp_failures == 3
        await n.aclose()
    run(go())


def test_the_attempt_api_of_the_bot_redelivery_reports_retry_for_a_failed_lookup():
    async def go():
        seen, tr = hook()

        def boom(pc_id):
            raise RuntimeError("x")

        n = Notifier("http://hook.test/in", "s", transport=tr, agent_of=boom)
        assert await n.attempt(EV, "delivery-1") == "retry" and seen == []  # the bot's persisted schedule retries it, stamped then
        await n.aclose()
    run(go())


def test_null_goes_out_only_when_the_lookup_succeeded_and_found_no_pool():
    async def go():
        seen, tr = hook()
        n = Notifier("http://hook.test/in", "s", transport=tr, agent_of=lambda pc_id: None)
        assert await n.notify(EV) == "ok"
        assert seen[0]["agent_id"] is None and n.stamp_failures == 0  # an orphan: the contract's agent_id null
        no_pc = Notifier("http://hook.test/in", "s", transport=tr)  # no lookup configured at all
        assert await no_pc.notify(Event("x", "-", "-", "t", {})) == "ok" and seen[1]["agent_id"] is None
        stamped = Event("pool_closed", "-", "-", "t", {}, agent_id="agent-a")  # an explicit stamp needs no lookup
        boom = Notifier("http://hook.test/in", "s", transport=tr, agent_of=lambda pc_id: 1 / 0)
        assert await boom.notify(stamped) == "ok" and seen[2]["agent_id"] == "agent-a" and boom.stamp_failures == 0
        await n.aclose(); await no_pc.aclose(); await boom.aclose()
    run(go())


def test_a_real_relay_does_not_send_an_unstamped_event_when_its_store_lookup_fails(env_factory):
    from test_pools_admin import make
    env = make(env_factory)

    async def go():
        real = env.relay.notifier.agent_of

        def boom(pc_id):
            raise RuntimeError("database is locked")

        env.relay.notifier.agent_of = boom
        ev = Event("support_message", "-", "-", "hello", {"pc_id": "pc_x", "message_text": "secret text"})
        assert await env.relay.notifier.notify(ev) in ("retrying", "failed")
        await asyncio.sleep(0.2)
        assert env.notes == [] and env.calls == []  # the receiver heard nothing
        env.relay.notifier.agent_of = real
    run(go())
