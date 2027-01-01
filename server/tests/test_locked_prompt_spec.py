# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""A consent prompt goes only to a signed-in, unlocked user, relay side, end to end: the real relay, the fake daemon.

The PC enforces the rule; the relay refuses early from its own user list what would be refused there (PROTOCOL.md "Target user"
reason=locked, "Logon screen"): a new session for a locked target while somebody else is at the PC, when the user would be asked, and an
`ask` join whose session's user is locked. It also explains the PC's own `no_user` refusal whose `detail` starts with `user_locked`."""
from __future__ import annotations

import pytest

from conftest import OP_ALICE, OP_BOB, run
from fake_daemon import DEFAULT_FEATURES
from it_support import sessions, targets
from test_quick import launch, live_session, qenv  # noqa: F401 (qenv is a fixture)
from test_target_user_spec import (
    ALICE, FEATS, LFEATS, U9, U18, open_for, open_ok, refused, req_daemon, sid, tdaemon, until, users_in,
)
from test_viewer_link_reuse import ended_link, first_open, starts

PFEATS = FEATS + ["consent_required"]
L9 = dict(U9, locked=True)
L18 = dict(U18, locked=True)  # alice: active, behind the lock screen
ALICE_PC = "EXAMPLE\\alice"
UNLOCK_FIRST = "the user must unlock it first, then use mode=ask"
MARK = "raw-detail-marker"


def session(env, session_id):
    s = env.relay.sessions.get(session_id)
    assert s is not None
    return s


def assert_nothing_sent(env, d, pc_id):
    assert [m for m in d.received if str(m.get("t")).startswith("session_")] == []
    assert env.relay.sessions.for_pc(pc_id) is None
    assert "SESSION_OPEN" not in env.journal()


def assert_locked_refusal(r, users):
    text = refused(r, "user_not_active")
    assert "reason=locked" in text and "locked the screen" in text and UNLOCK_FIRST in text
    assert "no_prompt" not in text
    assert users_in(text) == targets.public(users)
    return text


async def set_users(env, d, pc_id, users):
    await d.send_win_users(users)
    await until(lambda: env.relay.registry.get(pc_id).win_users == targets.parse_win_users(users))


# ------------------------------------------------------------------ a new session

@pytest.mark.parametrize("arg", [{"user": ALICE_PC}, {"user": sid(1002)}, {"win_session": 18}], ids=["login", "sid", "win_session"])
@pytest.mark.parametrize("feats,extra", [(FEATS, {}), (FEATS, {"mode": "ask"}), (PFEATS, {"mode": "ask"}), (PFEATS, {"mode": "no_prompt"})],
                         ids=["default_mode", "ask", "pc_requires_ask", "pc_requires_no_prompt"])
def test_a_locked_target_who_would_be_asked_is_refused_before_anything_is_sent(env, arg, feats, extra):
    async def go():
        d, pc_id = await tdaemon(env, [U9, L18], features=feats)
        assert_locked_refusal(await open_for(env, pc_id, **arg, **extra), [U9, L18])
        assert d.starts == []
        assert_nothing_sent(env, d, pc_id)
        await set_users(env, d, pc_id, [U9, U18])  # unlocked: opens as usual
        await open_ok(env, pc_id, **arg, **extra)
        assert d.starts[-1]["target"] == {"sid": sid(1002), "win_session": 18}
        await d.close()
    run(go())


def test_a_locked_target_of_a_request_is_refused(env):
    async def go():
        d, pc_id = await req_daemon(env, [U9, L18])
        a = await d.request_msg(sid(1002), "hi", login=ALICE_PC, full_name="Am")
        text = refused(await open_for(env, pc_id, request_id=a["request_id"]), "user_not_active")
        assert "reason=locked" in text and UNLOCK_FIRST in text and users_in(text) == targets.public([U9, L18])
        assert d.starts == [] and env.relay.sessions.for_pc(pc_id) is None
        await d.close()
    run(go())


def test_under_the_relay_setting_a_locked_target_is_refused(env_factory):
    env = env_factory(settings={"require_consent": True})

    async def go():
        d, pc_id = await tdaemon(env, [U9, L18])
        assert_locked_refusal(await open_for(env, pc_id, user=ALICE_PC, mode="ask"), [U9, L18])
        refused(await open_for(env, pc_id, user=ALICE_PC, mode="no_prompt"), "consent_required")
        assert_nothing_sent(env, d, pc_id)
        await d.close()
    run(go())


def test_the_unlocked_user_of_the_same_pc_is_asked(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9, L18])
        await open_ok(env, pc_id, user="EXAMPLE\\aaron", mode="ask")
        assert d.starts[-1]["target"]["win_session"] == 9
        await d.close()
    run(go())


def test_no_prompt_for_a_locked_target_nobody_requires_consent_of_is_sent_unchanged(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9, L18], features=LFEATS)
        await open_ok(env, pc_id, user=ALICE_PC, mode="no_prompt")
        st = d.starts[-1]
        assert st["mode"] == "no_prompt" and "logon" not in st and st["target"] == {"sid": sid(1002), "win_session": 18}
        await d.close()
    run(go())


@pytest.mark.parametrize("users", [[L18], [L9, L18]], ids=["only_user", "all_locked"])
def test_with_nobody_unlocked_at_the_pc_the_refusal_stays_nobody_logged_in(env, users):
    async def go():
        d, pc_id = await tdaemon(env, users)
        refused(await open_for(env, pc_id, user=ALICE_PC, mode="ask"), "nobody_logged_in")
        assert_nothing_sent(env, d, pc_id)
        await d.close()
    run(go())


def test_a_quick_pc_is_not_refused_for_a_locked_user(qenv):  # noqa: F811
    async def go():
        d, pc_id, _ = await launch(qenv, dkw={"features": DEFAULT_FEATURES + ["target_user"], "win_users": [L18], "quick": True})
        s = await live_session(qenv, pc_id)
        b = await open_ok(qenv, pc_id, OP_BOB, mode="ask")
        assert b["joined"] is True and b["session_id"] == s.id and d.joins[-1]["mode"] == "ask"
        await d.close()
    run(go())


# ------------------------------------------------------------------ a join

async def running(env, feats=FEATS, users=(U9, U18)):
    """A session in alice's Windows session, opened while she was unlocked."""
    d, pc_id = await tdaemon(env, list(users), features=feats)
    data = await open_ok(env, pc_id, user=ALICE_PC)
    return d, pc_id, data


@pytest.mark.parametrize("users", [[U9, L18], [L18]], ids=["somebody_else_unlocked", "only_user"])
@pytest.mark.parametrize("feats", [FEATS, PFEATS], ids=["plain", "pc_requires"])
def test_an_ask_join_of_a_locked_users_session_is_refused_and_takes_no_place(env, users, feats):
    async def go():
        d, pc_id, data = await running(env, feats, [U9, U18] if len(users) == 2 else [U18])
        await set_users(env, d, pc_id, users)
        for _ in range(3):  # more refusals than there are free places
            for op, extra in ((OP_BOB, {}), (OP_BOB, {"user": ALICE_PC}), (OP_ALICE, {"kind": "ai"})):
                assert_locked_refusal(await open_for(env, pc_id, op, mode="ask", **extra), users)
        assert d.joins == []
        assert len(session(env, data["session_id"]).live_participants()) == 1
        assert "PARTICIPANT_JOIN" not in env.journal()
        st = (await env.tool("support_session_status", {"session_id": data["session_id"]}))["data"]
        assert st["operators"] == [ALICE] and st["slots_free"] == 2
        await set_users(env, d, pc_id, [dict(u, locked=False) for u in users])
        b = await open_ok(env, pc_id, OP_BOB, mode="ask")
        assert b["joined"] is True and b["session_id"] == data["session_id"] and len(d.joins) == 1
        await d.close()
    run(go())


@pytest.mark.parametrize("feats", [FEATS, PFEATS], ids=["plain", "pc_requires"])
def test_a_no_prompt_join_of_a_locked_users_session_is_left_to_the_pc(env, feats):
    async def go():
        d, pc_id, _ = await running(env, feats)
        await set_users(env, d, pc_id, [U9, L18])
        b = await open_ok(env, pc_id, OP_BOB, mode="no_prompt")
        assert b["joined"] is True and [j["mode"] for j in d.joins] == ["no_prompt"]
        await d.close()
    run(go())


@pytest.mark.parametrize("users", [[L9, U18], [U9, dict(L18, sid=sid(1099), login="EXAMPLE\\mallory")]],
                         ids=["another_user", "another_sid_in_that_windows_session"])
def test_somebody_elses_lock_does_not_refuse_an_ask_join(env, users):
    async def go():
        d, pc_id, _ = await running(env)
        await set_users(env, d, pc_id, users)
        b = await open_ok(env, pc_id, OP_BOB, mode="ask")
        assert b["joined"] is True and len(d.joins) == 1
        await d.close()
    run(go())


def test_an_ask_join_while_the_screen_is_locked_keeps_nobody_logged_in(env):
    async def go():
        d, pc_id, data = await running(env, LFEATS, [U18])
        await set_users(env, d, pc_id, [L18])
        await d.send_session_target(None, "locked")
        await until(lambda: session(env, data["session_id"]).screen == "locked")
        refused(await open_for(env, pc_id, OP_BOB, mode="ask"), "nobody_logged_in")
        assert d.joins == []
        await d.close()
    run(go())


def test_a_viewer_link_reopened_for_a_locked_user_says_so_and_sends_nothing(env):
    async def go():
        d, pc_id, data = await running(env)
        first, secret = await first_open(env, data)
        v = await ended_link(env, d, data, secret, first)
        await set_users(env, d, pc_id, [U9, L18])
        await v.send({"t": "reopen"})
        await v.wait(lambda: [m for m in v.of("error") if m.get("ref") == "reopen"])
        err = v.of("error")[-1]
        assert err["reason"] == "user_not_active" and "unlock" in err["message"] and not v.closed.is_set()
        assert len(starts(d)) == 1
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ the PC's own refusal

PC_DETAIL = f"user_locked: {MARK}"


def assert_unlock_text(text):
    assert "locked the screen" in text and "unlock" in text and "mode=ask" in text
    assert MARK not in text and "user_locked" not in text


@pytest.mark.parametrize("mode", ["ask", "no_prompt"])
def test_a_start_the_pc_refuses_for_a_locked_user_says_what_to_do(env, mode):
    async def go():
        d, pc_id = await tdaemon(env, [U9])
        d.start_error = {"error": "no_user"}
        generic = refused(await open_for(env, pc_id, mode=mode), "no_user")
        d.start_error = {"error": "no_user", "detail": PC_DETAIL}
        text = refused(await open_for(env, pc_id, mode=mode), "no_user")
        assert text != generic
        assert_unlock_text(text)
        assert env.relay.sessions.for_pc(pc_id) is None
        assert MARK in env.journal()
        await d.close()
    run(go())


def test_a_join_the_pc_refuses_for_a_locked_user_says_what_to_do_and_keeps_the_session(env):
    async def go():
        d, pc_id, data = await running(env)
        d.join_error = {"error": "no_user", "detail": PC_DETAIL}
        assert_unlock_text(refused(await open_for(env, pc_id, OP_BOB, mode="ask"), "no_user"))
        s = session(env, data["session_id"])
        assert s.state == "active" and len(s.live_participants()) == 1
        assert MARK in env.journal()
        assert (await open_ok(env, pc_id, OP_BOB, mode="ask"))["joined"] is True
        await d.close()
    run(go())


def test_the_locked_user_detail_changes_only_no_user(env, monkeypatch):
    monkeypatch.setattr(sessions, "OPEN_PAUSE_S", 0.0)  # the same caller asks again at once
    async def go():
        d, pc_id = await tdaemon(env, [U9])
        d.start_error = {"error": "denied"}
        generic = refused(await open_for(env, pc_id), "denied")
        d.start_error = {"error": "denied", "detail": PC_DETAIL}
        assert refused(await open_for(env, pc_id), "denied") == generic
        await d.close()
    run(go())


def test_the_pcs_refusal_under_its_consent_requirement_keeps_that_text(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=PFEATS)
        d.start_error = {"error": "no_user", "detail": f"consent_required: {MARK}"}
        text = refused(await open_for(env, pc_id), "no_user")
        assert "requires its user's consent" in text and MARK not in text
        await d.close()
    run(go())
