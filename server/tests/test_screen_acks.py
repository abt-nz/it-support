# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Flow control towards the PC: while a recorder of the tunnel is behind, the screen_ack frames wait, in order and for a
bounded time. The backlog is a number on the FakeRecorder; the tiles are sent by hand.

"Not acked" is checked after a command on the same tunnel has answered: an ack sent before it would have arrived first."""
from __future__ import annotations

import asyncio
import time

import pytest

from it_support import sessions
from conftest import FakeRecorder, new_daemon, run
from fake_daemon import FakeDaemon
from test_parallel_sessions_spec import mdaemon, recorder_of
from test_target_user_spec import open_ok
from test_viewer import attach, ticket_of
from test_viewer_link_reuse import starts

BEHIND = sessions.ACK_HOLD_BYTES + 1


@pytest.fixture()
def senv(env_factory, monkeypatch):
    """Sessions whose PC does not stream by itself; a held ack stays held until the test lets it go."""
    monkeypatch.setattr(sessions, "ACK_HOLD_MAX_S", 60.0)
    return env_factory(settings={"stream_start_s": 60.0})


async def open_quiet(env):
    d, pc_id = await new_daemon(env)
    d.stream_allowed = False
    await d.connect()
    r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "ack tests", "kind": "manual"})
    assert not r["isError"], r["text"]
    sid = r["data"]["session_id"]
    return d, pc_id, r["data"], recorder_of(sid)


def acked(d: FakeDaemon) -> list[int]:
    return [m["seq"] for m in d.acks_seen]


async def command(env, sid: str) -> None:
    r = await env.tool("support_clipboard_get", {"session_id": sid})
    assert not r["isError"], r["text"]


async def recorded(d: FakeDaemon, rec: FakeRecorder, *seqs: int) -> None:
    await d.wait_for(lambda: set(seqs) <= {t.seq for t in rec.tiles}, 20)


def test_the_hold_is_well_under_the_pc_timeout():
    assert sessions.ACK_HOLD_MAX_S < 15
    assert sessions.ACK_HOLD_BYTES == 8 * 1024 * 1024


def test_acks_wait_while_the_recorder_is_behind_and_leave_in_order(senv):
    async def go():
        d, _pc, data, rec = await open_quiet(senv)
        sid = data["session_id"]
        rec.backlog_bytes = sessions.ACK_HOLD_BYTES  # at the threshold is not behind
        await d.send_tile(seq=1)
        await d.wait_for(lambda: acked(d) == [1], 20)
        v = await attach(senv, ticket_of(data))
        await v.wait(lambda: v.of("attached"), 20)
        rec.backlog_bytes = BEHIND
        for seq in (2, 3, 4):
            await d.send_tile(seq=seq)
        await recorded(d, rec, 2, 3, 4)  # recording and the viewers do not wait
        await v.wait(lambda: any(t[4:8] == (4).to_bytes(4, "big") for t in v.tiles), 20)
        await command(senv, sid)
        assert acked(d) == [1]
        rec.backlog_bytes = 0
        await d.wait_for(lambda: len(d.acks_seen) >= 4, 20)
        assert acked(d) == [1, 2, 3, 4]
        assert all(m["session_id"] == sid for m in d.acks_seen)
        await v.ws.close()
        await d.close()
    run(go())


def test_a_held_ack_is_released_after_the_maximum_hold(senv, monkeypatch):
    monkeypatch.setattr(sessions, "ACK_HOLD_MAX_S", 0.3)

    async def go():
        d, _pc, data, rec = await open_quiet(senv)
        rec.backlog_bytes = BEHIND
        t0 = time.monotonic()
        await d.send_tile(seq=5)
        await d.wait_for(lambda: acked(d) == [5], 20)
        assert time.monotonic() - t0 >= 0.25 and rec.backlog_bytes == BEHIND
        assert senv.relay.sessions.get(data["session_id"]).state == "active"
        await d.close()
    run(go())


def test_a_peer_that_ignores_the_window_is_not_queued_without_end(senv, monkeypatch):
    monkeypatch.setattr(sessions, "ACK_HELD_MAX", 3)

    async def go():
        d, _pc, data, rec = await open_quiet(senv)
        sid = data["session_id"]
        rec.backlog_bytes = BEHIND
        for seq in range(1, 6):
            await d.send_tile(seq=seq)
        await recorded(d, rec, 1, 2, 3, 4, 5)
        await d.wait_for(lambda: len(d.acks_seen) >= 2, 20)
        await command(senv, sid)
        assert acked(d) == [1, 2]
        await d.close()
    run(go())


def test_every_ack_of_the_tunnel_waits(senv):
    """The window of the PC is one for all its sessions and its acks are cumulative."""
    async def go():
        d, pc_id = await mdaemon(senv)
        d.stream_allowed = False
        a = await open_ok(senv, pc_id, user="EXAMPLE\\a", kind="ai")
        b = await open_ok(senv, pc_id, user="EXAMPLE\\b", kind="ai")
        sa, sb = starts(d)[0]["stream"], starts(d)[1]["stream"]
        ra, rb = recorder_of(a["session_id"]), recorder_of(b["session_id"])
        ra.backlog_bytes = BEHIND
        await d.send_tile(stream=sa, seq=11)
        await d.send_tile(stream=sb, seq=12)
        await d.send_tile(stream=99, seq=13)  # no session has this stream
        await recorded(d, rb, 12)
        await command(senv, b["session_id"])  # commands of the tunnel still answer
        assert acked(d) == []
        ra.backlog_bytes = 0
        await d.wait_for(lambda: len(d.acks_seen) >= 3, 20)
        assert acked(d) == [11, 12, 13]
        assert [m.get("session_id") for m in d.acks_seen] == [a["session_id"], b["session_id"], None]
        await d.close()
    run(go())


def test_the_held_acks_go_out_when_the_session_that_is_behind_ends(senv):
    async def go():
        d, pc_id = await mdaemon(senv)
        d.stream_allowed = False
        a = await open_ok(senv, pc_id, user="EXAMPLE\\a", kind="ai")
        b = await open_ok(senv, pc_id, user="EXAMPLE\\b", kind="ai")
        sa, sb = starts(d)[0]["stream"], starts(d)[1]["stream"]
        ra, rb = recorder_of(a["session_id"]), recorder_of(b["session_id"])
        ra.backlog_bytes = BEHIND
        await d.send_tile(stream=sa, seq=21)
        await d.send_tile(stream=sb, seq=22)
        await recorded(d, rb, 22)
        await command(senv, b["session_id"])
        assert acked(d) == []
        r = await senv.tool("support_session_close", {"session_id": a["session_id"]})
        assert not r["isError"], r["text"]
        await d.wait_for(lambda: len(d.acks_seen) >= 2, 20)
        assert acked(d) == [21, 22]
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["closed", "replaced"])
def test_a_lost_tunnel_leaves_no_waiting_task_and_the_next_one_acks_at_once(senv, how):
    async def go():
        d, pc_id, data, rec = await open_quiet(senv)
        sid = data["session_id"]
        rec.backlog_bytes = BEHIND
        await d.send_tile(seq=31)
        tunnel = senv.relay.sessions.get(sid).tunnel
        await d.wait_for(lambda: len(tunnel.held_acks) == 1 and tunnel.ack_flusher is not None, 20)
        d2 = FakeDaemon(d.ws_url, pc_id, d.sk, d.project_num)
        d2.stream_allowed = False
        if how == "closed":
            await d.close()
            await d.wait_for(lambda: senv.relay.sessions.get(sid).state == "ended", 20)
            await d2.connect()
        else:
            await d2.connect()
        await d2.wait_for(lambda: tunnel.ack_flusher is None and not tunnel.held_acks, 20)
        r = await senv.tool("support_session_open", {"pc": pc_id, "purpose": "again", "kind": "ai"})
        assert not r["isError"], r["text"]
        await d2.send_tile(seq=32)
        await d2.wait_for(lambda: acked(d2) == [32], 20)
        await d2.close()
        await d.close()
    run(go())
