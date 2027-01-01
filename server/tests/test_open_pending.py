# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""`support_session_open` without blocking: `wait_s`, the `pending` answer, how a request ends and what status tells about it, the
withdrawal, the access check at Allow, the place nobody calls for and the pause before the next prompt. The PC user is held by the fake
daemon's gates and the clocks are aged by hand: no test waits for a time of the relay to pass."""
from __future__ import annotations

import asyncio
import json
import re

import pytest

from conftest import IDLE_CLOCK, OP_ALICE, OP_BOB, FakeRecorder, new_daemon, run
from it_support import mcp_tools, sessions
from it_support.journal import JournalError
from it_support.recorder import RecorderError
from test_client_call_limit import record_waits
from test_gateway_pools import USER1, USER2, g, gok, pools_env
from test_idle_limit import ERR
from test_multi_operator import ALICE, OP_CAROL, more_members, sess, until  # noqa: F401  (more_members: autouse fixture)
from test_parallel_sessions_spec import mdaemon
from test_pc_consent_hint_spec import PFEATS
from test_pools_admin import aadm, pool_daemon
from test_quick import launch, live_session, qenv  # noqa: F401  (qenv is a fixture)
from test_target_user_spec import FEATS, RDS, U9, tdaemon
from test_viewer import attach, open_session, ticket_of
from test_viewer_link_reuse import ended_link, first_open

TOOL = "support_session_open"
STATUS = "support_session_status"
PURPOSE = "pending open tests"
THEIRS = "theirs: reset the payroll password"  # the purpose of the session a joiner asks into
PENDING = {"session_id", "pc", "state", "asking"}
OVER = {"session_id", "pc", "state", "error"}
FULL = {"session_id", "state", "consent", "joined", "participant_kind", "participants", "slots_free", "target", "screen", "viewer_url",
        "link_markdown", "expires_at", "idle_limit_s"}
LINK_MARKS = ("viewer_url", "link_markdown", "/view", "#k=")
QUIET = ("ping", "screen_config", "screen_ack")  # what the relay may send the PC without anybody calling a tool
HOWS = ("open", "join")
BOTH = pytest.mark.parametrize("how", HOWS)
# The PC user's answer is held by a gate of the fake daemon: nothing runs out under a test.
HELD = {**IDLE_CLOCK, "consent_timeout_s": 60.0, "open_wait_s": 90.0}
GATEWAY_END = {"principals_end": ("/admin/principals/end", {"user_id": USER1, "agent_id": "a"}),
               "suspend": ("/admin/pools/a/suspend", {"reason": "test"})}
# every tool that takes a session_id, but the two a waiting place may call
WAITING_TOOLS = [
    ("support_session_link", {}), ("support_session_hold", {"minutes": 5}), ("support_exec", {"command": "hostname"}),
    ("support_job_list", {}), ("support_screenshot", {}), ("support_find_text", {"query": "OK"}), ("support_read_text", {}),
    ("support_ui_find", {}), ("support_ui_act", {"window": "Notepad", "action": "activate"}), ("support_click", {"x": 1, "y": 1}),
    ("support_type", {"text": "x"}), ("support_steps", {"steps": [{"do": "keys", "keys": "a"}]}), ("support_keys", {"keys": "a"}),
    ("support_scroll", {"x": 1, "y": 1, "dy": 1}), ("support_indicator_place", {"corner": "top_left"}),
    ("support_file_list", {"path": "desktop"}), ("support_file_push", {"file_path": "storage/x.txt"}),
    ("support_file_pull", {"path": "C:\\data\\report.txt"}), ("support_clipboard_get", {}), ("support_clipboard_set", {"text": "x"}),
]


@pytest.fixture()
def env(env_factory):
    return env_factory(settings=dict(HELD))


class Rig:
    """A connected fake daemon whose PC user has not answered yet: the request is held until `release`. how="open": the caller (Alice)
    opens a new session; how="join": Alice is in a session and the caller (Bob) joins it."""

    def __init__(self, env, d, pc_id: str, how: str) -> None:
        self.env, self.d, self.pc_id, self.how = env, d, pc_id, how
        self.user = OP_ALICE if how == "open" else OP_BOB
        self.gate = asyncio.Event()
        if how == "open":
            d.start_gate = self.gate
        else:
            d.join_gate = self.gate

    async def open(self, user: str | None = None, **extra) -> dict:
        return await self.env.tool(TOOL, {"pc": self.pc_id, "purpose": PURPOSE, "kind": "ai", **extra}, user=user or self.user)

    async def pending(self, **extra) -> dict:
        """A first request that is not answered yet, once it has reached the PC."""
        r = await asyncio.wait_for(self.open(wait_s=0, **extra), 20)
        assert not r["isError"], r["text"]
        assert set(r["data"]) == PENDING and r["data"]["state"] == "pending", r["data"]
        await self.reached()
        return r["data"]

    def asked(self) -> list[dict]:
        """The requests for the caller that reached the PC."""
        return self.d.starts if self.how == "open" else self.d.joins

    async def reached(self, n: int = 1) -> None:
        await self.d.wait_for(lambda: len(self.asked()) >= n, 30)

    def sid(self) -> str:
        return self.asked()[-1]["session_id"]

    def answer(self, value: str) -> None:
        """What the PC user will answer once released."""
        setattr(self.d, "consent" if self.how == "open" else "join_consent", value)

    def release(self) -> None:
        self.gate.set()

    async def status(self, sid: str, user: str | None = None, **extra) -> dict:
        r = await self.env.tool(STATUS, {"session_id": sid, **extra}, user=user or self.user)
        assert not r["isError"], r["text"]
        return r["data"]

    async def close(self, sid: str, **extra) -> dict:
        r = await self.env.tool("support_session_close", {"session_id": sid, **extra}, user=self.user)
        assert not r["isError"], r["text"]
        return r["data"]

    def place(self, user: str | None = None, kind: str = "ai"):
        """The newest place of this user and kind in the session that was asked for."""
        return place_of(self.env, self.sid(), user or self.user, kind)

    def pc_told(self, p) -> bool:
        """The PC has been told to drop what it was asked for."""
        if self.how == "open":
            return any(m["session_id"] == self.sid() for m in self.d.stopped_by_relay)
        return any(m["participant_id"] == p.pid for m in self.d.leaves)

    async def allowed(self):
        """A request that was allowed while nobody was waiting for it: the place, active."""
        await self.pending()
        p = self.place()
        self.release()
        await until(lambda: p.state == "active")
        await requests_over(self.env)
        return p


async def rig(env, how: str, **dkw) -> Rig:
    d, pc_id = await new_daemon(env, **dkw)
    await d.connect()
    if how == "join":
        r = await env.tool(TOOL, {"pc": pc_id, "purpose": THEIRS, "kind": "ai"}, user=OP_ALICE)
        assert not r["isError"], r["text"]
    return Rig(env, d, pc_id, how)


def place_of(env, sid: str, user: str, kind: str = "ai"):
    return [p for p in list(sess(env, sid).participants.values()) if p.operator.user_id == user and p.kind == kind][-1]


def task(coro) -> asyncio.Task:
    return asyncio.get_running_loop().create_task(coro)


async def done(t: asyncio.Task, timeout: float = 20):
    """The result of a call that must be answered by now: far below the 50 s of a wait_s and the request's own limit."""
    return await asyncio.wait_for(t, timeout)


async def requests_over(env) -> None:
    """Until the relay's tasks for the requests have ended: the PC's late answer, if any, has been handled."""
    async def running() -> int:
        return sum(1 for t in env.relay.sessions._tasks if not t.done() and t.get_coro().__name__ == "open_participant")
    end = asyncio.get_running_loop().time() + 30
    while await env.on_relay_loop(running):
        assert asyncio.get_running_loop().time() < end, "the request's task did not end"
        await asyncio.sleep(0.03)


async def watchdog_rounds(env, monkeypatch, n: int = 2) -> None:
    """Until the watchdog has run `n` whole rounds from now (`_expire_control` starts each of them)."""
    mgr = env.relay.sessions
    real, begun = mgr._expire_control, []

    def counted() -> None:
        begun.append(None)
        real()

    monkeypatch.setattr(mgr, "_expire_control", counted)
    await until(lambda: len(begun) > n)


def active_writes(env, monkeypatch) -> list:
    """From now on, every write of state=active to the store: a session or a place that became active, even for a moment."""
    written: list = []
    for name in ("session_update", "participant_update"):
        def spy(*args, _real=getattr(env.relay.store, name), _name=name, **kw):
            if kw.get("state") == "active":
                written.append((_name, args))
            return _real(*args, **kw)
        monkeypatch.setattr(env.relay.store, name, spy)
    return written


def assert_full(env, data: dict, how: str, *, joined: bool) -> None:
    """The answer of a blocking open, for the caller's AI place."""
    assert set(data) == FULL, data
    s = sess(env, data["session_id"])
    names = [ALICE] if how == "open" else [ALICE, "Bob"]
    assert data["state"] == "active" and data["consent"] == "granted" and data["joined"] is joined and data["participant_kind"] == "ai"
    assert [p["name"] for p in data["participants"]] == names and data["slots_free"] == 3 - len(names)
    assert data["target"] is None and data["screen"] == "desktop" and data["idle_limit_s"] == 600
    assert data["expires_at"] == mcp_tools._iso(s.expires_at)
    assert "/view#k=" in data["viewer_url"] and data["viewer_url"] in data["link_markdown"]


def assert_info(data: dict) -> None:
    """The usual status of an admitted place: the session, no link."""
    assert {"participants", "operators", "purpose", "you", "you_idle", "idle_limit_s", "slots_free"} <= set(data), data
    assert not {"viewer_url", "link_markdown", "joined", "asking", "error"} & set(data), data


async def assert_link_works(env, data: dict, p) -> None:
    """The link of the place `p` attaches: to `p` itself when manual; for an AI place to the caller's own manual place, which the
    viewer makes and which stays in the session. So call it after whatever counts places or joins."""
    v = await attach(env, ticket_of(data))
    await v.wait(lambda: v.of("attached"))
    mine = p if p.kind == "manual" else sess(env, data["session_id"]).participant_for(p.operator, "manual")
    got = v.of("attached")[0]
    assert mine is not None and (got["kind"], got["participant_id"]) == ("manual", mine.pid), got
    await v.ws.close()


def assert_rate_limited(r: dict) -> None:
    assert r["isError"], r["text"]
    found = re.fullmatch(re.escape(ERR) + r"rate_limited: your last request on PC WIN-TEST was refused, not answered or withdrawn; "
                         r"ask again in (\d+) s", r["text"])
    assert found and 1 <= int(found[1]) <= 10, r["text"]


def test_the_decided_times():
    assert (sessions.OPEN_PAUSE_S, sessions.OPEN_CLAIM_S, sessions.OPEN_RESULT_KEEP_S) == (10.0, 120.0, 600.0)


# ------------------------------------------------------------------ 1: no answer yet

@BOTH
@pytest.mark.parametrize("wait_s", [0, 1])
def test_no_answer_yet_is_pending_and_gives_nothing_else(env, how, wait_s):
    async def go():
        r = await rig(env, how)
        got = await asyncio.wait_for(r.open(wait_s=wait_s), 20)
        assert not got["isError"], got["text"]
        await r.reached()
        data = got["data"]
        assert set(data) == PENDING, data
        assert data == {"session_id": r.sid(), "pc": sess(env, r.sid()).pc_name, "state": "pending", "asking": True}
        assert not [m for m in LINK_MARKS if m in got["text"]]
        assert len(r.asked()) == 1 and r.asked()[0]["mode"] == "ask"
        assert r.place().state == "joining" and r.place().consent is None
        await r.d.close()
    run(go())


def test_refusals_made_before_anybody_is_asked_are_errors_at_once(env):
    async def go():
        async def refused(args: dict, code: str) -> None:
            r = await asyncio.wait_for(env.tool(TOOL, {"purpose": PURPOSE, "wait_s": 50, **args}), 20)
            assert r["isError"] and code in r["text"], (code, r["text"])

        d, pc_id = await new_daemon(env)
        await refused({"pc": "pc_nope"}, "unknown_pc")
        await refused({"pc": pc_id}, "pc_offline")
        await d.connect()
        await refused({"pc": pc_id, "purpose": " "}, "purpose")
        r = await env.tool(TOOL, {"pc": pc_id, "wait_s": 50})
        assert r["isError"] and "purpose" in r["text"], r["text"]
        rds, rds_id = await tdaemon(env, RDS)
        await refused({"pc": rds_id}, "target_required")
        nobody, nobody_id = await tdaemon(env, [], features=FEATS)
        await refused({"pc": nobody_id}, "nobody_logged_in")
        assert d.starts == rds.starts == nobody.starts == []
        for daemon in (d, rds, nobody):
            await daemon.close()
    run(go())


# ------------------------------------------------------------------ 2: a slow start that asks nobody

@BOTH
def test_a_slow_start_that_asks_nobody_is_pending_with_asking_false(env, how):
    async def go():
        r = await rig(env, how)
        data = await r.pending(mode="no_prompt")
        assert data["asking"] is False
        assert (await r.status(r.sid()))["asking"] is False
        r.release()
        full = await r.status(r.sid(), wait_s=50)
        assert set(full) == FULL and full["consent"] == "not_required"
        await r.d.close()
    run(go())


# ------------------------------------------------------------------ 3: Allow within wait_s

@BOTH
def test_allow_within_wait_s_answers_like_a_blocking_open(env, how):
    async def go():
        r = await rig(env, how)
        opening = task(r.open(wait_s=50))
        await r.reached()
        assert not opening.done()
        r.release()
        got = await done(opening)
        assert not got["isError"], got["text"]
        assert_full(env, got["data"], how, joined=how == "join")
        assert got["data"]["session_id"] == r.sid() and len(r.asked()) == 1
        assert_info(await r.status(r.sid()))  # the answer has been given
        await assert_link_works(env, got["data"], r.place())
        await r.d.close()
    run(go())


# ------------------------------------------------------------------ 4: status

@BOTH
@pytest.mark.parametrize("poll", ["waiting_at_allow", "after_allow"])
def test_status_follows_the_request_and_the_first_after_allow_is_the_open_answer(env, monkeypatch, how, poll):
    async def go():
        r = await rig(env, how)
        first = await r.pending()
        sid = r.sid()
        assert await r.status(sid) == first
        assert await r.status(sid, wait_s=1) == first
        assert await r.status(sid, kind="ai") == first
        if poll == "waiting_at_allow":
            waits = record_waits(monkeypatch, sessions.Participant, "wait_settled", really_wait=True)
            polling = task(r.status(sid, wait_s=50))
            await until(lambda: waits)
            assert not polling.done()
            r.release()
            full = await done(polling)
        else:
            r.release()
            await until(lambda: r.place().state == "active")
            await requests_over(env)
            full = await r.status(sid)
        assert_full(env, full, how, joined=how == "join")
        assert full["session_id"] == sid
        again = await r.status(sid)
        assert_info(again)
        assert again["you"] == {"ai": r.place().pid} and again["state"] == "active"
        assert_info(await asyncio.wait_for(r.status(sid, wait_s=50), 20))  # an admitted place has nothing to wait for
        await assert_link_works(env, full, r.place())
        await r.d.close()
    run(go())


@BOTH
@pytest.mark.parametrize("calls", ["two_status_calls", "blocking_open_and_status"])
def test_every_call_that_waits_at_allow_gets_the_open_answer(env, monkeypatch, how, calls):
    async def go():
        r = await rig(env, how)
        opening = None
        if calls == "blocking_open_and_status":
            opening = task(r.open())  # it waits first, so it is the first to answer
            await r.reached()
        else:
            await r.pending()
        sid = r.sid()
        waits = record_waits(monkeypatch, sessions.Participant, "wait_settled", really_wait=True)
        polls = [task(r.status(sid, wait_s=50)) for _ in range(1 if opening else 2)]
        await until(lambda: len(waits) == len(polls))
        r.release()
        answers = [await done(t) for t in polls]
        if opening:
            opened = await done(opening)
            assert not opened["isError"], opened["text"]
            answers.append(opened["data"])
        assert len(answers) == 2
        for data in answers:
            assert_full(env, data, how, joined=how == "join")
        assert_info(await r.status(sid))
        await r.d.close()
    run(go())


@BOTH
@pytest.mark.parametrize("name", [TOOL, STATUS])
@pytest.mark.parametrize("asked,waited", [(50, 50), (51, 50), (120, 50)])
def test_wait_s_above_50_waits_50(env, monkeypatch, how, name, asked, waited):
    async def go():
        r = await rig(env, how)
        if name == STATUS:
            await r.pending()
        seconds = record_waits(monkeypatch, sessions.Participant, "wait_settled")  # returns at once
        if name == STATUS:
            data = await r.status(r.sid(), wait_s=asked)
        else:
            got = await asyncio.wait_for(r.open(wait_s=asked), 20)
            assert not got["isError"], got["text"]
            data = got["data"]
        assert set(data) == PENDING
        assert seconds == [waited]
        await r.d.close()
    run(go())


@BOTH
def test_wait_s_out_of_range_is_an_error(env, how):
    async def go():
        r = await rig(env, how)
        for bad in (-1, 121):
            got = await r.open(wait_s=bad)
            assert got["isError"] and "wait_s" in got["text"], got["text"]
        assert r.asked() == []
        await r.pending()
        for bad in (-1, 121):
            got = await env.tool(STATUS, {"session_id": r.sid(), "wait_s": bad}, user=r.user)
            assert got["isError"] and "wait_s" in got["text"], got["text"]
        await r.d.close()
    run(go())


# ------------------------------------------------------------------ 5: how a request ended

OUTCOMES = [("denied", "refused", "denied"), ("timeout_err", "timed_out", "timeout"), ("timeout", "timed_out", "timeout"),
            ("no_user", "failed", "no_user"), ("busy", "failed", "busy"), ("helper_failed", "failed", "helper_failed"),
            ("helper_blocked", "failed", "helper_blocked")]  # "timeout": the PC never answers


@BOTH
@pytest.mark.parametrize("answer,state,code", OUTCOMES)
def test_a_refusal_is_an_error_to_a_waiting_open_and_an_outcome_to_status(env_factory, monkeypatch, how, answer, state, code):
    silent = answer == "timeout"
    env = env_factory(settings={**HELD, "consent_timeout_s": 2.0, "open_wait_s": 4.0} if silent else dict(HELD))

    async def go():
        r = await rig(env, how)
        waits = record_waits(monkeypatch, sessions.Participant, "wait_settled", really_wait=True)
        opening = task(r.open(wait_s=50))
        await r.reached()
        sid, mine = r.sid(), r.place()
        polling = task(r.status(sid, wait_s=50))
        await until(lambda: len(waits) >= 2)  # the open and the status both wait
        r.answer(answer)
        r.release()
        got = await done(opening)
        assert got["isError"] and got["text"].startswith(f"{ERR}{code}: "), got["text"]
        out = await done(polling)
        assert set(out) == OVER, out
        assert out["session_id"] == sid and out["state"] == state and out["error"].startswith(f"{code}: ")
        assert out["pc"] == sess(env, sid).pc_name
        assert got["text"] == ERR + out["error"]
        assert await r.status(sid) == out  # the same call, the same answer
        assert await asyncio.wait_for(r.status(sid, wait_s=50), 20) == out
        assert mine.state == "left" and mine.consent is None
        await r.d.close()
    run(go())


@BOTH
def test_an_outcome_is_kept_for_a_time_and_only_for_its_caller(env, monkeypatch, how):
    async def go():
        r = await rig(env, how)
        await r.pending()
        sid = r.sid()
        r.answer("denied")
        r.release()
        out = await r.status(sid, wait_s=50)
        assert set(out) == OVER and out["state"] == "refused"
        got = await env.tool(STATUS, {"session_id": sid}, user=OP_CAROL)
        assert got["isError"] and "not_a_participant" in got["text"], got["text"]
        if how == "join":
            assert_info(await r.status(sid, user=OP_ALICE))
        monkeypatch.setattr(sessions, "OPEN_RESULT_KEEP_S", -1.0)  # older than the keep time
        got = await env.tool(STATUS, {"session_id": sid}, user=r.user)
        assert got["isError"] and "not_a_participant" in got["text"], got["text"]
        await r.d.close()
    run(go())


@pytest.mark.parametrize("how,fault,code", [("open", "recorder", "recorder_unavailable"), ("open", "journal", "journal_unavailable"),
                                            ("join", "journal", "journal_unavailable")])
def test_a_failure_of_the_relay_after_allow_is_told_as_failed(env, monkeypatch, how, fault, code):
    async def go():
        r = await rig(env, how)
        await r.pending()
        sid, mine = r.sid(), r.place()
        if fault == "recorder":
            def broken(self, monitor=0):
                raise RecorderError("no encoder")
            monkeypatch.setattr(FakeRecorder, "start", broken)
        else:
            real = env.relay.journal.append

            def append(pc_name, pc_id, session_id, operator, event, *args, **kw):
                if event == "CONSENT":
                    raise JournalError("journal not writable (OSError)")
                return real(pc_name, pc_id, session_id, operator, event, *args, **kw)
            monkeypatch.setattr(env.relay.journal, "append", append)
        written = active_writes(env, monkeypatch)
        r.release()
        out = await r.status(sid, wait_s=50)
        assert set(out) == OVER, out
        assert out["state"] == "failed" and out["error"].startswith(f"{code}: "), out
        await requests_over(env)
        assert mine.state == "left" and written == []
        await r.d.close()
    run(go())


def test_an_admitted_place_wins_over_an_old_outcome(env, monkeypatch):
    monkeypatch.setattr(sessions, "OPEN_PAUSE_S", 0.0)

    async def go():
        r = await rig(env, "join")
        await r.pending()
        sid = r.sid()
        r.answer("denied")
        r.release()
        assert (await r.status(sid, wait_s=50))["state"] == "refused"
        r.answer("grant")
        got = await r.open()
        assert not got["isError"], got["text"]
        assert_info(await r.status(sid))
        await r.close(sid)
        again = await env.tool(STATUS, {"session_id": sid}, user=r.user)
        assert again["isError"] and "not_a_participant" in again["text"], again["text"]  # not the old refusal
        await r.d.close()
    run(go())


# ------------------------------------------------------------------ 6: nothing of the session

def test_a_waiting_or_refused_joiner_is_told_nothing_of_the_session(env):
    async def go():
        r = await rig(env, "join")
        seen = [await r.open(wait_s=0)]
        await r.reached()
        sid = r.sid()
        for extra in ({}, {"kind": "ai"}, {"wait_s": 1}):
            seen.append(await env.tool(STATUS, {"session_id": sid, **extra}, user=OP_BOB))
        seen.append(await r.open())
        seen.append(await r.open(purpose="another reason"))
        r.answer("denied")
        r.release()
        seen.append(await env.tool(STATUS, {"session_id": sid, "wait_s": 50}, user=OP_BOB))
        for got in seen:
            assert not got["isError"], got["text"]
            assert set(got["data"]) in (PENDING, PENDING | {"note"}, OVER), got["data"]
            told = json.dumps(got["data"], ensure_ascii=False)
            assert not [w for w in (THEIRS, ALICE, "participants", "operators", "purpose", "target", "storage", "journal",
                                    *LINK_MARKS) if w in told], told
        assert set(seen[-1]["data"]) == OVER
        await r.d.close()
    run(go())


# ------------------------------------------------------------------ 7: nothing on the PC before Allow

def test_the_waiting_tools_above_are_every_tool_with_a_session_id():
    takes = {t["name"] for t in mcp_tools.TOOLS if "session_id" in t["inputSchema"]["properties"]}
    # support_recordings names a PC; its session_id only filters
    assert takes == {name for name, _ in WAITING_TOOLS} | {STATUS, "support_session_close", "support_recordings"}


@BOTH
def test_every_other_tool_is_refused_before_allow_and_the_pc_gets_nothing(env, how):
    async def go():
        r = await rig(env, how)
        await r.pending()
        sid, mine = r.sid(), r.place()
        before = len(r.d.received)
        for name, extra in WAITING_TOOLS:
            got = await env.tool(name, {"session_id": sid, **extra}, user=r.user)
            assert got["isError"] and got["text"].startswith(f"{ERR}not_active: "), (name, got["text"])
            assert "support_session_status" in got["text"], (name, got["text"])
        assert [m["t"] for m in r.d.received[before:] if m["t"] not in QUIET] == []
        assert mine.state == "joining" and mine.hold_until == 0.0
        await r.d.close()
    run(go())


# ------------------------------------------------------------------ 8: the withdrawal

@BOTH
@pytest.mark.parametrize("first", ["blocking", "wait_s"])
def test_close_withdraws_a_waiting_request(env, monkeypatch, how, first):
    async def go():
        r = await rig(env, how)
        written = active_writes(env, monkeypatch)
        waits = record_waits(monkeypatch, sessions.Participant, "wait_settled", really_wait=True)
        if first == "blocking":
            waiting = task(r.open())
            await r.reached()
        else:
            await r.pending()
            waits.clear()
            waiting = task(env.tool(STATUS, {"session_id": r.sid(), "wait_s": 50}, user=r.user))
            await until(lambda: waits)
        sid, mine = r.sid(), r.place()
        closed = await r.close(sid)
        assert closed["ended"] is (how == "open")
        theirs = {"operators_left", "recording_path"}  # never told to a joiner that was not admitted
        assert theirs & set(closed) == (theirs if how == "open" else set()), closed
        got = await done(waiting)  # the PC has not answered and will not for a while
        if first == "blocking":
            assert got["isError"] and got["text"].startswith(f"{ERR}withdrawn: "), got["text"]
            assert "pc_offline" not in got["text"]
        else:
            assert not got["isError"], got["text"]
            assert set(got["data"]) == OVER and got["data"]["state"] == "withdrawn"
        out = await r.status(sid)
        assert set(out) == OVER and out["state"] == "withdrawn" and out["error"].startswith("withdrawn: "), out
        await r.d.wait_for(lambda: r.pc_told(mine), 30)

        r.release()  # the PC user presses Allow after all
        await requests_over(env)
        assert mine.state == "left" and mine.consent is None and written == []
        assert await r.status(sid) == out
        journal = env.journal()
        if how == "open":
            assert "result=granted" not in journal
            assert sess(env, sid).state == "ended" and sess(env, sid).end_reason == "operator_close"
        else:
            assert f"result=granted pid={mine.pid}" not in journal
            s = sess(env, sid)
            assert s.state == "active" and [p.name for p in s.live_participants()] == [ALICE]
            assert not (await env.tool("support_clipboard_get", {"session_id": sid}))["isError"]  # the other place goes on
        await r.d.close()
    run(go())


@BOTH
def test_a_close_after_allow_is_an_ordinary_close(env, how):
    async def go():
        r = await rig(env, how)
        mine = await r.allowed()
        sid = r.sid()
        closed = await r.close(sid)
        assert closed["ended"] is (how == "open")
        assert mine.left_reason == "operator_close" and "withdrawn" not in env.journal()
        got = await env.tool(STATUS, {"session_id": sid}, user=r.user)
        if how == "open":
            assert not got["isError"], got["text"]
            assert got["data"]["state"] == "ended" and got["data"]["end_reason"] == "operator_close"
            assert "viewer_url" not in got["data"]
            assert re.search(r"SESSION_END \| .*reason=operator_close", env.journal())
        else:
            assert got["isError"] and "not_a_participant" in got["text"], got["text"]
            assert re.search(rf"PARTICIPANT_LEAVE \| pid={mine.pid} .*reason=operator_close", env.journal())
        await r.d.close()
    run(go())


# ------------------------------------------------------------------ 9: the session ends under a waiting request

@pytest.mark.parametrize("how,end,code", [("join", "last_place", "session_ended"), ("join", "abort", "session_ended"),
                                          ("join", "tunnel", "pc_offline"), ("open", "tunnel", "pc_offline")])
def test_a_request_whose_session_ends_is_failed(env, monkeypatch, how, end, code):
    async def go():
        r = await rig(env, how)
        await r.pending()
        sid = r.sid()
        waits = record_waits(monkeypatch, sessions.Participant, "wait_settled", really_wait=True)
        again = task(r.open(wait_s=50))
        polling = task(r.status(sid, wait_s=50))
        await until(lambda: len(waits) >= 2)
        if end == "last_place":
            got = await env.tool("support_session_close", {"session_id": sid}, user=OP_ALICE)
            assert not got["isError"] and got["data"]["ended"] is True, got["text"]
        elif end == "abort":
            await r.d.end_session("client_abort")
        else:
            await r.d.close()
        got = await done(again)
        assert got["isError"] and got["text"].startswith(f"{ERR}{code}: "), got["text"]
        out = await done(polling)
        assert set(out) == OVER and out["state"] == "failed" and out["error"].startswith(f"{code}: "), out
        if end != "tunnel":  # nobody refused: no pause
            r.release()
            r.d.join_gate = None
            fresh = await r.open()
            assert not fresh["isError"], fresh["text"]
            assert fresh["data"]["session_id"] != sid
            await r.d.close()
    run(go())


# ------------------------------------------------------------------ 10: the first reason stands

@BOTH
@pytest.mark.parametrize("later", ["open_wait", "refusal", "tunnel"])
def test_a_withdrawn_request_stays_withdrawn(env_factory, how, later):
    env = env_factory(settings={**HELD, "consent_timeout_s": 2.0, "open_wait_s": 6.0} if later == "open_wait" else dict(HELD))

    async def go():
        r = await rig(env, how)
        await r.pending()
        sid = r.sid()
        await r.close(sid)
        out = await r.status(sid)
        assert out["state"] == "withdrawn"
        if later == "refusal":
            r.answer("denied")
            r.release()
        elif later == "tunnel":
            await r.d.close()
        await requests_over(env)
        assert await r.status(sid) == out
        if later != "tunnel":
            await r.d.close()
    run(go())


# ------------------------------------------------------------------ 11: access

@BOTH
def test_a_revoked_token_ends_the_waiting_request(env, monkeypatch, how):
    async def go():
        r = await rig(env, how)
        written = active_writes(env, monkeypatch)
        opening = task(r.open())
        await r.reached()
        mine = r.place()
        assert env.relay.auth.disable_operator(r.user)
        got = await done(opening)
        assert got["isError"] and got["text"].startswith(f"{ERR}operator_revoked: "), got["text"]
        await r.d.wait_for(lambda: r.pc_told(mine), 30)
        r.release()
        await requests_over(env)
        assert mine.state == "left" and mine.consent is None and written == []
        await r.d.close()
    run(go())


@BOTH
@pytest.mark.parametrize("name", [TOOL, STATUS])
def test_a_waiting_call_of_another_token_is_checked_after_its_wait(env, monkeypatch, how, name):
    async def go():
        r = await rig(env, how)
        await r.pending()  # the place is of the caller's first token
        sid, mine = r.sid(), r.place()
        first = env.tokens[r.user]
        second_id, env.tokens[r.user] = env.relay.auth.create_token(r.user, "second")
        waits = record_waits(monkeypatch, sessions.Participant, "wait_settled", really_wait=True)
        call = r.open(wait_s=50) if name == TOOL else env.tool(STATUS, {"session_id": sid, "wait_s": 50}, user=r.user)
        waiting = task(call)
        await until(lambda: waits)
        env.tokens[r.user] = first
        assert env.relay.auth.revoke_token(second_id)
        r.release()
        got = await done(waiting)
        assert got["isError"] and got["text"].startswith(f"{ERR}access_ended: "), got["text"]
        await until(lambda: mine.state == "active")  # the place's own token is still good
        await requests_over(env)
        assert_full(env, await r.status(sid), how, joined=how == "join")  # the refused call took nothing of the answer
        await r.d.close()
    run(go())


@BOTH
@pytest.mark.parametrize("fault", ["revoked", "store_fails"])
def test_access_is_checked_again_at_allow(env_factory, monkeypatch, how, fault):
    env = env_factory(settings={**HELD, "watchdog_s": 60.0})  # no sweep comes before Allow

    async def go():
        r = await rig(env, how)
        written = active_writes(env, monkeypatch)
        opening = task(r.open())
        await r.reached()
        sid, mine = r.sid(), r.place()
        if fault == "revoked":
            assert env.relay.auth.disable_operator(r.user)
        else:
            def broken(*args, **kw):
                raise RuntimeError("auth store unreadable")
            monkeypatch.setattr(env.relay.auth, "credential_live", broken)
        assert mine.state == "joining"
        r.release()
        got = await done(opening)
        assert got["isError"] and got["text"].startswith(f"{ERR}operator_revoked: "), got["text"]
        await r.d.wait_for(lambda: r.pc_told(mine), 30)
        await requests_over(env)
        assert mine.state == "left" and mine.consent is None and written == []
        who = f" pid={mine.pid}" if how == "join" else ""
        assert f"| CONSENT | result=denied reason=access_ended daemon_answered=granted{who}" in env.journal()
        assert f"result=granted{who}" not in env.journal()
        s = sess(env, sid)
        if how == "open":
            assert s.state == "ended" and s.end_reason == "operator_revoked"
        else:
            assert s.state == "active" and [p.name for p in s.live_participants()] == [ALICE]
        await r.d.close()
    run(go())


def test_access_is_checked_at_allow_for_a_place_a_viewer_link_asks_for(env_factory):
    env = env_factory(settings={**HELD, "watchdog_s": 60.0})

    async def go():
        d, pc_id, data = await open_session(env, kind="ai")
        d.join_gate = asyncio.Event()
        v = await attach(env, ticket_of(data))  # the person's own manual place, asked for by the link of the AI place
        await d.wait_for(lambda: d.joins, 30)
        mine = place_of(env, data["session_id"], OP_ALICE, "manual")
        assert env.relay.auth.disable_operator(OP_ALICE)
        d.join_gate.set()
        await asyncio.wait_for(v.closed.wait(), 20)
        assert not v.of("attached") and [m["reason"] for m in v.of("error")] == ["operator_revoked"], v.msgs
        assert mine.state == "left" and mine.consent is None
        assert f"reason=access_ended daemon_answered=not_required pid={mine.pid}" in env.journal()  # its join is no_prompt
        await d.close()
    run(go())


@BOTH
@pytest.mark.parametrize("end", ["principals_end", "suspend"])
@pytest.mark.parametrize("sweep", ["admin", "mark_only"])
def test_gateway_access_that_ends_before_allow_admits_nobody(env_factory, monkeypatch, how, end, sweep):
    env = pools_env(env_factory, **HELD)

    async def go():
        d, pc_id = await pool_daemon(env, "a")
        gate = asyncio.Event()
        if how == "join":
            await gok(env, "a", TOOL, {"pc": pc_id, "purpose": THEIRS, "kind": "manual"}, user=USER2)
            d.join_gate = gate
        else:
            d.start_gate = gate
        written = active_writes(env, monkeypatch)
        opening = task(g(env, "a", TOOL, {"pc": pc_id, "purpose": PURPOSE, "kind": "ai"}, user=USER1))
        asked = d.joins if how == "join" else d.starts
        await d.wait_for(lambda: asked, 30)
        sid = asked[0]["session_id"]
        mine = place_of(env, sid, USER1)
        if sweep == "admin":  # the admin call itself ends the request
            path, body = GATEWAY_END[end]
            answered = await aadm(env, "POST", path, body)
            assert answered.status_code == 200, answered.text
        else:  # only the state that later checks read: the check at Allow has to refuse
            if end == "principals_end":
                env.relay.store.principal_end_mark(USER1, "a")
            else:
                env.relay.store.pool_set_state("a", "suspended", "test")
            assert mine.state == "joining"
            gate.set()
        got = await done(opening)
        assert got["isError"], got["text"]
        gate.set()
        await requests_over(env)
        assert mine.state == "left" and mine.consent is None and written == []
        assert ("reason=access_ended" in env.journal()) is (sweep == "mark_only")
        if sweep == "admin" and end == "suspend":  # the pool's sessions end as a whole
            await until(lambda: sess(env, sid).state == "ended")
        elif how == "join":
            await d.wait_for(lambda: any(m["participant_id"] == mine.pid for m in d.leaves), 30)
            assert sess(env, sid).state == "active"
        else:
            await d.wait_for(lambda: any(m["session_id"] == sid for m in d.stopped_by_relay), 30)
        await d.close()
    run(go())


# ------------------------------------------------------------------ 12: allowed, and nobody comes

@BOTH
def test_an_allowed_place_that_nobody_calls_for_leaves(env, monkeypatch, how):
    async def go():
        r = await rig(env, how)
        mine = await r.allowed()
        sid = r.sid()
        s = sess(env, sid)
        await env.rewind_activity(100, mine)
        await watchdog_rounds(env, monkeypatch)
        assert mine.live
        await env.rewind_activity(21, mine)
        await until(lambda: not mine.live)
        assert mine.left_reason == "unclaimed"
        why = "unclaimed: no call on the session within 120 s after the PC user allowed it"
        if how == "join":
            await r.d.wait_for(lambda: r.pc_told(mine), 30)
            assert f"| PARTICIPANT_LEAVE | pid={mine.pid} by=relay reason=unclaimed" in env.journal()
            assert s.state == "active" and [p.name for p in s.live_participants()] == [ALICE]
            got = await env.tool(STATUS, {"session_id": sid}, user=r.user)
            assert got["isError"] and "not_a_participant" in got["text"] and why in got["text"], got["text"]
        else:
            await until(lambda: s.state == "ended")
            await r.d.wait_for(lambda: r.pc_told(mine), 30)
            assert "| SESSION_END | by=relay reason=unclaimed" in env.journal() and s.end_reason == "unclaimed"
            out = await r.status(sid)
            assert out["state"] == "ended" and out["end_reason"] == "unclaimed" and "viewer_url" not in out
            got = await env.tool("support_exec", {"session_id": sid, "command": "hostname"}, user=r.user)
            assert got["isError"] and "session_ended" in got["text"] and why in got["text"], got["text"]
        await r.d.close()
    run(go())


async def call_ok(env, name: str, args: dict, user: str) -> None:
    got = await env.tool(name, args, user=user)
    assert not got["isError"], got["text"]


@BOTH
@pytest.mark.parametrize("call", ["status", "link", "exec", "hold", "open", "waiting_status"])
def test_a_call_on_the_session_keeps_an_allowed_place(env, monkeypatch, how, call):
    async def go():
        r = await rig(env, how)
        if call == "waiting_status":  # a status that waits when the PC user allows
            await r.pending()
            mine, sid = r.place(), r.sid()
            waits = record_waits(monkeypatch, sessions.Participant, "wait_settled", really_wait=True)
            polling = task(r.status(sid, wait_s=50))
            await until(lambda: waits)
            r.release()
            assert set(await done(polling)) == FULL
            await requests_over(env)
        else:
            mine = await r.allowed()
            sid = r.sid()
            if call == "status":
                assert set(await r.status(sid)) == FULL
            elif call == "link":
                await call_ok(env, "support_session_link", {"session_id": sid}, r.user)
            elif call == "exec":
                await call_ok(env, "support_exec", {"session_id": sid, "command": "hostname"}, r.user)
            elif call == "hold":
                await call_ok(env, "support_session_hold", {"session_id": sid, "minutes": 1}, r.user)
            else:
                got = await r.open()
                assert not got["isError"] and got["data"]["joined"] is False, got["text"]
        await env.rewind_activity(121, mine)
        await watchdog_rounds(env, monkeypatch)
        assert mine.live and mine.state == "active"
        await r.d.close()
    run(go())


@pytest.mark.parametrize("call", ["link", "status"])
def test_a_call_for_the_callers_other_place_keeps_both(env, monkeypatch, call):
    async def go():
        d, pc_id, data = await open_session(env, kind="manual")
        sid = data["session_id"]
        d.join_gate = asyncio.Event()
        await call_ok(env, TOOL, {"pc": pc_id, "purpose": PURPOSE, "kind": "ai", "wait_s": 0}, OP_ALICE)
        await d.wait_for(lambda: d.joins, 30)
        mine = place_of(env, sid, OP_ALICE)
        d.join_gate.set()
        await until(lambda: mine.state == "active")
        await requests_over(env)
        name = "support_session_link" if call == "link" else STATUS
        await call_ok(env, name, {"session_id": sid, "kind": "manual"}, OP_ALICE)
        await env.rewind_activity(121, mine)
        await watchdog_rounds(env, monkeypatch)
        assert mine.live
        await d.close()
    run(go())


@BOTH
def test_the_list_of_pcs_and_calls_made_before_allow_do_not_keep_a_place(env, monkeypatch, how):
    async def go():
        r = await rig(env, how)
        await r.pending()
        sid, mine = r.sid(), r.place()
        await r.status(sid)
        await r.status(sid, wait_s=1)
        refused = await env.tool("support_session_link", {"session_id": sid}, user=r.user)
        assert refused["isError"]
        r.release()
        await until(lambda: mine.state == "active")
        await requests_over(env)
        await call_ok(env, "support_list_pcs", {}, r.user)
        if how == "join":  # somebody else's call on the session is not the caller's
            assert_info(await r.status(sid, user=OP_ALICE))
        await env.rewind_activity(121, mine)
        await until(lambda: not mine.live)
        assert mine.left_reason == "unclaimed"
        await r.d.close()
    run(go())


@BOTH
@pytest.mark.parametrize("wait", [{}, {"wait_s": 50}], ids=["blocking", "wait_s"])
def test_an_open_that_answered_with_the_place_is_never_unclaimed(env, monkeypatch, how, wait):
    async def go():
        r = await rig(env, how)
        r.release()
        got = await r.open(**wait)
        assert not got["isError"], got["text"]
        mine = r.place()
        await env.rewind_activity(121, mine)
        await watchdog_rounds(env, monkeypatch)
        assert mine.live
        await r.d.close()
    run(go())


def test_a_session_asked_for_again_by_a_viewer_link_is_never_unclaimed(env, monkeypatch):
    async def go():
        d, pc_id, data = await open_session(env)
        first, secret = await first_open(env, data)
        v = await ended_link(env, d, data, secret, first)
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("attached"))
        s = env.relay.sessions.for_pc(pc_id)
        await env.rewind_activity(121, s.opener)
        await watchdog_rounds(env, monkeypatch)
        assert s.opener.live and s.state == "active"
        await v.ws.close()
        await d.close()
    run(go())


def test_a_quick_session_is_never_unclaimed(qenv, monkeypatch):  # noqa: F811
    async def go():
        d, pc_id, _ = await launch(qenv)
        s = await live_session(qenv, pc_id)
        await qenv.rewind_activity(121, s.opener)
        await watchdog_rounds(qenv, monkeypatch)
        assert s.opener.live and s.state == "active"
        await d.close()
    run(go())


def test_a_shorter_idle_limit_still_applies_to_an_unclaimed_place(env_factory):
    env = env_factory(settings={**HELD, "idle_s": 60.0})

    async def go():
        r = await rig(env, "join")
        mine = await r.allowed()
        await env.rewind_activity(61, mine)
        await until(lambda: not mine.live)
        assert mine.left_reason == "idle"
        await r.d.close()
    run(go())


# ------------------------------------------------------------------ 13: a repeated open

@BOTH
@pytest.mark.parametrize("first", ["blocking", "wait_s"])
def test_a_repeated_open_waits_for_the_same_request(env, monkeypatch, how, first):
    async def go():
        r = await rig(env, how)
        if first == "blocking":
            opening = task(r.open())
            await r.reached()
        else:
            await r.pending()
        sid = r.sid()
        for extra in ({}, {"wait_s": 0}):
            got = await asyncio.wait_for(r.open(**extra), 20)
            assert not got["isError"], got["text"]
            assert set(got["data"]) == PENDING and got["data"]["session_id"] == sid, got["data"]
        for other in ({"purpose": "another reason"}, {"mode": "no_prompt"}):
            got = await asyncio.wait_for(r.open(**other), 20)
            assert not got["isError"], got["text"]
            assert set(got["data"]) == PENDING | {"note"} and got["data"]["session_id"] == sid, got["data"]
            assert "first request was kept" in got["data"]["note"] and "support_session_close" in got["data"]["note"]
        assert len(r.asked()) == 1
        if first == "blocking":
            assert not opening.done()
        waits = record_waits(monkeypatch, sessions.Participant, "wait_settled", really_wait=True)
        waiting = task(r.open(wait_s=50))
        await until(lambda: waits)
        r.release()
        answers = [await done(waiting)] + ([await done(opening)] if first == "blocking" else [])
        for got in answers:
            assert not got["isError"], got["text"]
            assert_full(env, got["data"], how, joined=how == "join")
        again = await r.open()  # after Allow: the same place
        assert not again["isError"], again["text"]
        assert_full(env, again["data"], how, joined=False)
        assert again["data"]["session_id"] == sid and len(r.asked()) == 1
        await r.d.close()
    run(go())


@BOTH
def test_two_opens_at_once_make_one_prompt(env, how):
    async def go():
        r = await rig(env, how)
        a, b = await asyncio.wait_for(asyncio.gather(r.open(wait_s=1), r.open(wait_s=1)), 20)
        for got in (a, b):
            assert not got["isError"], got["text"]
            assert set(got["data"]) == PENDING, got["data"]
        assert a["data"]["session_id"] == b["data"]["session_id"]
        await r.reached()
        r.release()
        assert set(await r.status(r.sid(), wait_s=50)) == FULL
        assert len(r.asked()) == 1
        await r.d.close()
    run(go())


@BOTH
def test_the_other_kind_is_busy_while_a_request_waits(env, how):
    async def go():
        r = await rig(env, how)
        await r.pending()
        got = await asyncio.wait_for(r.open(kind="manual", wait_s=0), 20)
        assert got["isError"] and got["text"].startswith(f"{ERR}busy: "), got["text"]
        assert len(r.asked()) == 1
        await r.d.close()
    run(go())


def test_another_operator_is_busy_while_the_session_is_not_started(env):
    async def go():
        r = await rig(env, "open")
        await r.pending()
        got = await asyncio.wait_for(r.open(user=OP_BOB, wait_s=0), 20)
        assert got["isError"] and got["text"].startswith(f"{ERR}busy: ") and "not started" in got["text"], got["text"]
        assert len(r.asked()) == 1
        await r.d.close()
    run(go())


def test_a_place_that_a_viewer_link_asks_for_stays_busy(env):
    async def go():
        d, pc_id, data = await open_session(env, kind="ai")
        d.join_gate = asyncio.Event()
        v = await attach(env, ticket_of(data))
        await d.wait_for(lambda: d.joins, 30)
        for extra in ({}, {"wait_s": 0}):
            got = await asyncio.wait_for(env.tool(TOOL, {"pc": pc_id, "purpose": PURPOSE, "kind": "manual", **extra}), 20)
            assert got["isError"] and got["text"].startswith(f"{ERR}busy: "), got["text"]
        d.join_gate.set()
        await v.wait(lambda: v.of("attached"))
        assert len(d.joins) == 1
        await v.ws.close()
        await d.close()
    run(go())


def test_another_windows_user_is_another_request(env):
    async def go():
        d, pc_id = await mdaemon(env)
        d.start_gate = asyncio.Event()

        async def ask(user: str) -> dict:
            got = await asyncio.wait_for(env.tool(TOOL, {"pc": pc_id, "purpose": PURPOSE, "kind": "ai", "user": user, "wait_s": 0}), 20)
            assert not got["isError"], got["text"]
            assert set(got["data"]) == PENDING, got["data"]
            return got["data"]

        a = await ask("EXAMPLE\\a")
        b = await ask("EXAMPLE\\b")
        assert a["session_id"] != b["session_id"]
        await d.wait_for(lambda: len(d.starts) == 2, 30)
        assert (await ask("EXAMPLE\\a"))["session_id"] == a["session_id"]
        assert len(d.starts) == 2
        d.start_gate.set()
        await d.close()
    run(go())


# ------------------------------------------------------------------ 14: the pause

async def fail_a_request(r: Rig, how_it_failed: str) -> str:
    """One request of the caller ends without Allow; the PC user would allow the next one at once. Returns the session id."""
    await r.pending()
    sid = r.sid()
    if how_it_failed == "withdrawn":
        await r.close(sid)
        r.release()
    else:
        r.answer(how_it_failed)
        r.release()
    out = await r.status(sid, wait_s=50)
    assert out["state"] == {"denied": "refused", "timeout_err": "timed_out", "withdrawn": "withdrawn"}.get(how_it_failed, "failed"), out
    await requests_over(r.env)
    r.answer("grant")
    return sid


@BOTH
@pytest.mark.parametrize("failure", ["denied", "timeout_err", "withdrawn"])
def test_after_a_refused_request_the_caller_waits_before_it_asks_again(env, how, failure):
    async def go():
        r = await rig(env, how)
        await fail_a_request(r, failure)
        asked = len(r.asked())
        for extra in ({}, {"wait_s": 0}, {"wait_s": 50}, {"kind": "manual"}):
            assert_rate_limited(await asyncio.wait_for(r.open(**extra), 20))
        assert len(r.asked()) == asked
        await r.d.close()
    run(go())


@BOTH
def test_a_refused_blocking_open_starts_the_pause_too(env, how):
    async def go():
        r = await rig(env, how)
        r.answer("denied")
        r.release()
        got = await r.open()
        assert got["isError"] and got["text"].startswith(f"{ERR}denied: "), got["text"]
        r.answer("grant")
        assert_rate_limited(await r.open())
        assert len(r.asked()) == 1
        await r.d.close()
    run(go())


@BOTH
def test_the_pause_ends(env, monkeypatch, how):
    monkeypatch.setattr(sessions, "OPEN_PAUSE_S", 1.0)

    async def go():
        r = await rig(env, how)
        await fail_a_request(r, "denied")
        end = asyncio.get_running_loop().time() + 30
        while (got := await r.open())["isError"]:
            assert "rate_limited" in got["text"] and asyncio.get_running_loop().time() < end, got["text"]
            await asyncio.sleep(0.1)
        assert_full(env, got["data"], how, joined=how == "join")
        await r.d.close()
    run(go())


@BOTH
@pytest.mark.parametrize("failure", ["busy", "no_user", "helper_failed"])
def test_a_failure_that_is_no_answer_of_the_user_starts_no_pause(env, how, failure):
    async def go():
        r = await rig(env, how)
        await fail_a_request(r, failure)
        got = await r.open()
        assert not got["isError"], got["text"]
        assert_full(env, got["data"], how, joined=how == "join")
        await r.d.close()
    run(go())


def test_the_pause_is_per_caller_and_pc(env):
    async def go():
        r = await rig(env, "open")
        await fail_a_request(r, "denied")
        other, other_id = await new_daemon(env)
        await other.connect()
        await call_ok(env, TOOL, {"pc": other_id, "purpose": PURPOSE}, OP_ALICE)  # the same caller, another PC
        await call_ok(env, TOOL, {"pc": r.pc_id, "purpose": PURPOSE}, OP_BOB)  # another caller, the same PC
        asked = len(r.d.joins)
        assert_rate_limited(await r.open())  # Alice would now join Bob's session: still her pause
        assert len(r.d.joins) == asked
        await other.close()
        await r.d.close()
    run(go())


def test_a_paused_caller_still_gets_a_link_to_its_own_place(env):
    async def go():
        d, pc_id, data = await open_session(env, kind="manual")
        d.join_consent = "denied"
        ask = {"pc": pc_id, "purpose": PURPOSE, "kind": "ai"}
        assert (await env.tool(TOOL, ask))["isError"]
        assert_rate_limited(await env.tool(TOOL, ask))
        got = await env.tool(TOOL, {**ask, "kind": "manual"})
        assert not got["isError"], got["text"]
        assert set(got["data"]) == FULL and got["data"]["joined"] is False and got["data"]["session_id"] == data["session_id"]
        await d.close()
    run(go())


@BOTH
def test_the_pause_does_not_stop_an_open_that_asks_nobody(env, how):
    async def go():
        r = await rig(env, how)
        await fail_a_request(r, "denied")
        got = await r.open(mode="no_prompt")
        assert not got["isError"], got["text"]
        assert set(got["data"]) == FULL and got["data"]["consent"] == "not_required"
        await r.d.close()
    run(go())


def test_the_pause_stops_no_prompt_too_when_the_pc_itself_asks(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=PFEATS, consent="denied")
        ask = {"pc": pc_id, "purpose": PURPOSE, "kind": "ai"}
        got = await env.tool(TOOL, ask)
        assert got["isError"] and "denied" in got["text"], got["text"]
        d.consent = "grant"
        assert_rate_limited(await env.tool(TOOL, {**ask, "mode": "no_prompt"}))
        assert len(d.starts) == 1
        await d.close()
    run(go())


def test_the_pause_hides_no_other_refusal(env):
    async def go():
        r = await rig(env, "open")
        await fail_a_request(r, "denied")
        await r.d.close()
        await until(lambda: env.relay.registry.get(r.pc_id) is None)
        got = await r.open()
        assert got["isError"] and got["text"].startswith(f"{ERR}pc_offline: "), got["text"]
    run(go())


def test_a_refusal_on_a_viewer_link_starts_no_pause(env):
    async def go():
        d, pc_id, data = await open_session(env, kind="ai")
        d.join_consent = "denied"
        v = await attach(env, ticket_of(data))
        await asyncio.wait_for(v.closed.wait(), 20)
        assert [m["reason"] for m in v.of("error")] == ["denied"], v.msgs
        d.join_consent = "grant"
        await call_ok(env, TOOL, {"pc": pc_id, "purpose": PURPOSE, "kind": "manual"}, OP_ALICE)
        await d.close()
    run(go())


# ------------------------------------------------------------------ 15: an admitted place and a waiting one

def test_status_chooses_between_an_admitted_place_and_a_waiting_request(env):
    async def go():
        d, pc_id, data = await open_session(env, kind="manual")
        sid = data["session_id"]
        r = Rig(env, d, pc_id, "join")
        r.user = OP_ALICE  # her own second place
        pending = await r.pending()

        def manual_info(out: dict) -> None:
            assert_info(out)
            assert "manual" in out["you"] and set(out["you_idle"]) == {"manual"}

        manual_info(await r.status(sid))
        manual_info(await asyncio.wait_for(r.status(sid, kind="manual", wait_s=50), 20))
        assert await r.status(sid, kind="ai") == pending
        assert await r.status(sid, wait_s=1) == pending  # a wait is about the request that waits
        r.answer("denied")
        r.release()
        out = await r.status(sid, kind="ai", wait_s=50)
        assert set(out) == OVER and out["state"] == "refused"
        manual_info(await r.status(sid))
        manual_info(await asyncio.wait_for(r.status(sid, wait_s=50), 20))
        assert await r.status(sid, kind="ai") == out
        await d.close()
    run(go())


# ------------------------------------------------------------------ 16: a blocking open

@BOTH
def test_a_blocking_open_whose_client_is_gone_goes_on(env, how):
    async def go():
        r = await rig(env, how)
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": TOOL, "arguments": {"pc": r.pc_id, "purpose": PURPOSE, "kind": "ai"}}}).encode()
        head = (f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{env.port}\r\nAuthorization: Bearer {env.token_for(r.user)}\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n").encode()
        _, writer = await asyncio.open_connection("127.0.0.1", env.port)
        writer.write(head + body)
        await writer.drain()
        await r.reached()
        mine = r.place()
        writer.close()
        await writer.wait_closed()
        assert mine.state == "joining"
        r.release()
        await until(lambda: mine.state == "active")
        await requests_over(env)
        assert not r.pc_told(mine)
        await call_ok(env, "support_exec", {"session_id": r.sid(), "command": "hostname"}, r.user)
        await r.d.close()
    run(go())
