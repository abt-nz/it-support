# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""What a viewer is told at the end (PROTOCOL.md): ``session_continues`` on ``state ended`` and on ``link_ended`` when this place
is gone and the session goes on for others; never at the end of a whole session, never to a browser that is not that place."""
from __future__ import annotations

import asyncio
import json

import pytest
import websockets

from conftest import IDLE_CLOCK, OP_ALICE, OP_BOB, new_daemon, run
from test_multi_operator import open_as, sess, two, until
from test_viewer import Viewer, ticket_of
from test_viewer_link_reuse import attach, proxied, starts


def ended_states(v: Viewer) -> list[dict]:
    return [m for m in v.of("state") if m["state"] == "ended"]


def whole(reason: str) -> dict:
    return {"t": "state", "state": "ended", "reason": reason}


def goes_on(reason: str) -> dict:
    return {**whole(reason), "session_continues": True}


def link_gone(reason: str, **extra) -> dict:
    return {"t": "link_ended", "pc_name": "WIN-TEST", "reason": reason, **extra}


async def watch(env, data, secret=None, xff=None) -> tuple[Viewer, dict]:
    v = await attach(env, ticket_of(data), secret, xff)
    await v.wait(lambda: v.of("attached") or v.closed.is_set())
    assert v.of("attached"), v.msgs
    return v, v.of("attached")[0]


async def finished(v: Viewer) -> list[dict]:
    await v.wait(lambda: v.closed.is_set())
    return ended_states(v)


async def reopened_page(env, data, secret) -> Viewer:
    """The link is opened again and its place is gone: the viewer now waits in link_ended."""
    v = await attach(env, ticket_of(data), secret)
    await v.wait(lambda: v.of("link_ended") or v.closed.is_set())
    assert v.of("link_ended"), v.msgs
    return v


async def ai_open(env, pc_id) -> dict:
    r = await open_as(env, OP_ALICE, pc_id, kind="ai")
    assert not r["isError"], r["text"]
    return r["data"]


def live(env, sid) -> list[tuple[str, str]]:
    return sorted((p.operator.user_id, p.kind) for p in sess(env, sid).live_participants())


async def idle_out(env, place) -> None:
    async def go() -> None:
        while place.state != "left":
            await env.rewind_activity(700, place)  # again: the viewer's attach may touch the place after `attached`
            await asyncio.sleep(0.2)
    await asyncio.wait_for(go(), 10)


# ------------------------------------------------------------------ a place leaves

def test_one_of_two_places_leaving_is_told_the_session_goes_on_and_the_last_one_is_not(env):
    async def go():
        d, pc_id, a, b = await two(env)
        va, _ = await watch(env, a)
        vb, first = await watch(env, b)
        vb2, _ = await watch(env, b, first["link_secret"])  # a second tab of the same place
        await vb.send({"t": "end"})
        assert await finished(vb) == [goes_on("operator_close")]
        assert await finished(vb2) == [goes_on("operator_close")]
        assert sess(env, a["session_id"]).state == "active" and live(env, a["session_id"]) == [(OP_ALICE, "manual")]
        assert not ended_states(va) and not va.closed.is_set()
        await va.send({"t": "end"})
        assert await finished(va) == [whole("operator_close")]
        await d.close()
    run(go())


def test_a_place_closed_by_its_agent_is_told_the_session_goes_on(env):
    async def go():
        d, pc_id, a, b = await two(env)
        va, _ = await watch(env, a)
        vb, _ = await watch(env, b)
        r = await env.tool("support_session_close", {"session_id": a["session_id"]}, user=OP_BOB)
        assert not r["isError"], r["text"]
        assert await finished(vb) == [goes_on("operator_close")]
        assert not ended_states(va)
        r = await env.tool("support_session_close", {"session_id": a["session_id"]})
        assert not r["isError"], r["text"]
        assert await finished(va) == [whole("operator_close")]
        await d.close()
    run(go())


@pytest.mark.parametrize("reason", ["idle", "operator_revoked"])
def test_a_place_the_relay_removes_while_others_remain_is_told_the_session_goes_on(env_factory, reason):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, pc_id, a, b = await two(env)
        va, _ = await watch(env, a)
        vb, _ = await watch(env, b)
        if reason == "idle":
            await idle_out(env, sess(env, a["session_id"]).participant_for(OP_BOB))
        else:
            op = next(o for o in env.relay.auth.list_operators() if o["id"] == OP_BOB)
            assert env.relay.auth.revoke_token(op["tokens"][0]["id"])
        assert await finished(vb) == [goes_on(reason)]
        assert sess(env, a["session_id"]).state == "active" and not ended_states(va)
        await va.ws.close()
        await d.close()
    run(go())


def test_the_operators_own_ai_place_is_another_participant(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        m = await open_as(env, OP_ALICE, pc_id, kind="manual")
        assert not m["isError"], m["text"]
        sid = m["data"]["session_id"]
        await ai_open(env, pc_id)
        v, _ = await watch(env, m["data"])  # the link of the manual place: End leaves that place only
        await v.send({"t": "end"})
        assert await finished(v) == [goes_on("operator_close")]
        assert sess(env, sid).state == "active" and live(env, sid) == [(OP_ALICE, "ai")]
        await d.close()
    run(go())


# ------------------------------------------------------------------ End in the viewer of an AI link: the person's place, then the AI's

def test_end_on_an_ai_link_with_nobody_else_is_the_end_of_the_session(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        v, a = await watch(env, ai)
        assert a["kind"] == "manual", a
        v2, _ = await watch(env, ai, a["link_secret"])
        await v.send({"t": "end"})
        assert await finished(v) == [whole("operator_close")]
        assert await finished(v2) == [whole("operator_close")]
        await until(lambda: sess(env, sid).state == "ended")
        w = await reopened_page(env, ai, a["link_secret"])
        assert w.msgs == [link_gone("operator_close")]
        await w.ws.close()
        await d.close()
    run(go())


def test_end_on_an_ai_link_with_a_third_participant_says_the_session_goes_on(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        ai = await ai_open(env, pc_id)
        sid = ai["session_id"]
        b = await open_as(env, OP_BOB, pc_id)
        assert not b["isError"], b["text"]
        vb, _ = await watch(env, b["data"])
        v, a = await watch(env, ai)
        assert a["kind"] == "manual" and len(live(env, sid)) == 3, a
        await v.send({"t": "end"})
        assert await finished(v) == [goes_on("operator_close")]
        await until(lambda: live(env, sid) == [(OP_BOB, "manual")])
        assert sess(env, sid).state == "active" and not ended_states(vb)
        w = await reopened_page(env, ai, a["link_secret"])
        assert w.msgs == [link_gone("", session_continues=True)]
        await w.ws.close()
        await vb.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ the end of a whole session

@pytest.mark.parametrize("how", ["max_duration", "client_abort", "tunnel_lost", "recorder"])
def test_the_end_of_a_whole_session_has_no_sign_for_any_participant(env, how):
    async def go():
        d, pc_id, a, b = await two(env)
        va, _ = await watch(env, a)
        vb, _ = await watch(env, b)
        s = sess(env, a["session_id"])

        async def on_relay() -> None:
            if how == "max_duration":
                s.expires_at = 0.0
            else:
                s.recorder.failed = "test failure"

        if how == "client_abort":
            await d.end_session("client_abort")
        elif how == "tunnel_lost":
            await d.close()
        else:
            await env.on_relay_loop(on_relay)
        got_a, got_b = await finished(va), await finished(vb)
        assert got_a == got_b == [whole(s.end_reason)], (got_a, got_b)
        if how in ("max_duration", "client_abort"):
            assert s.end_reason == how
        await d.close()
    run(go())


def test_a_newcomer_still_waiting_for_consent_is_not_another_participant(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        m = await open_as(env, OP_ALICE, pc_id, kind="manual")
        assert not m["isError"], m["text"]
        sid = m["data"]["session_id"]
        v, _ = await watch(env, m["data"])
        d.join_delay = 1.0
        joining = asyncio.create_task(open_as(env, OP_BOB, pc_id))
        await until(lambda: len(d.joins) == 1)
        await v.send({"t": "end"})
        assert await finished(v) == [whole("operator_close")]
        assert (await joining)["isError"]
        assert sess(env, sid).state == "ended"
        await d.close()
    run(go())


# ------------------------------------------------------------------ link_ended for the recognised browser

@pytest.mark.parametrize("how", ["viewer_end", "idle"])
def test_link_ended_of_a_live_session_has_the_sign_and_no_reason(env_factory, how):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, pc_id, a, b = await two(env)
        sid = a["session_id"]
        v, first = await watch(env, a)
        if how == "viewer_end":
            await v.send({"t": "end"})
        else:
            await idle_out(env, sess(env, sid).participant_for(OP_ALICE))
        await v.wait(lambda: v.closed.is_set())
        w = await reopened_page(env, a, first["link_secret"])
        assert w.msgs == [link_gone("", session_continues=True)]
        # asking again is what it was: a join of the running session, with the consent of the PC user
        joins, begun = len(d.joins), len(starts(d))
        await w.send({"t": "reopen"})
        await w.wait(lambda: w.of("attached"))
        assert w.of("attached")[0]["session_id"] == sid
        assert len(d.joins) == joins + 1 and d.joins[-1]["mode"] == "ask" and len(starts(d)) == begun
        await w.ws.close()
        await d.close()
    run(go())


def test_link_ended_of_an_ended_session_has_its_reason_and_no_sign(env):
    async def go():
        d, pc_id, a, b = await two(env)
        sid = a["session_id"]
        v, first = await watch(env, a)
        await v.send({"t": "end"})
        assert await finished(v) == [goes_on("operator_close")]  # it left a live session, which ends later
        await d.end_session("client_abort")
        await until(lambda: sess(env, sid).state == "ended")
        w = await reopened_page(env, a, first["link_secret"])
        assert w.msgs == [link_gone("client_abort")]
        await w.ws.close()
        # a later session on the same PC is not the one the link belonged to
        later = await open_as(env, OP_BOB, pc_id)
        assert not later["isError"] and later["data"]["session_id"] != sid, later["text"]
        w = await reopened_page(env, a, first["link_secret"])
        assert w.msgs == [link_gone("client_abort")]
        await w.ws.close()
        await d.close()
    run(go())


def test_link_ended_of_a_session_no_longer_in_memory_has_no_reason_and_no_sign(env):
    async def go():
        d, pc_id, a, b = await two(env)
        sid = a["session_id"]
        v, first = await watch(env, a)
        await v.ws.close()
        await d.end_session("client_abort")
        await until(lambda: sess(env, sid).state == "ended")

        async def forget() -> None:
            env.relay.sessions.by_id.pop(sid)
        await env.on_relay_loop(forget)
        w = await reopened_page(env, a, first["link_secret"])
        assert w.msgs == [link_gone("")]
        await w.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ a browser that is not that place never gets as far as link_ended

async def answer(env, msg: dict, xff: str | None = None) -> tuple[list[dict], int | None]:
    """Everything the relay says to a connection that opens with ``msg`` and is closed by the relay."""
    headers = {"X-Forwarded-For": xff} if xff else {}
    v = Viewer(await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None, additional_headers=headers))
    await v.ws.send(json.dumps(msg))
    await v.wait(lambda: v.closed.is_set())
    return v.msgs, v.ws.close_code


def refusal(reason: str) -> tuple[list[dict], int]:
    return [{"t": "error", "reason": reason}], 4401


def test_a_browser_without_the_secret_learns_nothing_about_a_live_session(env):
    async def go():
        d, pc_id, a, b = await two(env)
        sid = a["session_id"]
        v, first = await watch(env, a)
        await v.send({"t": "end"})
        await v.wait(lambda: v.closed.is_set())
        t = ticket_of(a)
        attempts = [
            ({"t": "attach", "ticket": t}, "link_secret_required"),
            ({"t": "attach", "ticket": t, "link_secret": "wrong"}, "link_secret_required"),
            ({"t": "attach", "ticket": t, "reconnect": True}, "link_secret_required"),
            ({"t": "resume", "resume_token": first["resume_token"]}, "bad_ticket"),
        ]
        for msg, why in attempts:
            assert await answer(env, msg) == refusal(why), msg
        assert sess(env, sid).state == "active"
        await d.end_session("client_abort")
        await until(lambda: sess(env, sid).state == "ended")
        for msg, why in attempts:  # the same words once the session is over
            assert await answer(env, msg) == refusal(why), msg
        await d.close()
    run(go())


def test_the_secret_from_another_address_learns_nothing_about_a_live_session(env_factory):
    env = env_factory(**proxied())

    async def go():
        d, pc_id, a, b = await two(env)
        v, first = await watch(env, a, xff="10.1.1.1")
        await v.send({"t": "end"})
        await v.wait(lambda: v.closed.is_set())
        msg = {"t": "attach", "ticket": ticket_of(a), "link_secret": first["link_secret"]}
        assert await answer(env, msg, xff="10.2.2.2") == refusal("link_ip_mismatch")
        assert sess(env, a["session_id"]).state == "active"
        await d.close()
    run(go())
