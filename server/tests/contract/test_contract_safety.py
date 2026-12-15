# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""Path traversal, journal tools, fail-closed (journal / disk), recordings listing."""
import json
import os
import re
import time

import pytest

from contract_harness import relay, make_relay, daemon, online  # noqa: F401  (fixtures)
from contract_harness import OP1, OP2, Daemon
from test_contract_sessions import events, journal_lines, open_session


def _s(x):
    return json.dumps(x)


@pytest.fixture
def sess(relay, online):
    j = open_session(relay, online, kind="ai")[1]  # AI tools (exec/click/type/keys/scroll) need kind=ai
    return j["session_id"]


# ---- file_path (local, storage resolver) ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["../../../../etc/passwd", "/etc/passwd", "inbox/../../../secret", "..", "tmp/../../../x",
                                 "/proc/self/environ"])
def test_file_push_local_path_traversal_refused(relay, online, sess, bad):
    (relay.root / "secret.txt").write_text("top")
    err, r = relay.mcp("support_file_push", {"session_id": sess, "file_path": bad, "dest_path": r"C:\Temp\x.txt"})
    assert err or "error" in _s(r).lower() or "denied" in _s(r).lower() or "outside" in _s(r).lower(), r
    assert online.puts == []
    assert not [m for m in online.msgs if m["t"] == "file_put"]


def test_file_push_other_users_area_refused(relay, online, sess):
    other = relay.storage / "inbox" / OP2
    other.mkdir(parents=True)
    (other / "mine.txt").write_text("private")
    err, r = relay.mcp("support_file_push", {"session_id": sess, "file_path": f"storage/inbox/{OP2}/mine.txt", "dest_path": "C:\\x.txt"})
    assert err or "denied" in _s(r).lower() or "error" in _s(r).lower()
    assert not [m for m in online.msgs if m["t"] == "file_put"]


def test_file_push_symlink_escape_refused(relay, online, sess):
    d = relay.storage / "tmp" / OP1
    d.mkdir(parents=True)
    (relay.root / "outside.txt").write_text("x")
    os.symlink(relay.root / "outside.txt", d / "link.txt")
    err, r = relay.mcp("support_file_push", {"session_id": sess, "file_path": f"storage/tmp/{OP1}/link.txt", "dest_path": "C:\\x.txt"})
    assert err or "error" in _s(r).lower()
    assert not [m for m in online.msgs if m["t"] == "file_put"]


def test_file_push_legit_file_and_journal(relay, online, sess):
    d = relay.storage / "tmp" / OP1
    d.mkdir(parents=True)
    (d / "ok.txt").write_text("hello")
    err, r = relay.mcp("support_file_push", {"session_id": sess, "file_path": f"storage/tmp/{OP1}/ok.txt", "dest_path": "C:\\ProgramData\\ok.txt"})
    if err:
        pytest.skip(f"storage path form unknown to the contract: {r}")
    put = next(m for m in online.msgs if m["t"] == "file_put")
    import hashlib
    assert put["path"] == "C:\\ProgramData\\ok.txt" and put["size"] == 5 and put["sha256"] == hashlib.sha256(b"hello").hexdigest()
    assert put["overwrite"] is False
    ev = events(journal_lines(relay, online))
    fp = [e for e in ev if e[3] == "FILE_PUT"]
    assert fp and "C:\\ProgramData\\ok.txt" in fp[0][4] and put["sha256"] in fp[0][4]


# ---- pull: remote path must not steer the local file ---------------------------------------------------------------

def test_file_pull_lands_in_session_tmp_dir_whatever_the_remote_name(relay, online, sess):
    for rp in (r"C:\ProgramData\app\log.txt", r"C:\x\..\..\..\..\etc\evil.txt", "../../../../evil2.txt"):
        err, r = relay.mcp("support_file_pull", {"session_id": sess, "path": rp})
        if err:
            continue  # refusing is also fine
        p = r["executor_path"]
        assert r["size"] == len(online.file_body)
        found = [f for f in relay.root.rglob("*") if f.is_file() and f.read_bytes() == online.file_body]
        assert found, p
        base = relay.storage / "tmp" / OP1 / "support" / sess
        for f in found:
            assert base in f.parents, f
    assert not (relay.root.parent / "evil.txt").exists()
    ev = events(journal_lines(relay, online))
    assert any(e[3] == "FILE_GET" for e in ev)


# ---- journal / recordings tools -------------------------------------------------------------------------------------

def test_journal_read_returns_wrapped_lines_and_tail(relay, online, sess):
    out = relay.mcp_ok("support_journal_read", {"pc": online.pc_id, "tail": 2})
    s = _s(out)
    assert "SESSION_OPEN" in s or "CONSENT" in s
    assert "untrusted:support" in s
    assert len([l for l in s.split("\\n") if " | " in l]) <= 2 + 1


@pytest.mark.parametrize("pc", ["../../etc/passwd", "..", "/etc/passwd", "PC-ALPHA/../../x", ""])
def test_journal_read_pc_traversal_refused(relay, online, pc):
    err, r = relay.mcp("support_journal_read", {"pc": pc})
    assert err or "root:" not in _s(r)
    assert "root:x" not in _s(r)


@pytest.mark.parametrize("date", ["../../../x", "2026-01-01/../../..", "/etc", "..\\.."])
def test_date_args_traversal_refused(relay, online, sess, date):
    for tool in ("support_journal_read", "support_journal_export", "support_recordings"):
        err, r = relay.mcp(tool, {"pc": online.pc_id, "date": date})
        assert err or "no " in _s(r).lower() or "empty" in _s(r).lower() or "[]" in _s(r) or '"recordings": []' in _s(r), (tool, r)
        assert "root:x" not in _s(r)


def test_journal_export_copies_into_user_tmp(relay, online, sess):
    out = relay.mcp_ok("support_journal_export", {"pc": online.pc_id})
    p = out["executor_path"]
    files = [f for f in (relay.storage / "tmp" / OP1).rglob("*") if f.is_file()]
    assert files and any("SESSION_OPEN" in f.read_text() for f in files), p


def test_recordings_listing_after_close(relay, online, sess):
    time.sleep(0.8)
    relay.mcp_ok("support_session_close", {"session_id": sess})
    out = relay.mcp_ok("support_recordings", {"pc": online.pc_id})
    assert sess in _s(out)


# ---- fail closed ----------------------------------------------------------------------------------------------------

@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_unwritable_journal_dir_refuses_session(relay, online):
    jd = relay.storage / "support" / "journal"
    jd.mkdir(parents=True, exist_ok=True)
    os.chmod(jd, 0o500)
    try:
        err, r = open_session(relay, online)
        assert err or "journal" in _s(r).lower() or r.get("state") in ("ended", "refused", "failed")
        # nothing was started on the PC, or it was stopped at once
        started = [m for m in online.msgs if m["t"] == "session_start"]
        if started:
            online.wait_msg("session_stop", timeout=10)
        assert not any(jd.iterdir())
    finally:
        os.chmod(jd, 0o700)
    # the PC is usable again once the journal is writable
    err, r = open_session(relay, online)
    assert not err, r


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores directory modes")
def test_journal_becomes_unwritable_mid_session_actions_refused_session_ends(relay, online, sess):
    jd = relay.storage / "support" / "journal"
    os.chmod(jd, 0o500)
    try:
        for f in jd.iterdir():
            os.chmod(f, 0o400)
        err, r = relay.mcp("support_exec", {"session_id": sess, "command": "SHOULD-NOT-RUN"})
        assert err or "journal" in _s(r).lower()
        assert not [m for m in online.msgs if m["t"] == "exec" and m["command"] == "SHOULD-NOT-RUN"], "action ran without a journal line"
        online.wait_msg("session_stop", timeout=10)
    finally:
        os.chmod(jd, 0o700)
        for f in jd.iterdir():
            os.chmod(f, 0o600)


def test_disk_full_refuses_session(make_relay):
    r = make_relay(min_free_mb=10**9)
    d = Daemon(r)
    d.enroll()
    d.connect()
    err, j = open_session(r, d)
    assert err or j.get("state") in ("ended", "refused", "failed")
    assert not [m for m in d.msgs if m["t"] == "session_start"] or d.wait_msg("session_stop", timeout=10)
    d.close()


def test_recorder_cannot_start_refuses_or_ends_session(make_relay):
    r = make_relay(ffmpeg="/nonexistent/ffmpeg")
    d = Daemon(r)
    d.enroll()
    d.connect()
    err, j = open_session(r, d)
    if err:
        return  # refused up front: fail closed
    time.sleep(3)
    st = r.mcp("support_session_status", {"session_id": j.get("session_id", "")})
    assert err or "ended" in _s(st) or d.wait_msg("session_stop", timeout=10)
    d.close()


def test_no_screen_stream_ends_session(make_relay):
    r = make_relay(stream_start_s=1.0)
    d = Daemon(r)
    d.stream = False
    d.enroll()
    d.connect()
    j = open_session(r, d)[1]
    d.wait_msg("session_stop", timeout=10)
    ev = wait_end(r, d)
    assert any("no_screen_stream" in e[4] for e in ev if e[3] == "SESSION_END")
    d.close()


def wait_end(r, d):
    t0 = time.time()
    while time.time() - t0 < 5:
        ev = events(journal_lines(r, d))
        if any(e[3] == "SESSION_END" for e in ev):
            return ev
        time.sleep(0.1)
    return ev


def test_idle_timeout_and_max_duration_end_sessions(make_relay):
    r = make_relay(max_session_s=1.0)
    d = Daemon(r)
    d.enroll()
    d.connect()
    open_session(r, d)
    d.wait_msg("session_stop", timeout=10)
    ev = wait_end(r, d)
    assert any("max_duration" in e[4] for e in ev if e[3] == "SESSION_END")
    d.close()
    r2 = make_relay(idle_s=1.0)
    d2 = Daemon(r2)
    d2.enroll()
    d2.connect()
    open_session(r2, d2)
    d2.wait_msg("session_stop", timeout=10)
    assert any("idle" in e[4] for e in wait_end(r2, d2) if e[3] == "SESSION_END")
    d2.close()


def test_pc_remove_ends_active_session(relay, online, sess):
    relay.mcp_ok("support_pc_remove", {"pc": online.pc_id})
    online.wait_msg("session_stop", timeout=10)
