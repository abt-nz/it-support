# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""support_pc_remove and the journal: the PC_REMOVE line is written before anything is ended, closed or revoked; a journal that
cannot be written never blocks the removal, and the answer and the audit log say the line is missing."""
from __future__ import annotations

import json
import logging

import pytest

from conftest import OP_ALICE, run
from it_support.journal import JournalError
from test_multi_operator import until
from test_requests import msg, rdaemon

FAILED = "pc_remove_journal_failed"


def events(env) -> list[str]:
    return [ln.split(" | ", 4)[3] for ln in env.journal().splitlines() if ln]


def failure_rows(caplog) -> list[dict]:
    rows = [json.loads(r.getMessage()) for r in caplog.records if r.name == "support.audit"]
    return [x for x in rows if x.get("event") == FAILED]


async def pc_with_work(env, online: bool):
    """A PC with an open tray request and, when online, a running session."""
    d, pc_id = await rdaemon(env)
    rid = (await msg(d))["request_id"]
    session = None
    if online:
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "about to be removed"})
        assert not r["isError"], r["text"]
        session = env.relay.sessions.get(r["data"]["session_id"])
    else:
        await d.close()
        await until(lambda: env.relay.registry.get(pc_id) is None)
    return d, pc_id, rid, session


def assert_gone(env, pc_id, rid, session):
    assert env.relay.store.pc(pc_id)["state"] == "revoked"
    row = env.relay.requests.store.get(rid)
    assert row["state"] == "closed" and row["close_reason"] == "pc_removed"
    assert env.relay.sessions.live_for_pc(pc_id) == []
    if session is not None:
        assert session.state == "ended" and session.end_reason == "pc_removed"


@pytest.mark.parametrize("online", [True, False])
def test_pc_remove_is_journaled_before_anything_is_undone(env, monkeypatch, caplog, online):
    async def go():
        d, pc_id, rid, session = await pc_with_work(env, online)
        real = env.relay.journal.append
        at_the_line = []  # the state of the PC at the moment its PC_REMOVE line is written

        def spy(*args, **kwargs):
            if args[4] == "PC_REMOVE":
                at_the_line.append((env.relay.store.pc(pc_id)["state"], [s.id for s in env.relay.sessions.live_for_pc(pc_id)],
                                    env.relay.requests.store.get(rid)["state"], env.relay.registry.get(pc_id) is not None))
            return real(*args, **kwargs)
        monkeypatch.setattr(env.relay.journal, "append", spy)
        with caplog.at_level(logging.INFO, logger="support.audit"):
            r = await env.tool("support_pc_remove", {"pc": pc_id})
        assert not r["isError"], r["text"]
        assert r["data"] == {"pc_id": pc_id, "removed": True, "was_online": online}  # no `journal`, no `note`
        assert at_the_line == [("active", [session.id] if online else [], "open", online)]
        ev = events(env)
        assert ev.count("PC_REMOVE") == 1
        assert ev.index("PC_REMOVE") < ev.index("REQUEST_CLOSE")
        if online:
            assert ev.index("PC_REMOVE") < ev.index("SESSION_END")
        assert failure_rows(caplog) == []
        assert_gone(env, pc_id, rid, session)
        await d.close()
    run(go())


@pytest.mark.parametrize("broken", ["the_pc_remove_line", "the_whole_journal"])
@pytest.mark.parametrize("online", [True, False])
def test_pc_remove_goes_through_when_the_journal_cannot_be_written(env, monkeypatch, caplog, online, broken):
    async def go():
        d, pc_id, rid, session = await pc_with_work(env, online)
        real = env.relay.journal.append

        def boom(*args, **kwargs):
            if broken == "the_whole_journal" or args[4] == "PC_REMOVE":
                raise JournalError("disk full")
            return real(*args, **kwargs)
        monkeypatch.setattr(env.relay.journal, "append", boom)
        with caplog.at_level(logging.INFO, logger="support.audit"):
            r = await env.tool("support_pc_remove", {"pc": pc_id})
        assert not r["isError"], r["text"]
        data = r["data"]
        assert set(data) == {"pc_id", "removed", "was_online", "journal", "note"}, data
        assert data["pc_id"] == pc_id and data["removed"] is True and data["was_online"] is online and data["journal"] == "missing"
        note = data["note"].lower()
        assert "removed" in note and "journal" in note, note
        assert any(w in note for w in ("missing", "not written", "not been written", "could not be written")), note
        rows = failure_rows(caplog)
        assert len(rows) == 1 and rows[0]["pc_id"] == pc_id and rows[0]["user"] == OP_ALICE, rows
        assert "PC_REMOVE" not in env.journal()
        assert_gone(env, pc_id, rid, session)
        if online:  # the tunnel was kicked
            await d.wait_for(lambda: d.closed.is_set(), 5)
            assert d.close_code == 4403
        await d.close()
    run(go())


def test_removing_an_unknown_pc_writes_nothing(env, monkeypatch, caplog):
    async def go():
        d, pc_id = await rdaemon(env)
        calls = []
        real = env.relay.journal.append

        def spy(*args, **kwargs):
            calls.append(args)
            return real(*args, **kwargs)
        monkeypatch.setattr(env.relay.journal, "append", spy)
        with caplog.at_level(logging.INFO, logger="support.audit"):
            r = await env.tool("support_pc_remove", {"pc": "pc_nope"})
        assert r["isError"] and "unknown_pc" in r["text"], r["text"]
        assert calls == [] and env.journal() == "" and failure_rows(caplog) == []
        assert env.relay.store.pc(pc_id)["state"] == "active"
        await d.close()
    run(go())
