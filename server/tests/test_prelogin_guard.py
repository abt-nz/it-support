# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Limits before login, per connection (wsguard.py): message size, byte and frame budget, deadline, the raises after
login, and the check at start that the installed libraries honour them. No sockets and no server."""
from __future__ import annotations

import asyncio
import logging

import pytest
import uvicorn
from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol

from conftest import run
from it_support import cli, wsguard
from it_support.loginslots import LoginSlots
from test_prelogin_raw import (BINARY, CLOSE, CONT, PING, TEXT, Link, fragments, frame, header, linked, upgrade_request)

KIB, MIB = 1024, 1024 * 1024
LABEL = "tunnel ip='192.0.2.7'"


def lines(caplog, needle: str) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "support" and needle in r.getMessage()]


def test_limit_values():
    assert wsguard.PRELOGIN_MAX_MESSAGE == 64 * KIB and wsguard.LOGGED_IN_MAX_MESSAGE == 16 * MIB
    assert wsguard.PRELOGIN_SPARE_BYTES == 16 * KIB and wsguard.PRELOGIN_MAX_FRAMES == 256
    assert wsguard.PRELOGIN_DEADLINE_S == 30 and wsguard.PRELOGIN_MAX_REQUEST == 64 * KIB
    assert 0 < wsguard.PRELOGIN_CLOSE_S < 10
    assert wsguard.LOGGED_IN_CLOSE_S == 5 and wsguard.MAX_FRAGMENTS == 16 * KIB
    assert wsguard.UNSENT_PONG_BYTES == 16 * KIB and wsguard._SLICE == 4096
    assert wsguard.PING_INTERVAL_S == 20 and wsguard.PING_TIMEOUT_S == 20
    opts = wsguard.ws_options()
    assert opts == {"ws": wsguard.RelayWebSocketProtocol, "ws_max_size": 64 * KIB, "ws_per_message_deflate": False,
                    "ws_ping_interval": 20, "ws_ping_timeout": 20}
    assert issubclass(wsguard.RelayWebSocketProtocol, WebSocketsSansIOProtocol)


# ------------------------------------------------------------------ message size

def test_a_message_of_the_limit_arrives():
    async def go():
        async with linked() as link:
            assert link.guard.unfinished and link.guard.alive and link.guard.message_limit == 64 * KIB
            link.feed(frame(TEXT, b"a" * (64 * KIB)))
            assert (await link.message())["text"] == "a" * (64 * KIB)
            assert link.close_code() is None and link.transport.aborts == 0
    run(go())


def test_one_byte_more_closes_with_1009_on_the_header_alone(caplog):
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        async with linked() as link:
            link.guard.label = LABEL
            link.feed(header(TEXT, 64 * KIB + 1))
            assert link.close_code() == 1009
    run(go())
    got = lines(caplog, "1009")
    assert len(got) == 1 and LABEL in got[0] and str(64 * KIB) in got[0]


def test_a_connection_without_a_label_logs_nothing(caplog):
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        async with linked() as link:
            link.feed(header(TEXT, 64 * KIB + 1))
            assert link.close_code() == 1009
    run(go())
    assert not [r for r in caplog.records if r.name == "support"]


def test_a_raised_limit_admits_a_large_message_in_fragments_with_control_frames():
    async def go():
        async with linked() as link:
            link.guard.raise_limit(256 * KIB)
            assert link.guard.message_limit == 256 * KIB
            parts = fragments(b"h" * (256 * KIB), 4096)
            for i, part in enumerate(parts):
                link.feed(part)
                if i in (1, 10, 20, 30, 40):
                    link.feed(frame(PING, b"ping"))
            link.feed(frame(TEXT, b"p" * 150))
            assert len((await link.message())["text"]) == 256 * KIB
            assert (await link.message())["text"] == "p" * 150
            assert link.guard.alive and link.transport.aborts == 0 and link.close_code() is None
    run(go())


def test_the_raised_limit_holds_to_the_byte():
    async def go():
        async with linked() as link:
            link.guard.raise_limit(256 * KIB)
            link.feed(header(TEXT, 256 * KIB + 1))
            assert link.close_code() == 1009
    run(go())


def test_raise_limit_never_lowers():
    async def go():
        async with linked() as link:
            link.guard.raise_limit(256 * KIB)
            link.guard.raise_limit(1000)
            assert link.guard.message_limit == 256 * KIB
    run(go())


# ------------------------------------------------------------------ frame and byte budget

def _empty_fragments(n: int) -> list[bytes]:
    return [frame(TEXT, fin=False)] + [frame(CONT, fin=False) for _ in range(n - 2)] + [frame(CONT)]


def _mixed(n: int) -> list[bytes]:
    out = [frame(TEXT, fin=False), frame(PING), frame(CONT)]
    out += [frame(PING) if i % 2 else frame(BINARY) for i in range(n - len(out))]
    return out


SHAPES = {"empty_fragments": _empty_fragments, "empty_messages": lambda n: [frame(TEXT) for _ in range(n)],
          "pings": lambda n: [frame(PING) for _ in range(n)], "mixed": _mixed}


@pytest.mark.parametrize("one_read", [True, False], ids=["one_read", "frame_by_frame"])
@pytest.mark.parametrize("shape", SHAPES)
def test_the_frame_budget(shape, one_read):
    async def go():
        for count, within in ((256, True), (257, False)):
            frames = SHAPES[shape](count)
            assert len(frames) == count
            async with linked() as link:
                for data in ([b"".join(frames)] if one_read else frames):
                    if not link.transport.is_closing():
                        link.feed(data)
                if within:
                    assert link.transport.aborts == 0 and link.guard.alive, count
                    if shape == "empty_fragments":
                        assert (await link.message())["text"] == ""
                else:
                    assert link.transport.aborts == 1 and not link.guard.alive, count
                    assert link.close_code() is None  # aborted, not closed
    run(go())


@pytest.mark.parametrize("second, within", [(21904, True), (21905, False)])
def test_the_byte_budget_is_the_message_limit_plus_the_spare(second, within):
    """Wire bytes: 60000 + 8 of the first frame, `second` + 8 of the second, against 65536 + 16384."""
    async def go():
        async with linked() as link:
            link.feed(frame(TEXT, b"a" * 60000))
            assert len((await link.message())["text"]) == 60000
            link.feed(frame(TEXT, b"b" * second))
            if within:
                assert len((await link.message())["text"]) == second and link.transport.aborts == 0
            else:
                assert link.transport.aborts == 1
                await asyncio.wait_for(link.ended.wait(), 10)
                assert link.messages.empty()
    run(go())


def test_the_byte_budget_follows_the_raised_limit():
    async def go():
        async with linked() as link:
            link.guard.raise_limit(256 * KIB)
            link.feed(frame(TEXT, b"a" * 200_000))
            link.feed(frame(TEXT, b"b" * 70_000))
            assert len((await link.message())["text"]) == 200_000
            assert len((await link.message())["text"]) == 70_000
            assert link.transport.aborts == 0
            link.feed(frame(TEXT, b"c" * 10_000))  # past 256 KiB + 16 KiB in total
            assert link.transport.aborts == 1
    run(go())


# ------------------------------------------------------------------ after login

def test_login_ends_the_budget_and_keeps_the_message_limit():
    async def go():
        async with linked() as link:
            assert link.guard.logged_in() is True and link.guard.logged_in() is True
            assert not link.guard.unfinished and link.guard.message_limit == 64 * KIB
            for _ in range(600):  # more frames than the budget, and more bytes
                link.feed(frame(PING))
            link.feed(frame(TEXT, b"a" * (64 * KIB)))
            link.feed(frame(TEXT, b"b" * (64 * KIB)))
            assert len((await link.message())["text"]) == 64 * KIB
            assert len((await link.message())["text"]) == 64 * KIB
            assert link.transport.aborts == 0
            link.feed(header(TEXT, 64 * KIB + 1))
            assert link.close_code() == 1009
    run(go())


def test_the_limit_after_login_is_16_mib():
    async def go():
        async with linked() as link:
            assert link.guard.logged_in()
            link.guard.raise_limit(wsguard.LOGGED_IN_MAX_MESSAGE)
            link.feed(frame(BINARY, bytes(MIB)))
            assert len((await link.message())["bytes"]) == MIB
            link.feed(frame(BINARY, bytes(16 * MIB)))
            assert len((await link.message())["bytes"]) == 16 * MIB
            link.feed(header(BINARY, 16 * MIB + 1))
            assert link.close_code() == 1009
    run(go())


# ------------------------------------------------------------------ deadline and slots

@pytest.mark.parametrize("sends", [False, True], ids=["waiting_in_receive", "waiting_in_send"])
def test_the_deadline_aborts_and_frees_the_slot(sends, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="support")
    monkeypatch.setattr(wsguard, "PRELOGIN_DEADLINE_S", 0.5)

    async def go():
        slots = LoginSlots(1, drop_after_s=100)
        async with linked(sends=sends) as link:
            link.guard.label = LABEL
            link.guard.hold(slots.admit("a", link.guard.drop))
            assert len(slots) == 1
            if sends:
                link.protocol.pause_writing()  # the peer does not read
                link.send_now.set()
            await link.aborted()
            await asyncio.wait_for(link.ended.wait(), 10)
            assert len(slots) == 0 and not link.guard.alive and link.guard.logged_in() is False
    run(go())
    got = lines(caplog, "dropped before login")
    assert len(got) == 1 and "deadline" in got[0] and LABEL in got[0]


def test_login_disarms_the_deadline(monkeypatch):
    monkeypatch.setattr(wsguard, "PRELOGIN_DEADLINE_S", 0.5)

    async def go():
        async with linked() as first:
            assert first.guard.logged_in()
            async with linked() as later:  # armed after the first: its abort shows the first one's time has passed
                await later.aborted()
            assert first.transport.aborts == 0 and first.guard.alive
    run(go())


def test_an_unanswered_close_is_aborted_after_the_close_time(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="support")
    monkeypatch.setattr(wsguard, "PRELOGIN_CLOSE_S", 0.2)

    async def go():
        slots = LoginSlots(1, drop_after_s=100)
        async with linked() as link:
            link.guard.label = LABEL
            link.guard.hold(slots.admit("a", link.guard.drop))
            await link.send({"type": "websocket.close", "code": 4401})
            assert link.close_code() == 4401 and len(slots) == 1  # held until the socket is gone
            await link.aborted(8)
            await asyncio.wait_for(link.ended.wait(), 10)
            assert len(slots) == 0
    run(go())
    assert not lines(caplog, "dropped before login")


def test_an_answered_close_is_not_aborted():
    async def go():
        async with linked() as link:
            await link.send({"type": "websocket.close", "code": 4401})
            link.feed(frame(CLOSE, (4401).to_bytes(2, "big")))
            await asyncio.wait_for(link.ended.wait(), 10)
            await asyncio.sleep(0)
            assert link.transport.lost and link.transport.aborts == 0
    run(go())


def test_the_close_time_never_extends_the_deadline(monkeypatch):
    monkeypatch.setattr(wsguard, "PRELOGIN_DEADLINE_S", 0.5)
    monkeypatch.setattr(wsguard, "PRELOGIN_CLOSE_S", 60.0)

    async def go():
        async with linked() as link:
            await link.send({"type": "websocket.close", "code": 4401})
            await link.aborted(8)
    run(go())


def test_hold_on_a_lost_connection_releases_at_once():
    async def go():
        slots = LoginSlots(1, drop_after_s=100)
        async with linked() as link:
            link.transport.close()
            await asyncio.wait_for(link.ended.wait(), 10)
            link.guard.hold(slots.admit("a", link.guard.drop))
            assert len(slots) == 0
    run(go())


def test_drop_releases_and_aborts_once():
    async def go():
        slots = LoginSlots(1, drop_after_s=100)
        async with linked() as link:
            link.guard.hold(slots.admit("a", link.guard.drop))
            link.guard.drop("slot")
            link.guard.drop("slot")
            assert link.transport.aborts == 1 and len(slots) == 0
            assert not link.guard.alive and link.guard.logged_in() is False
    run(go())


def test_drop_aborts_a_connection_that_is_already_closing():
    async def go():
        slots = LoginSlots(1, drop_after_s=100)
        async with linked() as link:
            link.guard.hold(slots.admit("a", link.guard.drop))
            link.transport.stuck = True
            link.transport.close()
            assert not link.guard.alive and link.guard.logged_in() is False
            link.guard.drop("slot")
            assert link.transport.aborts == 1 and len(slots) == 0
    run(go())


def test_login_releases_the_slot():
    async def go():
        slots = LoginSlots(1, drop_after_s=100)
        async with linked() as link:
            link.guard.hold(slots.admit("a", link.guard.drop))
            assert link.guard.logged_in()
            assert len(slots) == 0
    run(go())


# ------------------------------------------------------------------ the upgrade request, and what comes before the 101

def _request_of(size: int) -> bytes:
    """An upgrade request of exactly `size` bytes, its header lines within the websockets line limit."""
    headers: dict[str, str] = {}
    left = size - len(upgrade_request())
    while left:
        name = f"X-Pad-{len(headers):03d}"
        overhead = len(name) + 4  # ": " and CRLF
        value = min(7000, left - overhead)
        if 0 < left - overhead - value < 100:
            value -= 100
        headers[name] = "a" * value
        left -= overhead + value
    out = upgrade_request(headers=headers)
    assert len(out) == size
    return out


def test_an_upgrade_request_of_the_limit_is_accepted():
    async def go():
        link = Link().connect()
        link.feed(_request_of(64 * KIB))
        await asyncio.wait_for(link.accepted.wait(), 10)
        assert link.transport.aborts == 0
        await link.finish()
    run(go())


def test_a_larger_upgrade_request_ends_the_connection():
    async def go():
        link = Link().connect()
        link.feed(_request_of(64 * KIB + 1))
        await link.aborted()
        assert link.scope is None and b" 101 " not in link.transport.written
    run(go())


def test_a_request_the_parser_refuses_ends_at_the_deadline(monkeypatch):
    monkeypatch.setattr(wsguard, "PRELOGIN_DEADLINE_S", 0.3)

    async def go():
        link = Link().connect()
        link.feed(upgrade_request(headers={f"X-{i}": "1" for i in range(200)}))
        await link.aborted()
        assert link.scope is None
    run(go())


def test_a_connection_that_sends_nothing_ends_at_the_deadline(monkeypatch):
    monkeypatch.setattr(wsguard, "PRELOGIN_DEADLINE_S", 0.3)

    async def go():
        link = Link().connect()
        await link.aborted()
    run(go())


def test_frames_before_the_101_end_the_connection():
    async def go():
        link = Link().connect()
        link.feed(upgrade_request())
        link.feed(frame(TEXT, b"{}"))  # the application has not run yet
        assert link.transport.aborts == 1
        await asyncio.wait_for(link.ended.wait(), 10)
        assert link.messages.empty()
    run(go())


@pytest.mark.parametrize("parts", [[frame(TEXT, b"\xff\xfe")], [frame(TEXT, b"ok", fin=False), frame(CONT, b"\xc3")]], ids=["one_frame", "two_frames"])
def test_text_that_is_not_utf8_reaches_the_app_as_bytes_before_login(parts, caplog):
    async def go():
        async with linked() as link:
            for part in parts:
                link.feed(part)
            msg = await link.message()
            assert msg.get("bytes") is not None and msg.get("text") is None
            assert link.guard.alive and link.close_code() is None
    logging.getLogger("uvicorn.error").addHandler(caplog.handler)
    try:
        run(go())
    finally:
        logging.getLogger("uvicorn.error").removeHandler(caplog.handler)
    assert not [r for r in caplog.records if r.exc_info]


def test_a_character_split_between_fragments_stays_text():
    async def go():
        async with linked() as link:
            link.feed(frame(TEXT, b"\xc3", fin=False))
            link.feed(frame(CONT, b"\xa9"))
            assert (await link.message())["text"] == "é"
    run(go())


# ------------------------------------------------------------------ the check at start

def test_the_check_passes_and_logs_nothing(caplog):
    caplog.set_level(logging.INFO, logger="support")
    wsguard.self_check()
    assert not [r for r in caplog.records if r.name == "support"]


def test_the_configuration_is_built_inside_a_running_loop():
    async def go():
        c = cli.server_config("it_support.app:app", host="127.0.0.1", port=8130)
        assert c.ws is wsguard.RelayWebSocketProtocol and c.ws_max_size == 64 * KIB
        assert c.ws_per_message_deflate is False and c.proxy_headers is False
        assert c.timeout_graceful_shutdown == cli.GRACEFUL_SHUTDOWN_S
        assert (c.app, c.host, c.port) == ("it_support.app:app", "127.0.0.1", 8130)
    run(go())


def _no_raise(monkeypatch):
    monkeypatch.setattr(wsguard.WsGuard, "raise_limit", lambda self, limit: None)


def _large_server_limit(monkeypatch):
    real = wsguard.ws_options
    monkeypatch.setattr(wsguard, "ws_options", lambda: {**real(), "ws_max_size": 16 * MIB})


def _library_class(monkeypatch):
    real = wsguard.ws_options
    monkeypatch.setattr(wsguard, "ws_options", lambda: {**real(), "ws": WebSocketsSansIOProtocol})


def _no_frame_budget(monkeypatch):
    monkeypatch.setattr(wsguard, "PRELOGIN_MAX_FRAMES", 10 ** 6)


def _no_login(monkeypatch):
    monkeypatch.setattr(wsguard.WsGuard, "logged_in", lambda self: True)


def _no_deadline(monkeypatch):
    monkeypatch.setattr(wsguard.RelayWebSocketProtocol, "connection_made", WebSocketsSansIOProtocol.connection_made)


def _no_holding(monkeypatch):
    monkeypatch.setattr(wsguard, "_SLICE", 1 << 20)


def _no_fragment_limit(monkeypatch):
    monkeypatch.setattr(wsguard, "MAX_FRAGMENTS", 10 ** 9)


def _other_ping_values(monkeypatch):
    real = wsguard.ws_options
    monkeypatch.setattr(wsguard, "ws_options", lambda: {**real(), "ws_ping_interval": 30.0})


def _no_bounded_end(monkeypatch):
    monkeypatch.setattr(wsguard.WsGuard, "closing", lambda self: None)


def _no_ping_budget(monkeypatch):
    monkeypatch.setattr(wsguard, "UNSENT_PONG_BYTES", 1 << 30)


BROKEN = [_no_raise, _large_server_limit, _library_class, _no_frame_budget, _no_login, _no_deadline,
          _no_holding, _no_fragment_limit, _other_ping_values, _no_bounded_end, _no_ping_budget]


@pytest.mark.parametrize("breaking", BROKEN, ids=[f.__name__.strip("_") for f in BROKEN])
def test_the_check_fails_when_a_limit_is_not_honoured(breaking, monkeypatch):
    breaking(monkeypatch)
    with pytest.raises(wsguard.LimitCheckError):
        wsguard.self_check()


def test_no_configuration_and_no_start_when_the_check_fails(monkeypatch, capsys):
    _no_raise(monkeypatch)
    started = []
    monkeypatch.setattr(uvicorn.Server, "run", lambda self, *a, **kw: started.append(1))
    with pytest.raises(wsguard.LimitCheckError):
        cli.server_config("it_support.app:app")
    with pytest.raises(SystemExit) as ex:
        cli.main(["serve"])
    assert ex.value.code == 1 and not started
    assert "error:" in capsys.readouterr().err
