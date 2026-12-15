# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Limiter: per-key sliding window, with a bounded key map (expired keys purged, oldest evicted when still over the cap)."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from it_support import app as app_mod
from it_support.app import Limiter


@pytest.fixture()
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(app_mod, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    return now


def test_limits_are_enforced_per_key(clock):
    lim = Limiter(2, 60)
    assert lim.allow("a") and lim.allow("a") and not lim.allow("a")
    assert lim.allow("b")                       # another key has its own window
    assert lim.blocked("a") and not lim.blocked("b") and not lim.blocked("never-seen")
    clock[0] += 61
    assert not lim.blocked("a") and lim.allow("a")


def test_hit_and_blocked_count_without_allow(clock):
    lim = Limiter(3, 600)
    for _ in range(2):
        lim.hit("x")
    assert not lim.blocked("x")
    lim.hit("x")
    assert lim.blocked("x")


def test_blocked_on_unknown_key_does_not_grow_the_map(clock):
    lim = Limiter(1, 60)
    for i in range(100):
        assert not lim.blocked(f"k{i}")
    assert lim._hits == {}


def test_many_distinct_keys_stay_bounded(clock):
    lim = Limiter(1, 60, max_keys=50)
    for i in range(10_000):
        assert lim.allow(f"k{i}")               # every key is new, so each is allowed
        clock[0] += 0.001
        assert len(lim._hits) <= 50
    for i in range(10_000):
        lim.hit(f"h{i}")
        assert len(lim._hits) <= 50


def test_default_cap_is_bounded_for_allow_too(clock):
    lim = Limiter(1, 3600)
    for i in range(lim.max_keys * 2 + 7):
        lim.allow(f"k{i}")
        clock[0] += 0.001
    assert len(lim._hits) <= lim.max_keys


def test_expired_keys_are_purged_before_anything_live_is_evicted(clock):
    lim = Limiter(1, 60, max_keys=10)
    for i in range(10):
        lim.allow(f"old{i}")
    clock[0] += 61                              # all ten have expired but nobody asked for them again
    lim.allow("live")
    assert set(lim._hits) == {"live"}
    clock[0] += 1
    for i in range(8):
        lim.allow(f"n{i}")
    assert "live" in lim._hits and len(lim._hits) == 9


def test_oldest_are_evicted_when_nothing_has_expired(clock):
    lim = Limiter(1, 3600, max_keys=10)
    for i in range(10):
        lim.allow(f"k{i}")
        clock[0] += 1
    lim.allow("new")
    assert len(lim._hits) <= 10 and "new" in lim._hits
    assert "k0" not in lim._hits and "k9" in lim._hits
    assert lim.blocked("k9") and lim.blocked("new")  # the survivors still count


def test_a_key_that_comes_back_is_not_blocked_after_its_window(clock):
    lim = Limiter(1, 60, max_keys=5)
    assert lim.allow("a") and not lim.allow("a")
    clock[0] += 60.5
    assert lim.allow("a")
