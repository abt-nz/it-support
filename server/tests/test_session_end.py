# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""A session ends completely, whichever step of its end fails: every step of the synchronous part on its own, the slow part (daemon stop,
kick, recorder finalisation) as a task that a cancelled caller does not interrupt and that SessionManager.stop() waits for, a quick PC whose
revocation cannot be stored, and the end reasons a PC may give."""
from __future__ import annotations

import asyncio
import inspect
import logging
import sqlite3
import threading
import time
from types import SimpleNamespace

import pytest

from conftest import MEMBERS, OP_ALICE, PROJECT_NUM, FakeRecorder, new_daemon, run
from fake_daemon import FakeDaemon, Rejected
from it_support import quick
from it_support.journal import JournalError, quote_value
from it_support.tunnel import drop_revoked
from test_multi_operator import two as two_operators
from test_quick import add_notify_route, journal_of, launch, live_session, publish, qenv, row, until  # noqa: F401  (qenv is a fixture)
from test_viewer_sender import link_ticket, watch

BOOM = "boom-of-this-step"
ALICE = MEMBERS[OP_ALICE]


# ------------------------------------------------------------------ harness

async def on_loop(env, fn):
    """Run the plain function ``fn`` on the relay's loop."""
    async def call():
        return fn()
    return await env.on_relay_loop(call)


def recorder_of(s):
    (rec,) = [r for r in FakeRecorder.instances if r.path.stem == s.id]
    return rec


async def opened(env):
    """A connected PC with an active manual session: (daemon, pc_id, session)."""
    d, pc_id = await new_daemon(env)
    await d.connect()
    r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "end me", "kind": "manual"})
    assert not r["isError"], r["text"]
    return d, pc_id, env.relay.sessions.get(r["data"]["session_id"])


async def end(env, s, reason="test_end"):
    await asyncio.wait_for(env.on_relay_loop(lambda: env.relay.sessions.end(s, "relay", reason)), 20)


async def ended(env, s):
    await asyncio.wait_for(env.on_relay_loop(s.ended.wait), 20)


def end_lines(env, s) -> list[list[str]]:
    """The session's SESSION_END lines, each split into time, session, operator, event, detail."""
    lines = [ln.split(" | ", 4) for ln in env.journal().splitlines() if ln]
    return [ln for ln in lines if ln[1] == s.id and ln[3] == "SESSION_END"]


def quick_ends(env, pc_id) -> list[list[str]]:
    return [ln.split(" | ", 4) for ln in journal_of(env, pc_id).splitlines() if " | QUICK_END | " in ln]


def warned(caplog, s) -> bool:
    """A warning of the relay about the injected failure (it names the error or the session)."""
    for r in caplog.records:
        if r.name.startswith("support") and r.levelno >= logging.WARNING:
            text = r.getMessage() + (f" {r.exc_info[1]}" if r.exc_info else "")
            if BOOM in text or s.id in text:
                return True
    return False


def raising(exc_type=RuntimeError):
    def boom(*_args, **_kwargs):
        raise exc_type(BOOM)
    return boom


locked = raising(sqlite3.OperationalError)


def blocked_stop(monkeypatch, rec) -> tuple[threading.Event, threading.Event]:
    """``rec.stop`` waits for ``release``; ``reached`` tells that it was entered."""
    reached, release = threading.Event(), threading.Event()
    real = rec.stop

    def stop(timeout=10.0):
        reached.set()
        release.wait(30)
        real(timeout)
    monkeypatch.setattr(rec, "stop", stop)
    return reached, release


# ------------------------------------------------------------------ the synchronous part: one failing step

def break_step(env, monkeypatch, step) -> None:
    store, journal = env.relay.store, env.relay.journal
    if step == "jobs":
        monkeypatch.setattr(env.relay.jobs, "kill_session", raising())
    elif step in ("journal", "journal_bug"):
        real_append = journal.append
        error = JournalError if step == "journal" else RuntimeError

        def append(*args, **kwargs):
            if args[4] == "SESSION_END":
                raise error(BOOM)
            return real_append(*args, **kwargs)
        monkeypatch.setattr(journal, "append", append)
    elif step == "db_row":
        real_update = store.session_update

        def update(session_id, **kwargs):
            if kwargs.get("state") == "ended":
                raise sqlite3.OperationalError(BOOM)
            return real_update(session_id, **kwargs)
        monkeypatch.setattr(store, "session_update", update)
    elif step == "quick":
        monkeypatch.setattr(quick, "on_session_end", raising())
    elif step == "participants_close":
        monkeypatch.setattr(store, "participants_close", locked)


@pytest.mark.parametrize("step", ["jobs", "journal", "journal_bug", "db_row", "quick", "participants_close", "viewer_close"])
def test_a_failing_step_of_the_synchronous_part_does_not_stop_the_others(qenv, monkeypatch, caplog, step):
    env = qenv

    async def go():
        if step == "quick":  # only a quick PC has a quick step
            d, pc_id, _ = await launch(env)
            s = await live_session(env, pc_id)
        else:
            d, pc_id, s = await opened(env)
        rec, data = recorder_of(s), {"session_id": s.id}
        first, first_server = await watch(env, data, await link_ticket(env, data))
        second, _ = await watch(env, data, await link_ticket(env, data))
        await link_ticket(env, data)  # a ticket nobody uses
        killed = []
        real_kill = env.relay.jobs.kill_session

        def kill_session(session, reason):
            killed.append(session.id)
            return real_kill(session, reason)
        monkeypatch.setattr(env.relay.jobs, "kill_session", kill_session)
        with monkeypatch.context() as m:
            break_step(env, m, step)
            if step == "viewer_close":
                m.setattr(first_server, "close", raising())
            await end(env, s)
            await ended(env, s)
        assert warned(caplog, s), caplog.text

        # the session is ended, its recorder stopped, the PC free
        assert s.state == "ended" and s.end_reason == "test_end" and rec.stopped
        assert env.relay.sessions.for_pc(pc_id) is None
        assert s.id not in s.tunnel.sessions and s.tunnel.streams.get(s.stream) is not s
        # the other steps are done
        assert not any(p.live for p in s.participants.values())
        assert not s.viewers
        assert not any(v[0] == s.id for v in list(env.relay.sessions.tickets.values()))
        assert not any(v[0] == s.id for v in list(env.relay.sessions.resume.values()))
        if step != "jobs":
            assert killed == [s.id]
        if step not in ("journal", "journal_bug"):
            assert len(end_lines(env, s)) == 1
        if step != "db_row":
            assert s.id not in [r["session_id"] for r in env.relay.store.open_sessions()]
        if step != "participants_close":
            assert {r["state"] for r in env.relay.store.session_participants(s.id)} == {"left"}
        for v in (second,) if step == "viewer_close" else (first, second):
            await v.wait(lambda: any(msg["state"] == "ended" for msg in v.of("state")), 10)
        await d.wait_for(lambda: d.stopped_by_relay, 5)
        if step == "quick":  # the kick happens whatever the quick step did
            await asyncio.wait_for(d.closed.wait(), 5)
            assert d.close_code == 4403 and {"t": "reject", "reason": "revoked"} in d.received
        else:
            again = await env.tool("support_session_open", {"pc": pc_id, "purpose": "the PC is free"})
            assert not again["isError"], again["text"]
        await first.ws.close()
        await second.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ the slow part

@pytest.mark.parametrize("step", ["session_stop", "kick", "recorder"])
def test_a_failing_step_of_the_slow_part_leaves_the_later_ones(qenv, monkeypatch, caplog, step):
    env = qenv

    async def go():
        d, pc_id, _ = await launch(env)  # a quick PC has all three steps
        s = await live_session(env, pc_id)
        rec, order = recorder_of(s), []
        real_kick, real_send, real_stop = quick.kick, s.tunnel.send_json, rec.stop

        async def send(obj):
            if obj.get("t") == "session_stop":
                order.append("session_stop")
                if step == "session_stop":
                    raise RuntimeError(BOOM)
            await real_send(obj)

        async def kick(relay, pc):
            order.append("kick")
            if step == "kick":
                raise RuntimeError(BOOM)
            return await real_kick(relay, pc)

        def stop(timeout=10.0):
            order.append("recorder")
            if step == "recorder":
                raise RuntimeError(BOOM)
            real_stop(timeout)
        monkeypatch.setattr(s.tunnel, "send_json", send)
        monkeypatch.setattr(quick, "kick", kick)
        monkeypatch.setattr(rec, "stop", stop)
        await end(env, s)  # the failure does not reach the caller
        await ended(env, s)
        assert order == ["session_stop", "kick", "recorder"]
        assert warned(caplog, s), caplog.text
        assert rec.stopped is (step != "recorder")
        if step != "kick":
            await asyncio.wait_for(d.closed.wait(), 5)
            assert d.close_code == 4403
        await until(lambda: not env.relay.sessions._end_tasks)
        await d.close()
    run(go())


@pytest.mark.parametrize("entry, blocked", [
    ("end", "session_stop"), ("end", "recorder"), ("end_many", "session_stop"), ("end_many", "recorder"), ("on_tunnel_closed", "recorder")])
def test_a_cancelled_caller_does_not_interrupt_the_slow_part(env, monkeypatch, entry, blocked):
    release = threading.Event()

    async def go():
        d, _pc, s = await opened(env)
        rec, mgr = recorder_of(s), env.relay.sessions
        reached = threading.Event()
        real_stop = rec.stop

        def stop(timeout=10.0):
            if blocked == "recorder":
                reached.set()
                release.wait(30)
            real_stop(timeout)
        monkeypatch.setattr(rec, "stop", stop)

        async def cancel_the_caller():
            gate = asyncio.Event()
            real_send = s.tunnel.send_json

            async def send(obj):
                if blocked == "session_stop" and obj.get("t") == "session_stop":
                    reached.set()
                    await gate.wait()
                await real_send(obj)
            monkeypatch.setattr(s.tunnel, "send_json", send)
            caller = {"end": lambda: mgr.end(s, "relay", "test_end"), "end_many": lambda: mgr.end_many([s], "relay", "test_end"),
                      "on_tunnel_closed": lambda: mgr.on_tunnel_closed(s.tunnel, "tunnel_lost")}[entry]
            task = asyncio.create_task(caller())
            await until(reached.is_set, 10)
            task.cancel()
            await asyncio.wait({task}, timeout=10)
            assert task.cancelled()
            assert not s.ended.is_set() and not rec.stopped
            gate.set()
        try:
            await env.on_relay_loop(cancel_the_caller)
        finally:
            release.set()
        await ended(env, s)
        assert rec.stopped
        await d.close()
    run(go())


@pytest.mark.parametrize("caller", ["awaiting", "spawned"])
def test_stop_waits_for_an_end_that_is_in_flight(env, monkeypatch, caller):
    async def go():
        d, _pc, s = await opened(env)
        rec, mgr = recorder_of(s), env.relay.sessions
        reached, release = blocked_stop(monkeypatch, rec)

        async def stop_with_an_end_in_flight():
            ending = mgr.end(s, "relay", "test_end")
            task = mgr.spawn(ending) if caller == "spawned" else asyncio.create_task(ending)
            await until(reached.is_set, 10)
            assert mgr._end_tasks
            stopping = asyncio.create_task(mgr.stop())
            done, _ = await asyncio.wait({stopping}, timeout=0.5)
            assert not done and not s.ended.is_set()
            release.set()
            await asyncio.wait_for(stopping, 10)
            assert rec.stopped and s.ended.is_set()
            await asyncio.wait({task}, timeout=10)
        try:
            await env.on_relay_loop(stop_with_an_end_in_flight)
        finally:
            release.set()
        await d.close()
    run(go())


def test_the_tunnel_goes_on_while_an_end_the_pc_reported_is_still_finalising(env, monkeypatch):
    async def go():
        d, pc_id, s = await opened(env)
        reached, release = blocked_stop(monkeypatch, recorder_of(s))
        try:
            await d.end_session("client_abort")
            await until(reached.is_set, 10)
            # the PC's answer to the next session_start is read by the tunnel's receive loop
            r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "the next one"}, timeout=20)
            assert not r["isError"], r["text"]
            assert not s.ended.is_set()
        finally:
            release.set()
        await ended(env, s)
        await d.close()
    run(go())


# ------------------------------------------------------------------ a quick PC whose revocation cannot be stored

@pytest.fixture()
def still_qenv(env_factory):
    """qenv whose watchdog does not run during the test: the retry and the orphan pass run only when a test calls them."""
    e = env_factory(settings={"idle_s": 1200.0, "watchdog_s": 3600.0})
    publish(e)
    e.notes = add_notify_route(e)
    return e


async def retry(env) -> None:
    async def call():
        result = quick.retry_revocations(env.relay)
        if inspect.isawaitable(result):
            await result
    await env.on_relay_loop(call)


async def orphan_pass(env) -> list:
    """The orphan pass, as if long after the enrolment."""
    return await on_loop(env, lambda: quick.sweep(env.relay, time.time() + env.settings.quick_orphan_s + 60))


def run_over(env, pc_id) -> bool:
    return quick.run_over(env.relay, pc_id)


def remember(env, pc_id) -> None:
    env.relay.sessions.quick_unrevoked[pc_id] = {"pc": row(env, pc_id), "reason": "operator_close", "issuer_name": ALICE}


@pytest.mark.parametrize("broken", [("revoke",), ("revoke", "pc")], ids=["revoke", "revoke_and_pc"])
def test_a_quick_pc_whose_revocation_is_not_stored_stays_shut_out(still_qenv, monkeypatch, broken):
    env = still_qenv

    async def go():
        d, pc_id, _ = await launch(env)
        s = await live_session(env, pc_id)
        rec, name = recorder_of(s), row(env, pc_id)["name"]
        with monkeypatch.context() as m:
            for method in broken:
                m.setattr(env.relay.store, method, locked)
            await end(env, s, "operator_close")
            await ended(env, s)
            await asyncio.wait_for(d.closed.wait(), 5)
            await retry(env)  # still not stored: it does not raise and forgets nothing
        assert d.close_code == 4403 and {"t": "reject", "reason": "revoked"} in d.received and rec.stopped
        assert row(env, pc_id)["state"] == "active" and run_over(env, pc_id) and quick_ends(env, pc_id) == []
        entry = env.relay.sessions.quick_unrevoked[pc_id]
        assert entry["reason"] == "operator_close" and entry["issuer_name"] == ALICE
        assert entry["pc"]["pc_id"] == pc_id and entry["pc"]["name"] == name
        # its program comes back: refused as a revoked one; no operator opens a new session
        with pytest.raises(Rejected) as ei:
            await FakeDaemon(d.ws_url, pc_id, d.sk, PROJECT_NUM).connect()
        assert ei.value.reason == "revoked" or ei.value.code == 4403
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "once more"})
        assert r["isError"] and "unknown_pc" in r["text"], r["text"]
        assert env.relay.sessions.for_pc(pc_id) is None
        # the orphan pass leaves it to the retry, which keeps the original reason
        assert await orphan_pass(env) == []
        assert row(env, pc_id)["state"] == "active" and quick_ends(env, pc_id) == []
        await retry(env)
        assert row(env, pc_id)["state"] == "revoked"
        assert not run_over(env, pc_id) and pc_id not in env.relay.sessions.quick_unrevoked
        await retry(env)
        assert await orphan_pass(env) == []
        (line,) = quick_ends(env, pc_id)
        assert line[2] == ALICE and line[4] == "reason=operator_close"
    run(go())


def test_the_watchdog_stores_the_revocation_later(qenv, monkeypatch):
    env = qenv

    async def go():
        d, pc_id, _ = await launch(env)
        s = await live_session(env, pc_id)
        tries = []

        def revoke(pc):
            tries.append(pc)
            raise sqlite3.OperationalError(BOOM)
        with monkeypatch.context() as m:
            m.setattr(env.relay.store, "revoke", revoke)
            await end(env, s, "operator_close")
            await until(lambda: len(tries) >= 3, 15)  # the end's own try and the watchdog's
            assert run_over(env, pc_id) and row(env, pc_id)["state"] == "active"
        await until(lambda: row(env, pc_id)["state"] == "revoked" and not run_over(env, pc_id), 15)
        await until(lambda: quick_ends(env, pc_id), 10)
        (line,) = quick_ends(env, pc_id)
        assert line[4] == "reason=operator_close"
        await d.close()
    run(go())


@pytest.mark.parametrize("path, reason", [
    ("finish", "no_ticket"), ("refused", "open_failed_capacity"), ("sweep", "orphan"), ("recover", "relay_restart")])
def test_every_way_a_quick_run_ends_remembers_an_unstored_revocation(still_qenv, monkeypatch, path, reason):
    env = still_qenv

    async def go():
        _d, pc_id, _ = await launch(env, connect=False)
        pc = row(env, pc_id)

        async def run_path():
            if path == "finish":
                await quick.finish(env.relay, pc, "no_ticket", ALICE)
            elif path == "refused":
                quick.refused(env.relay, pc, "capacity")
            elif path == "sweep":
                assert quick.sweep(env.relay, time.time() + env.settings.quick_orphan_s + 60) == []  # none was revoked
            else:
                quick.recover(env.relay)
        def told() -> list[str]:
            return [n["body"]["code"] for n in env.notes if n["body"]["event"] == "quick_open_failed"]
        with monkeypatch.context() as m:
            m.setattr(env.relay.store, "revoke", locked)
            await env.on_relay_loop(run_path)
        entry = env.relay.sessions.quick_unrevoked[pc_id]
        assert entry["reason"] == reason and entry["issuer_name"] == ALICE and entry["pc"]["name"] == pc["name"]
        if path == "refused":  # the issuer is told although the revocation is not stored
            await until(told)
        await retry(env)
        assert row(env, pc_id)["state"] == "revoked" and not run_over(env, pc_id)
        (line,) = quick_ends(env, pc_id)
        assert line[2] == ALICE and line[4] == f"reason={reason}"
        assert told() == (["capacity"] if path == "refused" else [])
    run(go())


def test_a_remembered_pc_that_was_revoked_meanwhile_is_forgotten(still_qenv, monkeypatch):
    env = still_qenv

    async def go():
        _d, pc_id, _ = await launch(env, connect=False)
        pc = row(env, pc_id)
        with monkeypatch.context() as m:
            m.setattr(env.relay.store, "revoke", locked)
            await env.on_relay_loop(lambda: quick.finish(env.relay, pc, "no_ticket"))
        assert run_over(env, pc_id)
        assert env.relay.store.revoke(pc_id)
        await retry(env)  # store.revoke returns without an error: nothing is left to do
        assert not run_over(env, pc_id)
    run(go())


def test_a_remembered_pc_gets_no_auto_open_and_no_tunnel(still_qenv, monkeypatch):
    env = still_qenv

    async def go():
        d, pc_id, _ = await launch(env, connect=False)
        pc, opens = row(env, pc_id), []

        async def open_participant(*args, **kwargs):
            opens.append(args)
            raise AssertionError("a session was opened")
        monkeypatch.setattr(env.relay.sessions, "open_participant", open_participant)
        tunnel = SimpleNamespace(elevated=False, user_name="Client", hostname="WIN-CLIENT", ip="127.0.0.1")

        async def auto_open():
            remember(env, pc_id)
            await quick.quick_start(env.relay, tunnel, pc)
        await env.on_relay_loop(auto_open)
        assert opens == []
        with pytest.raises(Rejected) as ei:
            await d.connect()
        assert ei.value.reason == "revoked" or ei.value.code == 4403
    run(go())


def test_a_remembered_pc_is_not_joined(still_qenv):
    env = still_qenv

    async def go():
        d, pc_id, _ = await launch(env)
        s = await live_session(env, pc_id)
        places = len(s.live_participants())
        await on_loop(env, lambda: remember(env, pc_id))
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "join it", "kind": "ai"})
        assert r["isError"] and "unknown_pc" in r["text"], r["text"]
        assert len(s.live_participants()) == places
        await d.close()
    run(go())


def test_the_revoked_sweep_kicks_a_remembered_pc_when_its_query_fails(still_qenv, monkeypatch):
    env = still_qenv

    async def go():
        d, pc_id, _ = await launch(env)
        await live_session(env, pc_id)

        def sweep_revoked():
            remember(env, pc_id)
            try:
                drop_revoked(env.relay)
            except sqlite3.OperationalError:
                pass
        with monkeypatch.context() as m:
            m.setattr(env.relay.store, "revoked_among", locked)
            await on_loop(env, sweep_revoked)
            await asyncio.wait_for(d.closed.wait(), 10)
        assert d.close_code == 4403 and {"t": "reject", "reason": "revoked"} in d.received
    run(go())


@pytest.mark.parametrize("unreadable, issuer", [("pc", ALICE), ("quick_for_pc", "-")])
def test_the_end_of_a_quick_run_does_not_depend_on_reading_the_pc(qenv, monkeypatch, unreadable, issuer):
    env = qenv

    async def go():
        d, pc_id, _ = await launch(env)
        s = await live_session(env, pc_id)
        with monkeypatch.context() as m:
            m.setattr(env.relay.store, unreadable, locked)
            await end(env, s, "operator_close")
            await ended(env, s)
            await asyncio.wait_for(d.closed.wait(), 5)
        assert d.close_code == 4403 and row(env, pc_id)["state"] == "revoked"
        (line,) = quick_ends(env, pc_id)
        assert line[2] == issuer and line[4] == "reason=operator_close"
    run(go())


# ------------------------------------------------------------------ the end reason a PC gives

async def reported_end(env, fields: dict, want: str, detail: str | None) -> None:
    """The PC reports the end with ``fields``; the session ends with ``want`` everywhere. ``detail`` None: only its start is checked."""
    d, _pc, s = await opened(env)
    await d.send({"t": "session_ended", "session_id": s.id, "at": 1700000000, **fields})
    await ended(env, s)
    assert s.end_reason == want
    assert env.relay.store._db.execute("SELECT end_reason FROM sessions WHERE session_id=?", (s.id,)).fetchone()[0] == want
    (line,) = end_lines(env, s)
    if detail is None:
        assert line[4] == f"by=daemon reason={want}" or line[4].startswith(f"by=daemon reason={want} pc_reason=")
    else:
        assert line[4] == detail
    await d.close()


@pytest.mark.parametrize("by", ["client_abort", "helper_lost", "user_logoff", "service_stop"])
def test_a_known_end_reason_of_the_pc_is_kept(env, by):
    run(reported_end(env, {"by": by}, by, f"by=daemon reason={by}"))


@pytest.mark.parametrize("fields", [{}, {"by": ""}], ids=["missing", "empty"])
def test_an_end_without_a_reason_is_client_abort(env, fields):
    run(reported_end(env, fields, "client_abort", "by=daemon reason=client_abort"))


@pytest.mark.parametrize("by", [5, 0, True, False, ["client_abort"], {"by": "client_abort"}],
                         ids=["int", "zero", "true", "false", "list", "object"])
def test_an_end_reason_that_is_not_a_string_is_pc_other(env, by):
    run(reported_end(env, {"by": by}, "pc_other", None))


@pytest.mark.parametrize("by", ["something_else", "closed code=0", "tunnel_lost", "operator_close"],
                         ids=["unknown", "spaced", "relay_tunnel_lost", "relay_operator_close"])
def test_an_unknown_end_reason_is_pc_other_and_its_text_is_quoted(env, by):
    run(reported_end(env, {"by": by}, "pc_other", f"by=daemon reason=pc_other pc_reason={quote_value(by)}"))


def test_consent_required_is_still_told_from_the_detail(env):
    run(reported_end(env, {"by": "client_abort", "detail": "consent_required"}, "consent_required", "by=daemon reason=consent_required"))


def test_the_consent_detail_does_not_make_an_unknown_reason_known(env):
    run(reported_end(env, {"by": "other", "detail": "consent_required"}, "pc_other", "by=daemon reason=pc_other pc_reason=other"))


# ------------------------------------------------------------------ the operator of SESSION_END when nobody is named

@pytest.mark.parametrize("cause", ["pc_reports_it", "tunnel_lost", "relay"])
def test_session_end_names_the_operator_who_led_the_session_at_its_end(env, cause):
    async def go():
        d, _pc, a, _b = await two_operators(env)
        s = env.relay.sessions.get(a["session_id"])
        r = await env.tool("support_session_close", {"session_id": s.id})  # the opener leaves first
        assert not r["isError"] and r["data"]["ended"] is False, r["text"]
        if cause == "pc_reports_it":
            await d.send({"t": "session_ended", "session_id": s.id, "by": "client_abort", "at": 1700000000})
        elif cause == "tunnel_lost":
            await d.close()
        else:
            await end(env, s, "max_duration")
        await ended(env, s)
        (line,) = end_lines(env, s)
        assert line[2] == "Bob", line
        await d.close()
    run(go())
