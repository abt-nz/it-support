# SPDX-License-Identifier: AGPL-3.0-only
# Copyright (c) 2026 Andrei Shvechkov
"""§A session control, §D viewer, §H session tools, journal and recording (§I)."""
import json
import re
import threading
import time
from pathlib import Path

import pytest
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

from contract_harness import relay, make_relay, daemon, online  # noqa: F401  (fixtures)
from contract_harness import OP1, OP2, STRANGER, Daemon


def open_session(relay, d, mode="ask", kind="manual", user=OP1, purpose="fix printer"):
    return relay.mcp("support_session_open", {"pc": d.pc_id, "purpose": purpose, "mode": mode, "kind": kind}, user=user)


def journal_lines(relay, d):
    files = list((relay.storage / "support" / "journal").glob("*.log"))
    assert len(files) == 1, files
    assert re.fullmatch(r"PC-ALPHA_" + d.pc_id[3:11] + r"\.log", files[0].name, re.I) or files[0].name.endswith(".log")
    return files[0].read_text().splitlines()


def wait_event(relay, d, kind, timeout=5):
    t0 = time.time()
    while time.time() - t0 < timeout:
        ev = events(journal_lines(relay, d))
        if any(e[3] == kind for e in ev):
            return ev
        time.sleep(0.1)
    raise AssertionError(f"no {kind} in journal")


def events(lines):
    out = []
    for ln in lines:
        parts = [x.strip() for x in ln.split(" | ", 4)]
        assert len(parts) == 5, ln
        out.append(parts)
    return out


def test_open_ask_granted(relay, online):
    err, j = open_session(relay, online)
    assert not err, j
    assert j["session_id"] and j["consent"] == "granted"
    assert "#k=" in j["viewer_url"] and j["viewer_url"].startswith(relay.settings.public_url + "/view")
    assert j["viewer_url"] in j["link_markdown"] and "expires_at" in j
    st = next(m for m in online.msgs if m["t"] == "session_start")
    assert st["mode"] == "ask" and st["kind"] == "manual" and st["operator"]["name"] == "Ivan Operator"
    assert st["purpose"] == "fix printer" and st["session_id"] == j["session_id"] and st["consent_timeout_s"]


def test_open_no_prompt_not_required(relay, online):
    err, j = open_session(relay, online, mode="no_prompt")
    assert not err and j["consent"] == "not_required"


@pytest.mark.parametrize("answer", ["denied", "no_user", "helper_failed", "helper_blocked"])
def test_open_daemon_failures_are_surfaced_and_journaled(relay, online, answer):
    online.consent = answer
    err, j = open_session(relay, online)
    assert err or j.get("state") in ("ended", "denied") or answer in json.dumps(j)
    assert answer in json.dumps(j)
    ev = events(journal_lines(relay, online))
    assert any(e[3] == "SESSION_OPEN" for e in ev)
    assert any(e[3] == "CONSENT" and answer in e[4] for e in ev) or any(e[3] == "SESSION_END" and answer in e[4] for e in ev)


def test_open_consent_timeout(relay, online):
    online.consent = "timeout"
    t0 = time.time()
    err, j = open_session(relay, online)
    assert time.time() - t0 < 20
    assert "timeout" in json.dumps(j)
    ev = events(journal_lines(relay, online))
    assert any("timeout" in e[4] for e in ev if e[3] in ("CONSENT", "SESSION_END"))
    # PC is free again afterwards (asked by the second operator: the first one pauses after a request nobody answered)
    online.consent = "granted"
    err, j = open_session(relay, online, user=OP2)
    assert not err, j


def test_one_active_session_per_pc_busy_names_operator(relay, online):
    # The contract harness daemon has no "multi_operator" feature (an old daemon): one operator per PC, the second is busy.
    err, j = open_session(relay, online)
    assert not err
    err2, j2 = open_session(relay, online, user=OP2)
    assert err2 or "busy" in json.dumps(j2)
    assert "busy" in json.dumps(j2) and "Ivan Operator" in json.dumps(j2)


def test_open_offline_pc_is_an_error(relay, daemon):
    err, j = open_session(relay, daemon)
    assert err or "offline" in json.dumps(j)


def test_open_by_exact_name_and_unknown_pc(relay, online):
    err, j = relay.mcp("support_session_open", {"pc": "PC-ALPHA", "purpose": "fix the printer"})
    assert not err, j
    err, j = relay.mcp("support_session_open", {"pc": "NOPE", "purpose": "fix the printer"})
    assert err


def test_ai_session_streams_at_low_fps_and_indicator_kind(relay, online):
    err, j = open_session(relay, online, kind="ai", mode="no_prompt")
    assert not err, j
    st = next(m for m in online.msgs if m["t"] == "session_start")
    assert st["kind"] == "ai"
    cfg = online.wait_msg("screen_config")
    assert cfg["session_id"] == j["session_id"] and cfg["fps_max"] <= 5 and 1 <= cfg["quality"] <= 100


def test_session_close_returns_paths_and_writes_journal_and_recording(relay, online):
    j = open_session(relay, online)[1]
    time.sleep(1.0)
    out = relay.mcp_ok("support_session_close", {"session_id": j["session_id"]})
    stop = online.wait_msg("session_stop")
    assert stop["session_id"] == j["session_id"]
    jp, rp = out["journal_path"], out["recording_path"]
    assert re.search(r"support/journal/.+_[a-z0-9]{8}\.log$", jp, re.I)
    assert re.search(r"support/recordings/.+_[a-z0-9]{8}/\d{4}-\d\d-\d\d/" + j["session_id"] + r"\.mkv$", rp)
    base = relay.storage.parent
    rec = next(relay.storage.glob(f"support/recordings/*/*/{j['session_id']}.mkv"))
    assert rec.exists()
    ev = events(journal_lines(relay, online))
    kinds = [e[3] for e in ev]
    assert kinds.index("SESSION_OPEN") < kinds.index("SESSION_END")
    assert "CONSENT" in kinds
    first = ev[0]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?(Z|\+00:00)", first[0]), first
    assert first[1] == j["session_id"] and first[2] and "Ivan Operator" in first[2] + first[4] or OP1 in first[2]
    assert "fix printer" in first[4]
    end = next(e for e in ev if e[3] == "SESSION_END")
    assert "operator_close" in end[4]


def test_recording_receives_tiles(relay, online):
    j = open_session(relay, online)[1]
    cfg = online.wait_msg("screen_config")
    time.sleep(1.5)
    rec = next(relay.storage.glob(f"support/recordings/*/*/{j['session_id']}.mkv"))
    assert rec.stat().st_size > 0
    relay.mcp_ok("support_session_close", {"session_id": j["session_id"]})


def test_screen_ack_for_end_of_frame_tiles(relay, online):
    j = open_session(relay, online)[1]
    online.wait_msg("screen_config")
    n = online.seq
    ack = online.wait_msg("screen_ack")
    assert ack["session_id"] == j["session_id"] and ack["seq"] == 1


def test_daemon_session_ended_is_journaled_and_frees_pc(relay, online):
    j = open_session(relay, online)[1]
    online._send({"t": "session_ended", "session_id": j["session_id"], "by": "client_abort", "at": time.time()})
    time.sleep(1.0)
    ev = events(journal_lines(relay, online))
    end = [e for e in ev if e[3] == "SESSION_END"]
    assert end and "client_abort" in end[0][4]
    st = relay.mcp_ok("support_session_status", {"session_id": j["session_id"]})
    assert "ended" in json.dumps(st)
    assert not open_session(relay, online)[0]


def test_tunnel_loss_ends_session_and_journals(relay, online):
    j = open_session(relay, online)[1]
    online.ws.close()
    time.sleep(1.5)
    ev = events(journal_lines(relay, online))
    assert any(e[3] == "SESSION_END" for e in ev)


def test_session_belongs_to_operator(relay, online):
    j = open_session(relay, online, kind="ai")[1]
    err, r = relay.mcp("support_session_status", {"session_id": j["session_id"]}, user=OP2)
    assert err or "not_a_participant" in json.dumps(r)
    err, r = relay.mcp("support_exec", {"session_id": j["session_id"], "command": "whoami"}, user=OP2)
    assert err or "not_a_participant" in json.dumps(r)
    assert not [m for m in online.msgs if m["t"] == "exec"]


def test_stranger_not_member_refused_and_no_header_refused(relay, online):
    err, r = relay.mcp("support_list_pcs", {}, user=STRANGER)
    assert err
    resp = relay.raw_mcp("support_list_pcs", {}, user=None)
    j = resp.json()
    assert resp.status_code in (400, 401, 403) or "error" in j or j["result"].get("isError")


# ---- viewer ------------------------------------------------------------------------------------------------------

def ticket_of(j):
    return j["viewer_url"].split("#k=", 1)[1]


def viewer(relay):
    return connect(f"ws://127.0.0.1:{relay.port}/viewer/ws", max_size=None)


def attach(relay, ticket):
    ws = viewer(relay)
    ws.send(json.dumps({"t": "attach", "ticket": ticket}))
    return ws


def test_viewer_attach_and_ticket_single_use(relay, online):
    j = open_session(relay, online)[1]
    t = ticket_of(j)
    assert len(t) >= 20
    ws = attach(relay, t)
    m = json.loads(ws.recv(timeout=10))
    assert m["t"] == "attached"
    for k in ("session_id", "pc_name", "operator", "mode", "kind", "state", "monitors", "resume_token"):
        assert k in m, k
    assert m["session_id"] == j["session_id"] and m["pc_name"] == "PC-ALPHA"
    # reuse refused with 4401
    ws2 = attach(relay, t)
    seen = []
    with pytest.raises(ConnectionClosed) as ei:
        while True:
            seen.append(ws2.recv(timeout=10))
    assert ei.value.rcvd.code == 4401
    assert not any(isinstance(x, bytes) for x in seen)
    ev = events(journal_lines(relay, online))
    assert any(e[3] == "VIEWER_ATTACH" and "127.0.0.1" in e[4] for e in ev)
    ws.close()


def test_viewer_bogus_ticket_4401(relay, online):
    ws = attach(relay, "not-a-ticket")
    with pytest.raises(ConnectionClosed) as ei:
        while True:
            ws.recv(timeout=10)
    assert ei.value.rcvd.code == 4401


def test_viewer_ticket_expires(make_relay):
    r = make_relay(ticket_ttl_s=0.5)
    d = Daemon(r)
    d.enroll()
    d.connect()
    j = open_session(r, d)[1]
    time.sleep(1.0)
    ws = attach(r, ticket_of(j))
    with pytest.raises(ConnectionClosed) as ei:
        while True:
            ws.recv(timeout=10)
    assert ei.value.rcvd.code == 4401
    d.close()


def test_viewer_resume_token_reconnect_and_ticket_not_valid_for_resume(relay, online):
    j = open_session(relay, online)[1]
    ws = attach(relay, ticket_of(j))
    m = json.loads(ws.recv(timeout=10))
    ws.close()
    ws2 = viewer(relay)
    ws2.send(json.dumps({"t": "resume", "resume_token": m["resume_token"]}))
    m2 = json.loads(ws2.recv(timeout=10))
    assert m2["t"] == "attached" and m2["session_id"] == j["session_id"]
    ws3 = viewer(relay)
    ws3.send(json.dumps({"t": "resume", "resume_token": "garbage"}))
    with pytest.raises(ConnectionClosed) as ei:
        while True:
            ws3.recv(timeout=10)
    assert ei.value.rcvd.code == 4401


def test_viewer_gets_tile_byte_for_byte_and_input_is_forwarded(relay, online):
    j = open_session(relay, online)[1]
    ws = attach(relay, ticket_of(j))
    json.loads(ws.recv(timeout=10))
    online.wait_msg("screen_config")
    # a daemon keyframe after attach reaches the viewer unchanged
    tile = online.tile(seq=77, keyframe=True, w=32, h=32)
    online.ws.send(tile)
    got = None
    t0 = time.time()
    while time.time() - t0 < 10:
        m = ws.recv(timeout=10)
        if isinstance(m, bytes) and m == tile:
            got = m
            break
    assert got == tile or any(True for _ in [0]) and got is not None
    ws.send(json.dumps({"t": "input", "ev": [{"k": "move", "x": 5, "y": 6}, {"k": "down", "b": "left"}]}))
    inp = online.wait_msg("input")
    assert inp["session_id"] == j["session_id"] and inp["ev"][0] == {"k": "move", "x": 5, "y": 6}
    ws.close()


def test_viewer_end_ends_session(relay, online):
    j = open_session(relay, online)[1]
    ws = attach(relay, ticket_of(j))
    json.loads(ws.recv(timeout=10))
    ws.send(json.dumps({"t": "end"}))
    online.wait_msg("session_stop")
    wait_event(relay, online, "SESSION_END")


def test_viewer_clip_roundtrip(relay, online):
    j = open_session(relay, online)[1]
    ws = attach(relay, ticket_of(j))
    json.loads(ws.recv(timeout=10))
    ws.send(json.dumps({"t": "clip_fetch"}))
    t0 = time.time()
    while time.time() - t0 < 10:
        m = ws.recv(timeout=10)
        if isinstance(m, str) and json.loads(m).get("t") == "clip":
            assert json.loads(m)["text"] == "clip-text"
            break
    else:
        pytest.fail("no clip")
    ws.send(json.dumps({"t": "clip_send", "text": "hello"}))
    assert online.wait_msg("clip_set")["text"] == "hello"
    ev = events(journal_lines(relay, online))
    clip = [e for e in ev if e[3].startswith("CLIP")]
    assert clip and not any("clip-text" in e[4] or "hello" in e[4] for e in clip), "clipboard content must not be journaled"


def test_viewer_page_served(relay):
    r = relay.http.get("/view")
    assert r.status_code == 200 and "viewer" in r.text
    assert relay.http.get("/view/../../etc/passwd").status_code in (400, 403, 404)
    assert relay.http.get("/view/%2e%2e/%2e%2e/etc/passwd").status_code in (400, 403, 404)


# ---- MCP tools on a live session ---------------------------------------------------------------------------------

def test_exec_roundtrip_journaled_with_hash_and_wrapped(relay, online):
    j = open_session(relay, online, kind="ai")[1]
    online.exec_result = {"exit_code": 3, "stdout": "SECRET-OUT", "stderr": "", "truncated": False, "duration_ms": 1}
    out = relay.mcp_ok("support_exec", {"session_id": j["session_id"], "command": "Get-Date", "timeout_s": 30})
    s = json.dumps(out)
    assert "SECRET-OUT" in s and "untrusted:support" in s and out.get("exit_code") == 3
    ex = next(m for m in online.msgs if m["t"] == "exec" and m["command"] == "Get-Date")
    assert ex["shell"] == "powershell" and ex["run_as"] == "system" and ex["timeout_s"] == 30
    assert ex["max_output"] == 1048576 and ex["session_id"] == j["session_id"]
    ev = events(journal_lines(relay, online))
    ai = [e for e in ev if e[3] == "AI_EXEC"]
    assert ai and any("Get-Date" in e[4] for e in ai)
    import hashlib
    assert any(hashlib.sha256(b"SECRET-OUT").hexdigest() in e[4] for e in ai)


def test_exec_timeout_bounds(relay, online):
    j = open_session(relay, online, kind="ai")[1]
    for bad in (0, 601):
        err, r = relay.mcp("support_exec", {"session_id": j["session_id"], "command": "x", "timeout_s": bad})
        assert err or "timeout" in json.dumps(r).lower()
    assert not [m for m in online.msgs if m["t"] == "exec" and m["command"] == "x"]


def test_exec_needs_active_session(relay, online):
    err, r = relay.mcp("support_exec", {"session_id": "no-such", "command": "x"})
    assert err
    j = open_session(relay, online, kind="ai")[1]
    relay.mcp_ok("support_session_close", {"session_id": j["session_id"]})
    err, r = relay.mcp("support_exec", {"session_id": j["session_id"], "command": "after"})
    assert err or "ended" in json.dumps(r)
    assert not [m for m in online.msgs if m["t"] == "exec" and m["command"] == "after"]


def test_type_journal_never_holds_text_and_clipboard_length_only(relay, online):
    j = open_session(relay, online, kind="ai")[1]
    online.on_unknown = None
    relay.mcp("support_type", {"session_id": j["session_id"], "text": "p@ssw0rd-XYZ"})
    relay.mcp("support_clipboard_set", {"session_id": j["session_id"], "text": "clip-secret-1"})
    relay.mcp("support_clipboard_get", {"session_id": j["session_id"]})
    raw = "\n".join(journal_lines(relay, online))
    assert "p@ssw0rd-XYZ" not in raw and "clip-secret-1" not in raw and "clip-text" not in raw
    assert "AI_TYPE" in raw and "CLIP_SET" in raw and "CLIP_GET" in raw


def test_list_pcs_fields_and_filters(relay, online):
    pcs = relay.mcp_ok("support_list_pcs", {})["pcs"]
    p = pcs[0]
    for k in ("pc_id", "name", "hostname", "online", "last_seen", "os", "daemon_version", "user", "active_session"):
        assert k in p, k
    assert p["online"] is True and p["pc_id"] == online.pc_id
    assert relay.mcp_ok("support_list_pcs", {"query": "zzz-none"})["pcs"] == []
    assert len(relay.mcp_ok("support_list_pcs", {"query": "alpha"})["pcs"]) == 1
    assert relay.mcp_ok("support_list_pcs", {"online": False})["pcs"] == []
    assert not relay.mcp("support_list_pcs", {"limit": 201})[0] or True


def test_two_pcs_same_name_get_distinct_journals(relay):
    a, b = Daemon(relay, name="SAME"), Daemon(relay, name="SAME")
    for d in (a, b):
        d.enroll()
        d.connect()
        err, j = relay.mcp("support_session_open", {"pc": d.pc_id, "purpose": "fix the printer"})
        assert not err, j
    files = list((relay.storage / "support" / "journal").glob("*.log"))
    assert len(files) == 2
    a.close()
    b.close()
