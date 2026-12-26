# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Redelivery of the relay's bot-mode webhook events, written from the settled decisions only.

Covers `support_message` AND `support_reply` (echo) events: the persisted retry schedule, one strict queue per request, the retryable and
final statuses, the 24 h horizon, the manual `support_delivery_resend` tool, the same message_id / delivery_id on every attempt, closed
requests, agents mode, and the migration of an existing database. Real uvicorn through `env_factory`, the fake daemon as the tray service,
a fake webhook whose answer a rule decides. The conftest shrinks the in-call and the long waits to milliseconds; a test that needs a wait
that is really long (a parked retry, a restart in the middle of it) sets its own."""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time

import httpx
import pytest
from fastapi import Request
from fastapi.responses import JSONResponse

from conftest import OP_ALICE, run
from it_support import mcp_tools, notify as notify_mod, support_bot
from it_support.notify import Notifier
from it_support.state import Store
from test_jobs import until
from test_requests import ok, rdaemon, tool
from test_support_bot_topics import BOT_TOKEN, HOOK_URL, NAME, UID, add_resp, cmsg, cvid, COMPANY, sid_n  # noqa: F401

LONG = 3600.0


# ------------------------------------------------------------------ the fake receiver

class Rx:
    """The webhook receiver: `rule(body) -> status` decides every answer (default 200); every call is recorded."""

    def __init__(self, env) -> None:
        self.calls: list[dict] = []
        self.rule = lambda body: 200

        @env.hook.post("/notify")
        async def notify(request: Request):
            raw = await request.body()
            body = json.loads(raw)
            status = self.rule(body)
            self.calls.append({"body": body, "headers": dict(request.headers), "status": status, "t": time.time()})
            return JSONResponse({"ok": status < 400}, status_code=status)

    def of(self, message_id: str) -> list[dict]:
        return [c for c in self.calls if c["body"].get("message_id") == message_id]

    def delivered(self, message_id: str) -> list[dict]:
        return [c for c in self.of(message_id) if c["status"] == 200]

    def order(self) -> list[str]:
        """message_id of every 2xx delivery, in the order the receiver got them."""
        return [c["body"]["message_id"] for c in self.calls if c["status"] == 200]

    def events(self, name: str) -> list[dict]:
        return [c["body"] for c in self.calls if c["body"]["event"] == name]


def text_of(body: dict) -> str:
    return body.get("message_text") or body.get("reply_text") or ""


def park(monkeypatch) -> None:
    """After the in-call attempts a failing event waits an hour: it stays `retrying` for the whole test."""
    monkeypatch.setattr(support_bot, "BOT_RETRY_EXTRA_S", (LONG,))
    monkeypatch.setattr(support_bot, "BOT_RETRY_REPEAT_S", LONG)


@pytest.fixture()
def renv(env_factory):
    """A relay in bot mode capable (bot token, webhook configured); `.rx` is the receiver."""
    e = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    e.rx = Rx(e)
    return e


def store(env):
    return env.relay.requests.store


def states(env, rid) -> list[str | None]:
    return [m["bot_state"] for m in store(env).messages(rid)]


def row(env, rid, mid) -> dict:
    return dict(next(m for m in store(env).messages(rid) if m["id"] == mid))


def is_parked(env, rid, mid=1) -> bool:
    """`retrying` with the long wait (see `park`): the in-call attempts are over, nothing is due for an hour."""
    r = row(env, rid, mid)
    return r["bot_state"] == "retrying" and bool(r["bot_next_at"]) and r["bot_next_at"] > time.time() + LONG / 2


def audits(caplog, event) -> list[dict]:
    out = []
    for r in caplog.records:
        try:
            d = json.loads(r.getMessage())
        except ValueError:
            continue
        if isinstance(d, dict) and d.get("event") == event:
            out.append(d)
    return out


async def settle(seconds: float = 0.4) -> None:
    await asyncio.sleep(seconds)


async def reply(env, rid, text, close=False, user=OP_ALICE):
    return await ok(env, "support_request_reply", {"request_id": rid, "text": text, "kind": "ai", **({"close": True} if close else {})}, user=user)


async def two_users(env):
    """Two connected PCs (two daemons): the caller sends one message from each."""
    d1, _ = await rdaemon(env)
    d2, _ = await rdaemon(env)
    return d1, d2


# ------------------------------------------------------------------ the schedule and the constants

def test_constants_and_schedule_function(renv, monkeypatch):
    # the production values are the settled ones (the autouse fixture only shrinks EXTRA / REPEAT / the Notifier delays)
    assert support_bot.BOT_HORIZON_S == 86400.0
    assert support_bot.BotLink._now() == pytest.approx(time.time(), abs=2)
    monkeypatch.setattr(notify_mod, "RETRY_DELAYS_S", (0, 10, 30))
    monkeypatch.setattr(support_bot, "BOT_RETRY_EXTRA_S", (60, 120, 300, 900, 1800))
    monkeypatch.setattr(support_bot, "BOT_RETRY_REPEAT_S", 3600.0)
    bot = renv.relay.requests.bot
    # after 1, 2, 3 attempts: 10 s, 30 s (the in-call schedule), then 1, 2, 5, 15, 30 min, then hourly
    got = [bot.retry_delay(n) for n in range(1, 13)]
    assert got == [10, 30, 60, 120, 300, 900, 1800, 3600, 3600, 3600, 3600, 3600]


# ------------------------------------------------------------------ retryable and final answers

@pytest.mark.parametrize("status", [408, 429, 500, 502, 503, 504])
def test_retryable_status_goes_on_retrying_with_the_same_ids_until_it_succeeds(renv, status):
    env, rx = renv, renv.rx
    rx.rule = lambda b: status

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "hello")
        rid = a["request_id"]
        await until(lambda: len(rx.calls) >= 6)  # more than the three in-call attempts
        assert states(env, rid)[0] in ("retrying", "sending") and row(env, rid, 1)["bot_state"] != "failed"
        rx.rule = lambda b: 200
        await until(lambda: states(env, rid) == ["sent"])
        ids = {c["body"]["delivery_id"] for c in rx.calls}
        assert len(ids) == 1 and {c["headers"]["x-it-support-delivery"] for c in rx.calls} == ids
        assert {c["body"]["message_id"] for c in rx.calls} == {f"{rid}/1"}
        assert row(env, rid, 1)["bot_delivery_id"] == ids.pop()
        await d.close()
    run(go())


@pytest.mark.parametrize("status", [301, 302, 400, 401, 403, 404, 409, 410, 413, 422])
def test_any_other_4xx_and_3xx_is_final_at_once_and_the_queue_moves_on(renv, status):
    env, rx = renv, renv.rx
    rx.rule = lambda b: status if text_of(b) == "refused" else 200

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "refused")
        rid = a["request_id"]
        await cmsg(d, "next")
        await until(lambda: states(env, rid) == ["failed", "sent"])
        await settle()
        assert len(rx.of(f"{rid}/1")) == 1  # never retried
        assert len(rx.delivered(f"{rid}/2")) == 1
        lst = await ok(env, "support_responsibles_list", {})
        assert lst["failed"] == 1 and lst["retrying"] == 0 and lst["held"] == 0
        await d.close()
    run(go())


@pytest.mark.parametrize("fault", ["connect", "timeout"])
def test_network_errors_and_timeouts_are_retried(renv, fault):
    env = renv
    seen: list[dict] = []
    flags = {"up": False}

    async def handler(request: httpx.Request) -> httpx.Response:
        if not flags["up"]:
            seen.append({"up": False})
            if fault == "connect":
                raise httpx.ConnectError("refused", request=request)
            await asyncio.sleep(2)
        body = json.loads(request.content)
        seen.append({"up": True, "body": body})
        return httpx.Response(200, json={"ok": True})

    env.relay.notifier = Notifier("http://hook/notify", "test-secret", transport=httpx.MockTransport(handler), timeout=0.1)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "hello")
        rid = a["request_id"]
        await until(lambda: len(seen) >= 4)
        assert states(env, rid)[0] in ("retrying", "sending")
        flags["up"] = True
        await until(lambda: states(env, rid) == ["sent"])
        got = [s["body"] for s in seen if s["up"]]
        assert len(got) == 1 and got[0]["message_id"] == f"{rid}/1" and got[0]["delivery_id"] == row(env, rid, 1)["bot_delivery_id"]
        await d.close()
    run(go())


def test_5xx_past_the_in_call_attempts_waits_the_long_backoff_and_later_succeeds(renv, monkeypatch):
    env, rx = renv, renv.rx
    monkeypatch.setattr(support_bot, "BOT_RETRY_EXTRA_S", (0.6, 0.6))
    monkeypatch.setattr(support_bot, "BOT_RETRY_REPEAT_S", 0.6)
    rx.rule = lambda b: 500 if len(rx.calls) <= 3 else 200  # the first four attempts fail (index counts the call being recorded)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "hello")
        rid = a["request_id"]
        await until(lambda: len(rx.calls) == 3)
        await until(lambda: states(env, rid) == ["retrying"])
        r = row(env, rid, 1)
        assert r["bot_attempts"] == 3 and r["bot_delivery_id"] and r["bot_first_at"]
        assert 0.45 <= r["bot_next_at"] - r["bot_at"] <= 0.75  # the first wait after the in-call part
        await settle(0.3)
        assert len(rx.calls) == 3  # nothing before it is due
        await until(lambda: states(env, rid) == ["sent"], timeout=8)
        assert [c["status"] for c in rx.calls] == [500, 500, 500, 500, 200]
        assert rx.calls[3]["t"] - rx.calls[2]["t"] >= 0.5
        assert len({c["body"]["delivery_id"] for c in rx.calls}) == 1
        assert row(env, rid, 1)["bot_attempts"] == 5 and row(env, rid, 1)["bot_next_at"] is None
        await d.close()
    run(go())


# ------------------------------------------------------------------ strict order per request

def test_final_4xx_on_event_3_while_4_waits_event_4_goes_on(renv, caplog):
    env, rx = renv, renv.rx
    mode = {"m3": 500}
    rx.rule = lambda b: mode["m3"] if text_of(b) == "m3" else 200

    async def go():
        with caplog.at_level(logging.INFO, logger="support.audit"):
            await add_resp(env)
            d, _ = await rdaemon(env)
            a = await cmsg(d, "m1")
            rid = a["request_id"]
            for t in ("m2", "m3", "m4"):
                await cmsg(d, t)
            await until(lambda: states(env, rid)[:3] == ["sent", "sent", "retrying"] and len(rx.of(f"{rid}/3")) >= 4)
            await settle()
            assert states(env, rid)[3] == "queued" and rx.of(f"{rid}/4") == []  # 4 waits behind the retrying 3
            mode["m3"] = 400
            await until(lambda: states(env, rid) == ["sent", "sent", "failed", "sent"])
            n3 = len(rx.of(f"{rid}/3"))
            await settle()
            assert len(rx.of(f"{rid}/3")) == n3 and rx.of(f"{rid}/3")[-1]["status"] == 400  # no retry after the 4xx
            assert len(rx.delivered(f"{rid}/4")) == 1
            await d.close()
    run(go())
    notices = {n["msg_id"]: n for n in audits(caplog, "support_message_notice")}
    assert notices[3]["result"] == "failed" and notices[3]["attempts"] >= 4
    assert notices[4]["result"] == "ok" and notices[1]["result"] == "ok"
    assert len(audits(caplog, "support_message_notice")) == 4  # only the final result of each event is audited


def test_later_messages_never_overtake_a_retrying_one_and_a_reply_echo_waits_behind_it(renv):
    env, rx = renv, renv.rx
    gate = {"open": False}
    rx.rule = lambda b: 200 if gate["open"] or not b["message_id"].endswith("/1") else 500

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "stuck")
        rid = a["request_id"]
        await until(lambda: len(rx.calls) >= 4)
        await reply(env, rid, "the echo")                  # msg 2: a reply echo
        await cmsg(d, "later")                             # msg 3
        await settle(0.6)
        assert {c["body"]["message_id"] for c in rx.calls} == {f"{rid}/1"}  # neither the echo nor the later message got through
        assert states(env, rid)[0] in ("retrying", "sending") and states(env, rid)[1:] == ["queued", "queued"]
        gate["open"] = True
        await until(lambda: states(env, rid) == ["sent", "sent", "sent"])
        assert rx.order() == [f"{rid}/1", f"{rid}/2", f"{rid}/3"]
        assert [c["body"]["event"] for c in rx.calls if c["status"] == 200] == ["support_message", "support_reply", "support_message"]
        await d.close()
    run(go())


def test_a_retrying_reply_echo_holds_back_the_next_user_message(renv):
    env, rx = renv, renv.rx
    gate = {"open": False}
    rx.rule = lambda b: 500 if b["event"] == "support_reply" and not gate["open"] else 200

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["sent"])
        await reply(env, rid, "the echo")                  # msg 2
        await until(lambda: states(env, rid)[1] == "retrying")
        await cmsg(d, "m3")                                # msg 3
        await settle(0.6)
        assert rx.of(f"{rid}/3") == [] and states(env, rid)[2] == "queued"
        assert len(rx.of(f"{rid}/2")) >= 4
        gate["open"] = True
        await until(lambda: states(env, rid) == ["sent", "sent", "sent"])
        assert rx.order() == [f"{rid}/1", f"{rid}/2", f"{rid}/3"]
        ids = {c["body"]["delivery_id"] for c in rx.of(f"{rid}/2")}
        assert len(ids) == 1  # the echo kept ONE delivery id over all its attempts
        await d.close()
    run(go())


def test_another_request_is_not_blocked_by_a_stuck_one(renv):
    env, rx = renv, renv.rx
    gate = {"open": False}
    rx.rule = lambda b: 500 if text_of(b) in ("stuck-a", "later-a") and not gate["open"] else 200

    async def go():
        await add_resp(env)
        d1, d2 = await two_users(env)
        a = await cmsg(d1, "stuck-a")
        ra = a["request_id"]
        b = await cmsg(d2, "free-b", full_name="Другой Пользователь")
        rb = b["request_id"]
        assert ra != rb
        await cmsg(d1, "later-a")
        await cmsg(d2, "free-b2", full_name="Другой Пользователь")
        await reply(env, rb, "echo for b")
        await until(lambda: states(env, rb) == ["sent", "sent", "sent"])
        assert states(env, ra)[0] in ("retrying", "sending") and states(env, ra)[1] == "queued"  # A is still stuck, in order
        assert rx.of(f"{ra}/2") == []
        assert rx.order() == [f"{rb}/1", f"{rb}/2", f"{rb}/3"]
        gate["open"] = True
        await until(lambda: states(env, ra) == ["sent", "sent"])
        assert [m for m in rx.order() if m.startswith(ra)] == [f"{ra}/1", f"{ra}/2"]
        await d1.close()
        await d2.close()
    run(go())


# ------------------------------------------------------------------ the 24 h horizon

def test_horizon_ends_in_failed_and_the_queue_moves_on(renv, monkeypatch, caplog):
    env, rx = renv, renv.rx
    monkeypatch.setattr(support_bot, "BOT_HORIZON_S", 0.4)
    rx.rule = lambda b: 500 if text_of(b) == "doomed" else 200

    async def go():
        with caplog.at_level(logging.INFO, logger="support.audit"):
            await add_resp(env)
            d, _ = await rdaemon(env)
            a = await cmsg(d, "doomed")
            rid = a["request_id"]
            await cmsg(d, "after")
            await until(lambda: states(env, rid) == ["failed", "sent"], timeout=8)
            first, last = rx.of(f"{rid}/1")[0]["t"], rx.of(f"{rid}/1")[-1]["t"]
            assert last - first >= 0.25  # it kept trying for the horizon (not just the three in-call attempts)
            assert len(rx.of(f"{rid}/1")) > 3
            n = len(rx.of(f"{rid}/1"))
            await settle()
            assert len(rx.of(f"{rid}/1")) == n  # and stopped for good
            assert row(env, rid, 1)["bot_next_at"] is None
            lst = await ok(env, "support_responsibles_list", {})
            assert lst["failed"] == 1 and lst["retrying"] == 0
            await d.close()
    run(go())
    fin = [n for n in audits(caplog, "support_message_notice") if n["msg_id"] == 1]
    assert len(fin) == 1 and fin[0]["result"] == "failed" and fin[0]["attempts"] > 3


def test_horizon_counts_from_the_persisted_first_attempt(renv, monkeypatch):
    """24 h after the first attempt (real constant, the stored time moved back): the event is failed and the request's queue moves on."""
    env, rx = renv, renv.rx
    park(monkeypatch)
    rx.rule = lambda b: 500 if text_of(b) == "doomed" else 200

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "doomed")
        rid = a["request_id"]
        await until(lambda: is_parked(env, rid))
        await cmsg(d, "after")
        await settle(0.3)
        assert states(env, rid) == ["retrying", "queued"]
        now = time.time()
        r = row(env, rid, 1)
        assert store(env).update_delivery(rid, 1, "retrying", now, bot_first_at=now - 86400.0 - 5, bot_next_at=now)
        env.relay.requests.bot.kick()
        await until(lambda: states(env, rid) == ["failed", "sent"])
        assert row(env, rid, 1)["bot_delivery_id"] == r["bot_delivery_id"]
        await d.close()
    run(go())


def test_the_next_attempt_beyond_the_horizon_is_not_waited_for(renv, monkeypatch):
    """The wait that would end after the horizon is not started: the event fails when the last attempt before it returns."""
    env, rx = renv, renv.rx
    monkeypatch.setattr(support_bot, "BOT_HORIZON_S", 1.0)
    monkeypatch.setattr(support_bot, "BOT_RETRY_EXTRA_S", (LONG,))
    monkeypatch.setattr(support_bot, "BOT_RETRY_REPEAT_S", LONG)
    rx.rule = lambda b: 500

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "hello")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["failed"])
        assert len(rx.calls) == 3
        await d.close()
    run(go())


# ------------------------------------------------------------------ restart

def _restart(env1, tmp_path, name="restarted"):
    from conftest import Env
    env2 = Env(tmp_path / name, settings={"bot_token": BOT_TOKEN, "data_dir": env1.settings.data_dir, "storage_dir": env1.settings.storage_dir, **HOOK_URL})
    (tmp_path / name).mkdir(exist_ok=True)
    env2.tokens = dict(env1.tokens)  # the operators live in the same auth store
    env2.rx = Rx(env2)  # the receiver is ready BEFORE the relay starts: the recovery sends at startup
    return env2


def test_restart_in_the_middle_of_a_retry_wait_keeps_the_schedule_and_resends_the_same_delivery(env_factory, tmp_path, monkeypatch):
    park(monkeypatch)
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    rx1 = env1.rx = Rx(env1)
    rx1.rule = lambda b: 500

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        a = await cmsg(d, "wait for me")
        await cmsg(d, "behind")
        rid = a["request_id"]
        await until(lambda: is_parked(env1, rid) and states(env1, rid)[1] == "queued")
        r = row(env1, rid, 1)
        await d.close()
        return rid, r

    rid, before = run(first())
    assert len(rx1.calls) == 3 and before["bot_next_at"] > time.time() + 3000 and before["bot_attempts"] == 3
    env1.stop()
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        async def second():
            await settle(0.6)
            after = row(env2, rid, 1)  # nothing is due: nothing was sent, the schedule is as it was
            assert env2.rx.calls == [] and after["bot_state"] == "retrying"
            assert after["bot_next_at"] == before["bot_next_at"] and after["bot_delivery_id"] == before["bot_delivery_id"]
            assert after["bot_first_at"] == before["bot_first_at"] and after["bot_attempts"] == 3
            assert states(env2, rid) == ["retrying", "queued"]
            now = time.time()  # the wait is over
            assert store(env2).update_delivery(rid, 1, "retrying", now, bot_next_at=now)
            env2.relay.requests.bot.kick()
            await until(lambda: states(env2, rid) == ["sent", "sent"])
            got = env2.rx.calls
            assert [c["body"]["message_id"] for c in got] == [f"{rid}/1", f"{rid}/2"]
            assert got[0]["body"]["delivery_id"] == before["bot_delivery_id"] == got[0]["headers"]["x-it-support-delivery"]
            assert got[0]["body"]["message_text"] == "wait for me" and got[1]["body"]["delivery_id"] != before["bot_delivery_id"]
        run(second())
    finally:
        env2.stop()


def test_restart_with_a_retry_that_is_due_sends_it_at_startup(env_factory, tmp_path, monkeypatch):
    park(monkeypatch)
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)
    env1.rx.rule = lambda b: 500

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: is_parked(env1, rid))
        await env1.stop_bot_worker()
        r = row(env1, rid, 1)
        now = time.time()
        store(env1).update_delivery(rid, 1, "retrying", now, bot_next_at=now + 1.0)  # due about one second from now
        await d.close()
        return rid, r["bot_delivery_id"]

    rid, did = run(first())
    env1.stop()
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        run(until(lambda: states(env2, rid) == ["sent"], timeout=8))
        assert [(c["body"]["message_id"], c["body"]["delivery_id"]) for c in env2.rx.calls] == [(f"{rid}/1", did)]
    finally:
        env2.stop()


def test_an_event_sending_at_restart_is_resent_with_its_delivery_id(env_factory, tmp_path, caplog):
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env1, rid) == ["sent"])
        await reply(env1, rid, "the echo")
        await cmsg(d, "m3")
        await until(lambda: states(env1, rid) == ["sent", "sent", "sent"])
        await env1.stop_bot_worker()
        now = time.time()
        # the relay died in the middle of attempts at messages 1 and 2: the outcome is unknown
        assert store(env1).update_delivery(rid, 1, "sending", now, bot_delivery_id="dlv-user-1", bot_first_at=now - 5, bot_attempts=1)
        assert store(env1).update_delivery(rid, 2, "sending", now, bot_delivery_id="dlv-echo-2", bot_first_at=now - 5, bot_attempts=1)
        store(env1).update_delivery(rid, 3, "queued", now)  # never attempted
        store(env1).update_delivery(rid, 3, "queued", now, bot_delivery_id=None)
        await d.close()
        return rid

    rid = run(first())
    env1.stop()
    env2 = _restart(env1, tmp_path)
    with caplog.at_level(logging.INFO, logger="support.audit"):
        env2.start()
    try:
        run(until(lambda: states(env2, rid) == ["sent", "sent", "sent"], timeout=8))
        got = env2.rx.calls
        assert [c["body"]["message_id"] for c in got] == [f"{rid}/1", f"{rid}/2", f"{rid}/3"]  # in order
        assert [c["body"]["event"] for c in got] == ["support_message", "support_reply", "support_message"]
        assert got[0]["body"]["delivery_id"] == "dlv-user-1" and got[1]["body"]["delivery_id"] == "dlv-echo-2"
        assert got[0]["headers"]["x-it-support-delivery"] == "dlv-user-1"
        assert got[0]["body"]["message_text"] == "m1" and got[1]["body"]["reply_text"] == "the echo" and got[2]["body"]["message_text"] == "m3"
        assert len(got) == 3
        rec = audits(caplog, "support_bot_recovered")
        assert len(rec) == 1 and rec[0]["resent"] == 2
    finally:
        env2.stop()


def test_closed_request_with_an_event_sending_at_restart_is_still_resent(env_factory, tmp_path):
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env1, rid) == ["sent"])
        await reply(env1, rid, "goodbye", close=True)
        await until(lambda: states(env1, rid) == ["sent", "sent"])
        await env1.stop_bot_worker()
        now = time.time()
        store(env1).update_delivery(rid, 2, "sending", now, bot_delivery_id="dlv-bye", bot_first_at=now - 2, bot_attempts=1)
        await d.close()
        return rid

    rid = run(first())
    env1.stop()
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        run(until(lambda: states(env2, rid) == ["sent", "sent"], timeout=8))
        got = env2.rx.calls
        assert len(got) == 1 and got[0]["body"]["event"] == "support_reply" and got[0]["body"]["delivery_id"] == "dlv-bye"
        assert got[0]["body"]["closed"] is True
    finally:
        env2.stop()


# ------------------------------------------------------------------ closed requests

def test_request_closed_while_retrying_still_delivers_and_a_message_that_waited_behind_it_is_sent_too(renv):
    env, rx = renv, renv.rx
    gate = {"open": False}
    rx.rule = lambda b: 200 if gate["open"] else 500

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "attempted")
        rid = a["request_id"]
        await until(lambda: len(rx.calls) >= 4)
        await cmsg(d, "waited behind it")
        await ok(env, "support_request_close", {"request_id": rid})
        await settle(0.3)
        assert states(env, rid)[0] in ("retrying", "sending") and states(env, rid)[1] == "queued"
        gate["open"] = True
        await until(lambda: states(env, rid) == ["sent", "sent"])
        await settle()
        assert len(rx.delivered(f"{rid}/1")) == 1 and len(rx.delivered(f"{rid}/2")) == 1
        assert rx.order() == [f"{rid}/1", f"{rid}/2"]
        assert rx.delivered(f"{rid}/1")[0]["body"]["delivery_id"] == rx.calls[0]["body"]["delivery_id"]
        await d.close()
    run(go())


def test_a_never_attempted_message_accepted_in_bot_mode_is_sent_after_its_request_closed(renv):
    """Decision A: a message accepted in bot mode (stored `queued`, `bot_accepted=1`) is ALWAYS sent, also when its request closed before the
    worker reached it, and also when no retry was in front of it."""
    env, rx = renv, renv.rx

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["sent"])
        await ok(env, "support_request_close", {"request_id": rid})
        # a message that was stored `queued` just before the close and never reached the worker (a request that is closed: the daemon would refuse it)
        st = store(env)
        req = st.get(rid)
        st.add_user_message(request_id=rid, opened=False, pc_id=req["pc_id"], pc_name=req["pc_name"], sid=req["user_sid"], login=req["windows_login"],
                            full_name=req["full_name"], company=req["company"], text="late", cmid="late-1", now=time.time(),
                            ack={"t": "request_ack", "cmid": "late-1", "ok": True, "request_id": rid, "msg_id": 0, "at": "x", "opened": False, "state": "closed"},
                            bot_enabled=True)
        assert row(env, rid, 2)["bot_accepted"] == 1
        env.relay.requests.bot.kick()
        await until(lambda: states(env, rid) == ["sent", "sent"])
        assert len(rx.delivered(f"{rid}/2")) == 1 and rx.delivered(f"{rid}/2")[0]["body"]["message_text"] == "late"
        await d.close()
    run(go())


def test_user_message_behind_a_retrying_head_is_sent_before_the_closing_reply_echo(renv):
    """Review fix: msg 2 retrying (5xx), the user writes msg 3 (waits behind it), an agent replies with close=true (echo msg 4). When the receiver
    is back the bot gets 2, 3 (the message the closing reply answered) and 4, in this order, each once."""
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
        await until(lambda: len(rx.of(f"{rid}/2")) >= 4)
        await cmsg(d, "m3 waits behind m2")
        out = await reply(env, rid, "bye", close=True)
        assert out["state"] == "closed"
        await settle(0.3)
        # read once: the worker flips message 2 between retrying and sending
        st = states(env, rid)
        assert st[1] in ("retrying", "sending") and st[2:] == ["queued", "queued"]
        assert rx.of(f"{rid}/3") == [] and rx.of(f"{rid}/4") == []
        gate["open"] = True
        await until(lambda: states(env, rid) == ["sent", "sent", "sent", "sent"])
        await settle()
        assert rx.order() == [f"{rid}/1", f"{rid}/2", f"{rid}/3", f"{rid}/4"]
        assert [len(rx.delivered(f"{rid}/{i}")) for i in (1, 2, 3, 4)] == [1, 1, 1, 1]
        assert rx.delivered(f"{rid}/4")[0]["body"]["closed"] is True
        await d.close()
    run(go())


def test_restart_sends_a_queued_message_of_a_closed_request_behind_a_retrying_head(env_factory, tmp_path):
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
        await cmsg(d, "m3")
        await until(lambda: states(env1, rid) == ["sent", "sent", "sent"])
        st = store(env1)
        await env1.stop_bot_worker()
        now = time.time()
        # the state the relay was left in: m2 retrying (parked for an hour), m3 queued behind it, then the request was closed
        st.update_delivery(rid, 2, "retrying", now, bot_delivery_id="dlv-2", bot_first_at=now - 5, bot_attempts=3, bot_next_at=now - 1)
        st.update_delivery(rid, 3, "queued", now, bot_delivery_id=None, bot_first_at=None, bot_attempts=0)
        await ok(env1, "support_request_close", {"request_id": rid})
        await d.close()
        return rid

    rid = run(first())
    env1.stop()
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        run(until(lambda: states(env2, rid) == ["sent", "sent", "sent"], timeout=8))
        got = [c["body"] for c in env2.rx.calls]
        assert [g["message_id"] for g in got] == [f"{rid}/2", f"{rid}/3"] and got[0]["delivery_id"] == "dlv-2"
    finally:
        env2.stop()


def test_echo_of_a_closing_reply_arrives_after_the_request_is_closed(renv):
    env, rx = renv, renv.rx
    gate = {"open": False}
    rx.rule = lambda b: 500 if b["event"] == "support_reply" and not gate["open"] else 200

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["sent"])
        out = await reply(env, rid, "bye", close=True)
        assert out["state"] == "closed"
        await until(lambda: len(rx.of(f"{rid}/2")) >= 4)
        assert states(env, rid)[1] in ("retrying", "sending")
        lst = await ok(env, "support_responsibles_list", {})
        assert lst["failed"] == 0 and lst["retrying"] == 0  # counts are of OPEN requests only
        gate["open"] = True
        await until(lambda: states(env, rid) == ["sent", "sent"])
        got = rx.delivered(f"{rid}/2")
        assert len(got) == 1 and got[0]["body"]["closed"] is True and got[0]["body"]["reply_text"] == "bye"
        assert got[0]["body"]["delivery_id"] == rx.of(f"{rid}/2")[0]["body"]["delivery_id"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ review fixes

def test_retrying_message_parked_by_bot_mode_ending_is_sent_after_the_flush_with_a_fresh_schedule(renv, monkeypatch):
    """A `retrying` message goes to `hold` when bot mode ends: its first-attempt time, attempts and backlog schedule are cleared (the delivery
    id stays), so after the flush it is really POSTed (even past the old 24 h horizon) with the same delivery id, not failed unsent."""
    env, rx = renv, renv.rx
    park(monkeypatch)
    gate = {"open": False}
    rx.rule = lambda b: 200 if gate["open"] else 500

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: is_parked(env, rid))
        before = row(env, rid, 1)
        assert before["bot_first_at"] and before["bot_attempts"] >= 3
        await ok(env, "support_responsible_remove", {"user_id": UID})
        await until(lambda: states(env, rid) == ["hold"])
        held = row(env, rid, 1)
        assert held["bot_first_at"] is None and held["bot_next_at"] is None and not held["bot_attempts"]
        assert held["bot_delivery_id"] == before["bot_delivery_id"]
        # the old first attempt is long past the horizon (as if the flush came 25 h later): the leftovers must not count
        assert store(env).update_delivery(rid, 1, "hold", time.time(), bot_first_at=time.time() - 25 * 3600.0)
        n = len(rx.of(f"{rid}/1"))
        gate["open"] = True
        r = await add_resp(env)
        assert r["backlog"] == 1
        await until(lambda: states(env, rid) == ["sent"])
        assert len(rx.of(f"{rid}/1")) == n + 1  # a real POST, not a silent failure
        assert rx.delivered(f"{rid}/1")[0]["body"]["delivery_id"] == before["bot_delivery_id"]
        await d.close()
    run(go())


def test_error_before_sending_still_sets_a_horizon_and_the_closed_request_does_not_hang_the_worker(renv, monkeypatch):
    """`_attempt` raises before the event is `sending`: the event is `retrying` WITH a first-attempt time (a horizon), and when its request
    is closed meanwhile the event stays in the queue (a message accepted in bot mode is always sent) and is delivered once the error is gone."""
    env, rx = renv, renv.rx
    park(monkeypatch)
    bot = env.relay.requests.bot
    real = support_bot.BotLink._responsible_ids
    broken = {"on": True}

    def flaky(self, *args):
        if broken["on"]:
            raise sqlite3.OperationalError("transient")
        return real(self, *args)
    monkeypatch.setattr(support_bot.BotLink, "_responsible_ids", flaky)
    monkeypatch.setattr(support_bot, "BOT_ERROR_RETRY_S", 0.2)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["retrying"])
        r = row(env, rid, 1)
        assert r["bot_first_at"] is not None and r["bot_delivery_id"] is None  # a horizon, though nothing was ever sent
        assert rx.calls == []
        await ok(env, "support_request_close", {"request_id": rid})
        await settle(0.5)  # several 0.2 s error turns: the event loop is alive, the event is still waiting, nothing was sent
        assert states(env, rid) == ["retrying"] and rx.calls == []
        broken["on"] = False
        await until(lambda: states(env, rid) == ["sent"])
        assert len(rx.delivered(f"{rid}/1")) == 1
        await d.close()
    run(go())


def test_worker_yields_when_a_head_settles_without_awaiting(monkeypatch):
    """Whatever `_step` returns, `_run` gives the event loop a turn: a head that never changes state must not freeze the relay."""
    ticks = {"n": 0}

    async def spin(self):
        ticks["n"] += 1
        return 0.0
    monkeypatch.setattr(support_bot.BotLink, "_step", spin)

    async def go():
        bot = support_bot.BotLink(None)
        bot.start()
        await asyncio.sleep(0.05)  # would never return if `_run` did not yield
        assert ticks["n"] > 1
        await bot.stop()
    run(go())


def test_a_failed_echo_meta_write_does_not_stall_the_requests_queue(renv, monkeypatch):
    """`set_echo_meta` raises: the reservation is still released, so the echo and the next user message of the request are delivered."""
    env, rx = renv, renv.rx

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["sent"])
        st = store(env)
        real = st.set_echo_meta
        calls = {"n": 0}

        def boom(*a, **k):
            calls["n"] += 1
            raise sqlite3.OperationalError("disk")
        monkeypatch.setattr(st, "set_echo_meta", boom)
        await reply(env, rid, "the echo")
        assert calls["n"] == 1
        assert not env.relay.requests.bot._reserved
        monkeypatch.setattr(st, "set_echo_meta", real)
        await cmsg(d, "m3")
        await until(lambda: states(env, rid) == ["sent", "sent", "sent"], timeout=8)
        assert [c["body"]["message_id"] for c in rx.calls if c["status"] == 200] == [f"{rid}/1", f"{rid}/2", f"{rid}/3"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ the manual tool

def test_tool_is_registered_with_the_settled_metadata():
    names = [t["name"] for t in mcp_tools.TOOLS]
    assert names.index("support_delivery_resend") == names.index("support_responsible_remove") + 1
    t = next(t for t in mcp_tools.TOOLS if t["name"] == "support_delivery_resend")
    schema = t["inputSchema"]
    assert schema.get("additionalProperties") is False and set(schema["properties"]) == {"request_id"} and not schema.get("required")


def test_resend_all_open_then_by_request_id_with_the_same_ids(renv, caplog):
    env, rx = renv, renv.rx
    gate = {"open": False}
    rx.rule = lambda b: 200 if gate["open"] or "bad" not in text_of(b) else 400

    async def go():
        with caplog.at_level(logging.INFO, logger="support.audit"):
            await add_resp(env)
            d1, d2 = await two_users(env)
            d3, _ = await rdaemon(env)
            ra = (await cmsg(d1, "bad a"))["request_id"]
            rb = (await cmsg(d2, "bad b", full_name="Борис Борисов"))["request_id"]
            rc = (await cmsg(d3, "bad c", full_name="Цезарь Цезарев"))["request_id"]
            await reply(env, ra, "bad echo")  # an echo that fails for good too
            await until(lambda: states(env, ra) == ["failed", "failed"] and states(env, rb) == ["failed"] and states(env, rc) == ["failed"])
            await ok(env, "support_request_close", {"request_id": rc})
            first = {(c["body"]["message_id"]): c["body"]["delivery_id"] for c in rx.calls}
            assert len(first) == 4 and len(rx.calls) == 4
            lst = await ok(env, "support_responsibles_list", {})
            assert lst["failed"] == 3 and lst["retrying"] == 0  # the closed request is not counted
            gate["open"] = True
            res = await ok(env, "support_delivery_resend", {})
            assert res == {"requeued": 3, "mode": "bot"}  # A: message + echo, B; C is closed
            await until(lambda: states(env, ra) == ["sent", "sent"] and states(env, rb) == ["sent"])
            assert states(env, rc) == ["failed"] and rx.delivered(f"{rc}/1") == []
            for mid in (f"{ra}/1", f"{ra}/2", f"{rb}/1"):
                got = rx.delivered(mid)
                assert len(got) == 1 and got[0]["body"]["delivery_id"] == first[mid]  # the SAME delivery_id and message_id
            assert [m for m in rx.order() if m.startswith(ra)] == [f"{ra}/1", f"{ra}/2"]
            assert (await ok(env, "support_delivery_resend", {}))["requeued"] == 0  # nothing failed in an open request any more
            res = await ok(env, "support_delivery_resend", {"request_id": rc})  # by id: open or closed
            assert res == {"requeued": 1, "request_id": rc, "mode": "bot"}
            await until(lambda: states(env, rc) == ["sent"])
            got = rx.delivered(f"{rc}/1")
            assert len(got) == 1 and got[0]["body"]["delivery_id"] == first[f"{rc}/1"]
            res = await ok(env, "support_delivery_resend", {"request_id": ra})  # an open request with nothing failed
            assert res == {"requeued": 0, "request_id": ra, "mode": "bot"}
            await settle()
            assert len(rx.delivered(f"{ra}/1")) == 1 and len(rx.delivered(f"{rb}/1")) == 1
            for d in (d1, d2, d3):
                await d.close()
    run(go())
    ev = [(a["requeued"], a.get("request_id"), a["user"]) for a in audits(caplog, "support_delivery_resend")]
    assert ev[0] == (3, None, OP_ALICE) and ev[2][0] == 1 and ev[2][1] is not None and len(ev) == 4


def test_resend_with_an_unknown_request_id_and_a_bad_type_is_refused(renv):
    env = renv

    async def go():
        await add_resp(env)
        r = await tool(env, "support_delivery_resend", {"request_id": "rq_" + "0" * 20})
        assert r["isError"] and "unknown_request" in r["text"]
        for bad in (123, ["rq_x"], True):  # (the schema says additionalProperties false; the server enforces no tool's schema at run time)
            assert (await tool(env, "support_delivery_resend", {"request_id": bad}))["isError"], bad
    run(go())


def test_resend_in_agents_mode_requeues_nothing(renv):
    env = renv

    async def go():
        d, _ = await rdaemon(env)  # no responsible operator: agents mode
        a = await cmsg(d, "hello")
        res = await ok(env, "support_delivery_resend", {})
        assert res == {"requeued": 0, "mode": "agents"}
        res = await ok(env, "support_delivery_resend", {"request_id": a["request_id"]})
        assert res == {"requeued": 0, "request_id": a["request_id"], "mode": "agents"}
        assert states(env, a["request_id"]) == ["hold"] or states(env, a["request_id"]) == [None]
        await d.close()
    run(go())


def test_resend_leaves_a_retrying_event_alone_and_creates_no_duplicate(renv, monkeypatch):
    env, rx = renv, renv.rx
    park(monkeypatch)
    gate = {"m1": False, "m2": False}
    rx.rule = lambda b: 200 if gate["m1" if text_of(b) == "m1" else "m2"] else (400 if text_of(b) == "m1" else 500)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await cmsg(d, "m2")
        await until(lambda: states(env, rid)[0] == "failed" and is_parked(env, rid, 2))
        before = row(env, rid, 2)
        n2 = len(rx.of(f"{rid}/2"))
        assert n2 == 3
        gate["m1"] = True
        res = await ok(env, "support_delivery_resend", {})
        assert res["requeued"] == 1  # only the failed message 1
        await until(lambda: states(env, rid)[0] == "sent")
        await settle()
        after = row(env, rid, 2)
        assert after["bot_state"] == "retrying" and len(rx.of(f"{rid}/2")) == n2  # untouched: no extra attempt, no duplicate
        for k in ("bot_delivery_id", "bot_next_at", "bot_first_at", "bot_attempts"):
            assert after[k] == before[k], k
        assert (await ok(env, "support_delivery_resend", {}))["requeued"] == 0  # a retrying event is not 'failed'
        # its own schedule goes on and delivers it exactly once
        gate["m2"] = True
        now = time.time()
        assert store(env).update_delivery(rid, 2, "retrying", now, bot_next_at=now)
        env.relay.requests.bot.kick()
        await until(lambda: states(env, rid) == ["sent", "sent"])
        await settle()
        assert len(rx.delivered(f"{rid}/2")) == 1 and len(rx.delivered(f"{rid}/1")) == 1
        assert {c["body"]["delivery_id"] for c in rx.of(f"{rid}/2")} == {before["bot_delivery_id"]}
        await d.close()
    run(go())


def test_requeued_events_return_to_the_queue_in_message_order_ahead_of_a_retrying_later_one(renv):
    env, rx = renv, renv.rx
    mode = {"m3": 500, "m12": 400}
    rx.rule = lambda b: mode["m3"] if text_of(b) == "m3" else (mode["m12"] if text_of(b) in ("m1", "m2") else 200)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        await cmsg(d, "m2")
        await cmsg(d, "m3")
        await until(lambda: states(env, rid)[:2] == ["failed", "failed"] and len(rx.of(f"{rid}/3")) >= 4)
        mode["m12"] = 200
        n = len(rx.calls)
        res = await ok(env, "support_delivery_resend", {"request_id": rid})
        assert res["requeued"] == 2
        await until(lambda: states(env, rid)[:2] == ["sent", "sent"])
        seq = [c["body"]["message_id"] for c in rx.calls[n:]]
        if seq and seq[0] == f"{rid}/3":  # at most the attempt that was already in flight
            seq = seq[1:]
        assert seq[:2] == [f"{rid}/1", f"{rid}/2"], seq  # 1 and 2 go out before 3 is tried again
        mode["m3"] = 200
        await until(lambda: states(env, rid) == ["sent", "sent", "sent"])
        assert rx.order() == [f"{rid}/1", f"{rid}/2", f"{rid}/3"]
        await d.close()
    run(go())


def test_resend_gives_a_fresh_horizon(renv):
    env, rx = renv, renv.rx
    mode = {"status": 400}
    rx.rule = lambda b: mode["status"]

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "hello")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["failed"])
        did = row(env, rid, 1)["bot_delivery_id"]
        now = time.time()  # it failed after its 24 h: the first attempt is long ago
        assert store(env).update_delivery(rid, 1, "failed", now, bot_first_at=now - 90000, bot_attempts=17)
        mode["status"] = 500
        assert (await ok(env, "support_delivery_resend", {}))["requeued"] == 1
        n = len(rx.calls)
        await until(lambda: len(rx.calls) >= n + 5)  # attempted again and again: the old first attempt does not end it at once
        r = row(env, rid, 1)
        assert r["bot_state"] in ("retrying", "sending") and r["bot_delivery_id"] == did
        assert r["bot_first_at"] > now - 5 and r["bot_attempts"] < 17
        mode["status"] = 200
        await until(lambda: states(env, rid) == ["sent"])
        assert rx.delivered(f"{rid}/1")[0]["body"]["delivery_id"] == did
        await d.close()
    run(go())


# ------------------------------------------------------------------ agents mode and switching

def test_bot_mode_switched_off_while_events_wait_holds_messages_and_drops_echoes(renv, caplog):
    env, rx = renv, renv.rx
    gate = {"open": False}
    rx.rule = lambda b: 500 if b["event"] == "support_reply" and not gate["open"] else 200

    async def go():
        with caplog.at_level(logging.INFO, logger="support.audit"):
            await add_resp(env)
            d, _ = await rdaemon(env)
            a = await cmsg(d, "m1")
            rid = a["request_id"]
            await until(lambda: states(env, rid) == ["sent"])
            await reply(env, rid, "the echo")                  # msg 2: retrying
            await until(lambda: states(env, rid)[1] == "retrying")
            await cmsg(d, "m3")                                # msg 3: queued behind it
            await settle(0.2)
            assert states(env, rid) == ["sent", "retrying", "queued"] or states(env, rid)[2] == "queued"
            await ok(env, "support_responsible_remove", {"user_id": UID})
            await until(lambda: states(env, rid) == ["sent", "dropped", "hold"])
            lst = await ok(env, "support_responsibles_list", {})
            assert lst["mode"] == "agents" and lst["held"] == 1 and lst["retrying"] == 0 and lst["failed"] == 0
            n = len(rx.calls)
            gate["open"] = True
            await settle(0.4)
            assert len(rx.calls) == n  # the dropped echo is never sent
            r = await add_resp(env)
            assert r["backlog"] == 1
            await until(lambda: states(env, rid) == ["sent", "dropped", "sent"])
            assert rx.of(f"{rid}/2")[-1]["status"] != 200 and rx.delivered(f"{rid}/2") == []
            assert len(rx.delivered(f"{rid}/3")) == 1 and rx.delivered(f"{rid}/3")[0]["body"]["backlog"] is True
            await d.close()
    run(go())
    drops = audits(caplog, "support_reply_notice")
    assert any(x.get("result") == "dropped" and x.get("count") == 1 for x in drops)


def test_agents_mode_without_a_responsible_operator_is_unchanged(renv):
    env, rx = renv, renv.rx

    async def go():
        d, _ = await rdaemon(env)
        a = await cmsg(d, "hello")
        rid = a["request_id"]
        await reply(env, rid, "an answer")
        await settle(0.4)
        assert rx.calls == [] or all(c["body"]["event"] not in ("support_message", "support_reply") for c in rx.calls)
        st = states(env, rid)
        assert st[0] == "hold" and st[1] is None  # held for the agents; no echo state (not echoed)
        await d.close()
    run(go())


# ------------------------------------------------------------------ what the operator sees

def test_counts_and_request_read_show_failed_and_retrying_deliveries(renv, monkeypatch):
    env, rx = renv, renv.rx
    park(monkeypatch)
    rx.rule = lambda b: 400 if text_of(b) == "bad" else (500 if text_of(b) == "slow" else 200)

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "fine")
        rid = a["request_id"]
        await until(lambda: states(env, rid) == ["sent"])
        await cmsg(d, "bad")
        await until(lambda: states(env, rid) == ["sent", "failed"])
        await reply(env, rid, "slow")                      # the echo retries
        await until(lambda: states(env, rid)[1] == "failed" and is_parked(env, rid, 3))
        lst = await ok(env, "support_responsibles_list", {})
        assert set(lst) == {"mode", "responsibles", "held", "failed", "retrying", "webhook_configured", "bot_reply_endpoint"}
        assert lst["failed"] == 1 and lst["retrying"] == 1 and lst["held"] == 0 and lst["mode"] == "bot"
        doc = await ok(env, "support_request_read", {"request_id": rid})
        msgs = {m["id"]: m for m in doc["messages"]}
        assert [msgs[i]["bot_state"] for i in (1, 2, 3)] == ["sent", "failed", "retrying"]
        assert msgs[3]["next_attempt_at"].endswith("Z") and msgs[3]["next_attempt_at"][:4].isdigit()
        assert "next_attempt_at" not in msgs[1] and "next_attempt_at" not in msgs[2]
        # an event that is not echoed or that never went to the bot carries no state
        await d.close()
    run(go())


def test_bot_state_never_reaches_the_daemon(renv):
    env, rx = renv, renv.rx

    async def go():
        await add_resp(env)
        d, _ = await rdaemon(env)
        a = await cmsg(d, "hello")
        rid = a["request_id"]
        await reply(env, rid, "an answer")
        await until(lambda: states(env, rid) == ["sent", "sent"])
        dump = json.dumps(d.received)
        assert "an answer" in dump
        for word in ("bot_state", "bot_delivery", "bot_next", "next_attempt_at", "retrying"):
            assert word not in dump, word
        await d.close()
    run(go())


# ------------------------------------------------------------------ migration

def _old_bot_schema(path) -> None:
    """Turn a database of this version into the one of the previous version (before the redelivery columns)."""
    db = sqlite3.connect(path)
    for col in ("bot_delivery_id", "bot_first_at", "bot_next_at", "bot_attempts", "bot_meta"):
        db.execute(f"ALTER TABLE support_request_messages DROP COLUMN {col}")
    db.commit()
    db.close()


def _cols(path) -> set[str]:
    db = sqlite3.connect(path)
    try:
        return {r[1] for r in db.execute("PRAGMA table_info(support_request_messages)")}
    finally:
        db.close()


NEW_COLS = {"bot_delivery_id", "bot_first_at", "bot_next_at", "bot_attempts", "bot_meta"}


def test_migration_adds_the_columns_to_an_existing_database_and_keeps_old_rows(tmp_path):
    path = tmp_path / "support.sqlite3"
    s = Store(path)
    s.close()
    _old_bot_schema(path)
    assert not NEW_COLS & _cols(path)
    db = sqlite3.connect(path)
    db.execute("INSERT INTO support_requests(request_id,pc_id,pc_name,user_sid,windows_login,full_name,state,created_at,updated_at,last_msg_id,last_from,company,conversation_id) "
               "VALUES('rq_aaaaaaaaaaaaaaaaaaaa','pc_x','WIN','S-1','D\\u','N','open',1000,1000,2,'user','Acme','cv_x')")
    for i, state in ((1, "failed"), (2, "sent")):
        db.execute("INSERT INTO support_request_messages(request_id,id,sender,text,at,full_name,cmid,company,bot_state,bot_at) VALUES('rq_aaaaaaaaaaaaaaaaaaaa',?,'user','hi',1000,'N',?,'Acme',?,1000)",
                   (i, f"c{i}", state))
    db.commit()
    db.close()
    again = Store(path)
    again.close()
    assert NEW_COLS <= _cols(path)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    rows = [dict(r) for r in db.execute("SELECT * FROM support_request_messages ORDER BY id")]
    db.close()
    assert [r["bot_state"] for r in rows] == ["failed", "sent"] and all(r["text"] == "hi" for r in rows)
    assert all(r[c] is None for r in rows for c in NEW_COLS)  # NULL delivery id = never attempted
    Store(path).close()  # a second open is a no-op
    assert NEW_COLS <= _cols(path)


def test_relay_over_an_old_database_resends_legacy_sending_sends_queued_and_a_legacy_failed_row_can_be_resent(env_factory, tmp_path):
    env1 = env_factory(settings={"bot_token": BOT_TOKEN, **HOOK_URL})
    env1.rx = Rx(env1)

    async def first():
        await add_resp(env1)
        d, _ = await rdaemon(env1)
        a = await cmsg(d, "m1")
        rid = a["request_id"]
        for t in ("m2", "m3", "m4"):
            await cmsg(d, t)
        await until(lambda: states(env1, rid) == ["sent"] * 4)
        await env1.stop_bot_worker()
        now = time.time()
        for mid, state in ((1, "failed"), (2, "sending"), (3, "queued"), (4, "sent")):
            assert store(env1).update_delivery(rid, mid, state, now)
        await d.close()
        return rid

    rid = run(first())
    env1.stop()
    path = env1.settings.data_dir / "support.sqlite3"
    _old_bot_schema(path)
    assert not NEW_COLS & _cols(path)
    env2 = _restart(env1, tmp_path)
    env2.start()
    try:
        async def second():
            await until(lambda: states(env2, rid) == ["failed", "sent", "sent", "sent"], timeout=8)
            assert NEW_COLS <= _cols(path)
            got = env2.rx.calls
            assert [c["body"]["message_id"] for c in got] == [f"{rid}/2", f"{rid}/3"]  # 1 failed stays, 2 was sending, 3 was queued, 4 sent
            assert all(c["body"]["delivery_id"] for c in got) and got[0]["body"]["delivery_id"] != got[1]["body"]["delivery_id"]
            res = await ok(env2, "support_delivery_resend", {})
            assert res["requeued"] == 1
            await until(lambda: len(env2.rx.calls) == 3)
            assert env2.rx.calls[-1]["body"]["message_id"] == f"{rid}/1" and env2.rx.calls[-1]["body"]["delivery_id"]
            await until(lambda: states(env2, rid) == ["sent"] * 4)
        run(second())
    finally:
        env2.stop()
