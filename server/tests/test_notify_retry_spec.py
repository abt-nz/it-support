# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Spec tests for webhook retries, `delivery_id` and `quick_id` (https://abt.nz/it-support/en/docs/notifications/), written from the spec and not from the code.

Internals used beyond the public API: `Notifier._tasks` (pending retry tasks), `store._db` (the ticket hash of a quick link)."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import re
import time
import uuid

import httpx
import pytest

from it_support import notify, quick
from it_support.notify import Event, Notifier, sign
from conftest import run
from test_quick import launch, live_session, journal_of, qenv, until  # noqa: F401  (qenv is a fixture)

EV = Event("unit_event", "op-1", "Alice", "hello", {"pc": "PC-1"})
SECRET = "spec-secret"


def scripted(statuses):
    """(requests, transport): answers the statuses in order, the last one repeats; "boom" is a transport error."""
    seen: list[httpx.Request] = []

    def handler(req):
        seen.append(req)
        st = statuses[min(len(seen) - 1, len(statuses) - 1)]
        if st == "boom":
            raise httpx.ConnectError("down", request=req)
        return httpx.Response(st)

    return seen, httpx.MockTransport(handler)


async def settle(n: Notifier, timeout: float = 30.0) -> None:
    # long on purpose: a stalled runner must not fail a test
    end = time.monotonic() + timeout
    while n._tasks:
        assert time.monotonic() < end, "retries did not finish"
        await asyncio.sleep(0.01)


async def deliver(statuses, **kw):
    seen, tr = scripted(statuses)
    n = Notifier("http://hook.test/in", SECRET, transport=tr)
    first = await n.notify(EV, **kw)
    await settle(n)
    await n.aclose()
    return first, seen


# ------------------------------------------------------------------ which answers are retried

@pytest.mark.parametrize("status", [500, 502, 503, 599, 408, 429])
def test_retryable_statuses_get_three_attempts(status):
    first, seen = run(deliver([status]))
    assert first == "retrying" and len(seen) == 3


@pytest.mark.parametrize("status", [400, 401, 403, 404, 410, 422, 301, 302])
def test_other_answers_are_final_after_one_attempt(status):
    first, seen = run(deliver([status]))
    assert first == "failed" and len(seen) == 1


def test_transport_errors_are_retried():
    first, seen = run(deliver(["boom"]))
    assert first == "retrying" and len(seen) == 3


def test_a_2xx_is_delivered_at_once_with_no_retry():
    first, seen = run(deliver([204]))
    assert first == "ok" and len(seen) == 1


def test_recovery_on_the_last_attempt_reports_ok_with_the_attempt_count():
    done: list[tuple[str, int]] = []
    first, seen = run(deliver([500, "boom", 200], on_done=lambda r, a: done.append((r, a))))
    assert first == "retrying" and done == [("ok", 3)] and len(seen) == 3


def test_exhausted_retries_report_failed_with_three_attempts():
    done: list[tuple[str, int]] = []
    run(deliver([503], on_done=lambda r, a: done.append((r, a))))
    assert done == [("failed", 3)]


# ------------------------------------------------------------------ delivery_id

def test_delivery_id_is_one_uuid4_across_attempts_in_body_and_header():
    _, seen = run(deliver([500, 500, 200]))
    ids = {json.loads(r.content)["delivery_id"] for r in seen}
    assert len(ids) == 1 and {r.headers["x-it-support-delivery"] for r in seen} == ids
    assert uuid.UUID(next(iter(ids))).version == 4


def test_each_notice_gets_its_own_delivery_id_and_fields_cannot_forge_it():
    async def go():
        seen, tr = scripted([200])
        n = Notifier("http://hook.test/in", transport=tr)
        await n.notify(Event("e", "o", "O", "t", {"delivery_id": "forged"}))
        await n.notify(EV)
        await n.aclose()
        return seen
    a, b = (json.loads(r.content)["delivery_id"] for r in run(go()))
    assert a != b and "forged" not in (a, b) and "delivery_id" in notify._RESERVED


def test_every_attempt_has_a_valid_signature_and_a_timestamp_matching_its_body():
    _, seen = run(deliver([500, 500, 200]))
    for r in seen:
        ts = r.headers["x-it-support-timestamp"]
        assert json.loads(r.content)["ts"] == int(ts) and abs(int(ts) - time.time()) < 10
        assert r.headers["x-it-support-signature"] == sign(SECRET, ts, r.content)


def test_the_envelope_is_unchanged_by_retries():
    _, seen = run(deliver([500, 200]))
    for r in seen:
        b = json.loads(r.content)
        assert b["v"] == 1 and b["event"] == "unit_event" and b["operator"] == {"id": "op-1", "name": "Alice"} and b["pc"] == "PC-1"


# ------------------------------------------------------------------ cancel, still_relevant, callbacks

def test_aclose_cancels_pending_retries_without_a_post_or_on_done(monkeypatch):
    monkeypatch.setattr(notify, "RETRY_DELAYS_S", (0, 5, 5))
    done: list = []

    async def go():
        seen, tr = scripted([500])
        n = Notifier("http://hook.test/in", transport=tr)
        assert await n.notify(EV, on_done=lambda r, a: done.append((r, a))) == "retrying"
        assert len(n._tasks) == 1
        await n.aclose()
        await asyncio.sleep(0.1)
        return seen, n
    seen, n = run(go())
    assert len(seen) == 1 and not done and not n._tasks


def test_still_relevant_false_before_a_retry_drops_the_notice():
    done: list = []
    alive = [True]

    async def go():
        seen, tr = scripted([500])
        n = Notifier("http://hook.test/in", transport=tr)
        assert await n.notify(EV, still_relevant=lambda: alive[0], on_done=lambda r, a: done.append((r, a))) == "retrying"
        alive[0] = False
        await settle(n)
        await n.aclose()
        return seen
    assert len(run(go())) == 1 and done == [("dropped", 1)]


def test_still_relevant_is_asked_before_each_retry():
    asked = []

    def relevant():
        asked.append(1)
        return True
    run(deliver([500], still_relevant=relevant))
    assert len(asked) == 3  # once before the retry task starts (after the failed first attempt), then before each of the 2 retries


def test_raising_callbacks_are_swallowed():
    def boom(*_a):
        raise RuntimeError("callback")
    first, seen = run(deliver([500, 500, 200], still_relevant=boom, on_done=boom))
    assert first == "retrying" and len(seen) == 3


def test_a_single_entry_schedule_means_no_retries(monkeypatch):
    monkeypatch.setattr(notify, "RETRY_DELAYS_S", (0,))
    first, seen = run(deliver([500]))
    assert first == "failed" and len(seen) == 1


def test_the_production_schedule_is_zero_ten_thirty():
    # tests/conftest.py shrinks the delays at run time, so the shipped value is read from the source
    assert re.search(r"^RETRY_DELAYS_S\b[^=\n]*=\s*\(0,\s*10,\s*30\)", inspect.getsource(notify), re.M)


# ------------------------------------------------------------------ logging

def test_retry_logs_carry_no_secret_or_body(caplog):
    caplog.set_level(logging.DEBUG)
    run(deliver([500]))
    out = "\n".join(r.getMessage() for r in caplog.records)
    assert out and SECRET not in out and "hello" not in out and "sha256=" not in out
    assert not any("delivery_id" in r.getMessage() and "{" in r.getMessage() for r in caplog.records)


# ------------------------------------------------------------------ quick support

def test_quick_id_is_in_all_three_quick_events():
    start, failed = inspect.getsource(quick.quick_start), inspect.getsource(quick._open_failed)
    assert start.count("quick_id=qid") == 2 and failed.count('quick_id=quick_id(q["ticket_hash"])') == 1
    src = start + failed
    for ev in ("quick_session_started", "quick_preempted", "quick_open_failed"):
        assert f'"{ev}"' in src
    assert src.count("_notify(relay") == 3  # the three notices, each with the quick id above


def test_quick_notice_carries_the_link_s_quick_id_and_the_ticket_hash_prefix(qenv):
    async def go():
        d, pc_id, link = await launch(qenv)
        await live_session(qenv, pc_id)
        await until(lambda: qenv.notes)
        body = qenv.notes[0]["body"]
        qid = link["quick_id"]
        rows = qenv.relay.store._db.execute("SELECT ticket_hash FROM quick_tickets").fetchall()
        assert body["quick_id"] == qid and [h[0] for h in rows if h[0].startswith(qid)]
        assert uuid.UUID(body["delivery_id"]) and qenv.notes[0]["headers"]["x-it-support-delivery"] == body["delivery_id"]
        await d.close()
    run(go())


def test_quick_notify_journals_the_final_result_once_with_attempts(qenv):
    qenv.hook.state.notify_status = 502

    async def go():
        d, pc_id, _ = await launch(qenv)
        await live_session(qenv, pc_id)
        await until(lambda: "QUICK_NOTIFY" in journal_of(qenv, pc_id))
        await asyncio.sleep(0.2)
        j = journal_of(qenv, pc_id)
        assert j.count("QUICK_NOTIFY") == 1 and "result=failed attempts=3" in j and len(qenv.notes) == 3
        await d.close()
    run(go())


def test_quick_session_started_passes_still_relevant_tracking_the_session_state():
    src = inspect.getsource(quick.quick_start)
    assert re.search(r'still_relevant=lambda:\s*s\.state\s*!=\s*"ended"', src)
    assert "QUICK_NOTIFY" in inspect.getsource(quick._notify) and "attempts=" in inspect.getsource(quick._notify)


# ------------------------------------------------------------------ drop: a pending notice settled at once

def test_drop_settles_a_retrying_notice_once_and_cancels_its_retries(monkeypatch):
    monkeypatch.setattr(notify, "RETRY_DELAYS_S", (0, 0.05, 0.05))
    done: list = []

    async def go():
        seen, tr = scripted([500])
        n = Notifier("http://hook.test/in", transport=tr)
        assert await n.notify(EV, key="k", on_done=lambda r, a: done.append((r, a))) == "retrying"
        assert n.drop("k") is True
        assert done == [("dropped", 1)]  # synchronously, before any retry ran
        assert n.drop("k") is False
        await asyncio.sleep(0.2)
        await n.aclose()
        return seen
    assert len(run(go())) == 1 and done == [("dropped", 1)]


def test_drop_after_the_retry_finished_or_with_an_unknown_key_does_nothing():
    done: list = []

    async def go():
        seen, tr = scripted([500, 200])
        n = Notifier("http://hook.test/in", transport=tr, retry_delays_s=(0, 0.01, 0.01))
        assert await n.notify(EV, key="k", on_done=lambda r, a: done.append((r, a))) == "retrying"
        await settle(n)
        assert n.drop("k") is False and n.drop("nope") is False
        await n.aclose()
    run(go())
    assert done == [("ok", 2)]


def test_drop_after_aclose_reports_nothing():
    done: list = []

    async def go():
        seen, tr = scripted([500])
        n = Notifier("http://hook.test/in", transport=tr, retry_delays_s=(0, 5, 5))
        assert await n.notify(EV, key="k", on_done=lambda r, a: done.append((r, a))) == "retrying"
        await n.aclose()
        assert n.drop("k") is False
    run(go())
    assert done == []


def test_quick_end_journals_a_dropped_notice_before_quick_end(qenv, monkeypatch):
    monkeypatch.setattr(notify, "RETRY_DELAYS_S", (0, 30, 30))
    qenv.hook.state.notify_status = 502

    async def go():
        d, pc_id, _ = await launch(qenv)
        s = await live_session(qenv, pc_id)
        await until(lambda: len(qenv.notes) >= 1 and qenv.relay.notifier._tasks)
        await qenv.relay.sessions.end(s, "relay", "test_end")
        await asyncio.sleep(0.2)
        lines = journal_of(qenv, pc_id).splitlines()
        notify_lines = [i for i, ln in enumerate(lines) if "QUICK_NOTIFY" in ln]
        end_lines = [i for i, ln in enumerate(lines) if "QUICK_END" in ln]
        assert len(notify_lines) == 1 and len(end_lines) == 1 and notify_lines[0] < end_lines[0], lines
        assert "result=dropped attempts=1" in lines[notify_lines[0]]
        assert not qenv.relay.notifier._tasks and len(qenv.notes) == 1
        await d.close()
    run(go())
