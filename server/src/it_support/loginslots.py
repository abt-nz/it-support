# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""How many WebSocket connections may be logging in at once (PROTOCOL.md "Limits before login").

A connection takes a slot when it arrives and its guard (``wsguard``) gives it back at the login or when the connection ends.
When there is no room, the oldest unfinished connection that is older than a login takes is dropped for the newcomer; when
none is that old, the newcomer is refused. The caller's own limiter is asked before anything is dropped. The same class caps the gateway bodies being read (``auth/gate.read_body``)."""
from __future__ import annotations

import time
from typing import Callable

TUNNEL_LOGINS_PER_ADDRESS = 20  # the total for all addresses together is the setting max_preauth
TUNNEL_LOGIN_DROP_AFTER_S = 10.0  # longer than a normal login on a slow line, shorter than hello_timeout_s
VIEWER_LOGINS_MAX = 200
VIEWER_LOGIN_DROP_AFTER_S = 5.0  # a viewer sends one small message as soon as its socket opens


class Slot:
    def __init__(self, pool: "LoginSlots", key: str, since: float, drop: Callable[[str], None]) -> None:
        self.key, self.since = key, since
        self._pool: LoginSlots | None = pool
        self._drop = drop

    def release(self) -> None:
        """Give the slot back; again: nothing."""
        pool, self._pool = self._pool, None
        if pool is not None:
            pool._remove(self)


class LoginSlots:
    def __init__(self, total: int, *, per_key: int | None = None, drop_after_s: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.total, self.per_key, self.drop_after_s = total, per_key, drop_after_s
        self._clock = clock
        self._all: dict[Slot, None] = {}  # insertion ordered: the first one is the oldest
        self._by_key: dict[str, dict[Slot, None]] = {}

    def admit(self, key: str, drop: Callable[[str], None], allow: Callable[[], bool] | None = None) -> Slot | None:
        """A slot for ``key``, or None. ``drop("slot")`` is how this connection is ended if a later one needs its place. A key at
        its own limit only ever takes the place of its own oldest connection. ``allow()`` is asked once, only when there is a place
        to give (room, or an oldest connection that may be dropped) and before that one is dropped; False: None, nothing changed."""
        now = self._clock()
        full: dict[Slot, None] | None = None
        if self.per_key is not None and self.count(key) >= self.per_key:
            full = self._by_key.get(key, {})
        elif len(self._all) >= self.total:
            full = self._all
        oldest: Slot | None = None
        if full is not None:
            oldest = next(iter(full), None)
            if oldest is None or now - oldest.since <= self.drop_after_s:
                return None
        if allow is not None and not allow():
            return None
        if oldest is not None:
            oldest.release()
            oldest._drop("slot")
        slot = Slot(self, key, now, drop)
        self._all[slot] = None
        self._by_key.setdefault(key, {})[slot] = None
        return slot

    def __len__(self) -> int:
        return len(self._all)

    def count(self, key: str) -> int:
        return len(self._by_key.get(key, ()))

    def _remove(self, slot: Slot) -> None:
        del self._all[slot]
        mine = self._by_key[slot.key]
        del mine[slot]
        if not mine:
            del self._by_key[slot.key]
