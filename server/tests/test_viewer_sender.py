# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The relay's sender to a viewer (PROTOCOL.md "Viewer WS additions"): it closes its viewer however it ends, a viewer's queue is bounded,
the first close decides, a connection whose close hangs is aborted, and values from the PC reach the viewer as valid JSON text."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re

import pytest
import websockets
from starlette.websockets import WebSocketDisconnect

from it_support import frames, ops, sessions, viewer_ws
from conftest import run
from test_prelogin_raw import RawWs, linked, until
from test_viewer import Viewer, _delta, _key, _KfSession, attach, open_quiet, open_session, ticket_of

SENDER_ERROR = "text-of-the-sender-error"
TOO_SLOW = {"t": "error", "reason": "viewer_too_slow"}


async def on_loop(env, fn):
    """Run the plain function ``fn`` on the relay's loop: a Viewer is touched only there."""
    async def call():
        return fn()
    return await env.on_relay_loop(call)


def session_of(env, data) -> sessions.Session:
    return env.relay.sessions.get(data["session_id"])


async def link_ticket(env, data) -> str:
    r = await env.tool("support_session_link", {"session_id": data["session_id"]})
    assert not r["isError"], r["text"]
    return ticket_of(r["data"])


async def watch(env, data, ticket: str) -> tuple[Viewer, sessions.Viewer]:
    """Attach and return the client and the relay's object for it."""
    s = session_of(env, data)
    before = await on_loop(env, lambda: set(s.viewers))
    v = await attach(env, ticket)
    await v.wait(lambda: v.of("attached"), 10)
    (sv,) = await on_loop(env, lambda: set(s.viewers) - before)
    return v, sv


async def closed_with(v: Viewer, code: int) -> None:
    await v.wait(lambda: v.closed.is_set(), 10)
    assert v.ws.close_code == code


def break_sender(sv: sessions.Viewer) -> None:
    """The sender's next step raises."""
    def boom():
        raise ValueError(SENDER_ERROR)
    sv.take = boom
    sv.wake.set()


def unit_viewer(session=None, **kw) -> sessions.Viewer:
    return sessions.Viewer(session if session is not None else _KfSession(), "ip", **kw)


def strict(data: bytes):
    """``data`` as a browser reads it: UTF-8, and no NaN or Infinity."""
    def refuse(name):
        raise AssertionError(f"not JSON: {name}")
    return json.loads(data.decode("utf-8"), parse_constant=refuse)


def log_lines(caplog, *words: str) -> list[str]:
    return [m for m in (r.getMessage() for r in list(caplog.records)) if all(w in m for w in words)]


def slow_leave(env, monkeypatch, delay: float) -> None:
    """The PC takes ``delay`` seconds over a place that leaves."""
    real = env.relay.sessions._notify_leave

    async def slow(s, p, reason):
        await asyncio.sleep(delay)
        await real(s, p, reason)
    monkeypatch.setattr(env.relay.sessions, "_notify_leave", slow)


# ---------------------------------------------------------------- a sender that ends closes its viewer

def test_a_failed_sender_closes_its_connection_with_1011(env, caplog):
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        d, pc_id, data = await open_session(env)
        v, sv = await watch(env, data, ticket_of(data))
        s = session_of(env, data)
        await on_loop(env, lambda: break_sender(sv))
        await closed_with(v, 1011)
        await until(lambda: not s.viewers)
        assert s.state == "active"
        lines = log_lines(caplog, "viewer sender failed")
        assert len(lines) == 1 and "ValueError" in lines[0] and data["session_id"] in lines[0], lines
        assert not log_lines(caplog, SENDER_ERROR)

        def queue_more():
            sv.send_json({"t": "state"})
            sv.offer_tile(_key(100), True)
            assert not sv.out and sv.cursor is None
        await on_loop(env, queue_more)
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["closed", "error"])
def test_no_input_passes_after_the_sender_failed(env, how):
    async def go():
        d, pc_id, data = await open_session(env)
        v, sv = await watch(env, data, ticket_of(data))
        await v.send({"t": "input", "ev": [{"k": "move", "x": 1, "y": 1}]})
        await d.wait_for(lambda: len(d.inputs) == 1)
        if how == "closed":
            await on_loop(env, lambda: sv.close(1011))
        else:
            await on_loop(env, lambda: break_sender(sv))
            await until(lambda: sv.closed)
        with contextlib.suppress(websockets.ConnectionClosed):
            await v.send({"t": "input", "ev": [{"k": "move", "x": 2, "y": 2}]})
        await closed_with(v, 1011)
        # the tunnel keeps the order: what a second viewer sends now arrives behind anything the first one got through
        v2, _ = await watch(env, data, await link_ticket(env, data))
        await v2.send({"t": "input", "ev": [{"k": "move", "x": 3, "y": 3}]})
        await d.wait_for(lambda: any(e["x"] == 3 for e in d.inputs))
        assert [e["x"] for e in d.inputs] == [1, 3]
        await v2.ws.close()
        await d.close()
    run(go())


def test_the_other_viewer_goes_on(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v1, sv1 = await watch(env, data, ticket_of(data))
        v2, _ = await watch(env, data, await link_ticket(env, data))
        await on_loop(env, lambda: break_sender(sv1))
        await closed_with(v1, 1011)
        seen = len(v2.tiles)
        await v2.wait(lambda: len(v2.tiles) >= seen + 4, 10)
        await d.send({"t": "cursor", "session_id": data["session_id"], "x": 11, "y": 22})
        await v2.wait(lambda: v2.of("cursor"), 10)
        assert v2.of("cursor") == [{"t": "cursor", "x": 11, "y": 22}]
        assert not v2.closed.is_set() and session_of(env, data).state == "active"
        await v2.ws.close()
        await d.close()
    run(go())


def test_a_tab_resumes_after_1011(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v, sv = await watch(env, data, ticket_of(data))
        token = v.of("attached")[0]["resume_token"]
        await on_loop(env, lambda: break_sender(sv))
        await closed_with(v, 1011)
        ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
        await ws.send(json.dumps({"t": "resume", "resume_token": token}))
        r = Viewer(ws)
        await r.wait(lambda: r.of("attached") and r.tiles, 10)
        assert r.of("attached")[0]["session_id"] == data["session_id"]
        await r.ws.close()
        await d.close()
    run(go())


class _SenderWs:
    """The socket of a sender without a server: every send raises ``error``, or waits forever without one."""

    def __init__(self, error: BaseException | None) -> None:
        self.error = error
        self.sending = asyncio.Event()
        self.closed_with: list[int] = []

    async def send_text(self, data) -> None:
        self.sending.set()
        if self.error is not None:
            raise self.error
        await asyncio.Event().wait()

    send_bytes = send_text

    async def close(self, code: int = 1000) -> None:
        self.closed_with.append(code)


@pytest.mark.parametrize("error, logged", [(ValueError("x"), 1), (RuntimeError("x"), 1), (WebSocketDisconnect(1006), 0), (None, 0)],
                         ids=["value_error", "runtime_error", "disconnect", "cancelled"])
def test_the_sender_closes_the_viewer_on_any_end(caplog, error, logged):
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        closes = []
        v = unit_viewer(on_close=lambda: closes.append(1))
        ws = _SenderWs(error)
        v.send_json({"t": "state"})
        task = asyncio.create_task(viewer_ws._writer(ws, v))
        await asyncio.wait_for(ws.sending.wait(), 10)
        if error is None:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 10)
        else:
            await asyncio.wait_for(task, 10)
            assert ws.closed_with == [1011]
        assert v.closed and v.close_code == 1011 and closes == [1]
        assert len(log_lines(caplog, "viewer sender failed")) == logged
    run(go())


def test_a_failed_attach_leaves_no_viewer_behind(env, monkeypatch):
    async def broken(s, v):
        raise RuntimeError("x")
    monkeypatch.setattr(viewer_ws, "_snapshot", broken)

    async def go():
        d, pc_id, data = await open_session(env)
        s = session_of(env, data)
        v = await attach(env, ticket_of(data))
        await closed_with(v, 1011)
        await until(lambda: not s.viewers and not any(p.viewers for p in list(s.participants.values())))
        assert s.state == "active"
        await d.close()
    run(go())


# ---------------------------------------------------------------- the queue of a viewer is bounded

def test_queued_messages_are_bounded(monkeypatch):
    monkeypatch.setattr(sessions, "VIEWER_BACKLOG_HARD_BYTES", 100_000)
    assert sessions.VIEWER_MESSAGE_OVERHEAD == 512
    v = unit_viewer()
    msg = {"t": "x", "text": "y" * 1000}
    cost = len(sessions.encode_message(msg)) + 512
    fit = 100_000 // cost
    for _ in range(fit):
        v.send_json(msg)
    assert not v.closed and len(v.out) == fit and v.ctlbytes == fit * cost and v.qbytes == 0
    v.send_json(msg)
    assert v.closed and v.close_code == 1013
    final = [("j", sessions.encode_message(TOO_SLOW))]
    assert list(v.out) == final and v.ctlbytes == 0
    v.send_json(msg)
    v.send_encoded(b"{}")
    v.offer_tile(_key(100), True)
    v.set_cursor(b"{}")
    assert list(v.out) == final and v.cursor is None and v.qbytes == v.ctlbytes == 0


def test_tiles_and_messages_share_the_hard_limit(monkeypatch):
    monkeypatch.setattr(sessions, "VIEWER_BACKLOG_HARD_BYTES", 100_000)
    big = {"t": "x", "text": "y" * 60_000}
    v = unit_viewer()
    v.offer_tile(_key(60_000), True)
    assert not v.closed
    v.send_json(big)
    assert v.closed and v.close_code == 1013 and list(v.out) == [("j", sessions.encode_message(TOO_SLOW))]
    v = unit_viewer()
    v.send_json(big)
    assert not v.closed
    v.offer_tile(_key(60_000), True)
    assert v.closed and v.close_code == 1013 and list(v.out) == [("j", sessions.encode_message(TOO_SLOW))]


def test_only_tiles_count_for_the_delta_limit(monkeypatch):
    monkeypatch.setattr(sessions, "VIEWER_BACKLOG_BYTES", 10_000)
    v = unit_viewer()
    v.offer_tile(_key(100), True)
    v.send_json({"t": "x", "text": "y" * 50_000})
    v.offer_tile(_delta(5_000), False)
    assert [k for k, _ in v.out] == ["k", "j", "b"] and v.drop_events == 0 and v.qbytes == 5_100
    v.offer_tile(_delta(6_000), False)  # the tiles alone pass the limit
    assert [k for k, _ in v.out] == ["k", "j"] and v.drop_events == 1 and not v.closed


def test_taking_items_gives_the_room_back(monkeypatch):
    monkeypatch.setattr(sessions, "VIEWER_BACKLOG_HARD_BYTES", 100_000)
    v = unit_viewer()
    for _ in range(50):  # far more in total than the limit holds at once
        v.offer_tile(_key(5_000), True)
        v.send_json({"t": "x", "text": "y" * 1000})
        v.set_cursor(b'{"t":"cursor"}')
        taken = 0
        while v.take() is not None:
            taken += 1
            assert taken <= 3
        assert taken == 3 and v.qbytes == v.ctlbytes == v.ntiles == 0
    assert not v.closed


# ---------------------------------------------------------------- closing: one step, the first call decides

def test_the_first_close_decides():
    closes = []
    v = unit_viewer(on_close=lambda: closes.append(1))
    first = {"t": "error", "reason": "a"}
    v.close(1013, first)
    v.close(1000, {"t": "error", "reason": "b"})
    v.close()
    assert v.closed and v.close_code == 1013 and closes == [1]
    assert list(v.out) == [("j", sessions.encode_message(first))]


def test_the_first_close_code_reaches_the_client(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v, sv = await watch(env, data, ticket_of(data))

        def close_twice():
            sv.close(1013, TOO_SLOW)
            sv.close(1000, {"t": "state", "state": "ended", "reason": "later"})
        await on_loop(env, close_twice)
        await closed_with(v, 1013)
        assert v.of("error") == [TOO_SLOW]
        assert not [m for m in v.of("state") if m["state"] == "ended"]
        await d.close()
    run(go())


def test_a_close_drops_the_queue_and_keeps_the_final_message():
    v = unit_viewer()
    v.offer_tile(_key(100), True)
    v.offer_tile(_delta(100), False)
    v.send_json({"t": "a"})
    v.set_cursor(b'{"t":"cursor"}')
    final = {"t": "state", "state": "ended", "reason": "x"}
    v.close(1000, final)
    assert list(v.out) == [("j", sessions.encode_message(final))] and v.cursor is None
    assert v.qbytes == v.ctlbytes == v.ntiles == 0
    assert v.take() == ("j", sessions.encode_message(final))
    assert v.take() is None and v.qbytes == v.ctlbytes == v.ntiles == 0


def test_queueing_and_closing_never_raise(monkeypatch):
    def boom(*a):
        raise ValueError("x")

    v = unit_viewer()  # a message that cannot be encoded
    with monkeypatch.context() as mp:
        mp.setattr(sessions, "encode_message", boom)
        v.send_json({"t": "x"})
    assert v.closed and v.close_code == 1011

    v = unit_viewer()  # a final message that cannot be encoded: the close goes on without it
    with monkeypatch.context() as mp:
        mp.setattr(sessions, "encode_message", boom)
        v.close(1000, {"t": "x"})
    assert v.closed and v.close_code == 1000 and not v.out

    class Broken(_KfSession):
        def request_keyframe(self):
            raise RuntimeError("x")

    with monkeypatch.context() as mp:  # the keyframe request of a drop raises
        mp.setattr(sessions, "VIEWER_BACKLOG_BYTES", 1000)
        v = unit_viewer(Broken())
        v.offer_tile(_key(100), True)
        v.offer_tile(_delta(500), False)
        v.offer_tile(_delta(600), False)
    assert v.closed and v.close_code == 1011

    v = unit_viewer(on_close=boom)
    v.close(1000)
    assert v.closed and v.close_code == 1000


# ---------------------------------------------------------------- broadcast

def test_broadcast_encodes_once(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v1, sv1 = await watch(env, data, ticket_of(data))
        v2, sv2 = await watch(env, data, await link_ticket(env, data))

        def check():
            calls = []
            real = sessions.encode_message

            def counting(obj):
                calls.append(obj)
                return real(obj)
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(sessions, "encode_message", counting)
                session_of(env, data).broadcast({"t": "participants", "list": []})
            assert len(calls) == 1
            assert sv1.out[-1][0] == "j" and sv1.out[-1][1] is sv2.out[-1][1]
        await on_loop(env, check)
        await v1.ws.close()
        await v2.ws.close()
        await d.close()
    run(go())


def test_a_broadcast_that_cannot_be_encoded_closes_nobody(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v1, sv1 = await watch(env, data, ticket_of(data))
        v2, sv2 = await watch(env, data, await link_ticket(env, data))

        def check():
            def boom(obj):
                raise ValueError("x")
            with pytest.MonkeyPatch.context() as mp:
                mp.setattr(sessions, "encode_message", boom)
                session_of(env, data).broadcast({"t": "participants", "list": []})
            assert not sv1.closed and not sv2.closed
        await on_loop(env, check)
        await v1.ws.close()
        await v2.ws.close()
        await d.close()
    run(go())


# ---------------------------------------------------------------- values from the PC

@pytest.mark.parametrize("value, expected", [(float("nan"), None), (float("inf"), None), (float("-inf"), None), ("a\ud800b", "a\ufffdb")],
                         ids=["nan", "inf", "minus_inf", "lone_surrogate"])
def test_values_without_a_json_form(value, expected):
    got = strict(sessions.encode_message({"t": "x", "v": value, "list": [value], "map": {"k": value}}))
    assert got == {"t": "x", "v": expected, "list": [expected], "map": {"k": expected}}


def test_a_value_nested_too_deep_is_cut():
    deep: list = []
    for _ in range(100_000):
        deep = [deep]
    got = strict(sessions.encode_message({"t": "x", "v": deep}))
    assert got["t"] == "x"
    value, levels = got["v"], 0
    while isinstance(value, list):
        value, levels = value[0], levels + 1
    assert value is None and 14 <= levels <= 16


def test_a_monitor_list_with_odd_values_still_attaches(env):
    async def go():
        d, pc_id, data = await open_session(env)
        s = session_of(env, data)
        await d.send_monitors(data["session_id"], [{"i": 0, "x": 0, "y": 0, "w": 642, "h": 360, "primary": True,
                                                    "name": "\ud800", "scale": float("nan")}])
        await until(lambda: s.monitors and s.monitors[0]["w"] == 642)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached") and v.tiles, 10)
        monitor = v.of("attached")[0]["monitors"][0]
        assert monitor["w"] == 642 and "name" not in monitor and "scale" not in monitor  # only the known fields are kept
        assert not v.closed.is_set()
        await v.ws.close()
        await d.close()
    run(go())


def test_the_clipboard_text_is_cleaned(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v, _ = await watch(env, data, ticket_of(data))
        d.clipboard = "a\ud800b"
        await v.send({"t": "clip_fetch"})
        await v.wait(lambda: v.of("clip"), 10)
        assert v.of("clip")[0]["text"] == "a\ufffdb"
        d.clipboard = "next"
        await v.send({"t": "clip_fetch"})
        await v.wait(lambda: len(v.of("clip")) == 2, 10)
        assert not v.closed.is_set()
        await v.ws.close()
        await d.close()
    run(go())


def test_clipboard_text_over_1_mib_is_refused(env):
    async def go():
        assert ops.CLIP_MAX_BYTES == 1 << 20
        d, pc_id, data = await open_session(env, kind="ai")  # the agent reads the clipboard too; the viewer gets its own manual place
        v, _ = await watch(env, data, ticket_of(data))
        sid = {"session_id": data["session_id"]}
        d.clipboard = "x" * (1 << 20)
        await v.send({"t": "clip_fetch"})
        await v.wait(lambda: v.of("clip"), 20)
        assert len(v.of("clip")[0]["text"]) == 1 << 20
        r = await env.tool("support_clipboard_get", sid)
        assert not r["isError"], r["text"][:300]
        assert r["data"]["length"] == 1 << 20
        for n, text in enumerate(("x" * ((1 << 20) + 1), "é" * ((1 << 19) + 1)), 1):  # the limit counts bytes
            d.clipboard = text
            await v.send({"t": "clip_fetch"})
            await v.wait(lambda: len(v.of("error")) == n, 20)
            error = v.of("error")[-1]
            assert error["ref"] == "clip_fetch" and error["reason"].startswith("too_large")
            r = await env.tool("support_clipboard_get", sid)
            assert r["isError"] and "too_large" in r["text"], r["text"][:300]
        assert len(v.of("clip")) == 1
        assert not v.closed.is_set() and session_of(env, data).state == "active"
        await v.ws.close()
        await d.close()
    run(go())


BAD_POSITIONS = {"bool": "true", "fraction": "1.5", "float": "1.0", "nan": "NaN", "infinity": "1e999", "string": '"5"', "null": "null",
                 "above": "1000001", "below": "-1000001", "huge": "1" + "0" * 30}  # as the PC writes them


@pytest.mark.parametrize("literal", list(BAD_POSITIONS.values()), ids=list(BAD_POSITIONS))
def test_only_whole_numbers_move_the_cursor(env, caplog, literal):
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        d, pc_id, data = await open_session(env)
        sid = data["session_id"]
        s = session_of(env, data)
        v, _ = await watch(env, data, ticket_of(data))

        def lines():
            return [m.replace(sid, "") for m in log_lines(caplog, sid) if "cursor" in m.lower()]

        for x, y in ((literal, "22"), ("11", literal)):
            await d.ws.send(f'{{"t":"cursor","session_id":"{sid}","x":{x},"y":{y}}}')
        await until(lambda: s.cursors_refused == 2)
        valid = [{"t": "cursor", "x": 11, "y": 22}, {"t": "cursor", "x": -1000000, "y": 1000000}]
        for n, msg in enumerate(valid, 1):
            await d.send({**msg, "session_id": sid})
            await v.wait(lambda: len(v.of("cursor")) >= n, 10)
        assert v.of("cursor") == valid and s.cursors_refused == 2
        assert not v.closed.is_set() and s.state == "active"
        first = lines()
        assert len(first) == 1 and not re.search(r"\d|nan|inf|true", first[0], re.IGNORECASE), first  # no value in the log
        assert not (await env.tool("support_session_close", {"session_id": sid}))["isError"]
        total = lines()
        assert len(total) == 2 and re.search(r"\b2\b", total[1]), total
        await v.ws.close()
        await d.close()
    run(go())


def test_the_latest_cursor_position_wins():
    v = unit_viewer()
    v.set_cursor(b"A")
    v.set_cursor(b"B")
    assert not v.out and v.ctlbytes == v.qbytes == 0
    assert v.take() == ("j", b"B")
    assert v.take() is None
    v.send_json({"t": "one"})
    v.send_json({"t": "two"})
    v.set_cursor(b"C")
    one, two = sessions.encode_message({"t": "one"}), sessions.encode_message({"t": "two"})
    assert [v.take(), v.take(), v.take(), v.take()] == [("j", one), ("j", b"C"), ("j", two), None]


def test_attached_is_the_first_frame():
    v = unit_viewer()
    v.set_cursor(b"C")  # a position that is there before anything is queued
    v.send_json({"t": "attached"})
    assert v.take() == ("j", sessions.encode_message({"t": "attached"}))
    assert v.take() == ("j", b"C")


@pytest.mark.parametrize("by", ["z" * 500, "a\ud800\nb"], ids=["long", "unprintable"])
def test_an_end_reason_from_the_pc_is_short(env, by):
    async def go():
        d, pc_id, data = await open_session(env)
        s = session_of(env, data)
        v, _ = await watch(env, data, ticket_of(data))
        await d.end_session(by)
        await closed_with(v, 1000)
        assert [m["reason"] for m in v.of("state") if m["state"] == "ended"] == ["pc_other"]
        assert s.end_reason == "pc_other"
        ends = [ln for ln in env.journal().split("\n") if " | SESSION_END | " in ln]
        assert len(ends) == 1 and "by=daemon reason=pc_other pc_reason=" in ends[0]
        await d.close()
    run(go())


def test_an_error_text_is_short():
    v = unit_viewer()
    viewer_ws._err(v, "e" * 1000, ref="x")
    assert strict(v.out[-1][1]) == {"t": "error", "reason": "e" * 300, "ref": "x"}


def test_the_error_of_a_file_is_short():
    class Up:
        transfer_id, dest_path = "t1", "C:\\data\\a.bin"

        async def result(self):
            raise ops.OpError("e" * 1000)

    class Logged(_KfSession):
        def log(self, *a, **k):
            pass

    async def go():
        v = unit_viewer(Logged())
        await viewer_ws._upload_done(v.session, v, Up())
        got = strict(v.out[-1][1])
        assert got["t"] == "file_done" and got["error"] == "e" * 300
    run(go())


# ---------------------------------------------------------------- a viewer that does not read

def big_tile() -> bytes:
    return b"\x01\x01" + bytes(2 << 20)


async def silent_viewer(env, data):
    """A viewer that reads `attached` and nothing after it: (client, the relay's Viewer, its connection on the server)."""
    s = session_of(env, data)
    ws = await RawWs.open(env.port, "/viewer/ws")
    await ws.send_json({"t": "attach", "ticket": ticket_of(data)})
    await ws.json_of("attached")
    port = ws.writer.get_extra_info("sockname")[1]

    def find():
        proto = next(c for c in env.server.server_state.connections if getattr(c, "client", None) and c.client[1] == port)
        (sv,) = s.viewers
        return sv, proto
    sv, proto = await on_loop(env, find)
    return ws, sv, proto


def test_a_viewer_that_does_not_read_is_aborted(env_factory, monkeypatch, caplog):
    monkeypatch.setattr(viewer_ws, "VIEWER_ABORT_S", 0.5)
    env = env_factory(settings={"stream_start_s": 60.0})
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        d, pc_id, data = await open_quiet(env)
        s = session_of(env, data)
        ws, sv, proto = await silent_viewer(env, data)

        def fill():
            for _ in range(24):  # 48 MiB: far over what the sockets take, under the hard limit
                sv.offer_tile(big_tile(), True)
        await on_loop(env, fill)
        await until(lambda: not proto.writable.is_set())  # a send is waiting for the peer
        assert await on_loop(env, lambda: not sv.closed and sv.qbytes > 0)
        await on_loop(env, lambda: sv.close(1000))
        await until(lambda: proto not in env.server.server_state.connections, 3.0)
        assert not sv.out and sv.qbytes == 0
        await until(lambda: not s.viewers)
        lines = log_lines(caplog, "did not finish in time")
        assert len(lines) == 1 and "viewer ip=" in lines[0] and "before login" not in lines[0], lines
        assert s.state == "active"
        ws.close()
        await d.close()
    run(go())


def test_a_viewer_over_the_limit_leaves_and_the_session_goes_on(env_factory, monkeypatch, caplog):
    monkeypatch.setattr(viewer_ws, "VIEWER_ABORT_S", 0.5)
    monkeypatch.setattr(sessions, "VIEWER_BACKLOG_HARD_BYTES", 8 << 20)
    env = env_factory(settings={"stream_start_s": 60.0})
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        d, pc_id, data = await open_quiet(env)
        s = session_of(env, data)
        ws, sv, proto = await silent_viewer(env, data)
        v2, _ = await watch(env, data, await link_ticket(env, data))

        def fill():
            for _ in range(8):
                sv.offer_tile(big_tile(), True)
            assert sv.closed and sv.close_code == 1013
        await on_loop(env, fill)
        # it never answers the close: only the abort ends the connection this soon
        await until(lambda: proto not in env.server.server_state.connections, 3.0)
        assert log_lines(caplog, "did not finish in time")
        assert await ws.json_of("error") == TOO_SLOW
        assert await ws.close_code() == 1013
        await d.send_tile(seq=7)
        await v2.wait(lambda: any(frames.decode_tile(t).seq == 7 for t in v2.tiles), 10)
        assert not v2.closed.is_set() and s.state == "active"
        ws.close()
        await v2.ws.close()
        await d.close()
    run(go())


def test_the_abort_timer(caplog):
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        async with linked() as link:  # the peer does not read: a close alone does not end the connection
            guard = link.guard
            assert guard.logged_in()
            guard.label = "viewer ip='test'"
            link.transport.stuck = True
            link.transport.close()
            assert not guard.alive
            guard.abort_in(0.05)
            timer = guard._close_timer
            guard.abort_in(60)  # the first call counts
            assert timer is not None and guard._close_timer is timer
            await link.aborted()
            await asyncio.wait_for(link.ended.wait(), 10)
            guard.abort_in(0.05)
            assert link.transport.aborts == 1 and guard._close_timer is None
            lines = log_lines(caplog, "did not finish in time")
            assert len(lines) == 1 and "viewer ip='test'" in lines[0] and "before login" not in lines[0], lines
        async with linked() as link:  # the connection is lost first: no abort and no timer
            guard = link.guard
            guard.abort_in(60)
            assert guard.logged_in() and guard._close_timer is not None  # a login leaves it
            link.transport.close()
            await asyncio.wait_for(link.ended.wait(), 10)
            assert link.transport.lost and guard._close_timer is None
            guard.abort_in(60)
            assert guard._close_timer is None and link.transport.aborts == 0
        async with linked() as link:  # a drop takes the timer with it
            guard = link.guard
            assert guard.logged_in()
            guard.abort_in(60)
            guard.drop("test")
            assert guard._close_timer is None and link.transport.aborts == 1
    run(go())


# ---------------------------------------------------------------- an action is not cut with its viewer

def test_end_from_the_viewer_stops_the_ai_place(env, monkeypatch):
    monkeypatch.setattr(viewer_ws, "VIEWER_ABORT_S", 0.2)

    async def go():
        d, pc_id, data = await open_session(env, kind="ai")
        v, _ = await watch(env, data, ticket_of(data))
        assert v.of("attached")[0]["kind"] == "manual"
        s = session_of(env, data)
        slow_leave(env, monkeypatch, 1.0)  # the viewer's connection is gone long before End is done
        await v.send({"t": "end"})
        await closed_with(v, 1000)
        assert [m["reason"] for m in v.of("state") if m["state"] == "ended"] == ["operator_close"]
        await asyncio.wait_for(env.on_relay_loop(s.ended.wait), 20)
        await d.wait_for(lambda: d.stopped_by_relay, 10)
        assert [m["t"] for m in d.stopped_by_relay] == ["session_stop"]
        assert not s.live_participants() and s.recorder.stopped
        await d.close()
    run(go())


def test_an_action_outlives_its_viewer(env, monkeypatch):
    async def go():
        entered, release = [], asyncio.Event()

        async def held(s):
            entered.append(1)
            await release.wait()
            return "held-text"
        monkeypatch.setattr(ops, "clip_get", held)
        d, pc_id, data = await open_session(env)
        v, sv = await watch(env, data, ticket_of(data))
        s = session_of(env, data)
        await v.send({"t": "clip_fetch"})
        await until(lambda: entered)
        try:
            await on_loop(env, lambda: break_sender(sv))
            await closed_with(v, 1011)
            await until(lambda: not s.viewers)  # the viewer has left while its action is still under way
            assert "length=9" not in env.journal()
        finally:
            env.loop.call_soon_threadsafe(release.set)
        await until(lambda: "length=9" in env.journal())  # written after the answer of the PC: the action ran to its end
        assert s.state == "active"
        await d.close()
    run(go())


def test_the_last_resort_does_not_cut_an_end(env, monkeypatch, caplog):
    monkeypatch.setattr(viewer_ws, "VIEWER_ABORT_S", 0.2)
    monkeypatch.setattr(viewer_ws, "READER_LAST_RESORT_S", 0.2)
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        d, pc_id, data = await open_session(env, kind="ai")
        v, _ = await watch(env, data, ticket_of(data))
        s = session_of(env, data)
        slow_leave(env, monkeypatch, 1.0)
        await v.send({"t": "end"})
        await closed_with(v, 1000)
        await until(lambda: log_lines(caplog, "viewer task cancelled"))
        await asyncio.wait_for(env.on_relay_loop(s.ended.wait), 20)
        await d.wait_for(lambda: d.stopped_by_relay, 10)
        assert [m["t"] for m in d.stopped_by_relay] == ["session_stop"]
        assert not s.live_participants() and s.recorder.stopped
        await d.close()
    run(go())
