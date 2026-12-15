# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Target user on a multi-user PC, relay side, pure part (targets.py): the pick rules, the implicit rule, matching of a running
target, the daemon's `win_users` validation and the tool argument parser. Written from the spec (PICK RULES a-f + IMPLICIT)."""
from __future__ import annotations

import json

import pytest

from it_support import targets
from it_support.targets import Target, TargetError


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
U40 = U(40, 1006, "EXAMPLE\\gone", "disconnected")
U41 = U(41, 1006, "EXAMPLE\\gone", "disconnected")
U50 = U(50, 1002, "OTHER\\alice", prefix="S-1-5-21-9-9-9-")
L = sorted([U9, U18, U21, U2, U30, U31, U32, U40, U41, U50], key=lambda u: u["win_session"])


def T(*, sid_n=None, sid_raw=None, login=None, win=None, label="x"):
    s = sid_raw if sid_raw is not None else (sid(sid_n) if sid_n is not None else None)
    return Target(sid=s, login=login, win_session=win, label=label)


def ok_win(spec, mode="ask", users=None):
    return targets.resolve(spec, L if users is None else users, mode)["win_session"]


def refusal(spec, mode="ask", users=None):
    with pytest.raises(TargetError) as e:
        targets.resolve(spec, L if users is None else users, mode)
    return e.value.code, e.value.reason


# ------------------------------------------------------------------ resolve: the shared vector table

@pytest.mark.parametrize("spec, mode, want", [
    (T(sid_n=1002), "ask", 18),
    (T(sid_raw="s-1-5-21-1-1-1-1002"), "ask", 18),
    (T(sid_n=1003), "no_prompt", 21),
    (T(sid_n=1004, win=30), "ask", 30),
    (T(sid_n=1005), "ask", 32),
    (T(sid_n=1006, win=41), "no_prompt", 41),
    (T(win=9), "ask", 9),
    (T(sid_n=1001, win=18), "ask", 9),       # the win_session no longer belongs to this SID: back to the SID
    (T(login="EXAMPLE\\alice"), "ask", 18),
    (T(login="example\\ALICE"), "ask", 18),
    (T(login="aaron"), "ask", 9),
    (T(login="AARON"), "ask", 9),
    (T(login="OTHER\\alice"), "ask", 50),
    (T(sid_n=1001, win=9), "ask", 9),
    (T(sid_raw="s-1-5-21-1-1-1-1001", win=9), "ask", 9),   # SID given in another case still matches the win_session
])
def test_resolve_picks(spec, mode, want):
    assert ok_win(spec, mode) == want


@pytest.mark.parametrize("spec, mode, code, reason", [
    (T(sid_n=1003), "ask", "user_not_active", "disconnected"),
    (T(sid_n=9999), "ask", "user_not_active", "not_logged_on"),
    (T(sid_n=9999), "no_prompt", "user_not_active", "not_logged_on"),
    (T(sid_n=1004), "ask", "target_ambiguous", None),
    (T(sid_n=1004), "no_prompt", "target_ambiguous", None),
    (T(sid_n=1006), "no_prompt", "target_ambiguous", None),
    (T(sid_n=1006), "ask", "user_not_active", "disconnected"),
    (T(sid_n=1006, win=41), "ask", "user_not_active", "disconnected"),
    (T(win=99), "ask", "user_not_active", "not_logged_on"),
    (T(win=99), "no_prompt", "user_not_active", "not_logged_on"),
    (T(win=21), "ask", "user_not_active", "disconnected"),
    (T(login="alice"), "ask", "target_ambiguous", None),            # EXAMPLE\alice and OTHER\alice: two SIDs
    (T(login="ALICE"), "no_prompt", "target_ambiguous", None),
    (T(login="EXAMPLE\\nobody"), "ask", "user_not_active", "not_logged_on"),
    (T(login="nobody"), "ask", "user_not_active", "not_logged_on"),
    (T(login="EXAMPLE\\twice"), "ask", "target_ambiguous", None),     # one SID, two active sessions
])
def test_resolve_refusals(spec, mode, code, reason):
    assert refusal(spec, mode) == (code, reason)


def test_a_win_session_that_does_not_exist_falls_back_to_the_sid():
    assert ok_win(T(sid_n=1001, win=99)) == 9


def test_win_session_mismatch_with_an_absent_sid_is_not_logged_on():
    assert refusal(T(sid_n=7777, win=18)) == ("user_not_active", "not_logged_on")


def test_disconnected_user_picked_by_win_session_follows_the_mode():
    assert refusal(T(win=21), "ask") == ("user_not_active", "disconnected")
    assert ok_win(T(win=21), "no_prompt") == 21


def test_one_user_logged_on_twice_one_active_one_disconnected_picks_the_active_one():
    assert ok_win(T(sid_n=1005), "no_prompt") == 32
    assert ok_win(T(sid_n=1005), "ask") == 32


def test_resolve_does_not_mutate_the_list_and_returns_the_entry():
    before = json.dumps(L)
    got = targets.resolve(T(sid_n=1002), L, "ask")
    assert got["sid"] == sid(1002) and got["login"] == "EXAMPLE\\alice" and got["state"] == "active"
    assert json.dumps(L) == before


def test_resolve_on_an_empty_list_is_not_logged_on():
    assert refusal(T(sid_n=1002), "ask", users=[]) == ("user_not_active", "not_logged_on")
    assert refusal(T(login="alice"), "no_prompt", users=[]) == ("user_not_active", "not_logged_on")


def test_target_error_carries_code_and_reason():
    e = TargetError("target_ambiguous")
    assert e.code == "target_ambiguous" and e.reason is None
    e = TargetError("user_not_active", "disconnected")
    assert e.code == "user_not_active" and e.reason == "disconnected"


def test_target_is_frozen():
    t = T(sid_n=1)
    with pytest.raises(Exception):
        t.sid = "x"  # type: ignore[misc]


# ------------------------------------------------------------------ implicit

def test_implicit_several_active_users_is_target_required():
    with pytest.raises(TargetError) as e:
        targets.implicit(L)
    assert e.value.code == "target_required"
    with pytest.raises(TargetError):
        targets.implicit([U9, U18])


def test_implicit_single_active_entry_is_the_target():
    assert targets.implicit([U9]) == U9
    assert targets.implicit([U9, U21]) == U9           # the disconnected one does not count
    assert targets.implicit([U21, U9, U31]) == U9


@pytest.mark.parametrize("users", [[U2, U30], [], [U21], [U21, U31], [U31, U2, U30]])
def test_implicit_anything_else_is_no_target(users):
    assert targets.implicit(users) is None


def test_implicit_one_sid_with_two_active_plus_another_active_sid_is_required():
    with pytest.raises(TargetError) as e:
        targets.implicit([U2, U30, U9])
    assert e.value.code == "target_required"


# ------------------------------------------------------------------ matches (a running session's target vs a new spec)

RUN = {"win_session": 18, "sid": sid(1002), "login": "EXAMPLE\\alice"}


def test_matches_by_each_part():
    assert targets.matches(T(sid_n=1002), RUN) is True
    assert targets.matches(T(sid_n=1001), RUN) is False
    assert targets.matches(T(win=18), RUN) is True
    assert targets.matches(T(win=9), RUN) is False
    assert targets.matches(T(login="EXAMPLE\\alice"), RUN) is True
    assert targets.matches(T(login="example\\ALICE"), RUN) is True
    assert targets.matches(T(login="alice"), RUN) is True
    assert targets.matches(T(login="ALICE"), RUN) is True
    assert targets.matches(T(login="OTHER\\alice"), RUN) is False
    assert targets.matches(T(login="aaron"), RUN) is False


def test_matches_every_part_given_must_match():
    assert targets.matches(T(sid_n=1002, win=18, login="EXAMPLE\\alice"), RUN) is True
    assert targets.matches(T(sid_n=1002, win=9), RUN) is False
    assert targets.matches(T(sid_n=1001, win=18), RUN) is False


def test_matches_sid_equal_but_login_different_still_matches():
    # decided rule: the SID is authoritative; when both sides have a SID the login is not compared (a renamed account is the same user)
    assert targets.matches(T(sid_n=1002, login="EXAMPLE\\bob"), RUN) is True
    assert targets.matches(T(sid_n=1002, login="OTHER\\bob"), RUN) is True
    assert targets.matches(T(sid_n=1002, win=18, login="EXAMPLE\\bob"), RUN) is True
    assert targets.matches(T(sid_n=1002, win=9, login="EXAMPLE\\alice"), RUN) is False  # a win_session given must still be equal


def test_matches_sid_different_but_login_equal_does_not_match():
    assert targets.matches(T(sid_n=1001, login="EXAMPLE\\alice"), RUN) is False


def test_matches_login_is_used_only_when_either_side_has_no_sid():
    run_no_sid = {"win_session": 18, "sid": None, "login": "EXAMPLE\\alice"}
    assert targets.matches(T(sid_n=1002, login="alice"), run_no_sid) is True
    assert targets.matches(T(sid_n=1002, login="bob"), run_no_sid) is False
    assert targets.matches(T(sid_n=1002), run_no_sid) is False  # nothing to compare
    assert targets.matches(T(login="alice"), RUN) is True and targets.matches(T(login="bob"), RUN) is False


def test_matches_a_running_session_without_a_target_never_matches():
    assert targets.matches(T(sid_n=1002), None) is False
    assert targets.matches(T(win=18), None) is False
    assert targets.matches(T(login="alice"), None) is False


def test_matches_login_against_a_running_target_without_a_login():
    run = {"win_session": 18, "sid": sid(1002), "login": None}
    assert targets.matches(T(login="alice"), run) is False
    assert targets.matches(T(sid_n=1002), run) is True


# ------------------------------------------------------------------ parse_win_users

def good(**kw):
    e = {"win_session": 5, "sid": "S-1-5-21-1-2-3-1001", "login": "EXAMPLE\\a", "state": "active", "console": False}
    e.update(kw)
    return e


def test_parse_win_users_keeps_good_entries_and_sorts():
    out = targets.parse_win_users([good(win_session=9), good(win_session=3, sid="S-1-5-21-1-2-3-1002"), good(win_session=5, state="disconnected", console=True)])
    assert [u["win_session"] for u in out] == [3, 5, 9]
    assert out[1] == {"win_session": 5, "sid": "S-1-5-21-1-2-3-1001", "login": "EXAMPLE\\a", "state": "disconnected", "console": True, "locked": False}


@pytest.mark.parametrize("bad", [
    good(sid="not-a-sid"), good(sid="S-1-"), good(sid="S-1-5-21-1\n"), good(sid=None), good(sid=123), good(sid="X-1-5-21-1-1-1-1"),
    good(state="connected"), good(state="idle"), good(state=None), good(state="ACTIVE"),
    good(win_session=0), good(win_session="5"), good(win_session=-1), good(win_session=0xFFFFFFFF), good(win_session=2 ** 40),
    good(win_session=None), good(win_session=True), good(win_session=5.0),
    good(console="yes"), good(console=1), good(console=None),
    good(login="x" * 257), good(login=None), good(login=5),
    "string", 7, None, ["x"],
])
def test_parse_win_users_drops_bad_entries(bad):
    assert targets.parse_win_users([bad, good(win_session=77)]) == [targets.parse_win_users([good(win_session=77)])[0]]
    assert targets.parse_win_users([bad]) == []


def test_parse_win_users_bounds_are_inclusive():
    out = targets.parse_win_users([good(win_session=1), good(win_session=0xFFFFFFFE), good(login="y" * 256, win_session=2)])
    assert [u["win_session"] for u in out] == [1, 2, 0xFFFFFFFE]
    assert len(out[1]["login"]) == 256


def test_parse_win_users_strips_control_chars_and_uppercases_the_sid_prefix():
    out = targets.parse_win_users([good(login="EXAMPLE\\a\x1b[31m\nb\x00\x7f", sid="s-1-5-21-1-2-3-1001")])
    assert len(out) == 1
    login = out[0]["login"]
    assert not any(ord(c) < 32 or ord(c) == 127 for c in login) and login.startswith("EXAMPLE\\a") and "b" in login
    assert out[0]["sid"] == "S-1-5-21-1-2-3-1001"


def test_parse_win_users_caps_at_200():
    raw = [good(win_session=i) for i in range(300, 0, -1)]
    out = targets.parse_win_users(raw)
    assert len(out) == 200 and [u["win_session"] for u in out] == list(range(1, 201))


@pytest.mark.parametrize("raw", [None, {}, {"win_session": 1}, "x", 5, (), True])
def test_parse_win_users_non_list_is_empty(raw):
    assert targets.parse_win_users(raw) == []


def test_parse_win_users_empty_list_is_empty():
    assert targets.parse_win_users([]) == []


# ------------------------------------------------------------------ public / users_json / parse_user_arg

def test_public_has_exactly_the_documented_keys():
    out = targets.public([U9, U21])
    assert out == [{"login": "EXAMPLE\\aaron", "sid": sid(1001), "state": "active", "console": False, "win_session": 9, "locked": False},
                   {"login": "EXAMPLE\\bob", "sid": sid(1003), "state": "disconnected", "console": False, "win_session": 21, "locked": False}]


def test_public_cleans_logins():
    u = dict(U9, login="EXAMPLE\\a\x1b\nb" + "z" * 400)
    out = targets.public([u])[0]
    assert len(out["login"]) <= 256 and "\x1b" not in out["login"] and "\n" not in out["login"]


def test_users_json_is_compact_and_unicode():
    u = dict(U9, login="EXAMPLE\\Алиса")
    s = targets.users_json([u])
    assert s == json.dumps(targets.public([u]), ensure_ascii=False, separators=(",", ":"))
    assert " " not in s.replace("Алиса", "") and "Алиса" in s
    assert targets.users_json([]) == "[]"


def test_parse_user_arg_sid_is_normalised():
    t = targets.parse_user_arg("s-1-5-21-1-1-1-1002")
    assert t.sid == "S-1-5-21-1-1-1-1002" and t.login is None and t.win_session is None
    assert targets.parse_user_arg("S-1-5-21-1-1-1-1002").sid == "S-1-5-21-1-1-1-1002"


@pytest.mark.parametrize("s, login", [("EXAMPLE\\alice", "EXAMPLE\\alice"), ("alice", "alice"), ("Иван", "Иван"), ("a" * 256, "a" * 256), ("user@example.com", "user@example.com")])
def test_parse_user_arg_login(s, login):
    t = targets.parse_user_arg(s)
    assert t.login == login and t.sid is None and t.win_session is None


@pytest.mark.parametrize("s", ["", "a" * 257, "bad\x00name", "bad\nname", "bad\x1bname", "tab\tname", None, 5, ["a"]])
def test_parse_user_arg_rejects(s):
    with pytest.raises(ValueError):
        targets.parse_user_arg(s)  # type: ignore[arg-type]


def test_constants():
    assert targets.FEATURE == "target_user" and targets.MAX_USERS == 200


# ------------------------------------------------------------------ logon screen: locked, nobody_present

def test_parse_win_users_accepts_locked_and_defaults_it_to_false():
    out = targets.parse_win_users([good(win_session=3, locked=True), good(win_session=4, sid="S-1-5-21-1-2-3-1002", locked=False),
                                   good(win_session=5, sid="S-1-5-21-1-2-3-1003", locked="yes"), good(win_session=6, sid="S-1-5-21-1-2-3-1004", locked=1),
                                   good(win_session=7, sid="S-1-5-21-1-2-3-1005")])
    assert [u["locked"] for u in out] == [True, False, False, False, False]  # only a real bool counts; no entry is dropped for it
    assert [u["locked"] for u in targets.public(out)] == [True, False, False, False, False]


def test_nobody_present_is_no_entry_that_is_active_and_not_locked():
    act, dis, lk = U9, U21, dict(U18, locked=True)
    assert targets.nobody_present(None) and targets.nobody_present([])
    assert targets.nobody_present([dis]) and targets.nobody_present([lk]) and targets.nobody_present([dis, lk])
    assert not targets.nobody_present([act]) and not targets.nobody_present([dis, act]) and not targets.nobody_present([lk, act])
    assert not targets.nobody_present([dict(act, locked=False)])
