# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""The relay's limits on background jobs: how often a stall report is fetched, which pictures are kept and for how long, how the final
output is read, and the relay's own end of an overdue job. Against the fake daemon; the numbers are patched where the wait would be long."""
from __future__ import annotations

import asyncio
import base64
import collections
import hashlib
import json
import os
import shutil
import threading
import time

import pytest

from conftest import OP_ALICE, run
from fake_daemon import DEFAULT_FEATURES, jpeg, png, png_head, to_text
from it_support import jobs as jobsmod
from it_support import mcp_push, recorder, sessions as sessionsmod, storage
from it_support.journal import JournalError
from test_jobs import ai_session, job_of, journal_lines, open_as, start, until
from test_mcp_push import post, rpc

FEATURES = DEFAULT_FEATURES + ["job_stall"]
MIB = 1 << 20
NOT_FOUND = mcp_push.RESOURCE_NOT_FOUND


# ------------------------------------------------------------------ helpers

async def stall_session(env, **kw):
    d, pc_id, sid = await ai_session(env, features=FEATURES, **kw)
    d.job_script = {"hold": True}
    return d, pc_id, sid


def asked(d, kind, jid=None):
    """The requests of one type the PC got (for one job)."""
    return [x for x in d.job_requests if x["t"] == kind and (jid is None or x["job_id"] == jid)]


def stall_files(env):
    """The names of the stall pictures on disk, whoever they belong to."""
    return sorted(p.name for p in (env.root / "storage" / "tmp").rglob("stall-*"))


def record_pushes(env, monkeypatch):
    """Every publish of the relay, as (event, job uri, stall_seq)."""
    pushes = []
    real = env.relay.mcp_push.publish

    def publish(uri, meta=None, *args, **kwargs):
        pushes.append(((meta or {}).get(mcp_push.EVENT_META), uri, (meta or {}).get("it-support/stall_seq")))
        return real(uri, meta, *args, **kwargs)
    monkeypatch.setattr(env.relay.mcp_push, "publish", publish)
    return pushes


def events(pushes, jid):
    return [event for event, uri, _ in pushes if uri == f"it-support://job/{jid}"]


async def report_in(env, jid, seq):
    """The report number ``seq`` is the job's current one."""
    await until(lambda: job_of(env, jid).stall is not None and job_of(env, jid).stall["seq"] == seq)
    return job_of(env, jid).stall


async def ended(job):
    await until(lambda: job.done.is_set())


async def finish(env, d, jid):
    job = job_of(env, jid)
    await d._job_end(d.jobs[jid], "exited", exit_code=0)
    await ended(job)
    return job


async def resource(env, uri):
    return (await post(env, rpc("resources/read", {"uri": uri}))).json()


async def document(env, jid):
    """(the job document, the other content items) of a resources/read."""
    items = (await resource(env, f"it-support://job/{jid}"))["result"]["contents"]
    return json.loads(items[0]["text"]), items[1:]


def shot_uri(jid, seq, index=0):
    return f"it-support://job/{jid}/stall/{seq}/shot/{index}.png"


async def status(env, jid):
    r = await env.tool("support_job_status", {"job_id": jid})
    assert not r["isError"], r["text"]
    return r["data"]


def history(job):
    return [(h["event"], h["stall_seq"]) for h in job.stall_history]


class Clock:
    """Stands in for the ``time`` module of jobs.py: real time, shifted by what the test sets."""

    def __init__(self):
        self.wall = 0.0
        self.mono = 0.0

    def time(self):
        return time.time() + self.wall

    def monotonic(self):
        return time.monotonic() + self.mono

    def __getattr__(self, name):
        return getattr(time, name)


Usage = collections.namedtuple("Usage", "total used free")


def fake_disks(monkeypatch, free):
    """``shutil.disk_usage`` answers by the directory: ``free`` maps a root to its free bytes (or an exception) and is read live."""
    real = shutil.disk_usage

    def disk_usage(path):
        p = os.path.abspath(path)
        for root, value in free.items():
            if p == root or p.startswith(root + os.sep):
                if isinstance(value, Exception):
                    raise value
                return Usage(1 << 40, (1 << 40) - value, value)
        return real(path)
    monkeypatch.setattr(shutil, "disk_usage", disk_usage)


def test_the_limits_have_their_values():
    assert jobsmod.STALL_REPORT_EVERY_S == 30 and jobsmod.MAX_STALL_SEQ == 999_999
    assert jobsmod.FINISHED_SHOTS_BYTES == 64 * MIB and jobsmod.MAX_STALL_SHOTS == 2
    assert jobsmod.MAX_CAPTURE_BYTES == 2 * MIB and jobsmod.PAGE_BYTES == 262144 and jobsmod.MAX_OUTPUT_PAGES == 32
    assert jobsmod.OUTPUT_FETCH_S == 120 and jobsmod.JOB_DEADLINE_SLACK_S == 120 and jobsmod.STALL_FETCH_GRACE_S == 45


# ------------------------------------------------------------------ how often a report is fetched

def test_reports_of_a_job_are_spaced_and_only_the_newest_waits(env, monkeypatch):
    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        pushes = record_pushes(env, monkeypatch)
        await d.stall_job(jid)
        await report_in(env, jid, 1)
        for _ in range(3):
            await d.stall_job(jid)
        await until(lambda: job_of(env, jid).stall_seen == 4)
        await asyncio.sleep(0.4)
        job = job_of(env, jid)
        assert job.stall_pending == 4 and job.stall["seq"] == 1
        assert [x["stall_seq"] for x in asked(d, "job_report")] == [1] and len(asked(d, "job_shot")) == 1
        assert len(journal_lines(env, "JOB_STALL")) == 1 and events(pushes, jid) == ["stalled"]
        await d.close()
    run(go())


def test_the_waiting_report_is_fetched_after_the_pause(env, monkeypatch):
    monkeypatch.setattr(jobsmod, "STALL_REPORT_EVERY_S", 1.0)

    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        pushes = record_pushes(env, monkeypatch)
        for _ in range(3):
            await d.stall_job(jid)
        await report_in(env, jid, 3)
        await until(lambda: len(events(pushes, jid)) == 2)
        assert [x["stall_seq"] for x in asked(d, "job_report")] == [1, 3]
        assert [seq for _, _, seq in pushes] == [1, 3]
        assert job_of(env, jid).stall_pending is None and len(journal_lines(env, "JOB_STALL")) == 2
        await d.close()
    run(go())


def test_a_report_a_minute_later_is_handled_at_once_and_their_number_is_not_capped(env, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(jobsmod, "time", clock)

    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        pushes = record_pushes(env, monkeypatch)
        for seq in range(1, 9):
            await d.stall_job(jid)
            await report_in(env, jid, seq)
            await d.resume_job(jid)
            await until(lambda: job_of(env, jid).resumed_seen == seq and not job_of(env, jid).stalled)
            clock.mono += 60  # a new idle minute on the PC
        await until(lambda: len(events(pushes, jid)) == 8)
        assert [x["stall_seq"] for x in asked(d, "job_report")] == list(range(1, 9))
        await until(lambda: len(history(job_of(env, jid))) == 16)
        assert history(job_of(env, jid))[:4] == [("stalled", 1), ("resumed", 1), ("stalled", 2), ("resumed", 2)]
        await d.close()
    run(go())


def test_resumed_while_the_report_is_in_flight(env, monkeypatch):
    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        pushes = record_pushes(env, monkeypatch)
        d.job_report_gate = gate = asyncio.Event()
        await d.stall_job(jid)
        await until(lambda: asked(d, "job_report"))
        await d.resume_job(jid)
        await until(lambda: job_of(env, jid).resumed_seen == 1)
        gate.set()
        await report_in(env, jid, 1)
        await until(lambda: len(history(job_of(env, jid))) == 2 and events(pushes, jid))
        job = job_of(env, jid)
        assert history(job) == [("stalled", 1), ("resumed", 1)] and job.stalled is False
        st = await status(env, jid)
        assert st["stalled"] is False and st["stall"]["open"] is False and st["stall"]["stall_seq"] == 1
        doc, _ = await document(env, jid)
        assert doc["stall"]["open"] is False and [h["event"] for h in doc["stall"]["history"]] == ["stalled", "resumed"]
        await d.close()
    run(go())


def test_resumed_while_the_report_waits(env, monkeypatch):
    monkeypatch.setattr(jobsmod, "STALL_REPORT_EVERY_S", 2.0)

    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        await d.stall_job(jid)
        await report_in(env, jid, 1)
        await d.resume_job(jid)
        await d.stall_job(jid)
        await d.resume_job(jid)
        await until(lambda: job_of(env, jid).resumed_seen == 2)
        assert job_of(env, jid).stall_seen == 2
        await report_in(env, jid, 2)
        await until(lambda: len(history(job_of(env, jid))) == 4)
        job = job_of(env, jid)
        assert history(job) == [("stalled", 1), ("resumed", 1), ("stalled", 2), ("resumed", 2)] and job.stalled is False
        times = [h["at"] for h in job.stall_history]
        assert times == sorted(times)  # a report that waited keeps the time its event arrived
        assert (await status(env, jid))["stall"]["open"] is False
        await d.close()
    run(go())


def test_repeated_resumed_events_give_one_history_entry(env):
    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        await d.stall_job(jid)
        await report_in(env, jid, 1)
        for _ in range(20):
            await d.resume_job(jid)
        job = await finish(env, d, jid)  # sent after them: they are all handled by now
        assert history(job) == [("stalled", 1), ("resumed", 1)]
        await d.close()
    run(go())


def test_a_job_that_ends_with_a_waiting_report_settles_without_delay(env):
    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        await d.stall_job(jid)
        await report_in(env, jid, 1)
        await d.resume_job(jid)
        await d.stall_job(jid)
        await until(lambda: job_of(env, jid).stall_seen == 2)
        t0 = time.monotonic()
        job = await finish(env, d, jid)
        assert time.monotonic() - t0 < 10
        assert job.state == "exited" and job.output_available is True
        assert job.stall_pending is None and job.stall["seq"] == 1 and [x["stall_seq"] for x in asked(d, "job_report")] == [1]
        await d.close()
    run(go())


def test_a_slow_report_is_cancelled_before_the_output_is_fetched(env, monkeypatch):
    monkeypatch.setattr(jobsmod, "STALL_FETCH_GRACE_S", 0.4)

    async def go():
        d, pc_id, sid = await stall_session(env)
        d.job_script = {"hold": True, "stdout": "done\n"}
        jid = (await start(env, sid))["job_id"]
        pushes = record_pushes(env, monkeypatch)
        d.job_shot_gate, d.job_shot_gate_index = asyncio.Event(), 1
        await d.stall_job(jid, shots=[png(40, 30), png(80, 60)])
        await until(lambda: len(asked(d, "job_shot")) == 2)
        await until(lambda: stall_files(env) == [f"stall-{jid}-1-0.png"])
        job = await finish(env, d, jid)
        assert job.state == "exited" and job.output_available is True and job.stdout.text() == "done\n"
        assert job.stall is None
        await until(lambda: stall_files(env) == [])
        d.job_shot_gate.set()  # the late picture changes nothing
        await asyncio.sleep(0.4)
        assert job.stall is None and stall_files(env) == [] and events(pushes, jid) == ["finished"]
        await d.close()
    run(go())


def test_stall_seq_outside_the_range_is_ignored(env):
    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        for bad in (0, -1, 1_000_000, True, "1", 1.0, None):
            await d.send({"t": "job_event", "session_id": sid, "job_id": jid, "seq": 5, "event": "stalled", "stall_seq": bad, "windows": 1, "at": 1})
        await d.stall_job(jid, seq=999_999)
        await report_in(env, jid, 999_999)
        assert [x["stall_seq"] for x in asked(d, "job_report")] == [999_999]
        assert (await resource(env, shot_uri(jid, 999_999)))["result"]["contents"][0]["mimeType"] == "image/png"
        await d.close()
    run(go())


# ------------------------------------------------------------------ which pictures are kept

def test_only_the_pictures_of_the_latest_report_are_kept(env, monkeypatch):
    monkeypatch.setattr(jobsmod, "STALL_REPORT_EVERY_S", 0)

    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        await d.stall_job(jid, shots=[png(10, 10), png(11, 11)])
        await report_in(env, jid, 1)
        first = [f"stall-{jid}-1-0.png", f"stall-{jid}-1-1.png"]
        assert stall_files(env) == first
        d.job_shot_gate, d.job_shot_gate_index = asyncio.Event(), 1
        await d.stall_job(jid, shots=[png(20, 20), png(21, 21)])
        await until(lambda: f"stall-{jid}-2-0.png" in stall_files(env) and len(asked(d, "job_shot")) == 4)
        assert stall_files(env)[:2] == first  # the older files stay while the newer report is not complete
        d.job_shot_gate.set()
        await report_in(env, jid, 2)
        await until(lambda: stall_files(env) == [f"stall-{jid}-2-0.png", f"stall-{jid}-2-1.png"])
        shots = (await status(env, jid))["stall"]["shots"]
        assert [(env.root / x["executor_path"]).read_bytes() for x in shots] == [png(20, 20), png(21, 21)]
        assert (await resource(env, shot_uri(jid, 1)))["error"]["code"] == NOT_FOUND
        await d.close()
    run(go())


def test_files_go_when_the_job_is_forgotten(env):
    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        await d.stall_job(jid)
        await report_in(env, jid, 1)
        job = await finish(env, d, jid)
        assert stall_files(env) == [f"stall-{jid}-1-0.png"]  # readable after the end
        job.ended_at = time.time() - jobsmod.RETENTION_S - 5
        await until(lambda: job_of(env, jid) is None and stall_files(env) == [])
        await d.close()
    run(go())


def test_files_go_when_the_per_operator_limit_drops_the_job(env, monkeypatch):
    monkeypatch.setattr(jobsmod, "MAX_FINISHED_PER_OPERATOR", 1)

    async def go():
        d, pc_id, sid = await stall_session(env)
        a = (await start(env, sid))["job_id"]
        await d.stall_job(a)
        await report_in(env, a, 1)
        await finish(env, d, a)
        b = (await start(env, sid))["job_id"]
        await d.stall_job(b)
        await report_in(env, b, 1)
        await finish(env, d, b)
        await until(lambda: job_of(env, a) is None and stall_files(env) == [f"stall-{b}-1-0.png"])
        await d.close()
    run(go())


def test_finished_jobs_of_a_pc_share_one_picture_budget(env, monkeypatch):
    pic_a, pic_b, pic_c = png_head(40, 30, 1000), png_head(41, 30, 1000), png_head(42, 30, 1000)
    monkeypatch.setattr(jobsmod, "FINISHED_SHOTS_BYTES", len(pic_a) + 10)

    async def go():
        other, other_pc, other_sid = await stall_session(env)
        c = (await start(env, other_sid))["job_id"]
        await other.stall_job(c, shots=[pic_c])
        await report_in(env, c, 1)
        await finish(env, other, c)

        d, pc_id, sid = await stall_session(env)
        a = (await start(env, sid))["job_id"]
        await d.stall_job(a, shots=[pic_a])
        await report_in(env, a, 1)
        await finish(env, d, a)
        assert f"stall-{a}-1-0.png" in stall_files(env)
        r = await env.tool("support_session_close", {"session_id": sid})
        assert not r["isError"], r["text"]

        sid2 = (await open_as(env, OP_ALICE, pc_id, kind="ai"))["session_id"]  # the budget is the PC's, over its sessions
        b = (await start(env, sid2))["job_id"]
        await d.stall_job(b, shots=[pic_b])
        await report_in(env, b, 1)
        await finish(env, d, b)
        await until(lambda: stall_files(env) == sorted([f"stall-{b}-1-0.png", f"stall-{c}-1-0.png"]))

        assert job_of(env, a).stall["shots"] == [] and job_of(env, a).stall["removed"]
        doc, items = await document(env, a)
        assert items == [] and doc["stall"]["shots"] == [] and doc["stall"]["pictures_removed"].startswith("removed:")
        assert doc["stall"]["windows"]  # the report itself stays
        st = await status(env, a)
        assert st["stall"]["shots"] == [] and st["stall"]["pictures_removed"] == doc["stall"]["pictures_removed"]
        assert (await resource(env, shot_uri(a, 1)))["error"]["code"] == NOT_FOUND
        for jid, pic in ((b, pic_b), (c, pic_c)):
            doc, items = await document(env, jid)
            assert base64.b64decode(items[0]["blob"]) == pic and "pictures_removed" not in doc["stall"]
        await d.close()
        await other.close()
    run(go())


def test_a_running_jobs_pictures_are_never_removed_for_room(env, monkeypatch):
    monkeypatch.setattr(jobsmod, "FINISHED_SHOTS_BYTES", 1)

    async def go():
        d, pc_id, sid = await stall_session(env)
        running = (await start(env, sid))["job_id"]
        done = (await start(env, sid))["job_id"]
        await d.stall_job(running)
        await report_in(env, running, 1)
        await d.stall_job(done)
        await report_in(env, done, 1)
        await finish(env, d, done)
        await until(lambda: stall_files(env) == [f"stall-{running}-1-0.png"])
        assert len(job_of(env, running).stall["shots"]) == 1 and not job_of(env, running).stall["removed"]
        assert (await resource(env, shot_uri(running, 1)))["result"]["contents"][0]["mimeType"] == "image/png"
        await finish(env, d, running)  # now it is a finished job like any other
        await until(lambda: stall_files(env) == [])
        assert job_of(env, running).stall["shots"] == [] and job_of(env, running).stall["removed"]
        await d.close()
    run(go())


@pytest.mark.parametrize("forgotten", [False, True], ids=["job-kept", "job-forgotten"])
def test_a_picture_that_arrives_after_the_job_is_over(env, monkeypatch, forgotten):
    monkeypatch.setattr(jobsmod, "FINISHED_SHOTS_BYTES", 1)

    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        pushes = record_pushes(env, monkeypatch)
        d.job_shot_gate = asyncio.Event()
        await d.stall_job(jid)
        await until(lambda: asked(d, "job_shot"))
        job = job_of(env, jid)
        r = await env.tool("support_session_close", {"session_id": sid, "kill_jobs": True})
        assert not r["isError"], r["text"]
        await ended(job)
        if forgotten:
            job.ended_at = time.time() - jobsmod.RETENTION_S - 5
            await until(lambda: job_of(env, jid) is None)
        d.job_shot_gate.set()
        await until(lambda: job.stall_task.done())
        await until(lambda: stall_files(env) == [])
        assert job.stall is None or job.stall["shots"] == []
        assert "stalled" not in events(pushes, jid)
        await d.close()
    run(go())


def test_two_shots_with_the_same_index_keep_one(env):
    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        pic = png(40, 30)
        meta = {"index": 0, "station": "WinSta0", "desktop": "Default", "w": 40, "h": 30, "size": len(pic), "sha256": hashlib.sha256(pic).hexdigest()}
        await d.stall_job(jid, shots=[pic, pic], report_extra={"shots": [meta, meta]})
        st = await report_in(env, jid, 1)
        assert [x["index"] for x in st["shots"]] == [0] and "same index" in st["report"]["shot_error"]
        assert len(asked(d, "job_shot")) == 1 and stall_files(env) == [f"stall-{jid}-1-0.png"]
        await d.close()
    run(go())


@pytest.mark.parametrize("declared, requests", [(10, 1), (0, 0)], ids=["more-than-declared", "no-size"])
def test_the_declared_size_is_the_transfer_limit(env, declared, requests):
    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        meta = {"index": 0, "station": "WinSta0", "desktop": "Default", "w": 40, "h": 30, "size": declared, "sha256": ""}
        await d.stall_job(jid, report_extra={"shots": [meta]})
        st = await report_in(env, jid, 1)
        assert st["shots"] == [] and st["report"]["shot_error"].startswith("unavailable:")
        if not declared:
            assert st["report"]["shot_error"] == "unavailable: the report gives no picture size"
        assert len(asked(d, "job_shot")) == requests and len(journal_lines(env, "SCREENSHOT")) == requests
        assert stall_files(env) == []
        await d.close()
    run(go())


def test_one_picture_at_a_time_in_a_session(env):
    async def go():
        d, pc_id, sid = await stall_session(env)
        a = (await start(env, sid))["job_id"]
        b = (await start(env, sid))["job_id"]
        d.job_shot_gate = gate = asyncio.Event()
        await d.stall_job(a)
        await d.stall_job(b)
        await until(lambda: len(journal_lines(env, "JOB_STALL")) == 2 and asked(d, "job_shot"))
        await asyncio.sleep(0.5)
        assert len(asked(d, "job_shot")) == 1
        assert len(journal_lines(env, "SCREENSHOT")) == 1  # a picture is journaled right before it is asked for

        other, other_pc, other_sid = await stall_session(env)  # another session does not wait for this one
        c = (await start(env, other_sid))["job_id"]
        await other.stall_job(c)
        assert len((await report_in(env, c, 1))["shots"]) == 1

        gate.set()
        for jid in (a, b):
            assert len((await report_in(env, jid, 1))["shots"]) == 1
        assert len(asked(d, "job_shot")) == 2
        await d.close()
        await other.close()
    run(go())


def test_picture_size_comes_from_the_png_header(env):
    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        await d.stall_job(jid, shots=[png(80, 60)])  # the report and the answer both say 40x30
        await report_in(env, jid, 1)
        shot = (await status(env, jid))["stall"]["shots"][0]
        assert (shot["width"], shot["height"]) == (80, 60)
        doc, _ = await document(env, jid)
        assert (doc["stall"]["shots"][0]["width"], doc["stall"]["shots"][0]["height"]) == (80, 60)
        await d.close()
    run(go())


NOT_A_PNG = "unavailable: not a PNG"


def too_big(w, h, limit):
    return f"unavailable: a {w}x{h} picture is over the limit of {limit} megapixels"


@pytest.mark.parametrize("data, quick, reason", [
    (jpeg(40, 30, (1, 2, 3)), False, NOT_A_PNG),
    (png_head(40, 30)[:23], False, NOT_A_PNG),
    (png_head(0, 30), False, NOT_A_PNG),
    (png_head(40, 0), False, NOT_A_PNG),
    (png_head(8000, 5001), False, too_big(8000, 5001, 40)),
    (png_head(8000, 5000), False, ""),
    (png_head(6000, 4001), True, too_big(6000, 4001, 24)),
    (png_head(6000, 4000), True, ""),
], ids=["jpeg", "short", "no-width", "no-height", "over-40", "at-40", "quick-over-24", "quick-at-24"])
def test_the_png_header_and_the_pixel_limit(env, data, quick, reason):
    async def go():
        d, pc_id, sid = await stall_session(env)
        if quick:  # what a quick-support session has
            env.relay.sessions.get(sid).max_pixels = recorder.QUICK_MONITOR_MAX_PIXELS
        jid = (await start(env, sid))["job_id"]
        await d.stall_job(jid, shots=[data])
        st = await report_in(env, jid, 1)
        if reason:
            assert st["shots"] == [] and st["report"]["shot_error"] == reason and stall_files(env) == []
            doc, items = await document(env, jid)
            assert items == [] and reason in doc["stall"]["shot_error"]
        else:
            assert len(st["shots"]) == 1 and not st["report"]["shot_error"] and stall_files(env) == [f"stall-{jid}-1-0.png"]
        await d.close()
    run(go())


def test_the_relays_reason_is_added_to_the_one_of_the_pc(env):
    theirs, ours = "unavailable: window 2 is blank", too_big(8000, 5001, 40)

    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        big = png_head(8000, 5001)
        await d.stall_job(jid, shots=[big, big], report_extra={"shot_error": theirs})
        st = await report_in(env, jid, 1)
        assert st["shots"] == [] and st["report"]["shot_error"] == f"{theirs}; {ours}"  # the same reason is named once
        doc, _ = await document(env, jid)
        assert theirs in doc["stall"]["shot_error"] and ours in doc["stall"]["shot_error"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ the disk

def test_low_disk_keeps_the_picture_readable_without_a_file(env_factory, tmp_path, monkeypatch):
    recordings = tmp_path / "recordings"
    env = env_factory(settings={"recordings_dir": str(recordings)})
    monkeypatch.setattr(jobsmod, "STALL_REPORT_EVERY_S", 0)
    storage_root, recordings_root = str(env.settings.storage_dir), str(recordings)
    low, high = 5 * MIB, 1 << 39  # min_free_mb is 1 here: the reserve is 10 MB

    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        pushes = record_pushes(env, monkeypatch)
        free = {storage_root: low, recordings_root: high}
        fake_disks(monkeypatch, free)  # after the open, which looks at the recordings disk itself
        pic = png(40, 30)
        await d.stall_job(jid, shots=[pic])
        await report_in(env, jid, 1)
        await until(lambda: events(pushes, jid) == ["stalled"])
        assert stall_files(env) == []
        shot = (await status(env, jid))["stall"]["shots"][0]
        assert shot["not_saved"] == "not saved: low disk" and "executor_path" not in shot and shot["size"] == len(pic)
        doc, items = await document(env, jid)
        assert doc["stall"]["shots"][0]["not_saved"] == "not saved: low disk"
        assert base64.b64decode(items[0]["blob"]) == pic

        free.update({storage_root: high, recordings_root: low})  # it is the disk of storage_dir that counts
        await d.stall_job(jid, shots=[pic])
        await report_in(env, jid, 2)
        shot = (await status(env, jid))["stall"]["shots"][0]
        assert "not_saved" not in shot and (env.root / shot["executor_path"]).read_bytes() == pic
        await d.close()
    run(go())


def test_an_unmeasurable_disk_is_not_written_to(env, monkeypatch):
    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        fake_disks(monkeypatch, {str(env.settings.storage_dir): OSError("no such device")})
        await d.stall_job(jid)
        await report_in(env, jid, 1)
        shot = (await status(env, jid))["stall"]["shots"][0]
        assert shot["not_saved"] == "not saved: the free disk space could not be measured" and "executor_path" not in shot
        assert stall_files(env) == []
        await d.close()
    run(go())


def test_a_picture_that_cannot_be_written_says_so(env, monkeypatch):
    def fails(*args, **kwargs):
        raise storage.StorageError("cannot write the tmp slot")
    monkeypatch.setattr(storage, "write_tmp", fails)

    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        await d.stall_job(jid)
        await report_in(env, jid, 1)
        shot = (await status(env, jid))["stall"]["shots"][0]
        assert shot["not_saved"] == "not saved: the file could not be written" and "executor_path" not in shot
        assert (await resource(env, shot_uri(jid, 1)))["result"]["contents"][0]["mimeType"] == "image/png"
        await d.close()
    run(go())


def test_the_reserve_is_the_one_of_the_recordings(env, monkeypatch):
    assert recorder.reserve_mb(200) == 2000
    assert jobsmod.reserve_mb is recorder.reserve_mb and sessionsmod.reserve_mb is recorder.reserve_mb
    monkeypatch.setattr(jobsmod, "reserve_mb", lambda min_free_mb: 1)

    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        fake_disks(monkeypatch, {str(env.settings.storage_dir): 5 * MIB})  # under the real reserve, over the patched one
        await d.stall_job(jid)
        await report_in(env, jid, 1)
        assert stall_files(env) == [f"stall-{jid}-1-0.png"]
        await d.close()
    run(go())


# ------------------------------------------------------------------ the files on error paths

def test_files_go_on_a_journal_error(env, monkeypatch):
    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        job = job_of(env, jid)
        pushes = record_pushes(env, monkeypatch)
        real = env.relay.journal.append
        pictures, on_disk = [], []

        def append(*args, **kwargs):
            if args[4] == "SCREENSHOT":
                pictures.append(args)
                if len(pictures) == 2:
                    on_disk.extend(stall_files(env))
                    raise JournalError("disk full")
            return real(*args, **kwargs)
        monkeypatch.setattr(env.relay.journal, "append", append)
        await d.stall_job(jid, shots=[png(10, 10), png(11, 11)])
        await ended(job)
        assert on_disk == [f"stall-{jid}-1-0.png"]
        await until(lambda: stall_files(env) == [])
        assert job.stall is None and "stalled" not in events(pushes, jid)
        await d.close()
    run(go())


def test_files_go_when_the_fetch_is_cancelled_during_the_write(env, monkeypatch):
    monkeypatch.setattr(jobsmod, "STALL_FETCH_GRACE_S", 0.2)
    started, release, written = threading.Event(), threading.Event(), threading.Event()
    real = storage.write_tmp

    def slow(*args, **kwargs):
        started.set()
        release.wait(20)
        try:
            return real(*args, **kwargs)
        finally:
            written.set()
    monkeypatch.setattr(storage, "write_tmp", slow)

    async def go():
        d, pc_id, sid = await stall_session(env)
        jid = (await start(env, sid))["job_id"]
        try:
            await d.stall_job(jid)
            await until(started.is_set)
            job = await finish(env, d, jid)  # neither the relay nor the end of the job waits for the disk
            assert (await status(env, jid))["state"] == "exited"
            assert not written.is_set()
        finally:
            release.set()
        await until(written.is_set)
        await until(lambda: stall_files(env) == [])
        assert job.stall is None
        await d.close()
    run(go())


def test_a_failing_delete_does_not_stop_prune(env, monkeypatch):
    async def go():
        d, pc_id, sid = await stall_session(env)
        jobs, paths = [], []
        for _ in range(3):
            jid = (await start(env, sid))["job_id"]
            await d.stall_job(jid)
            paths.append((await report_in(env, jid, 1))["shots"][0]["path"])
            jobs.append(await finish(env, d, jid))
        storage_dir = env.settings.storage_dir
        tried = []
        with monkeypatch.context() as m:
            def denied(*args, **kwargs):
                tried.append(args)
                raise PermissionError("denied")
            m.setattr(storage.safe_fs, "unlink_beneath", denied)
            for job in jobs:
                job.ended_at = time.time() - jobsmod.RETENTION_S - 5
            await until(lambda: not any(job_of(env, job.job_id) for job in jobs) and len(tried) == 3)
            assert storage.remove_tmp(storage_dir, paths[0]) is False
            assert len(stall_files(env)) == 3
        assert storage.remove_tmp(storage_dir, paths[0]) is True and not (env.root / paths[0]).exists()
        assert storage.remove_tmp(storage_dir, paths[0]) is True  # already gone
        assert len(stall_files(env)) == 2
        await d.close()
    run(go())


# ------------------------------------------------------------------ the final output

@pytest.mark.parametrize("fill", [b"a", b"\xff"], ids=["ascii", "not-utf8"])
def test_the_largest_output_passes_whole(env, fill):
    raw = fill * (2 * MIB)
    text = to_text(raw)

    async def go():
        d, pc_id, sid = await ai_session(env)
        d.job_script = {"hold": True, "stdout": raw, "stderr": raw}
        jid = (await start(env, sid))["job_id"]
        job = await finish(env, d, jid)
        assert job.fetch_error is None and job.output_available is True and job.truncated is False
        for cap in (job.stdout, job.stderr):
            assert cap.total == 2 * MIB and cap.held() == 2 * MIB and cap.text() == text
        st = await status(env, jid)
        assert st["stdout_total"] == st["stderr_total"] == 2 * MIB and st["truncated"] is False and "output_error" not in st
        line = [ln for ln in journal_lines(env, "AI_EXEC") if "phase=end" in ln][0]
        sha = hashlib.sha256(text.encode()).hexdigest()
        assert f"stdout_sha256={sha}" in line and f"stderr_sha256={sha}" in line and "output_incomplete" not in line
        await until(lambda: asked(d, "job_release"))
        await d.close()
    run(go())


def test_an_empty_page_that_moves_forward_does_not_end_a_stream(env):
    raw = bytearray(b"a" * (2 * MIB))
    raw[jobsmod.PAGE_BYTES - 1] = 0xE0  # the first page ends one byte early, so the next ones are shifted by it
    raw[MIB - 1] = 0xA0  # what is left of the head is this one byte, which the agent skips: an empty page
    raw = bytes(raw)
    text = to_text(raw[:MIB - 1]) + to_text(raw[MIB:])

    async def go():
        d, pc_id, sid = await ai_session(env)
        d.job_script = {"hold": True, "stdout": raw}
        jid = (await start(env, sid))["job_id"]
        job = await finish(env, d, jid)
        assert job.fetch_error is None and job.truncated is False
        assert job.stdout.total == 2 * MIB and job.stdout.held() == 2 * MIB - 1 and job.stdout.text() == text
        assert MIB - 1 in [x["offset"] for x in asked(d, "job_output") if x["stream"] == "stdout"]
        await until(lambda: asked(d, "job_release"))
        await d.close()
    run(go())


def test_the_largest_page_of_a_running_job_is_served(env):
    async def go():
        d, pc_id, sid = await ai_session(env)
        d.job_script = {"hold": True, "stdout": b"\xff" * jobsmod.PAGE_BYTES}
        jid = (await start(env, sid))["job_id"]
        r = await env.tool("support_job_output", {"job_id": jid, "max_bytes": jobsmod.PAGE_BYTES})
        assert not r["isError"], r["text"][:300]
        assert r["data"]["next_offset"] == jobsmod.PAGE_BYTES and r["data"]["data"].count("\ufffd") == jobsmod.PAGE_BYTES
        await d.close()
    run(go())


def test_a_longer_output_keeps_head_and_tail(env):
    raw = b"HEAD-" + b"x\xff" * ((5 * MIB - 10) // 2) + b"-TAIL"

    async def go():
        d, pc_id, sid = await ai_session(env)
        d.job_script = {"hold": True, "stdout": raw}
        jid = (await start(env, sid))["job_id"]
        job = await finish(env, d, jid)
        assert job.fetch_error is None and job.truncated is True
        assert job.stdout.total == len(raw) == 5 * MIB and job.stdout.held() == 2 * MIB
        assert job.stdout.head(16384) == to_text(raw[:16384]) and job.stdout.tail(8192) == to_text(raw[-8192:])
        page = job.stdout.read(2 * MIB, 100)  # in the dropped middle
        assert page["gap"] is True and page["offset"] == len(raw) - MIB
        doc, _ = await document(env, jid)
        assert doc["truncated"] is True and "HEAD-" in doc["stdout"] and "-TAIL" in doc["stdout_tail"]
        await d.close()
    run(go())


def page_through(cap, max_bytes):
    got, offset = "", 0
    for _ in range(cap.total + 1):
        page = cap.read(offset, max_bytes)
        got += page["data"]
        assert page["next_offset"] > offset or page["eof"]
        offset = page["next_offset"]
        if page["eof"]:
            break
    return got, offset


def test_offsets_stay_the_streams_own_with_replacement_characters():
    parts = [b"abc " + "привет".encode() + b"\xff\xfe mid ", "мир".encode() + b"\x80 end"]
    cap = jobsmod.Captured()
    start_at = 0
    for raw in parts:
        cap.add(start_at, to_text(raw), len(raw))
        start_at += len(raw)
    cap.total = start_at
    text = "".join(to_text(raw) for raw in parts)
    assert cap.held() == cap.total and cap.text() == text
    got, offset = page_through(cap, 5)
    assert got == text and offset == cap.total
    assert cap.head(1000) == to_text(parts[0]) and cap.tail(1000) == to_text(parts[1])

    real = "a\ufffdb"  # a replacement character that is in the stream itself: three raw bytes
    cap = jobsmod.Captured()
    cap.add(0, real, len(real.encode()))
    cap.total = 5
    assert cap.held() == 5 and cap.text() == real and page_through(cap, 100) == (real, 5)


@pytest.mark.parametrize("raw, has_tail", [
    (b"a" * 16384, False), (b"a" * 16385, True), (b"\xff" * 10000, False), (b"\xff" * 20000, True),
], ids=["ascii-head", "ascii-longer", "replaced-head", "replaced-longer"])
def test_the_resource_has_a_tail_when_the_output_is_longer_than_the_head(env, raw, has_tail):
    async def go():
        d, pc_id, sid = await ai_session(env)
        d.job_script = {"hold": True, "stdout": raw}
        jid = (await start(env, sid))["job_id"]
        await finish(env, d, jid)
        doc, _ = await document(env, jid)
        assert ("stdout_tail" in doc) is has_tail
        await d.close()
    run(go())


def test_stderr_is_read_first_and_an_empty_page_ends_a_stream(env):
    def hook(req, fields):
        if req["stream"] == "stdout":
            return {**fields, "data": "", "offset": req["offset"], "next_offset": req["offset"], "total": 1000, "eof": False}
        return fields

    async def go():
        d, pc_id, sid = await ai_session(env)
        d.job_script = {"hold": True, "stdout": "abc", "stderr": "warn\n"}
        d.job_output_hook = hook
        jid = (await start(env, sid))["job_id"]
        job = await finish(env, d, jid)
        assert [x["stream"] for x in asked(d, "job_output")] == ["stderr", "stdout"]
        assert job.fetch_error is None and job.truncated is True and job.stderr.text() == "warn\n" and job.stdout.held() == 0
        await d.close()
    run(go())


def test_the_page_limit_settles_the_job(env, monkeypatch):
    def hook(req, fields):
        off = req["offset"]
        return {**fields, "data": "x", "offset": off, "next_offset": off + 1, "total": 1000, "gap": False, "eof": False}
    why = "page limit: final output not complete after 32 pages"

    async def go():
        d, pc_id, sid = await ai_session(env)
        d.job_script = {"hold": True}
        d.job_output_hook = hook
        jid = (await start(env, sid))["job_id"]
        pushes = record_pushes(env, monkeypatch)
        job = await finish(env, d, jid)
        assert job.state == "exited" and job.fetch_error == why and job.output_available is False
        assert [x["stream"] for x in asked(d, "job_output")] == ["stderr"] * 32 + ["stdout"] * 32
        assert job.stderr.held() == 32 and job.stdout.held() == 32
        assert why in [ln for ln in journal_lines(env, "AI_EXEC") if "phase=end" in ln][0]
        await until(lambda: events(pushes, jid) == ["finished"])
        await asyncio.sleep(0.3)
        assert not asked(d, "job_release")
        await d.close()
    run(go())


def test_the_time_limit_settles_the_job_with_what_arrived(env, monkeypatch):
    monkeypatch.setattr(jobsmod, "OUTPUT_FETCH_S", 2.0)
    why = "timeout: final output not complete after 2 s"

    def hook(req, fields):
        if req["stream"] != "stdout":
            return fields
        if req["offset"]:
            return None  # the second page never comes
        return {**fields, "data": "first", "offset": 0, "next_offset": 5, "total": 100, "eof": False}

    async def go():
        d, pc_id, sid = await ai_session(env)
        d.job_script = {"hold": True, "stderr": "warn\n"}
        d.job_output_hook = hook
        jid = (await start(env, sid))["job_id"]
        pushes = record_pushes(env, monkeypatch)
        job = await finish(env, d, jid)
        assert job.state == "exited"
        st = await status(env, jid)
        assert st["output_error"] == why and st["output_available"] is False
        line = [ln for ln in journal_lines(env, "AI_EXEC") if "phase=end" in ln][0]
        assert f"output_incomplete={why!r}" in line
        for stream, text in (("stdout", "first"), ("stderr", "warn")):
            r = await env.tool("support_job_output", {"job_id": jid, "stream": stream})
            assert not r["isError"] and text in r["data"]["data"]
        await until(lambda: events(pushes, jid))
        await asyncio.sleep(0.3)
        assert events(pushes, jid) == ["finished"] and not asked(d, "job_release")
        await d.close()
    run(go())


BAD_PAGES = {
    "not-text": lambda req: {"data": 5, "offset": 0, "next_offset": 1},
    "no-data": lambda req: {"data": None, "offset": 0, "next_offset": 0},
    "more-than-its-offsets": lambda req: {"data": "abcd", "offset": 0, "next_offset": 1},
    "oversized": lambda req: {"data": "a" * (3 * 262144 + 1), "offset": 0, "next_offset": 262144},
    "span-over-max-bytes": lambda req: {"data": "a", "offset": 0, "next_offset": req["max_bytes"] + 1},
    "negative-offset": lambda req: {"data": "ab", "offset": -1, "next_offset": 1},
    "bool-offset": lambda req: {"data": "a", "offset": False, "next_offset": 1},
    "text-offset": lambda req: {"data": "a", "offset": "0", "next_offset": 1},
    "next-below-offset": lambda req: {"data": "a", "offset": 5, "next_offset": 3},
    "text-total": lambda req: {"data": "a", "offset": 0, "next_offset": 1, "total": "9"},
}


@pytest.mark.parametrize("bad", list(BAD_PAGES))
def test_a_page_that_does_not_fit_its_offsets_is_refused(env, bad):
    def hook(req, fields):
        if req["stream"] != "stdout":
            return fields
        return {**fields, "total": 10 ** 6, "eof": False, **BAD_PAGES[bad](req)}

    async def go():
        d, pc_id, sid = await ai_session(env)
        d.job_script = {"hold": True, "stdout": "abc", "stderr": "warn\n"}
        d.job_output_hook = hook
        jid = (await start(env, sid))["job_id"]
        # the live read of the running job
        r = await env.tool("support_job_output", {"job_id": jid, "max_bytes": 262144})
        assert r["isError"] and "bad job_output from the PC" in r["text"], r["text"][:300]
        doc, _ = await document(env, jid)
        assert doc["state"] == "running" and doc["stdout"] == "" and "warn" in doc["stderr"]
        # the final fetch
        job = await finish(env, d, jid)
        assert job.state == "exited" and job.fetch_error == "bad job_output from the PC" and job.stdout.held() == 0
        await asyncio.sleep(0.3)
        assert not asked(d, "job_release")
        await d.close()
    run(go())


# ------------------------------------------------------------------ the relay's own deadline

def kill_lines(env, jid):
    return [ln for ln in journal_lines(env, "JOB_KILL") if jid in ln]


def end_lines(env, jid):
    return [ln for ln in journal_lines(env, "AI_EXEC") if "phase=end" in ln and jid in ln]


def test_the_relay_ends_an_overdue_job(env, monkeypatch):
    monkeypatch.setattr(jobsmod, "JOB_DEADLINE_SLACK_S", 0.2)

    async def go():
        d, pc_id, sid = await ai_session(env)
        d.job_script = {"hold": True, "no_event": True, "stdout": "partial\n"}
        pushes = record_pushes(env, monkeypatch)
        jid = (await start(env, sid, timeout_s=1))["job_id"]
        job = job_of(env, jid)
        await ended(job)
        assert job.state == "timed_out" and job.end_reason == "timeout"
        assert job.output_available is True and job.stdout.text() == "partial\n"
        assert [x["reason"] for x in asked(d, "job_kill")] == ["deadline"]
        assert len(kill_lines(env, jid)) == 1 and "by=relay reason=deadline" in kill_lines(env, jid)[0]
        await until(lambda: asked(d, "job_release") and events(pushes, jid))
        await asyncio.sleep(0.4)  # some more watchdog ticks
        assert events(pushes, jid) == ["timed_out"] and len(asked(d, "job_kill")) == 1 and len(end_lines(env, jid)) == 1
        await d.close()
    run(go())


def test_an_event_during_the_relays_kill_is_ignored(env, monkeypatch):
    monkeypatch.setattr(jobsmod, "JOB_DEADLINE_SLACK_S", 0.2)

    async def go():
        d, pc_id, sid = await ai_session(env)
        d.job_script = {"hold": True}  # the PC answers the kill and reports the job as killed
        pushes = record_pushes(env, monkeypatch)
        jid = (await start(env, sid, timeout_s=1))["job_id"]
        job = job_of(env, jid)
        await ended(job)
        await d.send({"t": "job_event", "session_id": sid, "job_id": jid, "seq": 9, "event": "exited", "exit_code": 0, "at": 1})
        await asyncio.sleep(0.4)
        assert job.state == "timed_out" and job.exit_code is None and job.end_reason == "timeout"
        assert events(pushes, jid) == ["timed_out"] and len(end_lines(env, jid)) == 1
        await d.close()
    run(go())


def test_an_unanswered_kill_does_not_hold_the_watchdog(env, monkeypatch):
    monkeypatch.setattr(jobsmod, "JOB_DEADLINE_SLACK_S", 0.2)
    monkeypatch.setattr(jobsmod, "KILL_SEND_S", 6.0)

    async def go():
        d, pc_id, sid = await ai_session(env)
        d.job_script = {"hold": True}
        d.mute_kill = True
        other, other_pc, other_sid = await ai_session(env)
        other.job_script = {"hold": True}
        a = (await start(env, sid, timeout_s=1))["job_id"]
        job_a = job_of(env, a)
        await until(lambda: asked(d, "job_kill"))
        b = (await start(env, other_sid, timeout_s=1))["job_id"]
        job_b = job_of(env, b)
        await ended(job_b)
        assert job_b.state == "timed_out" and job_a.running  # the first kill is still unanswered
        r = await env.tool("support_exec", {"session_id": other_sid, "command": "x"})
        assert not r["isError"], r["text"]
        await ended(job_a)
        assert job_a.state == "timed_out" and len(asked(d, "job_kill")) == 1
        await d.close()
        await other.close()
    run(go())


def test_a_wall_clock_step_does_not_move_the_deadline(env, monkeypatch):
    clock = Clock()
    monkeypatch.setattr(jobsmod, "time", clock)
    monkeypatch.setattr(jobsmod, "JOB_DEADLINE_SLACK_S", 0.2)

    async def go():
        d, pc_id, sid = await ai_session(env)
        d.job_script = {"hold": True}
        jid = (await start(env, sid))["job_id"]
        job = job_of(env, jid)
        deadline = job.deadline
        clock.wall = 3600.0  # forward
        await asyncio.sleep(1.0)  # about ten watchdog ticks
        assert job.running and job.deadline == deadline and not asked(d, "job_kill")
        clock.wall = -3600.0  # back: an overdue job still ends
        late = job_of(env, (await start(env, sid, timeout_s=1))["job_id"])
        await ended(late)
        assert late.state == "timed_out" and job.running
        await d.close()
    run(go())


def test_a_job_reported_in_time_is_not_killed(env, monkeypatch):
    monkeypatch.setattr(jobsmod, "JOB_DEADLINE_SLACK_S", 0.2)

    async def go():
        d, pc_id, sid = await ai_session(env)
        d.job_script = {"delay": 0.05}
        jid = (await start(env, sid, timeout_s=1))["job_id"]
        job = job_of(env, jid)
        await ended(job)
        await asyncio.sleep(2.0)  # past the deadline
        assert job.state == "exited" and job.truncated is False
        assert not asked(d, "job_kill") and not kill_lines(env, jid)
        await d.close()
    run(go())
