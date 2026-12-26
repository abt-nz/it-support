# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Who keeps a place when the relay is full (`max_tunnels`, PROTOCOL.md "Handshake and tunnel"): a PC enrolled earlier takes the place of the
newest one without a session, PCs of a pool that is not active go first, a quick-support PC gets in without the comparison of age."""
from __future__ import annotations

import asyncio
import threading
import time

import pytest

from conftest import OP_BOB, new_daemon, run
from fake_daemon import FakeDaemon, Rejected, pub_b64
from it_support import quick, wsguard
from it_support import tunnel as tunnel_mod
from test_jobs import until
from test_pools_admin import aadm, make, pool_daemon, put_pool
from test_prelogin_raw import RawWs, hello_of, prove
from test_quick import add_notify_route, assert_ended, journal_of, launch, publish

# sessions a test holds open (or leaves unanswered) stay as they are for its whole run
SETTINGS = {"enroll_per_min": 1000, "stream_start_s": 60.0, "consent_timeout_s": 30.0, "open_wait_s": 40.0}
QUICK = {"idle_s": 1200.0, "quick_orphan_s": 100_000.0}


def relay(env_factory, places: int, **settings):
    return env_factory(settings={**SETTINGS, "max_tunnels": places, **settings})


def set_created(env, pc_id: str, at: float) -> None:
    """Move the PC's enrolment time."""
    store = env.relay.store
    with store._lock:
        store._db.execute("UPDATE pcs SET created_at=? WHERE pc_id=?", (at, pc_id))


async def fleet(env, count: int) -> list[FakeDaemon]:
    """`count` PCs, none connected; the first was enrolled longest ago."""
    base = time.time() - 1000
    out = []
    for i in range(count):
        d, pc_id = await new_daemon(env)
        set_created(env, pc_id, base + i)
        out.append(d)
    return out


def same_pc(d: FakeDaemon) -> FakeDaemon:
    """Another connection of the same PC."""
    return FakeDaemon(d.ws_url, d.pc_id, d.sk, d.project_num, hostname=d.hostname)


def ids(*daemons) -> set[str]:
    return {d.pc_id for d in daemons}


def registered(env) -> set[str]:
    return {t.pc_id for t in env.relay.registry.all()}


async def connect(*daemons) -> None:
    for d in daemons:
        await d.connect()


async def close(*daemons) -> None:
    for d in daemons:
        if d.ws is not None:
            await d.close()


async def refused(d: FakeDaemon) -> None:
    with pytest.raises(Rejected) as e:
        await d.connect()
    assert (e.value.reason, e.value.code) == ("capacity", 1013)


async def pushed_off(d: FakeDaemon) -> None:
    await asyncio.wait_for(d.closed.wait(), 20)
    assert d.close_code == 1013
    assert {"t": "reject", "reason": "capacity"} in d.received


def stays(*daemons) -> None:
    assert not [d.pc_id for d in daemons if d.closed.is_set()]


async def mark_closed(env, pc_id: str) -> None:
    """The relay holds this connection as closed but still has it registered."""
    async def go():
        next(t for t in env.relay.registry.all() if t.pc_id == pc_id).closed = True
    await env.on_relay_loop(go)


async def open_on(env, d: FakeDaemon) -> asyncio.Task:
    """A session on the connected PC, live for the relay: active, or (consent "timeout") still waiting for the PC user's answer."""
    task = asyncio.create_task(env.tool("support_session_open", {"pc": d.pc_id, "purpose": "places", "kind": "manual"}, timeout=60))
    await until(lambda: d.starts and env.relay.sessions.live_for_pc(d.pc_id))
    if d.consent != "timeout":
        r = await task
        assert not r["isError"], r["text"]
    return task


# ------------------------------------------------------------------ the order by enrolment time

def test_a_pc_enrolled_earlier_takes_the_place_of_the_newest_one(env_factory):
    env = relay(env_factory, 3)

    async def go():
        first, second, third, newest = await fleet(env, 4)
        await connect(second, newest, third)  # the order of connecting does not matter, the enrolment time does
        await first.connect()
        await pushed_off(newest)
        await until(lambda: registered(env) == ids(first, second, third))
        assert env.relay.registry.count() == 3
        stays(first, second, third)
        await close(first, second, third)
    run(go())


def test_the_newest_pc_is_refused_and_nobody_is_disconnected(env_factory):
    env = relay(env_factory, 3)

    async def go():
        first, second, third, newest = await fleet(env, 4)
        await connect(third, first, second)
        await refused(newest)
        assert registered(env) == ids(first, second, third)
        stays(first, second, third)
        await close(first, second, third)
    run(go())


def test_equal_enrolment_times_do_not_push_off(env_factory):
    env = relay(env_factory, 1)

    async def go():
        a, b = await fleet(env, 2)
        at = time.time() - 500
        set_created(env, a.pc_id, at)
        set_created(env, b.pc_id, at)
        await a.connect()
        await refused(b)
        stays(a)
        await a.close()
    run(go())


# ------------------------------------------------------------------ a PC in a session keeps its place

@pytest.mark.parametrize("consent", ["grant", "timeout"], ids=["active_session", "waiting_for_consent"])
def test_a_pc_with_a_session_keeps_its_place_and_the_next_newest_goes(env_factory, consent):
    env = relay(env_factory, 3)

    async def go():
        first, second, third, newest = await fleet(env, 4)
        newest.consent = consent
        await connect(second, third, newest)
        opening = await open_on(env, newest)
        await first.connect()
        await pushed_off(third)
        await until(lambda: registered(env) == ids(first, second, newest))
        stays(first, second, newest)
        assert env.relay.sessions.live_for_pc(newest.pc_id)
        await close(newest)
        await opening
        await close(first, second)
    run(go())


def test_when_everybody_else_is_in_a_session_the_login_is_refused(env_factory):
    env = relay(env_factory, 2)

    async def go():
        first, second, third = await fleet(env, 3)
        await connect(second, third)
        await open_on(env, second)
        await open_on(env, third)
        await refused(first)
        assert registered(env) == ids(second, third)
        stays(second, third)
        await close(second, third)
    run(go())


def test_a_closed_connection_with_a_live_session_is_not_chosen(env_factory):
    env = relay(env_factory, 2, heartbeat_s=30.0, dead_after_s=90.0)

    async def go():
        first, held, newest = await fleet(env, 3)
        await connect(held, newest)
        held.stream_allowed = False  # a message on a closed connection ends it: this PC stays silent
        await open_on(env, held)
        await mark_closed(env, held.pc_id)
        await first.connect()
        await pushed_off(newest)
        await until(lambda: registered(env) == ids(first, held))
        await close(first, held)
    run(go())


# ------------------------------------------------------------------ dead connections and PCs that are not wanted back go first

def test_a_closed_connection_still_registered_goes_first_whatever_the_ages(env_factory, monkeypatch):
    monkeypatch.setattr(tunnel_mod, "PUSH_OFF_ABORT_S", 0.2)
    env = relay(env_factory, 3)

    async def go():
        first, second, third, newest = await fleet(env, 4)
        await connect(first, second, third)
        await mark_closed(env, first.pc_id)  # the one enrolled longest ago
        await newest.connect()
        await until(lambda: registered(env) == ids(second, third, newest))
        await asyncio.wait_for(first.closed.wait(), 20)
        stays(second, third, newest)
        await close(first, second, third, newest)
    run(go())


def test_a_removed_pc_still_connected_goes_first(env_factory):
    env = relay(env_factory, 3, watchdog_s=60.0)  # the watchdog does not get to it first

    async def go():
        first, second, third, newest = await fleet(env, 4)
        await connect(first, second, third)
        env.relay.store.revoke(first.pc_id)
        await newest.connect()
        await asyncio.wait_for(first.closed.wait(), 20)
        await until(lambda: registered(env) == ids(second, third, newest))
        stays(second, third, newest)
        await close(second, third, newest)
    run(go())


async def pooled(env, *agents) -> list[FakeDaemon]:
    """One PC per entry of `agents`, enrolled in that order, none connected."""
    base = time.time() - 1000
    out = []
    for i, agent in enumerate(agents):
        d, pc_id = await pool_daemon(env, agent, connect=False)
        set_created(env, pc_id, base + i)
        out.append(d)
    return out


def test_pcs_of_a_suspended_pool_and_left_over_from_a_closed_one_go_before_newer_pcs(env_factory):
    env = make(env_factory, max_tunnels=3, **SETTINGS)
    for agent in ("alpha", "beta", "gamma"):
        put_pool(env, agent)

    async def go():
        suspended, leftover, active, new1, new2 = await pooled(env, "alpha", "gamma", "beta", "beta", "beta")
        await connect(suspended, leftover, active)
        assert (await aadm(env, "POST", "/admin/pools/alpha/suspend", {"reason": "r"})).status_code == 200
        assert (await aadm(env, "POST", "/admin/pools/gamma/close", {"reason": "r"})).status_code == 200
        await new1.connect()
        await pushed_off(leftover)  # the newer of the two that are not in an active pool
        stays(suspended, active, new1)
        await new2.connect()
        await pushed_off(suspended)
        await until(lambda: registered(env) == ids(active, new1, new2))
        stays(active, new1, new2)
        await close(active, new1, new2)
    run(go())


def test_a_pc_of_a_suspended_pool_does_not_take_the_place_of_a_pc_of_an_active_one(env_factory):
    env = make(env_factory, max_tunnels=2, **SETTINGS)
    put_pool(env, "alpha")
    put_pool(env, "beta")

    async def go():
        oldest, active1, active2 = await pooled(env, "alpha", "beta", "beta")
        await connect(active1, active2)
        assert (await aadm(env, "POST", "/admin/pools/alpha/suspend", {"reason": "r"})).status_code == 200
        await refused(oldest)
        assert registered(env) == ids(active1, active2)
        stays(active1, active2)
        await close(active1, active2)
    run(go())


def test_among_left_over_pcs_only_the_earlier_one_takes_a_place(env_factory):
    env = make(env_factory, max_tunnels=1, **SETTINGS)
    put_pool(env, "gamma")

    async def go():
        older, newer = await pooled(env, "gamma", "gamma")
        await newer.connect()
        assert (await aadm(env, "POST", "/admin/pools/gamma/close", {"reason": "r"})).status_code == 200
        await older.connect()
        await pushed_off(newer)
        await refused(same_pc(newer))
        stays(older)
        await older.close()
    run(go())


# ------------------------------------------------------------------ a PC's own connection, and its enrolment time

@pytest.mark.parametrize("dead", [False, True], ids=["live_connection", "dead_connection"])
@pytest.mark.parametrize("which", [0, 2], ids=["enrolled_first", "enrolled_last"])
def test_a_pc_that_replaces_its_own_connection_pushes_nobody_off(env_factory, which, dead):
    env = relay(env_factory, 3)

    async def go():
        pcs = await fleet(env, 3)
        await connect(*pcs)
        own = pcs[which]
        others = [d for d in pcs if d is not own]
        if dead:
            await mark_closed(env, own.pc_id)
        again = same_pc(own)
        await again.connect()
        if not dead:
            await asyncio.wait_for(own.closed.wait(), 20)
            assert own.close_code == 4409
        assert registered(env) == ids(*pcs) and env.relay.registry.count() == 3
        stays(again, *others)
        await close(own, again, *others)
    run(go())


def test_an_enrolment_repeated_with_the_same_device_key_keeps_its_time(env_factory):
    env = relay(env_factory, 2)

    async def go():
        base = time.time() - 1000
        pcs = []
        for i, machine in enumerate(("kept", "m2", "m3")):
            d, pc_id = await new_daemon(env, machine_id=machine)
            set_created(env, pc_id, base + i)
            pcs.append(d)
        first, second, third = pcs
        r = await env.enroll(machine_id="kept", pubkey=pub_b64(first.sk))
        assert r.status_code == 200 and r.json()["pc_id"] == first.pc_id
        assert env.relay.store.pc(first.pc_id)["created_at"] == base
        await connect(second, third)
        await first.connect()
        await pushed_off(third)
        stays(first, second)
        await close(first, second)
    run(go())


def test_a_removed_pc_that_comes_back_after_a_rotation_is_a_new_one(env_factory):
    env = relay(env_factory, 2)

    async def go():
        base = time.time() - 1000
        pcs = []
        for i, machine in enumerate(("back", "m2", "m3")):
            d, pc_id = await new_daemon(env, machine_id=machine)
            set_created(env, pc_id, base + i)
            pcs.append(d)
        first, second, third = pcs
        env.relay.store.revoke(first.pc_id)
        env.relay.store.rotate_key()
        r = await env.enroll(machine_id="back", pubkey=pub_b64(first.sk))
        assert r.status_code == 200 and r.json()["pc_id"] == first.pc_id
        assert env.relay.store.pc(first.pc_id)["created_at"] > base + 2
        await connect(second, third)
        await refused(first)
        stays(second, third)
        await close(second, third)
    run(go())


# ------------------------------------------------------------------ quick support

def test_a_quick_pc_gets_in_without_the_comparison_of_age(env_factory):
    env = relay(env_factory, 2, **QUICK)
    publish(env)
    add_notify_route(env)

    async def go():
        q, q_id, _ = await launch(env, connect=False)
        set_created(env, q_id, time.time() - 5000)  # enrolled before both installed PCs
        a, b = await fleet(env, 2)
        await connect(a, b)
        await q.connect()
        await pushed_off(b)
        await until(lambda: registered(env) == {a.pc_id, q_id})
        stays(a)
        await close(q, a)
    run(go())


def test_a_connected_quick_pc_is_not_pushed_off(env_factory, monkeypatch):
    async def no_session(relay_, tunnel, pc):
        return None
    monkeypatch.setattr(quick, "quick_start", no_session)  # so that only its being a quick PC can keep it
    env = relay(env_factory, 2, **QUICK)
    publish(env)
    add_notify_route(env)

    async def go():
        older, middle = await fleet(env, 2)
        q, q_id, _ = await launch(env, connect=False)  # the newest of all
        await middle.connect()
        await q.connect()
        await older.connect()
        await pushed_off(middle)
        await until(lambda: registered(env) == {older.pc_id, q_id})
        stays(older, q)
        await close(older, q)
    run(go())


def test_an_installed_pc_is_refused_when_only_quick_pcs_are_connected(env_factory, monkeypatch):
    async def no_session(relay_, tunnel, pc):
        return None
    monkeypatch.setattr(quick, "quick_start", no_session)
    env = relay(env_factory, 1, **QUICK)
    publish(env)
    add_notify_route(env)

    async def go():
        (older,) = await fleet(env, 1)
        q, q_id, _ = await launch(env, connect=False)
        await q.connect()
        await refused(older)
        assert registered(env) == {q_id}
        stays(q)
        await q.close()
    run(go())


def test_a_quick_pc_with_no_place_to_take_ends_its_run_and_tells_the_issuer_once(env_factory):
    env = relay(env_factory, 1, **QUICK)
    publish(env)
    notes = add_notify_route(env)

    def failed():
        return [c["body"] for c in notes if c["body"]["event"] == "quick_open_failed"]

    async def go():
        (busy,) = await fleet(env, 1)
        await busy.connect()
        await open_on(env, busy)
        q, q_id, _ = await launch(env, connect=False)
        await refused(q)
        await until(lambda: len(failed()) >= 1)
        assert_ended(env, q_id, reason="open_failed_capacity")
        with pytest.raises(Rejected) as e:
            await same_pc(q).connect()
        assert (e.value.reason, e.value.code) == ("revoked", 4403)
        assert len(failed()) == 1 and failed()[0]["code"] == "capacity"
        assert journal_of(env, q_id).count("QUICK_END") == 1
        assert registered(env) == {busy.pc_id} and env.relay.sessions.live_for_pc(busy.pc_id)
        stays(busy)
        await busy.close()
    run(go())


def test_a_refused_quick_pc_tells_nothing_to_an_issuer_without_access(env_factory):
    env = relay(env_factory, 1, **QUICK)
    publish(env)
    notes = add_notify_route(env)

    async def go():
        (busy,) = await fleet(env, 1)
        await busy.connect()
        await open_on(env, busy)
        q, q_id, _ = await launch(env, user=OP_BOB, connect=False)
        assert env.relay.auth.disable_operator(OP_BOB)
        await refused(q)
        assert_ended(env, q_id, reason="issuer_disabled")
        await asyncio.sleep(0.3)  # a notice would be out by now
        assert not [c for c in notes if c["body"]["event"] == "quick_open_failed"]
        await busy.close()
    run(go())


# ------------------------------------------------------------------ the step from the login to the place

@pytest.mark.parametrize("how", ["no_tunnel_object", "connection_already_gone"])
def test_a_login_that_fails_before_it_is_registered_pushes_nobody_off(env_factory, monkeypatch, how):
    env = relay(env_factory, 2)

    async def go():
        first, a, b = await fleet(env, 3)
        await connect(a, b)
        with monkeypatch.context() as patch:
            if how == "no_tunnel_object":
                def broken(*args, **kwargs):
                    raise RuntimeError("no tunnel")
                patch.setattr(tunnel_mod, "Tunnel", broken)
            else:
                patch.setattr(wsguard.WsGuard, "logged_in", lambda self: False)
            with pytest.raises(Rejected) as e:
                await asyncio.wait_for(first.connect(), 40)
            assert e.value.reason == "closed"
        assert registered(env) == ids(a, b)
        stays(a, b)
        again = same_pc(first)  # the same login without the fault does take a place
        await again.connect()
        await pushed_off(b)
        await close(again, a)
    run(go())


def test_many_logins_at_once_never_exceed_the_maximum_and_the_oldest_stay(env_factory, monkeypatch):
    env = relay(env_factory, 3)
    counts: list[int] = []
    put = env.relay.registry.put

    def counted(t):
        old = put(t)
        counts.append(env.relay.registry.count())
        return old
    monkeypatch.setattr(env.relay.registry, "put", counted)

    async def go():
        pcs = await fleet(env, 10)
        results = await asyncio.gather(*(d.connect() for d in reversed(pcs)), return_exceptions=True)
        for res in results:
            assert not isinstance(res, BaseException) or (isinstance(res, Rejected) and res.reason in ("capacity", "closed")), res
        await until(lambda: registered(env) == ids(*pcs[:3]))
        assert max(counts) == 3
        for d in pcs[3:]:
            if d.welcome is not None:
                await asyncio.wait_for(d.closed.wait(), 20)
        stays(*pcs[:3])
        await close(*pcs)
    run(go())


def test_a_pushed_off_pc_that_takes_nothing_is_disconnected_all_the_same(env_factory, monkeypatch):
    monkeypatch.setattr(tunnel_mod, "PUSH_OFF_ABORT_S", 0.3)
    env = relay(env_factory, 1, heartbeat_s=30.0, dead_after_s=90.0)  # only the abort can end the connection
    release = threading.Event()

    async def never_sent(data):
        while not release.is_set():
            await asyncio.sleep(0.02)

    async def go():
        first, newer = await fleet(env, 2)
        ws = await RawWs.open(env.port, "/tunnel")
        await ws.send_json(hello_of(newer))
        await prove(ws, newer)
        env.relay.registry.get(newer.pc_id).ws.send_text = never_sent
        try:
            await asyncio.wait_for(first.connect(), 20)  # the newcomer does not wait for the other one
            assert registered(env) == ids(first)
            await ws.gone(10)
        finally:
            release.set()
            ws.close()
        await first.close()
    run(go())
