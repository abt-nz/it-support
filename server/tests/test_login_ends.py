# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Logged-in connections of the real relay, over TCP (PROTOCOL.md): every close ends in time, also towards a peer that does
not read, the peer's answer to a close is read while messages wait, and the tunnel's messages keep their size."""
from __future__ import annotations

import asyncio
import logging

import pytest

from conftest import new_daemon, run
from it_support import ops, wsguard
from it_support import tunnel as tunnel_mod
from test_prelogin_raw import CLOSE, TEXT, RawWs, fragments, frame, hello_of, padded_json, prove, until
from test_prelogin_relay import parked, relay  # noqa: F401  (relay: fixture)
from test_viewer import open_quiet, ticket_of
from test_viewer_sender import log_lines, on_loop, session_of

KIB, MIB = 1024, 1024 * 1024


async def server_side(env, ws: RawWs):
    """The relay's connection object of this client."""
    port = ws.writer.get_extra_info("sockname")[1]

    def find():
        return next(c for c in env.server.server_state.connections if hasattr(c, "guard") and c.client and c.client[1] == port)
    return await on_loop(env, find)


async def stop_reading(env, proto) -> None:
    """More is written to the peer than the sockets take: the peer does not read it."""
    await on_loop(env, lambda: proto.transport.write(bytes(32 * MIB)))
    await until(lambda: not proto.writable.is_set())


async def tunnel_up(env, d) -> RawWs:
    ws = await RawWs.open(env.port, "/tunnel")
    await ws.send_json(hello_of(d))
    await prove(ws, d)
    return ws


async def viewer_up(env, data) -> RawWs:
    ws = await RawWs.open(env.port, "/viewer/ws")
    await ws.send_json({"t": "attach", "ticket": ticket_of(data)})
    await ws.json_of("attached")
    return ws


@pytest.mark.parametrize("who", ["attached_viewer", "parked_viewer", "pc"])
def test_a_peer_that_half_closes_and_does_not_read_is_gone_in_time(relay, monkeypatch, caplog, who):
    monkeypatch.setattr(wsguard, "LOGGED_IN_CLOSE_S", 0.5)
    env = relay(stream_start_s=60.0)
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        if who == "attached_viewer":
            d, _pc, data = await open_quiet(env)
            ws = await viewer_up(env, data)
        elif who == "parked_viewer":
            ws, d = await parked(env)
        else:
            d, _pc = await new_daemon(env)
            ws = await tunnel_up(env, d)
        proto = await server_side(env, ws)
        await stop_reading(env, proto)
        ws.half_close()
        await until(lambda: proto not in env.server.server_state.connections, 3.0)
        lines = log_lines(caplog, "did not finish in time")
        assert len(lines) == 1, lines
        ws.close()
        await d.close()
    run(go())


def test_a_replaced_tunnel_that_does_not_read_is_gone_in_time(relay, monkeypatch):
    monkeypatch.setattr(tunnel_mod, "PUSH_OFF_ABORT_S", 0.5)
    env = relay()

    async def go():
        d, pc_id = await new_daemon(env)
        ws = await tunnel_up(env, d)
        proto = await server_side(env, ws)
        old = env.relay.registry.get(pc_id)
        await stop_reading(env, proto)
        await d.connect()  # the new connection of the same PC
        await until(lambda: proto not in env.server.server_state.connections, 3.0)
        new = env.relay.registry.get(pc_id)
        assert new is not None and new is not old
        ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("answer", ["behind_the_messages", "after_the_relays_close"])
def test_the_tabs_close_answer_is_read_while_messages_wait(relay, monkeypatch, caplog, answer):
    env = relay(stream_start_s=60.0)
    caplog.set_level(logging.INFO, logger="support")
    close = frame(CLOSE, (1000).to_bytes(2, "big"))

    async def go():
        entered, release = [], asyncio.Event()

        async def held(s, p, events):  # input holds the reader; the clipboard runs beside it
            entered.append(1)
            await release.wait()
        monkeypatch.setattr(ops, "send_viewer_input", held)
        d, _pc, data = await open_quiet(env)
        s = session_of(env, data)
        ws = await viewer_up(env, data)
        proto = await server_side(env, ws)
        (sv,) = await on_loop(env, lambda: set(s.viewers))
        await ws.send_json({"t": "input", "ev": [{"k": "move", "x": 1, "y": 1}]})
        await until(lambda: entered)
        try:
            waiting = frame(TEXT, padded_json({"t": "noop"}, 8 * KIB)) * 5
            await ws.write(waiting + (close if answer == "behind_the_messages" else b""))
            await until(lambda: proto.queue.qsize() >= 1)  # a message waits while the action runs
            await on_loop(env, lambda: sv.close(1000))
            assert await ws.close_code() == 1000
            if answer == "after_the_relays_close":
                await ws.write(close)
            await ws.gone()
            await until(lambda: proto not in env.server.server_state.connections, 4.0)
            assert not log_lines(caplog, "websocket aborted")
        finally:
            env.loop.call_soon_threadsafe(release.set)
        await until(lambda: not s.viewers)
        assert s.state == "active"
        ws.close()
        await d.close()
    run(go())


def test_the_tunnel_takes_16_mib_in_4_kib_fragments(relay, monkeypatch):
    env = relay()
    handled: list[dict] = []
    real = tunnel_mod._on_json

    async def spy(relay_, t, m):
        handled.append(m)
        await real(relay_, t, m)
    monkeypatch.setattr(tunnel_mod, "_on_json", spy)

    async def go():
        d, pc_id = await new_daemon(env)
        ws = await tunnel_up(env, d)
        proto = await server_side(env, ws)
        tunnel = env.relay.registry.get(pc_id)
        parts = fragments(padded_json({"t": "pong", "n": "large"}, 16 * MIB), 4096)
        assert len(parts) == 4096
        data = b"".join(parts)
        for start in range(0, len(data), MIB):
            await ws.write(data[start:start + MIB])
        # with no request pending the relay drops the large message and keeps the tunnel: the next one is handled
        await ws.send_json({"t": "pong", "n": "small"})
        await until(lambda: any(m.get("n") == "small" for m in handled), 30)
        assert env.relay.registry.get(pc_id) is tunnel and proto in env.server.server_state.connections
        ws.close()
        await d.close()
    run(go())
