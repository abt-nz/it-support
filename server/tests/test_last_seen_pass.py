# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""`last_seen` of the connected PCs: the heartbeat writes nothing; one pass of the relay every 5 heartbeats moves all of them with one
statement (`Store.touch_pcs`), an error of it never ends the pass, and a time is never moved back. Store tests and real uvicorn through `env`."""
from __future__ import annotations

import asyncio
import logging
import sqlite3
import time

import pytest

from conftest import FakeRecorder, new_daemon, run
from fake_daemon import new_key, pub_b64
from it_support import app as srv
from it_support.config import Settings
from it_support.state import Store
from test_jobs import until

FAST = {"heartbeat_s": 0.2}  # a pass every 5 heartbeats


def pings(d) -> int:
    return sum(1 for m in d.received if m["t"] == "ping")


async def more_pings(d, n: int) -> None:
    """Proof that time went by: the relay's loop sent ``n`` more pings."""
    want = pings(d) + n
    await until(lambda: pings(d) >= want)


async def settled(env) -> None:
    """Returns after whatever the relay's loop is running now."""
    async def nothing() -> None:
        pass
    await env.on_relay_loop(nothing)


async def connected(env, **kw):
    d, pc_id = await new_daemon(env, **kw)
    await d.connect()
    return d, pc_id


def set_seen(store, pc_id: str, value: float | None) -> None:
    with store._lock:
        store._db.execute("UPDATE pcs SET last_seen=? WHERE pc_id=?", (value, pc_id))


def seen(store, pc_id: str) -> float | None:
    return store.pc(pc_id)["last_seen"]


# ------------------------------------------------------------------ the heartbeat and the pass

def test_the_heartbeat_does_not_write_the_store(env_factory, monkeypatch):
    env = env_factory(settings=FAST)

    async def go():
        d, _ = await connected(env)
        calls = []
        touch = env.relay.store.touch_pc

        def spy(*a, **k):
            calls.append((a, k))
            touch(*a, **k)

        monkeypatch.setattr(env.relay.store, "touch_pc", spy)  # after the login, whose write is made before the welcome
        await more_pings(d, 12)  # over two times five beats
        assert calls == []
        await d.close()
    run(go())


def test_one_call_of_the_pass_moves_every_connected_pc(env_factory, monkeypatch):
    env = env_factory(settings=FAST)

    async def go():
        d1, first = await connected(env)
        d2, second = await connected(env)
        store = env.relay.store
        passes = []  # (the ids of one call, their last_seen right after it)
        touch = store.touch_pcs

        def spy(pc_ids, *a, **k):  # runs on the relay's loop: nothing comes between the three steps
            ids = list(pc_ids)
            for pc_id in (first, second):
                set_seen(store, pc_id, 1.0)
            touch(ids, *a, **k)
            passes.append((ids, {pc_id: seen(store, pc_id) for pc_id in (first, second)}))

        before = time.time()
        monkeypatch.setattr(store, "touch_pcs", spy)
        await until(lambda: len(passes) >= 1)
        ids, after = passes[0]
        assert sorted(ids) == sorted([first, second])
        assert all(after[pc_id] >= before for pc_id in (first, second)), after

        await d2.close()
        await until(lambda: env.relay.registry.get(second) is None)
        await settled(env)
        n = len(passes)
        await until(lambda: len(passes) > n)
        assert passes[n][0] == [first]
        await d1.close()
    run(go())


def test_a_failing_pass_is_logged_once_and_goes_on(env_factory, caplog, monkeypatch):
    env = env_factory(settings=FAST)

    async def go():
        d, pc_id = await connected(env)
        await more_pings(d, 1)  # the lines of the login are written
        store = env.relay.store
        touch = store.touch_pcs
        broken = [False]
        failed, worked = [], []

        def flaky(pc_ids, *a, **k):
            if broken[0]:
                failed.append(1)
                raise sqlite3.OperationalError("disk I/O error")
            touch(pc_ids, *a, **k)
            worked.append(1)

        def of_relay(level: int) -> list[str]:
            return [r.getMessage() for r in caplog.records if r.name == "support" and r.levelno == level]

        async def break_it() -> None:
            broken[0] = True
            set_seen(store, pc_id, 1.0)

        caplog.set_level(logging.INFO, logger="support")
        monkeypatch.setattr(store, "touch_pcs", flaky)
        caplog.clear()
        await env.on_relay_loop(break_it)

        await until(lambda: len(failed) >= 3)
        await more_pings(d, 5)
        await settled(env)
        assert len(of_relay(logging.WARNING)) == 1, of_relay(logging.WARNING)
        assert of_relay(logging.INFO) == []
        assert seen(store, pc_id) == 1.0

        n = len(worked)
        broken[0] = False
        await until(lambda: len(worked) >= n + 3)
        await settled(env)
        assert seen(store, pc_id) > 1.0
        assert len(of_relay(logging.INFO)) == 1, of_relay(logging.INFO)
        assert len(of_relay(logging.WARNING)) == 1, of_relay(logging.WARNING)

        n = len(failed)
        await env.on_relay_loop(break_it)  # a new run of failures is told again
        await until(lambda: len(failed) >= n + 2)
        await settled(env)
        assert len(of_relay(logging.WARNING)) == 2, of_relay(logging.WARNING)
        assert len(of_relay(logging.INFO)) == 1, of_relay(logging.INFO)
        assert env.relay.registry.get(pc_id) is not None and not d.closed.is_set()
        await d.close()
    run(go())


def test_shutdown_cancels_the_pass_before_the_store_is_closed(tmp_path, monkeypatch):
    async def go():
        relay = srv.Relay(Settings(data_dir=tmp_path / "d", storage_dir=tmp_path / "s", dist_dir=tmp_path / "x"), recorder_factory=FakeRecorder)
        cancelled_at_close = []
        close = relay.store.close
        try:
            await relay.startup()
            task = relay._seen_tick
            await asyncio.sleep(0)
            assert not task.done()

            def spy() -> None:
                cancelled_at_close.append(task.cancelled() or task.cancelling() > 0)
                close()

            monkeypatch.setattr(relay.store, "close", spy)
        finally:
            await relay.shutdown()
        await asyncio.wait([task], timeout=30)
        assert task.cancelled()
        assert cancelled_at_close == [True]
    run(go())


# ------------------------------------------------------------------ the store

@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "s.sqlite3")
    yield s
    s.close()


def add_pc(store, n: int = 1) -> str:
    pc_id, err = store.enroll(machine_id=f"m-{n}", hostname=f"WIN-{n}", os_info={}, pubkey=pub_b64(new_key()), version="261101-test",
                              ip="127.0.0.1")
    assert err is None
    return pc_id


def rows(store) -> list[dict]:
    return sorted(store.pcs(True), key=lambda r: r["pc_id"])


def test_touch_pcs_is_one_update_statement(store):
    ids = [add_pc(store, n) for n in (1, 2, 3)]
    for pc_id in ids:
        set_seen(store, pc_id, 1000.0)
    statements: list[str] = []
    store._db.set_trace_callback(statements.append)
    try:
        store.touch_pcs(ids[:2], now=2000.0)
    finally:
        store._db.set_trace_callback(None)
    assert len(statements) == 1 and statements[0].lstrip().upper().startswith("UPDATE"), statements
    assert not store._db.in_transaction
    assert [seen(store, pc_id) for pc_id in ids] == [2000.0, 2000.0, 1000.0]


def test_touch_pcs_takes_the_time_of_now_by_default(store):
    pc_id = add_pc(store)
    set_seen(store, pc_id, 1.0)
    before = time.time()
    store.touch_pcs([pc_id])
    assert before <= seen(store, pc_id) <= time.time()


def test_touch_pcs_sets_an_empty_time_and_never_moves_one_back(store):
    empty, later, gone, listed_not = (add_pc(store, n) for n in (1, 2, 3, 4))
    set_seen(store, empty, None)
    set_seen(store, later, 3000.0)
    set_seen(store, gone, 1000.0)
    set_seen(store, listed_not, 1000.0)
    assert store.revoke(gone)
    store.touch_pcs([empty, later, gone, "no-such-pc"], now=2000.0)
    assert [seen(store, pc_id) for pc_id in (empty, later, gone, listed_not)] == [2000.0, 3000.0, 1000.0, 1000.0]
    assert len(rows(store)) == 4


def test_touch_pcs_of_no_pc_writes_nothing(store):
    set_seen(store, add_pc(store), None)
    was, changes = rows(store), store._db.total_changes
    store.touch_pcs([])
    assert rows(store) == was and store._db.total_changes == changes


def test_touch_pc_without_fields_never_moves_the_time_back(store):
    pc_id = add_pc(store)
    future = time.time() + 10_000
    set_seen(store, pc_id, future)
    store.touch_pc(pc_id)
    assert seen(store, pc_id) == future
    for old in (1.0, None):
        set_seen(store, pc_id, old)
        before = time.time()
        store.touch_pc(pc_id)
        assert before <= seen(store, pc_id) <= time.time()


@pytest.mark.parametrize("fields,column,value", [
    ({"hostname": "WIN-NEW"}, "hostname", "WIN-NEW"),
    ({"os_info": {"name": "windows"}}, "os_json", '{"name": "windows"}'),
    ({"version": "261101-new"}, "daemon_version", "261101-new"),
    ({"user_name": "alice"}, "user_name", "alice"),
    ({"ip": "198.51.100.7"}, "ip", "198.51.100.7"),
])
def test_touch_pc_with_a_field_writes_as_before(store, fields, column, value):
    pc_id = add_pc(store)
    future = time.time() + 10_000
    set_seen(store, pc_id, future)
    before = time.time()
    store.touch_pc(pc_id, **fields)
    row = store.pc(pc_id)
    assert row[column] == value
    assert before <= row["last_seen"] <= time.time()  # the time of this write, also when the stored one was later


def test_a_disconnect_does_not_move_the_time_back(env_factory):
    env = env_factory(settings={"heartbeat_s": 30.0, "dead_after_s": 90.0})  # no pass while the test runs

    async def go():
        d1, ahead = await connected(env)
        d2, behind = await connected(env)
        future = time.time() + 10_000
        set_seen(env.relay.store, ahead, future)
        set_seen(env.relay.store, behind, 1.0)
        for d, pc_id in ((d1, ahead), (d2, behind)):
            await d.close()
            await until(lambda: env.relay.registry.get(pc_id) is None)
        await settled(env)
        assert seen(env.relay.store, ahead) == future
        await until(lambda: seen(env.relay.store, behind) > 1.0)
    run(go())
