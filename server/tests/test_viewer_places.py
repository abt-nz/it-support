# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Viewer connections after their login (PROTOCOL.md): how many a place and a link take, which place counts, the refusal
of an automatic reconnect after attachments the relay had to end, and the largest message of a viewer."""
from __future__ import annotations

import asyncio
import json
import logging
import time

import pytest
import websockets

from conftest import new_daemon, run
from it_support import ops, sessions, viewer_ws, wsguard
from test_prelogin_raw import TEXT, RawWs, frame, header, padded_json, until
from test_viewer import Viewer, open_quiet, ticket_of
from test_viewer_sender import break_sender, closed_with, link_ticket, log_lines, on_loop, session_of

KIB, MIB = 1024, 1024 * 1024
MARK = {"reconnect": True}


@pytest.fixture()
def env(env_factory):
    """Sessions here may stay without a screen stream for as long as a test takes."""
    return env_factory(settings={"stream_start_s": 60.0})


async def send_first(env, msg: dict) -> Viewer:
    ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
    await ws.send(json.dumps(msg))
    return Viewer(ws)


async def attached(env, msg: dict) -> Viewer:
    v = await send_first(env, msg)
    await v.wait(lambda: v.of("attached"), 10)
    return v


async def refused(env, msg: dict, reason: str = "rate_limited") -> None:
    v = await send_first(env, msg)
    await v.wait(lambda: v.closed.is_set(), 10)
    assert v.of("error") == [{"t": "error", "reason": reason}] and not v.of("attached"), v.msgs
    assert v.ws.close_code == 1013


def by_ticket(ticket: str, secret: str | None = None) -> dict:
    return {"t": "attach", "ticket": ticket, **({"link_secret": secret} if secret else {})}


def place_of(env, data, pid: str | None = None) -> sessions.Participant:
    s = session_of(env, data)
    if pid is not None:
        return s.participants[pid]
    (p,) = s.live_participants()
    return p


async def ai_open(env, d_pc_id: str) -> dict:
    r = await env.tool("support_session_open", {"pc": d_pc_id, "purpose": "viewer places", "kind": "ai"})
    assert not r["isError"], r["text"]
    return r["data"]


async def ai_link_ticket(env, data) -> str:
    r = await env.tool("support_session_link", {"session_id": data["session_id"], "kind": "ai"})
    assert not r["isError"], r["text"]
    return ticket_of(r["data"])


# ------------------------------------------------------------------ eight per place and per link

def test_a_ninth_viewer_of_a_place_is_refused_and_its_ticket_is_kept(env):
    assert sessions.VIEWERS_PER_PLACE == 8

    async def go():
        d, _pc, data = await open_quiet(env)
        p = place_of(env, data)
        viewers = [await attached(env, by_ticket(await link_ticket(env, data))) for _ in range(8)]
        assert len(p.seats) == 8
        ticket = await link_ticket(env, data)
        links = len(env.relay.sessions.links)
        await refused(env, by_ticket(ticket))
        assert ticket in env.relay.sessions.tickets and len(env.relay.sessions.links) == links and len(p.seats) == 8
        await viewers[0].ws.close()
        await until(lambda: len(p.seats) == 7)
        viewers[0] = await attached(env, by_ticket(ticket))
        assert len(p.seats) == 8 and ticket not in env.relay.sessions.tickets
        for v in viewers:
            await v.ws.close()
        await d.close()
    run(go())


def test_a_link_takes_eight_connections_waiting_and_attached_together(env):
    async def go():
        d, _pc, data = await open_quiet(env)
        s, old = session_of(env, data), place_of(env, data)
        v = await attached(env, by_ticket(ticket_of(data)))
        msg = by_ticket(ticket_of(data), v.of("attached")[0]["link_secret"])
        await v.ws.close()
        await d.end_session("client_abort")  # ended on the PC side: the viewer link stays
        await until(lambda: s.state == "ended")
        (link,) = env.relay.sessions.links.values()
        await until(lambda: not link.seats)
        parked = []
        for _ in range(8):
            w = await send_first(env, msg)
            await w.wait(lambda: w.of("link_ended"), 10)
            parked.append(w)
        assert len(link.seats) == 8 and not old.seats  # a parked connection counts toward its link only
        await refused(env, msg)
        await parked[0].send({"t": "reopen"})
        await parked[0].wait(lambda: parked[0].of("attached"), 10)
        assert len(link.seats) == 8
        await refused(env, msg)
        await parked[1].ws.close()
        await until(lambda: len(link.seats) == 7)
        parked[1] = await attached(env, msg)
        assert len(link.seats) == 8
        for w in parked:
            await w.ws.close()
        await until(lambda: not link.seats)
        await d.close()
    run(go())


def test_a_ninth_resume_is_refused(env):
    async def go():
        d, _pc, data = await open_quiet(env)
        p = place_of(env, data)
        viewers = [await attached(env, by_ticket(ticket_of(data)))]
        resume = {"t": "resume", "resume_token": viewers[0].of("attached")[0]["resume_token"]}
        viewers += [await attached(env, resume) for _ in range(7)]
        (link,) = env.relay.sessions.links.values()
        assert len(p.seats) == 8 and link.viewers == 1 and len(link.seats) == 1  # a resume names no link
        await refused(env, resume)
        assert len(p.seats) == 8 and link.viewers == 1
        for v in viewers:
            await v.ws.close()
        await until(lambda: not p.seats)
        await d.close()
    run(go())


@pytest.mark.parametrize("by", ["the_tab", "the_relay"])
def test_a_place_is_free_as_soon_as_the_connection_is_gone(env, monkeypatch, by):
    monkeypatch.setattr(sessions, "VIEWERS_PER_PLACE", 1)

    async def go():
        entered, release = [], asyncio.Event()

        async def held(s, p, events):  # input holds the reader; the clipboard runs beside it
            entered.append(1)
            await release.wait()
        monkeypatch.setattr(ops, "send_viewer_input", held)
        d, _pc, data = await open_quiet(env)
        s, p = session_of(env, data), place_of(env, data)
        v = await attached(env, by_ticket(ticket_of(data)))
        (sv,) = await on_loop(env, lambda: set(s.viewers))
        (link,) = env.relay.sessions.links.values()
        await v.send({"t": "input", "ev": [{"k": "move", "x": 1, "y": 1}]})
        await until(lambda: entered)
        try:
            if by == "the_tab":
                await v.ws.close()
            else:
                await on_loop(env, lambda: break_sender(sv))
                await closed_with(v, 1011)
            await until(lambda: not p.seats)
            assert link.viewers == 1  # the cleanup of the first one is still under way
            v2 = await attached(env, by_ticket(await link_ticket(env, data)))
            assert len(p.seats) == 1
            await v2.ws.close()
        finally:
            env.loop.call_soon_threadsafe(release.set)
        await until(lambda: link.viewers == 0)
        await d.close()
    run(go())


# ------------------------------------------------------------------ the place that counts

def test_the_viewers_of_an_ai_link_count_at_the_operators_own_place(env, monkeypatch):
    monkeypatch.setattr(sessions, "VIEWERS_PER_PLACE", 2)

    async def go():
        d, pc_id = await new_daemon(env)
        d.stream_allowed = False
        await d.connect()
        data = await ai_open(env, pc_id)
        s = session_of(env, data)
        v1 = await attached(env, by_ticket(ticket_of(data)))
        a = v1.of("attached")[0]
        assert a["kind"] == "manual", a
        own = place_of(env, data, a["participant_id"])
        (ai,) = [p for p in s.live_participants() if p.kind == "ai"]
        assert (len(ai.seats), len(own.seats)) == (0, 1)
        msg = by_ticket(ticket_of(data), a["link_secret"])
        v2 = await attached(env, msg)
        assert (len(ai.seats), len(own.seats)) == (0, 2)
        fresh = await ai_link_ticket(env, data)
        await refused(env, by_ticket(fresh))
        assert fresh in env.relay.sessions.tickets
        await v1.ws.close()
        await v2.ws.close()
        await until(lambda: not own.seats)

        # after a reopen the new place counts
        await d.end_session("client_abort")
        await until(lambda: s.state == "ended")
        v3 = await send_first(env, msg)
        await v3.wait(lambda: v3.of("link_ended"), 10)
        await v3.send({"t": "reopen"})
        await v3.wait(lambda: v3.of("attached"), 10)
        b = v3.of("attached")[0]
        assert b["session_id"] != data["session_id"]
        new = env.relay.sessions.get(b["session_id"]).participants[b["participant_id"]]
        assert (len(new.seats), len(own.seats), len(ai.seats)) == (1, 0, 0)
        await v3.ws.close()
        await d.close()
    run(go())


async def held_join(env) -> tuple:
    """An AI session whose PC answers the join of the viewer's own place only when told: (daemon, data, asked, answer)."""
    d, pc_id = await new_daemon(env)
    d.stream_allowed = False
    await d.connect()
    asked, answer = asyncio.Event(), asyncio.Event()
    real = d._session_join

    async def held(m):
        asked.set()
        await answer.wait()
        await real(m)
    d._session_join = held
    return d, await ai_open(env, pc_id), asked, answer


def fill(place: sessions.Participant, count: int) -> None:
    """Take `count` places of `place`, as other connections would."""
    for _ in range(count):
        assert sessions.ViewerSeat().take_place(place)


def test_a_viewer_refused_at_its_new_own_place_leaves_no_place_behind(env):
    async def go():
        d, data, asked, answer = await held_join(env)
        s = session_of(env, data)
        ai = place_of(env, data)
        v = await send_first(env, by_ticket(ticket_of(data)))
        await asyncio.wait_for(asked.wait(), 10)
        (own,) = await on_loop(env, lambda: [p for p in s.participants.values() if p.kind == "manual"])
        assert await on_loop(env, lambda: len(ai.seats)) == 1  # it waits at the AI place
        await on_loop(env, lambda: fill(own, 8))
        answer.set()
        await v.wait(lambda: v.closed.is_set(), 10)
        assert v.of("error") == [{"t": "error", "reason": "rate_limited"}] and v.ws.close_code == 1013
        await until(lambda: own.state == "left")
        assert s.state == "active" and ai.state == "active" and not ai.seats and not env.relay.sessions.links
        await d.close()
    run(go())


def test_a_refusal_keeps_an_own_place_that_has_a_viewer(env, monkeypatch):
    monkeypatch.setattr(sessions, "VIEWERS_PER_PLACE", 2)

    async def go():
        d, data, asked, answer = await held_join(env)
        s = session_of(env, data)
        ai = place_of(env, data)
        first, second = ticket_of(data), await ai_link_ticket(env, data)
        v1 = await send_first(env, by_ticket(first))
        await asyncio.wait_for(asked.wait(), 10)
        v2 = await send_first(env, by_ticket(second))
        await until(lambda: len(ai.seats) == 2)
        (own,) = await on_loop(env, lambda: [p for p in s.participants.values() if p.kind == "manual"])
        await on_loop(env, lambda: fill(own, 1))  # room for one of the two
        answer.set()
        for v in (v1, v2):
            await v.wait(lambda: v.of("attached") or v.closed.is_set(), 10)
        winner, loser = (v1, v2) if v1.of("attached") else (v2, v1)
        await loser.wait(lambda: loser.closed.is_set(), 10)
        assert winner.of("attached") and loser.of("error") == [{"t": "error", "reason": "rate_limited"}]
        await until(lambda: not ai.seats and len(env.relay.sessions.links) == 1)
        assert own.state == "active" and len(own.seats) == 2 and len(own.viewers) == 1 and not d.leaves
        await winner.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ attachments the relay had to end

async def server_side(env, ws: RawWs):
    """The relay's connection object of this client."""
    port = ws.writer.get_extra_info("sockname")[1]

    def find():
        return next(c for c in env.server.server_state.connections if hasattr(c, "guard") and c.client and c.client[1] == port)
    return await on_loop(env, find)


async def raw_attached(env, msg: dict) -> tuple:
    """(client, the relay's connection) of a viewer that is attached."""
    ws = await RawWs.open(env.port, "/viewer/ws")
    await ws.send_json(msg)
    await ws.json_of("attached")
    return ws, await server_side(env, ws)


async def cut_off(env, msg: dict, how: str = "ping") -> None:
    """One attachment that the relay ends itself: no answer to its ping, or an abort."""
    ws, proto = await raw_attached(env, msg)
    await on_loop(env, proto.keepalive_timeout if how == "ping" else lambda: proto.guard.abort_in(0))
    await until(lambda: proto not in env.server.server_state.connections)
    ws.close()


async def strikes(env, msg: dict, place: sessions.Participant, count: int = 5) -> None:
    for i in range(count):
        await cut_off(env, {**msg, **MARK}, "ping" if i % 2 == 0 else "abort")
        assert await on_loop(env, lambda: place.cut_offs) == i + 1
    await until(lambda: not place.seats)


async def seen_once(env, data) -> tuple[dict, dict]:
    """One ordinary attachment, closed by the tab: the first messages of an attach by the link and of a resume."""
    v = await attached(env, by_ticket(ticket_of(data)))
    a = v.of("attached")[0]
    await v.ws.close()
    p, s = place_of(env, data), session_of(env, data)
    await until(lambda: not p.seats and not s.viewers)
    return by_ticket(ticket_of(data), a["link_secret"]), {"t": "resume", "resume_token": a["resume_token"]}


@pytest.mark.parametrize("by", ["link", "resume"])
def test_a_marked_reconnect_is_refused_after_five_cut_off_attachments(env, caplog, by):
    assert viewer_ws.MAX_CUT_OFFS == 5 and viewer_ws.CUT_OFF_ATTACH_S == 90
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        d, _pc, data = await open_quiet(env)
        p = place_of(env, data)
        link_msg, resume_msg = await seen_once(env, data)
        msg = link_msg if by == "link" else resume_msg
        await strikes(env, msg, p)
        await refused(env, {**msg, **MARK}, "unstable")
        assert p.cut_offs == 5 and not p.seats
        assert len(log_lines(caplog, "viewer refused", "unstable")) == 1
        fresh = await link_ticket(env, data)
        await refused(env, {**by_ticket(fresh), **MARK}, "unstable")
        assert fresh in env.relay.sessions.tickets  # nothing is spent
        v = await attached(env, msg)  # without the mark: the count starts anew
        assert p.cut_offs == 0
        await v.ws.close()
        await until(lambda: not p.seats)
        v2 = await attached(env, {**msg, **MARK})
        await v2.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("value", [1, "true"], ids=["a_number", "a_string"])
def test_only_the_json_value_true_is_the_mark(env, value):
    async def go():
        d, _pc, data = await open_quiet(env)
        p = place_of(env, data)
        _link_msg, msg = await seen_once(env, data)
        await strikes(env, msg, p)
        v = await attached(env, {**msg, "reconnect": value})
        assert p.cut_offs == 0
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["closed_by_the_tab", "closed_with_1011", "long_attached"])
def test_an_attachment_that_ends_otherwise_starts_the_count_anew(env, monkeypatch, how):
    async def go():
        d, _pc, data = await open_quiet(env)
        s, p = session_of(env, data), place_of(env, data)
        _link_msg, msg = await seen_once(env, data)
        await strikes(env, msg, p, 4)
        if how == "long_attached":
            monkeypatch.setattr(viewer_ws, "CUT_OFF_ATTACH_S", 0.0)  # as if it had lasted long enough
            await cut_off(env, {**msg, **MARK})
        else:
            v = await attached(env, {**msg, **MARK})  # four do not refuse
            if how == "closed_by_the_tab":
                await v.ws.close()
            else:
                (sv,) = await on_loop(env, lambda: set(s.viewers))
                await on_loop(env, lambda: break_sender(sv))
                await closed_with(v, 1011)
        await until(lambda: not p.seats)
        assert await on_loop(env, lambda: p.cut_offs) == 0
        v2 = await attached(env, {**msg, **MARK})
        await v2.ws.close()
        await d.close()
    run(go())


def test_the_time_to_the_decision_to_close_counts_not_the_time_to_the_abort(env, monkeypatch):
    monkeypatch.setattr(wsguard, "LOGGED_IN_CLOSE_S", 1.5)

    async def go():
        d, _pc, data = await open_quiet(env)
        s, p = session_of(env, data), place_of(env, data)
        _link_msg, msg = await seen_once(env, data)
        ws, proto = await raw_attached(env, msg)
        (sv,) = await on_loop(env, lambda: set(s.viewers))

        def decide():
            proto.transport.write(bytes(32 * MIB))  # the peer does not read: the close cannot finish
            sv.attached_at = time.monotonic() - (viewer_ws.CUT_OFF_ATTACH_S - 1.0)  # decided under the limit, gone over it
            proto.keepalive_timeout()
        await on_loop(env, decide)
        await until(lambda: proto not in env.server.server_state.connections)
        assert await on_loop(env, lambda: p.cut_offs) == 1
        ws.close()
        await d.close()
    run(go())


def test_a_tab_without_the_mark_is_never_refused(env):
    async def go():
        d, _pc, data = await open_quiet(env)
        p = place_of(env, data)
        _link_msg, msg = await seen_once(env, data)
        for _ in range(10):
            await cut_off(env, msg)
            assert await on_loop(env, lambda: p.cut_offs) == 1
        v = await attached(env, msg)
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ the message of a viewer

def test_the_largest_message_of_an_attached_viewer_is_8_mib(env):
    assert viewer_ws.MAX_MESSAGE == 8 * MIB and wsguard.LOGGED_IN_MAX_MESSAGE == 16 * MIB

    async def go():
        d, _pc, data = await open_quiet(env)
        ws, _proto = await raw_attached(env, by_ticket(ticket_of(data)))
        await ws.write(frame(TEXT, padded_json({"t": "noop"}, 8 * MIB)))  # accepted, and ignored
        await ws.send_json({"t": "clip_send", "text": "after the large one"})
        await d.wait_for(lambda: d.clipboard == "after the large one", 20)
        await ws.write(header(TEXT, 8 * MIB + 1))
        assert await ws.close_code() == 1009
        ws.close()
        await d.close()
    run(go())
