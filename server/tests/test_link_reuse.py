# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Reusable viewer links (PROTOCOL.md "Reusable viewer links"): written from the decided behaviour, black-box over the viewer WS."""
from __future__ import annotations

import asyncio
import json
import logging

import pytest
import websockets

from conftest import OP_ALICE, OP_BOB, new_daemon, run
from it_support import sessions
from it_support.config import parse_networks
from test_viewer import Viewer, ticket_of


async def until(pred, timeout=30.0):
    # long on purpose: a stalled runner must not fail a test
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.03)


async def attach(env, ticket, secret=None, xff=None) -> Viewer:
    ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None,
                                  additional_headers={"X-Forwarded-For": xff} if xff else None)
    frame = {"t": "attach", "ticket": ticket}
    if secret is not None:
        frame["link_secret"] = secret
    await ws.send(json.dumps(frame))
    return Viewer(ws)


async def first_open(env, ticket, **kw):
    v = await attach(env, ticket, **kw)
    await v.wait(lambda: v.of("attached"))
    return v, v.of("attached")[0]


async def refused(env, ticket, secret=None, xff=None):
    v = await attach(env, ticket, secret, xff)
    await v.wait(lambda: v.closed.is_set())
    assert v.ws.close_code == 4401
    return v.of("error")[0]


async def open_pc(env, user=OP_ALICE, **args):
    d, pc_id = await new_daemon(env)
    await d.connect()
    r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "link reuse", "kind": "manual", **args}, user=user)
    assert not r["isError"], r["text"]
    return d, pc_id, r["data"]


def mgr(env):
    return env.relay.sessions


def test_first_open_gives_secret_and_reopen_keeps_place(env):
    async def go():
        d, pc_id, data = await open_pc(env)
        t = ticket_of(data)
        v, a = await first_open(env, t)
        assert a["link_secret"] and a["link_reuse_s"] == 3600
        await v.ws.close()
        v2, a2 = await first_open(env, t, secret=a["link_secret"])
        assert a2["session_id"] == a["session_id"] and a2["participant_id"] == a["participant_id"]
        assert a2["resume_token"] == a["resume_token"] and "link_secret" not in a2
        assert a2["mode"] == a["mode"] and a2["kind"] == a["kind"]
        await until(lambda: "via=link" in env.journal())
        assert "VIEWER_ATTACH | ip=127.0.0.1" in env.journal()
        await v2.ws.close()
        await d.close()
    run(go())


def test_missing_wrong_and_overlong_secret_are_refused_alike(env):
    async def go():
        d, pc_id, data = await open_pc(env)
        t = ticket_of(data)
        v, a = await first_open(env, t)
        await v.ws.close()
        for s in (None, "wrong", "x" * 5000, a["link_secret"][:-1] + ("A" if a["link_secret"][-1] != "A" else "B")):
            assert (await refused(env, t, s))["reason"] == "link_secret_required"
        v2, _ = await first_open(env, t, secret=a["link_secret"])  # the right one still works
        await v2.ws.close()
        await d.close()
    run(go())


def test_different_ip_refused_and_order_is_secret_first(env_factory):
    env = env_factory(settings={"trusted_proxies": parse_networks("127.0.0.1/32")})

    async def go():
        d, pc_id, data = await open_pc(env)
        t = ticket_of(data)
        v, a = await first_open(env, t, xff="203.0.113.5")
        await v.ws.close()
        assert (await refused(env, t, a["link_secret"], xff="203.0.113.6"))["reason"] == "link_ip_mismatch"
        assert (await refused(env, t, None, xff="203.0.113.6"))["reason"] == "link_secret_required"
        assert (await refused(env, t, "bad", xff="203.0.113.6"))["reason"] == "link_secret_required"
        v2, _ = await first_open(env, t, secret=a["link_secret"], xff="203.0.113.5")
        await v2.ws.close()
        await d.close()
    run(go())


def test_window_expires_after_last_disconnect_and_link_is_dropped(env_factory):
    env = env_factory(settings={"link_reuse_window_s": 0.5})

    async def go():
        d, pc_id, data = await open_pc(env)
        t = ticket_of(data)
        v, a = await first_open(env, t)
        await v.ws.close()
        await asyncio.sleep(0.8)
        e = await refused(env, t, a["link_secret"])
        assert e["reason"] in ("link_expired", "bad_ticket")
        if e["reason"] == "link_expired":
            assert "window_s" in e
        await until(lambda: not mgr(env).links)
        await d.close()
    run(go())


def test_window_is_sliding_and_does_not_run_while_connected(env_factory):
    env = env_factory(settings={"link_reuse_window_s": 1.0})

    async def go():
        d, pc_id, data = await open_pc(env)
        t = ticket_of(data)
        a_, a = await first_open(env, t)
        await asyncio.sleep(1.5)  # connected longer than the window: still valid
        b_, _ = await first_open(env, t, secret=a["link_secret"])
        await a_.ws.close()
        await b_.ws.close()
        await asyncio.sleep(0.5)
        c_, _ = await first_open(env, t, secret=a["link_secret"])  # slid: 0.5 s since the last disconnect
        await c_.ws.close()
        await asyncio.sleep(0.6)
        d_, _ = await first_open(env, t, secret=a["link_secret"])  # slid again
        await d_.ws.close()
        await asyncio.sleep(1.4)
        assert (await refused(env, t, a["link_secret"]))["reason"] in ("link_expired", "bad_ticket")
        await d.close()
    run(go())


def test_first_open_ticket_ttl_unchanged_and_opened_link_outlives_it(env_factory):
    env = env_factory(settings={"ticket_ttl_s": 0.5})

    async def go():
        d, pc_id, data = await open_pc(env)
        link2 = await env.tool("support_session_link", {"session_id": data["session_id"]})
        unopened = ticket_of(link2["data"])
        v, a = await first_open(env, ticket_of(data))
        await v.ws.close()
        await asyncio.sleep(0.8)
        assert (await refused(env, unopened))["reason"] == "bad_ticket"
        v2, _ = await first_open(env, ticket_of(data), secret=a["link_secret"])
        await v2.ws.close()
        await d.close()
    run(go())


def test_two_tabs_at_once_exactly_one_claims(env):
    async def go():
        d, pc_id, data = await open_pc(env)
        t = ticket_of(data)
        v1, v2 = await asyncio.gather(attach(env, t), attach(env, t))
        await until(lambda: (v1.of("attached") or v1.of("error")) and (v2.of("attached") or v2.of("error")))
        won = [v for v in (v1, v2) if v.of("attached")]
        lost = [v for v in (v1, v2) if v.of("error")]
        assert len(won) == 1 and len(lost) == 1
        a = won[0].of("attached")[0]
        assert a["link_secret"] and lost[0].of("error")[0]["reason"] == "link_secret_required"
        v3, a3 = await first_open(env, t, secret=a["link_secret"])
        assert a3["participant_id"] == a["participant_id"]
        for v in (v1, v2, v3):
            await v.ws.close()
        await d.close()
    run(go())


async def ended_link(env, d, data, mode="ask"):
    """open + first open, then the PC user ends the session; returns (ticket, secret, old session id)."""
    t = ticket_of(data)
    v, a = await first_open(env, t)
    await d.end_session("client_abort")
    await until(lambda: mgr(env).get(a["session_id"]).state == "ended")
    await v.ws.close()
    return t, a["link_secret"], a["session_id"]


def test_ended_session_reopen_asks_consent_again_with_ask_mode(env):
    async def go():
        d, pc_id, data = await open_pc(env, mode="no_prompt")
        t, secret, old = await ended_link(env, d, data)
        n_starts = len([m for m in d.received if m["t"] == "session_start"])
        v = await attach(env, t, secret)
        await v.wait(lambda: v.of("link_ended"))
        assert v.of("link_ended")[0]["reason"] == "client_abort"
        assert len([m for m in d.received if m["t"] == "session_start"]) == n_starts  # nothing requested before the click
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("attached"))
        assert v.of("reopening")
        a = v.of("attached")[0]
        assert a["session_id"] != old and a["pc_name"] == "WIN-TEST"
        starts = [m for m in d.received if m["t"] == "session_start"]
        assert len(starts) == n_starts + 1 and starts[-1]["mode"] == "ask" and starts[-1]["kind"] == "manual"
        await until(lambda: f"prev_session={old}" in env.journal())
        await v.ws.close()
        await d.close()
    run(go())


def test_decline_keeps_socket_then_cooldown_then_success(env, monkeypatch):
    async def go():
        d, pc_id, data = await open_pc(env)
        t, secret, old = await ended_link(env, d, data)
        d.consent = "denied"
        v = await attach(env, t, secret)
        await v.wait(lambda: v.of("link_ended"))
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("error"))
        e = v.of("error")[0]
        assert e["reason"] == "denied" and e["ref"] == "reopen" and not v.closed.is_set()
        assert mgr(env).for_pc(pc_id) is None
        await v.send({"t": "reopen"})  # right after a failure: cooldown
        await v.wait(lambda: len(v.of("error")) >= 2)
        assert v.of("error")[1]["reason"] == "rate_limited" and v.of("error")[1]["ref"] == "reopen"
        monkeypatch.setattr(sessions, "LINK_REOPEN_COOLDOWN_S", 0)
        d.consent = "grant"
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("attached"))
        await v.ws.close()
        await d.close()
    run(go())


def test_pc_offline_on_reopen(env):
    async def go():
        d, pc_id, data = await open_pc(env)
        t = ticket_of(data)
        v0, a = await first_open(env, t)
        await d.close()
        await until(lambda: mgr(env).get(a["session_id"]).state == "ended")
        await v0.ws.close()
        v = await attach(env, t, a["link_secret"])
        await v.wait(lambda: v.of("link_ended"))
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("error"))
        e = v.of("error")[0]
        assert e["reason"] == "pc_offline" and e["ref"] == "reopen"
        await v.ws.close()
    run(go())


def test_two_sockets_reopen_once(env):
    async def go():
        d, pc_id, data = await open_pc(env)
        t, secret, old = await ended_link(env, d, data)
        n = len([m for m in d.received if m["t"] == "session_start"])
        v1, v2 = await attach(env, t, secret), await attach(env, t, secret)
        await v1.wait(lambda: v1.of("link_ended"))
        await v2.wait(lambda: v2.of("link_ended"))
        await asyncio.gather(v1.send({"t": "reopen"}), v2.send({"t": "reopen"}))
        await v1.wait(lambda: v1.of("attached"))
        await v2.wait(lambda: v2.of("attached"))
        assert len([m for m in d.received if m["t"] == "session_start"]) == n + 1
        a1, a2 = v1.of("attached")[0], v2.of("attached")[0]
        assert a1["session_id"] == a2["session_id"] != old and a1["participant_id"] == a2["participant_id"]
        await v1.ws.close()
        await v2.ws.close()
        await d.close()
    run(go())


def test_closing_during_consent_withdraws_the_request(env):
    async def go():
        d, pc_id, data = await open_pc(env)
        t, secret, old = await ended_link(env, d, data)
        d.consent = "timeout"
        v = await attach(env, t, secret)
        await v.wait(lambda: v.of("link_ended"))
        await v.send({"t": "reopen"})
        await d.wait_for(lambda: len([m for m in d.received if m["t"] == "session_start"]) >= 2)
        await v.ws.close()
        await d.wait_for(lambda: d.stopped_by_relay)
        await until(lambda: all(s.state == "ended" for s in mgr(env).sessions.values()) if hasattr(mgr(env), "sessions") else True)
        assert mgr(env).for_pc(pc_id) is None
        await d.close()
    run(go())


def test_joiner_returns_to_own_place_and_never_becomes_opener(env):
    async def go():
        d, pc_id, data = await open_pc(env, user=OP_ALICE)
        b = await env.tool("support_session_open", {"pc": pc_id, "purpose": "join", "kind": "manual"}, user=OP_BOB)
        assert not b["isError"], b["text"]
        sid = data["session_id"]
        s = mgr(env).get(sid)
        alice_pid = s.opener.pid if hasattr(s.opener, "pid") else None
        tb = ticket_of(b["data"])
        vb, ab = await first_open(env, tb)
        assert ab["operator"] == "Bob" and ab["session_id"] == sid
        await vb.ws.close()
        vb2, ab2 = await first_open(env, tb, secret=ab["link_secret"])
        assert ab2["participant_id"] == ab["participant_id"] and ab2["operator"] == "Bob"
        assert s.opener.operator.user_id == OP_ALICE
        if alice_pid:
            assert ab2["participant_id"] != alice_pid
        # Bob leaves while Alice stays: reopen joins the live session with consent asked
        await vb2.send({"t": "end"})
        await vb2.wait(lambda: vb2.closed.is_set())
        n = len(d.joins)
        v = await attach(env, tb, ab["link_secret"])
        await v.wait(lambda: v.of("link_ended"))
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("attached"))
        a3 = v.of("attached")[0]
        assert a3["session_id"] == sid and a3["operator"] == "Bob" and a3["participant_id"] != ab["participant_id"]
        assert len(d.joins) == n + 1 and d.joins[-1]["mode"] == "ask"
        assert s.opener.operator.user_id == OP_ALICE
        await v.ws.close()
        await d.close()
    run(go())


def test_joiner_after_whole_session_ends_opens_new_session(env):
    async def go():
        d, pc_id, data = await open_pc(env, user=OP_ALICE)
        b = await env.tool("support_session_open", {"pc": pc_id, "purpose": "join", "kind": "manual"}, user=OP_BOB)
        tb = ticket_of(b["data"])
        vb, ab = await first_open(env, tb)
        await d.end_session("client_abort")
        await until(lambda: mgr(env).get(data["session_id"]).state == "ended")
        await vb.ws.close()
        v = await attach(env, tb, ab["link_secret"])
        await v.wait(lambda: v.of("link_ended"))
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("attached"))
        a = v.of("attached")[0]
        assert a["session_id"] != data["session_id"] and a["operator"] == "Bob" and a["kind"] == ab["kind"]
        await v.ws.close()
        await d.close()
    run(go())


def test_ai_link_reopens_as_manual_place(env):
    # the human who opened an AI link got their own manual place (the link was rebound to it): a reopen asks for a manual one
    async def go():
        d, pc_id, data = await open_pc(env, kind="ai")
        t, secret, old = await ended_link(env, d, data)
        v = await attach(env, t, secret)
        await v.wait(lambda: v.of("link_ended"))
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("attached"))
        assert v.of("attached")[0]["kind"] == "manual"
        assert [m for m in d.received if m["t"] == "session_start"][-1]["kind"] == "manual"
        await v.ws.close()
        await d.close()
    run(go())


def test_require_consent_ai_link_still_reopens_as_manual_place(env_factory):
    # the link stayed on the AI place (no own place was made); the dialog for a person connecting must not announce an AI
    env = env_factory(settings={"require_consent": True})

    async def go():
        d, pc_id, data = await open_pc(env, kind="ai")
        t, secret, old = await ended_link(env, d, data)
        v = await attach(env, t, secret)
        await v.wait(lambda: v.of("link_ended"))
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("attached"))
        a = v.of("attached")[0]
        assert a["kind"] == "manual" and a["session_id"] != old
        start = [m for m in d.received if m["t"] == "session_start"][-1]
        assert start["kind"] == "manual" and start["mode"] == "ask"
        await v.ws.close()
        await d.close()
    run(go())


def test_revoked_operator_cannot_reopen(env):
    async def go():
        d, pc_id, data = await open_pc(env, user=OP_BOB)
        t = ticket_of(data)
        v, a = await first_open(env, t)
        await v.ws.close()
        op = next(o for o in env.relay.auth.list_operators() if o["id"] == OP_BOB)
        env.relay.auth.revoke_token(op["tokens"][0]["id"])
        e = await refused(env, t, a["link_secret"])
        assert e["reason"] in ("operator_revoked", "bad_ticket")
        await d.close()
    run(go())


def test_credential_check_failure_fails_closed_and_keeps_link(env, monkeypatch):
    async def go():
        d, pc_id, data = await open_pc(env)
        t = ticket_of(data)
        v, a = await first_open(env, t)
        await v.ws.close()
        orig = env.relay.auth.credential_live

        def boom(*_a, **_k):
            raise RuntimeError("db down")
        monkeypatch.setattr(env.relay.auth, "credential_live", boom)
        assert (await refused(env, t, a["link_secret"]))["reason"] == "link_check_failed"
        assert len(mgr(env).links) == 1
        monkeypatch.setattr(env.relay.auth, "credential_live", orig)
        v2, _ = await first_open(env, t, secret=a["link_secret"])
        await v2.ws.close()
        await d.close()
    run(go())


def test_removed_pc_is_pc_gone(env):
    async def go():
        d, pc_id, data = await open_pc(env)
        t, secret, old = await ended_link(env, d, data)
        r = await env.tool("support_pc_remove", {"pc": pc_id})
        assert not r["isError"], r["text"]
        v = await attach(env, t, secret)
        await v.wait(lambda: v.closed.is_set() or v.of("error"))
        await v.wait(lambda: v.of("error"))
        e = v.of("error")[0]
        if e.get("ref") != "reopen":  # the viewer asked nothing yet: ask now
            pytest.fail(str(e))
        assert e["reason"] == "pc_gone"
        await v.wait(lambda: v.closed.is_set())
        assert v.ws.close_code == 4401
    run(go())


def test_after_restart_the_link_is_unknown(env):
    async def go():
        d, pc_id, data = await open_pc(env)
        t = ticket_of(data)
        v, a = await first_open(env, t)
        await v.ws.close()
        await env.on_relay_loop(lambda: _clear(env))
        assert (await refused(env, t, a["link_secret"]))["reason"] == "bad_ticket"
        await d.close()
    run(go())


async def _clear(env):
    mgr(env).links.clear()


def test_reuse_disabled_means_single_use(env_factory):
    env = env_factory(settings={"link_reuse_window_s": 0})

    async def go():
        d, pc_id, data = await open_pc(env)
        t = ticket_of(data)
        v, a = await first_open(env, t)
        assert "link_secret" not in a
        await v.ws.close()
        assert (await refused(env, t))["reason"] == "bad_ticket"
        await d.close()
    run(go())


def test_secret_and_ticket_never_logged_and_compare_is_constant_time(env, caplog, monkeypatch):
    import hmac
    calls = []
    orig = hmac.compare_digest

    def spy(a, b):
        calls.append(1)
        return orig(a, b)
    monkeypatch.setattr(sessions.hmac, "compare_digest", spy)
    caplog.set_level(logging.DEBUG)

    async def go():
        d, pc_id, data = await open_pc(env)
        t = ticket_of(data)
        v, a = await first_open(env, t)
        await v.ws.close()
        await refused(env, t, "wrong-secret-xyz")
        v2, _ = await first_open(env, t, secret=a["link_secret"])
        await v2.ws.close()
        await asyncio.sleep(0.3)
        server_logs = "\n".join(r.getMessage() for r in caplog.records if not r.name.startswith("websockets"))  # the test client logs its own frames
        blob = server_logs + env.journal()
        assert a["link_secret"] not in blob and t not in blob and "wrong-secret-xyz" not in blob
        audit = env.root.rglob("*")
        for p in audit:
            if p.is_file() and p.suffix in (".log", ".jsonl", ".txt"):
                txt = p.read_text(errors="ignore")
                assert a["link_secret"] not in txt and t not in txt
        await d.close()
    run(go())
    assert calls


def test_legacy_resume_path_still_works(env):
    async def go():
        d, pc_id, data = await open_pc(env)
        t = ticket_of(data)
        v, a = await first_open(env, t)
        await v.ws.close()
        ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
        await ws.send(json.dumps({"t": "resume", "resume_token": a["resume_token"]}))
        v2 = Viewer(ws)
        await v2.wait(lambda: v2.of("attached"))
        assert v2.of("attached")[0]["participant_id"] == a["participant_id"]
        await ws.close()
        await d.close()
    run(go())
