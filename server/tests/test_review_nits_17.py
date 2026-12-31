# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Independent tests for PR #17: a quick_session_started notice that is still retrying is settled as `dropped` before QUICK_END."""
from __future__ import annotations

import asyncio
import json
import logging

import httpx
import pytest

from it_support import notify, quick
from it_support.notify import Event, Notifier
from conftest import run
from test_quick import launch, live_session, journal_of, qenv, until  # noqa: F401  (qenv is a fixture)

EV = Event("unit_event", "op-1", "Alice", "hello", {})


def scripted(statuses):
    seen: list[httpx.Request] = []

    def handler(req):
        seen.append(req)
        return httpx.Response(statuses[min(len(seen) - 1, len(statuses) - 1)])

    return seen, httpx.MockTransport(handler)


async def _until(pred, timeout=30.0):
    end = asyncio.get_running_loop().time() + timeout
    while not pred():
        assert asyncio.get_running_loop().time() < end, "condition not reached"
        await asyncio.sleep(0.005)


def test_drop_runs_on_done_synchronously_once_with_attempts_so_far():
    done: list = []

    async def go():
        seen, tr = scripted([500])
        n = Notifier("http://h.test/x", transport=tr, retry_delays_s=(0, 5, 5))
        assert await n.notify(EV, key="a", on_done=lambda r, a: done.append((r, a))) == "retrying"
        assert n.drop("a") is True
        assert done == [("dropped", 1)]
        assert n.drop("a") is False
        await asyncio.sleep(0.05)
        assert not n._tasks
        await n.aclose()
        return seen
    seen = run(go())
    assert done == [("dropped", 1)] and len(seen) == 1


def test_drop_after_some_retries_reports_the_attempts_made():
    done: list = []

    async def go():
        seen, tr = scripted([500])
        n = Notifier("http://h.test/x", transport=tr, retry_delays_s=(0, 0.01, 60))
        await n.notify(EV, key="a", on_done=lambda r, a: done.append((r, a)))
        await _until(lambda: n._pending["a"].attempts == 2)  # counted, not only seen: an attempt still in flight is not reported
        assert n.drop("a") is True
        await n.aclose()
        return seen
    seen = run(go())
    assert done == [("dropped", 2)] and len(seen) == 2


def test_drop_only_affects_its_own_key_and_non_retrying_notices():
    done: dict = {"a": [], "b": [], "ok": []}

    async def go():
        seen, tr = scripted([500])
        n = Notifier("http://h.test/x", transport=tr, retry_delays_s=(0, 0.05, 0.05))
        await n.notify(EV, key="a", on_done=lambda r, a: done["a"].append((r, a)))
        await n.notify(EV, key="b", on_done=lambda r, a: done["b"].append((r, a)))
        assert n.drop("a") is True
        await _until(lambda: not n._tasks)
        await n.aclose()
        _, tr2 = scripted([200])
        n2 = Notifier("http://h.test/x", transport=tr2, retry_delays_s=(0, 0.05))
        assert await n2.notify(EV, key="k", on_done=lambda r, a: done["ok"].append((r, a))) == "ok"
        assert n2.drop("k") is False
        await n2.aclose()
    run(go())
    assert done["a"] == [("dropped", 1)] and done["b"] == [("failed", 3)] and done["ok"] == []


class Gated:
    """An ASYNC handler: the n-th request (1-based) in `blocked` waits on `gate[n]` (so a drop() can land while its POST is in
    flight), then answers `statuses[n-1]` (the last one repeats); `entered[n]` is set when the request has arrived."""

    def __init__(self, statuses, blocked=()):
        self.statuses = statuses
        self.gate = {n: asyncio.Event() for n in blocked}
        self.entered = {n: asyncio.Event() for n in blocked}
        self.seen: list[httpx.Request] = []

    async def __call__(self, req):
        self.seen.append(req)
        n = len(self.seen)
        if n in self.gate:
            self.entered[n].set()
            await self.gate[n].wait()
        return httpx.Response(self.statuses[min(n - 1, len(self.statuses) - 1)])

    def notifier(self, delays=(0, 0.01, 60)):
        return Notifier("http://h.test/x", transport=httpx.MockTransport(self), retry_delays_s=delays)


async def _wait(ev):
    await asyncio.wait_for(ev.wait(), 3)


@pytest.mark.parametrize("answer", [500, 200])
def test_drop_during_the_first_attempt_settles_dropped_at_once_and_starts_no_retry(answer):
    done: list = []

    async def go():
        g = Gated([answer], blocked=(1,))
        n = g.notifier()
        t = asyncio.ensure_future(n.notify(EV, key="a", on_done=lambda r, a: done.append((r, a))))
        await _wait(g.entered[1])
        assert n.drop("a") is True
        assert done == [("dropped", 0)]               # the attempt in flight has not returned: not counted
        g.gate[1].set()
        assert await asyncio.wait_for(t, 3) == "dropped"
        await asyncio.sleep(0.05)
        assert not n._tasks and not n._pending and len(g.seen) == 1
        assert n.drop("a") is False
        await n.aclose()
    run(go())
    assert done == [("dropped", 0)]


def test_drop_during_a_retry_attempt_reports_dropped_with_the_returned_attempts_only():
    done: list = []

    async def go():
        g = Gated([500, 200], blocked=(2,))
        n = g.notifier()
        assert await n.notify(EV, key="a", on_done=lambda r, a: done.append((r, a))) == "retrying"
        await _wait(g.entered[2])
        assert n.drop("a") is True
        assert done == [("dropped", 1)]               # the second attempt is in flight: only the first has returned
        g.gate[2].set()
        await asyncio.sleep(0.05)
        assert not n._tasks and not n._pending and len(g.seen) == 2
        assert n.drop("a") is False
        await n.aclose()
    run(go())
    assert done == [("dropped", 1)]


def test_2xx_on_the_first_attempt_then_drop_reports_nothing_more():
    done: list = []

    async def go():
        g = Gated([200], blocked=(1,))
        n = g.notifier()
        t = asyncio.ensure_future(n.notify(EV, key="a", on_done=lambda r, a: done.append((r, a))))
        await _wait(g.entered[1])
        g.gate[1].set()
        assert await asyncio.wait_for(t, 3) == "ok"   # reported by the return value, never by on_done
        assert n.drop("a") is False and not n._pending
        await n.aclose()
    run(go())
    assert done == []


def test_2xx_on_a_retry_then_drop_reports_ok_once():
    done: list = []

    async def go():
        g = Gated([500, 200], blocked=(2,))
        n = g.notifier()
        assert await n.notify(EV, key="a", on_done=lambda r, a: done.append((r, a))) == "retrying"
        await _wait(g.entered[2])
        g.gate[2].set()
        await _wait_for_done(done)
        assert done == [("ok", 2)]
        assert n.drop("a") is False
        await asyncio.sleep(0.02)
        assert not n._tasks and not n._pending
        await n.aclose()
    run(go())
    assert done == [("ok", 2)]


async def _wait_for_done(done):
    end = asyncio.get_running_loop().time() + 3
    while not done:
        assert asyncio.get_running_loop().time() < end
        await asyncio.sleep(0.005)


def test_still_relevant_false_after_a_failed_first_attempt_is_dropped_without_a_retry_task():
    done: list = []

    async def go():
        seen, tr = scripted([500])
        n = Notifier("http://h.test/x", transport=tr, retry_delays_s=(0, 60, 60))
        r = await n.notify(EV, key="a", still_relevant=lambda: False, on_done=lambda r, a: done.append((r, a)))
        assert r == "dropped" and not n._tasks and not n._pending and len(seen) == 1
        await n.aclose()
    run(go())
    assert done == [("dropped", 1)]


def test_quick_session_ending_during_the_first_post_journals_one_dropped_notice_before_quick_end(qenv, monkeypatch):
    monkeypatch.setattr(notify, "RETRY_DELAYS_S", (0, 30, 30))
    started, gate = asyncio.Event(), asyncio.Event()

    async def go():
        n = qenv.relay.notifier
        real = n._attempt
        calls: list[int] = []

        async def blocked_attempt(event, delivery_id, k):
            calls.append(k)
            if k == 1:
                started.set()
                await gate.wait()
                return notify._RETRY                    # the first attempt then fails in a retryable way
            return await real(event, delivery_id, k)
        monkeypatch.setattr(n, "_attempt", blocked_attempt)
        d, pc_id, _ = await launch(qenv)
        s = await live_session(qenv, pc_id)
        await asyncio.wait_for(started.wait(), 6)
        await qenv.relay.sessions.end(s, "relay", "test_end")   # lands during the inline first POST
        lines = _lines(qenv, pc_id)
        n_idx = [i for i, ln in enumerate(lines) if "QUICK_NOTIFY" in ln]
        e_idx = [i for i, ln in enumerate(lines) if "QUICK_END" in ln]
        assert len(n_idx) == 1 and len(e_idx) == 1 and n_idx[0] < e_idx[0], lines
        assert "result=dropped attempts=0" in lines[n_idx[0]]
        gate.set()
        await asyncio.sleep(0.2)
        j = journal_of(qenv, pc_id)
        assert j.count("QUICK_NOTIFY") == 1 and j.count("QUICK_END") == 1 and not n._tasks and not n._pending
        assert calls == [1]
        await d.close()
    run(go())


def test_aclose_still_reports_nothing_and_drop_after_it_is_false():
    done: list = []

    async def go():
        _, tr = scripted([500])
        n = Notifier("http://h.test/x", transport=tr, retry_delays_s=(0, 5, 5))
        await n.notify(EV, key="a", on_done=lambda r, a: done.append((r, a)))
        await n.aclose()
        assert n.drop("a") is False
    run(go())
    assert done == []


def test_still_relevant_false_still_drops_at_next_attempt():
    done: list = []

    async def go():
        seen, tr = scripted([500])
        n = Notifier("http://h.test/x", transport=tr, retry_delays_s=(0, 0.02, 0.02))
        await n.notify(EV, still_relevant=lambda: False, on_done=lambda r, a: done.append((r, a)))
        await asyncio.sleep(0.2)
        await n.aclose()
        return seen
    assert len(run(go())) == 1 and done == [("dropped", 1)]


def _lines(env, pc_id):
    return journal_of(env, pc_id).splitlines()


def test_session_end_settles_the_pending_notice_before_quick_end(qenv, monkeypatch, caplog):
    monkeypatch.setattr(notify, "RETRY_DELAYS_S", (0, 30, 30))
    qenv.hook.state.notify_status = 503
    caplog.set_level(logging.INFO, logger="support.audit")

    async def go():
        d, pc_id, _ = await launch(qenv)
        s = await live_session(qenv, pc_id)
        await until(lambda: len(qenv.notes) >= 1 and qenv.relay.notifier._tasks)
        await qenv.relay.sessions.end(s, "relay", "test_end")
        lines = _lines(qenv, pc_id)
        n_idx = [i for i, ln in enumerate(lines) if "QUICK_NOTIFY" in ln]
        e_idx = [i for i, ln in enumerate(lines) if "QUICK_END" in ln]
        assert len(n_idx) == 1 and len(e_idx) == 1 and n_idx[0] < e_idx[0], lines
        assert "result=dropped attempts=1" in lines[n_idx[0]]
        await asyncio.sleep(0.2)
        assert journal_of(qenv, pc_id).count("QUICK_NOTIFY") == 1
        assert len(qenv.notes) == 1 and not qenv.relay.notifier._tasks
        await d.close()
    run(go())
    audits = [json.loads(r.getMessage()) for r in caplog.records if r.name == "support.audit"]
    qn = [a for a in audits if a["event"] == "quick_notify"]
    assert len(qn) == 1 and qn[0]["result"] == "dropped" and qn[0]["attempts"] == 1


def test_quick_finish_drops_the_pending_notice_before_quick_end(qenv, monkeypatch):
    monkeypatch.setattr(notify, "RETRY_DELAYS_S", (0, 30, 30))
    qenv.hook.state.notify_status = 503

    async def go():
        d, pc_id, _ = await launch(qenv)
        await live_session(qenv, pc_id)
        await until(lambda: len(qenv.notes) >= 1 and qenv.relay.notifier._tasks)
        pc = qenv.relay.store.pc(pc_id)
        await quick.finish(qenv.relay, pc, "test_finish")
        lines = _lines(qenv, pc_id)
        n_idx = [i for i, ln in enumerate(lines) if "QUICK_NOTIFY" in ln]
        e_idx = [i for i, ln in enumerate(lines) if "QUICK_END" in ln]
        assert len(n_idx) == 1 and len(e_idx) == 1 and n_idx[0] < e_idx[0], lines
        assert "result=dropped" in lines[n_idx[0]]
        await quick.finish(qenv.relay, pc, "again")  # idempotent
        await asyncio.sleep(0.1)
        assert journal_of(qenv, pc_id).count("QUICK_NOTIFY") == 1 and journal_of(qenv, pc_id).count("QUICK_END") == 1
        await d.close()
    run(go())


def test_a_notice_that_was_not_retrying_is_untouched_by_the_end(qenv):
    async def go():
        d, pc_id, _ = await launch(qenv)
        s = await live_session(qenv, pc_id)
        await until(lambda: "QUICK_NOTIFY" in journal_of(qenv, pc_id))
        await qenv.relay.sessions.end(s, "relay", "test_end")
        j = journal_of(qenv, pc_id)
        assert j.count("QUICK_NOTIFY") == 1 and "result=ok" in j and "dropped" not in j and j.count("QUICK_END") == 1
        await d.close()
    run(go())
