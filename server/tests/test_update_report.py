# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""`POST /dist/update-report` (update_report.py): an agent on trial reports that it rolled itself back. What is checked: an accepted report
is listed by `support_list_pcs` and journaled once; any other request leaves the PC row and the journal as they were; the rate limit; when
the report is cleared and the journal lines around it; the one update offer a day; a database made before the column; the body that the
agent's own test expects."""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import sqlite3
import time
from pathlib import Path

import httpx
import pytest

from conftest import PROJECT_NUM, new_daemon, run
from fake_daemon import FakeDaemon, Rejected, pub_b64
from it_support import bodies
from it_support.journal import JournalError
from it_support.state import Store
from it_support.tunnel import Tunnel, TunnelClosed
from test_body_deadline import closing_answer, connection
from test_gateway_pools import g, gok, pools_env
from test_jobs import until
from test_pc_remove_bulk import ago, confirm, listing
from test_pools_admin import pool_daemon
from test_pools_state import old_db
from test_release_check import EXE, OTHER_KEY, RELEASE_KEY, VERSION, sign
from test_release_check import publish as publish_release

OLD, NEW = "261101-test", "261101-new"
PATH = "/dist/update-report"
AGENT_TEST = Path(__file__).resolve().parents[2] / "daemon" / "core" / "link" / "updatereport_test.go"
BODY = {"hostname": "WIN-TEST", "version": NEW, "reason": "state_dir_untrusted"}
PROXIED = {"trusted_proxies": (ipaddress.ip_network("127.0.0.1/32"),)}  # X-Forwarded-For then names the client


def publish(env, version: str = NEW) -> None:
    p = env.dist / "manifest.json"
    before = p.stat().st_mtime_ns if p.exists() else 0
    p.write_text(json.dumps({"version": version, "artifacts": [
        {"os": "windows", "arch": "amd64", "file": "it-support.exe", "sha256": "a" * 64, "size": 3}]}))
    mtime = max(p.stat().st_mtime_ns, before + 1_000_000_000)
    os.utime(p, ns=(mtime, mtime))  # the relay reads the manifest again when its time changes


async def settled(env) -> None:
    """Returns after whatever the relay's loop is running now."""
    async def nothing() -> None:
        pass
    await env.on_relay_loop(nothing)


async def disconnect(env, d, pc_id: str) -> None:
    await d.close()
    await until(lambda: env.relay.registry.get(pc_id) is None)
    await settled(env)


async def login(env, d, pc_id: str, version: str = OLD) -> dict:
    """The same PC logs in with `version` and goes offline again; returns the welcome."""
    again = FakeDaemon(d.ws_url, pc_id, d.sk, PROJECT_NUM, hostname=d.hostname, version=version)
    welcome = await again.connect()
    await disconnect(env, again, pc_id)
    return welcome


async def eligible(env, **kw):
    """A PC that logged in on the old version and is now offline, as during the restart of a rollback."""
    d, pc_id = await new_daemon(env, **kw)
    await d.connect()
    await disconnect(env, d, pc_id)
    return d, pc_id


async def post(env, body=None, *, raw: bytes | None = None, ip: str | None = None, limited: bool = False) -> httpx.Response:
    if not limited:
        env.relay.update_report_limiter._hits.clear()
    content = raw if raw is not None else json.dumps(BODY if body is None else body).encode()
    headers = {"Content-Type": "application/json", **({"X-Forwarded-For": ip} if ip else {})}
    async with httpx.AsyncClient() as c:
        return await c.post(env.base + PATH, content=content, headers=headers)


def snapshot(env):
    return env.relay.store.pcs(True), env.journal()


def mark(env, pc_id: str) -> dict | None:
    raw = env.relay.store.pc(pc_id)["update_report"]
    return json.loads(raw) if raw else None


def set_column(env, pc_id: str, column: str, value) -> None:
    env.relay.store._db.execute(f"UPDATE pcs SET {column}=? WHERE pc_id=?", (value, pc_id))


def lines(env, event: str) -> list[str]:
    return [line for line in env.journal().splitlines() if f"| {event} |" in line]


async def listed(env, pc_id: str) -> dict:
    r = await env.tool("support_list_pcs", {})
    assert not r["isError"], r["text"]
    return next(p for p in r["data"]["pcs"] if p["pc_id"] == pc_id)


def assert_accepted(r: httpx.Response) -> None:
    assert r.status_code == 204 and r.content == b"", r.text


# ------------------------------------------------------------------ accepted
@pytest.mark.parametrize("reason", ["state_dir_untrusted", "state_dir_unchecked"])
def test_an_accepted_report_is_listed_and_journaled(env, reason):
    publish(env)

    async def go():
        _, pc_id = await eligible(env)
        assert "update_report" not in await listed(env, pc_id)
        assert_accepted(await post(env, {**BODY, "reason": reason}))
        report = (await listed(env, pc_id))["update_report"]
        assert set(report) == {"reported_at", "version", "reason", "proven", "text"}
        assert (report["version"], report["reason"], report["proven"]) == (NEW, reason, False)
        assert "not proven" in report["text"] and "possibly compromised" in report["text"]
        (line,) = lines(env, "UPDATE_ROLLED_BACK")
        assert "reported, not proven" in line and f"version={NEW} reason={reason}" in line and f"the PC runs {OLD}" in line
        assert env.relay.store.pc(pc_id)["daemon_version"] == OLD
    run(go())


def test_a_repeated_report_writes_one_journal_line_a_day_and_version(env):
    publish(env)

    async def go():
        _, pc_id = await eligible(env)
        for _ in range(3):
            assert_accepted(await post(env))
        assert len(lines(env, "UPDATE_ROLLED_BACK")) == 1
        set_column(env, pc_id, "update_report", json.dumps({**mark(env, pc_id), "journal_at": time.time() - 86401}))
        assert_accepted(await post(env))
        assert_accepted(await post(env))
        assert len(lines(env, "UPDATE_ROLLED_BACK")) == 2
        publish(env, "261101-newer")
        assert_accepted(await post(env, {**BODY, "version": "261101-newer"}))
        assert len(lines(env, "UPDATE_ROLLED_BACK")) == 3
        assert mark(env, pc_id)["version"] == "261101-newer"
    run(go())


def test_an_unwritable_journal_keeps_the_report(env, monkeypatch):
    publish(env)

    async def go():
        _, pc_id = await eligible(env)

        def refuse(*a, **k):
            raise JournalError("read only")
        monkeypatch.setattr(env.relay.journal, "append", refuse)
        assert_accepted(await post(env))
        assert mark(env, pc_id)["version"] == NEW
    run(go())


def test_the_body_of_the_agents_test_is_accepted(env):
    (text,) = re.findall(r"^const testReportBody = `([^`]*)`$", AGENT_TEST.read_text(encoding="utf-8"), re.MULTILINE)
    body = json.loads(text)
    publish(env, body["version"])

    async def go():
        _, pc_id = await eligible(env, hostname=body["hostname"], hostname_hello=body["hostname"])
        assert_accepted(await post(env, raw=text.encode()))
        assert (mark(env, pc_id)["version"], mark(env, pc_id)["reason"]) == (body["version"], body["reason"])
    run(go())


def test_a_pc_whose_machine_id_is_quick_in_another_case_can_report(env):
    """Only the exact lower-case `quick:` prefix marks a quick-support PC."""
    publish(env)

    async def go():
        _, pc_id = await eligible(env)
        set_column(env, pc_id, "machine_id", "QUICK:1")
        assert_accepted(await post(env))
        assert mark(env, pc_id)["version"] == NEW
        assert len(lines(env, "UPDATE_ROLLED_BACK")) == 1
    run(go())


# ------------------------------------------------------------------ no matching PC: the same answer, nothing changes
def _unpublish(env, pc_id):
    (env.dist / "manifest.json").unlink()


MISMATCHES = {
    "unknown_host": (None, {"hostname": "WIN-OTHER"}),
    "host_with_nul": (None, {"hostname": "WIN-TEST\x00"}),
    "host_with_newline": (None, {"hostname": "WIN-TEST\nforged-line"}),
    "not_the_published_version": (None, {"version": "261101-other"}),
    "version_with_newline": (None, {"version": NEW + "\r\nforged-line"}),
    "version_with_escape": (None, {"version": NEW + "\x1b[2J"}),
    "no_manifest": (_unpublish, {}),
    "seen_too_long_ago": (lambda env, pc: set_column(env, pc, "last_seen", time.time() - 901), {}),
    "revoked": (lambda env, pc: env.relay.store.revoke(pc), {}),
    "quick": (lambda env, pc: set_column(env, pc, "machine_id", "quick:0000"), {}),
    "already_on_the_version": (lambda env, pc: set_column(env, pc, "daemon_version", NEW), {}),
    "seen_from_another_address": (lambda env, pc: set_column(env, pc, "ip", "198.51.100.7"), {}),
}


@pytest.mark.parametrize("case", MISMATCHES)
def test_a_report_that_matches_no_pc_changes_nothing(env, monkeypatch, case):
    publish(env)
    logged: list[str] = []
    monkeypatch.setattr(env.relay.log, "info", lambda msg, *args: logged.append(msg % args if args else msg))
    prepare, change = MISMATCHES[case]

    async def go():
        _, pc_id = await eligible(env)
        if prepare:
            prepare(env, pc_id)
        del logged[:]
        before = snapshot(env)
        assert_accepted(await post(env, {**BODY, **change}))
        assert_accepted(await post(env, {**BODY, **change}))
        assert snapshot(env) == before and mark(env, pc_id) is None
        assert [m for m in logged if m.startswith("update report")] == ["update report without a matching PC ip=127.0.0.1"]  # once
        assert not any("forged-line" in m or "WIN-OTHER" in m or "261101-other" in m for m in logged)
    run(go())


def test_a_report_for_a_connected_pc_changes_nothing(env):
    publish(env)

    async def go():
        d, pc_id = await new_daemon(env)
        await d.connect()
        assert_accepted(await post(env))
        assert mark(env, pc_id) is None and not lines(env, "UPDATE_ROLLED_BACK")
        await d.close()
    run(go())


def test_a_report_that_fits_two_pcs_marks_neither(env):
    publish(env)

    async def go():
        _, first = await eligible(env)
        _, second = await eligible(env)
        before = snapshot(env)
        assert_accepted(await post(env))
        assert snapshot(env) == before and mark(env, first) is None and mark(env, second) is None
    run(go())


# ------------------------------------------------------------------ refused requests
BAD = {
    "empty": b"",
    "not_json": b"{not json",
    "not_an_object": json.dumps([BODY]).encode(),
    "nested_too_deeply": b"[" * 1000,
    "missing_reason": json.dumps({"hostname": "WIN-TEST", "version": NEW}).encode(),
    "unknown_reason": json.dumps({**BODY, "reason": "other"}).encode(),
    "reason_with_nul": json.dumps({**BODY, "reason": "state_dir_untrusted\x00"}).encode(),
    "hostname_number": json.dumps({**BODY, "hostname": 7}).encode(),
    "hostname_null": json.dumps({**BODY, "hostname": None}).encode(),
    "version_list": json.dumps({**BODY, "version": [NEW]}).encode(),
    "reason_object": json.dumps({**BODY, "reason": {"a": 1}}).encode(),
    "hostname_empty": json.dumps({**BODY, "hostname": ""}).encode(),
    "hostname_too_long": json.dumps({**BODY, "hostname": "h" * 256}).encode(),
    "hostname_surrogate": json.dumps({**BODY, "hostname": "WIN-TEST\ud800"}).encode(),
    "version_surrogate": json.dumps({**BODY, "version": "\udfff"}).encode(),
    "reason_surrogate": json.dumps({**BODY, "reason": "\ud800"}).encode(),
}


@pytest.mark.parametrize("case", BAD)
def test_a_malformed_report_is_400_and_changes_nothing(env, case):
    publish(env)

    async def go():
        await eligible(env)
        before = snapshot(env)
        r = await post(env, raw=BAD[case])
        assert r.status_code == 400 and r.json() == {"error": "bad_request"}, r.text
        assert snapshot(env) == before
    run(go())


def test_a_body_over_1_kib_is_413_and_changes_nothing(env):
    publish(env)

    async def go():
        _, pc_id = await eligible(env)
        before = snapshot(env)
        compact = json.dumps(BODY).encode()
        r = await post(env, raw=compact + b" " * (1025 - len(compact)))
        assert r.status_code == 413 and r.json() == {"error": "too_large"}
        assert snapshot(env) == before
        assert_accepted(await post(env, raw=compact + b" " * (1024 - len(compact))))
        assert mark(env, pc_id) is not None
    run(go())


def test_the_601st_request_from_one_address_is_429(env_factory):
    env = env_factory(settings=PROXIED)
    publish(env)

    async def go():
        _, pc_id = await eligible(env)
        before = snapshot(env)
        for _ in range(570):
            env.relay.update_report_limiter.hit("198.51.100.1")
        for i in range(30):  # refused and unmatched requests count too
            r = await post(env, {**BODY, "hostname": "WIN-OTHER"} if i % 2 else {}, ip="198.51.100.1", limited=True)
            assert r.status_code == (204 if i % 2 else 400)
        r = await post(env, ip="198.51.100.1", limited=True)
        assert r.status_code == 429 and r.json() == {"error": "rate_limited"} and r.headers["retry-after"] == "600"
        assert snapshot(env) == before and mark(env, pc_id) is None
        assert_accepted(await post(env, ip="127.0.0.1", limited=True))  # another address has its own count
        assert mark(env, pc_id) is not None
    run(go())


def test_an_office_of_200_pcs_behind_one_address_can_report(env):
    publish(env)

    async def go():
        _, pc_id = await eligible(env)
        for _ in range(199):
            assert_accepted(await post(env, {**BODY, "hostname": "WIN-OTHER"}, limited=True))
        assert_accepted(await post(env, limited=True))
        assert mark(env, pc_id)["version"] == NEW
    run(go())


# ------------------------------------------------------------------ address
def test_the_address_is_that_of_the_last_login_and_ipv6_counts_by_64(env_factory):
    env = env_factory(settings=PROXIED)
    publish(env)

    async def go():
        d, pc_id = await eligible(env)
        set_column(env, pc_id, "ip", "198.51.100.7")
        await login(env, d, pc_id)
        assert env.relay.store.pc(pc_id)["ip"] == "127.0.0.1"
        set_column(env, pc_id, "ip", "2001:db8:1:2::1")
        assert_accepted(await post(env, ip="2001:db8:1:3::1"))
        assert mark(env, pc_id) is None
        assert_accepted(await post(env, ip="2001:db8:1:2:ffff::9"))
        assert mark(env, pc_id)["version"] == NEW
    run(go())


# ------------------------------------------------------------------ cleared
@pytest.mark.parametrize("version", [NEW, "261101-other"])
def test_a_login_with_another_version_clears_the_report(env, version):
    publish(env)

    async def go():
        d, pc_id = await eligible(env)
        assert_accepted(await post(env))
        await login(env, d, pc_id)  # the previous version again: the report stays
        assert mark(env, pc_id) is not None and not lines(env, "UPDATE_REPORT_CLEARED")
        await login(env, d, pc_id, version)
        assert set(mark(env, pc_id)) == {"version", "journal_at", "open"} and "update_report" not in await listed(env, pc_id)
        (line,) = lines(env, "UPDATE_REPORT_CLEARED")
        assert f"the PC runs {version} now" in line and "not an examination" in line
        assert len(lines(env, "UPDATE_ROLLED_BACK")) == 1  # the journal keeps it
        await login(env, d, pc_id, version)
        assert len(lines(env, "UPDATE_REPORT_CLEARED")) == 1
    run(go())


def test_removing_the_pc_clears_the_report(env):
    publish(env)

    async def go():
        _, pc_id = await eligible(env)
        assert_accepted(await post(env))
        assert (await env.tool("support_pc_remove", {"pc": pc_id}))["data"]["removed"] is True
        assert mark(env, pc_id) is None
        assert len(lines(env, "UPDATE_ROLLED_BACK")) == 1 and not lines(env, "UPDATE_REPORT_CLEARED")
    run(go())


def test_clearing_keeps_the_one_journal_line_a_day(env):
    publish(env)

    async def go():
        d, pc_id = await eligible(env)
        for _ in range(3):
            assert_accepted(await post(env))
            assert "update_report" in await listed(env, pc_id)
            await login(env, d, pc_id, "261101-other")
            assert "update_report" not in await listed(env, pc_id)
            await login(env, d, pc_id)
        assert len(lines(env, "UPDATE_ROLLED_BACK")) == 1 and len(lines(env, "UPDATE_REPORT_CLEARED")) == 1
        set_column(env, pc_id, "update_report", json.dumps({**mark(env, pc_id), "journal_at": time.time() - 86401}))
        assert_accepted(await post(env))
        await login(env, d, pc_id, "261101-other")
        assert len(lines(env, "UPDATE_ROLLED_BACK")) == 2 and len(lines(env, "UPDATE_REPORT_CLEARED")) == 2
        await login(env, d, pc_id)
        publish(env, "261101-newer")  # another published version has its own line, also within 24 h of the last one
        assert_accepted(await post(env, {**BODY, "version": "261101-newer"}))
        assert len(lines(env, "UPDATE_ROLLED_BACK")) == 3
    run(go())


# ------------------------------------------------------------------ pools
def test_another_pool_does_not_see_the_report(env_factory):
    env = pools_env(env_factory)
    publish(env)

    async def go():
        d, pc_id = await pool_daemon(env, "a")
        await disconnect(env, d, pc_id)
        assert_accepted(await post(env, {**BODY, "hostname": d.hostname}))
        (pc,) = (await gok(env, "a", "support_list_pcs"))["pcs"]
        assert pc["update_report"]["version"] == NEW
        other = await g(env, "b", "support_list_pcs")
        assert not other["isError"] and other["data"]["pcs"] == []
        (line,) = lines(env, "UPDATE_ROLLED_BACK")
        assert "pool=a " in line
    run(go())


# ------------------------------------------------------------------ one update offer a day
def test_an_update_is_offered_once_a_day_per_pc_and_version(env):
    publish(env)
    offer = {"version": NEW, "sha256": "a" * 64}

    async def go():
        d, pc_id = await new_daemon(env)
        assert (await d.connect())["update"] == offer
        await disconnect(env, d, pc_id)
        assert (await login(env, d, pc_id))["update"] is None
        assert_accepted(await post(env))
        assert (await login(env, d, pc_id))["update"] is None

        other, other_id = await new_daemon(env)
        assert (await other.connect())["update"] == offer
        await disconnect(env, other, other_id)

        publish(env, "261101-newer")
        assert (await login(env, d, pc_id))["update"] == {**offer, "version": "261101-newer"}
        assert (await login(env, d, pc_id))["update"] is None

        for hits in env.relay.update_offer_limiter._hits.values():  # a day later
            for i in range(len(hits)):
                hits[i] -= 86401
        assert (await login(env, d, pc_id))["update"] == {**offer, "version": "261101-newer"}
    run(go())


def test_an_offer_counts_only_when_the_welcome_was_sent(env, monkeypatch):
    publish(env)
    send = Tunnel.send_json

    async def fail(self, msg):
        if msg.get("t") == "welcome":
            raise TunnelClosed("gone")
        await send(self, msg)

    async def go():
        d, pc_id = await new_daemon(env)
        with monkeypatch.context() as m:
            m.setattr(Tunnel, "send_json", fail)
            with pytest.raises(Rejected):
                await d.connect()
            await until(lambda: env.relay.registry.get(pc_id) is None)
            await settled(env)
        assert (await login(env, d, pc_id))["update"] == {"version": NEW, "sha256": "a" * 64}
    run(go())


# ------------------------------------------------------------------ a database made before the column
def _columns(path) -> set[str]:
    con = sqlite3.connect(path)
    try:
        return {r[1] for r in con.execute("PRAGMA table_info(pcs)")}
    finally:
        con.close()


def _without_column(path):
    Store(path).close()
    con = sqlite3.connect(path)
    con.execute("ALTER TABLE pcs DROP COLUMN update_report")
    con.commit()
    con.close()
    return path


@pytest.mark.parametrize("make_db", [_without_column, old_db], ids=["before_the_column", "before_the_pools"])
def test_an_existing_database_gets_the_column(tmp_path, make_db):
    path = make_db(tmp_path / "s.sqlite3")
    assert "update_report" not in _columns(path)
    store = Store(path)
    try:
        assert "update_report" in _columns(path)
        rows = store.pcs(True)
        assert all(p["update_report"] is None for p in rows)
        pc_id, error = store.enroll(machine_id="m-new", hostname="H-NEW", os_info={}, pubkey="A" * 43 + "=", version=OLD, ip="1.1.1.1")
        assert not error and store.set_update_report(pc_id, NEW, "state_dir_untrusted") is True
        assert store.set_update_report(pc_id, NEW, "state_dir_untrusted") is False
    finally:
        store.close()


# ------------------------------------------------------------------ together with bulk removal, the body deadline and the release check
def test_removing_the_pc_in_bulk_clears_the_report(env):
    publish(env)

    async def go():
        _, pc_id = await eligible(env)
        assert_accepted(await post(env))
        since = ago(3600)
        await confirm(env, await listing(env, since), since)
        assert env.relay.store.pc(pc_id)["state"] == "revoked" and mark(env, pc_id) is None
    run(go())


def test_a_body_that_does_not_arrive_is_408_and_changes_nothing(env, monkeypatch):
    publish(env)
    monkeypatch.setattr(bodies, "BODY_DEADLINE_S", 0.4)

    async def go():
        await eligible(env)
        before = snapshot(env)
        async with connection(env, "POST", PATH, {"Content-Length": "100"}, b"{") as (reader, _writer):
            status, _, body = await closing_answer(reader)
        assert status == 408 and json.loads(body) == {"error": "request_timeout"}
        assert snapshot(env) == before
    run(go())


def test_with_release_keys_only_a_checked_update_is_offered_and_counted(env_factory):
    env = env_factory(settings={"release_pubkeys": pub_b64(RELEASE_KEY)})
    publish_release(env, sk=OTHER_KEY)  # the relay refuses this release
    offer = {"version": VERSION, "sha256": hashlib.sha256(EXE).hexdigest()}

    async def go():
        d, pc_id = await new_daemon(env)
        assert (await d.connect())["update"] is None
        await disconnect(env, d, pc_id)
        sign(env)
        assert (await login(env, d, pc_id))["update"] == offer  # the refused one was not counted
        assert (await login(env, d, pc_id))["update"] is None
        assert_accepted(await post(env, {**BODY, "version": VERSION}))
        assert mark(env, pc_id)["version"] == VERSION
    run(go())


def test_a_login_that_cannot_update_the_row_keeps_the_report(env, monkeypatch):
    publish(env)

    async def go():
        d, pc_id = await eligible(env)
        assert_accepted(await post(env))
        touch = env.relay.store.touch_pc

        def fail(pc, **fields):
            if fields:  # what a login stores; the plain `last_seen` of a disconnect goes through
                raise sqlite3.OperationalError("disk I/O error")
            touch(pc)

        with monkeypatch.context() as m:
            m.setattr(env.relay.store, "touch_pc", fail)
            assert (await login(env, d, pc_id, "261101-other"))["t"] == "welcome"
        assert "reason" in mark(env, pc_id) and not lines(env, "UPDATE_REPORT_CLEARED")
        await login(env, d, pc_id, "261101-other")
        assert "reason" not in mark(env, pc_id) and len(lines(env, "UPDATE_REPORT_CLEARED")) == 1
    run(go())


def test_a_login_with_a_version_that_is_not_kept_keeps_the_report(env):
    publish(env)

    async def go():
        d, pc_id = await eligible(env)
        assert_accepted(await post(env))
        await login(env, d, pc_id, "not a version <1>")
        assert env.relay.store.pc(pc_id)["daemon_version"] == ""
        assert "reason" in mark(env, pc_id) and not lines(env, "UPDATE_REPORT_CLEARED")
    run(go())


def test_a_database_with_the_report_column_only_gets_the_key_version_column(tmp_path):
    path = tmp_path / "s.sqlite3"
    Store(path).close()
    con = sqlite3.connect(path)
    con.execute("DROP INDEX pcs_enrolled")
    con.execute("ALTER TABLE pcs DROP COLUMN key_version")
    con.commit()
    con.close()
    assert "update_report" in _columns(path) and "key_version" not in _columns(path)
    store = Store(path)
    try:
        assert {"update_report", "key_version"} <= _columns(path)
        pc_id, error = store.enroll(machine_id="m-new", hostname="H-NEW", os_info={}, pubkey="A" * 43 + "=", version=OLD, ip="1.1.1.1")
        assert not error and store.set_update_report(pc_id, NEW, "state_dir_untrusted") is True
    finally:
        store.close()
