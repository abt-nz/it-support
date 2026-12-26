# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Login slots (loginslots.py): the cap per address, the total, and which unfinished login makes room for a newcomer."""
from __future__ import annotations

import pytest

from it_support import loginslots, wsguard
from it_support.config import Settings
from it_support.loginslots import LoginSlots


class Board:
    """Slots on a clock the test moves, recording who was dropped."""

    def __init__(self, total: int, per_key: int | None = None, age: float = 10.0) -> None:
        self.now = 1000.0
        self.dropped: list[tuple[str, str]] = []
        self.slots = LoginSlots(total, per_key=per_key, drop_after_s=age, clock=lambda: self.now)

    def admit(self, key: str, name: str):
        return self.slots.admit(key, lambda why: self.dropped.append((name, why)))


def test_numbers():
    assert loginslots.TUNNEL_LOGINS_PER_ADDRESS == 20 and loginslots.VIEWER_LOGINS_MAX == 200
    assert loginslots.TUNNEL_LOGIN_DROP_AFTER_S == 10 and loginslots.VIEWER_LOGIN_DROP_AFTER_S == 5


def test_the_ages_fit_between_a_normal_login_and_the_time_limits():
    assert loginslots.VIEWER_LOGIN_DROP_AFTER_S < 10  # a viewer's first message is due within 10 s
    assert loginslots.TUNNEL_LOGIN_DROP_AFTER_S < Settings.hello_timeout_s < wsguard.PRELOGIN_DEADLINE_S


def test_the_cap_per_key_and_keys_are_independent():
    b = Board(100, per_key=3)
    got = [b.admit("a", f"a{i}") for i in range(3)]
    assert all(got) and b.slots.count("a") == 3 and len(b.slots) == 3
    assert [s.key for s in got] == ["a"] * 3 and all(s.since == 1000.0 for s in got)
    assert b.admit("a", "a3") is None
    assert b.admit("b", "b0") is not None
    assert (b.slots.count("a"), b.slots.count("b"), b.slots.count("c"), len(b.slots)) == (3, 1, 0, 4)
    assert not b.dropped


def test_the_total():
    b = Board(3)
    assert all(b.admit(f"k{i}", f"k{i}") for i in range(3))
    assert b.admit("k3", "k3") is None and len(b.slots) == 3 and not b.dropped


def test_a_total_of_zero_refuses():
    b = Board(0)
    assert b.admit("a", "a") is None and len(b.slots) == 0


def test_only_a_login_older_than_the_age_is_dropped():
    b = Board(100, per_key=2)
    b.admit("a", "first")
    b.now += 1
    b.admit("a", "second")
    b.now = 1010.0  # the first is exactly 10 s old
    assert b.admit("a", "third") is None and not b.dropped
    b.now = 1010.5
    assert b.admit("a", "third") is not None
    assert b.dropped == [("first", "slot")] and b.slots.count("a") == 2
    assert b.admit("a", "fourth") is None and b.dropped == [("first", "slot")]  # the second is 9.5 s old


def test_a_full_key_never_drops_another_key():
    b = Board(3, per_key=2)
    b.admit("other", "old")
    b.now += 100
    b.admit("a", "a0")
    b.admit("a", "a1")
    assert b.admit("a", "a2") is None
    assert not b.dropped and b.slots.count("other") == 1


def test_a_full_key_drops_its_own_oldest_even_when_another_is_older():
    b = Board(3, per_key=2)
    b.admit("other", "older")
    b.now += 1
    b.admit("a", "a0")
    b.admit("a", "a1")
    b.now += 100
    assert b.admit("a", "a2") is not None
    assert b.dropped == [("a0", "slot")] and b.slots.count("other") == 1


def test_a_full_total_drops_the_oldest_of_all():
    b = Board(3, per_key=2)
    b.admit("x", "x0")
    b.now += 1
    b.admit("y", "y0")
    b.now += 1
    b.admit("x", "x1")
    b.now += 100
    assert b.admit("z", "z0") is not None
    assert b.dropped == [("x0", "slot")] and len(b.slots) == 3
    assert (b.slots.count("x"), b.slots.count("y"), b.slots.count("z")) == (1, 1, 1)


def test_release_is_idempotent_also_after_a_drop():
    b = Board(1)
    first = b.admit("a", "first")
    b.now += 100
    second = b.admit("b", "second")
    assert second is not None and b.dropped == [("first", "slot")]
    first.release()
    assert len(b.slots) == 1 and b.slots.count("a") == 0 and b.slots.count("b") == 1
    second.release()
    second.release()
    assert len(b.slots) == 0 and b.slots.count("b") == 0


def test_the_age_is_writable():
    b = Board(1, age=1000.0)
    b.admit("a", "first")
    b.now += 5
    assert b.admit("b", "second") is None
    b.slots.drop_after_s = 1.0
    assert b.admit("b", "second") is not None and b.dropped == [("first", "slot")]


@pytest.mark.parametrize("old_login", [False, True], ids=["with_room", "with_an_old_login"])
def test_a_newcomer_that_is_not_allowed_drops_nobody(old_login):
    b = Board(1 if old_login else 2)
    b.admit("a", "first")
    b.now += 100
    asked = []
    assert b.slots.admit("b", lambda why: None, lambda: asked.append(1) or False) is None
    assert asked == [1] and not b.dropped
    assert (len(b.slots), b.slots.count("a"), b.slots.count("b")) == (1, 1, 0)


def test_an_allowed_newcomer_is_asked_before_the_old_login_is_dropped():
    b = Board(1)
    b.admit("a", "first")
    b.now += 100
    dropped_when_asked = []
    assert b.slots.admit("b", lambda why: None, lambda: dropped_when_asked.append(list(b.dropped)) or True) is not None
    assert dropped_when_asked == [[]] and b.dropped == [("first", "slot")]


def test_a_newcomer_the_cap_refuses_is_not_asked_about():
    b = Board(1)
    b.admit("a", "first")
    asked = []
    assert b.slots.admit("b", lambda why: None, lambda: asked.append(1) or True) is None
    assert not asked and not b.dropped
