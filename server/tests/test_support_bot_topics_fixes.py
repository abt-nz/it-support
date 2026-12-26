# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Regression tests for the review of "support requests as bot topics", written from the description of the problems, not from the fixes:

1. a bot reply to a conversation id is routed to the request/PC where the messages with THAT id were, also after the user changed the name or
   the company in a later message; never to another PC;
2. a bot reply that reopens a request records the msg_id of the message it really became, and is never stored on a request that was closed
   meanwhile;
3. a queued message put back to `hold` (the last responsible operator was removed before the worker reached it) reaches the agents (MCP push,
   `support_request` notice);
4. a queued message accepted in bot mode is sent also when its request closed meanwhile, also after a restart;
5. a store or journal failure in the bot reply does not leave the request reopened;
and: a reopen over `request_max_open_per_pc` is refused with 409 conversation_closed.
Same harness as test_support_bot_topics.py: real uvicorn through `env`, the fake daemon, the fake webhook."""
from __future__ import annotations

import asyncio
import sqlite3
import time

import httpx
import pytest

from conftest import run
from it_support.journal import JournalError
from test_jobs import journal_lines, until
from test_mcp_push import initialize, read_events, sse_headers
from test_quick import add_notify_route
from test_requests import NAME, SECRET, SID, SID2, ok, rdaemon
from test_support_bot_topics import (BOT_TOKEN, COMPANY, HOOK_URL, UID, add_gated_route, add_resp, breply, cmsg, cvid, ev, rbody, sid_n)


@pytest.fixture()
def env(env_factory):
    """The webhook URL is configured (the Notifier of the Env posts to the fake hook)."""
    return env_factory(settings=dict(HOOK_URL))


@pytest.fixture()
def benv(env_factory):
    """A relay with the bot endpoint on and a webhook that records (`.notes`)."""
    e = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    e.notes = add_notify_route(e)
    return e


def user_msg_row(st, rid, text):
    return next(m for m in st.messages(rid) if m["sender"] == "user" and m["text"] == text)


def bot_rows(st, rid):
    return [m for m in st.messages(rid) if m["sender"] == "support"]


async def closed_frame_seen(d, rid):
    await until(lambda: any(s["state"] == "closed" and s["request_id"] == rid for s in d.request_states))


# ================================================================== 1. routing by the conversation id of the message

def test_reply_to_the_old_conversation_id_after_the_user_changed_the_name_reaches_the_same_request(benv):
    env = benv

    async def go():
        await add_resp(env)
        d1, pc1 = await rdaemon(env, hostname="PC-ONE")
        d2, pc2 = await rdaemon(env, hostname="PC-TWO")
        st = env.relay.requests.store
        a = await cmsg(d1, "first, under the first name")
        cv_old = cvid(pc1, COMPANY, NAME)
        await until(lambda: len(ev(env.notes, "support_message")) == 1)
        assert ev(env.notes, "support_message")[0]["conversation_id"] == cv_old
        # the person fixes the name and the company in the same request
        b = await cmsg(d1, "second, under another name", full_name="Ольга Иванова", company="Другая компания")
        assert b["request_id"] == a["request_id"] and b["opened"] is False
        cv_new = cvid(pc1, "Другая компания", "Ольга Иванова")
        await until(lambda: len(ev(env.notes, "support_message")) == 2)
        assert ev(env.notes, "support_message")[1]["conversation_id"] == cv_new
        # the bot answers the topic of the FIRST message: it is still that request, on that PC
        r = await breply(env, rbody(cv_old, "answer in the old topic", reply_id="old-topic-1"))
        assert r.status_code == 200, r.text
        assert r.json()["request_id"] == a["request_id"] and r.json()["conversation_id"] == cv_old
        assert len(d1.replies) == 1 and d2.replies == []
        # and the topic of the new name goes to the same request too
        r = await breply(env, rbody(cv_new, "answer in the new topic", reply_id="new-topic-1"))
        assert r.status_code == 200, r.text
        assert r.json()["request_id"] == a["request_id"] and len(d1.replies) == 2 and d2.replies == []
        assert [m["text"] for m in bot_rows(st, a["request_id"])] == ["answer in the old topic", "answer in the new topic"]
        # an id nobody ever sent with is still unknown
        r = await breply(env, rbody(cvid(pc1, "Никто", "Не знаю"), reply_id="nobody-1"))
        assert r.status_code == 404 and r.json()["error"] == "unknown_conversation"
        await d1.close()
        await d2.close()
    run(go())


def test_reply_to_the_old_conversation_id_never_reopens_an_older_request_on_another_pc(benv):
    env = benv

    async def go():
        await add_resp(env)
        d1, pc1 = await rdaemon(env, hostname="PC-ONE")
        d2, pc2 = await rdaemon(env, hostname="PC-TWO")
        st = env.relay.requests.store
        cv_one, cv_x = cvid(pc1, COMPANY, NAME), cvid(pc2, COMPANY, NAME, sid=SID2)  # the same name on two PCs: two ids
        a = await cmsg(d1, "from pc one, long ago")
        await ok(env, "support_request_close", {"request_id": a["request_id"], "reason": "settled"})
        await closed_frame_seen(d1, a["request_id"])
        await asyncio.sleep(0.05)
        b = await cmsg(d2, "from pc two, same person", sid=SID2)
        assert b["request_id"] != a["request_id"] and b["opened"] is True
        await asyncio.sleep(0.05)
        # on PC two the person then types another name: the request's latest conversation id is not cv_x any more
        c = await cmsg(d2, "renamed", sid=SID2, full_name="Ольга Иванова")
        assert c["request_id"] == b["request_id"]
        assert st.get(b["request_id"])["conversation_id"] == cvid(pc2, COMPANY, "Ольга Иванова", sid=SID2)
        r = await breply(env, rbody(cv_x, "to the topic of cv_x", reply_id="wrong-pc-1"))
        assert r.status_code == 200, r.text
        assert r.json()["request_id"] == b["request_id"], "the reply went to a request the message of this conversation was not in"
        assert len(d2.replies) == 1 and d1.replies == []
        assert st.get(a["request_id"])["state"] == "closed" and bot_rows(st, a["request_id"]) == []
        assert journal_lines(env, "REQUEST_REOPEN") == []
        # PC one's topic reaches only PC one's request, which is reopened for it
        r = await breply(env, rbody(cv_one, "to pc one", reply_id="own-pc-1"))
        assert r.status_code == 200, r.text
        assert r.json()["request_id"] == a["request_id"] and r.json()["reopened"] is True
        assert len(d1.replies) == 1 and len(d2.replies) == 1
        await d1.close()
        await d2.close()
    run(go())


# ================================================================== 2. a reopen that races with other events

def _race_message(env, rid, text="typed while the reply is being sent"):
    """A user message that reaches the relay at this very moment (stored the way a daemon's `request_msg` is)."""
    st = env.relay.requests.store
    req = st.get(rid)
    cmid = "race-" + text[:4]
    st.add_user_message(request_id=rid, opened=False, pc_id=req["pc_id"], pc_name=req["pc_name"], sid=req["user_sid"], login=req["windows_login"],
                        full_name=req["full_name"], company=req["company"], text=text, cmid=cmid, now=time.time(),
                        ack={"t": "request_ack", "cmid": cmid, "ok": True, "request_id": rid, "msg_id": 0, "at": "x", "opened": False, "state": "open"})


def test_reply_after_a_reopen_records_the_msg_id_it_was_stored_under(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, SECRET)
        rid = a["request_id"]
        await until(lambda: len(ev(env.notes, "support_message")) == 1)
        await ok(env, "support_request_close", {"request_id": rid})
        await closed_frame_seen(d, rid)
        st = env.relay.requests.store
        t = env.relay.requests.tunnel(pc_id)
        orig, fired = t.send_json, []

        async def hook(obj):
            # the first frame of the reply path to the PC (the state change of the reopen, or the reply itself): a user message lands now
            if not fired and (obj.get("t") == "request_reply" or (obj.get("t") == "request_state" and obj.get("state") == "open")):
                fired.append(obj["t"])
                _race_message(env, rid)
            return await orig(obj)
        t.send_json = hook
        try:
            r = await breply(env, rbody(cvid(pc_id, COMPANY, NAME), "the answer", reply_id="race-reply-1"))
        finally:
            del t.send_json
        assert fired, "the reply path never sent a frame to the PC"
        assert r.status_code == 200, r.text
        mid = r.json()["msg_id"]
        mine = [m for m in bot_rows(st, rid) if m["text"] == "the answer"]
        assert len(mine) == 1 and mine[0]["id"] == mid, (mid, [(m["id"], m["sender"]) for m in st.messages(rid)])
        ids = [m["id"] for m in st.messages(rid)]
        assert len(ids) == len(set(ids)) and ids == sorted(ids)
        lines = [ln for ln in journal_lines(env, "REQUEST_MSG") if "dir=to_user" in ln]
        assert len(lines) == 1 and f"request_id={rid} msg_id={mid} dir=to_user" in lines[0], lines
        assert d.replies[-1]["msg"]["id"] == mid and d.replies[-1]["msg"]["text"] == "the answer"
        await d.close()
    run(go())


def test_reply_is_not_stored_on_a_request_that_was_closed_while_it_was_reopened(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, SECRET)
        rid = a["request_id"]
        await until(lambda: len(ev(env.notes, "support_message")) == 1)
        await ok(env, "support_request_close", {"request_id": rid})
        await closed_frame_seen(d, rid)
        st = env.relay.requests.store
        t = env.relay.requests.tunnel(pc_id)
        orig, seen = t.send_json, {}

        async def hook(obj):
            # the reopen is being announced to the PC: an operator closes the request again right now
            if not seen and obj.get("t") == "request_state" and obj.get("state") == "open":
                seen["had_reply"] = bool(bot_rows(st, rid))
                assert st.close(rid, "support", "Other operator", time.time())
            return await orig(obj)
        t.send_json = hook
        try:
            r = await breply(env, rbody(cvid(pc_id, COMPANY, NAME), "late answer", reply_id="race-close-1"))
        finally:
            del t.send_json
        assert seen, "no request_state frame was sent"
        req = st.get(rid)
        if seen["had_reply"]:
            return  # the reply was stored before the other operator closed: nothing to check
        # the request was closed before the reply was stored: either the reply is refused and nothing is stored, or the request is open again
        if r.status_code == 200:
            assert req["state"] == "open" and [m["text"] for m in bot_rows(st, rid)] == ["late answer"]
        else:
            assert r.status_code == 409 and r.json()["error"] == "conversation_closed", r.text
            assert bot_rows(st, rid) == [] and req["state"] == "closed"
        assert not (req["state"] == "closed" and bot_rows(st, rid)), "a bot reply was stored on a closed request"
        await d.close()
    run(go())


# ================================================================== 3. queued -> hold reaches the agents

def test_a_queued_message_put_back_to_hold_is_pushed_to_a_connected_agent(env):
    async def go():
        calls, gate = add_gated_route(env)
        await ok(env, "support_responsible_add", {"user_id": UID})
        d, _ = await rdaemon(env)
        mcp = await initialize(env)
        stream = httpx.AsyncClient(timeout=15)
        resp = await stream.send(stream.build_request("GET", f"{env.base}/mcp", headers=sse_headers(env, mcp)), stream=True)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: len(calls) == 1)  # the worker is busy sending m1
        await cmsg(d, "m2")
        await cmsg(d, "m3")
        st = env.relay.requests.store
        await ok(env, "support_responsible_remove", {"user_id": UID})  # nobody is responsible any more, m2 and m3 are still queued
        gate.set()
        await until(lambda: [m["bot_state"] for m in st.messages(rid)] == ["sent", "hold", "hold"])
        # agents mode again: a connected agent must be told, as it would have been had the message arrived in agents mode
        evs = await read_events(resp, 1)
        meta = evs[0]["data"]["params"]["_meta"]
        assert meta["it-support/event"] in ("request_message", "request_opened") and meta["it-support/request_id"] == rid
        assert meta["it-support/responsibles_missing"] is True
        assert [c["body"]["message_text"] for c in calls if c["body"]["event"] == "support_message"] == ["m1"]
        await stream.aclose()
        await d.close()
    run(go())


def test_a_queued_message_put_back_to_hold_triggers_the_webhook_notice_when_no_agent_is_connected(env):
    async def go():
        calls, gate = add_gated_route(env)
        await ok(env, "support_responsible_add", {"user_id": UID})
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: len(calls) == 1)
        await cmsg(d, "m2")
        await cmsg(d, "m3")
        st = env.relay.requests.store
        await ok(env, "support_responsible_remove", {"user_id": UID})
        gate.set()
        await until(lambda: [m["bot_state"] for m in st.messages(rid)] == ["sent", "hold", "hold"])
        await until(lambda: any(c["body"]["event"] == "support_request" and c["body"].get("request_id") == rid for c in calls))
        note = next(c["body"] for c in calls if c["body"]["event"] == "support_request" and c["body"].get("request_id") == rid)
        assert note["responsibles_missing"] is True and note["message_preview"] in ("m2", "m3")
        assert [c["body"]["message_text"] for c in calls if c["body"]["event"] == "support_message"] == ["m1"]
        await d.close()
    run(go())


# ================================================================== 4. queued messages of closed requests are not sent

def test_a_queued_message_of_a_closed_request_is_still_sent(env):
    async def go():
        calls, gate = add_gated_route(env)
        await ok(env, "support_responsible_add", {"user_id": UID})
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: len(calls) == 1)  # the worker is busy sending m1
        await cmsg(d, "m2")
        st = env.relay.requests.store
        assert user_msg_row(st, rid, "m2")["bot_state"] == "queued"
        await ok(env, "support_request_close", {"request_id": rid})  # closed before the worker reaches m2: accepted in bot mode, so it is sent anyway
        gate.set()
        await until(lambda: user_msg_row(st, rid, "m2")["bot_state"] == "sent")
        assert [c["body"]["message_text"] for c in calls if c["body"]["event"] == "support_message"] == ["m1", "m2"]
        assert user_msg_row(st, rid, "m1")["bot_state"] == "sent"
        await d.close()
    run(go())


def test_after_a_restart_queued_messages_of_closed_requests_are_sent_too(env_factory, tmp_path):
    from conftest import Env
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.notes = add_notify_route(env1)

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        a = await cmsg(d, "closed one", sid=sid_n(1))
        b = await cmsg(d, "open one", sid=sid_n(2))
        st = env1.relay.requests.store
        ra, rb = a["request_id"], b["request_id"]
        await until(lambda: [m["bot_state"] for m in st.messages(ra) + st.messages(rb)] == ["sent", "sent"])
        await ok(env1, "support_request_close", {"request_id": ra})
        await env1.stop_bot_worker()
        now = time.time()
        for r in (ra, rb):  # never attempted when the relay went down: no delivery id
            st.update_delivery(r, 1, "queued", now, bot_delivery_id=None, bot_first_at=None, bot_attempts=0)
        await d.close()
        return ra, rb

    ra, rb = run(first())
    env1.stop()
    env2 = Env(tmp_path / "restarted", settings={"bot_token": BOT_TOKEN, "data_dir": env1.settings.data_dir, "storage_dir": env1.settings.storage_dir, **HOOK_URL})
    (tmp_path / "restarted").mkdir(exist_ok=True)
    notes = add_notify_route(env2)
    env2.start()
    try:
        async def second():
            await until(lambda: len(ev(notes, "support_message")) >= 2)
            got = ev(notes, "support_message")
            assert sorted(g["message_id"] for g in got) == sorted([f"{ra}/1", f"{rb}/1"]), "both are sent after the restart: the closed request's too"
            st = env2.relay.requests.store
            await until(lambda: st.messages(rb)[0]["bot_state"] == "sent" and st.messages(ra)[0]["bot_state"] == "sent")
        run(second())
    finally:
        env2.stop()


# ================================================================== 5. a failure in the reply does not leave the request reopened

def test_journal_failure_in_a_reply_that_would_reopen_leaves_the_request_closed(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, SECRET)
        rid = a["request_id"]
        cv = cvid(pc_id, COMPANY, NAME)
        await until(lambda: len(ev(env.notes, "support_message")) == 1)
        await ok(env, "support_request_close", {"request_id": rid})
        await closed_frame_seen(d, rid)
        st = env.relay.requests.store
        n_states = len(d.request_states)
        jr = env.relay.journal
        orig = jr.append

        def selective(*args, **kw):  # only the line of the reply itself cannot be written (args: pc_name, pc_id, session, operator, event, detail)
            if args[4] == "REQUEST_MSG" and "dir=to_user" in args[5]:
                raise JournalError("disk full")
            return orig(*args, **kw)
        jr.append = selective
        try:
            r = await breply(env, rbody(cv, "the answer", reply_id="jfail-1"))
        finally:
            del jr.append
        assert r.status_code == 503 and r.json()["error"] == "journal_failed", r.text
        await asyncio.sleep(0.2)
        assert st.get(rid)["state"] == "closed" and st.get(rid)["closed_at"] is not None
        assert bot_rows(st, rid) == [] and d.replies == []
        assert [s for s in d.request_states[n_states:] if s["state"] == "open"] == [], "the tray was told the request is open"
        # the same reply_id can be retried and then really reopens
        again = await breply(env, rbody(cv, "the answer", reply_id="jfail-1"))
        assert again.status_code == 200 and again.json()["reopened"] is True and again.json()["duplicate"] is False, again.text
        assert st.get(rid)["state"] == "open" and [m["text"] for m in bot_rows(st, rid)] == ["the answer"] and len(d.replies) == 1
        await d.close()
    run(go())


def test_store_failure_in_a_reply_that_would_reopen_leaves_the_request_closed(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        a = await cmsg(d, SECRET)
        rid = a["request_id"]
        cv = cvid(pc_id, COMPANY, NAME)
        await until(lambda: len(ev(env.notes, "support_message")) == 1)
        await ok(env, "support_request_close", {"request_id": rid})
        await closed_frame_seen(d, rid)
        st = env.relay.requests.store
        n_states = len(d.request_states)
        db = sqlite3.connect(env.settings.data_dir / "support.sqlite3", timeout=10)
        db.execute("CREATE TRIGGER fail_support_msgs BEFORE INSERT ON support_request_messages WHEN NEW.sender='support' BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        db.commit()
        try:
            r = await breply(env, rbody(cv, "the answer", reply_id="sfail-1"))
            assert r.status_code == 503 and r.json()["error"] == "store_failed", r.text
            await asyncio.sleep(0.2)
            assert st.get(rid)["state"] == "closed" and bot_rows(st, rid) == [] and d.replies == []
            assert [s for s in d.request_states[n_states:] if s["state"] == "open"] == [], "the tray was told the request is open"
        finally:
            db.execute("DROP TRIGGER fail_support_msgs")
            db.commit()
            db.close()
        again = await breply(env, rbody(cv, "the answer", reply_id="sfail-1"))
        assert again.status_code == 200 and again.json()["reopened"] is True, again.text
        assert st.get(rid)["state"] == "open" and len(bot_rows(st, rid)) == 1
        await d.close()
    run(go())


# ================================================================== the cap of open requests per PC applies to a reopen

def test_a_reopen_over_the_open_requests_per_pc_limit_is_409(env_factory, monkeypatch):
    monkeypatch.setattr("it_support.requests.LONG_RUN_REFILL_S", 1e-6)  # the second user needs the PC's only long-run counter
    env = env_factory(settings={"bot_token": BOT_TOKEN, "request_max_open_per_pc": 1, **HOOK_URL})
    env.notes = add_notify_route(env)

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        st = env.relay.requests.store
        a = await cmsg(d, "first person", sid=sid_n(1), full_name="Анна Смирнова")
        await ok(env, "support_request_close", {"request_id": a["request_id"]})
        await closed_frame_seen(d, a["request_id"])
        b = await cmsg(d, "second person", sid=sid_n(2), full_name="Борис Иванов")  # the PC has one open request again: the limit
        assert b["ok"] is True and b["opened"] is True
        cv_a = cvid(pc_id, COMPANY, "Анна Смирнова", sid=sid_n(1))
        r = await breply(env, rbody(cv_a, "hello again", reply_id="cap-1"))
        assert r.status_code == 409 and r.json()["error"] == "conversation_closed", r.text
        assert st.get(a["request_id"])["state"] == "closed" and bot_rows(st, a["request_id"]) == [] and d.replies == []
        assert st.get(b["request_id"])["state"] == "open" and st.count_open(pc_id) == 1
        assert journal_lines(env, "REQUEST_REOPEN") == []
        # room again: the same reply_id goes through
        await ok(env, "support_request_close", {"request_id": b["request_id"]})
        r = await breply(env, rbody(cv_a, "hello again", reply_id="cap-1"))
        assert r.status_code == 200 and r.json()["reopened"] is True and r.json()["request_id"] == a["request_id"], r.text
        assert st.count_open(pc_id) == 1
        await d.close()
    run(go())


# ================================================================== 6. rename + ring trimming, echo ids, restart in agents mode

@pytest.fixture()
def small_ring_env(env_factory):
    """Bot endpoint on, webhook that records, and a ring of 2 messages per request."""
    e = env_factory(settings={"bot_token": BOT_TOKEN, "request_ring": 2, **HOOK_URL})
    e.notes = add_notify_route(e)
    return e


def test_reply_to_a_renamed_away_id_still_reaches_the_same_request_when_the_ring_dropped_its_messages(small_ring_env):
    env = small_ring_env

    async def go():
        await add_resp(env)
        d1, pc1 = await rdaemon(env, hostname="PC-ONE")
        d2, _ = await rdaemon(env, hostname="PC-TWO")
        st = env.relay.requests.store
        cv_x = cvid(pc1, COMPANY, NAME)
        old = await cmsg(d2, "pc two, older, under X", sid=SID2)  # another PC, an older request with the same name
        await ok(env, "support_request_close", {"request_id": old["request_id"]})
        await closed_frame_seen(d2, old["request_id"])
        await asyncio.sleep(0.05)
        a = await cmsg(d1, "pc one under X")
        rid = a["request_id"]
        for i in range(3):  # renamed X -> Y, the ring (2) drops every message that carried X
            await cmsg(d1, f"under Y {i}", full_name="Ольга Иванова")
        assert all(m["text"].startswith("under Y") for m in st.messages(rid))
        assert st.get(rid)["conversation_id"] != cv_x
        r = await breply(env, rbody(cv_x, "to the old topic", reply_id="ring-1"))
        assert r.status_code == 200, r.text
        assert r.json()["request_id"] == rid, "the reply went to a request of another PC"
        assert len(d1.replies) == 1 and d2.replies == []
        assert st.get(old["request_id"])["state"] == "closed" and bot_rows(st, old["request_id"]) == []
        await d1.close()
        await d2.close()
    run(go())


def test_echo_carries_the_topic_the_bot_replied_in_and_the_current_id_for_an_agent_reply(benv):
    env = benv

    async def go():
        await add_resp(env)
        d, pc_id = await rdaemon(env)
        cv_x = cvid(pc_id, COMPANY, NAME)
        a = await cmsg(d, "under X")
        rid = a["request_id"]
        await cmsg(d, "under Y", full_name="Ольга Иванова")
        cv_y = cvid(pc_id, COMPANY, "Ольга Иванова")
        assert env.relay.requests.store.get(rid)["conversation_id"] == cv_y
        r = await breply(env, rbody(cv_x, "bot, old topic", reply_id="echo-x"))
        assert r.status_code == 200, r.text
        await ok(env, "support_request_reply", {"request_id": rid, "text": "agent says", "kind": "ai"})
        await until(lambda: len(ev(env.notes, "support_reply")) == 2)
        await asyncio.sleep(0.2)
        by_text = {e["reply_text"]: e for e in ev(env.notes, "support_reply")}
        assert by_text["bot, old topic"]["conversation_id"] == cv_x
        assert by_text["agent says"]["conversation_id"] == cv_y
        await d.close()
    run(go())


def test_after_a_restart_in_agents_mode_queued_messages_moved_to_hold_are_announced_to_the_agents(env_factory, tmp_path):
    """No MCP session survives a restart, so there is nobody to push to at start; what the agents get is the webhook notice (and the
    request in the list, as an open request nobody answered)."""
    from conftest import Env
    env1 = env_factory(settings={})  # no webhook, nobody responsible: agents mode

    async def first():
        d, _ = await rdaemon(env1)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await env1.stop_bot_worker()
        env1.relay.requests.store.set_bot_state(rid, 1, "queued", time.time())  # never attempted when the relay went down
        await d.close()
        return rid

    rid = run(first())
    env1.stop()
    (tmp_path / "restarted").mkdir(exist_ok=True)
    env2 = Env(tmp_path / "restarted", settings={"data_dir": env1.settings.data_dir, "storage_dir": env1.settings.storage_dir})
    notes = add_notify_route(env2)
    env2.start()
    try:
        async def second():
            st = env2.relay.requests.store
            await until(lambda: st.messages(rid)[0]["bot_state"] == "hold" and ev(notes, "support_request"))
            n = ev(notes, "support_request")
            assert [e["request_id"] for e in n] == [rid] and n[0]["reason"] == "opened"
        run(second())
    finally:
        env2.stop()
