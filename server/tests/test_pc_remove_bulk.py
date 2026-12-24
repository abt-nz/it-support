# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""`support_pc_remove_bulk`: the first call only lists, the call with `confirm_token` removes exactly the listed PCs in one transaction,
and the journal lines, the request closing and the disconnects follow in the background."""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from conftest import OP_ALICE, OP_BOB, new_daemon, run
from fake_daemon import new_key, pub_b64
from it_support import tunnel as tunnel_mod
from it_support.journal import JournalError
from it_support.state import Store
from test_capacity_notices import audits
from test_gateway_pools import USER1, USER2, g, gok, pools_env
from test_jobs import until
from test_relay_places import open_on, set_created
from test_requests import msg, rdaemon

TOOL = "support_pc_remove_bulk"
TOKEN_FORM = r"[0-9]+\.[0-9a-f]{32}\.[0-9a-f]{32}"
# sessions a test holds open (or leaves unanswered) stay as they are for its whole run
SETTINGS = {"enroll_per_min": 1000, "stream_start_s": 60.0, "consent_timeout_s": 30.0, "open_wait_s": 40.0}


# ------------------------------------------------------------------ helpers

def iso(ts: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def ago(seconds: float) -> str:
    return iso(time.time() - seconds)


def add_pc(env, *, age: float = 100.0, pool_id: str | None = None, machine_id: str | None = None, hostname: str = "WIN-BULK",
           pubkey: str | None = None) -> str:
    """The row of an installed PC that is not connected, enrolled `age` seconds ago."""
    pc_id, err = env.relay.store.enroll(machine_id=machine_id or f"m-{uuid.uuid4().hex}", hostname=hostname, os_info={},
                                        pubkey=pubkey or pub_b64(new_key()), version="261101-test", ip="127.0.0.1", pool_id=pool_id)
    assert err is None, err
    set_created(env, pc_id, time.time() - age)
    return pc_id


def add_quick(env, *, hostname: str = "WIN-QUICK") -> str:
    return env.relay.store.enroll_quick(ticket_hash=uuid.uuid4().hex + uuid.uuid4().hex, hostname=hostname, os_info={},
                                        pubkey=pub_b64(new_key()), version="261101-test", ip="127.0.0.1")


def past_session(env, pc_id: str) -> None:
    """A session of the PC that is over."""
    env.relay.store.session_insert({"session_id": f"s_{uuid.uuid4().hex}", "pc_id": pc_id, "operator_id": OP_ALICE, "operator_name": "Alice",
                                    "mode": "ask", "kind": "manual", "purpose": "earlier help", "state": "ended", "created_at": time.time() - 50})


def sql(env, statement: str, *args) -> None:
    store = env.relay.store
    with store._lock:
        store._db.execute(statement, args)


def state_of(env, pc_id: str) -> str:
    return env.relay.store.pc(pc_id)["state"]


def states(env, pc_ids) -> set[str]:
    return {state_of(env, i) for i in pc_ids}


def ids(rows) -> set[str]:
    return {r["pc_id"] for r in rows}


async def listing(env, since: str, **args) -> dict:
    r = await env.tool(TOOL, {"since": since, **args})
    assert not r["isError"], r["text"]
    return r["data"]


async def confirm(env, first: dict, since: str, **args) -> dict:
    return await listing(env, since, confirm_token=first["confirm_token"], **args)


async def refused(env, code: str, args: dict, user: str = OP_ALICE) -> str:
    r = await env.tool(TOOL, args, user=user)
    assert r["isError"] and r["text"].startswith(f"Tool Access Error: {code}:"), (code, r["text"])
    return r["text"]


async def settled(env) -> None:
    """Every background task of the relay has ended."""
    await until(lambda: not env.relay.sessions._tasks and not env.relay.sessions._end_tasks)


def journal_path(env, pc_id: str):
    return env.relay.journal.abs_path(env.relay.store.pc(pc_id)["name"], pc_id)


def journal_of(env, pc_id: str) -> list[list[str]]:
    """The PC's journal, each line split into time, session, operator, event, detail; [] without a file."""
    path = journal_path(env, pc_id)
    return [ln.split(" | ", 4) for ln in path.read_text().splitlines() if ln] if path.is_file() else []


def events_of(env, pc_id: str) -> list[str]:
    return [row[3] for row in journal_of(env, pc_id)]


def journal_files(env) -> set[str]:
    return {p.name for p in (env.root / "storage" / "support" / "journal").glob("*.log")}


def give_journal(env, pc_id: str) -> None:
    env.relay.journal.append(env.relay.store.pc(pc_id)["name"], pc_id, "-", "Alice", "TEST_LINE", "")


# ------------------------------------------------------------------ the listing and the confirmed call

def test_the_first_call_only_lists_and_the_confirmed_call_removes_the_listed_set(env, caplog):
    async def go():
        now = int(time.time())
        listed = []
        for i, age in enumerate((300, 200, 100)):
            pc_id = add_pc(env, hostname=f"WIN-LISTED-{i}")
            set_created(env, pc_id, now - age)
            listed.append(pc_id)
        older = add_pc(env, age=7200)
        since = iso(now - 3600)
        with caplog.at_level(logging.INFO, logger="support.audit"):
            first = await listing(env, since)
        assert first["to_remove"] == 3
        assert first["skipped"] == {"live_session": 0, "had_session": 0}
        assert first["skipped_sample"] == []
        assert first["since"] and first["expires_at"]
        assert re.fullmatch(TOKEN_FORM, first["confirm_token"]), first["confirm_token"]
        sample = first["sample"]
        assert [r["pc_id"] for r in sample] == listed[::-1]  # newest first
        for row, i, age in zip(sample, (2, 1, 0), (100, 200, 300)):
            assert row["name"] == f"WIN-LISTED-{i}", row  # an enrolled name has the shape of a name: shown plain, as in the other tools
            assert row["enrolled_at"] == iso(now - age) and row["key_version"] == 1 and row["online"] is False, row
        assert states(env, [*listed, older]) == {"active"}  # nothing was removed
        assert audits(caplog, "pc_remove_bulk") == []
        assert journal_files(env) == set()

        done = await confirm(env, first, since)
        assert done["removed"] == 3 and done["was_online"] == 0
        assert done["skipped"] == {"live_session": 0, "had_session": 0}
        assert re.fullmatch(r"[0-9a-f]{8}", done["batch"]), done["batch"]
        assert states(env, listed) == {"revoked"} and state_of(env, older) == "active"
        for pc_id in listed:
            assert env.relay.store.pc(pc_id)["revoked_key_version"] == env.relay.store.key_version()

        await refused(env, "changed", {"since": since, "confirm_token": first["confirm_token"]})  # the token does not work twice
        assert state_of(env, older) == "active"
    run(go())


def test_the_samples_are_cut_and_the_counts_are_whole(env):
    async def go():
        base = time.time() - 1000
        removable, skipped = [], []
        for i in range(60):
            pc_id = add_pc(env)
            set_created(env, pc_id, base + i)
            removable.append(pc_id)
        for i in range(60, 75):
            pc_id = add_pc(env)
            set_created(env, pc_id, base + i)
            past_session(env, pc_id)
            skipped.append(pc_id)
        since = ago(3600)
        first = await listing(env, since)
        assert first["to_remove"] == 60 and first["skipped"] == {"live_session": 0, "had_session": 15}
        assert [r["pc_id"] for r in first["sample"]] == removable[::-1][:40]
        assert len(first["skipped_sample"]) == 10 and ids(first["skipped_sample"]) <= set(skipped)
        assert {r["reason"] for r in first["skipped_sample"]} == {"had_session"}
        for row in first["skipped_sample"]:
            assert row["name"] == "WIN-BULK" and {"enrolled_at", "key_version", "online"} <= set(row), row
        assert len(first["sample"]) + len(first["skipped_sample"]) <= 50
        done = await confirm(env, first, since)
        assert done["removed"] == 60 and done["skipped"]["had_session"] == 15  # the rows beyond the sample go too
        assert states(env, removable) == {"revoked"} and states(env, skipped) == {"active"}
    run(go())


def test_nothing_to_remove_gives_no_token(env):
    async def go():
        since = ago(3600)
        first = await listing(env, since)
        assert first["to_remove"] == 0 and first["confirm_token"] is None and first["sample"] == []
        kept = add_pc(env)
        past_session(env, kept)
        first = await listing(env, since)
        assert first["to_remove"] == 0 and first["confirm_token"] is None
        assert first["skipped"] == {"live_session": 0, "had_session": 1}
        assert state_of(env, kept) == "active"
    run(go())


# ------------------------------------------------------------------ which PCs match

def test_older_pcs_and_pcs_enrolled_after_the_listing_stay(env):
    async def go():
        older = add_pc(env, age=7200)
        listed = [add_pc(env), add_pc(env)]
        since = ago(3600)
        first = await listing(env, since)
        assert first["to_remove"] == 2 and ids(first["sample"]) == set(listed)
        later = env.relay.store.enroll(machine_id="later", hostname="WIN-LATER", os_info={}, pubkey=pub_b64(new_key()),
                                       version="261101-test", ip="127.0.0.1")[0]
        done = await confirm(env, first, since)  # the new PC is no reason for `changed`
        assert done["removed"] == 2 and states(env, listed) == {"revoked"}
        assert state_of(env, older) == "active" and state_of(env, later) == "active"
    run(go())


def test_the_key_version_narrows_the_listing(env):
    async def go():
        first_key = [add_pc(env), add_pc(env)]
        unknown = add_pc(env)
        sql(env, "UPDATE pcs SET key_version=NULL WHERE pc_id=?", unknown)
        env.relay.store.rotate_key()
        second_key = [add_pc(env)]
        since = ago(3600)

        every = await listing(env, since)
        assert ids(every["sample"]) == {*first_key, unknown, *second_key}
        assert {r["pc_id"]: r["key_version"] for r in every["sample"]} == {first_key[0]: 1, first_key[1]: 1, unknown: None, second_key[0]: 2}
        two = await listing(env, since, key_version=2)
        assert two["to_remove"] == 1 and ids(two["sample"]) == set(second_key)
        one = await listing(env, since, key_version=1)
        assert one["to_remove"] == 2 and ids(one["sample"]) == set(first_key)
        done = await confirm(env, one, since, key_version=1)
        assert done["removed"] == 2 and states(env, first_key) == {"revoked"}
        assert states(env, [unknown, *second_key]) == {"active"}
    run(go())


def test_since_takes_a_date_a_date_time_and_an_offset(env):
    async def go():
        now = time.time()
        old = add_pc(env, age=4 * 86400)
        before = add_pc(env, age=3600)
        after = add_pc(env, age=600)
        cut = datetime.fromtimestamp(int(now - 1800), timezone.utc)
        for since in (cut.strftime("%Y-%m-%dT%H:%M:%SZ"), cut.strftime("%Y-%m-%dT%H:%M:%S"),  # no offset: UTC
                      cut.astimezone(timezone(timedelta(hours=2))).isoformat(), cut.astimezone(timezone(timedelta(hours=-7))).isoformat()):
            got = await listing(env, since)
            assert ids(got["sample"]) == {after}, since
        day = (datetime.fromtimestamp(now, timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
        got = await listing(env, day)
        assert ids(got["sample"]) == {before, after}
        assert state_of(env, old) == "active"
    run(go())


def test_a_bad_since_and_bad_arguments_are_refused(env):
    async def go():
        pc_id = add_pc(env)
        for since in ("last tuesday", "2026-13-01", "2026-01-01T25:00:00", iso(time.time() + 3600), "2999-01-01"):
            await refused(env, "invalid_argument", {"since": since})
        for args in ({}, {"since": ago(3600), "key_version": 0}, {"since": ago(3600), "key_version": "1"},
                     {"since": ago(3600), "include_had_session": "yes"}):
            r = await env.tool(TOOL, args)
            assert r["isError"], (args, r["text"])
        assert state_of(env, pc_id) == "active"
    run(go())


def test_quick_pcs_and_removed_pcs_are_in_no_count(env):
    async def go():
        plain = add_pc(env)
        lookalike = add_pc(env, machine_id="QUICK:not-the-prefix")  # only the exact prefix marks a quick-support PC
        quick_plain = add_quick(env)
        quick_used = add_quick(env)
        past_session(env, quick_used)
        gone = add_pc(env)
        env.relay.store.revoke(gone)
        since = ago(3600)
        for extra in ({}, {"include_had_session": True}):
            first = await listing(env, since, **extra)
            assert first["to_remove"] == 2 and ids(first["sample"]) == {plain, lookalike}, first
            assert first["skipped"] == {"live_session": 0, "had_session": 0} and first["skipped_sample"] == []
        done = await confirm(env, first, since, include_had_session=True)
        assert done["removed"] == 2
        assert states(env, [quick_plain, quick_used]) == {"active"}
    run(go())


# ------------------------------------------------------------------ sessions

def test_a_pc_that_had_a_session_goes_only_with_the_flag(env):
    async def go():
        fresh = add_pc(env)
        used = add_pc(env)
        past_session(env, used)
        since = ago(3600)
        first = await listing(env, since)
        assert first["to_remove"] == 1 and ids(first["sample"]) == {fresh}
        assert first["skipped"] == {"live_session": 0, "had_session": 1}
        assert [(r["pc_id"], r["reason"]) for r in first["skipped_sample"]] == [(used, "had_session")]
        assert (await listing(env, since, include_had_session=False))["to_remove"] == 1

        done = await confirm(env, first, since)
        assert done["removed"] == 1 and done["skipped"] == {"live_session": 0, "had_session": 1}
        assert state_of(env, used) == "active"

        second = await listing(env, since, include_had_session=True)
        assert second["to_remove"] == 1 and ids(second["sample"]) == {used}
        assert second["skipped"] == {"live_session": 0, "had_session": 0}
        done = await confirm(env, second, since, include_had_session=True)
        assert done["removed"] == 1 and state_of(env, used) == "revoked"
    run(go())


def test_a_pc_with_a_running_session_stays_even_while_consent_is_awaited(env_factory):
    env = env_factory(settings=SETTINGS)

    async def go():
        running, running_id = await new_daemon(env)
        waiting, waiting_id = await new_daemon(env, consent="timeout")
        over, over_id = await new_daemon(env)
        for d in (running, waiting, over):
            await d.connect()
        await open_on(env, running)
        pending = await open_on(env, waiting)
        await open_on(env, over)
        closed = await env.tool("support_session_close", {"session_id": env.relay.sessions.live_for_pc(over_id)[0].id})
        assert not closed["isError"], closed["text"]
        await until(lambda: not env.relay.sessions.live_for_pc(over_id))
        idle = add_pc(env)
        since = ago(3600)

        for flag, to_remove, had in ((False, {idle}, 1), (True, {idle, over_id}, 0)):
            first = await listing(env, since, include_had_session=flag)
            assert ids(first["sample"]) == to_remove and first["to_remove"] == len(to_remove), (flag, first)
            assert first["skipped"] == {"live_session": 2, "had_session": had}, (flag, first)
            reasons = {r["pc_id"]: r["reason"] for r in first["skipped_sample"]}
            assert reasons[running_id] == "live_session" and reasons[waiting_id] == "live_session", reasons

        done = await confirm(env, first, since, include_had_session=True)
        assert done["removed"] == 2 and done["was_online"] == 1
        assert states(env, [running_id, waiting_id]) == {"active"}
        assert env.relay.sessions.live_for_pc(running_id) and env.relay.sessions.live_for_pc(waiting_id)
        await asyncio.wait_for(over.closed.wait(), 20)
        assert not running.closed.is_set() and not waiting.closed.is_set()
        await waiting.close()
        await asyncio.wait_for(pending, 60)
        await running.close()
        await over.close()
    run(go())


@pytest.mark.parametrize("what", ["a_past_session", "a_running_session", "removed_one_by_one"])
def test_a_listed_set_that_shrinks_removes_nothing(env_factory, what):
    env = env_factory(settings=SETTINGS)

    async def go():
        d, touched = await new_daemon(env)
        await d.connect()
        others = [add_pc(env), add_pc(env)]
        since = ago(3600)
        args = {"include_had_session": True} if what == "a_running_session" else {}
        first = await listing(env, since, **args)
        assert first["to_remove"] == 3
        if what == "a_past_session":
            past_session(env, touched)
        elif what == "a_running_session":
            await open_on(env, d)
        else:
            r = await env.tool("support_pc_remove", {"pc": touched})
            assert not r["isError"], r["text"]
        await refused(env, "changed", {"since": since, "confirm_token": first["confirm_token"], **args})
        assert states(env, others) == {"active"}
        if what != "removed_one_by_one":
            assert state_of(env, touched) == "active"
        again = await listing(env, since, **args)
        assert again["to_remove"] == 2 and ids(again["sample"]) == set(others)
        assert (await confirm(env, again, since, **args))["removed"] == 2
        await d.close()
    run(go())


# ------------------------------------------------------------------ the token

def test_a_token_is_good_only_for_its_caller_and_arguments(env):
    async def go():
        pc_id = add_pc(env)
        cut = datetime.fromtimestamp(int(time.time() - 3600), timezone.utc)
        since = cut.strftime("%Y-%m-%dT%H:%M:%SZ")
        token = (await listing(env, since))["confirm_token"]
        good = {"since": since, "confirm_token": token}
        await refused(env, "invalid_token", good, user=OP_BOB)
        await refused(env, "invalid_token", {**good, "since": iso(cut.timestamp() - 1)})
        await refused(env, "invalid_token", {**good, "key_version": 1})
        await refused(env, "invalid_token", {**good, "include_had_session": True})
        assert state_of(env, pc_id) == "active"
        # the same instant written another way, and the default written out, are the same arguments
        done = await listing(env, cut.strftime("%Y-%m-%dT%H:%M:%S"), confirm_token=token, include_had_session=False)
        assert done["removed"] == 1 and state_of(env, pc_id) == "revoked"
    run(go())


def test_an_altered_or_malformed_token_is_refused(env):
    async def go():
        pc_id = add_pc(env)
        since = ago(3600)
        token = (await listing(env, since))["confirm_token"]
        listed_at, a, b = token.split(".")

        def flipped(part: str) -> str:
            return ("1" if part[0] == "0" else "0") + part[1:]

        bad = [f"{listed_at}.{flipped(a)}.{b}", f"{int(listed_at) - 1}.{a}.{b}", "abc", f"{listed_at}.{a}", f"{token}.00",
               f"x.{a}.{b}", f"{listed_at}.é.{b}", "9" * 40 + f".{a}.{b}"]
        for value in bad:
            await refused(env, "invalid_token", {"since": since, "confirm_token": value})
        await refused(env, "changed", {"since": since, "confirm_token": f"{listed_at}.{a}.{flipped(b)}"})  # not the listed set
        assert state_of(env, pc_id) == "active"
        assert (await listing(env, since, confirm_token=token))["removed"] == 1
    run(go())


def test_a_token_lasts_15_minutes(env, monkeypatch):
    real_time, real_ns = time.time, time.time_ns
    shift = [0.0]
    monkeypatch.setattr(time, "time", lambda: real_time() + shift[0])
    monkeypatch.setattr(time, "time_ns", lambda: real_ns() + int(shift[0] * 1e9))

    async def go():
        pc_id = add_pc(env)
        since = ago(3600)
        first = await listing(env, since)
        shift[0] = 901.0
        await refused(env, "invalid_token", {"since": since, "confirm_token": first["confirm_token"]})
        assert state_of(env, pc_id) == "active"
        shift[0] = 890.0
        assert (await confirm(env, first, since))["removed"] == 1
    run(go())


def test_a_token_does_not_outlive_the_relay_process(env):
    async def go():
        pc_id = add_pc(env)
        since = ago(3600)
        first = await listing(env, since)
        env.relay.bulk_key = secrets.token_bytes(32)  # as after a restart
        await refused(env, "invalid_token", {"since": since, "confirm_token": first["confirm_token"]})
        assert state_of(env, pc_id) == "active"
    run(go())


# ------------------------------------------------------------------ scope

def test_a_gateway_caller_reaches_its_own_pool_and_key_versions_only(env_factory):
    env = pools_env(env_factory)

    async def go():
        store = env.relay.store
        a, b = store.pool_by_agent("a")["pool_id"], store.pool_by_agent("b")["pool_id"]
        a_first = [add_pc(env, pool_id=a), add_pc(env, pool_id=a)]
        b_first = add_pc(env, pool_id=b)
        relay_wide = add_pc(env)
        store.rotate_key(a)
        a_second = add_pc(env, pool_id=a)
        since = ago(3600)

        every = await gok(env, "a", TOOL, {"since": since})
        assert ids(every["sample"]) == {*a_first, a_second} and every["to_remove"] == 3
        assert every["current_key_version"] == 2 and every["on_current_key"] == 1
        one = await gok(env, "a", TOOL, {"since": since, "key_version": 1})
        assert ids(one["sample"]) == set(a_first) and one["on_current_key"] == 0

        token = one["confirm_token"]
        confirmed = {"since": since, "key_version": 1, "confirm_token": token}
        for agent, user in (("b", USER1), ("a", USER2)):
            r = await g(env, agent, TOOL, confirmed, user=user)
            assert r["isError"] and r["text"].startswith("Tool Access Error: invalid_token:"), (agent, user, r["text"])
        await refused(env, "invalid_token", confirmed)  # the bearer operator is another caller
        assert states(env, [*a_first, a_second, b_first, relay_wide]) == {"active"}

        done = await gok(env, "a", TOOL, confirmed)
        assert done["removed"] == 2 and states(env, a_first) == {"revoked"}
        assert states(env, [a_second, b_first, relay_wide]) == {"active"}
        for pc_id in a_first:
            assert store.pc(pc_id)["revoked_key_version"] == store.key_version(a)
    run(go())


def test_a_bearer_operator_reaches_only_pcs_of_the_relay_wide_key(env_factory):
    env = pools_env(env_factory)

    async def go():
        store = env.relay.store
        pooled = add_pc(env, pool_id=store.pool_by_agent("a")["pool_id"])
        closing, _ = store.pool_ensure("z")
        orphan = add_pc(env, pool_id=closing["pool_id"])
        store.pool_set_state("z", "closed", "gone")
        store.pool_orphan_pcs(closing["pool_id"])
        assert store.pc(orphan)["pool_id"] is None and store.pc(orphan)["former_agent_id"] == "z"
        relay_wide = add_pc(env)
        since = ago(3600)
        first = await listing(env, since, include_had_session=True)
        assert first["to_remove"] == 1 and ids(first["sample"]) == {relay_wide}
        assert first["skipped"] == {"live_session": 0, "had_session": 0}
        assert first["current_key_version"] == store.key_version()
        assert (await confirm(env, first, since, include_had_session=True))["removed"] == 1
        assert state_of(env, relay_wide) == "revoked" and states(env, [pooled, orphan]) == {"active"}
    run(go())


# ------------------------------------------------------------------ the record and the background work

def test_every_id_is_in_one_audit_line_and_only_existing_journals_get_a_line(env, caplog):
    async def go():
        base = time.time() - 1000
        listed = []
        for i in range(250):
            pc_id = add_pc(env)
            set_created(env, pc_id, base + i)
            listed.append(pc_id)
        journaled = [listed[0], listed[57], listed[149], listed[249]]
        for pc_id in journaled:
            give_journal(env, pc_id)
        files = journal_files(env)
        assert len(files) == len(journaled)
        since = ago(3600)
        first = await listing(env, since)
        assert first["to_remove"] == 250 and len(first["sample"]) == 40
        with caplog.at_level(logging.INFO, logger="support.audit"):
            done = await confirm(env, first, since)
        assert done["removed"] == 250

        lines = audits(caplog, "pc_remove_bulk")  # written before the answer
        assert len(lines) == 3
        assert {ln["parts"] for ln in lines} == {3} and len({ln["part"] for ln in lines}) == 3
        for ln in lines:
            assert ln["user"] == OP_ALICE and "agent_id" not in ln, ln
            assert ln["batch"] == done["batch"] and ln["removed"] == 250 and len(ln["pc_ids"]) <= 100
            assert ln["since"] and ln["key_version"] is None and ln["include_had_session"] is False
        logged = [i for ln in lines for i in ln["pc_ids"]]
        assert len(logged) == 250 and set(logged) == set(listed)
        assert states(env, listed) == {"revoked"}

        await settled(env)
        assert journal_files(env) == files  # no journal was made for a PC that had none
        for pc_id in journaled:
            rows = [row for row in journal_of(env, pc_id) if row[3] == "PC_REMOVE"]
            assert len(rows) == 1, rows
            assert rows[0][1] == "-" and f"pc_id={pc_id}" in rows[0][4] and f"batch={done['batch']}" in rows[0][4], rows
    run(go())


def test_the_audit_line_of_a_gateway_caller_names_the_agent(env_factory, caplog):
    env = pools_env(env_factory)

    async def go():
        pc_id = add_pc(env, pool_id=env.relay.store.pool_by_agent("a")["pool_id"])
        since = ago(3600)
        first = await gok(env, "a", TOOL, {"since": since, "key_version": 1, "include_had_session": True})
        with caplog.at_level(logging.INFO, logger="support.audit"):
            done = await gok(env, "a", TOOL, {"since": since, "key_version": 1, "include_had_session": True,
                                              "confirm_token": first["confirm_token"]})
        lines = audits(caplog, "pc_remove_bulk")
        assert len(lines) == 1
        ln = lines[0]
        assert (ln["user"], ln["agent_id"], ln["batch"], ln["removed"], ln["pc_ids"]) == (USER1, "a", done["batch"], 1, [pc_id])
        assert ln["key_version"] == 1 and ln["include_had_session"] is True and ln["part"] >= 0 and ln["parts"] == 1
    run(go())


def test_connected_pcs_are_disconnected_as_revoked(env_factory):
    env = env_factory(settings={**SETTINGS, "watchdog_s": 60.0})  # only the removal itself closes the tunnels

    async def go():
        pcs = [await new_daemon(env) for _ in range(3)]
        for d, _ in pcs:
            await d.connect()
        offline = add_pc(env)
        since = ago(3600)
        first = await listing(env, since)
        assert {r["pc_id"]: r["online"] for r in first["sample"]} == {**{i: True for _, i in pcs}, offline: False}
        assert not [i for d, i in pcs if d.closed.is_set()]
        done = await confirm(env, first, since)
        assert done["removed"] == 4 and done["was_online"] == 3
        for d, _ in pcs:
            await asyncio.wait_for(d.closed.wait(), 20)
            assert d.close_code == 4403 and {"t": "reject", "reason": "revoked"} in d.received
        await until(lambda: env.relay.registry.all() == [])
        for d, _ in pcs:
            await d.close()
    run(go())


def test_a_pc_that_takes_nothing_does_not_delay_the_answer(env_factory, monkeypatch):
    monkeypatch.setattr(tunnel_mod, "PUSH_OFF_ABORT_S", 60.0)  # nothing rescues a call that waits for this PC
    env = env_factory(settings={**SETTINGS, "heartbeat_s": 30.0, "dead_after_s": 90.0, "watchdog_s": 60.0})
    hung, release = threading.Event(), threading.Event()

    async def never_sent(data):
        hung.set()
        while not release.is_set():
            await asyncio.sleep(0.02)

    async def go():
        stuck, stuck_id = await new_daemon(env)
        other, other_id = await new_daemon(env)
        for d in (stuck, other):
            await d.connect()
        since = ago(3600)
        first = await listing(env, since)
        env.relay.registry.get(stuck_id).ws.send_text = never_sent
        try:
            r = await env.tool(TOOL, {"since": since, "confirm_token": first["confirm_token"]}, timeout=20)
            assert not r["isError"], r["text"]
            assert r["data"]["removed"] == 2 and r["data"]["was_online"] == 2
            await until(hung.is_set)
            await asyncio.wait_for(other.closed.wait(), 20)
            assert other.close_code == 4403
            assert not stuck.closed.is_set()
            assert states(env, [stuck_id, other_id]) == {"revoked"}
        finally:
            release.set()
        await other.close()
        await stuck.close()
    run(go())


def test_open_requests_of_the_removed_pcs_are_closed(env_factory):
    env = env_factory(settings=SETTINGS)

    async def go():
        online, online_id = await rdaemon(env)
        away, away_id = await rdaemon(env)
        kept, kept_id = await rdaemon(env)
        requests = {}
        for d, pc_id in ((online, online_id), (away, away_id), (kept, kept_id)):
            requests[pc_id] = (await msg(d))["request_id"]
        await away.close()
        await until(lambda: env.relay.registry.get(away_id) is None)
        past_session(env, kept_id)
        since = ago(3600)
        first = await listing(env, since)
        assert ids(first["sample"]) == {online_id, away_id}
        assert (await confirm(env, first, since))["removed"] == 2

        row = env.relay.requests.store.get
        await until(lambda: all(row(requests[i])["state"] == "closed" for i in (online_id, away_id)))
        for pc_id in (online_id, away_id):
            assert row(requests[pc_id])["close_reason"] == "pc_removed"
            ev = events_of(env, pc_id)
            assert ev.count("PC_REMOVE") == 1 and ev.index("PC_REMOVE") < ev.index("REQUEST_CLOSE"), ev
        assert row(requests[kept_id])["state"] == "open" and state_of(env, kept_id) == "active"
        assert "PC_REMOVE" not in events_of(env, kept_id)
        await online.close()
        await kept.close()
    run(go())


def test_a_journal_that_cannot_be_written_stops_nothing(env_factory, monkeypatch, caplog):
    env = env_factory(settings={**SETTINGS, "watchdog_s": 60.0})  # only the removal itself closes the tunnels

    async def go():
        d, online_id = await rdaemon(env)
        rid = (await msg(d))["request_id"]
        offline = add_pc(env)
        give_journal(env, offline)
        real = env.relay.journal.append

        def boom(*args, **kwargs):
            if args[4] == "PC_REMOVE":
                raise JournalError("disk full")
            return real(*args, **kwargs)
        monkeypatch.setattr(env.relay.journal, "append", boom)
        since = ago(3600)
        first = await listing(env, since)
        with caplog.at_level(logging.INFO, logger="support.audit"):
            assert (await confirm(env, first, since))["removed"] == 2
            await asyncio.wait_for(d.closed.wait(), 20)
            await until(lambda: env.relay.requests.store.get(rid)["state"] == "closed")
            await until(lambda: len(audits(caplog, "pc_remove_journal_failed")) == 2)
        assert d.close_code == 4403
        assert {ln["pc_id"] for ln in audits(caplog, "pc_remove_journal_failed")} == {online_id, offline}
        assert states(env, [online_id, offline]) == {"revoked"}
        await d.close()
    run(go())


def test_a_failure_for_one_pc_does_not_stop_the_others(env, monkeypatch):
    async def go():
        listed = [add_pc(env) for _ in range(30)]
        for pc_id in listed:
            give_journal(env, pc_id)
        broken = listed[7]
        real = env.relay.journal.append

        def boom(*args, **kwargs):
            if args[4] == "PC_REMOVE" and args[1] == broken:
                raise RuntimeError("unexpected")
            return real(*args, **kwargs)
        monkeypatch.setattr(env.relay.journal, "append", boom)
        since = ago(3600)
        first = await listing(env, since)
        assert (await confirm(env, first, since))["removed"] == 30
        await settled(env)
        assert states(env, listed) == {"revoked"}
        for pc_id in listed:
            assert events_of(env, pc_id).count("PC_REMOVE") == (0 if pc_id == broken else 1), pc_id
    run(go())


# ------------------------------------------------------------------ all or nothing

@pytest.mark.parametrize("action,code", [("RAISE(ABORT, 'no')", "store_failed"), ("RAISE(IGNORE)", "changed")])
def test_a_transaction_that_cannot_remove_every_pc_removes_none(env, caplog, action, code):
    async def go():
        listed = [add_pc(env, age=age) for age in (300, 200, 100)]
        give_journal(env, listed[0])
        since = ago(3600)
        first = await listing(env, since)
        # the store fails, or changes one row less than listed, at the middle one of the three
        sql(env, f"CREATE TRIGGER one_row BEFORE UPDATE ON pcs WHEN NEW.state='revoked' AND NEW.pc_id='{listed[1]}' BEGIN SELECT {action}; END")
        with caplog.at_level(logging.INFO, logger="support.audit"):
            await refused(env, code, {"since": since, "confirm_token": first["confirm_token"]})
        await settled(env)
        assert states(env, listed) == {"active"}
        assert audits(caplog, "pc_remove_bulk") == []
        assert "PC_REMOVE" not in events_of(env, listed[0])
        sql(env, "DROP TRIGGER one_row")
        assert (await confirm(env, first, since))["removed"] == 3  # no transaction was left open
        assert states(env, listed) == {"revoked"}
    run(go())


# ------------------------------------------------------------------ after the removal

def test_the_current_key_is_reported_and_removed_pcs_need_a_rotation(env):
    async def go():
        store = env.relay.store
        pubkey = pub_b64(new_key())
        returning = add_pc(env, machine_id="comes-back", pubkey=pubkey)
        other = add_pc(env)
        used = add_pc(env)
        past_session(env, used)
        since = ago(3600)

        def again() -> tuple[str, str | None]:
            return store.enroll(machine_id="comes-back", hostname="WIN-BULK", os_info={}, pubkey=pubkey, version="261101-test", ip="127.0.0.1")

        first = await listing(env, since)
        assert first["current_key_version"] == 1 and first["on_current_key"] == 2  # the skipped PC is not counted
        assert "rotate_key" in first["note"], first["note"]
        assert (await confirm(env, first, since))["removed"] == 2
        assert again() == (returning, "revoked")
        empty = await listing(env, since)
        assert empty["to_remove"] == 0 and empty["on_current_key"] == 0 and not empty.get("note")

        store.rotate_key()
        assert state_of(env, returning) == "revoked"
        assert again() == (returning, None)
        back = await listing(env, since)
        assert back["to_remove"] == 1 and ids(back["sample"]) == {returning}
        assert back["current_key_version"] == 2 and back["on_current_key"] == 1 and "rotate_key" in back["note"]
        assert state_of(env, other) == "revoked"

        store.rotate_key()
        rotated = await listing(env, since)
        assert rotated["current_key_version"] == 3 and rotated["on_current_key"] == 0 and not rotated.get("note")
    run(go())


# ------------------------------------------------------------------ the store

@pytest.fixture()
def store(tmp_path):
    s = Store(tmp_path / "s.sqlite3")
    yield s
    s.close()


def row_of(s: Store, machine_id: str, at: float, pool_id: str | None = None) -> str:
    pc_id, err = s.enroll(machine_id=machine_id, hostname="H", os_info={}, pubkey="A" * 43 + "=", version="1", ip="1.1.1.1", pool_id=pool_id)
    assert err is None, err
    with s._lock:
        s._db.execute("UPDATE pcs SET created_at=? WHERE pc_id=?", (at, pc_id))
    return pc_id


def test_removal_rows_are_the_active_installed_pcs_of_one_scope(store):
    pool, _ = store.pool_ensure("a")
    early, middle, late = row_of(store, "M1", 100.0), row_of(store, "M2", 200.0), row_of(store, "M3", 300.0)
    in_pool = row_of(store, "P1", 200.0, pool["pool_id"])
    removed = row_of(store, "R1", 200.0)
    store.revoke(removed)
    quick_id = store.enroll_quick(ticket_hash="f" * 64, hostname="H", os_info={}, pubkey="A" * 43 + "=", version="1", ip="1.1.1.1")
    with store._lock:
        store._db.execute("UPDATE pcs SET created_at=200.0 WHERE pc_id=?", (quick_id,))
        store._db.execute("UPDATE pcs SET key_version=NULL WHERE pc_id=?", (early,))
    store.session_insert({"session_id": "s_1", "pc_id": middle, "operator_id": "o", "operator_name": "O", "mode": "ask", "kind": "manual",
                          "purpose": "p", "state": "ended", "created_at": 250.0})

    rows = store.removal_rows(None, 100.0, 300.0)  # both bounds included
    assert [r["pc_id"] for r in rows] == [late, middle, early]
    assert [bool(r["had_session"]) for r in rows] == [False, True, False]
    assert [r["key_version"] for r in rows] == [1, 1, None]
    assert [r["created_at"] for r in rows] == [300.0, 200.0, 100.0] and all(r["name"] for r in rows)
    assert [r["pc_id"] for r in store.removal_rows(None, 101.0, 299.0)] == [middle]
    assert [r["pc_id"] for r in store.removal_rows(None, 100.0, 300.0, key_version=1)] == [late, middle]
    assert [r["pc_id"] for r in store.removal_rows(pool["pool_id"], 100.0, 300.0)] == [in_pool]


def test_revoke_many_changes_every_row_or_none(store):
    pool, _ = store.pool_ensure("a")
    one, two = row_of(store, "M1", 100.0), row_of(store, "M2", 200.0)
    foreign = row_of(store, "P1", 200.0, pool["pool_id"])
    gone = row_of(store, "R1", 200.0)
    store.revoke(gone)
    for wrong in (foreign, gone, "pc_nope"):
        with pytest.raises(Exception):
            store.revoke_many([one, two, wrong], None)
        assert [store.pc(i)["state"] for i in (one, two, foreign)] == ["active"] * 3, wrong
    store.rotate_key()
    store.revoke_many([one, two], None)
    for pc_id in (one, two):
        assert (store.pc(pc_id)["state"], store.pc(pc_id)["revoked_key_version"]) == ("revoked", 2)
    store.revoke_many([foreign], pool["pool_id"])
    assert (store.pc(foreign)["state"], store.pc(foreign)["revoked_key_version"]) == ("revoked", 1)
