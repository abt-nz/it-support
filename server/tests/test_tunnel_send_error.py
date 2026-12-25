# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""A send to a PC that raises ends the tunnel: the caller gets TunnelClosed, nothing more is read from the PC and its connection is
aborted if it does not end by itself. A message that cannot be encoded is covered in test_requests_surrogates.py."""
from __future__ import annotations

import asyncio
import uuid

import pytest

from conftest import new_daemon, run
from it_support import tunnel as tunnel_mod
from it_support import wsguard
from test_jobs import until
from test_requests import rdaemon

SETTINGS = {"heartbeat_s": 30.0, "dead_after_s": 90.0}  # no ping of the relay while a test runs
SENDS = ["send_json", "send_bytes"]
RAW = {"send_json": "send_text", "send_bytes": "send_bytes"}  # Tunnel method -> the WebSocket method it writes with


def payload(method: str):
    return {"t": "probe"} if method == "send_json" else b"\x7fprobe"


async def failing(data) -> None:
    raise ConnectionResetError("send failed")


async def fail_a_send(env, tunnel, method: str) -> None:
    """Make the next write of this kind raise, on a socket that stays readable, and see the caller told."""
    setattr(tunnel.ws, RAW[method], failing)
    with pytest.raises(tunnel_mod.TunnelClosed):
        await env.on_relay_loop(lambda: getattr(tunnel, method)(payload(method)))
    assert tunnel.closed is True


def record_aborts(tunnel) -> list[float]:
    guard = wsguard.of(tunnel.ws)
    delays: list[float] = []
    abort_in = guard.abort_in

    def recording(delay: float) -> None:
        delays.append(delay)
        abort_in(delay)
    guard.abort_in = recording
    return delays


async def ended(env, d) -> None:
    await asyncio.wait_for(d.closed.wait(), 20)
    await until(lambda: env.relay.registry.all() == [])


@pytest.mark.parametrize("method", SENDS)
def test_a_send_that_raises_aborts_an_idle_connection(env_factory, monkeypatch, method):
    env = env_factory(settings=SETTINGS)
    monkeypatch.setattr(tunnel_mod, "PUSH_OFF_ABORT_S", 0.3)  # set after the relay has started: read when it is used

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        t = env.relay.registry.get(pc_id)
        delays = record_aborts(t)
        await fail_a_send(env, t, method)
        await ended(env, d)
        assert delays and delays[0] == 0.3
        await d.close()
    run(go())


@pytest.mark.parametrize("method", SENDS)
def test_a_send_that_raises_ends_the_support_session(env_factory, monkeypatch, method):
    env = env_factory(settings=SETTINGS)
    monkeypatch.setattr(tunnel_mod, "PUSH_OFF_ABORT_S", 0.3)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "send error", "kind": "manual"})
        assert not r["isError"], r["text"]
        assert env.relay.sessions.live_for_pc(pc_id)
        await fail_a_send(env, env.relay.registry.get(pc_id), method)
        await ended(env, d)
        await until(lambda: not env.relay.sessions.live_for_pc(pc_id))
        await d.close()
    run(go())


@pytest.mark.parametrize("method", SENDS)
def test_a_request_message_after_a_failed_send_is_not_stored(env_factory, monkeypatch, method):
    env = env_factory(settings=SETTINGS)
    monkeypatch.setattr(tunnel_mod, "PUSH_OFF_ABORT_S", 60.0)  # the abort cannot be what ends the connection here

    async def go():
        d, pc_id = await rdaemon(env)
        await fail_a_send(env, env.relay.registry.get(pc_id), method)
        await d.send({"t": "request_msg", "cmid": str(uuid.uuid4()), "user": {"sid": "S-1-5-21-1-2-3-1001", "login": "EXAMPLE\\user"},
                      "full_name": "Example User", "text": "hello", "at": "2026-01-01T00:00:00Z"})
        await ended(env, d)
        assert env.relay.requests.store.select(state="all") == []
        await d.close()
    run(go())


def test_a_binary_message_after_a_failed_send_is_not_handled(env_factory, monkeypatch):
    env = env_factory(settings=SETTINGS)
    monkeypatch.setattr(tunnel_mod, "PUSH_OFF_ABORT_S", 60.0)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        t = env.relay.registry.get(pc_id)
        before_id, after_id = str(uuid.uuid4()), str(uuid.uuid4())
        before: list[bytes] = []
        after: list[bytes] = []

        async def expect() -> None:
            t.expect_transfer(before_id, before.append, 100)
            t.expect_transfer(after_id, after.append, 100)
        await env.on_relay_loop(expect)
        await d._send_chunks(before_id, b"first")
        await until(lambda: before == [b"first"])  # a chunk of a live tunnel reaches its transfer
        await fail_a_send(env, t, "send_json")
        await d._send_chunks(after_id, b"second")
        await ended(env, d)
        assert after == []
        await d.close()
    run(go())


@pytest.mark.parametrize("method", SENDS)
def test_the_pc_connects_again_after_a_failed_send(env_factory, monkeypatch, method):
    env = env_factory(settings=SETTINGS)
    monkeypatch.setattr(tunnel_mod, "PUSH_OFF_ABORT_S", 0.3)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        old = env.relay.registry.get(pc_id)
        await fail_a_send(env, old, method)
        await ended(env, d)
        d.closed.clear()
        await d.connect()
        await until(lambda: env.relay.registry.get(pc_id) is not None)
        new = env.relay.registry.get(pc_id)
        assert new is not old
        await env.on_relay_loop(lambda: new.send_json({"t": "probe"}))
        await until(lambda: {"t": "probe"} in d.received)
        await d.close()
    run(go())


@pytest.mark.parametrize("second", SENDS)
@pytest.mark.parametrize("first", SENDS)
def test_a_send_waiting_behind_the_failing_one_writes_nothing(env_factory, monkeypatch, first, second):
    env = env_factory(settings=SETTINGS)
    monkeypatch.setattr(tunnel_mod, "PUSH_OFF_ABORT_S", 0.3)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        t = env.relay.registry.get(pc_id)
        writes: list[object] = []

        async def two_sends() -> list[object]:
            writing, fail = asyncio.Event(), asyncio.Event()

            async def write(data) -> None:
                writes.append(data)
                if len(writes) == 1:
                    writing.set()
                    await fail.wait()
                    raise ConnectionResetError("send failed")

            t.ws.send_text = t.ws.send_bytes = write
            one = asyncio.create_task(getattr(t, first)(payload(first)))
            await asyncio.wait_for(writing.wait(), 20)
            two = asyncio.create_task(getattr(t, second)(payload(second)))
            await asyncio.sleep(0)  # `two` runs up to its wait behind `one`
            assert not two.done()
            fail.set()
            return await asyncio.wait_for(asyncio.gather(one, two, return_exceptions=True), 20)

        got = await env.on_relay_loop(two_sends)
        assert [type(e) for e in got] == [tunnel_mod.TunnelClosed, tunnel_mod.TunnelClosed], got
        assert len(writes) == 1
        await ended(env, d)
        await d.close()
    run(go())


def test_a_close_still_being_written_is_waited_for(env_factory):
    env = env_factory(settings=SETTINGS)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        t = env.relay.registry.get(pc_id)

        async def start_close() -> tuple[asyncio.Event, asyncio.Task]:
            release = asyncio.Event()
            real = t.ws.close

            async def held_back(**kwargs) -> None:
                await release.wait()
                await real(**kwargs)

            t.ws.close = held_back
            return release, asyncio.create_task(t.close(tunnel_mod.CLOSE_REPLACED, "replaced"))

        release, closing = await env.on_relay_loop(start_close)
        await d.send({"t": "probe"})
        await until(lambda: env.relay.registry.all() == [])  # the message ends the relay's reading
        await asyncio.sleep(0.5)
        assert not d.closed.is_set()

        async def finish_close() -> None:
            release.set()
            await asyncio.wait_for(closing, 20)

        await env.on_relay_loop(finish_close)
        await asyncio.wait_for(d.closed.wait(), 20)
        assert d.close_code == tunnel_mod.CLOSE_REPLACED
        await d.close()
    run(go())


@pytest.mark.parametrize("method", SENDS)
def test_a_cancelled_send_does_not_close_the_tunnel(env_factory, method):
    env = env_factory(settings=SETTINGS)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        t = env.relay.registry.get(pc_id)
        delays = record_aborts(t)
        real = getattr(t.ws, RAW[method])

        async def cancelled_send() -> None:
            async def never_sent(data) -> None:
                await asyncio.Event().wait()

            setattr(t.ws, RAW[method], never_sent)
            try:
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(getattr(t, method)(payload(method)), 0.05)
            finally:
                setattr(t.ws, RAW[method], real)

        await env.on_relay_loop(cancelled_send)
        assert t.closed is False and delays == []
        assert env.relay.registry.get(pc_id) is t
        await env.on_relay_loop(lambda: t.send_json({"t": "probe"}))
        await until(lambda: {"t": "probe"} in d.received)
        await d.close()
    run(go())
