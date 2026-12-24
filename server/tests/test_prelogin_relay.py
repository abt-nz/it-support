# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Limits before login on the real relay: `/tunnel` and `/viewer/ws` (PROTOCOL.md)."""
from __future__ import annotations

import asyncio
import logging

import httpx
import pytest
import uvicorn
import websockets
from websockets.exceptions import InvalidStatus

from conftest import Env, new_daemon, run
from it_support import loginslots, wsguard
from it_support import tunnel as tunnel_mod
from it_support.app import Limiter
from it_support.cli import relay_server
from it_support.clientip import rate_key
from it_support.config import parse_networks
from it_support.loginslots import LoginSlots
from test_prelogin_raw import (BINARY, CLOSE, CONT, PING, TEXT, RawWs, fragments, frame, header, hello_of, padded_json,
                               prove, until)
from test_viewer import Viewer, attach, open_session, ticket_of
from test_viewer_link_reuse import attach as attach_link, first_open

KIB, MIB = 1024, 1024 * 1024
HELLO_MAX = 256 * KIB
PROXIED = {"trusted_proxies": parse_networks("127.0.0.1/32")}


@pytest.fixture()
def relay(env_factory):
    """A relay whose own time limits stay out of the way of connections a test holds open."""
    def make(**settings):
        return env_factory(settings={"hello_timeout_s": 15.0, "proof_timeout_s": 5.0, "heartbeat_s": 30.0, "dead_after_s": 90.0,
                                     "consent_timeout_s": 30.0, "idle_s": 600.0, **settings})
    return make


@pytest.fixture()
def server_log(caplog):
    """Call after the relay is up: uvicorn's records do not reach the root logger, so attach to its logger too."""
    lg = logging.getLogger("uvicorn")
    added: list[logging.Handler] = []

    def watch() -> None:
        added.append(caplog.handler)
        lg.addHandler(added[-1])
    yield watch
    for handler in added:
        lg.removeHandler(handler)


async def tunnel_refusal(ws: RawWs) -> tuple[str, int | None]:
    msg = await ws.next_json()
    assert msg["t"] == "reject", msg
    return msg["reason"], await ws.close_code()


async def viewer_refusal(ws: RawWs) -> tuple[str, int | None]:
    msg = await ws.next_json()
    assert msg["t"] == "error", msg
    return msg["reason"], await ws.close_code()


async def hold(env, path: str, count: int, xff=None) -> list[RawWs]:
    """`count` connections that have sent nothing yet, oldest first."""
    return [await RawWs.open(env.port, path, xff(i) if xff else None) for i in range(count)]


def close_all(conns) -> None:
    for c in conns:
        c.close()


# ------------------------------------------------------------------ the harness

def test_the_test_relay_runs_the_shared_configuration(env):
    c = env.server.config
    assert c.ws is wsguard.RelayWebSocketProtocol and c.ws_max_size == 64 * KIB and c.ws_per_message_deflate is False
    assert env.relay.tunnel_slots.drop_after_s == loginslots.TUNNEL_LOGIN_DROP_AFTER_S
    assert env.relay.viewer_slots.drop_after_s == loginslots.VIEWER_LOGIN_DROP_AFTER_S


# ------------------------------------------------------------------ the largest hello, and messages after login

def _large_hello(d) -> bytes:
    """200 win_users with 256-rune logins of 4 bytes each, filled up to exactly 256 KiB."""
    users = [{"win_session": i + 1, "sid": f"S-1-5-21-1004336348-1177238915-682003330-{1000 + i}", "login": "\U0001d54f" * 256,
              "state": "active", "console": i == 0} for i in range(200)]
    return padded_json(hello_of(d, features=d.features + ["target_user"], win_users=users), HELLO_MAX)


def test_a_hello_of_256_kib_in_4_kib_fragments_logs_in(relay):
    env = relay()

    async def go():
        d, pc_id = await new_daemon(env)
        ws = await RawWs.open(env.port, "/tunnel")
        parts = fragments(_large_hello(d), 4096)
        assert len(parts) == 64
        for i, part in enumerate(parts):
            await ws.write(part)
            if i in (5, 30, 60):
                await ws.write(frame(PING, b"p"))
        await prove(ws, d)
        assert env.relay.registry.get(pc_id) is not None and len(env.relay.tunnel_slots) == 0
        ws.close()
    run(go())


@pytest.mark.parametrize("fragmented", [False, True], ids=["one_frame", "fragments"])
def test_a_hello_over_256_kib_closes_with_1009(relay, fragmented):
    env = relay()

    async def go():
        ws = await RawWs.open(env.port, "/tunnel")
        if fragmented:
            await ws.write(b"".join(frame(TEXT if i == 0 else CONT, b"x" * 4096, fin=False) for i in range(64)))
            await ws.write(header(CONT, 1))
        else:
            await ws.write(header(TEXT, HELLO_MAX + 1))
        assert await ws.close_code() == 1009
        ws.close()
        await until(lambda: len(env.relay.tunnel_slots) == 0)
    run(go())


def test_the_tunnel_takes_large_frames_after_login(relay, monkeypatch):
    env = relay()
    got: list[dict] = []
    real = tunnel_mod._on_json

    async def spy(relay_, t, m):
        got.append(m)
        await real(relay_, t, m)
    monkeypatch.setattr(tunnel_mod, "_on_json", spy)

    async def go():
        d, pc_id = await new_daemon(env)
        ws = await RawWs.open(env.port, "/tunnel")
        await ws.send_json(hello_of(d))
        await prove(ws, d)
        tunnel = env.relay.registry.get(pc_id)
        for _ in range(300):  # more frames than the login budget
            await ws.write(frame(PING))
        before = tunnel.last_pong
        # the connection takes a large frame; with no request pending the relay drops the message and keeps the tunnel
        await ws.write(frame(TEXT, padded_json({"t": "pong", "n": "large"}, 3 * MIB)))
        await ws.send_json({"t": "pong", "n": "small"})
        await until(lambda: any(m.get("n") == "small" for m in got))
        assert [m["n"] for m in got if "n" in m] == ["small"] and tunnel.last_pong > before
        assert env.relay.registry.get(pc_id) is tunnel
        await ws.write(header(TEXT, 16 * MIB + 1))
        assert await ws.close_code() == 1009
        ws.close()
    run(go())


def test_the_viewer_takes_large_messages_once_attached_and_is_not_counted(relay):
    env = relay()

    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))  # first open
        await v.wait(lambda: v.of("attached"))
        assert len(env.relay.viewer_slots) == 0
        a = v.of("attached")[0]

        async def send_large(viewer, fill):
            await viewer.send({"t": "clip_send", "text": fill * MIB})
            await d.wait_for(lambda: d.clipboard == fill * MIB, 15)

        await send_large(v, "a")
        by_link = await attach_link(env, ticket_of(data), a["link_secret"])  # the place is still active
        await by_link.wait(lambda: by_link.of("attached"))
        assert len(env.relay.viewer_slots) == 0
        await send_large(by_link, "b")
        resumed = Viewer(await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None))
        await resumed.send({"t": "resume", "resume_token": a["resume_token"]})
        await resumed.wait(lambda: resumed.of("attached"))
        assert len(env.relay.viewer_slots) == 0
        await send_large(resumed, "c")
        await resumed.ws.close()
        await by_link.ws.close()
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ the viewer before it is attached

async def parked(env) -> tuple:
    """A viewer in `link_ended`: (its socket, the fake PC)."""
    d, pc_id, data = await open_session(env)
    v, secret = await first_open(env, data)
    await v.ws.close()
    await d.end_session("client_abort")  # ended on the PC side: the viewer link stays
    await until(lambda: env.relay.sessions.get(data["session_id"]).state == "ended")
    ws = await RawWs.open(env.port, "/viewer/ws")
    await ws.send_json({"t": "attach", "ticket": ticket_of(data), "link_secret": secret})
    assert (await ws.next_json())["t"] == "link_ended"
    return ws, d


async def consent_waiting(env) -> tuple:
    """A viewer of an AI session's link while the PC user is asked about its own place: (socket, fake PC, answer event)."""
    d, pc_id = await new_daemon(env)
    await d.connect()
    asked, answer = asyncio.Event(), asyncio.Event()
    real = d._session_join

    async def held(m):
        asked.set()
        await answer.wait()
        await real(m)
    d._session_join = held
    r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "limits", "kind": "ai"})
    assert not r["isError"], r["text"]
    ws = await RawWs.open(env.port, "/viewer/ws")
    await ws.send_json({"t": "attach", "ticket": ticket_of(r["data"])})
    await asyncio.wait_for(asked.wait(), 10)
    return ws, d, answer


def test_a_parked_viewer_keeps_the_64_kib_limit(relay):
    env = relay()

    async def go():
        ws, d = await parked(env)
        assert len(env.relay.viewer_slots) == 0
        await ws.write(frame(TEXT, padded_json({"t": "noop"}, 64 * KIB)))  # allowed, and ignored
        await ws.write(frame(TEXT, b"[" * 30_000))  # not a message: ignored too
        await ws.write(b"".join(frame(PING) for _ in range(300)))  # no login budget any more
        await ws.send_json({"t": "reopen"})
        assert (await ws.next_json())["t"] == "reopening"
        await ws.json_of("attached")
        ws.close()
        ws2, d2 = await parked(env)
        await ws2.write(header(TEXT, 64 * KIB + 1))
        assert await ws2.close_code() == 1009
        ws2.close()
        await d.close()
        await d2.close()
    run(go())


def test_a_consent_waiting_viewer_keeps_the_64_kib_limit(relay):
    env = relay()

    async def go():
        ws, d, answer = await consent_waiting(env)
        assert len(env.relay.viewer_slots) == 0
        await ws.write(frame(TEXT, padded_json({"t": "noop"}, 64 * KIB)))
        answer.set()
        await ws.json_of("attached")
        ws.close()
        ws2, d2, answer2 = await consent_waiting(env)
        await ws2.write(header(TEXT, 64 * KIB + 1))
        assert await ws2.close_code() == 1009
        answer2.set()
        ws2.close()
        await d.close()
        await d2.close()
    run(go())


def test_accepted_viewers_leave_the_deadline_and_the_waiting_count(relay, monkeypatch):
    env = relay()

    async def go():
        monkeypatch.setattr(wsguard, "PRELOGIN_DEADLINE_S", 1.5)
        env.relay.viewer_slots = LoginSlots(1, drop_after_s=300)
        parked_ws, d = await parked(env)
        waiting_ws, d2, answer = await consent_waiting(env)
        assert len(env.relay.viewer_slots) == 0
        later = await RawWs.open(env.port, "/viewer/ws")  # the one slot is free; its end marks that the deadline has passed
        assert len(env.relay.viewer_slots) == 1
        assert CLOSE not in [op for op, _ in await later.gone(8)]
        await parked_ws.send_json({"t": "reopen"})
        assert (await parked_ws.next_json())["t"] == "reopening"
        answer.set()
        await waiting_ws.json_of("attached")
        close_all([parked_ws, waiting_ws, later])
        await d.close()
        await d2.close()
    run(go())


def test_the_first_message_of_a_viewer_over_64_kib_closes_with_1009(relay):
    env = relay()

    async def go():
        ws = await RawWs.open(env.port, "/viewer/ws")
        await ws.write(header(TEXT, 64 * KIB + 1))
        assert await ws.close_code() == 1009
        ws.close()
        await until(lambda: len(env.relay.viewer_slots) == 0)
        ok = await RawWs.open(env.port, "/viewer/ws")
        await ok.write(frame(TEXT, padded_json({"t": "attach", "ticket": "no"}, 64 * KIB)))
        assert await viewer_refusal(ok) == ("bad_ticket", 4401)
        ok.close()
    run(go())


def test_a_close_for_size_is_logged(relay, caplog):
    caplog.set_level(logging.INFO, logger="support")
    env = relay()

    async def go():
        for path, size in (("/tunnel", HELLO_MAX + 1), ("/viewer/ws", 64 * KIB + 1)):
            ws = await RawWs.open(env.port, path)
            await ws.write(header(TEXT, size))
            assert await ws.close_code() == 1009
            ws.close()
        await until(lambda: len([r for r in caplog.records if r.name == "support" and "1009" in r.getMessage()]) >= 2)
    run(go())
    got = [r.getMessage() for r in caplog.records if r.name == "support" and "1009" in r.getMessage()]
    assert len(got) == 2
    assert any("tunnel ip=" in m and str(HELLO_MAX) in m for m in got) and any("viewer ip=" in m and str(64 * KIB) in m for m in got)


# ------------------------------------------------------------------ the connection budget on the wire

SHAPES = {
    "tiny_fragments": frame(TEXT, fin=False) + frame(CONT, fin=False) * 300,
    "empty_messages": frame(TEXT) * 300,
    "pings_not_read": frame(PING, b"p" * 100) * 600,
}


@pytest.mark.parametrize("path", ["/tunnel", "/viewer/ws"])
@pytest.mark.parametrize("shape", SHAPES)
def test_over_the_budget_the_connection_ends_and_its_slot_is_free(relay, shape, path):
    env = relay()

    async def go():
        slots = env.relay.tunnel_slots if path == "/tunnel" else env.relay.viewer_slots
        ws = await RawWs.open(env.port, path)
        await ws.write(SHAPES[shape])
        await until(lambda: len(slots) == 0, 8)  # well before the time limits of the routes and the deadline
        await ws.gone(8)
        ws.close()
    run(go())


@pytest.mark.parametrize("pings, welcomed", [(254, True), (255, False)])
def test_the_budget_covers_the_whole_login(relay, pings, welcomed):
    env = relay()

    async def go():
        d, pc_id = await new_daemon(env)
        ws = await RawWs.open(env.port, "/tunnel")
        await ws.write(frame(PING) * pings)
        await ws.send_json(hello_of(d))
        if welcomed:
            await prove(ws, d)  # hello and proof are frames 255 and 256
            assert env.relay.registry.get(pc_id) is not None
        else:
            with pytest.raises(AssertionError, match="connection ended"):
                await prove(ws, d)  # the proof is frame 257
            assert env.relay.registry.get(pc_id) is None
        ws.close()
        await until(lambda: len(env.relay.tunnel_slots) == 0)
    run(go())


# ------------------------------------------------------------------ freed slots

@pytest.mark.parametrize("path", ["/tunnel", "/viewer/ws"])
def test_the_slot_of_a_peer_that_does_not_read_is_free_after_the_deadline(relay, monkeypatch, path):
    env = relay()

    async def go():
        monkeypatch.setattr(wsguard, "PRELOGIN_DEADLINE_S", 1.0)
        slots = env.relay.tunnel_slots if path == "/tunnel" else env.relay.viewer_slots
        ws = await RawWs.open(env.port, path)
        assert len(slots) == 1
        await ws.write(frame(PING, b"p" * 100) * 100)  # within the budget; nothing is read back
        await until(lambda: len(slots) == 0, 8)
        ws.close()
    run(go())


@pytest.mark.parametrize("path, first", [("/tunnel", {"t": "no"}), ("/viewer/ws", {"t": "no"})])
def test_the_slot_of_a_peer_that_does_not_answer_the_close_is_freed(relay, monkeypatch, path, first):
    env = relay()

    async def go():
        monkeypatch.setattr(wsguard, "PRELOGIN_CLOSE_S", 0.3)
        slots = env.relay.tunnel_slots if path == "/tunnel" else env.relay.viewer_slots
        ws = await RawWs.open(env.port, path)
        await ws.send_json(first)
        await until(lambda: len(slots) == 0, 6)  # uvicorn alone waits 10 s
        ws.close()
    run(go())


def test_every_tunnel_refusal_frees_its_slot(relay):
    env = relay(max_tunnels=1, hello_timeout_s=1.5, proof_timeout_s=1.5)

    async def refused(reason: str, *messages) -> None:
        ws = await RawWs.open(env.port, "/tunnel")
        for msg in messages:
            if msg is None:
                assert (await ws.next_json())["t"] == "challenge"
            else:
                await ws.send_json(msg)
        assert (await tunnel_refusal(ws))[0] == reason
        ws.close()
        await until(lambda: len(env.relay.tunnel_slots) == 0)

    async def go():
        up, _ = await new_daemon(env)
        await up.connect()
        assert len(env.relay.tunnel_slots) == 0
        d, _ = await new_daemon(env)
        gone, gone_id = await new_daemon(env)
        r = await env.tool("support_pc_remove", {"pc": gone_id})
        assert not r["isError"], r["text"]
        bad_proof = {"t": "proof", "sig": "AAAA"}
        await refused("bad_hello", {"t": "no"})
        await refused("bad_proto", hello_of(d, proto=2))
        await refused("unknown_pc", hello_of(d, pc_id="pc_" + "a" * 26))
        await refused("auth", hello_of(d), None, bad_proof)
        await refused("bad_hello")  # no hello in time
        await refused("auth", hello_of(d), None)  # no proof in time
        for daemon, reason in ((gone, "revoked"), (d, "capacity")):
            ws = await RawWs.open(env.port, "/tunnel")
            await ws.send_json(hello_of(daemon))
            with pytest.raises(AssertionError, match=reason):
                await prove(ws, daemon)
            ws.close()
            await until(lambda: len(env.relay.tunnel_slots) == 0)
        env.relay.handshake_limiter = Limiter(0, 60)
        ws = await RawWs.open(env.port, "/tunnel")
        assert await tunnel_refusal(ws) == ("busy", 1013)
        assert len(env.relay.tunnel_slots) == 0  # refused by the rate limit: no slot held, even while the socket is open
        ws.close()
        await up.close()
    run(go())


def test_every_viewer_refusal_frees_its_slot(relay):
    env = relay()

    async def go():
        d, pc_id, data = await open_session(env)
        v, _secret = await first_open(env, data)
        for first, reason in (({"t": "attach", "ticket": "no"}, "bad_ticket"), ({"t": "resume", "resume_token": "no"}, "bad_ticket"),
                              ({"t": "attach", "ticket": ticket_of(data)}, "link_secret_required"), ({"t": "no"}, "bad_ticket")):
            ws = await RawWs.open(env.port, "/viewer/ws")
            await ws.send_json(first)
            assert await viewer_refusal(ws) == (reason, 4401), first
            ws.close()
            await until(lambda: len(env.relay.viewer_slots) == 0)
        env.relay.viewer_limiter = Limiter(0, 60)
        ws = await RawWs.open(env.port, "/viewer/ws")
        assert await viewer_refusal(ws) == ("rate_limited", 1013)
        assert len(env.relay.viewer_slots) == 0
        ws.close()
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ caps

def test_the_twenty_first_login_from_one_address_is_busy_and_is_not_counted_per_minute(relay):
    env = relay(handshake_per_min=21)

    async def go():
        d, pc_id = await new_daemon(env)
        counted = []
        real = env.relay.handshake_limiter.allow
        env.relay.handshake_limiter.allow = lambda key: counted.append(key) or real(key)
        held = await hold(env, "/tunnel", 20)
        assert len(env.relay.tunnel_slots) == 20 and env.relay.tunnel_slots.count("127.0.0.1") == 20
        assert counted == ["127.0.0.1"] * 20
        for _ in range(6):
            ws = await RawWs.open(env.port, "/tunnel")
            assert await tunnel_refusal(ws) == ("busy", 1013)
            ws.close()
        assert len(counted) == 20  # the cap is judged before the per-minute limiter
        held[0].close()
        await until(lambda: len(env.relay.tunnel_slots) == 19)
        await d.connect()  # the 21st of 21 per minute
        assert len(counted) == 21
        ws = await RawWs.open(env.port, "/tunnel")
        assert await tunnel_refusal(ws) == ("busy", 1013)  # now the per-minute limit
        ws.close()
        close_all(held)
        await d.close()
    run(go())


def test_the_total_of_tunnel_logins_is_max_preauth(relay):
    env = relay(max_preauth=3, **PROXIED)

    async def go():
        held = await hold(env, "/tunnel", 3, xff=lambda i: f"192.0.2.{i + 1}")
        assert len(env.relay.tunnel_slots) == 3
        ws = await RawWs.open(env.port, "/tunnel", "192.0.2.200")
        assert await tunnel_refusal(ws) == ("busy", 1013)
        close_all(held + [ws])
        await until(lambda: len(env.relay.tunnel_slots) == 0)
    run(go())


def test_a_newcomer_replaces_only_a_tunnel_login_older_than_the_age(relay):
    env = relay()

    async def go():
        d, pc_id = await new_daemon(env)
        held = await hold(env, "/tunnel", 20)
        env.relay.tunnel_slots.drop_after_s = 0.0
        await d.connect()
        assert CLOSE not in [op for op, _ in await held[0].gone()]
        await until(lambda: len(env.relay.tunnel_slots) == 19)  # exactly the oldest
        held += await hold(env, "/tunnel", 1)
        env.relay.tunnel_slots.drop_after_s = 300.0
        ws = await RawWs.open(env.port, "/tunnel")
        assert await tunnel_refusal(ws) == ("busy", 1013)
        assert len(env.relay.tunnel_slots) == 20
        for c in (held[1], held[-1]):  # still waited for
            await c.send_json({"t": "no"})
            assert await tunnel_refusal(c) == ("bad_hello", 4401)
        close_all(held + [ws])
        await d.close()
    run(go())


def test_waiting_viewers_are_capped_and_attaching_makes_room(relay):
    env = relay()

    async def go():
        d, pc_id, data = await open_session(env)
        env.relay.viewer_slots = LoginSlots(2, drop_after_s=300)
        held = await hold(env, "/viewer/ws", 2)
        ws = await RawWs.open(env.port, "/viewer/ws")
        assert await viewer_refusal(ws) == ("rate_limited", 1013)
        ws.close()
        await held[1].send_json({"t": "attach", "ticket": ticket_of(data)})
        await held[1].json_of("attached")
        assert len(env.relay.viewer_slots) == 1
        held += await hold(env, "/viewer/ws", 1)
        assert len(env.relay.viewer_slots) == 2
        env.relay.viewer_slots.drop_after_s = 0.0
        held += await hold(env, "/viewer/ws", 1)  # admitted: the oldest waiting one makes room
        assert CLOSE not in [op for op, _ in await held[0].gone()]
        assert len(env.relay.viewer_slots) == 2
        close_all(held)
        await d.close()
    run(go())


def test_two_hundred_viewers_may_wait(relay):
    env = relay(**PROXIED)

    async def go():
        env.relay.viewer_slots.drop_after_s = 300.0
        held: list[RawWs] = []
        for start in range(0, 200, 20):  # in batches: the first message is due within 10 s
            held += await asyncio.gather(*(RawWs.open(env.port, "/viewer/ws", f"198.51.100.{i + 1}") for i in range(start, start + 20)))
        assert len(env.relay.viewer_slots) == 200
        ws = await RawWs.open(env.port, "/viewer/ws", "203.0.113.1")
        assert await viewer_refusal(ws) == ("rate_limited", 1013)
        ws.close()
        held[0].close()
        await until(lambda: len(env.relay.viewer_slots) == 199)
        held += await hold(env, "/viewer/ws", 1, xff=lambda i: "203.0.113.2")
        assert len(env.relay.viewer_slots) == 200
        close_all(held)
        await until(lambda: len(env.relay.viewer_slots) == 0)
    run(go())


@pytest.mark.parametrize("path", ["/tunnel", "/viewer/ws"])
def test_over_the_per_minute_limit_no_old_login_is_dropped(relay, path):
    env = relay()

    async def go():
        if path == "/tunnel":
            env.relay.tunnel_slots.drop_after_s = 0.0
            held = await hold(env, path, 20)  # the most of one address
            env.relay.handshake_limiter = Limiter(0, 60)
            slots, refusal, answer = env.relay.tunnel_slots, tunnel_refusal, ("busy", 1013)
        else:
            env.relay.viewer_slots = LoginSlots(2, drop_after_s=0.0)
            held = await hold(env, path, 2)
            env.relay.viewer_limiter = Limiter(0, 60)
            slots, refusal, answer = env.relay.viewer_slots, viewer_refusal, ("rate_limited", 1013)
        count = len(held)
        ws = await RawWs.open(env.port, path)
        assert await refusal(ws) == answer
        ws.close()
        assert len(slots) == count
        await held[0].send_json({"t": "no"})  # the oldest is still waited for
        assert await refusal(held[0]) == (("bad_hello", 4401) if path == "/tunnel" else ("bad_ticket", 4401))
        close_all(held)
        await until(lambda: len(slots) == 0)
    run(go())


# ------------------------------------------------------------------ malformed first input

MALFORMED = {
    "binary": frame(BINARY, b'{"t":"hello"}'),
    "not_utf8": frame(TEXT, b"\xff\xfe\x00"),
    "deeply_nested": frame(TEXT, b"[" * 30_000),
    "a_list": frame(TEXT, b"[]"),
    "a_number": frame(TEXT, b"1"),
    "not_json": frame(TEXT, b"{"),
}


@pytest.mark.parametrize("kind", MALFORMED)
def test_a_malformed_first_message_gets_the_normal_refusal(relay, server_log, caplog, kind):
    env = relay()
    server_log()

    async def go():
        ws = await RawWs.open(env.port, "/tunnel")
        await ws.write(MALFORMED[kind])
        assert await tunnel_refusal(ws) == ("bad_hello", 4401)
        ws.close()
        v = await RawWs.open(env.port, "/viewer/ws")
        await v.write(MALFORMED[kind])
        assert await viewer_refusal(v) == ("bad_attach", 4401)
        v.close()
        d, _ = await new_daemon(env)  # and as the proof
        p = await RawWs.open(env.port, "/tunnel")
        await p.send_json(hello_of(d))
        assert (await p.next_json())["t"] == "challenge"
        await p.write(MALFORMED[kind])
        assert await tunnel_refusal(p) == ("auth", 4401)
        p.close()
        await until(lambda: len(env.relay.tunnel_slots) == 0 and len(env.relay.viewer_slots) == 0)
    run(go())
    assert not [r for r in caplog.records if r.exc_info]


@pytest.mark.parametrize("field", ["hostname", "user"])
def test_a_hello_string_that_is_not_utf8_is_a_bad_hello(relay, server_log, caplog, field):
    env = relay()
    server_log()

    async def go():
        d, pc_id = await new_daemon(env)
        ws = await RawWs.open(env.port, "/tunnel")
        bad = "a\ud800"
        await ws.send_json(hello_of(d, **{field: {"name": bad} if field == "user" else bad}))
        assert await tunnel_refusal(ws) == ("bad_hello", 4401)
        assert env.relay.registry.get(pc_id) is None
        ws.close()
    run(go())
    assert not [r for r in caplog.records if r.exc_info]


# ------------------------------------------------------------------ rate keys: an IPv6 /64 is one address

def _net(n: int) -> tuple[str, str, str, str]:
    """Three addresses of one /64 and one of its neighbour."""
    return f"2001:db8:{n}:1::1", f"2001:db8:{n}:1:aaaa::2", f"2001:db8:{n}:1:ffff:ffff:ffff:3", f"2001:db8:{n}:2::1"


async def _tunnel_answer(env, xff: str) -> str:
    ws = await RawWs.open(env.port, "/tunnel", xff)
    await ws.send_json({"t": "no"})
    reason, _ = await tunnel_refusal(ws)
    ws.close()
    await until(lambda: len(env.relay.tunnel_slots) == 0)
    return reason


async def _viewer_answer(env, xff: str) -> str:
    ws = await RawWs.open(env.port, "/viewer/ws", xff)
    await ws.send_json({"t": "attach", "ticket": "no"})
    reason, _ = await viewer_refusal(ws)
    ws.close()
    return reason


def test_the_tunnel_cap_counts_a_64_as_one_address(relay):
    env = relay(**PROXIED)

    async def go():
        a1, a2, a3, b = _net(1)
        env.relay.tunnel_slots = LoginSlots(200, per_key=2, drop_after_s=300)
        held = [await RawWs.open(env.port, "/tunnel", x) for x in (a1, a2)]
        assert env.relay.tunnel_slots.count(rate_key(a1)) == 2
        ws = await RawWs.open(env.port, "/tunnel", a3)
        assert await tunnel_refusal(ws) == ("busy", 1013)
        other = await RawWs.open(env.port, "/tunnel", b)
        assert len(env.relay.tunnel_slots) == 3 and env.relay.tunnel_slots.count(rate_key(b)) == 1
        close_all(held + [ws, other])
    run(go())


def test_the_tunnel_and_viewer_limiters_count_a_64_as_one_address(relay):
    env = relay(**PROXIED)

    async def go():
        env.relay.handshake_limiter = Limiter(2, 60)
        env.relay.viewer_limiter = Limiter(2, 60)
        a1, a2, a3, b = _net(2)
        assert [await _tunnel_answer(env, x) for x in (a1, a2, a3, b)] == ["bad_hello", "bad_hello", "busy", "bad_hello"]
        assert [await _viewer_answer(env, x) for x in (a1, a2, a3, b)] == ["bad_ticket", "bad_ticket", "rate_limited", "bad_ticket"]
    run(go())


def test_the_enrollment_limits_count_a_64_as_one_address(relay):
    env = relay(enroll_per_min=2, **PROXIED)

    async def go():
        a1, a2, a3, b = _net(3)
        async with httpx.AsyncClient(base_url=env.base, timeout=10) as c:
            got = [(await c.post("/enroll", content=b"x", headers={"X-Forwarded-For": x})).status_code for x in (a1, a2, a3, b)]
        assert got == [400, 400, 429, 400]
    run(go())


@pytest.mark.parametrize("how", ["install_key", "quick_ticket", "quick_download"])
def test_wrong_keys_count_against_the_64(relay, how):
    env = relay(enroll_per_min=100, enroll_bad_key_per_10min=2, **PROXIED)

    async def go():
        a1, a2, a3, b = _net(4)
        async with httpx.AsyncClient(base_url=env.base, timeout=10) as c:
            async def one(x):
                h = {"X-Forwarded-For": x}
                if how == "quick_download":
                    return (await c.get("/dist/quick?k=no", headers=h)).status_code
                body = ({"install_key": "no"} if how == "install_key"
                        else {"quick_ticket": "no", "hostname": "h", "daemon_pubkey": "A" * 43 + "="})
                return (await c.post("/enroll", json=body, headers=h)).status_code
            assert [await one(x) for x in (a1, a2, a3, b)] == [403, 403, 429, 403]
    run(go())


# ------------------------------------------------------------------ another server, and the start

def test_a_server_without_the_shared_configuration_serves_no_websocket(tmp_path, caplog):
    env = Env(tmp_path / "plain")
    env.server = relay_server(uvicorn.Config(env.app, log_level="warning", proxy_headers=False))
    env.start()
    caplog.set_level(logging.ERROR, logger="support")

    async def go():
        async with httpx.AsyncClient(timeout=10) as c:
            assert (await c.get(f"{env.base}/healthz")).status_code == 200
        for path in ("/tunnel", "/viewer/ws", "/tunnel", "/viewer/ws"):
            with pytest.raises(InvalidStatus) as ex:
                async with websockets.connect(env.ws_base + path):
                    pass
            assert ex.value.response.status_code == 403, path
    try:
        run(go())
    finally:
        env.stop()
    got = [r for r in caplog.records if r.name == "support" and r.levelno >= logging.ERROR and "it-support serve" in r.getMessage()]
    assert len(got) == 1


def test_a_warning_at_start_when_the_two_timeouts_reach_the_deadline(env_factory, caplog):
    caplog.set_level(logging.WARNING, logger="support")

    def warnings(hello: float, proof: float) -> int:
        caplog.clear()
        env_factory(settings={"hello_timeout_s": hello, "proof_timeout_s": proof})
        return len([r for r in caplog.records if r.name == "support" and r.levelno == logging.WARNING])

    below = warnings(24.0, 5.0)
    assert warnings(25.0, 5.0) == below + 1
