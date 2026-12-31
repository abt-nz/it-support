# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Remote input that Windows does not take (PROTOCOL.md feature ``input_failed``), the relay's part: the PC's reports (status,
journal, limit, the agents' last click) and what the tools say. What a report does to a running ``support_steps`` is in test_steps.py.

A message the relay must ignore is followed by a later one of the same connection (a barrier or a good report), so "nothing happened"
is read after it was read."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

pytest.importorskip("PIL")

from conftest import IDLE_CLOCK, OP_BOB, run  # noqa: E402
from fake_daemon import DEFAULT_FEATURES  # noqa: E402
from field_helpers import FieldPC, typed  # noqa: E402
from it_support import input_failed, mcp_tools  # noqa: E402
from it_support.journal import JournalError  # noqa: E402
from test_input_guard import clicked, has_no_click, ok  # noqa: E402
from test_jobs import until  # noqa: E402
from test_multi_operator import open_as  # noqa: E402
from test_pc_event_lines import clock, details, due, late, session_of  # noqa: E402,F401 (clock: a fixture)
from test_quick import add_notify_route, launch, live_session, publish  # noqa: E402
from test_screen_errors import barrier, status  # noqa: E402
from test_target_user_spec import LFEATS, open_ok, tdaemon  # noqa: E402
from test_tools import session  # noqa: E402

FEATS = DEFAULT_FEATURES + ["input_failed"]
ERR = "INPUT_FAILED"
VECTORS = json.loads((Path(__file__).resolve().parent / "vectors" / "input_failed_v1.json").read_text(encoding="utf-8"))
VALID = {c["name"]: c["report"] for c in VECTORS["valid"]}
GOOD = {"kind": "text", "by": "agent", "count": 12, "errno": 5}
INVALID = {c["name"]: c["report"] for c in VECTORS["invalid"]} | {
    "count_whole_float": {**GOOD, "count": 12.0},
    "count_huge": {**GOOD, "count": 2 ** 63},
    "count_list": {**GOOD, "count": [12]},
    "errno_whole_float": {**GOOD, "errno": 5.0},
    "errno_list": {**GOOD, "errno": [5]},
    "kind_list": {**GOOD, "kind": ["text"]},
    "kind_object": {**GOOD, "kind": {"text": 1}},
    "by_object": {**GOOD, "by": {"agent": 1}},
}


# ------------------------------------------------------------------ helpers

def report(session_id, kind="text", by="agent", count=1, errno=5) -> dict:
    return {"t": "input_failed", "session_id": session_id, "kind": kind, "by": by, "count": count, "errno": errno}


def line(kind="text", by="agent", count=1, errno=5) -> str:
    return f"kind={kind} by={by} count={count} errno={errno}"


def rows(entries) -> list[tuple]:
    return [(e["kind"], e["by"], e["count"], e["errno"]) for e in entries]


def words(r: dict) -> tuple:
    return (r["kind"], r["by"], r["count"], r["errno"])


# ------------------------------------------------------------------ the list and the check

def test_the_words_and_the_limits_are_the_vector_file_s():
    assert input_failed.FEATURE == VECTORS["feature"] == "input_failed"
    assert list(input_failed.KINDS) == VECTORS["kinds"]


@pytest.mark.parametrize("name", VALID)
def test_parse_takes_a_valid_report(name):
    assert input_failed.parse({"t": "input_failed", "session_id": "s_x", **VALID[name]}) == VALID[name]


@pytest.mark.parametrize("name", INVALID)
def test_parse_refuses_a_bad_report(name):
    assert input_failed.parse({"t": "input_failed", "session_id": "s_x", **INVALID[name]}) is None


# ------------------------------------------------------------------ the reports: status and journal

def test_reports_are_summed_in_the_status_and_journaled(env):
    async def go():
        d, _, sid = await session(env, features=FEATS)
        s = session_of(env, sid)
        assert "input_failed" not in (d.welcome.get("features") or [])  # the welcome does not echo it
        assert (await status(env, s))["input_failed"] is None
        sent = []
        for name in ("text_agent", "key_viewer", "move_alone", "largest"):  # a count of 0 is a report like any other
            await d.send_input_failed(**VALID[name], session_id=sid)
            sent.append(words(VALID[name]))
        await barrier(env, d)
        st = await status(env, s)
        entries = st["input_failed"]
        assert rows(entries) == sent[::-1]  # newest first
        assert all(set(e) == {"kind", "by", "count", "errno", "at"} and e["at"] for e in entries)
        assert st["last_error"] is None and st["input_refused"] is None and st["state"] == "active" and s.reports_refused == 0
        assert details(env, s, ERR) == [line(*x) for x in sent]
        assert s.agent_failures == 2  # text_agent and move_alone: reports, not characters; a viewer's does not count

        before = next(e["at"] for e in entries if (e["kind"], e["by"]) == ("text", "agent"))
        # nothing but the four fields is taken from the message
        await d.send({**report(sid, count=3, errno=87), "x": 5, "y": 6, "text": "secret of the PC"})
        await barrier(env, d)
        entries = (await status(env, s))["input_failed"]
        assert rows(entries) == [("text", "agent", 15, 87), sent[3], sent[2], sent[1]]  # summed, the newest errno
        assert set(entries[0]) == {"kind", "by", "count", "errno", "at"} and entries[0]["at"] >= before
        assert details(env, s, ERR)[4:] == [line(count=3, errno=87)] and "secret of the PC" not in env.journal()
        assert s.agent_failures == 3
        await d.close()
    run(go())


def test_a_report_does_not_touch_last_error(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS + ["input_failed"])
        data = await open_ok(env, pc_id, mode="no_prompt")
        s = session_of(env, data["session_id"])
        await d.send({"t": "error", "session_id": s.id, "error": "sas_failed", "detail": "not allowed"})
        await until(lambda: s.last_error is not None)
        before = dict(s.last_error)
        await d.send(report(s.id))
        await barrier(env, d)
        st = await status(env, s)
        assert s.last_error == before and rows(st["input_failed"]) == [("text", "agent", 1, 5)]
        assert st["last_error"]["error"] == "sas_failed", st["last_error"]
        await d.close()
    run(go())


def test_bad_reports_are_counted_and_not_shown(env, caplog):
    caplog.set_level(logging.INFO, logger="support")

    async def go():
        d, _, sid = await session(env, features=FEATS)
        s = session_of(env, sid)
        warnings = lambda: [r for r in caplog.records if r.levelno >= logging.WARNING and r.name.startswith("support")]  # noqa: E731
        before = len(warnings())
        for bad in INVALID.values():
            await d.send({"t": "input_failed", "session_id": sid, **bad})
        await until(lambda: s.reports_refused == len(INVALID))
        assert len(warnings()) == before + 1, [r.getMessage() for r in warnings()]
        assert (await status(env, s))["input_failed"] is None and details(env, s, ERR) == [] and s.state == "active"
        assert s.agent_failures == 0
        await d.send(report(sid))  # the tunnel and the session go on
        await until(lambda: details(env, s, ERR))
        assert details(env, s, ERR) == [line()] and s.reports_refused == len(INVALID)
        await d.close()
    run(go())


def test_a_report_for_no_session_of_this_pc_is_dropped(env):
    async def go():
        d1, _, sid1 = await session(env, features=FEATS)
        d2, _, sid2 = await session(env, features=FEATS)
        s1, s2 = session_of(env, sid1), session_of(env, sid2)
        await d2.send(report(sid1))
        for session_id in ("s_unknown", None, 7, [sid2], {"id": sid2}):
            await d2.send(report(session_id))
        await d2.send({k: v for k, v in report(sid2).items() if k != "session_id"})
        await barrier(env, d2)
        assert (await status(env, s1))["input_failed"] is None and (await status(env, s2))["input_failed"] is None
        assert s1.reports_refused == 0 and s1.agent_failures == 0 and ERR not in env.journal()
        await d2.send(report(sid2))
        await until(lambda: details(env, s2, ERR))
        assert details(env, s2, ERR) == [line()] and details(env, s1, ERR) == []
        await d1.close()
        await d2.close()
    run(go())


def test_a_report_after_the_end_is_dropped(env):
    async def go():
        d, _, sid = await session(env, features=FEATS)
        s = session_of(env, sid)
        await ok(env, "support_session_close", sid)
        await until(lambda: s.state == "ended")
        await d.send(report(sid))
        await barrier(env, d)
        assert ERR not in env.journal() and s.reports_refused == 0 and s.agent_failures == 0
        await d.close()
    run(go())


def test_a_pc_without_the_feature_is_ignored(env):
    async def go():
        d, _, sid = await session(env)
        s = session_of(env, sid)
        FieldPC(d)
        await clicked(env, d, sid)
        await d.send(report(sid))
        await d.send(report(sid, kind="click"))  # a bad one is not even counted
        await barrier(env, d)
        assert (await status(env, s))["input_failed"] is None
        assert ERR not in env.journal() and s.reports_refused == 0 and s.agent_failures == 0 and s.state == "active"
        assert (await ok(env, "support_type", sid, text="after", check=True))["focus"] == "checked"  # the click is kept
        await d.close()
    run(go())


def test_a_journal_that_cannot_be_written_ends_the_session(env, monkeypatch):
    async def go():
        d, _, sid = await session(env, features=FEATS)
        s = session_of(env, sid)
        real = env.relay.journal.append

        def append(*args, **kwargs):
            if args[4] == ERR:
                raise JournalError("journal not writable (OSError)")
            return real(*args, **kwargs)
        monkeypatch.setattr(env.relay.journal, "append", append)
        await d.send(report(sid))
        await until(lambda: s.state == "ended")
        assert s.end_reason == "journal_failed" and details(env, s, ERR) == []
        assert s.input_failed is None and s.agent_failures == 0  # nothing is kept
        await d.close()
    run(go())


def test_a_flood_of_reports_stays_under_the_journal_limit(env, clock):
    async def go():
        d, _, sid = await session(env, features=FEATS)
        s = session_of(env, sid)
        for n in range(1, 31):
            await d.send(report(sid, count=n))
        await barrier(env, d)
        assert details(env, s, ERR) == [line(count=n) for n in range(1, 21)]
        assert rows((await status(env, s))["input_failed"]) == [("text", "agent", sum(range(1, 31)), 5)]  # every report counts
        assert s.agent_failures == 30
        clock.now += 30
        await due(env, s, ERR)
        lines = details(env, s, ERR)
        assert len(lines) == 21 and late(lines[20])[1:] == (9, line(count=30))
        await d.close()
    run(go())


def test_a_quick_pc_keeps_the_feature(env_factory):
    env = env_factory(settings={**IDLE_CLOCK, "idle_s": 1200.0})
    publish(env)
    env.notes = add_notify_route(env)

    async def go():
        d, pc_id, _ = await launch(env, dkw={"features": FEATS})
        s = await live_session(env, pc_id)
        await d.send_input_failed("wheel", "viewer", 2, 5, session_id=s.id)
        await until(lambda: details(env, s, ERR))
        assert details(env, s, ERR) == [line("wheel", "viewer", 2)]
        await d.close()
    run(go())


# ------------------------------------------------------------------ the agents' last click

@pytest.mark.parametrize("name", ["text_agent", "move_alone", "button_release"])
def test_an_agent_s_failure_forgets_the_last_click_of_every_ai_place(env, name):
    async def go():
        d, pc_id, sid = await session(env, features=FEATS)
        r = await open_as(env, OP_BOB, pc_id, kind="ai")
        assert not r["isError"], r["text"]
        FieldPC(d)
        await clicked(env, d, sid)
        await clicked(env, d, sid, OP_BOB)
        await d.send_input_failed(**VALID[name], session_id=sid)  # it does not say which place it was
        await barrier(env, d)
        await has_no_click(env, d, sid)
        await has_no_click(env, d, sid, OP_BOB)
        r = await env.tool("support_type", {"session_id": sid, "text": "after", "check": True})
        assert "(support_session_status input_refused, input_failed)" in r["text"], r["text"]
        assert typed(d) == []
        await d.close()
    run(go())


def test_a_viewer_s_failure_keeps_the_agent_s_last_click(env):
    async def go():
        d, _, sid = await session(env, features=FEATS)
        FieldPC(d)
        await clicked(env, d, sid)
        await d.send(report(sid, kind="button", by="viewer"))
        await barrier(env, d)
        got = await ok(env, "support_type", sid, text="after", check=True)
        assert got["focus"] == "checked"
        await d.close()
    run(go())


# ------------------------------------------------------------------ what the tools say

INPUT_TEXTS = ["support_type", "support_click", "support_keys", "support_scroll", "support_steps", "support_session_status"]


@pytest.mark.parametrize("name", INPUT_TEXTS)
def test_the_tool_texts_name_the_report_and_are_not_cut(name):
    text = next(t["description"] for t in mcp_tools.TOOLS if t["name"] == name)
    assert "input_failed" in text
    assert len(text) < 2048  # some clients cut a longer text


def test_the_tool_texts_say_what_ok_means():
    texts = {t["name"]: t["description"] for t in mcp_tools.TOOLS}
    for name in ("support_type", "support_click", "support_keys", "support_scroll"):
        assert "ok = sent, not that Windows took it" in texts[name], name
    assert "input_failed: Windows did not take sent input" in texts["support_steps"]
    assert "input_failed [{kind, by, count, errno, at}]" in texts["support_session_status"]
