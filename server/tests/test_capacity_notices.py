# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The three notices of a filling relay (a key at its daily limit, tunnels at 80 %, no free place): one audit line and one webhook call a day,
what they carry and for whom, and the counts and `notice` of `support_list_pcs`."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import sqlite3
import threading
import time

import pytest
from fastapi import Request

from conftest import OP_ALICE, Env, new_daemon, run
from it_support import capacity
from test_enroll_daily_limit import ok, over
from test_gateway_pools import gok
from test_jobs import until
from test_pools_admin import make, pool_daemon, put_pool
from test_quick import enroll_quick, issue, publish, ticket_of
from test_relay_places import close, connect, fleet, pushed_off, refused, set_created

LIMIT, HIGH, FULL = "enroll_limit_reached", "tunnels_high", "tunnels_full"
COMMON = {"v", "event", "ts", "operator", "text", "delivery_id", "agent_id"}


def relay(env_factory, **settings):
    return make(env_factory, enroll_per_min=1000, **settings)


def audits(caplog, event: str) -> list[dict]:
    lines = [json.loads(r.getMessage()) for r in caplog.records if r.name == "support.audit"]
    return [line for line in lines if line["event"] == event]


def calls(env, event: str) -> list[dict]:
    """Every delivery attempt of the event."""
    return [c["body"] for c in env.calls if c["body"]["event"] == event]


def notes(env, event: str) -> list[dict]:
    """The delivered notices of the event."""
    return [n for n in env.notes if n["event"] == event]


def of_agent(found: list[dict], agent: str | None) -> list[dict]:
    return [n for n in found if n["agent_id"] == agent]


def fields(note: dict) -> set[str]:
    return set(note) - COMMON


def state(env, key: str) -> dict:
    return env.relay.store.notice_state(key)


def age(env, key: str, by: float = 86401) -> None:
    """A day later, for this notice: as the relay remembers it and as the store has it."""
    async def go() -> None:  # on the relay's loop: no check of the watchdog runs in between
        held, stored = env.relay.capacity._notices.get(key), state(env, key)
        assert held or stored, key
        for st in (held, stored):
            for name in ("audit_at", "sent_at"):
                if st and name in st:
                    st[name] -= by
        if stored:
            env.relay.store.notice_mark(key, stored)
    asyncio.run_coroutine_threadsafe(go(), env.loop).result(30)


async def quiet(env) -> None:
    """Every delivery the relay has started is over, its retries too."""
    def busy() -> bool:
        tasks = list(env.relay.sessions._tasks) + list(env.relay.notifier._tasks)
        return any(not t.done() and t.get_coro().__qualname__.startswith(("Capacity.", "Notifier.")) for t in tasks)

    async def drain() -> None:
        while busy():
            await asyncio.sleep(0.01)
    await env.on_relay_loop(lambda: asyncio.wait_for(drain(), 30))


def watch_checks(env) -> list[int]:
    """One entry for every check of the watchdog."""
    passes: list[int] = []
    check = env.relay.capacity.check

    def counted():
        check()
        passes.append(1)
    env.relay.capacity.check = counted
    return passes


async def two_more(passes: list[int]) -> None:
    n = len(passes)
    await until(lambda: len(passes) >= n + 2)


# ------------------------------------------------------------------ once a day, per occasion

def test_a_key_at_its_limit_gives_one_notice_a_day(env_factory, caplog):
    env = relay(env_factory, enroll_new_per_day=1)
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        await ok(env, "m0")  # the last free one of the day
        await quiet(env)
        assert len(audits(caplog, LIMIT)) == 1 and len(calls(env, LIMIT)) == 1
        await over(env, "m1")
        await over(env, "m2")
        await quiet(env)
        assert len(audits(caplog, LIMIT)) == 1 and len(calls(env, LIMIT)) == 1
        age(env, "enroll_limit:")
        await over(env, "m1")
        await quiet(env)
        assert len(audits(caplog, LIMIT)) == 2 and len(calls(env, LIMIT)) == 2
        assert not audits(caplog, "enroll_refused")  # no audit line per refused enrolment
    run(go())


def test_a_refusal_for_no_free_place_gives_one_notice_a_day(env_factory, caplog):
    env = relay(env_factory, max_tunnels=1)
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        first, second = await fleet(env, 2)
        await first.connect()
        await refused(second)
        await quiet(env)
        assert len(audits(caplog, FULL)) == 1 and len(calls(env, FULL)) == 1
        await refused(second)
        await quiet(env)
        assert len(audits(caplog, FULL)) == 1 and len(calls(env, FULL)) == 1
        age(env, "tunnels_full")
        await refused(second)
        await quiet(env)
        assert len(audits(caplog, FULL)) == 2 and len(calls(env, FULL)) == 2
        await first.close()
    run(go())


def test_tunnels_at_80_percent_give_one_notice_a_day(env_factory, caplog):
    env = relay(env_factory, max_tunnels=5)
    caplog.set_level(logging.INFO, logger="support.audit")
    passes = watch_checks(env)

    async def go():
        pcs = await fleet(env, 4)
        await connect(*pcs[:3])
        await two_more(passes)
        await quiet(env)
        assert not audits(caplog, HIGH) and not calls(env, HIGH)  # 3 of 5
        await pcs[3].connect()
        await until(lambda: state(env, HIGH).get("sent_at"))
        await two_more(passes)
        await quiet(env)
        assert len(audits(caplog, HIGH)) == 1 and len(calls(env, HIGH)) == 1
        age(env, HIGH)
        await until(lambda: len(calls(env, HIGH)) == 2 and state(env, HIGH)["sent_at"] > time.time() - 3600)
        await two_more(passes)
        await quiet(env)
        assert len(audits(caplog, HIGH)) == 2 and len(calls(env, HIGH)) == 2
        note = notes(env, HIGH)[0]
        assert note["agent_id"] is None and fields(note) == {"tunnels", "max_tunnels", "new_pcs_24h"}
        assert (note["tunnels"], note["max_tunnels"], note["new_pcs_24h"]) == (4, 5, 4)
        await close(*pcs)
    run(go())


def test_the_time_of_the_last_notice_survives_a_restart(env_factory, tmp_path, caplog):
    first = relay(env_factory, enroll_new_per_day=1)
    caplog.set_level(logging.INFO, logger="support.audit")

    async def before():
        await ok(first, "m0")
        await until(lambda: state(first, "enroll_limit:").get("sent_at"))
    run(before())
    first.stop()

    second = make(lambda **kw: Env(tmp_path / "restarted", **kw).start(), enroll_new_per_day=1, enroll_per_min=1000,
                  data_dir=first.settings.data_dir, storage_dir=first.settings.storage_dir)
    try:
        async def after():
            seen = len(audits(caplog, LIMIT))
            await over(second, "m1")
            await quiet(second)
            assert not second.calls and len(audits(caplog, LIMIT)) == seen
            age(second, "enroll_limit:")
            await over(second, "m1")
            await quiet(second)
            assert len(calls(second, LIMIT)) == 1 and len(audits(caplog, LIMIT)) == seen + 1
        run(after())
    finally:
        second.stop()


def test_a_rotation_makes_a_new_notice_of_the_daily_limit(env_factory, caplog):
    env = relay(env_factory, enroll_new_per_day=1)
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        await ok(env, "m0")
        await quiet(env)
        env.relay.store.rotate_key()
        await ok(env, "m1")
        await quiet(env)
        assert [n["key_version"] for n in notes(env, LIMIT)] == [1, 2]
        assert len(audits(caplog, LIMIT)) == 2
    run(go())


# ------------------------------------------------------------------ delivery

@pytest.mark.parametrize("status", [500, 400], ids=["receiver_error", "receiver_refuses"])
def test_a_failed_delivery_does_not_use_up_the_day(env_factory, caplog, monkeypatch, status):
    monkeypatch.setattr(capacity, "NOTICE_FAILED_PAUSE_S", 0.0)
    env = relay(env_factory, enroll_new_per_day=1)
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        env.hook_status = status
        await ok(env, "m0")
        await quiet(env)
        failed = len(calls(env, LIMIT))
        assert failed >= 1 and not notes(env, LIMIT) and not state(env, "enroll_limit:").get("sent_at")
        env.hook_status = 200
        await over(env, "m1")
        await quiet(env)
        assert len(notes(env, LIMIT)) == 1 and len(calls(env, LIMIT)) == failed + 1 and state(env, "enroll_limit:")["sent_at"]
        await over(env, "m1")
        await quiet(env)
        assert len(calls(env, LIMIT)) == failed + 1
        assert len(audits(caplog, LIMIT)) == 1  # the audit line is not repeated with the delivery
    run(go())


def test_after_a_failed_delivery_the_next_attempt_waits(env_factory):
    env = relay(env_factory, enroll_new_per_day=1)

    async def go():
        env.hook_status = 500
        await ok(env, "m0")
        await quiet(env)
        failed = len(calls(env, LIMIT))
        env.hook_status = 200
        await over(env, "m1")
        await over(env, "m2")
        await quiet(env)
        assert len(calls(env, LIMIT)) == failed and not notes(env, LIMIT)
    run(go())


def test_with_the_webhook_off_there_is_the_audit_line_and_the_list_notice(env_factory, caplog):
    env = relay(env_factory, enroll_new_per_day=1)
    caplog.set_level(logging.INFO, logger="support.audit")
    client = env.relay.notifier._client
    env.relay.notifier._client = None  # no webhook URL

    async def go():
        await ok(env, "m0")
        await over(env, "m1")
        await quiet(env)
        assert len(audits(caplog, LIMIT)) == 1 and not env.calls and not state(env, "enroll_limit:").get("sent_at")
        assert (await listing(env))["notice"]
        env.relay.notifier._client = client  # switched on later: the notice is still due
        await over(env, "m1")
        await quiet(env)
        assert len(calls(env, LIMIT)) == 1 and len(audits(caplog, LIMIT)) == 1
    run(go())


def test_enrolment_and_login_do_not_wait_for_the_receiver(env_factory):
    env = env_factory(settings={"enroll_per_min": 1000, "enroll_new_per_day": 2, "max_tunnels": 1})
    release = threading.Event()
    got: list[str] = []

    @env.hook.post("/notify")
    async def notify(request: Request):
        got.append(json.loads(await request.body())["event"])
        while not release.is_set():
            await asyncio.sleep(0.02)
        return {"ok": True}

    async def go():
        env.relay.notifier._timeout = 120.0  # above the bounds below: a relay that waited for the receiver would exceed them
        try:
            a, _ = await asyncio.wait_for(new_daemon(env), 20)
            b, _ = await asyncio.wait_for(new_daemon(env), 20)  # reaches the limit
            await asyncio.wait_for(over(env, "more"), 20)
            await asyncio.wait_for(a.connect(), 20)
            await asyncio.wait_for(refused(b), 20)
            await until(lambda: LIMIT in got and FULL in got)  # both are on their way, unanswered
            await asyncio.wait_for(a.close(), 20)
        finally:
            release.set()
    run(go())


def test_a_notice_that_fails_breaks_neither_enrolment_nor_login(env_factory, monkeypatch):
    env = relay(env_factory, enroll_new_per_day=2, max_tunnels=1)

    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(env.relay.store, "notice_state", broken)

    async def go():
        first, second = await fleet(env, 2)
        await over(env, "m2")
        await first.connect()
        await refused(second)
        await first.close()
    run(go())


# ------------------------------------------------------------------ what a notice carries, and for whom

def test_the_daily_limit_notice_of_a_pool_and_of_the_relay_wide_key(env_factory, caplog):
    env = relay(env_factory, enroll_new_per_day=2)
    alpha, beta = put_pool(env, "alpha"), put_pool(env, "beta")
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        await ok(env, "secret-machine-0", key=alpha["install_key"])
        await ok(env, "secret-machine-1", key=alpha["install_key"])
        await ok(env, "secret-machine-2", key=beta["install_key"])
        await quiet(env)
        (note,) = notes(env, LIMIT)
        assert note["agent_id"] == "alpha" and fields(note) == {"key_version", "new_pcs_24h", "limit"}
        assert (note["key_version"], note["new_pcs_24h"], note["limit"]) == (1, 2, 2)
        assert "alpha" in note["text"] and "enroll_new_per_day" in note["text"]
        assert [a.get("agent_id") for a in audits(caplog, LIMIT)] == ["alpha"]
        await ok(env, "secret-machine-3")
        await ok(env, "secret-machine-4")
        await quiet(env)
        (owner,) = of_agent(notes(env, LIMIT), None)
        assert (owner["new_pcs_24h"], owner["limit"]) == (2, 2) and "enroll_new_per_day" in owner["text"]
        assert not of_agent(notes(env, LIMIT), "beta")
        said = json.dumps(env.notes) + json.dumps(audits(caplog, LIMIT))
        assert "WIN-TEST" not in said and "secret-machine" not in said
    run(go())


def test_a_refusal_tells_the_owner_the_totals_and_the_pool_only_its_own_numbers(env_factory, caplog):
    env = relay(env_factory, max_tunnels=7)
    put_pool(env, "alpha")
    put_pool(env, "beta")
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        relay_wide = await fleet(env, 6)
        await connect(*relay_wide)
        await pool_daemon(env, "alpha", connect=False)
        b1, _ = await pool_daemon(env, "beta")
        b2, _ = await pool_daemon(env, "beta", connect=False)
        await refused(b2)
        await quiet(env)
        (owner,) = of_agent(notes(env, FULL), None)
        assert fields(owner) == {"reason", "tunnels", "max_tunnels", "new_pcs_24h"}
        assert (owner["reason"], owner["tunnels"], owner["max_tunnels"], owner["new_pcs_24h"]) == ("refused", 7, 7, 9)
        (own,) = of_agent(notes(env, FULL), "beta")
        assert fields(own) == {"reason", "pcs_online", "pcs", "new_pcs_24h"}
        assert (own["reason"], own["pcs_online"], own["pcs"], own["new_pcs_24h"]) == ("refused", 1, 2, 2)
        assert set(re.findall(r"\d+", own["text"])) <= {"1", "2", "24"}  # no total of the relay
        assert len(notes(env, FULL)) == 2 and not of_agent(notes(env, FULL), "alpha")
        assert sorted(a.get("agent_id") or "" for a in audits(caplog, FULL)) == ["", "beta"]
        assert "WIN-" not in json.dumps(env.notes) + json.dumps(audits(caplog, FULL))
        await close(b1, *relay_wide)
    run(go())


def test_a_pushed_off_pc_tells_the_owner_and_its_own_pool(env_factory):
    env = relay(env_factory, max_tunnels=2)
    put_pool(env, "beta")

    async def go():
        older, other = await fleet(env, 2)
        pooled, pc_id = await pool_daemon(env, "beta", connect=False)
        set_created(env, pc_id, time.time())
        await connect(other, pooled)
        await older.connect()
        await pushed_off(pooled)
        await quiet(env)
        (owner,) = of_agent(notes(env, FULL), None)
        assert (owner["reason"], owner["tunnels"], owner["max_tunnels"]) == ("pushed_off", 2, 2)
        (own,) = of_agent(notes(env, FULL), "beta")
        assert (own["reason"], own["pcs_online"], own["pcs"], own["new_pcs_24h"]) == ("pushed_off", 0, 1, 1)
        await close(older, other)
    run(go())


# ------------------------------------------------------------------ support_list_pcs

async def listing(env, **args) -> dict:
    r = await env.tool("support_list_pcs", args, user=OP_ALICE)
    assert not r["isError"], r["text"]
    return r["data"]


def test_the_list_says_how_many_match_and_whether_it_was_cut(env_factory):
    env = relay(env_factory)

    async def go():
        a, a_id = await new_daemon(env, hostname="FRONT-1")
        await new_daemon(env, hostname="FRONT-2")
        await new_daemon(env, hostname="BACK-1")
        await a.connect()
        data = await listing(env)
        assert (len(data["pcs"]), data["total"], data["truncated"]) == (3, 3, False) and "notice" not in data
        data = await listing(env, limit=1)
        assert (len(data["pcs"]), data["total"], data["truncated"]) == (1, 3, True)
        data = await listing(env, query="front", limit=1)
        assert (len(data["pcs"]), data["total"], data["truncated"]) == (1, 2, True)
        data = await listing(env, online=True, limit=1)
        assert (data["pcs"][0]["pc_id"], data["total"], data["truncated"]) == (a_id, 1, False)
        data = await listing(env, online=False)
        assert (data["total"], data["truncated"]) == (2, False)
        await a.close()
    run(go())


def test_the_list_counts_the_new_pcs_without_removed_and_quick_ones(env_factory):
    env = relay(env_factory)
    publish(env)

    async def go():
        pcs = [(await new_daemon(env))[1] for _ in range(3)]
        pcs.append((await new_daemon(env, machine_id="QUICK:1"))[1])  # an installed PC: only the exact lower-case prefix is quick support
        set_created(env, pcs[0], time.time() - 2 * 86400)
        set_created(env, pcs[1], time.time() - 8 * 86400)
        data = await listing(env)
        assert (data["new_pcs_24h"], data["new_pcs_7d"]) == (2, 3)
        env.relay.store.revoke(pcs[2])
        link = await issue(env)
        assert (await enroll_quick(env, ticket_of(link["download_url"]))).status_code == 200
        data = await listing(env)
        assert (data["new_pcs_24h"], data["new_pcs_7d"], data["total"]) == (1, 2, 4)  # the quick PC is listed, not counted as new
    run(go())


def test_the_list_notice_of_a_filling_relay_holds_only_while_it_is_true(env_factory):
    env = relay(env_factory, max_tunnels=5)

    async def go():
        pcs = await fleet(env, 5)
        await connect(*pcs[:3])
        assert "notice" not in await listing(env)
        await pcs[3].connect()
        high = (await listing(env))["notice"]
        assert "4" in high and "5" in high
        await pcs[4].connect()
        full = (await listing(env))["notice"]
        assert full != high and "5" in full
        await close(*pcs[3:])
        await until(lambda: env.relay.registry.count() == 3)
        assert "notice" not in await listing(env)
        await close(*pcs[:3])
    run(go())


def test_the_list_notice_of_the_daily_limit_goes_with_a_rotation(env_factory):
    env = relay(env_factory, enroll_new_per_day=2)

    async def go():
        a = await ok(env, "m0")
        assert "notice" not in await listing(env)
        await ok(env, "m1")
        assert (await listing(env))["notice"]
        env.relay.store.revoke(a)
        assert (await listing(env))["notice"]  # the removed one stays counted
        env.relay.store.rotate_key()
        assert "notice" not in await listing(env)
    run(go())


def test_the_list_notice_names_the_first_pools_at_their_limit(env_factory):
    env = relay(env_factory, enroll_new_per_day=1)
    agents = [f"pool-{c}" for c in "abcdefg"]
    keys = {agent: put_pool(env, agent)["install_key"] for agent in agents}

    async def go():
        for agent in reversed(agents):
            await ok(env, f"m-{agent}", key=keys[agent])
        notice = (await listing(env))["notice"]
        assert all(agent in notice for agent in agents[:5]) and not any(agent in notice for agent in agents[5:])
        assert "2 more" in notice
    run(go())


def test_a_pool_sees_its_own_numbers_and_of_the_relay_only_that_it_is_full(env_factory):
    env = relay(env_factory, enroll_new_per_day=2, max_tunnels=5)
    put_pool(env, "alpha")
    put_pool(env, "beta")

    async def go():
        relay_wide = await fleet(env, 2)
        a1, _ = await pool_daemon(env, "alpha")
        a2, _ = await pool_daemon(env, "alpha")
        b1, _ = await pool_daemon(env, "beta", connect=False)
        await connect(*relay_wide)  # 4 of 5
        alpha, beta = await gok(env, "alpha", "support_list_pcs"), await gok(env, "beta", "support_list_pcs")
        assert (alpha["total"], alpha["new_pcs_24h"], alpha["new_pcs_7d"]) == (2, 2, 2)
        assert (beta["total"], beta["new_pcs_24h"], beta["new_pcs_7d"]) == (1, 1, 1)
        assert set(re.findall(r"\d+", alpha["notice"])) <= {"2", "24"} and "beta" not in alpha["notice"]
        assert "notice" not in beta  # 80 % of the relay is the owner's business
        assert (await listing(env))["notice"]
        await b1.connect()  # full
        beta = await gok(env, "beta", "support_list_pcs")
        assert "no free place" in beta["notice"] and not re.search(r"\d", beta["notice"])
        assert "no free place" in (await gok(env, "alpha", "support_list_pcs"))["notice"]
        await close(a1, a2, b1, *relay_wide)
    run(go())
