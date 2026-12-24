# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""A connection after its login (wsguard.py, PROTOCOL.md): input waits while a message is not taken, the fragments of one
message and the ping answers that are not taken are bounded, and a connection that is being closed is gone in time. No
sockets and no server."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import random
import time

import pytest
from uvicorn.protocols.websockets.websockets_sansio_impl import WebSocketsSansIOProtocol

from conftest import run
from it_support import wsguard
from test_prelogin_guard import LABEL, lines
from test_prelogin_raw import BINARY, CLOSE, CONT, PING, TEXT, Link, fragments, frame, linked, until

KIB, MIB = 1024, 1024 * 1024
NORMAL_CLOSE = frame(CLOSE, (1000).to_bytes(2, "big"))


def message(i: int, size: int = 4096) -> bytes:
    return f"{i:08d}".encode().ljust(size, b".")


def messages_of(count: int) -> bytes:
    return b"".join(frame(BINARY, message(i)) for i in range(count))


def taken(link: Link) -> list[bytes]:
    """The payloads the application has taken."""
    out = []
    while not link.messages.empty():
        out.append(link.messages.get_nowait()["bytes"])
    return out


def logged_in(link: Link) -> None:
    assert link.guard.logged_in()
    link.guard.label = LABEL


# ------------------------------------------------------------------ input that waits

def test_input_is_held_while_a_message_waits():
    async def go():
        async with linked(reads=False) as link:
            logged_in(link)
            link.feed(messages_of(10))
            assert link.protocol.queue.qsize() == 1 and not link.transport.reading
            assert link.protocol._held
            link.reads.set()
            for i in range(10):
                assert (await link.message())["bytes"] == message(i)
            await until(lambda: link.transport.reading)
            assert not link.protocol._held
    run(go())


def test_many_small_messages_of_one_read_are_queued_a_slice_at_a_time():
    count = 256 * KIB // 16

    async def go():
        async with linked(reads=False) as link:
            logged_in(link)
            data = b"".join(frame(BINARY, f"{i:010d}".encode()) for i in range(count))
            assert len(data) == 256 * KIB
            link.feed(data)
            assert 0 < link.protocol.queue.qsize() <= 4096 // 16
            assert not link.transport.reading
            link.reads.set()
            got = [(await link.message())["bytes"] for _ in range(count)]
            assert got == [f"{i:010d}".encode() for i in range(count)]
    run(go())


@pytest.mark.parametrize("paced", [True, False], ids=["while_reading", "while_paused_too"])
def test_messages_cut_across_reads_arrive_byte_for_byte(paced):
    rng = random.Random(20261224)
    sent = [rng.randbytes(rng.choice([0, 1, rng.randrange(1, 20_000), rng.randrange(1, 20_000)])) for _ in range(60)]
    data = b"".join(frame(BINARY, m) for m in sent)
    reads, at = [], 0
    while at < len(data):
        size = rng.randrange(1, 30_000)
        reads.append(data[at:at + size])
        at += size

    async def go():
        async with linked() as link:
            logged_in(link)
            for part in reads:
                if paced:
                    await until(lambda: link.transport.reading)
                link.feed(part)
            got = [(await link.message())["bytes"] for _ in sent]
            assert got == sent and link.close_code() is None
    run(go())


def test_a_16_mib_message_in_4_kib_fragments_arrives():
    payload = random.Random(1).randbytes(16 * MIB)

    async def go():
        async with linked() as link:
            logged_in(link)
            link.guard.raise_limit(wsguard.LOGGED_IN_MAX_MESSAGE)
            parts = fragments(payload, 4096, BINARY)
            assert len(parts) == 4096
            data = b"".join(parts)
            for start in range(0, len(data), 256 * KIB):
                link.feed(data[start:start + 256 * KIB])
            got = (await link.message(30))["bytes"]
            assert len(got) == len(payload) and hashlib.sha256(got).digest() == hashlib.sha256(payload).digest()
            assert link.close_code() is None and link.transport.aborts == 0
    run(go())


def test_the_first_read_after_login_is_held_behind_what_was_queued_before():
    async def go():
        async with linked(reads=False) as link:
            link.feed(frame(BINARY, b"one"))
            link.feed(frame(BINARY, b"two"))
            assert link.protocol.queue.qsize() == 2
            logged_in(link)
            link.feed(frame(BINARY, b"three") + frame(BINARY, b"four"))
            assert link.protocol.queue.qsize() == 2 and link.protocol._held
            link.reads.set()
            assert [(await link.message())["bytes"] for _ in range(4)] == [b"one", b"two", b"three", b"four"]
    run(go())


def test_after_the_relays_close_the_peers_close_behind_waiting_messages_is_read():
    async def go():
        async with linked(reads=False) as link:
            logged_in(link)
            link.feed(messages_of(3) + NORMAL_CLOSE)
            assert link.protocol.queue.qsize() == 1 and link.protocol._held
            await link.send({"type": "websocket.close", "code": 1000})
            await until(lambda: link.transport.lost)
            assert link.transport.aborts == 0 and not link.guard.cut_off and not link.protocol._held
            link.reads.set()
            await asyncio.wait_for(link.ended.wait(), 10)
            assert taken(link) == [message(0)]  # what was held is not delivered
    run(go())


def test_a_lost_connection_drops_what_is_held():
    async def go():
        async with linked(reads=False) as link:
            logged_in(link)
            link.feed(messages_of(3))
            assert link.protocol._held
            link.transport.abort()  # the connection is lost
            await until(lambda: link.transport.lost)
            assert not link.protocol._held
            link.reads.set()
            await asyncio.wait_for(link.ended.wait(), 10)
            assert taken(link) == [message(0)] and link.failure is None
    run(go())


def test_held_input_that_cannot_be_read_ends_the_connection(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="support")
    real = WebSocketsSansIOProtocol.handle_events
    raised: list[int] = []

    def once(self):
        if not raised:
            raised.append(1)
            raise RuntimeError("text-of-the-input-error")
        real(self)

    async def go():
        async with linked(reads=False) as link:
            logged_in(link)
            link.feed(messages_of(3))
            monkeypatch.setattr(WebSocketsSansIOProtocol, "handle_events", once)
            link.reads.set()  # the parse of the rest is now made from the application's receive
            await asyncio.wait_for(link.ended.wait(), 10)
            assert raised and taken(link) == [message(0)] and link.failure is None
            assert link.transport.aborts == 1 and link.guard.cut_off
    run(go())
    got = lines(caplog, "websocket input failed")
    assert len(got) == 1 and "RuntimeError" in got[0], got
    assert len(lines(caplog, "websocket aborted")) == 1
    assert "text-of-the-input-error" not in caplog.text


# ------------------------------------------------------------------ fragments of one message

def in_fragments(count: int, size: int) -> bytes:
    """One message of `count` frames of `size` bytes each."""
    part = b"x" * size
    return frame(BINARY, part, fin=False) + frame(CONT, part, fin=False) * (count - 2) + frame(CONT, part)


@pytest.mark.parametrize("size", [0, 10], ids=["empty", "with_data"])
def test_a_message_has_at_most_so_many_fragments(size, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="support")
    monkeypatch.setattr(wsguard, "MAX_FRAGMENTS", 8)

    async def go():
        async with linked() as link:
            logged_in(link)
            for _ in range(2):  # the count starts anew with each message
                link.feed(in_fragments(8, size))
                assert (await link.message())["bytes"] == b"x" * (8 * size)
            assert link.close_code() is None
            link.feed(in_fragments(9, size))
            assert link.close_code() == 1009
            await asyncio.wait_for(link.ended.wait(), 10)
            assert link.messages.empty()
    run(go())
    got = lines(caplog, "1009")
    assert len(got) == 1 and LABEL in got[0] and "8 fragments" in got[0] and "before_login=False" in got[0], got


def test_fragments_received_before_the_login_count(monkeypatch):
    monkeypatch.setattr(wsguard, "MAX_FRAGMENTS", 8)

    async def go():
        async with linked() as link:
            link.feed(frame(BINARY, b"a", fin=False) + frame(CONT, b"a", fin=False) * 4)
            logged_in(link)
            link.feed(frame(CONT, b"a", fin=False) * 3)
            assert link.close_code() is None
            link.feed(frame(CONT, b"a"))
            assert link.close_code() == 1009
    run(go())


# ------------------------------------------------------------------ ping answers that are not taken

PING_125 = frame(PING, b"p" * 125)  # its answer is 127 bytes: 129 of them are 16383


def test_ping_answers_that_are_not_taken_are_bounded(caplog):
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        async with linked() as link:
            logged_in(link)
            link.protocol.pause_writing()  # the peer does not read
            link.feed(PING_125 * 129)
            assert link.transport.aborts == 0 and link.guard.alive and not link.guard.cut_off
            link.feed(PING_125)
            assert link.transport.aborts == 1 and link.guard.cut_off
            await asyncio.wait_for(link.ended.wait(), 10)
    run(go())
    got = lines(caplog, "ping answers")
    assert len(got) == 1 and LABEL in got[0], got


def test_many_pings_of_one_read_that_are_not_taken_abort_once():
    async def go():
        async with linked() as link:
            logged_in(link)
            link.protocol.pause_writing()
            link.feed(PING_125 * 600)
            assert link.transport.aborts == 1
    run(go())


def test_the_count_of_ping_answers_starts_anew_when_writing_resumes():
    async def go():
        async with linked() as link:
            logged_in(link)
            for _ in range(3):
                link.protocol.pause_writing()
                link.feed(PING_125 * 129)
                link.protocol.resume_writing()
            assert link.transport.aborts == 0 and link.guard.alive
    run(go())


# ------------------------------------------------------------------ the bounded end of every close

class Leaving(Link):
    """An application that ends when the test says so, without closing."""

    def __init__(self) -> None:
        super().__init__()
        self.leave = asyncio.Event()
        self.fails = False

    async def _app(self, scope, receive, send) -> None:
        self.scope, self.send = scope, send
        try:
            await receive()
            await send({"type": "websocket.accept"})
            self.accepted.set()
            await self.leave.wait()
            if self.fails:
                raise RuntimeError("the application failed")
        finally:
            self.ended.set()


async def _relay_close_not_read(link: Leaving):
    link.protocol.pause_writing()  # the send of the close frame waits for the peer
    task = asyncio.create_task(link.send({"type": "websocket.close", "code": 1000}))
    await asyncio.sleep(0)
    assert link.guard._close_timer is not None and not task.done()  # armed before the send that waits
    return task


async def _ping_timeout(link: Leaving):
    link.protocol.keepalive_timeout()


async def _peers_close(link: Leaving):
    link.feed(NORMAL_CLOSE)


async def _half_close(link: Leaving):
    assert link.protocol.eof_received() is None
    link.transport.close()  # what a transport does when eof_received returns None


async def _parser_error(link: Leaving):
    link.feed(bytes([0x83, 0x80, 0, 0, 0, 0]))  # a reserved opcode


async def _app_returns(link: Leaving):
    link.leave.set()


async def _app_raises(link: Leaving):
    link.fails = True
    link.leave.set()


async def _app_cancelled(link: Leaving):
    for task in list(link.protocol.tasks):
        task.cancel()


async def _server_stops(link: Leaving):
    link.protocol.shutdown()


STARTERS = [_relay_close_not_read, _ping_timeout, _peers_close, _half_close, _parser_error, _app_returns, _app_raises, _app_cancelled,
            _server_stops]


@pytest.mark.parametrize("start", STARTERS, ids=[f.__name__.strip("_") for f in STARTERS])
def test_a_close_that_does_not_finish_is_aborted(start, monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="support")
    monkeypatch.setattr(wsguard, "LOGGED_IN_CLOSE_S", 0.1)

    async def go():
        link = Leaving().connect()
        await link.upgrade()
        logged_in(link)
        link.transport.stuck = True  # the peer takes nothing: close() alone does not end the connection
        task = await start(link)
        await link.aborted(5)
        await until(lambda: link.transport.lost)
        assert link.transport.aborts == 1 and link.guard.cut_off and link.guard.closing_at is not None
        if task is not None:
            await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 10)
        link.leave.set()
        await asyncio.wait_for(link.ended.wait(), 10)
    run(go())
    got = lines(caplog, "did not finish in time")
    assert len(got) == 1 and LABEL in got[0], got


@pytest.mark.parametrize("stuck", [True, False], ids=["not_taken", "taken"])
def test_a_server_stop_while_the_peers_close_is_under_way_writes_no_second_close(stuck):
    async def go():
        async with linked() as link:
            logged_in(link)
            link.transport.stuck = stuck
            link.feed(NORMAL_CLOSE)
            link.protocol.shutdown()  # raises nothing
            assert [op for op, _ in link.frames()].count(CLOSE) == 1
    run(go())


def test_closing_before_the_login_arms_nothing():
    async def go():
        async with linked() as link:
            link.guard.closing()
            assert link.guard._close_timer is None and link.guard.closing_at is None
    run(go())


def test_the_first_bounded_end_counts():
    async def go():
        async with linked() as link:
            logged_in(link)
            before = time.monotonic()
            link.guard.closing()
            timer, at = link.guard._close_timer, link.guard.closing_at
            assert timer is not None and before <= at <= time.monotonic()
            link.guard.closing()
            link.guard.abort_in(60)
            assert link.guard._close_timer is timer and link.guard.closing_at == at
    run(go())


def test_callbacks_of_a_lost_connection_run_once_and_in_order(caplog):
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        calls: list[str] = []

        def broken():
            raise ValueError("text-of-the-callback-error")

        async with linked() as link:
            logged_in(link)
            link.guard.on_lost(lambda: calls.append("first"))
            link.guard.on_lost(broken)
            link.guard.on_lost(lambda: calls.append("second"))
            assert not calls
            link.transport.abort()
            await asyncio.wait_for(link.ended.wait(), 10)
            assert calls == ["first", "second"]
            link.guard.on_lost(lambda: calls.append("late"))  # lost already: at once
            assert calls == ["first", "second", "late"]
    run(go())
    got = lines(caplog, "callback of a lost connection failed")
    assert len(got) == 1 and "ValueError" in got[0] and "text-of-the-callback-error" not in caplog.text


@pytest.mark.parametrize("how, cut_off, decided", [("ping_timeout", True, True), ("close_overdue", True, True),
                                                   ("relay_close", False, True), ("peers_close", False, True), ("lost", False, False)])
def test_what_a_callback_learns_of_the_end(how, cut_off, decided, monkeypatch):
    monkeypatch.setattr(wsguard, "LOGGED_IN_CLOSE_S", 0.1 if how == "close_overdue" else 30.0)

    async def go():
        async with linked() as link:
            logged_in(link)
            guard, seen = link.guard, []
            guard.on_lost(lambda: seen.append((guard.cut_off, guard.closing_at)))
            before = time.monotonic()
            if how == "ping_timeout":
                link.protocol.keepalive_timeout()
            elif how == "close_overdue":
                link.transport.stuck = True
                await link.send({"type": "websocket.close", "code": 1000})
            elif how == "relay_close":
                await link.send({"type": "websocket.close", "code": 1000})
                link.feed(NORMAL_CLOSE)
            elif how == "peers_close":
                link.feed(NORMAL_CLOSE)
            else:
                link.transport.abort()
            after = time.monotonic()
            await asyncio.wait_for(link.ended.wait(), 10)
            await until(lambda: seen)
            (got_cut_off, closing_at), = seen
            assert got_cut_off is cut_off
            if decided:
                assert before <= closing_at <= after  # the time of the decision, not of the abort
            else:
                assert closing_at is None
    run(go())


# ------------------------------------------------------------------ text that is not UTF-8

PEER_TEXT = b"peer-text-marker "
BAD_TEXT = PEER_TEXT + b"\xff\xfe"
BAD = {"one_frame": [frame(TEXT, BAD_TEXT)], "fragments": fragments(BAD_TEXT, 4),
       "cut_character": [frame(TEXT, PEER_TEXT + b"\xc3")], "two_messages": [frame(TEXT, BAD_TEXT)] * 2}
PEERS_CLOSE = frame(CLOSE, (4001).to_bytes(2, "big"))


class Ending(Link):
    """Keeps the disconnect the application was given."""

    disconnect: dict | None = None

    async def _app(self, scope, receive, send) -> None:
        async def seen():
            msg = await receive()
            if msg["type"] == "websocket.disconnect":
                self.disconnect = msg
            return msg

        await super()._app(scope, seen, send)


@contextlib.asynccontextmanager
async def ending(**kw):
    """An accepted connection whose disconnect is kept."""
    link = await Ending(**kw).connect().upgrade()
    try:
        yield link
    finally:
        await link.finish()


@pytest.fixture
def logs(caplog):
    """The lines of "support" and what uvicorn writes on "uvicorn.error"."""
    caplog.set_level(logging.INFO, logger="support")
    logging.getLogger("uvicorn.error").addHandler(caplog.handler)
    yield caplog
    logging.getLogger("uvicorn.error").removeHandler(caplog.handler)


def no_traceback_and_no_peer_text(caplog) -> None:
    assert not [r for r in caplog.records if r.exc_info]
    assert PEER_TEXT.decode().strip() not in caplog.text
    assert "Invalid UTF-8 sequence" not in caplog.text


def one_line_with_the_label(caplog) -> None:
    got = [r for r in caplog.records if r.name == "support"]
    assert len(got) == 1 and got[0].levelno == logging.INFO and LABEL in got[0].getMessage(), [r.getMessage() for r in got]


async def ended_with(link: Ending, code: int) -> None:
    """One close frame of `code`, the same code for the application, and no abort."""
    await asyncio.wait_for(link.ended.wait(), 10)
    await until(lambda: link.transport.lost)
    assert link.disconnect is not None and link.disconnect["code"] == code, link.disconnect
    assert [op for op, _ in link.frames()].count(CLOSE) == 1 and link.close_code() == code
    assert link.transport.aborts == 0 and not link.guard.cut_off and link.failure is None


@pytest.mark.parametrize("shape", BAD)
def test_text_that_is_not_utf8_closes_with_1007(shape, logs):
    async def go():
        async with ending() as link:
            logged_in(link)
            link.feed(b"".join(BAD[shape]))
            assert link.protocol.frames == [] and link.protocol._undelivered == 0
            await ended_with(link, 1007)
            assert link.messages.empty()
    run(go())
    one_line_with_the_label(logs)
    no_traceback_and_no_peer_text(logs)


def test_text_that_is_not_utf8_in_fragments_of_separate_reads_closes_with_1007(logs):
    async def go():
        async with ending() as link:
            logged_in(link)
            for part in BAD["fragments"]:
                assert link.close_code() is None
                link.feed(part)
            await ended_with(link, 1007)
            assert link.messages.empty()
    run(go())
    one_line_with_the_label(logs)
    no_traceback_and_no_peer_text(logs)


@pytest.mark.parametrize("shape", BAD)
def test_text_that_is_not_utf8_and_the_peers_close_in_one_read(shape, logs):
    async def go():
        async with ending() as link:
            logged_in(link)
            link.feed(b"".join(BAD[shape]) + PEERS_CLOSE)  # raises nothing
            assert link.protocol.frames == [] and link.protocol._undelivered == 0
            await ended_with(link, 4001)
            assert link.messages.empty()
    run(go())
    one_line_with_the_label(logs)
    no_traceback_and_no_peer_text(logs)


@pytest.mark.parametrize("close, code", [(b"", 1007), (PEERS_CLOSE, 4001)], ids=["alone", "with_the_peers_close"])
@pytest.mark.parametrize("shape", BAD)
def test_text_that_is_not_utf8_in_held_input(shape, close, code, logs):
    first = message(0, wsguard._SLICE - 8)  # its frame is one slice: what follows it is held

    async def go():
        async with ending(reads=False) as link:
            logged_in(link)
            link.feed(frame(BINARY, first) + b"".join(BAD[shape]) + close)
            assert link.protocol._held and link.protocol._undelivered == 1 and link.close_code() is None
            assert not [r for r in logs.records if r.name == "support"]
            link.reads.set()  # the rest is now parsed from the application's receive
            await ended_with(link, code)
            assert taken(link) == [first]
            assert link.protocol.frames == [] and link.protocol._undelivered == 0 and not link.protocol._held
    run(go())
    one_line_with_the_label(logs)
    no_traceback_and_no_peer_text(logs)


@pytest.mark.parametrize("close", [b"", PEERS_CLOSE], ids=["alone", "with_the_peers_close"])
def test_text_that_is_not_utf8_on_a_connection_without_a_label_logs_nothing(close, logs):
    async def go():
        async with ending() as link:
            assert link.guard.logged_in()
            link.feed(frame(TEXT, BAD_TEXT) + close)
            await ended_with(link, 4001 if close else 1007)
            assert link.messages.empty()
    run(go())
    assert not [r for r in logs.records if r.name == "support"]
    no_traceback_and_no_peer_text(logs)


@pytest.mark.parametrize("where", ["parser", "events"])
def test_input_that_cannot_be_read_as_it_arrives_ends_the_connection(where, monkeypatch, logs):
    def fails(*_args):
        raise RuntimeError("text-of-the-input-error")

    async def go():
        async with linked() as link:
            logged_in(link)
            if where == "parser":
                monkeypatch.setattr(link.protocol.conn, "receive_data", fails)
            else:
                monkeypatch.setattr(WebSocketsSansIOProtocol, "handle_events", fails)
            link.feed(frame(TEXT, PEER_TEXT))  # raises nothing
            assert link.transport.aborts == 1 and link.guard.cut_off and not link.protocol._held
            await asyncio.wait_for(link.ended.wait(), 10)
            assert link.messages.empty() and link.failure is None and link.transport.aborts == 1
    run(go())
    got = lines(logs, "websocket input failed")
    assert len(got) == 1 and got[0].endswith("error=RuntimeError"), got
    assert len(lines(logs, "websocket aborted")) == 1
    assert "text-of-the-input-error" not in logs.text
    no_traceback_and_no_peer_text(logs)


def test_text_split_inside_a_character_between_fragments_arrives():
    async def go():
        async with linked() as link:
            logged_in(link)
            link.feed(frame(TEXT, b"\xc3", fin=False))
            link.feed(frame(CONT, b"\xa9"))
            assert (await link.message())["text"] == "\u00e9"
            link.feed(b"".join(fragments("a\U0001f600b".encode(), 2)))
            assert (await link.message())["text"] == "a\U0001f600b"
            assert link.close_code() is None and link.transport.aborts == 0
    run(go())
