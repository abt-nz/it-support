# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Reusable viewer links (PROTOCOL.md "Reusable viewer links"): the secret, the IP, the sliding window, reattach to a live place,
a new consented session after the old one ended, and the edge cases around them."""
from __future__ import annotations

import asyncio
import json
import logging

import pytest
import websockets

import conftest
from conftest import OP_ALICE, OP_BOB, new_daemon, run
from it_support import sessions
from it_support.config import parse_networks
from test_viewer import Viewer, open_session, ticket_of


async def attach(env, ticket, secret=None, xff=None) -> Viewer:
    headers = {"X-Forwarded-For": xff} if xff else {}
    ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None, additional_headers=headers)
    frame = {"t": "attach", "ticket": ticket}
    if secret is not None:
        frame["link_secret"] = secret
    await ws.send(json.dumps(frame))
    return Viewer(ws)


async def first_open(env, data, xff=None):
    v = await attach(env, ticket_of(data), xff=xff)
    await v.wait(lambda: v.of("attached"))
    return v, v.of("attached")[0]["link_secret"]


async def refused(env, ticket, secret=None, xff=None) -> tuple[dict, int | None]:
    v = await attach(env, ticket, secret, xff)
    await v.wait(lambda: v.closed.is_set())
    return v.of("error")[0], v.ws.close_code


async def until(pred, timeout=30.0):
    # long on purpose: a stalled runner must not fail a test
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.03)


def starts(d):
    return [m for m in d.received if m.get("t") == "session_start"]


def proxied(**settings):
    return {"settings": {"trusted_proxies": parse_networks("127.0.0.1/32"), **settings}}


@pytest.fixture(autouse=True)
def more_members():
    yield


def test_first_open_issues_a_secret_and_a_reopen_returns_to_the_same_place(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v, secret = await first_open(env, data)
        a = v.of("attached")[0]
        assert a["link_reuse_s"] == 3600 and secret
        await v.ws.close()
        v2 = await attach(env, ticket_of(data), secret)
        await v2.wait(lambda: v2.of("attached"))
        b = v2.of("attached")[0]
        assert "link_secret" not in b and b["link_reuse_s"] == 3600
        assert (b["session_id"], b["participant_id"], b["resume_token"]) == (a["session_id"], a["participant_id"], a["resume_token"])
        assert "VIEWER_ATTACH | ip=127.0.0.1 via=link" in env.journal()
        await v2.ws.close()
        await d.close()
    run(go())


def test_missing_wrong_or_overlong_secret_is_one_refusal(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v, secret = await first_open(env, data)
        await v.ws.close()
        t = ticket_of(data)
        for sec in (None, "", "wrong", "x" * 5000, 123):
            err, code = await refused(env, t, sec)
            assert err["reason"] == "link_secret_required" and code == 4401, sec
        await d.close()
    run(go())


def test_different_ip_is_refused_after_the_secret_is_checked(env_factory):
    env = env_factory(**proxied())

    async def go():
        d, pc_id, data = await open_session(env)
        v, secret = await first_open(env, data, xff="10.1.1.1")
        await v.ws.close()
        t = ticket_of(data)
        assert (await refused(env, t, secret, xff="10.2.2.2"))[0]["reason"] == "link_ip_mismatch"
        assert (await refused(env, t, None, xff="10.2.2.2"))[0]["reason"] == "link_secret_required"
        v2 = await attach(env, t, secret, xff="10.1.1.1")
        await v2.wait(lambda: v2.of("attached"))
        await v2.ws.close()
        await d.close()
    run(go())


def test_window_expires_after_the_last_disconnect(env_factory):
    env = env_factory(settings={"link_reuse_window_s": 0.5, "watchdog_s": 30.0})

    async def go():
        d, pc_id, data = await open_session(env)
        v, secret = await first_open(env, data)
        await v.ws.close()
        await asyncio.sleep(0.7)
        err, code = await refused(env, ticket_of(data), secret)
        assert err == {"t": "error", "reason": "link_expired", "window_s": 0} and code == 4401
        assert not env.relay.sessions.links
        await d.close()
    run(go())


def test_window_slides_and_never_runs_while_connected(env_factory):
    env = env_factory(settings={"link_reuse_window_s": 0.5, "watchdog_s": 30.0})

    async def go():
        d, pc_id, data = await open_session(env)
        a, secret = await first_open(env, data)
        await asyncio.sleep(1.0)  # tab A stays connected for twice the window
        b = await attach(env, ticket_of(data), secret)
        await b.wait(lambda: b.of("attached"))
        await a.ws.close()
        await b.ws.close()
        c = await attach(env, ticket_of(data), secret)  # at once: ok, and the window restarts from here
        await c.wait(lambda: c.of("attached"))
        await asyncio.sleep(0.3)
        await c.ws.close()
        await asyncio.sleep(0.3)
        e = await attach(env, ticket_of(data), secret)  # 0.3 s after the last disconnect: slid, still ok
        await e.wait(lambda: e.of("attached"))
        await e.ws.close()
        await asyncio.sleep(0.7)
        assert (await refused(env, ticket_of(data), secret))[0]["reason"] == "link_expired"
        await d.close()
    run(go())


def test_the_sweeper_drops_expired_links(env_factory):
    env = env_factory(settings={"link_reuse_window_s": 0.3})

    async def go():
        d, pc_id, data = await open_session(env)
        v, secret = await first_open(env, data)
        assert env.relay.sessions.links
        await v.ws.close()
        await until(lambda: not env.relay.sessions.links)
        await d.close()
    run(go())


def test_first_open_ticket_ttl_is_unchanged_and_an_opened_link_outlives_it(env_factory):
    env = env_factory(settings={"ticket_ttl_s": 0.5})

    async def go():
        d, pc_id, data = await open_session(env)
        v, secret = await first_open(env, data)
        await v.ws.close()
        spare = ticket_of((await env.tool("support_session_link", {"session_id": data["session_id"]}))["data"])
        await asyncio.sleep(0.7)
        assert (await refused(env, spare))[0]["reason"] == "bad_ticket"
        v2 = await attach(env, ticket_of(data), secret)
        await v2.wait(lambda: v2.of("attached"))
        await v2.ws.close()
        await d.close()
    run(go())


def test_two_tabs_opening_at_once_only_one_gets_the_secret(env):
    async def go():
        d, pc_id, data = await open_session(env)
        t = ticket_of(data)
        a, b = await asyncio.gather(attach(env, t), attach(env, t))
        await asyncio.gather(*(x.wait(lambda x=x: x.of("attached") or x.of("error")) for x in (a, b)))
        won = [x for x in (a, b) if x.of("attached")]
        lost = [x for x in (a, b) if x.of("error")]
        assert len(won) == 1 and len(lost) == 1
        assert lost[0].of("error")[0]["reason"] == "link_secret_required"
        secret = won[0].of("attached")[0]["link_secret"]
        c = await attach(env, t, secret)
        await c.wait(lambda: c.of("attached"))
        assert c.of("attached")[0]["participant_id"] == won[0].of("attached")[0]["participant_id"]
        for x in (a, b, c):
            await x.ws.close()
        await d.close()
    run(go())


async def ended_link(env, d, data, secret, first):
    """Close the viewer, end the session on the PC side, open the link again: returns the viewer sitting in link_ended."""
    await first.ws.close()
    await d.end_session("client_abort")
    await until(lambda: env.relay.sessions.get(data["session_id"]).state == "ended")
    v = await attach(env, ticket_of(data), secret)
    await v.wait(lambda: v.of("link_ended"))
    return v


def test_ended_session_is_reopened_with_a_new_consented_session(env):
    async def go():
        d, pc_id, data = await open_session(env)
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "link tests", "kind": "manual"})  # same place again: no new session
        first, secret = await first_open(env, data)
        old_pid = first.of("attached")[0]["participant_id"]
        v = await ended_link(env, d, data, secret, first)
        assert v.of("link_ended")[0]["reason"] == "client_abort"
        assert len(starts(d)) == 1  # nothing is asked of the PC until the viewer says so
        await asyncio.sleep(0.2)
        assert len(starts(d)) == 1
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("attached"))
        assert v.of("reopening")
        a = v.of("attached")[0]
        assert a["session_id"] != data["session_id"] and a["kind"] == "manual" and a["mode"] == "ask"
        assert len(starts(d)) == 2 and starts(d)[-1]["mode"] == "ask" and starts(d)[-1]["kind"] == "manual"
        assert f"VIEWER_LINK_REOPEN | pid={a['participant_id']} prev_session={data['session_id']} prev_pid={old_pid}" in env.journal()
        await v.ws.close()
        await d.close()
    run(go())


def test_a_no_prompt_place_is_reopened_in_ask_mode(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        data = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "link tests", "mode": "no_prompt", "kind": "manual"}))["data"]
        first, secret = await first_open(env, data)
        v = await ended_link(env, d, data, secret, first)
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("attached"))
        assert starts(d)[0]["mode"] == "no_prompt" and starts(d)[-1]["mode"] == "ask"
        await v.ws.close()
        await d.close()
    run(go())


def test_declined_reopen_keeps_the_socket_and_can_be_retried(env, monkeypatch):
    monkeypatch.setattr(sessions, "LINK_REOPEN_COOLDOWN_S", 0)

    async def go():
        d, pc_id, data = await open_session(env)
        first, secret = await first_open(env, data)
        v = await ended_link(env, d, data, secret, first)
        d.consent = "denied"
        await v.send({"t": "reopen"})
        await v.wait(lambda: [m for m in v.of("error") if m.get("ref") == "reopen"])
        e = v.of("error")[-1]
        assert e["reason"] == "denied" and not v.closed.is_set()
        assert env.relay.sessions.for_pc(pc_id) is None
        d.consent = "grant"
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("attached"))
        await v.ws.close()
        await d.close()
    run(go())


def test_reopen_right_after_a_failure_is_rate_limited(env):
    async def go():
        d, pc_id, data = await open_session(env)
        first, secret = await first_open(env, data)
        v = await ended_link(env, d, data, secret, first)
        d.consent = "denied"
        await v.send({"t": "reopen"})
        await v.wait(lambda: [m for m in v.of("error") if m["reason"] == "denied"])
        await v.send({"t": "reopen"})
        await v.wait(lambda: [m for m in v.of("error") if m["reason"] == "rate_limited"])
        assert [m for m in v.of("error") if m["reason"] == "rate_limited"][0]["ref"] == "reopen" and not v.closed.is_set()
        await v.ws.close()
        await d.close()
    run(go())


def test_pc_offline_is_reported_and_the_socket_stays_open(env):
    async def go():
        d, pc_id, data = await open_session(env)
        first, secret = await first_open(env, data)
        await first.ws.close()
        await d.close()
        await until(lambda: env.relay.sessions.get(data["session_id"]).state == "ended")
        v = await attach(env, ticket_of(data), secret)
        await v.wait(lambda: v.of("link_ended"))
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("error"))
        assert v.of("error")[0]["reason"] == "pc_offline" and v.of("error")[0]["ref"] == "reopen" and not v.closed.is_set()
        await v.ws.close()
    run(go())


def test_two_sockets_reopening_share_one_request(env):
    async def go():
        d, pc_id, data = await open_session(env)
        first, secret = await first_open(env, data)
        v = await ended_link(env, d, data, secret, first)
        w = await attach(env, ticket_of(data), secret)
        await w.wait(lambda: w.of("link_ended"))
        await asyncio.gather(v.send({"t": "reopen"}), w.send({"t": "reopen"}))
        await asyncio.gather(v.wait(lambda: v.of("attached")), w.wait(lambda: w.of("attached")))
        assert len(starts(d)) == 2
        a, b = v.of("attached")[0], w.of("attached")[0]
        assert (a["session_id"], a["participant_id"]) == (b["session_id"], b["participant_id"])
        await v.ws.close()
        await w.ws.close()
        await d.close()
    run(go())


def test_closing_the_tab_during_consent_withdraws_the_request(env):
    async def go():
        d, pc_id, data = await open_session(env)
        first, secret = await first_open(env, data)
        v = await ended_link(env, d, data, secret, first)
        d.consent = "timeout"  # the PC never answers
        link = next(iter(env.relay.sessions.links.values()))
        await v.send({"t": "reopen"})
        await until(lambda: link.reopening is not None)
        await v.ws.close()
        await d.wait_for(lambda: any(m.get("t") == "session_stop" for m in d.received[-3:]))
        await until(lambda: link.reopening is None)
        new = [s for s in env.relay.sessions.by_id.values() if s.id != data["session_id"]]
        assert new and all(s.state == "ended" and s.end_reason == "open_failed" for s in new)
        await d.close()
    run(go())


def test_a_joiners_link_returns_to_the_joiners_own_place(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "link tests", "kind": "manual"}, user=OP_ALICE))["data"]
        b = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "link tests", "kind": "manual"}, user=OP_BOB))["data"]
        sid = a["session_id"]
        s = env.relay.sessions.get(sid)
        opener = s.opener
        bob = next(p for p in s.participants.values() if p.operator.user_id == OP_BOB)
        v, secret = await first_open(env, b)
        assert v.of("attached")[0]["participant_id"] == bob.pid
        await v.ws.close()
        v2 = await attach(env, ticket_of(b), secret)
        await v2.wait(lambda: v2.of("attached"))
        x = v2.of("attached")[0]
        assert x["participant_id"] == bob.pid and x["operator"] == conftest.MEMBERS[OP_BOB] and s.opener is opener
        # Bob leaves while Alice stays: the link asks for a new place (a join, consent asked)
        await v2.send({"t": "end"})
        await v2.wait(lambda: v2.closed.is_set())
        await until(lambda: bob.state == "left")
        joins = len(d.joins)
        v3 = await attach(env, ticket_of(b), secret)
        await v3.wait(lambda: v3.of("link_ended"))
        await v3.send({"t": "reopen"})
        await v3.wait(lambda: v3.of("attached"))
        y = v3.of("attached")[0]
        assert len(d.joins) == joins + 1 and d.joins[-1]["mode"] == "ask"
        assert y["session_id"] == sid and y["participant_id"] != bob.pid and y["operator"] == x["operator"] and s.opener is opener
        await v3.ws.close()
        # the whole session ends: a new one is opened for Bob, kind kept
        await d.end_session("client_abort")  # (an explicit support_session_close would kill the link, see its own test)
        await until(lambda: s.state == "ended")
        v4 = await attach(env, ticket_of(b), secret)
        await v4.wait(lambda: v4.of("link_ended"))
        await v4.send({"t": "reopen"})
        await v4.wait(lambda: v4.of("attached"))
        z = v4.of("attached")[0]
        assert z["session_id"] != sid and z["kind"] == "manual" and z["operator"] == x["operator"]
        assert starts(d)[-1]["operator"]["name"] == x["operator"]
        await v4.ws.close()
        await d.close()
    run(go())


def test_an_ai_link_reopens_as_a_manual_place(env):  # the link was rebound to the human's own manual place at its first open
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        data = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "link tests", "kind": "ai"}))["data"]
        first, secret = await first_open(env, data)
        v = await ended_link(env, d, data, secret, first)
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("attached"))
        assert starts(d)[-1]["kind"] == "manual" and v.of("attached")[0]["kind"] == "manual"
        await v.ws.close()
        await d.close()
    run(go())


def test_revoked_operator_and_a_failing_credential_check(env, monkeypatch):
    async def go():
        d, pc_id, data = await open_session(env)
        v, secret = await first_open(env, data)
        await v.ws.close()
        sm = env.relay.sessions

        def boom(*a):
            raise RuntimeError("auth store down")
        monkeypatch.setattr(env.relay.auth, "credential_live", boom)
        err, code = await refused(env, ticket_of(data), secret)
        assert err["reason"] == "link_check_failed" and code == 4401 and sm.links  # fail closed, link kept
        monkeypatch.undo()
        op = next(o for o in env.relay.auth.list_operators() if o["id"] == OP_ALICE)
        assert env.relay.auth.revoke_token(op["tokens"][0]["id"])
        err, code = await refused(env, ticket_of(data), secret)
        assert err["reason"] == "operator_revoked" and code == 4401 and not sm.links
        await d.close()
    run(go())


def test_a_stale_link_never_rebinds_to_a_later_session_of_the_same_operator(env):
    async def go():
        d, pc_id, data = await open_session(env)
        first, secret = await first_open(env, data)
        v = await ended_link(env, d, data, secret, first)
        # the same operator opens a fresh session on that PC (no_prompt): the stale link must not slip into it unconfirmed
        data2 = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "again", "mode": "no_prompt", "kind": "manual"}))["data"]
        n = len(starts(d)) + len(d.joins)
        await v.send({"t": "reopen"})
        await v.wait(lambda: any(e.get("ref") == "reopen" for e in v.of("error")))
        assert v.of("error")[-1]["reason"] == "busy" and not v.of("attached")
        assert len(starts(d)) + len(d.joins) == n and data2["session_id"] != data["session_id"]
        await v.ws.close()
        await d.close()
    run(go())


def test_an_explicit_close_by_the_operator_kills_the_link(env):
    async def go():
        d, pc_id, data = await open_session(env)
        first, secret = await first_open(env, data)
        await first.ws.close()
        await env.tool("support_session_close", {"session_id": data["session_id"]})
        e, code = await refused(env, ticket_of(data), secret)
        assert e["reason"] == "bad_ticket" and code == 4401
        await d.close()
    run(go())


def test_a_link_has_a_hard_age_cap(env, monkeypatch):
    async def go():
        d, pc_id, data = await open_session(env)
        first, secret = await first_open(env, data)  # still connected
        monkeypatch.setattr(sessions, "LINK_MAX_AGE_S", 0.2)
        await asyncio.sleep(0.3)
        e, code = await refused(env, ticket_of(data), secret)
        assert e["reason"] in ("link_expired", "bad_ticket") and code == 4401  # bad_ticket when the sweeper got there first
        assert not env.relay.sessions.links
        await first.ws.close()
        await d.close()
    run(go())


def test_a_removed_pc_is_never_reopened(env):
    async def go():
        d, pc_id, data = await open_session(env)
        first, secret = await first_open(env, data)
        await first.ws.close()
        await d.end_session("client_abort")
        await until(lambda: env.relay.sessions.get(data["session_id"]).state == "ended")
        assert (await env.tool("support_pc_remove", {"pc": pc_id}))["data"]["removed"] is True
        v = await attach(env, ticket_of(data), secret)
        await v.wait(lambda: v.closed.is_set())
        e = v.of("error")[0]
        assert e["reason"] == "pc_gone" and e["ref"] == "reopen" and v.ws.close_code == 4401
        await d.close()
    run(go())


def test_a_restart_forgets_every_link(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v, secret = await first_open(env, data)
        await v.ws.close()
        env.relay.sessions.links.clear()  # what a relay restart does
        assert (await refused(env, ticket_of(data), secret))[0]["reason"] == "bad_ticket"
        await d.close()
    run(go())


def test_reuse_can_be_switched_off(env_factory):
    env = env_factory(settings={"link_reuse_window_s": 0})

    async def go():
        d, pc_id, data = await open_session(env)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        a = v.of("attached")[0]
        assert "link_secret" not in a and "link_reuse_s" not in a
        await v.ws.close()
        assert (await refused(env, ticket_of(data), "anything"))[0]["reason"] == "bad_ticket"
        await d.close()
    run(go())


def test_the_secret_and_the_ticket_are_never_logged(env, caplog):
    caplog.set_level(logging.DEBUG)

    async def go():
        d, pc_id, data = await open_session(env)
        v, secret = await first_open(env, data)
        await v.ws.close()
        t = ticket_of(data)
        await refused(env, t, "a-wrong-secret")
        v2 = await attach(env, t, secret)
        await v2.wait(lambda: v2.of("attached"))
        await v2.ws.close()
        await asyncio.sleep(0.2)
        await d.close()
        return t, secret
    t, secret = run(go())
    # server-side loggers only: the websockets client of this very test logs its own frames at DEBUG
    blob = "\n".join(r.getMessage() for r in caplog.records if r.name.startswith("support") or r.name.startswith("uvicorn")) + env.journal()
    assert "viewer_link_opened" in blob
    for needle in (secret, t, "a-wrong-secret"):
        assert needle not in blob


def test_the_secret_is_compared_in_constant_time(env, monkeypatch):
    calls = []
    import hmac as _hmac
    real = _hmac.compare_digest

    def spy(a, b):
        calls.append((len(a), len(b)))
        return real(a, b)
    monkeypatch.setattr(sessions.hmac, "compare_digest", spy)

    async def go():
        d, pc_id, data = await open_session(env)
        v, secret = await first_open(env, data)
        await v.ws.close()
        v2 = await attach(env, ticket_of(data), secret)
        await v2.wait(lambda: v2.of("attached"))
        await v2.ws.close()
        await d.close()
    run(go())
    assert (32, 32) in calls  # the SHA-256 digests of the secret


def test_the_legacy_resume_path_does_not_touch_link_accounting(env):
    async def go():
        d, pc_id, data = await open_session(env)
        v, secret = await first_open(env, data)
        token = v.of("attached")[0]["resume_token"]
        link = next(iter(env.relay.sessions.links.values()))
        assert link.viewers == 1
        ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
        await ws.send(json.dumps({"t": "resume", "resume_token": token}))
        r = Viewer(ws)
        await r.wait(lambda: r.of("attached"))
        assert "link_secret" not in r.of("attached")[0] and link.viewers == 1
        await r.ws.close()
        await v.ws.close()
        await until(lambda: link.viewers == 0)
        await d.close()
    run(go())
