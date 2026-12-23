# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Logon screen (hello feature `logon_screen`), relay side, end to end: a support session to a PC with nobody at it (nobody signed in, only
disconnected users, the only user behind the lock screen). The real relay, the fake daemon playing a service with the feature.

Rules under test: mode=no_prompt opens with `logon: true` and no target; mode=ask is refused `nobody_logged_in` BEFORE anything is sent to the PC
(no auto-upgrade); a daemon without the feature -> `daemon_outdated`; `session_target` moves the session (target, screen, journal TARGET_CHANGE,
viewer `screen` frame, later placement); Ctrl+Alt+Del is `{k: "sas"}` only with the feature; no hash of typed text on the logon / lock screen."""
from __future__ import annotations

import asyncio

import pytest

from conftest import OP_ALICE, OP_BOB, new_daemon, run
from fake_daemon import DEFAULT_FEATURES
from it_support import keys, ops, targets
from test_target_user_spec import FEATS, LFEATS, RDS, U, U9, U18, U21, open_for, open_ok, pc_entry, refused, sid, tdaemon, until, users_in
from test_viewer import ticket_of
from test_viewer_link_reuse import attach

LOCKED = dict(U(7, 1010, "EXAMPLE\\carol"), locked=True)  # active, behind the lock screen
CARL = {"win_session": 7, "sid": sid(1010), "login": "EXAMPLE\\carol"}


def session_of(env, pc_id):
    s = env.relay.sessions.for_pc(pc_id)
    assert s is not None
    return s


# ------------------------------------------------------------------ the open: nobody at the PC

@pytest.mark.parametrize("users", [[], [U21], [U21, U(31, 1005, "EXAMPLE\\half", "disconnected")], [LOCKED], [LOCKED, U21]])
def test_ask_with_nobody_at_the_pc_is_refused_before_anything_is_sent(env, users):
    async def go():
        for feats in (FEATS, LFEATS):  # with and without the feature: ask is never upgraded
            d, pc_id = await tdaemon(env, users, features=feats)
            text = refused(await open_for(env, pc_id), "nobody_logged_in")
            assert "nobody is logged in" in text and "no_prompt" in text
            assert [u["login"] for u in users_in(text)] == [u["login"] for u in users]
            assert d.starts == [] and env.relay.sessions.for_pc(pc_id) is None
            text = refused(await open_for(env, pc_id, mode="ask", user=U21["login"] if users else "nobody"), "nobody_logged_in")
            assert d.starts == []
            await d.close()
    run(go())


@pytest.mark.parametrize("users", [[], [U21]])
def test_no_prompt_with_nobody_at_the_pc_opens_the_logon_screen_without_a_target(env, users):
    async def go():
        d, pc_id = await tdaemon(env, users, features=LFEATS)
        data = await open_ok(env, pc_id, mode="no_prompt")
        st = d.starts[-1]
        assert st["logon"] is True and "target" not in st and st["mode"] == "no_prompt"
        assert data["screen"] == "logon" and data["consent"] == "not_required"
        j = env.journal()
        assert "SESSION_OPEN" in j and "logon_screen=1" in j
        assert "result=not_required reason=logon_screen" in j
        s = session_of(env, pc_id)
        assert s.screen == "logon"
        st_ = (await env.tool("support_session_status", {"session_id": data["session_id"]}))["data"]
        assert st_["screen"] == "logon"
        await d.close()
    run(go())


@pytest.mark.parametrize("users", [[LOCKED], [LOCKED, U21]])
def test_no_prompt_with_only_a_locked_active_user_keeps_the_target_with_logon(env, users):
    async def go():
        d, pc_id = await tdaemon(env, users, features=LFEATS)
        data = await open_ok(env, pc_id, mode="no_prompt")
        st = d.starts[-1]
        assert st["logon"] is True and st["target"] == {"sid": sid(1010), "win_session": 7}
        assert data["screen"] == "locked"
        assert session_of(env, pc_id).target["win_session"] == 7
        await d.close()
    run(go())


def test_someone_present_refusal_from_the_pc_tells_the_agent_to_use_ask_or_a_target(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)  # the relay's list is stale: nobody there, the PC says somebody is
        d.start_error = {"error": "someone_present"}
        text = refused(await open_for(env, pc_id, mode="no_prompt"), "someone_present")
        assert d.starts[-1]["logon"] is True
        assert "mode=ask" in text and "user=" in text and "users=" in text
        assert env.relay.sessions.for_pc(pc_id) is None
        assert "result=someone_present" in env.journal()
        await d.close()
    run(go())


def test_locked_rdp_user_on_an_rds_server_keeps_the_target_with_logon(env):
    async def go():
        rdp = dict(U(3, 1020, "EXAMPLE\\rdpuser"), locked=True)  # RDP session 3, locked, not the console
        d, pc_id = await tdaemon(env, [rdp, U21], features=LFEATS)
        data = await open_ok(env, pc_id, mode="no_prompt", user="EXAMPLE\\rdpuser")
        st = d.starts[-1]
        assert st["logon"] is True and st["target"] == {"sid": sid(1020), "win_session": 3}
        v = await attach(env, ticket_of(data))  # an RDP session is not the console: Ctrl+Alt+Del cannot reach it
        await v.wait(lambda: v.of("attached"))
        assert v.of("attached")[0]["features"] == []
        await d.close()
        d, pc_id = await tdaemon(env, [rdp, U21], features=LFEATS)  # the disconnected user asked for: no screen of its own, target dropped
        await open_ok(env, pc_id, mode="no_prompt", user="EXAMPLE\\bob")
        assert d.starts[-1]["logon"] is True and "target" not in d.starts[-1]
        await d.close()
    run(go())


def test_no_prompt_names_a_user_who_is_not_at_the_pc_still_opens_the_logon_screen(env):
    async def go():
        d, pc_id = await tdaemon(env, [U21], features=LFEATS)
        await open_ok(env, pc_id, mode="no_prompt", user="EXAMPLE\\bob")  # disconnected: no screen to show
        assert d.starts[-1]["logon"] is True and "target" not in d.starts[-1]
        await d.close()
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        await open_ok(env, pc_id, mode="no_prompt", user="EXAMPLE\\erin")  # not logged on at all, and nobody is: she can sign in
        assert d.starts[-1]["logon"] is True and "target" not in d.starts[-1]
        await d.close()
    run(go())


def test_the_answers_screen_is_taken_and_a_locked_user_is_the_target(env):
    async def go():
        d, pc_id = await tdaemon(env, [LOCKED], features=LFEATS)
        d.start_target = dict(CARL)
        d.start_screen = "locked"
        data = await open_ok(env, pc_id, mode="no_prompt")
        assert data["screen"] == "locked" and data["target"]["login"] == "EXAMPLE\\carol" and data["target"]["win_session"] == 7
        assert d.starts[-1]["target"] == {"sid": sid(1010), "win_session": 7} and d.starts[-1]["logon"] is True
        await d.close()
    run(go())


def test_no_prompt_with_nobody_at_the_pc_and_an_old_daemon_is_daemon_outdated(env):
    async def go():
        for users in ([], [U21], [LOCKED]):
            d, pc_id = await tdaemon(env, users, features=FEATS)
            text = refused(await open_for(env, pc_id, mode="no_prompt"), "daemon_outdated")
            assert "logon screen" in text and "update" in text
            assert d.starts == []
            await d.close()
    run(go())


def test_somebody_at_the_pc_is_the_old_flow_without_logon(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9, U21], features=LFEATS)  # alexp is active and unlocked
        data = await open_ok(env, pc_id)
        assert "logon" not in d.starts[-1] and d.starts[-1]["target"] == {"sid": sid(1001), "win_session": 9}
        assert data["screen"] == "desktop"
        await d.close()
        d, pc_id = await tdaemon(env, [U9, LOCKED], features=LFEATS)  # a locked user does not make nobody of an active one
        refused(await open_for(env, pc_id, mode="no_prompt"), "target_required")  # two active users: pick one, as before
        await open_ok(env, pc_id, mode="no_prompt", user="EXAMPLE\\aaron")
        assert "logon" not in d.starts[-1] and d.starts[-1]["target"]["win_session"] == 9
        await d.close()
    run(go())


def test_disconnected_target_while_somebody_else_is_at_the_pc_is_not_the_logon_screen(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS + [U21], features=LFEATS)
        text = refused(await open_for(env, pc_id, user="EXAMPLE\\bob"), "user_not_active")
        assert "reason=disconnected" in text and d.starts == []
        await open_ok(env, pc_id, user="EXAMPLE\\bob", mode="no_prompt")  # sent as before (the daemon decides)
        assert "logon" not in d.starts[-1] and d.starts[-1]["target"]["win_session"] == 21
        await d.close()
    run(go())


def test_list_pcs_shows_locked(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9, LOCKED], features=LFEATS)
        e = await pc_entry(env, pc_id)
        assert [(u["login"], u["locked"]) for u in e["users"]] == [("EXAMPLE\\carol", True), ("EXAMPLE\\aaron", False)]
        await d.close()
    run(go())


# ------------------------------------------------------------------ joining a session that shows the logon screen

def test_join_in_ask_mode_into_a_logon_screen_session_is_refused_no_prompt_joins(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        await open_ok(env, pc_id, mode="no_prompt")
        refused(await open_for(env, pc_id, OP_BOB, mode="ask"), "nobody_logged_in")
        assert d.joins == []
        b = await open_ok(env, pc_id, OP_BOB, mode="no_prompt")
        assert b["joined"] is True and b["screen"] == "logon" and len(d.joins) == 1
        await d.close()
    run(go())


def test_join_in_ask_mode_is_allowed_once_a_user_signed_in(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        await open_ok(env, pc_id, mode="no_prompt")
        await d.send_session_target(CARL | {"win_session": 7}, "desktop")
        await until(lambda: session_of(env, pc_id).screen == "desktop")
        b = await open_ok(env, pc_id, OP_BOB, mode="ask")
        assert b["joined"] is True and b["screen"] == "desktop"
        await d.close()
    run(go())


# ------------------------------------------------------------------ session_target

def test_session_target_moves_the_session_journals_and_tells_the_viewers(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        data = await open_ok(env, pc_id, mode="no_prompt")
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        att = v.of("attached")[0]
        assert att["screen"] == "logon" and att["login"] is None and att["features"] == ["sas"]
        await d.send_session_target({"win_session": 7, "sid": sid(1010), "login": "EXAMPLE\\carol"}, "desktop")
        await v.wait(lambda: v.of("screen"))
        assert v.of("screen")[0] == {"t": "screen", "screen": "desktop", "login": "EXAMPLE\\carol"}
        s = session_of(env, pc_id)
        assert s.screen == "desktop" and s.target == {"win_session": 7, "sid": sid(1010), "login": "EXAMPLE\\carol"}
        st = (await env.tool("support_session_status", {"session_id": data["session_id"]}))["data"]
        assert st["screen"] == "desktop" and st["target"]["login"] == "EXAMPLE\\carol"
        lines = [ln for ln in env.journal().splitlines() if "TARGET_CHANGE" in ln]
        assert len(lines) == 1 and "win_session=7" in lines[0] and f"target_sid={sid(1010)}" in lines[0] and "screen=desktop" in lines[0]
        # the same frame again changes nothing: no second journal line, no second viewer frame
        await d.send_session_target({"win_session": 7, "sid": sid(1010), "login": "EXAMPLE\\carol"}, "desktop")
        await d.send_session_target({"win_session": 7, "sid": sid(1010), "login": "EXAMPLE\\carol"}, "locked")
        await v.wait(lambda: len(v.of("screen")) == 2)
        assert v.of("screen")[1]["screen"] == "locked" and s.screen == "locked"
        assert len([ln for ln in env.journal().splitlines() if "TARGET_CHANGE" in ln]) == 2
        # a viewer attaching later sees the current screen
        data2 = await open_ok(env, pc_id, OP_BOB, mode="no_prompt")
        v2 = await attach(env, ticket_of(data2))
        await v2.wait(lambda: v2.of("attached"))
        assert v2.of("attached")[0]["screen"] == "locked" and v2.of("attached")[0]["login"] == "EXAMPLE\\carol"
        await d.close()
    run(go())


def test_the_new_target_feeds_the_placement_of_later_opens(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        data = await open_ok(env, pc_id, mode="no_prompt")
        # Carl signs in: the session now belongs to his Windows session, an open for HIM joins it ...
        await d.send_session_target({"win_session": 7, "sid": sid(1010), "login": "EXAMPLE\\carol"}, "desktop")
        await until(lambda: session_of(env, pc_id).target is not None and session_of(env, pc_id).target["win_session"] == 7)
        await d.send_win_users([U(7, 1010, "EXAMPLE\\carol", console=True)])
        await until(lambda: env.relay.registry.get(pc_id).win_users and env.relay.registry.get(pc_id).win_users[0]["login"] == "EXAMPLE\\carol")
        b = await open_ok(env, pc_id, OP_BOB, mode="no_prompt", user="EXAMPLE\\carol")
        assert b["joined"] is True and b["session_id"] == data["session_id"]
        # ... an open for somebody else is not placed in his session (one session per PC on this daemon)
        d.start_target = None
        refused(await open_for(env, pc_id, OP_BOB, mode="no_prompt", user="EXAMPLE\\other"), "busy_other_user")
        await d.close()
    run(go())


def test_session_target_without_the_feature_or_malformed_is_ignored(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=FEATS)  # no logon_screen
        data = await open_ok(env, pc_id)
        s = session_of(env, pc_id)
        before = dict(s.target)
        await d.send_session_target({"win_session": 8, "sid": sid(1002), "login": "EXAMPLE\\alice"}, "locked")
        await asyncio.sleep(0.2)
        assert s.screen == "desktop" and s.target == before and data["screen"] == "desktop"
        await d.close()
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        await open_ok(env, pc_id, mode="no_prompt")
        s = session_of(env, pc_id)
        before = dict(s.target) if s.target else None
        for bad in ({"win_session": 0, "sid": None, "login": None}, {"win_session": "x"}, {"win_session": True}, "junk", []):
            await d.send_session_target(bad, "desktop")
        await d.send_session_target(None, "bogus")
        await d.send_session_target({"win_session": 5, "sid": None, "login": None}, 7)
        await asyncio.sleep(0.2)
        assert s.screen == "logon" and (dict(s.target) if s.target else None) == before
        assert "TARGET_CHANGE" not in env.journal()
        # unknown session ids are dropped without a trace
        await d.send_session_target({"win_session": 5, "sid": None, "login": None}, "desktop", session_id="s_nope")
        await asyncio.sleep(0.1)
        assert s.screen == "logon"
        await d.close()
    run(go())


def test_session_target_without_a_target_only_changes_the_screen(env):
    async def go():
        d, pc_id = await tdaemon(env, [LOCKED], features=LFEATS)
        d.start_target = dict(CARL)
        d.start_screen = "locked"
        await open_ok(env, pc_id, mode="no_prompt")
        await d.send_session_target(None, "desktop")
        s = session_of(env, pc_id)
        await until(lambda: s.screen == "desktop")
        assert s.target == {"win_session": 7, "sid": sid(1010), "login": "EXAMPLE\\carol"}
        await d.close()
    run(go())


def test_a_session_target_that_overtakes_the_open_answer_is_applied_behind_it(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS, consent="timeout")  # the answer never comes: the session stays pending
        task = asyncio.create_task(open_for(env, pc_id, mode="no_prompt"))
        await until(lambda: len(d.starts) == 1)
        s = session_of(env, pc_id)
        assert s.state != "active"
        await d.send_session_target({"win_session": 7, "sid": sid(1010), "login": "EXAMPLE\\carol"}, "desktop", session_id=d.starts[0]["session_id"])
        await until(lambda: s.pending_target is not None)
        assert s.screen == "desktop" and s.target is None and "TARGET_CHANGE" not in env.journal()  # nothing applied before the answer
        task.cancel()
        await d.close()
    run(go())


# ------------------------------------------------------------------ Ctrl+Alt+Del

def test_ctrl_alt_del_becomes_a_sas_event_only_with_the_feature():
    assert keys.chords_to_events("ctrl+alt+del", sas=True) == [{"k": "sas"}]
    assert keys.chords_to_events(["Ctrl+Alt+Delete", "enter"], sas=True)[0] == {"k": "sas"}
    assert keys.chords_to_events("enter ctrl+alt+del", sas=True)[-1] == {"k": "sas"}
    for chord in ("ctrl+alt+del", "ctrl+alt+delete"):
        with pytest.raises(keys.KeyError_, match="unsupported"):
            keys.chords_to_events(chord)
    with pytest.raises(keys.KeyError_):
        keys.chords_to_events("ctrl+alt+shift+del", sas=True)  # not the sequence: never sent as a key combination either


def test_sanitize_events_admits_sas():
    assert ops.sanitize_events([{"k": "sas", "junk": 1}, {"k": "key", "code": "Enter", "down": True}]) == [{"k": "sas"}, {"k": "key", "code": "Enter", "down": True}]
    with pytest.raises(ops.OpError):
        ops.sanitize_events([{"k": "sas2"}])


def test_support_keys_ctrl_alt_del_reaches_the_daemon_as_sas(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        data = await open_ok(env, pc_id, mode="no_prompt", kind="ai")
        r = await env.tool("support_keys", {"session_id": data["session_id"], "keys": "ctrl+alt+del"})
        assert not r["isError"], r["text"]
        await d.wait_for(lambda: d.inputs)
        assert d.inputs == [{"k": "sas"}]
        assert "AI_KEYS | keys=ctrl+alt+del" in env.journal()
        await d.close()
    run(go())


def test_support_keys_ctrl_alt_del_without_the_feature_is_unsupported_and_nothing_is_sent(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=FEATS)
        data = await open_ok(env, pc_id, kind="ai")
        for keys_ in ("ctrl+alt+del", "ctrl+alt+delete", ["enter", "ctrl+alt+del"]):
            r = await env.tool("support_keys", {"session_id": data["session_id"], "keys": keys_})
            assert r["isError"] and "unsupported" in r["text"], r["text"]
        await asyncio.sleep(0.1)
        assert d.inputs == []
        await d.close()
    run(go())


def test_a_viewers_sas_goes_through_with_the_feature_and_is_refused_without(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        data = await open_ok(env, pc_id, mode="no_prompt")
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        await v.send({"t": "input", "ev": [{"k": "sas"}]})
        await d.wait_for(lambda: d.inputs == [{"k": "sas"}])
        await d.close()
        d, pc_id = await tdaemon(env, [U9], features=FEATS)
        data = await open_ok(env, pc_id)
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        assert v.of("attached")[0]["features"] == [] and v.of("attached")[0]["screen"] == "desktop"  # nothing to offer
        await v.send({"t": "input", "ev": [{"k": "sas"}]})
        await v.wait(lambda: v.of("error"))
        assert "unsupported" in v.of("error")[0]["reason"]
        await v.send({"t": "input", "ev": [{"k": "key", "code": "Enter", "down": True}]})
        await d.wait_for(lambda: d.inputs == [{"k": "key", "code": "Enter", "down": True}])  # the sas event never left the relay
        await d.close()
    run(go())


def test_sas_failed_from_a_daemon_without_the_feature_is_ignored(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=FEATS)
        data = await open_ok(env, pc_id)
        await d.send({"t": "error", "session_id": data["session_id"], "error": "sas_failed", "detail": "x"})
        await asyncio.sleep(0.1)
        assert session_of(env, pc_id).last_error is None and "SAS_FAILED" not in env.journal()
        await d.close()
    run(go())


def test_attached_offers_sas_only_when_the_target_is_the_console_session(env):
    async def go():
        con = dict(U(2, 1004, "EXAMPLE\\twice", console=True))
        rdp = U(9, 1001, "EXAMPLE\\aaron")  # an RDP session: the console is another one
        for user, feats in (("EXAMPLE\\twice", ["sas"]), ("EXAMPLE\\aaron", [])):
            d, pc_id = await tdaemon(env, [con, rdp], features=LFEATS)
            data = await open_ok(env, pc_id, mode="no_prompt", user=user)
            v = await attach(env, ticket_of(data))
            await v.wait(lambda: v.of("attached"))
            assert v.of("attached")[0]["features"] == feats, user
            await d.close()
        d, pc_id = await tdaemon(env, [], features=LFEATS)  # nobody pinned: the console's logon screen
        data = await open_ok(env, pc_id, mode="no_prompt")
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        assert v.of("attached")[0]["features"] == ["sas"]
        await d.close()
    run(go())


def test_sas_failed_is_journaled_shown_to_viewers_and_read_by_the_agent(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        data = await open_ok(env, pc_id, mode="no_prompt", kind="ai")
        v = await attach(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        sid_ = data["session_id"]
        st = (await env.tool("support_session_status", {"session_id": sid_}))["data"]
        assert st["last_error"] is None
        detail = "policy: SoftwareSASGeneration=0 does not allow services"
        await d.send({"t": "error", "session_id": sid_, "error": "sas_failed", "detail": detail})
        await v.wait(lambda: v.of("error"))
        assert v.of("error")[0] == {"t": "error", "reason": "sas_failed", "detail": detail}
        st = (await env.tool("support_session_status", {"session_id": sid_}))["data"]
        assert st["last_error"]["error"] == "sas_failed" and st["last_error"]["detail"] == detail and st["last_error"]["at"]
        assert f'SAS_FAILED | detail="{detail}"' in env.journal()
        r = await env.tool("support_keys", {"session_id": sid_, "keys": "ctrl+alt+del"})  # a new attempt clears the old error
        assert not r["isError"] and "support_session_status" in r["data"]["sas"]
        st = (await env.tool("support_session_status", {"session_id": sid_}))["data"]
        assert st["last_error"] is None
        # other error codes and unknown sessions are dropped; a newline in the detail cannot forge a journal line
        await d.send({"t": "error", "session_id": sid_, "error": "something_else", "detail": "x"})
        await d.send({"t": "error", "session_id": "s_nope", "error": "sas_failed", "detail": "x"})
        await d.send({"t": "error", "session_id": sid_, "error": "sas_failed", "detail": "line\nforged | line"})
        await v.wait(lambda: len(v.of("error")) == 2)
        assert "\n" not in v.of("error")[1]["detail"]
        assert env.journal().count("SAS_FAILED") == 2 and not any(ln.startswith("forged") for ln in env.journal().splitlines())  # no forged journal line
        
        await d.close()
    run(go())


# ------------------------------------------------------------------ typed text is not hashed on the logon / lock screen

def test_typed_text_has_no_hash_on_the_logon_and_lock_screen_but_keeps_it_on_a_desktop(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        data = await open_ok(env, pc_id, mode="no_prompt", kind="ai")
        sid_ = data["session_id"]
        assert not (await env.tool("support_type", {"session_id": sid_, "text": "Pa55w0rd!"}))["isError"]
        j = env.journal()
        assert "AI_TYPE | length=9" in j and "sha256" not in j.split("AI_TYPE", 1)[1].splitlines()[0] and "Pa55w0rd" not in j
        await d.send_session_target({"win_session": 7, "sid": sid(1010), "login": "EXAMPLE\\carol"}, "locked")
        await until(lambda: session_of(env, pc_id).screen == "locked")
        assert not (await env.tool("support_type", {"session_id": sid_, "text": "Pa55w0rd!"}))["isError"]
        assert all("sha256" not in ln for ln in env.journal().splitlines() if "AI_TYPE" in ln)
        await d.send_session_target({"win_session": 7, "sid": sid(1010), "login": "EXAMPLE\\carol"}, "desktop")
        await until(lambda: session_of(env, pc_id).screen == "desktop")
        assert not (await env.tool("support_type", {"session_id": sid_, "text": "hello"}))["isError"]
        last = [ln for ln in env.journal().splitlines() if "AI_TYPE" in ln][-1]
        assert "length=5 sha256=" in last
        await d.close()
    run(go())


# ------------------------------------------------------------------ setting require_consent

CONSENT_ONLY_TEXT = "only with the PC user's consent"


@pytest.mark.parametrize("users", [[], [U21], [U21, U(31, 1005, "EXAMPLE\\half", "disconnected")], [LOCKED], [LOCKED, U21]])
def test_require_consent_never_opens_the_logon_or_lock_screen(env_factory, users):
    env = env_factory(settings={"require_consent": True})

    async def go():
        for feats in (FEATS, LFEATS):  # an old program too: consent_required, not daemon_outdated (an update would not help)
            d, pc_id = await tdaemon(env, users, features=feats)
            text = refused(await open_for(env, pc_id, mode="no_prompt"), "consent_required")
            assert "mode=ask" in text
            text = refused(await open_for(env, pc_id, mode="ask"), "nobody_logged_in")
            assert CONSENT_ONLY_TEXT in text and "no_prompt" not in text  # it must not send the caller back to no_prompt
            assert [u["login"] for u in users_in(text)] == [u["login"] for u in users]
            assert d.starts == [] and env.relay.sessions.for_pc(pc_id) is None
            await d.close()
    run(go())


def test_require_consent_join_while_the_screen_is_locked(env_factory):
    env = env_factory(settings={"require_consent": True})

    async def go():
        d, pc_id = await tdaemon(env, [U9], features=LFEATS)
        await open_ok(env, pc_id, mode="ask")
        await d.send_session_target(None, "locked")
        await until(lambda: session_of(env, pc_id).screen == "locked")
        text = refused(await open_for(env, pc_id, OP_BOB, mode="ask"), "nobody_logged_in")
        assert CONSENT_ONLY_TEXT in text and "no_prompt" not in text
        refused(await open_for(env, pc_id, OP_BOB, mode="no_prompt"), "consent_required")
        assert d.joins == [] and len(session_of(env, pc_id).live_participants()) == 1
        await d.close()
    run(go())
