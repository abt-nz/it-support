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
from urllib.parse import urlparse

import pytest

from conftest import OP_ALICE, OP_BOB, OP_EVE, FakeRecorder, new_daemon, run
from test_target_user_spec import refused


async def open_session(env, d, pc_id, **extra):
    task = asyncio.create_task(env.tool("support_session_open", {"pc": pc_id, "purpose": "fix printer", **extra}))
    return task


async def wait_gone(env, pc_id):
    """The session left the manager (end() finished: recorder stopped, journal written)."""
    for _ in range(100):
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
        assert first[2] == "Алиса Админова" and "purpose=fix printer" in first[4] and "mode=ask" in first[4]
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
def test_daemon_refusals_are_reported_and_journaled(env, behavior):
    reported = "timeout" if behavior == "timeout_err" else behavior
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
    env = env_factory(settings={"idle_s": 1.0})

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "busy one", "kind": "ai"}))["data"]["session_id"]
        for _ in range(6):
            await asyncio.sleep(0.4)
            assert not (await env.tool("support_exec", {"session_id": sid, "command": "ping"}))["isError"]
        assert env.relay.sessions.get(sid).state == "active"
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

        def flaky(pc_name, pc, sess, op, event, detail=""):
            if event.startswith("AI_"):
                raise JournalError("journal not writable (OSError)")
            return real(pc_name, pc, sess, op, event, detail)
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
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        sid = (await env.tool("support_session_open", {"pc": pc_id, "purpose": "cancel me"}))["data"]["session_id"]
        import time as _t
        monkeypatch.setattr(FakeRecorder, "stop", lambda self, timeout=10.0: _t.sleep(1.0))
        s = env.relay.sessions.get(sid)

        async def end_then_cancel():
            task = asyncio.get_running_loop().create_task(env.relay.sessions.end(s, "relay", "relay_restart"))
            await asyncio.sleep(0.2)
            task.cancel()  # SessionManager.stop() cancels its spawned tasks
            try:
                await task
            except asyncio.CancelledError:
                return "cancelled"
            return "finished"
        assert await env.on_relay_loop(end_then_cancel) == "cancelled"
        assert "reason=relay_restart" in env.journal()
        assert env.relay.store.open_sessions() == []
        assert env.relay.sessions.for_pc(pc_id) is None and s.ended.is_set()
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
        assert "detail=svchost: start helper: helper_blocked: Access is denied. forged | line" in line
        assert len(line.split("detail=", 1)[1]) <= 300 and "\x07" not in line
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
