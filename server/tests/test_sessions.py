# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Session lifecycle through the MCP tools: ask / no_prompt / denied / timeout / no_user / busy, journal, recording,
idle cap, fail-closed paths, tunnel loss, relay restart."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import threading
import time
from urllib.parse import urlparse

import pytest

from conftest import IDLE_CLOCK, OP_ALICE, OP_BOB, OP_EVE, PROJECT_NUM, FakeRecorder, new_daemon, run
from fake_daemon import FakeDaemon, new_key, pub_b64
from it_support import sessions
from test_quick import add_notify_route, enroll_quick, issue, launch, live_session, publish, qenv, until  # noqa: F401  (qenv is a fixture)
from test_quick import ticket_of as quick_ticket_of
from test_target_user_spec import refused


async def open_session(env, d, pc_id, **extra):
    task = asyncio.create_task(env.tool("support_session_open", {"pc": pc_id, "purpose": "fix printer", **extra}))
    return task


async def wait_gone(env, pc_id):
    """The session left the manager (end() finished: recorder stopped, journal written)."""
    # long on purpose: a stalled runner must not fail a test
    for _ in range(600):
        if pc_id not in env.relay.sessions.by_pc:
            return
        await asyncio.sleep(0.05)
    raise AssertionError("session still registered")


def journal_lines(env):
    return [ln.split(" | ", 4) for ln in env.journal().splitlines() if ln]


def events(env):
    return [ln[3] for ln in journal_lines(env)]


def test_ask_session_full_cycle(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "fix printer", "kind": "manual"})
        assert not r["isError"], r["text"]
        data = r["data"]
        assert data["state"] == "active" and data["consent"] == "granted"
        assert re.fullmatch(r"s_[0-9a-f]{20}", data["session_id"])
        assert data["viewer_url"].startswith(env.base + "/view#k=")
        assert data["link_markdown"].endswith(f"({data['viewer_url']})") and data["link_markdown"].startswith("[")
        assert data["expires_at"].endswith("Z")
        start = next(m for m in d.received if m["t"] == "session_start")
        assert start["mode"] == "ask" and start["kind"] == "manual" and start["operator"] == {"name": "Алиса Админова"}
        assert start["purpose"] == "fix printer" and start["consent_timeout_s"] == 2 and start["session_id"] == data["session_id"]
        # a stream is requested right away (the recording is forced, with or without a viewer)
        await d.wait_for(lambda: d.screen_configs, 3)
        assert d.screen_configs[0]["keyframe"] is True and d.screen_configs[0]["fps_max"] == 2
        await d.wait_for(lambda: d.frames_sent >= 2, 5)
        rec = FakeRecorder.instances[-1]
        await d.wait_for(lambda: len(rec.tiles) >= 4, 5)
        # acks flow (end-of-frame), so the daemon is never stuck at 4 unacked
        assert any(m["t"] == "screen_ack" for m in d.received)
        st = await env.tool("support_session_status", {"session_id": data["session_id"]})
        assert st["data"]["state"] == "active" and st["data"]["pc"] == "WIN-TEST"
        cl = await env.tool("support_session_close", {"session_id": data["session_id"]})
        assert cl["data"]["journal_path"] == f"storage/support/journal/WIN-TEST_{pc_id[3:11]}.log"
        assert re.fullmatch(rf"storage/support/recordings/WIN-TEST_{pc_id[3:11]}/\d{{4}}-\d{{2}}-\d{{2}}/{data['session_id']}\.mkv", cl["data"]["recording_path"])
        assert (env.root / cl["data"]["recording_path"]).is_file() and rec.stopped
        await d.wait_for(lambda: d.stopped_by_relay, 3)
        assert d.stopped_by_relay[0]["reason"] == "operator_close"
        assert events(env) == ["SESSION_OPEN", "CONSENT", "SESSION_END"]
        first = journal_lines(env)[0]
        assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z", first[0]) and first[1] == data["session_id"]
        assert first[2] == "Алиса Админова" and 'purpose="fix printer"' in first[4] and "mode=ask" in first[4]
        # the PC can be used again right away
        r2 = await env.tool("support_session_open", {"pc": "WIN-TEST", "purpose": "again please", "kind": "manual"})
        assert not r2["isError"]
        await d.close()
    run(go())


def test_no_prompt_and_ai_kind(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "silent fix", "mode": "no_prompt", "kind": "ai"})
        assert r["data"]["consent"] == "not_required"
        start = next(m for m in d.received if m["t"] == "session_start")
        assert start["mode"] == "no_prompt" and start["kind"] == "ai"
        await d.wait_for(lambda: d.screen_configs)
        assert d.screen_configs[0]["fps_max"] == 2
        assert "mode=no_prompt kind=ai" in env.journal()
        await d.close()
    run(go())


@pytest.mark.parametrize("behavior", ["denied", "no_user", "helper_failed", "busy", "timeout_err"])
def test_daemon_refusals_are_reported_and_journaled(env, monkeypatch, behavior):
    reported = "timeout" if behavior == "timeout_err" else behavior
    monkeypatch.setattr(sessions, "OPEN_PAUSE_S", 0.0)  # the next try comes at once
    async def go():
        d, pc_id = await new_daemon(env, consent=behavior)
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "try"})
        assert r["isError"] and reported in r["text"] and r["text"].startswith("Tool Access Error")
        assert events(env) == ["SESSION_OPEN", "CONSENT", "SESSION_END"]
        assert f"result={reported}" in env.journal()
        assert env.relay.sessions.for_pc(pc_id) is None
        # no stale reservation: the next try goes through
        d.consent = "grant"
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "retry"})
        assert not r["isError"]
        await d.close()
    run(go())


def test_consent_timeout_when_the_pc_never_answers(env_factory):
    env = env_factory(settings={"open_wait_s": 0.6})

    async def go():
        d, pc_id = await new_daemon(env, consent="timeout")
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "try"})
        assert r["isError"] and "timeout" in r["text"]
        await d.wait_for(lambda: d.stopped_by_relay, 3)  # the relay stops the half-open session on the PC
        assert "SESSION_END" in events(env) and "reason=timeout" in env.journal()
        assert env.relay.sessions.for_pc(pc_id) is None
        await d.close()
    run(go())


OLD_DAEMON = ["exec", "screen", "input", "files", "clipboard"]  # no "multi_operator": one operator per PC


def test_second_open_is_busy_with_operator_name(env):
    """An old daemon (no multi_operator feature) keeps the one-operator-per-PC behaviour."""
    async def go():
        d, pc_id = await new_daemon(env, features=OLD_DAEMON)
        await d.connect()
        assert not (await env.tool("support_session_open", {"pc": pc_id, "purpose": "first"}))["isError"]
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "second"}, user=OP_BOB)
        assert r["isError"] and "busy" in r["text"] and "Алиса Админова" in r["text"]
        await d.close()
    run(go())


def test_concurrent_opens_only_one_wins(env):
    """Same, for an old daemon."""
    async def go():
        d, pc_id = await new_daemon(env, features=OLD_DAEMON)
        await d.connect()
        a, b = await asyncio.gather(
            env.tool("support_session_open", {"pc": pc_id, "purpose": "one one"}),
            env.tool("support_session_open", {"pc": pc_id, "purpose": "two two"}, user=OP_BOB))
        assert sorted([a["isError"], b["isError"]]) == [False, True]
        await d.close()
    run(go())


def test_offline_pc_and_unknown_pc_and_ambiguous_name(env):
    async def go():
        d, pc_id = await new_daemon(env)
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "offline try"})
        assert r["isError"] and "pc_offline" in r["text"]
        r = await env.tool("support_session_open", {"pc": "nope", "purpose": "unknown try"})
        assert r["isError"] and "unknown_pc" in r["text"]
        d2, _ = await new_daemon(env, hostname="WIN-TEST")
        r = await env.tool("support_session_open", {"pc": "WIN-TEST", "purpose": "ambiguous"})
        assert r["isError"] and "ambiguous_pc" in r["text"] and pc_id in r["text"]
    run(go())


def test_unknown_operator_and_missing_token_are_refused(env):
    async def go():
        r = await env.tool("support_list_pcs", {}, user=OP_EVE)
        assert r["isError"] and r["status"] == 401
        import httpx
        async with httpx.AsyncClient() as c:
            res = await c.post(f"{env.base}/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                         "params": {"name": "support_list_pcs", "arguments": {}}})
        assert res.status_code == 401 and "result" not in res.json()
    run(go())


def test_session_belongs_to_its_operator(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "mine mine"}))["data"]["session_id"]
        r = await env.tool("support_exec", {"session_id": sid, "command": "whoami"}, user=OP_BOB)
        assert r["isError"] and "not_a_participant" in r["text"]
        r = await env.tool("support_session_close", {"session_id": sid}, user=OP_BOB)
        assert r["isError"]
        await d.close()
    run(go())


def test_daemon_ends_session_client_abort(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "abort me", "kind": "ai"}))["data"]["session_id"]
        await d.end_session("client_abort")
        for _ in range(100):
            if pc_id not in env.relay.sessions.by_pc:
                break
            await asyncio.sleep(0.05)
        assert env.relay.sessions.get(sid).end_reason == "client_abort"
        assert "by=daemon reason=client_abort" in env.journal()
        assert d.stopped_by_relay == []  # no echo of a stop to a PC that ended it
        r = await env.tool("support_exec", {"session_id": sid, "command": "x"})
        assert r["isError"] and "session_ended" in r["text"]
        await d.close()
    run(go())


def test_tunnel_loss_ends_session_and_journals(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "drop me"}))["data"]["session_id"]
        await d.close()
        for _ in range(100):
            if pc_id not in env.relay.sessions.by_pc:
                break
            await asyncio.sleep(0.05)
        assert env.relay.sessions.get(sid).end_reason == "tunnel_lost"
        assert "by=relay reason=tunnel_lost" in env.journal()
    run(go())


def test_replaced_tunnel_ends_session(env):
    async def go():
        from fake_daemon import FakeDaemon
        d, pc_id = await new_daemon(env)
        await d.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "swap"}))["data"]["session_id"]
        d2 = FakeDaemon(d.ws_url, pc_id, d.sk, d.project_num)
        await d2.connect()
        assert env.relay.sessions.get(sid).end_reason == "tunnel_replaced"
        await d2.close()
    run(go())


def test_idle_timeout_and_max_duration(env_factory):
    env = env_factory(settings={"idle_s": 0.6, "max_session_s": 3600})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "idle one"}))["data"]["session_id"]
        for _ in range(100):
            if env.relay.sessions.get(sid).state == "ended":
                break
            await asyncio.sleep(0.05)
        assert env.relay.sessions.get(sid).end_reason == "idle"
        await d.close()
    run(go())

    env2 = env_factory(settings={"max_session_s": 0.5})

    async def go2():
        d, pc_id = await new_daemon(env2)
        await d.connect()
        sid = (await env2.tool("support_session_open", {"pc": pc_id, "purpose": "long one"}))["data"]["session_id"]
        for _ in range(100):
            if env2.relay.sessions.get(sid).state == "ended":
                break
            await asyncio.sleep(0.05)
        assert env2.relay.sessions.get(sid).end_reason == "max_duration"
        await d.close()
    run(go2())


def test_activity_keeps_session_alive(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "busy one", "kind": "ai"}))["data"]["session_id"]
        s = env.relay.sessions.get(sid)
        for _ in range(3):  # one 400 s step is under idle_s, two with no command between them are over it
            await env.rewind_activity(400, s.opener)
            await asyncio.sleep(0.4)  # a few watchdog ticks
            assert s.state == "active"
            assert not (await env.tool("support_exec", {"session_id": sid, "command": "ping"}))["isError"]
        assert s.state == "active"
        await env.rewind_activity(700, s.opener)  # the control: past idle_s with no command
        await until(lambda: s.ended.is_set(), 30)
        assert s.end_reason == "idle"
        await d.close()
    run(go())


# ---------------------------------------------------------------- fail closed

def test_journal_unwritable_refuses_the_session(env, monkeypatch):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        from it_support.journal import JournalError

        def boom(*a, **k):
            raise JournalError("journal not writable (OSError)")
        monkeypatch.setattr(env.relay.journal, "check_writable", boom)
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "no journal"})
        assert r["isError"] and "journal_unavailable" in r["text"]
        assert not any(m["t"] == "session_start" for m in d.received)  # the PC was never asked
        assert env.relay.sessions.for_pc(pc_id) is None
        await d.close()
    run(go())


def test_journal_failure_mid_session_ends_it(env, monkeypatch):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "journal dies", "kind": "ai"}))["data"]["session_id"]
        from it_support.journal import JournalError
        real = env.relay.journal.append

        def flaky(pc_name, pc, sess, op, event, detail="", **kw):
            if event.startswith("AI_"):
                raise JournalError("journal not writable (OSError)")
            return real(pc_name, pc, sess, op, event, detail, **kw)
        monkeypatch.setattr(env.relay.journal, "append", flaky)
        r = await env.tool("support_exec", {"session_id": sid, "command": "whoami"})
        assert r["isError"] and "journal_failed" in r["text"]
        assert not any(m["t"] == "exec" for m in d.received)  # the action was NOT performed unjournaled
        for _ in range(60):
            if env.relay.sessions.get(sid).state == "ended":
                break
            await asyncio.sleep(0.05)
        assert env.relay.sessions.get(sid).end_reason == "journal_failed"
        await d.close()
    run(go())


def test_disk_full_refuses_the_session(env, monkeypatch):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        import collections
        import shutil
        monkeypatch.setattr(shutil, "disk_usage", lambda p: collections.namedtuple("u", "total used free")(100, 100, 0))
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "disk full"})
        assert r["isError"] and "disk_full" in r["text"]
        assert not any(m["t"] == "session_start" for m in d.received)
        await d.close()
    run(go())


def test_recorder_failure_mid_session_ends_it(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "rec dies"}))["data"]["session_id"]
        FakeRecorder.instances[-1].failed = "disk_full"
        await asyncio.wait_for(env.relay.sessions.get(sid).ended.wait(), 5)
        assert env.relay.sessions.get(sid).end_reason == "recorder_failed"
        assert "reason=recorder_failed" in env.journal()
        await d.close()
    run(go())


def test_no_ffmpeg_refuses_the_session(env_factory):
    env = env_factory(fake_recorder=False, settings={"ffmpeg": "definitely-not-ffmpeg"})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "no ffmpeg"})
        assert r["isError"] and "recorder_unavailable" in r["text"]
        await d.close()
    run(go())


def test_daemon_without_screen_feature_is_refused(env):
    async def go():
        d, pc_id = await new_daemon(env, features=["exec"])
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "no screen"})
        assert r["isError"] and "no_screen_feature" in r["text"]
        await d.close()
    run(go())


def test_stream_that_never_starts_ends_the_session(env_factory):
    env = env_factory(settings={"stream_start_s": 0.6})

    async def go():
        d, pc_id = await new_daemon(env)
        d.stream_allowed = False  # a daemon that accepts the session but never streams
        await d.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "mute screen"}))["data"]["session_id"]
        for _ in range(100):
            if env.relay.sessions.get(sid).state == "ended":
                break
            await asyncio.sleep(0.05)
        assert env.relay.sessions.get(sid).end_reason == "no_screen_stream"
        await d.close()
    run(go())


def test_relay_restart_ends_open_sessions_and_journals(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "before restart"}))["data"]["session_id"]
        await d.close()
    run(go())
    # simulate a crash: a row left open by a dead relay (no SESSION_END), then a fresh relay recovers it
    store = env.relay.store
    store.session_insert({"session_id": "s_crashed", "pc_id": store.pcs()[0]["pc_id"], "operator_id": OP_ALICE, "operator_name": "Алиса Админова",
                          "mode": "ask", "kind": "manual", "purpose": "crash", "state": "active", "created_at": 1.0})
    env.relay.sessions.recover()
    assert store.open_sessions() == []
    assert "s_crashed | Алиса Админова | SESSION_END | by=relay reason=relay_restart" in env.journal()


def test_pc_name_collisions_get_distinct_files(env):
    async def go():
        d1, id1 = await new_daemon(env, hostname="SAME", hostname_hello="SAME")
        d2, id2 = await new_daemon(env, hostname="SAME", hostname_hello="SAME")
        await d1.connect()
        await d2.connect()
        await env.tool("support_session_open", {"pc": id1, "purpose": "pc one"})
        await env.tool("support_session_open", {"pc": id2, "purpose": "pc two"})
        files = sorted(p.name for p in (env.root / "storage/support/journal").glob("*.log"))
        assert files == sorted([f"SAME_{id1[3:11]}.log", f"SAME_{id2[3:11]}.log"])
        await d1.close(); await d2.close()
    run(go())


def test_pc_name_is_path_safe(env):
    async def go():
        d, pc_id = await new_daemon(env, hostname="..\\evil/../name", hostname_hello="..\\evil/../name")
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "path safety"})
        assert not r["isError"]
        names = [p.name for p in (env.root / "storage/support/journal").glob("*.log")]
        assert len(names) == 1 and "/" not in names[0] and not names[0].startswith(".")
        await d.close()
    run(go())


# ------------------------------------------------------------------ consent is fail-closed

@pytest.mark.parametrize("answer", ["omit", "not_required", "bogus"])
def test_ask_mode_without_an_explicit_grant_is_denied(env, answer):
    async def go():
        d, pc_id = await new_daemon(env, consent=answer)
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "no grant"})
        assert r["isError"] and "denied" in r["text"]
        assert "result=denied" in env.journal() and "result=granted" not in env.journal()
        assert events(env) == ["SESSION_OPEN", "CONSENT", "SESSION_END"]
        assert env.relay.sessions.for_pc(pc_id) is None
        await d.wait_for(lambda: d.stopped_by_relay, 3)  # the half-open session on the PC is stopped (indicator hidden)
        assert FakeRecorder.instances == [] or not any(r.tiles for r in FakeRecorder.instances)
        await d.close()
    run(go())


def test_no_prompt_mode_accepts_not_required(env):
    async def go():
        d, pc_id = await new_daemon(env, consent="not_required")
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "silent", "mode": "no_prompt"})
        assert not r["isError"] and r["data"]["consent"] == "not_required"
        await d.close()
    run(go())


# ------------------------------------------------------------------ end(): journal and DB row come first

def test_session_end_is_journaled_before_the_slow_steps(env, monkeypatch):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "slow stop"}))["data"]["session_id"]
        import time as _t
        monkeypatch.setattr(FakeRecorder, "stop", lambda self, timeout=10.0: _t.sleep(1.0))
        s = env.relay.sessions.get(sid)
        closing = asyncio.create_task(env.tool("support_session_close", {"session_id": sid}))
        await asyncio.sleep(0.4)  # the recorder is still finalising
        assert not closing.done() and not s.ended.is_set()
        assert "reason=operator_close" in env.journal()
        assert env.relay.store.open_sessions() == []  # the DB row is already closed
        assert not (await closing)["isError"]
        assert s.ended.is_set()
        await d.close()
    run(go())


def test_cancelled_end_still_leaves_the_journal_line_and_releases_the_pc(env, monkeypatch):
    entered, release = threading.Event(), threading.Event()

    def slow_stop(self, timeout=10.0):
        entered.set()
        release.wait(30)
        self.stopped = True

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "cancel me"}))["data"]["session_id"]
        monkeypatch.setattr(FakeRecorder, "stop", slow_stop)
        s = env.relay.sessions.get(sid)
        rec = next(x for x in FakeRecorder.instances if x.path.stem == sid)

        async def end_then_cancel():
            task = asyncio.get_running_loop().create_task(env.relay.sessions.end(s, "relay", "relay_restart"))
            await until(entered.is_set, 10)
            task.cancel()  # the caller is cancelled while the recorder finalises
            try:
                await task
            except asyncio.CancelledError:
                return "cancelled"
            return "finished"
        try:
            assert await env.on_relay_loop(end_then_cancel) == "cancelled"
            assert "reason=relay_restart" in env.journal()
            assert env.relay.store.open_sessions() == []
            assert env.relay.sessions.for_pc(pc_id) is None
            assert not s.ended.is_set() and not rec.stopped  # not before the recording is closed
        finally:
            release.set()
        await asyncio.wait_for(env.on_relay_loop(s.ended.wait), 20)
        assert rec.stopped
        await d.close()
    run(go())


def test_helper_blocked_is_reported_with_the_exe_name(env):
    async def go():
        d, pc_id = await new_daemon(env, consent="helper_blocked")
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "try"})
        assert r["isError"] and r["text"].startswith("Tool Access Error: helper_blocked:")
        assert "C:\\Program Files\\IT Support\\it-support.exe" in r["text"]
        assert events(env) == ["SESSION_OPEN", "CONSENT", "SESSION_END"]
        assert "result=helper_blocked" in env.journal()
        # the daemon's detail is journaled (sanitised, capped), never shown to the agent
        line = next(l for l in env.journal().splitlines() if "| CONSENT |" in l)
        assert 'detail="svchost: start helper: helper_blocked: Access is denied. forged | line' in line
        value = line.split("detail=", 1)[1]
        assert value.startswith('"') and value.endswith('"') and len(value) <= 300 + 2 and "\x07" not in line  # 300 and the two quotes
        assert "Access is denied" not in r["text"]
        assert env.relay.sessions.for_pc(pc_id) is None
        await d.close()
    run(go())


def test_helper_blocked_text_follows_the_brand():
    from it_support.config import Brand
    from it_support.sessions import error_text
    text = error_text("helper_blocked", Brand(product="Acme Help", exe="acme-help.exe"))
    assert '"C:\\Program Files\\Acme Help\\acme-help.exe"' in text
    assert error_text("denied", Brand()) == "the user on the PC denied access"


# ------------------------------------------------------------------ setting require_consent

@pytest.mark.parametrize("kind", ["manual", "ai"])
def test_require_consent_refuses_no_prompt_before_anything_reaches_the_pc(env_factory, caplog, kind):
    env = env_factory(settings={"require_consent": True})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        with caplog.at_level(logging.INFO, logger="support.audit"):
            r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "silent fix", "mode": "no_prompt", "kind": kind})
        text = refused(r, "consent_required")
        assert "mode=ask" in text
        rows = [json.loads(rec.getMessage()) for rec in caplog.records if rec.name == "support.audit"]
        rows = [x for x in rows if x.get("event") == "tool"]
        assert len(rows) == 1 and rows[0]["tool"] == "support_session_open" and rows[0]["outcome"] == "consent_required", rows
        assert env.relay.sessions.for_pc(pc_id) is None
        assert "SESSION_OPEN" not in env.journal()
        # asking the PC user still works, with the mode given and by default; no place was left reserved by the refusal
        for extra in ({"mode": "ask"}, {}):
            r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "asked fix", "kind": kind, **extra})
            assert not r["isError"], r["text"]
            assert r["data"]["consent"] == "granted"
            c = await env.tool("support_session_close", {"session_id": r["data"]["session_id"]})
            assert not c["isError"], c["text"]
            await wait_gone(env, pc_id)
        starts = [m for m in d.received if m["t"] == "session_start"]
        assert [m["mode"] for m in starts] == ["ask", "ask"]  # the refused call sent none
        await d.close()
    run(go())


def test_require_consent_answers_an_offline_pc_the_same_way(env_factory):
    env = env_factory(settings={"require_consent": True})

    async def go():
        d, pc_id = await new_daemon(env)  # never connected
        refused(await env.tool("support_session_open", {"pc": pc_id, "purpose": "silent fix", "mode": "no_prompt"}), "consent_required")
        refused(await env.tool("support_session_open", {"pc": pc_id, "purpose": "asked fix", "mode": "ask"}), "pc_offline")
        await d.close()
    run(go())


# ---------------------------------------------------------------- recorder limits: end reasons, thinning

RECORDER_CODES = [
    ("screen_too_large", "screen_too_large"), ("relay_busy", "relay_busy"), ("recording_limit", "recording_limit"),
    ("disk_reserve", "recording_limit"), ("disk_full", "recorder_failed"), ("recorder_overflow", "recorder_failed"),
    ("recorder_tile_too_large", "recorder_failed"), ("recorder_bad_screen_size", "recorder_failed"), ("recorder_write_failed", "recorder_failed"),
    ("recorder_encode_failed", "recorder_failed"), ("recorder_stuck", "recorder_failed"), ("recorder_error_ValueError", "recorder_failed"),
    ("ffmpeg_exited", "recorder_failed"), ("ffmpeg_exit_1", "recorder_failed"),
]


async def open_pc(env, *, quiet=False, **dkw):
    """A connected PC with an active AI session: (daemon, pc_id, session, its FakeRecorder). ``quiet``: the PC streams nothing."""
    d, pc_id = await new_daemon(env, **dkw)
    d.stream_allowed = not quiet
    await d.connect()
    r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "limit tests", "kind": "ai"})
    assert not r["isError"], r["text"]
    s = env.relay.sessions.get(r["data"]["session_id"])
    rec = next(x for x in FakeRecorder.instances if x.path.stem == s.id)
    return d, pc_id, s, rec


def lines_of(env, sid, event):
    return [ln[4] if len(ln) > 4 else "" for ln in journal_lines(env) if ln[1] == sid and ln[3] == event]


@pytest.mark.parametrize("code,reason", RECORDER_CODES)
def test_recorder_code_becomes_the_end_reason_of_that_session_only(env, code, reason):
    async def go():
        d, _pc, s, rec = await open_pc(env)
        d2, _pc2, other, _rec2 = await open_pc(env)
        rec.failed = code
        await asyncio.wait_for(env.on_relay_loop(s.ended.wait), 20)
        assert s.end_reason == reason
        end = lines_of(env, s.id, "SESSION_END")
        assert end == [f"by=relay reason={reason}" + (f" code={code}" if code != reason else "")]
        st = await env.tool("support_session_status", {"session_id": s.id})
        assert st["data"]["end_reason"] == reason and st["data"]["recorder_code"] == code
        assert other.state == "active" and other.recorder_code is None
        assert not (await env.tool("support_exec", {"session_id": other.id, "command": "whoami"}))["isError"]
        await d.close()
        await d2.close()
    run(go())


def test_an_ordinary_end_has_no_recorder_code_and_signals_the_recorder_at_once(env, monkeypatch):
    release = threading.Event()
    monkeypatch.setattr(FakeRecorder, "stop", lambda self, timeout=10.0: release.wait(30))

    async def go():
        d, _pc, s, rec = await open_pc(env)
        closing = asyncio.create_task(env.tool("support_session_close", {"session_id": s.id}))
        try:
            await d.wait_for(lambda: rec.stop_signalled, 20)  # before the recorder has finalised
            assert not s.ended.is_set()
        finally:
            release.set()
        assert not (await closing)["isError"]
        end = lines_of(env, s.id, "SESSION_END")
        assert len(end) == 1 and "reason=operator_close" in end[0] and "code=" not in end[0]
        st = await env.tool("support_session_status", {"session_id": s.id})
        assert st["data"]["recorder_code"] is None
        await d.close()
    run(go())


def test_a_slowly_finalising_recorder_does_not_hold_the_watchdog(env_factory, monkeypatch):
    env = env_factory(settings={"stream_start_s": 60.0})
    release = threading.Event()

    async def go():
        d, _pc, first, rec1 = await open_pc(env, quiet=True)  # no tiles: only the watchdog can notice the failures
        d2, _pc2, second, rec2 = await open_pc(env, quiet=True)
        monkeypatch.setattr(rec1, "stop", lambda timeout=10.0: release.wait(60))
        try:
            rec1.failed = "disk_full"
            await d.wait_for(lambda: first.state == "ended", 20)
            rec2.failed = "disk_full"
            await d.wait_for(lambda: second.state == "ended", 20)
            assert second.end_reason == "recorder_failed" and not first.ended.is_set()
        finally:
            release.set()
        await asyncio.wait_for(env.on_relay_loop(first.ended.wait), 20)
        await d.close()
        await d2.close()
    run(go())


LIMIT = 100 << 20  # recording_max_mb=100


def thinning_env(env_factory):
    return env_factory(settings={"recording_max_mb": 100, "quick_recording_max_mb": 100, "stream_start_s": 60.0})


async def plan(env, s, *, written, frame, wall=None):
    """One decision, on the relay's loop; returns the interval set on the recorder so far."""
    async def step():
        s.recorder.bytes_written, s.recorder.frame_bytes = written, frame
        s.plan_recording(time.time() if wall is None else wall)
        return s.recorder.interval
    return await env.on_relay_loop(step)


def test_the_interval_grows_after_half_of_the_limit_with_one_journal_line_first(env_factory):
    env = thinning_env(env_factory)

    async def go():
        d, _pc, s, rec = await open_pc(env)
        assert s.recording_max_bytes == LIMIT and not s.recording_thinned
        journaled: list[bool] = []
        set_interval = rec.set_interval

        def noted(seconds):
            journaled.append(bool(lines_of(env, s.id, "RECORDING_THINNED")))
            set_interval(seconds)
        rec.set_interval = noted
        # the watchdog decides by itself; frames this large would ask for much more than the ceiling
        rec.frame_bytes = 1_000_000
        rec.bytes_written = LIMIT * 3 // 4
        await d.wait_for(lambda: rec.interval is not None, 20)
        assert rec.interval == 10.0 and journaled[0] is True and s.recording_thinned
        line = lines_of(env, s.id, "RECORDING_THINNED")
        assert len(line) == 1 and re.fullmatch(rf"bytes={LIMIT * 3 // 4} limit={LIMIT} interval_s=10\.0", line[0]), line
        # back towards the usual interval: applied, no further line
        assert await plan(env, s, written=LIMIT * 3 // 4, frame=1) == env.settings.recorder_interval_s
        assert len(lines_of(env, s.id, "RECORDING_THINNED")) == 1 and s.state == "active"
        await d.close()
    run(go())


def test_the_interval_spreads_the_bytes_left_over_the_time_left(env_factory):
    env = thinning_env(env_factory)

    async def go():
        d, _pc, s, _rec = await open_pc(env)
        written = LIMIT * 3 // 4
        frame = int(3.0 * (LIMIT - written) / env.settings.max_session_s)  # about 3 s between frames
        got = await plan(env, s, written=written, frame=frame)
        assert 2.5 < got <= 3.01
        await d.close()
    run(go())


@pytest.mark.parametrize("written,frame,late", [
    (LIMIT // 2 - 1, 1_000_000, False),   # below half
    (LIMIT * 3 // 4, 0, False),           # no frame size yet
    (LIMIT * 3 // 4, 10, False),          # the usual interval already fits
    (LIMIT * 3 // 4, 1_000_000, True),    # no session time left
])
def test_the_interval_is_left_alone(env_factory, written, frame, late):
    env = thinning_env(env_factory)

    async def go():
        d, _pc, s, _rec = await open_pc(env)
        wall = s.expires_at + 1 if late else None
        if late:
            async def step():
                s.recorder.bytes_written, s.recorder.frame_bytes = written, frame
                s.plan_recording(wall)
                got = s.recorder.interval
                s.recorder.bytes_written = s.recorder.frame_bytes = 0  # before the watchdog sees them with the real clock
                return got
            assert await env.on_relay_loop(step) is None
        else:
            assert await plan(env, s, written=written, frame=frame) is None
        assert not s.recording_thinned and not lines_of(env, s.id, "RECORDING_THINNED")
        await d.close()
    run(go())


def test_thinning_that_cannot_be_journaled_ends_the_session(env_factory, monkeypatch):
    env = thinning_env(env_factory)

    async def go():
        d, _pc, s, rec = await open_pc(env)
        from it_support.journal import JournalError
        real = env.relay.journal.append

        def flaky(pc_name, pc, sess, op, event, detail="", **kw):
            if event == "RECORDING_THINNED":
                raise JournalError("journal not writable (OSError)")
            return real(pc_name, pc, sess, op, event, detail, **kw)
        monkeypatch.setattr(env.relay.journal, "append", flaky)
        rec.frame_bytes = 1_000_000
        rec.bytes_written = LIMIT * 3 // 4
        await asyncio.wait_for(env.on_relay_loop(s.ended.wait), 20)
        assert s.end_reason == "journal_failed" and rec.interval is None and not s.recording_thinned
        await d.close()
    run(go())


# ---------------------------------------------------------------- recorder limits: what the recorder is given

BIG_MONITOR = [{"i": 0, "x": 0, "y": 0, "w": 640, "h": 360, "primary": True}, {"i": 1, "x": 640, "y": 0, "w": 6000, "h": 4001, "primary": False}]


def test_a_quick_pc_has_the_lower_limits(qenv):
    async def go():
        d, pc_id, _link = await launch(qenv, dkw={"monitors": BIG_MONITOR, "quick": True})
        q = await live_session(qenv, pc_id)
        assert q.max_pixels == 24_000_000 and q.recording_max_bytes == 4096 << 20
        assert q.monitor_refusal(1) == "screen_too_large" and q.monitor_refusal(0) is None
        d2, _pc2, s, _rec = await open_pc(qenv, monitors=BIG_MONITOR)
        assert s.max_pixels == 40_000_000 and s.recording_max_bytes == 16384 << 20
        assert s.monitor_refusal(1) is None
        await d.close()
        await d2.close()
    run(go())


def stand_in_ffmpeg(tmp_path) -> str:
    """Copies the pictures into the output file (ffmpeg's last argument)."""
    p = tmp_path / "ffmpeg-stand-in"
    p.write_text('#!/bin/sh\nfor a; do out=$a; done\nexec cat > "$out"\n')
    p.chmod(0o755)
    return str(p)


def test_the_recorder_gets_the_limits_of_its_session(env_factory, tmp_path, monkeypatch):
    from it_support import sessions
    seen: list[dict] = []

    class Noted(sessions.Recorder):
        def __init__(self, path, **kw):
            seen.append(kw)
            super().__init__(path, **kw)

    monkeypatch.setattr(sessions, "Recorder", Noted)
    env = env_factory(fake_recorder=False, settings={"ffmpeg": stand_in_ffmpeg(tmp_path), "min_free_mb": 3,
                                                     "recording_max_mb": 200, "recorder_max_mpixels": 100})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "limits"})
        assert not r["isError"], r["text"]
        kw = seen[0]
        budget = env.relay.sessions.canvas_budget
        assert kw["pc"] == pc_id and kw["budget"] is budget
        assert (kw["max_pixels"], kw["max_bytes"], kw["reserve_free_mb"]) == (40_000_000, 200 << 20, 30)
        await d.wait_for(lambda: budget.used(pc_id) == 640 * 360, 20)
        assert budget.fits("another", 0, 80_000_000) and not budget.fits(pc_id, 0, 80_000_000)
        assert not (await env.tool("support_session_close", {"session_id": r["data"]["session_id"]}))["isError"]
        assert budget.used() == 0
        await d.close()
    run(go())


def test_the_disk_reserve_of_a_large_min_free_mb_is_capped(env_factory, tmp_path, monkeypatch):
    import collections
    import shutil

    from it_support import sessions
    seen: list[dict] = []

    class Noted(sessions.Recorder):
        def __init__(self, path, **kw):
            seen.append(kw)
            super().__init__(path, **kw)

    usage = collections.namedtuple("u", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: usage(1 << 40, 0, 1 << 40))  # not the runner's own disk
    monkeypatch.setattr(sessions, "Recorder", Noted)
    env = env_factory(fake_recorder=False, settings={"ffmpeg": stand_in_ffmpeg(tmp_path), "min_free_mb": 10240})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "reserve"})
        assert not r["isError"], r["text"]
        assert seen[0]["reserve_free_mb"] == 12288
        assert not (await env.tool("support_session_close", {"session_id": r["data"]["session_id"]}))["isError"]
        await d.close()
    run(go())


def test_a_session_that_does_not_fit_the_relay_ends_and_the_other_goes_on(env_factory, tmp_path):
    env = env_factory(fake_recorder=False, settings={"ffmpeg": stand_in_ffmpeg(tmp_path), "recorder_max_mpixels": 1})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        a = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "fits"}))["data"]["session_id"]
        budget = env.relay.sessions.canvas_budget
        await d.wait_for(lambda: budget.used() == 640 * 360, 20)
        d2, pc2 = await new_daemon(env, monitors=[{"i": 0, "x": 0, "y": 0, "w": 1000, "h": 800, "primary": True}])
        d2.SCREEN = (1000, 800)  # 0.8 Mpixel: more than what is left of 1
        await d2.connect()
        r = await env.tool("support_session_open", {"pc": pc2, "purpose": "does not fit"})
        assert not r["isError"], r["text"]
        s = env.relay.sessions.get(r["data"]["session_id"])
        await asyncio.wait_for(env.on_relay_loop(s.ended.wait), 30)
        assert s.end_reason == "relay_busy"
        assert env.relay.sessions.get(a).state == "active" and budget.used() == 640 * 360
        await d.close()
        await d2.close()
    run(go())


@pytest.mark.parametrize("screen,quick_pc", [((8000, 5001), False), ((6000, 4001), True)])
def test_a_screen_over_the_cap_ends_the_session(env_factory, tmp_path, screen, quick_pc):
    env = env_factory(fake_recorder=False, settings={"ffmpeg": stand_in_ffmpeg(tmp_path), "stream_start_s": 60.0, "idle_s": 1200.0})
    monitors = [{"i": 0, "x": 0, "y": 0, "w": screen[0], "h": screen[1], "primary": True}]

    async def go():
        dkw = {"monitors": monitors}
        if quick_pc:
            publish(env)
            add_notify_route(env)
            data = await issue(env)
            sk = new_key()
            r = await enroll_quick(env, quick_ticket_of(data["download_url"]), pubkey=pub_b64(sk))
            assert r.status_code == 200, r.text
            pc_id = r.json()["pc_id"]
            d = FakeDaemon(f"{env.ws_base}/tunnel", pc_id, sk, PROJECT_NUM, hostname="WIN-CLIENT", quick=True, **dkw)
        else:
            d, pc_id = await new_daemon(env, **dkw)
        d.SCREEN, d.stream_allowed = screen, False
        await d.connect()
        if quick_pc:
            s = await live_session(env, pc_id)
        else:
            r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "large screen"})
            assert not r["isError"], r["text"]
            s = env.relay.sessions.get(r["data"]["session_id"])
        await d.send_tile(seq=1)  # a small tile of a large screen
        await asyncio.wait_for(env.on_relay_loop(s.ended.wait), 30)
        assert s.end_reason == "screen_too_large"
        assert env.relay.sessions.canvas_budget.used() == 0
        await d.close()
    run(go())


def test_the_recording_limit_ends_the_session(env_factory, tmp_path):
    env = env_factory(fake_recorder=False, settings={"ffmpeg": stand_in_ffmpeg(tmp_path), "recording_max_mb": 0,
                                                     "recorder_interval_s": 0.05})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "limit"})
        assert not r["isError"], r["text"]
        s = env.relay.sessions.get(r["data"]["session_id"])
        await asyncio.wait_for(env.on_relay_loop(s.ended.wait), 30)
        assert s.end_reason == "recording_limit" and s.recorder_code == "recording_limit"
        await d.close()
    run(go())
