# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The screen picture waits on the PC (PROTOCOL.md §A `picture_late`): the relay's journal, session status and viewer messages, the end of
a late period (recovered, expired, with the session), the limit against a flood, and both compatibility directions.

The length of a period and its expiry are read from the test's clock; the timer that checks the expiry is run by hand, except where the
timer itself is under test. Nothing waits for a relay timeout."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path

import httpx
import pytest
import websockets

import gen_vectors
from conftest import IDLE_CLOCK, PROJECT_NUM, new_daemon, run
from fake_daemon import DEFAULT_FEATURES, FakeDaemon
from it_support import picture_late
from it_support import sessions as sessionsmod
from it_support.journal import JournalError
from test_jobs import until
from test_parallel_sessions_spec import MULTI, two
from test_pc_event_lines import Clock, clock, details, due, late, on_loop, session_lines, session_of  # noqa: F401 (clock: a fixture)
from test_quick import add_notify_route, launch, live_session, publish
from test_screen_errors import OrderViewer, attached, barrier, ended_state, no_picture, status, tunnel_of
from test_viewer import ticket_of

FEATS = DEFAULT_FEATURES + ["picture_late"]
BOTH = DEFAULT_FEATURES + ["screen_errors", "picture_late"]
KIND = "PICTURE_LATE"
TOLD = {"t": "picture_late", "late": True}
OVER = {"t": "picture_late", "late": False}
HERE = Path(__file__).resolve().parent
VECTORS = json.loads((HERE / "vectors" / "picture_late_v1.json").read_text(encoding="utf-8"))
PROTOCOL = HERE.parents[1] / "PROTOCOL.md"


@pytest.fixture()
def env(env_factory):
    return env_factory(settings=dict(IDLE_CLOCK))


@pytest.fixture()
def lclock(monkeypatch):
    """The clock of a late period: its duration and its expiry. (`clock` is the other one, of the journal limit.)"""
    c = Clock()
    monkeypatch.setattr(sessionsmod, "late_clock", c)
    return c


# ------------------------------------------------------------------ helpers

def report(session_id, age_ms=12400, dropped=3) -> dict:
    return {"t": "picture_late", "session_id": session_id, "age_ms": age_ms, "dropped": dropped}


def start_line(age_s=12, dropped=3) -> str:
    return f"phase=start age_s={age_s} dropped={dropped}"


def end_line(duration_s, max_age_s=12, dropped=3, end="recovered") -> str:
    return f"phase=end duration_s={duration_s} max_age_s={max_age_s} dropped={dropped} end={end}"


def body(detail: str) -> str:
    """The detail without the keys of a line that had to wait."""
    return late(detail)[2] if detail.startswith("event_at=") else detail


async def feed(env, s, *messages):
    """These reports, all in one step of the relay's loop."""
    def send():
        for m in messages:
            env.relay.sessions.on_picture_late(s.tunnel, m)
    await on_loop(env, send)


async def field(env, s):
    return (await status(env, s))["picture_late"]


async def expire(env, s):
    """The expiry timer of the session runs now, by the test's clock."""
    def go():
        if s._late_timer is not None:
            s._late_timer.cancel()
        s._late_due()
    await on_loop(env, go)


async def periods(env, s, lclock, count):
    """``count`` whole late periods in one step: period i lasts 3 s, is 6+i s old and drops i frames."""
    def go():
        for i in range(1, count + 1):
            total = i * (i + 1) // 2
            env.relay.sessions.on_picture_late(s.tunnel, report(s.id, 6000 + i * 1000, total))
            lclock.now += 3
            env.relay.sessions.on_picture_late(s.tunnel, report(s.id, 0, total))
    await on_loop(env, go)


def period_lines(count) -> list[str]:
    return [ln for i in range(1, count + 1) for ln in (start_line(6 + i, i * (i + 1) // 2), end_line(3, 6 + i, i))]


async def raw_viewer(env, data) -> OrderViewer:
    """A viewer whose messages are read from the first one on, in their order with the pictures."""
    ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
    await ws.send(json.dumps({"t": "attach", "ticket": ticket_of(data)}))
    return OrderViewer(ws)


def warnings_of(caplog):
    return [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and r.name.startswith("support")]


# ------------------------------------------------------------------ the check and the texts

def test_the_vector_file_is_the_relay_s_limits():
    assert picture_late.FEATURE == "picture_late"
    assert picture_late.EXPIRY_S == 10.0
    assert picture_late.AGE_MAX_MS == 86_400_000 and picture_late.DROPPED_MAX == 2 ** 32 - 1
    assert set(VECTORS) == {"doc", "age_max_ms", "dropped_max", "accepted", "refused"}
    assert (VECTORS["age_max_ms"], VECTORS["dropped_max"]) == (picture_late.AGE_MAX_MS, picture_late.DROPPED_MAX)
    assert VECTORS == gen_vectors.picture_late_vectors()  # the generator writes this very file


@pytest.mark.parametrize("case", VECTORS["accepted"], ids=[c["name"] for c in VECTORS["accepted"]])
def test_parse_takes_an_accepted_report(case):
    m = case["message"]
    assert picture_late.parse(m) == (m["age_ms"], m["dropped"])
    assert picture_late.parse({**m, "detail": "free text of the PC"}) == (m["age_ms"], m["dropped"])


@pytest.mark.parametrize("case", VECTORS["refused"], ids=[c["name"] for c in VECTORS["refused"]])
def test_parse_refuses_a_bad_report(case):
    assert picture_late.parse(case["message"]) is None


def test_the_protocol_names_the_message_and_the_relay_s_numbers():
    text = PROTOCOL.read_text(encoding="utf-8")
    start = text.index("D→R `picture_late")
    item = text[start:text.index("Who ignores what", start)]
    for words in ("age_ms", "dropped", f"`age_ms` is 0..{picture_late.AGE_MAX_MS}", f"`dropped` 0..{picture_late.DROPPED_MAX}",
                  f"after {int(picture_late.EXPIRY_S)} s without a report", "PICTURE_LATE phase=start",
                  "PICTURE_LATE phase=end", "recovered", "expired", "session_ended"):
        assert words in item, words
    assert "R→V `picture_late {late}`" in text


def test_the_tool_description_names_the_field(env):
    async def go():
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{env.base}/mcp", headers=env.headers(), json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        (tool,) = [t for t in r.json()["result"]["tools"] if t["name"] == "support_session_status"]
        for word in ("picture_late", "since", "age_s", "dropped", "support_screenshot"):
            assert word in tool["description"], word
    run(go())


# ------------------------------------------------------------------ report, repeat, recovery

def test_a_report_reaches_the_journal_the_status_and_the_viewer(env, lclock):
    async def go():
        d, _, data, s = await no_picture(env, features=FEATS)
        v = await attached(env, data)
        st = await status(env, s)
        assert "picture_late" in st and st["picture_late"] is None
        await d.send(report(s.id))
        await v.wait(lambda: v.of("picture_late"), 30)
        assert v.of("picture_late") == [TOLD]
        assert details(env, s, KIND) == [start_line()]
        first = await field(env, s)
        assert set(first) == {"since", "at", "age_s", "dropped"}
        assert first["since"] and first["since"] == first["at"] and (first["age_s"], first["dropped"]) == (12.4, 3)
        assert s.state == "active" and s.screen_error is None and s.reports_refused == 0 and v.of("error") == []

        lclock.now += 3  # a repeat changes the status only
        await d.send(report(s.id, 20000, 5))
        await barrier(env, d)
        again = await field(env, s)
        assert again["since"] == first["since"] and again["at"] and (again["age_s"], again["dropped"]) == (20.0, 5)
        lclock.now += 4
        await d.send(report(s.id, 7049, 5))  # younger again: the period keeps its largest age
        await barrier(env, d)
        assert (await field(env, s))["age_s"] == 7.0
        assert details(env, s, KIND) == [start_line()] and v.of("picture_late") == [TOLD]

        await d.send(report(s.id, 0, 6))
        await v.wait(lambda: len(v.of("picture_late")) >= 2, 30)
        assert v.of("picture_late") == [TOLD, OVER]
        assert details(env, s, KIND) == [start_line(), end_line(7, 20, 6)]
        assert await field(env, s) is None and s.state == "active"
        await d.send(report(s.id, 0, 6))
        await barrier(env, d)
        assert v.of("picture_late") == [TOLD, OVER] and len(details(env, s, KIND)) == 2
        await v.ws.close()
        await d.close()
    run(go())


def test_no_longer_late_without_a_late_period_is_nothing(env):
    async def go():
        d, _, data, s = await no_picture(env, features=FEATS)
        v = await attached(env, data)
        await d.send(report(s.id, 0, 4))
        await barrier(env, d)
        assert await field(env, s) is None and details(env, s, KIND) == [] and v.of("picture_late") == []
        assert s.reports_refused == 0
        await v.ws.close()
        await d.close()
    run(go())


def test_dropped_is_counted_per_period_and_never_below_zero(env, lclock):
    async def go():
        d, _, _, s = await no_picture(env, features=FEATS)
        ends = []
        for first, last, expected in ((5, 7, 7), (7, 12, 5), (3, 3, 0), (3, 8, 5)):
            await feed(env, s, report(s.id, 9000, first))
            assert (await field(env, s))["dropped"] == first  # the status has the PC's count of the session
            await feed(env, s, report(s.id, 0, last))
            ends.append((start_line(9, first), end_line(0, 9, expected)))
        assert details(env, s, KIND) == [ln for pair in ends for ln in pair]
        await d.close()
    run(go())


# ------------------------------------------------------------------ expiry

def test_a_silent_period_expires_after_ten_seconds_and_not_after_nine(env, lclock):
    async def go():
        d, _, data, s = await no_picture(env, features=FEATS)
        v = await attached(env, data)
        await d.send(report(s.id))
        await v.wait(lambda: v.of("picture_late"), 30)
        lclock.now += 9
        await expire(env, s)
        assert s.picture_late is not None and details(env, s, KIND) == [start_line()]
        lclock.now += 1.001
        await expire(env, s)
        assert s.picture_late is None
        await v.wait(lambda: len(v.of("picture_late")) >= 2, 30)
        assert v.of("picture_late") == [TOLD, OVER]
        assert details(env, s, KIND) == [start_line(), end_line(10, end="expired")]
        assert await field(env, s) is None and s.state == "active"
        await v.ws.close()
        await d.close()
    run(go())


def test_every_report_moves_the_expiry(env, lclock):
    async def go():
        d, _, _, s = await no_picture(env, features=FEATS)
        await feed(env, s, report(s.id))
        lclock.now += 8
        await feed(env, s, report(s.id))
        lclock.now += 4  # 12 s after the first report, 4 s after the newest
        await expire(env, s)
        assert s.picture_late is not None
        lclock.now += 6.001
        await expire(env, s)
        assert s.picture_late is None and details(env, s, KIND) == [start_line(), end_line(18, end="expired")]
        await d.close()
    run(go())


def test_the_relay_s_own_timer_ends_a_silent_period(env, monkeypatch):
    monkeypatch.setattr(picture_late, "EXPIRY_S", 0.3)

    async def go():
        d, _, data, s = await no_picture(env, features=FEATS)
        v = await attached(env, data)
        await d.send(report(s.id))
        await v.wait(lambda: len(v.of("picture_late")) >= 2, 8)
        assert v.of("picture_late") == [TOLD, OVER] and s.picture_late is None
        start, end = details(env, s, KIND)
        assert start == start_line() and end.endswith(" end=expired"), end
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ the end of the session

@pytest.mark.parametrize("how", ["close", "abort", "tunnel_lost", "tunnel_replaced"])
def test_the_end_of_the_session_ends_the_period_before_its_own_line(env, lclock, how):
    async def go():
        d, pc_id, data, s = await no_picture(env, features=FEATS)
        v = await attached(env, data)
        await d.send(report(s.id))
        await v.wait(lambda: v.of("picture_late"), 30)
        lclock.now += 5
        newer = None
        if how == "close":
            r = await env.tool("support_session_close", {"session_id": s.id})
            assert not r["isError"], r["text"]
        elif how == "abort":
            await d.end_session("client_abort")
        elif how == "tunnel_lost":
            await d.close()
        else:
            newer = FakeDaemon(f"{env.ws_base}/tunnel", pc_id, d.sk, PROJECT_NUM, features=FEATS)
            newer.stream_allowed = False
            await newer.connect()
        await ended_state(v)
        await until(lambda: details(env, s, "SESSION_END"))
        if how.startswith("tunnel_"):
            assert s.end_reason == how
        assert s.picture_late is None and await field(env, s) is None
        assert [ln[3] for ln in session_lines(env, s)][-2:] == [KIND, "SESSION_END"]
        start, end = details(env, s, KIND)
        assert start == start_line()
        assert late(end)[1:] == (0, end_line(5, end="session_ended")), end
        assert v.of("picture_late") == [TOLD]  # the viewers get `state` ended only
        await v.ws.close()
        await d.close()
        if newer is not None:
            await newer.close()
    run(go())


# ------------------------------------------------------------------ viewers that join

def test_a_viewer_that_joins_while_late_is_told_after_the_picture_and_gets_the_end(env):
    async def go():
        d, _, data, s = await no_picture(env, features=FEATS)
        await d.send_tile(seq=1)
        await d.send(report(s.id))
        await until(lambda: s.picture_late is not None)
        v = await raw_viewer(env, data)
        await v.wait(lambda: v.of("picture_late") and v.tiles, 30)
        assert v.order.index("tile") < v.order.index("picture_late")
        await d.send(report(s.id, 0))
        await v.wait(lambda: len(v.of("picture_late")) >= 2, 30)
        assert v.of("picture_late") == [TOLD, OVER]  # told once at the join
        await v.ws.close()
        await d.close()
    run(go())


def test_a_viewer_that_joins_after_the_recovery_is_told_nothing(env):
    async def go():
        d, _, data, s = await no_picture(env, features=FEATS)
        await d.send(report(s.id))
        await d.send(report(s.id, 0))
        await barrier(env, d)
        assert s.picture_late is None
        v = await attached(env, data)
        assert v.of("picture_late") == []
        await d.send(report(s.id, 6000))  # what it is told now is the new period only
        await v.wait(lambda: v.of("picture_late"), 30)
        assert v.of("picture_late") == [TOLD]
        await v.ws.close()
        await d.close()
    run(go())


def test_screen_error_and_late_picture_stand_side_by_side_and_a_tile_clears_one(env):
    async def go():
        d, _, data, s = await no_picture(env, features=BOTH)
        v = await attached(env, data)
        await d.send({"t": "screen_error", "session_id": s.id, "code": "capture", "step": "bitblt", "errno": 5})
        await d.send(report(s.id))
        await v.wait(lambda: v.of("screen_error") and v.of("picture_late"), 30)
        st = await status(env, s)
        assert st["screen_error"]["code"] == "capture" and st["picture_late"]["age_s"] == 12.4
        link = await env.tool("support_session_link", {"session_id": s.id})
        assert not link["isError"], link["text"]
        second = await raw_viewer(env, link["data"])
        await second.wait(lambda: second.of("screen_error") and second.of("picture_late"), 30)
        assert second.order.index("screen_error") < second.order.index("picture_late")

        await d.send_tile(seq=1)  # a tile clears the screen cause, not the late picture: late tiles keep arriving
        await until(lambda: s.screen_error is None)
        await barrier(env, d)
        assert (await field(env, s))["age_s"] == 12.4 and details(env, s, KIND) == [start_line()]
        assert v.of("picture_late") == [TOLD]
        await d.send(report(s.id, 0))
        await until(lambda: s.picture_late is None)
        await v.ws.close()
        await second.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ the flood

def test_a_flood_of_periods_stays_under_the_limit_and_the_late_end_tells_the_whole_period(env, clock, lclock):
    async def go():
        d, _, data, s = await no_picture(env, features=FEATS)
        v = await attached(env, data)
        await periods(env, s, lclock, 15)  # 30 events, 20 lines
        assert details(env, s, KIND) == period_lines(10)
        assert list(s.events_waiting) == [KIND] and s.picture_late is None and s.state == "active"
        await v.wait(lambda: len(v.of("picture_late")) >= 20, 30)
        clock.now += 30
        await due(env, s, KIND)
        lines = details(env, s, KIND)
        assert len(lines) == 21 and late(lines[20])[1:] == (9, end_line(3, 21, 15)) and not s.events_waiting
        r = await env.tool("support_session_close", {"session_id": s.id})
        assert not r["isError"], r["text"]
        await ended_state(v)  # sent after every message before it
        assert v.of("picture_late") == [TOLD, OVER] * 10  # no more often than the lines
        await v.ws.close()
        await d.close()
    run(go())


def test_a_period_without_a_start_line_is_in_the_status_and_a_joining_viewer_gets_it(env, clock, lclock):
    async def go():
        d, _, data, s = await no_picture(env, features=FEATS)
        await periods(env, s, lclock, 10)  # the limit is used up
        v = await attached(env, data)  # no period stands: nothing for it
        await feed(env, s, report(s.id, 12000, 60))
        assert (await field(env, s))["age_s"] == 12.0
        link = await env.tool("support_session_link", {"session_id": s.id})
        assert not link["isError"], link["text"]
        joined = await attached(env, link["data"])
        await joined.wait(lambda: joined.of("picture_late"), 30)
        assert joined.of("picture_late") == [TOLD]
        await feed(env, s, report(s.id, 0, 60))
        await joined.wait(lambda: len(joined.of("picture_late")) >= 2, 30)
        assert joined.of("picture_late") == [TOLD, OVER]
        assert TOLD not in v.of("picture_late")  # its start line was not written at once
        await v.ws.close()
        await joined.ws.close()
        await d.close()
    run(go())


def test_the_end_of_the_session_takes_the_place_of_a_waiting_start_line(env, clock, lclock):
    async def go():
        d, _, _, s = await no_picture(env, features=FEATS)
        await periods(env, s, lclock, 10)
        await feed(env, s, report(s.id, 12000, 60))
        assert list(s.events_waiting) == [KIND] and len(details(env, s, KIND)) == 20
        lclock.now += 4
        r = await env.tool("support_session_close", {"session_id": s.id})
        assert not r["isError"], r["text"]
        await until(lambda: details(env, s, "SESSION_END"))
        lines = details(env, s, KIND)
        assert len(lines) == 21 and late(lines[20])[1:] == (1, end_line(4, 12, 5, "session_ended")), lines[20]
        assert [ln[3] for ln in session_lines(env, s)][-2:] == [KIND, "SESSION_END"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ what is refused and what is dropped

def test_a_bad_report_is_counted_and_not_shown(env, caplog):
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        d, _, data, s = await no_picture(env, features=FEATS)
        v = await attached(env, data)
        before = len(warnings_of(caplog))
        refused = [{**c["message"], "session_id": s.id} for c in VECTORS["refused"]]
        for m in refused:
            await d.send(m)
        await until(lambda: s.reports_refused == len(refused))  # not barrier(): a bad tile may have a log line of its own
        assert s.picture_late is None and s.state == "active" and details(env, s, KIND) == [] and v.of("picture_late") == []
        assert len(warnings_of(caplog)) == before + 1, warnings_of(caplog)
        await d.send(report(s.id))  # the tunnel and the session go on
        await v.wait(lambda: v.of("picture_late"), 30)
        await d.send({**report(s.id), "age_ms": -1})
        await until(lambda: s.reports_refused == len(refused) + 1)
        assert (await field(env, s))["age_s"] == 12.4 and details(env, s, KIND) == [start_line()]
        assert v.of("picture_late") == [TOLD]
        await v.ws.close()
        await d.close()
    run(go())


def test_one_warning_per_session_for_both_kinds_of_report(env, caplog):
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        d1, _, _, s1 = await no_picture(env, features=BOTH)
        d2, _, _, s2 = await no_picture(env, features=BOTH)
        before = len(warnings_of(caplog))
        await d1.send(report(s1.id, -1))
        await d1.send({"t": "screen_error", "session_id": s1.id, "code": "gpu", "step": "bitblt", "errno": 5})
        await d1.send(report(s1.id, 12.5))
        await until(lambda: s1.reports_refused == 3)
        assert len(warnings_of(caplog)) == before + 1, warnings_of(caplog)
        await d2.send(report(s2.id, -1))
        await until(lambda: s2.reports_refused == 1)
        assert len(warnings_of(caplog)) == before + 2, warnings_of(caplog)
        await d1.close()
        await d2.close()
    run(go())


def test_a_report_for_the_session_of_another_pc_is_dropped(env):
    async def go():
        d1, _, data, s1 = await no_picture(env, features=FEATS)
        d2, _, _, s2 = await no_picture(env, features=FEATS)
        v = await attached(env, data)
        await d2.send(report(s1.id))
        await d2.send(report(s1.id, -1))
        await d2.send(report("s_unknown"))
        await barrier(env, d2)
        assert s1.picture_late is None and s2.picture_late is None and s1.reports_refused == 0
        assert KIND not in env.journal() and v.of("picture_late") == []
        await d1.send(report(s1.id))
        await v.wait(lambda: v.of("picture_late"), 30)
        await d2.send(report(s1.id, 0))  # nor does another PC end the period
        await barrier(env, d2)
        assert s1.picture_late is not None and v.of("picture_late") == [TOLD]
        await v.ws.close()
        await d1.close()
        await d2.close()
    run(go())


def test_a_report_before_consent_or_after_the_end_is_dropped(env_factory):
    env = env_factory(settings={**IDLE_CLOCK, "open_wait_s": 60.0, "consent_timeout_s": 60.0})

    async def go():
        d, pc_id = await new_daemon(env, features=FEATS)
        d.stream_allowed = False
        await d.connect()
        gate = asyncio.Event()
        real = d._session_start

        async def held(m):
            async def answer():
                await gate.wait()
                await real(m)
            d._later(answer())
        d._session_start = held
        task = asyncio.create_task(env.tool("support_session_open", {"pc": pc_id, "purpose": "late picture tests"}))
        await until(lambda: any(m["t"] == "session_start" for m in d.received))
        session_id = next(m["session_id"] for m in d.received if m["t"] == "session_start")
        await d.send(report(session_id))
        await barrier(env, d)
        s = session_of(env, session_id)
        assert s.state != "active" and s.picture_late is None
        gate.set()
        r = await task
        assert not r["isError"], r["text"]
        await until(lambda: s.state == "active")
        assert s.picture_late is None and KIND not in env.journal()

        r = await env.tool("support_session_close", {"session_id": s.id})
        assert not r["isError"], r["text"]
        await until(lambda: s.state == "ended")
        await d.send(report(s.id))
        await d.send(report(s.id, -1))
        await barrier(env, d)
        assert s.picture_late is None and s.reports_refused == 0 and KIND not in env.journal()
        await d.close()
    run(go())


def test_a_pc_without_the_feature_is_ignored(env):
    async def go():
        d, _, data, s = await no_picture(env, features=DEFAULT_FEATURES + ["screen_errors"])
        v = await attached(env, data)
        await d.send(report(s.id))
        await d.send(report(s.id, -1))
        await barrier(env, d)
        assert tunnel_of(env, d).picture_late is False
        assert s.picture_late is None and s.reports_refused == 0 and KIND not in env.journal() and s.state == "active"
        st = await status(env, s)
        assert "picture_late" in st and st["picture_late"] is None
        await d.send_tile(seq=1)
        await v.wait(lambda: v.tiles, 30)
        assert v.of("picture_late") == [] and v.of("error") == []
        await v.ws.close()
        await d.close()
    run(go())


def test_a_journal_that_cannot_be_written_ends_the_session(env, monkeypatch):
    async def go():
        d, _, data, s = await no_picture(env, features=FEATS)
        v = await attached(env, data)
        real = env.relay.journal.append

        def append(*args, **kwargs):
            if args[4] == KIND:
                raise JournalError("journal not writable (OSError)")
            return real(*args, **kwargs)
        monkeypatch.setattr(env.relay.journal, "append", append)
        await d.send(report(s.id))
        await until(lambda: s.state == "ended")
        assert s.end_reason == "journal_failed"
        await ended_state(v)
        assert v.of("picture_late") == [] and details(env, s, KIND) == [] and s.picture_late is None
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ two sessions, quick mode

def test_two_sessions_of_one_pc_are_reported_apart(env, lclock):
    async def go():
        d, _, data_a, data_b = await two(env, features=MULTI + ["picture_late"])
        a, b = session_of(env, data_a["session_id"]), session_of(env, data_b["session_id"])
        va, vb = await attached(env, data_a), await attached(env, data_b)
        await d.send(report(a.id, 12400, 3))
        await va.wait(lambda: va.of("picture_late"), 30)
        await barrier(env, d)
        assert (await field(env, a))["dropped"] == 3 and await field(env, b) is None
        assert details(env, b, KIND) == [] and vb.of("picture_late") == []
        lclock.now += 2
        await d.send(report(b.id, 8000, 40))
        await vb.wait(lambda: vb.of("picture_late"), 30)
        assert (await field(env, a))["age_s"] == 12.4 and (await field(env, b))["age_s"] == 8.0
        lclock.now += 2
        await d.end_session("client_abort", session_id=a.id)
        await until(lambda: details(env, a, "SESSION_END"))
        assert details(env, a, KIND)[0] == start_line()
        assert [body(x) for x in details(env, a, KIND)[1:]] == [end_line(4, end="session_ended")]
        assert b.state == "active" and b.picture_late is not None and details(env, b, KIND) == [start_line(8, 40)]
        await d.send(report(b.id, 0, 42))
        await vb.wait(lambda: len(vb.of("picture_late")) >= 2, 30)
        assert details(env, b, KIND) == [start_line(8, 40), end_line(2, 8, 42)]
        assert va.of("picture_late") == [TOLD] and vb.of("picture_late") == [TOLD, OVER]
        await va.ws.close()
        await vb.ws.close()
        await d.close()
    run(go())


def test_a_quick_pc_keeps_the_feature(env_factory):
    env = env_factory(settings={**IDLE_CLOCK, "idle_s": 1200.0})
    publish(env)
    env.notes = add_notify_route(env)

    async def go():
        d, pc_id, _ = await launch(env, connect=False, dkw={"features": FEATS})
        d.stream_allowed = False
        await d.connect()
        s = await live_session(env, pc_id)
        await d.send(report(s.id))
        await until(lambda: s.picture_late is not None)
        assert s.picture_late["age_s"] == 12.4 and details(env, s, KIND) == [start_line()]
        await d.close()
    run(go())
