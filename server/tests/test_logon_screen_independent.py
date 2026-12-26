# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Independent checks of the logon-screen relay behaviour, written from the design and PROTOCOL.md ("Logon screen")."""
from __future__ import annotations

import asyncio

from conftest import OP_ALICE, OP_BOB, run
from it_support import keys, targets
from test_target_user_spec import FEATS, LFEATS, U, U9, U21, open_for, open_ok, refused, sid, tdaemon, until
from test_viewer import ticket_of
from test_viewer_link_reuse import attach

CARL = {"win_session": 7, "sid": sid(1010), "login": "EXAMPLE\\carol"}


def test_parse_win_users_accepts_locked():
    raw = [
        {"win_session": 7, "sid": sid(1010), "login": "EXAMPLE\\carol", "state": "active", "console": True, "locked": True},
        {"win_session": 9, "sid": sid(1001), "login": "EXAMPLE\\aaron", "state": "active", "console": False, "locked": "yes"},
        {"win_session": 12, "sid": sid(1002), "login": "EXAMPLE\\alice", "state": "active", "console": False},
    ]
    got = targets.parse_win_users(raw)
    assert [u["win_session"] for u in got] == [7, 9, 12]  # a junk `locked` does not drop the entry
    assert got[0].get("locked") is True
    assert not got[1].get("locked") and not got[2].get("locked")


def test_nobody_present_cases():
    a = U(1, 1, "EXAMPLE\\a")
    assert targets.nobody_present([]) and targets.nobody_present(None)
    assert targets.nobody_present([U21])
    assert targets.nobody_present([dict(a, locked=True)])
    assert targets.nobody_present([dict(a, locked=True), U21])
    assert not targets.nobody_present([a])
    assert not targets.nobody_present([dict(a, locked=True), U9])


def test_ask_nobody_logged_in_refused_nothing_sent(env):
    async def go():
        for users in ([], [U21], [dict(U(7, 1010, "EXAMPLE\\carol"), locked=True)]):
            d, pc_id = await tdaemon(env, users, features=LFEATS)
            refused(await open_for(env, pc_id, mode="ask"), "nobody_logged_in")
            assert d.starts == [] and env.relay.sessions.for_pc(pc_id) is None
            await d.close()
    run(go())


def test_no_prompt_logon_true_only_for_no_prompt_and_without_target(env):
    async def go():
        d, pc_id = await tdaemon(env, [U21], features=LFEATS)
        await open_ok(env, pc_id, mode="no_prompt", user="EXAMPLE\\bob")
        st = d.starts[-1]
        assert st["logon"] is True and "target" not in st and st["mode"] == "no_prompt"
        await d.close()
        # somebody present: the old flow carries no logon flag, in either mode
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        await open_ok(env, pc_id, mode="no_prompt")
        assert "logon" not in d.starts[-1]
        await d.close()
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        await open_ok(env, pc_id, mode="ask")
        assert "logon" not in d.starts[-1]
        await d.close()
    run(go())


def test_daemon_outdated_without_the_feature_and_nothing_sent(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=FEATS)
        refused(await open_for(env, pc_id, mode="no_prompt"), "daemon_outdated")
        assert d.starts == []
        await d.close()
    run(go())


def test_session_target_updates_state_journal_and_viewer(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        data = await open_ok(env, pc_id, mode="no_prompt")
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        await d.send_session_target(CARL, "locked")
        await v.wait(lambda: v.of("screen"))
        assert v.of("screen")[-1]["screen"] == "locked" and v.of("screen")[-1]["login"] == "EXAMPLE\\carol"
        s = env.relay.sessions.for_pc(pc_id)
        assert s.screen == "locked" and s.target["win_session"] == 7 and s.target["login"] == "EXAMPLE\\carol"
        tc = [ln for ln in env.journal().splitlines() if "TARGET_CHANGE" in ln]
        assert len(tc) == 1 and "win_session=7" in tc[0] and "screen=locked" in tc[0]
        # later placement reads the new target: the same Windows session is taken for a second session
        await d.send_session_target(CARL, "desktop")
        await until(lambda: s.screen == "desktop")
        await d.close()
    run(go())


def test_session_target_ignored_without_the_feature(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=FEATS)
        await open_ok(env, pc_id)
        before = env.relay.sessions.for_pc(pc_id).screen
        await d.send_session_target(CARL, "locked")
        await asyncio.sleep(0.2)
        assert env.relay.sessions.for_pc(pc_id).screen == before == "desktop"
        assert "TARGET_CHANGE" not in env.journal()
        await d.close()
    run(go())


def test_ctrl_alt_del_sas_and_unsupported(env):
    assert keys.chords_to_events("ctrl+alt+del", sas=True) == [{"k": "sas"}]
    assert keys.chords_to_events("ctrl+alt+delete", sas=True) == [{"k": "sas"}]
    for chord in ("ctrl+alt+del", "ctrl+alt+delete"):
        try:
            keys.chords_to_events(chord)
        except keys.KeyError_ as e:
            assert "unsupported" in str(e)
        else:
            raise AssertionError("no error without the feature")

    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        data = await open_ok(env, pc_id, mode="no_prompt", kind="ai")
        r = await env.tool("support_keys", {"session_id": data["session_id"], "keys": "ctrl+alt+del"})
        assert not r["isError"], r["text"]
        await d.wait_for(lambda: d.inputs == [{"k": "sas"}])
        await d.close()
        d, pc_id = await tdaemon(env, [U9], features=FEATS)
        data = await open_ok(env, pc_id, kind="ai")
        r = await env.tool("support_keys", {"session_id": data["session_id"], "keys": "ctrl+alt+del"})
        assert r["isError"] and "unsupported" in r["text"]
        await asyncio.sleep(0.1)
        assert d.inputs == []
        await d.close()
    run(go())


def test_ai_type_writes_the_length_only(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        data = await open_ok(env, pc_id, mode="no_prompt", kind="ai")
        sid_ = data["session_id"]
        assert not (await env.tool("support_type", {"session_id": sid_, "text": "Secr3t!"}))["isError"]
        line = [ln for ln in env.journal().splitlines() if "AI_TYPE" in ln][-1]
        assert line.split(" | ", 4)[4] == "length=7" and "Secr3t" not in env.journal()
        await d.send_session_target(CARL, "desktop")
        await until(lambda: env.relay.sessions.for_pc(pc_id).screen == "desktop")
        assert not (await env.tool("support_type", {"session_id": sid_, "text": "hello"}))["isError"]
        line = [ln for ln in env.journal().splitlines() if "AI_TYPE" in ln][-1]
        assert line.split(" | ", 4)[4] == "length=5" and "hello" not in env.journal()
        await d.close()
    run(go())
