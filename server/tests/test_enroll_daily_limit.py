# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The limit on new PCs per install key in 24 hours (`enroll_new_per_day`, PROTOCOL.md `POST /enroll`): what is counted, the 429 answer
and its Retry-After. The setting itself is in test_config.py, the notice in test_capacity_notices.py."""
from __future__ import annotations

import time

import pytest

from conftest import OP_ALICE, run
from fake_daemon import new_key, pub_b64
from it_support.state import Store
from test_pools_admin import adm, make, put_pool
from test_quick import add_notify_route, enroll_quick, issue, publish, ticket_of
from test_relay_places import set_created

PK1, PK2 = "A" * 43 + "=", "B" * 43 + "="


def limited(env_factory, limit: int = 3, **settings):
    return env_factory(settings={"enroll_new_per_day": limit, "enroll_per_min": 1000, "enroll_bad_key_per_10min": 1000, **settings})


async def enroll(env, machine_id: str, sk=None, key: str | None = None):
    return await env.enroll(machine_id=machine_id, pubkey=pub_b64(sk or new_key()), key=key)


async def ok(env, machine_id: str, sk=None, key: str | None = None) -> str:
    r = await enroll(env, machine_id, sk, key)
    assert r.status_code == 200, r.text
    return r.json()["pc_id"]


async def over(env, machine_id: str, sk=None, key: str | None = None) -> int:
    """The enrolment is over the limit; returns Retry-After."""
    r = await enroll(env, machine_id, sk, key)
    assert r.status_code == 429 and r.json() == {"error": "enroll_limit"}, (r.status_code, r.text)
    after = int(r.headers["Retry-After"])
    assert 60 <= after <= 3600
    return after


def count(env) -> int:
    return len(env.relay.store.pcs(True))


# ------------------------------------------------------------------ over HTTP

def test_the_new_pc_over_the_limit_waits_and_enrolled_pcs_are_not_affected(env_factory):
    env = limited(env_factory)

    async def go():
        keys = [new_key() for _ in range(3)]
        got = [await ok(env, f"m{i}", sk) for i, sk in enumerate(keys)]
        await over(env, "m3")
        await over(env, "m4")
        assert count(env) == 3
        for i, sk in enumerate(keys):
            assert await ok(env, f"m{i}", sk) == got[i]
        await over(env, "m3")
    run(go())


def test_retry_after_follows_the_oldest_counted_pc(env_factory):
    env = limited(env_factory, 2)

    async def go():
        oldest = await ok(env, "m0")
        await ok(env, "m1")
        assert await over(env, "new") == 3600  # both are fresh: the longest wait
        set_created(env, oldest, time.time() - 86400 + 900)
        assert 800 <= await over(env, "new") <= 900
        set_created(env, oldest, time.time() - 86400 + 30)
        assert await over(env, "new") == 60  # nearly out of the window: the shortest wait
    run(go())


def test_a_place_frees_when_a_counted_pc_is_older_than_a_day(env_factory):
    env = limited(env_factory, 2)

    async def go():
        first = await ok(env, "m0")
        await ok(env, "m1")
        await over(env, "m2")
        set_created(env, first, time.time() - 86401)
        await ok(env, "m2")
        await over(env, "m3")
    run(go())


def test_removed_pcs_stay_counted_and_a_rotation_frees_the_limit_at_once(env_factory):
    env = limited(env_factory, 2)

    async def go():
        a, b = await ok(env, "m0"), await ok(env, "m1")
        env.relay.store.revoke(a)
        env.relay.store.revoke(b)
        await over(env, "m2")
        env.relay.store.rotate_key()
        await ok(env, "m2")
        await ok(env, "m3")
        await over(env, "m4")
    run(go())


def test_a_removed_pc_that_returns_after_a_rotation_counts_as_new(env_factory):
    env = limited(env_factory, 2)

    async def go():
        sk = new_key()
        back = await ok(env, "back", sk)
        set_created(env, back, time.time() - 500_000)
        env.relay.store.revoke(back)
        env.relay.store.rotate_key()
        b = await ok(env, "m1")
        await ok(env, "m2")
        before = env.relay.store.pc(back)
        await over(env, "back", sk)
        assert env.relay.store.pc(back) == before  # nothing written
        set_created(env, b, time.time() - 86401)
        started = time.time()
        assert await ok(env, "back", sk) == back
        row = env.relay.store.pc(back)
        assert row["state"] == "active" and row["created_at"] >= started and row["key_version"] == env.relay.store.key_version()
        await over(env, "m3")  # it took a place of the day
    run(go())


def test_pc_exists_and_revoked_are_answered_before_the_limit(env_factory):
    env = limited(env_factory, 1)

    async def go():
        sk = new_key()
        pc_id = await ok(env, "m0", sk)
        r = await enroll(env, "m0")  # another device key
        assert r.status_code == 409 and r.json() == {"error": "pc_exists"}
        env.relay.store.revoke(pc_id)
        r = await enroll(env, "m0", sk)  # removed, the key not rotated
        assert r.status_code == 403 and r.json() == {"error": "revoked"}
        await over(env, "m1")
    run(go())


def test_zero_means_no_limit(env_factory):
    env = limited(env_factory, 0)

    async def go():
        for i in range(6):
            await ok(env, f"m{i}")
    run(go())


def test_quick_support_is_not_limited_and_does_not_use_the_limit_up(env_factory):
    env = limited(env_factory, 1)
    publish(env)
    add_notify_route(env)

    async def go():
        async def quick_pc():
            data = await issue(env, user=OP_ALICE)
            r = await enroll_quick(env, ticket_of(data["download_url"]))
            assert r.status_code == 200, r.text
        await quick_pc()
        await ok(env, "m0")
        await over(env, "m1")
        await quick_pc()
    run(go())


def test_each_pool_key_and_the_relay_wide_key_have_their_own_limit(env_factory):
    env = make(env_factory, enroll_new_per_day=2, enroll_per_min=1000)
    alpha, beta = put_pool(env, "alpha"), put_pool(env, "beta")

    async def go():
        for i in range(2):
            await ok(env, f"a{i}", key=alpha["install_key"])
        await over(env, "a2", key=alpha["install_key"])
        for i in range(2):
            await ok(env, f"b{i}", key=beta["install_key"])
            await ok(env, f"g{i}")
        await over(env, "b2", key=beta["install_key"])
        await over(env, "g2")
        env.relay.store.rotate_key(alpha["pool_id"])
        await ok(env, "a2", key=env.relay.store.install_key(alpha["pool_id"]))
        await over(env, "b2", key=beta["install_key"])
        await over(env, "g2")
        assert adm(env, "POST", "/admin/pools/beta/suspend", {"reason": "r"}).status_code == 200
        r = await enroll(env, "b2", key=beta["install_key"])
        assert r.status_code == 403 and r.json() == {"error": "pool_suspended"}
    run(go())


# ------------------------------------------------------------------ the store

@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "s.sqlite3")
    yield s
    s.close()


def add(s: Store, machine_id: str, pk: str = PK1, pool_id=None, limit: int = 0):
    return s.enroll(machine_id=machine_id, hostname="H", os_info={}, pubkey=pk, version="1", ip="1.1.1.1", pool_id=pool_id, new_per_day=limit)


def sql(s: Store, statement: str, *args) -> None:
    with s._lock:
        s._db.execute(statement, args)


def test_an_enrolment_records_the_key_version_and_a_repeat_keeps_it(store):
    a, _ = store.pool_ensure("a")
    store.rotate_key(a["pool_id"])
    store.rotate_key(a["pool_id"])
    in_pool, _ = add(store, "M1", pool_id=a["pool_id"])
    relay_wide, _ = add(store, "M2")
    assert store.pc(in_pool)["key_version"] == 3 and store.pc(relay_wide)["key_version"] == 1
    before = store.pc(relay_wide)
    store.rotate_key()
    assert add(store, "M2", limit=1) == (relay_wide, None)  # an enrolled PC never meets the limit
    after = store.pc(relay_wide)
    assert (after["created_at"], after["key_version"]) == (before["created_at"], 1)
    assert store.new_on_key(None) == 0


def test_quick_pcs_leftovers_of_a_closed_pool_and_pcs_without_a_version_are_not_counted(store):
    a, _ = store.pool_ensure("a")
    add(store, "LEFT", pool_id=a["pool_id"])
    store.pool_set_state("a", "closed", "r")
    store.pool_orphan_pcs()
    ticket, _ = store.quick_issue(issuer_id="u", issuer_name="U", kind="manual", purpose="p", ttl_s=60, max_pending=5)
    row = store.quick_consume(ticket)
    q = store.enroll_quick(ticket_hash=row["ticket_hash"], hostname="Q", os_info={}, pubkey=PK1, version="1", ip="1.1.1.1")
    old, _ = add(store, "OLD")
    sql(store, "UPDATE pcs SET key_version=NULL WHERE pc_id=?", old)
    assert store.pc(q)["key_version"] is None
    assert store.new_on_key(None) == 0 and store.new_on_key(a["pool_id"]) == 0
    assert add(store, "NEW", limit=1)[1] is None
    assert add(store, "MORE", limit=1) == ("", "enroll_limit")
    assert store.new_on_key(None) == 1


def test_retry_after_is_the_time_until_enough_counted_pcs_leave_the_window(store):
    now = float(int(time.time()))
    assert store.enroll_retry_after(None, 1, now=now) == 60  # nothing counted
    for i, left in enumerate((100, 200, 300, 400)):
        pc_id, _ = add(store, f"M{i}")
        sql(store, "UPDATE pcs SET created_at=? WHERE pc_id=?", now - 86400 + left, pc_id)
    assert store.new_on_key(None, now=now) == 4
    assert store.enroll_retry_after(None, 4, now=now) == 100
    assert store.enroll_retry_after(None, 2, now=now) == 300  # a limit lowered below the count: three have to leave
    assert store.enroll_retry_after(None, 1, now=now) == 400
    assert store.new_on_key(None, now=now + 250) == 2
    assert store.enroll_retry_after(None, 4, now=now - 100_000) == 3600  # the clock went back
