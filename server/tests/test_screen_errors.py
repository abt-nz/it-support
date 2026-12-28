# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Why a PC sends no screen image (PROTOCOL.md §A `screen_error`): the relay's journal, session status and viewer messages, the limit
against a flood, both compatibility directions, recovery, `sas_failed` beside it, and the cause at the end `no_screen_stream`.

Nothing here waits for a relay timeout: the timeouts are far away, and a test that needs the end `no_screen_stream` ages the session by
hand. A message the relay must ignore is followed by a later one of the same connection, so "nothing happened" is read after it was read."""
from __future__ import annotations

import asyncio
import json
import logging
import re
from pathlib import Path

import httpx
import pytest
import websockets

import gen_vectors
from conftest import IDLE_CLOCK, OP_ALICE, new_daemon, run
from fake_daemon import DEFAULT_FEATURES
from it_support import screen_errors
from it_support.journal import JournalError
from test_jobs import until
from test_link_reuse import attach as link_attach, first_open
from test_pc_event_lines import clock, details, due, late, on_loop, session_lines, session_of  # noqa: F401 (clock: a fixture)
from test_quick import add_notify_route, launch, live_session, publish
from test_target_user_spec import LFEATS, U, open_ok, tdaemon
from test_viewer import Viewer, attach, send_png_as_tile, ticket_of

FEATS = DEFAULT_FEATURES + ["screen_errors"]
ERR = "SCREEN_ERROR"
BAD_TILE = b"\x01\x00"  # a SCREEN_TILE with a header that cannot be read: it reaches no session
HERE = Path(__file__).resolve().parent
VECTORS = HERE / "vectors" / "screen_errors_v1.json"
PROTOCOL = HERE.parents[1] / "PROTOCOL.md"

# the table of the protocol, written here a second time on purpose
TABLE = {
    "monitors": ("enum", "none", "missing", "empty"),
    "desktop": ("open", "attach"),
    "capture": ("get_dc", "create_dc", "create_bitmap", "select_bitmap", "bitblt", "get_dibits", "other"),
    "encode": ("jpeg",),
}

MISSING = object()
BAD_REPORTS = {
    "unknown_code": {"code": "gpu"},
    "step_of_another_code": {"step": "jpeg"},
    "unknown_step": {"step": "bit_blt"},
    "errno_bool": {"errno": True},
    "errno_float": {"errno": 5.0},
    "errno_string": {"errno": "5"},
    "errno_negative": {"errno": -1},
    "errno_too_big": {"errno": 2 ** 32},
    "errno_null": {"errno": None},
    "errno_list": {"errno": [5]},
    "code_list": {"code": ["capture"]},
    "step_list": {"step": ["bitblt"]},
    "code_object": {"code": {"capture": 1}},
    "no_code": {"code": MISSING},
    "no_step": {"step": MISSING},
    "no_errno": {"errno": MISSING},
}


@pytest.fixture()
def env(env_factory):
    return env_factory(settings=dict(IDLE_CLOCK))


# ------------------------------------------------------------------ helpers

def report(session_id, code="capture", step="bitblt", errno=5) -> dict:
    return {"t": "screen_error", "session_id": session_id, "code": code, "step": step, "errno": errno}


def bad_report(session_id, change) -> dict:
    return {k: v for k, v in {**report(session_id), **change}.items() if v is not MISSING}


def cause(code="capture", step="bitblt", errno=5) -> dict:
    return {"code": code, "step": step, "errno": errno}


def to_viewer(code="capture", step="bitblt", errno=5) -> dict:
    return {"t": "screen_error", **cause(code, step, errno)}


def line(code="capture", step="bitblt", errno=5) -> str:
    return f"code={code} step={step} errno={errno}"


def standing(s):
    """The session's cause without its time."""
    return None if s.screen_error is None else {k: s.screen_error[k] for k in ("code", "step", "errno")}


async def no_picture(env, *, features=FEATS, kind="manual", **dkw):
    """An active session whose PC streams nothing by itself."""
    d, pc_id = await new_daemon(env, features=features, **dkw)
    d.stream_allowed = False
    await d.connect()
    r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "screen error tests", "kind": kind})
    assert not r["isError"], r["text"]
    s = session_of(env, r["data"]["session_id"])
    await until(lambda: s.state == "active")
    return d, pc_id, r["data"], s


def tunnel_of(env, d):
    return env.relay.registry.get(d.pc_id)


async def barrier(env, d):
    """Returns when the relay has read everything this PC sent before."""
    t = tunnel_of(env, d)
    before = t.tiles_unrouted
    await d.ws.send(BAD_TILE)
    await until(lambda: t.tiles_unrouted > before)


async def attached(env, data) -> Viewer:
    """A viewer whose attach is over: the relay reads its messages only after the snapshot, the standing cause and the stream request.
    Without this a report could reach the viewer twice. The probe (a monitor that does not exist) changes nothing."""
    v = await attach(env, ticket_of(data))
    await v.wait(lambda: v.of("attached"), 30)
    await v.send({"t": "screen_config", "monitor": -1})
    await v.wait(lambda: v.of("error"), 30)
    (answer,) = v.of("error")
    assert answer["ref"] == "screen_config", answer
    v.msgs.remove(answer)
    return v


async def status(env, s) -> dict:
    r = await env.tool("support_session_status", {"session_id": s.id})
    assert not r["isError"], r["text"]
    return r["data"]


async def end_without_picture(env, s):
    """The 20 s of the first picture are over: the session is aged, the relay's own watchdog ends it."""
    def age():
        s.active_since -= 100_000
    await on_loop(env, age)
    await asyncio.wait_for(env.on_relay_loop(s.ended.wait), 30)
    await until(lambda: details(env, s, "SESSION_END"))
    assert s.end_reason == "no_screen_stream"


async def ended_state(v) -> dict:
    await v.wait(lambda: any(m["state"] == "ended" for m in v.of("state")), 30)
    return next(m for m in v.of("state") if m["state"] == "ended")


async def reports(env, s, *causes):
    """These reports, all in one step of the relay's loop."""
    def send():
        for c in causes:
            env.relay.sessions.on_screen_error(s.tunnel, {"session_id": s.id, **c})
    await on_loop(env, send)


def alternating(count) -> list[dict]:
    """``count`` causes, each different from the one before."""
    return [cause("capture", "get_dibits", 0) if i % 2 else cause() for i in range(count)]


class OrderViewer(Viewer):
    """A viewer that also keeps the order of pictures and messages."""

    def __init__(self, ws):
        self.order: list[str] = []
        super().__init__(ws)

    async def _read(self):
        try:
            async for raw in self.ws:
                if isinstance(raw, bytes):
                    self.tiles.append(raw)
                    self.order.append("tile")
                else:
                    self.msgs.append(json.loads(raw))
                    self.order.append(self.msgs[-1]["t"])
        except websockets.ConnectionClosed:
            pass
        self.closed.set()


# ------------------------------------------------------------------ the list and the check

def test_the_codes_and_steps_are_the_table_of_the_protocol():
    assert screen_errors.FEATURE == "screen_errors"
    assert {code: tuple(steps) for code, steps in screen_errors.STEPS.items()} == TABLE
    assert screen_errors.ERRNO_MAX == 2 ** 32 - 1
    assert (screen_errors.REPORTED, screen_errors.NONE_REPORTED, screen_errors.AGENT_TOO_OLD) == ("reported", "none_reported", "agent_too_old")


def test_the_vector_file_is_the_relay_s_table():
    on_disk = json.loads(VECTORS.read_text(encoding="utf-8"))
    assert set(on_disk) == {"doc", "errno_max", "steps"}
    assert on_disk["errno_max"] == screen_errors.ERRNO_MAX
    assert on_disk["steps"] == {code: list(steps) for code, steps in screen_errors.STEPS.items()}
    assert on_disk == gen_vectors.screen_error_vectors()  # the generator writes this very file


def test_the_protocol_names_every_code_and_step():
    text = PROTOCOL.read_text(encoding="utf-8")
    start = text.index("D→R `screen_error")
    item = text[start:text.index("Who ignores what", start)]
    for code, steps in TABLE.items():
        for word in (code, *steps):
            assert re.search(rf"\b{word}\b", item), word


def test_parse_takes_every_pair_and_nothing_else_of_the_message():
    for code, steps in TABLE.items():
        for step in steps:
            for errno in (0, 5, 2 ** 32 - 1):
                m = {**report("s_x", code, step, errno), "detail": "free text of the PC"}
                assert screen_errors.parse(m) == cause(code, step, errno)


@pytest.mark.parametrize("change", BAD_REPORTS.values(), ids=BAD_REPORTS.keys())
def test_parse_refuses_a_bad_report(change):
    assert screen_errors.parse(bad_report("s_x", change)) is None


# ------------------------------------------------------------------ a forced failure: journal, status, viewer

@pytest.mark.parametrize("code, step, errno", [("capture", "bitblt", 5), ("monitors", "missing", 0), ("desktop", "open", 2 ** 32 - 1),
                                               ("encode", "jpeg", 0)])
def test_a_report_reaches_the_journal_the_status_and_the_viewer(env, code, step, errno):
    async def go():
        d, _, data, s = await no_picture(env)
        v = await attached(env, data)
        st = await status(env, s)
        assert st["screen_error"] is None and st["end_cause"] is None
        assert "screen_errors" not in d.welcome_features  # the welcome does not echo it
        await d.send(report(s.id, code, step, errno))
        await v.wait(lambda: v.of("screen_error"), 30)
        assert v.of("screen_error") == [to_viewer(code, step, errno)]
        assert details(env, s, ERR) == [line(code, step, errno)]
        st = await status(env, s)
        assert set(st["screen_error"]) == {"code", "step", "errno", "at"} and st["screen_error"]["at"]
        assert {k: st["screen_error"][k] for k in ("code", "step", "errno")} == cause(code, step, errno)
        assert st["state"] == "active" and st["end_cause"] is None
        assert s.last_error is None and v.of("error") == [] and s.reports_refused == 0  # a field and a message of its own
        await v.ws.close()
        await d.close()
    run(go())


def test_the_same_cause_again_changes_nothing(env):
    async def go():
        d, _, data, s = await no_picture(env)
        v = await attached(env, data)
        for _ in range(5):
            await d.send(report(s.id))
        await barrier(env, d)
        first = (await status(env, s))["screen_error"]
        await d.send(report(s.id))
        await barrier(env, d)
        assert (await status(env, s))["screen_error"] == first
        await d.send(report(s.id, errno=6))  # the number alone makes a new cause
        await v.wait(lambda: len(v.of("screen_error")) >= 2, 30)
        assert v.of("screen_error") == [to_viewer(), to_viewer(errno=6)]
        assert details(env, s, ERR) == [line(), line(errno=6)]
        await v.ws.close()
        await d.close()
    run(go())


def test_the_tool_description_explains_the_two_fields(env):
    async def go():
        async with httpx.AsyncClient(timeout=30) as c:
            r = await c.post(f"{env.base}/mcp", headers=env.headers(), json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        (tool,) = [t for t in r.json()["result"]["tools"] if t["name"] == "support_session_status"]
        for word in ("screen_error", "errno", "end_cause", "reported", "none_reported", "agent_too_old"):
            assert word in tool["description"], word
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
        await until(lambda: s.screen_error is not None)
        assert standing(s) == cause() and details(env, s, ERR) == [line()]
        await d.close()
    run(go())


# ------------------------------------------------------------------ what is refused and what is dropped

@pytest.mark.parametrize("change", BAD_REPORTS.values(), ids=BAD_REPORTS.keys())
def test_a_bad_report_is_counted_and_not_shown(env, change):
    async def go():
        d, _, data, s = await no_picture(env)
        v = await attached(env, data)
        await d.send(bad_report(s.id, change))
        await barrier(env, d)
        assert s.reports_refused == 1 and s.screen_error is None and s.state == "active"
        assert details(env, s, ERR) == []
        await d.send(report(s.id, "encode", "jpeg", 0))  # the tunnel and the session go on
        await v.wait(lambda: v.of("screen_error"), 30)
        assert v.of("screen_error") == [to_viewer("encode", "jpeg", 0)]
        assert details(env, s, ERR) == [line("encode", "jpeg", 0)]
        await v.ws.close()
        await d.close()
    run(go())


def test_a_bad_report_leaves_the_standing_cause_and_warns_once_per_session(env, caplog):
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        d1, _, _, s1 = await no_picture(env)
        d2, _, _, s2 = await no_picture(env)
        await d1.send(report(s1.id))
        await until(lambda: s1.screen_error is not None)
        warnings = lambda: [r for r in caplog.records if r.levelno >= logging.WARNING and r.name.startswith("support")]  # noqa: E731
        before = len(warnings())
        for change in BAD_REPORTS.values():
            await d1.send(bad_report(s1.id, change))
        await until(lambda: s1.reports_refused == len(BAD_REPORTS))  # not barrier(): a bad tile may have a log line of its own
        assert standing(s1) == cause()
        assert len(warnings()) == before + 1, [r.getMessage() for r in warnings()]
        for _ in range(3):
            await d2.send(bad_report(s2.id, {"code": "gpu"}))
        await until(lambda: s2.reports_refused == 3)
        assert s1.reports_refused == len(BAD_REPORTS)
        assert len(warnings()) == before + 2, [r.getMessage() for r in warnings()]
        assert details(env, s1, ERR) == [line()] and details(env, s2, ERR) == []
        await d1.close()
        await d2.close()
    run(go())


def test_a_report_for_the_session_of_another_pc_is_dropped(env):
    async def go():
        d1, _, data, s1 = await no_picture(env)
        d2, _, _, s2 = await no_picture(env)
        v = await attached(env, data)
        await d2.send(report(s1.id))
        await d2.send(bad_report(s1.id, {"code": "gpu"}))
        await d2.send(report("s_unknown"))
        await barrier(env, d2)
        assert s1.screen_error is None and s1.reports_refused == 0 and s2.screen_error is None
        assert ERR not in env.journal()
        await d1.send(report(s1.id, errno=6))
        await v.wait(lambda: v.of("screen_error"), 30)
        assert v.of("screen_error") == [to_viewer(errno=6)]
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
        task = asyncio.create_task(env.tool("support_session_open", {"pc": pc_id, "purpose": "screen error tests"}))
        await until(lambda: any(m["t"] == "session_start" for m in d.received))
        session_id = next(m["session_id"] for m in d.received if m["t"] == "session_start")
        await d.send(report(session_id))
        await barrier(env, d)
        s = session_of(env, session_id)
        assert s.state != "active" and s.screen_error is None
        gate.set()
        r = await task
        assert not r["isError"], r["text"]
        await until(lambda: s.state == "active")
        assert s.screen_error is None and ERR not in env.journal()

        r = await env.tool("support_session_close", {"session_id": s.id})
        assert not r["isError"], r["text"]
        await until(lambda: s.state == "ended")
        await d.send(report(s.id))
        await d.send(bad_report(s.id, {"code": "gpu"}))
        await barrier(env, d)
        assert s.screen_error is None and s.reports_refused == 0 and ERR not in env.journal()
        await d.close()
    run(go())


def test_a_journal_that_cannot_be_written_ends_the_session(env, monkeypatch):
    async def go():
        d, _, data, s = await no_picture(env)
        v = await attached(env, data)
        real = env.relay.journal.append

        def append(*args, **kwargs):
            if args[4] == ERR:
                raise JournalError("journal not writable (OSError)")
            return real(*args, **kwargs)
        monkeypatch.setattr(env.relay.journal, "append", append)
        await d.send(report(s.id))
        await until(lambda: s.state == "ended")
        assert s.end_reason == "journal_failed"
        await ended_state(v)
        assert v.of("screen_error") == [] and details(env, s, ERR) == []
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ the flood

def test_a_flood_of_causes_stays_under_the_limit(env, clock):
    async def go():
        d, _, data, s = await no_picture(env)
        v = await attached(env, data)
        causes = alternating(50)
        await reports(env, s, *causes)
        assert details(env, s, ERR) == [line(**c) for c in causes[:20]]
        assert list(s.events_waiting) == [ERR]
        assert standing(s) == causes[-1] and s.state == "active"  # the status has the newest one
        assert (await status(env, s))["screen_error"]["step"] == causes[-1]["step"]
        await reports(env, s, *[causes[-1]] * 30)  # the standing cause again: not an event
        assert len(details(env, s, ERR)) == 20

        clock.now += 30
        await due(env, s, ERR)
        lines = details(env, s, ERR)
        assert len(lines) == 21 and late(lines[20])[1:] == (29, line(**causes[-1])) and not s.events_waiting
        # after the waiting line: VIEWER_ATTACH would write it first and take nothing from the limit
        link = await env.tool("support_session_link", {"session_id": s.id})
        assert not link["isError"], link["text"]
        late_viewer = await attached(env, link["data"])  # the newest cause, never broadcast, although the limit is used up
        await late_viewer.wait(lambda: late_viewer.of("screen_error"), 30)
        assert late_viewer.of("screen_error") == [to_viewer(**causes[-1])]
        clock.now += 30
        await reports(env, s, cause("encode", "jpeg", 0))  # the limit allows one: written and shown at once
        assert details(env, s, ERR)[21:] == [line("encode", "jpeg", 0)]
        await v.wait(lambda: to_viewer("encode", "jpeg", 0) in v.of("screen_error"), 30)
        assert v.of("screen_error") == [to_viewer(**c) for c in causes[:20]] + [to_viewer("encode", "jpeg", 0)]

        await reports(env, s, *alternating(5))
        r = await env.tool("support_session_close", {"session_id": s.id})
        assert not r["isError"], r["text"]
        await until(lambda: details(env, s, "SESSION_END"))
        last = session_lines(env, s)[-2:]
        assert [ln[3] for ln in last] == [ERR, "SESSION_END"]  # what waits is written before the end
        assert late(last[0][4])[1:] == (4, line(**alternating(5)[-1]))
        await v.ws.close()
        await late_viewer.ws.close()
        await d.close()
    run(go())


def test_a_flood_with_a_picture_in_between_stays_under_the_limit(env, clock):
    async def go():
        d, _, data, s = await no_picture(env)
        v = await attached(env, data)
        for i in range(30):  # the picture clears the cause, so the same one is new again each time
            await d.send(report(s.id))
            await d.send_tile(seq=i + 1)
        await d.send(report(s.id))
        await barrier(env, d)
        assert details(env, s, ERR) == [line()] * 20 and list(s.events_waiting) == [ERR]
        assert standing(s) == cause() and s.state == "active"
        r = await env.tool("support_session_close", {"session_id": s.id})
        assert not r["isError"], r["text"]
        await ended_state(v)  # sent after every message before it
        assert v.of("screen_error") == [to_viewer()] * 20
        await v.ws.close()
        await d.close()
    run(go())


def test_each_session_has_its_own_limit(env, clock):
    async def go():
        d1, _, _, s1 = await no_picture(env)
        d2, _, _, s2 = await no_picture(env)
        await reports(env, s1, *alternating(25))
        await reports(env, s2, *alternating(20))
        assert len(details(env, s1, ERR)) == 20 and len(details(env, s2, ERR)) == 20
        assert list(s1.events_waiting) == [ERR] and not s2.events_waiting
        await d1.close()
        await d2.close()
    run(go())


# ------------------------------------------------------------------ both directions of compatibility

def test_a_type_the_relay_does_not_know_is_ignored(env):
    """What an older relay does with `screen_error`: it has no branch for that type."""
    async def go():
        d, _, data, s = await no_picture(env)
        v = await attached(env, data)
        await d.send({**report(s.id), "t": "screen_error_of_a_later_version"})
        await barrier(env, d)
        assert s.state == "active" and s.screen_error is None and s.reports_refused == 0 and ERR not in env.journal()
        await d.send_tile(seq=1)
        await v.wait(lambda: v.tiles, 30)
        assert v.of("screen_error") == [] and v.of("error") == []
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("features", [DEFAULT_FEATURES, DEFAULT_FEATURES + ["target_user", "logon_screen"]],
                         ids=["old_agent", "old_agent_with_the_logon_screen"])
def test_a_pc_without_the_feature_is_ignored_and_its_end_says_the_program_is_too_old(env, features):
    async def go():
        # one signed-in user: a `target_user` PC that lists nobody is refused; without that feature the list is not sent
        d, _, data, s = await no_picture(env, features=features, win_users=[U(2, 1004, "EXAMPLE\\alice", console=True)])
        v = await attached(env, data)
        await d.send(report(s.id))
        await d.send(bad_report(s.id, {"code": "gpu"}))
        await barrier(env, d)
        assert s.screen_error is None and s.reports_refused == 0 and ERR not in env.journal()
        t = tunnel_of(env, d)
        assert t.screen_errors is False
        unrouted = t.tiles_unrouted - s.unrouted_before
        await end_without_picture(env, s)
        (end,) = details(env, s, "SESSION_END")
        assert f"reason=no_screen_stream cause=agent_too_old tiles_refused=0 tiles_unrouted={unrouted} reports_refused=0 cursor_seen=0" in end, end
        assert "screen_error=" not in end and "errno=" not in end
        m = await ended_state(v)
        assert (m["reason"], m["cause"]) == ("no_screen_stream", "agent_too_old") and "screen_error" not in m
        assert v.of("screen_error") == []
        st = await status(env, s)
        assert (st["end_reason"], st["end_cause"], st["screen_error"]) == ("no_screen_stream", "agent_too_old", None)
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ recovery

def test_the_first_accepted_picture_clears_the_cause(env):
    async def go():
        d, _, data, s = await no_picture(env)
        v = await attached(env, data)
        await d.send(report(s.id))
        await v.wait(lambda: v.of("screen_error"), 30)
        await send_png_as_tile(d, 101)  # refused: not a picture
        await barrier(env, d)
        assert standing(s) == cause()
        await d.send_tile(seq=1)
        await until(lambda: s.screen_error is None)
        st = await status(env, s)
        assert st["screen_error"] is None and st["end_cause"] is None and st["state"] == "active"
        await d.send(report(s.id))  # it fails again: the same cause is new
        await v.wait(lambda: len(v.of("screen_error")) >= 2, 30)
        assert v.of("screen_error") == [to_viewer(), to_viewer()]
        assert details(env, s, ERR) == [line(), line()] and standing(s) == cause()
        await v.ws.close()
        await d.close()
    run(go())


def test_a_viewer_that_attaches_while_a_cause_stands_gets_it_once_after_the_old_picture(env):
    async def go():
        d, _, data, s = await no_picture(env)
        await d.send_tile(seq=1)
        await d.send(report(s.id))
        await until(lambda: s.screen_error is not None)
        ws = await websockets.connect(f"{env.ws_base}/viewer/ws", max_size=None)
        await ws.send(json.dumps({"t": "attach", "ticket": ticket_of(data)}))
        v = OrderViewer(ws)
        await v.wait(lambda: v.of("screen_error") and v.tiles, 30)
        assert v.order.index("tile") < v.order.index("screen_error")  # after it, or the old picture would clear the banner
        await d.send(report(s.id, errno=6))
        await v.wait(lambda: len(v.of("screen_error")) >= 2, 30)
        assert v.of("screen_error") == [to_viewer(), to_viewer(errno=6)]
        await v.ws.close()
        await d.close()
    run(go())


def test_a_viewer_that_attaches_after_the_recovery_gets_no_cause(env):
    async def go():
        d, _, data, s = await no_picture(env)
        await d.send(report(s.id))
        await d.send_tile(seq=1)
        await barrier(env, d)
        assert s.screen_error is None
        v = await attached(env, data)
        await d.send(report(s.id, errno=6))
        await v.wait(lambda: v.of("screen_error"), 30)
        assert v.of("screen_error") == [to_viewer(errno=6)]
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ Ctrl+Alt+Del keeps its own field

def test_sas_failed_and_screen_error_do_not_clear_each_other(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS + ["screen_errors"])
        d.stream_allowed = False
        data = await open_ok(env, pc_id, mode="no_prompt")
        s = session_of(env, data["session_id"])
        v = await attached(env, data)
        await d.send(report(s.id))
        await until(lambda: s.screen_error is not None)
        await d.send({"t": "error", "session_id": s.id, "error": "sas_failed", "detail": "not allowed"})
        await until(lambda: s.last_error is not None)
        sas_error = dict(s.last_error)
        assert sas_error["detail"] == "not allowed" and standing(s) == cause()

        await d.send_tile(seq=1)  # a picture clears the screen cause only
        await until(lambda: s.screen_error is None)
        assert s.last_error == sas_error

        await d.send(report(s.id))
        await until(lambda: s.screen_error is not None)
        assert s.last_error == sas_error  # a report does not overwrite it
        await v.send({"t": "input", "ev": [{"k": "sas"}]})  # a new Ctrl+Alt+Del clears last_error only
        await d.wait_for(lambda: d.inputs == [{"k": "sas"}], 30)
        await until(lambda: s.last_error is None)
        assert standing(s) == cause()
        assert [m["detail"] for m in v.of("error")] == ["not allowed"]
        await v.ws.close()
        await d.close()
    run(go())


def test_sas_failed_still_needs_the_logon_screen_feature(env):
    async def go():
        d, _, _, s = await no_picture(env)  # screen_errors, no logon_screen
        await d.send({"t": "error", "session_id": s.id, "error": "sas_failed", "detail": "not allowed"})
        await d.send(report(s.id))
        await until(lambda: s.screen_error is not None)
        assert s.last_error is None and details(env, s, "SAS_FAILED") == []
        await d.close()
    run(go())


# ------------------------------------------------------------------ the three ends without a picture

def test_the_end_names_the_reported_cause_and_the_relay_s_own_view(env):
    async def go():
        d, pc_id = await new_daemon(env, features=FEATS)
        d.stream_allowed = False
        await d.connect()
        await d.send_tile(seq=1)  # before the session: these two are not its own
        await d.ws.send(BAD_TILE)
        await until(lambda: tunnel_of(env, d).tiles_unrouted == 2)
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "screen error tests", "kind": "manual"})
        assert not r["isError"], r["text"]
        s = session_of(env, r["data"]["session_id"])
        await until(lambda: s.state == "active")
        v = await attached(env, r["data"])
        for seq in (101, 102):
            await send_png_as_tile(d, seq)
        for _ in range(3):
            await d.ws.send(BAD_TILE)
        for change in ({"code": "gpu"}, {"errno": -1}, {"errno": True}, {"step": MISSING}):
            await d.send(bad_report(s.id, change))
        await d.send({"t": "cursor", "session_id": s.id, "x": 1, "y": 2})
        await d.send(report(s.id))
        await v.wait(lambda: v.of("screen_error"), 30)
        await end_without_picture(env, s)
        (end,) = details(env, s, "SESSION_END")
        assert end.startswith("by=relay "), end
        assert ("reason=no_screen_stream cause=reported screen_error=capture/bitblt errno=5 "
                "tiles_refused=2 tiles_unrouted=3 reports_refused=4 cursor_seen=1") in end, end
        assert " code=" not in end  # that key is the recorder's
        m = await ended_state(v)
        assert (m["reason"], m["cause"], m["screen_error"]) == ("no_screen_stream", "reported", cause())
        st = await status(env, s)
        assert (st["end_reason"], st["end_cause"]) == ("no_screen_stream", "reported")
        assert {k: st["screen_error"][k] for k in ("code", "step", "errno")} == cause()
        await v.ws.close()
        await d.close()
    run(go())


def test_the_end_says_when_the_pc_reported_no_failure(env):
    async def go():
        d, _, data, s = await no_picture(env)
        v = await attached(env, data)
        await end_without_picture(env, s)
        (end,) = details(env, s, "SESSION_END")
        assert "reason=no_screen_stream cause=none_reported tiles_refused=0 tiles_unrouted=0 reports_refused=0 cursor_seen=0" in end, end
        assert "screen_error=" not in end and "errno=" not in end
        m = await ended_state(v)
        assert (m["reason"], m["cause"]) == ("no_screen_stream", "none_reported") and "screen_error" not in m
        st = await status(env, s)
        assert (st["end_cause"], st["screen_error"]) == ("none_reported", None)
        await v.ws.close()
        await d.close()
    run(go())


def test_a_cursor_without_a_viewer_is_seen_and_refused_reports_leave_the_cause_unreported(env):
    async def go():
        d, _, _, s = await no_picture(env)
        await d.send(bad_report(s.id, {"code": "of_a_newer_agent"}))
        await d.send({"t": "cursor", "session_id": s.id, "x": 1, "y": 2})
        await until(lambda: s.cursor_seen)
        await end_without_picture(env, s)
        (end,) = details(env, s, "SESSION_END")
        assert "reason=no_screen_stream cause=none_reported tiles_refused=0 tiles_unrouted=0 reports_refused=1 cursor_seen=1" in end, end
        await d.close()
    run(go())


@pytest.mark.parametrize("how", ["operator", "pc"])
def test_another_end_has_no_cause(env, how):
    async def go():
        d, _, data, s = await no_picture(env)
        v = await attached(env, data)
        await d.send(report(s.id))
        await v.wait(lambda: v.of("screen_error"), 30)
        if how == "operator":
            r = await env.tool("support_session_close", {"session_id": s.id})
            assert not r["isError"], r["text"]
        else:
            await d.end_session("client_abort")
        m = await ended_state(v)
        assert "cause" not in m and "screen_error" not in m
        await until(lambda: details(env, s, "SESSION_END"))
        (end,) = details(env, s, "SESSION_END")
        assert "cause=" not in end and "screen_error=" not in end and "cursor_seen=" not in end, end
        assert (await status(env, s))["end_cause"] is None
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("features, reported, expected", [
    (FEATS, True, {"cause": "reported", "screen_error": cause()}),
    (FEATS, False, {"cause": "none_reported"}),
    (DEFAULT_FEATURES, False, {"cause": "agent_too_old"}),
], ids=["reported", "none_reported", "agent_too_old"])
def test_a_link_opened_after_the_end_says_the_cause(env, features, reported, expected):
    async def go():
        d, _, data, s = await no_picture(env, features=features)
        t = ticket_of(data)
        v, a = await first_open(env, t)
        await v.ws.close()
        if reported:
            await d.send(report(s.id))
            await until(lambda: s.screen_error is not None)
        await end_without_picture(env, s)
        v2 = await link_attach(env, t, a["link_secret"])
        await v2.wait(lambda: v2.of("link_ended"), 30)
        m = v2.of("link_ended")[0]
        assert m["reason"] == "no_screen_stream"
        assert {k: m[k] for k in ("cause", "screen_error") if k in m} == expected
        assert v2.of("screen_error") == []
        await v2.ws.close()
        await d.close()
    run(go())


def test_a_link_opened_after_another_end_says_no_cause(env):
    async def go():
        d, _, data, s = await no_picture(env)
        t = ticket_of(data)
        v, a = await first_open(env, t)
        await v.ws.close()
        await d.send(report(s.id))
        await until(lambda: s.screen_error is not None)
        await d.end_session("client_abort")
        await until(lambda: s.state == "ended")
        v2 = await link_attach(env, t, a["link_secret"])
        await v2.wait(lambda: v2.of("link_ended"), 30)
        m = v2.of("link_ended")[0]
        assert m["reason"] == "client_abort" and "cause" not in m and "screen_error" not in m
        await v2.ws.close()
        await d.close()
    run(go())
