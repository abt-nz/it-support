# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""100 PCs behind one address all log in after a relay restart, with at most 20 logins unfinished at a time: once against the
real relay, and once in virtual time with the retry timing of the agent (daemon/core/link/link.go)."""
from __future__ import annotations

import asyncio
import heapq
import itertools
import random
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import websockets

from conftest import PROJECT_NUM, run
from fake_daemon import FakeDaemon, Rejected, new_key, pub_b64
from it_support import app as app_mod
from it_support.config import Settings
from it_support.loginslots import TUNNEL_LOGIN_DROP_AFTER_S, TUNNEL_LOGINS_PER_ADDRESS, LoginSlots
from test_prelogin_raw import until

PCS = 100


def test_a_hundred_clients_behind_one_address_all_get_in(env_factory, monkeypatch):
    env = env_factory(settings={"max_tunnels": 1000, "hello_timeout_s": 15.0, "proof_timeout_s": 5.0, "heartbeat_s": 30.0,
                                "dead_after_s": 90.0})
    assert env.settings.handshake_per_min == 120 and env.settings.max_preauth == 200  # the defaults
    daemons = []
    for i in range(PCS):
        sk = new_key()
        pc_id, err = env.relay.store.enroll(machine_id=f"m-{i:03d}", hostname=f"PC{i:03d}", os_info={}, pubkey=pub_b64(sk),
                                            version="261101-test", ip="127.0.0.1")
        assert not err, err
        daemons.append(FakeDaemon(f"{env.ws_base}/tunnel", pc_id, sk, PROJECT_NUM, hostname=f"PC{i:03d}"))

    peak = [0]
    real_admit = LoginSlots.admit

    def admit(self, key, drop):
        slot = real_admit(self, key, drop)
        if self is env.relay.tunnel_slots:
            peak[0] = max(peak[0], len(self))
        return slot
    monkeypatch.setattr(LoginSlots, "admit", admit)
    counted = []
    real_allow = env.relay.handshake_limiter.allow

    def allow(key):
        ok = real_allow(key)
        if ok:
            counted.append(key)
        return ok
    env.relay.handshake_limiter.allow = allow
    rng = random.Random(1)

    async def get_in(d):
        while True:
            try:
                await d.connect()
                return
            except (Rejected, websockets.ConnectionClosed) as ex:  # refused: try again shortly
                assert not isinstance(ex, Rejected) or ex.reason in ("busy", "closed"), ex
                await asyncio.sleep(rng.uniform(0.05, 0.2))

    async def go():
        await asyncio.wait_for(asyncio.gather(*(get_in(d) for d in daemons)), 60)
        assert env.relay.registry.count() == PCS
        assert counted == ["127.0.0.1"] * PCS  # a refusal by the cap is not counted per minute
        assert 0 < peak[0] <= TUNNEL_LOGINS_PER_ADDRESS
        await until(lambda: len(env.relay.tunnel_slots) == 0)
        await asyncio.gather(*(d.close() for d in daemons))
    run(go())


# ------------------------------------------------------------------ the same, with the agent's own timing

LOGIN_TAKES_S = 0.5


def seconds_until_all_in(monkeypatch, outage: float, seed: int) -> float:
    """Every PC loses the relay at 0; it is back at `outage`. Returns the time from then until the last PC is logged in."""
    now = [0.0]
    monkeypatch.setattr(app_mod, "time", SimpleNamespace(monotonic=lambda: now[0], time=time.time))
    slots = LoginSlots(Settings.max_preauth, per_key=TUNNEL_LOGINS_PER_ADDRESS, drop_after_s=TUNNEL_LOGIN_DROP_AFTER_S,
                       clock=lambda: now[0])
    limiter = app_mod.Limiter(Settings.handshake_per_min, 60)
    rng = random.Random(seed)
    events: list = []
    order = itertools.count()
    backoff = [1.0] * PCS
    held: dict[int, object] = {}

    def retry(pc: int) -> None:
        """link.go retryDelay: the backoff, then doubled up to a minute, plus jitter of up to 10 % and 1 s."""
        d = backoff[pc]
        backoff[pc] = min(d * 2, 60.0)
        heapq.heappush(events, (now[0] + d + rng.random() * (d / 10 + 1.0), next(order), "dial", pc))

    for pc in range(PCS):
        retry(pc)
    logged_in = 0
    while logged_in < PCS:
        now[0], _, what, pc = heapq.heappop(events)
        assert now[0] < 3600, f"{logged_in} of {PCS} logged in after an hour"
        if what == "done":
            held.pop(pc).release()
            logged_in += 1
            continue
        if now[0] < outage:
            retry(pc)
            continue
        slot = slots.admit("203.0.113.9", lambda why: pytest.fail("a login in progress was dropped"))
        if slot is not None and not limiter.allow("203.0.113.9"):
            slot.release()
            slot = None
        if slot is None:
            retry(pc)
            continue
        held[pc] = slot
        heapq.heappush(events, (now[0] + LOGIN_TAKES_S, next(order), "done", pc))
    assert len(slots) == 0
    return now[0] - outage


@pytest.mark.parametrize("seed", [1, 2, 3, 4, 5])
@pytest.mark.parametrize("outage, within", [(3.0, 60.0), (30.0, 90.0)])
def test_a_hundred_agents_are_back_soon_after_a_restart(monkeypatch, outage, within, seed):
    assert seconds_until_all_in(monkeypatch, outage, seed) <= within


def test_the_model_uses_the_agents_backoff():
    link = Path(__file__).resolve().parents[2] / "daemon" / "core" / "link" / "link.go"
    text = link.read_text(encoding="utf-8")
    assert "defaultMinBackoff = time.Second" in text and "defaultMaxBackoff = time.Minute" in text
    assert "n := int64(d/10) + int64(time.Second)" in text  # the jitter
