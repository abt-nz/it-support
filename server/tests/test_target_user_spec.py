# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Target user on a multi-user PC (RDS), relay side, end to end: the real relay on uvicorn, the fake daemon playing a service that lists the
Windows sessions (`win_users`). Written from the spec: support_session_open gains request_id / user / win_session, the relay resolves it
against the daemon's list, refuses with target_required / target_ambiguous / user_not_active / busy_other_user / daemon_outdated, pins the
session to ONE Windows session and sends it to the daemon as session_start.target / session_join.target."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

import conftest
from conftest import OP_ALICE, OP_BOB, new_daemon, run
from fake_daemon import DEFAULT_FEATURES
from it_support import targets
from test_quick import launch as quick_launch, qenv  # noqa: F401  (qenv is a fixture)
from test_viewer_link_reuse import attach, ended_link, first_open, starts
from test_viewer import ticket_of

FEATS = DEFAULT_FEATURES + ["target_user"]
LFEATS = DEFAULT_FEATURES + ["target_user", "logon_screen"]  # a program that can show the Windows logon screen
REQ_FEATS = DEFAULT_FEATURES + ["support_requests", "target_user"]
ALICE = "Алиса Админова"
PREFIX = "Tool Access Error: "


def sid(n, prefix="S-1-5-21-1-1-1-"):
    return f"{prefix}{n}"


def U(win, n, login, state="active", console=False, prefix="S-1-5-21-1-1-1-"):
    return {"win_session": win, "sid": sid(n, prefix), "login": login, "state": state, "console": console}


U9 = U(9, 1001, "EXAMPLE\\aaron")
U18 = U(18, 1002, "EXAMPLE\\alice")
U21 = U(21, 1003, "EXAMPLE\\bob", "disconnected")
U2 = U(2, 1004, "EXAMPLE\\twice", console=True)
U30 = U(30, 1004, "EXAMPLE\\twice")
U31 = U(31, 1005, "EXAMPLE\\half", "disconnected")
U32 = U(32, 1005, "EXAMPLE\\half")
U50 = U(50, 1002, "OTHER\\alice", prefix="S-1-5-21-9-9-9-")
RDS = [U9, U18]


@pytest.fixture(autouse=True)
def more_members():
    yield


async def until(pred, timeout=30.0):
    # long on purpose: a stalled runner must not fail a test
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        if asyncio.get_running_loop().time() > end:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.03)


async def tdaemon(env, users, *, features=None, **kw):
    """A connected fake daemon of the installed service that lists the Windows sessions `users`."""
    d, pc_id = await new_daemon(env, features=features or FEATS, win_users=users, **kw)
    await d.connect()
    return d, pc_id


async def pc_entry(env, pc_id):
    r = await env.tool("support_list_pcs", {})
    assert not r["isError"], r["text"]
    return next(p for p in r["data"]["pcs"] if p["pc_id"] == pc_id)


async def open_for(env, pc_id, op=OP_ALICE, **extra):
    return await env.tool("support_session_open", {"pc": pc_id, "purpose": "rds target test", "kind": "manual", **extra}, user=op)


async def open_ok(env, pc_id, op=OP_ALICE, **extra):
    r = await open_for(env, pc_id, op, **extra)
    assert not r["isError"], r["text"]
    return r["data"]


def refused(r, code):
    """The tool answered an error `code: message`; returns the message."""
    assert r["isError"], r
    text = r["text"]
    if text.startswith(PREFIX):
        text = text[len(PREFIX):]
    assert text.startswith(code + ":"), text
    return text


def users_in(text):
    """The users=[...] list the refusal ends with."""
    assert "users=" in text, text
    return json.loads(text.rsplit("users=", 1)[1])


def logins(lst):
    return sorted(u["login"] for u in lst)


# ------------------------------------------------------------------ support_list_pcs: users / session_user

def test_list_pcs_shows_the_users_the_daemon_reported_and_replaces_them_on_a_frame(env):
    async def go():
        d, pc_id = await tdaemon(env, [U18, U9, U21])
        e = await pc_entry(env, pc_id)
        assert e["users"] == targets.public([U9, U18, U21])  # sorted by win_session
        assert set(e["users"][0]) >= {"login", "sid", "state", "console", "win_session"}
        assert e["session_user"] is None
        await d.send_win_users([U18])
        for _ in range(100):
            if (await pc_entry(env, pc_id))["users"] == targets.public([U18]):
                break
            await asyncio.sleep(0.05)
        assert (await pc_entry(env, pc_id))["users"] == targets.public([U18])
        await d.send_win_users([])
        for _ in range(100):
            if (await pc_entry(env, pc_id))["users"] == []:
                break
            await asyncio.sleep(0.05)
        assert (await pc_entry(env, pc_id))["users"] == []
        await d.close()
    run(go())


def test_list_pcs_users_is_null_for_an_old_daemon_and_for_an_offline_pc(env):
    async def go():
        old, old_id = await new_daemon(env, win_users=[U9, U18])  # no target_user: the fake sends no win_users
        await old.connect()
        assert (await pc_entry(env, old_id))["users"] is None
        # a win_users frame from a tunnel without the feature is ignored
        await old.send({"t": "win_users", "users": [U9]})
        await asyncio.sleep(0.2)
        assert (await pc_entry(env, old_id))["users"] is None
        new, new_id = await tdaemon(env, RDS)
        assert (await pc_entry(env, new_id))["users"] is not None
        await new.close()
        for _ in range(100):
            e = await pc_entry(env, new_id)
            if not e["online"]:
                break
            await asyncio.sleep(0.05)
        assert e["online"] is False and e["users"] is None and e["session_user"] is None
        await old.close()
    run(go())


def test_hello_win_users_are_validated(env):
    async def go():
        junk = [dict(U9, win_session=0), dict(U9, sid="nope", win_session=4), dict(U9, state="connected", win_session=5), "str",
                dict(U9, console="no", win_session=6), dict(U9, login="x" * 300, win_session=7),
                dict(U18, login="EXAMPLE\\a\x1b[31mm")]
        d, pc_id = await tdaemon(env, junk + [U9])
        users = (await pc_entry(env, pc_id))["users"]
        assert [u["win_session"] for u in users] == [9, 18]
        assert "\x1b" not in users[1]["login"] and "\nEXAMPLE\\a" in users[1]["login"]
        assert users[1]["login"].startswith("<untrusted:support id=")  # not the shape of a name
        await d.close()
    run(go())


def test_win_users_frame_cap_and_garbage(env):
    async def go():
        d, pc_id = await tdaemon(env, [])
        await d.send_win_users([U(i, 100000 + i, f"EXAMPLE\\u{i}") for i in range(300, 0, -1)])
        for _ in range(100):
            if len((await pc_entry(env, pc_id))["users"]) == 200:
                break
            await asyncio.sleep(0.05)
        users = (await pc_entry(env, pc_id))["users"]
        assert len(users) == 200 and users[0]["win_session"] == 1
        await d.send({"t": "win_users", "users": "garbage"})
        for _ in range(100):
            if (await pc_entry(env, pc_id))["users"] == []:
                break
            await asyncio.sleep(0.05)
        assert (await pc_entry(env, pc_id))["users"] == []
        await d.close()
    run(go())


def test_session_user_shows_the_running_sessions_target(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        data = await open_ok(env, pc_id, user="EXAMPLE\\alice")
        e = await pc_entry(env, pc_id)
        assert e["active_session"] == data["session_id"]
        assert e["session_user"]["sid"] == sid(1002) and e["session_user"]["win_session"] == 18 and e["session_user"]["login"] == "EXAMPLE\\alice"
        await d.close()
    run(go())


# ------------------------------------------------------------------ no target

def test_two_active_users_and_no_target_is_target_required_with_the_users_and_nothing_sent(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        r = await open_for(env, pc_id)
        text = refused(r, "target_required")
        assert logins(users_in(text)) == ["EXAMPLE\\aaron", "EXAMPLE\\alice"]
        assert users_in(text) == targets.public(RDS)
        assert d.starts == []
        assert "EXAMPLE\\\\alice" in text  # the list is JSON: backslashes are escaped
        assert (await pc_entry(env, pc_id))["active_session"] is None
        await d.close()
    run(go())


def test_target_required_also_for_no_prompt_mode(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        refused(await open_for(env, pc_id, mode="no_prompt"), "target_required")
        assert d.starts == []
        await d.close()
    run(go())


def test_one_active_plus_a_disconnected_user_and_no_target_pins_the_active_one(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9, U21])
        data = await open_ok(env, pc_id)
        assert d.starts[-1]["target"] == {"sid": sid(1001), "win_session": 9}
        assert data["target"]["win_session"] == 9 and data["target"]["sid"] == sid(1001)
        await d.close()
    run(go())


def test_single_active_user_is_the_implicit_target(env):
    async def go():
        d, pc_id = await tdaemon(env, [U18])
        data = await open_ok(env, pc_id)
        assert d.starts[-1]["target"] == {"sid": sid(1002), "win_session": 18}
        st = (await env.tool("support_session_status", {"session_id": data["session_id"]}))["data"]
        assert st["target"]["win_session"] == 18 and st["target"]["sid"] == sid(1002)
        await d.close()
    run(go())


def test_empty_users_and_no_prompt_sends_no_target_key(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        data = await open_ok(env, pc_id, mode="no_prompt")
        assert "target" not in d.starts[-1] and d.starts[-1]["logon"] is True
        # the daemon says where the helper really runs (the login screen: nobody there); the relay shows it
        assert data["target"]["win_session"] == 1 and data["target"]["sid"] is None
        await d.close()
    run(go())


def test_empty_users_in_ask_mode_is_refused_before_anything_is_sent(env):
    async def go():
        for feats in (FEATS, LFEATS):
            d, pc_id = await tdaemon(env, [], features=feats)
            text = refused(await open_for(env, pc_id), "nobody_logged_in")  # nobody could answer the prompt
            assert "logged in" in text and users_in(text) == []
            assert d.starts == []
            await d.close()
    run(go())


def test_one_sid_with_two_active_sessions_and_no_target_gets_no_implicit_target(env):
    async def go():
        d, pc_id = await tdaemon(env, [U2, U30, U21])
        await open_ok(env, pc_id)
        assert "target" not in d.starts[-1]
        await d.close()
    run(go())


def test_only_disconnected_users_and_no_target_opens_the_logon_screen_not_a_dead_session(env):
    async def go():
        d, pc_id = await tdaemon(env, [U21, U31], features=LFEATS)  # nobody at the PC: a disconnected Windows session has no screen
        data = await open_ok(env, pc_id, mode="no_prompt")
        assert "target" not in d.starts[-1] and d.starts[-1]["logon"] is True and data["screen"] == "logon"
        await d.close()
    run(go())


def test_only_disconnected_users_without_logon_screen_is_daemon_outdated(env):
    async def go():
        d, pc_id = await tdaemon(env, [U21, U31])
        text = refused(await open_for(env, pc_id, mode="no_prompt"), "daemon_outdated")
        assert "logon screen" in text and "must be updated" in text
        assert d.starts == []
        await d.close()
    run(go())


def test_a_fresh_win_users_frame_changes_the_decision(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9])
        await d.send_win_users(RDS)
        for _ in range(100):
            if len((await pc_entry(env, pc_id))["users"]) == 2:
                break
            await asyncio.sleep(0.05)
        refused(await open_for(env, pc_id), "target_required")
        assert d.starts == []
        await d.close()
    run(go())


# ------------------------------------------------------------------ explicit user

@pytest.mark.parametrize("arg", [{"user": "EXAMPLE\\alice"}, {"user": "example\\ALICE"}, {"user": sid(1002)}, {"user": "s-1-5-21-1-1-1-1002"}])
def test_open_with_a_user_resolves_to_its_sid_and_windows_session(env, arg):
    async def go():
        users = RDS + [U21]
        d, pc_id = await tdaemon(env, users)
        r = await open_for(env, pc_id, **arg)
        assert not r["isError"], r["text"]
        assert d.starts[-1]["target"] == {"sid": sid(1002), "win_session": 18}
        line = next(ln for ln in env.journal().splitlines() if "SESSION_OPEN" in ln)
        assert f"target_sid={sid(1002)}" in line and "win_session=18" in line and "target_login=" in line and "alice" in line
        assert r["data"]["target"]["win_session"] == 18
        await d.close()
    run(go())


def test_open_with_a_unique_bare_login(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        await open_ok(env, pc_id, user="alice")
        assert d.starts[-1]["target"] == {"sid": sid(1002), "win_session": 18}
        assert f"target_sid={sid(1002)}" in env.journal()
        await d.close()
    run(go())


def test_win_session_alone_is_enough(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        await open_ok(env, pc_id, win_session=9)
        assert d.starts[-1]["target"] == {"sid": sid(1001), "win_session": 9}
        await d.close()
    run(go())


def test_a_bare_login_matching_two_sids_is_ambiguous(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS + [U50])
        text = refused(await open_for(env, pc_id, user="alice"), "target_ambiguous")
        assert "win_session" in text and logins(users_in(text)) == ["EXAMPLE\\aaron", "EXAMPLE\\alice", "OTHER\\alice"]
        assert d.starts == []
        # the full login is not ambiguous, and a differently-cased one still matches
        await open_ok(env, pc_id, user="OTHER\\ALICE")
        assert d.starts[-1]["target"] == {"sid": "S-1-5-21-9-9-9-1002", "win_session": 50}
        await d.close()
    run(go())


def test_one_user_with_two_active_sessions_is_ambiguous_until_a_win_session_is_given(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9, U2, U30])
        for arg in ({"user": "EXAMPLE\\twice"}, {"user": sid(1004)}):
            text = refused(await open_for(env, pc_id, **arg), "target_ambiguous")
            assert "win_session" in text and len(users_in(text)) == 3
        assert d.starts == []
        await open_ok(env, pc_id, user=sid(1004), win_session=30)
        assert d.starts[-1]["target"] == {"sid": sid(1004), "win_session": 30}
        await d.close()
    run(go())


def test_user_by_login_plus_win_session_breaks_the_tie(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9, U2, U30])
        await open_ok(env, pc_id, user="EXAMPLE\\twice", win_session=2)
        assert d.starts[-1]["target"] == {"sid": sid(1004), "win_session": 2}
        await d.close()
    run(go())


def test_a_win_session_that_is_gone_falls_back_to_the_users_sid(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        await open_ok(env, pc_id, user=sid(1001), win_session=18)  # 18 is alice's now: fall back to aaron by SID
        assert d.starts[-1]["target"] == {"sid": sid(1001), "win_session": 9}
        await d.close()
    run(go())


def test_disconnected_user_ask_is_refused_before_anything_is_sent(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS + [U21])
        text = refused(await open_for(env, pc_id, user="EXAMPLE\\bob"), "user_not_active")
        assert "reason=disconnected" in text and "no screen" in text and "no_prompt" not in text
        assert len(users_in(text)) == 3
        assert d.starts == []
        refused(await open_for(env, pc_id, user="EXAMPLE\\bob", mode="ask"), "user_not_active")
        assert d.starts == []
        await d.close()
    run(go())


def test_disconnected_user_no_prompt_is_sent_with_the_target(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS + [U21])
        r = await open_for(env, pc_id, user="EXAMPLE\\bob", mode="no_prompt")
        assert not r["isError"], r["text"]
        assert d.starts[-1]["target"] == {"sid": sid(1003), "win_session": 21} and d.starts[-1]["mode"] == "no_prompt"
        await d.close()
    run(go())


def test_user_who_is_not_logged_on_is_refused_and_nothing_is_sent(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        for arg in ({"user": "EXAMPLE\\nobody"}, {"user": "nobody"}, {"user": sid(9999)}, {"win_session": 99}):
            for mode in ("ask", "no_prompt"):
                text = refused(await open_for(env, pc_id, mode=mode, **arg), "user_not_active")
                assert "reason=not_logged_on" in text and logins(users_in(text)) == ["EXAMPLE\\aaron", "EXAMPLE\\alice"]
        assert d.starts == []
        await d.close()
    run(go())


def test_target_on_an_offline_pc_is_pc_offline(env):
    async def go():
        d, pc_id = await new_daemon(env, features=FEATS)  # never connected
        refused(await open_for(env, pc_id, user="EXAMPLE\\alice"), "pc_offline")
        await d.close()
    run(go())


# ------------------------------------------------------------------ request_id

async def req_daemon(env, users, **kw):
    d, pc_id = await new_daemon(env, features=REQ_FEATS, win_users=users, **kw)
    await d.connect()
    await until(lambda: env.relay.requests.tunnel(pc_id) is not None)
    return d, pc_id


def test_request_id_targets_the_windows_user_who_wrote_it(env):
    async def go():
        d, pc_id = await req_daemon(env, RDS)
        # the live case: EXAMPLE\alice (win 18) wrote, EXAMPLE\aaron (win 9) is the other user on the box
        a = await d.request_msg(sid(1002), "my printer is broken", login="EXAMPLE\\alice", full_name="Am")
        data = await open_ok(env, pc_id, request_id=a["request_id"])
        assert d.starts[-1]["target"] == {"sid": sid(1002), "win_session": 18}
        assert data["target"]["win_session"] == 18 and data["target"]["sid"] == sid(1002)
        assert f"target_sid={sid(1002)}" in env.journal()
        await d.close()
    run(go())


def test_require_consent_applies_to_a_request_id_open_too(env_factory):
    env = env_factory(settings={"require_consent": True})

    async def go():
        d, pc_id = await req_daemon(env, RDS)
        a = await d.request_msg(sid(1002), "my printer is broken", login="EXAMPLE\\alice", full_name="Am")
        refused(await open_for(env, pc_id, request_id=a["request_id"], mode="no_prompt"), "consent_required")
        assert d.starts == []
        await open_ok(env, pc_id, request_id=a["request_id"], mode="ask")
        assert len(d.starts) == 1 and d.starts[-1]["mode"] == "ask"
        assert d.starts[-1]["target"] == {"sid": sid(1002), "win_session": 18}
        await d.close()
    run(go())


def test_request_of_a_closed_request_is_still_accepted(env):
    async def go():
        d, pc_id = await req_daemon(env, RDS)
        a = await d.request_msg(sid(1001), "hi", login="EXAMPLE\\aaron", full_name="X")
        r = await env.tool("support_request_close", {"request_id": a["request_id"], "reason": "done"})
        assert not r["isError"], r["text"]
        await open_ok(env, pc_id, request_id=a["request_id"])
        assert d.starts[-1]["target"] == {"sid": sid(1001), "win_session": 9}
        await d.close()
    run(go())


def test_request_of_a_user_who_is_gone_or_disconnected_names_the_request(env):
    async def go():
        d, pc_id = await req_daemon(env, RDS + [U21])
        a = await d.request_msg(sid(1003), "hi", login="EXAMPLE\\bob", full_name="Bob")
        text = refused(await open_for(env, pc_id, request_id=a["request_id"]), "user_not_active")
        assert "reason=disconnected" in text and f"(request {a['request_id']})" in text and "EXAMPLE\\bob" in text
        b = await d.request_msg(sid(1777), "hi", login="EXAMPLE\\ghost", full_name="G")
        text = refused(await open_for(env, pc_id, request_id=b["request_id"]), "user_not_active")
        assert "reason=not_logged_on" in text
        assert d.starts == []
        await d.close()
    run(go())


def test_request_of_another_pc_is_request_other_pc(env):
    async def go():
        d1, pc1 = await req_daemon(env, RDS, hostname="PC-ONE", hostname_hello="PC-ONE")
        d2, pc2 = await req_daemon(env, RDS, hostname="PC-TWO", hostname_hello="PC-TWO")
        a = await d2.request_msg(sid(1002), "hi", login="EXAMPLE\\alice", full_name="Am")
        text = refused(await open_for(env, pc1, request_id=a["request_id"]), "request_other_pc")
        assert a["request_id"] in text
        assert d1.starts == [] and d2.starts == []
        await d1.close()
        await d2.close()
    run(go())


def test_unknown_request_id_is_unknown_request(env):
    async def go():
        d, pc_id = await req_daemon(env, RDS)
        refused(await open_for(env, pc_id, request_id="rq_doesnotexist"), "unknown_request")
        assert d.starts == []
        await d.close()
    run(go())


def test_request_id_and_user_together_are_invalid_target(env):
    async def go():
        d, pc_id = await req_daemon(env, RDS)
        a = await d.request_msg(sid(1002), "hi", login="EXAMPLE\\alice", full_name="Am")
        refused(await open_for(env, pc_id, request_id=a["request_id"], user="EXAMPLE\\alice"), "invalid_target")
        assert d.starts == []
        await d.close()
    run(go())


@pytest.mark.parametrize("bad,reason", [(0, "must be >= 1"), (-1, "must be >= 1"), ("abc", "must be of type integer"),
                                        (1.5, "must be of type integer"), (True, "must be of type integer")])
def test_bad_win_session_is_invalid_arguments(env, bad, reason):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        r = await open_for(env, pc_id, win_session=bad)
        assert r["isError"]
        assert f"invalid_arguments: win_session: {reason}" in r["text"], r["text"]
        assert "invalid_target" not in r["text"], r["text"]
        assert d.starts == []
        await d.close()
    run(go())


@pytest.mark.parametrize("bad", [0xFFFFFFFF, 2 ** 40])
def test_win_session_the_schema_allows_but_the_target_rules_reject_is_invalid_target(env, bad):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        r = await open_for(env, pc_id, win_session=bad)
        assert r["isError"]
        assert "invalid_target" in r["text"], r["text"]
        assert d.starts == []
        await d.close()
    run(go())


def test_null_win_session_reads_as_absent(env):
    """null for an optional property is dropped by the argument check: same outcome as a call without win_session."""
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        r = await open_for(env, pc_id, win_session=None)
        r2 = await open_for(env, pc_id)
        assert r["isError"] == r2["isError"] and r["text"] == r2["text"], (r, r2)
        assert "invalid_target" not in r["text"] and "invalid_arguments" not in r["text"], r["text"]
        await d.close()
    run(go())


@pytest.mark.parametrize("bad", ["", "a" * 257, "bad\x00name", "bad\nname"])
def test_bad_user_is_invalid_target(env, bad):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        r = await open_for(env, pc_id, user=bad)
        assert r["isError"]
        assert "invalid_target" in r["text"] or "invalid" in r["text"].lower(), r["text"]
        assert d.starts == []
        await d.close()
    run(go())


def test_target_on_a_quick_pc_is_invalid_target(qenv):  # noqa: F811
    async def go():
        d, pc_id, _ = await quick_launch(qenv)
        for arg in ({"user": "EXAMPLE\\alice"}, {"win_session": 3}, {"user": sid(1002)}):
            text = refused(await open_for(qenv, pc_id, **arg), "invalid_target")
            assert "quick" in text
        await d.close()
    run(go())


# ------------------------------------------------------------------ an old daemon (no target_user)

def test_old_daemon_and_a_target_is_daemon_outdated_and_the_pc_is_never_asked(env):
    async def go():
        d, pc_id = await new_daemon(env, features=DEFAULT_FEATURES + ["support_requests"], version="261101-old")
        await d.connect()
        await until(lambda: env.relay.requests.tunnel(pc_id) is not None)
        a = await d.request_msg(sid(1002), "hi", login="EXAMPLE\\alice", full_name="Am")
        for arg in ({"user": "EXAMPLE\\alice"}, {"user": sid(1002)}, {"win_session": 18}, {"request_id": a["request_id"]}):
            text = refused(await open_for(env, pc_id, **arg), "daemon_outdated")
            assert "261101-old" in text and "users=" not in text
        assert d.starts == []
        await d.close()
    run(go())


def test_old_daemon_without_a_target_works_as_before(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        data = await open_ok(env, pc_id)
        assert "target" not in d.starts[-1]
        assert data.get("target") is None
        assert (await pc_entry(env, pc_id))["users"] is None
        await d.close()
    run(go())


def test_old_daemon_that_sends_win_users_anyway_gets_no_target_decision(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        await d.send({"t": "win_users", "users": RDS})
        await asyncio.sleep(0.2)
        await open_ok(env, pc_id)  # two active users in an ignored frame: no target_required
        assert "target" not in d.starts[-1]
        await d.close()
    run(go())


# ------------------------------------------------------------------ one session per PC: join / busy_other_user

def test_same_user_joins_and_session_join_carries_the_target(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        a = await open_ok(env, pc_id, user="EXAMPLE\\alice")
        b = await open_ok(env, pc_id, OP_BOB, user="EXAMPLE\\alice")
        assert a["joined"] is False and b["joined"] is True and b["session_id"] == a["session_id"]
        assert len(d.starts) == 1 and len(d.joins) == 1
        assert d.joins[0]["target"] == {"sid": sid(1002), "win_session": 18}
        await d.close()
    run(go())


@pytest.mark.parametrize("arg", [{"user": "alice"}, {"user": sid(1002)}, {"win_session": 18}])
def test_other_spellings_of_the_same_user_also_join(env, arg):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        await open_ok(env, pc_id, user="EXAMPLE\\alice")
        b = await open_ok(env, pc_id, OP_BOB, **arg)
        assert b["joined"] is True
        await d.close()
    run(go())


def test_a_request_of_the_running_user_joins(env):
    async def go():
        d, pc_id = await req_daemon(env, RDS)
        await open_ok(env, pc_id, user="EXAMPLE\\alice")
        a = await d.request_msg(sid(1002), "hi", login="EXAMPLE\\alice", full_name="Am")
        b = await open_ok(env, pc_id, OP_BOB, request_id=a["request_id"])
        assert b["joined"] is True
        await d.close()
    run(go())


def test_another_user_is_busy_other_user_naming_who_and_which_operators(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        a = await open_ok(env, pc_id, user="EXAMPLE\\alice")
        for arg in ({"user": "EXAMPLE\\aaron"}, {"user": sid(1001)}, {"win_session": 9}):
            text = refused(await open_for(env, pc_id, OP_BOB, **arg), "busy_other_user")
            assert "EXAMPLE\\alice" in text and "Windows session 18" in text and ALICE in text
            assert users_in(text) == targets.public(RDS)
        assert len(d.starts) == 1 and d.joins == []
        st = (await env.tool("support_session_status", {"session_id": a["session_id"]}))["data"]
        assert st["operators"] == [ALICE] and st["slots_free"] == 2
        await d.close()
    run(go())


def test_another_user_by_request_id_is_busy_other_user(env):
    async def go():
        d, pc_id = await req_daemon(env, RDS)
        await open_ok(env, pc_id, user="EXAMPLE\\alice")
        a = await d.request_msg(sid(1001), "hi", login="EXAMPLE\\aaron", full_name="Al")
        refused(await open_for(env, pc_id, OP_BOB, request_id=a["request_id"]), "busy_other_user")
        await d.close()
    run(go())


def test_a_request_of_the_running_user_joins_although_its_login_differs(env):
    # the SID is authoritative: the request says another login (a renamed account), the SID is the same
    async def go():
        d, pc_id = await req_daemon(env, RDS)
        await open_ok(env, pc_id, user="EXAMPLE\\alice")
        a = await d.request_msg(sid(1002), "hi", login="EXAMPLE\\renamed", full_name="Am")
        b = await open_ok(env, pc_id, OP_BOB, request_id=a["request_id"])
        assert b["joined"] is True
        assert d.joins[0]["target"] == {"sid": sid(1002), "win_session": 18}
        await d.close()
    run(go())


def test_a_request_of_the_running_user_joins_when_the_running_login_is_unknown(env):
    async def go():
        d, pc_id = await req_daemon(env, RDS)
        d.start_target = {"win_session": 18, "sid": sid(1002), "login": None}  # the daemon reports no login for the pinned session
        await open_ok(env, pc_id, user="EXAMPLE\\alice")
        a = await d.request_msg(sid(1002), "hi", login="EXAMPLE\\alice", full_name="Am")
        b = await open_ok(env, pc_id, OP_BOB, request_id=a["request_id"])
        assert b["joined"] is True
        await d.close()
    run(go())


def test_a_request_of_another_sid_with_the_running_login_is_busy_other_user(env):
    async def go():
        d, pc_id = await req_daemon(env, RDS)
        await open_ok(env, pc_id, user="EXAMPLE\\alice")
        a = await d.request_msg(sid(1001), "hi", login="EXAMPLE\\alice", full_name="Al")  # same login text, another SID
        refused(await open_for(env, pc_id, OP_BOB, request_id=a["request_id"]), "busy_other_user")
        assert d.joins == []
        await d.close()
    run(go())


def test_join_in_ask_mode_into_a_session_of_a_disconnected_user_is_refused(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        a = await open_ok(env, pc_id, user="EXAMPLE\\alice")
        await d.send_win_users([U9, dict(U18, state="disconnected")])
        await until(lambda: env.relay.registry.get(pc_id).win_users[1]["state"] == "disconnected")
        for extra in ({"user": "EXAMPLE\\alice"}, {}):  # with the same target, and without a target
            text = refused(await open_for(env, pc_id, OP_BOB, mode="ask", **extra), "user_not_active")
            assert "reason=disconnected" in text and "no screen" in text and "no_prompt" not in text
            assert users_in(text) == targets.public([U9, dict(U18, state="disconnected")])
        assert d.joins == []  # nobody on the PC was asked
        st = (await env.tool("support_session_status", {"session_id": a["session_id"]}))["data"]
        assert st["operators"] == [ALICE] and st["slots_free"] == 2  # no place was taken
        # no_prompt needs nobody on the PC: the join goes through
        b = await open_ok(env, pc_id, OP_BOB, mode="no_prompt", user="EXAMPLE\\alice")
        assert b["joined"] is True and len(d.joins) == 1
        await d.close()
    run(go())


def test_join_in_ask_mode_is_allowed_while_the_pinned_user_is_active_even_if_another_is_disconnected(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS + [U21])
        await open_ok(env, pc_id, user="EXAMPLE\\alice")
        b = await open_ok(env, pc_id, OP_BOB, mode="ask", user="EXAMPLE\\alice")
        assert b["joined"] is True
        await d.close()
    run(go())


def test_daemon_target_required_on_an_untargeted_start_is_a_target_refusal_with_the_users(env):
    # the daemon itself saw several active users (the relay's list was stale)
    async def go():
        d, pc_id = await tdaemon(env, [U9])
        d.start_error = {"error": "target_required"}
        text = refused(await open_for(env, pc_id), "target_required")
        assert users_in(text) == targets.public([U9])
        assert env.relay.sessions.for_pc(pc_id) is None
        await d.close()
    run(go())


def test_without_a_target_a_running_session_is_joined_even_on_a_multi_user_pc(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        a = await open_ok(env, pc_id, user="EXAMPLE\\alice")
        b = await open_ok(env, pc_id, OP_BOB)  # no target_required: there is a session to join
        assert b["joined"] is True and b["session_id"] == a["session_id"]
        assert d.joins[0]["target"] == {"sid": sid(1002), "win_session": 18}
        await d.close()
    run(go())


def test_busy_other_user_is_checked_before_target_resolution(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        await open_ok(env, pc_id, user="EXAMPLE\\alice")
        # a user who is not even logged on: still the running-session answer, nothing else is asked of the PC
        refused(await open_for(env, pc_id, OP_BOB, user="EXAMPLE\\nobody"), "busy_other_user")
        await d.close()
    run(go())


def test_pending_consent_for_one_user_and_an_open_for_another_is_busy_other_user(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS, consent="timeout")  # the PC never answers: the session stays pending_consent
        first = asyncio.create_task(open_for(env, pc_id, user="EXAMPLE\\alice"))
        await until(lambda: len(d.starts) == 1)
        sess = env.relay.sessions.for_pc(pc_id)
        assert sess is not None and sess.state != "active"
        text = refused(await open_for(env, pc_id, OP_BOB, user="EXAMPLE\\aaron"), "busy_other_user")
        assert "EXAMPLE\\alice" in text
        assert len(d.starts) == 1 and d.joins == []
        await first
        await d.close()
    run(go())


def test_untargeted_running_session_and_an_open_with_a_target_is_busy_other_user(env):
    async def go():
        d, pc_id = await tdaemon(env, [], features=LFEATS)
        d.start_target = None  # the daemon's answer carries no target: the relay's session has none either
        await open_ok(env, pc_id, mode="no_prompt")
        text = refused(await open_for(env, pc_id, OP_BOB, user="EXAMPLE\\alice"), "busy_other_user")
        assert "nobody" in text
        assert len(d.starts) == 1 and d.joins == []
        await d.close()
    run(go())


def test_daemon_refuses_the_join_with_busy_other_user(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        a = await open_ok(env, pc_id, user="EXAMPLE\\alice")
        d.join_consent = "busy_other_user"
        text = refused(await open_for(env, pc_id, OP_BOB, user="EXAMPLE\\alice"), "busy_other_user")
        assert len(d.joins) == 1
        st = (await env.tool("support_session_status", {"session_id": a["session_id"]}))["data"]
        assert st["operators"] == [ALICE] and st["slots_free"] == 2  # the place is freed
        d.join_consent = "grant"
        b = await open_ok(env, pc_id, OP_BOB, user="EXAMPLE\\alice")
        assert b["joined"] is True
        await d.close()
    run(go())


# ------------------------------------------------------------------ the daemon's answer wins

def test_daemon_refusal_user_not_active_with_a_stale_list(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        d.start_error = {"error": "user_not_active", "reason": "disconnected"}
        text = refused(await open_for(env, pc_id, user="EXAMPLE\\alice"), "user_not_active")
        assert "reason=disconnected" in text and users_in(text) == targets.public(RDS)
        assert env.relay.sessions.for_pc(pc_id) is None
        assert (await pc_entry(env, pc_id))["active_session"] is None
        assert any("CONSENT" in ln and "result=user_not_active" in ln for ln in env.journal().splitlines())
        # nothing is stuck: the next open works
        await open_ok(env, pc_id, user="EXAMPLE\\alice")
        await d.close()
    run(go())


def test_daemon_refusal_not_logged_on_and_ambiguous(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        d.start_error = {"error": "user_not_active", "reason": "not_logged_on"}
        assert "reason=not_logged_on" in refused(await open_for(env, pc_id, user="EXAMPLE\\alice"), "user_not_active")
        d.start_error = {"error": "target_ambiguous"}
        text = refused(await open_for(env, pc_id, user="EXAMPLE\\alice"), "target_ambiguous")
        assert "win_session" in text and "users=" in text
        d.start_error = {"error": "user_not_active", "reason": "bogus\x1b[31m"}
        text = refused(await open_for(env, pc_id, user="EXAMPLE\\alice"), "user_not_active")
        assert "bogus" not in text and "\x1b" not in text
        assert env.relay.sessions.for_pc(pc_id) is None
        await d.close()
    run(go())


def test_the_relay_stores_the_target_the_daemon_reports(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9, U31])  # alexp is at the PC; half has only a disconnected session: no_prompt picks 31
        d.start_target = {"win_session": 32, "sid": sid(1005), "login": "EXAMPLE\\half"}
        data = await open_ok(env, pc_id, user="EXAMPLE\\half", mode="no_prompt")
        assert d.starts[-1]["target"] == {"sid": sid(1005), "win_session": 31}
        assert data["target"]["win_session"] == 32
        st = (await env.tool("support_session_status", {"session_id": data["session_id"]}))["data"]
        assert st["target"]["win_session"] == 32 and st["target"]["sid"] == sid(1005) and st["target"]["login"] == "EXAMPLE\\half"
        assert any("CONSENT" in ln and "win_session=32" in ln for ln in env.journal().splitlines())
        await d.close()
    run(go())


def test_a_malformed_target_in_the_daemons_answer_is_cleaned_or_ignored(env):
    async def go():
        d, pc_id = await tdaemon(env, [U18])
        d.start_target = {"win_session": 18, "sid": "garbage", "login": "EXAMPLE\\a\x1b[31mm\nx"}
        data = await open_ok(env, pc_id, user="EXAMPLE\\alice")
        assert data["target"]["win_session"] == 18 and data["target"]["sid"] is None
        login = data["target"]["login"]  # not the shape of a name: wrapped, the control characters inside it cleaned
        assert login.startswith("<untrusted:support id=") and "\x1b" not in login
        assert len(login.splitlines()) == 3 and login.splitlines()[1].startswith("EXAMPLE\\a")
        await d.close()
        d2, pc2 = await tdaemon(env, [U18])
        d2.start_target = {"win_session": 0, "sid": sid(1002), "login": "x"}  # no valid win_session: the relay's own pick stays
        data = await open_ok(env, pc2, user="EXAMPLE\\alice")
        assert data["target"]["win_session"] == 18
        await d2.close()
    run(go())


def test_old_relay_style_daemon_answer_without_a_target_keeps_the_relays_pick(env):
    async def go():
        d, pc_id = await tdaemon(env, [U18])
        d.start_target = None
        data = await open_ok(env, pc_id, user="EXAMPLE\\alice")
        assert data["target"]["win_session"] == 18 and data["target"]["sid"] == sid(1002)
        await d.close()
    run(go())


# ------------------------------------------------------------------ viewer link reopen

def test_viewer_link_reopen_goes_for_the_same_user(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        data = await open_ok(env, pc_id, user="EXAMPLE\\alice")
        first, secret = await first_open(env, data)
        v = await ended_link(env, d, data, secret, first)
        assert len(starts(d)) == 1
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("attached"))
        assert len(starts(d)) == 2 and starts(d)[-1]["target"]["sid"] == sid(1002)
        assert starts(d)[-1]["target"]["win_session"] == 18
        await v.ws.close()
        await d.close()
    run(go())


def test_viewer_link_reopen_for_a_user_who_left_is_user_not_active(env):
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        data = await open_ok(env, pc_id, user="EXAMPLE\\alice")
        first, secret = await first_open(env, data)
        v = await ended_link(env, d, data, secret, first)
        await d.send_win_users([U9])  # alice logged off
        for _ in range(100):
            if len((await pc_entry(env, pc_id))["users"]) == 1:
                break
            await asyncio.sleep(0.05)
        await v.send({"t": "reopen"})
        await v.wait(lambda: [m for m in v.of("error") if m.get("ref") == "reopen"])
        assert v.of("error")[-1]["reason"] == "user_not_active" and not v.closed.is_set()
        assert len(starts(d)) == 1  # nothing was sent to the PC, and it did not land in alexp's session
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ tools/list and the agent guidance

def test_tool_schema_and_instructions_describe_the_target(env):
    async def go():
        async with httpx.AsyncClient() as c:
            h = env.headers()
            init = (await c.post(f"{env.base}/mcp", headers=h, json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}})).json()["result"]
            lst = (await c.post(f"{env.base}/mcp", headers=h, json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"})).json()["result"]
        tools = {t["name"]: t for t in lst["tools"]}
        ins = init["instructions"]
        for word in ("target_required", "target_ambiguous", "user_not_active", "busy_other_user", "daemon_outdated", "request_id"):
            assert word in ins, word
        so = tools["support_session_open"]
        props = so["inputSchema"]["properties"]
        for k in ("request_id", "user", "win_session"):
            assert k in props, k
        assert props["win_session"]["type"] == "integer" and props["win_session"].get("minimum") == 1
        assert props["request_id"]["type"] == "string" and props["user"]["type"] == "string"
        assert sorted(so["inputSchema"]["required"]) == ["pc", "purpose"]
        assert "target_required" in so["description"] and "busy_other_user" in so["description"]
        assert "users" in tools["support_list_pcs"]["description"] and "session_user" in tools["support_list_pcs"]["description"]
        rr = tools["support_request_read"]["description"]
        assert "support_session_open" in rr and "request_id" in rr
    run(go())


def test_target_refusals_are_agent_visible_plain_codes(env):
    """The codes are stable strings an agent can branch on, never raw JSON-RPC errors."""
    async def go():
        d, pc_id = await tdaemon(env, RDS)
        r = await open_for(env, pc_id)
        assert r["isError"] is True and r["text"].startswith(PREFIX + "target_required:")
        await d.close()
    run(go())
