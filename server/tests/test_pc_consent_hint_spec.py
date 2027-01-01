# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The PC requires its user's consent (hello feature `consent_required`), relay side, end to end: the real relay, the fake daemon.

The PC enforces the rule, the relay only explains it (PROTOCOL.md "Consent required by the PC"). The requirements tested here:
R1 the feature is read per tunnel, never on a quick PC; R2 nobody at the PC is refused `nobody_logged_in` in every mode; R3 the same text for an
`ask` join into a logon or lock screen; R4 the relay setting `require_consent` keeps its refusals; R5 with a user present `no_prompt` is sent
unchanged; R6 a daemon refusal whose `detail` starts with `consent_required` keeps its code and gets a text of its own; R7 `session_ended
{by:"client_abort", detail:"consent_required"}` ends the session with reason `consent_required`; R8 a PC without the feature is unchanged."""
from __future__ import annotations

import pytest

from conftest import OP_ALICE, OP_BOB, run
from fake_daemon import DEFAULT_FEATURES
from it_support import sessions, targets
from test_quick import launch, live_session, qenv  # noqa: F401 (qenv is a fixture)
from test_target_user_spec import FEATS, LFEATS, U, U9, U21, open_for, open_ok, refused, tdaemon, until, users_in
from test_viewer import attach as attach_viewer, ticket_of
from test_viewer_link_reuse import attach as attach_link, first_open, starts

PFEATS = FEATS + ["consent_required"]  # the PC requires consent; its program cannot show the logon screen
PLFEATS = LFEATS + ["consent_required"]  # the PC requires consent; its program can show the logon screen

LOCKED = dict(U(7, 1010, "EXAMPLE\\carol"), locked=True)  # active, behind the lock screen
HALF_GONE = U(31, 1005, "EXAMPLE\\half", "disconnected")
NOBODY = [[], [U21], [U21, HALF_GONE], [LOCKED], [LOCKED, U21]]

PC_TEXT = "This PC itself requires its user's consent"
RELAY_TEXT = "This relay opens sessions only with the PC user's consent"
NO_PROMPT_HINT = "Only a mode=no_prompt session can open the Windows logon screen"
MARK = "raw-detail-marker"
CONSENT_DETAIL = f"consent_required: nobody can be asked {MARK}"
NO_DETAIL = object()


def session(env, session_id):
    s = env.relay.sessions.get(session_id)
    assert s is not None
    return s


def assert_nothing_sent(env, d, pc_id):
    assert [m for m in d.received if str(m.get("t")).startswith("session_")] == []
    assert env.relay.sessions.for_pc(pc_id) is None
    assert "SESSION_OPEN" not in env.journal()


def assert_pc_refusal(text, users):
    """The `nobody_logged_in` text of a PC that requires consent."""
    assert "nobody is logged in" in text and PC_TEXT in text and "administrator" in text
    assert "sign in" in text and "unlock" in text
    assert "no_prompt" not in text and RELAY_TEXT not in text
    assert [u["login"] for u in users_in(text)] == [u["login"] for u in users]  # and the text still ENDS with users=[...]


# ------------------------------------------------------------------ R1: the hello feature

def test_r1_the_feature_name_and_the_tunnel_property(env):
    assert targets.CONSENT_REQUIRED == "consent_required"

    async def go():
        for feats, want in ((PFEATS, True), (PLFEATS, True), (FEATS, False), (LFEATS, False)):
            d, pc_id = await tdaemon(env, [U9], features=feats)
            assert env.relay.registry.get(pc_id).consent_required is want, feats
            await d.close()
    run(go())


def test_r1_a_quick_pc_has_the_feature_stripped_and_is_not_refused(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv, dkw={"features": DEFAULT_FEATURES + ["target_user", "logon_screen", "consent_required"],
                                              "win_users": [LOCKED], "quick": True})
        s = await live_session(qenv, pc_id)  # the issuer's auto-open (no_prompt) with only a locked user: not refused
        tunnel = qenv.relay.registry.get(pc_id)
        assert "consent_required" not in tunnel.features and tunnel.consent_required is False
        assert d.starts[-1]["mode"] == "no_prompt"
        b = await open_ok(qenv, pc_id, OP_BOB)
        assert b["joined"] is True and b["session_id"] == s.id
        await d.close()
    run(go())


# ------------------------------------------------------------------ R2: nobody at the PC

@pytest.mark.parametrize("users", NOBODY)
@pytest.mark.parametrize("feats", [PFEATS, PLFEATS], ids=["old_program", "logon_screen"])
def test_r2_nobody_at_the_pc_is_refused_in_every_mode_before_anything_is_sent(env, users, feats):
    async def go():
        d, pc_id = await tdaemon(env, users, features=feats)
        for extra in ({}, {"mode": "ask"}, {"mode": "no_prompt"}, {"mode": "no_prompt", "kind": "ai"}):
            # nobody_logged_in also for a program that cannot show the logon screen: before daemon_outdated (an update would not help)
            assert_pc_refusal(refused(await open_for(env, pc_id, **extra), "nobody_logged_in"), users)
        assert_nothing_sent(env, d, pc_id)
        await d.close()
    run(go())


@pytest.mark.parametrize("mode", ["ask", "no_prompt"])
def test_r2_naming_a_user_who_is_not_at_the_pc_gets_the_same_refusal(env, mode):
    async def go():
        d, pc_id = await tdaemon(env, [U21], features=PLFEATS)
        for user in (U21["login"], "EXAMPLE\\erin"):  # disconnected, and not logged on at all
            assert_pc_refusal(refused(await open_for(env, pc_id, mode=mode, user=user), "nobody_logged_in"), [U21])
        assert_nothing_sent(env, d, pc_id)
        await d.close()
    run(go())


def test_r2_a_viewer_link_reopened_while_nobody_is_at_the_pc_says_why(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=PLFEATS)
        data = await open_ok(env, pc_id)
        first, secret = await first_open(env, data)
        await first.ws.close()
        await d.end_session("client_abort", detail="consent_required")
        await until(lambda: session(env, data["session_id"]).ended.is_set())
        await d.send_win_users([])
        await until(lambda: env.relay.registry.get(pc_id).win_users == [])
        v = await attach_link(env, ticket_of(data), secret)
        await v.wait(lambda: v.of("link_ended"))
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("error"))
        err = v.of("error")[0]
        assert err["reason"] == "nobody_logged_in" and PC_TEXT in err["message"] and "no_prompt" not in err["message"]
        assert len(starts(d)) == 1
        await v.ws.close()
        await d.close()
    run(go())


# ------------------------------------------------------------------ R3: an ask join into a logon / lock screen

@pytest.mark.parametrize("screen", ["locked", "logon"])
def test_r3_ask_join_while_the_screen_is_not_the_desktop_has_the_pcs_text(env, screen):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=PLFEATS)
        data = await open_ok(env, pc_id)
        await d.send_session_target(None, screen)
        await until(lambda: session(env, data["session_id"]).screen == screen)
        assert_pc_refusal(refused(await open_for(env, pc_id, OP_BOB, mode="ask"), "nobody_logged_in"), [U9])
        assert_pc_refusal(refused(await open_for(env, pc_id, kind="ai", mode="ask"), "nobody_logged_in"), [U9])  # a second place too
        assert d.joins == [] and len(session(env, data["session_id"]).live_participants()) == 1
        # a no_prompt join is not refused by the relay: it is sent as it is, the PC applies its own join rule
        d.join_consent = "granted"
        b = await open_ok(env, pc_id, OP_BOB, mode="no_prompt")
        assert b["joined"] is True and [j["mode"] for j in d.joins] == ["no_prompt"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ R4: the relay setting require_consent is its own layer

async def open_refusals(env, users, feats):
    """The refusals of no_prompt and ask on a PC with these features, the PC's name replaced."""
    d, pc_id = await tdaemon(env, users, features=feats)
    name = env.relay.store.pc(pc_id)["name"]
    out = []
    for mode in ("no_prompt", "ask"):
        r = await open_for(env, pc_id, mode=mode)
        assert r["isError"], r
        out.append(r["text"].replace(name, "<pc>"))
    assert d.starts == [] and env.relay.sessions.for_pc(pc_id) is None
    await d.close()
    return out


@pytest.mark.parametrize("users", NOBODY)
def test_r4_require_consent_keeps_its_refusals_texts_and_order(env_factory, users):
    env = env_factory(settings={"require_consent": True})

    async def go():
        for feats, hinted in ((FEATS, PFEATS), (LFEATS, PLFEATS)):
            d, pc_id = await tdaemon(env, users, features=hinted)
            refused(await open_for(env, pc_id, mode="no_prompt"), "consent_required")
            text = refused(await open_for(env, pc_id, mode="ask"), "nobody_logged_in")
            assert RELAY_TEXT in text and PC_TEXT not in text and "no_prompt" not in text
            assert_nothing_sent(env, d, pc_id)
            await d.close()
            assert await open_refusals(env, users, hinted) == await open_refusals(env, users, feats)
    run(go())


def test_r4_require_consent_with_a_user_present_and_a_locked_screen(env_factory):
    env = env_factory(settings={"require_consent": True})

    async def go():
        d, pc_id = await tdaemon(env, [U9], features=PLFEATS)
        refused(await open_for(env, pc_id, mode="no_prompt"), "consent_required")  # R5's pass-through is off under the setting
        assert_nothing_sent(env, d, pc_id)
        data = await open_ok(env, pc_id)
        await d.send_session_target(None, "locked")
        await until(lambda: session(env, data["session_id"]).screen == "locked")
        refused(await open_for(env, pc_id, OP_BOB, mode="no_prompt"), "consent_required")
        text = refused(await open_for(env, pc_id, OP_BOB, mode="ask"), "nobody_logged_in")
        assert RELAY_TEXT in text and PC_TEXT not in text and "no_prompt" not in text
        assert d.joins == []
        await d.close()
    run(go())


# ------------------------------------------------------------------ R5: a user present, no_prompt is the PC's to decide

@pytest.mark.parametrize("consent", ["granted", "not_required"])
def test_r5_no_prompt_with_a_user_present_is_sent_unchanged(env, consent):
    async def go():
        d, pc_id = await tdaemon(env, [U9, U21], features=PLFEATS, consent=consent)
        data = await open_ok(env, pc_id, mode="no_prompt")
        st = d.starts[-1]
        assert st["mode"] == "no_prompt" and "logon" not in st and st["target"]["win_session"] == 9
        assert data["consent"] == consent and data["state"] == "active"
        assert f"result={consent}" in env.journal()
        b = await open_ok(env, pc_id, OP_BOB, mode="no_prompt")
        assert b["joined"] is True and b["consent"] == consent and d.joins[-1]["mode"] == "no_prompt"
        await d.close()
    run(go())


def test_r5_the_exempt_second_place_answered_not_required_is_accepted(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=PLFEATS, join_consent="not_required")
        data = await open_ok(env, pc_id)
        assert data["consent"] == "granted"
        b = await open_ok(env, pc_id, kind="ai", mode="no_prompt")
        assert b["joined"] is True and b["consent"] == "not_required" and d.joins[-1]["mode"] == "no_prompt"
        await d.close()
    run(go())


# ------------------------------------------------------------------ R6: the daemon's refusals explain themselves

async def start_refusal(env, d, pc_id, error, detail=NO_DETAIL, mode="ask"):
    d.start_error = {"error": error} | ({} if detail is NO_DETAIL else {"detail": detail})
    text = refused(await open_for(env, pc_id, mode=mode), error)
    assert env.relay.sessions.for_pc(pc_id) is None
    return text


def assert_explains_consent(text, generic):
    assert "requires its user's consent" in text and text != generic
    assert "Allow" in text or "sign" in text  # what to do
    assert MARK not in text  # the raw detail never reaches the agent


@pytest.mark.parametrize("feats", [FEATS, PFEATS], ids=["hint_not_seen", "hint_seen"])
@pytest.mark.parametrize("mode", ["ask", "no_prompt"])
@pytest.mark.parametrize("error", ["no_user", "denied"])
def test_r6_a_start_refused_for_consent_keeps_its_code_and_says_why(env, monkeypatch, error, mode, feats):
    monkeypatch.setattr(sessions, "OPEN_PAUSE_S", 0.0)  # the same caller asks again at once
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=feats)
        generic = await start_refusal(env, d, pc_id, error, mode=mode)
        for detail in (CONSENT_DETAIL, "consent_required"):
            assert_explains_consent(await start_refusal(env, d, pc_id, error, detail, mode=mode), generic)
        await d.close()
    run(go())


@pytest.mark.parametrize("error", ["no_user", "denied"])
def test_r6_any_other_detail_leaves_the_text_unchanged(env, monkeypatch, error):
    monkeypatch.setattr(sessions, "OPEN_PAUSE_S", 0.0)  # the same caller asks again at once
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=PFEATS)
        generic = await start_refusal(env, d, pc_id, error)
        for detail in ("", MARK, f"not because of consent_required {MARK}", 5, True, None, ["consent_required"], {"consent_required": 1}):
            assert await start_refusal(env, d, pc_id, error, detail) == generic, detail
        await d.close()
    run(go())


@pytest.mark.parametrize("error", ["busy", "timeout", "helper_failed", "helper_blocked"])
def test_r6_other_error_codes_keep_their_text_even_with_the_consent_detail(env, monkeypatch, error):
    monkeypatch.setattr(sessions, "OPEN_PAUSE_S", 0.0)  # the same caller asks again at once
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=PFEATS)
        generic = await start_refusal(env, d, pc_id, error)
        assert await start_refusal(env, d, pc_id, error, CONSENT_DETAIL) == generic
        await d.close()
    run(go())


@pytest.mark.parametrize("feats", [FEATS, PFEATS], ids=["hint_not_seen", "hint_seen"])
@pytest.mark.parametrize("error", ["no_user", "denied"])
def test_r6_a_join_refused_for_consent_keeps_its_code_and_says_why(env, monkeypatch, error, feats):
    monkeypatch.setattr(sessions, "OPEN_PAUSE_S", 0.0)  # the same caller asks again at once
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=feats)
        data = await open_ok(env, pc_id)

        async def join_refusal(detail=NO_DETAIL):
            d.join_error = {"error": error} | ({} if detail is NO_DETAIL else {"detail": detail})
            text = refused(await open_for(env, pc_id, OP_BOB, mode="no_prompt"), error)
            s = session(env, data["session_id"])
            assert s.state == "active" and len(s.live_participants()) == 1  # a refused join never touches the session
            return text

        generic = await join_refusal()
        assert_explains_consent(await join_refusal(CONSENT_DETAIL), generic)
        for detail in (MARK, 5, ["consent_required"]):
            assert await join_refusal(detail) == generic, detail
        await d.close()
    run(go())


# ------------------------------------------------------------------ R7: the requirement ends a running session

def db_end_reason(env, session_id):
    return env.relay.store._db.execute("SELECT end_reason FROM sessions WHERE session_id=?", (session_id,)).fetchone()[0]


def db_leave_reasons(env, session_id):
    rows = env.relay.store._db.execute("SELECT leave_reason FROM session_participants WHERE session_id=?", (session_id,)).fetchall()
    return [r[0] for r in rows]


@pytest.mark.parametrize("feats", [FEATS, PFEATS], ids=["hint_not_seen", "hint_seen"])
def test_r7_consent_required_is_the_end_reason_everywhere(env, feats):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=feats)
        a = await open_ok(env, pc_id)
        b = await open_ok(env, pc_id, OP_BOB)
        sid_ = a["session_id"]
        va = await attach_viewer(env, ticket_of(a))
        vb = await attach_viewer(env, ticket_of(b))
        await va.wait(lambda: va.of("attached"))
        await vb.wait(lambda: vb.of("attached"))
        await d.end_session("client_abort", detail="consent_required")
        for v in (va, vb):
            await v.wait(lambda v=v: any(m["state"] == "ended" for m in v.of("state")))
            assert [m for m in v.of("state") if m["state"] == "ended"][0]["reason"] == "consent_required"
        await until(lambda: session(env, sid_).ended.is_set())
        assert session(env, sid_).end_reason == "consent_required"
        ends = [ln for ln in env.journal().splitlines() if "SESSION_END" in ln]
        assert len(ends) == 1 and "by=daemon reason=consent_required" in ends[0]
        assert db_end_reason(env, sid_) == "consent_required"
        assert db_leave_reasons(env, sid_) == ["consent_required", "consent_required"]
        for user in (OP_ALICE, OP_BOB):
            st = (await env.tool("support_session_status", {"session_id": sid_}, user=user))["data"]
            assert st["state"] == "ended" and st["end_reason"] == "consent_required"
            r = await env.tool("support_session_link", {"session_id": sid_}, user=user)
            assert r["isError"] and "session_ended" in r["text"] and "consent_required" in r["text"], r["text"]
            assert "client_abort" not in r["text"]
        assert d.stopped_by_relay == []  # as for client_abort: the PC ended it itself
        ai = await open_ok(env, pc_id, kind="ai")  # a tool that acts on the PC answers an AI place only
        await d.end_session("client_abort", detail="consent_required")
        await until(lambda: session(env, ai["session_id"]).ended.is_set())
        r = await env.tool("support_clipboard_get", {"session_id": ai["session_id"]})
        assert r["isError"] and "session_ended" in r["text"] and "consent_required" in r["text"], r["text"]
        assert "client_abort" not in r["text"]
        n = await open_ok(env, pc_id)  # and the PC is free for a new session
        assert n["joined"] is False and n["session_id"] != sid_
        await d.close()
    run(go())


def test_r7_background_jobs_end_with_the_same_reason(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=PFEATS, consent="granted")
        data = await open_ok(env, pc_id, kind="ai")
        d.job_script = {"hold": True}
        r = await env.tool("support_exec", {"session_id": data["session_id"], "command": "sleep", "background": True})
        assert not r["isError"], r["text"]
        jid = r["data"]["job_id"]
        await d.end_session("client_abort", detail="consent_required")
        await until(lambda: session(env, data["session_id"]).ended.is_set())
        st = (await env.tool("support_job_status", {"job_id": jid}))["data"]
        assert st["state"] == "killed" and st["end_reason"] == "session_ended" and st["session_end_reason"] == "consent_required"  # not lost
        assert f"JOB_END | job_id={jid} reason=session_ended session_end=consent_required state=killed" in env.journal()
        await d.close()
    run(go())


def test_r7_a_reusable_viewer_link_reopens_as_after_client_abort(env):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=PFEATS)
        data = await open_ok(env, pc_id)
        first, secret = await first_open(env, data)
        await d.end_session("client_abort", detail="consent_required")
        await first.wait(lambda: any(m["state"] == "ended" for m in first.of("state")))
        await first.ws.close()
        await until(lambda: session(env, data["session_id"]).ended.is_set())
        v = await attach_link(env, ticket_of(data), secret)
        await v.wait(lambda: v.of("link_ended"))
        assert v.of("link_ended")[0]["reason"] == "consent_required"
        assert len(starts(d)) == 1  # nothing is asked of the PC until the viewer says so
        await v.send({"t": "reopen"})
        await v.wait(lambda: v.of("attached"))
        assert v.of("attached")[0]["session_id"] != data["session_id"]
        assert len(starts(d)) == 2 and starts(d)[-1]["mode"] == "ask"
        await v.ws.close()
        await d.close()
    run(go())


@pytest.mark.parametrize("by,detail,want", [
    ("client_abort", None, "client_abort"),
    ("client_abort", "", "client_abort"),
    ("client_abort", "target_taken", "client_abort"),
    ("client_abort", CONSENT_DETAIL, "client_abort"),  # only the exact word ends a session for this reason
    ("client_abort", "Consent_Required", "client_abort"),
    ("client_abort", 5, "client_abort"),
    ("client_abort", True, "client_abort"),
    ("client_abort", ["consent_required"], "client_abort"),
    ("client_abort", {"detail": "consent_required"}, "client_abort"),
    ("helper_lost", "consent_required", "helper_lost"),
    ("user_logoff", "consent_required", "user_logoff"),
    ("service_stop", "consent_required", "service_stop"),
])
def test_r7_any_other_detail_or_by_keeps_todays_reason(env, by, detail, want):
    async def go():
        d, pc_id = await tdaemon(env, [U9], features=PFEATS)
        data = await open_ok(env, pc_id)
        sid_ = data["session_id"]
        v = await attach_viewer(env, ticket_of(data))
        await v.wait(lambda: v.of("attached"))
        await d.end_session(by, detail=detail)
        await v.wait(lambda: any(m["state"] == "ended" for m in v.of("state")))
        assert [m for m in v.of("state") if m["state"] == "ended"][0]["reason"] == want
        await until(lambda: session(env, sid_).ended.is_set())
        assert session(env, sid_).end_reason == want and db_end_reason(env, sid_) == want
        assert f"by=daemon reason={want}" in env.journal()
        await d.close()
    run(go())


# ------------------------------------------------------------------ R8: a PC without the feature

@pytest.mark.parametrize("users", NOBODY)
def test_r8_without_the_feature_nobody_at_the_pc_is_as_before(env, users):
    async def go():
        d, pc_id = await tdaemon(env, users, features=LFEATS)
        text = refused(await open_for(env, pc_id), "nobody_logged_in")
        assert NO_PROMPT_HINT in text and PC_TEXT not in text and RELAY_TEXT not in text
        assert d.starts == []
        data = await open_ok(env, pc_id, mode="no_prompt")
        assert d.starts[-1]["logon"] is True and data["consent"] == "not_required"
        text = refused(await open_for(env, pc_id, OP_BOB, mode="ask"), "nobody_logged_in")  # the join into that screen
        assert NO_PROMPT_HINT in text and PC_TEXT not in text
        assert d.joins == []
        await d.close()
        d, pc_id = await tdaemon(env, users, features=FEATS)
        refused(await open_for(env, pc_id, mode="no_prompt"), "daemon_outdated")
        assert d.starts == []
        await d.close()
    run(go())
