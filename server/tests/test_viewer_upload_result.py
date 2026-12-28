# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The journal of a file sent through the viewer (PROTOCOL.md): every FILE_PUT start line gets exactly one result line, whatever ends the
upload; the result lines of a place that leaves, or of a session that ends, are written before PARTICIPANT_LEAVE / SESSION_END."""
from __future__ import annotations

import asyncio
import re
import threading

import pytest

from conftest import MEMBERS, OP_ALICE, OP_BOB, run
from it_support import frames, ops
from it_support.journal import JournalError, quote_value
from it_support.sessions import SessionError
from it_support.tunnel import TunnelClosed
from test_multi_operator import two
from test_prelogin_raw import until
from test_viewer import attach, ticket_of
from test_viewer_files import Pc, done_of, errors, new_ids, put_msg, resumed, round_trip, send_data, sent_whole, watching
from test_viewer_sender import closed_with, session_of

ALICE, BOB = MEMBERS[OP_ALICE], MEMBERS[OP_BOB]
CHUNK_TEXT = "upload chunk out of order or over the declared size"
SHORT_TEXT = "upload ended before the declared size"
OFFLINE_TEXT = "PC went offline"
EXISTS = "exists: file exists"
REDIRECTED = "path_redirected: the destination is reached through a link"
UNEXPECTED = "text-of-the-unexpected-error"
VALUE = r"""(?:"(?:[^"]|"")+"|[^\s"'=]+)"""  # one non-empty value as quote_value writes it


@pytest.fixture()
def env(env_factory):
    """Sessions here may stay without a screen stream for as long as a test takes."""
    return env_factory(settings={"stream_start_s": 60.0})


# ------------------------------------------------------------------ the journal

def rows(env, sid: str) -> list[list[str]]:
    """The journal lines of one session: [time, session, name, event, detail]."""
    return [r for r in (ln.split(" | ", 4) for ln in env.journal().splitlines()) if len(r) == 5 and r[1] == sid]


def path_of(leaf: str) -> str:
    """Where `put_msg` sends the file of this name."""
    return f"C:\\in\\{leaf}"


def starts(env, sid: str, tid: str) -> list[list[str]]:
    return [r for r in rows(env, sid) if r[3] == "FILE_PUT" and f"\\{tid}.bin size=" in r[4]]


def results(env, sid: str, tid: str) -> list[list[str]]:
    return [r for r in rows(env, sid) if r[3] == "FILE_PUT" and f"\\{tid}.bin result=" in r[4]]


async def one_result(env, sid: str, tid: str) -> list[str]:
    """The result line of an upload, once it is there: one start line, one result line."""
    await until(lambda: results(env, sid, tid))
    got = results(env, sid, tid)
    assert len(got) == 1 and len(starts(env, sid, tid)) == 1, (starts(env, sid, tid), got)
    return got[0]


def is_error(row: list[str], tid: str, name: str = ALICE) -> None:
    """A failed result in the usual form, with some text of an error and nothing after it."""
    assert row[2] == name, row
    assert re.fullmatch(rf"path={re.escape(path_of(tid + '.bin'))} result=error error={VALUE}", row[4]), row


def is_ok(row: list[str], tid: str, name: str = ALICE) -> None:
    assert row[2] == name and row[4] == f"path={path_of(tid + '.bin')} result=ok", row


def is_refusal(row: list[str], tid: str, text: str, name: str = ALICE, real: str | None = None) -> None:
    """The PC's own error."""
    tail = f" real_path={quote_value(real)}" if real else ""
    assert row[2] == name and row[4] == f"path={path_of(tid + '.bin')} result=error error={quote_value(text)}{tail}", row


async def settle(env) -> None:
    """Time for what must NOT happen (a second line, a second place given back) to show itself."""
    await env.on_relay_loop(lambda: asyncio.sleep(0.2))


async def still_one_each(env, sid: str, *tids: str) -> None:
    await settle(env)
    for tid in tids:
        assert len(results(env, sid, tid)) == 1 and len(starts(env, sid, tid)) == 1, results(env, sid, tid)


# ------------------------------------------------------------------ uploads

async def seated(env) -> tuple:
    """(daemon, the PC's side of uploads, viewer, its place, the session, its id)."""
    d, data, v, p = await watching(env)
    return d, Pc(d), v, p, session_of(env, data), data["session_id"]


async def opened(pc: Pc, v, tid: str) -> None:
    """One upload that the relay holds open: the PC has the request, no data is sent."""
    await v.send(put_msg(tid))
    await pc.asked(tid)
    await round_trip(v)


async def whole(pc: Pc, v, tid: str) -> None:
    """One upload whose data is with the PC and waits for its confirmation."""
    await sent_whole(pc, v, tid)
    await round_trip(v)


async def whole_empty(pc: Pc, v, tid: str) -> None:
    """An empty file that waits for the PC's confirmation."""
    await v.send(put_msg(tid, size=0))
    await pc.d.wait_for(lambda: tid in pc.complete, 10)
    await round_trip(v)


async def pc_answers(pc: Pc, tid: str, answer: str) -> None:
    if answer == "ok":
        await pc.confirm(tid)
    else:
        await pc.d._res(pc.d.uploads[tid]["req"], ok=False, error=REDIRECTED, real_path="E:\\Data")


def is_answer(row: list[str], tid: str, answer: str, name: str = ALICE) -> None:
    if answer == "ok":
        is_ok(row, tid, name)
    else:
        is_refusal(row, tid, REDIRECTED, name, real="E:\\Data")


async def end_session(how: str, env, d, v, sid: str) -> None:
    if how == "pc":
        await d.end_session()
    elif how == "operator":
        r = await env.tool("support_session_close", {"session_id": sid})
        assert not r["isError"], r["text"]
    elif how == "viewer_end":
        await v.send({"t": "end"})
    elif how == "tunnel_loss":
        await d.close()
    else:
        assert how == "relay_stop"
        await env.on_relay_loop(env.relay.sessions.stop)
    await until(lambda: any(r[3] == "SESSION_END" for r in rows(env, sid)))


def before_the_end(env, sid: str, *found: list[str]) -> None:
    """SESSION_END is the last line of the session, and these lines are in front of it."""
    all_rows = rows(env, sid)
    assert all_rows[-1][3] == "SESSION_END" and [r[3] for r in all_rows].count("SESSION_END") == 1, all_rows[-4:]
    for row in found:
        assert all_rows.index(row) < len(all_rows) - 1, row


# ------------------------------------------------------------------ one line for each way an upload fails

@pytest.mark.parametrize("data, offset, text", [(b"c", 2, CHUNK_TEXT), (b"abcd", 0, CHUNK_TEXT), (b"a", 0, SHORT_TEXT)],
                         ids=["out_of_order", "over_the_declared_size", "last_before_the_declared_size"])
def test_a_chunk_that_breaks_the_rules_gets_one_result_line(env, data, offset, text):
    async def go():
        d, pc, v, p, _s, sid = await seated(env)
        (tid,) = new_ids(1)
        await opened(pc, v, tid)
        await send_data(v, tid, data, offset)
        await send_data(v, tid, data, offset)  # the upload is gone: nothing more is said of it
        await v.wait(lambda: done_of(v, tid), 10)
        is_error(await one_result(env, sid, tid), tid)
        await round_trip(v)
        assert [(m["ok"], m["error"]) for m in done_of(v, tid)] == [(False, text)] and p.uploads == 0
        await v.ws.close()
        await until(lambda: not p.viewers)
        await still_one_each(env, sid, tid)
        assert p.uploads == 0
        await d.close()
    run(go())


def test_a_chunk_that_cannot_reach_the_pc_gets_one_result_line(env, monkeypatch):
    async def go():
        d, pc, v, p, s, sid = await seated(env)
        (tid,) = new_ids(1)
        await opened(pc, v, tid)

        async def gone(data):
            raise TunnelClosed("gone")
        monkeypatch.setattr(s.tunnel, "send_bytes", gone)
        await send_data(v, tid)
        await v.wait(lambda: done_of(v, tid), 10)
        assert [(m["ok"], m["error"]) for m in done_of(v, tid)] == [(False, OFFLINE_TEXT)]
        is_error(await one_result(env, sid, tid), tid)
        await until(lambda: p.uploads == 0)
        await v.ws.close()
        await until(lambda: not p.viewers)
        await still_one_each(env, sid, tid)
        assert p.uploads == 0
        await d.close()
    run(go())


@pytest.mark.parametrize("why", ["the_request_is_not_sent", "pc_offline", "session_not_active", "an_unexpected_error"])
def test_a_start_that_is_refused_gets_one_result_line(env, monkeypatch, why):
    async def go():
        d, _pc, v, p, s, sid = await seated(env)
        (tid,) = new_ids(1)
        if why == "the_request_is_not_sent":
            real, text = s.tunnel.send_json, OFFLINE_TEXT

            async def send_json(obj):  # the real send_request runs: the upload is on its result line when the send fails
                if obj.get("t") == "file_put":
                    raise TunnelClosed("gone")
                await real(obj)
            monkeypatch.setattr(s.tunnel, "send_json", send_json)
        else:
            exc, text = {"pc_offline": (SessionError("pc_offline", "PC is offline (tunnel closed)"), "PC is offline (tunnel closed)"),
                         "session_not_active": (SessionError("not_active", "session is not active"), "session is not active"),
                         "an_unexpected_error": (KeyError(UNEXPECTED), None)}[why]

            async def start(*args, **kwargs):
                raise exc
            monkeypatch.setattr(ops.Upload, "start", start)
        await v.send(put_msg(tid))
        if text is None:
            await closed_with(v, 1011)
        else:
            await v.wait(lambda: errors(v, "file_put"), 10)
            assert errors(v, "file_put") == [text]
        is_error(await one_result(env, sid, tid), tid)
        await until(lambda: p.uploads == 0)
        await v.ws.close()
        await until(lambda: not p.viewers)
        await still_one_each(env, sid, tid)
        assert p.uploads == 0 and UNEXPECTED not in env.journal()
        await d.close()
    run(go())


@pytest.mark.parametrize("error", [TunnelClosed("gone"), KeyError(UNEXPECTED)], ids=["pc_went_offline", "an_unexpected_error"])
def test_an_empty_file_that_fails_gets_one_result_line(env, monkeypatch, error):
    async def go():
        d, _pc, v, p, s, sid = await seated(env)
        (tid,) = new_ids(1)

        async def broken(data):
            raise error
        monkeypatch.setattr(s.tunnel, "send_bytes", broken)
        await v.send(put_msg(tid, size=0))
        if isinstance(error, TunnelClosed):
            await v.wait(lambda: errors(v, "file_put"), 10)
            assert errors(v, "file_put") == [OFFLINE_TEXT]
        else:
            await closed_with(v, 1011)
        is_error(await one_result(env, sid, tid), tid)
        await until(lambda: p.uploads == 0)
        await v.ws.close()
        await until(lambda: not p.viewers)
        await still_one_each(env, sid, tid)
        assert p.uploads == 0 and UNEXPECTED not in env.journal()
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["tab_closed", "connection_lost", "error_of_another_action", "error_of_a_chunk"])
def test_a_viewer_that_goes_away_gets_one_result_line_for_each_open_upload(env, monkeypatch, how):
    async def go():
        d, pc, v, p, s, sid = await seated(env)
        first, second = new_ids(2)
        await opened(pc, v, first)
        await opened(pc, v, second)
        await v.ws.send(frames.encode_chunk(second, 0, b"a", False))  # one of them is part of the way
        await round_trip(v)

        async def broken(*args):
            raise KeyError(UNEXPECTED)
        if how == "tab_closed":
            await v.ws.close()
        elif how == "connection_lost":
            v.ws.transport.abort()
        elif how == "error_of_another_action":
            monkeypatch.setattr(ops, "clip_get", broken)
            await v.send({"t": "clip_fetch"})
            await closed_with(v, 1011)
        else:
            monkeypatch.setattr(s.tunnel, "send_bytes", broken)
            await send_data(v, first)
            await closed_with(v, 1011)
        for tid in (first, second):
            is_error(await one_result(env, sid, tid), tid)
        await until(lambda: p.uploads == 0)
        await still_one_each(env, sid, first, second)
        assert p.uploads == 0 and UNEXPECTED not in env.journal() and s.state == "active"
        await d.close()
    run(go())


def test_two_tabs_that_use_the_same_transfer_id_get_one_line_each(env):
    async def go():
        d, _pc, v, p, _s, sid = await seated(env)
        w = await resumed(env, v)
        (tid,) = new_ids(1)
        for viewer, leaf in ((v, "one.bin"), (w, "two.bin")):
            await viewer.send({**put_msg(tid), "name": leaf})
            await round_trip(viewer)

        def of(leaf):
            return [r[4] for r in rows(env, sid) if r[3] == "FILE_PUT" and f"\\{leaf} result=" in r[4]]
        await v.ws.close()
        await until(lambda: of("one.bin"))
        await settle(env)
        assert not of("two.bin")  # the other tab's upload goes on
        await w.ws.close()
        await until(lambda: of("two.bin"))
        await until(lambda: p.uploads == 0)
        await settle(env)
        for leaf in ("one.bin", "two.bin"):
            (line,) = of(leaf)
            assert line.startswith(f"path={path_of(leaf)} result=error error="), line
        assert p.uploads == 0
        await d.close()
    run(go())


def test_finished_uploads_have_one_line_each_and_give_their_place_back(env):
    async def go():
        d, pc, v, p, _s, sid = await seated(env)
        taken, refused, empty = new_ids(3)
        await whole(pc, v, taken)
        await whole(pc, v, refused)
        await whole_empty(pc, v, empty)
        await send_data(v, empty, b"")  # the page sends one empty chunk too
        await pc.confirm(taken)
        await pc.refuse(refused)
        await pc.confirm(empty)
        is_ok(await one_result(env, sid, taken), taken)
        is_refusal(await one_result(env, sid, refused), refused, EXISTS)
        is_ok(await one_result(env, sid, empty), empty)
        await until(lambda: p.uploads == 0)
        await end_session("operator", env, d, v, sid)
        await still_one_each(env, sid, taken, refused, empty)
        before_the_end(env, sid)
        assert p.uploads == 0
        await d.close()
    run(go())


# ------------------------------------------------------------------ a place leaves, a session ends

@pytest.mark.parametrize("how", ["session_close", "viewer_end"])
def test_a_place_that_leaves_writes_its_results_first(env, how):
    async def go():
        d, _pc_id, a, b = await two(env)
        pc, sid = Pc(d), a["session_id"]
        s = session_of(env, a)
        va = await attach(env, ticket_of(a))
        vb = await attach(env, ticket_of(b))
        await va.wait(lambda: va.of("attached"), 10)
        await vb.wait(lambda: vb.of("attached"), 10)
        pa, pb = (s.participants[x.of("attached")[0]["participant_id"]] for x in (va, vb))
        kept_open, kept_whole, unsent, waiting, empty, orphan = new_ids(6)
        await opened(pc, va, kept_open)
        await whole(pc, va, kept_whole)
        tab = await resumed(env, vb)
        await whole(pc, tab, orphan)  # sent whole by a tab that is closed afterwards
        await tab.ws.close()
        await until(lambda: len(pb.viewers) == 1)
        await opened(pc, vb, unsent)
        await whole(pc, vb, waiting)
        await whole_empty(pc, vb, empty)
        if how == "session_close":
            r = await env.tool("support_session_close", {"session_id": sid}, user=OP_BOB)
            assert not r["isError"], r["text"]
        else:
            await vb.send({"t": "end"})

        def leaves():
            return [r for r in rows(env, sid) if r[3] == "PARTICIPANT_LEAVE"]
        await until(leaves)
        bobs = (unsent, waiting, empty, orphan)
        all_rows = rows(env, sid)
        at = all_rows.index(leaves()[0])
        for tid in bobs:
            line = await one_result(env, sid, tid)
            is_error(line, tid, BOB)
            assert line in all_rows and all_rows.index(line) < at, (tid, all_rows[at:])
        assert not results(env, sid, kept_open) and not results(env, sid, kept_whole)  # the other place's go on
        for tid in (waiting, empty, orphan):  # the PC's late word changes nothing
            await pc.confirm(tid)
        await until(lambda: pb.uploads == 0)
        await still_one_each(env, sid, *bobs)
        assert pb.uploads == 0 and pa.uploads == 2 and s.state == "active"
        await send_data(va, kept_open)
        await pc.d.wait_for(lambda: kept_open in pc.complete, 10)
        await pc.confirm(kept_open)
        await pc.confirm(kept_whole)
        for tid in (kept_open, kept_whole):
            is_ok(await one_result(env, sid, tid), tid)
        await until(lambda: pa.uploads == 0)
        await va.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["pc", "operator", "viewer_end", "tunnel_loss", "relay_stop"])
def test_the_end_of_a_session_writes_the_results_first(env, how):
    async def go():
        d, pc, v, p, _s, sid = await seated(env)
        unsent, waiting, empty, orphan = new_ids(4)
        tab = await resumed(env, v)
        await whole(pc, tab, orphan)  # sent whole by a tab that is closed afterwards
        await tab.ws.close()
        await until(lambda: len(p.viewers) == 1)
        await opened(pc, v, unsent)
        await whole(pc, v, waiting)
        await whole_empty(pc, v, empty)
        await end_session(how, env, d, v, sid)
        tids = (unsent, waiting, empty, orphan)
        found = []
        for tid in tids:
            line = await one_result(env, sid, tid)
            is_error(line, tid)
            found.append(line)
        before_the_end(env, sid, *found)
        if how in ("pc", "operator", "viewer_end"):  # the tunnel stands: the PC's late word changes nothing
            for tid in (waiting, empty, orphan):
                await pc.confirm(tid)
        await until(lambda: p.uploads == 0)
        await still_one_each(env, sid, *tids)
        before_the_end(env, sid)
        assert p.uploads == 0
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("sent", [True, False], ids=["then_goes_out", "then_fails"])
@pytest.mark.parametrize("chunk", ["last", "not_last", "of_an_empty_file"])
def test_a_chunk_still_on_its_way_when_the_session_ends_has_one_line(env, monkeypatch, chunk, sent):
    async def go():
        d, pc, v, p, s, sid = await seated(env)
        (tid,) = new_ids(1)
        if chunk != "of_an_empty_file":
            await opened(pc, v, tid)
        real, entered, gate = s.tunnel.send_bytes, threading.Event(), asyncio.Event()

        async def held(data):
            entered.set()
            await gate.wait()
            if not sent:
                raise TunnelClosed("gone")
            await real(data)
        monkeypatch.setattr(s.tunnel, "send_bytes", held)
        if chunk == "of_an_empty_file":
            await v.send(put_msg(tid, size=0))
        else:
            await v.ws.send(frames.encode_chunk(tid, 0, b"abc" if chunk == "last" else b"a", chunk == "last"))
        await until(entered.is_set)
        await end_session("operator", env, d, v, sid)
        line = await one_result(env, sid, tid)
        is_error(line, tid)
        before_the_end(env, sid, line)
        env.loop.call_soon_threadsafe(gate.set)
        await settle(env)
        await pc.confirm(tid)
        await until(lambda: p.uploads == 0)
        await still_one_each(env, sid, tid)
        before_the_end(env, sid)
        assert p.uploads == 0
        await v.ws.close()
        await d.close()
    run(go())


def hold_the_desktop_lookup(d) -> tuple[list, object]:
    """The PC does not answer the relay's Desktop lookup until the test sends what is held."""
    real, held = d._res, []

    async def res(req, ok=True, **fields):
        if req["t"] == "exec":
            held.append((req, fields))
            return
        await real(req, ok, **fields)
    d._res = res
    return held, real


def no_destination(tid: str) -> dict:
    return {k: x for k, x in put_msg(tid).items() if k != "dest_dir"}


def test_a_session_that_ends_during_the_desktop_lookup_stays_ended_in_the_journal(env):
    async def go():
        d, _pc, v, p, _s, sid = await seated(env)
        held, answer = hold_the_desktop_lookup(d)
        (tid,) = new_ids(1)
        await v.send(no_destination(tid))
        await d.wait_for(lambda: held, 10)
        await end_session("operator", env, d, v, sid)
        await answer(held[0][0], **held[0][1])
        await until(lambda: p.uploads == 0)
        await settle(env)
        assert len(starts(env, sid, tid)) == len(results(env, sid, tid)) <= 1
        before_the_end(env, sid)
        assert p.uploads == 0
        await v.ws.close()
        await d.close()
    run(go())


def test_a_place_that_leaves_during_the_desktop_lookup_has_no_start_line_without_a_result(env):
    async def go():
        d, _pc_id, a, b = await two(env)
        sid = a["session_id"]
        s = session_of(env, a)
        vb = await attach(env, ticket_of(b))
        await vb.wait(lambda: vb.of("attached"), 10)
        pb = s.participants[vb.of("attached")[0]["participant_id"]]
        held, answer = hold_the_desktop_lookup(d)
        (tid,) = new_ids(1)
        await vb.send(no_destination(tid))
        await d.wait_for(lambda: held, 10)
        r = await env.tool("support_session_close", {"session_id": sid}, user=OP_BOB)
        assert not r["isError"], r["text"]
        await answer(held[0][0], **held[0][1])
        await until(lambda: pb.uploads == 0)
        await settle(env)
        assert len(starts(env, sid, tid)) == len(results(env, sid, tid)) <= 1
        assert pb.uploads == 0 and s.state == "active"
        await d.close()
    run(go())


# ------------------------------------------------------------------ the PC's answer wins

@pytest.mark.parametrize("answer", ["ok", "error"])
@pytest.mark.parametrize("then", ["tab_closed", "session_end", "bad_chunk", "next_file"])
def test_an_answer_of_the_pc_before_the_data_was_complete_is_the_result(env, then, answer):
    async def go():
        d, pc, v, p, _s, sid = await seated(env)
        tid, other = new_ids(2)
        await opened(pc, v, tid)
        await pc_answers(pc, tid, answer)
        await round_trip(v)  # the relay has the answer
        if then == "tab_closed":
            await v.ws.close()
        elif then == "session_end":
            await end_session("operator", env, d, v, sid)
        elif then == "bad_chunk":
            await send_data(v, tid, b"c", offset=2)
        else:
            await opened(pc, v, other)
        line = await one_result(env, sid, tid)
        is_answer(line, tid, answer)
        if then == "session_end":
            before_the_end(env, sid, line)
        await v.ws.close()
        await until(lambda: p.uploads == 0)
        await still_one_each(env, sid, tid)
        assert p.uploads == 0
        await d.close()
    run(go())


@pytest.mark.parametrize("answer", ["ok", "error"])
def test_an_answer_of_the_pc_right_before_the_session_ends_is_the_result(env, answer):
    async def go():
        d, pc, v, p, _s, sid = await seated(env)
        (tid,) = new_ids(1)
        await whole(pc, v, tid)
        await pc_answers(pc, tid, answer)
        await end_session("pc", env, d, v, sid)  # on the same socket: the relay reads the answer first
        line = await one_result(env, sid, tid)
        is_answer(line, tid, answer)
        before_the_end(env, sid, line)
        await until(lambda: p.uploads == 0)
        await still_one_each(env, sid, tid)
        assert p.uploads == 0
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("answer", ["ok", "error"])
def test_an_answer_of_the_pc_while_the_request_is_still_being_sent_is_the_result(env, monkeypatch, answer):
    async def go():
        d, pc, v, p, s, sid = await seated(env)
        (tid,) = new_ids(1)
        real, gate = s.tunnel.send_json, asyncio.Event()

        async def held(obj):
            await real(obj)  # the PC has the request, the send has not returned yet
            if obj.get("t") == "file_put":
                await gate.wait()
        monkeypatch.setattr(s.tunnel, "send_json", held)
        await v.send(put_msg(tid))
        await pc.asked(tid)
        await pc_answers(pc, tid, answer)
        await end_session("pc", env, d, v, sid)  # on the same socket: the relay reads the answer first
        line = await one_result(env, sid, tid)
        is_answer(line, tid, answer)
        before_the_end(env, sid, line)
        env.loop.call_soon_threadsafe(gate.set)
        await settle(env)
        await v.ws.close()
        await until(lambda: p.uploads == 0)
        await still_one_each(env, sid, tid)
        before_the_end(env, sid)
        assert p.uploads == 0
        await d.close()
    run(go())


# ------------------------------------------------------------------ a closed tab

@pytest.mark.parametrize("answer", ["ok", "error"])
def test_a_closed_tab_leaves_its_sent_upload_to_the_pc(env, answer):
    async def go():
        d, pc, v, p, s, sid = await seated(env)
        unsent, waiting = new_ids(2)
        await opened(pc, v, unsent)
        await whole(pc, v, waiting)
        await v.ws.close()
        is_error(await one_result(env, sid, unsent), unsent)  # the tab's end has been handled
        await settle(env)
        await until(lambda: p.uploads == 1)
        assert not results(env, sid, waiting) and s.state == "active"
        await pc_answers(pc, waiting, answer)
        is_answer(await one_result(env, sid, waiting), waiting, answer)
        await until(lambda: p.uploads == 0)
        await still_one_each(env, sid, unsent, waiting)
        assert p.uploads == 0
        await d.close()
    run(go())


# ------------------------------------------------------------------ a result line that cannot be written

def refuse_result_lines(env, monkeypatch) -> list[str]:
    """The journal takes every line but the result of a FILE_PUT; returns what it refused."""
    real, refused = env.relay.journal.append, []

    def append(pc_name, pc_id, session_id, operator, event, detail="", **kw):
        if event == "FILE_PUT" and " result=" in detail:
            refused.append(detail)
            raise JournalError("journal not writable (OSError)")
        return real(pc_name, pc_id, session_id, operator, event, detail, **kw)
    monkeypatch.setattr(env.relay.journal, "append", append)
    return refused


@pytest.mark.parametrize("how, text", [("bad_chunk", CHUNK_TEXT), ("short_chunk", SHORT_TEXT), ("pc_gone", OFFLINE_TEXT), ("pc_refused", EXISTS)])
def test_a_result_line_that_cannot_be_written_ends_the_session(env, monkeypatch, how, text):
    async def go():
        d, pc, v, p, s, sid = await seated(env)
        (tid,) = new_ids(1)
        if how == "pc_refused":
            await whole(pc, v, tid)
        else:
            await opened(pc, v, tid)
        refused = refuse_result_lines(env, monkeypatch)
        if how == "bad_chunk":
            await send_data(v, tid, b"c", offset=2)
        elif how == "short_chunk":
            await send_data(v, tid, b"a")
        elif how == "pc_gone":
            async def gone(data):
                raise TunnelClosed("gone")
            monkeypatch.setattr(s.tunnel, "send_bytes", gone)
            await send_data(v, tid)
        else:
            await pc.refuse(tid)
        await v.wait(lambda: done_of(v, tid), 10)
        assert [(m["ok"], m["error"]) for m in done_of(v, tid)] == [(False, text)]
        await until(lambda: s.state == "ended" and any(r[3] == "SESSION_END" for r in rows(env, sid)))
        assert s.end_reason == "journal_failed" and refused
        await until(lambda: p.uploads == 0)
        await settle(env)
        assert p.uploads == 0 and not results(env, sid, tid)
        before_the_end(env, sid)
        await v.ws.close()
        await d.close()
    run(go())


def test_a_session_ends_although_its_result_lines_cannot_be_written(env, monkeypatch):
    async def go():
        d, pc, v, p, s, sid = await seated(env)
        unsent, waiting = new_ids(2)
        await opened(pc, v, unsent)
        await whole(pc, v, waiting)
        refused = refuse_result_lines(env, monkeypatch)
        await end_session("pc", env, d, v, sid)
        await pc.confirm(waiting)
        await until(lambda: p.uploads == 0)
        await settle(env)
        assert p.uploads == 0 and s.state == "ended" and refused
        before_the_end(env, sid)
        await v.ws.close()
        await d.close()
    run(go())
