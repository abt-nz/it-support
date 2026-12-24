# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""What the relay takes from a PC (PROTOCOL.md section A): message size and depth after login, the line about a dropped message, the hello and
enrolment fields, the monitor list, a job's start time, and the steps around the end of jobs and the login. Real uvicorn through `env`."""
from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import time
import uuid

import httpx
import pytest

from conftest import PROJECT_NUM, new_daemon, run
from fake_daemon import DEFAULT_FEATURES, FakeDaemon, Rejected, new_key, pub_b64
from it_support import app as srv
from it_support import targets, uia
from test_jobs import job_of, start, until
from test_quick import add_notify_route, issue, publish
from test_quick import ticket_of as quick_ticket_of
from test_requests_surrogates import Clock, ack_of, frame, raiser, record_frames
from test_tools import session

MIB = 1024 * 1024
LIMIT = 256 * 1024
REASONS = ("too_large", "too_deep", "not_json")


def nested(levels: int) -> list:
    """A list that is `levels` containers deep."""
    v: list = []
    for _ in range(levels - 1):
        v = [v]
    return v


def sized(obj: dict, chars: int) -> str:
    """`obj` as JSON text of exactly `chars` characters, filled up with a field nothing reads."""
    base = len(json.dumps({**obj, "pad": ""}))
    out = json.dumps({**obj, "pad": "x" * (chars - base)})
    assert len(out) == chars
    return out


async def barrier(d, got) -> None:
    """Frames of one tunnel are handled in order: once this one has arrived, everything sent before it has been handled."""
    mark = uuid.uuid4().hex
    await d.send({"t": "probe", "barrier": mark})
    await until(lambda: any(m.get("barrier") == mark for m in got))


def drop_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING and any(x in r.getMessage() for x in REASONS)]


def on_answer(d, kind, change):
    """`change(fields)` edits the fake's answer to the requests of type `kind` right before it is sent. Returns the unchanged sender."""
    orig = d._res

    async def res(req, ok=True, **kw):
        if req.get("t") == kind:
            change(kw)
        await orig(req, ok, **kw)
    d._res = res
    return orig


async def run_exec(env, sid, **args) -> dict:
    return await env.tool("support_exec", {"session_id": sid, "command": "whoami", **args}, timeout=60)


# ------------------------------------------------------------------ a dropped message leaves the tunnel up

DROPS = [
    pytest.param(lambda: sized({"t": "probe"}, LIMIT + 1), ("too_large",), id="large"),
    pytest.param(lambda: sized({"t": "res", "id": "nobody", "ok": True}, LIMIT + 1), ("too_large",), id="large_res"),
    pytest.param(lambda: json.dumps({"t": "probe", "v": nested(32)}), ("too_deep",), id="deep"),
    pytest.param(lambda: json.dumps({"t": "res", "id": "nobody", "ok": True, "v": nested(32)}), ("too_deep",), id="deep_res_of_no_request"),
    pytest.param(lambda: "{broken", ("not_json",), id="not_json"),
    pytest.param(lambda: '{"t":"probe","v":' + "[" * 100_000 + "]" * 100_000 + "}", ("too_deep", "not_json"), id="100000_levels"),
]


@pytest.mark.parametrize("raw,reasons", DROPS)
def test_the_tunnel_stays_up_after_a_drop_and_serves_the_next_command(env, caplog, monkeypatch, raw, reasons):
    got = record_frames(monkeypatch)

    async def go():
        d, pc_id, sid = await session(env)
        t = env.relay.registry.get(pc_id)
        caplog.set_level(logging.INFO)
        caplog.clear()
        await barrier(d, got)
        n = len(got)
        await d.ws.send(raw())
        await barrier(d, got)
        assert [m for m in got[n:] if m.get("t") != "pong" and "barrier" not in m] == []
        lines = drop_lines(caplog)
        assert len(lines) == 1 and any(x in lines[0] for x in reasons), lines
        assert env.relay.registry.get(pc_id) is t and t.closed is False and not d.closed.is_set()
        r = await run_exec(env, sid)
        assert not r["isError"], r["text"]
        assert "ok\n" in r["data"]["stdout"]
        await d.close()
    run(go())


def test_the_limit_with_nothing_pending_is_inclusive_and_counts_characters(env, monkeypatch):
    got = record_frames(monkeypatch)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        await d.ws.send(sized({"t": "probe", "n": "at"}, LIMIT))
        await d.ws.send(sized({"t": "probe", "n": "over"}, LIMIT + 1))
        wide = json.dumps({"t": "probe", "n": "wide", "pad": "\u00e9" * (LIMIT - 100)}, ensure_ascii=False)
        assert len(wide) < LIMIT < len(wide.encode())
        await d.ws.send(wide)
        await barrier(d, got)
        assert [m["n"] for m in got if "n" in m] == ["at", "wide"]
        await d.close()
    run(go())


def test_the_drop_line_names_the_size_and_the_limit(env, caplog, monkeypatch):
    got = record_frames(monkeypatch)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        caplog.set_level(logging.INFO)
        caplog.clear()
        await d.ws.send(sized({"t": "probe"}, LIMIT + 4321))
        await barrier(d, got)
        lines = drop_lines(caplog)
        assert len(lines) == 1 and "too_large" in lines[0] and str(LIMIT + 4321) in lines[0] and str(LIMIT) in lines[0], lines
        await d.close()
    run(go())


def test_many_drops_write_one_line_a_minute_without_text_of_the_pc(env, caplog, capsys, monkeypatch):
    got = record_frames(monkeypatch)
    mark = "zq-pc-text-9d31"

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        clock = Clock()
        monkeypatch.setattr(srv, "time", clock)
        caplog.set_level(logging.INFO)
        caplog.clear()
        capsys.readouterr()
        bad = [sized({"t": mark, mark: mark}, LIMIT + 1), "{" + mark, json.dumps({"t": mark, mark: [mark, nested(32)]})]
        for _ in range(10):
            for raw in bad:
                await d.ws.send(raw)
        await barrier(d, got)
        assert len(drop_lines(caplog)) == 1, drop_lines(caplog)
        clock.offset = 61.0
        await d.ws.send(bad[1])
        await barrier(d, got)
        assert len(drop_lines(caplog)) == 2, drop_lines(caplog)
        assert mark not in caplog.text
        assert all(mark not in r.getMessage() and mark not in str(r.args) for r in caplog.records)
        out = capsys.readouterr()
        assert mark not in out.out and mark not in out.err
        await d.close()
    run(go())


# ------------------------------------------------------------------ large answers to a pending request

def exec_payload() -> dict:
    """Both streams at 1 MiB of a character that JSON writes as six."""
    return {"exit_code": 0, "stdout": "\x01" * MIB, "stderr": "\x02" * MIB, "truncated": False, "duration_ms": 1}


def page_payload() -> dict:
    return {"data": "\x01" * 262144, "offset": 0, "next_offset": 262144, "total": 262144, "gap": False, "eof": True}


def list_payload() -> dict:
    return {"entries": [{"name": f"{i:04d}-" + "n" * 100 + ".txt", "dir": False, "size": 12, "mtime": 1700000000} for i in range(5000)]}


def windows_payload() -> list[dict]:
    return [{"pid": 4242, "station": "WinSta0", "desktop": "Default", "title": f"Setup {w}", "class": "#32770", "rect": [10, 20, 400, 300],
             "visible": True, "controls": [{"class": "Static", "text": "x" * 200, "id": k} for k in range(200)]} for w in range(20)]


def report_payload() -> dict:
    return {"report": {"stall_seq": 1, "at": 1700000100, "idle_s": 61, "processes": [], "desktops": [], "windows": windows_payload(), "shots": []}}


def test_a_large_exec_result_arrives_whole(env):
    async def go():
        d, pc_id, sid = await session(env)
        d.exec_result = exec_payload()
        assert len(json.dumps(d.exec_result)) > 12 * MIB
        r = await run_exec(env, sid)
        assert not r["isError"], r["text"][:500]
        assert r["data"]["stdout"].count("\x01") == MIB and r["data"]["stderr"].count("\x02") == MIB
        assert env.relay.registry.get(pc_id) is not None
        await d.close()
    run(go())


def test_a_full_job_output_page_arrives_whole(env):
    async def go():
        d, pc_id, sid = await session(env)
        d.job_script = {"hold": True, "stdout": "\x01" * 262144}
        assert len(json.dumps(d.job_script["stdout"])) > LIMIT
        jid = (await start(env, sid))["job_id"]
        r = await env.tool("support_job_output", {"job_id": jid, "offset": 0, "max_bytes": 262144}, timeout=60)
        assert not r["isError"], r["text"][:500]
        assert r["data"]["data"].count("\x01") == 262144 and r["data"]["next_offset"] == 262144
        await d.close()
    run(go())


def test_a_list_of_5000_files_arrives_whole(env):
    async def go():
        d, pc_id, sid = await session(env)
        payload = list_payload()
        assert len(json.dumps(payload)) > LIMIT
        on_answer(d, "file_list", lambda kw: kw.update(payload))
        r = await env.tool("support_file_list", {"session_id": sid, "path": "C:\\data"}, timeout=60)
        assert not r["isError"], r["text"][:500]
        assert r["data"]["count"] == 5000 and "0000-" in r["data"]["listing"]
        await d.close()
    run(go())


def test_a_large_job_report_arrives(env):
    async def go():
        d, pc_id, sid = await session(env, features=DEFAULT_FEATURES + ["job_stall"])
        d.job_script = {"hold": True}
        jid = (await start(env, sid))["job_id"]
        assert len(json.dumps(windows_payload())) > LIMIT
        await d.stall_job(jid, windows=windows_payload())
        await until(lambda: job_of(env, jid).stall is not None)
        stall = job_of(env, jid).stall
        assert stall["error"] is None, stall["error"]
        assert len(stall["report"]["windows"]) == 20 and len(stall["report"]["windows"][19]["controls"]) == 200
        await d.close()
    run(go())


@pytest.mark.parametrize("payload", [exec_payload, page_payload, list_payload, report_payload], ids=["exec", "job_output", "file_list", "job_report"])
def test_the_same_answer_with_nothing_pending_is_dropped(env, caplog, monkeypatch, payload):
    got = record_frames(monkeypatch)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        t = env.relay.registry.get(pc_id)
        caplog.set_level(logging.INFO)
        caplog.clear()
        raw = json.dumps({"t": "res", "id": "not-pending", "ok": True, **payload()})
        assert len(raw) > LIMIT
        await d.ws.send(raw)
        await barrier(d, got)
        assert not [m for m in got if m.get("t") == "res"]
        assert len(drop_lines(caplog)) == 1 and "too_large" in drop_lines(caplog)[0]
        assert env.relay.registry.get(pc_id) is t and t.closed is False
        await d.close()
    run(go())


def test_a_large_message_that_is_no_answer_is_dropped_while_a_request_is_pending(env, monkeypatch):
    got = record_frames(monkeypatch)

    async def go():
        d, pc_id, sid = await session(env)
        orig = d._res

        async def res(req, ok=True, **kw):
            if req.get("t") == "exec":
                await d.ws.send(sized({"t": "session_ended", "session_id": sid, "by": "client_abort", "at": 1700000000}, LIMIT + 1))
                await d.ws.send(sized({"t": "probe", "n": "large"}, MIB))
                await d.ws.send(json.dumps(["x" * LIMIT]))  # not an object
            await orig(req, ok, **kw)
        d._res = res
        r = await run_exec(env, sid)
        assert not r["isError"], r["text"]
        assert not [m for m in got if m.get("t") == "session_ended" or m.get("n") == "large"]
        assert env.relay.sessions.get(sid).state == "active"
        await d.close()
    run(go())


@pytest.mark.parametrize("value", [["x" * LIMIT], "x" * LIMIT], ids=["array", "string"])
def test_a_large_text_that_is_no_object_has_the_drop_line_while_a_request_is_pending(env, caplog, value):
    async def go():
        d, pc_id, sid = await session(env)
        orig = d._res

        async def res(req, ok=True, **kw):
            if req.get("t") == "exec":
                await d.ws.send(json.dumps(value))
            await orig(req, ok, **kw)
        d._res = res
        caplog.set_level(logging.INFO)
        caplog.clear()
        r = await run_exec(env, sid)
        assert not r["isError"], r["text"]
        lines = drop_lines(caplog)
        assert len(lines) == 1 and "too_large" in lines[0], lines
        await d.close()
    run(go())


# ------------------------------------------------------------------ a too deep answer

def test_a_too_deep_answer_fails_the_waiting_call_at_once(env):
    async def go():
        d, pc_id, sid = await session(env)
        t = env.relay.registry.get(pc_id)
        good = dict(d.exec_result)
        d.exec_result = {**good, "extra": nested(32)}  # with the answer itself: 33 levels
        began = time.monotonic()
        r = await run_exec(env, sid, timeout_s=60)
        assert r["isError"] and "bad_answer" in r["text"], r["text"]
        assert time.monotonic() - began < 20
        assert env.relay.registry.get(pc_id) is t and t.closed is False
        d.exec_result = {**good, "extra": nested(31)}  # 32 levels
        r = await run_exec(env, sid)
        assert not r["isError"], r["text"]
        await d.close()
    run(go())


def test_a_too_deep_session_start_answer_makes_the_relay_send_session_stop(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        orig = on_answer(d, "session_start", lambda kw: kw.update(extra=nested(32)))
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "input tests"})
        assert r["isError"] and "no answer from the PC" not in r["text"], r["text"]
        sid = d.starts[-1]["session_id"]
        await d.wait_for(lambda: any(m.get("session_id") == sid for m in d.stopped_by_relay))
        d._res = orig
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "input tests"})
        assert not r["isError"], r["text"]
        await d.close()
    run(go())


def test_a_too_deep_job_start_answer_leaves_the_job_lost_and_sends_job_kill(env):
    async def go():
        d, pc_id, sid = await session(env)
        d.job_script = {"hold": True}
        on_answer(d, "job_start", lambda kw: kw.update(extra=nested(32)))
        r = await env.tool("support_exec", {"session_id": sid, "command": "Start-Sleep 1", "background": True})
        assert r["isError"] and "bad_answer" in r["text"], r["text"]
        jid = next(x["job_id"] for x in d.job_requests if x["t"] == "job_start")
        job = job_of(env, jid)
        assert job.state == "lost" and job.end_reason == "start_unconfirmed"
        await until(lambda: any(x["t"] == "job_kill" and x["job_id"] == jid for x in d.job_requests))
        await d.close()
    run(go())


# ------------------------------------------------------------------ the hello

def strict(text: str):
    """JSON without NaN or infinity, and every string writable as UTF-8."""
    def refuse(name):
        raise AssertionError(f"{name} in the output")
    out = json.loads(text, parse_constant=refuse)
    json.dumps(out, ensure_ascii=False).encode("utf-8")
    return out


async def listed(env, pc_id) -> dict:
    r = await env.tool("support_list_pcs", {})
    assert not r["isError"], r["text"]
    strict(r["text"])
    return next(p for p in r["data"]["pcs"] if p["pc_id"] == pc_id)


@pytest.mark.parametrize("extra", [{"hostname": "a\ud800"}, {"user": {"name": "a\ud800"}}, {"pad": nested(32)}],
                         ids=["hostname", "user_name", "too_deep"])
def test_a_hello_that_cannot_be_taken_is_bad_hello(env, extra):
    async def go():
        d, pc_id = await new_daemon(env)
        with pytest.raises(Rejected) as e:
            await d.connect(hello_extra=extra)
        assert e.value.reason == "bad_hello"
        assert env.relay.registry.get(pc_id) is None
    run(go())


def test_os_of_the_hello_is_cleaned_and_the_pc_is_listed_online_and_offline(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect(hello_extra={"os": {"name": "Win\ud800", "build": float("nan"), "n": 2 ** 63}, "daemon_version": "\udfff", "pad": nested(31)})
        row = await listed(env, pc_id)
        assert row["os"] == {"name": "", "build": ""} and row["daemon_version"] == ""  # no PC is refused for either
        await until(lambda: json.loads(env.relay.store.pc(pc_id)["os_json"]) == {"name": "", "build": ""})
        assert env.relay.store.pc(pc_id)["daemon_version"] == ""
        await d.close()
        await until(lambda: env.relay.registry.get(pc_id) is None)
        row = await listed(env, pc_id)
        assert row["online"] is False and row["os"] == {"name": "", "build": ""}
    run(go())


def test_os_of_a_row_stored_before_is_cleaned_when_listed(env):
    async def go():
        _, first = await new_daemon(env)
        _, second = await new_daemon(env)
        env.relay.store.touch_pc(first, os_info={"name": "Win\ud800", "build": float("nan")})
        env.relay.store.touch_pc(second, os_info={"deep": nested(100)})
        assert (await listed(env, first))["os"] == {"name": "", "build": ""}
        assert (await listed(env, second))["os"] == {}
    run(go())


def test_the_tunnel_does_not_keep_the_whole_hello(env):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect(hello_extra={"pad": "hello-pad-4c7e"})
        assert "hello-pad-4c7e" not in repr(vars(env.relay.registry.get(pc_id)))
        await d.close()
    run(go())


@pytest.mark.parametrize("value", [5, "exec", {"exec": 1}, True], ids=["number", "text", "object", "bool"])
def test_monitors_and_features_that_are_not_a_list_are_read_as_empty(env, value):
    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect(hello_extra={"monitors": value, "features": value})
        t = env.relay.registry.get(pc_id)
        assert t.monitors == [] and t.features == set() and t.primary_monitor == 0
        await d.close()
    run(go())


# ------------------------------------------------------------------ enrolment

async def post_enroll(env, body: dict) -> httpx.Response:
    """The body as ASCII: json.dumps escapes a lone code point."""
    async with httpx.AsyncClient() as c:
        return await c.post(f"{env.base}/enroll", content=json.dumps(body).encode("ascii"), headers={"Content-Type": "application/json"})


def enroll_body(**extra) -> dict:
    return {"hostname": "PC-OS", "os": {"name": "Win\ud800", "build": "\udfff"}, "daemon_pubkey": pub_b64(new_key()),
            "daemon_version": "261101-test", **extra}


CLEAN_OS = {"name": "", "build": ""}  # neither value has the form of an os name or build


def test_enroll_cleans_os_and_still_refuses_a_name(env):
    async def go():
        key = env.relay.store.install_key()
        r = await post_enroll(env, enroll_body(install_key=key, machine_id="m-os"))
        assert r.status_code == 200, r.text
        pc_id = r.json()["pc_id"]
        assert json.loads(env.relay.store.pc(pc_id)["os_json"]) == CLEAN_OS
        assert (await listed(env, pc_id))["os"] == CLEAN_OS
        for bad in ({"hostname": "a\ud800"}, {"machine_id": "m\ud800"}):
            r = await post_enroll(env, enroll_body(install_key=key, **{"machine_id": "m-bad", **bad}))
            assert r.status_code == 400 and r.json() == {"error": "bad_request"}, r.text
        r = await post_enroll(env, enroll_body(install_key=key, machine_id="m-ver", daemon_version="\udfff"))
        assert r.status_code == 200, r.text
        assert env.relay.store.pc(r.json()["pc_id"])["daemon_version"] == ""
    run(go())


def test_quick_enroll_cleans_os(env):
    publish(env)
    add_notify_route(env)

    async def go():
        ticket = quick_ticket_of((await issue(env))["download_url"])
        r = await post_enroll(env, enroll_body(quick_ticket=ticket))
        assert r.status_code == 200, r.text
        pc_id = r.json()["pc_id"]
        assert json.loads(env.relay.store.pc(pc_id)["os_json"]) == CLEAN_OS
        assert (await listed(env, pc_id))["os"] == CLEAN_OS
    run(go())


# ------------------------------------------------------------------ the UI Automation line

def ui_line(text: str) -> str:
    return "@@UIA@@" + text + "\n"


def test_the_ui_line_has_no_size_limit_of_its_own():
    line = ui_line(json.dumps({"ok": True, "elements": [{"name": "x" * 5000, "type": "Button"} for _ in range(80)]}))
    assert len(line) > LIMIT
    out = uia.parse_output(line)
    assert len(out["elements"]) == 80 and len(out["elements"][0]["name"]) == uia.CAP_STRING


def test_the_ui_line_takes_depth_32():
    assert uia.parse_output(ui_line(json.dumps({"ok": True, "v": nested(31)})))["ok"] is True


@pytest.mark.parametrize("text", [
    json.dumps({"ok": True, "v": nested(32)}),
    '{"ok":true,"v":' + "[" * 100_000 + "]" * 100_000 + "}",
], ids=["33_levels", "100000_levels"])
def test_a_too_deep_ui_line_is_uia_failed(text):
    with pytest.raises(uia.UiaError) as e:
        uia.parse_output(ui_line(text))
    assert e.value.code == "uia_failed"


def test_numbers_of_the_ui_line_outside_the_range_are_null():
    out = uia.parse_output(ui_line('{"ok":true,"a":NaN,"b":1e400,"c":-Infinity,"d":9223372036854775808,"e":7}'))
    assert [out[k] for k in "abcde"] == [None, None, None, None, 7]


# ------------------------------------------------------------------ monitors

MAIN = {"i": 0, "x": 0, "y": 0, "w": 1920, "h": 1080, "primary": True}
LEFT = {"i": 3, "x": -1280, "y": -200, "w": 1280, "h": 1024}
THIRD = {"i": 1, "x": 1920, "y": 0, "w": 800, "h": 600, "primary": "yes"}


def shape(monitors) -> list[tuple]:
    assert all(set(m) <= {"i", "x", "y", "w", "h", "primary"} for m in monitors), monitors
    return [(m["i"], m["x"], m["y"], m["w"], m["h"], bool(m.get("primary"))) for m in monitors]


BAD_MONITORS = [None, 5, "x", [], {}, {"i": 0, "x": 0, "y": 0, "w": 10},
                {**MAIN, "i": -1}, {**MAIN, "i": 256}, {**MAIN, "i": "1"}, {**MAIN, "i": True}, {**MAIN, "i": None},
                {**MAIN, "x": 1_000_001}, {**MAIN, "x": -1_000_001}, {**MAIN, "y": 1_000_001}, {**MAIN, "y": -1_000_001},
                {**MAIN, "x": 1.5}, {**MAIN, "x": None},
                {**MAIN, "w": 0}, {**MAIN, "w": 65536}, {**MAIN, "h": 0}, {**MAIN, "h": -5}, {**MAIN, "h": 65536}, {**MAIN, "w": "800"}]


@pytest.mark.parametrize("bad", BAD_MONITORS, ids=[str(n) for n in range(len(BAD_MONITORS))])
def test_a_bad_monitor_is_dropped_alone_and_the_order_is_kept(bad):
    assert shape(targets.clean_monitors([LEFT, bad, MAIN])) == shape([LEFT, MAIN])


def test_monitor_values_at_the_bounds_are_kept():
    edges = [{"i": 0, "x": -1_000_000, "y": 1_000_000, "w": 1, "h": 65535}, {"i": 255, "x": 1_000_000, "y": -1_000_000, "w": 65535, "h": 1}]
    assert shape(targets.clean_monitors(edges)) == shape(edges)


@pytest.mark.parametrize("value", [1, "true", None, False, [True]])
def test_only_json_true_makes_a_monitor_primary(value):
    assert shape(targets.clean_monitors([{**MAIN, "primary": value}])) == shape([{**MAIN, "primary": False}])


def test_other_fields_of_a_monitor_are_not_kept():
    assert shape(targets.clean_monitors([{**MAIN, "name": "x" * 1000, "more": [1]}])) == shape([MAIN])


def test_the_monitor_list_is_cut_at_64():
    many = [{**MAIN, "i": k} for k in range(65)]
    assert [m["i"] for m in targets.clean_monitors(many)] == list(range(64))


@pytest.mark.parametrize("value", [None, {}, {"i": 0}, "abc", 5, True])
def test_monitors_that_are_not_a_list_are_empty(value):
    assert targets.clean_monitors(value) == []


def test_the_hello_takes_the_cleaned_monitor_list(env):
    async def go():
        d, pc_id, sid = await session(env, monitors=[{**MAIN, "i": 9, "w": 0}, LEFT, "junk", THIRD])
        t = env.relay.registry.get(pc_id)
        want = shape([LEFT, {**THIRD, "primary": False}])
        assert shape(t.monitors) == want
        s = env.relay.sessions.get(sid)
        assert shape(s.monitors) == want
        assert t.primary_monitor == 3 and s.monitor == 3  # none says primary: the first one that was kept
        await d.close()
        d2, pc2 = await new_daemon(env, monitors=[{**MAIN, "i": k} for k in range(65)])
        await d2.connect()
        assert [m["i"] for m in env.relay.registry.get(pc2).monitors] == list(range(64))
        await d2.close()
    run(go())


def test_the_monitors_message_takes_the_cleaned_list(env, monkeypatch):
    got = record_frames(monkeypatch)

    async def go():
        d, pc_id, sid = await session(env)
        t, s = env.relay.registry.get(pc_id), env.relay.sessions.get(sid)
        await d.send_monitors(sid, [LEFT, {**MAIN, "x": float("nan")}, "junk", THIRD])
        await barrier(d, got)
        want = shape([LEFT, {**THIRD, "primary": False}])
        assert shape(s.monitors) == want and shape(t.monitors) == want
        await d.send_monitors(sid, [{**MAIN, "i": k} for k in range(65)])
        await barrier(d, got)
        assert [m["i"] for m in s.monitors] == list(range(64))
        await d.send_monitors(sid, {"i": 0})  # not a list: the message is ignored and the lists stay
        await barrier(d, got)
        assert [m["i"] for m in s.monitors] == list(range(64)) and [m["i"] for m in t.monitors] == list(range(64))
        assert env.relay.registry.get(pc_id) is t and s.state == "active"
        await d.close()
    run(go())


# ------------------------------------------------------------------ the start time of a job

STARTED = [
    pytest.param(lambda now: now, True, id="now"),
    pytest.param(lambda now: now - 1.5, True, id="within_slack_before"),
    pytest.param(lambda now: now + 1.5, True, id="within_slack_after"),
    pytest.param(lambda now: now - 60, False, id="a_minute_early"),
    pytest.param(lambda now: now + 60, False, id="a_minute_late"),
    pytest.param(lambda now: 1700000000, False, id="another_year"),
    pytest.param(lambda now: float("nan"), False, id="nan"),
    pytest.param(lambda now: float("inf"), False, id="infinity"),
    pytest.param(lambda now: 1e300, False, id="huge"),
    pytest.param(lambda now: 10 ** 30, False, id="huge_integer"),
    pytest.param(lambda now: "yesterday", False, id="text"),
    pytest.param(lambda now: True, False, id="bool"),
]


@pytest.mark.parametrize("value,taken", STARTED)
def test_the_pc_start_time_is_taken_only_between_the_request_and_its_answer(env, value, taken):
    async def go():
        d, pc_id, sid = await session(env)
        d.job_script = {"hold": True}
        sent = []

        def change(kw):
            kw["started_at"] = value(time.time())
            sent.append(kw["started_at"])
        on_answer(d, "job_start", change)
        before = time.time()
        jid = (await start(env, sid))["job_id"]
        after = time.time()
        job = job_of(env, jid)
        if taken:
            assert job.started_at == sent[0]
        else:
            assert before <= job.started_at <= after
        st = await env.tool("support_job_status", {"job_id": jid})
        assert not st["isError"], st["text"]
        strict(st["text"])
        c = await env.tool("support_session_close", {"session_id": sid, "kill_jobs": True})
        assert not c["isError"], c["text"]
        assert job.state == "killed" and job.duration_ms >= 0
        await d.close()
    run(go())


# ------------------------------------------------------------------ the end of a session's jobs

def test_an_error_of_one_job_does_not_stop_the_others_from_being_settled(env):
    async def go():
        d, pc_id, sid = await session(env)
        d.job_script = {"hold": True}
        jobs = [(await start(env, sid))["job_id"] for _ in range(3)]
        s = env.relay.sessions.get(sid)
        real, failed = s.log, []

        def log(event, detail="", who=None):
            if event == "JOB_END" and f"job_id={jobs[0]} " in detail:
                failed.append(1)
                raise RuntimeError("boom")
            real(event, detail, who=who)
        s.log = log
        await d.close()
        await until(lambda: s.state == "ended" and all(job_of(env, j).done.is_set() for j in jobs[1:]))
        assert failed == [1]
        assert [job_of(env, j).state for j in jobs[1:]] == ["lost", "lost"]
    run(go())


# ------------------------------------------------------------------ the login

def test_a_login_goes_through_when_the_pc_row_cannot_be_updated(env):
    async def go():
        d, pc_id, sid = await session(env)
        calls = []

        def boom(*a, **k):
            calls.append(1)
            raise sqlite3.OperationalError("disk I/O error")
        env.relay.store.touch_pc = boom
        d2 = FakeDaemon(d.ws_url, pc_id, d.sk, PROJECT_NUM)
        await asyncio.wait_for(d2.connect(), 10)
        await asyncio.wait_for(d.closed.wait(), 10)
        assert d.close_code == 4409
        await until(lambda: env.relay.sessions.get(sid).state == "ended")
        r = await env.tool("support_session_open", {"pc": pc_id, "purpose": "input tests"})
        assert not r["isError"], r["text"]
        r = await run_exec(env, r["data"]["session_id"])
        assert not r["isError"], r["text"]
        assert calls
        del env.relay.store.touch_pc
        await d2.close()
    run(go())


def test_another_failure_during_the_login_leaves_no_tunnel_and_closes_the_replaced_one(env):
    async def go():
        d, pc_id, sid = await session(env)
        env.relay.dist.update_for = raiser(ValueError("boom"))  # builds the welcome: the new tunnel is registered by then
        d2 = FakeDaemon(d.ws_url, pc_id, d.sk, PROJECT_NUM)
        with pytest.raises(Rejected):
            await asyncio.wait_for(d2.connect(), 15)
        await until(lambda: env.relay.registry.count() == 0)
        await asyncio.wait_for(d.closed.wait(), 10)
        await until(lambda: env.relay.sessions.get(sid).state == "ended")
        del env.relay.dist.update_for
        d3 = FakeDaemon(d.ws_url, pc_id, d.sk, PROJECT_NUM)
        await d3.connect()
        assert env.relay.registry.get(pc_id) is not None
        await d3.close()
    run(go())


def test_a_support_message_with_a_surrogate_is_still_refused(env):
    async def go():
        d, pc_id = await new_daemon(env, features=DEFAULT_FEATURES + ["support_requests"])
        await d.connect()
        await until(lambda: env.relay.requests.tunnel(pc_id) is not None)
        ack = await ack_of(d, frame(text="a\ud800b"), "c1")
        assert ack == {"t": "request_ack", "cmid": "c1", "ok": False, "error": "text_invalid"}
        await d.close()
    run(go())
