# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""A PC removed while it logs in or while it is connected: the row is read again before the tunnel is registered, the watchdog disconnects
every revoked PC without waiting for it, and its support messages are refused."""
from __future__ import annotations

import asyncio
import base64
import threading
import uuid

import pytest

from conftest import new_daemon, run
from fake_daemon import new_key, pub_b64
from it_support import tunnel as tunnel_mod
from it_support.pop import pop_message
from test_jobs import until
from test_prelogin_raw import RawWs, hello_of, prove
from test_requests import LOGIN, NAME, SID, msg, rdaemon

SETTINGS = {"proof_timeout_s": 10.0, "stream_start_s": 60.0}


async def challenged(env, d) -> tuple[RawWs, bytes]:
    """A login stopped between the challenge and the proof."""
    ws = await RawWs.open(env.port, "/tunnel")
    await ws.send_json(hello_of(d))
    got = await ws.next_json()
    assert got["t"] == "challenge", got
    return ws, base64.b64decode(got["nonce"])


async def answer(ws: RawWs, d, nonce: bytes) -> dict:
    sig = d.sk.sign(pop_message(nonce, d.pc_id, d.project_num))
    await ws.send_json({"t": "proof", "sig": base64.b64encode(sig).decode()})
    return await ws.next_json()


async def open_session(env, pc_id: str) -> None:
    r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "removal", "kind": "manual"})
    assert not r["isError"], r["text"]


@pytest.mark.parametrize("how,reason,code", [("removed", "revoked", 4403), ("row_gone", "unknown_pc", 4404)])
def test_a_pc_removed_between_hello_and_proof_is_refused(env_factory, how, reason, code):
    env = env_factory(settings=SETTINGS)

    async def go():
        d, pc_id = await new_daemon(env)
        ws, nonce = await challenged(env, d)
        if how == "removed":
            r = await env.tool("support_pc_remove", {"pc": pc_id})
            assert not r["isError"] and r["data"]["was_online"] is False, r["text"]
        else:
            with env.relay.store._lock:
                env.relay.store._db.execute("DELETE FROM pcs WHERE pc_id=?", (pc_id,))
        assert await answer(ws, d, nonce) == {"t": "reject", "reason": reason}
        assert await ws.close_code() == code
        assert env.relay.registry.all() == []
        ws.close()
    run(go())


def test_a_pc_enrolled_again_with_another_key_between_hello_and_proof_is_refused(env_factory):
    env = env_factory(settings=SETTINGS)

    async def go():
        d, pc_id = await new_daemon(env, machine_id="swapped")
        ws, nonce = await challenged(env, d)
        env.relay.store.revoke(pc_id)
        env.relay.store.rotate_key()
        r = await env.enroll(machine_id="swapped", pubkey=pub_b64(new_key()))
        assert r.status_code == 200 and r.json()["pc_id"] == pc_id
        assert await answer(ws, d, nonce) == {"t": "reject", "reason": "auth"}
        assert await ws.close_code() == 4401
        assert env.relay.registry.all() == []
        ws.close()
    run(go())


def test_the_watchdog_disconnects_a_removed_pc_and_ends_its_session(env_factory):
    env = env_factory(settings=SETTINGS)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        await open_session(env, pc_id)
        env.relay.store.revoke(pc_id)  # the row alone: nobody kicks it
        await asyncio.wait_for(d.closed.wait(), 20)
        assert d.close_code == 4403 and {"t": "reject", "reason": "revoked"} in d.received
        await until(lambda: env.relay.registry.all() == [] and not env.relay.sessions.live_for_pc(pc_id))
    run(go())


def test_a_removed_pc_that_takes_nothing_does_not_hold_up_the_watchdog(env_factory, monkeypatch):
    monkeypatch.setattr(tunnel_mod, "PUSH_OFF_ABORT_S", 60.0)  # nothing rescues the watchdog if it waits for this PC
    env = env_factory(settings={**SETTINGS, "heartbeat_s": 30.0, "dead_after_s": 90.0, "idle_s": 2.0})
    hung, release = threading.Event(), threading.Event()

    async def never_sent(data):
        hung.set()
        while not release.is_set():
            await asyncio.sleep(0.02)

    async def go():
        stuck, stuck_id = await new_daemon(env)
        other, other_id = await new_daemon(env)
        third, third_id = await new_daemon(env)
        for d in (stuck, other, third):
            await d.connect()
        env.relay.registry.get(stuck_id).ws.send_text = never_sent
        try:
            env.relay.store.revoke(stuck_id)
            await until(hung.is_set)
            env.relay.store.revoke(other_id)
            await asyncio.wait_for(other.closed.wait(), 20)
            assert other.close_code == 4403
            await open_session(env, third_id)
            await until(lambda: not env.relay.sessions.live_for_pc(third_id))  # idle_s, ended by the same watchdog
            assert not stuck.closed.is_set()
        finally:
            release.set()
        await third.close()
        await stuck.close()
    run(go())


def test_a_removed_pc_that_takes_nothing_is_disconnected_all_the_same(env_factory, monkeypatch):
    monkeypatch.setattr(tunnel_mod, "PUSH_OFF_ABORT_S", 0.3)
    env = env_factory(settings={**SETTINGS, "heartbeat_s": 30.0, "dead_after_s": 90.0})
    release = threading.Event()

    async def never_sent(data):
        while not release.is_set():
            await asyncio.sleep(0.02)

    async def go():
        d, pc_id = await new_daemon(env)
        ws = await RawWs.open(env.port, "/tunnel")
        await ws.send_json(hello_of(d))
        await prove(ws, d)
        env.relay.registry.get(pc_id).ws.send_text = never_sent
        try:
            env.relay.store.revoke(pc_id)
            await ws.gone(10)
            await until(lambda: env.relay.registry.all() == [])
        finally:
            release.set()
            ws.close()
    run(go())


def test_a_message_of_a_removed_pc_still_connected_is_refused_and_not_stored(env_factory):
    env = env_factory(settings={"watchdog_s": 60.0})  # it stays connected

    async def go():
        d, pc_id = await rdaemon(env)
        env.relay.store.revoke(pc_id)
        ack = await msg(d)
        assert ack["ok"] is False and ack["error"] == "unavailable"
        assert env.relay.requests.store.open_requests(pc_id) == []
        await d.close()
    run(go())


def test_removal_closes_a_message_that_arrived_while_the_requests_were_being_closed(env_factory, monkeypatch):
    env = env_factory()
    closed: list[int] = []

    async def go():
        d, pc_id = await rdaemon(env)
        tunnel = env.relay.registry.get(pc_id)
        close_pc = env.relay.requests.close_pc

        async def with_a_late_message(*args, **kwargs):
            n = await close_pc(*args, **kwargs)
            closed.append(n)
            if len(closed) == 1:
                await env.relay.requests.on_request_msg(tunnel, {
                    "t": "request_msg", "cmid": str(uuid.uuid4()), "user": {"sid": SID, "login": LOGIN}, "full_name": NAME,
                    "text": "one more thing", "at": "2026-01-01T00:00:00Z"})
            return n
        monkeypatch.setattr(env.relay.requests, "close_pc", with_a_late_message)
        r = await env.tool("support_pc_remove", {"pc": pc_id})
        assert not r["isError"], r["text"]
        assert closed == [0, 1]
        assert env.relay.requests.store.open_requests(pc_id) == []
        await d.close()
    run(go())
