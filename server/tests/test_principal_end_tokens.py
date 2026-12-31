# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""After `principals/end`, a gateway identity token of the ended (user, agent) whose `iat` is not later than the second of the mark is refused
on tools/call, on push and on POST /bot/reply, and a long poll that the end overtakes returns no data. A token issued later works, and a bearer
operator is never affected.

The same check after a wait also refuses a gateway agent whose pool is not active by then: `pool_suspended` or `pool_closed`, or
`store_unavailable` when the pool state cannot be read. Only the state after the wait counts. That holds for a second wait of a call too:
the journal's worker thread, the release check of a quick link and of an installer, the installer build.

The marks are set with an explicit time and the tokens with an explicit `iat`, so no test waits for a second to pass."""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time

import httpx
import pytest

from conftest import OP_ALICE, fake_exe, run
from gw_helpers import Gateway
from it_support import quick
from test_gateway_auth_app import message
from test_gateway_pools import BOT_TOKEN, FEATS, JSONH, LOGIN, NAME, SID, SSE, USER1, USER2, _body, _tool_result, pools_env, rpc
from test_jobs import until
from test_journal_reading import after_read, open_under_tmp, pc_with, take_slots, tmp_files
from test_pools_admin import FAKE_WIXL, adm, make, pool_daemon
from test_quick import publish

GW = Gateway()
INIT_PARAMS = {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}
CONV = "cv_" + "0" * 20
PUSH_REFUSED = "gateway_identity_refused: principal_ended"
CALL_REFUSED = "identity_required: principal_ended"


def now_s() -> int:
    """The current whole second: not before the process start, so a token with this `iat` (or the next second) passes the verifier."""
    return int(time.time())


def tcall(env, agent, *, user=USER1, iat=None, tool="support_list_pcs", args=None) -> httpx.Response:
    """A signed tools/call with a delegated token of (user, agent) issued at ``iat``."""
    payload = rpc("tools/call", {"name": tool, "arguments": args or {}}, rid=5)
    raw = json.dumps(payload, separators=(",", ":")).encode()
    h = GW.signed("POST", "/mcp", raw, user=user, token=GW.delegated(user=user, agent_id=agent, iat=iat))
    return httpx.post(f"{env.base}/mcp", content=raw, headers={**JSONH, **h}, timeout=20)


def optok(agent, *, user=USER1, iat=None, life=600) -> str:
    return GW.operator(user=user, agent_id=agent, iat=iat, life=life)


def push_post(env, token, method="initialize", params=None, session=None) -> httpx.Response:
    h = {**JSONH, "X-ABT-Identity-Token": token}
    if session:
        h["Mcp-Session-Id"] = session
    return httpx.post(f"{env.base}/mcp", json=rpc(method, INIT_PARAMS if method == "initialize" else params), headers=h, timeout=10)


def push_get_status(env, token, session) -> tuple[int, httpx.Response]:
    """Open the SSE stream and close it at once when it is served; a refusal is read in full."""
    h = {"X-ABT-Identity-Token": token, "Mcp-Session-Id": session, **SSE}
    with httpx.stream("GET", f"{env.base}/mcp", headers=h, timeout=10) as r:
        if r.status_code != 200:
            r.read()
        return r.status_code, r


def push_delete(env, token, session) -> httpx.Response:
    return httpx.delete(f"{env.base}/mcp", headers={"X-ABT-Identity-Token": token, "Mcp-Session-Id": session}, timeout=10)


def open_push(env, agent, user=USER1) -> str:
    r = push_post(env, optok(agent, user=user))
    assert r.status_code == 200, r.text
    return r.headers["mcp-session-id"]


def reply(env, agent, *, user=USER1, iat=None, rid="r1") -> httpx.Response:
    h = {**JSONH, "X-ABT-Identity-Token": optok(agent, user=user, iat=iat, life=60)}
    return httpx.post(f"{env.base}/bot/reply", content=json.dumps(_body(CONV, "ok", rid, user)).encode(), headers=h, timeout=15)


def assert_ended(r: httpx.Response, text: str) -> None:
    assert r.status_code == 401 and message(r) == text, (r.status_code, r.text)
    assert r.headers["cache-control"] == "no-store"


def assert_call_ok(r: httpx.Response) -> None:
    assert r.status_code == 200 and r.json()["result"]["isError"] is False, (r.status_code, r.text)


def assert_reply_passed_the_gate(r: httpx.Response) -> None:
    """Nobody is a responsible here: `not_responsible` is the answer to a reply whose token was accepted."""
    assert r.status_code == 403 and r.json()["error"] == "not_responsible", (r.status_code, r.text)


def break_mark_reading(env, monkeypatch) -> None:
    def broken(*args, **kwargs):
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(env.relay.store, "principal_ended_since", broken)


def assert_unavailable(r: httpx.Response) -> None:
    assert r.status_code == 503, (r.status_code, r.text)
    assert r.headers["retry-after"] == "5" and r.headers["cache-control"] == "no-store"


# ============================================================ tools/call
def test_tools_call_refuses_a_token_from_before_the_end_and_takes_a_later_one(env_factory):
    env = pools_env(env_factory)
    t = now_s()
    assert_call_ok(tcall(env, "a", iat=t))
    env.relay.store.principal_end_mark(USER1, "a", at=t + 0.5)
    r = tcall(env, "a", iat=t)
    assert_ended(r, CALL_REFUSED)
    assert r.json()["id"] == 5
    assert_call_ok(tcall(env, "a", iat=t + 1))


@pytest.mark.parametrize("fraction", [0.0, 0.999])
def test_the_boundary_is_the_second_of_the_mark(env_factory, fraction):
    env = pools_env(env_factory)
    t = now_s()
    env.relay.store.principal_end_mark(USER1, "a", at=t + fraction)
    assert_ended(tcall(env, "a", iat=t), CALL_REFUSED)
    assert_ended(push_post(env, optok("a", iat=t)), PUSH_REFUSED)
    assert_ended(reply(env, "a", iat=t), PUSH_REFUSED)
    assert_call_ok(tcall(env, "a", iat=t + 1))
    assert push_post(env, optok("a", iat=t + 1)).status_code == 200
    assert_reply_passed_the_gate(reply(env, "a", iat=t + 1))


def test_an_end_through_the_admin_api_refuses_the_tokens_issued_before_it(env_factory):
    env = pools_env(env_factory)
    before = now_s()
    r = adm(env, "POST", "/admin/principals/end", {"user_id": USER1, "agent_id": "a"})
    assert r.status_code == 200, r.text
    after = now_s()
    assert_ended(tcall(env, "a", iat=before), CALL_REFUSED)
    assert_ended(push_post(env, optok("a", iat=before)), PUSH_REFUSED)
    assert_ended(reply(env, "a", iat=before), PUSH_REFUSED)
    assert_call_ok(tcall(env, "a", iat=after + 1))


def test_an_ended_principal_creates_no_pool(env_factory):
    env = pools_env(env_factory)
    t = now_s()
    env.relay.store.principal_end_mark(USER1, "fresh-agent", at=t + 0.5)
    assert_ended(tcall(env, "fresh-agent", iat=t), CALL_REFUSED)
    assert env.relay.store.pool_by_agent("fresh-agent") is None
    assert_call_ok(tcall(env, "fresh-agent", iat=t + 1))
    assert env.relay.store.pool_by_agent("fresh-agent") is not None


def test_a_mark_without_an_agent_covers_every_agent(env_factory):
    env = pools_env(env_factory)
    t = now_s()
    env.relay.store.principal_end_mark(USER1, None, at=t + 0.5)
    for agent in ("a", "b"):
        assert_ended(tcall(env, agent, iat=t), CALL_REFUSED)
        assert_ended(push_post(env, optok(agent, iat=t)), PUSH_REFUSED)
        assert_ended(reply(env, agent, iat=t), PUSH_REFUSED)
        assert_call_ok(tcall(env, agent, iat=t + 1))
    assert_ended(tcall(env, "never-seen", iat=t), CALL_REFUSED)
    assert env.relay.store.pool_by_agent("never-seen") is None
    assert_call_ok(tcall(env, "a", user=USER2, iat=t))


@pytest.mark.parametrize("newer_agent", ["a", None])
def test_the_newest_matching_mark_counts(env_factory, newer_agent):
    env = pools_env(env_factory)
    t = now_s()
    env.relay.store.principal_end_mark(USER1, None if newer_agent else "a", at=t - 100)
    env.relay.store.principal_end_mark(USER1, newer_agent, at=t + 0.5)
    assert_ended(tcall(env, "a", iat=t), CALL_REFUSED)
    assert_call_ok(tcall(env, "a", iat=t + 1))


def test_another_user_and_another_agent_are_untouched(env_factory):
    env = pools_env(env_factory)
    t = now_s()
    env.relay.store.principal_end_mark(USER1, "a", at=t + 0.5)
    for agent, user in (("a", USER2), ("b", USER1)):
        assert_call_ok(tcall(env, agent, user=user, iat=t))
        token = optok(agent, user=user, iat=t)
        r = push_post(env, token)
        assert r.status_code == 200, (agent, user, r.text)
        sid = r.headers["mcp-session-id"]
        assert push_get_status(env, token, sid)[0] == 200
        assert push_delete(env, token, sid).status_code == 204
        assert_reply_passed_the_gate(reply(env, agent, user=user, iat=t, rid=f"r-{agent}"))


# ============================================================ push
def test_push_refuses_a_token_from_before_the_end_on_post_get_and_delete(env_factory):
    env = pools_env(env_factory)
    sid = open_push(env, "a")
    t = now_s()
    old, fresh = optok("a", iat=t), optok("a", iat=t + 1)
    env.relay.store.principal_end_mark(USER1, "a", at=t + 0.5)  # the mark alone: the session is still there
    assert_ended(push_post(env, old), PUSH_REFUSED)
    assert_ended(push_post(env, old, "ping", session=sid), PUSH_REFUSED)
    assert_ended(push_post(env, old, "resources/list", session=sid), PUSH_REFUSED)
    status, r = push_get_status(env, old, sid)
    assert status == 401
    assert_ended(r, PUSH_REFUSED)
    assert_ended(push_delete(env, old, sid), PUSH_REFUSED)
    assert sid in env.relay.mcp_push.by_id
    r = push_post(env, fresh)
    assert r.status_code == 200 and r.headers["mcp-session-id"], r.text
    assert push_get_status(env, fresh, sid)[0] == 200
    assert push_delete(env, fresh, sid).status_code == 204 and sid not in env.relay.mcp_push.by_id


# ============================================================ /bot/reply
def test_bot_reply_refuses_a_token_from_before_the_end_and_takes_a_later_one(env_factory):
    env = pools_env(env_factory)
    t = now_s()
    assert_reply_passed_the_gate(reply(env, "a", iat=t, rid="r0"))
    env.relay.store.principal_end_mark(USER1, "a", at=t + 0.5)
    r = reply(env, "a", iat=t)
    assert_ended(r, PUSH_REFUSED)
    assert r.json() == {"error": "gateway_identity_refused", "error_description": "principal_ended"}
    assert_reply_passed_the_gate(reply(env, "a", iat=t + 1))


def test_refusals_of_an_ended_principal_do_not_block_the_address(env_factory):
    env = pools_env(env_factory)
    t = now_s()
    env.relay.store.principal_end_mark(USER1, "a", at=t + 0.5)
    for i in range(15):
        assert_ended(reply(env, "a", iat=t, rid=f"r{i}"), PUSH_REFUSED)
    r = httpx.post(f"{env.base}/bot/reply", content=b"{}", headers={**JSONH, "X-ABT-Identity-Token": "garbage"}, timeout=10)
    assert r.status_code == 401, (r.status_code, r.text)  # not 429


def test_a_failed_mark_read_on_bot_reply_does_not_block_the_address(env_factory, monkeypatch):
    env = pools_env(env_factory)
    break_mark_reading(env, monkeypatch)
    for i in range(15):
        assert_unavailable(reply(env, "a", rid=f"r{i}"))
    r = httpx.post(f"{env.base}/bot/reply", content=b"{}", headers={**JSONH, "X-ABT-Identity-Token": "garbage"}, timeout=10)
    assert r.status_code == 401, (r.status_code, r.text)  # not 429


# ============================================================ restart, store error, audit
def test_the_mark_survives_a_relay_restart(env_factory):
    first = pools_env(env_factory)
    t = now_s()
    first.relay.store.principal_end_mark(USER1, "a", at=t + 0.5)
    data_dir = first.settings.data_dir
    first.stop()
    env = make(env_factory, bot_token=BOT_TOKEN, data_dir=data_dir)
    assert_ended(tcall(env, "a", iat=t), CALL_REFUSED)
    assert_ended(push_post(env, optok("a", iat=t)), PUSH_REFUSED)
    assert_ended(reply(env, "a", iat=t), PUSH_REFUSED)
    assert_call_ok(tcall(env, "a", iat=t + 1))


def test_a_failed_mark_read_refuses_with_503_on_every_path(env_factory, monkeypatch):
    env = pools_env(env_factory)
    sid = open_push(env, "a")
    break_mark_reading(env, monkeypatch)
    assert_unavailable(tcall(env, "a"))
    assert_unavailable(tcall(env, "fresh-agent"))
    assert env.relay.store.pool_by_agent("fresh-agent") is None
    assert_unavailable(push_post(env, optok("a")))
    status, r = push_get_status(env, optok("a"), sid)
    assert status == 503
    assert_unavailable(r)
    assert_unavailable(push_delete(env, optok("a"), sid))
    assert sid in env.relay.mcp_push.by_id
    assert_unavailable(reply(env, "a"))


@pytest.mark.parametrize("path", ["tools/call", "POST", "GET", "DELETE", "/bot/reply"])
def test_the_refusal_is_written_to_the_audit_log(env_factory, caplog, path):
    env = pools_env(env_factory)
    sid = open_push(env, "a")
    t = now_s()
    env.relay.store.principal_end_mark(USER1, "a", at=t + 0.5)
    calls = {
        "tools/call": lambda: tcall(env, "a", iat=t).status_code,
        "POST": lambda: push_post(env, optok("a", iat=t)).status_code,
        "GET": lambda: push_get_status(env, optok("a", iat=t), sid)[0],
        "DELETE": lambda: push_delete(env, optok("a", iat=t), sid).status_code,
        "/bot/reply": lambda: reply(env, "a", iat=t).status_code,
    }
    with caplog.at_level(logging.INFO, logger="support.audit"):
        assert calls[path]() == 401
    lines = [json.loads(r.getMessage()) for r in caplog.records if r.getMessage().startswith("{")]
    found = [x for x in lines if x["event"] == "gateway_refused" and x.get("reason") == "principal_ended"]
    assert len(found) == 1 and found[0]["agent_id"] == "a" and found[0]["ip"] == "127.0.0.1", lines


# ============================================================ long polls: the end comes during the wait
WAIT_TOOLS = ("support_requests_list", "support_request_read", "support_job_status", "support_list_pcs")
TEXT = "printer is down"


async def waiting_call(env, tool):
    """What a long poll of (USER1, "a") needs: (daemon, arguments with wait_s, the object and method that wait, request_id or None)."""
    if tool == "support_job_status":
        d, pc = await pool_daemon(env, "a")
        d.job_script = {"hold": True}
        s = await call(env, "support_session_open", {"pc": pc, "purpose": "long task", "kind": "ai", "mode": "no_prompt"})
        assert not s["isError"], s["text"]
        job = await call(env, "support_exec", {"session_id": s["data"]["session_id"], "command": "sleep", "background": True})
        assert not job["isError"], job["text"]
        jid = job["data"]["job_id"]
        return d, {"job_id": jid, "wait_s": 1}, env.relay.jobs.get(jid), "wait_change", None
    if tool == "support_list_pcs":  # `seen` of a state that differs: the call waits whatever the PC reports
        d, pc = await pool_daemon(env, "a")
        await until(lambda: env.relay.registry.get(pc) is not None)
        return d, {"query": pc, "wait_s": 1, "seen": "0"}, env.relay.registry, "wait_change", None
    d, pc = await pool_daemon(env, "a", features=FEATS)
    await until(lambda: env.relay.requests.tunnel(pc) is not None)
    rid = (await d.request_msg(SID, TEXT, login=LOGIN, full_name=NAME))["request_id"]
    if tool == "support_requests_list":
        return d, {"wait_s": 1}, env.relay.requests, "wait_cursor", rid
    return d, {"request_id": rid, "wait_s": 1}, env.relay.requests, "wait_message", rid


async def call(env, tool, args, iat=None) -> dict:
    return _tool_result(await asyncio.to_thread(tcall, env, "a", tool=tool, args=args, iat=iat))


def during_the_wait(monkeypatch, target, method, action) -> list:
    """Replace the wait with ``action`` and an immediate return; the returned list grows once per wait."""
    waited: list = []

    async def wait(*args, **kwargs):
        waited.append(True)
        action()
        return 0

    monkeypatch.setattr(target, method, wait)
    return waited


@pytest.mark.parametrize("ended_agent", ["a", None])
@pytest.mark.parametrize("tool", WAIT_TOOLS)
def test_a_long_poll_overtaken_by_the_end_returns_no_data(env_factory, monkeypatch, tool, ended_agent):
    env = pools_env(env_factory)

    async def go():
        d, args, target, method, rid = await waiting_call(env, tool)
        waited = during_the_wait(monkeypatch, target, method, lambda: env.relay.store.principal_end_mark(USER1, ended_agent))
        r = await call(env, tool, args)
        assert waited, "the call did not wait"
        assert r["isError"] and r["text"].startswith("Tool Access Error: principal_ended: "), r["text"]
        assert TEXT not in r["text"]
        if rid is not None:
            assert env.relay.requests.store.get(rid)["seen_upto"] == 0
        await d.close()
    run(go())


@pytest.mark.parametrize("tool", WAIT_TOOLS)
def test_a_long_poll_is_not_disturbed_by_the_end_of_another_principal(env_factory, monkeypatch, tool):
    env = pools_env(env_factory)

    async def go():
        d, args, target, method, rid = await waiting_call(env, tool)

        def others() -> None:
            env.relay.store.principal_end_mark(USER2, "a")
            env.relay.store.principal_end_mark(USER1, "b")

        waited = during_the_wait(monkeypatch, target, method, others)
        r = await call(env, tool, args)
        assert waited and not r["isError"], r["text"]
        if tool == "support_request_read":
            assert env.relay.requests.store.get(rid)["seen_upto"] > 0
        await d.close()
    run(go())


@pytest.mark.parametrize("tool", WAIT_TOOLS)
def test_a_failed_mark_read_after_the_wait_refuses(env_factory, monkeypatch, tool):
    env = pools_env(env_factory)

    async def go():
        d, args, target, method, rid = await waiting_call(env, tool)
        waited = during_the_wait(monkeypatch, target, method, lambda: break_mark_reading(env, monkeypatch))
        r = await call(env, tool, args)
        assert waited, "the call did not wait"
        assert r["isError"] and TEXT not in r["text"], r["text"]
        if rid is not None:
            assert env.relay.requests.store.get(rid)["seen_upto"] == 0
        await d.close()
    run(go())


# ============================================================ long polls: the pool is suspended or closed during the wait
def seen_upto(env, rid) -> int:
    return env.relay.requests.store.get(rid)["seen_upto"]


@pytest.mark.parametrize("state", ["suspended", "closed"])
@pytest.mark.parametrize("tool", WAIT_TOOLS)
def test_a_long_poll_overtaken_by_a_pool_state_change_returns_no_data(env_factory, monkeypatch, tool, state):
    env = pools_env(env_factory)

    async def go():
        d, args, target, method, rid = await waiting_call(env, tool)
        waited = during_the_wait(monkeypatch, target, method, lambda: env.relay.store.pool_set_state("a", state, "abuse"))
        r = await call(env, tool, args)
        assert waited, "the call did not wait"
        assert r["isError"] and r["text"].startswith(f"Tool Access Error: pool_{state}: "), r["text"]
        assert TEXT not in r["text"]
        if rid is not None:
            assert seen_upto(env, rid) == 0
        await d.close()
    run(go())


@pytest.mark.parametrize("tool", WAIT_TOOLS)
def test_a_long_poll_is_not_disturbed_by_the_suspension_of_another_pool(env_factory, monkeypatch, tool):
    env = pools_env(env_factory)

    async def go():
        d, args, target, method, rid = await waiting_call(env, tool)
        waited = during_the_wait(monkeypatch, target, method, lambda: env.relay.store.pool_set_state("b", "suspended", "abuse"))
        r = await call(env, tool, args)
        assert waited and not r["isError"], r["text"]
        if tool == "support_request_read":
            assert seen_upto(env, rid) > 0
        await d.close()
    run(go())


@pytest.mark.parametrize("tool", WAIT_TOOLS)
def test_a_pool_suspended_and_resumed_during_one_wait_is_answered(env_factory, monkeypatch, tool):
    env = pools_env(env_factory)

    async def go():
        d, args, target, method, rid = await waiting_call(env, tool)

        def suspend_and_resume() -> None:
            env.relay.store.pool_set_state("a", "suspended", "abuse")
            env.relay.store.pool_set_state("a", "active")

        waited = during_the_wait(monkeypatch, target, method, suspend_and_resume)
        r = await call(env, tool, args)
        assert waited and not r["isError"], r["text"]
        if tool == "support_request_read":
            assert seen_upto(env, rid) > 0
        await d.close()
    run(go())


@pytest.mark.parametrize("tool", WAIT_TOOLS)
def test_a_failed_pool_read_after_the_wait_refuses(env_factory, monkeypatch, tool):
    env = pools_env(env_factory)

    async def go():
        d, args, target, method, rid = await waiting_call(env, tool)

        def broken(*a, **kw):
            raise sqlite3.OperationalError("disk I/O error")

        with monkeypatch.context() as pool_read:  # undone before the cleanup
            waited = during_the_wait(monkeypatch, target, method, lambda: pool_read.setattr(env.relay.store, "pool_by_agent", broken))
            r = await call(env, tool, args)
        assert waited, "the call did not wait"
        assert r["isError"] and r["text"].startswith("Tool Access Error: store_unavailable: "), r["text"]
        assert TEXT not in r["text"]
        if rid is not None:
            assert seen_upto(env, rid) == 0
        await d.close()
    run(go())


@pytest.mark.parametrize("tool", WAIT_TOOLS)
def test_the_end_of_the_principal_is_reported_before_the_suspension(env_factory, monkeypatch, tool):
    env = pools_env(env_factory)

    async def go():
        d, args, target, method, rid = await waiting_call(env, tool)

        def both() -> None:
            env.relay.store.pool_set_state("a", "suspended", "abuse")
            env.relay.store.principal_end_mark(USER1, "a")

        waited = during_the_wait(monkeypatch, target, method, both)
        r = await call(env, tool, args)
        assert waited, "the call did not wait"
        assert r["isError"] and r["text"].startswith("Tool Access Error: principal_ended: "), r["text"]
        assert TEXT not in r["text"]
        if rid is not None:
            assert seen_upto(env, rid) == 0
        await d.close()
    run(go())


def test_a_journal_read_overtaken_by_a_suspension_while_it_waits_for_a_slot_is_refused(env_factory, monkeypatch):
    env = pools_env(env_factory)

    async def go():
        d, pc_id = await pool_daemon(env, "a")
        pc = env.relay.store.pc(pc_id)
        path = env.relay.journal.abs_path(pc["name"], pc_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"2026-01-01T00:00:00.000Z | s | op | EV | {TEXT}\n", encoding="utf-8")
        r = await call(env, "support_journal_read", {"pc": pc_id})
        assert not r["isError"] and TEXT in r["text"], r["text"]

        slots, waited = env.relay.journal_slots, []
        real = slots.acquire

        async def acquire():
            waited.append(True)
            env.relay.store.pool_set_state("a", "suspended", "abuse")
            return await real()

        with monkeypatch.context() as wait:
            wait.setattr(slots, "acquire", acquire)
            r = await call(env, "support_journal_read", {"pc": pc_id})
        assert waited, "the call did not wait"
        assert r["isError"] and r["text"].startswith("Tool Access Error: pool_suspended: "), r["text"]
        assert TEXT not in r["text"]
        await take_slots(env, 2)  # the refused call gave its slot back
        await d.close()
    run(go())


# ============================================================ a second wait: the access ends, or the pool is suspended or closed, during it
CODES = {"ended": "principal_ended", "suspended": "pool_suspended", "closed": "pool_closed"}


def end_access(env, state) -> None:
    """End what (USER1, "a") may do, in the way named by ``state``; "others" ends what other principals may do and nothing of its own."""
    store = env.relay.store
    if state == "ended":
        store.principal_end_mark(USER1, "a")
    elif state == "others":
        store.principal_end_mark(USER2, "a")
        store.principal_end_mark(USER1, "b")
        store.pool_set_state("b", "suspended", "abuse")
    else:
        store.pool_set_state("a", state, "abuse")


def assert_refused(r: dict, state: str) -> None:
    assert r["isError"] and r["text"].startswith(f"Tool Access Error: {CODES[state]}: "), r["text"]
    assert TEXT not in r["text"]


def count_rows(env, table: str) -> int:
    with env.relay.store._lock:
        return env.relay.store._db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# ------------------------------------------------------------------ the journal: the second wait is the worker thread
NEWER = "2026-01-02T00:00:00.000Z | s | op | EV | written after the first export\n"


async def journal_pc(env):
    """A PC of pool a with TEXT in its journal and no tunnel: (pc_id, the journal file)."""
    _, pc_id = await pool_daemon(env, "a", connect=False)
    path = env.relay.journal.abs_path(env.relay.store.pc(pc_id)["name"], pc_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"2026-01-01T00:00:00.000Z | s | op | EV | {TEXT}\n", encoding="utf-8")
    return pc_id, path


@pytest.mark.parametrize("state", CODES)
def test_a_journal_read_overtaken_while_it_reads_returns_no_lines(env_factory, monkeypatch, state):
    env = pools_env(env_factory)

    async def go():
        pc_id, _ = await journal_pc(env)
        done = after_read(monkeypatch, env, lambda: end_access(env, state))
        r = await call(env, "support_journal_read", {"pc": pc_id})
        assert done, "the journal was not read to the end"
        assert_refused(r, state)
        await take_slots(env, 2)  # the refused call gave its slot back
    run(go())


@pytest.mark.parametrize("earlier", [True, False], ids=["an_earlier_export", "no_earlier_export"])
@pytest.mark.parametrize("state", CODES)
def test_a_journal_export_overtaken_while_it_writes_leaves_the_files_as_they_were(env_factory, monkeypatch, state, earlier):
    env = pools_env(env_factory)

    async def go():
        pc_id, path = await journal_pc(env)
        if earlier:
            first = await call(env, "support_journal_export", {"pc": pc_id})
            assert not first["isError"], first["text"]
        with path.open("a", encoding="utf-8") as f:  # the refused export would differ from the earlier one
            f.write(NEWER)
        before = tmp_files(env)
        assert len(before) == int(earlier)
        done = after_read(monkeypatch, env, lambda: end_access(env, state))
        r = await call(env, "support_journal_export", {"pc": pc_id})
        assert done, "the journal was not read to the end"
        assert_refused(r, state)
        assert "executor_path" not in r["text"]
        assert tmp_files(env) == before  # no new file, no .part file, an earlier export byte for byte
        assert open_under_tmp(env) == []
        await take_slots(env, 2)
    run(go())


def test_journal_calls_are_not_disturbed_during_the_read_by_the_end_of_another_principal(env_factory, monkeypatch):
    env = pools_env(env_factory)

    async def go():
        pc_id, path = await journal_pc(env)
        done = after_read(monkeypatch, env, lambda: end_access(env, "others"))
        r = await call(env, "support_journal_read", {"pc": pc_id})
        assert not r["isError"] and TEXT in r["text"], r["text"]
        first = await call(env, "support_journal_export", {"pc": pc_id})
        assert not first["isError"], first["text"]
        with path.open("a", encoding="utf-8") as f:
            f.write(NEWER)
        r = await call(env, "support_journal_export", {"pc": pc_id})
        assert not r["isError"] and r["data"]["executor_path"] == first["data"]["executor_path"], r["text"]
        assert len(done) == 3
        (body,) = tmp_files(env).values()  # one file, replaced, and no .part file beside it
        assert TEXT.encode() in body and body.endswith(NEWER.encode())
    run(go())


# ------------------------------------------------------------------ support_request_read: nothing is awaited after the check
async def open_request(env):
    """A request with one unread message of the user of a connected PC of pool a: (daemon, the relay's tunnel to it, request_id)."""
    d, pc = await pool_daemon(env, "a", features=FEATS)
    await until(lambda: env.relay.requests.tunnel(pc) is not None)
    rid = (await d.request_msg(SID, TEXT, login=LOGIN, full_name=NAME))["request_id"]
    return d, env.relay.requests.tunnel(pc), rid


@pytest.mark.parametrize("state", CODES)
def test_a_refused_request_read_tells_the_pc_nothing(env_factory, monkeypatch, state):
    env = pools_env(env_factory)

    async def go():
        d, tunnel, rid = await open_request(env)
        sent, real = [], tunnel.send_json

        async def send_json(obj):
            if obj["t"] == "request_state":
                sent.append(obj)
            await real(obj)

        monkeypatch.setattr(tunnel, "send_json", send_json)
        waited = during_the_wait(monkeypatch, env.relay.requests, "wait_message", lambda: end_access(env, state))
        r = await call(env, "support_request_read", {"request_id": rid, "wait_s": 1})
        assert waited, "the call did not wait"
        assert_refused(r, state)
        await env.on_relay_loop(lambda: asyncio.sleep(0))  # a send that the call had started in the background has begun by now
        assert sent == [] and seen_upto(env, rid) == 0
        await d.close()
    run(go())


@pytest.mark.parametrize("extra", [{}, {"wait_s": 1}], ids=["at_once", "after_a_wait"])
def test_a_request_read_is_answered_while_the_socket_to_the_pc_is_held(env_factory, extra):
    env = pools_env(env_factory)

    async def go():
        d, tunnel, rid = await open_request(env)
        await env.on_relay_loop(tunnel._send_lock.acquire)  # nothing goes out to the PC
        try:
            r = await call(env, "support_request_read", {"request_id": rid, **extra})
            assert not r["isError"] and TEXT in r["text"], r["text"]
            assert r["data"]["seen_upto"] == 1 == seen_upto(env, rid)
            assert d.request_states == []
        finally:
            env.loop.call_soon_threadsafe(tunnel._send_lock.release)
        await until(lambda: d.request_states)
        assert d.request_states == [{"t": "request_state", "user": {"sid": SID}, "request_id": rid, "state": "open", "seen_upto": 1}]
        await d.close()
    run(go())


def test_a_request_closed_while_the_socket_is_held_does_not_end_as_open_on_the_tray(env_factory):
    env = pools_env(env_factory)

    async def go():
        d, tunnel, rid = await open_request(env)
        await env.on_relay_loop(tunnel._send_lock.acquire)
        try:
            r = await call(env, "support_request_read", {"request_id": rid})
            assert not r["isError"], r["text"]
            closing = asyncio.ensure_future(call(env, "support_request_close", {"request_id": rid}))
            await until(lambda: env.relay.requests.store.get(rid)["state"] == "closed")
        finally:
            env.loop.call_soon_threadsafe(tunnel._send_lock.release)
        r = await closing
        assert not r["isError"], r["text"]
        await until(lambda: len(d.request_states) == 2)
        assert d.request_states[-1]["state"] == "closed", d.request_states
        await d.close()
    run(go())


def test_a_read_state_that_is_sent_after_the_close_says_closed(env_factory, monkeypatch):
    env = pools_env(env_factory)

    async def go():
        d, _, rid = await open_request(env)
        delayed: list = []  # the read's background work, held back until the request is closed
        with monkeypatch.context() as held:
            held.setattr(env.relay.sessions, "spawn", delayed.append)
            r = await call(env, "support_request_read", {"request_id": rid})
        assert not r["isError"] and delayed, r["text"]
        r = await call(env, "support_request_close", {"request_id": rid})
        assert not r["isError"], r["text"]
        for coro in delayed:
            await env.on_relay_loop(lambda: coro)
        await d.request_sync(SID, login=LOGIN)  # its answer comes after every frame sent before it
        assert d.request_states and {s["state"] for s in d.request_states} == {"closed"}, d.request_states
        await d.close()
    run(go())


# ------------------------------------------------------------------ support_quick_link: the second wait is the release check
def quick_env(env_factory):
    env = pools_env(env_factory, idle_s=1200.0)
    publish(env)
    return env


def after_release_gate(monkeypatch, action) -> list:
    done: list = []
    real = quick.release_gate

    def release_gate(*args, **kwargs):
        why = real(*args, **kwargs)
        action()
        done.append(True)
        return why

    monkeypatch.setattr(quick, "release_gate", release_gate)
    return done


@pytest.mark.parametrize("state", CODES)
def test_a_quick_link_overtaken_during_the_release_check_is_not_issued(env_factory, monkeypatch, state):
    env = quick_env(env_factory)

    async def go():
        done = after_release_gate(monkeypatch, lambda: end_access(env, state))
        r = await call(env, "support_quick_link", {"purpose": "fix the printer", "kind": "ai"})
        assert done, "the release was not checked"
        assert_refused(r, state)
        assert "/dist/quick" not in r["text"]
        assert count_rows(env, "quick_tickets") == 0
    run(go())


def test_a_quick_link_is_not_disturbed_during_the_release_check_by_the_end_of_another_principal(env_factory, monkeypatch):
    env = quick_env(env_factory)

    async def go():
        done = after_release_gate(monkeypatch, lambda: end_access(env, "others"))
        r = await call(env, "support_quick_link", {"purpose": "fix the printer", "kind": "ai"})
        assert done and not r["isError"] and "/dist/quick?k=" in r["data"]["download_url"], r["text"]
        assert count_rows(env, "quick_tickets") == 1
    run(go())


# ------------------------------------------------------------------ support_installer_link: the release check and the build
def installer_env(env_factory, tmp_path):
    wixl, wxs = tmp_path / "wixl", tmp_path / "support.wxs"
    wixl.write_text(FAKE_WIXL)
    wixl.chmod(0o755)
    wxs.write_text("<Wix/>")
    env = pools_env(env_factory, wxs_path=wxs, wixl=str(wixl))
    publish(env, "261101-20261110-abc1234", fake_exe("26.11.10.1718", b"\0" * 2000))
    return env


def after_await(monkeypatch, target, method, action) -> list:
    """``action`` runs when the awaited ``target.method`` has done its work; the returned list grows once per call."""
    done: list = []
    real = getattr(target, method)

    async def wrapped(*args, **kwargs):
        result = await real(*args, **kwargs)
        action()
        done.append(True)
        return result

    monkeypatch.setattr(target, method, wrapped)
    return done


@pytest.mark.parametrize("state", CODES)
def test_an_installer_link_overtaken_during_the_release_check_keeps_the_key(env_factory, tmp_path, monkeypatch, state):
    env = installer_env(env_factory, tmp_path)
    store = env.relay.store
    pool = store.pool_by_agent("a")["pool_id"]
    key, version = store.install_key(pool), store.key_version(pool)

    async def go():
        built = after_await(monkeypatch, env.relay.msi, "build", lambda: None)
        done = after_await(monkeypatch, env.relay.msi, "release", lambda: end_access(env, state))
        r = await call(env, "support_installer_link", {"rotate_key": True})
        assert done, "the release was not checked"
        assert_refused(r, state)
        assert "/dist/installer" not in r["text"]
        kept = "" if state == "closed" else key  # closing a pool revokes its key by itself
        assert (store.install_key(pool), store.key_version(pool)) == (kept, version)  # not rotated
        assert built == [] and count_rows(env, "installer_tickets") == 0
    run(go())


@pytest.mark.parametrize("state", CODES)
def test_an_installer_link_overtaken_during_the_build_gets_no_ticket(env_factory, tmp_path, monkeypatch, state):
    env = installer_env(env_factory, tmp_path)
    store = env.relay.store
    pool = store.pool_by_agent("a")["pool_id"]
    key, version = store.install_key(pool), store.key_version(pool)

    async def go():
        done = after_await(monkeypatch, env.relay.msi, "build", lambda: end_access(env, state))
        r = await call(env, "support_installer_link", {"rotate_key": True})
        assert done, "the installer was not built"
        assert_refused(r, state)
        assert "/dist/installer" not in r["text"]
        assert count_rows(env, "installer_tickets") == 0
        assert store.key_version(pool) == version + 1 and store.install_key(pool) != key  # the rotation made before it stays
    run(go())


@pytest.mark.parametrize("step", ["release", "build"])
def test_an_installer_link_is_not_disturbed_during_a_wait_by_the_end_of_another_principal(env_factory, tmp_path, monkeypatch, step):
    env = installer_env(env_factory, tmp_path)
    store = env.relay.store
    pool = store.pool_by_agent("a")["pool_id"]
    version = store.key_version(pool)

    async def go():
        done = after_await(monkeypatch, env.relay.msi, step, lambda: end_access(env, "others"))
        r = await call(env, "support_installer_link", {"rotate_key": True})
        assert done and not r["isError"] and "/dist/installer?k=" in r["data"]["msi_url"], r["text"]
        assert r["data"]["key_version"] == store.key_version(pool) == version + 1
        assert count_rows(env, "installer_tickets") == 1
    run(go())


# ============================================================ bearer operators
def test_a_bearer_operator_with_the_same_user_id_is_unaffected(env_factory, monkeypatch):
    env = pools_env(env_factory)
    headers = env.headers(OP_ALICE)
    env.relay.store.principal_end_mark(OP_ALICE, None, at=time.time() + 3600)

    r = run(env.tool("support_list_pcs", {}))
    assert not r["isError"], r["text"]
    r = httpx.post(f"{env.base}/mcp", headers=headers, json=rpc("initialize", INIT_PARAMS), timeout=10)
    assert r.status_code == 200, r.text
    sid = r.headers["mcp-session-id"]
    with httpx.stream("GET", f"{env.base}/mcp", headers={**headers, **SSE, "Mcp-Session-Id": sid}, timeout=10) as stream:
        assert stream.status_code == 200
    assert httpx.delete(f"{env.base}/mcp", headers={**headers, "Mcp-Session-Id": sid}, timeout=10).status_code == 204

    waited = during_the_wait(monkeypatch, env.relay.requests, "wait_cursor",
                             lambda: env.relay.store.principal_end_mark(OP_ALICE, None, at=time.time() + 7200))
    r = run(env.tool("support_requests_list", {"wait_s": 1}))
    assert waited and not r["isError"], r["text"]


def test_a_bearer_operator_is_unaffected_by_what_happens_during_a_second_wait(env_factory, monkeypatch):
    env = pools_env(env_factory)

    def end_everything() -> None:
        env.relay.store.principal_end_mark(OP_ALICE, None, at=time.time() + 3600)
        for agent in ("a", "b"):
            env.relay.store.pool_set_state(agent, "suspended", "abuse")

    async def go():
        _, pc_id = await pc_with(env)  # a PC without a pool: the bearer's
        done = after_read(monkeypatch, env, end_everything)
        r = await env.tool("support_journal_export", {"pc": pc_id})
        assert done and not r["isError"] and r["data"]["lines"] == 30, r["text"]
        assert len(tmp_files(env)) == 1
    run(go())


def test_a_bearer_operator_waiting_while_pools_are_suspended_is_answered(env_factory, monkeypatch):
    env = pools_env(env_factory)

    def suspend() -> None:
        for agent in ("a", "b"):
            env.relay.store.pool_set_state(agent, "suspended", "abuse")

    waited = during_the_wait(monkeypatch, env.relay.requests, "wait_cursor", suspend)
    r = run(env.tool("support_requests_list", {"wait_s": 1}))
    assert waited and not r["isError"], r["text"]
