# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""`support_session_hold`: a held place does not leave as idle before `held_until`, and nothing else that ends a place or a session
changes. The idle clocks and the ends of the holds are aged by hand: no result depends on the runner's speed."""
from __future__ import annotations

import asyncio
import json
import re
import time

import pytest

from conftest import IDLE_CLOCK, OP_ALICE, OP_BOB, new_daemon, run
from fake_daemon import DEFAULT_FEATURES
from it_support import app, mcp_tools
from it_support.config import Settings
from it_support.journal import JournalError
from test_call_hold import past_the_limit
from test_default_kind import NOT_JOINED
from test_file_links import iso_to_epoch, tools_listed
from test_gateway_pools import g, gok, gpost, pools_env, rpc
from test_idle_limit import ERR, T, assert_left, call, idle_out, idle_why, left, opened, place, started, status
from test_idle_race import hold_leaves
from test_multi_operator import journal_rows, sess, until
from test_pools_admin import pool_daemon
from test_viewer import attach, ticket_of

TOOL = "support_session_hold"
TWO = ((OP_ALICE, "ai"), (OP_BOB, "ai"))
ALL_LISTS = ("TOOLS", "TOOLS_CONSENT", "TOOLS_NO_LINKS", "TOOLS_CONSENT_NO_LINKS")


async def hold(env, sid, minutes=10, user=OP_ALICE, **args) -> dict:
    r = await env.tool(TOOL, {"session_id": sid, "minutes": minutes, **args}, user=user)
    assert not r["isError"], r["text"]
    return r["data"]


async def hold_refused(env, sid, minutes=10, user=OP_ALICE, **args) -> str:
    r = await env.tool(TOOL, {"session_id": sid, "minutes": minutes, **args}, user=user)
    assert r["isError"], r["text"]
    return r["text"]


async def expire_hold(env, *places) -> None:
    """The holds of these places are over."""
    async def go() -> None:
        for p in places:
            p.hold_until = time.time() - 1
    await env.on_relay_loop(go)


def hold_lines(env) -> list[list[str]]:
    return [r for r in journal_rows(env) if len(r) == 5 and r[3] == "PLACE_HOLD"]


def assert_no_hold(env, sid) -> None:
    assert [p.hold_until for p in sess(env, sid).participants.values() if p.hold_until] == []
    assert hold_lines(env) == []


# ------------------------------------------------------------------ the answer

def test_the_answer_and_the_place(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        data = await opened(env, pc_id)
        sid = data["session_id"]
        mine = place(env, sid)
        assert mine.hold_until == 0.0
        before = time.time()
        out = await hold(env, sid, 10)
        after = time.time()
        assert set(out) == {"session_id", "kind", "held_until", "idle_limit_s", "expires_at"}
        assert out["session_id"] == sid and out["kind"] == "ai"
        assert out["idle_limit_s"] == 600 and type(out["idle_limit_s"]) is int
        assert out["expires_at"] == data["expires_at"]
        assert re.fullmatch(T, out["held_until"]), out["held_until"]
        assert before + 600 - 1 <= iso_to_epoch(out["held_until"]) <= after + 600
        assert before + 600 <= mine.hold_until <= after + 600  # a wall clock time, as expires_at
        await d.close()
    run(go())


def test_a_hold_may_go_past_the_end_of_the_session(env_factory):
    env = env_factory(settings={**IDLE_CLOCK, "max_session_s": 300.0})

    async def go():
        d, _, sid = await started(env)
        out = await hold(env, sid, 20)
        assert iso_to_epoch(out["held_until"]) > iso_to_epoch(out["expires_at"])
        await d.close()
    run(go())


def test_without_an_idle_limit_a_hold_is_accepted(env_factory):
    env = env_factory(settings={**IDLE_CLOCK, "idle_s": float("inf")})

    async def go():
        d, _, sid = await started(env)
        out = await hold(env, sid, 5)
        assert out["idle_limit_s"] is None and out["held_until"]
        await d.close()
    run(go())


def test_a_manual_place_can_be_held(env):
    async def go():
        d, _, sid = await started(env, (OP_ALICE, "manual"))
        assert (await hold(env, sid, 5))["kind"] == "manual"
        assert place(env, sid, kind="manual").hold_until > time.time()
        await d.close()
    run(go())


def test_the_hold_is_a_call_that_restarts_the_clock(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env)
        await env.rewind_activity(100, place(env, sid))
        await hold(env, sid)
        assert (await status(env, sid))["you_idle"]["ai"]["idle_s"] < 100
        await d.close()
    run(go())


# ------------------------------------------------------------------ what a hold keeps

def test_a_held_place_does_not_leave_as_idle(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, *TWO)
        alice = place(env, sid)
        await hold(env, sid, 10)
        await past_the_limit(env, place(env, sid, OP_BOB), alice)
        assert sess(env, sid).state == "active"
        r = await call(env, "support_exec", sid)
        assert not r["isError"], r["text"]
        await d.close()
    run(go())


def test_a_hold_is_for_one_place(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_ALICE, "manual"), (OP_BOB, "ai"))
        ai, manual, bob = place(env, sid), place(env, sid, kind="manual"), place(env, sid, OP_BOB)
        await hold(env, sid, 10, kind="ai")
        assert manual.hold_until == 0.0 and bob.hold_until == 0.0
        await env.rewind_activity(700, ai, manual, bob)  # in one step: one look judges all three
        await until(lambda: not manual.live and not bob.live, 30)
        assert ai.live and not ai.leaving and sess(env, sid).state == "active"
        await d.close()
    run(go())


def test_when_the_hold_is_over_an_old_clock_makes_the_place_leave(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, *TWO)
        s, alice = sess(env, sid), place(env, sid)
        await hold(env, sid, 10)
        await past_the_limit(env, place(env, sid, OP_BOB), alice)
        await expire_hold(env, alice)
        await until(lambda: s.ended.is_set(), 30)
        assert s.end_reason == "idle" and not alice.live
        await d.close()
    run(go())


def test_when_the_hold_is_over_a_young_clock_keeps_the_place(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, *TWO)
        alice, bob = place(env, sid), place(env, sid, OP_BOB)
        await hold(env, sid, 1)  # shorter than what is left of idle_s: the clock decides
        await env.rewind_activity(100, alice)  # more than the hold, less than idle_s
        await expire_hold(env, alice)
        await idle_out(env, bob)  # the look that removed Bob has judged Alice too
        assert alice.live and not alice.leaving
        await d.close()
    run(go())


def test_a_hold_never_gets_shorter(env):
    async def go():
        d, _, sid = await started(env)
        long = await hold(env, sid, 20)
        kept = place(env, sid).hold_until
        assert (await hold(env, sid, 1))["held_until"] == long["held_until"]
        assert place(env, sid).hold_until == kept
        await d.close()
    run(go())


def test_a_hold_can_be_extended(env):
    async def go():
        d, _, sid = await started(env)
        short = await hold(env, sid, 1)
        long = await hold(env, sid, 20)
        assert iso_to_epoch(long["held_until"]) - iso_to_epoch(short["held_until"]) >= 19 * 60 - 1
        await d.close()
    run(go())


def test_opening_the_same_kind_again_keeps_the_hold_a_new_place_has_none(env):
    async def go():
        d, pc_id, sid = await started(env, *TWO)
        out = await hold(env, sid, 10)
        kept = place(env, sid).hold_until
        assert (await opened(env, pc_id))["session_id"] == sid
        assert place(env, sid).hold_until == kept
        assert (await status(env, sid))["you_idle"]["ai"]["held_until"] == out["held_until"]
        r = await call(env, "support_session_close", sid)
        assert not r["isError"] and r["data"]["ended"] is False, r["text"]
        assert (await opened(env, pc_id))["session_id"] == sid
        assert place(env, sid).hold_until == 0.0
        assert (await status(env, sid))["you_idle"]["ai"]["held_until"] is None
        await d.close()
    run(go())


# ------------------------------------------------------------------ status and journal

def test_status_tells_the_hold_to_its_owner_only(env):
    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_ALICE, "manual"), (OP_BOB, "ai"))
        before = (await status(env, sid))["you_idle"]
        assert before["ai"]["held_until"] is None and before["manual"]["held_until"] is None
        out = await hold(env, sid, 10, kind="ai")
        mine = (await status(env, sid))["you_idle"]
        assert set(mine["ai"]) == {"idle_s", "held_by_job", "held_by_call", "held_until"}
        assert mine["ai"]["held_until"] == out["held_until"] and mine["manual"]["held_until"] is None
        theirs = await status(env, sid, OP_BOB)
        assert theirs["you_idle"]["ai"]["held_until"] is None and out["held_until"] not in json.dumps(theirs)
        await expire_hold(env, place(env, sid))
        assert (await status(env, sid))["you_idle"]["ai"]["held_until"] is None
        await d.close()
    run(go())


def test_every_hold_is_one_journal_line_and_nothing_reaches_the_pc(env):
    async def go():
        d, _, sid = await started(env)
        pid, frames = place(env, sid).pid, len(d.received)
        first = await hold(env, sid, 10)
        second = await hold(env, sid, 1)
        assert [(r[1], r[2], r[4]) for r in hold_lines(env)] == [
            (sid, place(env, sid).operator.name, f"pid={pid} minutes=10 until={first['held_until']}"),
            (sid, place(env, sid).operator.name, f"pid={pid} minutes=1 until={second['held_until']}")]
        sent = {m["t"] for m in d.received[frames:]}
        assert not sent & {"exec", "job_start", "input", "file_put", "file_list", "clip_get", "clip_set", "screenshot",
                           "session_join", "session_leave", "session_stop"}, sent
        await d.close()
    run(go())


def test_a_journal_that_cannot_be_written_sets_no_hold_and_ends_the_session(env, monkeypatch):
    async def go():
        d, _, sid = await started(env)
        s, alice = sess(env, sid), place(env, sid)
        await hold(env, sid, 5)
        kept = alice.hold_until
        real = env.relay.journal.append

        def flaky(pc_name, pc, session, op, event, detail="", **kw):
            if event == "PLACE_HOLD":
                raise JournalError("journal not writable (OSError)")
            return real(pc_name, pc, session, op, event, detail, **kw)
        monkeypatch.setattr(env.relay.journal, "append", flaky)
        text = await hold_refused(env, sid, 20)
        assert "journal_failed" in text, text
        assert alice.hold_until == kept
        await until(lambda: s.ended.is_set(), 30)
        assert s.end_reason == "journal_failed"
        await d.close()
    run(go())


# ------------------------------------------------------------------ refusals

def test_a_join_that_waits_for_consent_cannot_be_held(env_factory):
    env = env_factory(settings={"consent_timeout_s": 30.0, "open_wait_s": 60.0})

    async def go():
        d, pc_id, sid = await started(env)
        d.join_gate = asyncio.Event()
        join = asyncio.create_task(opened(env, pc_id, OP_BOB))
        await d.wait_for(lambda: d.joins, 30)
        text = await hold_refused(env, sid, user=OP_BOB)
        assert text.startswith(f"{ERR}not_active"), text
        assert_no_hold(env, sid)
        d.join_gate.set()
        await join
        await hold(env, sid, user=OP_BOB)  # admitted: now it can
        await d.close()
    run(go())


def test_an_ended_session_cannot_be_held(env):
    async def go():
        d, _, sid = await started(env)
        r = await call(env, "support_session_close", sid)
        assert not r["isError"] and r["data"]["ended"] is True, r["text"]
        text = await hold_refused(env, sid)
        assert text.startswith(f"{ERR}session_ended"), text
        assert_no_hold(env, sid)
        await d.close()
    run(go())


def test_a_place_that_left_a_running_session_cannot_be_held(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, *TWO)
        await idle_out(env, place(env, sid))
        assert_left(await hold_refused(env, sid), left("ai", idle_why(600)))
        assert_no_hold(env, sid)
        await d.close()
    run(go())


def test_a_stranger_and_an_unknown_session_are_refused(env):
    async def go():
        d, _, sid = await started(env)
        assert await hold_refused(env, sid, user=OP_BOB) == ERR + NOT_JOINED
        text = await hold_refused(env, "s_nope")
        assert text.startswith(f"{ERR}unknown_session"), text
        assert_no_hold(env, sid)
        await d.close()
    run(go())


def test_two_places_need_a_kind(env):
    async def go():
        d, _, sid = await started(env, (OP_ALICE, "ai"), (OP_ALICE, "manual"))
        text = await hold_refused(env, sid)
        assert text.startswith(f"{ERR}ambiguous_place"), text
        assert_no_hold(env, sid)
        assert (await hold(env, sid, kind="manual"))["kind"] == "manual"
        assert place(env, sid).hold_until == 0.0 and place(env, sid, kind="manual").hold_until > time.time()
        assert (await hold(env, sid, kind="ai"))["kind"] == "ai"
        await d.close()
    run(go())


def test_the_place_of_the_viewer_link_does_not_make_the_choice_ambiguous(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        data = await opened(env, pc_id)
        sid = data["session_id"]
        v = await attach(env, ticket_of(data))  # a person on the AI place's link: a manual place of the same operator
        await v.wait(lambda: v.of("attached"))
        assert (await hold(env, sid))["kind"] == "ai"
        assert place(env, sid, kind="manual").hold_until == 0.0
        assert (await hold(env, sid, kind="manual"))["kind"] == "manual"
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("settings,longest", [({}, 30), ({"hold_max_s": 90.0}, 1), ({"hold_max_s": 60.0}, 1)],
                         ids=["default", "90s", "60s"])
def test_a_hold_longer_than_the_setting_is_refused_and_names_the_longest(env_factory, settings, longest):
    env = env_factory(settings=settings)

    async def go():
        d, _, sid = await started(env)
        for minutes in (longest + 1, 1440):
            text = await hold_refused(env, sid, minutes)
            assert text.startswith(f"{ERR}hold_too_long"), text
            assert re.search(rf"\b{longest} minute", text), text
        assert_no_hold(env, sid)
        await hold(env, sid, longest)
        kept = place(env, sid).hold_until
        await hold_refused(env, sid, longest + 1)
        assert place(env, sid).hold_until == kept and len(hold_lines(env)) == 1
        await d.close()
    run(go())


def test_the_largest_setting_takes_a_day(env_factory):
    env = env_factory(settings={"hold_max_s": 86400.0})

    async def go():
        d, _, sid = await started(env)
        await hold(env, sid, 1440)
        await d.close()
    run(go())


@pytest.mark.parametrize("args", [{"minutes": 0}, {"minutes": -1}, {"minutes": 1441}, {"minutes": 1.5}, {"minutes": "5"}, {}],
                         ids=["zero", "negative", "over_a_day", "fraction", "string", "missing"])
def test_minutes_that_the_schema_refuses(env, args):
    async def go():
        d, _, sid = await started(env)
        r = await env.tool(TOOL, {"session_id": sid, **args})
        assert r["isError"] and "invalid_arguments" in r["text"], r["text"]
        assert_no_hold(env, sid)
        await d.close()
    run(go())


# ------------------------------------------------------------------ what a hold does not stop

@pytest.mark.parametrize("way,reason", [("close", "operator_close"), ("abort", "client_abort"), ("max_duration", "max_duration"),
                                        ("revoked", "operator_revoked"), ("tunnel_lost", "tunnel_lost")])
def test_a_hold_does_not_stop_the_end_of_the_session(env_factory, monkeypatch, way, reason):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env)
        s = sess(env, sid)
        await hold(env, sid, 30)
        if way == "close":
            r = await call(env, "support_session_close", sid)
            assert not r["isError"] and r["data"]["ended"] is True, r["text"]
        elif way == "abort":
            await d.end_session("client_abort")
        elif way == "max_duration":
            async def age() -> None:
                s.expires_at = time.time() - 1
            await env.on_relay_loop(age)
        elif way == "revoked":
            monkeypatch.setattr(env.relay.auth, "credential_live", lambda user, credential: False)
        else:
            await d.close()
        await until(lambda: s.ended.is_set(), 30)
        assert s.end_reason == reason
        if way != "tunnel_lost":
            await d.close()
    run(go())


# ------------------------------------------------------------------ races with the watchdog

def test_a_hold_made_while_an_earlier_place_leaves_keeps_its_place(env_factory, monkeypatch):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, *TWO)
        d2, _, other = await started(env, (OP_ALICE, "ai"))  # another session, later in the watchdog's round: the canary
        canary = place(env, other)
        gate, held = hold_leaves(env, monkeypatch, d)
        s, alice, bob = sess(env, sid), place(env, sid), place(env, sid, OP_BOB)
        await env.rewind_activity(700, alice, bob)  # in one step: one look of the watchdog lists both
        await d.wait_for(lambda: held, 30)
        assert held[0]["participant_id"] == alice.pid and bob.live
        await hold(env, sid, 10, user=OP_BOB)
        await env.rewind_activity(700, bob)  # the call restarted the clock: now only the hold can keep him
        gate.set()
        await past_the_limit(env, canary, bob)
        assert not alice.live and s.state == "active"
        assert [m["participant_id"] for m in held if m["session_id"] == sid] == [alice.pid]
        await d.close()
        await d2.close()
    run(go())


def test_a_hold_of_a_place_that_is_leaving_is_refused(env_factory, monkeypatch):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env, *TWO)
        gate, held = hold_leaves(env, monkeypatch, d)
        alice = place(env, sid)
        await env.rewind_activity(700, alice)
        await d.wait_for(lambda: held, 30)
        assert_left(await hold_refused(env, sid), left("ai", idle_why(600)))
        assert alice.hold_until == 0.0 and hold_lines(env) == []
        gate.set()
        await d.close()
    run(go())


def test_a_hold_of_a_session_that_is_ending_is_refused(env_factory):
    env = env_factory(settings=IDLE_CLOCK)

    async def go():
        d, _, sid = await started(env)
        s, alice = sess(env, sid), place(env, sid)
        await env.rewind_activity(700, alice)
        await until(lambda: s.state == "ended", 30)
        text = await hold_refused(env, sid)
        assert "session_ended: " in text, text
        assert alice.hold_until == 0.0 and hold_lines(env) == []
        await d.close()
    run(go())


# ------------------------------------------------------------------ the setting, the listing, the pools

def test_the_setting_has_its_default_and_range(tmp_path):
    assert Settings.from_env({}).hold_max_s == 1800.0
    for text, value in (("0", 0), ("60", 60), ("86400", 86400)):
        assert Settings.from_env({"IT_SUPPORT_HOLD_MAX_S": text}).hold_max_s == value
    f = tmp_path / "c.toml"
    f.write_text("hold_max_s = 600\n")
    assert Settings.from_env({"IT_SUPPORT_CONFIG": str(f)}).hold_max_s == 600
    for bad in ("-1", "1", "59", "86401", "nan", "inf"):
        with pytest.raises(ValueError, match="hold_max_s"):
            Settings.from_env({"IT_SUPPORT_HOLD_MAX_S": bad})


@pytest.mark.parametrize("links", [True, False], ids=["links", "no_links"])
@pytest.mark.parametrize("consent", [False, True], ids=["default", "consent"])
@pytest.mark.parametrize("hold_max_s", [1800.0, 0.0], ids=["on", "off"])
def test_the_tool_is_listed_only_when_it_is_on(env_factory, consent, links, hold_max_s):
    env = env_factory(settings={"require_consent": consent, "file_links": links, "hold_max_s": hold_max_s})

    async def go():
        listed = await tools_listed(env)
        names = [t["name"] for t in listed]
        assert "support_session_status" in names
        if not hold_max_s:
            assert TOOL not in json.dumps(listed)
            return
        assert names.count(TOOL) == 1
        tool = listed[names.index(TOOL)]
        assert tool["annotations"]["readOnlyHint"] is False and tool["annotations"]["destructiveHint"] is False
        assert tool["_meta"] == {"tags": ["write"], "category": "compute", "tier": "low"}
        schema = tool["inputSchema"]
        assert set(schema["properties"]) == {"session_id", "minutes", "kind"} and schema["additionalProperties"] is False
        assert schema["required"] == ["session_id", "minutes"]
        minutes = schema["properties"]["minutes"]
        assert (minutes["type"], minutes["minimum"], minutes["maximum"]) == ("integer", 1, 1440)
    run(go())


def test_a_call_of_the_tool_that_is_off_is_a_call_of_an_unknown_tool(env_factory):
    env = env_factory(settings={"hold_max_s": 0.0})

    async def go():
        d, _, sid = await started(env)
        assert await hold_refused(env, sid) == f"{ERR}unknown tool: {TOOL}"
        assert_no_hold(env, sid)
        await d.close()
    run(go())


@pytest.mark.parametrize("hold_max_s", [1800.0, 0.0], ids=["on", "off"])
def test_the_gateway_gets_the_same_listing(env_factory, hold_max_s):
    env = pools_env(env_factory, hold_max_s=hold_max_s)

    async def go():
        r = await asyncio.to_thread(gpost, env, rpc("tools/list"), agent="a")
        names = [t["name"] for t in r.json()["result"]["tools"]]
        assert "support_session_status" in names and (TOOL in names) is bool(hold_max_s)
        got = await g(env, "a", TOOL, {"session_id": "s_nope", "minutes": 1})
        assert got["isError"]
        assert ("unknown_session" if hold_max_s else f"unknown tool: {TOOL}") in got["text"], got["text"]
    run(go())


def test_the_session_of_another_pool_cannot_be_held(env_factory):
    env = pools_env(env_factory)

    async def go():
        d, pc_id = await pool_daemon(env, "a", features=DEFAULT_FEATURES)
        opened_a = await gok(env, "a", "support_session_open", {"pc": pc_id, "purpose": "look at it", "kind": "ai", "mode": "no_prompt"})
        sid = opened_a["session_id"]
        theirs = await g(env, "b", TOOL, {"session_id": sid, "minutes": 1})
        missing = await g(env, "b", TOOL, {"session_id": "s_nope", "minutes": 1})
        assert theirs["isError"] and "unknown_session" in theirs["text"] and theirs["text"] == missing["text"], theirs["text"]
        assert_no_hold(env, sid)
        await gok(env, "a", TOOL, {"session_id": sid, "minutes": 1})
        await d.close()
    run(go())


# ------------------------------------------------------------------ the tool texts

@pytest.mark.parametrize("which", ALL_LISTS)
def test_the_texts_of_the_hold(which):
    tools = {t["name"]: t for t in getattr(mcp_tools, which)}
    text = tools[TOOL]["description"]
    for fact in ("idle_limit_s", "support_session_status", "support_session_link", "support_requests_list", "support_request_read",
                 "support_request_reply", "support_request_close", "held_until", "hold_too_long"):
        assert fact in text, fact
    assert not re.search(r"\d+\s*(?:s|seconds?|min|minutes?|h|hours?)\b", text), text  # the limits are settings of the relay
    assert "held_until" in tools["support_session_status"]["description"]
    # switching the tool off needs no second variant of another text
    assert [name for name, t in tools.items() if name != TOOL and TOOL in json.dumps(t)] == []
    assert TOOL not in app.INSTRUCTIONS and TOOL not in app.INSTRUCTIONS_CONSENT
