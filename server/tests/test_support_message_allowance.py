# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The long-run allowance of support messages per PC and Windows user (`LONG_RUN_MESSAGES`, `LONG_RUN_REFILL_S`), on top of the per-minute
limit `request_rate_per_min`. Real uvicorn through `env`, the fake daemon playing the service side of the tray chat; the monotonic clock of
`it_support.requests` is a hand-moved one."""
from __future__ import annotations

import sqlite3
import time

import pytest

from conftest import run
from it_support import requests as requests_mod
from it_support.journal import JournalError
from test_jobs import journal_lines
from test_requests import SID, SID2, msg, ok, rdaemon

SID3 = "S-1-5-21-1111111111-2222222222-3333333333-1003"
SID4 = "S-1-5-21-1111111111-2222222222-3333333333-1004"
FAST = {"request_rate_per_min": 1000}  # the per-minute limit stays out of the way


class Clock:
    """Stands in for the `time` module inside it_support.requests only (asyncio keeps the real one); `monotonic` moves only when a test moves it."""

    BASE = 5000.0

    def __init__(self):
        self.now = self.BASE

    def at(self, seconds):
        """Set the clock to ``seconds`` after its start."""
        self.now = self.BASE + seconds

    def advance(self, seconds):
        self.now += seconds

    def monotonic(self):
        return self.now

    def __getattr__(self, name):
        return getattr(time, name)


@pytest.fixture()
def clock(monkeypatch):
    c = Clock()
    monkeypatch.setattr(requests_mod, "time", c)
    return c


def limits(monkeypatch, messages, refill_s=60.0):
    monkeypatch.setattr(requests_mod, "LONG_RUN_MESSAGES", messages)
    monkeypatch.setattr(requests_mod, "LONG_RUN_REFILL_S", refill_s)


async def send_ok(d, n, sid=SID):
    """``n`` accepted messages; returns the last ack."""
    for i in range(n):
        ack = await msg(d, f"m{i}", sid=sid)
        assert ack["ok"] is True, (i, ack)
    return ack


async def limited(d, sid=SID, **kw):
    """A message that must be refused by a limit; returns its retry_after_s."""
    ack = await msg(d, "over", sid=sid, **kw)
    assert ack == {"t": "request_ack", "cmid": ack["cmid"], "ok": False, "error": "rate_limited", "retry_after_s": ack.get("retry_after_s")}, ack
    assert type(ack["retry_after_s"]) is int and ack["retry_after_s"] >= 1, ack
    return ack["retry_after_s"]


async def close(env, ack):
    await ok(env, "support_request_close", {"request_id": ack["request_id"]})


async def sweep(env):
    await env.on_relay_loop(lambda: env.relay.requests.tick(now=time.time()))


def stored(env):
    db = env.relay.store._db
    return tuple(db.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                 for t in ("support_requests", "support_request_messages", "support_request_cmids"))


# ------------------------------------------------------------------ the allowance

def test_200_in_a_row_pass_and_the_201st_leaves_nothing(env_factory, clock):
    env = env_factory(settings=FAST)

    async def go():
        assert requests_mod.LONG_RUN_MESSAGES == 200 and requests_mod.LONG_RUN_REFILL_S == 60.0
        d, pc_id = await rdaemon(env)
        last = await send_ok(d, 200)
        assert last["msg_id"] == 200
        journal, rows = env.journal(), stored(env)
        ack = await msg(d, "the 201st", cmid="c-201")
        assert ack == {"t": "request_ack", "cmid": "c-201", "ok": False, "error": "rate_limited", "retry_after_s": 60}
        assert env.journal() == journal and stored(env) == rows
        assert len(journal_lines(env, "REQUEST_MSG")) == 200
        assert env.relay.requests.store.get(last["request_id"])["last_msg_id"] == 200
        clock.at(60)  # one a minute comes back; the refused cmid was not remembered
        assert (await msg(d, "the 201st", cmid="c-201"))["msg_id"] == 201
        assert await limited(d) == 60
        await d.close()
    run(go())


def test_refill_is_continuous_and_stops_at_the_allowance(env_factory, clock, monkeypatch):
    env = env_factory(settings=FAST)
    limits(monkeypatch, 3)

    async def go():
        d, _ = await rdaemon(env)
        await send_ok(d, 3)
        for at, retry in ((0, 60), (0.5, 60), (30, 30), (59.5, 1)):
            clock.at(at)
            assert await limited(d) == retry, at
        clock.at(60.5)
        await send_ok(d, 1)
        assert await limited(d) == 60  # 59.5 s, rounded up
        clock.at(120.25)  # before 120.5: the refill runs on from the start, not from the last accepted message
        await send_ok(d, 1)
        assert await limited(d) == 60
        clock.at(3600)  # much longer than a full refill: the allowance, not more
        await send_ok(d, 3)
        assert await limited(d) == 60
        await d.close()
    run(go())


def test_a_retry_after_exactly_retry_after_s_passes(env_factory, clock, monkeypatch):
    env = env_factory(settings=FAST)
    limits(monkeypatch, 3)

    async def go():
        d, _ = await rdaemon(env)
        for n, offset in enumerate((0.1, 17.7, 33.3, 59.999)):
            sid = f"S-1-5-21-1111111111-2222222222-3333333333-{2000 + n}"
            await send_ok(d, 3, sid=sid)
            clock.advance(offset)
            retry = await limited(d, sid=sid)
            assert retry <= 60, offset
            clock.advance(retry - 1)
            assert await limited(d, sid=sid) == 1, offset
            clock.advance(1)
            await send_ok(d, 1, sid=sid)
        await d.close()
    run(go())


def test_two_users_of_one_pc_do_not_affect_each_other(env_factory, clock, monkeypatch):
    env = env_factory(settings=FAST)
    limits(monkeypatch, 3)

    async def go():
        d, _ = await rdaemon(env)
        await send_ok(d, 3, sid=SID)
        assert await limited(d, sid=SID) == 60
        await send_ok(d, 3, sid=SID2)
        assert await limited(d, sid=SID2) == 60
        assert await limited(d, sid=SID) == 60
        await d.close()
    run(go())


def test_two_pcs_do_not_affect_each_other(env_factory, clock, monkeypatch):
    env = env_factory(settings={**FAST, "request_max_open_per_pc": 1})
    limits(monkeypatch, 3)

    async def go():
        d1, _ = await rdaemon(env)
        d2, _ = await rdaemon(env)
        a = await send_ok(d1, 3, sid=SID)  # the only counter of the first PC, used up
        assert await limited(d1, sid=SID) == 60
        await send_ok(d2, 3, sid=SID)  # the same SID on another PC
        assert await limited(d2, sid=SID) == 60
        await close(env, a)
        assert await limited(d1, sid=SID2) == 180
        await d1.close()
        await d2.close()
    run(go())


# ------------------------------------------------------------------ what counts

def test_refusals_by_either_limit_are_not_counted(env_factory, clock, monkeypatch):
    env = env_factory(settings={"request_rate_per_min": 2})
    limits(monkeypatch, 3)

    async def go():
        d, _ = await rdaemon(env)
        await send_ok(d, 2)
        for _ in range(3):
            assert await limited(d) == 60  # the per-minute limit; one of the allowance is left
        clock.at(60)
        await send_ok(d, 2)  # that one and the refilled one
        for _ in range(3):
            assert await limited(d) == 60  # both limits now
        clock.at(120)
        await send_ok(d, 1)
        assert await limited(d) == 60  # the allowance
        await d.close()
    run(go())


def test_a_cmid_repeat_does_not_count(env_factory, clock, monkeypatch):
    env = env_factory(settings=FAST)
    limits(monkeypatch, 2)

    async def go():
        d, _ = await rdaemon(env)
        a = await msg(d, "one", cmid="c1")
        for _ in range(3):
            assert await msg(d, "one", cmid="c1") == a
        b = await msg(d, "two", cmid="c2")
        assert b["ok"] is True
        assert await limited(d) == 60
        assert await msg(d, "one", cmid="c1") == a and await msg(d, "two", cmid="c2") == b  # answered before any limit
        clock.at(60)
        await send_ok(d, 1)
        await d.close()
    run(go())


@pytest.mark.parametrize("where,exc,error", [
    ("journal", JournalError("disk full"), "journal_failed"), ("journal", RuntimeError("boom"), "store_failed"),
    ("store", sqlite3.OperationalError("disk I/O error"), "store_failed"),
])
def test_a_message_counts_when_the_journal_or_the_store_fails(env_factory, clock, monkeypatch, where, exc, error):
    env = env_factory(settings=FAST)
    limits(monkeypatch, 2)

    async def go():
        d, _ = await rdaemon(env)
        obj, name = (env.relay.journal, "append") if where == "journal" else (env.relay.requests.store, "add_user_message")

        def boom(*a, **k):
            raise exc
        setattr(obj, name, boom)
        for text in ("one", "two"):
            assert (await msg(d, text))["error"] == error
        delattr(obj, name)
        assert await limited(d) == 60
        clock.at(60)
        await send_ok(d, 1)
        await d.close()
    run(go())


# ------------------------------------------------------------------ both limits at once

@pytest.mark.parametrize("refill_s,first,at,second", [
    (600.0, 600, 150, 450),  # the allowance is the longer wait
    (10.0, 60, 10, 50),  # the per-minute limit is the longer wait
])
def test_both_limits_answer_the_longer_wait(env_factory, clock, monkeypatch, refill_s, first, at, second):
    env = env_factory(settings={"request_rate_per_min": 2})
    limits(monkeypatch, 2, refill_s)

    async def go():
        d, _ = await rdaemon(env)
        await send_ok(d, 2)
        assert await limited(d) == first
        clock.at(at)
        assert await limited(d) == second
        clock.advance(second)
        await send_ok(d, 1)
        await d.close()
    run(go())


# ------------------------------------------------------------------ a refused message leaves nothing

def test_too_many_requests_leaves_no_counter_and_no_hits_entry(env_factory, clock, monkeypatch):
    env = env_factory(settings={**FAST, "request_max_open_per_pc": 1})
    limits(monkeypatch, 3)

    async def go():
        d, pc_id = await rdaemon(env)
        a = await send_ok(d, 1, sid=SID)
        clock.at(61)  # the counter of SID is full again; its request stays open
        journal, rows = env.journal(), stored(env)
        assert (await msg(d, "x", sid=SID2))["error"] == "too_many_requests"
        assert env.journal() == journal and stored(env) == rows
        await send_ok(d, 1, sid=SID)  # the only place is not taken by the refused user
        assert (pc_id, SID2) not in env.relay.requests._hits
        await close(env, a)
        clock.at(200)
        await send_ok(d, 3, sid=SID2)  # nothing of SID2's allowance was used
        await d.close()
    run(go())


def test_bad_input_leaves_no_counter_and_no_hits_entry(env_factory, clock, monkeypatch):
    env = env_factory(settings={**FAST, "request_max_open_per_pc": 1})
    limits(monkeypatch, 3)

    async def go():
        d, pc_id = await rdaemon(env)
        for text, kw, error in (("", {}, "text_invalid"), ("x" * 4001, {}, "text_too_long"), ("hi", {"full_name": None}, "name_required"),
                                ("hi", {"full_name": "a\tb"}, "bad_request")):
            assert (await msg(d, text, sid=SID2, **kw))["error"] == error
        assert (pc_id, SID2) not in env.relay.requests._hits
        await send_ok(d, 3, sid=SID)  # the only place is free
        await d.close()
    run(go())


def test_a_user_refused_for_lack_of_a_counter_leaves_nothing(env_factory, clock, monkeypatch):
    env = env_factory(settings={**FAST, "request_max_open_per_pc": 1})
    limits(monkeypatch, 3)

    async def go():
        d, pc_id = await rdaemon(env)
        await close(env, await send_ok(d, 1, sid=SID))
        journal, rows = env.journal(), stored(env)
        assert await limited(d, sid=SID2) == 60
        assert env.journal() == journal and stored(env) == rows
        assert (pc_id, SID2) not in env.relay.requests._hits
        clock.at(60)
        await send_ok(d, 3, sid=SID3)  # SID2 holds no place
        await d.close()
    run(go())


def test_a_refusal_by_the_allowance_makes_no_hits_entry(env_factory, clock, monkeypatch):
    env = env_factory(settings=FAST)
    limits(monkeypatch, 1, 600.0)

    async def go():
        d, pc_id = await rdaemon(env)
        await send_ok(d, 1)
        clock.at(75)
        await sweep(env)  # the per-minute entry is gone, the allowance is not back
        assert (pc_id, SID) not in env.relay.requests._hits
        assert await limited(d) == 525
        assert (pc_id, SID) not in env.relay.requests._hits
        await d.close()
    run(go())


# ------------------------------------------------------------------ the counters of one PC

def test_a_user_beyond_the_counters_waits_for_the_first_free_one(env_factory, clock, monkeypatch):
    env = env_factory(settings={**FAST, "request_max_open_per_pc": 2})
    limits(monkeypatch, 3)

    async def go():
        d, pc_id = await rdaemon(env)

        async def no_tick(now=None):
            pass
        env.relay.requests.tick = no_tick  # a full counter gives up its place without the sweep
        a = await send_ok(d, 1, sid=SID)  # free at 60
        b = await send_ok(d, 2, sid=SID2)  # free at 120
        await close(env, a)
        await close(env, b)
        assert await limited(d, sid=SID3) == 60
        clock.at(59.5)
        assert await limited(d, sid=SID3) == 1
        clock.at(60)
        c = await send_ok(d, 1, sid=SID3)  # free at 120
        await close(env, c)
        assert await limited(d, sid=SID) == 60  # its place went to SID3: now it waits too
        clock.at(120)
        await send_ok(d, 1, sid=SID)
        await send_ok(d, 1, sid=SID4)
        await d.close()
    run(go())


def test_users_with_a_counter_go_on_while_all_counters_are_in_use(env_factory, clock, monkeypatch):
    env = env_factory(settings={**FAST, "request_max_open_per_pc": 2})
    limits(monkeypatch, 3)

    async def go():
        d, _ = await rdaemon(env)
        a = await send_ok(d, 1, sid=SID)
        b = await send_ok(d, 2, sid=SID2)
        await send_ok(d, 1, sid=SID)
        await send_ok(d, 1, sid=SID2)
        await close(env, a)
        await close(env, b)
        assert await limited(d, sid=SID3) == 120  # both have used what takes at least two minutes to come back
        await send_ok(d, 1, sid=SID)
        await d.close()
    run(go())


def test_the_sweep_keeps_a_counter_until_its_allowance_is_full(env_factory, clock, monkeypatch):
    env = env_factory(settings={**FAST, "request_max_open_per_pc": 1})
    limits(monkeypatch, 3)

    async def go():
        d, _ = await rdaemon(env)
        await close(env, await send_ok(d, 3, sid=SID))
        clock.at(90)
        await sweep(env)
        assert await limited(d, sid=SID2) == 90
        await close(env, await send_ok(d, 1, sid=SID))  # one and a half had come back, not three
        assert await limited(d, sid=SID) == 30
        clock.at(240)
        await sweep(env)
        await send_ok(d, 1, sid=SID2)
        await d.close()
    run(go())


def test_one_counter_per_pc(env_factory, clock, monkeypatch):
    env = env_factory(settings={**FAST, "request_max_open_per_pc": 1})
    limits(monkeypatch, 3)

    async def go():
        d, _ = await rdaemon(env)
        a = await send_ok(d, 1, sid=SID)
        await send_ok(d, 2, sid=SID)
        await close(env, a)
        assert await limited(d, sid=SID2) == 180  # the only counter is full again after three minutes
        clock.at(180)
        await send_ok(d, 3, sid=SID2)
        await d.close()
    run(go())


def test_closing_or_removing_a_request_gives_no_fresh_allowance(env_factory, clock, monkeypatch):
    env = env_factory(settings={**FAST, "request_max_open_per_pc": 1})
    limits(monkeypatch, 3)

    async def go():
        d, _ = await rdaemon(env)
        a = await send_ok(d, 3, sid=SID)
        await close(env, a)

        async def still_limited():
            assert await limited(d, sid=SID) == 60
            assert await limited(d, sid=SID, full_name="Another Name", login="EXAMPLE\\another") == 60
            assert await limited(d, sid=SID2, full_name="Another Name", login="EXAMPLE\\another") == 180

        await still_limited()
        env.relay.store._db.execute("UPDATE support_requests SET closed_at=closed_at-?", (100 * 86400,))  # past the retention
        await sweep(env)
        assert env.relay.requests.store.get(a["request_id"]) is None
        await still_limited()
        await d.close()
    run(go())
