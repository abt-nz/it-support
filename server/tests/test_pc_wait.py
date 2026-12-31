# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Waiting for the PC user: `support_list_pcs` with `wait_s` / `seen` for one PC, the compared state (targets.seen_state) and the waits
of the registry. No test waits for a change that does not come longer than 1 s."""
from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import pytest

from conftest import OP_ALICE, OP_BOB, new_daemon, run
from fake_daemon import FakeDaemon
from it_support import targets
from it_support.tunnel import Registry, TooManyWaits
from test_gateway_pools import USER1, g, gok, pools_env
from test_pools_admin import aadm, pool_daemon
from test_target_user_spec import FEATS, LFEATS, U, tdaemon, until

U9 = U(9, 1001, "EXAMPLE\\aaron")
U18 = U(18, 1002, "EXAMPLE\\alice")
L9 = dict(U9, locked=True)


async def pcs(env, user=OP_ALICE, **args) -> dict:
    r = await env.tool("support_list_pcs", args, user=user)
    assert not r["isError"], r["text"]
    return r["data"]


def waiting(env, pc_id) -> int:
    """How many calls are waiting for this PC now."""
    entry = env.relay.registry._waits.get(pc_id)
    return entry[1] if entry else 0


def nobody_waits(registry) -> bool:
    return not registry._waits and not registry._waiting


async def start_wait(env, pc_id, *, count=1, user=OP_ALICE, **args) -> asyncio.Task:
    """A call that waits for ``pc_id``, returned once ``count`` calls are waiting for it."""
    task = asyncio.create_task(env.tool("support_list_pcs", {"query": pc_id, "wait_s": 50, **args}, user=user, timeout=60))
    await until(lambda: task.done() or waiting(env, pc_id) == count)
    assert not task.done(), task.result()["text"]
    return task


async def woken(task) -> dict:
    r = await asyncio.wait_for(task, 10)  # far below the 50 s of the wait
    assert not r["isError"], r["text"]
    return r["data"]


async def applied(env, pc_id, users) -> None:
    """Until the relay has taken the list ``users``."""
    want = targets.parse_win_users(users)
    await until(lambda: env.relay.registry.get(pc_id).win_users == want)


# ------------------------------------------------------------------ the compared state (pure)

def E(win, n, *, state="active", locked=False, login="EXAMPLE\\user", console=False):
    return {"win_session": win, "sid": f"S-1-5-21-1-1-1-{n}", "login": login, "state": state, "console": console, "locked": locked}


def test_seen_state_has_the_form_the_schema_accepts():
    assert targets.seen_state(False, None) == "0"
    assert targets.seen_state(False, [E(1, 1)]) == "0"
    assert targets.seen_state(True, None) == "1.-"
    for users in ([], [E(1, 1)], [E(1, 1, locked=True), E(2, 2, state="disconnected")]):
        value = targets.seen_state(True, users)
        assert re.fullmatch(targets.SEEN_PATTERN, value) and len(value) <= 40, value


def test_seen_state_ignores_login_text_console_order_and_the_case_of_a_sid():
    a = [E(1, 1), E(2, 2)]
    b = [E(2, 2, login="EXAMPLE\\renamed"), dict(E(1, 1, console=True), sid="s-1-5-21-1-1-1-1")]
    assert targets.seen_state(True, a) == targets.seen_state(True, b)
    assert targets.seen_changed(targets.seen_state(True, a), targets.seen_state(True, b)) == []


@pytest.mark.parametrize("after, changed", [
    ([E(1, 1, locked=True)], ["locked"]),
    ([E(1, 1, state="disconnected")], ["state"]),
    ([E(1, 2)], ["users"]),
    ([E(3, 1)], ["users"]),
    ([E(1, 2, state="disconnected", locked=True)], ["users", "state", "locked"]),
])
def test_seen_changed_names_the_parts_that_differ(after, changed):
    before = targets.seen_state(True, [E(1, 1)])
    assert targets.seen_changed(before, targets.seen_state(True, after)) == changed


def test_seen_changed_for_online_and_for_users_not_reported():
    full = targets.seen_state(True, [E(1, 1)])
    for other in ("1.-", full):
        assert targets.seen_changed("0", other) == ["online"]
        assert targets.seen_changed(other, "0") == ["online"]
    assert targets.seen_changed("1.-", full) == ["users"]
    assert targets.seen_changed(full, "1.-") == ["users"]
    assert targets.seen_changed("1.-", "1.-") == []


# ------------------------------------------------------------------ what wakes a call

@pytest.mark.parametrize("before, after, changed", [
    ([U9], [L9], ["locked"]),
    ([L9], [U9], ["locked"]),
    ([U9], [U9, U18], ["users"]),
    ([U9], [], ["users"]),
    ([U9], [dict(U9, state="disconnected")], ["state"]),
], ids=["lock", "unlock", "logon", "logoff", "disconnect"])
def test_a_change_of_a_windows_user_ends_the_wait(env, before, after, changed):
    async def go():
        d, pc_id = await tdaemon(env, before, features=LFEATS)
        seen = (await pcs(env, query=pc_id))["seen"]
        task = await start_wait(env, pc_id)
        await d.send_win_users(after)
        data = await woken(task)
        assert data["wait"] == {"changed": changed, "timed_out": False}
        assert data["total"] == 1 and data["pcs"][0]["pc_id"] == pc_id
        assert data["pcs"][0]["users"] == targets.public(targets.parse_win_users(after))
        assert data["locked_reported"] is True and data["seen"] != seen and "wait_note" not in data
        assert nobody_waits(env.relay.registry)
        await d.close()
    run(go())


def test_a_pc_that_comes_online_ends_the_wait(env):
    async def go():
        d, pc_id = await new_daemon(env, features=LFEATS, win_users=[U9])
        task = await start_wait(env, pc_id)
        await d.connect()
        data = await woken(task)
        assert data["wait"] == {"changed": ["online"], "timed_out": False}
        assert data["pcs"][0]["online"] is True and data["locked_reported"] is True and data["seen"].startswith("1.")
        await d.close()
    run(go())


def test_a_pc_that_goes_offline_ends_the_wait(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        task = await start_wait(env, pc_id)
        await d.close()
        data = await woken(task)
        assert data["wait"] == {"changed": ["online"], "timed_out": False}
        assert data["pcs"][0]["online"] is False and data["seen"] == "0" and "locked_reported" not in data
        assert nobody_waits(env.relay.registry)
    run(go())


def test_a_replaced_tunnel_with_the_same_state_keeps_the_call_waiting(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        task = await start_wait(env, pc_id)
        old = env.relay.registry.get(pc_id)
        again = FakeDaemon(f"{env.ws_base}/tunnel", pc_id, d.sk, d.project_num, features=LFEATS, win_users=[U9])
        await again.connect()
        await until(lambda: env.relay.registry.get(pc_id) not in (None, old) and waiting(env, pc_id) == 1)
        assert not task.done()
        await again.send_win_users([L9])
        assert (await woken(task))["wait"] == {"changed": ["locked"], "timed_out": False}
        await d.close()
        await again.close()
    run(go())


def test_login_text_console_and_a_repeated_list_do_not_wake(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        task = await start_wait(env, pc_id)
        event = env.relay.registry._waits[pc_id][0]
        renamed = [dict(U9, login="EXAMPLE\\renamed", console=True)]
        await d.send_win_users(renamed)
        # the list differs, so the registry looks again: the state is equal and the call goes on waiting on a new event
        await applied(env, pc_id, renamed)
        await until(lambda: waiting(env, pc_id) == 1 and env.relay.registry._waits[pc_id][0] is not event)
        assert not task.done()
        await d.send_win_users([dict(renamed[0], locked=True)])
        assert (await woken(task))["wait"] == {"changed": ["locked"], "timed_out": False}
        await d.close()
    run(go())


def test_a_repeated_list_does_not_signal_the_waiters(env, monkeypatch):
    signalled = []
    original = env.relay.registry.users_changed

    def users_changed(t):
        signalled.append(t.win_users)
        original(t)

    monkeypatch.setattr(env.relay.registry, "users_changed", users_changed)

    async def go():
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        task = await start_wait(env, pc_id)
        await d.send_win_users([U9])
        await d.send_win_users([L9])  # the frames are handled in order
        await woken(task)
        assert signalled == [targets.parse_win_users([L9])]
        await d.close()
    run(go())


# ------------------------------------------------------------------ seen

def test_an_old_seen_returns_at_once_and_names_the_parts(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        seen = (await pcs(env, query=pc_id))["seen"]
        after = [L9, U18]  # changed between the two calls
        await d.send_win_users(after)
        await applied(env, pc_id, after)
        for wait in ({"wait_s": 50}, {"wait_s": 0}, {}):
            data = await asyncio.wait_for(pcs(env, query=pc_id, seen=seen, **wait), 10)
            assert data["wait"] == {"changed": ["users", "locked"], "timed_out": False}, wait
            assert data["seen"] != seen
        same = await pcs(env, query=pc_id, seen=data["seen"])
        assert same["wait"] == {"changed": [], "timed_out": False} and same["seen"] == data["seen"]
        assert nobody_waits(env.relay.registry)
        await d.close()
    run(go())


def test_states_are_compared_not_events_and_the_wait_times_out(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        seen = (await pcs(env, query=pc_id))["seen"]
        await d.send_win_users([L9])
        await applied(env, pc_id, [L9])
        await d.send_win_users([U9])
        await applied(env, pc_id, [U9])
        data = await pcs(env, query=pc_id, seen=seen, wait_s=1)
        assert data["wait"] == {"changed": [], "timed_out": True} and data["seen"] == seen
        assert data["total"] == 1 and nobody_waits(env.relay.registry)
        await d.close()
    run(go())


@pytest.mark.parametrize("seen", ["", "x", "2", "1", "1.abc", "0\n", "1.-.-", "1.0123456g.01234567.01234567", "1." + "0" * 60, 0])
def test_a_seen_that_no_answer_gave_is_refused(env, seen):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        r = await env.tool("support_list_pcs", {"query": pc_id, "seen": seen})
        assert r["isError"] and "seen" in r["text"], r["text"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ one PC

def test_seen_and_locked_reported_come_with_every_answer_about_one_pc(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        data = await pcs(env)
        assert data["total"] == 1 and data["locked_reported"] is True and "wait" not in data
        assert data["seen"] == targets.seen_state(True, targets.parse_win_users([U9]))
        old, old_id = await tdaemon(env, [U9])  # no logon_screen
        both = await pcs(env)
        assert both["total"] == 2 and "seen" not in both and "locked_reported" not in both
        assert (await pcs(env, query=old_id))["locked_reported"] is False
        await d.close()
        await old.close()
    run(go())


@pytest.mark.parametrize("extra", [{"wait_s": 50}, {"seen": "0"}], ids=["wait_s", "seen"])
def test_no_match_and_two_matches_are_refused(env, extra):
    async def go():
        d1, _ = await tdaemon(env, [U9], features=LFEATS)
        d2, _ = await tdaemon(env, [U9], features=LFEATS)
        for query, n in (("no-such-pc", 0), ("win-test", 2)):
            r = await env.tool("support_list_pcs", {"query": query, **extra})
            assert r["isError"] and "one_pc_needed" in r["text"] and f"{n} match" in r["text"], r["text"]
        assert nobody_waits(env.relay.registry)
        await d1.close()
        await d2.close()
    run(go())


def test_an_exact_pc_id_wins_over_other_matches(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        other, _ = await new_daemon(env, hostname=pc_id)  # its hostname matches the same query
        assert (await pcs(env, query=pc_id))["total"] == 2
        task = await start_wait(env, pc_id)
        await d.send_win_users([L9])
        data = await woken(task)
        assert data["total"] == 1 and data["pcs"][0]["pc_id"] == pc_id
        await d.close()
        await other.close()
    run(go())


@pytest.mark.parametrize("extra", [{"wait_s": 50}, {"seen": "0"}], ids=["wait_s", "seen"])
@pytest.mark.parametrize("online", [True, False])
def test_the_online_filter_is_refused_with_a_wait(env, online, extra):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        r = await env.tool("support_list_pcs", {"query": pc_id, "online": online, **extra})
        assert r["isError"] and "bad_request" in r["text"] and "online" in r["text"], r["text"]
        assert nobody_waits(env.relay.registry)
        await d.close()
    run(go())


# ------------------------------------------------------------------ PCs that report less

@pytest.mark.parametrize("features", [FEATS, None], ids=["no-logon_screen", "no-target_user"])
def test_a_pc_that_cannot_report_locked_says_so_at_once_and_waits_with_seen(env, features):
    async def go():
        d, pc_id = await new_daemon(env, win_users=[U9], **({"features": features} if features else {}))
        await d.connect()
        data = await asyncio.wait_for(pcs(env, query=pc_id, wait_s=50), 10)
        assert data["locked_reported"] is False and data["wait"] == {"changed": [], "timed_out": False}
        assert "does not report locked" in data["wait_note"] and "seen" in data["wait_note"]
        assert ("any Windows users" in data["wait_note"]) == (features is None)
        assert data["wait_note"].endswith("to wait for online only" if features is None else "to wait for online, users or state")
        assert nobody_waits(env.relay.registry)
        task = await start_wait(env, pc_id, seen=data["seen"])
        if features:
            await d.send_win_users([U9, U18])
            changed = ["users"]
        else:
            assert data["seen"] == "1.-"
            await d.close()
            changed = ["online"]
        data = await woken(task)
        assert data["wait"] == {"changed": changed, "timed_out": False} and "wait_note" not in data
        await d.close()
    run(go())


def test_an_offline_pc_is_waited_for_until_the_time_runs_out(env):
    async def go():
        _, pc_id = await new_daemon(env)
        data = await pcs(env, query=pc_id, wait_s=1)
        assert data["wait"] == {"changed": [], "timed_out": True} and data["seen"] == "0"
        assert "wait_note" not in data and "locked_reported" not in data and data["pcs"][0]["online"] is False
        assert nobody_waits(env.relay.registry)
    run(go())


# ------------------------------------------------------------------ access

def test_a_pc_removed_during_the_wait_is_gone_from_the_answer(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        task = await start_wait(env, pc_id)
        r = await env.tool("support_pc_remove", {"pc": pc_id})
        assert not r["isError"], r["text"]
        data = await woken(task)
        assert data["pcs"] == [] and data["total"] == 0 and data["wait"] == {"changed": ["removed"], "timed_out": False}
        assert "seen" not in data and "locked_reported" not in data
        await d.close()
    run(go())


def test_the_pc_of_another_agents_pool_cannot_be_waited_for(env_factory):
    env = pools_env(env_factory)

    async def go():
        d, pc_id = await pool_daemon(env, "a", features=LFEATS, win_users=[U9])
        for extra in ({"wait_s": 1}, {"seen": "0"}):
            r = await g(env, "b", "support_list_pcs", {"query": pc_id, **extra})
            assert r["isError"] and "one_pc_needed" in r["text"] and "0 match" in r["text"], r["text"]
        data = await gok(env, "a", "support_list_pcs", {"query": pc_id, "wait_s": 1})
        assert data["wait"] == {"changed": [], "timed_out": True}
        await d.close()
    run(go())


def test_a_principal_ended_during_the_wait_gets_nothing(env_factory):
    env = pools_env(env_factory)

    async def go():
        d, pc_id = await pool_daemon(env, "a", features=LFEATS, win_users=[U9])
        task = asyncio.create_task(g(env, "a", "support_list_pcs", {"query": pc_id, "wait_s": 15}))
        await until(lambda: task.done() or waiting(env, pc_id) == 1)
        assert not task.done(), task.result()["text"]
        r = await aadm(env, "POST", "/admin/principals/end", {"user_id": USER1, "agent_id": "a"})
        assert r.status_code == 200, r.text
        await d.send_win_users([L9])
        res = await asyncio.wait_for(task, 10)
        assert res["isError"] and "principal_ended" in res["text"] and "EXAMPLE" not in res["text"], res["text"]
        assert nobody_waits(env.relay.registry)
        await d.close()
    run(go())


# ------------------------------------------------------------------ limits

def test_a_ninth_waiting_call_of_one_caller_is_refused(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        tasks = [await start_wait(env, pc_id, count=n) for n in range(1, 9)]
        r = await env.tool("support_list_pcs", {"query": pc_id, "wait_s": 50})
        assert r["isError"] and "too_many_waits: end a waiting call first" in r["text"], r["text"]
        tasks.append(await start_wait(env, pc_id, count=9, user=OP_BOB))  # another caller has its own places
        await d.send_win_users([L9])
        for task in tasks:
            assert (await woken(task))["wait"]["changed"] == ["locked"]
        assert nobody_waits(env.relay.registry)
        data = await pcs(env, query=pc_id, wait_s=1)  # the places are free again
        assert data["wait"] == {"changed": [], "timed_out": True}
        await d.close()
    run(go())


# ------------------------------------------------------------------ the registry itself

def tunnel(users=None, pc_id="p"):
    """What the registry reads of a tunnel."""
    return SimpleNamespace(pc_id=pc_id, closed=False, win_users=users)


async def waiters(registry, n) -> None:
    await until(lambda: registry._waiting.total() == n and sum(e[1] for e in registry._waits.values()) == n)


def test_the_relay_takes_200_waits_and_no_more():
    async def go():
        registry = Registry()
        tasks = [asyncio.create_task(registry.wait_change("p", "0", 30, caller=i // 8)) for i in range(200)]
        await waiters(registry, 200)
        with pytest.raises(TooManyWaits):
            await registry.wait_change("p", "0", 30, caller="new")
        tasks[0].cancel()
        await asyncio.gather(tasks[0], return_exceptions=True)
        tasks[0] = asyncio.create_task(registry.wait_change("p", "0", 30, caller="new"))
        await waiters(registry, 200)
        registry.put(tunnel())
        await asyncio.wait_for(asyncio.gather(*tasks), 10)
        assert nobody_waits(registry)
    run(go())


def test_a_caller_has_eight_places():
    async def go():
        registry = Registry()
        tasks = [asyncio.create_task(registry.wait_change(f"p{i}", "0", 30, caller="a")) for i in range(8)]
        await waiters(registry, 8)
        with pytest.raises(TooManyWaits):
            await registry.wait_change("p9", "0", 30, caller="a")
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        assert nobody_waits(registry)
    run(go())


def test_a_wait_that_times_out_or_has_nothing_to_wait_for_leaves_nothing():
    async def go():
        registry = Registry()
        await registry.wait_change("p", "0", 0.01, caller="a")
        assert nobody_waits(registry)
        await asyncio.wait_for(registry.wait_change("p", "1.-", 30, caller="a"), 10)  # the state differs already
        await asyncio.wait_for(registry.wait_change("p", "0", 0, caller="a"), 10)
        assert nobody_waits(registry)
    run(go())


def test_a_cancelled_wait_leaves_the_other_one_waiting():
    async def go():
        registry = Registry()
        first = asyncio.create_task(registry.wait_change("p", "0", 30, caller="a"))
        second = asyncio.create_task(registry.wait_change("p", "0", 30, caller="b"))
        await waiters(registry, 2)
        first.cancel()
        await asyncio.gather(first, return_exceptions=True)
        await waiters(registry, 1)
        assert not second.done()
        registry.put(tunnel())
        await asyncio.wait_for(second, 10)
        assert nobody_waits(registry)
    run(go())


def test_only_the_tunnel_that_holds_the_place_wakes_and_a_new_event_is_kept():
    async def go():
        registry = Registry()
        first, second = tunnel([]), tunnel([])
        registry.put(first)
        task = asyncio.create_task(registry.wait_change("p", registry.pc_state("p"), 30, caller="a"))
        await waiters(registry, 1)
        event = registry._waits["p"][0]
        registry.users_changed(second)  # not in the registry
        assert not registry.drop(second)
        assert registry._waits["p"][0] is event and not event.is_set()
        registry.put(second)  # replaced, equal state: it goes on waiting
        assert event.is_set()
        await until(lambda: "p" in registry._waits and registry._waits["p"][0] is not event)
        await waiters(registry, 1)
        assert not task.done()
        registry.drop(second)
        await asyncio.wait_for(task, 10)
        assert nobody_waits(registry)
    run(go())
