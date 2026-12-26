# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Fixes to the webhook redelivery:

A. a user message accepted in bot mode (`bot_accepted=1`) is ALWAYS sent, also after its request closed (no hold rule);
B. a row left `sending` by a double store failure is recovered by the RUNNING worker (`retrying`, same delivery id), never confused with an
   attempt in flight, no hot loop while the store stays broken;
C. heads of different requests are delivered concurrently (`BOT_MAX_CONCURRENT`, one per request, `BOT_FIRST_RESERVED` slots for first
   attempts), a clean shutdown cancels the tasks and the `sending` rows are recovered at restart;
D. parked bot-mode messages (closed requests included) are queued again when bot mode returns (responsible_add after empty, relay start with
   the webhook restored); agents-mode hold messages of closed requests stay `hold`; counts do not hide the parked ones;
E. the echo's `bot_meta` (conversation_id, reopened, the close intent) is written in the reply's transaction.
The relay runs in its own thread and loop (as in test_webhook_redelivery.py), so a gate the relay's loop waits on is a `threading.Event`."""
from __future__ import annotations

import asyncio
import sqlite3
import threading
import time

import pytest

from conftest import run
from it_support import support_bot
from it_support.notify import Notifier
from it_support.state import Store
from test_jobs import until
from test_requests import ok, rdaemon
from test_support_bot_topics import BOT_TOKEN, COMPANY, HOOK_URL, NAME, UID, add_resp, cmsg, cvid, sid_n
from test_webhook_redelivery import Rx, _restart, audits, is_parked, park, reply, row, settle, states, store, text_of  # noqa: F401
from test_webhook_redelivery import renv  # noqa: F401  (fixture)


class Hang:
    """Replaces `Notifier.attempt`: an event waits for `gate` when `when(event fields)` is true (or its message_id is in `hanging`); every call is
    recorded (concurrency included). Install it BEFORE the message is sent: the worker attempts at once."""

    def __init__(self, env, result: str = "ok", when=None) -> None:
        self.when = when or (lambda fields: False)
        self.hanging: set[str] = set()
        self.gate = threading.Event()
        self.calls: list[tuple[str, str]] = []  # (message_id, delivery_id)
        self.now = 0
        self.max = 0
        self.result = result
        real = env.relay.notifier.attempt

        async def fake(event, delivery_id, n=1):
            mid = event.fields["message_id"]
            self.calls.append((mid, delivery_id))
            self.now += 1
            self.max = max(self.max, self.now)
            try:
                while (mid in self.hanging or self.when(event.fields)) and not self.gate.is_set():
                    await asyncio.sleep(0.01)
                return self.result
            finally:
                self.now -= 1
        self.real = real
        env.relay.notifier.attempt = fake

    def of(self, message_id: str) -> list[str]:
        return [d for m, d in self.calls if m == message_id]


# ------------------------------------------------------------------ A

def test_closing_never_moves_a_queued_bot_mode_message_to_hold_and_the_helpers_are_gone():
    assert not hasattr(support_bot.BotLink, "_WAITED_BEHIND_RETRY")
    from it_support.requests import RequestStore
    assert not hasattr(RequestStore, "waited_behind_retry") and not hasattr(RequestStore, "queued_closed_to_hold")


def test_bot_accepted_marks_only_messages_accepted_in_bot_mode(renv):
    env, rx = renv, renv.rx

    async def go():
        d, _ = await rdaemon(env)
        a = await cmsg(d, "agents mode")  # no responsible operator: hold
        rid = a["request_id"]
        assert states(env, rid) == ["hold"] and row(env, rid, 1)["bot_accepted"] is None
        await add_resp(env)  # first assignment: flushed, so it is accepted in bot mode from then on
        await until(lambda: states(env, rid) == ["sent"])
        assert row(env, rid, 1)["bot_accepted"] == 1 and row(env, rid, 1)["bot_backlog"] == 1
        await cmsg(d, "bot mode")
        await until(lambda: states(env, rid) == ["sent", "sent"])
        assert row(env, rid, 2)["bot_accepted"] == 1
        await d.close()
    run(go())


# ------------------------------------------------------------------ B

def test_a_row_left_sending_with_no_attempt_in_flight_is_recovered_by_the_running_worker(renv, monkeypatch):
    env, rx = renv, renv.rx
    monkeypatch.setattr(support_bot, "BOT_STALE_RETRY_S", 0.2)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["sent"])
        await cmsg(d, "m2")
        await until(lambda: states(env, rid) == ["sent", "sent"])
        before = len(rx.calls)
        first = time.time() - 5
        # the state a double store failure leaves: the attempt returned, `sending` is all the store knows
        assert store(env).update_delivery(rid, 2, "sending", time.time(), bot_delivery_id="dlv-stuck", bot_first_at=first, bot_attempts=1)
        env.relay.requests.bot.kick()
        await until(lambda: states(env, rid) == ["sent", "sent"] and len(rx.calls) == before + 1)
        c = rx.calls[-1]
        assert c["body"]["message_id"] == f"{rid}/2" and c["body"]["delivery_id"] == "dlv-stuck"
        assert row(env, rid, 2)["bot_first_at"] == first  # the 24 h horizon counts from the first attempt
        await d.close()
    run(go())


def test_a_stuck_sending_row_past_the_horizon_is_failed_not_resent(renv, monkeypatch):
    env, rx = renv, renv.rx
    monkeypatch.setattr(support_bot, "BOT_STALE_RETRY_S", 0.1)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["sent"])
        before = len(rx.calls)
        assert store(env).update_delivery(rid, 1, "sending", time.time(), bot_delivery_id="dlv-old", bot_first_at=time.time() - 25 * 3600, bot_attempts=9)
        env.relay.requests.bot.kick()
        await until(lambda: states(env, rid) == ["failed"])
        assert len(rx.calls) == before
        await d.close()
    run(go())


def test_an_attempt_really_in_flight_is_not_recovered_as_stale(renv, monkeypatch):
    env, rx = renv, renv.rx
    monkeypatch.setattr(support_bot, "BOT_STALE_RETRY_S", 0.05)
    h = Hang(env, when=lambda f: True)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["sending"])
        did = row(env, rid, 1)["bot_delivery_id"]
        await settle(0.6)  # many worker turns and ten times the stale delay
        assert states(env, rid) == ["sending"] and h.of(f"{rid}/1") == [did] and row(env, rid, 1)["bot_delivery_id"] == did
        h.gate.set()
        await until(lambda: states(env, rid) == ["sent"])
        assert h.of(f"{rid}/1") == [did]
        await d.close()
    run(go())


def test_double_store_failure_is_recovered_without_a_hot_loop(renv, monkeypatch):
    env, rx = renv, renv.rx
    monkeypatch.setattr(support_bot, "BOT_STALE_RETRY_S", 0.3)
    st = store(env)
    real = st.update_delivery
    broken = {"on": False, "writes": 0}

    def flaky(rid, mid, state, now, **kw):
        if broken["on"] and state in ("sent", "retrying", "failed"):
            broken["writes"] += 1
            raise sqlite3.OperationalError("disk I/O error")
        return real(rid, mid, state, now, **kw)
    monkeypatch.setattr(st, "update_delivery", flaky)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        broken["on"] = True
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: len(rx.calls) >= 1)
        await settle(0.5)
        assert states(env, rid) == ["sending"]  # the store refused both the result and the fallback
        did = row(env, rid, 1)["bot_delivery_id"]
        n_calls, n_writes = len(rx.calls), broken["writes"]
        await settle(1.0)  # the store stays broken
        # at most one write try per worker turn (5 s) and per stale delay (0.3 s): no spinning, and no new attempt before the row is recovered
        assert broken["writes"] - n_writes <= 12 and len(rx.calls) - n_calls <= 4
        broken["on"] = False
        await until(lambda: states(env, rid) == ["sent"])
        assert {c["body"]["delivery_id"] for c in rx.of(f"{rid}/1")} == {did}
        await d.close()
    run(go())


# ------------------------------------------------------------------ C

def test_a_hanging_receiver_for_some_requests_does_not_delay_the_others(renv, monkeypatch):
    env, rx = renv, renv.rx
    monkeypatch.setattr(support_bot, "BOT_MAX_CONCURRENT", 4)
    monkeypatch.setattr(support_bot, "BOT_FIRST_RESERVED", 1)
    h = Hang(env, when=lambda f: f["message_text"].startswith("hang"))

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        rids = []
        for i in range(1, 4):  # three requests of three Windows users hang ...
            a = await cmsg(d, f"hang {i}", sid=sid_n(i))
            rids.append(a["request_id"])
        await until(lambda: len(h.calls) == 3)
        b = await cmsg(d, "free", sid=sid_n(9))  # ... and the fourth is delivered under the bound
        await until(lambda: states(env, b["request_id"]) == ["sent"])
        assert all(states(env, r) == ["sending"] for r in rids) and h.max == 4
        # one in flight per request: a second message of a hanging request waits behind the first
        await cmsg(d, "behind", sid=sid_n(1))
        await settle(0.3)
        assert h.of(f"{rids[0]}/2") == [] and states(env, rids[0]) == ["sending", "queued"]
        h.gate.set()
        await until(lambda: all(states(env, r)[0] == "sent" for r in rids) and states(env, rids[0]) == ["sent", "sent"])
        await d.close()
    run(go())


def test_the_number_of_attempts_in_flight_is_bounded(renv, monkeypatch):
    env, rx = renv, renv.rx
    monkeypatch.setattr(support_bot, "BOT_MAX_CONCURRENT", 2)
    monkeypatch.setattr(support_bot, "BOT_FIRST_RESERVED", 1)
    h = Hang(env, when=lambda f: True)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        rids = []
        for i in range(1, 5):
            a = await cmsg(d, f"m{i}", sid=sid_n(i))
            rids.append(a["request_id"])
        await until(lambda: len(h.calls) == 2)
        await settle(0.3)
        assert len(h.calls) == 2 and h.max == 2
        h.gate.set()
        await until(lambda: all(states(env, r) == ["sent"] for r in rids))
        assert h.max == 2
        await d.close()
    run(go())


def test_hanging_retries_cannot_starve_first_attempts(renv, monkeypatch):
    env, rx = renv, renv.rx
    monkeypatch.setattr(support_bot, "BOT_MAX_CONCURRENT", 3)
    monkeypatch.setattr(support_bot, "BOT_FIRST_RESERVED", 1)  # retries may use 2 slots
    h = Hang(env)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        rids = []
        for i in range(1, 4):  # three requests with a message that is `retrying` and due now
            a = await cmsg(d, f"r{i}", sid=sid_n(i))
            rids.append(a["request_id"])
        await until(lambda: all(states(env, r) == ["sent"] for r in rids))
        now = time.time()
        h.calls.clear()
        h.max = 0
        h.when = lambda f: f["message_text"] != "fresh"
        for r in rids:
            assert store(env).update_delivery(r, 1, "retrying", now, bot_delivery_id=f"dlv-{r}", bot_first_at=now - 5, bot_attempts=3, bot_next_at=now)
        env.relay.requests.bot.kick()
        await until(lambda: len(h.calls) == 2)
        await settle(0.3)
        assert len(h.calls) == 2  # the third retry has no slot: the last one is for first attempts
        b = await cmsg(d, "fresh", sid=sid_n(9))
        await until(lambda: states(env, b["request_id"]) == ["sent"])
        assert h.max == 3
        h.gate.set()
        await until(lambda: all(states(env, r) == ["sent"] for r in rids))
        await d.close()
    run(go())


def test_clean_shutdown_cancels_the_attempt_tasks_and_a_sending_row_is_recovered_at_restart(env_factory, tmp_path):
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)
    h = Hang(env1, when=lambda f: True)

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        rids = []
        for i in range(1, 3):
            a = await cmsg(d, f"m{i}", sid=sid_n(i))
            rids.append(a["request_id"])
        await until(lambda: len(h.calls) == 2 and all(states(env1, r) == ["sending"] for r in rids))
        ids = {r: row(env1, r, 1)["bot_delivery_id"] for r in rids}
        await d.close()
        return rids, ids

    rids, ids = run(first())
    env1.stop()
    assert env1.relay.requests.bot._active == {} and h.now == 0  # every attempt task was cancelled
    db = sqlite3.connect(env1.settings.data_dir / "support.sqlite3")
    assert [r[0] for r in db.execute("SELECT bot_state FROM support_request_messages ORDER BY request_id")] == ["sending", "sending"]
    db.close()
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        run(until(lambda: all(states(env2, r) == ["sent"] for r in rids), timeout=8))
        assert {c["body"]["message_id"]: c["body"]["delivery_id"] for c in env2.rx.calls} == {f"{r}/1": ids[r] for r in rids}
    finally:
        env2.stop()


# ------------------------------------------------------------------ D

async def _closed_request_with_message_accepted_in_bot_mode(env, d, sid, text="late"):
    """A request that is closed, with a user message stored in bot mode after its first (sent) one; returns request_id (the new message is id 2)."""
    a = await cmsg(d, "first", sid=sid)
    rid = a["request_id"]
    await until(lambda: states(env, rid) == ["sent"])
    await ok(env, "support_request_close", {"request_id": rid})
    st, req = store(env), store(env).get(rid)
    st.add_user_message(request_id=rid, opened=False, pc_id=req["pc_id"], pc_name=req["pc_name"], sid=req["user_sid"], login=req["windows_login"],
                        full_name=req["full_name"], company=req["company"], text=text, cmid=f"c-{text}", now=time.time(),
                        ack={"t": "request_ack", "cmid": f"c-{text}", "ok": True, "request_id": rid, "msg_id": 0, "at": "x", "opened": False, "state": "closed"},
                        bot_enabled=True)
    env.relay.requests.bot.kick()  # the row was stored behind the worker's back (the daemon refuses a message to a closed request)
    return rid


def test_responsible_add_after_empty_queues_every_parked_bot_mode_message_closed_requests_included(renv, monkeypatch):
    from test_support_bot_topics import UID
    env, rx = renv, renv.rx
    gate = {"open": False}
    rx.rule = lambda b: 500 if b["message_id"].endswith("/2") and not gate["open"] else 200
    park(monkeypatch)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        # a closed request whose second message was accepted in bot mode and waits for a receiver that answers 500
        rb = await _closed_request_with_message_accepted_in_bot_mode(env, d, sid_n(2), "bot-late")
        await until(lambda: states(env, rb)[1] in ("retrying", "sending"))
        await ok(env, "support_responsible_remove", {"user_id": UID})  # bot mode ends: the waiting message is parked
        await until(lambda: states(env, rb) == ["sent", "hold"])
        assert row(env, rb, 2)["bot_accepted"] == 1
        # agents mode: a message of a request that is closed afterwards stays hold for good
        c = await cmsg(d, "agents-mode message", sid=sid_n(3))
        rc = c["request_id"]
        assert states(env, rc) == ["hold"] and row(env, rc, 1)["bot_accepted"] is None
        await ok(env, "support_request_close", {"request_id": rc})
        lst = await ok(env, "support_responsibles_list", {})
        assert lst["held"] == 1, lst  # rb/2 (bot-accepted, closed request) is counted; rc/1 (agents mode, closed request) is inert
        gate["open"] = True
        rx.calls.clear()
        res = await add_resp(env)
        assert res["backlog"] == 1
        await until(lambda: states(env, rb) == ["sent", "sent"])
        got = [c["body"] for c in rx.calls if c["status"] == 200]
        assert [(g["message_id"], g["backlog"]) for g in got] == [(f"{rb}/2", True)]
        await settle(0.3)
        assert states(env, rc) == ["hold"] and rx.of(f"{rc}/1") == []
        await d.close()
    run(go())


def test_relay_start_with_the_webhook_url_restored_requeues_parked_messages_in_order(env_factory, tmp_path, monkeypatch):
    """The relay ran in bot mode and went down with a bot-mode message of a CLOSED request waiting (retrying); it was started without the
    webhook (agents mode: the message is parked, `hold`, the agents are told); started again with the webhook the parked messages come back:
    the closed request's bot-accepted one and the `hold` ones of OPEN requests, in msg id order, `backlog: true`."""
    from conftest import Env
    park(monkeypatch)
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)
    env1.rx.rule = lambda b: 200 if b["message_id"].endswith("/1") else 500

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        ra = await _closed_request_with_message_accepted_in_bot_mode(env1, d, sid_n(1), "closed-late")
        await until(lambda: states(env1, ra)[1] in ("retrying", "sending"))
        b = await cmsg(d, "open one", sid=sid_n(2))  # open request with two bot-mode messages
        rb = b["request_id"]
        await until(lambda: states(env1, rb) == ["sent"])
        await cmsg(d, "open two", sid=sid_n(2))
        await d.close()
        return ra, rb

    ra, rb = run(first())
    env1.stop()
    # started WITHOUT the webhook: agents mode
    env2 = Env(tmp_path / "agents", settings={"bot_token": BOT_TOKEN, "data_dir": env1.settings.data_dir, "storage_dir": env1.settings.storage_dir})
    (tmp_path / "agents").mkdir(exist_ok=True)
    env2.tokens = dict(env1.tokens)
    env2.relay.notifier = Notifier("", "")  # no webhook URL
    env2.start()
    try:
        run(until(lambda: states(env2, ra)[1] == "hold" and states(env2, rb)[1] == "hold"))
        assert row(env2, ra, 2)["bot_accepted"] == 1
    finally:
        env2.stop()
    # started again WITH the webhook
    env3 = _restart(env1, tmp_path, "bot-again")
    env3.rx.rule = lambda b: 200
    env3.start()
    try:
        run(until(lambda: states(env3, ra) == ["sent", "sent"] and states(env3, rb) == ["sent", "sent"], timeout=8))
        got = [c["body"] for c in env3.rx.calls]
        assert sorted(g["message_id"] for g in got) == sorted([f"{ra}/2", f"{rb}/2"]) and all(g["backlog"] is True for g in got)
    finally:
        env3.stop()


def test_relay_start_in_bot_mode_flushes_hold_messages_of_open_requests(env_factory, tmp_path):
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env1, rid) == ["sent"])
        await cmsg(d, "m2")
        await until(lambda: states(env1, rid) == ["sent", "sent"])
        # a message that stayed `hold` (a webhook that was not configured when it was written) in an open request
        assert store(env1).set_bot_state(rid, 2, "hold", time.time())
        await d.close()
        return rid

    rid = run(first())
    env1.stop()
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        run(until(lambda: states(env2, rid) == ["sent", "hold"] or states(env2, rid) == ["sent", "sent"], timeout=8))
        run(until(lambda: states(env2, rid) == ["sent", "sent"], timeout=8))
        got = [c["body"] for c in env2.rx.calls]
        assert [(g["message_id"], g["backlog"]) for g in got] == [(f"{rid}/2", True)]
    finally:
        env2.stop()


def test_counts_include_the_parked_bot_mode_messages_of_closed_requests(renv):
    env = renv
    st = store(env)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        ra = await _closed_request_with_message_accepted_in_bot_mode(env, d, sid_n(1))
        await until(lambda: states(env, ra) == ["sent", "sent"])
        now = time.time()
        st.update_delivery(ra, 2, "hold", now)
        assert st.bot_count("hold") == 1  # bot_accepted: counted although the request is closed
        db_row = row(env, ra, 2)
        assert db_row["bot_accepted"] == 1
        st._db.execute("UPDATE support_request_messages SET bot_accepted=NULL WHERE request_id=? AND id=2", (ra,))
        assert st.bot_count("hold") == 0  # agents mode on a closed request: inert
        await d.close()
    run(go())


def test_agents_are_told_of_parked_messages_of_closed_requests(renv, monkeypatch):
    env = renv
    st = store(env)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        ra = await _closed_request_with_message_accepted_in_bot_mode(env, d, sid_n(1))
        await until(lambda: states(env, ra) == ["sent", "sent"])
        await env.stop_bot_worker()
        now = time.time()
        st.update_delivery(ra, 2, "queued", now)
        rows, dropped = st.pending_to_hold(now)
        assert [(r["request_id"], r["id"]) for r in rows] == [(ra, 2)] and dropped == 0
        await d.close()
    run(go())


# ------------------------------------------------------------------ D / migration

def test_migration_adds_bot_accepted_and_backfills_old_rows_sensibly(tmp_path):
    path = tmp_path / "support.sqlite3"
    Store(path).close()
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE support_request_messages DROP COLUMN bot_accepted")
    db.execute("INSERT INTO support_requests(request_id,pc_id,pc_name,user_sid,windows_login,full_name,state,created_at,updated_at,last_msg_id,last_from,company,conversation_id) "
               "VALUES('rq_aaaaaaaaaaaaaaaaaaaa','pc_x','WIN','S-1','D\\u','N','closed',1000,1000,7,'user','Acme','cv_x')")
    rows = [(1, "sent", None, 0), (2, "failed", None, 0), (3, "queued", None, 0), (4, "queued", None, 1), (5, "hold", None, None), (6, "hold", "dlv-parked", None),
            (7, None, None, None)]
    for i, state, delivery, backlog in rows:
        db.execute("INSERT INTO support_request_messages(request_id,id,sender,text,at,full_name,cmid,company,bot_state,bot_at,bot_delivery_id,bot_backlog) "
                   "VALUES('rq_aaaaaaaaaaaaaaaaaaaa',?,'user','hi',1000,'N',?,'Acme',?,1000,?,?)", (i, f"c{i}", state, delivery, backlog))
    db.commit()
    db.close()
    Store(path).close()
    db = sqlite3.connect(path)
    got = {r[0]: r[1] for r in db.execute("SELECT id, bot_accepted FROM support_request_messages")}
    db.close()
    # attempted/queued/sent/failed in bot mode, and queued by the first-assignment flush (backlog): accepted; plain old `hold` or no state: not
    assert got == {1: 1, 2: 1, 3: 1, 4: 1, 5: None, 6: 1, 7: None}
    Store(path).close()  # a second open does not run the backfill again
    db = sqlite3.connect(path)
    assert {r[0]: r[1] for r in db.execute("SELECT id, bot_accepted FROM support_request_messages")} == got
    db.close()


def test_interrupted_upgrade_does_not_skip_the_bot_accepted_backfill(tmp_path, monkeypatch):
    """The ALTER and the backfill are one transaction: a backfill that fails on the first start rolls the column back, so the next start
    adds it and backfills (an old `retrying` message of a closed request is then still accepted in bot mode)."""
    from it_support import state as state_mod
    path = tmp_path / "support.sqlite3"
    Store(path).close()
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE support_request_messages DROP COLUMN bot_accepted")
    db.execute("INSERT INTO support_requests(request_id,pc_id,pc_name,user_sid,windows_login,full_name,state,created_at,updated_at,last_msg_id,last_from,company,conversation_id) "
               "VALUES('rq_aaaaaaaaaaaaaaaaaaaa','pc_x','WIN','S-1','D\\u','N','closed',1000,1000,1,'user','Acme','cv_x')")
    db.execute("INSERT INTO support_request_messages(request_id,id,sender,text,at,full_name,cmid,company,bot_state,bot_at,bot_delivery_id,bot_backlog) "
               "VALUES('rq_aaaaaaaaaaaaaaaaaaaa',1,'user','hi',1000,'N','c1','Acme','retrying',1000,'dlv-1',0)")
    db.commit()
    db.close()
    monkeypatch.setattr(state_mod, "_BACKFILL_BOT_ACCEPTED", "UPDATE no_such_table SET x=1")
    with pytest.raises(sqlite3.OperationalError):
        Store(path)
    db = sqlite3.connect(path)
    assert "bot_accepted" not in {r[1] for r in db.execute("PRAGMA table_info(support_request_messages)")}  # rolled back with the ALTER
    db.close()
    monkeypatch.undo()
    Store(path).close()
    db = sqlite3.connect(path)
    assert db.execute("SELECT bot_accepted FROM support_request_messages WHERE id=1").fetchone()[0] == 1
    db.close()


# ------------------------------------------------------------------ E

def test_the_echo_meta_is_written_in_the_reply_transaction(renv, monkeypatch):
    """`set_echo_meta` fails every time: the echo still carries the topic and `reopened` (stored with the reply row) and goes out."""
    env, rx = renv, renv.rx
    st = store(env)

    def boom(*a, **k):
        raise sqlite3.OperationalError("disk")
    monkeypatch.setattr(st, "set_echo_meta", boom)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["sent"])
        await reply(env, rid, "the answer")
        await until(lambda: states(env, rid) == ["sent", "sent"])
        import json
        meta = json.loads(row(env, rid, 2)["bot_meta"])
        assert meta == {"conversation_id": st.get(rid)["conversation_id"], "reopened": False, "close": False}
        ev = rx.events("support_reply")[0]
        assert ev["conversation_id"] == meta["conversation_id"] and ev["reopened"] is False and ev["delivery"] == "queued"
        await d.close()
    run(go())


def test_complete_echo_adds_the_delivery_result_to_the_stored_meta(renv):
    env, rx = renv, renv.rx
    st = store(env)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["sent"])
        out = await reply(env, rid, "bye", close=True)
        assert out["state"] == "closed"
        await until(lambda: states(env, rid) == ["sent", "sent"])
        import json
        meta = json.loads(row(env, rid, 2)["bot_meta"])
        assert meta["conversation_id"] == st.get(rid)["conversation_id"] and meta["reopened"] is False
        assert meta["closed"] is True and meta["delivery"]
        ev = rx.events("support_reply")[0]
        assert ev["closed"] is True
        await d.close()
    run(go())


def test_set_echo_meta_merges_and_never_replaces_a_known_value_with_none(renv):
    env = renv
    st = store(env)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["sent"])
        await reply(env, rid, "x")
        await until(lambda: states(env, rid) == ["sent", "sent"])
        import json
        st.set_echo_meta(rid, 2, {"conversation_id": None, "extra": 1})
        meta = json.loads(row(env, rid, 2)["bot_meta"])
        assert meta["conversation_id"] and meta["extra"] == 1
        await d.close()
    run(go())


# ------------------------------------------------------------------ A: closing never parks a queued bot-mode message

def test_closing_behind_a_retrying_head_keeps_every_queued_message_queued_and_sends_all_in_order(renv):
    env, rx = renv, renv.rx
    gate = {"open": False}
    rx.rule = lambda b: 200 if gate["open"] or b["message_id"].endswith("/1") else 500

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["sent"])
        await cmsg(d, "m2")
        await until(lambda: len(rx.of(f"{rid}/2")) >= 3)
        await cmsg(d, "m3")
        await cmsg(d, "m4")
        await ok(env, "support_request_close", {"request_id": rid})
        for _ in range(8):  # closing never moves a queued message to `hold`, not at once and not later
            st = states(env, rid)
            assert "hold" not in st and st[2:] == ["queued", "queued"], st
            await settle(0.1)
        assert [row(env, rid, i)["bot_accepted"] for i in (1, 2, 3, 4)] == [1, 1, 1, 1]
        assert rx.of(f"{rid}/3") == [] and rx.of(f"{rid}/4") == []
        gate["open"] = True
        await until(lambda: states(env, rid) == ["sent"] * 4)
        await settle()
        assert rx.order() == [f"{rid}/{i}" for i in (1, 2, 3, 4)]
        assert [len(rx.delivered(f"{rid}/{i}")) for i in (1, 2, 3, 4)] == [1, 1, 1, 1]
        assert not any(c["body"].get("backlog") for c in rx.calls)  # they were not parked: no backlog flag
        await d.close()
    run(go())


def test_restart_after_the_close_behind_a_retrying_head_keeps_the_queued_messages_and_sends_them_in_order(env_factory, tmp_path, monkeypatch):
    park(monkeypatch)
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    rx1 = env1.rx = Rx(env1)
    rx1.rule = lambda b: 500 if b["message_id"].endswith("/2") else 200

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await cmsg(d, "m2")
        await until(lambda: is_parked(env1, rid, 2))
        await cmsg(d, "m3")
        await cmsg(d, "m4")
        await ok(env1, "support_request_close", {"request_id": rid})
        await settle(0.3)
        assert states(env1, rid) == ["sent", "retrying", "queued", "queued"]
        await d.close()
        return rid, row(env1, rid, 2)

    rid, before = run(first())
    env1.stop()
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        async def second():
            await settle(0.6)  # the head waits for its schedule, the closed request's messages behind it wait with it: none is `hold`
            assert states(env2, rid) == ["sent", "retrying", "queued", "queued"] and env2.rx.calls == []
            now = time.time()
            assert store(env2).update_delivery(rid, 2, "retrying", now, bot_next_at=now)
            env2.relay.requests.bot.kick()
            await until(lambda: states(env2, rid) == ["sent"] * 4, timeout=8)
            got = [c["body"] for c in env2.rx.calls]
            assert [g["message_id"] for g in got] == [f"{rid}/{i}" for i in (2, 3, 4)]
            assert got[0]["delivery_id"] == before["bot_delivery_id"] and not any(g.get("backlog") for g in got)
        run(second())
    finally:
        env2.stop()


def test_a_head_past_the_horizon_after_downtime_fails_and_the_closed_requests_queue_behind_it_is_still_sent(env_factory, tmp_path, monkeypatch):
    park(monkeypatch)
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    rx1 = env1.rx = Rx(env1)
    rx1.rule = lambda b: 500 if b["message_id"].endswith("/1") else 200

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: is_parked(env1, rid, 1))
        await cmsg(d, "m2")
        await cmsg(d, "m3")
        await ok(env1, "support_request_close", {"request_id": rid})
        await d.close()
        return rid

    rid = run(first())
    env1.stop()
    # the relay stays down for a day: the head's first attempt is now over 24 h ago and its retry is long due
    db = sqlite3.connect(env1.settings.data_dir / "support.sqlite3")
    now = time.time()
    db.execute("UPDATE support_request_messages SET bot_first_at=?, bot_next_at=? WHERE request_id=? AND id=1", (now - 86400.0 - 3600, now - 60, rid))
    db.commit()
    db.close()
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        run(until(lambda: states(env2, rid) == ["failed", "sent", "sent"], timeout=8))
        run(settle(0.3))
        assert [c["body"]["message_id"] for c in env2.rx.calls] == [f"{rid}/2", f"{rid}/3"]  # the head is not sent once more; the queue was not parked
        assert states(env2, rid) == ["failed", "sent", "sent"]
    finally:
        env2.stop()


def test_resend_of_a_closed_request_during_the_drain_puts_the_failed_message_back_before_the_waiting_ones(renv, monkeypatch):
    env, rx = renv, renv.rx
    park(monkeypatch)
    gate = {"m1": False, "m2": False}
    rx.rule = lambda b: (200 if gate["m1"] else 400) if text_of(b) == "m1" else ((200 if gate["m2"] else 500) if text_of(b) == "m2" else 200)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await cmsg(d, "m2")
        await cmsg(d, "m3")
        await until(lambda: states(env, rid)[0] == "failed" and is_parked(env, rid, 2) and states(env, rid)[2] == "queued")
        await ok(env, "support_request_close", {"request_id": rid})
        did1, did2 = row(env, rid, 1)["bot_delivery_id"], row(env, rid, 2)["bot_delivery_id"]
        gate["m1"] = True
        res = await ok(env, "support_delivery_resend", {"request_id": rid})
        assert res == {"requeued": 1, "request_id": rid, "mode": "bot"}
        await until(lambda: states(env, rid)[0] == "sent")
        await settle(0.3)  # m2 is still waiting for its schedule and m3 still waits behind it; nothing was parked
        assert states(env, rid) == ["sent", "retrying", "queued"] and rx.of(f"{rid}/3") == []
        assert rx.delivered(f"{rid}/1")[0]["body"]["delivery_id"] == did1 and len(rx.delivered(f"{rid}/1")) == 1
        gate["m2"] = True
        now = time.time()
        assert store(env).update_delivery(rid, 2, "retrying", now, bot_next_at=now)
        env.relay.requests.bot.kick()
        await until(lambda: states(env, rid) == ["sent"] * 3)
        assert rx.order() == [f"{rid}/1", f"{rid}/2", f"{rid}/3"] and rx.delivered(f"{rid}/2")[0]["body"]["delivery_id"] == did2
        await d.close()
    run(go())


def test_resend_while_a_later_message_of_the_request_is_in_flight_starts_no_second_attempt_for_the_request(renv):
    env, rx = renv, renv.rx
    h = Hang(env, when=lambda f: f["message_text"] == "m2")
    fake = env.relay.notifier.attempt

    async def route(event, delivery_id, n=1):  # m1 goes to the real receiver (it answers 400, later 200), m2 hangs in `Hang`
        if event.fields["message_text"] == "m1":
            return await h.real(event, delivery_id, n)
        return await fake(event, delivery_id, n)
    env.relay.notifier.attempt = route
    gate = {"m1": False}
    rx.rule = lambda b: 200 if gate["m1"] else 400

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["failed"])
        await cmsg(d, "m2")
        await until(lambda: states(env, rid) == ["failed", "sending"])
        await ok(env, "support_request_close", {"request_id": rid})
        did2 = row(env, rid, 2)["bot_delivery_id"]
        n1 = len(rx.of(f"{rid}/1"))
        gate["m1"] = True
        res = await ok(env, "support_delivery_resend", {"request_id": rid})
        assert res["requeued"] == 1
        await settle(0.4)
        assert len(rx.of(f"{rid}/1")) == n1  # one attempt in flight per request: no second one beside the hanging m2
        assert h.of(f"{rid}/2") == [did2] and h.now == 1
        h.gate.set()
        await until(lambda: states(env, rid) == ["sent", "sent"])
        assert h.of(f"{rid}/2") == [did2]  # the resend made no duplicate attempt of the message in flight
        assert len(rx.delivered(f"{rid}/1")) == 1
        await d.close()
    run(go())


# ------------------------------------------------------------------ C: order under concurrency

def test_each_request_keeps_its_strict_order_with_one_attempt_in_flight_while_requests_overlap(renv, monkeypatch):
    import random
    env, rx = renv, renv.rx
    monkeypatch.setattr(support_bot, "BOT_MAX_CONCURRENT", 3)
    monkeypatch.setattr(support_bot, "BOT_FIRST_RESERVED", 1)
    log: list[tuple[str, str]] = []
    in_flight: dict[str, int] = {}
    broken: list[str] = []
    peak = {"now": 0, "max": 0}
    rnd = random.Random(7)

    async def fake(event, delivery_id, n=1):
        mid = event.fields["message_id"]
        rid = mid.split("/")[0]
        in_flight[rid] = in_flight.get(rid, 0) + 1
        if in_flight[rid] > 1:
            broken.append(f"two attempts of {rid} at once")
        peak["now"] += 1
        peak["max"] = max(peak["max"], peak["now"])
        log.append(("start", mid))
        try:
            await asyncio.sleep(rnd.uniform(0.0, 0.06))
            return "ok"
        finally:
            log.append(("end", mid))
            in_flight[rid] -= 1
            peak["now"] -= 1
    env.relay.notifier.attempt = fake

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        rids = {}
        for k in range(4):  # four requests, four messages each, interleaved so that every queue is built while others are being delivered
            for i in range(1, 5):
                a = await cmsg(d, f"r{k}m{i}", sid=sid_n(k + 1))
                rids[k] = a["request_id"]
        await until(lambda: all(states(env, r) == ["sent"] * 4 for r in rids.values()), timeout=15)
        assert not broken and peak["max"] > 1 and peak["max"] <= 3
        for r in rids.values():
            seq = [(k, m) for k, m in log if m.startswith(r)]
            assert seq == [(k, f"{r}/{i}") for i in (1, 2, 3, 4) for k in ("start", "end")], seq
        await d.close()
    run(go())


def test_real_receiver_sees_every_requests_messages_once_and_in_order_when_the_requests_overlap(renv, monkeypatch):
    env, rx = renv, renv.rx
    monkeypatch.setattr(support_bot, "BOT_MAX_CONCURRENT", 4)
    monkeypatch.setattr(support_bot, "BOT_FIRST_RESERVED", 1)
    seen_500: set[str] = set()

    def rule(b):  # the first try of every third message fails: its request waits, the others go on
        mid = b["message_id"]
        if int(mid.split("/")[1]) % 3 == 0 and mid not in seen_500:
            seen_500.add(mid)
            return 500
        return 200
    rx.rule = rule

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        rids = {}
        for i in range(1, 7):
            for k in range(3):
                a = await cmsg(d, f"r{k}m{i}", sid=sid_n(k + 1))
                rids[k] = a["request_id"]
        await until(lambda: all(states(env, r) == ["sent"] * 6 for r in rids.values()), timeout=20)
        for r in rids.values():
            assert [m for m in rx.order() if m.startswith(r)] == [f"{r}/{i}" for i in range(1, 7)]
            for i in range(1, 7):  # the same delivery id on every try of a message, delivered once
                assert len({c["body"]["delivery_id"] for c in rx.of(f"{r}/{i}")}) == 1 and len(rx.delivered(f"{r}/{i}")) == 1
        await d.close()
    run(go())


# ------------------------------------------------------------------ D: replacing the operator, closed requests included

def _late_message(env, rid, text):
    """Store a user message in bot mode behind the daemon's back (the daemon refuses a message to a closed request); returns its msg id."""
    st, req = store(env), store(env).get(rid)
    st.add_user_message(request_id=rid, opened=False, pc_id=req["pc_id"], pc_name=req["pc_name"], sid=req["user_sid"], login=req["windows_login"],
                        full_name=req["full_name"], company=req["company"], text=text, cmid=f"c-{text}", now=time.time(),
                        ack={"t": "request_ack", "cmid": f"c-{text}", "ok": True, "request_id": rid, "msg_id": 0, "at": "x", "opened": False, "state": "closed"},
                        bot_enabled=True)
    return max(m["id"] for m in st.messages(rid))


def test_replacing_the_only_operator_parks_and_requeues_bot_mode_messages_of_closed_requests_in_order_and_leaves_agents_mode_ones(renv, monkeypatch):
    from test_support_bot_topics import UID2, RNAME
    env, rx = renv, renv.rx
    park(monkeypatch)
    gate = {"open": False}
    rx.rule = lambda b: 200 if gate["open"] or b.get("message_id", "").endswith("/1") else 500

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        rids = {}
        for k in (1, 2):  # two closed requests with two messages accepted in bot mode after the close
            a = await cmsg(d, f"first {k}", sid=sid_n(k))
            rids[k] = a["request_id"]
            await until(lambda k=k: states(env, rids[k]) == ["sent"])
            await ok(env, "support_request_close", {"request_id": rids[k]})
            assert _late_message(env, rids[k], f"late {k}a") == 2 and _late_message(env, rids[k], f"late {k}b") == 3
        env.relay.requests.bot.kick()
        # an open request: a retrying head and a message behind it
        o = await cmsg(d, "open 1", sid=sid_n(3))
        ro = o["request_id"]
        await cmsg(d, "open 2", sid=sid_n(3))
        await cmsg(d, "open 3", sid=sid_n(3))
        await until(lambda: all(is_parked(env, r, 2) for r in (rids[1], rids[2])) and is_parked(env, ro, 2))
        await ok(env, "support_responsible_remove", {"user_id": UID})  # the last operator goes: agents mode
        want = {rids[1]: ["sent", "hold", "hold"], rids[2]: ["sent", "hold", "hold"], ro: ["sent", "hold", "hold"]}
        await until(lambda: all(states(env, r) == s for r, s in want.items()))
        assert all(row(env, r, i)["bot_accepted"] == 1 for r in want for i in (2, 3))
        # a message stored in agents mode (no operator) in a request that is closed afterwards is inert for good
        c = await cmsg(d, "agents mode", sid=sid_n(4))
        rc = c["request_id"]
        assert states(env, rc) == ["hold"] and row(env, rc, 1)["bot_accepted"] is None
        await ok(env, "support_request_close", {"request_id": rc})
        lst = await ok(env, "support_responsibles_list", {})
        assert lst["mode"] == "agents" and lst["held"] == 6, lst  # the closed requests' bot-mode messages are counted; rc's is not
        gate["open"] = True
        rx.calls.clear()
        res = await add_resp(env, uid=UID2)  # ANOTHER operator replaces the first
        assert res["backlog"] == 6, res
        await until(lambda: all(states(env, r) == ["sent"] * 3 for r in want))
        await settle(0.3)
        got = [c["body"] for c in rx.calls if c["status"] == 200 and c["body"]["event"] == "support_message"]
        for r in want:  # per request in msg id order, once each, as backlog
            assert [(g["message_id"], g["backlog"]) for g in got if g["message_id"].startswith(r)] == [(f"{r}/2", True), (f"{r}/3", True)]
        assert states(env, rc) == ["hold"] and rx.of(f"{rc}/1") == []
        await d.close()
    run(go())


def test_a_second_operator_leaving_does_not_park_anything(renv):
    from test_support_bot_topics import UID2, RNAME
    env, rx = renv, renv.rx

    async def go():
        await add_resp(env)
        await add_resp(env, uid=UID2, name="Второй")
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["sent"])
        await ok(env, "support_request_close", {"request_id": rid})
        late = _late_message(env, rid, "late")
        env.relay.requests.bot.kick()
        await ok(env, "support_responsible_remove", {"user_id": UID2})  # one operator is left: still bot mode
        await until(lambda: states(env, rid) == ["sent", "sent"])
        assert late == 2 and len(rx.delivered(f"{rid}/2")) == 1
        await d.close()
    run(go())


def test_restart_in_bot_mode_flushes_the_hold_messages_of_open_requests_only_not_the_agents_mode_ones_of_closed_requests(env_factory, tmp_path):
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        a = await cmsg(d, "open", sid=sid_n(1))
        b = await cmsg(d, "closed", sid=sid_n(2))
        ro, rc = a["request_id"], b["request_id"]
        await until(lambda: states(env1, ro) == ["sent"] and states(env1, rc) == ["sent"])
        await ok(env1, "support_request_close", {"request_id": rc})
        await d.close()
        return ro, rc

    ro, rc = run(first())
    env1.stop()
    db = sqlite3.connect(env1.settings.data_dir / "support.sqlite3")  # both were stored in agents mode and never sent
    db.execute("UPDATE support_request_messages SET bot_state='hold', bot_accepted=NULL, bot_delivery_id=NULL, bot_first_at=NULL, bot_attempts=0")
    db.commit()
    db.close()
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        run(until(lambda: states(env2, ro) == ["sent"], timeout=8))
        run(settle(0.5))
        got = [c["body"] for c in env2.rx.calls]
        assert [(g["message_id"], g["backlog"]) for g in got] == [(f"{ro}/1", True)]
        assert states(env2, rc) == ["hold"]  # agents mode, request closed: stays
    finally:
        env2.stop()


# ------------------------------------------------------------------ migration: an old database over a running relay

def test_relay_over_a_database_without_bot_accepted_treats_old_rows_by_what_they_were(env_factory, tmp_path):
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        rids = []
        for k in (1, 2, 3):
            a = await cmsg(d, f"m{k}", sid=sid_n(k))
            rids.append(a["request_id"])
            await until(lambda k=k: states(env1, rids[-1]) == ["sent"])
            for t in ("b", "c"):
                await cmsg(d, f"m{k}{t}", sid=sid_n(k))
            await until(lambda: states(env1, rids[-1]) == ["sent"] * 3)
        for r in rids[:2]:
            await ok(env1, "support_request_close", {"request_id": r})
        await d.close()
        return rids

    ra, rb, rc = run(first())
    env1.stop()
    path = env1.settings.data_dir / "support.sqlite3"
    db = sqlite3.connect(path)
    now = time.time()
    upd = "UPDATE support_request_messages SET bot_state=?, bot_delivery_id=?, bot_backlog=?, bot_first_at=NULL, bot_next_at=NULL, bot_attempts=0 WHERE request_id=? AND id=?"
    for r, mid, state, did, backlog in (
        (ra, 2, "queued", None, 0),         # CLOSED request, written in bot mode and never attempted: sent
        (ra, 3, "hold", None, None),        # CLOSED request, parked before the redelivery existed (no delivery id): agents-mode as far as anyone knows
        (rb, 2, "hold", "dlv-parked", None),  # CLOSED request, parked after an attempt: it was a bot-mode message
        (rb, 3, "sent", "dlv-sent", 0),
        (rc, 2, "hold", None, None),        # open request: flushed at start
        (rc, 3, "failed", "dlv-failed", 0),  # stays failed
    ):
        db.execute(upd, (state, did, backlog, r, mid))
    db.execute("ALTER TABLE support_request_messages DROP COLUMN bot_accepted")
    db.commit()
    db.close()
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        async def second():
            await until(lambda: states(env2, ra) == ["sent", "sent", "hold"] and states(env2, rb) == ["sent", "sent", "sent"]
                        and states(env2, rc) == ["sent", "sent", "failed"], timeout=8)
            await settle(0.4)
            got = {c["body"]["message_id"]: c["body"] for c in env2.rx.calls}
            assert sorted(got) == sorted([f"{ra}/2", f"{rb}/2", f"{rc}/2"]) and len(env2.rx.calls) == 3
            assert got[f"{rb}/2"]["delivery_id"] == "dlv-parked"  # the same delivery id it was parked with
            assert got[f"{rc}/2"]["backlog"] is True
            assert row(env2, ra, 3)["bot_accepted"] is None and row(env2, ra, 2)["bot_accepted"] == 1 and row(env2, rb, 2)["bot_accepted"] == 1
        run(second())
    finally:
        env2.stop()


def test_old_hold_row_of_a_closed_request_is_not_requeued_when_an_operator_is_added(env_factory, tmp_path):
    """An old `hold` row without a delivery id (stored when there was no operator) of a closed request stays `hold` after the migration, also
    when the operators come back: it never was a bot-mode message."""
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env1, rid) == ["sent"])
        await ok(env1, "support_request_close", {"request_id": rid})
        await d.close()
        return rid

    rid = run(first())
    env1.stop()
    db = sqlite3.connect(env1.settings.data_dir / "support.sqlite3")
    db.execute("UPDATE support_request_messages SET bot_state='hold', bot_delivery_id=NULL, bot_first_at=NULL, bot_attempts=0, bot_backlog=NULL")
    db.execute("ALTER TABLE support_request_messages DROP COLUMN bot_accepted")
    db.commit()
    db.close()
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        async def second():
            await settle(0.5)
            assert states(env2, rid) == ["hold"] and env2.rx.calls == []
            lst = await ok(env2, "support_responsibles_list", {})
            assert lst["held"] == 0
            r = await add_resp(env2)
            assert r["backlog"] == 0
            await settle(0.4)
            assert states(env2, rid) == ["hold"] and env2.rx.calls == [] and row(env2, rid, 1)["bot_accepted"] is None
        run(second())
    finally:
        env2.stop()


# ------------------------------------------------------------------ E: a hard stop between the reply row and complete_echo

class _Done:  # an awaitable that does nothing: the stub works whether the caller awaits it or not
    def __await__(self):
        return iter(())


def _hard_stop_echo(env_factory, tmp_path, close):
    """A reply is written and the process dies before `complete_echo`; returns (request_id, the restarted env's receiver calls, the row's
    `bot_meta`, the conversation id)."""
    import json
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)
    env1.relay.requests.bot.complete_echo = lambda *a, **k: _Done()

    async def first():
        await add_resp(env1)
        d, pc_id = await rdaemon(env1)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env1, rid) == ["sent"])
        await reply(env1, rid, "the answer", close=close)
        await d.close()
        return rid, cvid(pc_id, COMPANY, NAME)

    rid, conv = run(first())
    env1.stop()
    db = sqlite3.connect(env1.settings.data_dir / "support.sqlite3")
    stored = db.execute("SELECT bot_state, bot_meta FROM support_request_messages WHERE request_id=? AND id=2", (rid,)).fetchone()
    db.close()
    assert stored[1] and json.loads(stored[1]) == {"conversation_id": conv, "reopened": False, "close": close}  # written with the row (the close intent too), nothing more yet
    assert stored[0] != "sent"  # no delivery result: it was never attempted
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        run(until(lambda: states(env2, rid) == ["sent", "sent"], timeout=8))
        run(settle(0.3))
        calls = list(env2.rx.calls)
        meta = json.loads(row(env2, rid, 2)["bot_meta"])
    finally:
        env2.stop()
    return rid, calls, meta, conv


def test_hard_stop_before_complete_echo_the_echo_still_carries_conversation_and_reopened_after_the_restart(env_factory, tmp_path):
    rid, calls, meta, conv = _hard_stop_echo(env_factory, tmp_path, close=False)
    assert [c["body"]["message_id"] for c in calls] == [f"{rid}/2"]  # sent once
    ev = calls[0]["body"]
    assert ev["event"] == "support_reply" and ev["conversation_id"] == conv and ev["reopened"] is False and ev["reply_text"] == "the answer"
    assert meta["conversation_id"] == conv and meta["reopened"] is False


def test_hard_stop_before_complete_echo_a_closing_reply_is_still_announced_as_closing_after_the_restart(env_factory, tmp_path):
    rid, calls, meta, _ = _hard_stop_echo(env_factory, tmp_path, close=True)
    assert [c["body"]["message_id"] for c in calls] == [f"{rid}/2"]
    assert calls[0]["body"]["closed"] is True  # the request IS closed; the bot must not be told otherwise


def test_an_echo_announces_closed_from_the_stored_close_intent_only_while_the_request_is_closed():
    import json
    from it_support.support_bot import BotLink
    row_ = {"kind": "ai", "author_id": "u", "operator": "Op", "id": 2, "text": "t", "at": 1.0, "reply_id": None}
    req = {"request_id": "r1", "full_name": "N", "company": "", "pc_name": "pc", "pc_id": "p", "conversation_id": "cv_x", "state": "closed"}

    def closed(meta, state):
        ev = BotLink._echo_event({**row_, "bot_meta": json.dumps(meta)}, {**req, "state": state}, ["1"])
        return ev.fields["closed"]
    assert closed({"conversation_id": "cv_x", "reopened": False, "close": True}, "closed") is True
    assert closed({"conversation_id": "cv_x", "reopened": False, "close": True}, "open") is False  # the close did not happen
    assert closed({"conversation_id": "cv_x", "reopened": False, "close": False}, "closed") is False
    assert closed({"conversation_id": "cv_x", "reopened": False}, "closed") is False  # an old row without the intent
    assert closed({"conversation_id": "cv_x", "reopened": False, "close": True, "closed": False}, "closed") is False  # `complete_echo` has the last word


# ------------------------------------------------------------------ review fixes: no hot loop before `sending`, resent events are retries, no worker after stop

def test_store_refusing_every_write_before_sending_is_not_a_hot_loop_and_recovers(renv, monkeypatch):
    env, rx = renv, renv.rx
    monkeypatch.setattr(support_bot, "BOT_STORE_ERROR_S", 0.4)
    st = store(env)
    real = st.update_delivery
    broken = {"on": False, "writes": 0}

    def flaky(rid, mid, state, now, **kw):
        if broken["on"]:
            broken["writes"] += 1
            raise sqlite3.OperationalError("attempt to write a readonly database")
        return real(rid, mid, state, now, **kw)
    monkeypatch.setattr(st, "update_delivery", flaky)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        broken["on"] = True
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: broken["writes"] >= 1)
        await settle(1.0)  # reads work, writes do not: the head stays due the whole time
        # one try (the `sending` write and its fallback) per BOT_STORE_ERROR_S, not one per worker turn
        assert broken["writes"] <= 8 and rx.calls == [] and states(env, rid) == ["queued"]
        broken["on"] = False
        await until(lambda: states(env, rid) == ["sent"])
        await d.close()
    run(go())


def test_events_resent_by_hand_count_as_retries_and_leave_the_first_attempt_slots_free(renv, monkeypatch):
    env, rx = renv, renv.rx
    monkeypatch.setattr(support_bot, "BOT_MAX_CONCURRENT", 3)
    monkeypatch.setattr(support_bot, "BOT_FIRST_RESERVED", 1)
    h = Hang(env)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        rids = []
        for i in range(1, 5):
            a = await cmsg(d, f"r{i}", sid=sid_n(i))
            rids.append(a["request_id"])
        await until(lambda: all(states(env, r) == ["sent"] for r in rids))
        now = time.time()
        for r in rids:  # four events that ended `failed`
            assert store(env).update_delivery(r, 1, "failed", now, bot_delivery_id=f"dlv-{r}", bot_attempts=5, bot_next_at=None)
        h.calls.clear()
        h.when = lambda f: f["message_text"] != "fresh"
        res = await ok(env, "support_delivery_resend", {})
        assert res["requeued"] == 4
        await until(lambda: len(h.calls) == 2)
        await settle(0.3)
        assert len(h.calls) == 2  # the resent ones are retries: two slots at most
        b = await cmsg(d, "fresh", sid=sid_n(9))
        await until(lambda: states(env, b["request_id"]) == ["sent"])
        h.gate.set()
        await until(lambda: all(states(env, r) == ["sent"] for r in rids))
        await d.close()
    run(go())


def test_kick_after_stop_starts_no_worker_and_start_clears_the_stop():
    import types
    from it_support.support_bot import BotLink

    async def go():
        bot = BotLink(types.SimpleNamespace())
        bot.start()
        assert bot._task is not None
        await bot.stop()
        bot.kick()  # e.g. the `finally` of a reply task cancelled at shutdown
        bot.enqueue_message("r", 1)
        assert bot._task is None
        bot.start()
        assert bot._task is not None
        await bot.stop()
    asyncio.run(go())


# ------------------------------------------------------------------ D: what the agents see of a closed request with a parked bot-mode message

def test_agents_see_a_closed_request_with_a_parked_bot_mode_message_and_the_long_poll_wakes(renv, monkeypatch):
    env, rx = renv, renv.rx
    park(monkeypatch)
    rx.rule = lambda b: 500 if b.get("message_id", "").endswith("/2") else 200
    st = store(env)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        ra = await _closed_request_with_message_accepted_in_bot_mode(env, d, sid_n(1), text="late a")  # closed, msg 2 accepted in bot mode
        b = await cmsg(d, "plain", sid=sid_n(2))
        rb = b["request_id"]
        await until(lambda: states(env, rb) == ["sent"])
        await ok(env, "support_request_close", {"request_id": rb})  # closed, nothing parked
        await until(lambda: is_parked(env, ra, 2))
        lst = await ok(env, "support_requests_list", {})  # bot mode: nothing is missing, closed requests are not in the open list
        assert "notice" not in lst and lst["requests"] == []
        c0 = lst["cursor"]
        poll = asyncio.ensure_future(ok(env, "support_requests_list", {"since": c0, "wait_s": 10}))
        await asyncio.sleep(0.3)
        assert not poll.done()
        await ok(env, "support_responsible_remove", {"user_id": UID})  # agents mode: the parked message goes to hold, the agents are told
        t0 = time.monotonic()
        got = await asyncio.wait_for(poll, 8)
        assert time.monotonic() - t0 < 6  # woken by the park, not by the timeout
        assert states(env, ra) == ["sent", "hold"] and row(env, ra, 2)["bot_accepted"] == 1
        assert got["cursor"] > c0 and got["responsibles_missing"] is True
        mine = [r for r in got["requests"] if r["request_id"] == ra]
        assert len(mine) == 1 and mine[0]["state"] == "closed" and mine[0]["responsibles_missing"] is True
        assert "Set the responsible operators for support requests" in mine[0]["notice"] and "late a" in mine[0]["notice"]
        assert all(r["request_id"] != rb for r in got["requests"])  # a closed request with nothing parked stays out of the open list
        doc = await ok(env, "support_request_read", {"request_id": ra})
        assert doc["state"] == "closed" and doc["responsibles_missing"] is True and "Set the responsible operators for support requests" in doc["notice"]
        plain = await ok(env, "support_request_read", {"request_id": rb})
        assert plain["state"] == "closed" and "notice" not in plain and "responsibles_missing" not in plain
        closed = await ok(env, "support_requests_list", {"state": "closed"})
        by_id = {r["request_id"]: r for r in closed["requests"]}
        assert by_id[ra]["responsibles_missing"] is True and "notice" not in by_id[rb]
        assert st.has_parked(ra) and not st.has_parked(rb)
        # bot mode returns: the parked message is sent again and the closed request leaves the open list
        rx.rule = lambda b: 200
        await add_resp(env)
        await until(lambda: states(env, ra) == ["sent", "sent"])
        back = await ok(env, "support_requests_list", {})
        assert back["requests"] == [] and "notice" not in back
        await d.close()
    run(go())


def test_pending_to_hold_bumps_the_request_cursor_only_when_the_agents_have_something_new(renv):
    env = renv
    st = store(env)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        ra = await _closed_request_with_message_accepted_in_bot_mode(env, d, sid_n(1))
        await until(lambda: states(env, ra) == ["sent", "sent"])
        await env.stop_bot_worker()
        now = time.time()
        c0 = st.cursor()
        assert st.pending_to_hold(now) == ([], 0) and st.cursor() == c0  # nothing waits: no bump
        st.update_delivery(ra, 2, "queued", now)
        rows, dropped = st.pending_to_hold(now)
        assert [(r["request_id"], r["id"]) for r in rows] == [(ra, 2)]
        assert st.cursor() == c0 + 1
        # a message accepted in agents mode on a closed request is inert: moved, not announced, no bump
        st._db.execute("UPDATE support_request_messages SET bot_accepted=NULL, bot_state='queued' WHERE request_id=? AND id=2", (ra,))
        c1 = st.cursor()
        assert st.pending_to_hold(now) == ([], 0) and st.cursor() == c1
        await d.close()
    run(go())


# ------------------------------------------------------------------ E: a reply interrupted after the close committed is still echoed as closing

@pytest.mark.parametrize("how", ["store_read", "cancel"])
def test_a_reply_interrupted_after_close_committed_is_echoed_as_closed(renv, monkeypatch, how):
    env, rx = renv, renv.rx
    st = store(env)
    mgr = env.relay.requests
    seen: dict = {}
    real_complete = mgr.bot.complete_echo

    def spy(request_id, msg_id, **kw):
        seen["closed"] = kw["closed"]
        return real_complete(request_id, msg_id, **kw)
    monkeypatch.setattr(mgr.bot, "complete_echo", spy)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["sent"])
        if how == "store_read":
            real_close = mgr.close
            real_get = st.get

            async def close(*a_, **k):
                out = await real_close(*a_, **k)  # committed
                def boom(*a2, **k2):
                    monkeypatch.setattr(st, "get", real_get)  # once
                    raise sqlite3.OperationalError("disk")
                monkeypatch.setattr(st, "get", boom)  # the very next read (no await in between) fails
                return out
            monkeypatch.setattr(mgr, "close", close)
        else:
            real_send = mgr._send_state

            async def send_state(req, *a_, **k):
                if k.get("state") == "closed":
                    raise asyncio.CancelledError()  # close() has committed; the reply task is cancelled before it finishes
                return await real_send(req, *a_, **k)
            monkeypatch.setattr(mgr, "_send_state", send_state)
        try:
            await env.tool("support_request_reply", {"request_id": rid, "text": "bye", "kind": "ai", "close": True}, timeout=10)
        except Exception:  # noqa: BLE001 — the interrupted call may come back as a transport error
            pass
        await until(lambda: states(env, rid) == ["sent", "sent"])
        assert st.get(rid)["state"] == "closed"  # the close did commit
        assert seen["closed"] is None  # the reply did not finish: complete_echo does not claim `closed=False`
        ev = rx.events("support_reply")[0]
        assert ev["closed"] is True  # the stored close intent plus the request's state decide
        await d.close()
    run(go())


# ------------------------------------------------------------------ one strict msg_id queue: a bot reply that reopens a request sends its parked messages first

def test_a_bot_reply_reopening_a_request_sends_the_agents_mode_message_before_the_echo_and_a_restart_flushes_nothing_late(env_factory, tmp_path):
    """m1 is sent in bot mode; the last responsible goes and m2 is stored `hold` (agents mode); the request is closed; an operator is added again
    (m2 stays `hold`: closed); the operator replies in the topic (reopens it): m2 must go out BEFORE the echo (msg 3) and before m4, and a
    later restart has nothing left to flush."""
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)
    rx = env1.rx

    async def first():
        await add_resp(env1)
        d, pc_id = await rdaemon(env1)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env1, rid) == ["sent"])
        await ok(env1, "support_responsible_remove", {"user_id": UID})
        await cmsg(d, "m2")
        assert states(env1, rid) == ["sent", "hold"] and row(env1, rid, 2)["bot_accepted"] is None
        await ok(env1, "support_request_close", {"request_id": rid})
        await add_resp(env1)
        await settle(0.4)
        assert states(env1, rid) == ["sent", "hold"]  # closed: agents-mode message stays parked
        out = await env1.relay.requests.bot_reply(reply_id="tg-1", conversation_id=cvid(pc_id, COMPANY, NAME), user_id=UID, op_name="Op", text="echo")
        assert out["reopened"] is True
        await cmsg(d, "m4")
        await until(lambda: states(env1, rid) == ["sent"] * 4)
        await settle(0.3)
        got = [(c["body"]["event"], c["body"]["message_id"], text_of(c["body"]), c["body"].get("backlog")) for c in rx.calls
               if c["status"] == 200 and c["body"]["event"] in ("support_message", "support_reply")]
        assert [g[1] for g in got] == [f"{rid}/1", f"{rid}/2", f"{rid}/3", f"{rid}/4"], got
        assert got[1][3] is True  # the parked one is a backlog message
        assert store(env1).flush_hold(time.time()) == []
        await d.close()
        return rid

    rid = run(first())
    env1.stop()
    env2 = _restart(env1, tmp_path)
    env2.rx = Rx(env2)
    env2.start()
    try:
        async def second():
            await settle(0.5)
            assert env2.rx.calls == [] and states(env2, rid) == ["sent"] * 4
        run(second())
    finally:
        env2.stop()


# ------------------------------------------------------------------ F: a flushed hold row is accepted in bot mode from then on

def test_a_message_flushed_by_the_first_assignment_is_accepted_in_bot_mode_and_keeps_its_place_before_a_later_one(renv):
    """m1 was written in agents mode (`hold`, `bot_accepted` NULL) and went to the bot queue by the first-assignment flush; it is retrying when m2
    arrives in bot mode behind it and the request is closed. Bot mode ends (both go back to `hold`) and returns: m1 is accepted in bot mode like
    m2 (the flush set `bot_accepted=1`), so it is announced, counted and flushed again, ahead of m2, and not left behind as an agents-mode message."""
    env, rx = renv, renv.rx
    gate = {"open": False}
    rx.rule = lambda b: 200 if gate["open"] else 500

    async def go():
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")  # agents mode (no responsible operator): hold
        rid = a["request_id"]
        assert states(env, rid) == ["hold"] and row(env, rid, 1)["bot_accepted"] is None
        res = await add_resp(env)  # first assignment: m1 is flushed
        assert res["backlog"] == 1
        assert row(env, rid, 1)["bot_accepted"] == 1 and row(env, rid, 1)["bot_backlog"] == 1
        await until(lambda: len(rx.of(f"{rid}/1")) >= 3)
        await cmsg(d, "m2")  # bot mode: queued behind the retrying m1
        assert row(env, rid, 2)["bot_accepted"] == 1
        await ok(env, "support_request_close", {"request_id": rid})
        await ok(env, "support_responsible_remove", {"user_id": UID})  # agents mode: both are parked
        await until(lambda: states(env, rid) == ["hold", "hold"])
        assert [row(env, rid, i)["bot_accepted"] for i in (1, 2)] == [1, 1]
        lst = await ok(env, "support_responsibles_list", {})
        assert lst["held"] == 2, lst  # both are counted although the request is closed
        gate["open"] = True
        rx.calls.clear()
        res = await add_resp(env)
        assert res["backlog"] == 2, res
        await until(lambda: states(env, rid) == ["sent", "sent"])
        await settle(0.3)
        got = [c["body"] for c in rx.calls if c["status"] == 200 and c["body"]["event"] == "support_message"]
        assert [g["message_id"] for g in got] == [f"{rid}/1", f"{rid}/2"] and all(g["backlog"] is True for g in got)
        await d.close()
    run(go())


def test_restart_without_then_with_the_webhook_url_sends_a_flushed_message_before_the_later_one(env_factory, tmp_path, monkeypatch):
    """The same sequence over relay restarts: bot mode ends by a start WITHOUT the webhook URL (both parked), returns by a start WITH it."""
    from conftest import Env
    park(monkeypatch)
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)
    env1.rx.rule = lambda b: 500

    async def first():
        d, _ = await rdaemon(env1)
        a = await cmsg(d, "m1")  # agents mode: hold
        rid = a["request_id"]
        await add_resp(env1)  # flushed
        await until(lambda: is_parked(env1, rid, 1))
        await cmsg(d, "m2")
        await ok(env1, "support_request_close", {"request_id": rid})
        assert states(env1, rid) == ["retrying", "queued"]
        await d.close()
        return rid

    rid = run(first())
    env1.stop()
    env2 = Env(tmp_path / "agents", settings={"bot_token": BOT_TOKEN, "data_dir": env1.settings.data_dir, "storage_dir": env1.settings.storage_dir})
    (tmp_path / "agents").mkdir(exist_ok=True)
    env2.tokens = dict(env1.tokens)
    env2.relay.notifier = Notifier("", "")  # no webhook URL: agents mode
    env2.start()
    try:
        run(until(lambda: states(env2, rid) == ["hold", "hold"]))
        assert [row(env2, rid, i)["bot_accepted"] for i in (1, 2)] == [1, 1]
    finally:
        env2.stop()
    env3 = _restart(env1, tmp_path, "bot-again")
    env3.rx.rule = lambda b: 200
    env3.start()
    try:
        run(until(lambda: states(env3, rid) == ["sent", "sent"], timeout=8))
        got = [c["body"] for c in env3.rx.calls if c["status"] == 200 and c["body"]["event"] == "support_message"]
        assert [g["message_id"] for g in got] == [f"{rid}/1", f"{rid}/2"] and all(g["backlog"] is True for g in got)
    finally:
        env3.stop()


def test_a_hold_message_of_a_closed_request_that_was_never_flushed_stays_hold_and_unaccepted(renv):
    """The flush only marks what it queues: an agents-mode message of a request closed before any flush stays `hold`, `bot_accepted` NULL."""
    env, rx = renv, renv.rx

    async def go():
        d, _ = await rdaemon(env)
        a = await cmsg(d, "agents-mode")
        rid = a["request_id"]
        await ok(env, "support_request_close", {"request_id": rid})
        await add_resp(env)
        await settle(0.4)
        assert states(env, rid) == ["hold"] and row(env, rid, 1)["bot_accepted"] is None
        assert [c for c in rx.calls if c["body"]["event"] == "support_message"] == []
        await d.close()
    run(go())


def test_migration_backfill_marks_the_rows_the_first_assignment_flush_queued(tmp_path):
    """A database from before `bot_accepted`: a row that the flush queued (`bot_backlog=1`) and that is queued, retrying, sending or failed, or has a
    delivery id (it was attempted), is accepted in bot mode; a never-attempted `hold` row without a backlog mark stays NULL (agents mode)."""
    path = tmp_path / "support.sqlite3"
    Store(path).close()
    db = sqlite3.connect(path)
    db.execute("ALTER TABLE support_request_messages DROP COLUMN bot_accepted")
    db.execute("INSERT INTO support_requests(request_id,pc_id,pc_name,user_sid,windows_login,full_name,state,created_at,updated_at,last_msg_id,last_from,company,conversation_id) "
               "VALUES('rq_aaaaaaaaaaaaaaaaaaaa','pc_x','WIN','S-1','D\\u','N','closed',1000,1000,9,'user','Acme','cv_x')")
    rows = [(1, "queued", None, 1), (2, "retrying", "dlv-2", 1), (3, "sending", None, 1), (4, "failed", "dlv-4", 1), (5, "hold", "dlv-5", 1),
            (6, "hold", None, None), (7, "hold", None, 0), (8, "retrying", "dlv-8", 0)]
    for i, state, delivery, backlog in rows:
        db.execute("INSERT INTO support_request_messages(request_id,id,sender,text,at,full_name,cmid,company,bot_state,bot_at,bot_delivery_id,bot_backlog) "
                   "VALUES('rq_aaaaaaaaaaaaaaaaaaaa',?,'user','hi',1000,'N',?,'Acme',?,1000,?,?)", (i, f"c{i}", state, delivery, backlog))
    db.commit()
    db.close()
    Store(path).close()
    db = sqlite3.connect(path)
    got = {r[0]: r[1] for r in db.execute("SELECT id, bot_accepted FROM support_request_messages")}
    db.close()
    assert got == {1: 1, 2: 1, 3: 1, 4: 1, 5: 1, 6: None, 7: None, 8: 1}
